#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从飞书既有单据构建库存事件，并消费既有已过账流水。

只读调用 posting.Client().list(table, fields)，不写飞书。
统一事件口径见 docs/试算/cli-方案.md。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import re

CST = timezone(timedelta(hours=8))
Q4 = Decimal("0.0001")
Q2 = Decimal("0.01")
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

AUTO_TYPES = {
    "期初库存", "采购入库", "盘盈", "销售出库", "盘亏", "损耗",
    "置换寄出", "调拨发出", "调拨到达",
}
EXPLICIT_TYPES = {"退货入库", "退货损坏", "仅退款", "成本调整"}
ALL_TYPES = AUTO_TYPES | EXPLICIT_TYPES
POSTED_STATUSES = {"已过账", "已完成"}

TABLE_FIELDS = {
    "商品": ["规格ID", "标准大货成本"],
    "仓库": ["仓库名"],
    "采购单": ["运费"],
    "采购明细": ["所属采购单", "货品", "数量", "单价", "到货数量", "到货日期", "到货仓库"],
    "订单": ["订单ID", "发货状态", "发货日期", "发货仓库", "支付时间", "整单包材分", "退货运费分"],
    "订单行": ["订单", "订单ID文本", "规格ID", "件数", "支付金额", "退款金额",
              "库存口径", "发货仓库覆盖", "成本单价快照", "行包材分",
              "批次商品成本", "退回商品成本", "核算状态", "批次明细", "损坏件数"],
    "库存调整": ["日期", "类型", "货品", "仓库", "数量", "单位成本"],
    "调拨单": ["日期", "货品", "数量", "调出仓库", "调入仓库", "状态", "到达日期"],
    "置换合作": ["寄出日期", "寄出商品", "数量", "发货仓库", "状态"],
    "包装成本标准": ["单价", "是否默认"],
    "月度经营": ["月份", "结账状态", "结账后调整"],
    "库存成本流水": ["事件编号", "事件内容", "过账结果", "批次明细", "核算状态",
                "业务类型", "写入状态", "来源单号", "过账序号"],
}


def text_value(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                if "text" in item:
                    parts.append(str(item.get("text") or ""))
                elif "name" in item:
                    parts.append(str(item.get("name") or ""))
                elif "value" in item:
                    parts.append(str(item.get("value") or ""))
                else:
                    parts.append(text_value(item))
            elif item is not None:
                parts.append(str(item))
        return "".join(parts).strip()
    if isinstance(value, dict):
        for key in ("text", "name", "value"):
            if key in value:
                return text_value(value.get(key))
    return str(value).strip()


def option(value):
    if isinstance(value, list):
        for item in value:
            found = option(item)
            if found:
                return found
        return ""
    if isinstance(value, dict):
        for key in ("value", "name", "text"):
            if key in value:
                found = option(value.get(key))
                if found:
                    return found
        return ""
    return text_value(value)


def link_id(value):
    if value is None:
        return ""
    if isinstance(value, list):
        for item in value:
            found = link_id(item)
            if found:
                return found
        return ""
    if isinstance(value, dict):
        for key in ("id", "record_id"):
            if value.get(key):
                return str(value[key])
        return ""
    return text_value(value)


def int_value(value, field="整数字段"):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field}必须是整数：{value!r}")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field}不是整数：{value!r}")
    if not number.is_finite() or number != number.to_integral_value():
        raise ValueError(f"{field}不是整数：{value!r}")
    return int(number)


def decimal_value(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"金额不是数字：{value!r}")
    s = str(value).strip().replace(",", "")
    if not s:
        return None
    try:
        number = Decimal(s)
    except (InvalidOperation, ValueError):
        raise ValueError(f"金额不是数字：{value!r}")
    if not number.is_finite():
        raise ValueError(f"金额不是有限数：{value!r}")
    return number


def money4(value):
    if value is None:
        return None
    return format(value.quantize(Q4, rounding=ROUND_HALF_UP), "f")


def money2(value):
    if value is None:
        value = Decimal("0")
    return format(value.quantize(Q2, rounding=ROUND_HALF_UP), "f")


def parse_feishu_time(value, field="时间"):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
        if seconds > 1e11:
            seconds /= 1000.0
        d = datetime.fromtimestamp(seconds, tz=CST)
        return d.strftime("%Y-%m-%d %H:%M:%S")
    s = str(value).strip()
    if not s:
        return None
    if TIME_RE.match(s):
        try:
            datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            raise ValueError(f"{field}格式不合法：{value!r}")
        return s
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        s = s + "T00:00:00+08:00"
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        raise ValueError(f"{field}格式不合法：{value!r}")
    if d.tzinfo is None:
        d = d.replace(tzinfo=CST)
    d = d.astimezone(CST)
    return d.strftime("%Y-%m-%d %H:%M:%S")


def validate_event_basics(event):
    if not isinstance(event, dict):
        raise ValueError("事件必须是 dict")
    eid = event.get("id")
    if not isinstance(eid, str) or not eid.strip():
        raise ValueError("事件缺少 id")
    t = event.get("time")
    if not isinstance(t, str) or not TIME_RE.match(t):
        raise ValueError(f"事件时间必须是 YYYY-MM-DD HH:MM:SS：{event.get('id')} -> {t!r}")
    try:
        datetime.strptime(t, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise ValueError(f"事件时间不合法：{eid} -> {t!r}")
    kind = event.get("type")
    if not isinstance(kind, str) or kind not in ALL_TYPES:
        raise ValueError(f"未知事件类型：{kind!r}")
    for field in ("sku", "warehouse", "to_warehouse", "ref", "batch", "line_id", "order_id"):
        value = event.get(field)
        if value is not None:
            if not isinstance(value, str):
                raise ValueError(f"{field} 必须是文本：{eid}")
    if not text_value(event.get("sku")):
        raise ValueError(f"事件缺少规格ID：{eid}")
    if not text_value(event.get("warehouse")):
        raise ValueError(f"事件缺少仓库名：{eid}")
    qty = event.get("qty")
    if isinstance(qty, bool) or not isinstance(qty, int):
        raise ValueError(f"数量必须是整数：{eid}")
    if kind == "仅退款":
        if qty < 0:
            raise ValueError(f"仅退款数量不能为负：{eid}")
    elif qty <= 0:
        raise ValueError(f"数量必须为正整数：{eid}")
    if kind in {"调拨发出", "调拨到达"}:
        if not text_value(event.get("to_warehouse")):
            raise ValueError(f"{kind}缺少目的仓：{eid}")
    if kind == "调拨到达" and not text_value(event.get("ref")):
        raise ValueError(f"调拨到达缺少原调出 ref：{eid}")
    for field in ("unit_cost", "standard_cost"):
        if event.get(field) is not None and event.get(field) != "":
            value = decimal_value(event.get(field))
            if value is None or value < 0:
                raise ValueError(f"{field}必须是非负十进制字符串：{eid}")
    for field in ("package_fen", "share_fen", "return_fen"):
        if event.get(field) is not None:
            val = int_value(event.get(field), field)
            if val is None or val < 0:
                raise ValueError(f"{field}必须是非负整数：{eid}")
    return event


def business_identity(event):
    kind = event.get("type")
    if kind in AUTO_TYPES:
        return ("auto", kind, event.get("id"))
    if kind in {"退货入库", "退货损坏", "仅退款"}:
        return ("return", kind, event.get("ref") or "", event.get("line_id") or "",
                event.get("batch") or "", event.get("qty"))
    if kind == "成本调整":
        return ("adjust", kind, event.get("ref") or "", event.get("batch") or "",
                event.get("qty"))
    return ("event", kind, event.get("id"))


def _json_loads_maybe(raw):
    if isinstance(raw, dict):
        return raw
    if raw is None or raw == "":
        return None
    return json.loads(raw)


def parse_posted_ledger(rows):
    """解析库存成本流水，只消费写入状态为已过账/已完成的记录。"""
    entries = []
    results = {}
    issues = []
    notices = []
    legacy = 0
    nonposted = 0
    seen_seqs = set()
    seen_ids = set()
    for idx, row in enumerate(rows or []):
        write_status = text_value(row.get("写入状态"))
        if write_status not in POSTED_STATUSES:
            if not write_status:
                legacy += 1
            else:
                nonposted += 1
            continue
        eid = text_value(row.get("事件编号"))
        try:
            event = _json_loads_maybe(row.get("事件内容"))
            validate_event_basics(event)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            issues.append(f"既有已过账流水事件内容无法解析（{eid or row.get('_record_id')}）：{exc}")
            continue
        if eid and eid != event.get("id"):
            issues.append(f"既有已过账流水事件编号与事件内容 id 不一致：{eid} / {event.get('id')}")
        eid = event.get("id")
        if eid in seen_ids:
            issues.append(f"既有已过账流水重复事件编号：{eid}")
        seen_ids.add(eid)

        stored_result = None
        try:
            stored_result = _json_loads_maybe(row.get("过账结果"))
        except (TypeError, json.JSONDecodeError) as exc:
            issues.append(f"既有已过账流水过账结果无法解析（{eid}）：{exc}")

        seq = None
        raw_seq = row.get("过账序号")
        if raw_seq is not None and raw_seq != "":
            try:
                seq = int_value(raw_seq, "过账序号")
            except ValueError as exc:
                issues.append(f"过账序号不合法（{eid}）：{exc}")
        if seq is None:
            issues.append(f"既有已过账流水缺少整数过账序号，禁止预演/过账：{eid}，原位置 {idx}")
            sort_key = (1, idx)
        else:
            if seq in seen_seqs:
                issues.append(f"既有已过账流水重复过账序号：{seq}（{eid}）")
            seen_seqs.add(seq)
            sort_key = (0, seq)

        entry = {
            "event": event,
            "stored_result": stored_result,
            "seq": seq,
            "sort_key": sort_key,
            "raw_index": idx,
            "record_id": row.get("_record_id"),
        }
        entries.append(entry)
        if stored_result is not None:
            results[eid] = stored_result

    entries.sort(key=lambda x: x["sort_key"])
    return {
        "entries": entries,
        "events": [e["event"] for e in entries],
        "results_by_id": results,
        "issues": issues,
        "notices": notices,
        "legacy_rows": legacy,
        "nonposted_rows": nonposted,
    }


def _add_issue(issues, message):
    if message not in issues:
        issues.append(message)


def _sku_from_product_link(product_rid, sku_by_product, context, issues):
    if not product_rid:
        _add_issue(issues, f"{context} 缺少商品链接")
        return None
    sku = sku_by_product.get(product_rid)
    if not sku:
        _add_issue(issues, f"{context} 商品记录不存在或缺少规格ID：{product_rid}")
        return None
    return sku


def _warehouse_from_link(rid, warehouses, context, issues):
    if not rid:
        _add_issue(issues, f"{context} 缺少仓库")
        return None
    name = warehouses.get(rid)
    if not name:
        _add_issue(issues, f"{context} 仓库记录不存在或缺少仓库名：{rid}")
        return None
    return name


def _standard_cost_text(sku, standard_by_sku):
    value = standard_by_sku.get(sku)
    return money4(value) if value is not None else None


def _default_package_fen(pkg_rows, issues):
    total = Decimal("0")
    found = False
    for row in pkg_rows:
        if option(row.get("是否默认")) == "是":
            unit = decimal_value(row.get("单价"))
            if unit is None:
                _add_issue(issues, "包装成本标准默认项缺少单价")
                continue
            found = True
            total += unit * Decimal("100")
    if not found:
        return None
    return int(total.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def build_events(client, extra_events=None, fifo_module=None):
    """读取既有单据与流水，返回可重放的事件序列和只读核对信息。"""
    if fifo_module is None:
        import fifo as fifo_module

    raw = {}
    for table, fields in TABLE_FIELDS.items():
        raw[table] = client.list(table, fields)
    extra_events = list(extra_events or [])

    issues = []
    notices = []

    # 基础映射
    sku_by_product = {}
    standard_by_sku = {}
    for row in raw["商品"]:
        rid = text_value(row.get("_record_id"))
        sku = text_value(row.get("规格ID"))
        if rid and sku:
            sku_by_product[rid] = sku
        if sku:
            standard_by_sku[sku] = decimal_value(row.get("标准大货成本"))
    warehouses = {}
    for row in raw["仓库"]:
        rid = text_value(row.get("_record_id"))
        name = text_value(row.get("仓库名"))
        if rid and name:
            warehouses[rid] = name
    orders_by_record = {text_value(r.get("_record_id")): r for r in raw["订单"] if r.get("_record_id")}
    orders_by_id = {}
    order_pay_month_by_id = {}
    order_pay_month_by_record = {}
    for row in raw["订单"]:
        oid = text_value(row.get("订单ID"))
        if oid:
            orders_by_id[oid] = row
        pay_month = None
        try:
            pay_time = parse_feishu_time(row.get("支付时间"), "订单支付时间")
            if pay_time:
                pay_month = pay_time[:7]
        except ValueError:
            pay_month = None
        rid = text_value(row.get("_record_id"))
        if oid:
            order_pay_month_by_id[oid] = pay_month
        if rid:
            order_pay_month_by_record[rid] = pay_month
    months = {}
    for row in raw["月度经营"]:
        month = text_value(row.get("月份"))
        if month:
            months[month] = option(row.get("结账状态"))

    default_pkg_fen = _default_package_fen(raw["包装成本标准"], issues)

    ledger = parse_posted_ledger(raw["库存成本流水"])
    issues.extend(ledger["issues"])
    notices.extend(ledger["notices"])
    existing_events = ledger["events"]
    existing_ids = {e["id"] for e in existing_events}
    existing_identity = {}
    for entry in ledger["entries"]:
        key = business_identity(entry["event"])
        if key in existing_identity:
            _add_issue(issues, f"既有已过账流水业务身份重复：{entry['event'].get('id')}")
        else:
            existing_identity[key] = entry["event"]

    new_candidates = []
    new_ids = set()
    new_identity = {}

    def is_posted_auto(kind, rid):
        return ("auto", kind, f"{kind}:{rid}") in existing_identity

    def add_candidate(event):
        validate_event_basics(event)
        key = business_identity(event)
        if event["id"] in existing_ids:
            _add_issue(issues, f"新事件与既有已过账事件编号相同但业务身份不同：{event['id']}")
            return False
        if event["id"] in new_ids:
            raise ValueError(f"自动构建出现重复事件编号：{event['id']}")
        new_candidates.append(event)
        new_ids.add(event["id"])
        new_identity[key] = event
        return True

    # 采购入库（含采购单运费按明细总数量分摊）
    purchase_total_qty = defaultdict(int)
    for row in raw["采购明细"]:
        po_rid = link_id(row.get("所属采购单"))
        qty = int_value(row.get("数量"), "采购明细.数量")
        if po_rid and qty and qty > 0:
            purchase_total_qty[po_rid] += qty
    purchase_freight = {}
    for row in raw["采购单"]:
        rid = text_value(row.get("_record_id"))
        freight = decimal_value(row.get("运费"))
        purchase_freight[rid] = freight if freight is not None else Decimal("0")

    for row in raw["采购明细"]:
        rid = text_value(row.get("_record_id"))
        if rid and is_posted_auto("采购入库", rid):
            existing_ev = existing_identity.get(("auto", "采购入库", f"采购入库:{rid}"), {})
            posted_qty = int(existing_ev.get("qty", 0) or 0)
            arrived_now = int_value(row.get("到货数量"), "到货数量")
            if arrived_now is not None and arrived_now > posted_qty:
                _add_issue(
                    issues,
                    f"采购明细 {rid} 到货数量已由已过账 {posted_qty} 增至 {arrived_now}，"
                    "直接跳过会少记库存；后续到货请另列新采购明细入账")
            elif arrived_now is not None and arrived_now != posted_qty:
                _add_issue(
                    issues,
                    f"采购明细 {rid} 已过账到货数量 {posted_qty} 与当前到货数量 {arrived_now} 不一致，"
                    "请核对，勿静默覆盖")
            elif arrived_now is None:
                _add_issue(issues, f"采购明细 {rid} 已过账但当前到货数量为空，请核对")
            continue
        context = f"采购明细 {rid or '?'}"
        arrived = int_value(row.get("到货数量"), "到货数量")
        if arrived is None or arrived <= 0:
            continue
        if not rid:
            _add_issue(issues, "采购明细缺少 _record_id，无法生成事件编号")
            continue
        sku = _sku_from_product_link(link_id(row.get("货品")), sku_by_product, context, issues)
        warehouse = _warehouse_from_link(link_id(row.get("到货仓库")), warehouses, context, issues)
        try:
            t = parse_feishu_time(row.get("到货日期"), f"{context}.到货日期")
        except ValueError as exc:
            _add_issue(issues, str(exc))
            t = None
        if not t:
            _add_issue(issues, f"{context} 已到货但缺少到货日期，无法生成采购入库")
            continue
        if not (sku and warehouse):
            continue
        price = decimal_value(row.get("单价"))
        unit = None
        if price is not None:
            po_rid = link_id(row.get("所属采购单"))
            if not po_rid or po_rid not in purchase_freight:
                _add_issue(issues, f"{context} 缺少所属采购单，无法分摊运费")
                continue
            total_qty = purchase_total_qty.get(po_rid, 0)
            if total_qty <= 0:
                _add_issue(issues, f"{context} 所属采购单总数量不为正，无法分摊运费")
                continue
            unit = price + purchase_freight[po_rid] / Decimal(total_qty)
        ev = {
            "id": f"采购入库:{rid}", "time": t, "type": "采购入库",
            "sku": sku, "warehouse": warehouse, "qty": arrived,
        }
        if unit is not None:
            ev["unit_cost"] = money4(unit)
        std = _standard_cost_text(sku, standard_by_sku)
        if std is not None:
            ev["standard_cost"] = std
        add_candidate(ev)

    # 库存调整：期初库存 / 盘盈 / 盘亏 / 损耗
    for row in raw["库存调整"]:
        rid = text_value(row.get("_record_id"))
        kind = option(row.get("类型"))
        if kind not in {"期初库存", "盘盈", "盘亏", "损耗"}:
            if kind:
                _add_issue(issues, f"库存调整 {rid} 类型无法识别：{kind}")
            continue
        context = f"库存调整 {rid or '?'}"
        if not rid:
            _add_issue(issues, "库存调整缺少 _record_id，无法生成事件编号")
            continue
        if is_posted_auto(kind, rid):
            continue
        qty = int_value(row.get("数量"), "库存调整.数量")
        if qty is None or qty <= 0:
            _add_issue(issues, f"{context} 数量必须为正整数")
            continue
        sku = _sku_from_product_link(link_id(row.get("货品")), sku_by_product, context, issues)
        warehouse = _warehouse_from_link(link_id(row.get("仓库")), warehouses, context, issues)
        try:
            t = parse_feishu_time(row.get("日期"), f"{context}.日期")
        except ValueError as exc:
            _add_issue(issues, str(exc))
            t = None
        if not t:
            _add_issue(issues, f"{context} 缺少日期，无法生成库存调整事件")
            continue
        if not (sku and warehouse):
            continue
        ev = {"id": f"{kind}:{rid}", "time": t, "type": kind,
              "sku": sku, "warehouse": warehouse, "qty": qty}
        unit = decimal_value(row.get("单位成本"))
        if unit is not None:
            ev["unit_cost"] = money4(unit)
        std = _standard_cost_text(sku, standard_by_sku)
        if std is not None:
            ev["standard_cost"] = std
        add_candidate(ev)

    # 销售出库：只构建库存口径=计入库存且已发货/已签收的订单行
    order_lines_by_order = defaultdict(list)
    line_meta = {}
    order_net_totals = defaultdict(Decimal)
    missing_price_rows = {}
    for line in raw["订单行"]:
        line_rid = text_value(line.get("_record_id"))
        order_rid = link_id(line.get("订单"))
        order_id = text_value(line.get("订单ID文本"))
        if not order_rid and order_id in orders_by_id:
            order_rid = text_value(orders_by_id[order_id].get("_record_id"))
        if not order_id and order_rid in orders_by_record:
            order_id = text_value(orders_by_record[order_rid].get("订单ID"))
        sku = text_value(line.get("规格ID")) or sku_by_product.get(link_id(line.get("商品")), "")
        payment = decimal_value(line.get("支付金额")) or Decimal("0")
        refund = decimal_value(line.get("退款金额")) or Decimal("0")
        net = payment - refund
        if order_id:
            order_net_totals[order_id] += net
        pay_month = order_pay_month_by_id.get(order_id) if order_id else None
        if pay_month is None and order_rid:
            pay_month = order_pay_month_by_record.get(order_rid)
        meta = {
            "order_id": order_id,
            "line_id": line_rid,
            "qty": int_value(line.get("件数"), "订单行.件数") or 0,
            "net": net,
            "sku": sku,
            "order_rid": order_rid,
            "pay_month": pay_month,
        }
        if line_rid:
            line_meta[line_rid] = meta
        if order_rid:
            order_lines_by_order[order_rid].append((line, meta))

        order_row = orders_by_record.get(order_rid, {})
        order_status = option(order_row.get("发货状态"))
        snapshot = decimal_value(line.get("成本单价快照"))
        frozen_cost = decimal_value(line.get("批次商品成本"))
        std = standard_by_sku.get(sku) if sku else None
        is_historical = option(line.get("库存口径")) == "历史不出库"
        meta["is_historical"] = is_historical
        sale_eid = f"销售出库:{line_rid}" if line_rid else ""
        posted_result = ledger["results_by_id"].get(sale_eid) if sale_eid in existing_ids else None
        posted_known_cost = (
            sale_eid in existing_ids
            and isinstance(posted_result, dict)
            and posted_result.get("status") != "成本待补"
            and posted_result.get("amount") is not None
        )
        # 历史快照空成本不能因为商品后来补了新价格而消失；新行看自身成本/补价
        cost_known = snapshot is not None or frozen_cost is not None
        if not is_historical:
            cost_known = cost_known or std is not None
        cost_known = cost_known or posted_known_cost
        if order_status in {"已发货", "已签收"} and not cost_known:
            missing_price_rows[line_rid] = {
                "order_id": order_id, "line_id": line_rid,
                "qty": meta["qty"], "net": net,
                "pay_month": pay_month, "is_historical": is_historical,
            }

    for order_rid, pairs in order_lines_by_order.items():
        order_row = orders_by_record.get(order_rid)
        if not order_row:
            _add_issue(issues, f"订单行关联订单不存在：{order_rid}")
            continue
        candidate_lids = [meta["line_id"] for _line, meta in pairs
                          if meta["line_id"] and option(_line.get("库存口径")) == "计入库存"]
        if candidate_lids and all(is_posted_auto("销售出库", lid) for lid in candidate_lids):
            continue
        order_status = option(order_row.get("发货状态"))
        if order_status not in {"已发货", "已签收"}:
            continue

        eligible = []
        for line, meta in pairs:
            line_rid = meta["line_id"]
            calendar = option(line.get("库存口径"))
            if calendar == "历史不出库":
                continue
            if calendar != "计入库存":
                _add_issue(issues, f"订单行 {line_rid} 库存口径为空或无法识别：{calendar!r}")
                continue
            if not line_rid:
                _add_issue(issues, "订单行缺少 _record_id，无法作为 line_id")
                continue
            if not meta["sku"]:
                _add_issue(issues, f"订单行 {line_rid} 缺少规格ID")
                continue
            qty = meta["qty"]
            if qty <= 0:
                _add_issue(issues, f"订单行 {line_rid} 件数必须为正整数")
                continue
            eligible.append((line, meta, qty, meta["sku"],
                             is_posted_auto("销售出库", line_rid)))
        if not eligible:
            continue
        if all(item[4] for item in eligible):
            continue
        try:
            ship_time = parse_feishu_time(order_row.get("发货日期"), f"订单 {order_rid}.发货日期")
        except ValueError as exc:
            _add_issue(issues, str(exc))
            ship_time = None
        if not ship_time:
            _add_issue(issues, f"订单 {order_rid} 已发货但缺少发货日期")
            continue
        order_id = text_value(order_row.get("订单ID"))

        package_fen = int_value(order_row.get("整单包材分"), "订单.整单包材分")
        if package_fen is None:
            package_fen = default_pkg_fen
        if package_fen is None or package_fen < 0:
            _add_issue(issues, f"订单 {order_id or order_rid} 缺少整单包材分且无默认包装标准")
            continue

        lines_for_alloc = [{"id": m["line_id"], "sku": sku, "qty": qty}
                           for _, m, qty, sku, _ in eligible]
        allocated = None
        existing_shares = {}
        missing_share = False
        for line, meta, qty, sku, posted in eligible:
            share = int_value(line.get("行包材分"), "订单行.行包材分")
            if share is None:
                missing_share = True
            else:
                existing_shares[meta["line_id"]] = share
        if missing_share:
            allocated = fifo_module.allocate(lines_for_alloc, total_fen=package_fen)
        shares = {}
        for line, meta, qty, sku, posted in eligible:
            lid = meta["line_id"]
            if lid in existing_shares:
                if allocated is not None and not posted and existing_shares[lid] != allocated.get(lid):
                    _add_issue(issues, f"订单行 {lid} 已冻结行包材分与新分摊不一致，不重算")
                    shares = None
                    break
                shares[lid] = existing_shares[lid]
            else:
                shares[lid] = allocated.get(lid) if allocated else None
        if shares is None:
            continue
        if sum(shares.values()) != package_fen:
            _add_issue(issues, f"订单 {order_id or order_rid} 行包材分合计与整单包材分不一致")
            continue

        for line, meta, qty, sku, posted in eligible:
            if posted:
                continue
            lid = meta["line_id"]
            wh_override = link_id(line.get("发货仓库覆盖"))
            warehouse = _warehouse_from_link(
                wh_override or link_id(order_row.get("发货仓库")),
                warehouses, f"订单行 {lid}", issues)
            if not warehouse:
                continue
            ev = {
                "id": f"销售出库:{lid}", "time": ship_time, "type": "销售出库",
                "sku": sku, "warehouse": warehouse, "qty": qty,
                "order_id": order_id, "line_id": lid,
                "package_fen": package_fen, "share_fen": shares[lid],
            }
            std = _standard_cost_text(sku, standard_by_sku)
            if std is not None:
                ev["standard_cost"] = std
            add_candidate(ev)

    # 调拨：发出与到达，两事件 warehouse=原仓，to_warehouse=目的仓，到达 ref 指向发出
    for row in raw["调拨单"]:
        rid = text_value(row.get("_record_id"))
        status = option(row.get("状态"))
        if status == "取消":
            continue
        context = f"调拨单 {rid or '?'}"
        if not rid:
            _add_issue(issues, "调拨单缺少 _record_id，无法生成事件编号")
            continue
        both_posted = (is_posted_auto("调拨发出", rid)
                       and (status != "已到" or is_posted_auto("调拨到达", rid)))
        if both_posted:
            continue
        if status not in {"在途", "已到"}:
            _add_issue(issues, f"{context} 状态无法识别：{status!r}")
            continue
        qty = int_value(row.get("数量"), "调拨单.数量")
        if qty is None or qty <= 0:
            _add_issue(issues, f"{context} 数量必须为正整数")
            continue
        sku = _sku_from_product_link(link_id(row.get("货品")), sku_by_product, context, issues)
        out_wh = _warehouse_from_link(link_id(row.get("调出仓库")), warehouses, context, issues)
        in_wh = _warehouse_from_link(link_id(row.get("调入仓库")), warehouses, context, issues)
        try:
            t = parse_feishu_time(row.get("日期"), f"{context}.日期")
        except ValueError as exc:
            _add_issue(issues, str(exc))
            t = None
        if not t:
            _add_issue(issues, f"{context} 缺少日期，无法生成调拨事件")
            continue
        if not (sku and out_wh and in_wh):
            continue
        out_id = f"调拨发出:{rid}"
        std = _standard_cost_text(sku, standard_by_sku)
        if not is_posted_auto("调拨发出", rid):
            out_ev = {
                "id": out_id, "time": t, "type": "调拨发出", "sku": sku,
                "warehouse": out_wh, "to_warehouse": in_wh, "qty": qty,
            }
            if std is not None:
                out_ev["standard_cost"] = std
            add_candidate(out_ev)
        if status == "已到":
            if is_posted_auto("调拨到达", rid):
                continue
            try:
                arrival = parse_feishu_time(row.get("到达日期"), f"{context}.到达日期")
            except ValueError as exc:
                _add_issue(issues, str(exc))
                arrival = None
            if not arrival:
                _add_issue(issues, f"{context} 状态已到但缺少到达日期")
                continue
            arr_ev = {
                "id": f"调拨到达:{rid}", "time": arrival, "type": "调拨到达",
                "sku": sku, "warehouse": out_wh, "to_warehouse": in_wh,
                "qty": qty, "ref": out_id,
            }
            if std is not None:
                arr_ev["standard_cost"] = std
            add_candidate(arr_ev)

    # 置换寄出
    for row in raw["置换合作"]:
        rid = text_value(row.get("_record_id"))
        status = option(row.get("状态"))
        if status == "待寄出":
            continue
        if (not status and not row.get("寄出日期") and not row.get("数量")
                and not link_id(row.get("寄出商品"))):
            continue
        if rid and is_posted_auto("置换寄出", rid):
            continue
        context = f"置换合作 {rid or '?'}"
        try:
            t = parse_feishu_time(row.get("寄出日期"), f"{context}.寄出日期")
        except ValueError as exc:
            _add_issue(issues, str(exc))
            t = None
        if not t:
            _add_issue(issues, f"{context} 缺少寄出日期，无法生成置换寄出事件")
            continue
        if not rid:
            _add_issue(issues, "置换合作缺少 _record_id，无法生成事件编号")
            continue
        qty = int_value(row.get("数量"), "置换合作.数量")
        if qty is None or qty <= 0:
            _add_issue(issues, f"{context} 数量必须为正整数")
            continue
        sku = _sku_from_product_link(link_id(row.get("寄出商品")), sku_by_product, context, issues)
        warehouse = _warehouse_from_link(link_id(row.get("发货仓库")), warehouses, context, issues)
        if not (sku and warehouse):
            continue
        ev = {
            "id": f"置换寄出:{rid}", "time": t, "type": "置换寄出",
            "sku": sku, "warehouse": warehouse, "qty": qty,
        }
        std = _standard_cost_text(sku, standard_by_sku)
        if std is not None:
            ev["standard_cost"] = std
        add_candidate(ev)

    # 显式售后与补价事件
    known_events_by_id = {e["id"]: e for e in existing_events}
    for e in new_candidates:
        known_events_by_id[e["id"]] = e

    for idx, event in enumerate(extra_events):
        if not isinstance(event, dict):
            raise ValueError(f"附加事件第 {idx + 1} 条不是对象")
        event = dict(event)
        validate_event_basics(event)
        kind = event["type"]
        if kind not in EXPLICIT_TYPES:
            raise ValueError(f"附加事件只允许售后与补价类型，收到：{kind}")
        eid = event["id"]
        key = business_identity(event)
        if key in existing_identity:
            # 已入账业务身份：消费既有冻结流水，不重复追加
            continue
        if eid in existing_ids:
            raise ValueError(f"附加事件与既有已过账事件编号冲突：{eid}")
        if eid in known_events_by_id or key in new_identity:
            raise ValueError(f"附加事件重复事件编号或业务身份：{eid}")

        if kind in {"退货入库", "退货损坏", "仅退款"}:
            cap = {"退货入库": "退货入库", "退货损坏": "退货损坏", "仅退款": "仅退款"}[kind]
            for req in ("ref", "order_id", "line_id"):
                if not text_value(event.get(req)):
                    raise ValueError(f"{cap}缺少 {req}：{eid}")
            ref_event = known_events_by_id.get(event["ref"])
            if ref_event is None:
                raise ValueError(f"{cap}引用的原销售出库不存在：{event['ref']}")
            if ref_event.get("type") != "销售出库":
                raise ValueError(f"{cap}的 ref 必须指向销售出库：{event['ref']}")
            if kind == "退货入库" and not text_value(event.get("batch")):
                stored = ledger["results_by_id"].get(event["ref"])
                lots = stored.get("lots") if isinstance(stored, dict) else None
                orig_qty = int(ref_event.get("qty", 0) or 0)
                if (isinstance(lots, list) and len(lots) > 1
                        and int(event.get("qty", 0)) < orig_qty):
                    raise ValueError(f"原销售出库跨 {len(lots)} 个批次，部分退货必须指定 batch：{eid}")
        else:
            if event.get("confirmed") is not True:
                raise ValueError(f"成本调整未取得明确确认 confirmed=true：{eid}")
            if not isinstance(event.get("reason"), str) or not event["reason"].strip():
                raise ValueError(f"成本调整缺少原因 reason：{eid}")
            if not isinstance(event.get("closed"), bool):
                raise ValueError(f"成本调整缺少布尔 closed：{eid}")
            for req in ("ref", "batch"):
                if not text_value(event.get(req)):
                    raise ValueError(f"成本调整缺少 {req}：{eid}")
            ref_event = known_events_by_id.get(event["ref"])
            if ref_event is None or ref_event.get("type") != "销售出库":
                raise ValueError(f"成本调整的 ref 必须指向存在的销售出库：{event['ref']}")
            orig_order_id = ref_event.get("order_id")
            orig_order = orders_by_id.get(orig_order_id) if orig_order_id else None
            if not orig_order:
                raise ValueError(f"成本调整原订单不存在，无法核对支付月份：{orig_order_id!r}")
            try:
                pay_time = parse_feishu_time(orig_order.get("支付时间"), "订单支付时间")
            except ValueError as exc:
                raise ValueError(f"成本调整原订单支付时间无法解析：{exc}") from None
            if not pay_time:
                raise ValueError("成本调整原订单缺少支付时间，无法核对结账月份")
            original_month = pay_time[:7]
            orig_status = months.get(original_month)
            if orig_status not in {"已结账", "未结账"}:
                raise ValueError(
                    f"成本调整原订单支付月份 {original_month} 结账状态为空或不确定，不得调整")
            event_month = event["time"][:7]
            if event["closed"]:
                if orig_status != "已结账":
                    raise ValueError(
                        f"成本调整 closed=true 但原订单支付月份 {original_month} 不是已结账")
                if event_month == original_month:
                    raise ValueError("已结账成本调整事件当月必须不同于原结账月")
                if months.get(event_month) != "未结账":
                    raise ValueError("已结账成本调整事件当月必须明确为未结账")
            else:
                if orig_status != "未结账":
                    raise ValueError(
                        f"成本调整 closed=false 但原订单支付月份 {original_month} 不是未结账")
                if months.get(event_month) == "已结账":
                    raise ValueError("成本调整事件当月已结账")

        new_candidates.append(event)
        new_ids.add(eid)
        new_identity[key] = event
        known_events_by_id[eid] = event

    # 新事件按时间稳定排序，同一秒保留输入顺序；禁止回插到已过账事件之前改旧结果
    new_sorted = [e for _, e in sorted(enumerate(new_candidates), key=lambda x: (x[1]["time"], x[0]))]
    if existing_events and new_sorted and new_sorted[0]["time"] < existing_events[-1]["time"]:
        raise ValueError(
            f"禁止回插已过账时间之前的事件：{new_sorted[0]['id']} "
            f"({new_sorted[0]['time']}) < {existing_events[-1]['id']} ({existing_events[-1]['time']})")

    combined = existing_events + new_sorted
    adjustment_qty_by_ref = defaultdict(int)
    for ev in combined:
        if isinstance(ev, dict) and ev.get("type") == "成本调整" and ev.get("ref"):
            adjustment_qty_by_ref[ev["ref"]] += int(ev.get("qty", 0) or 0)
    return {
        "events": combined,
        "adjustment_qty_by_ref": adjustment_qty_by_ref,
        "order_pay_month_by_id": order_pay_month_by_id,
        "order_pay_month_by_record": order_pay_month_by_record,
        "existing_events": existing_events,
        "new_events": new_sorted,
        "existing_posted": len(existing_events),
        "posted_entries": ledger["entries"],
        "posted_results": ledger["results_by_id"],
        "issues": issues,
        "notices": notices,
        "legacy_rows": ledger["legacy_rows"],
        "nonposted_rows": ledger["nonposted_rows"],
        "missing_price_rows": missing_price_rows,
        "line_meta": line_meta,
        "order_net_totals": order_net_totals,
        "raw_tables": raw,
    }


def missing_price_report(built, results=None):
    """缺价报表：按订单支付月/真实重放结果/补价覆盖情况计算，分列不相加。"""
    rows = {k: dict(v) for k, v in (built.get("missing_price_rows") or {}).items()}
    line_meta = built.get("line_meta") or {}
    if isinstance(results, dict):
        if isinstance(results.get("id"), str):
            result_list = [results]
        else:
            result_list = [v for v in results.values() if isinstance(v, dict)]
    elif results is None:
        result_list = []
    else:
        result_list = [r for r in results if isinstance(r, dict)]
    result_by_id = {}
    for key, value in (built.get("posted_results") or {}).items():
        if isinstance(value, dict):
            result_by_id[key] = value
    for row in result_list:
        if row.get("id"):
            result_by_id[row["id"]] = row

    for row in result_by_id.values():
        if row.get("status") == "成本待补":
            lid = row.get("line_id")
            if lid and lid not in rows:
                meta = line_meta.get(lid, {})
                rows[lid] = {
                    "order_id": row.get("order_id") or meta.get("order_id") or "",
                    "line_id": lid,
                    "qty": row.get("qty") or meta.get("qty") or 0,
                    "net": meta.get("net", Decimal("0")),
                    "pay_month": meta.get("pay_month"),
                    "is_historical": meta.get("is_historical"),
                }

    events_by_id = {
        e.get("id"): e for e in (built.get("events") or [])
        if isinstance(e, dict) and e.get("id")
    }
    adj_qty = built.get("adjustment_qty_by_ref")
    if adj_qty is None:
        adj_qty = defaultdict(int)
        for ev in events_by_id.values():
            if ev.get("type") == "成本调整" and ev.get("ref"):
                try:
                    adj_qty[ev["ref"]] += int(ev.get("qty", 0) or 0)
                except (TypeError, ValueError):
                    pass

    until = built.get("_until")
    filtered = {}
    for lid, item in rows.items():
        meta = line_meta.get(lid, {})
        pay_month = item.get("pay_month") or meta.get("pay_month")
        if until is not None and (not pay_month or pay_month > until):
            continue
        sale_eid = f"销售出库:{lid}" if lid else ""
        sale_event = events_by_id.get(sale_eid, {})
        sale_res = result_by_id.get(sale_eid)
        if isinstance(sale_res, dict):
            status = sale_res.get("status")
            amount = sale_res.get("amount")
            # 新销售虽无标准价，但 FIFO 实际批次有价/暂估有价，不报缺价
            if status in {"已过账", "暂估"} and amount is not None:
                continue
            if status not in {"成本待补", "待核对", None} and amount is not None:
                continue
        adjusted = int(adj_qty.get(sale_eid, 0) or 0) if sale_eid else 0
        if adjusted > 0:
            gap = None
            if isinstance(sale_res, dict) and sale_res.get("gap_qty") is not None:
                try:
                    gap = int(sale_res["gap_qty"])
                except (TypeError, ValueError):
                    gap = None
            if gap is None:
                gap = int(sale_event.get("qty", 0) or 0)
            if gap <= 0:
                gap = int(item.get("qty") or 0)
            # 完整补价覆盖全部缺口不再重报；部分补价仍保留
            if gap > 0 and adjusted >= gap:
                continue
        filtered[lid] = item
    rows = filtered

    order_ids = set()
    missing_net = Decimal("0")
    qty_total = 0
    for item in rows.values():
        if item.get("order_id"):
            order_ids.add(item["order_id"])
        qty_total += int(item.get("qty") or 0)
        missing_net += item.get("net") or Decimal("0")
    order_net_totals = built.get("order_net_totals") or {}
    pay_month_map = built.get("order_pay_month_by_id") or {}
    related_net = Decimal("0")
    for oid in order_ids:
        if until is not None and pay_month_map:
            pm = pay_month_map.get(oid)
            if pm and pm > until:
                continue
        related_net += order_net_totals.get(oid, Decimal("0"))
    return {
        "orders": len(order_ids),
        "lines": len(rows),
        "qty": qty_total,
        "missing_net": money2(missing_net),
        "related_order_net": money2(related_net),
        "profit_incomplete": bool(rows),
    }


def missing_price_inquiry(report):
    """预演/对账时主动向操作人询问缺进价。"""
    if not report or not report.get("lines"):
        return "当前未发现缺进价。"
    return (
        f"发现缺进价 {report.get('orders', 0)} 单、{report.get('lines', 0)} 行、"
        f"{report.get('qty', 0)} 件；缺价商品净额 {report.get('missing_net', '0.00')} 元，"
        f"相关整单净额 {report.get('related_order_net', '0.00')} 元"
        "（分列不相加，利润不完整）。请向操作人询问进价：已知进价请明确确认后补价；"
        "未知则维持成本待补，不按 0 计利润。"
    )


def present_adjustments(built, adjustments):
    """展示 posting.plan 实际返回的 adjustments；before/after/impact 等不复算。"""
    raw = built.get("raw_tables") or {}
    events = built.get("events") or []
    event_by_id = {e.get("id"): e for e in events if isinstance(e, dict) and e.get("id")}
    months_by_month = {text_value(r.get("月份")): r for r in raw.get("月度经营", [])}
    out = []
    for adj in adjustments or []:
        if not isinstance(adj, dict):
            continue
        eid = adj.get("event_id")
        ev = event_by_id.get(eid, {})
        ref = adj.get("ref") or ev.get("ref")
        orig = event_by_id.get(ref, {})
        original_month = adj.get("original_month")
        month = adj.get("month")
        orig_month_row = months_by_month.get(original_month, {})
        adj_month_row = months_by_month.get(month, {})
        before = adj.get("before")
        after = adj.get("after")
        impact = adj.get("impact")
        closed = adj.get("closed")
        orig_status = option(orig_month_row.get("结账状态"))
        adj_status = option(adj_month_row.get("结账状态"))
        if closed:
            caliber = f"已结账：before/after 为调整月 {month} 月度经营.结账后调整累计额（调整前/调整后），非原单成本"
            before_after = {
                "口径": "调整月结账后调整累计",
                "说明": "已结账只记差额，before/after 是调整月累计额，不是原单成本",
                "调整前": before,
                "调整后": after,
                "补价前": before,
                "补价后": after,
            }
        else:
            caliber = "未结账：before/after 为原订单行商品成本调整前/调整后"
            before_after = {
                "口径": "原订单行商品成本",
                "说明": "未结账修正原订单行成本",
                "调整前": before,
                "调整后": after,
                "补价前": before,
                "补价后": after,
            }
        profit_change = None
        if impact is not None:
            try:
                profit_change = money4(-Decimal(str(impact)))
            except (InvalidOperation, ValueError):
                profit_change = None
        out.append({
            "事件编号": eid,
            "订单ID": orig.get("order_id") or ev.get("order_id") or "",
            "订单行": orig.get("line_id") or ev.get("line_id") or "",
            "规格ID": ev.get("sku") or orig.get("sku"),
            "数量": ev.get("qty", orig.get("qty")),
            "采购批": ev.get("batch") or "",
            "原月": original_month,
            "调整月": month,
            "结账状态": orig_status,
            "原月结账状态": orig_status,
            "调整月结账状态": adj_status,
            "original_month": original_month,
            "month": month,
            "closed": closed,
            "before": before,
            "after": after,
            "impact": impact,
            "fifo_delta": adj.get("fifo_delta"),
            "known_part": adj.get("known_part"),
            "口径": caliber,
            "补价前后": before_after,
            "利润变化": profit_change,
        })
    return out
