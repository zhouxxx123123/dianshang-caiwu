#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""月末包材核对与历史缺价补价只读预演。

只读调用 posting.Client.list，不写飞书、不写文件、不修改利润。
中文命令，使用 python3 -IB 运行。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import posting  # noqa: E402
import 摸底联动  # noqa: E402

ORDER_FIELDS = ["订单ID", "发货状态", "支付时间"]
LINE_FIELDS = [
    "订单", "订单ID文本", "规格ID", "件数", "退货入库件数",
    "库存口径", "成本单价快照", "批次商品成本", "包装成本快照", "行包材分",
]
MONTHLY_FIELDS = ["月份", "结账状态"]

MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
CST = timezone(timedelta(hours=8))
Q2 = Decimal("0.01")
Q4 = Decimal("0.0001")


def _text(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, list):
        parts = [_text(item) for item in value]
        return "".join(part for part in parts if part).strip()
    if isinstance(value, dict):
        for key in ("text", "name", "value", "id", "record_id"):
            if value.get(key) is not None:
                found = _text(value[key])
                if found:
                    return found
        return ""
    return str(value).strip()


def _option(value):
    if isinstance(value, list):
        for item in value:
            found = _option(item)
            if found:
                return found
        return ""
    if isinstance(value, dict):
        for key in ("name", "text", "value"):
            if value.get(key) is not None:
                found = _option(value[key])
                if found:
                    return found
        return ""
    return _text(value)


def _link_ids(value):
    out = []
    if isinstance(value, list):
        for item in value:
            out.extend(_link_ids(item))
    elif isinstance(value, dict):
        rid = value.get("record_id") or value.get("id")
        if rid:
            out.append(str(rid).strip())
    elif isinstance(value, str) and value.strip():
        out.append(value.strip())
    return out


def _try_int(value):
    raw = _text(value).strip()
    if raw == "":
        return None
    try:
        d = Decimal(raw.replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d != d.to_integral_value():
        return None
    return int(d)


def _try_decimal(value):
    raw = _text(value).strip().replace(",", "")
    if raw == "":
        return None
    try:
        d = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite():
        return None
    return d


def _parse_decimal_value(value, max_places):
    if value is None:
        return None, "为空"
    raw = _text(value).strip().replace(",", "")
    if raw == "":
        return None, "为空"
    try:
        d = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None, "不是合法十进制数"
    if not d.is_finite():
        return None, "不是合法十进制数"
    q = d.quantize(Decimal(1).scaleb(-max_places), rounding=ROUND_HALF_UP)
    if d != q:
        return None, f"小数最多{max_places}位"
    return d, None


def _fmt_money(d, places):
    if d is None:
        return None
    q = d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    return f"{q:.{places}f}"


def _check_until(until):
    if until is None:
        return None
    if not isinstance(until, str) or not MONTH_RE.match(until):
        raise ValueError(f"--截至 必须是 YYYY-MM：{until!r}")
    return until


def _payment_month(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            ts = float(value)
            if ts > 1e12:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=CST).strftime("%Y-%m")
        except (OverflowError, OSError, ValueError):
            return None
    raw = _text(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        try:
            ts = float(raw)
            if ts > 1e12:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=CST).strftime("%Y-%m")
        except (OverflowError, OSError, ValueError):
            return None
    norm = raw.replace("/", "-")
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(norm)
        dt = dt.replace(tzinfo=CST) if dt.tzinfo is None else dt.astimezone(CST)
        return dt.strftime("%Y-%m")
    except ValueError:
        pass
    match = re.match(r"^(\d{4})-(\d{1,2})(?:$|[-T ])", norm)
    if match:
        month = int(match.group(2))
        if 1 <= month <= 12:
            return f"{match.group(1)}-{month:02d}"
    return None


def _parse_json_rows(raw):
    s = (raw or "").strip()
    if not s:
        return []
    try:
        data = json.loads(s)
    except ValueError:
        rows = []
        for idx, line in enumerate(s.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError as exc:
                raise ValueError(f"第{idx}行不是合法 JSON") from exc
        return rows
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return [data]
    raise ValueError("输入必须是 JSON 数组、对象或 JSONL")


def _load_input(path):
    if path is None:
        return []
    try:
        if path == "-":
            raw = sys.stdin.read()
        else:
            raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"无法读取输入：{exc}") from exc
    return _parse_json_rows(raw)


def _index_orders(orders):
    by_rid = {}
    by_id = {}
    for row in orders:
        rid = _text(row.get("_record_id"))
        if rid:
            by_rid[rid] = row
        oid = _text(row.get("订单ID"))
        if oid and oid not in by_id:
            by_id[oid] = row
    return by_rid, by_id


def _find_order(line, by_rid, by_id):
    for rid in _link_ids(line.get("订单")):
        if rid in by_rid:
            return by_rid[rid]
    oid = _text(line.get("订单ID文本"))
    if oid and oid in by_id:
        return by_id[oid]
    return None


def _monthly_status_map(monthly_rows):
    out = {}
    for row in monthly_rows:
        month = _text(row.get("月份"))
        if not month:
            continue
        status = _option(row.get("结账状态"))
        out[month] = status if status in {"未结账", "已结账"} else ""
    return out


def parse_actual_entries(raw):
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise ValueError("实际消耗凭据必须是 JSON 数组")
    out = {}
    for idx, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"实际消耗第{idx}条不是对象")
        month = _text(item.get("月份"))
        if not MONTH_RE.match(month):
            raise ValueError(f"实际消耗第{idx}条月份非法：{month!r}")
        if month in out:
            raise ValueError(f"实际消耗月份重复：{month}")
        amount = None
        raw_amount = item.get("实际消耗")
        if raw_amount is not None and _text(raw_amount).strip() != "":
            value, err = _parse_decimal_value(raw_amount, 2)
            if err or value < 0:
                raise ValueError(f"实际消耗第{idx}条金额非法：{err or '不能为负数'}")
            amount = value.quantize(Q2, rounding=ROUND_HALF_UP)
        evidence = _text(item.get("凭据")).strip()
        out[month] = {"金额": amount, "凭据": evidence or None}
    return out


def _new_pack_bucket(month):
    return {
        "月份": month,
        "旧历史行数": 0,
        "旧历史标准耗用": Decimal("0.00"),
        "新行行数": 0,
        "新行标准耗用": Decimal("0.00"),
        "待发货未扣行数": 0,
        "已取消行数": 0,
        "待核对行数": 0,
        "reasons": {},
    }


def _add_reason(bucket, reason):
    bucket["待核对行数"] += 1
    bucket["reasons"][reason] = bucket["reasons"].get(reason, 0) + 1


def build_packaging_report(orders, lines, actual_by_month, until=None):
    until = _check_until(until)
    by_rid, by_id = _index_orders(orders)
    months = {}
    unassigned_pending = 0
    unassigned_reasons = {}

    def bucket_for(month):
        if month not in months:
            months[month] = _new_pack_bucket(month)
        return months[month]

    for line in lines:
        order = _find_order(line, by_rid, by_id)
        if order is None:
            unassigned_pending += 1
            unassigned_reasons["缺少关联订单"] = unassigned_reasons.get("缺少关联订单", 0) + 1
            continue
        month = _payment_month(order.get("支付时间"))
        if not month:
            unassigned_pending += 1
            key = "支付时间缺失或无法解析"
            unassigned_reasons[key] = unassigned_reasons.get(key, 0) + 1
            continue
        if until and month > until:
            continue
        bucket = bucket_for(month)
        order_status = _option(order.get("发货状态"))
        if order_status == "已取消":
            bucket["已取消行数"] += 1
            continue
        if order_status not in {"已发货", "已签收"}:
            bucket["待发货未扣行数"] += 1
            continue

        inventory = _option(line.get("库存口径"))
        if inventory == "历史不出库":
            qty = _try_int(line.get("件数"))
            raw_returns = line.get("退货入库件数")
            returns = 0 if _text(raw_returns).strip() == "" else _try_int(raw_returns)
            snapshot = _try_decimal(line.get("包装成本快照"))
            if (qty is None or qty <= 0 or returns is None or returns < 0
                    or returns > qty):
                _add_reason(bucket, "旧历史行件数或退货入库件数异常")
                continue
            if snapshot is None or snapshot < 0:
                _add_reason(bucket, "旧历史行缺少包装成本快照")
                continue
            standard = (Decimal(qty - returns) * snapshot).quantize(
                Q2, rounding=ROUND_HALF_UP)
            bucket["旧历史行数"] += 1
            bucket["旧历史标准耗用"] += standard
        elif inventory == "计入库存":
            share = _try_int(line.get("行包材分"))
            if share is None or share < 0:
                _add_reason(bucket, "新行缺少行包材分")
                continue
            standard = (Decimal(share) / Decimal(100)).quantize(
                Q2, rounding=ROUND_HALF_UP)
            bucket["新行行数"] += 1
            bucket["新行标准耗用"] += standard
        else:
            _add_reason(bucket, "库存口径为空或无法识别")

    for month in actual_by_month:
        if until and month > until:
            continue
        bucket_for(month)

    rows = []
    for month in sorted(months):
        bucket = months[month]
        reasons = [
            f"{reason} {count} 行" for reason, count in bucket["reasons"].items()
        ]
        standard_total = bucket["旧历史标准耗用"] + bucket["新行标准耗用"]
        pending = bucket["待核对行数"]
        actual_entry = actual_by_month.get(month)
        actual_amount = actual_entry["金额"] if actual_entry else None
        evidence = actual_entry["凭据"] if actual_entry else None
        status = "已核对"
        if pending > 0:
            status = "待核对"
            reasons.append("标准耗用存在待核对行")
        if actual_entry is None:
            status = "待核对"
            reasons.append("无实际消耗盘点凭据")
        elif actual_amount is None:
            status = "待核对"
            reasons.append("实际消耗金额缺失")
        elif not evidence:
            status = "待核对"
            reasons.append("实际消耗凭据缺失")
        difference = None
        if status == "已核对":
            difference = (actual_amount - standard_total).quantize(
                Q2, rounding=ROUND_HALF_UP)
        rows.append({
            "月份": month,
            "旧历史行数": bucket["旧历史行数"],
            "旧历史标准耗用": _fmt_money(bucket["旧历史标准耗用"], 2),
            "新行行数": bucket["新行行数"],
            "新行标准耗用": _fmt_money(bucket["新行标准耗用"], 2),
            "标准耗用合计": _fmt_money(standard_total, 2),
            "待发货未扣行数": bucket["待发货未扣行数"],
            "已取消行数": bucket["已取消行数"],
            "待核对行数": pending,
            "待核对原因": reasons,
            "实际消耗": _fmt_money(actual_amount, 2),
            "凭据": evidence,
            "差异": _fmt_money(difference, 2),
            "核对状态": status,
        })

    return {
        "命令": "包装",
        "截至": until,
        "只读": True,
        "写入": False,
        "采购作消耗": False,
        "利润处理": "差异仅展示，不自动改利润；不修改月度经营或任何表。",
        "月份": rows,
        "未归月待核对行数": unassigned_pending,
        "未归月待核对原因": [
            f"{reason} {count} 行" for reason, count in unassigned_reasons.items()
        ],
    }


def parse_price_entries(raw):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("补价凭据必须是 JSON 数组")
    out = []
    seen = set()
    for idx, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"补价凭据第{idx}条不是对象")
        lid = _text(item.get("订单行ID")).strip()
        if not lid:
            raise ValueError(f"补价凭据第{idx}条缺少订单行ID")
        if lid in seen:
            raise ValueError(f"订单行ID重复：{lid}")
        seen.add(lid)
        out.append({
            "订单行ID": lid,
            "实际单价": item.get("实际单价"),
            "凭据": _text(item.get("凭据")).strip(),
        })
    return out


def _candidate_scope(orders, lines, monthly_by_month, until):
    by_rid, by_id = _index_orders(orders)
    groups = {}
    order_ids = set()
    total_lines = 0
    total_qty = 0
    for line in lines:
        order = _find_order(line, by_rid, by_id)
        if order is None:
            continue
        if _option(order.get("发货状态")) != "已签收":
            continue
        if _option(line.get("库存口径")) != "历史不出库":
            continue
        if _text(line.get("成本单价快照")).strip() != "":
            continue
        if _text(line.get("批次商品成本")).strip() != "":
            continue
        month = _payment_month(order.get("支付时间"))
        if until and month and month > until:
            continue
        qty = _try_int(line.get("件数")) or 0
        status = monthly_by_month.get(month, "") if month else ""
        status_text = status if status in {"未结账", "已结账"} else "空"
        month_text = month or "无法归月"
        key = (month_text, status_text)
        group = groups.setdefault(key, {
            "支付月份": month_text,
            "结账状态": status_text,
            "orders": set(),
            "lines": 0,
            "qty": 0,
        })
        oid = _text(order.get("订单ID")) or _text(line.get("订单ID文本")) or ""
        if oid:
            group["orders"].add(oid)
            order_ids.add(oid)
        group["lines"] += 1
        group["qty"] += qty
        total_lines += 1
        total_qty += qty
    rows = []
    for key in sorted(groups):
        group = groups[key]
        rows.append({
            "支付月份": group["支付月份"],
            "结账状态": group["结账状态"],
            "订单去重数": len(group["orders"]),
            "缺价行数": group["lines"],
            "缺价件数": group["qty"],
        })
    return {
        "按支付月份": rows,
        "合计": {
            "订单去重数": len(order_ids),
            "缺价行数": total_lines,
            "缺价件数": total_qty,
            "利润不完整": True,
        },
    }


def build_price_preview(orders, lines, monthly_rows, entries, until=None):
    until = _check_until(until)
    by_rid, by_id = _index_orders(orders)
    lines_by_rid = {}
    for line in lines:
        rid = _text(line.get("_record_id"))
        if rid:
            lines_by_rid[rid] = line
    monthly_by_month = _monthly_status_map(monthly_rows)
    scope = _candidate_scope(orders, lines, monthly_by_month, until)

    detail_rows = []
    pending_rows = []
    order_totals = {}
    confirm_orders = set()
    confirm_lines = 0
    confirm_qty = 0
    confirm_amount = Decimal("0.0000")
    confirm_profit = Decimal("0.0000")

    for entry in entries:
        lid = entry["订单行ID"]
        line = lines_by_rid.get(lid)
        if line is None:
            pending_rows.append({
                "订单行ID": lid,
                "原因": "订单行ID不存在",
            })
            continue
        order = _find_order(line, by_rid, by_id)
        if order is None:
            pending_rows.append({
                "订单行ID": lid,
                "订单ID": _text(line.get("订单ID文本")) or None,
                "原因": "关联订单不存在",
            })
            continue
        order_id = _text(order.get("订单ID")) or _text(line.get("订单ID文本"))
        sku = _text(line.get("规格ID"))
        reasons = []
        if _option(line.get("库存口径")) != "历史不出库":
            reasons.append("仅接受库存口径=历史不出库行")
        if _option(order.get("发货状态")) != "已签收":
            reasons.append("仅接受已签收订单")
        if _text(line.get("成本单价快照")).strip() != "":
            reasons.append("已有成本单价快照，非缺价行")
        if _text(line.get("批次商品成本")).strip() != "":
            reasons.append("已有批次商品成本，非缺价行")
        month = _payment_month(order.get("支付时间"))
        if not month:
            reasons.append("支付时间缺失或无法解析")
        elif until and month > until:
            reasons.append(f"超过截至月份 {until}")
        qty = _try_int(line.get("件数"))
        raw_returns = line.get("退货入库件数")
        returns = 0 if _text(raw_returns).strip() == "" else _try_int(raw_returns)
        if (qty is None or qty <= 0 or returns is None or returns < 0
                or returns > qty):
            reasons.append("件数或退货入库件数异常")
        price, price_err = _parse_decimal_value(entry.get("实际单价"), 4)
        if price_err:
            reasons.append(f"实际单价{price_err}")
        elif price <= 0:
            reasons.append("实际单价必须大于0")
        evidence = entry.get("凭据") or ""
        if not evidence:
            reasons.append("凭据为空")
        if reasons:
            pending_rows.append({
                "订单行ID": lid,
                "订单ID": order_id or None,
                "规格ID": sku or None,
                "原因": "；".join(reasons),
            })
            continue
        bill_qty = qty - returns
        if bill_qty <= 0:
            pending_rows.append({
                "订单行ID": lid,
                "订单ID": order_id or None,
                "规格ID": sku or None,
                "原因": "计价数量必须大于0",
            })
            continue
        amount = (Decimal(bill_qty) * price).quantize(Q4, rounding=ROUND_HALF_UP)
        profit = -amount
        closing_raw = monthly_by_month.get(month, "")
        closing = closing_raw if closing_raw in {"未结账", "已结账"} else "空"
        if closing == "未结账":
            prompt = ("原支付月份未结账：经操作人明确确认后可修正原订单；"
                      "本模块只读预演，不写入。")
            state = "可确认预演"
        elif closing == "已结账":
            prompt = ("原支付月份已结账：不改原订单、不改原月，经确认后只能单记差额调整；"
                      "本模块只读预演，不写入。")
            state = "可确认预演"
        else:
            prompt = ("原支付月份结账状态为空或无法识别：不得按未结账处理，先核实结账状态；"
                      "本次标待核对，不进入可确认合计。")
            state = "待核对"
        detail_rows.append({
            "订单行ID": lid,
            "订单ID": order_id,
            "规格ID": sku,
            "件数": qty,
            "退货入库件数": returns,
            "数量": bill_qty,
            "实际单价": _fmt_money(price, 4),
            "金额": _fmt_money(amount, 4),
            "利润影响": _fmt_money(profit, 4),
            "补价前成本": "成本待补",
            "补价后成本": _fmt_money(amount, 4),
            "支付月份": month,
            "结账状态": closing,
            "凭据": evidence,
            "状态": state,
            "提示": prompt,
        })
        group = order_totals.setdefault(order_id, {
            "行数": 0,
            "数量": 0,
            "金额": Decimal("0.0000"),
            "利润影响": Decimal("0.0000"),
            "支付月份": month,
            "结账状态": closing,
            "可确认": True,
        })
        group["行数"] += 1
        group["数量"] += bill_qty
        group["金额"] += amount
        group["利润影响"] += profit
        if state != "可确认预演":
            group["可确认"] = False
            pending_rows.append({
                "订单行ID": lid,
                "订单ID": order_id,
                "规格ID": sku,
                "原因": "结账状态为空或无法识别",
            })
        else:
            confirm_orders.add(order_id)
            confirm_lines += 1
            confirm_qty += bill_qty
            confirm_amount += amount
            confirm_profit += profit

    order_summary = []
    for oid in sorted(order_totals):
        group = order_totals[oid]
        order_summary.append({
            "订单ID": oid,
            "行数": group["行数"],
            "数量": group["数量"],
            "金额": _fmt_money(group["金额"], 4),
            "利润影响": _fmt_money(group["利润影响"], 4),
            "支付月份": group["支付月份"],
            "结账状态": group["结账状态"],
            "可确认": group["可确认"],
        })

    confirm_summary = {
        "订单去重数": len(confirm_orders),
        "行数": confirm_lines,
        "数量": confirm_qty,
        "金额": _fmt_money(confirm_amount, 4),
        "利润影响": _fmt_money(confirm_profit, 4),
    }
    if confirm_lines:
        inquiry = (
            "请向操作人展示以上逐行及按订单汇总，并询问：是否确认凭据、实际单价、"
            "数量、金额和利润影响？本模块仅预演，绝不写入。"
        )
    else:
        inquiry = (
            "当前没有可确认的补价预演行；如存在待核对项，请先补齐凭据、实际单价或结账状态。"
            "本模块仅预演，绝不写入。"
        )
    return {
        "命令": "补价",
        "截至": until,
        "只读": True,
        "写入": False,
        "补价询问仅预演": True,
        "授权说明": "操作人确认仅代表确认本次只读预演展示，不是写入授权，不会触发补账或修改历史订单。",
        "候选范围": scope,
        "明细": detail_rows,
        "按订单汇总": order_summary,
        "待核对": pending_rows,
        "可确认合计": confirm_summary,
        "询问操作人": inquiry,
        "操作人确认": "未询问",
    }


def ask_operator(result):
    confirm = result.get("可确认合计") or {}
    if not confirm.get("行数"):
        return "无需询问（无可确认预演行，未写入）"
    stdin = sys.stdin
    if not (hasattr(stdin, "isatty") and stdin.isatty()):
        return "未询问（非交互终端，未写入）"
    sys.stderr.write(
        "\n补价询问仅预演：请向操作人展示上述明细、金额、利润影响和支付月份结账状态，"
        "并询问是否确认以上凭据与单价。\n"
        "输入“确认”仅表示确认本次只读预演展示，不是真实补账授权；"
        "其他任何输入均取消。本模块绝不写入。\n"
    )
    sys.stderr.flush()
    try:
        answer = input()
    except (EOFError, KeyboardInterrupt):
        return "未确认（未写入）"
    if answer.strip() == "确认":
        return "已确认预演展示（仅预演，未写入、未授权真实补账）"
    return "未确认（未写入）"


def build_parser():
    parser = argparse.ArgumentParser(
        prog="月末核对.py",
        description="月末包材核对与历史缺价补价只读预演",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pack = sub.add_parser("包装", help="按月核对包装标准耗用与实际消耗凭据（只读）")
    p_pack.add_argument("--截至", dest="until", default=None, help="只核对该月份及之前 YYYY-MM")
    p_pack.add_argument("--实际消耗", dest="actual", default=None,
                        help="用户提供的实际消耗与盘点凭据 JSON 文件；- 表示标准输入")

    p_price = sub.add_parser("补价", help="历史不出库已签收缺价行只读补价预演")
    p_price.add_argument("--截至", dest="until", default=None, help="只核对该月份及之前 YYYY-MM")
    p_price.add_argument("--凭据", dest="credentials", default=None,
                         help="逐行补价凭据 JSON 文件；- 表示标准输入")
    return parser


def _assess_readonly(client, until):
    data = {"截至": until} if until else None
    try:
        result = 摸底联动.assess(client, "月末核对", data)
    except 摸底联动.摸底读取错误:
        摸底联动.show_failure(摸底联动.read_failure_text(read_only=True), sys.stderr)
        return None
    摸底联动.show(result, sys.stderr)
    return result


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        client = posting.Client()
        _assess_readonly(client, args.until)
        if args.command == "包装":
            orders = client.list("订单", ORDER_FIELDS)
            lines = client.list("订单行", LINE_FIELDS)
            actual_by_month = parse_actual_entries(_load_input(args.actual))
            result = build_packaging_report(
                orders, lines, actual_by_month, until=args.until)
        else:
            orders = client.list("订单", ORDER_FIELDS)
            lines = client.list("订单行", LINE_FIELDS)
            monthly = client.list("月度经营", MONTHLY_FIELDS)
            entries = parse_price_entries(_load_input(args.credentials))
            result = build_price_preview(
                orders, lines, monthly, entries, until=args.until)
            result["操作人确认"] = ask_operator(result)
        import 账本绑定 as bindmod
        print(bindmod.redact_identifiers(json.dumps(result, ensure_ascii=False, indent=2)))
        return 0
    except ValueError as exc:
        try:
            import 账本绑定 as bindmod
            message = bindmod.redact_identifiers(str(exc))
        except Exception:
            message = "操作失败"
        print(f"错误：{message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
