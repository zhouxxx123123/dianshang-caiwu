#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""售后脚本：仅退款、完好退货、退货损坏、退货运费、换货退回、未发货取消。

只调用同目录 post_io.py / posting.py / fifo.py；默认只预演，按本次摘要确认才写入。
不修改历史订单、不自动补发换货、不自动回填成本。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import 摸底联动  # noqa: E402

ACTIONS = frozenset({
    "仅退款", "退货入库", "退货损坏", "退货运费", "换货退回", "取消未发货",
})

ALLOWED_KEYS = {
    "仅退款": {"订单ID", "订单行", "时间", "件数", "退款金额", "售后编号"},
    "退货入库": {"订单ID", "订单行", "时间", "件数", "退款件数", "退款金额", "仓库", "批次", "售后编号"},
    "退货损坏": {"订单ID", "订单行", "时间", "件数", "退款件数", "退款金额", "仓库", "批次", "售后编号"},
    "退货运费": {"订单ID", "订单行", "时间", "退货运费", "售后编号"},
    "换货退回": {"订单ID", "订单行", "时间", "件数", "仓库", "批次", "售后编号"},
    "取消未发货": {"订单ID", "时间"},
}

ORDER_FIELDS = [
    "订单ID", "支付时间", "发货状态", "售后状态", "发货仓库", "发货日期",
    "快递单号", "运费", "平台佣金", "支付手续费", "整单包材分", "退货运费分",
    "导入批次",
]
LINE_FIELDS = [
    "订单", "订单ID文本", "规格ID", "规格名称", "商品", "件数", "支付金额",
    "支付时间", "库存口径", "导入批次", "成本单价快照", "包装成本快照",
    "批次商品成本", "批次明细", "行包材分", "退款件数", "退款金额",
    "退货入库件数", "退回商品成本", "损坏件数", "退货仓库", "发货仓库覆盖",
    "核算状态",
]
FLOW_FIELDS = [
    "事件编号", "事件内容", "过账结果", "批次明细", "核算状态", "业务类型",
    "写入状态", "过账序号", "类型", "来源类型", "来源单号", "数量", "金额",
    "商品", "仓库", "过账时间", "备注",
]
MONTHLY_FIELDS = ["月份", "结账状态"]
WAREHOUSE_FIELDS = ["仓库名"]

COMPLETED_STATES = {"已过账", "已写入", "已写", "完成"}
ROLLED_STATES = {"已回滚"}
FAILED_STATES = {"写入中", "待修复", "失败"}
RETURN_TYPES = {"退货入库", "退货损坏", "仅退款"}
MONEY_Q = Decimal("0.01")
CST = timezone(timedelta(hours=8))
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2})?$")

USAGE = """用法:
  python3 -IB scripts/售后.py <动作> --数据 <路径或-> [--dry-run | --确认 <本次摘要>]

动作:
  仅退款     只退钱不回库，累计订单行退款件数与退款金额
  退货入库   实际完好退回，按原出库批次成本回库
  退货损坏   实际退回但损坏，登记损耗，不增加可售库存
  退货运费   原订单只记一次商家承担的退货运费
  换货退回   只登记实际退回；补发不自动生成，需另建补发订单/发货
  取消未发货 仅待发货且无成本流水、无售后记录的订单可取消

写动作默认只预演；带 --确认 <本次摘要> 且重算摘要一致才执行。"""


def _deps():
    import post_io
    import posting
    import fifo  # noqa: F401 确认真实先进先出模块可用
    return post_io, posting


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _single(value):
    if isinstance(value, list):
        return _single(value[0]) if value else ""
    if isinstance(value, dict):
        for key in ("text", "name", "value", "id"):
            if value.get(key) is not None:
                return _single(value[key])
        return ""
    if value is None:
        return ""
    return str(value).strip()


def _links(value):
    out = []
    if isinstance(value, list):
        for item in value:
            out.extend(_links(item))
    elif isinstance(value, dict):
        rid = value.get("id") or value.get("record_id")
        if rid:
            out.append(str(rid))
    elif isinstance(value, str) and value.strip():
        out.append(value.strip())
    return out


def _is_blank(value):
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict)):
        return not value
    return False


def _to_int(value, field, min_value=None):
    if value is None or value == "":
        raise ValueError(f"{field} 缺失")
    if isinstance(value, bool):
        raise ValueError(f"{field} 必须是整数")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{field} 必须是整数")
        value = int(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not re.fullmatch(r"-?\d+", raw):
            raise ValueError(f"{field} 必须是整数")
        value = int(raw)
    elif not isinstance(value, int):
        raise ValueError(f"{field} 必须是整数")
    if min_value is not None and value < min_value:
        raise ValueError(f"{field} 不能小于 {min_value}")
    return value


def _cell_int(row, field, default=0):
    value = row.get(field) if isinstance(row, dict) else None
    if value is None or value == "":
        return default
    return _to_int(value, field)


def _input_money(value, field, *, min_value=Decimal("0")):
    if value is None or value == "":
        raise ValueError(f"{field} 缺失")
    if isinstance(value, bool):
        raise ValueError(f"{field} 必须是数值")
    try:
        d = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} 必须是数值") from exc
    if not d.is_finite():
        raise ValueError(f"{field} 必须是有限数值")
    if d < min_value:
        raise ValueError(f"{field} 不能小于 {min_value}")
    try:
        q = d.quantize(MONEY_Q, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"{field} 超出可处理金额范围") from exc
    if d != q:
        raise ValueError(f"{field} 最多 2 位小数")
    return q


def _cell_money(row, field):
    value = row.get(field) if isinstance(row, dict) else None
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, bool):
        raise ValueError(f"{field} 已有值非法")
    try:
        d = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} 已有值非法") from exc
    if not d.is_finite():
        raise ValueError(f"{field} 已有值非法")
    try:
        return d.quantize(MONEY_Q, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"{field} 已有值超出可处理金额范围") from exc


def _cell_decimal_any(row, field):
    value = row.get(field) if isinstance(row, dict) else None
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, bool):
        raise ValueError(f"{field} 已有值非法")
    try:
        d = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} 已有值非法") from exc
    if not d.is_finite():
        raise ValueError(f"{field} 已有值非法")
    return d


def _money_num(d):
    q = Decimal(d).quantize(MONEY_Q, rounding=ROUND_HALF_UP)
    if q == 0:
        return 0
    if q == q.to_integral_value():
        return int(q)
    return float(q)


def _money_str(d):
    return format(Decimal(d).quantize(MONEY_Q, rounding=ROUND_HALF_UP), "f")


def _format_time(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("时间 缺失或格式非法，应为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS")
    raw = value.strip()
    if not TIME_RE.match(raw):
        raise ValueError("时间 格式非法，应为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS")
    if len(raw) == 10:
        raw = raw + " 00:00:00"
    try:
        datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
    except ValueError as exc:
        raise ValueError("时间 不是有效日期时间") from exc
    return raw


def _parse_cn_datetime(value, field):
    if value is None or value == "" or isinstance(value, bool):
        raise ValueError(f"{field} 缺失")
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=CST)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError(f"{field} 时间戳非法") from exc
    if not isinstance(value, str):
        raise ValueError(f"{field} 格式非法")
    raw = value.strip()
    if not raw:
        raise ValueError(f"{field} 为空")
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return _parse_cn_datetime(float(raw), field)
    text_value = raw.replace("/", "-")
    if text_value.endswith("Z"):
        text_value = text_value[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text_value)
    except ValueError as exc:
        raise ValueError(f"{field} 无法解析") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    else:
        dt = dt.astimezone(CST)
    return dt


def _monthly_map(client):
    rows = client.list("月度经营", MONTHLY_FIELDS)
    out = {}
    for row in rows:
        month = _single(row.get("月份")).strip()
        if not month:
            continue
        if month in out:
            raise ValueError(f"月度经营月份重复: {month}")
        out[month] = _single(row.get("结账状态"))
    return out


def _check_month_open(month_status, month, label):
    if month_status.get(month) == "已结账":
        raise ValueError(f"{label} {month} 已结账，禁止修改")


def _order_by_id(client):
    rows = client.list("订单", ORDER_FIELDS)
    by_id = {}
    for row in rows:
        rid = row.get("_record_id")
        oid = _single(row.get("订单ID"))
        if not oid:
            continue
        if oid in by_id:
            raise ValueError(f"订单ID重复: {oid}")
        row = dict(row)
        row["_record_id"] = rid
        by_id[oid] = row
    return by_id


def _line_order_rids(line):
    return _links(line.get("订单"))


def _line_belongs(order, line):
    oid = _single(order.get("订单ID"))
    order_rid = order.get("_record_id")
    linked = _line_order_rids(line)
    text_oid = _single(line.get("订单ID文本"))
    if linked and order_rid not in linked:
        return False
    if text_oid and text_oid != oid:
        return False
    return order_rid in linked or text_oid == oid


def _order_lines(client, order):
    all_lines = client.list("订单行", LINE_FIELDS)
    order_rid = order.get("_record_id")
    out = []
    for line in all_lines:
        linked = _line_order_rids(line)
        if len(linked) > 1:
            raise ValueError(f"订单行关联了多个订单: {line.get('_record_id')}")
        if _line_belongs(order, line):
            out.append(line)
    return out


def _resolve_line(order, order_lines, data, action):
    if action == "退货运费":
        raw = data.get("订单行")
        if raw is None:
            if len(order_lines) != 1:
                raise ValueError("多行订单使用退货运费时必须指定 订单行")
            return order_lines[0]
    else:
        raw = data.get("订单行")
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("订单行 缺失")
    raw = raw.strip()
    by_rid = [line for line in order_lines if line.get("_record_id") == raw]
    if by_rid:
        return by_rid[0]
    by_sku = [line for line in order_lines if _single(line.get("规格ID")) == raw]
    if len(by_sku) == 1:
        return by_sku[0]
    if len(by_sku) > 1:
        raise ValueError("订单内规格ID重复，请用订单行记录ID指定")
    raise ValueError("订单行不属于该订单或不存在")


def _check_not_history(order, line):
    if _single(order.get("导入批次")).startswith("历史订单"):
        raise ValueError("历史订单禁止售后或修改")
    if _single(line.get("导入批次")).startswith("历史订单"):
        raise ValueError("历史订单行禁止售后或修改")
    if _single(line.get("库存口径")) == "历史不出库":
        raise ValueError("历史不出库订单行禁止售后或修改")


def _warehouse_maps(client):
    rows = client.list("仓库", WAREHOUSE_FIELDS)
    by_name = {}
    by_rid = {}
    for row in rows:
        rid = row.get("_record_id")
        name = _single(row.get("仓库名"))
        if not name:
            continue
        if name in by_name:
            raise ValueError(f"仓库名重复: {name}")
        by_name[name] = row
        by_rid[rid] = row
    return by_name, by_rid


def _expected_return_warehouse(order, line, wh_by_rid):
    for value in (line.get("退货仓库"), line.get("发货仓库覆盖"), order.get("发货仓库")):
        ids = _links(value)
        if ids:
            wh = wh_by_rid.get(ids[0])
            if not wh:
                raise ValueError("仓库记录不存在，请先核对")
            return _single(wh.get("仓库名"))
    raise ValueError("无法确定订单行退货仓库或实际发货仓，请先核对")


def _resolve_warehouse_input(order, line, wh_by_name, wh_by_rid, data):
    expected = _expected_return_warehouse(order, line, wh_by_rid)
    raw = data.get("仓库")
    if raw is not None:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("仓库 必须是非空字符串")
        name = raw.strip()
        if name not in wh_by_name:
            raise ValueError(f"仓库不存在: {name}")
        if name != expected:
            raise ValueError(f"退货仓与订单行退货仓库/默认实际发货仓不一致: {name} != {expected}")
    return expected


def _parse_flow_rows(flow_rows):
    active = {}
    all_by_id = {}
    for row in flow_rows:
        eid = _single(row.get("事件编号"))
        if not eid:
            continue
        status = _single(row.get("写入状态"))
        if eid in all_by_id:
            raise ValueError(f"流水事件编号重复: {eid}")
        raw = row.get("事件内容")
        event = None
        if isinstance(raw, str) and raw.strip():
            try:
                event = json.loads(raw)
            except ValueError:
                event = None
        info = {
            "event_id": eid,
            "status": status,
            "row": row,
            "event": event,
            "seq": row.get("过账序号"),
        }
        all_by_id[eid] = info
        if status in COMPLETED_STATES:
            if not isinstance(event, dict) or event.get("id") != eid:
                raise ValueError(f"流水事件内容非法: {eid}")
            active[eid] = info
        elif status in FAILED_STATES:
            raise ValueError(f"存在未完成/待修复流水，禁止售后计划: {eid}")
    return active, all_by_id


def _validate_completed_result(row, label):
    raw = row.get("过账结果")
    if isinstance(raw, str):
        if not raw.strip():
            raise ValueError(f"{label}缺失过账结果，请先核对")
        try:
            result = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"{label}过账结果不是合法 JSON，请先核对") from exc
    else:
        result = raw
    if not isinstance(result, dict):
        raise ValueError(f"{label}缺失过账结果，请先核对")
    status = _single(result.get("status"))
    if status not in ("已过账", "暂估", "成本待补", "待核对"):
        raise ValueError(f"{label}过账结果状态非法，请先核对")
    if status == "已过账":
        amount = result.get("amount")
        if _is_blank(amount):
            raise ValueError(f"{label}已过账但缺少金额，请先核对")
        _cell_decimal_any({"过账结果金额": amount}, "过账结果金额")
    return result


def _last_flow_time(active):
    last = None
    for info in active.values():
        event = info["event"]
        tm = event.get("time")
        if isinstance(tm, str) and tm:
            if last is None or tm > last:
                last = tm
    return last


def _parse_sale_lots(row):
    raw = row.get("批次明细")
    if _is_blank(raw):
        return []
    lots = raw
    if isinstance(raw, str):
        try:
            lots = json.loads(raw)
        except ValueError:
            return []
    if isinstance(lots, dict):
        lots = lots.get("出库") or []
    if not isinstance(lots, list):
        return []
    out = []
    for item in lots:
        if isinstance(item, dict) and isinstance(item.get("batch"), str) and item["batch"].strip():
            out.append(item)
    return out


def _sale_gap_evidence(sale_info, sale_id, sale_qty, sale_lots):
    """用原销售出库过账结果的 gap_qty 与实际出库批次数量相互作证。"""
    row = sale_info["row"]
    raw_result = row.get("过账结果")
    result = None
    if isinstance(raw_result, str) and raw_result.strip():
        try:
            result = json.loads(raw_result)
        except ValueError as exc:
            raise ValueError("原销售出库过账结果不是合法 JSON，无法核对缺口批次") from exc
    elif isinstance(raw_result, dict):
        result = raw_result
    gap_qty = 0
    status = ""
    if isinstance(result, dict):
        status = _single(result.get("status"))
        if result.get("gap_qty") is not None:
            gap_qty = _to_int(result.get("gap_qty"), "原销售出库缺口数量", min_value=0)
    actual_total = 0
    for item in sale_lots:
        actual_total += _to_int(item.get("qty"), "原销售出库批次数量", min_value=0)
    if actual_total + gap_qty != sale_qty:
        raise ValueError("原销售出库批次数量与缺口证据不一致，拒绝售后")
    if gap_qty > 0 and status not in ("暂估", "成本待补", "待核对"):
        raise ValueError("原销售出库缺口证据状态不一致，拒绝售后")
    return {
        "gap_qty": gap_qty,
        "gap_batch": f"{sale_id}#缺口" if gap_qty > 0 else None,
        "actual_batches": {item.get("batch") for item in sale_lots},
    }


def _parse_batch_input(data, sale_evidence):
    batch = data.get("批次")
    if batch is None:
        return None
    if not isinstance(batch, str) or not batch.strip():
        raise ValueError("批次 必须是非空字符串")
    batch = batch.strip()
    actual_batches = sale_evidence["actual_batches"]
    gap_batch = sale_evidence["gap_batch"]
    if batch in actual_batches:
        return batch
    if batch == gap_batch:
        return batch
    if batch.endswith("#缺口"):
        if gap_batch is None:
            raise ValueError("原销售出库无实际负库存缺口，不能选择缺口批次")
        raise ValueError("缺口批次不属于原销售出库，不能选择")
    raise ValueError("退货批次不在原销售出库冻结批次或实际缺口批次中")


def _event_refund_qty(ev, field="退款件数"):
    return _to_int(ev.get(field), f"流水事件 {field}", min_value=0)


def _event_refund_amount(ev, field="退款金额"):
    return _input_money(ev.get(field), f"流水事件 {field}", min_value=Decimal("0"))


def _build_candidate_core(action, spec, oid, line_rid, sku, as_no):
    core = {
        "type": spec["event_type"],
        "ref": spec["sale_event_id"],
        "order_id": oid,
        "line_id": line_rid,
        "sku": sku,
        "warehouse": spec["warehouse"],
        "qty": spec["qty"],
        "售后来源": "售后.py",
        "售后编号": as_no,
        "售后类型": action,
        "退款件数": spec["refund_qty"],
        "退款金额": _money_num(spec["refund_amount"]),
    }
    if spec.get("batch") is not None:
        core["batch"] = spec["batch"]
    if spec.get("return_fen") is not None:
        core["return_fen"] = spec["return_fen"]
    return core


def _core_matches(existing, candidate):
    for key in ("type", "ref", "order_id", "line_id", "sku", "warehouse", "售后来源",
                "售后编号", "售后类型"):
        if existing.get(key) != candidate.get(key):
            return False
    if _to_int(existing.get("qty"), "qty") != candidate["qty"]:
        return False
    if _event_refund_qty(existing, "退款件数") != candidate["退款件数"]:
        return False
    if _event_refund_amount(existing, "退款金额") != _input_money(
        candidate["退款金额"], "退款金额"
    ):
        return False
    if (existing.get("batch") or None) != (candidate.get("batch") or None):
        return False
    ev_fen = existing.get("return_fen")
    ev_fen = 0 if ev_fen in (None, "") else _to_int(ev_fen, "return_fen")
    if ev_fen != (candidate.get("return_fen") or 0):
        return False
    return True


def _normalize_input(action, data, order, line, order_lines, wh_by_name, wh_by_rid,
                     sale_ev, sale_evidence):
    if action == "仅退款":
        qty = _to_int(data.get("件数", 0), "件数", min_value=0)
        amount = _input_money(data.get("退款金额"), "退款金额")
        if qty == 0 and amount == 0:
            raise ValueError("仅退款件数与退款金额不能同时为 0")
        return {
            "event_type": "仅退款", "qty": qty, "refund_qty": qty,
            "refund_amount": amount, "warehouse": _single(sale_ev.get("warehouse")),
            "batch": None, "return_fen": None, "physical": False,
            "only_refund_qty": qty, "actual_return_qty": 0, "good_qty": 0, "damaged_qty": 0,
            "fee_amount": Decimal("0"),
            "impact": "不回库；商品、包材与发货快递费保留",
            "tip": "仅退款不增加可售库存；订单行累计退款件数与退款金额",
        }
    if action in ("退货入库", "退货损坏"):
        qty = _to_int(data.get("件数"), "件数", min_value=1)
        amount = _input_money(data.get("退款金额"), "退款金额")
        raw_refund_qty = data.get("退款件数")
        if raw_refund_qty is None:
            refund_qty = qty if amount > 0 else 0
        else:
            refund_qty = _to_int(raw_refund_qty, "退款件数", min_value=0)
        if refund_qty > qty:
            raise ValueError("退款件数不能超过实际退回件数")
        if refund_qty > 0 and amount == 0:
            raise ValueError("退款金额为 0 时退款件数必须为 0")
        warehouse = _resolve_warehouse_input(order, line, wh_by_name, wh_by_rid, data)
        batch = _parse_batch_input(data, sale_evidence)
        if action == "退货入库":
            impact = "按原出库批次成本回库；原包材与原成本快照不变"
            tip = "完好退回按原订单出库批次成本回库，不退包材"
            good_qty, damaged_qty = qty, 0
        else:
            impact = "登记损坏损耗，不增加可售库存；商品成本与损耗只承担一次，原包材不变"
            tip = "退回损坏不增加可售库存；商品成本与损耗只承担一次"
            good_qty, damaged_qty = 0, qty
        return {
            "event_type": action, "qty": qty, "refund_qty": refund_qty,
            "refund_amount": amount, "warehouse": warehouse, "batch": batch,
            "return_fen": None, "physical": True,
            "only_refund_qty": 0, "actual_return_qty": qty,
            "good_qty": good_qty, "damaged_qty": damaged_qty,
            "fee_amount": Decimal("0"), "impact": impact, "tip": tip,
        }
    if action == "换货退回":
        qty = _to_int(data.get("件数"), "件数", min_value=1)
        warehouse = _resolve_warehouse_input(order, line, wh_by_name, wh_by_rid, data)
        batch = _parse_batch_input(data, sale_evidence)
        return {
            "event_type": "退货入库", "qty": qty, "refund_qty": 0,
            "refund_amount": Decimal("0"), "warehouse": warehouse, "batch": batch,
            "return_fen": None, "physical": True,
            "only_refund_qty": 0, "actual_return_qty": qty,
            "good_qty": qty, "damaged_qty": 0, "fee_amount": Decimal("0"),
            "impact": "按原出库批次登记实际退回，原包材不变；不自动补发",
            "tip": "换货仅登记实际退回；补发不自动生成，请另建补发订单并单独发货/成本过账",
        }
    fee = _input_money(data.get("退货运费"), "退货运费", min_value=Decimal("0.01"))
    return {
        "event_type": "仅退款", "qty": 0, "refund_qty": 0,
        "refund_amount": Decimal("0"),
        "warehouse": _single(sale_ev.get("warehouse")), "batch": None,
        "return_fen": int(fee * 100), "physical": False,
        "only_refund_qty": 0, "actual_return_qty": 0,
        "good_qty": 0, "damaged_qty": 0, "fee_amount": fee,
        "impact": "只登记商家承担的退货运费归原订单；不动库存、原包材与原成本",
        "tip": "商家承担的额外退货运费归原订单，仅记录一次",
    }


def _after_sales_status(total_qty, total_paid, refund_qty, refund_amount):
    if refund_qty <= 0 and refund_amount <= 0:
        return "无"
    if (total_qty > 0 and refund_qty >= total_qty) or (
        total_paid > 0 and refund_amount >= total_paid
    ):
        return "已退款"
    return "部分退款"


def _status_from_lines(order_lines, target_line_rid, desired_qty, desired_amount):
    total_qty = 0
    total_paid = Decimal("0")
    total_refund_qty = 0
    total_amount = Decimal("0")
    for row in order_lines:
        rid = row.get("_record_id")
        qty = _cell_int(row, "件数", 0)
        paid = _cell_money(row, "支付金额")
        if rid == target_line_rid:
            refund_qty = desired_qty
            refund_amount = desired_amount
        else:
            refund_qty = _cell_int(row, "退款件数", 0)
            refund_amount = _cell_money(row, "退款金额")
        total_qty += qty
        total_paid += paid
        total_refund_qty += refund_qty
        total_amount += refund_amount
    return _after_sales_status(total_qty, total_paid, total_refund_qty, total_amount)


def _validate_order_and_months(client, order, op_time):
    pay_dt = _parse_cn_datetime(order.get("支付时间"), "订单支付时间")
    pay_month = pay_dt.strftime("%Y-%m")
    op_month = op_time[:7]
    months = _monthly_map(client)
    _check_month_open(months, pay_month, "原支付月")
    _check_month_open(months, op_month, "操作月")
    return pay_month, op_month


def _validate_sale_event(order, line, sale_ev, sale_id, line_rid):
    oid = _single(order.get("订单ID"))
    sku = _single(line.get("规格ID"))
    if sale_ev.get("type") != "销售出库":
        raise ValueError("原销售出库流水类型错误")
    if sale_ev.get("order_id") != oid:
        raise ValueError("原销售出库关联了无关订单")
    if sale_ev.get("line_id") != line_rid:
        raise ValueError("原销售出库关联了无关订单行")
    if sale_ev.get("sku") != sku:
        raise ValueError("原销售出库规格与订单行不一致")
    warehouse = _single(sale_ev.get("warehouse"))
    if not warehouse:
        raise ValueError("原销售出库缺少仓库")
    sale_qty = _to_int(sale_ev.get("qty"), "原销售出库数量", min_value=1)
    line_qty = _to_int(line.get("件数"), "订单行件数", min_value=1)
    if sale_qty != line_qty:
        raise ValueError("原销售出库件数与订单行不一致")
    return {
        "id": sale_id, "warehouse": warehouse, "qty": sale_qty,
    }


def _plan_event_action(po, posting, client, action, data):
    oid = data.get("订单ID")
    if not isinstance(oid, str) or not oid.strip():
        raise ValueError("订单ID 缺失")
    oid = oid.strip()
    op_time = _format_time(data.get("时间"))
    as_no_input = data.get("售后编号")
    if as_no_input is not None:
        if not isinstance(as_no_input, str) or not as_no_input.strip():
            raise ValueError("售后编号 必须是非空字符串")
        as_no_input = as_no_input.strip()
        if len(as_no_input) > 80 or re.search(r"[\x00-\x1f\x7f]", as_no_input):
            raise ValueError("售后编号 过长或包含控制字符")

    orders = _order_by_id(client)
    order = orders.get(oid)
    if order is None:
        raise ValueError(f"订单不存在: {oid}")
    order_lines = _order_lines(client, order)
    if not order_lines:
        raise ValueError("订单缺少订单行")
    line = _resolve_line(order, order_lines, data, action)
    line_rid = line.get("_record_id")
    if not isinstance(line_rid, str) or not line_rid:
        raise ValueError("订单行记录ID缺失")
    _check_not_history(order, line)
    pay_month, op_month = _validate_order_and_months(client, order, op_time)
    _ = (pay_month, op_month)
    sku = _single(line.get("规格ID"))
    if not sku:
        raise ValueError("订单行缺少规格ID")
    line_qty = _to_int(line.get("件数"), "订单行件数", min_value=1)
    line_paid = _cell_money(line, "支付金额")

    wh_by_name, wh_by_rid = _warehouse_maps(client)
    flow_rows = client.list("库存成本流水", FLOW_FIELDS)
    active, all_by_id = _parse_flow_rows(flow_rows)

    sale_id = posting.event_id("销售出库", line_rid)
    sale_info = active.get(sale_id)
    if sale_info is None:
        if sale_id in all_by_id:
            raise ValueError("原销售出库流水未完成/已回滚，禁止售后")
        raise ValueError("原销售出库流水不存在，禁止售后")
    sale_ev = sale_info["event"]
    sale_meta = _validate_sale_event(order, line, sale_ev, sale_id, line_rid)
    sale_qty = sale_meta["qty"]
    sale_warehouse = sale_meta["warehouse"]
    if sale_warehouse not in wh_by_name:
        raise ValueError(f"原销售出库仓库不存在: {sale_warehouse}")
    sale_lots = _parse_sale_lots(sale_info["row"])
    sale_evidence = _sale_gap_evidence(sale_info, sale_id, sale_qty, sale_lots)

    order_line_rids = {row.get("_record_id") for row in order_lines}
    order_sale_ids = {posting.event_id("销售出库", rid) for rid in order_line_rids if rid}
    for eid, info in active.items():
        ev = info["event"]
        ev_line = ev.get("line_id")
        ev_order = ev.get("order_id")
        if ev_line == line_rid and ev_order not in (None, "", oid):
            raise ValueError("发现关联无关订单的流水，拒绝售后")
        if ev_order == oid and ev_line and ev_line not in order_line_rids:
            raise ValueError("发现关联无关订单行的流水，拒绝售后")
        if ev.get("type") == "销售出库" and ev_line == line_rid and eid != sale_id:
            raise ValueError("发现重复或无关销售出库流水，拒绝售后")

    existing_as = []
    global_asu = {}
    for eid, info in active.items():
        ev = info["event"]
        if ev.get("售后来源") == "售后.py":
            no = ev.get("售后编号")
            if not isinstance(no, str) or not no.strip():
                raise ValueError(f"售后流水缺少售后编号: {eid}")
            if no in global_asu:
                raise ValueError(f"售后编号重复: {no}")
            global_asu[no] = info
        if ev.get("type") in RETURN_TYPES:
            if ev.get("ref") == sale_id:
                if ev.get("order_id") != oid or ev.get("line_id") != line_rid:
                    raise ValueError("发现关联无关订单的售后流水")
                if ev.get("售后来源") != "售后.py" or not isinstance(ev.get("售后编号"), str):
                    raise ValueError("存在非本售后脚本生成的关联流水，请先核对，禁止自动叠加")
                existing_as.append(info)
            elif ev.get("line_id") == line_rid:
                raise ValueError("存在引用其他销售出库的退货/退款流水，请核对")
    for info in existing_as:
        _validate_completed_result(info["row"], "关联售后流水")
    existing_as.sort(key=lambda x: _to_int(x.get("seq"), "流水过账序号", min_value=1))

    spec = _normalize_input(
        action, data, order, line, order_lines, wh_by_name, wh_by_rid, sale_ev, sale_evidence,
    )
    spec["sale_event_id"] = sale_id
    _validate_completed_result(sale_info["row"], "原销售出库")

    if as_no_input is not None:
        as_no = as_no_input
    else:
        seed = {
            "action": action, "订单ID": oid, "订单行": line_rid, "时间": op_time,
            "qty": spec["qty"], "refund_qty": spec["refund_qty"],
            "refund_amount": _money_str(spec["refund_amount"]),
            "return_fen": spec.get("return_fen"), "batch": spec.get("batch"),
            "warehouse": spec["warehouse"],
        }
        as_no = "自动-" + hashlib.sha256(_canonical(seed).encode("utf-8")).hexdigest()[:16]

    event_type = spec["event_type"]
    event_id = f"{event_type}:售后:{as_no}"
    candidate_core = _build_candidate_core(action, spec, oid, line_rid, sku, as_no)

    existing_info = None
    if event_id in all_by_id:
        if event_id not in active:
            raise ValueError("事件编号已存在但流水未完成/已回滚，请先核对")
        ev = active[event_id]["event"]
        if not _core_matches(ev, candidate_core):
            raise ValueError("售后编号已存在且内容冲突")
        existing_info = active[event_id]
    else:
        if as_no in global_asu:
            raise ValueError("售后编号已被其他流水使用，拒绝重复")

    if existing_info is None:
        last_time = _last_flow_time(active)
        if last_time and op_time < last_time:
            raise ValueError(
                f"时间 {op_time} 早于既有流水时间 {last_time}，"
                "请补充真实时分秒（YYYY-MM-DD HH:MM:SS）"
            )

    if spec.get("batch") and spec["batch"] == sale_evidence["gap_batch"]:
        existing_gap_qty = 0
        for info in existing_as:
            if existing_info is not None and info is existing_info:
                continue
            if info["event"].get("batch") == spec["batch"]:
                existing_gap_qty += _to_int(
                    info["event"].get("qty"), "既有售后数量", min_value=0
                )
        if existing_gap_qty + spec["qty"] > sale_evidence["gap_qty"]:
            raise ValueError("缺口批次累计退回数量超过原销售出库缺口数量")

    if action == "退货运费" and existing_info is None:
        if _cell_int(order, "退货运费分", 0) > 0:
            raise ValueError("订单退货运费已记录，只记一次")
        for info in active.values():
            ev = info["event"]
            if ev.get("ref") in order_sale_ids:
                fen = ev.get("return_fen")
                try:
                    fen_val = 0 if fen in (None, "") else _to_int(fen, "return_fen")
                except ValueError:
                    fen_val = 0
                if fen_val > 0:
                    raise ValueError("订单退货运费已记录，只记一次")

    current_qty = _cell_int(line, "退款件数", 0)
    current_amount = _cell_money(line, "退款金额")
    existing = existing_info is not None
    posting_digest = None
    event_to_post = None

    if existing:
        ev = existing_info["event"]
        if "目标退款件数" not in ev or "目标退款金额" not in ev:
            raise ValueError("既有售后流水缺少目标退款累计，请先核对")
        target_qty = _to_int(ev.get("目标退款件数"), "目标退款件数", min_value=0)
        target_amount = _input_money(ev.get("目标退款金额"), "目标退款金额")
        if target_qty > line_qty:
            raise ValueError("流水目标退款件数超过订单行件数，请核对")
        if target_amount > line_paid:
            raise ValueError("流水目标退款金额超过订单行支付金额，请核对")
        if current_qty == target_qty and current_amount == target_amount:
            desired_qty, desired_amount = current_qty, current_amount
        elif current_qty <= target_qty and current_amount <= target_amount:
            desired_qty, desired_amount = target_qty, target_amount
        elif current_qty >= target_qty and current_amount >= target_amount:
            desired_qty, desired_amount = current_qty, current_amount
        else:
            raise ValueError("订单行退款累计与售后流水不一致，请先核对")
    else:
        if existing_as:
            last_ev = existing_as[-1]["event"]
            if "目标退款件数" not in last_ev or "目标退款金额" not in last_ev:
                raise ValueError("既有售后流水缺少目标退款累计，请先核对")
            last_qty = _to_int(last_ev.get("目标退款件数"), "目标退款件数", min_value=0)
            last_amount = _input_money(last_ev.get("目标退款金额"), "目标退款金额")
            if current_qty < last_qty or current_amount < last_amount:
                raise ValueError("存在尚未同步到订单行的售后流水，请先重跑对应售后编号完成同步")
            if current_qty > last_qty or current_amount > last_amount:
                raise ValueError("订单行退款累计已被其他操作修改，请先核对")
        desired_qty = current_qty + spec["refund_qty"]
        desired_amount = (current_amount + spec["refund_amount"]).quantize(MONEY_Q)
        if desired_qty > line_qty:
            raise ValueError("累计退款件数超过订单行件数")
        if desired_amount > line_paid:
            raise ValueError("累计退款金额超过订单行支付金额")
        existing_return_qty = 0
        for info in existing_as:
            existing_return_qty += _to_int(info["event"].get("qty"), "既有售后数量", min_value=0)
        if existing_return_qty + spec["qty"] > sale_qty:
            raise ValueError("累计售后件数超过原销售出库数量")

        event = {
            "id": event_id,
            "time": op_time,
            "type": event_type,
            "sku": sku,
            "warehouse": spec["warehouse"],
            "qty": spec["qty"],
            "ref": sale_id,
            "order_id": oid,
            "line_id": line_rid,
            "售后来源": "售后.py",
            "售后编号": as_no,
            "售后类型": action,
            "退款件数": spec["refund_qty"],
            "退款金额": _money_num(spec["refund_amount"]),
            "目标退款件数": desired_qty,
            "目标退款金额": _money_num(desired_amount),
        }
        if spec.get("batch") is not None:
            event["batch"] = spec["batch"]
        if spec.get("return_fen") is not None:
            event["return_fen"] = spec["return_fen"]

        try:
            p = posting.plan(client, [event])
        except ValueError as exc:
            msg = str(exc)
            if "旧时间" in msg or "早于" in msg:
                raise ValueError(
                    f"{msg}；请补充真实时分秒（YYYY-MM-DD HH:MM:SS）"
                ) from exc
            raise
        if p.get("skipped"):
            raise RuntimeError("售后事件已存在，请重新预演")
        if not p.get("results"):
            raise RuntimeError("成本预演未生成结果")
        posting_digest = p["digest"]
        event_to_post = copy.deepcopy(event)

    operations = []
    line_fields = {}
    line_orig = {}
    if desired_qty != current_qty:
        line_fields["退款件数"] = desired_qty
        line_orig["退款件数"] = line.get("退款件数")
    if desired_amount != current_amount:
        line_fields["退款金额"] = _money_num(desired_amount)
        line_orig["退款金额"] = line.get("退款金额")
    if line_fields:
        operations.append({
            "动作": "修改", "表": "订单行", "记录": line_rid,
            "字段": line_fields, "原值": line_orig,
        })

    desired_status = _status_from_lines(order_lines, line_rid, desired_qty, desired_amount)
    current_status_raw = order.get("售后状态")
    current_status = _single(current_status_raw) or "无"
    if current_status != desired_status:
        operations.append({
            "动作": "修改", "表": "订单", "记录": order.get("_record_id"),
            "字段": {"售后状态": desired_status},
            "原值": {"售后状态": current_status_raw},
        })

    no_write = not event_to_post and not operations
    display_amount = _money_num(spec["refund_amount"])
    display_fee = _money_num(spec["fee_amount"])
    explanation = {
        "业务": action,
        "订单ID": oid,
        "规格名称": _single(line.get("规格名称")) or sku,
        "规格ID": sku,
        "退款件数": spec["refund_qty"],
        "退款金额": display_amount,
        "仅退款件数": spec["only_refund_qty"],
        "实际退回件数": spec["actual_return_qty"],
        "完好入库件数": spec["good_qty"],
        "损坏件数": spec["damaged_qty"],
        "退货运费": display_fee,
        "库存影响": spec["impact"],
        "原包材不变": True,
        "订单售后状态": {"改前": current_status, "改后": desired_status},
        "订单行退款累计": {
            "退款件数": desired_qty,
            "退款金额": _money_num(desired_amount),
        },
        "提示": spec["tip"],
    }
    digest_payload = {
        "动作": action,
        "订单记录": order.get("_record_id"),
        "订单行记录": line_rid,
        "售后事件": event_to_post,
        "过账摘要": posting_digest,
        "操作": operations,
        "已存在": existing,
        "无需写入": no_write,
        "目标退款件数": desired_qty,
        "目标退款金额": _money_str(desired_amount),
    }
    digest = hashlib.sha256(_canonical(digest_payload).encode("utf-8")).hexdigest()
    return {
        "说明": explanation,
        "操作": operations,
        "需过账": bool(event_to_post),
        "售后事件": event_to_post,
        "过账摘要": posting_digest,
        "摘要": digest,
        "已存在": existing,
        "无需写入": no_write,
    }


def _plan_cancel(po, client, action, data):
    oid = data.get("订单ID")
    if not isinstance(oid, str) or not oid.strip():
        raise ValueError("订单ID 缺失")
    oid = oid.strip()
    op_time = _format_time(data.get("时间"))
    orders = _order_by_id(client)
    order = orders.get(oid)
    if order is None:
        raise ValueError(f"订单不存在: {oid}")
    order_lines = _order_lines(client, order)
    if not order_lines:
        raise ValueError("订单缺少订单行")
    for line in order_lines:
        _check_not_history(order, line)

    current_status = _single(order.get("发货状态"))
    if current_status == "已取消":
        raise ValueError("订单已是已取消状态，无变更")
    _validate_order_and_months(client, order, op_time)
    current_after_sales = _single(order.get("售后状态")) or "无"
    if current_status != "待发货":
        raise ValueError(f"只有待发货且未发货订单可取消（当前: {current_status or '空'}）")
    if not _is_blank(order.get("发货日期")) or _single(order.get("快递单号")):
        raise ValueError("订单已有发货日期或快递单号，禁止按未发货取消")

    line_rids = {line.get("_record_id") for line in order_lines}
    flow_rows = client.list("库存成本流水", FLOW_FIELDS)
    for row in flow_rows:
        src_type = _single(row.get("来源类型"))
        src_no = _single(row.get("来源单号"))
        if src_type == "订单行" and src_no in line_rids:
            raise ValueError("订单已有库存成本流水，不能按未发货取消")
        raw = row.get("事件内容")
        if isinstance(raw, str) and raw.strip():
            try:
                ev = json.loads(raw)
            except ValueError:
                ev = None
            if isinstance(ev, dict):
                if ev.get("order_id") == oid or ev.get("line_id") in line_rids:
                    raise ValueError("订单已有库存成本流水，不能按未发货取消")

    if current_after_sales != "无":
        raise ValueError("订单已有售后状态，禁止按未发货取消")
    if not _is_blank(order.get("整单包材分")) or _cell_int(order, "退货运费分", 0) != 0:
        raise ValueError("订单已冻结包材或退货运费，禁止按未发货取消")

    for line in order_lines:
        if _cell_int(line, "退款件数", 0) != 0 or _cell_decimal_any(line, "退款金额") != 0:
            raise ValueError("订单行已有退款记录，禁止按未发货取消")
        if _cell_int(line, "退货入库件数", 0) != 0 or _cell_int(line, "损坏件数", 0) != 0:
            raise ValueError("订单行已有退货记录，禁止按未发货取消")
        if _cell_decimal_any(line, "退回商品成本") != 0:
            raise ValueError("订单行已有退回成本，禁止按未发货取消")
        for field in ("批次明细", "批次商品成本", "行包材分", "成本单价快照", "包装成本快照"):
            if not _is_blank(line.get(field)):
                raise ValueError(f"订单行已冻结 {field}，禁止按未发货取消")

    operations = [{
        "动作": "修改", "表": "订单", "记录": order.get("_record_id"),
        "字段": {"发货状态": "已取消"},
        "原值": {"发货状态": order.get("发货状态")},
    }]
    no_write = not operations
    names = [_single(line.get("规格名称")) or _single(line.get("规格ID")) for line in order_lines]
    total_qty = sum(_cell_int(line, "件数", 0) for line in order_lines)
    total_paid = sum((_cell_money(line, "支付金额") for line in order_lines), Decimal("0"))
    explanation = {
        "业务": "取消未发货订单",
        "订单ID": oid,
        "商品": names,
        "件数": total_qty,
        "金额": _money_num(total_paid),
        "发货状态": {"改前": current_status, "改后": "已取消"},
        "影响": "仅取消未发货订单；不动库存、成本、售后与原包材",
        "原包材不变": True,
        "提示": "仅待发货且无成本流水、无售后记录的新订单可取消",
    }
    digest_payload = {
        "动作": action,
        "订单记录": order.get("_record_id"),
        "时间": op_time,
        "操作": operations,
        "无需写入": no_write,
    }
    digest = hashlib.sha256(_canonical(digest_payload).encode("utf-8")).hexdigest()
    return {
        "说明": explanation,
        "操作": operations,
        "需过账": False,
        "售后事件": None,
        "过账摘要": None,
        "摘要": digest,
        "已存在": False,
        "无需写入": no_write,
    }


PLAN_STEP_TABLES = frozenset({"订单", "订单行"})


def validate_plan(plan_data):
    """只读核验售后预演方案结构；仅核验结构，不授权任何写入。

    只检查本次操作仅修改订单/订单行，需过账时有非空售后事件和有效摘要；
    不访问账本、不加锁、不写入、不对外部计划授权。任何实际写入都必须由
    execute 在售后写锁内重新调用 plan() 生成并核验本地方案；执行永不接收外部计划。
    合法返回 True，非法抛出 ValueError 明确拒绝。
    """
    if not isinstance(plan_data, dict):
        raise ValueError("售后方案非法：必须是对象")
    digest = plan_data.get("摘要")
    if not isinstance(digest, str) or not digest.strip():
        raise ValueError("售后方案非法：缺少有效摘要")
    operations = plan_data.get("操作")
    if not isinstance(operations, list):
        raise ValueError("售后方案非法：操作必须是列表")
    for step in operations:
        if not isinstance(step, dict):
            raise ValueError("售后方案非法：操作步骤必须是对象")
        if step.get("动作") != "修改" or step.get("表") not in PLAN_STEP_TABLES:
            raise ValueError("售后方案非法：只允许修改订单或订单行")
        rid = step.get("记录")
        if not isinstance(rid, str) or not rid:
            raise ValueError("售后方案非法：操作步骤缺少有效记录")
        fields = step.get("字段")
        if not isinstance(fields, dict) or not fields:
            raise ValueError("售后方案非法：操作步骤缺少有效字段")
        if not isinstance(step.get("原值"), dict):
            raise ValueError("售后方案非法：操作步骤缺少原值")
    required = plan_data.get("需过账")
    if not isinstance(required, bool):
        raise ValueError("售后方案非法：需过账必须是布尔值")
    event = plan_data.get("售后事件")
    posting_digest = plan_data.get("过账摘要")
    if required:
        if not isinstance(event, dict) or not event:
            raise ValueError("售后方案非法：需过账缺少非空售后事件")
        if not isinstance(posting_digest, str) or not posting_digest.strip():
            raise ValueError("售后方案非法：需过账缺少有效过账摘要")
    elif event is not None or posting_digest is not None:
        raise ValueError("售后方案非法：无需过账不得携带售后事件或过账摘要")
    return True


def plan(client, action, data):
    if action not in ACTIONS:
        raise ValueError(f"未知动作: {action!r}")
    if not isinstance(data, dict):
        raise ValueError("--数据 必须是中文键 JSON 对象")
    allowed = ALLOWED_KEYS[action]
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"未知或不允许的参数: {'、'.join(unknown)}")
    if "订单ID" not in data or "时间" not in data:
        raise ValueError("--数据 缺少必填字段（订单ID、时间）")
    po, posting = _deps()
    if action == "取消未发货":
        result = _plan_cancel(po, client, action, data)
    else:
        result = _plan_event_action(po, posting, client, action, data)
    validate_plan(result)
    return result


class _FileLock:
    def __init__(self, base_token):
        path = os.environ.get("AFTER_SALES_LOCK_FILE")
        if not path:
            path = os.path.join(tempfile.gettempdir(), f"after-sales-{base_token}.lock")
        self.path = path
        self.fd = None

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise RuntimeError("售后写锁已被占用，请稍后重试") from exc
        os.write(self.fd, f"{os.getpid()}\n".encode("ascii"))
        return self

    def __exit__(self, exc_type, exc, tb):
        os.close(self.fd)
        self.fd = None
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        return False


def _fresh_maps(client):
    orders = {row.get("_record_id"): row for row in client.list("订单", ORDER_FIELDS)}
    lines = {row.get("_record_id"): row for row in client.list("订单行", LINE_FIELDS)}
    return orders, lines


def _raw_canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _verify_targets_before(client, operations):
    if not operations:
        return
    orders, lines = _fresh_maps(client)
    for step in operations:
        table = step["表"]
        rid = step["记录"]
        row = orders.get(rid) if table == "订单" else lines.get(rid)
        if row is None:
            raise ValueError(f"目标记录不存在: {table}.{rid}")
        for field, orig in step.get("原值", {}).items():
            if _raw_canonical(row.get(field)) != _raw_canonical(orig):
                raise ValueError(f"目标记录已变化，拒绝写入: {table}.{field}")


def _verify_readback(client, applied):
    if not applied:
        return
    orders, lines = _fresh_maps(client)
    for step in applied:
        table = step["表"]
        rid = step["记录"]
        row = orders.get(rid) if table == "订单" else lines.get(rid)
        if row is None:
            raise RuntimeError(f"订单字段同步读回失败: {table} 记录缺失")
        for field, expected in step["字段"].items():
            actual = row.get(field)
            if field == "退款件数":
                ok = _cell_int(row, field, 0) == expected
            elif field == "退款金额":
                ok = _cell_money(row, field) == _input_money(expected, field)
            else:
                ok = _single(actual) == str(expected)
            if not ok:
                raise RuntimeError(f"订单字段同步读回失败: {table}.{field}")


def _summarize_posting(result):
    if not result:
        return None
    return {
        "ok": bool(result.get("ok")),
        "事件数": result.get("results_count"),
        "跳过": list(result.get("skipped") or []),
        "读回": result.get("readback"),
    }


def _assess_for_write(client, action, data):
    try:
        result = 摸底联动.assess(client, action, data)
    except 摸底联动.摸底读取错误 as exc:
        raise ValueError(摸底联动.read_failure_text(read_only=False)) from exc
    摸底联动.show(result, sys.stderr)
    return result


def execute(client, action, data, digest):
    po, posting = _deps()
    if not isinstance(digest, str) or not digest.strip():
        raise ValueError("--确认 摘要必须是非空字符串")
    with _FileLock(po.binding_lock_key()):
        p = plan(client, action, data)
        validate_plan(p)
        if p["无需写入"]:
            return {
                "状态": "已完成",
                "动作": action,
                "摘要": p["摘要"],
                "说明": p["说明"],
                "操作": [],
                "需过账": False,
                "已存在": True,
                "无需写入": True,
                "过账": None,
            }
        if p["摘要"] != digest.strip():
            raise ValueError("摘要不一致，预演结果已过期，请重新预演")
        assessment = _assess_for_write(client, action, data)
        if 摸底联动.blocked(assessment):
            raise ValueError("已登记未决事项阻断相关动作，未写入")
        _verify_targets_before(client, p["操作"])
        posting_result = None
        if p["需过账"]:
            try:
                posting_result = posting.apply(client, [p["售后事件"]], p["过账摘要"])
            except Exception as exc:
                raise RuntimeError(f"成本过账失败: {exc}") from exc
            _verify_targets_before(client, p["操作"])
        applied = []
        try:
            for step in p["操作"]:
                client.update(step["表"], step["记录"], step["字段"])
                applied.append(step)
        except Exception as exc:
            raise RuntimeError(
                "订单字段同步失败；如成本流水已处理，请重跑同一售后编号完成同步，不会重复过账："
                f"{exc}"
            ) from exc
        _verify_readback(client, applied)
        return {
            "状态": "已执行",
            "动作": action,
            "摘要": p["摘要"],
            "说明": p["说明"],
            "操作": applied,
            "需过账": p["需过账"],
            "已存在": p["已存在"],
            "无需写入": False,
            "过账": _summarize_posting(posting_result),
        }


def _reject_constant(value):
    raise ValueError(f"JSON 不允许非有限常量: {value}")


def _read_input(path):
    if path == "-":
        raw = sys.stdin.read()
    else:
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"无法读取数据文件: {exc}") from exc
    if not raw or not raw.strip():
        raise ValueError("数据 JSON 为空")
    try:
        data = json.loads(raw, parse_constant=_reject_constant)
    except ValueError as exc:
        raise ValueError(f"数据 JSON 解析失败: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("--数据 必须是中文键 JSON 对象")
    return data


def _parse_args(argv):
    tokens = list(argv)
    if any(tok in ("-h", "--help") for tok in tokens):
        return {"help": True}
    action = None
    data_path = None
    confirm = None
    dry_run = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--数据":
            if i + 1 >= len(tokens):
                raise ValueError("--数据 缺少路径")
            if data_path is not None:
                raise ValueError("--数据 只能给一次")
            data_path = tokens[i + 1]
            i += 2
            continue
        if tok == "--确认":
            if i + 1 >= len(tokens):
                raise ValueError("--确认 缺少摘要")
            if confirm is not None:
                raise ValueError("--确认 只能给一次")
            confirm = tokens[i + 1]
            if not confirm.strip():
                raise ValueError("--确认 摘要不能为空")
            i += 2
            continue
        if tok == "--dry-run":
            if dry_run:
                raise ValueError("--dry-run 只能给一次")
            dry_run = True
            i += 1
            continue
        if tok.startswith("-"):
            raise ValueError(f"未知选项: {tok}")
        if action is None:
            action = tok
            i += 1
            continue
        raise ValueError(f"多余参数: {tok}")
    if action is None:
        raise ValueError("缺少动作")
    if action not in ACTIONS:
        raise ValueError(f"未知动作: {action}；可用动作: {'、'.join(sorted(ACTIONS))}")
    if dry_run and confirm is not None:
        raise ValueError("--dry-run 与 --确认 互斥")
    if data_path is None:
        raise ValueError("缺少 --数据 <路径或->")
    return {
        "action": action, "data_path": data_path, "confirm": confirm, "dry_run": dry_run,
    }


def main(argv=None, client=None):
    if argv is None:
        argv = sys.argv[1:]
    try:
        parsed = _parse_args(argv)
        if parsed.get("help"):
            print(USAGE)
            return 0
        action = parsed["action"]
        data = _read_input(parsed["data_path"])
        allowed = ALLOWED_KEYS[action]
        unknown = sorted(set(data.keys()) - allowed)
        if unknown:
            raise ValueError(f"未知或不允许的参数: {'、'.join(unknown)}")
        if client is None:
            po, _posting = _deps()
            client = po.Client()
        if parsed["confirm"] is not None:
            result = execute(client, action, data, parsed["confirm"])
        else:
            assessment = _assess_for_write(client, action, data)
            p = plan(client, action, data)
            result = {
                "状态": "预演",
                "动作": action,
                "摘要": p["摘要"],
                "说明": p["说明"],
                "操作": p["操作"],
                "需过账": p["需过账"],
                "已存在": p["已存在"],
                "无需写入": p["无需写入"],
                "售后事件": p["售后事件"],
                "过账摘要": p["过账摘要"],
            }
            if 摸底联动.blocked(assessment):
                result.pop("摘要", None)
                result.pop("过账摘要", None)
                result["摸底阻断"] = list(assessment["阻断"])
        po = _deps()[0]
        print(po.redact_identifiers(json.dumps(result, ensure_ascii=False, indent=2)))
        return 0
    except Exception as exc:
        try:
            po = _deps()[0]
            message = po.redact_identifiers(str(exc))
        except Exception:
            message = "操作失败"
        print(f"错误: {message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
