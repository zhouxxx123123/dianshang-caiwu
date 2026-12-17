#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运营业务模块：成员、往来单位、商品资料、日推广、月目标、分账、平台结算与经营对账。

只读 client.list 并组装统一步骤，绝不自行写入；入口与执行器负责摘要、确认和写入。
所有动作只接收业务参数，不接受用户传入的字段计划；拒绝未知参数、公式字段和敏感字段注入。
仅使用标准库，离线可测；真实读写经入口的 post_io 网关。
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext

import post_io

ACTIONS = frozenset({
    "建成员", "建单位", "补商品", "新商品", "日推广", "月目标",
    "分账", "结算", "核结算", "经营对账",
})

MEMBER_ROLES = ("合伙人", "员工", "外包", "只读")
MEMBER_STATUS = ("在职", "离开")
UNIT_TYPES = ("供应商", "快递公司", "平台", "博主", "场地方", "客户", "其他")
PRODUCT_SERIES = ("圣诞", "宠物", "新年", "其他")
SPEC_GRADES = ("小", "中", "大", "超大", "组合", "定制", "其他")
PRODUCT_STATUS = ("在售", "停售", "售罄", "清仓")

FORMULA_FIELDS = frozenset({
    "商品名", "结算单名", "规则", "编号", "当前成本", "当前库存", "库存金额",
    "未过账件数", "采购价差异", "分仓差异", "待过账", "采购价被改",
    "分仓为负数", "库存为负", "扣费合计", "理论到账", "差异",
    "已入账金额", "未入账", "应分金额", "已分金额", "未分金额",
    "成本状态", "计入利润", "待发货超时", "缺单号", "缺发货仓库",
})

SENSITIVE_KEY_TOKENS = (
    "飞书", "账号", "权限", "密码", "验证码", "token", "Token",
    "身份证", "银行卡", "地址", "买家", "手机", "邮箱", "小红书号",
    "电话", "微信", "开票信息", "联系人",
)
SENSITIVE_FIELD_NAMES = frozenset({
    "飞书账号", "权限", "密码", "验证码", "身份证", "银行卡", "地址",
    "买家ID", "手机号", "邮箱", "小红书号", "token", "电话或微信",
    "开票信息", "联系人",
})

_SENSITIVE_VALUE_RE = re.compile(
    r"(?<!\d)1[3-9]\d{9}(?!\d)"
    r"|(?<!\d)\d{17}[\dXx](?!\d)"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_FORMULA_PREFIXES = ("=", "+", "-", "@")
_TOLERANCE = Decimal("0.000001")


class _Missing(ValueError):
    """缺少可对话补充的业务参数。"""


def _reject_unknown(data, allowed, action, *, extra_hint=""):
    for key in data:
        if not isinstance(key, str) or not key:
            raise ValueError("参数名必须是非空中文文字。")
        if key in allowed:
            continue
        if action == "日推广" and key in {
            "充值", "预付", "直接支出", "资金账户", "分类", "方向",
            "金额", "关联流水", "账户", "转入账户", "发票",
        }:
            raise ValueError(
                "预付充值和直接支出由账目.py承接；日推广只记录已核对的"
                "日经营推广消耗，不接受支出流水参数。"
            )
        if (key in FORMULA_FIELDS or key in SENSITIVE_FIELD_NAMES
                or any(tok in key for tok in SENSITIVE_KEY_TOKENS)):
            raise ValueError(
                f"禁止传入敏感或公式字段「{key}」；{action}只接收业务参数。"
            )
        hint = f"；{extra_hint}" if extra_hint else ""
        raise ValueError(
            f"未知参数「{key}」，{action}不接受该参数{hint}。"
        )


def _require_key(data, key, label=None, hint=""):
    if key not in data or data[key] is None:
        label = label or key
        tail = f"，请补充{hint}" if hint else "，请补充后再试"
        raise _Missing(f"缺少「{label}」{tail}。")
    return data[key]


def _text(value, label, *, max_len=120, check_sensitive=True):
    if not isinstance(value, str):
        raise ValueError(f"「{label}」需要是文字，请直接告诉我内容。")
    s = value.strip()
    if not s:
        raise _Missing(f"缺少「{label}」，请补充后再试。")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        raise ValueError(f"「{label}」包含非法控制字符，已拒绝。")
    if s.lstrip()[:1] in _FORMULA_PREFIXES:
        raise ValueError(f"「{label}」不能以公式符号开头，已拒绝公式注入。")
    if len(s) > max_len:
        raise ValueError(f"「{label}」过长（最多 {max_len} 字），请精简。")
    if check_sensitive and _SENSITIVE_VALUE_RE.search(s):
        raise ValueError(
            f"「{label}」疑似包含电话、证件或邮箱等敏感信息，已拒绝；"
            "请移除后再试（不回显原内容）。"
        )
    return s


def _opt_text(data, key, *, max_len=120, check_sensitive=True, label=None):
    if key not in data or data[key] is None:
        return None
    return _text(data[key], label or key, max_len=max_len,
                 check_sensitive=check_sensitive)


def _number_value(value, label, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"「{label}」需要是数字，不要用文字或公式。")
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"「{label}」需要是有效数字。") from exc
    if not d.is_finite():
        raise ValueError(f"「{label}」需要是有限数字。")
    if d < 0 or (positive and d <= 0):
        if positive:
            raise ValueError(
                f"「{label}」必须大于 0；不知道数值请留空，之后用补商品补充。"
            )
        raise ValueError(f"「{label}」不能为负数。")
    try:
        q = d.quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise ValueError(f"「{label}」需要是有效数字。") from exc
    if d != q:
        raise ValueError(f"「{label}」最多保留两位小数。")
    return _out_num(d)


def _money(value, label, *, positive=False):
    return _number_value(value, label, positive=positive)


def _percent(value, label, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"「{label}」需要是数字比例，例如 0.3 表示 30%。")
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"「{label}」需要是有效比例。") from exc
    if not d.is_finite():
        raise ValueError(f"「{label}」需要是有限比例。")
    if d < 0 or d > 1 or (positive and d <= 0):
        raise ValueError(
            f"「{label}」必须在 0 到 1 之间并用小数表示，例如 0.3 表示 30%。"
        )
    return _out_num(d)


def _integer(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"「{label}」需要是整数。")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"「{label}」需要是整数。")
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"「{label}」需要是整数。") from exc
    if d < 0:
        raise ValueError(f"「{label}」不能为负数。")
    return int(d)


def _date_text(value, label="日期"):
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise ValueError(f"「{label}」日期格式应为 YYYY-MM-DD。")
    s = value.strip()
    try:
        date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"「{label}」不是有效日期（YYYY-MM-DD）。") from exc
    return s


def _month_text(value):
    if not isinstance(value, str) or not _MONTH_RE.match(value.strip()):
        raise ValueError("「月份」格式应为 YYYY-MM。")
    return value.strip()


def _out_num(d):
    if d == d.to_integral_value():
        return int(d)
    return float(d)


def _d(value):
    if value is None or value == "":
        return Decimal(0)
    if isinstance(value, bool):
        return Decimal(int(value))
    try:
        if isinstance(value, (int, float)):
            d = Decimal(str(value))
        else:
            d = Decimal(str(post_io.number(value) if value else 0))
    except (InvalidOperation, ValueError):
        return Decimal(0)
    return d if d.is_finite() else Decimal(0)


def _orig_number(row, field):
    return post_io.number(row.get(field))


def _orig_text(row, field):
    return post_io.single(row.get(field))


def _orig_links(row, field):
    return post_io.link_ids(row.get(field))


def _same_number(new, old):
    if new is None or old is None:
        return new is None and old is None
    return Decimal(str(new)) == Decimal(str(old))


def _display_money(d):
    if d == 0:
        return 0
    if d.as_tuple().exponent >= -2:
        q = d
    else:
        with localcontext() as ctx:
            ctx.prec = max(28, len(d.as_tuple().digits) + 2)
            q = d.quantize(Decimal("0.01"))
    if q == 0:
        return 0
    return _out_num(q)


def _rows(client, table, fields):
    return client.list(table, list(fields))


def _resolve_member(client, query):
    query = _text(query, "成员", max_len=80)
    rows = _rows(client, "成员", ["姓名", "状态"])
    matches = []
    for row in rows:
        rid = row.get("_record_id")
        if rid == query or _orig_text(row, "姓名") == query:
            matches.append(row)
    if not matches:
        raise ValueError(
            f"未找到成员「{query}」，请先用建成员登记，或确认姓名/记录号。"
        )
    if len(matches) > 1:
        raise ValueError("成员姓名重名，请提供成员记录号。")
    row = matches[0]
    if _orig_text(row, "状态") == "离开":
        raise ValueError(f"成员「{query}」已离开，不参与该项业务。")
    rid = row.get("_record_id")
    if not isinstance(rid, str) or not rid:
        raise ValueError("成员记录缺少记录号，无法关联。")
    return rid, _orig_text(row, "姓名")


def _resolve_unit(client, query):
    query = _text(query, "往来单位", max_len=100)
    rows = _rows(client, "往来单位", ["名称"])
    matches = []
    for row in rows:
        rid = row.get("_record_id")
        if rid == query or _orig_text(row, "名称") == query:
            matches.append(row)
    if not matches:
        raise ValueError(
            f"未找到往来单位「{query}」，请先用建单位登记或确认名称。"
        )
    if len(matches) > 1:
        raise ValueError("往来单位名称重复，请提供记录号或先核对。")
    rid = matches[0].get("_record_id")
    if not isinstance(rid, str) or not rid:
        raise ValueError("往来单位记录缺少记录号，无法关联。")
    return rid, _orig_text(matches[0], "名称")


def _find_month_row(client, month, fields):
    rows = _rows(client, "月度经营", fields)
    matches = [r for r in rows if _orig_text(r, "月份") == month]
    if len(matches) > 1:
        raise ValueError(f"月度经营存在重复月份 {month}，请先核对表内记录。")
    return matches[0] if matches else None


# --------------------------------------------------------------------------
# 成员 / 往来单位
# --------------------------------------------------------------------------

def _plan_member(client, data):
    allowed = {"姓名", "角色", "入职日期", "状态", "备注"}
    _reject_unknown(data, allowed, "建成员")
    name = _text(_require_key(data, "姓名", hint="成员姓名"), "姓名", max_len=60)
    if "角色" not in data or data["角色"] is None:
        raise _Missing(
            "缺少「角色」，请说明是合伙人、员工、外包还是只读"
            "（本动作不设置权限，也没有其他关系角色）。"
        )
    role = _text(data["角色"], "角色", max_len=20)
    if role not in MEMBER_ROLES:
        raise ValueError(
            "「角色」只能是合伙人、员工、外包或只读（不涉及权限设置）。"
        )
    status = _text(data.get("状态", "在职"),
                   "状态", max_len=10) if data.get("状态") is not None else "在职"
    if status not in MEMBER_STATUS:
        raise ValueError("「状态」只能是在职或离开。")
    hire = _opt_text(data, "入职日期", max_len=10)
    hire_date = _date_text(hire, "入职日期") if hire is not None else None
    remark = _opt_text(data, "备注", max_len=300)

    existing = _rows(client, "成员", ["姓名"])
    if any(_orig_text(r, "姓名") == name for r in existing):
        raise ValueError(f"成员「{name}」已存在，不重复创建。")

    fields = {"姓名": name, "角色": role, "状态": status}
    if hire_date:
        fields["入职日期"] = hire_date
    if remark:
        fields["备注"] = remark
    step = {"动作": "新增", "表": "成员", "代号": "m1", "字段": fields}
    desc = {
        "动作": "建成员",
        "名称": name,
        "角色": role,
        "状态": status,
        "影响": "只新增成员业务资料（姓名、角色、状态）；不修改权限、不写飞书账号，也不自动新增其他成员。",
    }
    if hire_date:
        desc["入职日期"] = hire_date
    return {"说明": desc, "操作": [step], "需过账": False}


def _plan_unit(client, data):
    allowed = {"名称", "类型", "联系人", "备注"}
    _reject_unknown(data, allowed, "建单位")
    name = _text(_require_key(data, "名称", hint="单位名称"), "名称",
                 max_len=100)
    if "类型" not in data or data["类型"] is None:
        raise _Missing(
            "缺少「类型」，请说明是供应商、快递公司、平台、博主、场地方、客户还是其他。"
        )
    typ = _text(data["类型"], "类型", max_len=20)
    if typ not in UNIT_TYPES:
        raise ValueError(
            "「类型」只能是供应商、快递公司、平台、博主、场地方、客户或其他。"
        )
    fields = {"名称": name, "类型": typ}
    has_contact = False
    if "联系人" in data and data["联系人"] is not None:
        fields["联系人"] = _text(data["联系人"], "联系人", max_len=60)
        has_contact = True
    remark = _opt_text(data, "备注", max_len=300)
    if remark:
        fields["备注"] = remark

    existing = _rows(client, "往来单位", ["名称"])
    if any(_orig_text(r, "名称") == name for r in existing):
        raise ValueError(f"往来单位「{name}」已存在，不重复创建。")

    step = {"动作": "新增", "表": "往来单位", "代号": "u1", "字段": fields}
    desc = {
        "动作": "建单位",
        "名称": name,
        "类型": typ,
        "影响": "只新增往来单位业务资料，不改其他记录；"
                "联系人仅写入，不回显。" if has_contact else
                "只新增往来单位业务资料，不改其他记录。",
    }
    return {"说明": desc, "操作": [step], "需过账": False}


# --------------------------------------------------------------------------
# 商品资料
# --------------------------------------------------------------------------

def _plan_product_update(client, data):
    allowed = {
        "商品名", "规格ID", "标准大货成本", "标价", "尺寸", "单独包装成本",
        "安全库存", "交期天数", "主供应商",
    }
    _reject_unknown(data, allowed, "补商品")
    if "商品名" not in data and "规格ID" not in data:
        raise _Missing("请提供「商品名」或「规格ID」，用于定位要补充资料的商品。")
    name_q = None
    spec_q = None
    if "商品名" in data and data["商品名"] is not None:
        name_q = _text(data["商品名"], "商品名", max_len=120)
    if "规格ID" in data and data["规格ID"] is not None:
        spec_q = _text(data["规格ID"], "规格ID", max_len=80, check_sensitive=False)
    if name_q is None and spec_q is None:
        raise _Missing("请提供「商品名」或「规格ID」，用于定位要补充资料的商品。")

    mutable = [
        "标准大货成本", "标价", "尺寸", "单独包装成本", "安全库存",
        "交期天数", "主供应商",
    ]
    if not any(k in data and data[k] is not None for k in mutable):
        raise _Missing(
            "请至少补充一项商品资料：标准大货成本、标价、尺寸、"
            "单独包装成本、安全库存、交期天数或主供应商。"
        )

    fields_needed = [
        "商品名", "规格ID", "尺寸", "标价", "标准大货成本",
        "单独包装成本", "安全库存", "交期天数", "主供应商",
    ]
    rows = _rows(client, "商品", fields_needed)
    matches = []
    for row in rows:
        if spec_q is not None and _orig_text(row, "规格ID") != spec_q:
            continue
        if name_q is not None and _orig_text(row, "商品名") != name_q:
            continue
        matches.append(row)
    if not matches:
        raise ValueError(
            "未找到商品，请确认商品名/规格ID；如果是新品请用新商品建立。"
        )
    if len(matches) > 1:
        raise ValueError("找到多条匹配商品，请同时提供商品名和规格ID精确指定。")
    row = matches[0]
    rid = row.get("_record_id")
    if not isinstance(rid, str) or not rid:
        raise ValueError("商品记录缺少记录号，无法修改。")
    display_name = _orig_text(row, "商品名") or spec_q or name_q or "商品"

    new_fields = {}
    originals = {}
    if "标准大货成本" in data and data["标准大货成本"] is not None:
        val = _money(data["标准大货成本"], "标准大货成本", positive=True)
        old = _orig_number(row, "标准大货成本")
        if not _same_number(val, old):
            new_fields["标准大货成本"] = val
            originals["标准大货成本"] = old
    if "标价" in data and data["标价"] is not None:
        val = _money(data["标价"], "标价")
        old = _orig_number(row, "标价")
        if not _same_number(val, old):
            new_fields["标价"] = val
            originals["标价"] = old
    if "尺寸" in data and data["尺寸"] is not None:
        val = _text(data["尺寸"], "尺寸", max_len=80)
        old = _orig_text(row, "尺寸")
        if val != old:
            new_fields["尺寸"] = val
            originals["尺寸"] = old
    if "单独包装成本" in data and data["单独包装成本"] is not None:
        val = _money(data["单独包装成本"], "单独包装成本")
        old = _orig_number(row, "单独包装成本")
        if not _same_number(val, old):
            new_fields["单独包装成本"] = val
            originals["单独包装成本"] = old
    if "安全库存" in data and data["安全库存"] is not None:
        val = _integer(data["安全库存"], "安全库存")
        old = _orig_number(row, "安全库存")
        if not _same_number(val, old):
            new_fields["安全库存"] = val
            originals["安全库存"] = old
    if "交期天数" in data and data["交期天数"] is not None:
        val = _integer(data["交期天数"], "交期天数")
        old = _orig_number(row, "交期天数")
        if not _same_number(val, old):
            new_fields["交期天数"] = val
            originals["交期天数"] = old
    if "主供应商" in data and data["主供应商"] is not None:
        unit_id, _unit_name = _resolve_unit(client, data["主供应商"])
        old_links = _orig_links(row, "主供应商")
        new_links = [unit_id]
        if old_links != new_links:
            new_fields["主供应商"] = new_links
            originals["主供应商"] = old_links

    if not new_fields:
        raise ValueError("资料没有变化，无需修改。")
    step = {
        "动作": "修改", "表": "商品", "记录": rid,
        "字段": new_fields, "原值": originals,
    }
    desc = {
        "动作": "补商品",
        "商品": display_name,
        "修改字段": list(new_fields),
        "改前": originals,
        "改后": new_fields,
        "影响": "只修改商品主档资料；不改历史订单、历史价格快照和历史成本，"
                "价格/成本变更只影响之后业务。",
    }
    return {"说明": desc, "操作": [step], "需过账": False}


def _plan_product_create(client, data):
    allowed = {
        "款名", "规格ID", "商品ID", "系列", "尺寸", "规格档次", "标价",
        "标准大货成本", "单独包装成本", "主供应商", "交期天数", "起订量",
        "安全库存", "上市日期", "状态", "备注",
    }
    _reject_unknown(data, allowed, "新商品")
    style = _text(_require_key(data, "款名", hint="商品款名"), "款名",
                  max_len=100)
    spec = _text(_require_key(data, "规格ID", hint="规格ID"), "规格ID",
                 max_len=80, check_sensitive=False)
    size = _text(_require_key(data, "尺寸", hint="商品尺寸"), "尺寸", max_len=80)

    def opt_choice(key, choices, default):
        if key not in data or data[key] is None:
            return default
        val = _text(data[key], key, max_len=20)
        if val not in choices:
            raise ValueError(
                f"「{key}」只能是以下选项之一：{'、'.join(choices)}。"
            )
        return val

    series = opt_choice("系列", PRODUCT_SERIES, "其他")
    grade = opt_choice("规格档次", SPEC_GRADES, "其他")
    status = opt_choice("状态", PRODUCT_STATUS, "在售")

    existing = _rows(client, "商品", ["规格ID"])
    if any(_orig_text(r, "规格ID") == spec for r in existing):
        raise ValueError(
            f"规格ID「{spec}」已存在，不重复建商品；请改用补商品补充资料。"
        )

    fields = {
        "款名": style, "规格ID": spec, "尺寸": size,
        "系列": series, "规格档次": grade, "状态": status,
    }
    if "商品ID" in data and data["商品ID"] is not None:
        fields["商品ID"] = _text(data["商品ID"], "商品ID", max_len=80,
                                check_sensitive=False)
    if "标价" in data and data["标价"] is not None:
        fields["标价"] = _money(data["标价"], "标价")
    if "标准大货成本" in data and data["标准大货成本"] is not None:
        fields["标准大货成本"] = _money(
            data["标准大货成本"], "标准大货成本", positive=True)
    if "单独包装成本" in data and data["单独包装成本"] is not None:
        fields["单独包装成本"] = _money(
            data["单独包装成本"], "单独包装成本")
    if "主供应商" in data and data["主供应商"] is not None:
        unit_id, _ = _resolve_unit(client, data["主供应商"])
        fields["主供应商"] = [unit_id]
    if "交期天数" in data and data["交期天数"] is not None:
        fields["交期天数"] = _integer(data["交期天数"], "交期天数")
    if "起订量" in data and data["起订量"] is not None:
        fields["起订量"] = _integer(data["起订量"], "起订量")
    if "安全库存" in data and data["安全库存"] is not None:
        fields["安全库存"] = _integer(data["安全库存"], "安全库存")
    if "上市日期" in data and data["上市日期"] is not None:
        fields["上市日期"] = _date_text(data["上市日期"], "上市日期")
    remark = _opt_text(data, "备注", max_len=300)
    if remark:
        fields["备注"] = remark

    pending = [k for k in ("标价", "标准大货成本") if k not in fields]
    step = {"动作": "新增", "表": "商品", "代号": "p1", "字段": fields}
    defaults = []
    if "系列" not in data or data["系列"] is None:
        defaults.append("系列=其他")
    if "规格档次" not in data or data["规格档次"] is None:
        defaults.append("规格档次=其他")
    if "状态" not in data or data["状态"] is None:
        defaults.append("状态=在售")
    desc = {
        "动作": "新商品",
        "商品": f"{style} {size} #{spec[-4:]}",
        "规格ID": spec,
        "影响": "只新增商品主档，商品名由表格公式生成；不改历史订单，"
                "缺价不按 0 计算，之后可用补商品补充。",
    }
    if defaults:
        desc["默认项"] = defaults
    if pending:
        desc["待补资料"] = pending
    if "单独包装成本" not in fields:
        desc["包装提示"] = "单独包装成本未填，将按包装成本标准默认值计算。"
    return {"说明": desc, "操作": [step], "需过账": False}


# --------------------------------------------------------------------------
# 日推广
# --------------------------------------------------------------------------

def _plan_daily(client, data):
    allowed = {"日期", "推广花费", "已核对", "负责人", "备注"}
    _reject_unknown(data, allowed, "日推广")
    day = _date_text(_require_key(data, "日期", hint="推广日期"), "日期")
    spend = _money(_require_key(data, "推广花费", hint="当日推广消耗金额"),
                   "推广花费")
    if data.get("已核对") is not True:
        raise ValueError(
            "日推广只记录已核对的推广消耗：请先核对推广后台当日消耗，"
            "并提供 已核对=true；预付充值和直接支出请由账目.py记一笔。"
        )
    owner_id = None
    if "负责人" in data and data["负责人"] is not None:
        owner_id, _ = _resolve_member(client, data["负责人"])
    remark = _opt_text(data, "备注", max_len=300)

    month = day[:7]
    month_row = _find_month_row(
        client, month, ["月份", "结账状态"])
    if month_row is not None and _orig_text(month_row, "结账状态") == "已结账":
        raise ValueError(
            f"{month} 已结账，不能新增或修改日推广；"
            "如属结账后调整请按结账后调整流程处理。"
        )

    rows = _rows(client, "日经营", ["日期", "推广花费", "负责人", "备注"])
    matches = [r for r in rows if _orig_text(r, "日期") == day]
    if len(matches) > 1:
        raise ValueError(f"日经营存在重复日期 {day}，请先核对表内记录。")
    if matches:
        row = matches[0]
        rid = row.get("_record_id")
        if not isinstance(rid, str) or not rid:
            raise ValueError("日经营记录缺少记录号，无法修改。")
        old_spend = _orig_number(row, "推广花费")
        changes = {}
        originals = {}
        if not _same_number(spend, old_spend):
            changes["推广花费"] = spend
            originals["推广花费"] = old_spend
        if owner_id is not None:
            old_owner = _orig_links(row, "负责人")
            if old_owner != [owner_id]:
                changes["负责人"] = [owner_id]
                originals["负责人"] = old_owner
        if remark is not None:
            old_remark = _orig_text(row, "备注")
            if remark != old_remark:
                changes["备注"] = remark
                originals["备注"] = old_remark
        if not changes:
            raise ValueError("日推广没有变化，无需修改。")
        step = {
            "动作": "修改", "表": "日经营", "记录": rid,
            "字段": changes, "原值": originals,
        }
        desc = {
            "动作": "更新日推广",
            "日期": day,
            "原推广花费": old_spend,
            "推广花费": spend,
            "修改字段": list(changes),
            "影响": "只更新日经营已核对的推广消耗，不写收支流水、不重复记费用；"
                    "预付充值和直接支出由账目.py承接。",
        }
        return {"说明": desc, "操作": [step], "需过账": False}

    fields = {"日期": day, "推广花费": spend}
    if owner_id is not None:
        fields["负责人"] = [owner_id]
    if remark is not None:
        fields["备注"] = remark
    step = {"动作": "新增", "表": "日经营", "代号": "d1", "字段": fields}
    desc = {
        "动作": "日推广",
        "日期": day,
        "推广花费": spend,
        "影响": "只记录已核对的日经营推广消耗，不写收支流水；"
                "预付充值和直接支出由账目.py承接。",
    }
    if month_row is None:
        desc["资料提示"] = f"月度经营尚无 {month} 行，可之后用月目标建立；本动作不自动新建。"
    return {"说明": desc, "操作": [step], "需过账": False}


# --------------------------------------------------------------------------
# 月目标
# --------------------------------------------------------------------------

def _plan_target(client, data):
    allowed = {"月份", "销售目标", "毛利率目标", "推广预算"}
    _reject_unknown(data, allowed, "月目标")
    month = _month_text(_require_key(data, "月份", hint="月份 YYYY-MM"))
    targets = {}
    originals = {}
    if "销售目标" in data and data["销售目标"] is not None:
        targets["销售目标"] = _money(data["销售目标"], "销售目标")
    if "毛利率目标" in data and data["毛利率目标"] is not None:
        targets["毛利率目标"] = _percent(data["毛利率目标"], "毛利率目标")
    if "推广预算" in data and data["推广预算"] is not None:
        targets["推广预算"] = _money(data["推广预算"], "推广预算")
    if not targets:
        raise _Missing(
            "请至少补充一个月度目标：销售目标、毛利率目标或推广预算。"
        )

    row = _find_month_row(
        client, month,
        ["月份", "销售目标", "毛利率目标", "推广预算", "结账状态"],
    )
    if row is None:
        fields = {"月份": month, **targets}
        step = {"动作": "新增", "表": "月度经营", "代号": "mt1",
                "字段": fields}
        desc = {
            "动作": "月目标",
            "月份": month,
            "设置": targets,
            "影响": "新建月度经营行并只写目标字段；不设置、不修改结账状态。",
        }
        return {"说明": desc, "操作": [step], "需过账": False}

    status = _orig_text(row, "结账状态")
    if status == "已结账":
        raise ValueError(
            f"{month} 已结账，不能修改月度目标；结账状态不改。"
        )
    changes = {}
    for key, val in targets.items():
        old = _orig_number(row, key)
        if not _same_number(val, old):
            changes[key] = val
            originals[key] = old
    if not changes:
        raise ValueError("月度目标没有变化，无需修改。")
    rid = row.get("_record_id")
    if not isinstance(rid, str) or not rid:
        raise ValueError("月度经营记录缺少记录号，无法修改。")
    step = {
        "动作": "修改", "表": "月度经营", "记录": rid,
        "字段": changes, "原值": originals,
    }
    desc = {
        "动作": "月目标",
        "月份": month,
        "修改字段": list(changes),
        "改前": originals,
        "改后": changes,
        "结账状态": status or "空",
        "影响": "只修改目标字段，结账状态保持不变；不修改结账状态、结账后调整或历史月份。",
    }
    return {"说明": desc, "操作": [step], "需过账": False}


# --------------------------------------------------------------------------
# 分账规则
# --------------------------------------------------------------------------

def _plan_split(client, data):
    allowed = {"分账"}
    _reject_unknown(data, allowed, "分账")
    raw_items = data.get("分账")
    if not isinstance(raw_items, list) or not raw_items:
        raise _Missing(
            "「分账」需要是至少一条成员比例明细，例如 "
            "[{\"成员\":\"甲\",\"比例\":0.5}, ...]。"
        )
    entries = []
    total_ratio = Decimal(0)
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError("「分账」里每条明细必须是对象。")
        _reject_unknown(item, {"成员", "比例", "分账基数", "备注"}, "分账")
        member_q = _require_key(item, "成员", hint="分账成员")
        member_text = _text(member_q, "成员", max_len=80)
        ratio = _percent(_require_key(item, "比例", hint="分账比例"),
                         "比例", positive=True)
        base = None
        if "分账基数" in item and item["分账基数"] is not None:
            base = _money(item["分账基数"], "分账基数")
        remark = _opt_text(item, "备注", max_len=300)
        total_ratio += Decimal(str(ratio))
        entries.append({
            "member_q": member_text, "ratio": ratio, "base": base,
            "remark": remark,
        })
    if abs(total_ratio - Decimal(1)) > _TOLERANCE:
        raise ValueError(
            f"分账比例合计为 {_out_num(total_ratio)}，必须等于 1（100%）；"
            "请调整后再提交。"
        )

    resolved = []
    seen = set()
    for entry in entries:
        rid, name = _resolve_member(client, entry["member_q"])
        if rid in seen:
            raise ValueError(f"分账名单中成员「{name}」重复，请合并为一条。")
        seen.add(rid)
        resolved.append({**entry, "rid": rid, "name": name})

    rules = _rows(client, "分账规则",
                  ["分账成员", "比例", "分账基数", "备注"])
    existing = {}
    for row in rules:
        ids = _orig_links(row, "分账成员")
        if not ids:
            raise ValueError("已有分账规则存在未关联成员的记录，请先核对表内数据。")
        if ids[0] in existing:
            raise ValueError("已有分账规则同一成员存在多条记录，请先核对。")
        existing[ids[0]] = row
    extra = [rid for rid in existing if rid not in seen]
    if extra:
        raise ValueError(
            f"已有分账规则包含本次未列出的成员（共 {len(extra)} 位），"
            "不自动删除；请提交完整分账名单。"
        )

    ops = []
    added = 0
    modified = 0
    new_seq = 0
    base_total = Decimal(0)
    for entry in resolved:
        rid = entry["rid"]
        if rid in existing:
            row = existing[rid]
            rec = row.get("_record_id")
            if not isinstance(rec, str) or not rec:
                raise ValueError("分账规则记录缺少记录号，无法修改。")
            changes = {}
            originals = {}
            old_ratio = _orig_number(row, "比例")
            if not _same_number(entry["ratio"], old_ratio):
                changes["比例"] = entry["ratio"]
                originals["比例"] = old_ratio
            old_base = _orig_number(row, "分账基数")
            if entry["base"] is not None and not _same_number(entry["base"], old_base):
                changes["分账基数"] = entry["base"]
                originals["分账基数"] = old_base
            old_remark = _orig_text(row, "备注")
            if entry["remark"] is not None and entry["remark"] != old_remark:
                changes["备注"] = entry["remark"]
                originals["备注"] = old_remark
            if changes:
                ops.append({
                    "动作": "修改", "表": "分账规则", "记录": rec,
                    "字段": changes, "原值": originals,
                })
                modified += 1
            effective_base = changes.get("分账基数", old_base)
        else:
            new_seq += 1
            fields = {"分账成员": [rid], "比例": entry["ratio"]}
            if entry["base"] is not None:
                fields["分账基数"] = entry["base"]
            if entry["remark"] is not None:
                fields["备注"] = entry["remark"]
            ops.append({
                "动作": "新增", "表": "分账规则",
                "代号": f"r{new_seq}", "字段": fields,
            })
            added += 1
            effective_base = entry["base"]
        if effective_base is not None:
            base_total += _d(effective_base)

    if not ops:
        raise ValueError("分账规则没有变化，无需修改。")
    desc = {
        "动作": "分账",
        "成员数": len(resolved),
        "比例合计": _out_num(total_ratio),
        "新增规则数": added,
        "修改规则数": modified,
        "分账基数合计": _display_money(base_total),
        "影响": "更新分账规则，比例按小数保存（0.6 表示 60%）；"
                "不生成收支流水，实际分账付款请走账目.py。",
    }
    return {"说明": desc, "操作": ops, "需过账": False}


# --------------------------------------------------------------------------
# 平台结算 / 核结算
# --------------------------------------------------------------------------

def _plan_settlement(client, data):
    allowed = {
        "周期", "结算日", "平台应结订单金额", "平台佣金", "技术服务费",
        "其他扣款", "实际到账", "备注",
    }
    _reject_unknown(data, allowed, "结算")
    required = [
        "周期", "结算日", "平台应结订单金额", "平台佣金",
        "技术服务费", "其他扣款", "实际到账",
    ]
    missing = [k for k in required if k not in data or data[k] is None]
    if missing:
        raise _Missing(
            "缺少结算资料：" + "、".join(missing)
            + "；请补充后再预演，不按 0 猜测。"
        )
    period = _text(data["周期"], "周期", max_len=100)
    settle_day = _date_text(data["结算日"], "结算日")
    due = _money(data["平台应结订单金额"], "平台应结订单金额")
    fee = _money(data["平台佣金"], "平台佣金")
    service = _money(data["技术服务费"], "技术服务费")
    other = _money(data["其他扣款"], "其他扣款")
    actual = _money(data["实际到账"], "实际到账")
    remark = _opt_text(data, "备注", max_len=300)

    existing = _rows(client, "平台结算单", ["周期"])
    if any(_orig_text(r, "周期") == period for r in existing):
        raise ValueError(
            f"周期「{period}」已有平台结算单，避免重复登记；"
            "请用核结算核对已登记结算单。"
        )

    fields = {
        "周期": period,
        "结算日": settle_day,
        "平台应结订单金额": due,
        "平台佣金": fee,
        "技术服务费": service,
        "其他扣款": other,
        "实际到账": actual,
    }
    if remark:
        fields["备注"] = remark
    step = {"动作": "新增", "表": "平台结算单", "代号": "s1",
            "字段": fields}
    total_fee = _d(fee) + _d(service) + _d(other)
    theory = _d(due) - total_fee
    diff = _d(actual) - theory
    desc = {
        "动作": "结算",
        "周期": period,
        "结算日": settle_day,
        "平台应结订单金额": due,
        "扣费合计": _display_money(total_fee),
        "理论到账": _display_money(theory),
        "实际到账": actual,
        "到账差异": _display_money(diff),
        "影响": "只登记平台结算单，不生成收支流水、不重复确认收入；"
                "到账后用账目.py记平台回款并关联本结算单，再用核结算核对。",
    }
    return {"说明": desc, "操作": [step], "需过账": False}


def _settlement_quantities(row):
    due = _d(row.get("平台应结订单金额"))
    fee = _d(row.get("平台佣金"))
    service = _d(row.get("技术服务费"))
    other = _d(row.get("其他扣款"))
    actual = _d(row.get("实际到账"))
    total_fee = fee + service + other
    theory = due - total_fee
    return {
        "due": due, "fee": fee, "service": service, "other": other,
        "total_fee": total_fee, "theory": theory, "actual": actual,
        "diff": actual - theory,
    }


def _flow_link_ids(row, field="关联结算单"):
    return set(_orig_links(row, field))


def _settlement_links(settlement_id, flows):
    linked = [f for f in flows if settlement_id in _flow_link_ids(f)]
    income = [f for f in linked if _orig_text(f, "方向") == "收入"]
    expense = [f for f in linked if _orig_text(f, "方向") == "支出"]
    return linked, income, expense


def _plan_reconcile_settlement(client, data):
    allowed = {"结算单", "周期"}
    _reject_unknown(data, allowed, "核结算")
    has_id = "结算单" in data and data["结算单"] is not None
    has_period = "周期" in data and data["周期"] is not None
    if has_id and has_period:
        raise ValueError("请只提供「结算单」或「周期」之一，不要同时提供。")
    if not has_id and not has_period:
        raise _Missing("请提供「结算单」记录号/名称或「周期」，用于核对结算单。")
    query = _text(
        data["结算单"] if has_id else data["周期"],
        "结算单" if has_id else "周期", max_len=100,
    )
    rows = _rows(client, "平台结算单", [
        "结算单名", "周期", "结算日", "平台应结订单金额", "平台佣金",
        "技术服务费", "其他扣款", "实际到账",
    ])
    matches = []
    for row in rows:
        if has_id:
            if (row.get("_record_id") == query
                    or _orig_text(row, "结算单名") == query
                    or _orig_text(row, "周期") == query):
                matches.append(row)
        else:
            if _orig_text(row, "周期") == query:
                matches.append(row)
    if not matches:
        raise ValueError(f"未找到结算单「{query}」，请先用结算登记或确认周期/记录号。")
    if len(matches) > 1:
        raise ValueError("找到多张结算单，请提供结算单记录号精确指定。")
    row = matches[0]
    sid = row.get("_record_id")
    if not isinstance(sid, str) or not sid:
        raise ValueError("结算单记录缺少记录号，无法核对关联流水。")
    q = _settlement_quantities(row)
    flows = _rows(client, "收支流水", [
        "方向", "金额", "分类", "关联结算单", "日期",
    ])
    _linked, income, expense = _settlement_links(sid, flows)
    income_sum = sum((_d(f.get("金额")) for f in income), Decimal(0))
    expense_sum = sum((_d(f.get("金额")) for f in expense), Decimal(0))
    unbooked = q["actual"] - income_sum
    wrong_category = any(_orig_text(f, "分类") != "平台回款" for f in income)
    if not income:
        status = "未入账"
    elif len(income) > 1:
        status = "重复入账"
    elif abs(unbooked) > Decimal("0.005"):
        status = "到账差异"
    elif wrong_category:
        status = "分类需核对"
    elif expense:
        status = "已到账，扣费需核对（勿重复扣费）"
    else:
        status = "已核对"

    desc = {
        "动作": "核结算",
        "结算周期": _orig_text(row, "周期"),
        "平台应结订单金额": _display_money(q["due"]),
        "平台扣费合计": _display_money(q["total_fee"]),
        "理论到账": _display_money(q["theory"]),
        "实际到账": _display_money(q["actual"]),
        "已入账金额": _display_money(income_sum),
        "到账差异": _display_money(unbooked),
        "结算单差异": _display_money(q["diff"]),
        "关联收入笔数": len(income),
        "关联支出笔数": len(expense),
        "关联支出金额": _display_money(expense_sum),
        "核对结果": status,
        "影响": "只读核对，不新增收支流水、不重复确认收入；"
                "缺到账或有差异时请用账目.py核对或补记平台回款并关联结算单，"
                "结算单内扣费已抵减理论到账，勿重复记平台扣点。",
    }
    return {"说明": desc, "操作": [], "需过账": False}


# --------------------------------------------------------------------------
# 经营对账（只读）
# --------------------------------------------------------------------------

def _valid_date_text(value):
    s = post_io.single(value).strip()
    if len(s) < 10 or not _DATE_RE.match(s[:10]):
        return ""
    if len(s) > 10 and s[10] not in ("T", " "):
        return ""
    head = s[:10]
    try:
        date.fromisoformat(head)
    except ValueError:
        return ""
    return head


def _date_month(value):
    day = _valid_date_text(value)
    return day[:7] if day else ""


def _in_month(value, month):
    if not month:
        return True
    return _date_month(value) == month


def _sample_names(names, limit=10):
    out = []
    for n in names:
        if n and n not in out:
            out.append(n)
        if len(out) >= limit:
            break
    return out


def _item(title, bad, *, 数量=0, 提示="", **extra):
    out = {
        "项目": title,
        "状态": "需核对" if bad else "正常",
        "数量": int(数量),
        "提示": 提示 if bad else "未发现异常",
    }
    out.update(extra)
    return out


def _plan_business_reconcile(client, data):
    allowed = {"月"}
    _reject_unknown(data, allowed, "经营对账")
    month = None
    if "月" in data and data["月"] is not None:
        month = _month_text(data["月"])
    today = datetime.now(timezone(timedelta(hours=8))).date()
    today_s = today.isoformat()

    # 商品与仓内库存
    products = _rows(client, "商品", [
        "商品名", "规格ID", "当前库存", "库存为负", "分仓差异", "待过账",
        "未过账件数", "采购价被改", "采购价差异", "标准大货成本", "标价",
    ])
    product_names = {}
    for row in products:
        rid = row.get("_record_id")
        if isinstance(rid, str):
            product_names[rid] = _orig_text(row, "商品名")

    neg_products = [
        row for row in products
        if _orig_number(row, "库存为负") == 1
        or (_orig_number(row, "当前库存") or 0) < 0
    ]
    split_diff = [
        row for row in products
        if _orig_number(row, "分仓差异") is not None
        and abs(_d(_orig_number(row, "分仓差异"))) > Decimal("0.0001")
    ]
    not_posted = [
        row for row in products
        if _orig_number(row, "待过账") == 1
        or (_orig_number(row, "未过账件数") not in (None, 0))
    ]
    not_posted_pcs = sum(
        (_d(_orig_number(row, "未过账件数")) for row in not_posted),
        Decimal(0),
    )
    price_changed = [
        row for row in products
        if _orig_number(row, "采购价被改") == 1
        or (_orig_number(row, "采购价差异") not in (None, 0))
    ]
    price_diff_total = sum(
        (abs(_d(_orig_number(row, "采购价差异"))) for row in price_changed),
        Decimal(0),
    )
    missing_product_data = [
        row for row in products
        if _orig_number(row, "标准大货成本") is None
        or _orig_number(row, "标价") is None
    ]
    balance_rows = _rows(client, "库存余额", ["货品", "为负"])
    negative_balance = []
    for row in balance_rows:
        if _orig_number(row, "为负") == 1:
            ids = _orig_links(row, "货品")
            negative_balance.append(product_names.get(ids[0], "") if ids else "")

    # 订单与物流
    orders = _rows(client, "订单", [
        "支付时间", "发货状态", "待发货超时", "缺单号", "缺发货仓库",
    ])
    orders = [r for r in orders if _in_month(r.get("支付时间"), month)]
    timeout_orders = [r for r in orders if _orig_number(r, "待发货超时") == 1]
    missing_tracking = [r for r in orders if _orig_number(r, "缺单号") == 1]
    missing_warehouse = [r for r in orders if _orig_number(r, "缺发货仓库") == 1]

    # 订单行：未匹配商品、成本暂估/待补
    lines = _rows(client, "订单行", [
        "订单ID文本", "规格ID", "商品", "件数", "支付时间", "成本状态",
    ])
    lines = [r for r in lines if _in_month(r.get("支付时间"), month)]
    unmatched = [r for r in lines if not _orig_links(r, "商品")]
    unmatched_pcs = sum(
        (_d(_orig_number(r, "件数")) for r in unmatched), Decimal(0))
    unmatched_specs = _sample_names([
        _orig_text(r, "规格ID") for r in unmatched if _orig_text(r, "规格ID")
    ])
    estimated = [r for r in lines if _orig_text(r, "成本状态") == "暂估"]
    missing_cost = [r for r in lines if _orig_text(r, "成本状态") == "成本待补"]
    other_cost = [
        r for r in lines
        if _orig_text(r, "成本状态") not in {"", "已过账", "暂估", "成本待补", "已取消"}
    ]

    def line_stats(rows):
        return {
            "数量": len(rows),
            "订单数": len({_orig_text(r, "订单ID文本") for r in rows
                        if _orig_text(r, "订单ID文本")}),
            "件数": int(sum(
                (_d(_orig_number(r, "件数")) for r in rows), Decimal(0))),
        }

    # 采购应付、到货缺口
    purchases = _rows(client, "采购单", ["应付金额", "付款状态", "到货状态"])
    unpaid = [
        r for r in purchases
        if _orig_text(r, "付款状态") in {"未付", "部分付款"}
        or (not _orig_text(r, "付款状态")
            and _d(_orig_number(r, "应付金额")) > 0)
    ]
    unpaid_amount = sum(
        (max(Decimal(0), _d(_orig_number(r, "应付金额"))) for r in unpaid),
        Decimal(0),
    )
    not_arrived = [
        r for r in purchases
        if _orig_text(r, "到货状态") in {"未到货", "部分到货"}
    ]
    purchase_lines = _rows(client, "采购明细", ["到货数量", "到货仓库"])
    arrived_no_wh = [
        r for r in purchase_lines
        if (_orig_number(r, "到货数量") or 0) > 0
        and not _orig_links(r, "到货仓库")
    ]

    # 报销与置换
    advances = _rows(client, "报销垫付", ["状态", "金额"])
    unpaid_adv = [r for r in advances if _orig_text(r, "状态") == "未还"]
    unpaid_adv_amount = sum(
        (_d(_orig_number(r, "金额")) for r in unpaid_adv), Decimal(0))
    replacements = _rows(client, "置换合作", ["状态", "返图截止日"])
    pending_repl = [
        r for r in replacements
        if _orig_text(r, "状态") in {"已寄出", "未返图"}
    ]
    overdue_repl = [
        r for r in pending_repl
        if _orig_text(r, "返图截止日")
        and _orig_text(r, "返图截止日") < today_s
    ]

    # 流水与未过账流水
    flows_all = _rows(client, "收支流水", [
        "日期", "方向", "金额", "分类", "所属系列", "计入利润", "发票",
        "关联结算单",
    ])
    # 缺日期历史支出单独列示，不混入月份或分类/系列/发票检查。
    missing_date_history = [
        f for f in flows_all
        if _orig_text(f, "方向") == "支出"
        and not _valid_date_text(f.get("日期"))
    ]
    missing_date_amount = sum(
        (_d(f.get("金额")) for f in missing_date_history), Decimal(0))
    dated_flows = [f for f in flows_all if _valid_date_text(f.get("日期"))]
    flows = [f for f in dated_flows if _in_month(f.get("日期"), month)]
    # 转账不要求分类（如推广/快递预付充值），且不计费用。
    missing_category = [
        f for f in flows
        if _orig_text(f, "方向") != "转账" and not _orig_text(f, "分类")
    ]
    # 系列只归集计入利润的支出；收入与转账不查系列。
    missing_series = [
        f for f in flows
        if _orig_text(f, "方向") == "支出"
        and _orig_text(f, "计入利润") == "是"
        and not _orig_text(f, "所属系列")
    ]
    # 发票跟随费用；转账（含预付充值）不计费用。
    invoice_pending = [
        f for f in flows
        if _orig_text(f, "方向") != "转账"
        and _orig_text(f, "发票") in {"待开", "已开"}
    ]
    flow_rows = _rows(client, "库存成本流水", ["写入状态"])
    bad_write = [
        r for r in flow_rows
        if _orig_text(r, "写入状态") not in {"已过账", "已回滚"}
    ]

    # 结算差异与未入账
    settlements = _rows(client, "平台结算单", [
        "结算单名", "周期", "结算日", "平台应结订单金额", "平台佣金",
        "技术服务费", "其他扣款", "实际到账",
    ])
    settlements = [s for s in settlements if _in_month(s.get("结算日"), month)]
    settle_diff = []
    settle_unbooked = []
    settle_dup = []
    settle_extra_expense = []
    settle_diff_amount = Decimal(0)
    settle_unbooked_amount = Decimal(0)
    for s in settlements:
        q = _settlement_quantities(s)
        sid = s.get("_record_id")
        _linked, income, expense = _settlement_links(sid, flows_all)
        income_sum = sum((_d(f.get("金额")) for f in income), Decimal(0))
        diff = q["diff"]
        unbooked = q["actual"] - income_sum
        if abs(diff) > Decimal("0.005"):
            settle_diff.append(s)
            settle_diff_amount += abs(diff)
        if abs(unbooked) > Decimal("0.005"):
            settle_unbooked.append(s)
            settle_unbooked_amount += abs(unbooked)
        if len(income) > 1:
            settle_dup.append(s)
        if expense:
            settle_extra_expense.append(s)

    # 月度经营：包装差异与结账状态
    months = _rows(client, "月度经营", [
        "月份", "实际包装采购", "包装标准耗用", "包装差异", "结账状态",
    ])
    if month:
        months_scope = [m for m in months if _orig_text(m, "月份") == month]
    else:
        months_scope = months
    pack_diff = [
        m for m in months_scope
        if _orig_number(m, "包装差异") is not None
        and abs(_d(_orig_number(m, "包装差异"))) > Decimal("0.005")
    ]
    pack_amount = sum(
        (abs(_d(_orig_number(m, "包装差异"))) for m in pack_diff), Decimal(0))
    close_missing = [
        m for m in months_scope
        if not _orig_text(m, "结账状态")
        and _orig_text(m, "月份")
        and _orig_text(m, "月份") <= today_s[:7]
    ]
    missing_month_row = bool(month and not months_scope)

    def names_for(rows):
        return _sample_names([_orig_text(r, "商品名") for r in rows])

    checks = [
        _item(
            "库存为负", bool(neg_products), 数量=len(neg_products),
            涉及商品=names_for(neg_products),
            提示="有商品当前库存为负，请核对出库/退货/盘点记录，不按 0 补数。",
        ),
        _item(
            "分仓不一致", bool(split_diff), 数量=len(split_diff),
            涉及商品=names_for(split_diff),
            提示="商品总库存与分仓库存（含在途调拨）不一致，请核对仓库字段。",
        ),
        _item(
            "分仓库存为负", bool(negative_balance), 数量=len(negative_balance),
            涉及商品=_sample_names(negative_balance),
            提示="有仓库库存余额为负，请核对分仓出库/调入记录。",
        ),
        _item(
            "待过账", bool(not_posted), 数量=len(not_posted),
            未过账件数=int(not_posted_pcs),
            涉及商品=names_for(not_posted),
            提示="商品库存变动与成本流水未过账件数不为 0，请用成本流程预演后过账。",
        ),
        _item(
            "采购价被改", bool(price_changed), 数量=len(price_changed),
            金额=_display_money(price_diff_total),
            涉及商品=names_for(price_changed),
            提示="采购到货金额与采购入库流水金额有差异，请核对是否改价或漏过账。",
        ),
        _item(
            "商品资料缺口", bool(missing_product_data),
            数量=len(missing_product_data),
            涉及商品=names_for(missing_product_data),
            提示="有商品缺标准大货成本或标价；可用补商品按对话补充，"
                  "不得写入历史价格或自动回填。",
        ),
        _item(
            "待发货超时", bool(timeout_orders), 数量=len(timeout_orders),
            提示="有订单待发货超过预警天数，请核对发货状态（历史订单已排除）。",
        ),
        _item(
            "已发货缺单号", bool(missing_tracking), 数量=len(missing_tracking),
            提示="有非历史订单已发货/已签收但缺快递单号，请补填或核对状态。",
        ),
        _item(
            "缺发货仓库", bool(missing_warehouse), 数量=len(missing_warehouse),
            提示="有订单未指定发货仓库，发货前需补齐仓库。",
        ),
        _item(
            "未匹配商品", bool(unmatched), 数量=len(unmatched),
            件数=int(unmatched_pcs), 涉及规格=unmatched_specs,
            提示="订单行的规格ID未关联商品库，请先补商品或核对规格ID，"
                  "不要静默入账。",
        ),
        _item(
            "成本暂估", bool(estimated), **line_stats(estimated),
            提示="有订单行使用暂估成本，请在有凭据后按流程核对调整，不猜数。",
        ),
        _item(
            "成本待补", bool(missing_cost), **line_stats(missing_cost),
            提示="有计入库存订单行缺成本，不按 0 计利润；请补进价并按确认流程处理。",
        ),
        _item(
            "成本核算待处理", bool(other_cost), **line_stats(other_cost),
            提示="有订单行成本核算状态异常，请核对过账结果。",
        ),
        _item(
            "采购应付未清", bool(unpaid), 数量=len(unpaid),
            金额=_display_money(unpaid_amount),
            提示="有采购单未付清，应付金额合计见金额，请核对付款与流水关联。",
        ),
        _item(
            "采购未到齐", bool(not_arrived), 数量=len(not_arrived),
            提示="有采购单未到货或部分到货，请跟进到货与在途数量。",
        ),
        _item(
            "到货缺仓库", bool(arrived_no_wh), 数量=len(arrived_no_wh),
            提示="有采购明细已到货但缺到货仓库，请补齐后再过账。",
        ),
        _item(
            "报销未还", bool(unpaid_adv), 数量=len(unpaid_adv),
            金额=_display_money(unpaid_adv_amount),
            提示="有个人垫付未还，请核对还款情况（不展示垫付人信息）。",
        ),
        _item(
            "置换待返图", bool(pending_repl), 数量=len(pending_repl),
            逾期=len(overdue_repl),
            提示="有置换合作已寄出/未返图，逾期数量见逾期；"
                  "仅提示数量，不展示博主地址等个人信息。",
        ),
        _item(
            "未过账流水", bool(bad_write), 数量=len(bad_write),
            提示="库存成本流水存在未过账/写入中/待修复状态，请核对过账流程。",
        ),
        _item(
            "结算差异", bool(settle_diff), 数量=len(settle_diff),
            金额=_display_money(settle_diff_amount),
            提示="平台结算单实际到账与理论到账不一致，请核对佣金、技术服务费和其他扣款。",
        ),
        _item(
            "结算未入账", bool(settle_unbooked), 数量=len(settle_unbooked),
            金额=_display_money(settle_unbooked_amount),
            提示="平台结算单实际到账与关联收支流水收入不一致，"
                  "请用核结算核对，不重复记收入。",
        ),
        _item(
            "结算重复入账", bool(settle_dup), 数量=len(settle_dup),
            提示="同一结算单关联了多笔收入流水，请核对并避免重复确认收入。",
        ),
        _item(
            "结算重复扣费风险", bool(settle_extra_expense),
            数量=len(settle_extra_expense),
            提示="结算单已列扣费又关联了支出流水，请核对是否重复记平台扣点。",
        ),
        _item(
            "收支缺分类", bool(missing_category), 数量=len(missing_category),
            金额=_display_money(sum(
                (_d(f.get("金额")) for f in missing_category), Decimal(0))),
            提示="有收入/支出流水缺分类，请补分类；转账不要求分类，"
                  "预付充值等账户转账不计费用、不算异常。",
        ),
        _item(
            "收支缺系列", bool(missing_series), 数量=len(missing_series),
            金额=_display_money(sum(
                (_d(f.get("金额")) for f in missing_series), Decimal(0))),
            提示="有计入利润的支出缺所属系列（仅查方向=支出且计入利润=是；"
                  "收入与转账不查系列，预付充值不计费用），请补系列。",
        ),
        _item(
            "发票待处理", bool(invoice_pending), 数量=len(invoice_pending),
            金额=_display_money(sum(
                (_d(f.get("金额")) for f in invoice_pending), Decimal(0))),
            提示="有非转账流水发票状态为待开/已开（未收到），请跟进发票；"
                  "预付充值等转账不计费用，不纳入本项。",
        ),
        _item(
            "缺日期历史支出", bool(missing_date_history),
            数量=len(missing_date_history),
            金额=_display_money(missing_date_amount),
            提示="有历史支出缺业务日期或日期非法，已单独列示，"
                  "不计入所选月份与费用检查；只提示，不自动补日期、不改历史记录。",
        ),
        _item(
            "包装差异", bool(pack_diff), 数量=len(pack_diff),
            金额=_display_money(pack_amount),
            涉及月份=_sample_names([_orig_text(m, "月份") for m in pack_diff]),
            提示="实际包装采购与标准耗用有差异，无盘点依据时只提示不调整。",
        ),
        _item(
            "月度结账状态缺失", bool(close_missing),
            数量=len(close_missing),
            涉及月份=_sample_names([_orig_text(m, "月份") for m in close_missing]),
            提示="有月度经营未填结账状态；未结账前不要改写历史数据。",
        ),
    ]
    if month:
        checks.append(_item(
            "月度经营资料", missing_month_row,
            数量=1 if missing_month_row else 0,
            提示=f"缺少 {month} 的月度经营行，请先用月目标建立或核对月份。",
        ))

    abnormal = [c["项目"] for c in checks if c["状态"] == "需核对"]
    desc = {
        "动作": "经营对账",
        "范围": month or "全部",
        "生成日期": today_s,
        "异常项目数": len(abnormal),
        "异常项目": abnormal,
        "检查": checks,
        "范围说明": "「月」只筛有日期订单、订单行、收支流水、平台结算单和月度经营；"
                    "缺日期历史支出另列不受月份过滤；库存、应付、置换待返图、"
                    "未过账流水按当前状态检查。",
        "影响": "只读检查，不写任何表、不改历史价、不自动回填；"
                "转账（含推广/快递预付充值）不计费用，不查缺分类/缺系列/发票；"
                "只提示商品名称/规格/数量/金额，不返回买家、博主、成员等个人信息。",
    }
    return {"说明": desc, "操作": [], "需过账": False}


_HANDLERS = {
    "建成员": _plan_member,
    "建单位": _plan_unit,
    "补商品": _plan_product_update,
    "新商品": _plan_product_create,
    "日推广": _plan_daily,
    "月目标": _plan_target,
    "分账": _plan_split,
    "结算": _plan_settlement,
    "核结算": _plan_reconcile_settlement,
    "经营对账": _plan_business_reconcile,
}


def plan(client, action, data):
    """只读数据并组装统一步骤；不调用任何写方法。"""
    if not isinstance(action, str) or action not in ACTIONS:
        raise ValueError(f"未知动作「{action}」；运营模块支持：{'、'.join(sorted(ACTIONS))}。")
    if not hasattr(client, "list"):
        raise ValueError("客户端缺少 list 只读接口。")
    if not isinstance(data, dict):
        raise ValueError("数据必须是中文键 JSON 对象。")
    return _HANDLERS[action](client, data)


__all__ = ["ACTIONS", "plan"]
