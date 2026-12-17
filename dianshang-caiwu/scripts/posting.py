"""成本过账模块：飞书读写网关之上的计划、防重、校验、写入与回滚。"""

import copy
import datetime as _dt
import hashlib
import json
import os
import re
import sys
import tempfile
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

_DIR = str(Path(__file__).resolve().parent)
if _DIR not in sys.path:
    sys.path.insert(0, _DIR)

from post_io import (
    Client, binding_lock_key, bound_base_token, canonical, link_ids, number, single, text,
)

EVENT_TYPES = {
    "期初库存", "采购入库", "盘盈", "销售出库", "盘亏", "损耗", "置换寄出",
    "调拨发出", "调拨到达", "退货入库", "退货损坏", "仅退款", "成本调整",
}
OLD_TYPE_OPTIONS = {
    "期初库存", "采购入库", "销售出库", "退货入库", "盘盈", "盘亏", "损耗", "置换寄出",
}
SOURCE_TYPE_MAP = {
    "采购入库": "采购明细",
    "销售出库": "订单行", "退货入库": "订单行", "退货损坏": "订单行",
    "仅退款": "订单行", "成本调整": "订单行",
    "期初库存": "库存调整", "盘盈": "库存调整", "盘亏": "库存调整", "损耗": "库存调整",
    "置换寄出": "置换合作",
}
RETURN_TYPES = {"退货入库", "退货损坏", "仅退款"}
RETURN_PHYSICAL_TYPES = {"退货入库", "退货损坏"}
OUTBOUND_TYPES = {"销售出库", "盘亏", "损耗", "置换寄出"}
INBOUND_TYPES = {"期初库存", "采购入库", "盘盈"}
FLOW_INBOUND = INBOUND_TYPES | {"退货入库"}
TRANSFER_TYPES = {"调拨发出", "调拨到达"}
ZERO_QTY_TYPES = {"仅退款", "退货损坏", "成本调整"} | TRANSFER_TYPES
QTY_SIGN = {t: 0 for t in ZERO_QTY_TYPES}
QTY_SIGN.update({t: -1 for t in OUTBOUND_TYPES})
QTY_SIGN.update({t: 1 for t in FLOW_INBOUND})
COMPLETED_STATES = {"已过账", "已写入", "已写", "完成"}
FAILED_BLOCK_STATES = {"写入中", "待修复", "失败"}
ROLLED_BACK_STATES = {"已回滚"}
STATUSES = {"已过账", "暂估", "成本待补", "待核对"}
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
MONEY_Q = Decimal("0.0001")

PRODUCT_FIELDS = ["规格ID", "标准大货成本", "批次库存金额", "批次库存件数"]
ORDER_FIELDS = [
    "订单ID", "发货状态", "发货日期", "发货仓库", "支付时间", "售后状态",
    "运费", "整单包材分", "退货运费分",
]
LINE_FIELDS = [
    "订单", "订单ID文本", "规格ID", "件数", "发货仓库覆盖", "退货仓库", "成本单价快照",
    "退款金额", "退货入库件数", "行包材分", "批次商品成本", "退回商品成本",
    "核算状态", "批次明细", "损坏件数", "库存口径",
]
WAREHOUSE_FIELDS = ["仓库名", "状态"]
MONTHLY_FIELDS = ["月份", "结账状态", "结账后调整"]
INVENTORY_FIELDS = ["货品", "所属仓库", "批次库存件数", "批次库存金额"]
FLOW_FIELDS = [
    "事件编号", "事件内容", "过账结果", "批次明细", "核算状态", "业务类型", "写入状态",
    "过账序号", "类型", "来源类型", "来源单号", "数量", "单位成本", "金额",
    "结存数量", "结存金额", "商品", "仓库", "过账时间", "备注",
]


def event_id(event_type, source_record_id):
    if (not isinstance(event_type, str) or event_type not in EVENT_TYPES
            or not isinstance(source_record_id, str) or not source_record_id):
        raise ValueError("事件 id 参数非法")
    return f"{event_type}:{source_record_id}"


def _fifo():
    try:
        import fifo as module
    except ImportError as exc:
        raise RuntimeError("缺少 fifo 模块") from exc
    return module


COST_RE = re.compile(r"^\d+(?:\.\d+)?$")


def _dec(value, field):
    if not isinstance(value, str) or not COST_RE.match(value):
        raise ValueError(f"{field} 必须是非负十进制元字符串")
    try:
        d = Decimal(value)
        q = d.quantize(MONEY_Q, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} 不是合法十进制数") from exc
    if d != q:
        raise ValueError(f"{field} 小数最多 4 位")
    return d


def _dec_cell(value, field):
    if value is None or value == "":
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{field} 已有值非法") from exc
    return d


def _int_value(value, field, min_value=None):
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{field} 必须是整数")
    if min_value is not None and value < min_value:
        raise ValueError(f"{field} 不能小于 {min_value}")
    return value


def _qty_int(value, field):
    if isinstance(value, bool):
        raise ValueError(f"{field} 非法")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError as exc:
            raise ValueError(f"{field} 非法") from exc
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{field} 必须是整数")
    return value


def _money(d):
    q = Decimal(d).quantize(MONEY_Q, rounding=ROUND_HALF_UP)
    if q == 0:
        q = Decimal("0.0000")
    return f"{q:.4f}"


def _money_num(d):
    q = Decimal(d).quantize(MONEY_Q, rounding=ROUND_HALF_UP)
    if q == 0:
        return 0.0
    return float(q)


def _result_amount(value, field):
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"{field}非法") from exc
    if not d.is_finite():
        raise ValueError(f"{field}非法")
    return d


def _check_result_amount(typ, status, raw_amount):
    if typ == "退货入库":
        if status == "待核对":
            if raw_amount is None:
                return
            amt = _result_amount(raw_amount, "退货结果金额")
            if amt < 0:
                raise ValueError("退货结果金额方向错误")
            raise ValueError("退货入库待核对结果金额必须为空")
        if status != "已过账":
            raise ValueError(f"退货入库结果状态非法: {status}")
        if raw_amount is None:
            raise ValueError("退货结果缺少金额")
        amt = _result_amount(raw_amount, "退货结果金额")
        if amt < 0:
            raise ValueError("退货结果金额方向错误")
        return
    if typ in {"退货损坏", "仅退款"}:
        if status != "已过账":
            raise ValueError(f"{typ}结果状态必须为已过账: {status}")
        if raw_amount is None:
            raise ValueError("退货结果缺少金额")
        amt = _result_amount(raw_amount, "退货结果金额")
        if amt != 0:
            raise ValueError(f"{typ}结果金额必须为0")
        return
    if typ in {"调拨发出", "调拨到达"}:
        if raw_amount is None:
            raise ValueError(f"{typ}结果缺少金额")
        amt = _result_amount(raw_amount, f"{typ}结果金额")
        if amt != 0:
            raise ValueError(f"{typ}结果金额必须为0")
        return
    if raw_amount is None:
        if status in {"成本待补", "待核对"}:
            return
        raise ValueError(f"{typ}结果缺少金额")
    amt = _result_amount(raw_amount, f"{typ}结果金额")
    if typ in INBOUND_TYPES:
        if amt < 0:
            raise ValueError(f"{typ}结果金额方向错误")
    elif amt > 0:
        raise ValueError(f"{typ}结果金额方向错误")


def _cell_int(row, field, default=None):
    v = row.get(field)
    if v is None or v == "":
        return default
    n = number(v)
    if n is None:
        raise ValueError(f"{field} 已有值非法")
    if isinstance(n, float) and not n.is_integer():
        raise ValueError(f"{field} 已有值不是整数")
    return int(n)


def _cell_dec(row, field):
    return _dec_cell(row.get(field), field)


def _is_blank(value):
    return value is None or value == "" or value == []


def _values_equal(field, expected, actual):
    if field in {"商品", "仓库", "订单", "发货仓库", "发货仓库覆盖"}:
        return link_ids(expected) == link_ids(actual)
    if field in {"类型", "来源类型", "状态", "结账状态", "库存口径"}:
        return single(expected) == single(actual)
    if field == "过账时间" and expected is not None and actual is not None:
        try:
            return _dt.datetime.fromisoformat(str(expected)) == _dt.datetime.fromisoformat(str(actual))
        except ValueError:
            return str(expected) == str(actual)
    if expected is None and actual is None:
        return True
    if isinstance(expected, (int, float)) or isinstance(actual, (int, float)):
        if expected is None or actual is None:
            return False
        try:
            return Decimal(str(expected)) == Decimal(str(actual))
        except InvalidOperation:
            return False
    if isinstance(expected, str) and isinstance(actual, str):
        return expected == actual
    return canonical(expected) == canonical(actual)


def _validate_event(ev):
    if not isinstance(ev, dict):
        raise ValueError("事件必须是字典")
    e = copy.deepcopy(ev)
    eid = e.get("id")
    if not isinstance(eid, str) or not eid.strip():
        raise ValueError("事件 id 必须是非空字符串")
    tm = e.get("time")
    if not isinstance(tm, str) or not TIME_RE.match(tm):
        raise ValueError("time 必须为 YYYY-MM-DD HH:MM:SS")
    try:
        _dt.datetime.strptime(tm, "%Y-%m-%d %H:%M:%S")
    except ValueError as exc:
        raise ValueError("time 不是有效时间") from exc
    typ = e.get("type")
    if not isinstance(typ, str) or typ not in EVENT_TYPES:
        raise ValueError(f"未知事件类型: {typ!r}")
    for key in ("sku", "warehouse"):
        if not isinstance(e.get(key), str) or not e[key].strip():
            raise ValueError(f"{key} 必须是非空字符串")
    qty = e.get("qty")
    if not isinstance(qty, int) or isinstance(qty, bool):
        raise ValueError("qty 必须是整数")
    if typ == "仅退款":
        if qty < 0:
            raise ValueError("qty 不能为负")
    elif qty <= 0:
        raise ValueError("qty 必须为正整数")
    if "unit_cost" in e and e["unit_cost"] is not None:
        _dec(e["unit_cost"], "unit_cost")
    if "standard_cost" in e and e["standard_cost"] is not None:
        _dec(e["standard_cost"], "standard_cost")
    for key in ("batch", "to_warehouse", "ref", "order_id", "line_id", "reason"):
        if key in e and e[key] is not None:
            if not isinstance(e[key], str) or not e[key].strip():
                raise ValueError(f"{key} 必须是非空字符串")
    for key in ("package_fen", "share_fen", "return_fen"):
        if key in e and e[key] is not None:
            _int_value(e[key], key, 0)
    if e.get("return_fen") not in (None, 0) and typ not in RETURN_TYPES:
        raise ValueError("return_fen 只允许出现在退货/仅退款事件")
    if typ == "销售出库":
        if not e.get("order_id") or not e.get("line_id"):
            raise ValueError("销售出库必须带 order_id 与 line_id")
    if typ in RETURN_TYPES:
        if not e.get("ref"):
            raise ValueError("退货/仅退款必须带 ref")
    if typ == "调拨发出":
        if not e.get("to_warehouse"):
            raise ValueError("调拨发出必须带 to_warehouse")
        if e["to_warehouse"] == e["warehouse"]:
            raise ValueError("调出仓与调入仓不能相同")
    if typ == "调拨到达":
        if not e.get("ref") or not e.get("to_warehouse"):
            raise ValueError("调拨到达必须带 ref 与 to_warehouse")
    if typ == "成本调整":
        if not e.get("ref") or not e.get("batch"):
            raise ValueError("成本调整必须带 ref 与 batch")
        for key in ("closed", "confirmed"):
            if not isinstance(e.get(key), bool):
                raise ValueError(f"成本调整 {key} 必须是布尔值")
        if not e.get("confirmed"):
            raise ValueError("成本调整未确认")
        if not isinstance(e.get("reason"), str) or not e["reason"].strip():
            raise ValueError("成本调整必须填写原因")
    return e


def _load_context(client):
    ctx = {
        "products": client.list("商品", PRODUCT_FIELDS),
        "orders": client.list("订单", ORDER_FIELDS),
        "lines": client.list("订单行", LINE_FIELDS),
        "warehouses": client.list("仓库", WAREHOUSE_FIELDS),
        "monthly": client.list("月度经营", MONTHLY_FIELDS),
        "inventory": client.list("库存余额", INVENTORY_FIELDS),
        "flow": client.list("库存成本流水", FLOW_FIELDS),
    }
    ctx["product_by_sku"] = {}
    for row in ctx["products"]:
        sku = text(row.get("规格ID"))
        if not sku:
            continue
        if sku in ctx["product_by_sku"]:
            raise ValueError(f"商品规格ID重复: {sku}")
        ctx["product_by_sku"][sku] = row
    ctx["product_by_rid"] = {r["_record_id"]: r for r in ctx["products"]}
    ctx["wh_by_name"] = {}
    for row in ctx["warehouses"]:
        name = text(row.get("仓库名"))
        if not name:
            continue
        if name in ctx["wh_by_name"]:
            raise ValueError(f"仓库名重复: {name}")
        ctx["wh_by_name"][name] = row
    ctx["wh_by_rid"] = {r["_record_id"]: r for r in ctx["warehouses"]}
    ctx["order_by_id"] = {}
    for row in ctx["orders"]:
        oid = text(row.get("订单ID"))
        if not oid:
            continue
        if oid in ctx["order_by_id"]:
            raise ValueError(f"订单ID重复: {oid}")
        ctx["order_by_id"][oid] = row
    ctx["order_by_rid"] = {r["_record_id"]: r for r in ctx["orders"]}
    ctx["line_by_rid"] = {r["_record_id"]: r for r in ctx["lines"]}
    ctx["lines_by_order"] = {}
    for row in ctx["lines"]:
        linked = link_ids(row.get("订单"))
        for rid in linked:
            ctx["lines_by_order"].setdefault(rid, []).append(row)
        oid_text = text(row.get("订单ID文本"))
        if oid_text:
            order = ctx["order_by_id"].get(oid_text)
            if order:
                bucket = ctx["lines_by_order"].setdefault(order["_record_id"], [])
                if row not in bucket:
                    bucket.append(row)
    ctx["monthly_by_month"] = {}
    for row in ctx["monthly"]:
        month = text(row.get("月份"))
        if not month:
            continue
        if month in ctx["monthly_by_month"]:
            raise ValueError(f"月度经营月份重复: {month}")
        ctx["monthly_by_month"][month] = row
    ctx["inventory_by_rid"] = {r["_record_id"]: r for r in ctx["inventory"]}
    ctx["inventory_by_key"] = {}
    for row in ctx["inventory"]:
        product_ids = link_ids(row.get("货品"))
        wh_ids = link_ids(row.get("所属仓库"))
        if len(product_ids) != 1 or len(wh_ids) != 1:
            continue
        key = (product_ids[0], wh_ids[0])
        if key in ctx["inventory_by_key"]:
            raise ValueError(f"库存余额存在重复商品仓库行: {key}")
        ctx["inventory_by_key"][key] = row
    return ctx


def _recovery_verified(raw_result):
    if not isinstance(raw_result, str) or not raw_result:
        return False
    try:
        obj = json.loads(raw_result)
    except ValueError:
        return False
    if not isinstance(obj, dict):
        return False
    rec = obj.get("recovery")
    if isinstance(rec, dict):
        for key in ("verified", "rollback_verified", "恢复确认"):
            if rec.get(key) is True:
                return True
    for key in ("rollback_verified", "recovery_verified", "恢复确认"):
        if obj.get(key) is True:
            return True
    return False


def _parse_flow(flow_rows):
    completed = []
    rolled = {}
    legacy = []
    all_rows = []
    seen_ids = set()
    seen_seqs = set()
    for row in flow_rows:
        eid = text(row.get("事件编号"))
        if not eid:
            legacy.append(row)
            continue
        status = single(row.get("写入状态"))
        if status not in (COMPLETED_STATES | FAILED_BLOCK_STATES | ROLLED_BACK_STATES):
            raise ValueError(f"未知或空写入状态，禁止计划: {eid} ({status!r})")
        raw = row.get("事件内容")
        if not isinstance(raw, str) or not raw:
            raise ValueError(f"流水事件内容缺失: {eid}")
        try:
            event = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"流水事件内容不是 JSON: {eid}") from exc
        if not isinstance(event, dict) or event.get("id") != eid:
            raise ValueError(f"流水事件编号与内容不一致: {eid}")
        seq = _cell_int(row, "过账序号")
        if seq is None or seq <= 0:
            raise ValueError(f"流水缺少有效过账序号: {eid}")
        if eid in seen_ids:
            raise ValueError(f"流水事件ID冲突: {eid}")
        if seq in seen_seqs:
            raise ValueError(f"流水过账序号冲突: {seq}")
        seen_ids.add(eid)
        seen_seqs.add(seq)
        if status in FAILED_BLOCK_STATES:
            raise ValueError(f"存在未完成/待修复流水，禁止计划: {eid} ({status})")
        item = {"seq": seq, "row": row, "event": event, "record_id": row.get("_record_id")}
        all_rows.append(item)
        if status in ROLLED_BACK_STATES:
            if not _recovery_verified(row.get("过账结果")):
                raise ValueError(f"回滚状态未确认恢复，禁止重试: {eid}")
            rolled[eid] = item
        else:
            completed.append(item)
    all_seq = sorted(x["seq"] for x in all_rows)
    if all_seq != list(range(1, len(all_seq) + 1)):
        raise ValueError("流水过账序号存在缺口，禁止计划")
    completed.sort(key=lambda x: x["seq"])
    if [x["seq"] for x in completed] != list(range(1, len(completed) + 1)):
        raise ValueError("已过账流水过账序号存在缺口或回滚行占位，禁止计划")
    return completed, rolled, legacy


def _flow_signatures(flow_rows):
    sig = {}
    for row in flow_rows:
        eid = text(row.get("事件编号"))
        if not eid:
            continue
        sig[eid] = canonical({
            "seq": row.get("过账序号"),
            "status": single(row.get("写入状态")),
            "content": row.get("事件内容"),
            "result": row.get("过账结果"),
        })
    return sig


def _flow_fingerprint(flow_rows):
    return hashlib.sha256(canonical(_flow_signatures(flow_rows)).encode("utf-8")).hexdigest()


RESULT_CORE_FIELDS = (
    "过账序号", "status", "amount", "balance_qty", "balance_amount",
    "pending_delta", "warehouse_balances", "lots",
)


def _check_existing_replay(existing, replay_results):
    for item, res in zip(existing, replay_results):
        eid = item["event"]["id"]
        raw = item["row"].get("过账结果")
        if not isinstance(raw, str) or not raw:
            raise ValueError(f"既有流水缺少过账结果，拒绝追加: {eid}")
        try:
            stored = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"既有流水过账结果不是 JSON，拒绝追加: {eid}") from exc
        if not isinstance(stored, dict):
            raise ValueError(f"既有流水过账结果不是对象，拒绝追加: {eid}")
        for key, expected in res.items():
            if key not in stored or canonical(stored[key]) != canonical(expected):
                raise ValueError(f"既有流水重放结果不一致，拒绝追加: {eid}")
        row_status = single(item["row"].get("核算状态"))
        if row_status and row_status != res.get("status"):
            raise ValueError(f"既有流水核算状态与重放不一致，拒绝追加: {eid}")
        row_seq = _cell_int(item["row"], "过账序号")
        if row_seq != res.get("过账序号"):
            raise ValueError(f"既有流水过账序号与重放不一致，拒绝追加: {eid}")


def _source_record_id(ev):
    if ev.get("line_id"):
        return ev["line_id"]
    for value in (ev.get("id"), ev.get("ref")):
        if isinstance(value, str) and ":" in value:
            suffix = value.split(":", 1)[1]
            if suffix:
                return suffix
    return None


def _iso_time(tm):
    return tm.replace(" ", "T") + "+08:00"


def _month_of_time(tm):
    return tm[:7]


def _parse_cn_datetime(value, field="支付时间"):
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} 缺失")
    tz = _dt.timezone(_dt.timedelta(hours=8))
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return (_dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc) + _dt.timedelta(hours=8)).replace(tzinfo=tz)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError(f"{field} 时间戳非法") from exc
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError(f"{field} 为空")
        if re.fullmatch(r"\d+(?:\.\d+)?", raw):
            return _parse_cn_datetime(float(raw), field)
        text_value = raw.replace("/", "-")
        if text_value.endswith("Z"):
            text_value = text_value[:-1] + "+00:00"
        try:
            dt = _dt.datetime.fromisoformat(text_value)
        except ValueError as exc:
            raise ValueError(f"{field} 无法解析") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        else:
            dt = dt.astimezone(tz)
        return dt
    raise ValueError(f"{field} 格式非法")


def _order_month(order):
    raw = order.get("支付时间")
    if isinstance(raw, str):
        raw = text(raw)
    dt = _parse_cn_datetime(raw, "订单支付时间")
    return dt.strftime("%Y-%m")


def _month_status(ctx, month):
    row = ctx["monthly_by_month"].get(month)
    if not row:
        return None
    return single(row.get("结账状态"))


def _belongs_to_order(ctx, line, order):
    if order["_record_id"] in link_ids(line.get("订单")):
        return True
    return text(line.get("订单ID文本")) == text(order.get("订单ID"))


def _validate_sales(ctx, new_items, existing_events, fifo):
    existing_sale_by_line = {}
    for ev in existing_events:
        if ev.get("type") == "销售出库" and ev.get("line_id"):
            existing_sale_by_line[ev["line_id"]] = ev
    new_items_by_id = {it["event"]["id"]: it for it in new_items}
    by_order = {}
    for item in new_items:
        if item["event"]["type"] != "销售出库":
            continue
        ev = item["event"]
        order = ctx["order_by_id"].get(ev["order_id"])
        if not order:
            raise ValueError(f"订单不存在: {ev['order_id']}")
        line = ctx["line_by_rid"].get(ev["line_id"])
        if not line:
            raise ValueError(f"订单行不存在: {ev['line_id']}")
        if not _belongs_to_order(ctx, line, order):
            raise ValueError("line_id 不属于该订单")
        if single(order.get("发货状态")) == "已取消":
            raise ValueError("已取消订单不能销售出库")
        if single(line.get("库存口径")) == "历史不出库":
            raise ValueError("历史不出库订单行不能生成销售出库")
        if text(line.get("规格ID")) != ev["sku"]:
            raise ValueError("销售出库规格与订单行不一致")
        line_qty = _cell_int(line, "件数")
        if line_qty is None or line_qty <= 0:
            raise ValueError("订单行件数非法")
        if ev["qty"] != line_qty:
            raise ValueError("销售出库件数与订单行不一致")
        expected_wh = None
        override_ids = link_ids(line.get("发货仓库覆盖"))
        if override_ids:
            wh = ctx["wh_by_rid"].get(override_ids[0])
            if wh:
                expected_wh = text(wh.get("仓库名"))
        else:
            order_wh_ids = link_ids(order.get("发货仓库"))
            if order_wh_ids:
                wh = ctx["wh_by_rid"].get(order_wh_ids[0])
                if wh:
                    expected_wh = text(wh.get("仓库名"))
        if expected_wh and expected_wh != ev["warehouse"]:
            raise ValueError("销售出库仓库与订单实际发货仓不一致")
        if ev["line_id"] in existing_sale_by_line and existing_sale_by_line[ev["line_id"]]["id"] != ev["id"]:
            raise ValueError("订单行已有销售出库流水")
        if any(x["line_id"] == ev["line_id"] for x in by_order.setdefault(ev["order_id"], [])):
            raise ValueError("同一订单行重复销售出库")
        by_order[ev["order_id"]].append(ev)

    for order_id, sales in by_order.items():
        order = ctx["order_by_id"][order_id]
        order_lines = ctx["lines_by_order"].get(order["_record_id"], [])
        # 只有库存口径=计入库存的行参与销售完整性与包材分摊；历史不出库行完全排除
        order_lines = [
            line for line in order_lines
            if single(line.get("库存口径")) == "计入库存"
        ]
        if not order_lines:
            raise ValueError("订单没有计入库存的订单行")
        line_ids = {r["_record_id"] for r in order_lines}
        sale_line_ids = {ev["line_id"] for ev in sales}
        for line in order_lines:
            rid = line["_record_id"]
            if rid not in sale_line_ids and rid not in existing_sale_by_line:
                raise ValueError("销售出库整单不齐全，缺少计入库存订单行")
        package_values = {ev.get("package_fen", 81) for ev in sales}
        if len(package_values) != 1:
            raise ValueError("同一订单整单包材分不一致")
        package_fen = next(iter(package_values))
        if not isinstance(package_fen, int) or isinstance(package_fen, bool) or package_fen < 0:
            raise ValueError("整单包材分非法")
        existing_pkg = order.get("整单包材分")
        if not _is_blank(existing_pkg) and _cell_int(order, "整单包材分") != package_fen:
            raise ValueError("订单已冻结整单包材分与传入不一致")
        lines_arg = []
        for line in order_lines:
            qty = _cell_int(line, "件数")
            sku = text(line.get("规格ID"))
            if not sku or qty is None or qty <= 0:
                raise ValueError("订单行规格或件数非法")
            lines_arg.append({"id": line["_record_id"], "sku": sku, "qty": qty})
        shares = fifo.allocate(lines_arg, total_fen=package_fen)
        if not isinstance(shares, dict) or set(shares.keys()) != line_ids:
            raise ValueError("包材分摊返回不完整")
        if sum(int(v) for v in shares.values()) != package_fen:
            raise ValueError("包材分摊合计不等于整单包材分")
        for ev in sales:
            expected = shares[ev["line_id"]]
            if not isinstance(expected, int) or isinstance(expected, bool):
                raise ValueError("包材分摊值非法")
            if "share_fen" in ev and ev["share_fen"] != expected:
                raise ValueError("行包材分摊与订单行件数不一致")
            line = ctx["line_by_rid"][ev["line_id"]]
            existing_share = line.get("行包材分")
            if not _is_blank(existing_share) and _cell_int(line, "行包材分") != expected:
                raise ValueError("订单行已冻结行包材分与分摊不一致")
            item = new_items_by_id[ev["id"]]
            item["share_fen"] = expected
            item["package_fen"] = package_fen
            item["order_row"] = order
            item["line_row"] = line


def _validate_returns(ctx, new_items, all_events, result_by_id, event_by_id):
    # 只把“既有流水”和新批次按顺序累计，不能把后续新事件提前算入
    existing_ids = {item["event"]["id"] for item in new_items}
    prior = {}
    for ev in all_events:
        if ev.get("type") in RETURN_TYPES and ev.get("ref") and ev.get("id") not in existing_ids:
            prior[ev["ref"]] = prior.get(ev["ref"], 0) + int(ev.get("qty", 0))
    for item in new_items:
        ev = item["event"]
        if ev["type"] not in RETURN_TYPES:
            continue
        orig = event_by_id.get(ev["ref"])
        if not orig or orig.get("type") != "销售出库":
            raise ValueError("退货/仅退款 ref 必须指向销售出库")
        if int(ev.get("qty", 0)) + prior.get(ev["ref"], 0) > int(orig.get("qty", 0)):
            raise ValueError("退货累计数量超过原销售出库")
        order_id = ev.get("order_id") or orig.get("order_id")
        line_id = ev.get("line_id") or orig.get("line_id")
        if not order_id or not line_id:
            raise ValueError("退货/仅退款缺少原订单行关联")
        if ev.get("order_id") and ev["order_id"] != orig.get("order_id"):
            raise ValueError("退货订单与原销售不一致")
        if ev.get("line_id") and ev["line_id"] != orig.get("line_id"):
            raise ValueError("退货订单行与原销售不一致")
        if ev.get("sku") != orig.get("sku"):
            raise ValueError("退货规格与原销售不一致")
        orig_order = ctx["order_by_id"].get(order_id)
        if not orig_order:
            raise ValueError("退货原订单不存在")
        orig_line = ctx["line_by_rid"].get(line_id)
        if not orig_line:
            raise ValueError("退货原订单行不存在")
        if not _belongs_to_order(ctx, orig_line, orig_order):
            raise ValueError("退货原订单行不属于原订单")
        if single(orig_line.get("库存口径")) == "历史不出库":
            raise ValueError("历史不出库订单行不允许退货")
        if ev["type"] in RETURN_PHYSICAL_TYPES:
            expected_wh = None
            return_ids = link_ids(orig_line.get("退货仓库"))
            if return_ids:
                wh_row = ctx["wh_by_rid"].get(return_ids[0])
                if wh_row:
                    expected_wh = text(wh_row.get("仓库名"))
            if not expected_wh:
                override_ids = link_ids(orig_line.get("发货仓库覆盖"))
                if override_ids:
                    wh_row = ctx["wh_by_rid"].get(override_ids[0])
                    if wh_row:
                        expected_wh = text(wh_row.get("仓库名"))
            if not expected_wh:
                order_wh_ids = link_ids(orig_order.get("发货仓库"))
                if order_wh_ids:
                    wh_row = ctx["wh_by_rid"].get(order_wh_ids[0])
                    if wh_row:
                        expected_wh = text(wh_row.get("仓库名"))
            if not expected_wh:
                raise ValueError("无法确定订单行退货仓库或实际发货仓，请先核对")
            if ev["warehouse"] != expected_wh:
                raise ValueError(
                    f"退货仓与订单行退货仓库/默认实际发货仓不一致，请先核对: "
                    f"{ev['warehouse']} != {expected_wh}"
                )
        orig_res = result_by_id.get(orig["id"], {})
        item["order_id"] = order_id
        item["line_id"] = line_id
        item["orig_order"] = orig_order
        item["orig_line"] = orig_line
        item["orig_event"] = orig
        item["orig_result"] = orig_res
        prior[ev["ref"]] = prior.get(ev["ref"], 0) + int(ev.get("qty", 0))


def _validate_transfers(ctx, new_items, all_events, event_by_id):
    prior_arrive = {}
    for item in new_items:
        ev = item["event"]
        if ev["type"] != "调拨到达":
            continue
        ref = ev["ref"]
        orig = event_by_id[ref]
        if orig.get("type") != "调拨发出":
            raise ValueError("调拨到达 ref 必须指向调拨发出")
        if ev["sku"] != orig.get("sku"):
            raise ValueError("调拨到达规格不一致")
        if ev["warehouse"] != orig.get("warehouse"):
            raise ValueError("调拨到达原仓不一致")
        if ev["to_warehouse"] != orig.get("to_warehouse"):
            raise ValueError("调拨到达目的仓不一致")
        already = prior_arrive.get(ref, 0)
        if already + ev["qty"] > int(orig.get("qty", 0)):
            raise ValueError("调拨到达累计数量超过调出数量")
        prior_arrive[ref] = already + ev["qty"]
        item["orig_event"] = orig


def _adjust_gap(item, orig_event, orig_result):
    """max_gap 只算负库存缺额，不把缺价批次误算成缺口。"""
    if orig_result.get("gap_qty") is not None:
        return _qty_int(orig_result.get("gap_qty"), "缺口数量")
    lots = orig_result.get("lots") or []
    covered = 0
    for lot in lots:
        if lot.get("qty") is not None:
            covered += int(lot.get("qty", 0))
    return max(0, int(orig_event.get("qty", 0)) - covered)


def _known_part_amount(orig_result):
    total = Decimal("0")
    for lot in orig_result.get("lots") or []:
        if lot.get("unit_cost") is None:
            continue
        if lot.get("amount") is not None:
            total += Decimal(str(lot["amount"]))
        elif lot.get("qty") is not None:
            total += Decimal(str(lot["qty"])) * Decimal(str(lot["unit_cost"]))
    return total


def _has_unpriced_lot(orig_result):
    return any(lot.get("unit_cost") is None for lot in (orig_result.get("lots") or []))


def _validate_adjustments(ctx, new_items, all_events, result_by_id, event_by_id, new_item_ids):
    prior_qty = {}
    for ev in all_events:
        if ev.get("type") == "成本调整" and ev.get("id") not in new_item_ids:
            prior_qty[ev.get("ref")] = prior_qty.get(ev.get("ref"), 0) + int(ev.get("qty", 0))
    for item in new_items:
        ev = item["event"]
        if ev["type"] != "成本调整":
            continue
        orig = event_by_id.get(ev["ref"])
        if not orig or orig.get("type") != "销售出库":
            raise ValueError("成本调整 ref 必须指向销售出库")
        orig_res = result_by_id.get(orig["id"], {})
        if orig_res.get("status") not in {"暂估", "成本待补", "待核对"}:
            raise ValueError("仅暂估或成本待补/待核对销售出库允许成本调整")
        max_gap = _adjust_gap(item, orig, orig_res)
        used = prior_qty.get(ev["ref"], 0)
        if used + ev["qty"] > max_gap:
            raise ValueError("成本调整数量超过原缺口或重复调整")
        purchase = None
        orig_idx = next((i for i, x in enumerate(all_events) if x.get("id") == orig.get("id")), -1)
        for p_idx, pe in enumerate(all_events):
            if pe.get("type") != "采购入库":
                continue
            batch = pe.get("batch") or pe.get("id")
            if batch != ev["batch"]:
                continue
            later = pe.get("time", "") > orig.get("time", "")
            same_time_later = pe.get("time", "") == orig.get("time", "") and p_idx > orig_idx
            if later or same_time_later:
                purchase = pe
                break
        if not purchase or purchase.get("unit_cost") is None:
            raise ValueError("成本调整 batch 必须对应后到采购入库批次")
        new_cost = _dec(purchase.get("unit_cost"), "采购 unit_cost")
        old_cost = None
        if orig_res.get("status") == "暂估":
            if orig.get("standard_cost") is not None:
                old_cost = _dec(orig.get("standard_cost"), "原 standard_cost")
            elif orig.get("unit_cost") is not None:
                old_cost = _dec(orig.get("unit_cost"), "原 unit_cost")
            else:
                raise ValueError("暂估成本调整缺少原标准成本")
        elif orig_res.get("status") == "待核对" and orig.get("standard_cost") is not None:
            old_cost = _dec(orig.get("standard_cost"), "原 standard_cost")
        q = Decimal(ev["qty"])
        fifo_delta = (new_cost - old_cost) * q if old_cost is not None else new_cost * q
        orig_order = ctx["order_by_id"].get(orig.get("order_id"))
        if not orig_order:
            raise ValueError("成本调整原订单不存在")
        orig_month = _order_month(orig_order)
        event_month = _month_of_time(ev["time"])
        if ev["closed"]:
            if _month_status(ctx, orig_month) != "已结账":
                raise ValueError("closed=True 但原订单支付月份不是已结账")
            if event_month == orig_month:
                raise ValueError("已结账成本调整事件当月必须不同于原结账月")
            if _month_status(ctx, event_month) != "未结账":
                raise ValueError("已结账成本调整事件当月必须明确未结账")
            month_row = ctx["monthly_by_month"][event_month]
        else:
            if _month_status(ctx, orig_month) != "未结账":
                raise ValueError("closed=False 需要原订单支付月份明确未结账")
            if _month_status(ctx, event_month) == "已结账":
                raise ValueError("成本调整事件当月已结账")
            month_row = None
        orig_line = ctx["line_by_rid"].get(orig.get("line_id"))
        if not ev["closed"] and orig_line is not None and single(orig_line.get("核算状态")) in {"已过账", "已核算"}:
            raise ValueError("已确认已过账/已核算订单行禁止成本调整改成本")
        known_part = _known_part_amount(orig_res)
        if orig_res.get("amount") is not None:
            effective = fifo_delta
        else:
            missing_known = Decimal("0")
            if used == 0:
                recognized = Decimal("0")
                if orig_line is not None and not _is_blank(orig_line.get("批次商品成本")):
                    recognized = _dec_cell(orig_line.get("批次商品成本"), "批次商品成本") or Decimal("0")
                missing_known = max(Decimal("0"), known_part - recognized)
            estimate_base = old_cost * q if old_cost is not None else Decimal("0")
            effective = missing_known + estimate_base + fifo_delta
        item["orig_event"] = orig
        item["orig_result"] = orig_res
        item["orig_order"] = orig_order
        item["orig_line"] = orig_line
        item["order_id"] = orig.get("order_id")
        item["line_id"] = orig.get("line_id")
        item["delta"] = fifo_delta
        item["fifo_delta"] = fifo_delta
        item["known_part"] = known_part
        item["effective_delta"] = effective
        item["orig_month"] = orig_month
        item["event_month"] = event_month
        item["month_row"] = month_row
        item["max_gap"] = max_gap
        item["_prior_adjust"] = used
        prior_qty[ev["ref"]] = used + ev["qty"]


def _check_closed_protection(ctx, new_items):
    for item in new_items:
        ev = item["event"]
        if ev["type"] == "成本调整":
            continue
        event_month = _month_of_time(ev["time"])
        if _month_status(ctx, event_month) == "已结账":
            raise ValueError("已结账月份禁止回插或改账")
        order = None
        if ev.get("order_id"):
            order = ctx["order_by_id"].get(ev["order_id"])
        if order is None and item.get("order_id"):
            order = ctx["order_by_id"].get(item["order_id"])
        if order:
            om = _order_month(order)
            if _month_status(ctx, om) == "已结账":
                raise ValueError("订单所属已结账月份受保护")


class _Workspace:
    def __init__(self, ctx):
        self.ctx = ctx
        self.targets = {}
        self.flow_actions = []
        self.skipped = []

    def target(self, table, row):
        rid = row["_record_id"]
        key = (table, rid)
        if key not in self.targets:
            self.targets[key] = {
                "table": table,
                "record_id": rid,
                "before": copy.deepcopy(row),
                "fields": {},
            }
        return self.targets[key]

    def set(self, table, row, field, value):
        t = self.target(table, row)
        t["fields"][field] = value

    def working(self, table, row, field):
        t = self.targets.get((table, row["_record_id"]))
        if t and field in t["fields"]:
            return t["fields"][field]
        return row.get(field)


def _parse_batches_text(raw):
    if _is_blank(raw):
        return {"出库": [], "退回": []}
    if isinstance(raw, str):
        try:
            obj = json.loads(raw)
        except ValueError:
            raise ValueError("订单行批次明细不是 JSON")
    else:
        obj = raw
    if isinstance(obj, list):
        return {"出库": obj, "退回": []}
    if isinstance(obj, dict):
        return {"出库": list(obj.get("出库") or []), "退回": list(obj.get("退回") or [])}
    raise ValueError("订单行批次明细格式非法")


def _preserve_status(existing, result_status):
    ex = single(existing)
    if ex in STATUSES:
        return ex
    return result_status


def _build_actions(ctx, new_items, workspace, fifo):
    last_result = {}
    for item in new_items:
        ev = item["event"]
        res = item["result"]
        if ev["type"] != "成本调整":
            last_result[ev["sku"]] = res

    # 商品公司结存 + 库存余额分仓结存
    for sku, res in last_result.items():
        product = ctx["product_by_sku"][sku]
        if res.get("balance_qty") is None:
            raise ValueError("结果缺少 balance_qty")
        workspace.set("商品", product, "批次库存件数", int(res["balance_qty"]))
        ba = res.get("balance_amount")
        workspace.set("商品", product, "批次库存金额", _money_num(Decimal(ba)) if ba is not None else None)
        wb = res.get("warehouse_balances")
        if not isinstance(wb, dict):
            raise ValueError("结果缺少 warehouse_balances")
        for wh_name, bal in wb.items():
            if wh_name == "在途":
                continue
            wh_row = ctx["wh_by_name"].get(wh_name)
            if not wh_row:
                raise ValueError(f"仓库不存在于仓库表: {wh_name}")
            key = (product["_record_id"], wh_row["_record_id"])
            inv_row = ctx["inventory_by_key"].get(key)
            if not inv_row:
                raise ValueError(f"库存余额缺少已有行，拒绝新建: {sku} @ {wh_name}")
            if not isinstance(bal, dict) or bal.get("qty") is None:
                raise ValueError(f"分仓结存非法: {sku} @ {wh_name}")
            workspace.set("库存余额", inv_row, "批次库存件数", int(bal["qty"]))
            amt = bal.get("amount")
            workspace.set("库存余额", inv_row, "批次库存金额", _money_num(Decimal(amt)) if amt is not None else None)

    adjustments = []
    # 订单与订单行
    for item in new_items:
        ev = item["event"]
        res = item["result"]
        typ = ev["type"]
        if typ == "销售出库":
            order = item["order_row"]
            line = item["line_row"]
            share = item["share_fen"]
            package_fen = item["package_fen"]
            workspace.set("订单", order, "整单包材分", package_fen)
            workspace.set("订单行", line, "行包材分", share)
            amount = res.get("amount")
            if amount is not None:
                positive = abs(Decimal(str(amount)))
                existing_cost = line.get("批次商品成本")
                if not _is_blank(existing_cost) and _cell_dec(line, "批次商品成本") != positive:
                    raise ValueError("订单行批次商品成本冲突")
                workspace.set("订单行", line, "批次商品成本", _money_num(positive))
            batches = canonical({"出库": list(res.get("lots") or []), "退回": []})
            existing_batches = line.get("批次明细")
            if not _is_blank(existing_batches) and canonical(_parse_batches_text(existing_batches)) != canonical(_parse_batches_text(batches)):
                raise ValueError("订单行批次明细冲突")
            workspace.set("订单行", line, "批次明细", batches)
            workspace.set("订单行", line, "核算状态", res.get("status"))
        elif typ in RETURN_TYPES:
            order = ctx["order_by_id"][item["order_id"]]
            line = ctx["line_by_rid"][item["line_id"]]
            if res.get("status") != "待核对":
                if typ == "退货入库":
                    cur_qty = _cell_int({"x": workspace.working("订单行", line, "退货入库件数")}, "x", 0)
                    workspace.set("订单行", line, "退货入库件数", cur_qty + int(ev["qty"]))
                    cur_cost = workspace.working("订单行", line, "退回商品成本")
                    cur_cost_d = _dec_cell(cur_cost, "退回商品成本") or Decimal("0")
                    cur_cost_d += Decimal(str(res["amount"]))
                    workspace.set("订单行", line, "退回商品成本", _money_num(cur_cost_d))
                    existing_batches = workspace.working("订单行", line, "批次明细")
                    batches = _parse_batches_text(existing_batches)
                    batches["退回"].extend(list(res.get("lots") or []))
                    workspace.set("订单行", line, "批次明细", canonical(batches))
                elif typ == "退货损坏":
                    cur_dmg = _cell_int({"x": workspace.working("订单行", line, "损坏件数")}, "x", 0)
                    workspace.set("订单行", line, "损坏件数", cur_dmg + int(ev["qty"]))
                workspace.set(
                    "订单行", line, "核算状态",
                    _preserve_status(workspace.working("订单行", line, "核算状态"), res.get("status")),
                )
                if ev.get("return_fen"):
                    cur_fen = _cell_int({"x": workspace.working("订单", order, "退货运费分")}, "x", 0)
                    workspace.set("订单", order, "退货运费分", cur_fen + int(ev["return_fen"]))
        elif typ == "成本调整":
            known_part = item.get("known_part", Decimal("0"))
            fifo_delta = item.get("fifo_delta", Decimal("0"))
            if ev["closed"]:
                month_row = item["month_row"]
                cur = workspace.working("月度经营", month_row, "结账后调整")
                before_d = _dec_cell(cur, "结账后调整") or Decimal("0")
                impact = item["effective_delta"]
                after_d = before_d + impact
                workspace.set("月度经营", month_row, "结账后调整", _money_num(after_d))
                item["effective_applied"] = impact
                adjustments.append({
                    "event_id": ev["id"], "ref": ev["ref"], "closed": True,
                    "month": item["event_month"], "original_month": item["orig_month"],
                    "before": _money(before_d), "after": _money(after_d),
                    "impact": _money(impact), "fifo_delta": _money(fifo_delta),
                    "known_part": _money(known_part),
                })
            else:
                line = item.get("orig_line") or (
                    ctx["line_by_rid"].get(item.get("line_id")) if item.get("line_id") else None
                )
                if not line:
                    raise ValueError("未结账成本调整缺少原订单行")
                cur = workspace.working("订单行", line, "批次商品成本")
                if not _is_blank(cur):
                    base = _dec_cell(cur, "批次商品成本") or Decimal("0")
                else:
                    orig_amt = item["orig_result"].get("amount")
                    base = abs(Decimal(str(orig_amt))) if orig_amt is not None else Decimal("0")
                impact = item["effective_delta"]
                after_d = base + impact
                if after_d < 0:
                    raise ValueError("成本调整后订单行成本为负")
                workspace.set("订单行", line, "批次商品成本", _money_num(after_d))
                prior_status = single(workspace.working("订单行", line, "核算状态")) or single(item["orig_result"].get("status"))
                used = item.get("_prior_adjust", 0) + int(ev["qty"])
                can_close = (
                    prior_status in {"暂估", "成本待补"}
                    and item["orig_result"].get("status") != "待核对"
                    and not _has_unpriced_lot(item["orig_result"])
                    and used >= item.get("max_gap", 0)
                )
                workspace.set("订单行", line, "核算状态", "已过账" if can_close else prior_status)
                item["effective_applied"] = impact
                adjustments.append({
                    "event_id": ev["id"], "ref": ev["ref"], "closed": False,
                    "month": item["orig_month"], "original_month": item["orig_month"],
                    "before": _money(base), "after": _money(after_d),
                    "impact": _money(impact), "fifo_delta": _money(fifo_delta),
                    "known_part": _money(known_part),
                })

    # 流水动作
    for item in new_items:
        ev = item["event"]
        res = item["result"]
        typ = ev["type"]
        product = ctx["product_by_sku"][ev["sku"]]
        wh = ctx["wh_by_name"][ev["warehouse"]]
        fields = {}
        fields["事件编号"] = ev["id"]
        fields["过账序号"] = item["seq"]
        fields["事件内容"] = canonical(ev)
        fields["批次明细"] = canonical(res.get("lots") or [])
        fields["核算状态"] = res.get("status")
        fields["业务类型"] = typ
        fields["写入状态"] = "已过账"
        if typ in OLD_TYPE_OPTIONS:
            fields["类型"] = typ
        source_type = SOURCE_TYPE_MAP.get(typ)
        if source_type:
            fields["来源类型"] = source_type
        src = _source_record_id(ev)
        if src:
            fields["来源单号"] = src
        fields["商品"] = [product["_record_id"]]
        fields["仓库"] = [wh["_record_id"]]
        fields["过账时间"] = _iso_time(ev["time"])
        if typ == "成本调整" and ev.get("reason"):
            fields["备注"] = ev["reason"]

        qty_val = QTY_SIGN[typ] * int(ev["qty"])
        fields["数量"] = qty_val
        if typ == "成本调整":
            impact = item.get("effective_applied", item.get("effective_delta", Decimal("0")))
            amt_d = -Decimal(str(impact))
        else:
            raw_amt = res.get("amount")
            amt_d = None if raw_amt is None else Decimal(str(raw_amt))
        if amt_d is None:
            fields["金额"] = None
            fields["单位成本"] = None
        else:
            fields["金额"] = _money_num(amt_d)
            if qty_val != 0:
                fields["单位成本"] = _money_num(abs(amt_d) / Decimal(abs(qty_val)))
            else:
                fields["单位成本"] = 0
        fields["结存数量"] = res.get("balance_qty")
        ba = res.get("balance_amount")
        fields["结存金额"] = _money_num(Decimal(ba)) if ba is not None else None
        done_fields = dict(fields)
        done_fields["过账结果"] = canonical(res)
        action = {
            "kind": "update" if item.get("reuse_row") else "create",
            "record_id": item["reuse_row"].get("_record_id") if item.get("reuse_row") else None,
            "before": copy.deepcopy(item["reuse_row"]) if item.get("reuse_row") else None,
            "event_id": ev["id"],
            "seq": item["seq"],
            "result": res,
            "initial_fields": None,
            "done_fields": done_fields,
            "old_fields": fields,
        }
        workspace.flow_actions.append(action)
    return adjustments


def _target_actions(workspace):
    return [workspace.targets[key] for key in sorted(workspace.targets.keys())]


def _rollback_snapshot(targets, flow_actions):
    snap = {"targets": [], "flow": []}
    for t in targets:
        before = t["before"]
        snap["targets"].append({
            "table": t["table"],
            "record_id": t["record_id"],
            "fields": {k: copy.deepcopy(before.get(k)) for k in t["fields"].keys()},
        })
    for a in flow_actions:
        snap["flow"].append({
            "event_id": a["event_id"],
            "kind": a["kind"],
            "before": copy.deepcopy(a["before"]) if a["before"] else None,
        })
    return snap


def _attach_rollback(plan_actions, flow_actions):
    snapshot = _rollback_snapshot(plan_actions, flow_actions)
    for a in flow_actions:
        initial = dict(a["done_fields"])
        initial["写入状态"] = "写入中"
        # build.py 的结存 lookup 会汇总所有流水数量/金额；写入中必须先置 0，完成时再写真实数
        initial["数量"] = 0
        initial["金额"] = 0
        initial["过账结果"] = canonical({
            "result": a["result"],
            "rollback": snapshot,
        })
        a["initial_fields"] = initial


def plan(client, events):
    if not isinstance(events, list):
        raise ValueError("events 必须是列表")
    validated = [_validate_event(ev) for ev in events]
    ids = [ev["id"] for ev in validated]
    if len(set(ids)) != len(ids):
        raise ValueError("输入事件 id 重复")
    ctx = _load_context(client)
    existing, rolled, _legacy = _parse_flow(ctx["flow"])
    existing_by_id = {x["event"]["id"]: x for x in existing}
    rolled_by_id = {k: v for k, v in rolled.items()}
    existing_events = [copy.deepcopy(x["event"]) for x in existing]
    existing_sale_ids = {x["event"]["id"] for x in existing}

    new_items = []
    skipped = []
    for ev in validated:
        eid = ev["id"]
        if eid in existing_by_id:
            old = existing_by_id[eid]["event"]
            if canonical(old) == canonical(ev):
                skipped.append(eid)
                continue
            raise ValueError(f"事件编号已存在且内容冲突: {eid}")
        if eid in rolled_by_id:
            old = rolled_by_id[eid]["event"]
            if canonical(old) != canonical(ev):
                raise ValueError(f"已回滚流水事件编号内容冲突: {eid}")
            reuse = rolled_by_id[eid]["row"]
        else:
            reuse = None
        new_items.append({"event": ev, "reuse_row": reuse})

    # 时间顺序与过账序号：只能追加，同秒按输入顺序
    last_time = None
    for item in existing:
        t = item["event"].get("time", "")
        if last_time is not None and t < last_time:
            raise ValueError("既有流水时间倒序，无法确定重放顺序")
        last_time = t
    prev_time = last_time
    active_count = len(existing)
    reuse_rids = {it["reuse_row"].get("_record_id") for it in new_items if it.get("reuse_row")}
    occupied_seq = {rec["seq"]: rec["record_id"] for rec in rolled_by_id.values()}
    remaining_occupied = {seq for seq, rid in occupied_seq.items() if rid not in reuse_rids}
    target_seqs = [active_count + 1 + i for i in range(len(new_items))]
    if len(set(target_seqs)) != len(target_seqs) or (set(target_seqs) & remaining_occupied):
        raise ValueError("过账序号冲突，需先处理未重试的回滚流水")
    for item, target_seq in zip(new_items, target_seqs):
        t = item["event"]["time"]
        if prev_time is not None and t < prev_time:
            raise ValueError("禁止回插旧时间，时间同秒按输入次序追加")
        prev_time = t
        item["seq"] = target_seq

    # 静态校验
    fifo = _fifo()
    for item in new_items:
        ev = item["event"]
        if ev["sku"] not in ctx["product_by_sku"]:
            raise ValueError(f"商品规格不存在: {ev['sku']}")
        if ev["warehouse"] not in ctx["wh_by_name"]:
            raise ValueError(f"仓库不存在: {ev['warehouse']}")
        if ev.get("to_warehouse") and ev["to_warehouse"] not in ctx["wh_by_name"]:
            raise ValueError(f"目的仓不存在: {ev['to_warehouse']}")
    _validate_sales(ctx, new_items, existing_events, fifo)

    combined_events = existing_events + [copy.deepcopy(it["event"]) for it in new_items]
    event_pos = {ev["id"]: idx for idx, ev in enumerate(combined_events)}
    offset = len(existing_events)
    for idx, item in enumerate(new_items):
        ev = item["event"]
        if ev["type"] in RETURN_TYPES or ev["type"] in {"调拨到达", "成本调整"}:
            ref = ev.get("ref")
            pos = event_pos.get(ref)
            if pos is None:
                raise ValueError("ref 指向的事件不存在")
            if pos >= offset + idx:
                raise ValueError("ref 必须指向更早的输入事件，禁止同秒回插")
    all_results = fifo.replay(combined_events)
    if not isinstance(all_results, list) or len(all_results) != len(combined_events):
        raise ValueError("fifo.replay 返回长度不一致")
    for r in all_results:
        if not isinstance(r, dict):
            raise ValueError("fifo.replay 返回非字典")
        try:
            json.dumps(r, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("fifo.replay 结果不可 JSON 序列化") from exc
    result_by_id = {ev["id"]: res for ev, res in zip(combined_events, all_results)}
    event_by_id = {ev["id"]: ev for ev in combined_events}
    _check_existing_replay(existing, all_results[:len(existing)])
    new_item_ids = {it["event"]["id"] for it in new_items}
    _validate_returns(ctx, new_items, combined_events, result_by_id, event_by_id)
    _validate_transfers(ctx, new_items, combined_events, event_by_id)
    _validate_adjustments(ctx, new_items, combined_events, result_by_id, event_by_id, new_item_ids)
    _check_closed_protection(ctx, new_items)

    # 新结果
    new_results = all_results[offset:]
    for item, res in zip(new_items, new_results):
        item["result"] = res
        ev = item["event"]
        typ = ev["type"]
        if res.get("过账序号") is not None and int(res["过账序号"]) != item["seq"]:
            raise ValueError(f"重放过账序号与持久化序号不一致: {ev['id']}")
        status = res.get("status")
        if not isinstance(status, str) or status not in STATUSES:
            raise ValueError(f"结果核算状态非法: {status!r}")
        for key in ("balance_qty", "balance_amount", "lots", "amount"):
            if key not in res:
                raise ValueError(f"结果缺少字段: {key}")
        if not isinstance(res.get("lots"), list):
            raise ValueError("结果 lots 必须是列表")
        if typ == "成本调整":
            if status != "已过账":
                raise ValueError(f"成本调整结果状态必须为已过账: {status}")
            computed = item["delta"]
            if res.get("delta") is None:
                res["delta"] = _money(computed)
            else:
                try:
                    got = Decimal(str(res["delta"]))
                except InvalidOperation as exc:
                    raise ValueError("结果 delta 非法") from exc
                if got != computed.quantize(MONEY_Q, rounding=ROUND_HALF_UP):
                    raise ValueError("结果 delta 与后到采购差额不一致")
            raw_amount = res.get("amount")
            if raw_amount is None:
                raise ValueError("成本调整结果缺少金额")
            got_amount = _result_amount(raw_amount, "成本调整结果金额")
            expected_amount = -computed.quantize(MONEY_Q, rounding=ROUND_HALF_UP)
            if got_amount != expected_amount:
                raise ValueError("成本调整结果金额方向或数值与差额不一致")
        else:
            _check_result_amount(typ, status, res.get("amount"))

    ws = _Workspace(ctx)
    adjustments = _build_actions(ctx, new_items, ws, fifo)
    targets = _target_actions(ws)
    _attach_rollback(targets, ws.flow_actions)

    # 缓存冲突检查参考
    existing_sigs = {}
    for row in ctx["flow"]:
        eid = text(row.get("事件编号"))
        if not eid:
            continue
        existing_sigs[eid] = canonical({
            "seq": row.get("过账序号"), "status": single(row.get("写入状态")),
            "content": row.get("事件内容"), "result": row.get("过账结果"),
        })
    payload = {
        "base": bound_base_token(),
        "new_events": [it["event"] for it in new_items],
        "results": new_results,
        "skipped": skipped,
        "actions": {"targets": targets, "flow": ws.flow_actions},
        "adjustments": adjustments,
        "existing_flow": existing_sigs,
        "flow_fingerprint": _flow_fingerprint(ctx["flow"]),
    }
    digest = hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()
    return {
        "digest": digest,
        "results": new_results,
        "skipped": skipped,
        "actions": {"targets": targets, "flow": ws.flow_actions},
        "adjustments": adjustments,
        "existing_flow": existing_sigs,
        "flow_fingerprint": payload["flow_fingerprint"],
        "seq": [it["seq"] for it in new_items],
        "events": [it["event"] for it in new_items],
    }


class _FileLock:
    def __init__(self):
        self.path = os.environ.get("POSTING_LOCK_FILE") or os.path.join(
            tempfile.gettempdir(), f"posting-{binding_lock_key()}.lock"
        )
        self.fd = None

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise ValueError("过账文件锁已被占用") from exc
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


def _verify_before(client, p):
    fresh = _load_context(client)
    fresh_sigs = {}
    for row in fresh["flow"]:
        eid = text(row.get("事件编号"))
        if not eid:
            continue
        fresh_sigs[eid] = canonical({
            "seq": row.get("过账序号"), "status": single(row.get("写入状态")),
            "content": row.get("事件内容"), "result": row.get("过账结果"),
        })
    if fresh_sigs != p["existing_flow"]:
        raise ValueError("流水在预演后发生变化，拒绝写入")
    fresh_by_table = {
        "商品": fresh["product_by_rid"],
        "订单": fresh["order_by_rid"],
        "订单行": fresh["line_by_rid"],
        "库存余额": fresh["inventory_by_rid"],
        "月度经营": {r["_record_id"]: r for r in fresh["monthly"]},
    }
    for t in p["actions"]["targets"]:
        cur = fresh_by_table.get(t["table"], {}).get(t["record_id"])
        if cur is None or canonical(cur) != canonical(t["before"]):
            raise ValueError(f"目标记录已变化: {t['table']}.{t['record_id']}")


def _readback_ok(client, actions, created_ids):
    fresh = _load_context(client)
    by_table = {
        "商品": fresh["product_by_rid"],
        "订单": fresh["order_by_rid"],
        "订单行": fresh["line_by_rid"],
        "库存余额": fresh["inventory_by_rid"],
        "月度经营": {r["_record_id"]: r for r in fresh["monthly"]},
    }
    for t in actions["targets"]:
        row = by_table.get(t["table"], {}).get(t["record_id"])
        if row is None:
            return False, f"目标记录丢失: {t['table']}.{t['record_id']}"
        for field, expected in t["fields"].items():
            if not _values_equal(field, expected, row.get(field)):
                return False, f"读回不一致: {t['table']}.{field}"
    fresh_flow_by_id = {r.get("_record_id"): r for r in fresh["flow"]}
    for a, rid in zip(actions["flow"], created_ids):
        row = fresh_flow_by_id.get(rid)
        if row is None:
            return False, f"流水记录丢失: {a['event_id']}"
        for field in ("事件编号", "过账序号", "写入状态", "核算状态", "业务类型", "过账结果", "数量", "金额"):
            expected = a["done_fields"].get(field)
            if not _values_equal(field, expected, row.get(field)):
                return False, f"流水读回不一致: {a['event_id']}.{field}"
    return True, ""


def _ctx_maps(fresh):
    return {
        "商品": fresh["product_by_rid"],
        "订单": fresh["order_by_rid"],
        "订单行": fresh["line_by_rid"],
        "库存余额": fresh["inventory_by_rid"],
        "月度经营": {r["_record_id"]: r for r in fresh["monthly"]},
    }, {r.get("_record_id"): r for r in fresh["flow"]}


def _recovery_info(attempted_targets, created_flow, exc, verified, details, phase):
    return {
        "verified": bool(verified),
        "phase": phase,
        "error": str(exc),
        "details": list(details),
        "targets": [
            {
                "table": t["table"],
                "record_id": t["record_id"],
                "attempted_fields": sorted(t["fields"].keys()),
                "before": {k: copy.deepcopy(t["before"].get(k)) for k in t["fields"].keys()},
            }
            for t in attempted_targets
        ],
        "flow": [
            {"event_id": a["event_id"], "kind": a["kind"], "record_id": rid}
            for a, rid, _b in created_flow
        ],
    }


def _mark_flow_failed(client, attempted_targets, flow_actions, created_flow, exc, details, phase):
    info = _recovery_info(attempted_targets, created_flow, exc, False, details, phase)
    snapshot = _rollback_snapshot(attempted_targets, flow_actions)
    for action, rid, _before in reversed(created_flow):
        try:
            payload = canonical({
                "result": action["result"],
                "rollback": snapshot,
                "recovery": info,
            })
            client.update("库存成本流水", rid, {
                "写入状态": "待修复",
                "数量": 0,
                "金额": 0,
                "过账结果": payload,
            })
        except Exception:
            # 写不回待修复则保留原写入中/状态，阻止重试即可
            pass


def _rollback(client, attempted_targets, flow_actions, created_flow, exc):
    """失败关闭恢复：读回、校验、写入、核对全部确认后才标已回滚，否则保留待修复/写入中。"""
    snapshot = _rollback_snapshot(attempted_targets, flow_actions)
    details = []

    def fail(phase, msg):
        details.append(msg)
        _mark_flow_failed(client, attempted_targets, flow_actions, created_flow, exc, details, phase)
        return False, msg

    try:
        fresh = _load_context(client)
        by_table, flow_by_id = _ctx_maps(fresh)
    except Exception as read_exc:
        return fail("read_before_restore", f"无法读回恢复目标: {read_exc}")

    target_patches = []
    for t in reversed(attempted_targets):
        current = by_table.get(t["table"], {}).get(t["record_id"])
        if current is None:
            return fail("validate_target", f"需恢复记录消失: {t['table']}.{t['record_id']}")
        patch = {}
        for field, expected_new in t["fields"].items():
            before_val = t["before"].get(field)
            cur = current.get(field)
            if _values_equal(field, expected_new, cur):
                if not _values_equal(field, before_val, cur):
                    patch[field] = copy.deepcopy(before_val)
            elif _values_equal(field, before_val, cur):
                continue
            else:
                return fail(
                    "validate_field",
                    f"恢复字段已被他人改动，拒绝覆盖: {t['table']}.{t['record_id']}.{field}",
                )
        if patch:
            target_patches.append((t, patch))

    for action, rid, before in created_flow:
        current = flow_by_id.get(rid)
        if current is None:
            return fail("validate_flow", f"需恢复流水记录消失: {action['event_id']}")
        if text(current.get("事件编号")) != action["event_id"]:
            return fail("validate_flow", f"恢复流水事件ID冲突: {action['event_id']}")
        status = single(current.get("写入状态"))
        if status not in {"写入中", "已过账", "已回滚"}:
            return fail("validate_flow", f"恢复流水状态被他人改动: {action['event_id']} ({status!r})")

    try:
        for t, patch in target_patches:
            client.update(t["table"], t["record_id"], patch)
    except Exception as write_exc:
        return fail("restore_write", f"恢复写入异常: {write_exc}")

    try:
        fresh2 = _load_context(client)
        by_table2, _ = _ctx_maps(fresh2)
    except Exception as read_exc:
        return fail("read_after_restore", f"恢复后无法读回核对: {read_exc}")

    for t in attempted_targets:
        row2 = by_table2.get(t["table"], {}).get(t["record_id"])
        if row2 is None:
            return fail("verify_missing", f"恢复后记录消失: {t['table']}.{t['record_id']}")
        for field in t["fields"].keys():
            before_val = t["before"].get(field)
            if not _values_equal(field, before_val, row2.get(field)):
                return fail(
                    "verify_target",
                    f"恢复结果核对不一致: {t['table']}.{t['record_id']}.{field}",
                )

    recovery_ok = _recovery_info(attempted_targets, created_flow, exc, True, details, "verified")
    try:
        for action, rid, before in reversed(created_flow):
            current = flow_by_id.get(rid)
            if action["kind"] == "create":
                patch = {
                    "写入状态": "已回滚",
                    "数量": 0,
                    "金额": 0,
                    "过账结果": canonical({
                        "result": action["result"],
                        "rollback": snapshot,
                        "recovery": recovery_ok,
                    }),
                }
                client.update("库存成本流水", rid, patch)
            else:
                patch = {}
                for k, init_v in action["initial_fields"].items():
                    cur = (current or {}).get(k)
                    done_v = action["done_fields"].get(k)
                    if _values_equal(k, init_v, cur) or _values_equal(k, done_v, cur):
                        patch[k] = copy.deepcopy((before or {}).get(k))
                    else:
                        return fail("validate_flow_restore", f"流水恢复字段被他人改动: {action['event_id']}.{k}")
                patch["写入状态"] = "已回滚"
                patch["数量"] = 0
                patch["金额"] = 0
                client.update("库存成本流水", rid, patch)
    except Exception as write_exc:
        return fail("flow_mark_write", f"写回滚状态异常: {write_exc}")

    try:
        fresh3 = _load_context(client)
        _, flow_by_id3 = _ctx_maps(fresh3)
    except Exception as read_exc:
        return fail("read_flow_verify", f"回滚后无法读回流水: {read_exc}")
    for action, rid, _before in created_flow:
        row3 = flow_by_id3.get(rid)
        if row3 is None:
            return fail("verify_flow_missing", f"回滚后流水记录消失: {action['event_id']}")
        if single(row3.get("写入状态")) not in ROLLED_BACK_STATES:
            return fail("verify_flow_status", f"回滚后流水状态核对不一致: {action['event_id']}")
        if not _values_equal("数量", 0, row3.get("数量")) or not _values_equal("金额", 0, row3.get("金额")):
            return fail("verify_flow_numeric", f"回滚后流水数量金额未归零: {action['event_id']}")
        if not _recovery_verified(row3.get("过账结果")):
            return fail("verify_flow_marker", f"回滚后缺少恢复确认凭据: {action['event_id']}")
    return True, ""


def _verify_after_flow(client, p, created_ids):
    fresh = _load_context(client)
    expected_existing = p["existing_flow"]
    new_by_id = {a["event_id"]: a for a in p["actions"]["flow"]}
    seen = set()
    for row in fresh["flow"]:
        eid = text(row.get("事件编号"))
        if not eid:
            continue
        if eid in new_by_id:
            if eid in seen:
                raise ValueError("新流水事件编号重复")
            seen.add(eid)
            action = new_by_id[eid]
            if _cell_int(row, "过账序号") != action["seq"]:
                raise ValueError("新流水过账序号冲突")
            if single(row.get("写入状态")) != "已过账":
                raise ValueError("新流水写入状态冲突")
            continue
        sig = canonical({
            "seq": row.get("过账序号"), "status": single(row.get("写入状态")),
            "content": row.get("事件内容"), "result": row.get("过账结果"),
        })
        if expected_existing.get(eid) != sig:
            raise ValueError("写入期间既有流水被其他写入方改变")
    if seen != set(new_by_id.keys()):
        raise ValueError("写入后新流水不完整")


def apply(client, events, digest):
    if not isinstance(digest, str) or not digest:
        raise ValueError("digest 必须是非空字符串")
    with _FileLock():
        p = plan(client, events)
        if not p["results"]:
            if p["skipped"]:
                return {
                    "ok": True,
                    "digest": p["digest"],
                    "results": [],
                    "skipped": p["skipped"],
                    "adjustments": [],
                    "results_count": 0,
                    "readback": {"ok": True, "skipped": True},
                    "written": [],
                }
            raise ValueError("没有可过账事件")
        if p["digest"] != digest:
            raise ValueError("摘要不一致，预演结果已过期")
        _verify_before(client, p)
        targets = p["actions"]["targets"]
        flow_actions = p["actions"]["flow"]
        created_flow = []
        attempted_targets = []
        try:
            # 先写流水写入中，保留回滚凭据
            for action in flow_actions:
                if action["kind"] == "create":
                    rid = client.create("库存成本流水", action["initial_fields"])
                    action["_created_rid"] = rid
                    created_flow.append((action, rid, None))
                else:
                    rid = action["record_id"]
                    before = action["before"]
                    client.update("库存成本流水", rid, action["initial_fields"])
                    created_flow.append((action, rid, before))
            for t in targets:
                attempted_targets.append(t)
                client.update(t["table"], t["record_id"], t["fields"])
            # 流水置完成：此时才写入真实数量/金额
            for action, rid, _before in created_flow:
                client.update("库存成本流水", rid, {
                    "写入状态": "已过账",
                    "过账结果": action["done_fields"]["过账结果"],
                    "数量": action["done_fields"]["数量"],
                    "金额": action["done_fields"]["金额"],
                })
            created_ids = [rid for _a, rid, _b in created_flow]
            ok, msg = _readback_ok(client, p["actions"], created_ids)
            if not ok:
                raise RuntimeError(msg)
            _verify_after_flow(client, p, created_ids)
        except Exception as exc:
            if attempted_targets or created_flow:
                rolled, msg = _rollback(client, attempted_targets, flow_actions, created_flow, exc)
                if not rolled:
                    raise RuntimeError(f"写入失败且恢复未确认，保留待修复/写入中: {msg}") from exc
            raise
        return {
            "ok": True,
            "digest": p["digest"],
            "results": p["results"],
            "skipped": p["skipped"],
            "adjustments": p.get("adjustments", []),
            "results_count": len(p["results"]),
            "readback": {"ok": True, "flow": len(created_flow), "targets": len(targets)},
            "written": [
                {"table": "库存成本流水", "record_id": rid} for _a, rid, _b in created_flow
            ] + [
                {"table": t["table"], "record_id": t["record_id"]} for t in targets
            ],
        }


__all__ = ["Client", "plan", "apply", "event_id", "EVENT_TYPES"]
