#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分仓先进先出（FIFO）库存成本纯函数核心。

统一接口：
  replay(events) -> list[dict]   按输入同序逐条过账并返回快照
  allocate(lines, total_fen=81) -> {line_id: 整数分}

不依赖飞书、不做 I/O、不修改输入。金额输出为四位小数字符串，数量为整数。
"""
from __future__ import annotations

import copy
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

Q4 = Decimal("0.0001")
ZERO = Decimal("0")
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
COST_RE = re.compile(r"^\d+(?:\.\d+)?$")

TYPES = frozenset({
    "期初库存", "采购入库", "盘盈", "销售出库", "盘亏", "损耗",
    "置换寄出", "调拨发出", "调拨到达", "退货入库", "退货损坏",
    "仅退款", "成本调整",
})
INBOUND_TYPES = frozenset({"期初库存", "采购入库", "盘盈"})
OUTBOUND_TYPES = frozenset({"销售出库", "盘亏", "损耗", "置换寄出"})
FEN_FIELDS = ("package_fen", "share_fen", "return_fen")


def _yuan(value):
    if value is None:
        return None
    q = value.quantize(Q4, rounding=ROUND_HALF_UP)
    if q == 0:
        q = Decimal("0.0000")
    return format(q, "f")


def _parse_cost(value, field):
    if value is None:
        return None
    if not isinstance(value, str) or not COST_RE.match(value):
        raise ValueError(f"{field} 必须是非负十进制元字符串")
    try:
        d = Decimal(value)
        q = d.quantize(Q4, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field} 不是可控金额") from None
    if d != q:
        raise ValueError(f"{field} 小数最多 4 位")
    return q


def _require_str(event, key):
    value = event.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"缺少或非法字段 {key}")
    return value


def _optional_str(event, key):
    value = event.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"字段 {key} 必须是非空字符串")
    return value


def _batch_or_event_id(event):
    raw = event.get("batch")
    return event["id"] if raw is None else raw


def _explicit_batch(event):
    return event.get("batch")


def _time_ok(value):
    if not isinstance(value, str) or not TIME_RE.match(value):
        raise ValueError("time 必须为 YYYY-MM-DD HH:MM:SS")
    try:
        datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise ValueError("time 不是合法日期时间") from None
    return value


def _new_sku():
    return {
        "lots": {},             # warehouse -> [{batch, qty, unit_cost}]
        "transit": {},          # 调拨发出 id -> {source, dest, batches, qty_remaining}
        "deficits": {},         # warehouse -> [{sale_id, qty, est}]
        "sales": {},            # 销售出库 id -> 退货/补价关联信息
        "pending": ZERO,        # 已覆盖负库存待确认差额，独立于库存金额
        "pending_unknown": False,
        "inbound_batches": set(),
        "warehouses": set(),
    }


def _lot_out(batch, qty, unit_cost):
    amount = None if unit_cost is None else unit_cost * qty
    return {
        "batch": batch,
        "qty": qty,
        "unit_cost": _yuan(unit_cost),
        "amount": _yuan(amount),
    }


def _lots_out(items):
    return [_lot_out(x["batch"], x["qty"], x["unit_cost"]) for x in items]


def _gap_batch(sale_id):
    return f"{sale_id}#缺口"


def _convert_returnable_for_coverage(sale, take, batch, unit_cost):
    """缺口被实际入库覆盖时，把暂估缺口可退额度换成实际批次可退额度。"""
    gap_batch = _gap_batch(sale["id"])
    gap = next(
        item for item in sale["returnable"]
        if item.get("synthetic") and item["batch"] == gap_batch
    )
    gap["qty"] -= take
    sale["returnable"].append({
        "batch": batch,
        "qty": take,
        "unit_cost": unit_cost,
        "synthetic": False,
    })


def _add_lot(state, warehouse, batch, qty, unit_cost):
    state["lots"].setdefault(warehouse, []).append({
        "batch": batch,
        "qty": qty,
        "unit_cost": unit_cost,
    })


def _consume(state, warehouse, qty):
    lots = state["lots"].get(warehouse, [])
    taken = []
    left = qty
    while left > 0 and lots:
        lot = lots[0]
        take = min(left, lot["qty"])
        taken.append({
            "batch": lot["batch"],
            "qty": take,
            "unit_cost": lot["unit_cost"],
        })
        lot["qty"] -= take
        left -= take
        if lot["qty"] == 0:
            lots.pop(0)
    return taken, left


def _known_total(items):
    total = ZERO
    for item in items:
        if item["unit_cost"] is None:
            return None
        total += item["unit_cost"] * item["qty"]
    return total


def _add_inbound(state, warehouse, batch, qty, unit_cost, source_type, source_event_id):
    """所有入库统一补同仓同规格负库存缺口，禁止负库存与可用批次并存。

    返回 (剩余形成可用批次的数量, 是否发生无成本覆盖)。
    """
    state["warehouses"].add(warehouse)
    remaining = qty
    unknown_coverage = False
    deficits = state["deficits"].get(warehouse, [])

    while remaining > 0 and deficits:
        deficit = deficits[0]
        take = min(remaining, deficit["qty"])
        sale = state["sales"][deficit["sale_id"]]
        est = deficit["est"]
        segment = {
            "batch": batch,
            "source_event_id": source_event_id,
            "source_type": source_type,
            "qty": take,
            "unit_cost": unit_cost,
            "estimate": est,
            "warehouse": warehouse,
            "pending_delta": None,
            "unit_variance": None,
            "adjusted_qty": 0,
            "adjusted": False,
        }
        if unit_cost is None:
            segment["unpriced"] = True
            unknown_coverage = True
            state["pending_unknown"] = True
        else:
            unit_variance = unit_cost if est is None else (unit_cost - est)
            variance = unit_variance * take
            segment["pending_delta"] = variance
            segment["unit_variance"] = unit_variance
            sale["pending_component"] += variance
            state["pending"] += variance
        sale["coverage"].append(segment)
        _convert_returnable_for_coverage(sale, take, batch, unit_cost)
        sale["covered_qty"] += take
        sale["remaining_shortage"] -= take
        deficit["qty"] -= take
        remaining -= take
        if deficit["qty"] == 0:
            deficits.pop(0)

    if remaining > 0:
        _add_lot(state, warehouse, batch, remaining, unit_cost)
    return remaining, unknown_coverage


def _balances(state):
    """返回 (公司结存数量, 公司结存金额, 各仓及在途映射)。"""
    warehouses = set(state["warehouses"])
    warehouses.update(state["lots"].keys())
    warehouses.update(state["deficits"].keys())
    mapping = {}
    total_qty = 0
    total_amount = ZERO
    total_unknown = False

    for warehouse in sorted(warehouses):
        qty = 0
        amount = ZERO
        unknown = False
        for lot in state["lots"].get(warehouse, []):
            qty += lot["qty"]
            if lot["unit_cost"] is None:
                unknown = True
            else:
                amount += lot["unit_cost"] * lot["qty"]
        for deficit in state["deficits"].get(warehouse, []):
            qty -= deficit["qty"]
            if deficit["est"] is None:
                unknown = True
            else:
                amount -= deficit["est"] * deficit["qty"]
        mapping[warehouse] = {
            "qty": qty,
            "amount": None if unknown else _yuan(amount),
        }
        total_qty += qty
        if unknown:
            total_unknown = True
        else:
            total_amount += amount

    transit_qty = 0
    transit_amount = ZERO
    transit_unknown = False
    for transit in state["transit"].values():
        for batch in transit["batches"]:
            if batch["qty"] <= 0:
                continue
            transit_qty += batch["qty"]
            if batch["unit_cost"] is None:
                transit_unknown = True
            else:
                transit_amount += batch["unit_cost"] * batch["qty"]
    mapping["在途"] = {
        "qty": transit_qty,
        "amount": None if transit_unknown else _yuan(transit_amount),
    }
    total_qty += transit_qty
    if transit_unknown:
        total_unknown = True
    else:
        total_amount += transit_amount

    return total_qty, (None if total_unknown else total_amount), mapping


def _sale_batches(returnable):
    """按可退批次汇总数量与成本，保持首次出现顺序。"""
    ordered = []
    seen = {}
    for item in returnable:
        if item["qty"] <= 0:
            continue
        batch = item["batch"]
        if batch in seen:
            idx = seen[batch]
            if ordered[idx]["unit_cost"] != item["unit_cost"]:
                raise ValueError("同一批次存在不同单位成本，无法确定退货成本")
            ordered[idx]["qty"] += item["qty"]
        else:
            seen[batch] = len(ordered)
            ordered.append({
                "batch": batch,
                "qty": item["qty"],
                "unit_cost": item["unit_cost"],
            })
    return ordered


def _allocate_return(sale, qty, batch):
    batches = _sale_batches(sale["returnable"])
    returned = sale["returned"]
    available = []
    for item in batches:
        remain = item["qty"] - returned.get(item["batch"], 0)
        if remain > 0:
            available.append({
                "batch": item["batch"],
                "qty": remain,
                "unit_cost": item["unit_cost"],
            })

    if batch is not None:
        for item in available:
            if item["batch"] == batch:
                if qty > item["qty"]:
                    raise ValueError("退货数量超过该批次原出库可退数量")
                return [{"batch": batch, "qty": qty,
                         "unit_cost": item["unit_cost"]}]
        raise ValueError("退货批次不在原销售可退批次中或已退完")

    if len(available) == 1:
        item = available[0]
        return [{"batch": item["batch"], "qty": qty,
                 "unit_cost": item["unit_cost"]}]
    if qty == sum(item["qty"] for item in available):
        return available
    raise ValueError("跨批部分退货必须指定 batch")


def _handle_purchase_or_inbound(state, event, index):
    event_type = event["type"]
    batch = _batch_or_event_id(event)
    if batch in state["inbound_batches"]:
        raise ValueError(f"同规格入库批次重复：{batch}")
    state["inbound_batches"].add(batch)
    unit_cost = _parse_cost(event.get("unit_cost"), "unit_cost")
    qty = event["qty"]
    warehouse = event["warehouse"]

    _, unknown_coverage = _add_inbound(
        state, warehouse, batch, qty, unit_cost, event_type, event["id"],
    )
    if unit_cost is None:
        status = "待核对" if unknown_coverage else "成本待补"
        amount = None
    else:
        status = "已过账"
        amount = unit_cost * qty

    lots = _lots_out([{"batch": batch, "qty": qty, "unit_cost": unit_cost}])
    return status, amount, lots


def _handle_sale(state, event, index):
    warehouse = event["warehouse"]
    qty = event["qty"]
    standard_cost = _parse_cost(event.get("standard_cost"), "standard_cost")

    taken, shortage = _consume(state, warehouse, qty)
    known = _known_total(taken)
    estimate = standard_cost if shortage > 0 else None

    if shortage > 0:
        state["deficits"].setdefault(warehouse, []).append({
            "sale_id": event["id"],
            "qty": shortage,
            "est": estimate,
        })

    sale_record = {
        "id": event["id"],
        "qty": qty,
        "warehouse": warehouse,
        "lots": [dict(x) for x in taken],        # 原始冻结批次快照
        "returnable": [dict(x) for x in taken],  # 实际可退 + 缺口暂估/覆盖批次
        "shortage_qty": shortage,
        "remaining_shortage": shortage,
        "estimate": estimate,
        "covered_qty": 0,
        "pending_component": ZERO,
        "coverage": [],
        "returned": {},
        "returned_total": 0,
        "refunded": 0,
        "index": index,
    }
    if shortage > 0:
        sale_record["returnable"].append({
            "batch": _gap_batch(event["id"]),
            "qty": shortage,
            "unit_cost": estimate,
            "synthetic": True,
        })
    state["sales"][event["id"]] = sale_record

    if known is None:
        # 原始入库无价批次的销售不能自动过账
        status = "待核对"
        amount = None
    elif shortage > 0:
        if estimate is not None:
            status = "暂估"
            amount = -(known + estimate * shortage)
        elif taken:
            # 缺口无暂估价，但已计价批次成本必须保留；缺口由后续调整补记
            status = "成本待补"
            amount = -known
        else:
            status = "成本待补"
            amount = None
    else:
        status = "已过账"
        amount = -known

    return status, amount, _lots_out(taken)


def _handle_outbound(state, event):
    taken, shortage = _consume(state, event["warehouse"], event["qty"])
    if shortage > 0:
        raise ValueError(f"{event['type']} 库存不足")
    total = _known_total(taken)
    if total is None:
        return "成本待补", None, _lots_out(taken)
    return "已过账", -total, _lots_out(taken)


def _handle_transfer_out(state, event):
    source = event["warehouse"]
    dest = event["to_warehouse"]
    if dest == source:
        raise ValueError("调拨发出与目的仓不能相同")
    state["warehouses"].add(source)
    state["warehouses"].add(dest)
    taken, shortage = _consume(state, source, event["qty"])
    if shortage > 0:
        raise ValueError("调拨发出库存不足")
    state["transit"][event["id"]] = {
        "source": source,
        "dest": dest,
        "qty_remaining": event["qty"],
        "batches": [dict(x) for x in taken],
    }
    unknown = any(x["unit_cost"] is None for x in taken)
    status = "成本待补" if unknown else "已过账"
    return status, ZERO, _lots_out(taken)


def _handle_transfer_arrival(state, event):
    ref = _optional_str(event, "ref")
    if ref is None:
        raise ValueError("调拨到达必须提供 ref")
    transit = state["transit"].get(ref)
    if transit is None:
        raise ValueError("调拨到达引用的调拨发出不存在")
    dest = _optional_str(event, "to_warehouse")
    if dest is None or dest != transit["dest"]:
        raise ValueError("调拨到达目的仓与调拨发出不匹配")
    warehouse = event["warehouse"]
    if warehouse not in (transit["source"], transit["dest"]):
        raise ValueError("调拨到达仓库必须为原仓或目的仓")
    qty = event["qty"]
    if qty > transit["qty_remaining"]:
        raise ValueError("调拨到达数量超过在途数量")

    arrived = []
    left = qty
    for batch in transit["batches"]:
        if left <= 0:
            break
        if batch["qty"] <= 0:
            continue
        take = min(left, batch["qty"])
        batch["qty"] -= take
        left -= take
        arrived.append({
            "batch": batch["batch"],
            "qty": take,
            "unit_cost": batch["unit_cost"],
        })
        _add_inbound(
            state, transit["dest"], batch["batch"], take,
            batch["unit_cost"], "调拨到达", event["id"],
        )

    transit["qty_remaining"] -= qty
    if any(x["unit_cost"] is None for x in arrived):
        status = "待核对"
    else:
        status = "已过账"
    return status, ZERO, _lots_out(arrived)


def _handle_return(state, event):
    ref = _optional_str(event, "ref")
    if ref is None:
        raise ValueError(f"{event['type']} 必须提供 ref")
    sale = state["sales"].get(ref)
    if sale is None:
        raise ValueError("退货引用的销售出库不存在或规格不符")
    qty = event["qty"]
    if sale["returned_total"] + sale["refunded"] + qty > sale["qty"]:
        raise ValueError("退货、损坏与退款累计超过原销售数量")
    batch = _explicit_batch(event)
    allocations = _allocate_return(sale, qty, batch)

    for item in allocations:
        b = item["batch"]
        sale["returned"][b] = sale["returned"].get(b, 0) + item["qty"]
        sale["returned_total"] += item["qty"]

    if event["type"] == "退货损坏":
        # 损坏不增加可售库存、流水金额仍为 0；lots 留存损坏批次与损耗金额证据
        return "已过账", ZERO, _lots_out(allocations)

    total = _known_total(allocations)
    for item in allocations:
        _add_inbound(
            state, event["warehouse"], item["batch"], item["qty"],
            item["unit_cost"], "退货入库", event["id"],
        )

    if total is None:
        return "待核对", None, _lots_out(allocations)
    return "已过账", total, _lots_out(allocations)


def _handle_refund(state, event):
    ref = _optional_str(event, "ref")
    if ref is None:
        raise ValueError("仅退款必须提供 ref")
    sale = state["sales"].get(ref)
    if sale is None:
        raise ValueError("仅退款引用的销售出库不存在或规格不符")
    qty = event["qty"]
    if sale["returned_total"] + sale["refunded"] + qty > sale["qty"]:
        raise ValueError("仅退款与退货、损坏累计超过原销售数量")
    if qty > 0:
        sale["refunded"] += qty
    return "已过账", ZERO, []


def _handle_adjustment(state, event):
    ref = _optional_str(event, "ref")
    if ref is None:
        raise ValueError("成本调整必须提供 ref")
    sale = state["sales"].get(ref)
    if sale is None:
        raise ValueError("成本调整引用的销售出库不存在或规格不符")

    closed = event.get("closed")
    confirmed = event.get("confirmed")
    if type(closed) is not bool:
        raise ValueError("成本调整 closed 必须为布尔值")
    if type(confirmed) is not bool:
        raise ValueError("成本调整 confirmed 必须为布尔值")
    if not confirmed:
        raise ValueError("成本调整未取得明确确认")
    reason = event.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("成本调整必须填写 reason")
    qty = event["qty"]
    if sale["shortage_qty"] <= 0:
        raise ValueError("原销售出库无负库存缺口")

    batch = _optional_str(event, "batch")
    if batch is None:
        raise ValueError("成本调整必须提供 batch")
    matched = [
        seg for seg in sale["coverage"]
        if seg["batch"] == batch and seg["adjusted_qty"] < seg["qty"]
    ]
    if not matched:
        raise ValueError("成本调整批次不是原销售实际匹配的缺口批次或已核销")
    if any(seg["unit_cost"] is None for seg in matched):
        raise ValueError("实际匹配批次成本待核对，不能核销")
    unit_cost = matched[0]["unit_cost"]
    if any(seg["unit_cost"] != unit_cost for seg in matched):
        raise ValueError("同批次核销成本不一致")
    remaining_qty = sum(seg["qty"] - seg["adjusted_qty"] for seg in matched)
    if qty > remaining_qty:
        raise ValueError("成本调整数量超过该批次实际匹配剩余缺口")

    delta = ZERO
    left = qty
    for seg in matched:
        if left <= 0:
            break
        remain = seg["qty"] - seg["adjusted_qty"]
        take = min(left, remain)
        part_delta = seg["unit_variance"] * take
        delta += part_delta
        seg["adjusted_qty"] += take
        if seg["adjusted_qty"] >= seg["qty"]:
            seg["adjusted"] = True
        sale["pending_component"] -= part_delta
        state["pending"] -= part_delta
        left -= take

    lots = _lots_out([{"batch": batch, "qty": qty, "unit_cost": unit_cost}])
    # 差额调整不扣减库存，库存结存数量与金额均不变；正 delta 表示增成本
    return "已过账", -delta, lots, delta


def _process_event(state, event, index):
    event_type = event["type"]
    if event_type in INBOUND_TYPES:
        return _handle_purchase_or_inbound(state, event, index) + (None,)
    if event_type == "销售出库":
        return _handle_sale(state, event, index) + (None,)
    if event_type in ("盘亏", "损耗", "置换寄出"):
        return _handle_outbound(state, event) + (None,)
    if event_type == "调拨发出":
        return _handle_transfer_out(state, event) + (None,)
    if event_type == "调拨到达":
        return _handle_transfer_arrival(state, event) + (None,)
    if event_type in ("退货入库", "退货损坏"):
        return _handle_return(state, event) + (None,)
    if event_type == "仅退款":
        return _handle_refund(state, event) + (None,)
    return _handle_adjustment(state, event)


def _validate_event(event):
    if not isinstance(event, dict):
        raise ValueError("每条事件必须是 dict")
    eid = _require_str(event, "id")
    _time_ok(event.get("time"))
    event_type = event.get("type")
    if not isinstance(event_type, str) or event_type not in TYPES:
        raise ValueError(f"未知事件类型 {event_type}")
    _require_str(event, "sku")
    _require_str(event, "warehouse")
    qty = event.get("qty")
    if type(qty) is not int:
        raise ValueError("qty 必须是整数")
    if event_type == "仅退款":
        if qty < 0:
            raise ValueError("仅退款 qty 不能为负")
    elif qty <= 0:
        raise ValueError("qty 必须是正整数")
    for key in FEN_FIELDS:
        if key in event:
            value = event[key]
            if type(value) is not int or value < 0:
                raise ValueError(f"{key} 必须是非负整数分")
    for key in ("unit_cost", "standard_cost"):
        _parse_cost(event.get(key), key)
    if event.get("ref") is not None:
        _optional_str(event, "ref")
    if event.get("batch") is not None:
        _optional_str(event, "batch")
    to_warehouse = event.get("to_warehouse")
    if event_type == "调拨发出" and not to_warehouse:
        raise ValueError("调拨发出必须提供 to_warehouse")
    if to_warehouse is not None:
        _optional_str(event, "to_warehouse")
    return eid, event["time"], event_type


def _remaining_lots(state):
    """各仓及在途的批次剩余明细；负库存缺口不虚构为批次。"""
    out = []
    for warehouse in sorted(state["lots"].keys()):
        for lot in state["lots"][warehouse]:
            amount = None if lot["unit_cost"] is None else lot["unit_cost"] * lot["qty"]
            out.append({
                "warehouse": warehouse,
                "batch": lot["batch"],
                "qty": lot["qty"],
                "unit_cost": _yuan(lot["unit_cost"]),
                "amount": _yuan(amount),
            })
    for ref, transit in state["transit"].items():
        for batch in transit["batches"]:
            if batch["qty"] <= 0:
                continue
            amount = None if batch["unit_cost"] is None else batch["unit_cost"] * batch["qty"]
            out.append({
                "warehouse": "在途",
                "from_warehouse": transit["source"],
                "to_warehouse": transit["dest"],
                "ref": ref,
                "batch": batch["batch"],
                "qty": batch["qty"],
                "unit_cost": _yuan(batch["unit_cost"]),
                "amount": _yuan(amount),
            })
    return out


def _notice_for(event, status, lots):
    if status == "暂估":
        return "负库存暂估：缺口按标准成本暂估，后续按实际批次成本确认调整"
    if status == "成本待补":
        if event["type"] == "销售出库":
            return "缺价提示：销售成本缺少可用进价或标准成本，金额未按 0 计，请补录成本后确认调整"
        return "缺价提示：入库或退货成本缺失，金额未按 0 计，请补录成本"
    if status == "待核对":
        missing = [
            x["batch"] for x in lots
            if x.get("unit_cost") is None and x.get("batch")
        ]
        if event["type"] == "销售出库":
            return (
                f"缺价提示：原入库批次 {'、'.join(missing)} 无单位成本，"
                "已出库但成本待核对，金额未按 0 计"
            )
        return (
            f"缺价提示：无成本批次 {'、'.join(missing)} 涉及库存变动，"
            "已标待核对，请补录成本"
        )
    return None


def replay(events):
    """按输入顺序重放库存事件，返回同样顺序的结果快照。"""
    if not isinstance(events, list):
        raise ValueError("events 必须是 list")
    seen = set()
    states = {}
    rows = []
    prev_time = None

    for index, event in enumerate(events):
        eid, time, event_type = _validate_event(event)
        if eid in seen:
            raise ValueError(f"事件 id 重复：{eid}")
        seen.add(eid)
        if prev_time is not None and time < prev_time:
            raise ValueError("事件时间乱序，禁止回插")
        prev_time = time

        sku = event["sku"]
        state = states.setdefault(sku, _new_sku())
        state["warehouses"].add(event["warehouse"])
        status, amount, lots, delta = _process_event(state, event, index)
        balance_qty, balance_amount, warehouse_balances = _balances(state)
        remaining_lots = _remaining_lots(state)

        row = copy.deepcopy(event)
        row["过账序号"] = index + 1
        row["status"] = status
        row["amount"] = _yuan(amount)
        row["balance_qty"] = balance_qty
        row["balance_amount"] = _yuan(balance_amount)
        row["pending_delta"] = None if state["pending_unknown"] else _yuan(state["pending"])
        row["warehouse_balances"] = warehouse_balances
        row["remaining_lots"] = remaining_lots
        row["lots"] = lots
        row["notice"] = _notice_for(event, status, lots)
        if event_type == "销售出库":
            row["gap_qty"] = state["sales"][eid]["shortage_qty"]
        if event_type == "成本调整":
            row["delta"] = _yuan(delta)
        rows.append(row)
    return rows


def allocate(lines, total_fen=81):
    """按发货件数比例分摊整单包材整数分，余数按规格、订单行标识稳定排序。"""
    if type(total_fen) is not int or total_fen < 0:
        raise ValueError("total_fen 必须是非负整数")
    if not isinstance(lines, list) or not lines:
        raise ValueError("lines 必须是非空 list")
    parsed = []
    seen = set()
    total_qty = 0
    for line in lines:
        if not isinstance(line, dict):
            raise ValueError("lines 每行必须是 dict")
        lid = _require_str(line, "id")
        if lid in seen:
            raise ValueError(f"订单行标识重复：{lid}")
        seen.add(lid)
        sku = line.get("sku")
        if not isinstance(sku, str):
            raise ValueError("line.sku 必须是字符串")
        qty = line.get("qty")
        if type(qty) is not int or qty <= 0:
            raise ValueError("line.qty 必须是正整数")
        total_qty += qty
        parsed.append((lid, sku, qty))
    result = {}
    remainders = []
    allocated = 0
    for lid, sku, qty in parsed:
        numerator = total_fen * qty
        base, rem = divmod(numerator, total_qty)
        result[lid] = base
        allocated += base
        remainders.append((-rem, sku, lid))
    left = total_fen - allocated
    for _, _, lid in sorted(remainders)[:left]:
        result[lid] += 1
    return result
