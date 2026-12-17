#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""仓配业务模块：盘点、损耗、调拨、调入、置换、寄出、返图。

模块只读 client.list 并组装统一步骤，绝不自行写入；
库存成本沿用现有 fifo / 成本来源 / posting 的事件口径，由成本.py 另步预演和过账。
"""
from __future__ import annotations

import copy
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import fifo
import posting
import 成本来源
from post_io import link_ids, single, text

ACTIONS = frozenset({"盘点", "损耗", "调拨", "调入", "置换", "寄出", "返图"})

HISTORY_START = "2026-12-15"
Q2 = Decimal("0.01")
Q4 = Decimal("0.0001")
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}( \d{2}:\d{2}:\d{2})?$")

SENSITIVE_HINTS = (
    "地址", "电话", "手机", "联系方式", "联系", "微信", "身份证", "银行卡",
    "收货人", "买家", "小红书号",
)
FORMULA_FIELDS = frozenset({
    "库存增减", "差异", "损益金额", "月份", "库存键", "当前库存", "可售库存",
    "库存金额", "为负", "占用件数", "寄出成本", "批次库存件数", "批次库存金额",
    "结账状态", "结账后调整", "仓库名文本", "采购到货", "已出库", "待发货占用",
    "退货入库", "调整", "调入", "调出", "在途调入", "置换寄出", "调拨",
})

ALLOWED = {
    "盘点": frozenset({
        "规格ID", "仓库", "类型", "数量", "日期", "账面数", "实盘数",
        "单位成本", "备注", "摘要",
    }),
    "损耗": frozenset({
        "规格ID", "仓库", "数量", "日期", "单位成本", "备注", "摘要",
    }),
    "调拨": frozenset({
        "规格ID", "调出仓库", "调入仓库", "数量", "日期", "备注",
    }),
    "调入": frozenset({"记录ID", "到达日期"}),
    "置换": frozenset({
        "博主昵称", "规格ID", "数量", "返图截止日", "合作形式", "额外费用", "备注",
    }),
    "寄出": frozenset({
        "记录ID", "寄出日期", "发货仓库", "快递单号", "备注",
    }),
    "返图": frozenset({"记录ID"}),
}

SAFE_REPLACEMENT_FIELDS = [
    "博主昵称", "合作形式", "寄出商品", "数量", "寄出日期", "快递单号",
    "返图截止日", "状态", "额外费用", "发货仓库", "成本单价快照", "备注",
]
TRANSFER_FIELDS = [
    "日期", "货品", "数量", "调出仓库", "调入仓库", "状态", "到达日期", "备注",
]
PRODUCT_FIELDS = ["规格ID", "商品名", "款名", "标准大货成本"]
WAREHOUSE_FIELDS = ["仓库名", "状态"]
BALANCE_FIELDS = ["货品", "所属仓库", "批次库存件数", "批次库存金额"]

PREFIX = {"库存余额": "b", "库存调整": "a", "调拨单": "t", "置换合作": "c"}


def _decimal_from(value, what, error="不是合法数值"):
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError(f"{what}{error}") from None


def _quantize(value, quantum, what):
    d = _decimal_from(value, what)
    try:
        return d.quantize(quantum, rounding=ROUND_HALF_UP)
    except (InvalidOperation, OverflowError, ValueError):
        raise ValueError(f"{what}超出可计算精度范围") from None


def _num(d):
    q = _quantize(d, Q4, "金额")
    if q == q.to_integral_value():
        return int(q)
    return float(q)


def _fmt_money(d):
    q = _quantize(d, Q4, "金额")
    if q == _quantize(q, Q2, "金额"):
        return f"{q:.2f}"
    return format(q, "f").rstrip("0")


def _check_params(data, action):
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("数据必须是中文键 JSON 对象")
    allowed = ALLOWED[action]
    for key in data:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("参数名必须是非空字符串")
        if key.startswith("=") or key in FORMULA_FIELDS or any(h in key for h in SENSITIVE_HINTS):
            raise ValueError(f"拒绝公式或敏感字段：{key}")
        if key not in allowed:
            raise ValueError(f"{action} 不接受参数：{key}")
    return data


def _text(value, field, required=False):
    if value is None:
        if required:
            raise ValueError(f"{field}不能为空")
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field}必须是文本")
    s = value.strip()
    if not s:
        if required:
            raise ValueError(f"{field}不能为空")
        return None
    if s.lstrip().startswith("="):
        raise ValueError(f"{field}禁止公式注入")
    return s


def _positive_int(value, field):
    if isinstance(value, bool) or type(value) is not int or value <= 0:
        raise ValueError(f"{field}必须是正整数")
    return value


def _nonneg_int(value, field):
    if isinstance(value, bool) or type(value) is not int or value < 0:
        raise ValueError(f"{field}必须是非负整数")
    return value


def _existing_positive_int(value, field):
    if isinstance(value, bool):
        raise ValueError(f"{field}数量非法")
    d = _decimal_from(value, field, "缺少合法数量")
    if not d.is_finite() or d != d.to_integral_value() or d <= 0:
        raise ValueError(f"{field}数量必须为正整数")
    return int(d)


def _nonneg_money(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field}必须是数值")
    d = _decimal_from(value, field)
    if not d.is_finite() or d < 0:
        raise ValueError(f"{field}必须是非负数值")
    q = _quantize(d, Q4, field)
    if d != q:
        raise ValueError(f"{field}小数最多 4 位")
    return _num(q)


def _date(value, field, required=True):
    if value is None or value == "":
        if required:
            raise ValueError(f"{field}不能为空")
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field}必须是 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS")
    s = value.strip()
    if not TIME_RE.match(s):
        raise ValueError(f"{field}必须是 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS")
    try:
        if len(s) == 10:
            datetime.strptime(s, "%Y-%m-%d")
        else:
            datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise ValueError(f"{field}不是合法日期：{s}") from None
    return s


def _parse_time(value, field):
    try:
        return 成本来源.parse_feishu_time(value, field)
    except (OverflowError, InvalidOperation):
        raise ValueError(f"{field}格式不合法") from None
    except ValueError as exc:
        raise ValueError(str(exc)) from None


def _event_time(date_str, field):
    t = _parse_time(date_str, field)
    if not t:
        raise ValueError(f"{field}不能为空")
    if len(t) == 10:
        t = t + " 00:00:00"
    if not fifo.TIME_RE.match(t):
        raise ValueError(f"{field}时间格式不合法：{date_str}")
    return t


def _existing_time(raw, field):
    if raw is None or raw == "":
        return None
    t = _parse_time(raw, field)
    if not t:
        return None
    return t


def _months(client):
    rows = client.list("月度经营", ["月份", "结账状态"])
    result = {}
    for row in rows:
        month = text(row.get("月份"))
        if month:
            if month in result:
                raise ValueError(f"月度经营月份重复：{month}")
            result[month] = single(row.get("结账状态"))
    return result


def _check_month_open(months, t, what):
    month = t[:7]
    if months.get(month) == "已结账":
        raise ValueError(f"{month} 已结账，禁止{what}")


def _check_history(t, what):
    date_part = t[:10]
    if date_part < HISTORY_START:
        raise ValueError(f"历史记录/历史期间禁止{what}：{date_part} 早于库存起算日 {HISTORY_START}")


def _products(client):
    rows = client.list("商品", PRODUCT_FIELDS)
    by_sku, by_rid = {}, {}
    for row in rows:
        rid = row.get("_record_id")
        sku = text(row.get("规格ID"))
        if rid:
            by_rid[rid] = row
        if sku:
            if sku in by_sku:
                raise ValueError(f"商品规格ID重复：{sku}")
            by_sku[sku] = row
    return by_sku, by_rid


def _product_label(row):
    name = text(row.get("商品名"))
    if name:
        return name
    kuan = text(row.get("款名"))
    sku = text(row.get("规格ID"))
    return (f"{kuan} {sku}".strip() or sku or "未知商品")


def _standard_cost(row):
    value = row.get("标准大货成本")
    if value is None or value == "":
        return None
    try:
        d = 成本来源.decimal_value(value)
    except ValueError:
        return None
    if d is None:
        return None
    try:
        return 成本来源.money4(d)
    except (InvalidOperation, OverflowError):
        return None


def _product_by_sku(by_sku, sku):
    row = by_sku.get(sku)
    if not row:
        raise ValueError(f"找不到商品规格ID：{sku}")
    return row


def _warehouses(client):
    rows = client.list("仓库", WAREHOUSE_FIELDS)
    by_name, by_rid = {}, {}
    for row in rows:
        rid = row.get("_record_id")
        name = text(row.get("仓库名"))
        if rid:
            by_rid[rid] = row
        if name:
            if name in by_name:
                raise ValueError(f"仓库名重复：{name}")
            by_name[name] = row
    return by_name, by_rid


def _warehouse_by_name(by_name, name):
    row = by_name.get(name)
    if not row:
        raise ValueError(f"找不到仓库：{name}")
    if single(row.get("状态")) == "停用":
        raise ValueError(f"仓库已停用：{name}")
    return row


def _one_link(value, field):
    ids = link_ids(value)
    if len(ids) != 1:
        raise ValueError(f"{field}必须且只能关联一条记录")
    return ids[0]


def _balances(client):
    rows = client.list("库存余额", BALANCE_FIELDS)
    by_key = {}
    for row in rows:
        pids = link_ids(row.get("货品"))
        wids = link_ids(row.get("所属仓库"))
        if len(pids) != 1 or len(wids) != 1:
            continue
        key = (pids[0], wids[0])
        if key in by_key:
            raise ValueError("库存余额存在重复的商品仓库行，请先核对")
        by_key[key] = row
    return by_key


class _Plan:
    def __init__(self, balances):
        self.balances = balances
        self.steps = []
        self.planned_balances = set()
        self._counts = {}

    def _code(self, table):
        prefix = PREFIX[table]
        n = self._counts.get(prefix, 0) + 1
        self._counts[prefix] = n
        return f"{prefix}{n}"

    def ensure_balance(self, product_rid, warehouse_rid):
        key = (product_rid, warehouse_rid)
        if key in self.balances:
            return False
        if key in self.planned_balances:
            return True
        self.planned_balances.add(key)
        self.steps.append({
            "动作": "新增",
            "表": "库存余额",
            "代号": self._code("库存余额"),
            "字段": {
                "货品": [product_rid],
                "所属仓库": [warehouse_rid],
            },
        })
        return True

    def add(self, table, fields):
        self.steps.append({
            "动作": "新增",
            "表": table,
            "代号": self._code(table),
            "字段": fields,
        })

    def update(self, table, record_id, fields, row):
        before = {}
        for field in fields:
            before[field] = copy.deepcopy(row.get(field))
        self.steps.append({
            "动作": "修改",
            "表": table,
            "记录": record_id,
            "字段": fields,
            "原值": before,
        })


def _event_rank(ev):
    typ = ev.get("type")
    if typ == "采购入库":
        return 0, 0
    if typ in {"期初库存", "盘盈", "盘亏", "损耗"}:
        return 1, 0
    if typ == "销售出库":
        return 2, 0
    if typ == "调拨发出":
        return 3, 0
    if typ == "调拨到达":
        return 3, 1
    if typ == "置换寄出":
        return 4, 0
    return 5, 0


_RANK_TABLE = {0: "采购明细", 1: "库存调整", 2: "订单行", 3: "调拨单", 4: "置换合作"}


def _event_key(ev, raw_tables):
    rank, sub = _event_rank(ev)
    table = _RANK_TABLE.get(rank)
    found, idx = 1, -1
    if table:
        eid = str(ev.get("id", ""))
        rid = eid.split(":", 1)[1] if ":" in eid else eid
        for i, row in enumerate(raw_tables.get(table) or []):
            if text(row.get("_record_id")) == rid:
                found, idx = 0, i
                break
    return (str(ev.get("time", "")), rank, found, idx, sub)


def _simulate(client, hypo):
    built = 成本来源.build_events(client, fifo_module=fifo)
    issues = built.get("issues") or []
    if issues:
        raise ValueError("成本数据存在待核对问题，禁止生成库存业务：" + "；".join(issues[:3]))
    existing = list(built.get("existing_events") or [])
    new_events = list(built.get("new_events") or [])
    used_ids = {e["id"] for e in existing} | {e["id"] for e in new_events}
    if hypo["id"] in used_ids:
        raise ValueError(f"成本事件编号已存在：{hypo['id']}")
    raw_tables = built.get("raw_tables") or {}
    hk = _event_key(hypo, raw_tables)
    merged = []
    inserted = False
    for ev in new_events:
        if not inserted and hk < _event_key(ev, raw_tables):
            merged.append(hypo)
            inserted = True
        merged.append(ev)
    if not inserted:
        merged.append(hypo)
    if existing and merged and merged[0]["time"] < existing[-1]["time"]:
        raise ValueError(
            f"禁止回插已过账时间之前的事件：{merged[0]['id']} ({merged[0]['time']})")
    combined = existing + merged
    try:
        results = fifo.replay(combined)
    except ValueError as exc:
        raise ValueError(f"{hypo['type']}成本计算失败：{exc}") from exc
    for ev, res in zip(combined, results):
        if ev["id"] == hypo["id"]:
            return res
    raise ValueError("成本预演未返回对应事件结果")


def _lots_total(result):
    lots = result.get("lots") or []
    total = Decimal("0")
    unknown = False
    for lot in lots:
        unit = lot.get("unit_cost")
        if unit is None:
            unknown = True
            continue
        total += _decimal_from(unit, "FIFO 单位成本") * int(lot.get("qty", 0))
    return None if unknown else total


def _outbound_total(result):
    amount = result.get("amount")
    if amount is None:
        return None
    return abs(_decimal_from(amount, "FIFO 金额"))


def _inbound_total(result):
    amount = result.get("amount")
    if amount is None:
        return None
    return abs(_decimal_from(amount, "FIFO 金额"))


def _balance_desc(plan, balances, product_rid, wh_row, projected, prefix=""):
    wh_name = text(wh_row.get("仓库名"))
    key = (product_rid, wh_row["_record_id"])
    existed = key in balances
    plan.ensure_balance(product_rid, wh_row["_record_id"])
    if existed:
        qty = balances[key].get("批次库存件数")
        qty_text = "空" if qty is None or qty == "" else str(qty)
        row_text = f"库存余额行已有，账面批次库存件数 {qty_text}"
    else:
        row_text = "缺库存余额行，已列入自动新增"
    projected_text = ""
    bal = projected.get(wh_name)
    if isinstance(bal, dict) and bal.get("qty") is not None:
        projected_text = f"，过账后预计结存 {bal.get('qty')} 件"
    return f"{prefix}{wh_name}（{row_text}{projected_text}）"


def _check_action_date(months, date_str, field, what):
    t = _event_time(date_str, field)
    _check_month_open(months, t, what)
    _check_history(t, what)
    return t


def _adjustment_event(kind, rid_part, t, sku, wh_name, qty, unit_cost_event, std):
    ev = {
        "id": posting.event_id(kind, rid_part),
        "time": t,
        "type": kind,
        "sku": sku,
        "warehouse": wh_name,
        "qty": qty,
    }
    if unit_cost_event is not None:
        ev["unit_cost"] = unit_cost_event
    if std is not None:
        ev["standard_cost"] = std
    return ev


def _transfer_out_event(rid_part, t, sku, out_name, in_name, qty, std):
    ev = {
        "id": posting.event_id("调拨发出", rid_part),
        "time": t,
        "type": "调拨发出",
        "sku": sku,
        "warehouse": out_name,
        "to_warehouse": in_name,
        "qty": qty,
    }
    if std is not None:
        ev["standard_cost"] = std
    return ev


def _transfer_arrival_event(rid, t, sku, out_name, in_name, qty, std):
    ev = {
        "id": posting.event_id("调拨到达", rid),
        "time": t,
        "type": "调拨到达",
        "sku": sku,
        "warehouse": out_name,
        "to_warehouse": in_name,
        "qty": qty,
        "ref": f"调拨发出:{rid}",
    }
    if std is not None:
        ev["standard_cost"] = std
    return ev


def _replacement_event(rid, t, sku, wh_name, qty, std):
    ev = {
        "id": posting.event_id("置换寄出", rid),
        "time": t,
        "type": "置换寄出",
        "sku": sku,
        "warehouse": wh_name,
        "qty": qty,
    }
    if std is not None:
        ev["standard_cost"] = std
    return ev


def _event_std(row):
    return _standard_cost(row)


def _to_cents(d):
    return _quantize(d, Q2, "金额")


def _frozen_unit_cost(total, qty, what):
    total = _quantize(total, Q4, what)
    target = _to_cents(total)
    base = _quantize(total / Decimal(qty), Q4, what)
    candidates = []
    for delta in (0, -1, 1, -2, 2, -3, 3):
        unit = base + Decimal(delta) * Q4
        if unit >= 0 and unit not in candidates:
            candidates.append(unit)
    for unit in candidates:
        if _to_cents(unit * Decimal(qty)) == target:
            return unit
    raise ValueError(
        f"{what} FIFO 总成本 {_fmt_money(total)} 元按 {qty} 件反推的单位成本"
        f"在 4 位小数精度内无法与飞书公式到分一致（目标 {_fmt_money(target)} 元）；"
        "已阻断写入，请拆分记录或改用可准确反映成本的记录方式")


def _plan_adjustment(client, action, data):
    data = _check_params(data, action)
    is_loss = action == "损耗"
    sku = _text(data.get("规格ID"), "规格ID", required=True)
    wh_name = _text(data.get("仓库"), "仓库", required=True)
    date_s = _date(data.get("日期"), "日期")
    by_sku, _ = _products(client)
    product = _product_by_sku(by_sku, sku)
    wh_by_name, _ = _warehouses(client)
    wh_row = _warehouse_by_name(wh_by_name, wh_name)
    months = _months(client)
    t = _check_action_date(months, date_s, "日期", action)

    if is_loss:
        kind = "损耗"
        qty = _positive_int(data.get("数量"), "数量")
        book = actual = None
    else:
        kind = _text(data.get("类型"), "类型", required=True)
        if kind not in {"盘盈", "盘亏"}:
            raise ValueError("盘点 类型只能是 盘盈 或 盘亏（损耗请用 损耗 动作）")
        book = data.get("账面数")
        actual = data.get("实盘数")
        if book is not None:
            book = _nonneg_int(book, "账面数")
        if actual is not None:
            actual = _nonneg_int(actual, "实盘数")
        if book is not None and actual is not None:
            diff = actual - book
            if kind == "盘盈" and diff <= 0:
                raise ValueError("盘盈要求 实盘数 大于 账面数")
            if kind == "盘亏" and diff >= 0:
                raise ValueError("盘亏要求 实盘数 小于 账面数")
            derived = diff if kind == "盘盈" else -diff
            if data.get("数量") is None:
                qty = derived
            else:
                qty = _positive_int(data.get("数量"), "数量")
                if qty != derived:
                    raise ValueError("数量与 实盘数-账面数 不一致")
        else:
            qty = _positive_int(data.get("数量"), "数量")

    raw_unit = data.get("单位成本")
    user_unit = None
    if raw_unit is not None:
        user_unit = _nonneg_money(raw_unit, "单位成本")
    note = _text(data.get("备注"), "备注")
    summary = _text(data.get("摘要"), "摘要")

    std = _event_std(product)
    if kind == "盘盈":
        if user_unit is None:
            raise ValueError("盘盈缺少单位成本，请先向操作人确认单位成本后再预演；禁止留空触发公式回退或按 0 计")
        if user_unit <= 0:
            raise ValueError("盘盈单位成本必须大于 0，无法确认成本请先询问并阻断，禁止按 0 计")
        unit_dec = _decimal_from(user_unit, "单位成本")
        unit_event = 成本来源.money4(unit_dec)
        hypo = _adjustment_event(
            kind, "__preview__", t, sku, wh_name, qty, unit_event, std)
        result = _simulate(client, hypo)
        total = _inbound_total(result)
        if total is None or result.get("status") != "已过账":
            raise ValueError("盘盈入库成本无法确认，已阻断写入；请核对单位成本与成本口径后再预演")
        if _to_cents(Decimal(qty) * unit_dec) != _to_cents(total):
            raise ValueError(
                f"盘盈 {qty} 件×{_fmt_money(unit_dec)} 元与飞书公式到分结果 "
                f"{_fmt_money(Decimal(qty) * unit_dec)} 元不一致，已阻断写入")
        frozen_unit = _quantize(unit_dec, Q4, "冻结单位成本")
        amount_text = (
            f"入库成本 {_fmt_money(total)} 元，冻结单位成本 {_fmt_money(frozen_unit)} 元/件"
            f"（飞书损益金额公式到分 {_fmt_money(_to_cents(Decimal(qty) * frozen_unit))} 元，与 FIFO 一致）")
    else:
        hypo = _adjustment_event(
            kind, "__preview__", t, sku, wh_name, qty, None, std)
        result = _simulate(client, hypo)
        total = _outbound_total(result)
        if total is None or result.get("status") != "已过账":
            raise ValueError(
                f"{kind} FIFO 商品成本待补，无法确认单位成本；请先向操作人确认并补齐进价/批次成本后再预演，"
                "已阻断写入（禁止留空触发公式回退或假定为 0）")
        frozen_unit = _frozen_unit_cost(total, qty, kind)
        if user_unit is not None:
            provided = _quantize(user_unit, Q4, "单位成本")
            if provided != frozen_unit:
                raise ValueError(
                    f"传入单位成本 {_fmt_money(provided)} 元/件与 FIFO 反推冻结单位成本 "
                    f"{_fmt_money(frozen_unit)} 元/件不一致，拒绝写入")
        amount_text = (
            f"FIFO 实际出库成本 {_fmt_money(total)} 元，冻结单位成本 {_fmt_money(frozen_unit)} 元/件"
            f"（飞书损益金额公式到分 {_fmt_money(_to_cents(frozen_unit * Decimal(qty)))} 元，"
            "与 FIFO 到分一致，不随商品当前成本变动）")

    label = _product_label(product)
    label = f"{label}（规格ID {sku}）"
    balances = _balances(client)
    plan = _Plan(balances)
    projected = result.get("warehouse_balances") or {}
    wb = projected.get(wh_name)
    if not isinstance(wb, dict) or not isinstance(wb.get("qty"), int):
        raise ValueError(f"无法核对 {wh_name} 真实库存，已阻断{action}")
    after_qty = wb.get("qty")
    before_qty = after_qty - qty if kind == "盘盈" else after_qty + qty
    if book is not None and book != before_qty:
        raise ValueError(
            f"账面数 {book} 件与真实库存 {before_qty} 件不一致，请先核对真实库存后再预演")
    bal_text = _balance_desc(plan, balances, product["_record_id"], wh_row, projected)
    auto_summary = summary or f"{kind} {label} {qty} 件 {wh_name} {date_s[:10]}"
    fields = {
        "摘要": auto_summary,
        "日期": date_s,
        "类型": kind,
        "货品": [product["_record_id"]],
        "仓库": [wh_row["_record_id"]],
        "数量": qty,
        "单位成本": _num(frozen_unit),
    }
    if book is not None:
        fields["账面数"] = book
    if actual is not None:
        fields["实盘数"] = actual
    if note:
        fields["备注"] = note
    plan.add("库存调整", fields)
    direction = "增加" if kind in {"盘盈"} else "减少"
    extra = ""
    if book is not None and actual is not None:
        extra = f"账面数 {book} 件已与真实库存核对一致、实盘数 {actual} 件，"
    elif book is not None:
        extra = f"账面数 {book} 件已与真实库存核对一致，"
    desc = (
        f"{kind}：{label} {qty} 件，{date_s[:10]}，仓库 {wh_name}；{extra}"
        f"金额：{amount_text}；影响：{wh_name} 库存{direction} {qty} 件，"
        f"库存成本流水待成本.py按摘要过账；库存余额：{bal_text}。"
    )
    return {"说明": desc, "操作": plan.steps, "需过账": True}


def _plan_transfer(client, data):
    data = _check_params(data, "调拨")
    sku = _text(data.get("规格ID"), "规格ID", required=True)
    out_name = _text(data.get("调出仓库"), "调出仓库", required=True)
    in_name = _text(data.get("调入仓库"), "调入仓库", required=True)
    if out_name == in_name:
        raise ValueError("调出仓库与调入仓库不能相同")
    qty = _positive_int(data.get("数量"), "数量")
    date_s = _date(data.get("日期"), "日期")
    note = _text(data.get("备注"), "备注")

    by_sku, _ = _products(client)
    product = _product_by_sku(by_sku, sku)
    wh_by_name, _ = _warehouses(client)
    out_wh = _warehouse_by_name(wh_by_name, out_name)
    in_wh = _warehouse_by_name(wh_by_name, in_name)
    months = _months(client)
    t = _check_action_date(months, date_s, "日期", "调拨调出")

    std = _event_std(product)
    hypo = _transfer_out_event(
        "__preview__", t, sku, out_name, in_name, qty, std)
    result = _simulate(client, hypo)
    total = _lots_total(result)
    if total is None:
        amount_text = "FIFO 转移成本待补/待核对（不按 0 计）"
    else:
        amount_text = f"FIFO 预计转移成本 {_fmt_money(total)} 元（保留原批次）"

    label = _product_label(product)
    label = f"{label}（规格ID {sku}）"
    balances = _balances(client)
    plan = _Plan(balances)
    projected = result.get("warehouse_balances") or {}
    out_bal = _balance_desc(plan, balances, product["_record_id"], out_wh, projected, "调出仓 ")
    in_bal = _balance_desc(plan, balances, product["_record_id"], in_wh, projected, "调入仓 ")

    fields = {
        "日期": date_s,
        "货品": [product["_record_id"]],
        "数量": qty,
        "调出仓库": [out_wh["_record_id"]],
        "调入仓库": [in_wh["_record_id"]],
        "状态": "在途",
    }
    if note:
        fields["备注"] = note
    plan.add("调拨单", fields)
    desc = (
        f"调拨：{label} {qty} 件，{date_s[:10]} 从 {out_name} 调出至 {in_name}；"
        f"金额：{amount_text}；影响：{out_name} 立即减少 {qty} 件，在途 {qty} 件仍计入公司总库存，"
        f"{in_name} 待调入到仓（状态=已到）后才增加；状态=在途，"
        f"库存成本流水待成本.py按摘要过账；库存余额：{out_bal}；{in_bal}。"
    )
    return {"说明": desc, "操作": plan.steps, "需过账": True}


def _plan_transfer_arrival(client, data):
    data = _check_params(data, "调入")
    rid = _text(data.get("记录ID"), "记录ID", required=True)
    arrival_s = _date(data.get("到达日期"), "到达日期")
    rows = client.list("调拨单", TRANSFER_FIELDS)
    row = next((r for r in rows if text(r.get("_record_id")) == rid), None)
    if not row:
        raise ValueError(f"找不到调拨单：{rid}")
    status = single(row.get("状态"))
    if status != "在途":
        raise ValueError(f"只有在途调拨单可以调入，当前状态：{status or '空'}")
    orig_t = _existing_time(row.get("日期"), "调拨单.日期")
    if not orig_t:
        raise ValueError("调拨单缺少日期，无法核对月份")
    months = _months(client)
    _check_month_open(months, orig_t, "修改历史/已结账调拨单")
    _check_history(orig_t, "修改历史调拨单")
    arrival_t = _event_time(arrival_s, "到达日期")
    _check_month_open(months, arrival_t, "调入已结账月份")
    _check_history(arrival_t, "写入历史期间")
    if arrival_t < orig_t:
        raise ValueError("到达日期不能早于调拨单日期")

    by_sku, by_rid = _products(client)
    wh_by_name, wh_by_rid = _warehouses(client)
    product_rid = _one_link(row.get("货品"), "调拨单.货品")
    product = by_rid.get(product_rid)
    if not product:
        raise ValueError(f"调拨单商品不存在：{product_rid}")
    sku = text(product.get("规格ID"))
    if not sku:
        raise ValueError("调拨单商品缺少规格ID")
    out_rid = _one_link(row.get("调出仓库"), "调拨单.调出仓库")
    in_rid = _one_link(row.get("调入仓库"), "调拨单.调入仓库")
    out_wh = wh_by_rid.get(out_rid)
    in_wh = wh_by_rid.get(in_rid)
    if not out_wh or not in_wh:
        raise ValueError("调拨单仓库不存在")
    out_name = text(out_wh.get("仓库名"))
    in_name = text(in_wh.get("仓库名"))
    if not out_name or not in_name:
        raise ValueError("调拨单仓库缺少仓库名")
    if single(out_wh.get("状态")) == "停用" or single(in_wh.get("状态")) == "停用":
        raise ValueError("调拨单涉及已停用仓库")
    qty = _existing_positive_int(row.get("数量"), "调拨单")

    std = _event_std(product)
    hypo = _transfer_arrival_event(
        rid, arrival_t, sku, out_name, in_name, qty, std)
    result = _simulate(client, hypo)
    total = _lots_total(result)
    if total is None:
        amount_text = "原批次转入成本待补/待核对（不按 0 计）"
    else:
        amount_text = f"按原批次转入成本 {_fmt_money(total)} 元"

    label = _product_label(product)
    label = f"{label}（规格ID {sku}）"
    balances = _balances(client)
    plan = _Plan(balances)
    projected = result.get("warehouse_balances") or {}
    out_bal = _balance_desc(plan, balances, product["_record_id"], out_wh, projected, "调出仓 ")
    in_bal = _balance_desc(plan, balances, product["_record_id"], in_wh, projected, "调入仓 ")

    fields = {"状态": "已到", "到达日期": arrival_s}
    plan.update("调拨单", rid, fields, row)
    desc = (
        f"调入：调拨单 {rid} {label} {qty} 件，{out_name}→{in_name}，到达 {arrival_s[:10]}；"
        f"金额：{amount_text}；影响：在途减少 {qty} 件，{in_name} 库存增加 {qty} 件，"
        f"状态 {status}→已到，库存成本流水待成本.py按摘要过账；库存余额：{out_bal}；{in_bal}。"
    )
    return {"说明": desc, "操作": plan.steps, "需过账": True}


def _plan_replace_register(client, data):
    data = _check_params(data, "置换")
    nickname = _text(data.get("博主昵称"), "博主昵称", required=True)
    sku = _text(data.get("规格ID"), "规格ID", required=True)
    qty = _positive_int(data.get("数量"), "数量")
    due_s = _date(data.get("返图截止日"), "返图截止日", required=False)
    form = data.get("合作形式", "置换")
    if form not in {"置换", "付费"}:
        raise ValueError("合作形式只能是 置换 或 付费")
    fee = data.get("额外费用")
    fee_num = _nonneg_money(fee, "额外费用") if fee is not None else None
    note = _text(data.get("备注"), "备注")
    by_sku, _ = _products(client)
    product = _product_by_sku(by_sku, sku)
    label = _product_label(product)
    fields = {
        "博主昵称": nickname,
        "合作形式": form,
        "寄出商品": [product["_record_id"]],
        "数量": qty,
        "状态": "待寄出",
    }
    if due_s is not None:
        fields["返图截止日"] = due_s
    if fee_num is not None:
        fields["额外费用"] = fee_num
    if note:
        fields["备注"] = note
    plan = _Plan({})
    plan.add("置换合作", fields)
    fee_text = f"额外费用 {_fmt_money(fee_num)} 元" if fee_num is not None else "额外费用 0.00 元"
    due_text = f"，返图截止日 {due_s[:10]}" if due_s else ""
    desc = (
        f"置换：博主「{nickname}」登记 {label}（规格ID {sku}）{qty} 件，"
        f"合作形式={form}，状态=待寄出{due_text}；金额：{fee_text}，无库存成本变动；"
        f"影响：仅登记置换合作，不扣库存、不产生成本流水，寄出时再按分仓FIFO冻结成本单价快照并过账。"
    )
    return {"说明": desc, "操作": plan.steps, "需过账": False}


def _plan_replace_ship(client, data):
    data = _check_params(data, "寄出")
    rid = _text(data.get("记录ID"), "记录ID", required=True)
    ship_s = _date(data.get("寄出日期"), "寄出日期")
    wh_name = _text(data.get("发货仓库"), "发货仓库", required=True)
    tracking = _text(data.get("快递单号"), "快递单号")
    note = _text(data.get("备注"), "备注")

    rows = client.list("置换合作", SAFE_REPLACEMENT_FIELDS)
    row = next((r for r in rows if text(r.get("_record_id")) == rid), None)
    if not row:
        raise ValueError(f"找不到置换合作记录：{rid}")
    status = single(row.get("状态"))
    if status != "待寄出":
        raise ValueError(f"只有待寄出的置换合作可以寄出，当前状态：{status or '空'}")
    old_ship = _existing_time(row.get("寄出日期"), "置换合作.寄出日期")
    months = _months(client)
    if old_ship:
        _check_month_open(months, old_ship, "修改历史/已结账置换记录")
        _check_history(old_ship, "修改历史置换记录")
    ship_t = _event_time(ship_s, "寄出日期")
    _check_month_open(months, ship_t, "寄出到已结账月份")
    _check_history(ship_t, "写入历史期间")

    by_sku, by_rid = _products(client)
    wh_by_name, _ = _warehouses(client)
    wh_row = _warehouse_by_name(wh_by_name, wh_name)
    product_rid = _one_link(row.get("寄出商品"), "置换合作.寄出商品")
    product = by_rid.get(product_rid)
    if not product:
        raise ValueError(f"置换合作商品不存在：{product_rid}")
    sku = text(product.get("规格ID"))
    if not sku:
        raise ValueError("置换合作商品缺少规格ID")
    qty = _existing_positive_int(row.get("数量"), "置换合作")

    std = _event_std(product)
    hypo = _replacement_event(rid, ship_t, sku, wh_name, qty, std)
    result = _simulate(client, hypo)
    amount = result.get("amount")
    status_res = result.get("status")
    if amount is None or status_res != "已过账":
        label = _product_label(product)
        raise ValueError(
            f"置换寄出成本待补或待核对，无法冻结成本单价快照（不按 0 或旧移动平均估算）：{label} @ {wh_name}")
    total = abs(_decimal_from(amount, "FIFO 金额"))
    snap = _quantize(total / Decimal(qty), Q4, "成本单价快照")
    snap_num = _num(snap)

    label = _product_label(product)
    label = f"{label}（规格ID {sku}）"
    balances = _balances(client)
    plan = _Plan(balances)
    projected = result.get("warehouse_balances") or {}
    bal_text = _balance_desc(plan, balances, product_rid, wh_row, projected)
    fields = {
        "状态": "已寄出",
        "寄出日期": ship_s,
        "发货仓库": [wh_row["_record_id"]],
        "成本单价快照": snap_num,
    }
    if tracking:
        fields["快递单号"] = tracking
    if note:
        fields["备注"] = note
    plan.update("置换合作", rid, fields, row)
    nickname = text(row.get("博主昵称"))
    desc = (
        f"寄出：博主「{nickname}」{label} {qty} 件，{ship_s[:10]} 从 {wh_name} 寄出；"
        f"金额：分仓FIFO商品成本合计 {_fmt_money(total)} 元，成本单价快照 {_fmt_money(snap)} 元/件；"
        f"影响：{wh_name} 库存减少 {qty} 件，状态 {status}→已寄出，"
        f"库存成本流水待成本.py按摘要过账；库存余额：{bal_text}。"
    )
    return {"说明": desc, "操作": plan.steps, "需过账": True}


def _plan_replace_return(client, data):
    data = _check_params(data, "返图")
    rid = _text(data.get("记录ID"), "记录ID", required=True)
    rows = client.list("置换合作", SAFE_REPLACEMENT_FIELDS)
    row = next((r for r in rows if text(r.get("_record_id")) == rid), None)
    if not row:
        raise ValueError(f"找不到置换合作记录：{rid}")
    status = single(row.get("状态"))
    if status not in {"已寄出", "未返图"}:
        if status == "待寄出":
            raise ValueError("置换合作尚未寄出，不能登记返图")
        if status == "已返图":
            raise ValueError("置换合作已返图，禁止重复登记")
        if status == "结束":
            raise ValueError("置换合作已结束，禁止修改")
        raise ValueError(f"置换合作状态无法登记返图：{status or '空'}")
    ship_t = _existing_time(row.get("寄出日期"), "置换合作.寄出日期")
    if not ship_t:
        raise ValueError("置换合作缺少寄出日期，无法核对结账月份")
    months = _months(client)
    _check_month_open(months, ship_t, "修改历史/已结账置换记录")
    _check_history(ship_t, "修改历史置换记录")

    _, by_rid = _products(client)
    product_rid = _one_link(row.get("寄出商品"), "置换合作.寄出商品")
    product = by_rid.get(product_rid)
    if not product:
        raise ValueError(f"置换合作商品不存在：{product_rid}")
    sku = text(product.get("规格ID"))
    label = _product_label(product)
    qty = _existing_positive_int(row.get("数量"), "置换合作")
    plan = _Plan({})
    plan.update("置换合作", rid, {"状态": "已返图"}, row)
    nickname = text(row.get("博主昵称"))
    due_raw = row.get("返图截止日")
    due_text = ""
    if due_raw not in (None, ""):
        due_t = _existing_time(due_raw, "返图截止日")
        if due_t:
            due_text = f"，返图截止日 {due_t[:10]}"
    desc = (
        f"返图：博主「{nickname}」{label}（规格ID {sku}）{qty} 件，{ship_t[:10]} 寄出{due_text}；"
        f"金额：0.00 元（无库存成本变动）；影响：状态 {status}→已返图，"
        f"寄出占用与成本保持原记录，返图不再产生库存或成本流水。"
    )
    return {"说明": desc, "操作": plan.steps, "需过账": False}


def plan(client, action, data):
    if not isinstance(action, str) or action not in ACTIONS:
        raise ValueError(f"未知仓配动作：{action!r}")
    if client is None or not hasattr(client, "list"):
        raise ValueError("client 必须提供只读 list 方法")
    if action in {"盘点", "损耗"}:
        return _plan_adjustment(client, action, data)
    if action == "调拨":
        return _plan_transfer(client, data)
    if action == "调入":
        return _plan_transfer_arrival(client, data)
    if action == "置换":
        return _plan_replace_register(client, data)
    if action == "寄出":
        return _plan_replace_ship(client, data)
    return _plan_replace_return(client, data)
