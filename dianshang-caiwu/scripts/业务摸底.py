#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务摸底只读评估引擎：首次分组、日常按动作/线索、复查自审。

接口：
  assess(client, action, data=None) -> {提问, 提醒, 阻断, 利润完整性}
CLI：
  python3 -IB scripts/业务摸底.py 首次|日常|复查 [--动作 动作名] [--数据 -]

默认只读：不创建、修改、删除任何账本记录，不改算法、配置、历史或其他设置，
不外发消息。读取失败时相关写入/预演失败关闭；只读与业务无关结果尽量保留。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

TOPICS = ("采购", "库存", "包材", "物流", "售后", "平台", "营销", "费用", "分账", "其他")
TOPIC_ORDER = {topic: idx for idx, topic in enumerate(TOPICS)}
TOPIC_GROUPS = (
    ("采购", "库存", "包材"),
    ("物流", "售后"),
    ("平台", "营销"),
    ("费用", "分账"),
    ("其他",),
)
HANDLINGS = ("现有支持", "不适用", "待配置", "需开发", "待补资料")
STATUSES = ("待补充", "待另一人确认", "有分歧", "已确认")
UNSUPPORTED = frozenset({"待配置", "需开发", "待补资料"})
RESOLVED_HANDLINGS = frozenset({"现有支持", "不适用"})

# 只读动作：不因规则缺口阻断；成本预演属于写入前门禁，可阻断且不给摘要。
READ_ONLY_ACTIONS = frozenset({
    "查", "报", "提醒", "资料", "核结算", "经营对账", "检查",
    "成本对账", "月末核对", "首次", "复查",
})
QUERY_ACTIONS = frozenset({"查", "报", "提醒", "检查"})
QUERY_GAP_ACTIONS = frozenset({"报", "检查"})
NO_RECORD_GATE_ACTIONS = frozenset({"建成员", "建单位", "补商品", "新商品"})
# 解决资料/价格缺口的动作不因规则缺口被封死；仍保留原入口自己的校验。
PROBLEM_SOLVING_ACTIONS = frozenset({"补商品", "新商品", "补订单费用", "还", "期初"})
COST_ACTIONS = frozenset({"成本预演", "成本过账", "成本对账"})
COST_TOPICS = frozenset({"采购", "库存", "包材", "物流", "售后"})
PROFIT_TABLES = ("商品", "订单", "订单行", "库存成本流水", "平台结算单")

# 严格只读白名单字段：不含敏感字段、备注、凭证、快递单号、买家/联系人/账号等。
SAFE_FIELDS = {
    "包装成本标准": ("材料名", "单价", "是否默认", "单位"),
    "商品": ("标准大货成本", "单独包装成本", "标价", "状态", "规格档次", "系列"),
    "订单": (
        "渠道类型", "支付时间", "发货日期", "发货状态", "售后状态", "快递公司",
        "运费", "平台佣金", "支付手续费", "发货仓库", "整单包材分", "退货运费分",
    ),
    "订单行": (
        "订单", "件数", "支付金额", "退款件数", "退款金额", "退款原因",
        "退货入库件数", "损坏件数", "发货仓库覆盖", "行包材分", "成本单价快照",
        "批次商品成本", "核算状态", "库存口径",
    ),
    "采购单": ("下单日期", "运费", "预计到货日", "约定付款日"),
    "采购明细": ("数量", "单价", "到货数量", "到货日期"),
    "库存调整": ("日期", "类型", "数量", "单位成本", "账面数", "实盘数"),
    "库存余额": ("货品", "所属仓库"),
    "调拨单": ("日期", "数量", "状态", "到达日期"),
    "置换合作": ("合作形式", "数量", "状态", "额外费用", "寄出日期"),
    "平台结算单": (
        "周期", "结算日", "平台应结订单金额", "平台佣金",
        "技术服务费", "其他扣款", "实际到账",
    ),
    "收支流水": ("日期", "方向", "金额", "分类", "所属系列"),
    "报销垫付": ("状态", "还款金额", "垫付日期"),
    "月度经营": ("月份", "销售目标", "毛利率目标", "推广预算", "结账状态", "结账后调整"),
    "日经营": ("日期", "推广花费", "订单已导入", "单号已回填", "已盘点", "平台结算已核"),
    "分账规则": ("分账成员", "比例", "分账基数"),
    "库存成本流水": ("写入状态", "类型", "数量"),
}
ALL_TABLES = tuple(SAFE_FIELDS)

ACTION_TOPICS = {
    "记": {"费用"},
    "改": {"费用"},
    "删": {"费用"},
    "还": {"费用"},
    "报": {"费用", "平台", "营销"},
    "资料": {"费用", "采购", "包材", "库存", "分账", "其他"},
    "进货": {"采购", "库存"},
    "到货": {"采购", "库存"},
    "导订单": {"平台", "物流"},
    "发货": {"包材", "物流", "库存"},
    "期初": {"库存", "采购"},
    "补订单费用": {"平台", "物流"},
    "盘点": {"库存"},
    "损耗": {"库存", "采购"},
    "调拨": {"库存"},
    "调入": {"库存"},
    "置换": {"营销", "库存"},
    "寄出": {"营销", "库存", "物流"},
    "返图": {"营销"},
    "日推广": {"营销"},
    "月目标": {"营销"},
    "分账": {"分账"},
    "结算": {"平台", "分账"},
    "核结算": {"平台"},
    "经营对账": {"平台", "分账", "费用"},
    "补商品": {"包材", "采购"},
    "新商品": {"包材", "采购"},
    "仅退款": {"售后"},
    "退货入库": {"售后", "库存"},
    "退货损坏": {"售后", "库存"},
    "退货运费": {"售后", "物流"},
    "换货退回": {"售后", "库存"},
    "取消未发货": {"售后", "物流"},
    "成本预演": COST_TOPICS,
    "成本过账": COST_TOPICS,
    "成本对账": COST_TOPICS,
    "月末核对": {"包材", "库存", "采购"},
}

ACTION_TABLES = {
    "记": ("收支流水", "月度经营"),
    "改": ("收支流水", "月度经营"),
    "删": ("收支流水", "月度经营"),
    "还": ("收支流水", "报销垫付"),
    "报": ("收支流水", "月度经营", "订单", "订单行", "商品", "平台结算单"),
    "资料": ("商品", "包装成本标准", "分账规则", "月度经营"),
    "进货": ("采购单", "采购明细", "商品"),
    "到货": ("采购单", "采购明细", "商品", "库存调整", "库存余额"),
    "导订单": ("订单", "订单行", "商品"),
    "发货": ("订单", "订单行", "商品", "包装成本标准", "库存调整", "库存余额"),
    "期初": ("商品", "库存调整", "库存余额"),
    "补订单费用": ("订单", "平台结算单"),
    "盘点": ("库存调整", "库存余额", "商品"),
    "损耗": ("库存调整", "库存余额", "商品"),
    "调拨": ("调拨单", "库存调整", "库存余额", "商品"),
    "调入": ("调拨单", "库存调整", "库存余额", "商品"),
    "置换": ("置换合作", "商品"),
    "寄出": ("置换合作", "库存调整", "库存余额", "商品"),
    "返图": ("置换合作",),
    "日推广": ("日经营",),
    "月目标": ("月度经营",),
    "分账": ("分账规则",),
    "结算": ("平台结算单", "订单", "订单行"),
    "核结算": ("平台结算单",),
    "经营对账": ("平台结算单", "订单", "订单行", "月度经营", "收支流水"),
    "补商品": ("商品", "包装成本标准"),
    "新商品": ("商品", "包装成本标准"),
    "仅退款": ("订单", "订单行", "商品"),
    "退货入库": ("订单", "订单行", "商品", "库存调整", "库存成本流水"),
    "退货损坏": ("订单", "订单行", "商品", "库存调整", "库存成本流水"),
    "退货运费": ("订单", "订单行"),
    "换货退回": ("订单", "订单行", "商品", "库存调整", "库存成本流水"),
    "取消未发货": ("订单", "订单行"),
    "成本预演": (
        "采购单", "采购明细", "订单", "订单行", "库存调整", "调拨单",
        "库存成本流水", "库存余额", "商品", "包装成本标准",
    ),
    "成本过账": (
        "采购单", "采购明细", "订单", "订单行", "库存调整", "调拨单",
        "库存成本流水", "库存余额", "商品", "包装成本标准",
    ),
    "成本对账": (
        "采购单", "采购明细", "订单", "订单行", "库存调整", "调拨单",
        "库存成本流水", "库存余额", "商品", "包装成本标准",
    ),
    "月末核对": ("包装成本标准", "订单", "订单行", "商品", "库存调整", "月度经营"),
    "检查": ALL_TABLES,
    "查": ("收支流水", "月度经营", "订单", "订单行", "商品", "平台结算单",
           "库存成本流水"),
    "提醒": ("订单", "订单行", "商品", "月度经营", "收支流水"),
    "建成员": (),
    "建单位": (),
}

GENERIC_QUESTIONS = {
    "采购": "采购运费、返点次品或到货后调价，是否按采购单总数量分摊到件，需要哪种采购或供应商对账凭据？",
    "库存": "期初、盘点、调拨、损耗或负库存暂估，是否按现有分仓规则处理，需要哪种盘点或调拨凭据？",
    "包材": "订单包材是同箱统一、按商品单独包装还是按重计，需要哪种包装耗材或盘点凭据？",
    "物流": "快递费是固定、按重还是偏远加价，月结/预付/后到运费如何确认，需要哪种快递计费凭据？",
    "售后": "退货入库、仅退款、退回损坏、换货和退货运费分别按什么口径处理，需要哪种售后或运单凭据？",
    "平台": "平台佣金、支付手续费、技术服务费和其他扣款按订单还是结算单计入，需要哪种平台账单凭据？",
    "营销": "推广费是直付还是预付消耗，赠样/达人置换和预算目标如何确认，需要哪种推广或寄出凭据？",
    "费用": "房租、水电、工资等共同费用按系列还是期间分摊，报销垫付和发票如何处理，需要哪种费用凭据？",
    "分账": "分账成员、比例和分账基数按利润、回款还是其他口径确定，需要哪种分账依据？",
    "其他": "还有哪些未覆盖业务例外，分别关联哪个业务动作（采购、库存、包材、物流、售后、平台、营销、费用或分账），需要哪种凭据？",
}

CATEGORY_TOPICS = {
    "商品采购": "采购",
    "包装辅料": "包材",
    "快递其他": "物流",
    "推广直付": "营销",
    "平台扣点": "平台",
    "摊位场地": "费用",
    "设备道具": "费用",
    "打样": "采购",
    "软件工具": "费用",
    "开办费": "费用",
    "劳务工资": "费用",
    "税费": "费用",
    "保证金缴纳": "其他",
    "保证金退回": "其他",
    "投资款": "其他",
    "利润分配": "分账",
    "其他收入": "其他",
    "其他支出": "费用",
    "平台回款": "平台",
}

KEYWORD_TOPIC_PAIRS = (
    ("房租", "费用"), ("租金", "费用"), ("场地", "费用"), ("水电", "费用"),
    ("工资", "费用"), ("报销", "费用"), ("垫付", "费用"), ("发票", "费用"),
    ("快递", "物流"), ("运费", "物流"), ("物流", "物流"), ("偏远", "物流"),
    ("首重", "物流"), ("续重", "物流"), ("按重", "物流"),
    ("包装", "包材"), ("包材", "包材"), ("纸箱", "包材"), ("同箱", "包材"),
    ("平台", "平台"), ("佣金", "平台"), ("手续费", "平台"), ("技术服务费", "平台"),
    ("扣费", "平台"), ("结算", "平台"),
    ("推广", "营销"), ("投放", "营销"), ("赠样", "营销"), ("样品", "营销"),
    ("置换", "营销"), ("达人", "营销"),
    ("采购", "采购"), ("进货", "采购"), ("供应商", "采购"), ("返点", "采购"),
    ("次品", "采购"),
    ("库存", "库存"), ("盘点", "库存"), ("调拨", "库存"), ("损耗", "库存"),
    ("期初", "库存"),
    ("退货", "售后"), ("退款", "售后"), ("售后", "售后"), ("换货", "售后"),
    ("损坏", "售后"),
    ("分账", "分账"), ("分红", "分账"), ("比例", "分账"),
    ("结账", "其他"), ("例外", "其他"), ("历史", "其他"), ("待补", "其他"),
)

# 自由文字线索只做关键词归类，问题模板不回显原文字。
CLUE_RULES = (
    {
        "key": "合箱",
        "topic": "包材",
        "keywords": ("合箱", "拼箱", "同箱", "合包"),
        "text": "发现合箱线索：合箱包材按整单一套还是按件分摊，需要哪种包装耗材凭据？",
    },
    {
        "key": "直播礼盒",
        "topic": "包材",
        "keywords": ("直播礼盒", "礼盒", "定制盒"),
        "text": "发现直播礼盒线索：礼盒包材按单独成品还是随箱耗材核算，需要哪种采购或耗材凭据？",
    },
    {
        "key": "直播门槛",
        "topic": "营销",
        "keywords": ("直播", "最低数量", "起订", "门槛"),
        "text": "发现直播或最低数量门槛线索：达到门槛前后包材、赠品或优惠成本如何计算，需要哪种活动凭据？",
    },
    {
        "key": "跨仓",
        "topic": "库存",
        "keywords": ("跨仓", "多仓", "调拨", "转仓"),
        "text": "发现跨仓线索：跨仓发货或调拨的库存成本和运费按哪个仓、哪一批次计算，需要哪种调拨或发货凭据？",
    },
    {
        "key": "优惠",
        "topic": "平台",
        "keywords": ("优惠", "折扣", "满减", "优惠券", "券", "活动价"),
        "text": "发现优惠线索：订单优惠或满减如何分摊到商品实收和平台费用，需要哪种订单优惠明细？",
    },
    {
        "key": "拆包",
        "topic": "物流",
        "keywords": ("拆包", "分箱", "分包裹", "拆单"),
        "text": "发现拆包线索：拆包或分箱的包材和运费按包裹数还是订单数计算，需要哪种分箱或运单凭据？",
    },
    {
        "key": "赠样",
        "topic": "营销",
        "keywords": ("赠样", "样品", "置换", "达人"),
        "text": "发现赠样或置换线索：赠样按成本还是售价核算，需要哪种寄出或返图凭据？",
    },
    {
        "key": "返点次品",
        "topic": "采购",
        "keywords": ("返点", "次品", "残次", "补发"),
        "text": "发现返点或次品线索：返点、次品扣款或补发如何冲减采购成本，需要哪种供应商对账凭据？",
    },
    {
        "key": "按重偏远",
        "topic": "物流",
        "keywords": ("按重", "首重", "续重", "偏远", "重量"),
        "text": "发现按重或偏远线索：运费按重量、首重续重还是偏远加价计算，需要哪种快递计费凭据？",
    },
    {
        "key": "房租分摊",
        "topic": "费用",
        "keywords": ("房租", "租金", "场地", "水电", "共同费用"),
        "text": "发现房租或场地分摊线索：共同费用按系列、期间还是销售额分摊，需要哪种费用或租赁凭据？",
    },
)

_REDACT_RE = re.compile(r"\b(?:rec|tbl|ou_|on_|cli_)[A-Za-z0-9_-]+\b")
_LONGNUM_RE = re.compile(r"(?<!\d)(?:\d{8,}|1[3-9]\d{9})(?!\d)")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[A-Za-z]{2,}\b")
_MAX_STDIN = 16384


class AssessError(RuntimeError):
    """业务摸底参数或命令行错误。"""


def _safe_text(value, max_len=None):
    text = "" if value is None else str(value)
    text = _REDACT_RE.sub("<已隐藏>", text)
    text = _EMAIL_RE.sub("<已隐藏>", text)
    text = _LONGNUM_RE.sub("<已隐藏>", text)
    text = text.replace("\r", " ").replace("\n", " ").strip()
    if max_len and len(text) > max_len:
        return text[:max_len - 1] + "…"
    return text


def _text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        parts = [_text(item) for item in value]
        return " ".join(part for part in parts if part)
    if isinstance(value, dict):
        for key in ("text", "name", "value"):
            if key in value:
                return _text(value[key])
        return ""
    return str(value).strip()


def _link_key(value):
    if not value:
        return ()
    if isinstance(value, list):
        out = []
        for item in value:
            if isinstance(item, dict):
                raw = item.get("record_id") or item.get("id") or item.get("text") or ""
            else:
                raw = item
            raw = str(raw).strip()
            if raw:
                out.append(raw)
        return tuple(out)
    if isinstance(value, dict):
        raw = value.get("record_id") or value.get("id") or value.get("text") or ""
        raw = str(raw).strip()
        return (raw,) if raw else ()
    raw = str(value).strip()
    return (raw,) if raw else ()


def _missing(value):
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    raw = _text(value).replace(",", "").replace("¥", "").replace("￥", "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _cost_missing(value):
    num = _num(value)
    return num is None or num <= 0


def _uniq(items):
    out = []
    seen = set()
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _resolve_mode(action, data):
    if not isinstance(action, str):
        action = ""
    action = action.strip()
    if action in ("首次", "复查"):
        return action, None
    d = data if isinstance(data, dict) else {}
    if action == "日常":
        actual = d.get("动作") or d.get("动作名") or ""
        actual = actual.strip() if isinstance(actual, str) else ""
        return "日常", (actual or None)
    return "日常", (action or None)


def _raw_clue_value(data, allow_summary=False):
    if not isinstance(data, dict):
        return None, False
    raw = data.get("线索")
    from_summary = False
    if _missing(raw) and allow_summary:
        raw = data.get("摘要")
        from_summary = True
    return raw, from_summary


def _join_clue(raw):
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list):
        parts = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.extend(str(v) for v in item.values() if isinstance(v, str))
        return " ".join(parts).strip()
    if isinstance(raw, dict):
        return " ".join(str(v) for v in raw.values() if isinstance(v, str)).strip()
    return ""


def _clue_text(data, allow_summary=False):
    """读取自由文字线索用于归类，绝不把原文回显或写入输出。"""
    raw, _ = _raw_clue_value(data, allow_summary)
    return _join_clue(raw)


def _clue_from_summary(data, allow_summary=False):
    raw, from_summary = _raw_clue_value(data, allow_summary)
    return bool(from_summary and _join_clue(raw))


def _allow_summary_clue(mode, actual):
    if mode in ("首次", "复查"):
        return True
    if not actual:
        return True
    return actual in READ_ONLY_ACTIONS


def _clue_matches_rule(text, rule):
    return any(keyword in text for keyword in rule["keywords"])


def _infer_data_topics(data, allow_summary=False):
    topics = set()
    if not isinstance(data, dict):
        return topics
    explicit = data.get("主题")
    if isinstance(explicit, str) and explicit in TOPICS:
        topics.add(explicit)
    category = _text(data.get("分类"))
    if category in CATEGORY_TOPICS:
        topics.add(CATEGORY_TOPICS[category])
    channel = _text(data.get("渠道类型"))
    if channel in ("小红书", "其他", "平台"):
        topics.add("平台")
    elif channel in ("摆摊", "私域"):
        topics.add("费用")
    if not _missing(data.get("分账对象")):
        topics.add("分账")
    if not _missing(data.get("关联采购单")):
        topics.add("采购")
    if not _missing(data.get("关联结算单")):
        topics.add("平台")
    # 只用于推断主题，绝不回显原始业务文本；记账业务摘要不当作线索。
    for key in ("摘要", "备注", "事由", "事项", "口径", "名称", "商品", "线索"):
        if key == "摘要" and not allow_summary:
            continue
        raw = data.get(key)
        if isinstance(raw, list):
            raw = " ".join(str(item) for item in raw if isinstance(item, str))
        if not isinstance(raw, str) or not raw:
            continue
        for keyword, topic in KEYWORD_TOPIC_PAIRS:
            if keyword in raw:
                topics.add(topic)
        for rule in CLUE_RULES:
            if _clue_matches_rule(raw, rule):
                topics.add(rule["topic"])
    clue = _clue_text(data, allow_summary)
    if clue:
        matched = any(_clue_matches_rule(clue, rule) for rule in CLUE_RULES)
        if matched or not _clue_from_summary(data, allow_summary):
            topics.add("其他")
    return topics


def _question_topics(mode, actual, data, analysis=None, allow_summary=False):
    inferred = _infer_data_topics(data, allow_summary)
    if mode in ("首次", "复查"):
        return set(TOPICS), inferred
    if actual in QUERY_GAP_ACTIONS:
        topics = set(inferred)
        if analysis:
            topics |= {
                topic for topic, facts in analysis["facts"].items()
                if any(fact.get("gap") for fact in facts)
            }
        return topics, inferred
    if not actual or actual in QUERY_ACTIONS:
        return set(inferred), inferred
    base = set(ACTION_TOPICS.get(actual, set()))
    if actual in ("成本预演", "成本过账", "成本对账"):
        base &= set(COST_TOPICS)
    base |= inferred
    if not base:
        base.add("其他")
    return base, inferred


def _blocking_topics(actual, data, allow_summary=False):
    if not actual or actual in READ_ONLY_ACTIONS:
        return set()
    if actual in ("建成员", "建单位"):
        return set()
    if actual in ("成本预演", "成本过账"):
        return set(COST_TOPICS)
    base = set(ACTION_TOPICS.get(actual, set())) | _infer_data_topics(
        data, allow_summary)
    return base


def _tables_for(mode, actual):
    if mode in ("首次", "复查") or not actual:
        required, read = set(ALL_TABLES), set(ALL_TABLES)
    elif actual in ACTION_TABLES:
        required = set(ACTION_TABLES[actual])
        if actual in ("建成员", "建单位"):
            read = set(required)
        else:
            read = required | set(PROFIT_TABLES)
    elif actual in READ_ONLY_ACTIONS:
        required, read = set(), set(ALL_TABLES)
    else:
        required = set(PROFIT_TABLES)
        read = required
    return tuple(sorted(required)), tuple(sorted(read))


def _record_gate_needed(actual):
    if not actual or actual in READ_ONLY_ACTIONS:
        return False
    if actual in NO_RECORD_GATE_ACTIONS:
        return False
    return True


def _table_gate_needed(actual):
    if not actual or actual in READ_ONLY_ACTIONS:
        return False
    if actual in ("建成员", "建单位"):
        return False
    return True


def _load_records(client):
    """返回记录列表；任何读取/结构异常返回 None（调用方按读取失败处理）。"""
    try:
        import 摸底记录
        records = 摸底记录.load(client)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(records, list):
        return None
    required = {"主题", "事项", "口径", "处理", "状态", "我已确认", "人数"}
    out = []
    for item in records:
        if not isinstance(item, dict) or set(item) != required:
            return None
        if item.get("主题") not in TOPICS or item.get("处理") not in HANDLINGS:
            return None
        if item.get("状态") not in STATUSES:
            return None
        if not isinstance(item.get("事项"), str) or not item["事项"].strip():
            return None
        if not isinstance(item.get("口径"), str):
            return None
        if not isinstance(item.get("我已确认"), bool):
            return None
        if type(item.get("人数")) is not int or item["人数"] < 0:
            return None
        out.append(item)
    return out


def _dissent_map(client):
    """尽力读取分歧事项的双方内容（异议说明）；失败时回退到 load 的汇总字段。"""
    try:
        import 摸底记录
        reader = getattr(摸底记录, "_read_all", None)
        if not callable(reader):
            return {}
        state = reader(client)
        events = state.get("events") or {}
        items = state.get("items") or {}
        out = {}
        for key, info in items.items():
            heads = info.get("heads") or []
            if len(heads) != 1:
                continue
            head_id = heads[0]
            dissents = []
            for event in events.values():
                if event.get("kind") != "异议" or event.get("目标") != head_id:
                    continue
                desc = event.get("口径说明")
                if isinstance(desc, str) and desc.strip():
                    dissents.append(_safe_text(desc, 80))
            if dissents:
                out[key] = dissents
        return out
    except Exception:  # noqa: BLE001
        return {}


def _read_tables(client, tables):
    rows, failed = {}, []
    for table in tables:
        fields = SAFE_FIELDS.get(table)
        if not fields:
            continue
        try:
            result = client.list(table, list(fields))
        except Exception:  # noqa: BLE001
            failed.append(table)
            rows[table] = []
            continue
        if not isinstance(result, list) or any(
                not isinstance(row, dict) for row in result):
            failed.append(table)
            rows[table] = []
            continue
        rows[table] = list(result)
    return rows, set(failed)


def _open_record(rec):
    return not (rec["状态"] == "已确认" and rec["处理"] in RESOLVED_HANDLINGS)


def _record_advice(rec):
    status, handling = rec["状态"], rec["处理"]
    if status == "待补充":
        return "资料待补充，请先补齐或走原入口补录并读回；资料不足时先做真实单试算，不按 0 计。"
    if status == "待另一人确认":
        if rec["我已确认"]:
            return "当前账号已确认，需另一不同已验证用户本人对同一版本同意，不代签。"
        return "需另一不同已验证用户本人对同一版本同意，不代签；当前账号尚未确认。"
    if status == "有分歧":
        return "存在分歧，请重新提议新版本，再由另一不同已验证用户确认；旧版本不沿用。"
    if status == "已确认" and handling == "待配置":
        return "业务口径已确认但仍待配置，不能当作算法已支持；配置前请按确认口径人工处理或先做真实单试算。"
    if status == "已确认" and handling == "需开发":
        return "业务口径已确认但现有算法未实现，不能当作算法已支持；请按确认口径人工处理或先做真实单试算。"
    if status == "已确认" and handling == "待补资料":
        return "业务口径已确认但仍待补资料，不能当作算法已支持；请先补资料或先做真实单试算，不按 0 计。"
    return "规则尚未解决，请先确认并登记。"


def _record_covers(records, topic, keywords):
    for rec in records:
        if rec["主题"] != topic:
            continue
        text = _safe_text(rec.get("事项", "")) + " " + _safe_text(rec.get("口径", ""))
        if any(keyword in text for keyword in keywords):
            return True
    return False


CROSS_WAREHOUSE_KEYWORDS = ("跨仓", "分箱", "合箱", "分仓", "发货仓", "多仓", "不同仓")
CROSS_WAREHOUSE_TOPICS = frozenset({"包材", "库存", "物流"})
CROSS_RULE_KEYWORDS = (
    "跨仓", "多仓", "不同仓", "分仓", "发货仓不同", "不同发货仓",
    "跨仓库", "多仓库",
)


def _record_has_topic(records, topic):
    return any(rec["主题"] == topic for rec in records)


def _record_confirms_clue(records, topic, clue_key):
    """同主题下已确认记录明确覆盖同一线索词时不再重复追问。"""
    if not clue_key:
        return False
    for rec in records:
        if rec["主题"] != topic or rec["状态"] != "已确认":
            continue
        text = _safe_text(rec.get("事项", "")) + " " + _safe_text(rec.get("口径", ""))
        if clue_key in text:
            return True
    return False


def _cross_warehouse_record(rec):
    if rec.get("主题") not in CROSS_WAREHOUSE_TOPICS:
        return False
    text = _safe_text(rec.get("事项", "")) + " " + _safe_text(rec.get("口径", ""))
    return any(keyword in text for keyword in CROSS_RULE_KEYWORDS)


def _cross_warehouse_known(records):
    """相关主题有明确跨仓/多仓登记时，不再重复问同一跨仓规则。"""
    return any(_cross_warehouse_record(rec) for rec in records)


def _cross_warehouse_covered(records):
    """仅已确认且现有支持/不适用的相关跨仓规则算已解决。"""
    return any(
        _cross_warehouse_record(rec)
        and rec.get("状态") == "已确认"
        and rec.get("处理") in RESOLVED_HANDLINGS
        for rec in records
    )


def _split_scope(scope):
    raw = "" if scope is None else str(scope).strip()
    if raw.startswith("原提议："):
        body = raw[len("原提议："):]
        parts = body.split("；异议：")
        original = parts[0].strip()
        dissents = [part.strip() for part in parts[1:] if part.strip()]
        return original, dissents, True
    return raw, [], False


def _dissent_parts(rec, dissent_map=None):
    original, scope_dissents, structured = _split_scope(rec.get("口径", ""))
    notes = scope_dissents
    if not notes and dissent_map:
        notes = list(dissent_map.get((rec.get("主题"), rec.get("事项")), []) or [])
    cleaned = []
    for note in notes:
        text = _safe_text(note, 60)
        if text and text not in cleaned:
            cleaned.append(text)
    return _safe_text(original, 60) if original else "", cleaned, structured or bool(cleaned)


def _price_missing(value):
    if _missing(value):
        return True
    return _num(value) is None


def _package_default_gap(pack_std):
    defaults = [
        row for row in pack_std if _text(row.get("是否默认")) == "是"
    ]
    if not defaults:
        return "无默认包装成本标准"
    if not any(not _price_missing(row.get("单价")) for row in defaults):
        return "默认包装成本标准缺单价"
    return None


def _first_link_key(value):
    keys = _link_key(value)
    return keys[0] if keys else ""


def _month_of_date(value):
    text = _text(value).strip()
    if not text:
        return None
    match = re.match(r"^(\d{4})[-/.年](\d{1,2})(?:[-/.月]|$)", text)
    if not match:
        return None
    month = int(match.group(2))
    if not 1 <= month <= 12:
        return None
    return f"{int(match.group(1)):04d}-{month:02d}"


def _cutoff_month(data):
    if not isinstance(data, dict):
        return None
    raw = data.get("截至")
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", raw):
        return raw
    return None


def _cross_warehouse_orders(orders, lines, cutoff_month=None):
    """仅按订单发货仓库与订单行发货仓库覆盖比较各行实际发货仓。"""
    order_wh = {}
    for row in orders:
        rid = row.get("_record_id")
        if not rid:
            continue
        if cutoff_month:
            shipped_month = _month_of_date(row.get("发货日期"))
            # 日期缺失或无法解析时不猜，保留核对。
            if shipped_month and shipped_month > cutoff_month:
                continue
        order_wh[str(rid)] = _first_link_key(row.get("发货仓库"))
    lines_by_order = {}
    for row in lines:
        for key in _link_key(row.get("订单")):
            lines_by_order.setdefault(key, []).append(row)
    count = 0
    for order_id, line_rows in lines_by_order.items():
        if order_id not in order_wh:
            continue
        base = order_wh[order_id]
        warehouses = set()
        for line in line_rows:
            override = _first_link_key(line.get("发货仓库覆盖"))
            effective = override or base
            if effective:
                warehouses.add(effective)
        if len(warehouses) >= 2:
            count += 1
    return count


def _round_no(data):
    if not isinstance(data, dict):
        return 0
    for key in ("轮次", "第几轮", "round"):
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    return 0


def _asked_topics(data):
    if not isinstance(data, dict):
        return set()
    for key in ("已问主题", "已问", "已询问"):
        value = data.get(key)
        if isinstance(value, list):
            return {item for item in value if isinstance(item, str) and item in TOPICS}
    return set()


def _analyze(rows, failed, data=None, allow_summary=False):
    facts = {topic: [] for topic in TOPICS}
    reminders = []
    profit_incomplete = False

    def add_fact(topic, key, text, keywords, reminder=None, priority=1,
                 gap=False, profit_if_uncovered=False, clue_key=None,
                 defer_reminder=False):
        entry = {
            "key": key,
            "text": _safe_text(text),
            "keywords": tuple(keywords),
            "priority": priority,
            "gap": gap,
            "profit_if_uncovered": profit_if_uncovered,
            "clue_key": clue_key,
        }
        if reminder and defer_reminder:
            entry["deferred_reminder"] = _safe_text(reminder)
        facts[topic].append(entry)
        if reminder and not defer_reminder:
            reminders.append(_safe_text(reminder))

    def ok(table):
        return table in rows and table not in failed

    products = rows.get("商品", []) if ok("商品") else []
    orders = rows.get("订单", []) if ok("订单") else []
    lines = rows.get("订单行", []) if ok("订单行") else []
    purchases = rows.get("采购单", []) if ok("采购单") else []
    purchase_lines = rows.get("采购明细", []) if ok("采购明细") else []
    adjusts = rows.get("库存调整", []) if ok("库存调整") else []
    balances = rows.get("库存余额", []) if ok("库存余额") else []
    transfers = rows.get("调拨单", []) if ok("调拨单") else []
    replacements = rows.get("置换合作", []) if ok("置换合作") else []
    settlements = rows.get("平台结算单", []) if ok("平台结算单") else []
    cash = rows.get("收支流水", []) if ok("收支流水") else []
    months = rows.get("月度经营", []) if ok("月度经营") else []
    splits = rows.get("分账规则", []) if ok("分账规则") else []
    pack_std = rows.get("包装成本标准", []) if ok("包装成本标准") else []
    reimburse = rows.get("报销垫付", []) if ok("报销垫付") else []
    cost_rows = rows.get("库存成本流水", []) if ok("库存成本流水") else []
    daily = rows.get("日经营", []) if ok("日经营") else []

    active_products = [
        row for row in products
        if _text(row.get("状态")) not in ("停售", "下架")
    ]
    missing_cost = [
        row for row in active_products if _cost_missing(row.get("标准大货成本"))
    ]
    if missing_cost:
        profit_incomplete = True
        add_fact(
            "采购", "缺价成本",
            f"账本有 {len(missing_cost)} 个在用规格缺标准大货成本，请提供进价凭据或补价口径（按什么单价、何时生效）？",
            ("缺价", "标准大货成本", "进价", "补价", "成本待补"),
            f"利润缺口：{len(missing_cost)} 个规格缺标准大货成本，缺价不按 0 计。",
            gap=True,
        )
    single_pack = [
        row for row in active_products if (_num(row.get("单独包装成本")) or 0) > 0
    ]
    if single_pack:
        add_fact(
            "包材", "单独包装",
            f"账本有 {len(single_pack)} 个规格填了单独包装成本；这些规格按单独包装计，还是与其他商品同箱合并？",
            ("单独包装", "同箱", "包装成本"),
        )
    if ok("包装成本标准") and not pack_std and (orders or active_products):
        add_fact(
            "包材", "包装标准",
            "账本未配置包装成本标准；包材成本按什么标准计算，同箱包装是否共用？",
            ("包装标准", "包材标准", "包装成本"),
        )

    active_orders = [
        row for row in orders if _text(row.get("发货状态")) != "已取消"
    ]
    candidate_orders = []
    for row in active_orders:
        status = _text(row.get("发货状态"))
        if _text(row.get("支付时间")) or status in ("待发货", "已发货", "已签收"):
            candidate_orders.append(row)
    if not candidate_orders and active_orders:
        candidate_orders = active_orders
    shipped = [
        row for row in active_orders
        if _text(row.get("发货状态")) in ("已发货", "已签收")
    ]
    missing_comm = [
        row for row in candidate_orders
        if _missing(row.get("平台佣金"))
        and _text(row.get("渠道类型")) not in ("摆摊", "私域")
    ]
    missing_payfee = [
        row for row in candidate_orders if _missing(row.get("支付手续费"))
    ]
    missing_freight = [
        row for row in shipped if _missing(row.get("运费"))
    ]
    if missing_comm or missing_payfee:
        profit_incomplete = True
        parts = []
        if missing_comm:
            parts.append(f"{len(missing_comm)} 单缺平台佣金")
        if missing_payfee:
            parts.append(f"{len(missing_payfee)} 单缺支付手续费")
        detail = "、".join(parts)
        add_fact(
            "平台", "平台扣费",
            f"账本有 {detail}；这些费用按订单还是结算单入账，需提供哪种平台账单或订单明细？",
            ("平台佣金", "支付手续费", "平台扣费", "佣金", "手续费", "平台费用"),
            f"利润缺口：{detail}，未记入订单会使利润偏高。",
            gap=True,
        )
    if missing_freight:
        profit_incomplete = True
        add_fact(
            "物流", "运费",
            f"账本有 {len(missing_freight)} 个已发货订单缺运费，请说明按固定、按重还是偏远加价计算，并提供哪种快递计费凭据？",
            ("运费", "按重", "偏远", "月结", "预付", "后到运费"),
            f"利润缺口：{len(missing_freight)} 个已发货订单缺运费。",
            gap=True,
        )

    line_orders = {}
    for row in lines:
        key = _link_key(row.get("订单"))
        if key:
            line_orders[key] = line_orders.get(key, 0) + 1
    multi_orders = sum(1 for count in line_orders.values() if count > 1)
    if multi_orders:
        add_fact(
            "包材", "同箱包装",
            f"账本有 {multi_orders} 个订单包含多行商品，这些订单按同箱还是按商品分别计包材，需要哪种包装或发货凭据？",
            ("同箱", "整单包材", "整单", "多行", "包装成本", "合箱", "分箱"),
            f"账本发现 {multi_orders} 个多行订单，涉及同箱包装口径确认。",
        )
    missing_pack = [
        row for row in shipped if _missing(row.get("整单包材分"))
    ]
    pack_gap = _package_default_gap(pack_std) if (
        ok("包装成本标准") and missing_pack
    ) else None
    if missing_pack and pack_gap:
        profit_incomplete = True
        add_fact(
            "包材", "整单包材",
            f"账本有 {len(missing_pack)} 个已发货订单缺整单包材分，且{pack_gap}；默认包材按什么标准计，需要哪种耗材凭据？",
            ("整单包材", "包装成本", "包材", "默认包装", "包材标准"),
            f"利润缺口：账本有 {len(missing_pack)} 个已发货订单缺整单包材分，且{pack_gap}。",
            gap=True,
        )
    cross_wh_count = (
        _cross_warehouse_orders(shipped, lines, _cutoff_month(data))
        if ok("订单") and ok("订单行") else 0
    )
    if cross_wh_count:
        add_fact(
            "包材", "跨仓发货",
            f"账本有 {cross_wh_count} 个已发货订单各行实际发货仓不同；这些订单是分箱还是合箱发货，整单包材和运费成本如何计算，需要哪种发货或耗材凭据？",
            CROSS_WAREHOUSE_KEYWORDS,
            f"账本有 {cross_wh_count} 个已发货订单各行实际发货仓不同，分箱/合箱与整单成本口径未明；利润不完整，未按 0 计。",
            priority=0,
            gap=True,
            profit_if_uncovered=True,
            defer_reminder=True,
        )

    settlement_fee_total = 0.0
    settlement_other_total = 0.0
    for row in settlements:
        settlement_fee_total += sum(
            (_num(row.get(field)) or 0.0)
            for field in ("平台佣金", "技术服务费", "其他扣款")
        )
        settlement_other_total += sum(
            (_num(row.get(field)) or 0.0)
            for field in ("技术服务费", "其他扣款")
        )
    recorded_platform_orders = [
        row for row in candidate_orders
        if not _missing(row.get("平台佣金")) or not _missing(row.get("支付手续费"))
    ]
    if settlements and (settlement_fee_total > 0 or settlement_other_total > 0):
        if settlement_fee_total > 0 and not recorded_platform_orders:
            profit_incomplete = True
        add_fact(
            "平台", "结算扣费",
            f"账本有 {len(settlements)} 张平台结算单，含佣金/技术服务费/其他扣款；这些扣费是否已按订单费用补录，需要哪种平台结算明细？",
            ("结算单", "技术服务费", "其他扣款", "平台扣费", "平台佣金"),
            "平台结算单只用于对账，其扣费不会自动进入订单或利润。",
            gap=True,
        )

    after_sale_orders = [
        row for row in orders
        if _text(row.get("售后状态")) not in ("", "无")
    ]
    refund_lines = [
        row for row in lines
        if (_num(row.get("退款件数")) or 0) > 0
        or (_num(row.get("退款金额")) or 0) > 0
        or (_num(row.get("退货入库件数")) or 0) > 0
        or (_num(row.get("损坏件数")) or 0) > 0
    ]
    return_freight_orders = [
        row for row in orders if (_num(row.get("退货运费分")) or 0) > 0
    ]
    if after_sale_orders or refund_lines or return_freight_orders:
        detail = "、".join(part for part in (
            f"{len(after_sale_orders)} 个售后订单" if after_sale_orders else "",
            f"{len(refund_lines)} 行退货/退款" if refund_lines else "",
            f"{len(return_freight_orders)} 单退货运费" if return_freight_orders else "",
        ) if part)
        add_fact(
            "售后", "退货运费",
            f"账本已有 {detail}；退货运费由谁承担、是否只记一次，需要哪种售后或运单凭据？",
            ("退货", "退款", "退货运费", "退回", "损坏", "换货", "售后"),
            f"账本售后线索：{detail}，涉及退货运费/退回成本口径。",
        )

    purchase_short = []
    for row in purchase_lines:
        qty, arrived = _num(row.get("数量")), _num(row.get("到货数量"))
        if qty is not None and arrived is not None and arrived < qty:
            purchase_short.append(row)
    adjust_loss = [
        row for row in adjusts if _text(row.get("类型")) in ("盘亏", "损耗")
    ]
    if purchase_short or adjust_loss:
        detail = "、".join(part for part in (
            f"{len(purchase_short)} 条采购到货少于下单数量" if purchase_short else "",
            f"{len(adjust_loss)} 条盘亏/损耗" if adjust_loss else "",
        ) if part)
        add_fact(
            "采购", "返点次品",
            f"账本有 {detail}；供应商返点、次品扣款、补发或损失承担怎么处理？",
            ("返点", "次品", "残次", "扣款", "补发", "到货差异", "损耗"),
            f"账本采购/库存线索：{detail}，涉及返点次品口径。",
        )
    purchase_freight = [
        row for row in purchases if (_num(row.get("运费")) or 0) > 0
    ]
    if purchase_freight:
        add_fact(
            "采购", "采购运费",
            f"账本有 {len(purchase_freight)} 张采购单带运费；是否都按采购单总数量分摊到单件成本，分次到货是否同样分摊？",
            ("采购运费", "运费分摊", "分摊", "运费"),
            f"账本有 {len(purchase_freight)} 张采购单带运费，涉及采购运费分摊口径。",
        )

    opening_adjusts = [
        row for row in adjusts if _text(row.get("类型")) == "期初库存"
    ]
    if ok("库存调整") and ok("库存余额") and not opening_adjusts and (
            active_products or active_orders or balances or adjusts):
        add_fact(
            "库存", "期初库存",
            "账本库存余额/期初记录为空，各仓期初库存按什么盘点凭据补录、未盘规格是否先留待补？",
            ("期初", "库存余额", "期初库存", "开账"),
            "账本期初库存/库存余额尚待核对。",
        )
    gain_missing_cost = [
        row for row in adjusts
        if _text(row.get("类型")) == "盘盈" and _cost_missing(row.get("单位成本"))
    ]
    if gain_missing_cost:
        add_fact(
            "库存", "盘盈成本",
            f"账本有 {len(gain_missing_cost)} 条盘盈记录缺单位成本；盘盈成本怎么确认，是否先补凭据？",
            ("盘盈", "单位成本", "盘盈成本"),
            f"账本有 {len(gain_missing_cost)} 条盘盈记录缺单位成本。",
        )
    pending_transfers = [
        row for row in transfers if _text(row.get("状态")) == "在途"
    ]
    if pending_transfers:
        add_fact(
            "库存", "在途调拨",
            f"账本有 {len(pending_transfers)} 张在途调拨单；在途仍计公司库存、到仓才可用，是否符合实际？",
            ("在途", "调拨"),
            f"账本有 {len(pending_transfers)} 张在途调拨单。",
        )

    if replacements:
        add_fact(
            "营销", "赠样",
            f"账本有 {len(replacements)} 条置换合作记录；赠样/置换按成本还是售价核算，需要哪种寄出或返图凭据？",
            ("赠样", "样品", "置换", "达人"),
            f"账本有 {len(replacements)} 条置换合作记录，涉及赠样/置换口径。",
        )

    series = {
        _text(row.get("所属系列")) for row in cash if _text(row.get("所属系列"))
    }
    place_expenses = [
        row for row in cash
        if _text(row.get("分类")) in ("摊位场地", "其他支出")
    ]
    if place_expenses or (len(series) > 1 and cash):
        add_fact(
            "费用", "房租分摊",
            f"账本有 {len(place_expenses)} 笔场地/其他支出，涉及 {len(series)} 个系列；房租、水电等共同费用按什么基数和凭据分摊？",
            ("房租", "租金", "场地", "分摊", "水电", "共同费用"),
            f"账本有 {len(place_expenses)} 笔场地/其他支出，涉及房租等共同费用分摊口径。",
        )
    pending_reimburse = [
        row for row in reimburse if _text(row.get("状态")) == "未还"
    ]
    if pending_reimburse:
        add_fact(
            "费用", "报销垫付",
            f"账本有 {len(pending_reimburse)} 笔未还报销/垫付；还款和发票怎么处理？",
            ("报销", "垫付", "还款", "发票"),
            f"账本有 {len(pending_reimburse)} 笔未还报销/垫付。",
        )

    empty_close = [
        row for row in months if _missing(row.get("结账状态"))
    ]
    if empty_close:
        add_fact(
            "其他", "结账状态",
            f"账本有 {len(empty_close)} 个月结账状态为空；这些月份是否已结账/未结账，如何处理（不能当作未结账）？",
            ("结账", "结账状态", "月份"),
            f"账本有 {len(empty_close)} 个月结账状态为空，不能当作未结账处理。",
        )
    missing_targets = [
        row for row in months
        if _missing(row.get("销售目标")) or _missing(row.get("推广预算"))
    ]
    if missing_targets:
        add_fact(
            "营销", "目标预算",
            f"账本有 {len(missing_targets)} 个月缺销售目标或推广预算；这些目标如何设定？",
            ("销售目标", "推广预算", "目标", "预算"),
            f"账本有 {len(missing_targets)} 个月缺销售目标或推广预算。",
        )

    if splits:
        ratio_total = sum(
            (_num(row.get("比例")) or 0.0) for row in splits
        )
        if abs(ratio_total - 1.0) > 1e-6:
            add_fact(
                "分账", "分账比例",
                f"账本分账规则有 {len(splits)} 条，比例合计不为 1；分账成员、比例和基数按什么依据确定？",
                ("分账", "比例", "基数"),
                f"账本分账规则比例合计不为 1（{len(splits)} 条）。",
            )

    pending_cost = [
        row for row in cost_rows
        if _text(row.get("写入状态")) in ("成本待补", "待核对")
    ]
    if pending_cost:
        profit_incomplete = True
        add_fact(
            "库存", "成本待补",
            f"账本有 {len(pending_cost)} 条成本流水为成本待补/待核对；缺价或待核成本怎么补，利润不完整期间不按 0 计？",
            ("成本待补", "待核对", "缺价", "成本流水"),
            f"利润缺口：{len(pending_cost)} 条库存成本流水待补/待核对。",
            gap=True,
        )
    shipped_ids = {
        str(row.get("_record_id")) for row in shipped if row.get("_record_id")
    }
    pending_lines = []
    for row in lines:
        pending_status = any(
            keyword in _text(row.get("核算状态"))
            for keyword in ("待补", "待核", "缺价")
        )
        if pending_status:
            pending_lines.append(row)
            continue
        if _text(row.get("库存口径")) == "历史不出库":
            continue
        if not _cost_missing(row.get("成本单价快照")):
            continue
        if not _missing(row.get("批次商品成本")):
            continue
        linked = set(_link_key(row.get("订单")))
        if shipped_ids and linked and (linked & shipped_ids):
            pending_lines.append(row)
    if pending_lines:
        profit_incomplete = True
        add_fact(
            "库存", "订单行成本",
            f"账本有 {len(pending_lines)} 行订单核算状态为待补/待核/缺价；成本怎么补，是否先做真实单试算？",
            ("待补", "待核", "缺价", "成本快照", "核算状态"),
            f"利润缺口：{len(pending_lines)} 行订单成本待补/待核对。",
            gap=True,
        )

    if daily:
        promo_rows = [row for row in daily if (_num(row.get("推广花费")) or 0) > 0]
        if promo_rows:
            add_fact(
                "营销", "推广花费",
                f"账本日经营有 {len(promo_rows)} 天记录推广花费；是直付还是预付消耗，是否与收支流水重复？",
                ("推广", "推广花费", "预付", "直付"),
                f"账本日经营有 {len(promo_rows)} 天记录推广花费。",
            )

    clue_text = _clue_text(data, allow_summary)
    from_summary = _clue_from_summary(data, allow_summary)
    if clue_text:
        matched = False
        for rule in CLUE_RULES:
            if _clue_matches_rule(clue_text, rule):
                matched = True
                add_fact(
                    rule["topic"], rule["key"], rule["text"], rule["keywords"],
                    f"收到新线索（{rule['topic']}，内容不回显），需确认具体口径与凭据；未确认前利润不完整。",
                    priority=0,
                    gap=True,
                    profit_if_uncovered=True,
                    clue_key=rule["key"],
                    defer_reminder=True,
                )
        if not matched and not from_summary:
            add_fact(
                "其他", "未归类线索",
                "收到一条未归类业务线索：它应按什么业务口径计算，需要哪种凭据？",
                ("未归类", "线索"),
                "收到一条未归类业务线索（内容不回显），需确认具体口径与凭据；未确认前利润不完整。",
                priority=0,
                gap=True,
                profit_if_uncovered=True,
                defer_reminder=True,
            )

    if failed:
        reminders.append(
            "部分业务表读取失败（" + "、".join(sorted(failed)) + "），相关缺口未核实，未核齐。"
        )
    return {
        "facts": facts,
        "reminders": _uniq(reminders),
        "profit_incomplete": profit_incomplete,
    }


def _rotate(items, shift):
    if not items:
        return []
    shift = shift % len(items)
    return items[shift:] + items[:shift]


def _fact_needs_question(records, topic, fact):
    if fact.get("clue_key"):
        return not _record_confirms_clue(records, topic, fact["clue_key"])
    if fact.get("key") == "未归类线索":
        return True
    if fact.get("key") == "跨仓发货":
        return not _cross_warehouse_known(records)
    return not _record_covers(records, topic, fact["keywords"])


def _fact_profit_uncovered(records, topic, fact):
    if fact.get("key") == "跨仓发货":
        return not _cross_warehouse_covered(records)
    return _fact_needs_question(records, topic, fact)


def _select_questions(mode, actual, data, records, analysis, dissent_map=None,
                      allow_summary=False):
    round_no = _round_no(data)
    asked = _asked_topics(data)
    selected = []
    selected_topics = set()

    # 优先：另一位用户已提议、当前账号尚未确认；其次分歧（双方原文+如何重提）；
    # 再次暂存待补资料。纯查询也主动问，且受已问主题/轮次轮转约束。
    review_by_priority = {0: [], 1: [], 2: []}
    for rec in records:
        status = rec["状态"]
        topic = rec["主题"]
        if topic in asked:
            continue
        raw_item = rec.get("事项", "")
        item = _safe_text(raw_item, 40)
        handling = rec["处理"]
        if status == "待另一人确认" and not rec.get("我已确认"):
            scope = _safe_text(rec.get("口径", ""), 60)
            text = (
                f"待你确认：{topic}/{item}。原提议口径：{scope}"
                f"（处理：{handling}）。你是否同意，或有哪些异议？"
            )
            review_by_priority[0].append((topic, text, 0))
        elif status == "有分歧":
            original, dissents, _ = _dissent_parts(rec, dissent_map)
            parts = f"原提议口径：{original or '未填写'}（处理：{handling}）"
            if dissents:
                parts += "；异议：" + "；".join(dissents)
            elif original and "并发冲突" in original:
                pass
            else:
                parts += "；另一方已提出异议（异议原文未随汇总返回）"
            text = (
                f"分歧事项：{topic}/{item}。{parts}。"
                "不可直接按原口径同意，请说明如何重新提议？"
            )
            review_by_priority[1].append((topic, text, 1))
        elif status == "待补充":
            scope = _safe_text(rec.get("口径", ""), 60)
            text = (
                f"待补资料：{topic}/{item}。当前口径：{scope or '未填写'}"
                f"（处理：{handling}）。请说明缺失资料、按什么口径和凭据补录？"
            )
            review_by_priority[2].append((topic, text, 2))
    for priority in (0, 1, 2):
        for topic, text, _ in _rotate(review_by_priority[priority], round_no):
            if len(selected) >= 3:
                break
            if topic in selected_topics:
                continue
            selected.append((topic, text, 0))
            selected_topics.add(topic)

    if len(selected) >= 3:
        return _uniq([text for _, text, _ in selected])[:3]

    question_topics, inferred_topics = _question_topics(
        mode, actual, data, analysis, allow_summary)
    if asked:
        question_topics = question_topics - asked
    read_only_mode = mode not in ("首次", "复查") and (
        not actual or actual in QUERY_ACTIONS)
    if not question_topics:
        return _uniq([text for _, text, _ in selected])[:3]

    facts = analysis["facts"]
    fact_candidates = []
    for topic in TOPICS:
        if topic not in question_topics or topic in selected_topics:
            continue
        uncovered = []
        for fact in facts.get(topic, []):
            if read_only_mode and not fact.get("gap"):
                continue
            if _fact_needs_question(records, topic, fact):
                uncovered.append(fact)
        if not uncovered:
            continue
        uncovered.sort(key=lambda fact: fact.get("priority", 1))
        best_priority = uncovered[0].get("priority", 1)
        # 新线索与跨仓等优先项不被同主题普通确认压制；同一优先级按轮次轮转。
        group = [fact for fact in uncovered if fact.get("priority", 1) == best_priority]
        if best_priority == 0:
            for fact in _rotate(group, round_no):
                fact_candidates.append((topic, fact["text"], 0))
        else:
            chosen = _rotate(group, round_no)[0]
            fact_candidates.append((topic, chosen["text"], best_priority))
    fact_candidates.sort(key=lambda item: (item[2], TOPIC_ORDER[item[0]]))
    for priority in (0, 1, 2):
        group = [item for item in fact_candidates if item[2] == priority]
        for topic, text, _ in _rotate(group, round_no):
            if len(selected) >= 3:
                break
            if priority > 0 and topic in selected_topics:
                continue
            if any(text == existing for _, existing, _ in selected):
                continue
            selected.append((topic, text, 1))
            selected_topics.add(topic)

    if len(selected) >= 3:
        return _uniq([text for _, text, _ in selected])[:3]

    explicit_round = any(
        key in data for key in ("轮次", "第几轮", "round")
    ) if isinstance(data, dict) else False
    allow_generic = mode in ("首次", "复查") or (
        not selected and actual not in READ_ONLY_ACTIONS and inferred_topics)
    generic_candidates = []
    if allow_generic:
        use_asked = mode in ("首次", "复查") or not actual
        if mode in ("首次", "复查"):
            generic_topics = set(question_topics)
        else:
            generic_topics = set(inferred_topics) - asked
        if use_asked or explicit_round:
            for offset in range(len(TOPIC_GROUPS)):
                group = TOPIC_GROUPS[(round_no + offset) % len(TOPIC_GROUPS)]
                candidates = []
                for topic in group:
                    if topic not in generic_topics or topic in selected_topics:
                        continue
                    if _record_has_topic(records, topic):
                        continue
                    candidates.append((topic, GENERIC_QUESTIONS[topic], 2))
                if candidates:
                    generic_candidates = candidates
                    break
        else:
            for topic in TOPICS:
                if topic not in generic_topics or topic in selected_topics:
                    continue
                if _record_has_topic(records, topic):
                    continue
                generic_candidates.append((topic, GENERIC_QUESTIONS[topic], 2))
            generic_candidates = _rotate(generic_candidates, round_no)
    for topic, text, _ in generic_candidates:
        if len(selected) >= 3:
            break
        if topic not in selected_topics:
            selected.append((topic, text, 2))
            selected_topics.add(topic)

    return _uniq([text for _, text, _ in selected])[:3]


def assess(client, action, data=None):
    """只读评估当前账本与已登记规则，返回恰含四个键的字典。"""
    data = data if isinstance(data, dict) else {}
    mode, actual = _resolve_mode(action, data)
    records = _load_records(client)
    records_failed = records is None
    if records is None:
        records = []

    allow_summary = _allow_summary_clue(mode, actual)
    required_tables, read_tables = _tables_for(mode, actual)
    rows, failed = _read_tables(client, read_tables)
    analysis = _analyze(rows, failed, data, allow_summary)
    open_records = [rec for rec in records if _open_record(rec)]
    uncovered_profit_facts = [
        (topic, fact)
        for topic, facts in analysis["facts"].items()
        for fact in facts
        if fact.get("profit_if_uncovered")
        and _fact_profit_uncovered(records, topic, fact)
    ]
    dissent_map = {}
    if any(rec["状态"] == "有分歧" for rec in records):
        dissent_map = _dissent_map(client)

    reminders = []
    blocks = []
    if records_failed:
        reminders.append(
            "摸底记录读取失败或结构异常，未确认是否有待办，未按无待办处理；未核齐。"
        )
    for table in sorted(failed):
        if table in PROFIT_TABLES:
            reminders.append(f"业务表读取失败：{table}，利润完整性无法确认；未核齐。")
    for _, fact in uncovered_profit_facts:
        if fact.get("deferred_reminder"):
            reminders.append(_safe_text(fact["deferred_reminder"]))

    block_topics = _blocking_topics(actual, data, allow_summary)
    blocking_allowed = bool(
        actual and mode == "日常" and actual not in READ_ONLY_ACTIONS
        and actual not in NO_RECORD_GATE_ACTIONS
        and actual not in PROBLEM_SOLVING_ACTIONS
    )

    for rec in records:
        if not _open_record(rec):
            continue
        topic = rec["主题"]
        item = _safe_text(rec.get("事项", ""), 40)
        handling = rec["处理"]
        status = rec["状态"]
        advice = _record_advice(rec)
        label = f"{topic}/{item}" if item else topic
        detail = f"{label}（处理：{handling}；状态：{status}；人数：{rec['人数']}）"
        if status == "有分歧":
            original, dissents, _ = _dissent_parts(rec, dissent_map)
            if dissents:
                if original:
                    detail += f"原提议：{original}；异议：" + "；".join(dissents)
                else:
                    detail += "异议：" + "；".join(dissents)
            elif original:
                detail += original
        else:
            scope = _safe_text(rec.get("口径", ""), 60)
            if scope:
                detail += scope
        reminders.append(f"待办：{detail}。{advice}")
        if topic == "其他":
            reminders.append(
                "其他主题待办请关联具体业务动作（采购、库存、包材、物流、售后、平台、营销、费用或分账），"
                "并说明凭据与算法。"
            )
        if blocking_allowed:
            relevant = False
            if actual in ("成本预演", "成本过账"):
                relevant = topic in COST_TOPICS
            else:
                relevant = topic in block_topics
            if relevant:
                blocks.append(
                    f"相关规则未解决，暂停「{actual}」：{detail}。{advice}"
                )

    if open_records:
        sample = "；".join(
            f"{rec['主题']}/{_safe_text(rec.get('事项', ''), 20)}"
            f"（{rec['状态']}/{rec['处理']}）"
            for rec in open_records[:4]
        )
        reminders.append(
            f"利润不完整原因：存在未决规则 {sample}，影响金额口径，不能按已完整计算。"
        )
        unsupported = [
            rec for rec in open_records
            if rec["状态"] == "已确认" and rec["处理"] in UNSUPPORTED
        ]
        if unsupported:
            sample2 = "；".join(
                f"{rec['主题']}/{_safe_text(rec.get('事项', ''), 20)}"
                f"（处理：{rec['处理']}）"
                for rec in unsupported[:4]
            )
            reminders.append(
                f"已确认但算法未支持：{sample2}；不能当作现有算法已支持，需按确认口径人工处理或真实单试算。"
            )

    if records_failed and _record_gate_needed(actual):
        blocks.append(
            "摸底记录读取失败或结构异常，无法确认未解决规则；当前动作已按失败关闭暂停，只读查询与补资料引导仍保留。"
        )
    failed_required = sorted(failed & set(required_tables))
    if failed_required and _table_gate_needed(actual):
        blocks.append(
            "业务表读取失败（" + "、".join(failed_required) + "），无法完成相关核对；"
            "当前写入/预演动作已按失败关闭暂停；未核齐。"
        )
    elif failed and (not actual or actual in READ_ONLY_ACTIONS):
        reminders.append(
            "部分业务表读取失败（" + "、".join(sorted(failed)) + "），本次只读/无关结果尽量保留；未核齐。"
        )

    cross_detected = any(
        fact.get("key") == "跨仓发货"
        for facts in analysis["facts"].values()
        for fact in facts
    )
    if (cross_detected and not _cross_warehouse_known(records)
            and actual in ("成本预演", "成本过账")):
        blocks.append(
            "已识别跨仓发货订单但跨仓包材/整单成本规则未登记解决；"
            "成本过账暂停，只读预演只作暂算、不提供正式过账摘要，未写入。"
        )

    if set(read_tables) != set(ALL_TABLES):
        reminders.append(
            "本次按需读取，未全量读取全部业务表；未读部分未核齐，利润完整性按已读表与登记事项判断。"
        )

    reminders.extend(analysis["reminders"])
    profit_tables_read = (
        set(PROFIT_TABLES).issubset(set(read_tables))
        and not (failed & set(PROFIT_TABLES))
    )
    if not profit_tables_read:
        reminders.append("利润相关表未读齐，利润未核齐。")
    completeness = "利润不完整" if (
        records_failed or failed or analysis["profit_incomplete"]
        or uncovered_profit_facts or open_records or not profit_tables_read
    ) else "未发现缺口"
    if completeness == "利润不完整":
        reminders.append(
            "利润完整性：存在未决规则、读取失败/未核齐、缺价、缺成本或缺费用线索，"
            "当前判定为利润不完整，未按 0 计。"
        )

    qtopics, _ = _question_topics(mode, actual, data, analysis, allow_summary)
    if "其他" in qtopics and not (qtopics - {"其他"}):
        reminders.append(
            "未明确映射到具体业务主题，请关联采购、库存、包材、物流、售后、平台、营销、费用或分账等业务动作并说明凭据。"
        )
    if any(rec["主题"] == "其他" for rec in records):
        reminders.append(
            "其他主题事项请关联具体业务动作并说明凭据与算法，避免无法落地。"
        )
    questions = _select_questions(
        mode, actual, data, records, analysis, dissent_map, allow_summary)
    return {
        "提问": _uniq(questions)[:3],
        "提醒": _uniq(reminders),
        "阻断": _uniq(blocks),
        "利润完整性": completeness,
    }


def _read_stdin_data():
    raw = sys.stdin.buffer.read(_MAX_STDIN + 1)
    if len(raw) > _MAX_STDIN:
        raise AssessError("标准输入数据过大")
    if not raw:
        raise AssessError("标准输入没有数据")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise AssessError("标准输入不是有效 UTF-8") from None
    try:
        data = json.loads(text)
    except ValueError:
        raise AssessError("标准输入不是有效 JSON") from None
    if not isinstance(data, dict):
        raise AssessError("输入必须是 JSON 对象")
    return data


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="业务摸底.py",
        description="业务摸底只读评估（首次|日常|复查，默认只读）",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="命令")
    for name in ("首次", "日常", "复查"):
        p = sub.add_parser(name, help=name, allow_abbrev=False)
        p.add_argument("--动作", dest="动作", default=None, help="日常动作名")
        p.add_argument("--数据", dest="数据", default=None, help="业务线索 JSON，固定传 -")
    return parser


def main(argv=None, client_factory=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.命令:
        parser.print_usage(sys.stderr)
        return 2
    try:
        data = {}
        if args.数据 is not None:
            if args.数据 != "-":
                raise AssessError("--数据 只接受 -（标准输入）")
            data = _read_stdin_data()
        if args.命令 == "日常" and args.动作 is not None:
            data = dict(data)
            data["动作"] = args.动作
        try:
            if client_factory is not None:
                client = client_factory()
            else:
                import 账本接口
                client = 账本接口.Client()
        except Exception as exc:  # noqa: BLE001
            raise AssessError("无法创建账本客户端（" + type(exc).__name__ + "）") from exc
        result = assess(client, args.命令, data)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except AssessError as exc:
        print("错误：" + _safe_text(str(exc)), file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print("错误：执行异常（" + type(exc).__name__ + "）", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
