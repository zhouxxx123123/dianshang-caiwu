#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""进销存业务模块：只读读取并组装单据步骤，不自行写入。

动作：进货、到货、导订单、发货、期初、补订单费用。
接口：ACTIONS = frozenset(...)；plan(client, action, data) ->
      {"说明": 中文可序列化信息, "操作": [步骤...], "需过账": bool}
步骤只使用新增/修改两种契约；需要成本过账的动作只置 需过账=True，
由现有 成本.py 先预演、再按摘要过账，本模块不猜成本、不自动回填历史。
"""
from __future__ import annotations

import csv
import io
import json
import posixpath
import re
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import xml.etree.ElementTree as ET

ACTIONS = frozenset({"进货", "到货", "导订单", "发货", "期初", "补订单费用"})

BASE_START_DATE = "2026-12-15"
CN_TZ = timezone(timedelta(hours=8))
COMPLETED_STATES = {"已过账", "已完成", "已写入", "已写", "完成"}
CARRIERS = {"中通", "顺丰", "其他"}
CHANNEL_TYPES = {"小红书", "摆摊", "私域", "其他"}
DEFAULT_IMPORT_BATCH = "订单导入"
MAX_TEXT = 500
MAX_ID = 200
MAX_XLSX_ENTRY = 24 * 1024 * 1024
MAX_XLSX_TOTAL = 64 * 1024 * 1024
MAX_XLSX_ROWS = 200000

REQUIRED_ORDER_COLUMNS = ["订单ID", "规格ID", "支付时间", "支付金额", "支付件数"]
INPUT_ORDER_COLUMNS = {
    "订单ID", "规格ID", "规格名称", "商品ID", "商品名称", "渠道",
    "一级载体名称", "笔记ID", "笔记名称", "支付时间", "支付金额", "支付件数",
    "归属账号昵称",
}
SENSITIVE_HEADER_WORDS = (
    "订单用户", "用户id", "用户ID", "userid", "buyer", "买家",
    "收件", "收货", "地址", "手机", "电话", "身份证", "微信",
    "联系人", "真实姓名", "支付宝",
)
FORBIDDEN_PURCHASE_DETAIL_KEYS = {
    "到货数量", "到货日期", "到货仓库", "付款", "已付款", "付款金额",
    "付款状态", "实付金额", "支付金额",
}

_CMD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
_PAY_RE = re.compile(
    r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})"
    r"(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?$"
)
_CELL_REF_RE = re.compile(r"^([A-Z]+)\d+$")


# --------------------------------------------------------------------------
# 基础解析与校验
# --------------------------------------------------------------------------

def _one(value):
    if isinstance(value, list):
        return _one(value[0]) if value else ""
    if isinstance(value, dict):
        for key in ("text", "name", "value", "id"):
            if value.get(key) is not None:
                return _one(value[key])
        return ""
    if value is None:
        return ""
    return str(value).strip()


def _link_ids(value):
    out = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                rid = item.get("id") or item.get("record_id")
                if rid:
                    out.append(str(rid))
            elif isinstance(item, str) and item:
                out.append(item)
    elif isinstance(value, dict):
        rid = value.get("id") or value.get("record_id")
        if rid:
            out.append(str(rid))
    elif isinstance(value, str) and value:
        out.append(value)
    return out


def _first_link(value):
    ids = _link_ids(value)
    return ids[0] if ids else ""


def _epoch_dt(seconds):
    try:
        ts = float(seconds)
        if ts > 1e11:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=CN_TZ)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_decimal(value, field, invalid_msg):
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError(f"{field}{invalid_msg}") from None


def _quantize_money(d, field, places=2):
    quantum = Decimal(1).scaleb(-places)
    try:
        return d.quantize(quantum, rounding=ROUND_HALF_UP)
    except (InvalidOperation, OverflowError, ValueError):
        raise ValueError(f"{field}超出可计算精度范围") from None


def _clean_file_text(s, field, max_len):
    s = s.strip()
    if not s:
        return ""
    if any(ord(ch) < 32 for ch in s):
        raise ValueError(f"{field}包含控制字符")
    if s.startswith("="):
        raise ValueError(f"{field}不允许以 = 开头（防公式注入）")
    if len(s) > max_len:
        raise ValueError(f"{field}过长")
    return s


def _read_number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        d = Decimal(value)
    else:
        v = _one(value)
        try:
            d = Decimal(v.replace(",", ""))
        except (InvalidOperation, ValueError):
            return None
    if not d.is_finite():
        return None
    return d


def _read_int(value):
    d = _read_number(value)
    if d is None or d != d.to_integral_value():
        return None
    return int(d)


def _read_dt(value):
    if isinstance(value, list):
        return _read_dt(value[0]) if value else None
    if isinstance(value, dict):
        for key in ("text", "value", "name", "id"):
            if value.get(key) is not None:
                return _read_dt(value[key])
        return None
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _epoch_dt(value)
    s = str(value).strip()
    if not s:
        return None
    if re.fullmatch(r"\d{10,13}", s):
        return _epoch_dt(s)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CN_TZ)
    else:
        dt = dt.astimezone(CN_TZ)
    return dt


def _dt_out(dt):
    return dt.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _reject_unknown(data, allowed, what):
    unknown = [k for k in data.keys() if k not in allowed]
    if unknown:
        raise ValueError(f"{what}包含未知参数：{'、'.join(str(x) for x in unknown)}")


def _require_keys(data, keys, what):
    missing = [k for k in keys if k not in data or data.get(k) is None]
    if missing:
        raise ValueError(f"{what}缺少参数：{'、'.join(missing)}")


def _check_text(s, field, max_len=MAX_TEXT):
    s = s.strip()
    if not s:
        raise ValueError(f"{field}不能为空")
    if any(ord(ch) < 32 for ch in s):
        raise ValueError(f"{field}包含控制字符")
    if s.startswith("="):
        raise ValueError(f"{field}不允许以 = 开头（防公式注入）")
    if len(s) > max_len:
        raise ValueError(f"{field}过长（最多 {max_len} 字符）")
    return s


def _req_text(value, field, max_len=MAX_TEXT):
    if not isinstance(value, str):
        raise ValueError(f"{field}必须是文本")
    return _check_text(value, field, max_len)


def _opt_text(value, field, max_len=MAX_TEXT):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field}必须是文本")
    if not value.strip():
        return None
    return _check_text(value, field, max_len)


def _parse_when(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field}必须是 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS")
    s = value.strip()
    if _CMD_RE.match(s):
        try:
            d = date.fromisoformat(s)
        except ValueError:
            raise ValueError(f"{field}日期不合法：{s}") from None
        return datetime(d.year, d.month, d.day, tzinfo=CN_TZ), d.isoformat()
    if _DT_RE.match(s):
        try:
            dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
        except ValueError:
            raise ValueError(f"{field}时间不合法：{s}") from None
        return dt, s
    raise ValueError(f"{field}必须是 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS")


def _parse_payment_time(value):
    if not isinstance(value, str):
        raise ValueError("支付时间必须是 YYYY-MM-DD HH:MM:SS 文本")
    s = value.strip()
    if not s or any(ord(ch) < 32 for ch in s):
        raise ValueError("支付时间格式非法")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        m = _PAY_RE.match(s)
        if not m:
            raise ValueError(f"支付时间格式非法：{value!r}") from None
        y, mo, d = (int(m.group(i)) for i in (1, 2, 3))
        hh = int(m.group(4) or 0)
        mi = int(m.group(5) or 0)
        ss = int(m.group(6) or 0)
        try:
            dt = datetime(y, mo, d, hh, mi, ss)
        except ValueError:
            raise ValueError(f"支付时间格式非法：{value!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CN_TZ)
    else:
        dt = dt.astimezone(CN_TZ)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _decimal_input(value, field, allow_zero=True):
    if isinstance(value, bool) or value is None or isinstance(value, (str, dict, list)):
        raise ValueError(f"{field}必须是数值")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (int, float)):
        d = _parse_decimal(value, field, "不是合法数字")
    else:
        raise ValueError(f"{field}必须是数值")
    if not d.is_finite():
        raise ValueError(f"{field}必须是有限数字")
    if d < 0 or (not allow_zero and d == 0):
        raise ValueError(f"{field}不能为负数" if d < 0 else f"{field}必须大于 0")
    q = _quantize_money(d, field)
    if q != d:
        raise ValueError(f"{field}最多两位小数")
    return q


def _qty_input(value, field):
    if isinstance(value, bool) or value is None or isinstance(value, (str, dict, list)):
        raise ValueError(f"{field}必须是正整数")
    if isinstance(value, int):
        n = value
    elif isinstance(value, float) and value.is_integer():
        n = int(value)
    else:
        raise ValueError(f"{field}必须是正整数")
    if n <= 0:
        raise ValueError(f"{field}必须大于 0")
    return n


def _num_out(d):
    if d == d.to_integral_value():
        return int(d)
    return float(d)


def _flt(d, places=2, field="金额"):
    q = _quantize_money(Decimal(d), field, places)
    return float(q)


def _dec_or_zero(value):
    d = _read_number(value)
    return d if d is not None else Decimal("0")


def _file_text(value, field, max_len=MAX_TEXT):
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{field}必须是文本")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{field}必须是文本")
        value = int(value)
    return _clean_file_text(str(value), field, max_len)


def _file_id(value, field):
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{field}格式非法")
    if isinstance(value, str):
        s = value.strip()
    elif isinstance(value, int):
        s = str(value)
    else:
        raise ValueError(f"{field}不能是小数，可能丢失长编号精度")
    return _clean_file_text(s, field, MAX_ID)


def _file_money(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, str)):
        raise ValueError(f"{field}必须是金额数值")
    if isinstance(value, str):
        s = value.strip().replace(",", "").replace("¥", "").replace("￥", "")
        if not s:
            raise ValueError(f"{field}不能为空")
        d = _parse_decimal(s, field, "不是合法金额")
    else:
        d = _parse_decimal(value, field, "不是合法金额")
    if not d.is_finite():
        raise ValueError(f"{field}必须是有限金额")
    if d < 0:
        raise ValueError(f"{field}不能为负数")
    q = _quantize_money(d, field)
    if q != d:
        raise ValueError(f"{field}最多两位小数")
    return q


def _file_qty(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{field}必须是正整数")
    if isinstance(value, int):
        n = value
    elif isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{field}必须是正整数")
        n = int(value)
    else:
        s = value.strip()
        if not re.fullmatch(r"[+-]?\d+", s):
            raise ValueError(f"{field}必须是正整数")
        try:
            n = int(s)
        except (ValueError, OverflowError):
            raise ValueError(f"{field}数值过大") from None
    if n <= 0:
        raise ValueError(f"{field}必须大于 0")
    return n


# --------------------------------------------------------------------------
# 客户端只读上下文与公共读取
# --------------------------------------------------------------------------

class _Ctx:
    def __init__(self, client):
        if client is None or not hasattr(client, "list"):
            raise ValueError("缺少只读客户端 client.list")
        self.client = client

    def rows(self, table, fields):
        rows = self.client.list(table, list(fields))
        if not isinstance(rows, list):
            raise ValueError(f"读取 {table} 返回格式非法")
        return [dict(r) if isinstance(r, dict) else {} for r in rows]


def _settings(ctx):
    rows = ctx.rows("系统设置", ["设置项", "值"])
    out = {}
    for row in rows:
        key = _one(row.get("设置项"))
        if key:
            out[key] = _one(row.get("值"))
    return out


def _start_date(settings):
    raw = (settings.get("库存起算日") or "").strip()
    if not raw:
        return date.fromisoformat(BASE_START_DATE)
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"系统设置库存起算日格式非法：{raw!r}") from None


def _warehouses(ctx):
    by_name = {}
    by_rid = {}
    for row in ctx.rows("仓库", ["仓库名", "状态"]):
        rid = _one(row.get("_record_id"))
        name = _one(row.get("仓库名"))
        status = _one(row.get("状态"))
        if not rid or not name:
            continue
        info = {"rid": rid, "name": name, "status": status}
        by_rid[rid] = info
        if name not in by_name:
            by_name[name] = info
    return by_name, by_rid


def _require_warehouse_name(by_name, name, field="仓库"):
    name = _req_text(name, field, max_len=100)
    info = by_name.get(name)
    if not info:
        raise ValueError(f"仓库不存在：{name}")
    if info["status"] == "停用":
        raise ValueError(f"仓库已停用：{name}")
    return info


def _warehouse_by_rid(by_rid, rid, context="仓库"):
    info = by_rid.get(rid)
    if not info:
        raise ValueError(f"{context}关联的仓库不存在：{rid}")
    if info["status"] == "停用":
        raise ValueError(f"{context}使用已停用仓库：{info['name']}")
    return info


def _default_warehouse(settings, by_name):
    name = (settings.get("默认发货仓库") or "").strip()
    if not name:
        raise ValueError("系统设置缺少默认发货仓库")
    return _require_warehouse_name(by_name, name, "默认发货仓库")


def _products(ctx):
    by_sku = {}
    by_rid = {}
    for row in ctx.rows("商品", ["规格ID", "款名", "尺寸"]):
        rid = _one(row.get("_record_id"))
        sku = _one(row.get("规格ID"))
        if not rid:
            continue
        label = " ".join(x for x in (_one(row.get("款名")), _one(row.get("尺寸"))) if x)
        info = {"rid": rid, "sku": sku, "label": label or sku or rid}
        by_rid[rid] = info
        if sku:
            if sku in by_sku:
                raise ValueError(f"商品表规格ID重复：{sku}")
            by_sku[sku] = info
    return by_sku, by_rid


def _closed_months(ctx):
    closed = set()
    for row in ctx.rows("月度经营", ["月份", "结账状态"]):
        month = _one(row.get("月份"))
        if not month:
            continue
        if _one(row.get("结账状态")) == "已结账":
            closed.add(month)
    return closed


def _event_time(raw):
    obj = raw
    if isinstance(raw, str):
        if not raw.strip():
            return None
        try:
            obj = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(obj, dict):
        return None
    t = obj.get("time")
    if not isinstance(t, str):
        return None
    try:
        return datetime.strptime(t, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
    except ValueError:
        return None


def _posted_info(ctx):
    ids = set()
    max_dt = None
    for row in ctx.rows("库存成本流水", ["事件编号", "事件内容", "写入状态", "过账时间"]):
        if _one(row.get("写入状态")) not in COMPLETED_STATES:
            continue
        eid = _one(row.get("事件编号"))
        if eid:
            ids.add(eid)
        t = _event_time(row.get("事件内容"))
        if t is None:
            t = _read_dt(row.get("过账时间"))
        if t is not None and (max_dt is None or t > max_dt):
            max_dt = t
    return ids, max_dt


def _ensure_open(month, closed, what):
    if month in closed:
        raise ValueError(f"已结账月份 {month} 禁止{what}")


def _check_not_before_start(when_dt, start, what):
    day = when_dt.date()
    if day < start:
        raise ValueError(
            f"历史期间禁止{what}：{day.isoformat()} 早于库存起算日 {start.isoformat()}")


def _check_not_backdated(when_dt, max_posted, what):
    if max_posted is None:
        return
    candidate = when_dt.astimezone(CN_TZ)
    if candidate < max_posted:
        raise ValueError(
            f"{what} {candidate.strftime('%Y-%m-%d %H:%M:%S')} 早于已有已过账流水时间 "
            f"{max_posted.astimezone(CN_TZ).strftime('%Y-%m-%d %H:%M:%S')}，禁止回插改写过账")


class _Steps:
    def __init__(self):
        self.items = []
        self._counters = {}

    def code(self, prefix):
        n = self._counters.get(prefix, 0) + 1
        self._counters[prefix] = n
        return f"{prefix}{n}"

    def add(self, table, code, fields):
        clean = {k: v for k, v in fields.items() if v is not None}
        self.items.append({"动作": "新增", "表": table, "代号": code, "字段": clean})

    def update(self, table, record, fields, originals):
        clean = {k: v for k, v in fields.items() if v is not None}
        orig = {k: originals.get(k) for k in clean}
        self.items.append({
            "动作": "修改", "表": table, "记录": record,
            "字段": clean, "原值": orig,
        })


def _ensure_balance_rows(ctx, steps, pairs):
    existing = set()
    for row in ctx.rows("库存余额", ["货品", "所属仓库"]):
        p = _first_link(row.get("货品"))
        w = _first_link(row.get("所属仓库"))
        if p and w:
            existing.add((p, w))
    added = set()
    for pair in pairs:
        if pair in existing or pair in added:
            continue
        added.add(pair)
        code = steps.code("b")
        steps.add("库存余额", code, {"货品": [pair[0]], "所属仓库": [pair[1]]})
    return len(added)


# --------------------------------------------------------------------------
# 进货
# --------------------------------------------------------------------------

def _plan_purchase(client, data):
    allowed = {"单号", "下单日期", "运费", "明细", "预计到货日", "约定付款日", "备注"}
    _reject_unknown(data, allowed, "进货")
    _require_keys(data, ["单号", "下单日期", "运费", "明细"], "进货")
    order_name = _req_text(data["单号"], "单号", max_len=MAX_ID)
    order_dt, order_date_s = _parse_when(data["下单日期"], "下单日期")
    order_date = order_dt.date()
    freight = _decimal_input(data["运费"], "运费")
    eta_dt = due_dt = None
    eta = due = remark = None
    if data.get("预计到货日") is not None:
        eta_dt, eta = _parse_when(data["预计到货日"], "预计到货日")
        if eta_dt.date() < order_date:
            raise ValueError("预计到货日不能早于下单日期")
    if data.get("约定付款日") is not None:
        due_dt, due = _parse_when(data["约定付款日"], "约定付款日")
        if due_dt.date() < order_date:
            raise ValueError("约定付款日不能早于下单日期")
    if "备注" in data:
        remark = _opt_text(data.get("备注"), "备注")

    raw_details = data["明细"]
    if not isinstance(raw_details, list) or not raw_details:
        raise ValueError("进货明细必须是非空列表")
    item_allowed = {"规格ID", "数量", "单价", "备注"}
    parsed = []
    seen_skus = set()
    for idx, item in enumerate(raw_details, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"进货明细第 {idx} 项必须是对象")
        for k in item:
            if k in FORBIDDEN_PURCHASE_DETAIL_KEYS:
                raise ValueError("到货与付款须分开录入：进货不接收到货或付款参数")
        _reject_unknown(item, item_allowed, f"进货明细第 {idx} 项")
        _require_keys(item, ["规格ID", "数量"], f"进货明细第 {idx} 项")
        if "单价" not in item or item.get("单价") is None or item.get("单价") == "":
            raise ValueError("进货明细缺少单价：请向操作人询问，不能按 0 计算")
        sku = _req_text(item["规格ID"], f"进货明细第 {idx} 项规格ID", max_len=MAX_ID)
        if sku in seen_skus:
            raise ValueError(f"进货明细规格ID重复：{sku}")
        seen_skus.add(sku)
        qty = _qty_input(item["数量"], f"进货明细第 {idx} 项数量")
        price = _decimal_input(item["单价"], f"进货明细第 {idx} 项单价")
        note = None
        if "备注" in item:
            note = _opt_text(item.get("备注"), f"进货明细第 {idx} 项备注")
        parsed.append({"sku": sku, "qty": qty, "price": price, "note": note})

    ctx = _Ctx(client)
    settings = _settings(ctx)
    start = _start_date(settings)
    _check_not_before_start(order_dt, start, "进货")
    if eta_dt is not None:
        _check_not_before_start(eta_dt, start, "预计到货日")
    if due_dt is not None:
        _check_not_before_start(due_dt, start, "约定付款日")
    closed = _closed_months(ctx)
    _ensure_open(order_dt.strftime("%Y-%m"), closed, "进货")
    existing = ctx.rows("采购单", ["名称"])
    if any(_one(row.get("名称")) == order_name for row in existing):
        raise ValueError(f"采购单 {order_name} 已存在，禁止重复进货")
    products, _ = _products(ctx)
    for item in parsed:
        product = products.get(item["sku"])
        if not product:
            raise ValueError(f"未知规格ID：{item['sku']}")
        item["product"] = product

    total_qty = sum(item["qty"] for item in parsed)
    steps = _Steps()
    po_fields = {
        "名称": order_name,
        "下单日期": order_date_s,
        "运费": _num_out(freight),
        "预计到货日": eta,
        "约定付款日": due,
        "备注": remark,
    }
    po_code = steps.code("p")
    steps.add("采购单", po_code, po_fields)
    info_items = []
    detail_amount = Decimal("0")
    for item in parsed:
        amount = item["price"] * item["qty"]
        detail_amount += amount
        unit_cost = item["price"] + freight / Decimal(total_qty)
        fields = {
            "所属采购单": [f"@{po_code}"],
            "货品": [item["product"]["rid"]],
            "数量": item["qty"],
            "单价": _num_out(item["price"]),
            "备注": item["note"],
        }
        steps.add("采购明细", steps.code("d"), fields)
        info_items.append({
            "商品": item["product"]["label"],
            "规格ID": item["sku"],
            "数量": item["qty"],
            "单价": _num_out(item["price"]),
            "金额": _flt(amount),
            "含运单件成本": _flt(unit_cost, 4),
        })
    purchase_amount = detail_amount + freight
    info = {
        "动作": "进货",
        "单号": order_name,
        "下单日期": order_date_s,
        "明细": info_items,
        "合计件数": total_qty,
        "运费": _num_out(freight),
        "明细金额": _flt(detail_amount),
        "采购金额": _flt(purchase_amount),
        "影响": (
            f"新增采购单 1 张、采购明细 {len(parsed)} 条；仅登记采购与在途，"
            "不生成库存流水、不记付款；到货请用「到货」，付款请在账目记一笔关联采购单；"
            "到货后由成本.py预演并按摘要过账"
        ),
    }
    return {"说明": info, "操作": steps.items, "需过账": False}


# --------------------------------------------------------------------------
# 到货
# --------------------------------------------------------------------------

def _plan_arrival(client, data):
    allowed = {"采购单", "明细", "到货日期", "到货仓库"}
    _reject_unknown(data, allowed, "到货")
    _require_keys(data, ["采购单", "明细"], "到货")
    po_name = _req_text(data["采购单"], "采购单", max_len=MAX_ID)
    raw_items = data["明细"]
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("到货明细必须是非空列表")
    item_allowed = {"规格ID", "数量", "到货日期", "到货仓库"}
    parsed = []
    seen_skus = set()
    for idx, item in enumerate(raw_items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"到货明细第 {idx} 项必须是对象")
        _reject_unknown(item, item_allowed, f"到货明细第 {idx} 项")
        _require_keys(item, ["规格ID", "数量"], f"到货明细第 {idx} 项")
        sku = _req_text(item["规格ID"], f"到货明细第 {idx} 项规格ID", max_len=MAX_ID)
        if sku in seen_skus:
            raise ValueError(f"到货明细规格ID重复：{sku}")
        seen_skus.add(sku)
        qty = _qty_input(item["数量"], f"到货明细第 {idx} 项数量")
        eff_date = item.get("到货日期", data.get("到货日期"))
        if eff_date is None:
            raise ValueError(f"到货明细第 {idx} 项缺少到货日期")
        when_dt, date_s = _parse_when(eff_date, f"到货明细第 {idx} 项到货日期")
        eff_wh = item.get("到货仓库", data.get("到货仓库"))
        if eff_wh is None:
            raise ValueError(f"到货明细第 {idx} 项缺到货仓库")
        wh_name = _req_text(eff_wh, f"到货明细第 {idx} 项到货仓库", max_len=100)
        parsed.append({"sku": sku, "qty": qty, "when": when_dt,
                       "date": when_dt.date(), "date_s": date_s,
                       "wh_name": wh_name})

    ctx = _Ctx(client)
    settings = _settings(ctx)
    start = _start_date(settings)
    products, products_by_rid = _products(ctx)
    by_name, _ = _warehouses(ctx)
    closed = _closed_months(ctx)
    posted_ids, max_posted = _posted_info(ctx)

    po_rows = ctx.rows("采购单", ["名称", "下单日期", "运费"])
    hits = [r for r in po_rows if _one(r.get("名称")) == po_name]
    if not hits:
        raise ValueError(f"采购单不存在：{po_name}")
    if len(hits) > 1:
        raise ValueError(f"采购单名称重复，无法确定：{po_name}")
    po = hits[0]
    po_rid = _one(po.get("_record_id"))
    if not po_rid:
        raise ValueError("采购单缺少记录编号")
    po_date = _read_dt(po.get("下单日期"))
    po_freight = _dec_or_zero(po.get("运费"))

    detail_rows = []
    for row in ctx.rows("采购明细", ["所属采购单", "货品", "数量", "单价",
                                    "到货数量", "到货日期", "到货仓库", "备注"]):
        if _first_link(row.get("所属采购单")) != po_rid:
            continue
        rid = _one(row.get("_record_id"))
        product = products_by_rid.get(_first_link(row.get("货品")))
        if not rid or not product or not product.get("sku"):
            continue
        ordered = _read_int(row.get("数量"))
        if ordered is None or ordered <= 0:
            raise ValueError(f"采购明细 {rid} 数量非法，请核对")
        arrived = _read_int(row.get("到货数量")) or 0
        if arrived < 0:
            raise ValueError(f"采购明细 {rid} 到货数量非法，请核对")
        if arrived > ordered:
            raise ValueError(f"采购明细 {rid} 到货数量超过数量，请核对")
        if 0 < arrived < ordered:
            raise ValueError(
                f"采购明细 {rid} 是未拆分的部分到货旧行（数量 {ordered}，已到 {arrived}），"
                "禁止直接修改或继续收货，请先核对拆分为全收行与待收余量行")
        detail_rows.append({
            "row": row, "rid": rid, "product": product, "sku": product["sku"],
            "qty": ordered, "arrived": arrived, "pending": arrived == 0,
        })
    by_sku = {}
    for dr in detail_rows:
        by_sku.setdefault(dr["sku"], []).append(dr)

    existing_total = Decimal("0")
    original_amount = Decimal("0")
    for dr in detail_rows:
        existing_total += Decimal(dr["qty"])
        p = _read_number(dr["row"].get("单价"))
        if p is not None and p >= 0:
            original_amount += p * Decimal(dr["qty"])

    steps = _Steps()
    balance_pairs = []
    quantity_delta = Decimal("0")
    amount_delta = Decimal("0")
    arrivals_info = []
    for item in parsed:
        sku = item["sku"]
        product = products.get(sku)
        if not product:
            raise ValueError(f"未知规格ID：{sku}")
        rows_for_sku = by_sku.get(sku, [])
        if not rows_for_sku:
            raise ValueError(f"采购单 {po_name} 中没有规格 {sku} 的明细")
        pending_rows = [dr for dr in rows_for_sku if dr["pending"]]
        if len(pending_rows) > 1:
            raise ValueError(f"规格 {sku} 存在多条待收采购明细，请核对")
        if not pending_rows:
            raise ValueError(f"规格 {sku} 已全部到货，禁止重复到货")
        dr = pending_rows[0]
        detail = dr["row"]
        pending_qty = dr["qty"]
        if item["qty"] > pending_qty:
            raise ValueError(f"规格 {sku} 到货数量超过未到数量（剩余 {pending_qty}）")
        if f"采购入库:{dr['rid']}" in posted_ids:
            raise ValueError(
                f"采购明细 {dr['rid']} 已有已过账入库记录但未收数量非空，请先核对")
        price = _read_number(detail.get("单价"))
        if price is None or price < 0:
            raise ValueError(f"采购明细 {dr['rid']} 缺少单价，请先补价，不按 0 计算")
        price = _quantize_money(price, f"采购明细 {dr['rid']} 单价")

        _check_not_before_start(item["when"], start, "到货")
        _ensure_open(item["when"].strftime("%Y-%m"), closed, "到货")
        if po_date is not None and item["date"] < po_date.date():
            raise ValueError(f"到货日期早于采购下单日期：{item['date_s']} < {po_date.date().isoformat()}")
        _check_not_backdated(item["when"], max_posted, "到货日期")
        wh = _require_warehouse_name(by_name, item["wh_name"], "到货仓库")

        remaining = pending_qty - item["qty"]
        if remaining > 0:
            fields = {
                "数量": item["qty"],
                "到货数量": item["qty"],
                "到货日期": item["date_s"],
                "到货仓库": [wh["rid"]],
            }
            originals = {k: detail.get(k) for k in fields}
            steps.update("采购明细", dr["rid"], fields, originals)
            new_fields = {
                "所属采购单": [po_rid],
                "货品": [product["rid"]],
                "数量": remaining,
                "单价": _num_out(price),
            }
            note = _one(detail.get("备注"))
            if note:
                new_fields["备注"] = note
            steps.add("采购明细", steps.code("d"), new_fields)
            quantity_delta += Decimal(item["qty"] - pending_qty + remaining)
            amount_delta += (Decimal(item["qty"]) + Decimal(remaining)
                             - Decimal(pending_qty)) * price
            method = (
                f"拆分原未收明细：本次到货 {item['qty']} 件，"
                f"另建待收余量 {remaining} 件（单价不变，采购总数量/金额/运费分摊不变）"
            )
        else:
            fields = {
                "到货数量": item["qty"],
                "到货日期": item["date_s"],
                "到货仓库": [wh["rid"]],
            }
            originals = {k: detail.get(k) for k in fields}
            steps.update("采购明细", dr["rid"], fields, originals)
            method = "全收原待收明细（不新增待收行，数量与运费分摊不变）"
        balance_pairs.append((product["rid"], wh["rid"]))
        arrivals_info.append({
            "商品": product["label"],
            "规格ID": sku,
            "数量": item["qty"],
            "仓库": wh["name"],
            "到货日期": item["date_s"],
            "单价": _num_out(price),
            "方式": method,
            "待收余量": remaining,
            "_price": price,
        })

    added_balance = _ensure_balance_rows(ctx, steps, balance_pairs)
    projected_total = existing_total + quantity_delta
    projected_amount = original_amount + amount_delta
    info_items = []
    for p in arrivals_info:
        price = p.pop("_price")
        unit = price + po_freight / projected_total
        amount = unit * Decimal(p["数量"])
        p["含运单件成本估算"] = _flt(unit, 4)
        p["入库金额估算"] = _flt(amount)
        p["影响"] = "写入到货后需运行成本.py预演生成采购入库流水并按摘要过账"
        info_items.append(p)
    total_qty = sum(item["qty"] for item in parsed)
    info = {
        "动作": "到货",
        "采购单": po_name,
        "下单日期": po_date.date().isoformat() if po_date else None,
        "到货": info_items,
        "合计件数": total_qty,
        "采购总数量": _num_out(projected_total),
        "采购明细金额": _flt(projected_amount),
        "运费": _num_out(po_freight),
        "预计采购总成本": _flt(projected_amount + po_freight),
        "补建库存余额行": added_balance,
        "影响": (
            "写入到货信息并补建缺库存余额行；未收明细初次部分到货时按到货件数拆分为全收行与"
            "唯一待收余量行，采购总数量、明细金额和运费分摊不变，旧已过账行与历史单据不改；"
            "随后运行成本.py预演生成采购入库流水并按摘要过账，不直接改库存或成本"
        ),
    }
    return {"说明": info, "操作": steps.items, "需过账": True}


# --------------------------------------------------------------------------
# 期初
# --------------------------------------------------------------------------

def _plan_opening(client, data):
    allowed = {"日期", "明细"}
    _reject_unknown(data, allowed, "期初")
    _require_keys(data, ["明细"], "期初")
    raw_items = data["明细"]
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("期初明细必须是非空列表")
    item_allowed = {"规格ID", "仓库", "数量", "单位成本", "备注"}
    parsed = []
    for idx, item in enumerate(raw_items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"期初明细第 {idx} 项必须是对象")
        _reject_unknown(item, item_allowed, f"期初明细第 {idx} 项")
        _require_keys(item, ["规格ID", "仓库", "数量"], f"期初明细第 {idx} 项")
        if "单位成本" not in item or item.get("单位成本") is None or item.get("单位成本") == "":
            raise ValueError("期初明细缺少单位成本：请询问操作人，不猜成本")
        sku = _req_text(item["规格ID"], f"期初明细第 {idx} 项规格ID", max_len=MAX_ID)
        wh_name = _req_text(item["仓库"], f"期初明细第 {idx} 项仓库", max_len=100)
        qty = _qty_input(item["数量"], f"期初明细第 {idx} 项数量")
        unit = _decimal_input(item["单位成本"], f"期初明细第 {idx} 项单位成本")
        note = None
        if "备注" in item:
            note = _opt_text(item.get("备注"), f"期初明细第 {idx} 项备注")
        parsed.append({"sku": sku, "wh_name": wh_name, "qty": qty,
                       "unit": unit, "note": note})

    ctx = _Ctx(client)
    settings = _settings(ctx)
    start = _start_date(settings)
    if "日期" in data and data.get("日期") is not None:
        when_dt, date_s = _parse_when(data["日期"], "日期")
    else:
        when_dt = datetime(start.year, start.month, start.day, tzinfo=CN_TZ)
        date_s = start.isoformat()
    _check_not_before_start(when_dt, start, "期初")
    closed = _closed_months(ctx)
    _ensure_open(when_dt.strftime("%Y-%m"), closed, "期初")
    _, max_posted = _posted_info(ctx)
    _check_not_backdated(when_dt, max_posted, "期初日期")
    products, _ = _products(ctx)
    by_name, _ = _warehouses(ctx)

    existing_initial = set()
    for row in ctx.rows("库存调整", ["类型", "货品", "仓库"]):
        if _one(row.get("类型")) != "期初库存":
            continue
        p = _first_link(row.get("货品"))
        w = _first_link(row.get("仓库"))
        if p and w:
            existing_initial.add((p, w))

    seen = set()
    resolved = []
    for item in parsed:
        product = products.get(item["sku"])
        if not product:
            raise ValueError(f"未知规格ID：{item['sku']}")
        wh = _require_warehouse_name(by_name, item["wh_name"], "期初仓库")
        pair = (product["rid"], wh["rid"])
        if pair in seen:
            raise ValueError(f"期初明细规格仓库重复：{item['sku']} @ {wh['name']}")
        seen.add(pair)
        if pair in existing_initial:
            raise ValueError(
                f"规格 {item['sku']} 在仓库 {wh['name']} 已有期初库存记录，禁止重复")
        resolved.append({**item, "product": product, "wh": wh, "pair": pair})

    steps = _Steps()
    info_items = []
    total_qty = 0
    total_amount = Decimal("0")
    for item in resolved:
        product = item["product"]
        wh = item["wh"]
        amount = item["unit"] * item["qty"]
        total_qty += item["qty"]
        total_amount += amount
        fields = {
            "摘要": f"期初库存 {product['label']} {wh['name']} {item['qty']}件",
            "日期": date_s,
            "类型": "期初库存",
            "货品": [product["rid"]],
            "仓库": [wh["rid"]],
            "数量": item["qty"],
            "单位成本": _num_out(item["unit"]),
            "备注": item["note"],
        }
        steps.add("库存调整", steps.code("a"), fields)
        info_items.append({
            "商品": product["label"],
            "规格ID": item["sku"],
            "仓库": wh["name"],
            "数量": item["qty"],
            "单位成本": _num_out(item["unit"]),
            "金额": _flt(amount),
        })
    added_balance = _ensure_balance_rows(ctx, steps, [item["pair"] for item in resolved])
    info = {
        "动作": "期初",
        "日期": date_s,
        "明细": info_items,
        "合计件数": total_qty,
        "合计金额": _flt(total_amount),
        "补建库存余额行": added_balance,
        "影响": (
            "新增期初库存调整并补建缺库存余额行；随后运行成本.py预演生成期初库存流水并按摘要过账，"
            "不回算历史订单、不自动回填历史"
        ),
    }
    return {"说明": info, "操作": steps.items, "需过账": True}


# --------------------------------------------------------------------------
# 发货
# --------------------------------------------------------------------------

def _plan_ship(client, data):
    single_allowed = {"订单ID", "发货日期", "发货仓库", "运费", "快递公司", "快递单号"}
    required = ["订单ID", "发货日期", "快递公司", "快递单号"]
    if "订单" in data:
        if set(data) != {"订单"}:
            raise ValueError("批量发货仅接受「订单」参数，不能与其他参数混用")
        raw_items = data["订单"]
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("发货订单必须是非空列表")
        items = raw_items
    else:
        _reject_unknown(data, single_allowed, "发货")
        items = [data]

    parsed = []
    seen_oids = set()
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"发货第 {idx} 项必须是对象")
        _reject_unknown(item, single_allowed, f"发货第 {idx} 项")
        _require_keys(item, required, f"发货第 {idx} 项")
        oid = _req_text(item["订单ID"], f"发货第 {idx} 项订单ID", max_len=MAX_ID)
        if oid in seen_oids:
            raise ValueError(f"发货订单重复：{oid}")
        seen_oids.add(oid)
        when_dt, date_s = _parse_when(item["发货日期"], f"发货第 {idx} 项发货日期")
        freight = None
        if "运费" in item and item.get("运费") not in (None, ""):
            freight = _decimal_input(item["运费"], f"发货第 {idx} 项运费")
        carrier = _req_text(item["快递公司"], f"发货第 {idx} 项快递公司", max_len=50)
        if carrier not in CARRIERS:
            raise ValueError(f"快递公司只能是：{'、'.join(sorted(CARRIERS))}")
        tracking = _req_text(item["快递单号"], f"发货第 {idx} 项快递单号", max_len=MAX_ID)
        wh_name = None
        if item.get("发货仓库") is not None:
            wh_name = _req_text(item["发货仓库"], f"发货第 {idx} 项发货仓库", max_len=100)
        parsed.append({"oid": oid, "when": when_dt, "date": when_dt.date(),
                       "date_s": date_s, "freight": freight,
                       "carrier": carrier, "tracking": tracking, "wh_name": wh_name})

    ctx = _Ctx(client)
    settings = _settings(ctx)
    start = _start_date(settings)
    by_name, by_rid = _warehouses(ctx)
    products_by_sku, products_by_rid = _products(ctx)
    closed = _closed_months(ctx)
    posted_ids, max_posted = _posted_info(ctx)

    order_rows = ctx.rows("订单", [
        "订单ID", "支付时间", "发货状态", "售后状态", "发货仓库",
        "发货日期", "快递公司", "快递单号", "运费", "导入批次",
    ])
    orders_by_id = {}
    for row in order_rows:
        oid = _one(row.get("订单ID"))
        if not oid:
            continue
        if oid in orders_by_id:
            raise ValueError(f"订单表订单ID重复，无法确定：{oid}")
        orders_by_id[oid] = row

    line_rows = ctx.rows("订单行", [
        "订单", "订单ID文本", "规格ID", "商品", "件数", "支付金额",
        "库存口径", "发货仓库覆盖",
    ])
    lines_by_order = {}
    for row in line_rows:
        orid = _first_link(row.get("订单"))
        oid_text = _one(row.get("订单ID文本"))
        if orid:
            lines_by_order.setdefault(("rid", orid), []).append(row)
        if oid_text:
            lines_by_order.setdefault(("oid", oid_text), []).append(row)

    steps = _Steps()
    balance_pairs = []
    info_orders = []
    for item in parsed:
        oid = item["oid"]
        order = orders_by_id.get(oid)
        if not order:
            raise ValueError(f"订单不存在：{oid}")
        order_rid = _one(order.get("_record_id"))
        if not order_rid:
            raise ValueError(f"订单缺少记录编号：{oid}")

        status = _one(order.get("发货状态"))
        if status in {"已发货", "已签收"}:
            raise ValueError(f"订单 {oid} 已发货或为历史订单，禁止修改或重复发货")
        if status == "已取消":
            raise ValueError(f"订单 {oid} 已取消，禁止发货")
        if status != "待发货":
            raise ValueError(f"订单 {oid} 当前发货状态不是待发货：{status or '空'}")

        batch = _one(order.get("导入批次"))
        if batch.startswith("历史订单"):
            raise ValueError(f"订单 {oid} 属于历史订单，禁止新出库")

        pay_dt = _read_dt(order.get("支付时间"))
        if pay_dt is None:
            raise ValueError(f"订单 {oid} 缺少或无法解析支付时间")
        pay_date = pay_dt.date()
        if pay_date < start:
            raise ValueError(f"订单 {oid} 支付时间早于库存起算日，历史订单禁止新出库")
        pay_month = pay_dt.strftime("%Y-%m")
        _ensure_open(pay_month, closed, "发货")
        ship_dt = item["when"]
        _check_not_before_start(ship_dt, start, "发货")
        _ensure_open(ship_dt.strftime("%Y-%m"), closed, "发货")
        if len(item["date_s"]) > 10:
            if ship_dt < pay_dt:
                raise ValueError(f"订单 {oid} 发货时间早于支付时间")
        elif item["date"] < pay_date:
            raise ValueError(f"订单 {oid} 发货日期早于支付日期")
        _check_not_backdated(ship_dt, max_posted, "发货日期")

        if item["wh_name"] is not None:
            order_wh = _require_warehouse_name(by_name, item["wh_name"], "发货仓库")
        else:
            existing_wh_rid = _first_link(order.get("发货仓库"))
            if existing_wh_rid:
                order_wh = _warehouse_by_rid(by_rid, existing_wh_rid, "订单发货仓库")
            else:
                default_name = (settings.get("默认发货仓库") or "").strip()
                if not default_name:
                    raise ValueError(f"订单 {oid} 未设置发货仓库且系统设置缺少默认发货仓库")
                order_wh = _require_warehouse_name(by_name, default_name, "默认发货仓库")

        lines = lines_by_order.get(("rid", order_rid), [])
        if not lines:
            lines = lines_by_order.get(("oid", oid), [])
        if not lines:
            raise ValueError(f"订单 {oid} 缺少订单行")

        line_infos = []
        total_qty = 0
        total_amount = Decimal("0")
        for line in lines:
            line_rid = _one(line.get("_record_id"))
            caliber = _one(line.get("库存口径"))
            if caliber == "历史不出库":
                raise ValueError(f"订单 {oid} 含历史不出库订单行，禁止新出库")
            if caliber != "计入库存":
                raise ValueError(f"订单 {oid} 订单行库存口径非法：{caliber or '空'}")
            if line_rid and f"销售出库:{line_rid}" in posted_ids:
                raise ValueError(f"订单 {oid} 已有已过账销售出库，禁止重复发货")
            sku = _one(line.get("规格ID"))
            product = products_by_rid.get(_first_link(line.get("商品")))
            if not product and sku:
                product = products_by_sku.get(sku)
            if not product:
                raise ValueError(f"订单 {oid} 订单行找不到对应商品规格：{sku or '空'}")
            qty = _read_int(line.get("件数"))
            if qty is None or qty <= 0:
                raise ValueError(f"订单 {oid} 订单行件数非法")
            amount = _dec_or_zero(line.get("支付金额"))
            override_rid = _first_link(line.get("发货仓库覆盖"))
            if override_rid:
                line_wh = _warehouse_by_rid(by_rid, override_rid, f"订单 {oid} 发货仓库覆盖")
            else:
                line_wh = order_wh
            balance_pairs.append((product["rid"], line_wh["rid"]))
            total_qty += qty
            total_amount += amount
            line_infos.append({
                "商品": product["label"],
                "规格ID": sku or product["sku"],
                "件数": qty,
                "支付金额": _flt(amount),
            })

        fields = {
            "发货状态": "已发货",
            "发货日期": item["date_s"],
            "发货仓库": [order_wh["rid"]],
            "快递公司": item["carrier"],
            "快递单号": item["tracking"],
        }
        existing_freight_raw = order.get("运费")
        existing_freight_blank = _is_blank_raw(existing_freight_raw)
        freight_pending = False
        if not existing_freight_blank:
            existing_num = _read_number(existing_freight_raw)
            freight_value = (_num_out(existing_num)
                             if existing_num is not None else _one(existing_freight_raw))
            if item["freight"] is not None:
                freight_note = (
                    f"保留订单已有运费 {freight_value}，不覆盖"
                    f"（请求值 {_num_out(item['freight'])} 未采用）")
            else:
                freight_note = f"保留订单已有运费 {freight_value}，不覆盖"
        elif item["freight"] is not None:
            fields["运费"] = _num_out(item["freight"])
            freight_value = _num_out(item["freight"])
            freight_note = "按本次发货写入运费"
        else:
            freight_value = None
            freight_pending = True
            freight_note = "运费未知待补，未写 0；可稍后用补订单费用补后到运费"
        originals = {k: order.get(k) for k in fields}
        steps.update("订单", order_rid, fields, originals)
        info_orders.append({
            "订单ID": oid,
            "支付时间": _dt_out(pay_dt),
            "原发货状态": status,
            "行数": len(lines),
            "件数": total_qty,
            "支付金额": _flt(total_amount),
            "明细": line_infos,
            "发货日期": item["date_s"],
            "发货仓库": order_wh["name"],
            "运费": freight_value,
            "运费待补": freight_pending,
            "运费说明": freight_note,
            "快递公司": item["carrier"],
            "快递单号": item["tracking"],
        })

    added_balance = _ensure_balance_rows(ctx, steps, balance_pairs)
    pending_freight_orders = [o["订单ID"] for o in info_orders if o.get("运费待补")]
    info = {
        "动作": "发货",
        "订单": info_orders,
        "运费待补订单": pending_freight_orders,
        "补建库存余额行": added_balance,
        "影响": (
            "更新订单发货信息（不改订单行数量与金额）；运费未知不写 0 并标待补，"
            "订单已有运费一律保留不覆盖；随后运行成本.py预演销售出库成本与包材分摊"
            "并按摘要过账，不直接扣库存或成本；历史订单不触发新出库"
        ),
    }
    return {"说明": info, "操作": steps.items, "需过账": True}


# --------------------------------------------------------------------------
# 导订单：xlsx / csv / json
# --------------------------------------------------------------------------

def _is_sensitive_header(name):
    low = str(name or "").strip().lower()
    return any(w.lower() in low for w in SENSITIVE_HEADER_WORDS)


def _excel_serial_to_time(raw):
    try:
        d = Decimal(str(raw).strip())
    except InvalidOperation:
        return None
    if not d.is_finite() or d < 20000 or d > 80000:
        return None
    seconds = int((d * Decimal(86400)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    base = datetime(1899, 12, 30, tzinfo=CN_TZ)
    return (base + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


def _local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _xml_from_bytes(data, what):
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise ValueError(f"{what} 不允许包含 DTD/ENTITY")
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError(f"{what} XML 解析失败：{exc}") from None


def _xlsx_rows(path):
    max_total = 0

    def read_entry(zf, name, required=False):
        nonlocal max_total
        try:
            info = zf.getinfo(name)
        except KeyError:
            if required:
                raise ValueError(f"xlsx 缺少必要文件：{name}") from None
            return None
        if info.flag_bits & 0x1:
            raise ValueError("xlsx 不支持加密工作簿")
        if info.file_size > MAX_XLSX_ENTRY:
            raise ValueError(f"xlsx 条目过大：{name}")
        max_total += info.file_size
        if max_total > MAX_XLSX_TOTAL:
            raise ValueError("xlsx 解压总大小过大")
        try:
            return zf.read(name)
        except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
            raise ValueError(f"xlsx 读取失败：{exc}") from None

    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError(f"xlsx 文件无法打开：{exc}") from None
    with zf:
        names = set(zf.namelist())
        wb_data = read_entry(zf, "xl/workbook.xml", required=False)
        sheet_path = ""
        if wb_data is not None:
            wb = _xml_from_bytes(wb_data, "workbook.xml")
            rel_id = ""
            for el in wb.iter():
                if _local(el.tag) == "sheet":
                    for k, v in el.attrib.items():
                        if k == "r:id" or k.endswith("}id"):
                            rel_id = v
                            break
                    break
            rels_data = read_entry(zf, "xl/_rels/workbook.xml.rels", required=False)
            if rels_data is not None and rel_id:
                rels = _xml_from_bytes(rels_data, "workbook.xml.rels")
                for el in rels.iter():
                    if _local(el.tag) == "Relationship" and el.attrib.get("Id") == rel_id:
                        target = el.attrib.get("Target") or ""
                        if target:
                            if target.startswith("/"):
                                sheet_path = posixpath.normpath(target.lstrip("/"))
                            else:
                                sheet_path = posixpath.normpath(
                                    posixpath.join("xl", target))
                        break
        if not sheet_path or sheet_path not in names or not sheet_path.startswith("xl/"):
            sheet_path = "xl/worksheets/sheet1.xml" if "xl/worksheets/sheet1.xml" in names else ""
        if not sheet_path:
            raise ValueError("xlsx 找不到工作表")
        sheet_data = read_entry(zf, sheet_path, required=True)

        shared = []
        sst_data = read_entry(zf, "xl/sharedStrings.xml", required=False)
        if sst_data is not None:
            sst = _xml_from_bytes(sst_data, "sharedStrings.xml")
            for si in sst:
                if _local(si.tag) != "si":
                    continue
                parts = []

                def collect(el):
                    ln = _local(el.tag)
                    if ln == "rPh":
                        return
                    if ln == "t":
                        parts.append(el.text or "")
                        return
                    for child in el:
                        collect(child)

                for child in si:
                    collect(child)
                shared.append("".join(parts))
        root = _xml_from_bytes(sheet_data, "工作表")
        row_elems = [el for el in root.iter() if _local(el.tag) == "row"]
        if not row_elems:
            raise ValueError("订单文件为空")
        if len(row_elems) > MAX_XLSX_ROWS:
            raise ValueError("订单文件行数过多")

        def cell_value(cell, col_name=None):
            ctype = cell.attrib.get("t")
            v_el = None
            is_el = None
            for child in cell:
                ln = _local(child.tag)
                if ln == "v":
                    v_el = child
                elif ln == "is":
                    is_el = child
            if ctype == "s":
                raw = (v_el.text if v_el is not None else "") or ""
                try:
                    idx = int(raw)
                except ValueError:
                    raise ValueError("xlsx 共享字符串索引非法") from None
                if idx < 0 or idx >= len(shared):
                    raise ValueError("xlsx 共享字符串越界")
                return shared[idx]
            if ctype == "inlineStr":
                parts = []
                if is_el is not None:
                    for t in is_el.iter():
                        if _local(t.tag) == "t":
                            parts.append(t.text or "")
                return "".join(parts)
            raw = (v_el.text if v_el is not None else "") or ""
            if ctype == "b":
                return "TRUE" if raw == "1" else "FALSE"
            if col_name == "支付时间" and (ctype is None or ctype == "n"):
                serial = _excel_serial_to_time(raw)
                if serial is not None:
                    return serial
            return raw

        def col_index(cell):
            ref = cell.attrib.get("r") or ""
            m = _CELL_REF_RE.match(ref.upper())
            if not m:
                return None
            letters = m.group(1)
            n = 0
            for ch in letters:
                n = n * 26 + (ord(ch) - 64)
            return n - 1

        header_cells = row_elems[0]
        headers = {}
        seq = 0
        for cell in header_cells:
            if _local(cell.tag) != "c":
                continue
            ci = col_index(cell)
            if ci is None:
                ci = seq
            seq = ci + 1
            text = str(cell_value(cell, "表头") or "").strip()
            if text and text in headers:
                raise ValueError(f"订单表头重复：{text}")
            if text:
                headers[text] = ci
        missing = [c for c in REQUIRED_ORDER_COLUMNS if c not in headers]
        if missing:
            raise ValueError(f"订单文件缺少必需列：{'、'.join(missing)}")
        allowed_idx = {headers[c]: c for c in headers if c in INPUT_ORDER_COLUMNS}
        out = []
        for r_i, row_el in enumerate(row_elems[1:], start=2):
            data = {}
            seq = 0
            for cell in row_el:
                if _local(cell.tag) != "c":
                    continue
                ci = col_index(cell)
                if ci is None:
                    ci = seq
                seq = ci + 1
                col_name = allowed_idx.get(ci)
                if col_name is None:
                    continue
                data[col_name] = cell_value(cell, col_name)
            if any(str(v or "").strip() for v in data.values()):
                out.append((r_i, data))
        if not out:
            raise ValueError("订单文件没有订单行")
        return out


def _csv_rows(path):
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ValueError(f"订单文件无法读取：{exc}") from None
    if not raw.strip():
        raise ValueError("订单文件为空")
    text = None
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("订单 CSV 编码无法识别（请使用 UTF-8）")
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("订单文件为空") from None
    headers = {}
    for i, h in enumerate(header):
        name = (h or "").replace("\ufeff", "").strip()
        if not name:
            continue
        if name in headers:
            raise ValueError(f"订单表头重复：{name}")
        headers[name] = i
    missing = [c for c in REQUIRED_ORDER_COLUMNS if c not in headers]
    if missing:
        raise ValueError(f"订单文件缺少必需列：{'、'.join(missing)}")
    allowed_idx = {headers[c]: c for c in headers if c in INPUT_ORDER_COLUMNS}
    out = []
    for r_i, values in enumerate(reader, start=2):
        data = {}
        for ci, col_name in allowed_idx.items():
            if ci < len(values):
                data[col_name] = values[ci]
        if any(str(v or "").strip() for v in data.values()):
            out.append((r_i, data))
    if not out:
        raise ValueError("订单文件没有订单行")
    return out


def _json_rows(path):
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError(f"订单文件无法读取：{exc}") from None
    if not text.strip():
        raise ValueError("订单文件为空")
    try:
        obj = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"订单 JSON 解析失败：{exc}") from None
    if isinstance(obj, dict):
        picked = None
        for key in ("订单行", "订单", "rows"):
            if key in obj:
                picked = obj[key]
                break
        if picked is None and "订单ID" in obj:
            picked = [obj]
        if picked is None:
            raise ValueError("订单 JSON 需为订单行数组或含「订单行」数组的对象")
        obj = picked
    if not isinstance(obj, list):
        raise ValueError("订单 JSON 需为订单行数组")
    if not obj:
        raise ValueError("订单文件没有订单行")
    out = []
    union_keys = set()
    for idx, item in enumerate(obj, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"订单 JSON 第 {idx} 项必须是对象")
        row = {}
        for key, value in item.items():
            if key in INPUT_ORDER_COLUMNS:
                row[key] = value
                union_keys.add(key)
            elif _is_sensitive_header(key):
                continue
            else:
                raise ValueError(f"订单 JSON 含未知字段：{key}")
        if any(str(v if v is not None else "").strip() for v in row.values()):
            out.append((idx, row))
    if not out:
        raise ValueError("订单文件没有订单行")
    missing = [c for c in REQUIRED_ORDER_COLUMNS if c not in union_keys]
    if missing:
        raise ValueError(f"订单文件缺少必需列：{'、'.join(missing)}")
    return out


def _plan_import_orders(client, data):
    allowed = {"文件", "导入批次", "渠道类型"}
    _reject_unknown(data, allowed, "导订单")
    _require_keys(data, ["文件"], "导订单")
    file_text = _req_text(data["文件"], "文件", max_len=1000)
    path = Path(file_text)
    if not path.is_file():
        raise ValueError(f"订单文件不存在：{file_text}")
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        kind = "xlsx"
        raw_rows = _xlsx_rows(path)
    elif suffix == ".csv":
        kind = "csv"
        raw_rows = _csv_rows(path)
    elif suffix == ".json":
        kind = "json"
        raw_rows = _json_rows(path)
    else:
        raise ValueError("订单文件仅支持 xlsx、csv 或 json")

    import_batch = DEFAULT_IMPORT_BATCH
    if data.get("导入批次") is not None:
        import_batch = _req_text(data["导入批次"], "导入批次", max_len=100)
        if import_batch.startswith("历史订单"):
            raise ValueError("导入批次不能以「历史订单」开头")
    channel_type = "小红书"
    if data.get("渠道类型") is not None:
        channel_type = _req_text(data["渠道类型"], "渠道类型", max_len=50)
        if channel_type not in CHANNEL_TYPES:
            raise ValueError(f"渠道类型只能是：{'、'.join(sorted(CHANNEL_TYPES))}")

    ctx = _Ctx(client)
    settings = _settings(ctx)
    start = _start_date(settings)
    by_name, _ = _warehouses(ctx)
    default_wh = _default_warehouse(settings, by_name)
    default_wh_name = default_wh["name"]
    products_by_sku, _ = _products(ctx)
    closed = _closed_months(ctx)
    existing_orders = ctx.rows("订单", ["订单ID"])
    existing_order_ids = {_one(r.get("订单ID")) for r in existing_orders
                          if _one(r.get("订单ID"))}
    order_id_by_rid = {_one(r.get("_record_id")): _one(r.get("订单ID"))
                       for r in existing_orders
                       if _one(r.get("_record_id")) and _one(r.get("订单ID"))}
    existing_line_keys = set()
    for row in ctx.rows("订单行", ["订单", "订单ID文本", "规格ID"]):
        oid = _one(row.get("订单ID文本")) or order_id_by_rid.get(
            _first_link(row.get("订单")), "")
        sku = _one(row.get("规格ID"))
        if oid and sku:
            existing_line_keys.add((oid, sku))

    groups = {}
    group_order = []
    for row_no, raw in raw_rows:
        try:
            oid = _file_id(raw.get("订单ID"), "订单ID")
        except ValueError as exc:
            raise ValueError(f"第 {row_no} 行：{exc}") from None
        if not oid:
            raise ValueError(f"第 {row_no} 行缺少订单ID")
        if oid not in groups:
            groups[oid] = {
                "errors": [], "lines": [], "pay_times": set(), "accounts": set(),
                "row_count": 0,
            }
            group_order.append(oid)
        g = groups[oid]
        g["row_count"] += 1
        row_errors = []

        def take_required(field, parser):
            val = raw.get(field)
            if val is None or (isinstance(val, str) and not val.strip()):
                row_errors.append(f"缺少{field}")
                return None
            try:
                return parser(val)
            except ValueError as exc:
                row_errors.append(str(exc))
                return None

        sku = take_required("规格ID", lambda v: _file_id(v, "规格ID"))
        pay_time = take_required("支付时间", _parse_payment_time)
        amount = take_required("支付金额", lambda v: _file_money(v, "支付金额"))
        qty = take_required("支付件数", lambda v: _file_qty(v, "支付件数"))

        optional = {}

        def take_optional(field):
            if field not in raw:
                return ""
            try:
                return _file_text(raw.get(field), field)
            except ValueError as exc:
                row_errors.append(str(exc))
                return ""

        for field in ("规格名称", "笔记ID", "笔记名称", "一级载体名称",
                      "渠道", "归属账号昵称"):
            optional[field] = take_optional(field)

        if pay_time:
            g["pay_times"].add(pay_time)
        if optional["归属账号昵称"]:
            g["accounts"].add(optional["归属账号昵称"])
        if row_errors:
            for err in row_errors:
                g["errors"].append(f"第 {row_no} 行{err}")
            continue
        g["lines"].append({
            "sku": sku, "pay_time": pay_time, "amount": amount, "qty": qty,
            "spec_name": optional["规格名称"],
            "note_id": optional["笔记ID"],
            "note_name": optional["笔记名称"],
            "carrier": optional["一级载体名称"],
            "channel": optional["渠道"],
            "account": optional["归属账号昵称"],
        })

    steps = _Steps()
    new_orders_info = []
    duplicate_orders = []
    isolated_orders = []
    total_lines = 0
    total_qty = 0
    total_amount = Decimal("0")
    normal_orders = 0
    historical_isolated = 0

    for oid in group_order:
        g = groups[oid]
        reasons = list(g["errors"])
        if len(g["pay_times"]) > 1:
            reasons.append("同单支付时间不一致")
        if len(g["accounts"]) > 1:
            reasons.append("同单归属账号不一致")
        skus = [line["sku"] for line in g["lines"]]
        dups = sorted({s for s in skus if skus.count(s) > 1})
        if dups:
            reasons.append("同单重复规格ID：" + "、".join(dups))
        unknown = sorted({s for s in skus if s not in products_by_sku})
        if unknown:
            reasons.append("未知规格ID：" + "、".join(unknown))

        dup_reasons = []
        if oid in existing_order_ids:
            dup_reasons.append("订单已存在，禁止改写旧订单")
        elif any((oid, sku) in existing_line_keys for sku in skus):
            dup_reasons.append("订单行已存在，禁止改写旧订单")
        if dup_reasons:
            duplicate_orders.append({
                "订单ID": oid,
                "原因": dup_reasons + [r for r in reasons if r not in dup_reasons],
            })
            continue
        if reasons or not g["lines"]:
            isolated_orders.append({"订单ID": oid, "原因": reasons or ["没有有效明细"]})
            continue

        pay_time = next(iter(g["pay_times"]))
        pay_date = date.fromisoformat(pay_time[:10])
        if pay_date < start:
            isolated_orders.append({
                "订单ID": oid,
                "原因": [
                    f"支付时间早于库存起算日 {start.isoformat()}，历史订单整单隔离，"
                    "不自动写入、不擅自写已签收，请核对后另行处理"
                ],
            })
            historical_isolated += 1
            continue
        month = pay_time[:7]
        if month in closed:
            raise ValueError(f"订单 {oid} 支付月份 {month} 已结账，禁止导入")
        account = next(iter(g["accounts"]), "") if g["accounts"] else ""
        batch = import_batch

        order_fields = {
            "订单ID": oid,
            "支付时间": pay_time,
            "渠道类型": channel_type,
            "发货状态": "待发货",
            "售后状态": "无",
            "发货仓库": [default_wh["rid"]],
            "导入批次": batch,
        }
        if account:
            order_fields["归属账号"] = account
        order_code = steps.code("o")
        steps.add("订单", order_code, order_fields)

        line_infos = []
        order_qty = 0
        order_amount = Decimal("0")
        for line in g["lines"]:
            product = products_by_sku[line["sku"]]
            line_fields = {
                "订单": [f"@{order_code}"],
                "订单ID文本": oid,
                "规格ID": line["sku"],
                "商品": [product["rid"]],
                "件数": line["qty"],
                "支付金额": _num_out(line["amount"]),
                "支付时间": line["pay_time"],
                "导入批次": batch,
                "库存口径": "计入库存",
            }
            if line["spec_name"]:
                line_fields["规格名称"] = line["spec_name"]
            if line["note_id"]:
                line_fields["笔记ID"] = line["note_id"]
            if line["note_name"]:
                line_fields["笔记名称"] = line["note_name"]
            if line["carrier"]:
                line_fields["一级载体"] = line["carrier"]
            if line["channel"]:
                line_fields["渠道页"] = line["channel"]
            steps.add("订单行", steps.code("l"), line_fields)
            order_qty += line["qty"]
            order_amount += line["amount"]
            line_infos.append({
                "商品": product["label"],
                "规格ID": line["sku"],
                "件数": line["qty"],
                "支付金额": _flt(line["amount"]),
            })

        total_lines += len(g["lines"])
        total_qty += order_qty
        total_amount += order_amount
        normal_orders += 1
        new_orders_info.append({
            "订单ID": oid,
            "支付时间": pay_time,
            "行数": len(g["lines"]),
            "件数": order_qty,
            "支付金额": _flt(order_amount),
            "库存口径": "计入库存",
            "发货状态": "待发货",
            "发货仓库": default_wh_name,
            "行": line_infos,
        })

    info = {
        "动作": "导订单",
        "文件": path.name,
        "格式": kind,
        "起算日": start.isoformat(),
        "默认发货仓库": default_wh_name,
        "新导入": {
            "订单数": len(new_orders_info),
            "行数": total_lines,
            "总件数": total_qty,
            "总支付金额": _flt(total_amount),
            "计入库存订单数": normal_orders,
            "历史隔离订单数": historical_isolated,
            "订单": new_orders_info,
        },
        "重复跳过": duplicate_orders,
        "整单隔离": isolated_orders,
        "影响": (
            f"新增订单 {len(new_orders_info)} 张、订单行 {total_lines} 行；"
            "支付金额按明细行汇总一次，整单不重复计；支付时间早于起算日的历史订单整单隔离不写入"
        ),
        "后续过账": "发货时另走「发货」动作，再由成本.py预演并按摘要过账；历史订单不自动导入也不触发出库",
    }
    return {"说明": info, "操作": steps.items, "需过账": False}


def _is_blank_raw(value):
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return False


# --------------------------------------------------------------------------
# 补订单费用
# --------------------------------------------------------------------------

def _plan_order_fees(client, data):
    allowed = {"订单ID", "平台佣金", "支付手续费", "运费", "后到运费"}
    fee_map = {
        "平台佣金": "平台佣金",
        "支付手续费": "支付手续费",
        "运费": "运费",
        "后到运费": "运费",
    }
    if "订单" in data:
        if set(data) != {"订单"}:
            raise ValueError("批量补订单费用仅接受「订单」参数，不能与其他参数混用")
        raw_items = data["订单"]
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("补订单费用订单列表必须非空")
        items = raw_items
    else:
        _reject_unknown(data, allowed, "补订单费用")
        items = [data]

    parsed = []
    seen = set()
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"补订单费用第 {idx} 项必须是对象")
        _reject_unknown(item, allowed, f"补订单费用第 {idx} 项")
        _require_keys(item, ["订单ID"], f"补订单费用第 {idx} 项")
        if "运费" in item and "后到运费" in item:
            raise ValueError(f"补订单费用第 {idx} 项不能同时提供运费和后到运费")
        oid = _req_text(item["订单ID"], f"补订单费用第 {idx} 项订单ID", max_len=MAX_ID)
        if oid in seen:
            raise ValueError(f"补订单费用订单重复：{oid}")
        seen.add(oid)
        fees = {}
        for key in ("平台佣金", "支付手续费", "运费", "后到运费"):
            if key not in item:
                continue
            if item.get(key) is None or item.get(key) == "":
                raise ValueError(f"补订单费用第 {idx} 项{key}不能为空")
            fees[fee_map[key]] = _decimal_input(item[key], f"补订单费用第 {idx} 项{key}")
        if not fees:
            raise ValueError(
                f"补订单费用第 {idx} 项至少提供平台佣金、支付手续费或运费之一")
        parsed.append((oid, fees))

    ctx = _Ctx(client)
    settings = _settings(ctx)
    start = _start_date(settings)
    closed = _closed_months(ctx)
    order_rows = ctx.rows("订单", [
        "订单ID", "支付时间", "发货状态", "导入批次",
        "平台佣金", "支付手续费", "运费",
    ])
    orders_by_id = {}
    order_oid_by_rid = {}
    for row in order_rows:
        oid = _one(row.get("订单ID"))
        if not oid:
            continue
        if oid in orders_by_id:
            raise ValueError(f"订单表订单ID重复，无法确定：{oid}")
        orders_by_id[oid] = row
        rid = _one(row.get("_record_id"))
        if rid:
            order_oid_by_rid[rid] = oid
    historical_line_oids = set()
    for row in ctx.rows("订单行", ["订单", "订单ID文本", "库存口径"]):
        if _one(row.get("库存口径")) != "历史不出库":
            continue
        oid = _one(row.get("订单ID文本")) or order_oid_by_rid.get(
            _first_link(row.get("订单")), "")
        if oid:
            historical_line_oids.add(oid)

    steps = _Steps()
    infos = []
    total_diff = Decimal("0")
    for oid, fees in parsed:
        order = orders_by_id.get(oid)
        if not order:
            raise ValueError(f"订单不存在：{oid}")
        rid = _one(order.get("_record_id"))
        if not rid:
            raise ValueError(f"订单缺少记录编号：{oid}")
        status = _one(order.get("发货状态"))
        if status == "已取消":
            raise ValueError(f"订单 {oid} 已取消，禁止补订单费用")
        batch = _one(order.get("导入批次"))
        if batch.startswith("历史订单"):
            raise ValueError(f"订单 {oid} 属于历史订单，禁止补订单费用")
        pay_dt = _read_dt(order.get("支付时间"))
        if pay_dt is None:
            raise ValueError(f"订单 {oid} 缺少或无法解析支付时间")
        if pay_dt.date() < start:
            raise ValueError(f"订单 {oid} 支付时间早于库存起算日，历史订单禁止补订单费用")
        if oid in historical_line_oids:
            raise ValueError(f"订单 {oid} 含历史不出库订单行，禁止补订单费用")
        _ensure_open(pay_dt.strftime("%Y-%m"), closed, "补订单费用")

        fields = {}
        originals = {}
        before = {}
        after = {}
        diff = {}
        order_diff = Decimal("0")
        for field, amount in fees.items():
            current = order.get(field)
            if not _is_blank_raw(current):
                raise ValueError(
                    f"订单 {oid} 的{field}已有值，只补空值、禁止覆盖：{current!r}")
            fields[field] = _num_out(amount)
            originals[field] = current
            before[field] = None
            after[field] = _num_out(amount)
            diff[field] = _num_out(amount)
            order_diff += amount
        steps.update("订单", rid, fields, originals)
        total_diff += order_diff
        infos.append({
            "订单ID": oid,
            "支付时间": _dt_out(pay_dt),
            "发货状态": status,
            "补前": before,
            "补后": after,
            "差额": diff,
            "差额合计": _flt(order_diff),
            "影响": "只补空值，不覆盖已有费用；影响订单费用与毛利，不改订单行、库存与成本",
        })

    info = {
        "动作": "补订单费用",
        "订单": infos,
        "差额合计": _flt(total_diff),
        "影响": (
            "按实际订单ID补平台佣金、支付手续费或后到运费到空值字段；只补空值、不推断费率、"
            "不改结账月和历史订单、不触发库存成本过账"
        ),
    }
    return {"说明": info, "操作": steps.items, "需过账": False}


# --------------------------------------------------------------------------
# 分派
# --------------------------------------------------------------------------

def plan(client, action, data):
    """只读读取并返回 {"说明", "操作", "需过账"}；不自行写入。"""
    if action not in ACTIONS:
        raise ValueError(f"进销模块不支持动作：{action!r}")
    if not isinstance(data, dict):
        raise ValueError("业务参数必须是中文键 JSON 对象")
    if action == "进货":
        return _plan_purchase(client, data)
    if action == "到货":
        return _plan_arrival(client, data)
    if action == "期初":
        return _plan_opening(client, data)
    if action == "发货":
        return _plan_ship(client, data)
    if action == "导订单":
        return _plan_import_orders(client, data)
    return _plan_order_fees(client, data)
