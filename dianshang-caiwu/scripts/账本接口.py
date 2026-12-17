#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""经营账账本接口：读取本机绑定、23 表映射、字段白名单与真实飞书格式适配。

只使用 Python 标准库与 lark-cli（--as user）。继承 post_io.Client。
账本标识与 23 表映射统一来自本机绑定；未绑定时业务调用直接拒绝。
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import re
import shutil
import subprocess
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import post_io  # noqa: E402
import 账本绑定 as _binding  # noqa: E402


def bound_base_token():
    return _binding.load_binding()["base_token"]


def bound_table_ids():
    return dict(_binding.load_binding()["tables"])


def binding_lock_key():
    return _binding.ledger_key()


def redact_text(text):
    return _binding.redact(text)


def redact_identifiers(text):
    return _binding.redact_identifiers(text)


# 读取/写入都禁止的隐私与附件字段（附件 token 无交互上传入口，不纳入记账）。
SENSITIVE_FIELDS = frozenset({
    ("订单", "买家ID"),
    ("成员", "飞书账号"),
    ("仓库", "联系人"),
    ("仓库", "地址备注"),
    ("往来单位", "电话或微信"),
    ("往来单位", "开票信息"),
    ("置换合作", "地址"),
    ("置换合作", "小红书号"),
    ("商品", "图片"),
    ("采购单", "凭证"),
    ("库存调整", "凭证"),
    ("平台结算单", "凭证"),
    ("收支流水", "凭证"),
    ("报销垫付", "还款凭证"),
})

# 真实飞书日期时间字段（读取统一 ISO+08:00，写入按真实飞书格式编码）。
DATETIME_FIELDS = {
    "成员": ("入职日期", "离开日期"),
    "资金账户": ("期初日期",),
    "包装成本标准": ("更新日期",),
    "商品": ("上市日期", "下架日期"),
    "采购单": ("下单日期", "预计到货日", "约定付款日"),
    "采购明细": ("到货日期",),
    "订单": ("支付时间", "发货日期"),
    "订单行": ("支付时间",),
    "库存调整": ("日期",),
    "调拨单": ("日期", "到达日期"),
    "库存成本流水": ("过账时间",),
    "置换合作": ("寄出日期", "返图截止日"),
    "平台结算单": ("结算日",),
    "收支流水": ("日期",),
    "报销垫付": ("垫付日期", "还款日期"),
}

KIND_TEXT = "文本"
KIND_NUMBER = "数值"
KIND_INT = "整数"
KIND_DATETIME = "日期时间"
KIND_DAY = "日期"
KIND_MONTH = "月份"
KIND_SELECT = "单选"
KIND_LINK = "关联"
FIELD_KINDS = frozenset({
    KIND_TEXT, KIND_NUMBER, KIND_INT, KIND_DATETIME,
    KIND_DAY, KIND_MONTH, KIND_SELECT, KIND_LINK,
})

SELECT_OPTIONS = {
    "成员": {
        "角色": ("合伙人", "员工", "外包", "只读"),
        "状态": ("在职", "离开"),
    },
    "往来单位": {
        "类型": ("供应商", "快递公司", "平台", "博主", "场地方", "客户", "其他"),
    },
    "商品": {
        "系列": ("圣诞", "宠物", "新年", "其他"),
        "规格档次": ("小", "中", "大", "超大", "组合", "定制", "其他"),
        "状态": ("在售", "停售", "售罄", "清仓"),
    },
    "订单": {
        "渠道类型": ("小红书", "摆摊", "私域", "其他"),
        "发货状态": ("待发货", "已发货", "已签收", "已取消"),
        "售后状态": ("无", "部分退款", "已退款"),
        "快递公司": ("中通", "顺丰", "其他"),
    },
    "订单行": {
        "库存口径": ("计入库存", "历史不出库"),
        "退款原因": ("未收到", "质量问题", "拍错", "不喜欢", "其他"),
    },
    "库存调整": {
        "类型": ("期初库存", "盘盈", "盘亏", "损耗"),
    },
    "调拨单": {
        "状态": ("在途", "已到", "取消"),
    },
    "置换合作": {
        "合作形式": ("置换", "付费"),
        "状态": ("待寄出", "已寄出", "已返图", "未返图", "结束"),
    },
    "收支流水": {
        "方向": ("收入", "支出", "转账"),
        "分类": (
            "平台回款", "保证金退回", "投资款", "其他收入",
            "商品采购", "包装辅料", "快递其他", "推广直付", "平台扣点",
            "摊位场地", "设备道具", "打样", "软件工具", "开办费",
            "劳务工资", "税费", "保证金缴纳", "利润分配", "其他支出",
        ),
        "所属系列": ("圣诞", "宠物", "新年", "日常", "摆摊活动", "店铺运营"),
        "发票": ("无需发票", "待开", "已开", "已收到"),
        "税率": ("1%", "3%", "6%", "13%", "免税", "不征税"),
        "发票类型": ("普票", "专票", "无"),
    },
    "报销垫付": {
        "状态": ("未还", "已还"),
    },
    "日经营": {
        "订单已导入": ("是", "否"),
        "单号已回填": ("是", "否"),
        "已盘点": ("是", "否"),
        "平台结算已核": ("是", "否"),
    },
}

# 可写业务字段类型表（公式/自动编号/查找/汇总/附件/敏感字段一律不在此表）。
FIELD_SPECS = {
    "收支流水": {
        "摘要": KIND_TEXT,
        "日期": KIND_DATETIME,
        "方向": KIND_SELECT,
        "金额": KIND_NUMBER,
        "分类": KIND_SELECT,
        "所属系列": KIND_SELECT,
        "资金账户": KIND_LINK,
        "转入账户": KIND_LINK,
        "经手人": KIND_LINK,
        "分账对象": KIND_LINK,
        "往来单位": KIND_LINK,
        "关联采购单": KIND_LINK,
        "关联结算单": KIND_LINK,
        "发票": KIND_SELECT,
        "税率": KIND_SELECT,
        "发票类型": KIND_SELECT,
        "备注": KIND_TEXT,
    },
    "报销垫付": {
        "事由": KIND_TEXT,
        "垫付日期": KIND_DATETIME,
        "垫付人": KIND_LINK,
        "关联流水": KIND_LINK,
        "状态": KIND_SELECT,
        "还款日期": KIND_DATETIME,
        "还款金额": KIND_NUMBER,
    },
    "采购单": {
        "名称": KIND_TEXT,
        "下单日期": KIND_DATETIME,
        "供应商": KIND_LINK,
        "预计到货日": KIND_DATETIME,
        "约定付款日": KIND_DATETIME,
        "运费": KIND_NUMBER,
        "负责人": KIND_LINK,
        "备注": KIND_TEXT,
    },
    "采购明细": {
        "所属采购单": KIND_LINK,
        "货品": KIND_LINK,
        "数量": KIND_INT,
        "单价": KIND_NUMBER,
        "到货数量": KIND_INT,
        "到货日期": KIND_DATETIME,
        "到货仓库": KIND_LINK,
        "备注": KIND_TEXT,
    },
    "订单": {
        "订单ID": KIND_TEXT,
        "支付时间": KIND_DATETIME,
        "渠道类型": KIND_SELECT,
        "归属账号": KIND_TEXT,
        "发货状态": KIND_SELECT,
        "售后状态": KIND_SELECT,
        "快递公司": KIND_SELECT,
        "快递单号": KIND_TEXT,
        "发货日期": KIND_DATETIME,
        "运费": KIND_NUMBER,
        "平台佣金": KIND_NUMBER,
        "支付手续费": KIND_NUMBER,
        "导入批次": KIND_TEXT,
        "发货仓库": KIND_LINK,
        "整单包材分": KIND_INT,
        "退货运费分": KIND_INT,
        "备注": KIND_TEXT,
    },
    "订单行": {
        "订单": KIND_LINK,
        "订单ID文本": KIND_TEXT,
        "规格ID": KIND_TEXT,
        "商品": KIND_LINK,
        "规格名称": KIND_TEXT,
        "件数": KIND_INT,
        "支付金额": KIND_NUMBER,
        "支付时间": KIND_DATETIME,
        "笔记ID": KIND_TEXT,
        "笔记名称": KIND_TEXT,
        "一级载体": KIND_TEXT,
        "渠道页": KIND_TEXT,
        "导入批次": KIND_TEXT,
        "库存口径": KIND_SELECT,
        "成本单价快照": KIND_NUMBER,
        "包装成本快照": KIND_NUMBER,
        "退款件数": KIND_INT,
        "退款金额": KIND_NUMBER,
        "退货入库件数": KIND_INT,
        "退款原因": KIND_SELECT,
        "发货仓库覆盖": KIND_LINK,
        "退货仓库": KIND_LINK,
        "行包材分": KIND_INT,
        "批次商品成本": KIND_NUMBER,
        "退回商品成本": KIND_NUMBER,
        "核算状态": KIND_TEXT,
        "批次明细": KIND_TEXT,
        "损坏件数": KIND_INT,
        "备注": KIND_TEXT,
    },
    "成员": {
        "姓名": KIND_TEXT,
        "角色": KIND_SELECT,
        "状态": KIND_SELECT,
        "入职日期": KIND_DATETIME,
        "离开日期": KIND_DATETIME,
        "备注": KIND_TEXT,
    },
    "往来单位": {
        "名称": KIND_TEXT,
        "类型": KIND_SELECT,
        "联系人": KIND_TEXT,
        "备注": KIND_TEXT,
    },
    "商品": {
        "款名": KIND_TEXT,
        "规格ID": KIND_TEXT,
        "商品ID": KIND_TEXT,
        "系列": KIND_SELECT,
        "尺寸": KIND_TEXT,
        "规格档次": KIND_SELECT,
        "标价": KIND_NUMBER,
        "标准大货成本": KIND_NUMBER,
        "单独包装成本": KIND_NUMBER,
        "主供应商": KIND_LINK,
        "交期天数": KIND_INT,
        "起订量": KIND_INT,
        "安全库存": KIND_INT,
        "上市日期": KIND_DATETIME,
        "下架日期": KIND_DATETIME,
        "状态": KIND_SELECT,
        "备注": KIND_TEXT,
    },
    "日经营": {
        "日期": KIND_DAY,
        "推广花费": KIND_NUMBER,
        "订单已导入": KIND_SELECT,
        "单号已回填": KIND_SELECT,
        "已盘点": KIND_SELECT,
        "平台结算已核": KIND_SELECT,
        "差异说明": KIND_TEXT,
        "负责人": KIND_LINK,
        "备注": KIND_TEXT,
    },
    "月度经营": {
        "月份": KIND_MONTH,
        "销售目标": KIND_NUMBER,
        "毛利率目标": KIND_NUMBER,
        "推广预算": KIND_NUMBER,
    },
    "平台结算单": {
        "周期": KIND_TEXT,
        "结算日": KIND_DATETIME,
        "平台应结订单金额": KIND_NUMBER,
        "平台佣金": KIND_NUMBER,
        "技术服务费": KIND_NUMBER,
        "其他扣款": KIND_NUMBER,
        "实际到账": KIND_NUMBER,
        "备注": KIND_TEXT,
    },
    "分账规则": {
        "分账成员": KIND_LINK,
        "比例": KIND_NUMBER,
        "分账基数": KIND_NUMBER,
        "备注": KIND_TEXT,
    },
    "库存调整": {
        "摘要": KIND_TEXT,
        "日期": KIND_DATETIME,
        "类型": KIND_SELECT,
        "货品": KIND_LINK,
        "仓库": KIND_LINK,
        "账面数": KIND_INT,
        "实盘数": KIND_INT,
        "数量": KIND_INT,
        "单位成本": KIND_NUMBER,
        "经手人": KIND_LINK,
        "备注": KIND_TEXT,
    },
    "调拨单": {
        "日期": KIND_DATETIME,
        "货品": KIND_LINK,
        "数量": KIND_INT,
        "调出仓库": KIND_LINK,
        "调入仓库": KIND_LINK,
        "状态": KIND_SELECT,
        "到达日期": KIND_DATETIME,
        "经手人": KIND_LINK,
        "备注": KIND_TEXT,
    },
    "置换合作": {
        "博主昵称": KIND_TEXT,
        "合作形式": KIND_SELECT,
        "寄出商品": KIND_LINK,
        "数量": KIND_INT,
        "寄出日期": KIND_DATETIME,
        "快递单号": KIND_TEXT,
        "返图截止日": KIND_DATETIME,
        "状态": KIND_SELECT,
        "额外费用": KIND_NUMBER,
        "负责人": KIND_LINK,
        "发货仓库": KIND_LINK,
        "成本单价快照": KIND_NUMBER,
        "备注": KIND_TEXT,
    },
    "库存余额": {
        "货品": KIND_LINK,
        "所属仓库": KIND_LINK,
        "备注": KIND_TEXT,
    },
}

MODULE_NAMES = ("账目", "进销", "运营", "仓配")
MODULE_TABLES = {
    "账目": ("收支流水", "报销垫付"),
    "进销": ("采购单", "采购明细", "订单", "订单行", "库存调整", "库存余额"),
    "运营": ("成员", "往来单位", "商品", "日经营", "月度经营", "平台结算单", "分账规则"),
    "仓配": ("库存余额", "库存调整", "调拨单", "置换合作"),
}
# 共享表按模块限制可写字段；未列出的表允许本表全部业务规格字段。
MODULE_FIELD_LIMITS = {
    ("进销", "库存调整"): frozenset({
        "摘要", "日期", "类型", "货品", "仓库", "数量", "单位成本", "备注",
    }),
    ("进销", "库存余额"): frozenset({"货品", "所属仓库"}),
    ("仓配", "库存余额"): frozenset({"货品", "所属仓库", "备注"}),
}


def validate_config(
    *,
    table_names,
    legacy_table_names,
    sensitive_fields,
    field_specs,
    select_options,
    datetime_fields,
    module_tables,
    module_field_limits,
    field_kinds,
):
    """启动期配置校验：坏配置抛 RuntimeError，阻断模块启动与读写。"""
    if legacy_table_names is None:
        raise RuntimeError("post_io 支持表清单缺失")
    if not isinstance(legacy_table_names, (tuple, list, set, frozenset)):
        raise RuntimeError("post_io 支持表清单非法")
    extra = set(legacy_table_names) - set(table_names)
    if extra:
        raise RuntimeError("post_io 含本模块未知表：" + "、".join(sorted(extra)))
    for table, specs in field_specs.items():
        if table not in table_names:
            raise RuntimeError(f"字段规格含未知表：{table}")
        for field, kind in specs.items():
            if (table, field) in sensitive_fields:
                raise RuntimeError(f"敏感字段不得可写：{table}.{field}")
            if kind not in field_kinds:
                raise RuntimeError(f"字段规格含未知类型：{table}.{field}：{kind}")
            if kind == KIND_SELECT and field not in select_options.get(table, {}):
                raise RuntimeError(f"单选字段缺少选项：{table}.{field}")
            if kind == KIND_DATETIME and field not in datetime_fields.get(table, ()):
                raise RuntimeError(f"时间字段未登记：{table}.{field}")
    for module, tables in module_tables.items():
        if len(tables) != len(set(tables)):
            raise RuntimeError(f"模块 {module} 表重复")
        for table in tables:
            if table not in field_specs:
                raise RuntimeError(f"模块 {module} 含未登记表：{table}")
            for field in module_field_limits.get((module, table), ()):
                if field not in field_specs[table]:
                    raise RuntimeError(
                        f"模块字段限制含未知字段：{module}.{table}.{field}")
    owned = {t for tables in module_tables.values() for t in tables}
    if owned != set(field_specs):
        raise RuntimeError("模块表归属与可写字段规格不一致")


validate_config(
    table_names=_binding.TABLE_NAMES,
    legacy_table_names=getattr(post_io, "SUPPORTED_TABLES", None),
    sensitive_fields=SENSITIVE_FIELDS,
    field_specs=FIELD_SPECS,
    select_options=SELECT_OPTIONS,
    datetime_fields=DATETIME_FIELDS,
    module_tables=MODULE_TABLES,
    module_field_limits=MODULE_FIELD_LIMITS,
    field_kinds=FIELD_KINDS,
)

WRITABLE_BY_MODULE = {
    module: {
        table: frozenset(MODULE_FIELD_LIMITS.get((module, table), FIELD_SPECS[table]))
        for table in tables
    }
    for module, tables in MODULE_TABLES.items()
}

CN_TZ = _dt.timezone(_dt.timedelta(hours=8))
DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
RECORD_RE = re.compile(r"^rec[A-Za-z0-9_-]+$")
CODE_RE = re.compile(r"^[^\s@]+$")
# 业务摸底记录专属追加前缀；只允许该前缀 + 24 位小写十六进制事件编号写入系统设置。
BRIEFING_SETTING_PREFIX = "经营摸底事件.v1:"
_BRIEFING_ITEM_RE = re.compile(r"^经营摸底事件\.v1:[0-9a-f]{24}$")

DEFAULT_LARK_CANDIDATES = (
    os.path.expanduser("~/.npm-global/bin/lark-cli"),
    os.path.expanduser("~/.local/bin/lark-cli"),
    "/usr/local/bin/lark-cli",
    "/opt/homebrew/bin/lark-cli",
)


def table_id(table):
    tables = bound_table_ids()
    if isinstance(table, str):
        if table in tables:
            return tables[table]
        if table in tables.values():
            return table
    raise ValueError(f"不允许访问的表: {table!r}")


def table_name(table):
    tables = bound_table_ids()
    if isinstance(table, str):
        if table in tables:
            return table
        for name, tid in tables.items():
            if tid == table:
                return name
    raise ValueError(f"不允许访问的表: {table!r}")


def resolve_lark_cli(explicit=None):
    try:
        import 账本接入
    except Exception:
        账本接入 = None
    if 账本接入 is not None:
        try:
            return 账本接入.resolve_cli(explicit)
        except 账本接入.LedgerError as exc:
            raise RuntimeError(str(exc)) from exc
    candidates = []
    if explicit:
        candidates.append(str(explicit))
    candidates.extend(DEFAULT_LARK_CANDIDATES)
    which = shutil.which("lark-cli")
    if which:
        candidates.append(which)
    legacy = getattr(post_io, "LARK_CLI", None)
    if legacy:
        candidates.append(legacy)
    seen = set()
    for path in candidates:
        if not path or path in seen:
            continue
        seen.add(path)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise RuntimeError("找不到可执行的 lark-cli（仅使用本机已登录用户）")


def ensure_json_serializable(obj, label="值"):
    if obj is None or isinstance(obj, (str, bool, int)):
        return
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"{label} 含非有限数值")
        return
    if isinstance(obj, list):
        for idx, item in enumerate(obj):
            ensure_json_serializable(item, f"{label}[{idx}]")
        return
    if isinstance(obj, dict):
        for key, val in obj.items():
            if not isinstance(key, str):
                raise ValueError(f"{label} 键必须为字符串")
            ensure_json_serializable(val, f"{label}.{key}")
        return
    raise ValueError(f"{label} 不是可 JSON 序列化的值：{type(obj).__name__}")


def canonical_json(obj):
    ensure_json_serializable(obj)
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def parse_datetime_any(value):
    """把真实飞书时间（毫秒/秒时间戳、ISO、YYYY-MM-DD HH:MM:SS）解析为 +08:00。"""
    if isinstance(value, bool) or value is None:
        raise ValueError("时间值非法")
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e11:
            ts /= 1000.0
        return _dt.datetime.fromtimestamp(ts, tz=CN_TZ)
    if not isinstance(value, str):
        raise ValueError("时间值非法")
    raw = value.strip()
    if not raw:
        raise ValueError("时间为空")
    if re.fullmatch(r"\d{10,13}(?:\.\d+)?", raw):
        ts = float(raw)
        if ts > 1e11:
            ts /= 1000.0
        return _dt.datetime.fromtimestamp(ts, tz=CN_TZ)
    text = raw.replace("/", "-")
    if DATE_ONLY_RE.fullmatch(text):
        try:
            day = _dt.date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError("日期非法") from exc
        return _dt.datetime(day.year, day.month, day.day, tzinfo=CN_TZ)
    if DATETIME_RE.fullmatch(text):
        try:
            return _dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
        except ValueError as exc:
            raise ValueError("时间非法") from exc
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("时间格式非法") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=CN_TZ)
    return dt.astimezone(CN_TZ)


def normalize_read_datetime(value):
    if value is None or value == "" or value == []:
        return value
    try:
        dt = parse_datetime_any(value)
    except ValueError:
        return value
    return dt.astimezone(CN_TZ).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _norm_text(table, field, value, from_plan, allow_placeholder):
    if not isinstance(value, str):
        raise ValueError(f"{table}.{field} 必须是文本")
    if "\x00" in value or any(ord(ch) < 32 and ch not in "\n\t" for ch in value):
        raise ValueError(f"{table}.{field} 含非法控制字符")
    if value.lstrip().startswith("="):
        raise ValueError(f"{table}.{field} 禁止写入公式样式文本")
    return value


def _norm_day(table, field, value, from_plan, allow_placeholder):
    if not isinstance(value, str) or not DATE_ONLY_RE.fullmatch(value):
        raise ValueError(f"{table}.{field} 日期格式须为 YYYY-MM-DD")
    try:
        _dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{table}.{field} 日期非法") from exc
    return value


def _norm_month(table, field, value, from_plan, allow_placeholder):
    if not isinstance(value, str) or not MONTH_RE.fullmatch(value):
        raise ValueError(f"{table}.{field} 月份格式须为 YYYY-MM")
    return value


def _norm_datetime(table, field, value, from_plan, allow_placeholder):
    if not isinstance(value, str):
        raise ValueError(f"{table}.{field} 日期时间必须是字符串")
    if from_plan:
        if DATE_ONLY_RE.fullmatch(value):
            try:
                day = _dt.date.fromisoformat(value)
            except ValueError as exc:
                raise ValueError(f"{table}.{field} 日期非法") from exc
            dt = _dt.datetime(day.year, day.month, day.day, tzinfo=CN_TZ)
        elif DATETIME_RE.fullmatch(value):
            try:
                dt = _dt.datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
            except ValueError as exc:
                raise ValueError(f"{table}.{field} 时间非法") from exc
        else:
            raise ValueError(
                f"{table}.{field} 日期时间格式须为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS")
    else:
        if DATE_ONLY_RE.fullmatch(value):
            try:
                day = _dt.date.fromisoformat(value)
            except ValueError as exc:
                raise ValueError(f"{table}.{field} 日期非法") from exc
            dt = _dt.datetime(day.year, day.month, day.day, tzinfo=CN_TZ)
        elif DATETIME_RE.fullmatch(value):
            try:
                dt = _dt.datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
            except ValueError as exc:
                raise ValueError(f"{table}.{field} 时间非法") from exc
        elif re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)",
                value):
            try:
                dt = parse_datetime_any(value)
            except ValueError as exc:
                raise ValueError(f"{table}.{field} 时间格式非法") from exc
        else:
            raise ValueError(f"{table}.{field} 时间格式非法")
    return dt.astimezone(CN_TZ).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _norm_select(table, field, value, from_plan, allow_placeholder):
    if not isinstance(value, str) or value not in SELECT_OPTIONS[table][field]:
        raise ValueError(f"{table}.{field} 不是有效中文选项")
    return value


def _norm_number(table, field, value, from_plan, allow_placeholder):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{table}.{field} 必须是数值")
    try:
        finite = math.isfinite(float(value))
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError(f"{table}.{field} 数值非法")
    return value


def _norm_int(table, field, value, from_plan, allow_placeholder):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{table}.{field} 必须是整数")
    return value


def _norm_link(table, field, value, from_plan, allow_placeholder):
    if not isinstance(value, list):
        raise ValueError(f"{table}.{field} 关联必须是 record_id 列表")
    out = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError(f"{table}.{field} 关联项必须是非空字符串")
        if item.startswith("@"):
            if not allow_placeholder:
                raise ValueError(f"{table}.{field} 含未解析关联占位符")
            code = item[1:]
            if not CODE_RE.fullmatch(code):
                raise ValueError(f"{table}.{field} 关联占位符非法")
        else:
            if not RECORD_RE.fullmatch(item):
                raise ValueError(f"{table}.{field} 关联 record_id 非法")
        out.append(item)
    return out


_NORMALIZERS = {
    KIND_TEXT: _norm_text,
    KIND_DAY: _norm_day,
    KIND_MONTH: _norm_month,
    KIND_DATETIME: _norm_datetime,
    KIND_SELECT: _norm_select,
    KIND_NUMBER: _norm_number,
    KIND_INT: _norm_int,
    KIND_LINK: _norm_link,
}


def normalize_field_value(table, field, value, *, from_plan=True, allow_placeholder=False):
    if (table, field) in SENSITIVE_FIELDS:
        raise ValueError(f"敏感字段禁止写入：{table}.{field}")
    specs = FIELD_SPECS.get(table)
    if specs is None:
        raise ValueError(f"不允许写入的表：{table!r}")
    if field not in specs:
        if table in _binding.TABLE_NAMES and isinstance(field, str):
            raise ValueError(f"字段不在业务白名单或属公式/系统字段：{table}.{field}")
        raise ValueError(f"字段非法：{table}.{field!r}")
    kind = specs[field]
    return _NORMALIZERS[kind](table, field, value, from_plan, allow_placeholder)


def cell_text(value):
    return post_io.single(value)


def cell_link_ids(value):
    return post_io.link_ids(value)


def cell_number(value):
    return post_io.number(value)


def _semantic_scalar(value):
    if value is None or value == [] or value == "":
        return ""
    if isinstance(value, list):
        value = value[0] if value else ""
    if isinstance(value, dict):
        for key in ("text", "name", "value", "id"):
            if value.get(key) is not None:
                return str(value[key]).strip()
        return ""
    return str(value).strip()


def _semantic_number(value):
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, bool):
        raise ValueError("数值非法")
    if isinstance(value, (int, float)):
        num = Decimal(str(value))
    elif isinstance(value, str):
        raw = value.strip().replace(",", "")
        if raw == "":
            return None
        try:
            num = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError("数值非法") from exc
    else:
        raise ValueError("数值非法")
    if not num.is_finite():
        raise ValueError("数值非法")
    return num


def _semantic_datetime(value):
    if value is None or value == "" or value == []:
        return None
    try:
        return parse_datetime_any(value)
    except ValueError:
        return ("raw", str(value))


def _semantic_link(value):
    return tuple(sorted(cell_link_ids(value)))


_SEMANTIC_HANDLERS = {
    KIND_TEXT: _semantic_scalar,
    KIND_DAY: _semantic_scalar,
    KIND_MONTH: _semantic_scalar,
    KIND_SELECT: _semantic_scalar,
    KIND_NUMBER: _semantic_number,
    KIND_INT: _semantic_number,
    KIND_DATETIME: _semantic_datetime,
    KIND_LINK: _semantic_link,
}


def semantic_value(table, field, value):
    kind = FIELD_SPECS.get(table, {}).get(field)
    if kind is None:
        return canonical_json(value)
    return _SEMANTIC_HANDLERS[kind](value)


def values_equal(table, field, expected, actual):
    try:
        return semantic_value(table, field, expected) == semantic_value(table, field, actual)
    except (ValueError, TypeError):
        return False


class Client(post_io.Client):
    """继承 post_io.Client 的真实飞书客户端：补齐 23 表 ID、便携 lark-cli、读写格式与删除。"""

    def __init__(self, base_token=None, lark_cli=None):
        bound = bound_base_token()
        if base_token is not None and base_token != bound:
            raise RuntimeError("只允许操作本机已绑定的账本")
        base_token = bound
        super().__init__(base_token)
        self.base_token = base_token
        self._lark_cli = resolve_lark_cli(lark_cli)

    @property
    def lark_cli(self):
        return self._lark_cli

    def _call(self, args):
        if any(isinstance(a, str) and a == "--as" for a in args):
            raise ValueError("不得自行传入 --as，身份固定为用户态")
        import 账本接入
        try:
            write = 账本接入.gate_call(args, cli=self._lark_cli, base_token=self.base_token)
            return 账本接入.execute_lark(self._lark_cli, args, write=write)
        except 账本接入.LedgerError as exc:
            raise RuntimeError(str(exc)) from exc

    def _check_read_fields(self, name, fields):
        if not isinstance(fields, (list, tuple)) or not fields:
            raise ValueError("fields 必须是非空字段名列表")
        out = []
        for field in fields:
            if not isinstance(field, str) or not field.strip():
                raise ValueError("字段名非法")
            if (name, field) in SENSITIVE_FIELDS:
                raise ValueError(f"禁止读取敏感字段：{name}.{field}")
            out.append(field)
        return out

    def _row_from_values(self, name, names, values, rid):
        if not isinstance(values, list):
            raise RuntimeError("lark-cli 返回的记录行结构非法")
        row = dict(zip(names, values))
        row["_record_id"] = rid
        for dt_field in DATETIME_FIELDS.get(name, ()):
            if dt_field in row:
                row[dt_field] = normalize_read_datetime(row[dt_field])
        return row

    def list(self, table, fields):
        name = table_name(table)
        tid = table_id(name)
        field_names = self._check_read_fields(name, fields)
        rows = []
        offset = 0
        limit = 200
        while True:
            args = [
                "base", "+record-list", "--base-token", self.base_token,
                "--table-id", tid, "--limit", str(limit), "--offset", str(offset),
                "--format", "json",
            ]
            for field in field_names:
                args.extend(["--field-id", field])
            payload = self._call(args)
            data = payload.get("data") or {}
            fields_out = data.get("fields")
            if not isinstance(fields_out, list) or not fields_out:
                fields_out = list(field_names)
            record_ids = data.get("record_id_list") or []
            matrix = data.get("data") or []
            if not isinstance(matrix, list):
                raise RuntimeError("lark-cli 返回的记录矩阵非法")
            for idx, values in enumerate(matrix):
                rid = record_ids[idx] if idx < len(record_ids) else None
                rows.append(self._row_from_values(name, fields_out, values, rid))
            if not data.get("has_more") or not matrix:
                break
            offset += len(matrix)
        return rows

    def get(self, table, record_id, fields):
        name = table_name(table)
        tid = table_id(name)
        if not isinstance(record_id, str) or not RECORD_RE.fullmatch(record_id):
            raise ValueError("record_id 非法")
        field_names = self._check_read_fields(name, fields)
        args = [
            "base", "+record-get", "--base-token", self.base_token,
            "--table-id", tid, "--record-id", record_id, "--format", "json",
        ]
        for field in field_names:
            args.extend(["--field-id", field])
        try:
            payload = self._call(args)
        except RuntimeError as exc:
            msg = str(exc).lower()
            if any(key in msg for key in (
                    "not found", "notfound", "not_found", "not exist",
                    "record not", "不存在", "已删除")):
                return None
            raise
        data = payload.get("data") or {}
        fields_out = data.get("fields")
        if not isinstance(fields_out, list) or not fields_out:
            fields_out = list(field_names)
        matrix = data.get("data") or []
        record_ids = data.get("record_id_list") or []
        if not matrix:
            return None
        values = matrix[0]
        rid = record_ids[0] if record_ids else record_id
        return self._row_from_values(name, fields_out, values, rid)

    def _encode_fields(self, table, fields):
        if not isinstance(fields, dict) or not fields:
            raise ValueError("字段必须是非空字典")
        clean = {}
        for field, value in fields.items():
            if not isinstance(field, str):
                raise ValueError("字段名必须为字符串")
            clean[field] = normalize_field_value(
                table, field, value, from_plan=False, allow_placeholder=False)
        return clean

    def create(self, table, fields):
        name = table_name(table)
        tid = table_id(name)
        clean = self._encode_fields(name, fields)
        body = {"fields": list(clean.keys()), "rows": [list(clean.values())]}
        payload = self._call([
            "base", "+record-batch-create", "--base-token", self.base_token,
            "--table-id", tid, "--json", json.dumps(body, ensure_ascii=False),
        ])
        data = payload.get("data") or {}
        ids = data.get("record_id_list") or []
        rid = ids[0] if ids else None
        if not rid:
            records = data.get("records") or []
            if records and isinstance(records[0], dict):
                rid = records[0].get("record_id") or records[0].get("id")
        if not isinstance(rid, str) or not RECORD_RE.fullmatch(rid):
            raise RuntimeError("创建记录未返回有效 record_id")
        return rid

    def append_briefing_event(self, setting_item, value):
        """专属追加：只允许系统设置中业务摸底前缀+事件编号的行，绝不更新旧行。

        写前由 摸底记录 复用严格事件校验、当前绑定身份/账本指纹与只读计划比对；
        写后读回核对。真实身份由本方法触发的 gate_call 核验，不信任 payload 自报。
        """
        if not isinstance(setting_item, str) or not _BRIEFING_ITEM_RE.fullmatch(setting_item):
            raise ValueError("只允许追加业务摸底专属设置项")
        if not isinstance(value, str) or not value or len(value) > 4096:
            raise ValueError("业务摸底事件文本非法")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("业务摸底事件文本含非法控制字符")
        try:
            parsed = json.loads(value)
        except ValueError:
            raise ValueError("业务摸底事件必须是 JSON 文本") from None
        if not isinstance(parsed, dict):
            raise ValueError("业务摸底事件必须是 JSON 对象")
        try:
            import 摸底记录 as _briefing
        except Exception:  # noqa: BLE001
            raise RuntimeError("无法加载业务摸底校验模块，已拒绝追加") from None
        info = _briefing.verify_append_event(self, setting_item, value)
        if info["existing"]:
            rid = info.get("record_id")
            if isinstance(rid, str) and RECORD_RE.fullmatch(rid):
                return rid
            raise RuntimeError("相同事件已存在，但未取得原记录标识")
        event = info["event"]
        actor = info["actor"]
        ledger = info["ledger"]
        tid = table_id("系统设置")
        body = {"fields": ["设置项", "值"], "rows": [[setting_item, value]]}
        payload = self._call([
            "base", "+record-batch-create", "--base-token", self.base_token,
            "--table-id", tid, "--json", json.dumps(body, ensure_ascii=False),
        ])
        data = payload.get("data") or {}
        ids = data.get("record_id_list") or []
        rid = ids[0] if ids else None
        if not rid:
            records = data.get("records") or []
            if records and isinstance(records[0], dict):
                rid = records[0].get("record_id") or records[0].get("id")
        if not isinstance(rid, str) or not RECORD_RE.fullmatch(rid):
            raise RuntimeError("创建记录未返回有效 record_id")
        _briefing.verify_after_append(self, event, actor, ledger)
        return rid

    def briefing_record_metadata(self, record_ids):
        """业务摸底专属记录的只读官方元数据（创建人/最后编辑人/时间）。

        固定走绑定的 系统设置 表 records/batch_get，只读且不改全局门禁；
        调用前重新核验当前登录身份与绑定一致，响应必须在本方法内完整校验。
        """
        if not isinstance(record_ids, (list, tuple)) or not record_ids:
            raise ValueError("记录编号列表非法")
        ids = []
        seen = set()
        for rid in record_ids:
            if not isinstance(rid, str) or not RECORD_RE.fullmatch(rid):
                raise ValueError("记录编号非法")
            if rid not in seen:
                seen.add(rid)
                ids.append(rid)
        if not ids:
            raise ValueError("记录编号列表非法")
        binding = _binding.load_binding()
        if self.base_token != binding["base_token"] or self.base_token != bound_base_token():
            raise RuntimeError("目标账本与本机绑定不一致，已停止读取记录元数据")
        tid = table_id("系统设置")
        if tid != binding["tables"].get("系统设置"):
            raise RuntimeError("系统设置表与本机绑定不一致，已停止读取记录元数据")
        import 账本接入
        try:
            identity = 账本接入.verified_user_identity(self._lark_cli)
        except 账本接入.LedgerError as exc:
            raise RuntimeError(str(exc)) from exc
        except Exception:  # noqa: BLE001
            raise RuntimeError("身份核验失败，已停止读取记录元数据") from None
        if any(identity.get(key) != binding.get(key)
               for key in _binding.IDENTITY_KEYS):
            raise RuntimeError("当前身份与本机绑定不一致，已停止读取记录元数据")
        path = "/open-apis/bitable/v1/apps/%s/tables/%s/records/batch_get" % (
            self.base_token, tid)
        out = {}
        for start in range(0, len(ids), 100):
            chunk = ids[start:start + 100]
            body = {"record_ids": chunk, "user_id_type": "open_id",
                    "automatic_fields": True}
            args = ["api", "POST", path, "--data", canonical_json(body)]
            try:
                payload = 账本接入.execute_lark(self._lark_cli, args, write=False)
            except 账本接入.LedgerError as exc:
                raise RuntimeError(str(exc)) from exc
            data = payload.get("data")
            if not isinstance(data, dict):
                raise RuntimeError("记录元数据返回结构非法")
            forbidden = data.get("forbidden_record_ids", [])
            absent = data.get("absent_record_ids", [])
            if not isinstance(forbidden, list) or not isinstance(absent, list):
                raise RuntimeError("记录元数据不可见清单结构非法")
            if forbidden or absent:
                raise RuntimeError("专属记录元数据不可见或不存在，已停止")
            records = data.get("records")
            if not isinstance(records, list) or len(records) != len(chunk):
                raise RuntimeError("记录元数据返回条数与请求不符")
            got = set()
            for record in records:
                if not isinstance(record, dict):
                    raise RuntimeError("记录元数据行结构非法")
                rid = record.get("record_id")
                if rid not in chunk or rid in got:
                    raise RuntimeError("记录元数据与请求记录不一致")
                got.add(rid)
                fields = record.get("fields")
                if not isinstance(fields, dict):
                    raise RuntimeError("记录元数据缺少字段内容")
                setting = fields.get("设置项")
                if isinstance(setting, list):
                    if not all(isinstance(seg, dict) and isinstance(
                            seg.get("text"), str) for seg in setting):
                        raise RuntimeError("记录元数据设置项格式非法")
                    setting = "".join(seg["text"] for seg in setting)
                elif isinstance(setting, dict):
                    setting = setting.get("text")
                if not isinstance(setting, str) or not _BRIEFING_ITEM_RE.fullmatch(setting):
                    raise RuntimeError("只允许查询业务摸底专属记录元数据")
                if "值" not in fields:
                    raise RuntimeError("记录元数据缺少事件内容")
                created_by = record.get("created_by")
                last_modified_by = record.get("last_modified_by")
                if not isinstance(created_by, dict) or not isinstance(
                        created_by.get("id"), str) or not created_by["id"].strip():
                    raise RuntimeError("记录元数据缺少创建人")
                if not isinstance(last_modified_by, dict) or not isinstance(
                        last_modified_by.get("id"), str) or not last_modified_by["id"].strip():
                    raise RuntimeError("记录元数据缺少最后编辑人")
                created_time = record.get("created_time")
                modified_time = record.get("last_modified_time")
                if (type(created_time) is not int or created_time <= 0
                        or type(modified_time) is not int
                        or modified_time < created_time):
                    raise RuntimeError("记录元数据时间非法")
                out[rid] = {
                    "created_by_id": created_by["id"],
                    "last_modified_by_id": last_modified_by["id"],
                    "created_time": created_time,
                    "last_modified_time": modified_time,
                    "fields": fields,
                }
            if got != set(chunk):
                raise RuntimeError("记录元数据与请求记录不一致")
        return out

    def update(self, table, record_id, fields):
        name = table_name(table)
        tid = table_id(name)
        if not isinstance(record_id, str) or not RECORD_RE.fullmatch(record_id):
            raise ValueError("record_id 非法")
        clean = self._encode_fields(name, fields)
        body = {"record_id_list": [record_id], "patch": clean}
        self._call([
            "base", "+record-batch-update", "--base-token", self.base_token,
            "--table-id", tid, "--json", json.dumps(body, ensure_ascii=False),
        ])
        return record_id

    def delete(self, table, record_id):
        name = table_name(table)
        if name != "收支流水":
            raise ValueError("删除仅允许收支流水")
        tid = table_id(name)
        if not isinstance(record_id, str) or not RECORD_RE.fullmatch(record_id):
            raise ValueError("record_id 非法")
        self._call([
            "base", "+record-delete", "--base-token", self.base_token,
            "--table-id", tid, "--record-id", record_id, "--yes",
        ])
        return record_id

    def base_info(self):
        payload = self._call([
            "base", "+base-get", "--base-token", self.base_token,
        ])
        data = payload.get("data") or {}
        base = data.get("base") or data
        if not isinstance(base, dict) or base.get("base_token") != bound_base_token():
            raise RuntimeError("目标账本与本机绑定不一致")
        return base

    def tables(self):
        out = {}
        offset = 0
        while True:
            payload = self._call([
                "base", "+table-list", "--base-token", self.base_token,
                "--limit", "50", "--offset", str(offset),
            ])
            data = payload.get("data") or {}
            rows = data.get("tables") or []
            if not isinstance(rows, list):
                raise RuntimeError("table-list 返回结构非法")
            for item in rows:
                if not isinstance(item, dict):
                    continue
                name = item.get("name") or item.get("table_name")
                tid = item.get("id") or item.get("table_id")
                if not isinstance(name, str) or not isinstance(tid, str):
                    continue
                out[name] = {
                    "id": tid,
                    "records_count": item.get("records_count"),
                }
            total = data.get("total")
            if data.get("has_more") and rows:
                offset += len(rows)
                continue
            if isinstance(total, int) and rows and offset + len(rows) < total:
                offset += len(rows)
                continue
            break
        return out


__all__ = [
    "bound_base_token", "bound_table_ids", "binding_lock_key",
    "redact_text", "redact_identifiers", "SENSITIVE_FIELDS",
    "DATETIME_FIELDS", "FIELD_SPECS", "SELECT_OPTIONS",
    "MODULE_NAMES", "MODULE_TABLES", "WRITABLE_BY_MODULE",
    "KIND_TEXT", "KIND_NUMBER", "KIND_INT", "KIND_DATETIME",
    "KIND_DAY", "KIND_MONTH", "KIND_SELECT", "KIND_LINK", "FIELD_KINDS",
    "validate_config",
    "CN_TZ", "DATE_ONLY_RE", "DATETIME_RE", "MONTH_RE", "RECORD_RE", "CODE_RE",
    "table_id", "table_name", "resolve_lark_cli", "ensure_json_serializable",
    "canonical_json", "parse_datetime_any", "normalize_read_datetime",
    "normalize_field_value", "cell_text", "cell_link_ids", "cell_number",
    "semantic_value", "values_equal", "Client",
]
