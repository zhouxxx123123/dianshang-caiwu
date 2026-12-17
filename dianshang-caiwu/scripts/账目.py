"""日常记账业务模块：只校验业务参数并组装计划，不直接写表。

接口：ACTIONS = frozenset(动作中文名)
      plan(client, action, data) -> {"说明": ..., "操作": [...], "需过账": bool}
仅使用 Python 标准库；client.list(中文表名, 字段列表) 返回带 _record_id 的原生字段。
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import re

ACTIONS = frozenset({"记", "查", "改", "删", "还", "报", "提醒", "资料"})

# 开账起点：不得新增早于该日期的收支业务，也不得把已有记录改回该日期之前。
START_DATE = "2026-12-15"
DUP_KEY_FIELDS = ("日期", "摘要", "方向", "金额", "资金账户")

# 月度经营.佣金手续费与月度经营.运费均来自订单字段；平台结算单仅用于对账。
PROFIT_CALIBER_NOTE = (
    "月度经营.佣金手续费来自订单.平台佣金+订单.支付手续费，月度经营.运费来自"
    "订单.运费+退货运费分/100；平台结算单仅用于对账，其平台佣金/技术服务费/"
    "其他扣款不会自动写入订单，也不会自动进入月度经营.佣金手续费或运费。"
    "未记到订单的佣金、支付手续费或运费会使月度经营.毛利/贡献毛利/经营净利润"
    "偏高，不能视为已自动扣除。"
)

DIRECTIONS = ("收入", "支出", "转账")
INCOME_CATS = ("平台回款", "保证金退回", "投资款", "其他收入")
EXPENSE_CATS = (
    "商品采购", "包装辅料", "快递其他", "推广直付", "平台扣点",
    "摊位场地", "设备道具", "打样", "软件工具", "开办费",
    "劳务工资", "税费", "保证金缴纳", "利润分配", "其他支出",
)
ALL_CATS = INCOME_CATS + EXPENSE_CATS
SERIES = ("圣诞", "宠物", "新年", "日常", "摆摊活动", "店铺运营")
INVOICE_OPTIONS = ("无需发票", "待开", "已开", "已收到")
TAX_RATES = ("1%", "3%", "6%", "13%", "免税", "不征税")
INVOICE_TYPES = ("普票", "专票", "无")

# 与 build.py CASHFLOW_FORMULAS「计入利润」一致：这些分类即使有现金进出也不计入利润。
PROFIT_EXCLUDED_CATS = frozenset({
    "商品采购", "包装辅料", "保证金缴纳", "保证金退回",
    "平台回款", "投资款", "利润分配",
})

FLOW_LINKS = {
    "资金账户": "资金账户",
    "转入账户": "资金账户",
    "经手人": "成员",
    "分账对象": "成员",
    "往来单位": "往来单位",
    "关联采购单": "采购单",
    "关联结算单": "平台结算单",
}

FLOW_EDITABLE = (
    "摘要", "日期", "方向", "金额", "分类", "所属系列", "资金账户",
    "转入账户", "经手人", "分账对象", "往来单位", "关联采购单",
    "关联结算单", "发票", "税率", "发票类型", "备注",
)

FLOW_REQUIRED = ("摘要", "日期", "方向", "金额", "分类", "资金账户")
SELECT_FIELDS = ("方向", "分类", "所属系列", "发票", "税率", "发票类型")

FLOW_FORMULA_FIELDS = frozenset({
    "带符号金额", "月份", "季度", "计入利润", "费用大类", "成本性态",
    "是否本月", "本月费用", "税率数值", "不含税金额", "票面税额",
    "可税前扣除", "编号", "采购金额", "应付金额", "已付金额",
    "付款状态", "到货状态", "扣费合计", "理论到账", "已入账金额",
    "未入账", "差异", "利润不完整", "销售净额", "商品成本", "毛利",
    "贡献毛利", "经营净利润", "成本状态", "成本小计", "核算状态",
})

SENSITIVE_FIELDS = frozenset({
    "买家ID", "飞书账号", "电话", "微信", "电话或微信", "联系人",
    "地址", "地址备注", "小红书号", "收款账号", "银行账号", "身份证",
    "开票信息", "凭证", "还款凭证", "图片", "备注地址",
})

# 读表时只取业务所需字段；敏感列不进入本模块读取范围。
TABLE_FIELDS = {
    "收支流水": [
        "编号", "摘要", "日期", "方向", "金额", "分类", "所属系列",
        "资金账户", "转入账户", "经手人", "分账对象", "往来单位",
        "关联采购单", "关联结算单", "发票", "税率", "发票类型", "备注",
    ],
    "报销垫付": [
        "事由", "报销编号", "垫付日期", "垫付人", "关联流水", "状态",
        "还款日期", "还款金额", "金额",
    ],
    "资金账户": ["账户名", "类型", "期初余额", "期初日期", "状态", "消耗口径", "当前余额"],
    "成员": ["姓名", "角色", "状态"],
    "往来单位": ["名称", "类型"],
    "采购单": [
        "采购单名", "名称", "下单日期", "供应商", "采购金额", "运费",
        "应付金额", "已付金额", "付款状态", "到货状态",
    ],
    "平台结算单": [
        "结算单名", "周期", "结算日", "平台应结订单金额", "平台佣金",
        "技术服务费", "其他扣款", "实际到账", "扣费合计", "理论到账",
        "差异", "已入账金额", "未入账",
    ],
    "月度经营": [
        "月份", "销售目标", "毛利率目标", "推广预算", "结账状态",
        "结账说明", "结账后调整", "订单数", "销售件数", "销售净额",
        "商品成本", "毛利", "毛利率", "运费", "佣金手续费", "推广消耗",
        "推广直付", "置换成本", "贡献毛利", "贡献毛利率", "其他经营费用",
        "实际包装采购", "包装标准耗用", "包装差异", "库存损益", "其他收入",
        "经营净利润", "利润不完整", "销售完成率", "推广费用率",
    ],
    "日经营": [
        "日期", "推广花费", "订单已导入", "单号已回填", "已盘点",
        "平台结算已核", "差异说明", "月份", "订单数", "销售件数",
        "销售额", "商品成本", "运费", "佣金手续费", "贡献毛利",
        "推广费用率", "ROI", "今日待发货",
    ],
    "订单行": [
        "月份", "支付时间", "库存口径", "发货状态", "成本状态", "核算状态",
        "件数", "批次商品成本", "成本单价快照",
    ],
    "商品": [
        "规格ID", "商品ID", "商品名", "款名", "尺寸", "系列",
        "规格档次", "标价", "标准大货成本", "状态", "当前成本",
        "批次库存件数", "主供应商",
    ],
    "仓库": ["仓库名", "类型", "状态"],
}

# 解析中文名/记录 ID 时允许匹配的字段，按优先级顺序。
MATCH_FIELDS = {
    "成员": ("姓名",),
    "资金账户": ("账户名",),
    "往来单位": ("名称",),
    "采购单": ("采购单名", "名称"),
    "平台结算单": ("结算单名", "周期"),
    "报销垫付": ("报销编号", "事由"),
    "商品": ("规格ID", "商品名"),
}

# 展示关联记录名称时按优先级依次取字段。
_LINK_NAME_FIELDS = {
    "成员": ("姓名",),
    "资金账户": ("账户名",),
    "往来单位": ("名称",),
    "采购单": ("采购单名", "名称"),
    "平台结算单": ("结算单名", "周期"),
    "收支流水": ("摘要",),
}

MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
NUM_RE = re.compile(r"^\d+(?:\.\d{1,2})?$")
FORMULA_LIKE = ("=", "+", "@", "-")


def _today():
    return _dt.date.today().isoformat()


def _round_money(value):
    value = round(float(value) + 0.0, 2)
    return int(value) if value.is_integer() else value


def _as_text(value):
    if isinstance(value, list):
        return _as_text(value[0]) if value else ""
    if isinstance(value, dict):
        for key in ("text", "name", "value", "id"):
            if value.get(key) is not None:
                return _as_text(value[key])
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
            elif isinstance(item, str) and item.strip():
                out.append(item.strip())
    elif isinstance(value, dict):
        rid = value.get("id") or value.get("record_id")
        if rid:
            out.append(str(rid))
    elif isinstance(value, str) and value.strip():
        out.append(value.strip())
    return out


def _num(value):
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("text", value.get("value"))
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            f = float(value)
        except OverflowError:
            return None
        return f if math.isfinite(f) else None
    s = str(value).strip().replace(",", "")
    if not s:
        return None
    try:
        f = float(s)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(f):
        return None
    return f


def _date_text(value):
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("text", value.get("value"))
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            seconds = value / 1000.0 if abs(value) > 10 ** 11 else value
            tz = _dt.timezone(_dt.timedelta(hours=8))
            return _dt.datetime.fromtimestamp(seconds, tz).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return ""
    s = str(value).strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else s


def _check_date(value, field="日期"):
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise ValueError(f"{field} 必须是 YYYY-MM-DD：{value!r}")
    try:
        _dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} 不是有效日期：{value!r}") from exc
    return value


def _check_month(value):
    if not isinstance(value, str) or not MONTH_RE.match(value):
        raise ValueError(f"月 必须是 YYYY-MM：{value!r}")
    return value


def _assert_start_date(date_str, field="业务日期"):
    if date_str < START_DATE:
        raise ValueError(
            f"{field} 不得早于 {START_DATE}（开账起点；历史导入区间不可新增或改回）"
        )


def _valid_date_text(value):
    d = _date_text(value)
    if not DATE_RE.match(d):
        return ""
    try:
        _dt.date.fromisoformat(d)
    except ValueError:
        return ""
    return d


def _undated_flows(rows):
    return [row for row in rows if not _valid_date_text(row.get("日期"))]


def _remark_display(value):
    return "有内容（不回显）" if _as_text(value) else "无"


def _text(value, field, maxlen=500, required=True):
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是文本")
    v = value.strip()
    if not v:
        if required:
            raise ValueError(f"{field} 不能为空")
        return ""
    if len(v) > maxlen:
        raise ValueError(f"{field} 过长（最多 {maxlen} 字）")
    if any(ord(ch) < 32 for ch in v):
        raise ValueError(f"{field} 含控制字符")
    if v.startswith(FORMULA_LIKE):
        raise ValueError(f"{field} 不能以公式样字符开头：{v[0]!r}")
    return v


def _choice(value, options, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是中文字符串选项")
    v = value.strip()
    if v not in options:
        raise ValueError(f"{field} 不在允许选项内：{value!r}；可选：{'、'.join(options)}")
    return v


def _amount(value, field="金额"):
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} 必须是正数")
    if isinstance(value, (int, float)):
        try:
            f = float(value)
        except OverflowError as exc:
            raise ValueError(
                f"{field} 必须是正数（最多两位小数），不可猜测或留空"
            ) from exc
    elif isinstance(value, str) and NUM_RE.match(value.strip()):
        f = float(value.strip())
    else:
        raise ValueError(f"{field} 必须是正数（最多两位小数），不可猜测或留空：{value!r}")
    if not math.isfinite(f) or f <= 0:
        raise ValueError(f"{field} 必须是正数：{value!r}")
    r = round(f, 2)
    if abs(r - f) > 1e-9:
        raise ValueError(f"{field} 最多两位小数：{value!r}")
    return int(r) if float(r).is_integer() else r


def _norm_keys(data, allowed, aliases, action):
    out = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("参数名必须是非空中文文本")
        if key in FLOW_FORMULA_FIELDS:
            raise ValueError(f"公式/自动编号字段不可写入：{key}")
        if key in SENSITIVE_FIELDS:
            raise ValueError(f"敏感字段不可传入或写入：{key}")
        canon = aliases.get(key, key)
        if canon not in allowed:
            raise ValueError(f"{action} 不接受参数：{key}")
        if canon in out:
            if out[canon] != value:
                raise ValueError(f"参数冲突：{key} 与 {canon} 只能传一个")
            continue
        out[canon] = value
    return out


class _Ctx:
    def __init__(self, client):
        self.client = client
        self._rows = {}
        self._index = {}

    def rows(self, table):
        if table not in self._rows:
            fields = TABLE_FIELDS[table]
            try:
                rows = self.client.list(table, list(fields))
            except Exception as exc:
                raise RuntimeError(f"读取 {table} 失败：{exc}") from exc
            if not isinstance(rows, list):
                raise RuntimeError(f"读取 {table} 返回格式错误")
            clean = []
            for row in rows:
                if not isinstance(row, dict):
                    raise RuntimeError(f"读取 {table} 记录格式错误")
                rid = row.get("_record_id")
                if not rid:
                    continue
                clean.append(row)
            self._rows[table] = clean
            self._index.pop(table, None)
        return self._rows[table]

    def by_id(self, table, record_id):
        if table not in self._index:
            self._index[table] = {
                str(row["_record_id"]): row for row in self.rows(table)
            }
        return self._index[table].get(str(record_id))

    def resolve(self, table, value, label=None, require_active=False):
        label = label or table
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError(f"{label} 必须是名称或记录 ID")
        s = str(value).strip()
        if not s:
            raise ValueError(f"{label} 不能为空")
        rows = self.rows(table)
        exact = [r for r in rows if str(r.get("_record_id")) == s]
        if exact:
            row = exact[0]
        else:
            candidates = []
            match_fields = MATCH_FIELDS[table]
            for row in rows:
                matched = False
                for field in match_fields:
                    raw = row.get(field)
                    raw_text = _as_text(raw)
                    if raw_text == s:
                        matched = True
                        break
                    if field == "报销编号" and raw_text:
                        try:
                            n = int(float(raw_text))
                            if s in (f"NO.{n:03d}", f"NO.{n}", str(n)):
                                matched = True
                                break
                        except ValueError:
                            pass
                if matched:
                    candidates.append(row)
            if not candidates:
                raise ValueError(f"找不到{label}：{s}（可先用 资料 动作查看）")
            if len(candidates) > 1:
                ids = "、".join(str(r.get("_record_id")) for r in candidates)
                raise ValueError(f"{label} 匹配到多条：{s}（记录：{ids}），请用记录 ID 指定")
            row = candidates[0]
        if require_active and table == "资金账户" and _as_text(row.get("状态")) == "停用":
            raise ValueError(f"资金账户已停用：{s}")
        return row

    def link_name(self, table, record_id):
        row = self.by_id(table, record_id)
        if not row:
            return str(record_id)
        for field in _LINK_NAME_FIELDS[table]:
            name = _as_text(row.get(field))
            if name:
                return name
        return str(record_id)

    def link_names(self, table, value):
        return [self.link_name(table, rid) for rid in _link_ids(value)]

    def month_statuses(self):
        out = {}
        for row in self.rows("月度经营"):
            month = _as_text(row.get("月份"))
            if month:
                out[month] = _as_text(row.get("结账状态"))
        return out

    def assert_month_open(self, date_str, what="写入"):
        month = date_str[:7]
        status = self.month_statuses().get(month, "")
        if status == "已结账":
            raise ValueError(f"{month} 已结账，禁止{what}")

    def advance_refs(self):
        refs = {}
        for row in self.rows("报销垫付"):
            for rid in _link_ids(row.get("关联流水")):
                refs.setdefault(rid, []).append(row)
        return refs


# ---------------------------------------------------------------------------
# 字段规范化
# ---------------------------------------------------------------------------

def _norm_field(ctx, field, value):
    if field == "摘要":
        return _text(value, "摘要", maxlen=200)
    if field == "备注":
        if value is None:
            return None
        return _text(value, "备注", maxlen=1000, required=False)
    if field == "日期":
        return _check_date(value)
    if field == "方向":
        return _choice(value, DIRECTIONS, "方向")
    if field == "金额":
        return _amount(value, "金额")
    if field == "分类":
        if value is None:
            return None
        return _choice(value, ALL_CATS, "分类")
    if field == "所属系列":
        if value is None:
            return None
        return _choice(value, SERIES, "所属系列")
    if field == "发票":
        if value is None:
            return None
        return _choice(value, INVOICE_OPTIONS, "发票")
    if field == "税率":
        if value is None:
            return None
        return _choice(value, TAX_RATES, "税率")
    if field == "发票类型":
        if value is None:
            return None
        return _choice(value, INVOICE_TYPES, "发票类型")
    table = FLOW_LINKS[field]
    if value is None:
        return []
    row = ctx.resolve(table, value, label=field, require_active=True)
    return [str(row["_record_id"])]


def _row_value(row, field):
    raw = row.get(field)
    if field in FLOW_LINKS:
        return _link_ids(raw)
    if field == "金额":
        n = _num(raw)
        return _round_money(n) if n is not None else None
    if field == "日期":
        return _date_text(raw)
    return _as_text(raw)


def _cross_check_flow(merged):
    direction = merged.get("方向")
    category = merged.get("分类") or ""
    if direction not in DIRECTIONS:
        raise ValueError("方向必须是 收入/支出/转账")
    if direction == "转账":
        if category:
            raise ValueError("转账不填分类")
    else:
        if not category:
            raise ValueError(f"{direction}必须填写分类")
        if direction == "收入" and category not in INCOME_CATS:
            raise ValueError(f"收入不支持分类：{category}；可选：{'、'.join(INCOME_CATS)}")
        if direction == "支出" and category not in EXPENSE_CATS:
            raise ValueError(f"支出不支持分类：{category}；可选：{'、'.join(EXPENSE_CATS)}")
    if not _link_ids(merged.get("资金账户")):
        raise ValueError("资金账户必填")
    transfer_in = _link_ids(merged.get("转入账户"))
    if direction == "转账":
        if not transfer_in:
            raise ValueError("转账必须填写转入账户")
        if transfer_in == _link_ids(merged.get("资金账户")):
            raise ValueError("转账的转出账户与转入账户不能相同")
    elif transfer_in:
        raise ValueError("非转账不能填写转入账户")
    if merged.get("金额") is None or merged.get("金额") <= 0:
        raise ValueError("金额必须是正数")
    if not merged.get("摘要"):
        raise ValueError("摘要必填")
    date = merged.get("日期")
    if not date or not DATE_RE.match(date):
        raise ValueError("日期必须是 YYYY-MM-DD")
    purchase = _link_ids(merged.get("关联采购单"))
    settlement = _link_ids(merged.get("关联结算单"))
    if purchase:
        if direction != "支出" or category != "商品采购":
            raise ValueError("关联采购单必须是 方向=支出、分类=商品采购")
    if settlement:
        if direction != "收入" or category != "平台回款":
            raise ValueError("关联结算单必须是 方向=收入、分类=平台回款")


def _flow_effect(merged):
    direction = merged.get("方向")
    amount = merged.get("金额") or 0
    category = merged.get("分类") or ""
    counts = direction != "转账" and category not in PROFIT_EXCLUDED_CATS
    if direction == "收入":
        return {
            "现金影响": f"+{amount}",
            "利润影响": f"+{amount}（计入利润）" if counts else f"0（{category or '转账'}不计入利润）",
        }
    if direction == "支出":
        return {
            "现金影响": f"-{amount}",
            "利润影响": f"-{amount}（计入利润）" if counts else f"0（{category or '支出'}不计入利润）",
        }
    return {"现金影响": f"{amount}（账户间转账）", "利润影响": "0"}


def _purchase_context(ctx, purchase_row, new_amount):
    rec = str(purchase_row["_record_id"])
    paid = 0.0
    for row in ctx.rows("收支流水"):
        if _as_text(row.get("方向")) != "支出":
            continue
        if rec in _link_ids(row.get("关联采购单")):
            n = _num(row.get("金额"))
            if n is not None:
                paid += n
    paid = _round_money(paid)
    after = _round_money(paid + new_amount)
    total = _num(purchase_row.get("采购金额"))
    remaining = _round_money(total - after) if total is not None else None
    info = {
        "记录ID": rec,
        "名称": ctx.link_name("采购单", rec),
        "本次付款": new_amount,
        "付款前已付": paid,
        "付款后已付": after,
        "采购金额": _round_money(total) if total is not None else None,
        "付款后应付余额": remaining,
        "供应商": ctx.link_names("往来单位", purchase_row.get("供应商")),
        "提示": "付款将计入采购单.已付金额/应付金额/付款状态（公式自动计算）",
    }
    if remaining is not None and remaining < -0.005:
        info["超付提示"] = f"本次付款超过采购金额，超付 {-remaining}"
    return info


def _settlement_context(ctx, settlement_row, new_amount):
    rec = str(settlement_row["_record_id"])
    paid = 0.0
    for row in ctx.rows("收支流水"):
        if _as_text(row.get("方向")) != "收入":
            continue
        if rec in _link_ids(row.get("关联结算单")):
            n = _num(row.get("金额"))
            if n is not None:
                paid += n
    paid = _round_money(paid)
    actual = _num(settlement_row.get("实际到账"))
    if actual is None:
        raise ValueError("平台结算单缺少实际到账，无法核对入账")
    actual = _round_money(actual)
    fees = {
        "平台佣金": _round_money(_num(settlement_row.get("平台佣金")) or 0),
        "技术服务费": _round_money(_num(settlement_row.get("技术服务费")) or 0),
        "其他扣款": _round_money(_num(settlement_row.get("其他扣款")) or 0),
    }
    fee_total = _round_money(sum(fees.values()))
    gross = _num(settlement_row.get("平台应结订单金额"))
    expected = _round_money(gross - fee_total) if gross is not None else None
    diff = _round_money(actual - expected) if expected is not None else None
    remaining_before = _round_money(actual - paid)
    if new_amount > remaining_before + 0.005:
        raise ValueError(
            f"本次平台回款 {new_amount} 超过结算单未入账 {remaining_before}"
            f"（实际到账 {actual}，已入账 {paid}）"
        )
    after_paid = _round_money(paid + new_amount)
    info = {
        "记录ID": rec,
        "名称": ctx.link_name("平台结算单", rec),
        "平台应结订单金额": _round_money(gross) if gross is not None else None,
        "平台佣金": fees["平台佣金"],
        "技术服务费": fees["技术服务费"],
        "其他扣款": fees["其他扣款"],
        "扣费合计": fee_total,
        "理论到账": expected,
        "实际到账": actual,
        "差异": diff,
        "本次回款": new_amount,
        "回款前已入账": paid,
        "回款后已入账": after_paid,
        "回款后未入账": _round_money(actual - after_paid),
        "计入利润": "否（平台回款是订单收入的现金回款，不重复计入收入）",
        "扣费归属": "平台结算单仅用于对账；平台佣金/技术服务费/其他扣款不会自动写入订单，也不会自动进入月度经营.佣金手续费",
        "利润口径提示": PROFIT_CALIBER_NOTE,
    }
    if diff is not None and abs(diff) > 0.005:
        info["差异提示"] = f"结算单理论到账与实收差异 {diff}，请核对佣金/技术服务费/其他扣款"
    return info


def _purchase_paid(ctx, purchase_record_id):
    paid = 0.0
    for row in ctx.rows("收支流水"):
        if _as_text(row.get("方向")) != "支出":
            continue
        if purchase_record_id in _link_ids(row.get("关联采购单")):
            n = _num(row.get("金额"))
            if n is not None:
                paid += n
    return _round_money(paid)


def _settlement_paid(ctx, settlement_record_id, exclude_record=None):
    paid = 0.0
    for row in ctx.rows("收支流水"):
        if exclude_record and str(row.get("_record_id")) == exclude_record:
            continue
        if _as_text(row.get("方向")) != "收入":
            continue
        if settlement_record_id in _link_ids(row.get("关联结算单")):
            n = _num(row.get("金额"))
            if n is not None:
                paid += n
    return _round_money(paid)


# ---------------------------------------------------------------------------
# 记
# ---------------------------------------------------------------------------

def _dup_key_row(row):
    amount = _num(row.get("金额"))
    return (
        _date_text(row.get("日期")),
        _as_text(row.get("摘要")),
        _as_text(row.get("方向")),
        _round_money(amount) if amount is not None else None,
        tuple(sorted(_link_ids(row.get("资金账户")))),
    )


def _dup_key_merged(merged):
    return (
        merged.get("日期") or "",
        merged.get("摘要") or "",
        merged.get("方向") or "",
        _round_money(merged["金额"]),
        tuple(sorted(_link_ids(merged.get("资金账户")))),
    )


def _duplicate_candidates(ctx, merged, exclude_record=None):
    key = _dup_key_merged(merged)
    out = []
    for row in ctx.rows("收支流水"):
        if exclude_record and str(row.get("_record_id")) == exclude_record:
            continue
        if _dup_key_row(row) == key:
            out.append(row)
    out.sort(key=lambda r: str(r.get("_record_id")))
    return out


def _parse_other_tx_token(value):
    if not isinstance(value, dict):
        raise ValueError(
            '确为另笔 必须是对象 {"候选记录号":["rec..."],"当前条数":N}；'
            "请按默认拒绝提示原样填写后重新预演"
        )
    if set(value) != {"候选记录号", "当前条数"}:
        raise ValueError("确为另笔 只接受 候选记录号 与 当前条数 两项")
    ids = value.get("候选记录号")
    count = value.get("当前条数")
    if not isinstance(ids, list) or any(
        not isinstance(x, str) or not x.strip() for x in ids
    ):
        raise ValueError("确为另笔.候选记录号 必须是记录号字符串列表")
    ids = [x.strip() for x in ids]
    if len(ids) != len(set(ids)):
        raise ValueError("确为另笔.候选记录号 不能重复")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("确为另笔.当前条数 必须是非负整数")
    return ids, count


def _apply_duplicate_guard(ctx, merged, exclude_record, data):
    dup_rows = _duplicate_candidates(ctx, merged, exclude_record)
    candidates = [str(r["_record_id"]) for r in dup_rows]
    count = len(candidates)
    info = {"候选记录号": candidates, "当前条数": count, "另笔确认": False}
    has_override = "确为另笔" in data
    if has_override:
        ids, claimed_count = _parse_other_tx_token(data["确为另笔"])
        if not candidates:
            raise ValueError("当前没有同笔候选，不需要 确为另笔；请去掉该参数重新预演")
        if claimed_count != count or sorted(ids) != candidates:
            raise ValueError(
                f"同笔候选已变化（当前候选记录号：{'、'.join(candidates)}；"
                f"当前条数：{count}），旧确认失效，请重新预演并确认新摘要"
            )
        info["另笔确认"] = True
        return info
    if candidates:
        token = json.dumps(
            {"候选记录号": candidates, "当前条数": count},
            ensure_ascii=False, separators=(",", ":"),
        )
        raise ValueError(
            f"发现同日同摘要同方向同账户同金额的已有流水"
            f"（候选记录号：{'、'.join(candidates)}；当前条数：{count}）。默认拒绝；"
            f"如确为另一笔，请在数据中加入「确为另笔」：{token}，重新预演并确认新摘要；"
            "候选或当前条数变化后旧确认立即失效"
        )
    return info


RECORD_ALLOWED = set(FLOW_EDITABLE) | {"垫付人", "确为另笔"}
RECORD_ALIASES = {
    "账户": "资金账户",
    "垫付": "垫付人",
    "单位": "往来单位",
    "供应商": "往来单位",
    "系列": "所属系列",
}


def _plan_record(ctx, raw_data):
    data = _norm_keys(raw_data, RECORD_ALLOWED, RECORD_ALIASES, "记")

    summary = _norm_field(ctx, "摘要", data.get("摘要"))
    direction = _norm_field(ctx, "方向", data.get("方向", "支出"))
    date_str = _norm_field(ctx, "日期", data.get("日期", _today()))
    _assert_start_date(date_str, "日期")
    amount = _norm_field(ctx, "金额", data.get("金额"))
    if "分类" in data:
        category = _norm_field(ctx, "分类", data["分类"])
    else:
        category = None

    fields = {
        "摘要": summary,
        "日期": date_str,
        "方向": direction,
        "金额": amount,
    }
    if category is not None:
        fields["分类"] = category
    elif direction != "转账":
        raise ValueError(f"{direction}必须填写分类")

    for field in ("所属系列", "资金账户", "转入账户", "经手人", "分账对象",
                  "往来单位", "关联采购单", "关联结算单", "发票", "税率",
                  "发票类型", "备注"):
        if field not in data:
            continue
        value = _norm_field(ctx, field, data[field])
        if value is None or value == [] or value == "":
            if field == "资金账户":
                raise ValueError("资金账户必填")
            continue
        fields[field] = value

    if "资金账户" not in fields:
        raise ValueError("资金账户必填")
    if "转入账户" in fields and direction != "转账":
        raise ValueError("非转账不能填写转入账户")

    merged = dict(fields)
    if direction == "转账" and not merged.get("转入账户"):
        raise ValueError("转账必须填写转入账户")
    _cross_check_flow(merged)
    ctx.assert_month_open(date_str, "记账")
    dup_info = _apply_duplicate_guard(ctx, merged, None, data)

    advance_person = None
    if "垫付人" in data:
        if direction != "支出":
            raise ValueError("只有支出可以登记垫付")
        advance_person = ctx.resolve("成员", data["垫付人"], label="垫付人")

    steps = [{
        "动作": "新增",
        "表": "收支流水",
        "代号": "p1",
        "字段": fields,
    }]
    explanation = {
        "动作": "记",
        "表": "收支流水",
        "摘要": summary,
        "日期": date_str,
        "方向": direction,
        "金额": amount,
        "分类": category,
        "资金账户": ctx.link_names("资金账户", fields.get("资金账户")),
        "转入账户": ctx.link_names("资金账户", fields.get("转入账户")),
        "所属系列": fields.get("所属系列"),
        "经手人": ctx.link_names("成员", fields.get("经手人")),
        "往来单位": ctx.link_names("往来单位", fields.get("往来单位")),
        "发票": fields.get("发票"),
        "税率": fields.get("税率"),
        "发票类型": fields.get("发票类型"),
        "备注": _remark_display(fields.get("备注")),
        "防重核对": dup_info,
    }
    explanation.update(_flow_effect(merged))

    if "关联采购单" in fields:
        purchase = ctx.by_id("采购单", _link_ids(fields["关联采购单"])[0])
        explanation["采购付款"] = _purchase_context(ctx, purchase, amount)
    if "关联结算单" in fields:
        settlement = ctx.by_id("平台结算单", _link_ids(fields["关联结算单"])[0])
        explanation["平台回款核对"] = _settlement_context(ctx, settlement, amount)

    if advance_person is not None:
        adv_id = str(advance_person["_record_id"])
        adv_fields = {
            "事由": summary,
            "垫付日期": date_str,
            "垫付人": [adv_id],
            "状态": "未还",
            "关联流水": ["@p1"],
        }
        steps.append({
            "动作": "新增",
            "表": "报销垫付",
            "代号": "p2",
            "字段": adv_fields,
        })
        explanation["垫付"] = {
            "垫付人": _as_text(advance_person.get("姓名")),
            "事由": summary,
            "垫付日期": date_str,
            "状态": "未还",
            "关联流水": "@p1",
            "说明": "已同时生成报销垫付（未还）；还款只改报销单状态，不重复记流水",
        }

    return {"说明": explanation, "操作": steps, "需过账": False}


# ---------------------------------------------------------------------------
# 改 / 删
# ---------------------------------------------------------------------------

def _flow_snapshot(row):
    snap = {}
    for field in FLOW_EDITABLE:
        if field == "备注":
            continue
        snap[field] = _row_value(row, field)
    return snap


def _load_flow_for_change(ctx, row_id):
    if not isinstance(row_id, str) or not row_id.strip():
        raise ValueError("记录 必须提供精确 record_id")
    rid = row_id.strip()
    row = ctx.by_id("收支流水", rid)
    if not row:
        raise ValueError(f"找不到收支流水记录：{rid}")
    return rid, row


def _is_history_flow(row):
    summary = _as_text(row.get("摘要"))
    note = _as_text(row.get("备注"))
    return (
        "【历史支出】" in summary
        or note.startswith("历史支出")
        or "历史支出｜" in note
        or "历史支出|" in note
    )


def _plan_edit(ctx, raw_data):
    allowed = set(FLOW_EDITABLE) | {"表", "记录", "确为另笔"}
    data = _norm_keys(raw_data, allowed, RECORD_ALIASES, "改")
    if "表" in data and data["表"] != "收支流水":
        raise ValueError("改 只支持 表=收支流水；报销垫付还款请用 还")
    if "记录" not in data:
        raise ValueError("改 必须提供精确 record_id（记录）")
    rid, row = _load_flow_for_change(ctx, data["记录"])
    changed_fields = [f for f in data if f not in ("表", "记录", "确为另笔")]
    if not changed_fields:
        raise ValueError("改 至少提供一个要修改的业务字段")
    if _is_history_flow(row):
        raise ValueError("历史导入流水禁止修改")
    refs = ctx.advance_refs().get(rid)
    if refs:
        labels = "、".join(
            f"{_as_text(r.get('报销编号')) or r.get('_record_id')}（{_as_text(r.get('状态')) or '未知'}）"
            for r in refs
        )
        raise ValueError(f"该流水已被报销垫付引用：{labels}，禁止修改，避免改价绕过已还")

    old_date = _row_value(row, "日期")
    if not old_date:
        raise ValueError("原记录日期为空，无法确认结账状态，拒绝修改")
    _assert_start_date(old_date, "原业务日期")
    ctx.assert_month_open(old_date, "修改流水")

    existing = {field: _row_value(row, field) for field in FLOW_EDITABLE}
    patch = {}
    for field in changed_fields:
        if field in SELECT_FIELDS and (
            data[field] is None
            or (isinstance(data[field], str) and not data[field].strip())
        ):
            raise ValueError(
                f"暂不支持清空单选字段：{field}（飞书清空行为未验证，不写猜测值；"
                "请改为有效选项或保留原值）"
            )
        new_val = _norm_field(ctx, field, data[field])
        patch[field] = new_val

    merged = dict(existing)
    for field, value in patch.items():
        merged[field] = value
    _cross_check_flow(merged)
    _assert_start_date(merged["日期"], "业务日期")
    ctx.assert_month_open(merged["日期"], "修改流水")
    dup_info = _apply_duplicate_guard(ctx, merged, rid, data)

    actual_changes = {}
    for field, value in patch.items():
        old_val = existing.get(field)
        if field in FLOW_LINKS:
            same = _link_ids(old_val) == _link_ids(value)
        elif field == "金额":
            same = old_val is not None and value is not None and abs(old_val - value) < 0.005
        else:
            same = (old_val or None) == (value or None)
        if not same:
            actual_changes[field] = value
    if not actual_changes:
        raise ValueError("修改内容与原值相同，无需修改")

    # 关联结算单的流水改金额/方向后不得超出入账
    settlement_ids = _link_ids(merged.get("关联结算单"))
    if settlement_ids:
        settlement = ctx.by_id("平台结算单", settlement_ids[0])
        if settlement:
            actual = _num(settlement.get("实际到账"))
            if actual is None:
                raise ValueError("关联结算单缺少实际到账，无法核对修改")
            paid_other = _settlement_paid(ctx, settlement_ids[0], exclude_record=rid)
            if paid_other + merged["金额"] > actual + 0.005:
                raise ValueError("修改后平台回款将超过结算单实际到账，拒绝修改")

    # 关联清空已规范化为 []，单选项清空已在上方显式拒绝；仅备注可为 None。
    step_fields = {
        field: ("" if value is None else value)
        for field, value in actual_changes.items()
    }
    raw_old = {field: row.get(field) for field in actual_changes}
    step = {
        "动作": "修改",
        "表": "收支流水",
        "记录": rid,
        "字段": step_fields,
        "原值": raw_old,
    }
    before = {}
    after = {}
    for field in actual_changes:
        before[field] = _display_value(ctx, field, existing.get(field))
        after[field] = _display_value(ctx, field, actual_changes[field])
    old_note = _as_text(row.get("备注"))
    new_note = _as_text(merged.get("备注"))
    explanation = {
        "动作": "改",
        "表": "收支流水",
        "记录": rid,
        "变更字段": list(actual_changes.keys()),
        "改前": before,
        "改后": after,
        "备注状态": {
            "改前有内容": bool(old_note),
            "改后有内容": bool(new_note),
            "已变更": old_note != new_note,
        },
        "防重核对": dup_info,
        "影响": [],
    }
    if _link_ids(existing.get("关联采购单")):
        explanation["影响"].append("该流水关联采购单，改后将重算采购单.已付金额/应付金额/付款状态")
    if _link_ids(existing.get("关联结算单")):
        explanation["影响"].append("该流水关联平台结算单，改后将重算结算单.已入账金额/未入账")
    explanation["现金与利润影响"] = _flow_effect(merged)
    return {"说明": explanation, "操作": [step], "需过账": False}


def _plan_delete(ctx, raw_data):
    data = _norm_keys(raw_data, {"表", "记录"}, {}, "删")
    if "表" in data and data["表"] != "收支流水":
        raise ValueError("删 只支持 表=收支流水")
    if "记录" not in data:
        raise ValueError("删 必须提供精确 record_id（记录）")
    rid, row = _load_flow_for_change(ctx, data["记录"])
    if _is_history_flow(row):
        raise ValueError("历史导入流水禁止删除")
    refs = ctx.advance_refs().get(rid)
    if refs:
        labels = "、".join(
            f"{_as_text(r.get('报销编号')) or r.get('_record_id')}（{_as_text(r.get('状态')) or '未知'}）"
            for r in refs
        )
        raise ValueError(f"该流水已被报销垫付引用：{labels}，禁止删除，避免破坏已还记录")
    old_date = _row_value(row, "日期")
    if not old_date:
        raise ValueError("原记录日期为空，无法确认结账状态，拒绝删除")
    _assert_start_date(old_date, "原业务日期")
    ctx.assert_month_open(old_date, "删除流水")
    if _link_ids(row.get("关联采购单")):
        raise ValueError("该流水关联采购单，删除会破坏应付对账；请先修改解除关联")
    if _link_ids(row.get("关联结算单")):
        raise ValueError("该流水关联平台结算单，删除会破坏入账对账；请先修改解除关联")
    snapshot = _flow_snapshot(row)
    step = {
        "动作": "删除",
        "表": "收支流水",
        "记录": rid,
        "原值": snapshot,
    }
    explanation = {
        "动作": "删",
        "表": "收支流水",
        "记录": rid,
        "将删除": _display_snapshot(ctx, row),
        "影响": "删除后从收支流水、资金账户余额和相关汇总中扣除；入口需另加 --yes",
    }
    return {"说明": explanation, "操作": [step], "需过账": False}


def _display_value(ctx, field, value):
    if field in FLOW_LINKS:
        ids = _link_ids(value)
        names = ctx.link_names(FLOW_LINKS[field], ids)
        return {"记录": ids, "名称": names}
    if field == "金额":
        return _num(value) if value is not None else None
    if field == "日期":
        return _date_text(value)
    if field == "备注":
        return _remark_display(value)
    text = _as_text(value)
    return text


def _display_snapshot(ctx, row):
    out = {}
    for field in ("摘要", "日期", "方向", "金额", "分类", "所属系列",
                  "资金账户", "转入账户", "经手人", "往来单位",
                  "关联采购单", "关联结算单", "发票", "税率", "发票类型", "备注"):
        out[field] = _display_value(ctx, field, row.get(field))
    return out


# ---------------------------------------------------------------------------
# 还
# ---------------------------------------------------------------------------

REPAY_ALLOWED = {"报销", "还款日期", "还款金额"}
REPAY_ALIASES = {
    "报销单": "报销",
    "记录": "报销",
    "报销编号": "报销",
}


def _plan_repay(ctx, raw_data):
    data = _norm_keys(raw_data, REPAY_ALLOWED, REPAY_ALIASES, "还")
    if "报销" not in data:
        raise ValueError("还 必须提供 报销（报销单记录 ID / 报销编号 / 事由）")
    adv = ctx.resolve("报销垫付", data["报销"], label="报销垫付")
    adv_id = str(adv["_record_id"])
    status = _as_text(adv.get("状态"))
    if status == "已还":
        raise ValueError(f"报销单 {adv_id} 已是已还，不可重复还款，也不再写流水")
    if status and status != "未还":
        raise ValueError(f"报销单状态异常：{status!r}")
    date_str = _norm_field(ctx, "日期", data.get("还款日期", _today()))
    _assert_start_date(date_str, "还款日期")
    ctx.assert_month_open(date_str, "登记还款")
    if "还款金额" in data:
        amount = _amount(data["还款金额"], "还款金额")
    else:
        existing_amount = _num(adv.get("金额"))
        if existing_amount is None or existing_amount <= 0:
            linked = _link_ids(adv.get("关联流水"))
            total = 0.0
            found = False
            for rid in linked:
                flow = ctx.by_id("收支流水", rid)
                if flow is not None:
                    n = _num(flow.get("金额"))
                    if n is not None:
                        total += n
                        found = True
            if not found:
                raise ValueError("报销单未关联流水或无金额，请显式提供 还款金额")
            existing_amount = total
        amount = _round_money(existing_amount)
    step_fields = {
        "状态": "已还",
        "还款日期": date_str,
        "还款金额": amount,
    }
    step = {
        "动作": "修改",
        "表": "报销垫付",
        "记录": adv_id,
        "字段": step_fields,
        "原值": {
            "状态": adv.get("状态"),
            "还款日期": adv.get("还款日期"),
            "还款金额": adv.get("还款金额"),
        },
    }
    explanation = {
        "动作": "还",
        "表": "报销垫付",
        "记录": adv_id,
        "事由": _as_text(adv.get("事由")),
        "报销编号": _as_text(adv.get("报销编号")),
        "垫付人": ctx.link_names("成员", adv.get("垫付人")),
        "垫付日期": _date_text(adv.get("垫付日期")),
        "还款日期": date_str,
        "还款金额": amount,
        "改前": {"状态": status or "空", "还款日期": _date_text(adv.get("还款日期")), "还款金额": _num(adv.get("还款金额"))},
        "改后": {"状态": "已还", "还款日期": date_str, "还款金额": amount},
        "关联流水": ctx.link_names("收支流水", adv.get("关联流水")),
        "影响": "只更新报销垫付状态/还款日期/还款金额，不新增收支流水，避免重复计成本",
    }
    return {"说明": explanation, "操作": [step], "需过账": False}


# ---------------------------------------------------------------------------
# 期间与查询 / 报表辅助
# ---------------------------------------------------------------------------

def _period(data):
    if "月" in data:
        month = _check_month(data["月"])
    else:
        month = None
    all_flag = data.get("全部", False)
    if month and all_flag:
        raise ValueError("月 与 全部 不能同时为真")
    if all_flag:
        return None, True
    return (month or _today()[:7]), False


def _scope(data):
    """解析 日期/月/全部 三种互斥范围。"""
    if "全部" in data and not isinstance(data["全部"], bool):
        raise ValueError("全部 必须是 true/false")
    if "日期" in data:
        date_val = _check_date(data["日期"], "日期")
        if "月" in data:
            raise ValueError("日期 与 月 不能同时使用")
        if data.get("全部") is True:
            raise ValueError("日期 与 全部 不能同时为真")
        return {
            "kind": "day", "date": date_val, "month": date_val[:7],
            "all": False, "label": date_val,
        }
    month, all_flag = _period(data)
    if all_flag:
        return {"kind": "all", "date": None, "month": None, "all": True, "label": "全部"}
    return {"kind": "month", "date": None, "month": month, "all": False, "label": month}


def _row_profit_included(direction, category):
    if direction == "转账":
        return False
    return category not in PROFIT_EXCLUDED_CATS


def _flow_view(ctx, row):
    direction = _as_text(row.get("方向"))
    category = _as_text(row.get("分类"))
    amount = _num(row.get("金额"))
    return {
        "记录ID": str(row.get("_record_id")),
        "编号": _as_text(row.get("编号")),
        "摘要": _as_text(row.get("摘要")),
        "日期": _date_text(row.get("日期")),
        "方向": direction,
        "金额": _round_money(amount) if amount is not None else None,
        "分类": category,
        "所属系列": _as_text(row.get("所属系列")),
        "资金账户": ctx.link_names("资金账户", row.get("资金账户")),
        "转入账户": ctx.link_names("资金账户", row.get("转入账户")),
        "经手人": ctx.link_names("成员", row.get("经手人")),
        "往来单位": ctx.link_names("往来单位", row.get("往来单位")),
        "关联采购单": ctx.link_names("采购单", row.get("关联采购单")),
        "关联结算单": ctx.link_names("平台结算单", row.get("关联结算单")),
        "发票": _as_text(row.get("发票")),
        "税率": _as_text(row.get("税率")),
        "发票类型": _as_text(row.get("发票类型")),
        "备注": _remark_display(row.get("备注")),
        "历史导入": _is_history_flow(row),
        "计入利润": _row_profit_included(direction, category),
    }


def _plan_query(ctx, raw_data):
    allowed = {"日期", "月", "全部", "方向", "分类", "资金账户", "往来单位",
               "所属系列", "关键词"}
    aliases = {"账户": "资金账户", "单位": "往来单位", "系列": "所属系列"}
    data = _norm_keys(raw_data, allowed, aliases, "查")
    scope = _scope(data)
    month, all_flag = scope["month"], scope["all"]
    filters = {}
    if "方向" in data:
        filters["方向"] = _choice(data["方向"], DIRECTIONS, "方向")
    if "分类" in data:
        filters["分类"] = _choice(data["分类"], ALL_CATS, "分类")
    if "所属系列" in data:
        filters["所属系列"] = _choice(data["所属系列"], SERIES, "所属系列")
    account_id = None
    if "资金账户" in data:
        account = ctx.resolve("资金账户", data["资金账户"], label="资金账户")
        account_id = str(account["_record_id"])
        filters["资金账户"] = ctx.link_name("资金账户", account_id)
    partner_id = None
    if "往来单位" in data:
        partner = ctx.resolve("往来单位", data["往来单位"], label="往来单位")
        partner_id = str(partner["_record_id"])
        filters["往来单位"] = ctx.link_name("往来单位", partner_id)
    keyword = None
    if "关键词" in data:
        keyword = _text(data["关键词"], "关键词", maxlen=100, required=False)
        filters["关键词"] = keyword

    rows = []
    for row in ctx.rows("收支流水"):
        d = _date_text(row.get("日期"))
        if scope["kind"] == "day":
            if d != scope["date"]:
                continue
        elif not all_flag and d[:7] != month:
            continue
        if "方向" in filters and _as_text(row.get("方向")) != filters["方向"]:
            continue
        if "分类" in filters and _as_text(row.get("分类")) != filters["分类"]:
            continue
        if "所属系列" in filters and _as_text(row.get("所属系列")) != filters["所属系列"]:
            continue
        if account_id and account_id not in _link_ids(row.get("资金账户")) and account_id not in _link_ids(row.get("转入账户")):
            continue
        if partner_id and partner_id not in _link_ids(row.get("往来单位")):
            continue
        if keyword and keyword not in (
            _as_text(row.get("摘要")) + " " + _as_text(row.get("备注")) + " " + _as_text(row.get("分类"))
        ):
            continue
        rows.append(row)
    rows.sort(key=lambda r: (_date_text(r.get("日期")), str(r.get("_record_id"))))
    views = [_flow_view(ctx, r) for r in rows]
    income = _round_money(sum(v["金额"] or 0 for v in views if v["方向"] == "收入"))
    expense = _round_money(sum(v["金额"] or 0 for v in views if v["方向"] == "支出"))
    transfer = _round_money(sum(v["金额"] or 0 for v in views if v["方向"] == "转账"))
    profit_income = _round_money(sum(
        v["金额"] or 0 for v in views if v["方向"] == "收入" and v["计入利润"]))
    profit_expense = _round_money(sum(
        v["金额"] or 0 for v in views if v["方向"] == "支出" and v["计入利润"]))
    platform_receipt = _round_money(sum(
        v["金额"] or 0 for v in views
        if v["方向"] == "收入" and v["分类"] == "平台回款"))
    explanation = {
        "动作": "查",
        "范围": scope["label"],
        "筛选": filters,
        "条数": len(views),
        "现金": {
            "收入合计": income,
            "支出合计": expense,
            "转账合计": transfer,
            "现金净流入": _round_money(income - expense),
        },
        "利润口径收支": {
            "计入利润收入": profit_income,
            "计入利润支出": profit_expense,
            "净额": _round_money(profit_income - profit_expense),
            "平台回款": platform_receipt,
            "说明": "平台回款、投资款、利润分配、保证金、商品采购/包装辅料不计入利润",
        },
        "利润口径提示": PROFIT_CALIBER_NOTE,
        "记录": views,
    }
    return {"说明": explanation, "操作": [], "需过账": False}


# ---------------------------------------------------------------------------
# 报 / 提醒
# ---------------------------------------------------------------------------

MONTHLY_NUMERIC = (
    "销售目标", "毛利率目标", "推广预算", "结账后调整", "订单数", "销售件数",
    "销售净额", "商品成本", "毛利", "毛利率", "运费", "佣金手续费",
    "推广消耗", "推广直付", "置换成本", "贡献毛利", "贡献毛利率",
    "其他经营费用", "实际包装采购", "包装标准耗用", "包装差异", "库存损益",
    "其他收入", "经营净利润", "销售完成率", "推广费用率",
)

DAILY_NUMERIC = (
    "推广花费", "订单数", "销售件数", "销售额", "商品成本", "运费",
    "佣金手续费", "贡献毛利", "推广费用率", "ROI", "今日待发货",
)


def _monthly_view(row):
    if not row:
        return {}
    out = {
        "月份": _as_text(row.get("月份")),
        "结账状态": _as_text(row.get("结账状态")) or "空",
        "利润不完整": _as_text(row.get("利润不完整")) or "否",
        "结账说明": _as_text(row.get("结账说明")),
    }
    for field in MONTHLY_NUMERIC:
        n = _num(row.get(field))
        out[field] = _round_money(n) if n is not None else None
    return out


def _daily_view(row):
    if not row:
        return None
    out = {
        "日期": _date_text(row.get("日期")) or _as_text(row.get("日期")),
        "月份": _as_text(row.get("月份")),
        "订单已导入": _as_text(row.get("订单已导入")),
        "单号已回填": _as_text(row.get("单号已回填")),
        "已盘点": _as_text(row.get("已盘点")),
        "平台结算已核": _as_text(row.get("平台结算已核")),
        "差异说明": _as_text(row.get("差异说明")),
    }
    for field in DAILY_NUMERIC:
        n = _num(row.get(field))
        out[field] = _round_money(n) if n is not None else None
    return out


def _profit_risk_notes(monthly_view, settlement_views):
    """明确提示平台结算单不自动扣费、运费/佣金未记订单会虚增利润。"""
    notes = []
    settlements = settlement_views or []
    fee_total = _round_money(sum(
        (v.get("平台佣金") or 0) + (v.get("技术服务费") or 0) + (v.get("其他扣款") or 0)
        for v in settlements
    ))
    monthly = monthly_view if isinstance(monthly_view, dict) and monthly_view else None
    monthly_comm = monthly.get("佣金手续费") if monthly else None
    monthly_freight = monthly.get("运费") if monthly else None
    if fee_total > 0:
        if monthly is None:
            notes.append(
                f"平台结算单扣费合计 {fee_total} 仅用于对账，不会自动进入月度经营.佣金手续费；"
                "请确认订单.平台佣金/订单.支付手续费已记，否则利润偏高（不能视为已自动扣除）"
            )
        elif monthly_comm is None or monthly_comm <= 0:
            notes.append(
                f"平台结算单扣费合计 {fee_total}，但月度经营.佣金手续费为 {monthly_comm}；"
                "平台结算单只对账，不会自动扣费；请核对订单.平台佣金/订单.支付手续费，"
                "未记到订单会使利润偏高"
            )
        elif abs(monthly_comm - fee_total) > 0.005:
            notes.append(
                f"平台结算单扣费合计 {fee_total} 与月度经营.佣金手续费 {monthly_comm} 不一致；"
                "月度经营.佣金手续费只来自订单.平台佣金+订单.支付手续费，平台结算单仅用于对账，"
                "未记到订单的部分会漏扣使利润偏高（不会自动扣除）"
            )
    if monthly is not None and (monthly_freight is None or monthly_freight <= 0):
        notes.append(
            "月度经营.运费为 0（或缺失）；运费只来自订单.运费+退货运费分/100，"
            "未记到订单会漏扣运费使利润偏高，平台结算单不提供也不会自动补扣运费"
        )
    return notes


def _platform_summary(settlement_views, monthly_view):
    return {
        "条数": len(settlement_views),
        "平台应结订单金额": _sum_numeric(settlement_views, "平台应结订单金额"),
        "平台佣金": _sum_numeric(settlement_views, "平台佣金"),
        "技术服务费": _sum_numeric(settlement_views, "技术服务费"),
        "其他扣款": _sum_numeric(settlement_views, "其他扣款"),
        "实际到账": _sum_numeric(settlement_views, "实际到账"),
        "已入账金额": _sum_numeric(settlement_views, "已入账金额"),
        "未入账": _sum_numeric(settlement_views, "未入账"),
        "差异": _sum_numeric(settlement_views, "差异"),
        "口径说明": "平台结算单仅用于对账；其佣金/技术服务费不会自动进入订单，也不会自动进入月度经营.佣金手续费（该公式来自订单.平台佣金+订单.支付手续费）；未记到订单的佣金/手续费/运费会使利润偏高，不能视为已自动扣除。",
        "利润偏高风险": _profit_risk_notes(monthly_view, settlement_views),
        "明细": settlement_views,
    }


def _sum_numeric(items, field):
    total = 0.0
    seen = False
    for item in items:
        val = item.get(field) if isinstance(item, dict) else None
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            total += val
            seen = True
    return _round_money(total) if seen else None


def _settlement_view(ctx, row, flows):
    rid = str(row.get("_record_id"))
    paid = 0.0
    for flow in flows:
        if _as_text(flow.get("方向")) != "收入":
            continue
        if rid in _link_ids(flow.get("关联结算单")):
            n = _num(flow.get("金额"))
            if n is not None:
                paid += n
    paid = _round_money(paid)
    actual = _num(row.get("实际到账"))
    gross = _num(row.get("平台应结订单金额"))
    commission = _round_money(_num(row.get("平台佣金")) or 0)
    tech = _round_money(_num(row.get("技术服务费")) or 0)
    other = _round_money(_num(row.get("其他扣款")) or 0)
    fees = _round_money(commission + tech + other)
    expected = _round_money(gross - fees) if gross is not None else None
    diff = _round_money(actual - expected) if actual is not None and expected is not None else None
    unrecorded = _round_money(actual - paid) if actual is not None else None
    return {
        "记录ID": rid,
        "结算单名": ctx.link_name("平台结算单", rid),
        "周期": _as_text(row.get("周期")),
        "结算日": _date_text(row.get("结算日")),
        "平台应结订单金额": _round_money(gross) if gross is not None else None,
        "平台佣金": commission,
        "技术服务费": tech,
        "其他扣款": other,
        "扣费合计": fees,
        "理论到账": expected,
        "实际到账": _round_money(actual) if actual is not None else None,
        "差异": diff,
        "已入账金额": paid,
        "未入账": unrecorded,
    }


def _settlement_in_period(row, month):
    if not month:
        return True
    period = _as_text(row.get("周期"))
    day = _date_text(row.get("结算日"))
    return period.startswith(month) or day.startswith(month)


def _daily_summary(rows):
    flags = {
        "订单未导入": [d for d in rows if _as_text(d.get("订单已导入")) != "是"],
        "单号未回填": [d for d in rows if _as_text(d.get("单号已回填")) != "是"],
        "未盘点": [d for d in rows if _as_text(d.get("已盘点")) != "是"],
        "平台结算未核": [d for d in rows if _as_text(d.get("平台结算已核")) != "是"],
    }
    out = {"天数": len(rows)}
    for field in DAILY_NUMERIC:
        totals = 0.0
        seen = False
        for row in rows:
            n = _num(row.get(field))
            if n is not None:
                totals += n
                seen = True
        out[field + "合计"] = _round_money(totals) if seen else None
    out["待核对日"] = {
        k: sorted(_date_text(r.get("日期")) for r in v) for k, v in flags.items()
    }
    return out


def _flow_cash_summary(rows):
    income = expense = transfer = 0.0
    profit_income = profit_expense = 0.0
    platform_receipt = 0.0
    by_cat = {}
    for row in rows:
        direction = _as_text(row.get("方向"))
        category = _as_text(row.get("分类"))
        amount = _num(row.get("金额")) or 0.0
        bucket = by_cat.setdefault(category or "（未分类）", {"收入": 0.0, "支出": 0.0, "转账": 0.0})
        if direction in ("收入", "支出", "转账"):
            bucket[direction] += amount
        if direction == "收入":
            income += amount
            if category == "平台回款":
                platform_receipt += amount
            if _row_profit_included(direction, category):
                profit_income += amount
        elif direction == "支出":
            expense += amount
            if _row_profit_included(direction, category):
                profit_expense += amount
        elif direction == "转账":
            transfer += amount
    cats = {}
    for cat in sorted(by_cat):
        cats[cat] = {k: _round_money(v) for k, v in by_cat[cat].items()}
    return {
        "现金": {
            "收入合计": _round_money(income),
            "支出合计": _round_money(expense),
            "转账合计": _round_money(transfer),
            "现金净流入": _round_money(income - expense),
        },
        "利润口径收支": {
            "计入利润收入": _round_money(profit_income),
            "计入利润支出": _round_money(profit_expense),
            "净额": _round_money(profit_income - profit_expense),
            "平台回款": _round_money(platform_receipt),
            "说明": "平台回款仅作现金回款列示，计入利润=否，不与订单确认的收入重复计算；商品采购/包装辅料为存货，保证金/投资款/利润分配为往来权益",
        },
        "分类汇总": cats,
    }


def _missing_summary(missing_rows, month_views):
    pending_rows = 0
    pending_pieces = 0
    est_rows = 0
    est_pieces = 0
    for row in missing_rows:
        if _as_text(row.get("库存口径")) != "计入库存":
            continue
        if _as_text(row.get("发货状态")) == "已取消":
            continue
        status = _as_text(row.get("成本状态"))
        pieces = _num(row.get("件数")) or 0
        if status == "成本待补":
            pending_rows += 1
            pending_pieces += pieces
        elif status == "暂估":
            est_rows += 1
            est_pieces += pieces
    return {
        "成本待补行数": pending_rows,
        "成本待补件数": int(pending_pieces),
        "暂估行数": est_rows,
        "暂估件数": int(est_pieces),
        "月度经营利润不完整": sorted(
            m.get("月份", "") for m in month_views
            if m.get("利润不完整") == "是"
        ),
    }


def _missing_rows_for_month(all_rows, month):
    out = []
    for row in all_rows:
        m = _as_text(row.get("月份"))
        if not m:
            m = _date_text(row.get("支付时间"))[:7]
        if month is None or m == month:
            out.append(row)
    return out


def _build_reminders(ctx, month=None):
    flows = ctx.rows("收支流水")
    advances = ctx.rows("报销垫付")
    settlements = ctx.rows("平台结算单")
    purchases = ctx.rows("采购单")
    monthly = ctx.rows("月度经营")
    missing_rows = _missing_rows_for_month(ctx.rows("订单行"), month)

    unpaid_adv = []
    for row in advances:
        if _as_text(row.get("状态")) != "未还":
            continue
        amount = _num(row.get("金额"))
        unpaid_adv.append({
            "记录ID": str(row.get("_record_id")),
            "报销编号": _as_text(row.get("报销编号")),
            "事由": _as_text(row.get("事由")),
            "垫付人": ctx.link_names("成员", row.get("垫付人")),
            "垫付日期": _date_text(row.get("垫付日期")),
            "金额": _round_money(amount) if amount is not None else None,
            "关联流水": ctx.link_names("收支流水", row.get("关联流水")),
        })
    unpaid_total = _round_money(sum(x["金额"] or 0 for x in unpaid_adv))

    closing = []
    for row in sorted(monthly, key=lambda r: _as_text(r.get("月份"))):
        m = _as_text(row.get("月份"))
        if month and m != month:
            continue
        status = _as_text(row.get("结账状态"))
        if status != "已结账":
            closing.append({
                "月份": m,
                "结账状态": status or "空",
                "提示": "未结账可记账/改账；确认结账前请先核对缺价与包材差异",
            })

    monthly_map = {_as_text(r.get("月份")): r for r in monthly}
    missing_by_month = {}
    for row in missing_rows:
        if _as_text(row.get("库存口径")) != "计入库存":
            continue
        if _as_text(row.get("发货状态")) == "已取消":
            continue
        status = _as_text(row.get("成本状态"))
        if status not in ("成本待补", "暂估"):
            continue
        m = _as_text(row.get("月份")) or _date_text(row.get("支付时间"))[:7]
        if not m or (month and m != month):
            continue
        item = missing_by_month.setdefault(m, {
            "月份": m,
            "月度经营利润不完整": _as_text((monthly_map.get(m) or {}).get("利润不完整")) or "否",
            "成本待补行数": 0,
            "成本待补件数": 0,
            "暂估行数": 0,
            "暂估件数": 0,
        })
        pieces = _num(row.get("件数")) or 0
        if status == "成本待补":
            item["成本待补行数"] += 1
            item["成本待补件数"] += int(pieces)
        else:
            item["暂估行数"] += 1
            item["暂估件数"] += int(pieces)
    for m, row in monthly_map.items():
        if month and m != month:
            continue
        if _as_text(row.get("利润不完整")) == "是" and m not in missing_by_month:
            missing_by_month[m] = {
                "月份": m,
                "月度经营利润不完整": "是",
                "成本待补行数": 0,
                "成本待补件数": 0,
                "暂估行数": 0,
                "暂估件数": 0,
                "提示": "月度经营公式标记利润不完整（含历史成本为空等）",
            }
    missing_list = [missing_by_month[m] for m in sorted(missing_by_month)]

    settlement_issues = []
    for row in settlements:
        if not _settlement_in_period(row, month):
            continue
        view = _settlement_view(ctx, row, flows)
        diff = view["差异"]
        unrec = view["未入账"]
        if view["实际到账"] is None or (diff is not None and abs(diff) > 0.005) or (
            unrec is not None and abs(unrec) > 0.005
        ):
            reason = []
            if view["实际到账"] is None:
                reason.append("缺少实际到账")
            if diff is not None and abs(diff) > 0.005:
                reason.append(f"理论到账与实收差异 {diff}")
            if unrec is not None and abs(unrec) > 0.005:
                reason.append(f"未入账 {unrec}")
            settlement_issues.append({
                "记录ID": view["记录ID"],
                "结算单名": view["结算单名"],
                "周期": view["周期"],
                "平台佣金": view["平台佣金"],
                "技术服务费": view["技术服务费"],
                "其他扣款": view["其他扣款"],
                "扣费合计": view["扣费合计"],
                "平台应结订单金额": view["平台应结订单金额"],
                "理论到账": view["理论到账"],
                "实际到账": view["实际到账"],
                "已入账金额": view["已入账金额"],
                "差异": diff,
                "未入账": unrec,
                "提示": "；".join(reason),
            })

    purchase_unpaid = []
    purchase_unarrived = []
    for row in purchases:
        rec = str(row.get("_record_id"))
        paid = _purchase_paid(ctx, rec)
        total = _num(row.get("采购金额"))
        payable = _round_money(total - paid) if total is not None else _num(row.get("应付金额"))
        if paid <= 0:
            pay_status = "未付"
        elif payable is not None and payable <= 0:
            pay_status = "已付清"
        else:
            pay_status = "部分付款"
        base = {
            "记录ID": rec,
            "采购单名": ctx.link_name("采购单", rec),
            "供应商": ctx.link_names("往来单位", row.get("供应商")),
            "采购金额": _round_money(total) if total is not None else None,
            "已付金额": paid,
            "应付金额": _round_money(payable) if payable is not None else None,
            "付款状态": pay_status,
            "到货状态": _as_text(row.get("到货状态")),
        }
        if pay_status != "已付清" and (payable is None or payable > 0):
            purchase_unpaid.append(base)
        if _as_text(row.get("到货状态")) in ("未到货", "部分到货"):
            purchase_unarrived.append(base)

    pending_invoice = []
    for row in flows:
        if _as_text(row.get("发票")) != "待开":
            continue
        d = _date_text(row.get("日期"))
        if month and d[:7] != month:
            continue
        amount = _num(row.get("金额"))
        pending_invoice.append({
            "记录ID": str(row.get("_record_id")),
            "日期": d,
            "摘要": _as_text(row.get("摘要")),
            "金额": _round_money(amount) if amount is not None else None,
            "方向": _as_text(row.get("方向")),
            "往来单位": ctx.link_names("往来单位", row.get("往来单位")),
        })

    profit_risks = []
    for m in sorted(monthly_map):
        if month and m != month:
            continue
        settlement_views = [
            _settlement_view(ctx, r, flows)
            for r in settlements if _settlement_in_period(r, m)
        ]
        notes = _profit_risk_notes(_monthly_view(monthly_map.get(m)), settlement_views)
        if notes:
            profit_risks.append({"月份": m, "提示": notes})

    hints = []
    if unpaid_adv:
        hints.append(f"未还垫付 {len(unpaid_adv)} 笔，合计 {unpaid_total}")
    if closing:
        hints.append(f"未结账/结账状态为空月份 {len(closing)} 个")
    if missing_list:
        hints.append(f"存在缺价/暂估或利润不完整月份 {len(missing_list)} 个")
    if settlement_issues:
        hints.append(f"平台结算差异/未入账 {len(settlement_issues)} 单")
    if profit_risks:
        hints.append(f"利润口径风险月份 {len(profit_risks)} 个（平台结算单不自动扣费/运费佣金可能漏扣）")
    if purchase_unpaid:
        hints.append(f"采购未付清 {len(purchase_unpaid)} 单")
    if purchase_unarrived:
        hints.append(f"采购未到齐 {len(purchase_unarrived)} 单")
    if pending_invoice:
        hints.append(f"待开发票流水 {len(pending_invoice)} 笔")
    if not hints:
        hints.append("暂无待处理提醒")

    return {
        "未还垫付": unpaid_adv,
        "未还垫付合计": unpaid_total,
        "结账状态": closing,
        "缺价": missing_list,
        "平台结算异常": settlement_issues,
        "利润口径提示": PROFIT_CALIBER_NOTE,
        "利润口径风险": profit_risks,
        "采购未结清": purchase_unpaid,
        "采购未到齐": purchase_unarrived,
        "待开发票": pending_invoice,
        "提示": hints,
    }


def _undated_summary(ctx, rows):
    cash = _flow_cash_summary(rows)
    ordered = sorted(rows, key=lambda r: str(r.get("_record_id")))
    return {
        "笔数": len(rows),
        "现金": cash["现金"],
        "利润口径收支": cash["利润口径收支"],
        "分类汇总": cash["分类汇总"],
        "明细": [_flow_view(ctx, row) for row in ordered],
        "说明": (
            f"无日期或日期无法识别流水 {len(rows)} 笔，未虚构月份；"
            "报 --全部 时并入全部现金与利润口径汇总，与 查 --全部 一致"
        ),
    }


def _undated_notice(summary, period_word):
    cash = summary["现金"]
    return {
        "笔数": summary["笔数"],
        "现金": cash,
        "利润口径收支": summary["利润口径收支"],
        "说明": (
            f"无日期或日期无法识别流水 {summary['笔数']} 笔"
            f"（现金收入 {cash['收入合计']}、现金支出 {cash['支出合计']}、"
            f"现金转账 {cash['转账合计']}）未计入{period_word}；"
            "完整明细见 报 --全部 的「日期待核」"
        ),
    }


def _plan_report(ctx, raw_data):
    data = _norm_keys(raw_data, {"日期", "月", "全部"}, {}, "报")
    scope = _scope(data)
    monthly_rows = ctx.rows("月度经营")
    daily_rows = ctx.rows("日经营")
    flow_rows = ctx.rows("收支流水")
    settlement_rows = ctx.rows("平台结算单")
    order_line_rows = ctx.rows("订单行")

    monthly_by_month = {}
    for row in monthly_rows:
        m = _as_text(row.get("月份"))
        if m:
            monthly_by_month.setdefault(m, row)

    undated_rows = _undated_flows(flow_rows)
    undated_detail = _undated_summary(ctx, undated_rows)

    if scope["kind"] == "day":
        date_str = scope["date"]
        month_num = scope["month"]
        m_row = monthly_by_month.get(month_num)
        monthly_view = _monthly_view(m_row) if m_row else {}
        day_row = next(
            (r for r in daily_rows if _date_text(r.get("日期")) == date_str), None)
        daily_view = _daily_view(day_row) or {
            "日期": date_str, "月份": month_num, "说明": "日经营无该日记录"}
        flow_day = [r for r in flow_rows if _date_text(r.get("日期")) == date_str]
        settlement_day = [
            r for r in settlement_rows if _date_text(r.get("结算日")) == date_str]
        settlement_views = [
            _settlement_view(ctx, r, flow_rows) for r in settlement_day]
        missing_day = [
            r for r in order_line_rows
            if _date_text(r.get("支付时间")) == date_str]
        monthly_list = [monthly_view] if monthly_view else []
        explanation = {
            "动作": "报",
            "范围": date_str,
            "类型": "日报",
            "日经营": daily_view,
            **_flow_cash_summary(flow_day),
            "日期待核未计入": _undated_notice(undated_detail, "当日"),
            "平台结算": _platform_summary(
                settlement_views, monthly_view if monthly_view else None),
            "缺价": _missing_summary(missing_day, monthly_list),
            "利润口径提示": PROFIT_CALIBER_NOTE,
            "提醒": _build_reminders(ctx, month_num),
        }
        return {"说明": explanation, "操作": [], "需过账": False}

    month, all_flag = scope["month"], scope["all"]
    if all_flag:
        months = set(monthly_by_month)
        for row in daily_rows:
            d = _valid_date_text(row.get("日期"))
            if d:
                months.add(d[:7])
        for row in flow_rows:
            d = _valid_date_text(row.get("日期"))
            if d:
                months.add(d[:7])
        month_list = sorted(months)
        scope_label = "全部"
    else:
        month_list = [month]
        scope_label = month

    details = []
    for m in month_list:
        m_row = monthly_by_month.get(m)
        monthly_view = _monthly_view(m_row)
        if not monthly_view:
            monthly_view = {"月份": m, "结账状态": "无月度经营行", "利润不完整": "未知"}
        status = _as_text((m_row or {}).get("结账状态"))
        if status == "已结账":
            closing_hint = "已结账：禁止修改该月流水/报销状态写入"
        elif status == "未结账":
            closing_hint = "未结账：可记账/改账，结账前核对缺价和包材差异"
        else:
            closing_hint = "结账状态为空：尚未结账，可记账，建议核对后维护结账状态"
        daily_m = [r for r in daily_rows if _valid_date_text(r.get("日期"))[:7] == m]
        flow_m = [r for r in flow_rows if _valid_date_text(r.get("日期"))[:7] == m]
        settlement_m = [r for r in settlement_rows if _settlement_in_period(r, m)]
        settlement_views = [_settlement_view(ctx, r, flow_rows) for r in settlement_m]
        missing_m = _missing_rows_for_month(order_line_rows, m)
        monthly_list = [monthly_view]
        details.append({
            "月份": m,
            "结账状态": status or "空",
            "结账提示": closing_hint,
            "月度经营": monthly_view,
            "日账": _daily_summary(daily_m),
            **_flow_cash_summary(flow_m),
            "日期待核未计入": _undated_notice(undated_detail, "本月"),
            "平台结算": _platform_summary(settlement_views, monthly_view),
            "缺价": _missing_summary(missing_m, monthly_list),
            "利润口径提示": PROFIT_CALIBER_NOTE,
        })

    # 汇总；报 --全部 时把无日期流水并入全部口径，不虚构月份，与 查 --全部 一致。
    totals = {
        "现金收入合计": _round_money(sum(d["现金"]["收入合计"] for d in details)),
        "现金支出合计": _round_money(sum(d["现金"]["支出合计"] for d in details)),
        "现金净流入": _round_money(sum(d["现金"]["现金净流入"] for d in details)),
        "转账合计": _round_money(sum(d["现金"]["转账合计"] for d in details)),
        "计入利润收入": _round_money(sum(d["利润口径收支"]["计入利润收入"] for d in details)),
        "计入利润支出": _round_money(sum(d["利润口径收支"]["计入利润支出"] for d in details)),
        "平台回款（仅现金，不计利润收入）": _round_money(sum(d["利润口径收支"]["平台回款"] for d in details)),
        "说明": "现金与利润分开列示：现金按收支流水方向汇总；利润看利润口径收支与月度经营公式（毛利/贡献毛利/经营净利润）。平台回款不重复计入收入。",
        "利润口径提示": PROFIT_CALIBER_NOTE,
    }
    if all_flag:
        uc = undated_detail["现金"]
        up = undated_detail["利润口径收支"]
        totals["现金收入合计"] = _round_money(totals["现金收入合计"] + uc["收入合计"])
        totals["现金支出合计"] = _round_money(totals["现金支出合计"] + uc["支出合计"])
        totals["现金净流入"] = _round_money(totals["现金净流入"] + uc["现金净流入"])
        totals["转账合计"] = _round_money(totals["转账合计"] + uc["转账合计"])
        totals["计入利润收入"] = _round_money(totals["计入利润收入"] + up["计入利润收入"])
        totals["计入利润支出"] = _round_money(totals["计入利润支出"] + up["计入利润支出"])
        totals["平台回款（仅现金，不计利润收入）"] = _round_money(
            totals["平台回款（仅现金，不计利润收入）"] + up["平台回款"])
        totals["说明"] += (
            " 全部口径已并入「日期待核」无日期/日期无法识别流水"
            f"（{undated_detail['笔数']} 笔），与 查 --全部 一致；月份明细不含这些流水。"
        )
    explanation = {
        "动作": "报",
        "范围": scope_label,
        "口径": totals,
        "利润口径提示": PROFIT_CALIBER_NOTE,
        "月份明细": details,
        "提醒": _build_reminders(ctx, None if all_flag else month),
    }
    if all_flag:
        explanation["日期待核"] = undated_detail
    else:
        explanation["日期待核未计入"] = _undated_notice(undated_detail, "本月")
    return {"说明": explanation, "操作": [], "需过账": False}


def _plan_remind(ctx, raw_data):
    data = _norm_keys(raw_data, {"月"}, {}, "提醒")
    month = _check_month(data["月"]) if "月" in data else None
    result = _build_reminders(ctx, month)
    result = {"动作": "提醒", "范围": month or "全部", **result}
    return {"说明": result, "操作": [], "需过账": False}


# ---------------------------------------------------------------------------
# 资料
# ---------------------------------------------------------------------------

LOOKUP_CATEGORIES = {
    "商品": ("商品", None),
    "仓库": ("仓库", None),
    "成员": ("成员", None),
    "资金账户": ("资金账户", None),
    "供应商": ("往来单位", "类型==供应商"),
    "往来单位": ("往来单位", None),
    "采购单": ("采购单", None),
    "平台结算单": ("平台结算单", None),
    "报销垫付": ("报销垫付", None),
}

CATEGORY_ALIASES = {
    "规格": "商品",
    "账户": "资金账户",
    "人员": "成员",
    "往来": "往来单位",
}

LOOKUP_FIELDS = {
    "商品": ["规格ID", "商品ID", "商品名", "款名", "尺寸", "系列", "规格档次",
             "标价", "标准大货成本", "状态", "当前成本", "批次库存件数", "主供应商"],
    "仓库": ["仓库名", "类型", "状态"],
    "成员": ["姓名", "角色", "状态"],
    "资金账户": ["账户名", "类型", "状态", "期初余额", "期初日期", "消耗口径", "当前余额"],
    "往来单位": ["名称", "类型"],
    "采购单": ["采购单名", "名称", "下单日期", "供应商", "采购金额", "应付金额",
               "已付金额", "付款状态", "到货状态"],
    "平台结算单": ["结算单名", "周期", "结算日", "平台应结订单金额", "平台佣金",
                   "技术服务费", "其他扣款", "实际到账", "扣费合计", "理论到账",
                   "差异", "已入账金额", "未入账"],
    "报销垫付": ["事由", "报销编号", "垫付日期", "垫付人", "关联流水", "状态",
                 "还款日期", "还款金额", "金额"],
}

LOOKUP_LINKS = {
    "商品": {"主供应商": "往来单位"},
    "采购单": {"供应商": "往来单位"},
    "报销垫付": {"垫付人": "成员", "关联流水": "收支流水"},
}


def _data_entry(ctx, table, row):
    rec = str(row.get("_record_id"))
    out = {"记录ID": rec}
    link_map = LOOKUP_LINKS.get(table, {})
    for field in LOOKUP_FIELDS[table]:
        raw = row.get(field)
        if field in link_map:
            out[field] = ctx.link_names(link_map[field], raw)
        elif field in ("标价", "标准大货成本", "当前成本", "批次库存件数",
                       "期初余额", "当前余额", "采购金额", "应付金额", "已付金额", "平台应结订单金额",
                       "平台佣金", "技术服务费", "其他扣款", "实际到账",
                       "扣费合计", "理论到账", "差异", "已入账金额", "未入账",
                       "还款金额", "金额"):
            n = _num(raw)
            out[field] = _round_money(n) if n is not None else None
        elif field in ("下单日期", "结算日", "垫付日期", "还款日期", "期初日期"):
            out[field] = _date_text(raw)
        else:
            out[field] = _as_text(raw)
    return out


def _plan_lookup(ctx, raw_data):
    data = _norm_keys(raw_data, {"类别", "关键词"}, {"表": "类别"}, "资料")
    keyword = None
    if "关键词" in data:
        keyword = _text(data["关键词"], "关键词", maxlen=100, required=True)
    if "类别" in data:
        raw_cat = data["类别"]
        if not isinstance(raw_cat, str):
            raise ValueError("类别 必须是文本")
        cat = CATEGORY_ALIASES.get(raw_cat.strip(), raw_cat.strip())
        if cat not in LOOKUP_CATEGORIES:
            raise ValueError(
                f"资料不支持类别：{raw_cat}；可选：{'、'.join(LOOKUP_CATEGORIES)}")
        cats = [cat]
    else:
        cats = list(LOOKUP_CATEGORIES)

    def collect(cat):
        table, condition = LOOKUP_CATEGORIES[cat]
        entries = []
        for row in ctx.rows(table):
            if condition == "类型==供应商" and _as_text(row.get("类型")) != "供应商":
                continue
            entry = _data_entry(ctx, table, row)
            if keyword:
                hay = " ".join(
                    "" if v is None else (
                        " ".join(str(x) for x in v) if isinstance(v, list) else str(v)
                    )
                    for v in entry.values()
                )
                if keyword not in hay:
                    continue
            entries.append(entry)
        return entries

    if len(cats) == 1:
        cat = cats[0]
        entries = collect(cat)
        explanation = {
            "动作": "资料",
            "类别": cat,
            "关键词": keyword,
            "条数": len(entries),
            "条目": entries,
            "说明": "只读对照资料；已排除电话/微信/地址/买家/飞书账号等敏感字段",
        }
        if cat == "平台结算单":
            explanation["利润口径提示"] = PROFIT_CALIBER_NOTE
    else:
        grouped = {}
        for cat in cats:
            entries = collect(cat)
            grouped[cat] = {"条数": len(entries), "条目": entries}
        explanation = {
            "动作": "资料",
            "类别": "全部",
            "关键词": keyword,
            "资料": grouped,
            "说明": "只读对照资料；已排除电话/微信/地址/买家/飞书账号等敏感字段",
        }
    return {"说明": explanation, "操作": [], "需过账": False}


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def plan(client, action, data):
    if action not in ACTIONS:
        raise ValueError(f"不支持的动作：{action!r}；可选：{'、'.join(sorted(ACTIONS))}")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("数据必须是中文键 JSON 对象")
    ctx = _Ctx(client)
    if action == "记":
        return _plan_record(ctx, data)
    if action == "查":
        return _plan_query(ctx, data)
    if action == "改":
        return _plan_edit(ctx, data)
    if action == "删":
        return _plan_delete(ctx, data)
    if action == "还":
        return _plan_repay(ctx, data)
    if action == "报":
        return _plan_report(ctx, data)
    if action == "提醒":
        return _plan_remind(ctx, data)
    return _plan_lookup(ctx, data)


__all__ = ["ACTIONS", "plan"]
