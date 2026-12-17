#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务摸底记录：账本系统设置内的专属追加事件链与双人确认。

接口：
  load(client) -> list[dict]  当前事项（仅含 主题/事项/口径/处理/状态/我已确认/人数）
CLI：
  python3 -IB scripts/摸底记录.py 查看|暂存|提议|同意|异议 [--数据 -] [--确认 摘要]

约束：
- 只读取/追加 系统设置 中设置项以 经营摸底事件.v1: 开头的事件行，其他设置行一律忽略。
- 身份只用 租户+账本+用户 的不可逆摘要；不保存明文身份，不写原始单据资料。
- 事件只追加不修改；同父多分支（并发）读回明确报冲突，由新的“提议”合并全部分支解决。
- 外部文本只作受限短文本数据校验后保存与展示，不 eval/exec，不当指令执行。
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import sys
import unicodedata
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import 账本接口 as _api  # noqa: E402
import 账本绑定 as _binding  # noqa: E402

PREFIX = _api.BRIEFING_SETTING_PREFIX
SCHEMA_VERSION = 1
TOPICS = ("采购", "库存", "包材", "物流", "售后", "平台", "营销", "费用", "分账", "其他")
HANDLINGS = ("现有支持", "不适用", "待配置", "需开发", "待补资料")
STATUSES = ("待补充", "待另一人确认", "有分歧", "已确认")
KINDS = ("暂存", "提议", "同意", "异议")

ACTOR_RE = re.compile(r"^[0-9a-f]{32}$")
EVENT_ID_RE = re.compile(r"^[0-9a-f]{24}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{16}$")
LONG_DIGITS_RE = re.compile(r"\d{8,}")
RAW_ORDER_RE = re.compile(
    r"收货(?:地址|人|信息)|收件(?:地址|人|信息)|买家(?:姓名|ID|信息|地址)|"
    r"订单号|身份证|银行卡|微信号|手机号|联系电话|家庭住址"
)
MAX_STDIN_BYTES = 8192


class BriefingError(RuntimeError):
    """业务摸底记录错误：消息可直接给经营者看，不含原始标识。"""


class ConflictError(BriefingError):
    """并发冲突或版本已变化，需重新提议。"""


class RecordDataError(BriefingError):
    """专属设置项数据异常，失败关闭。"""


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _actor_digest_for(binding, user_id):
    raw = "\x00".join((
        "business-briefing-actor:v1",
        binding["tenant_key"],
        binding["base_token"],
        user_id,
    ))
    return _sha256(raw)[:32]


def _actor_digest(binding):
    return _actor_digest_for(binding, binding["user_id"])


def _ledger_digest(binding):
    raw = "\x00".join((
        "business-briefing-ledger:v1",
        binding["tenant_key"],
        binding["base_token"],
    ))
    return _sha256(raw)[:24]


def _safe(text):
    value = "" if text is None else str(text)
    try:
        value = _binding.redact(value)
    except Exception:  # noqa: BLE001
        value = re.sub(r"(?:rec|tbl|ou_|on_|cli_)[A-Za-z0-9_-]+", "<已隐藏>", value)
    try:
        return _binding.redact_identifiers(value)
    except Exception:  # noqa: BLE001
        return value


def _context(client):
    if not callable(getattr(client, "list", None)):
        raise BriefingError("账本客户端不支持读取")
    try:
        binding = _binding.load_binding()
    except _binding.LedgerError as exc:
        raise BriefingError(str(exc)) from None
    target = getattr(client, "base_token", None)
    if target is not None and target != binding["base_token"]:
        raise BriefingError("客户端与本机绑定账本不一致，已停止")
    return binding, _actor_digest(binding), _ledger_digest(binding)


def _validate_text(value, field, max_len):
    if not isinstance(value, str):
        raise BriefingError(f"{field} 必须是文本")
    text = value.strip()
    if not text:
        raise BriefingError(f"{field} 不能为空")
    if len(text) > max_len:
        raise BriefingError(f"{field} 过长（最多 {max_len} 字）")
    for ch in text:
        if ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) == "Cf":
            raise BriefingError(f"{field} 含非法控制字符")
    if text.startswith("="):
        raise BriefingError(f"{field} 不得以等号开头")
    if _safe(text) != text:
        raise BriefingError(f"{field} 含敏感信息或原始标识，请改为脱敏简短文字")
    if LONG_DIGITS_RE.search(text):
        raise BriefingError(f"{field} 含疑似单据编号或长数字，请勿记录原始资料")
    if RAW_ORDER_RE.search(text):
        raise BriefingError(f"{field} 含原始订单资料用语，请改为脱敏口径")
    return text


def _validate_topic(value):
    if not isinstance(value, str):
        raise BriefingError("主题 必须是文本")
    topic = value.strip()
    if topic not in TOPICS:
        raise BriefingError("主题 必须是：" + "、".join(TOPICS))
    return topic


def _parse_input(action, data):
    if not isinstance(data, dict):
        raise BriefingError("输入必须是 JSON 对象")
    keys = set(data)
    if action in ("暂存", "提议"):
        if keys != {"主题", "事项", "口径", "处理"}:
            raise BriefingError("输入字段必须恰为：主题、事项、口径、处理")
        topic = _validate_topic(data.get("主题"))
        item = _validate_text(data.get("事项"), "事项", 40)
        scope = _validate_text(data.get("口径"), "口径", 120)
        handling = data.get("处理")
        if action == "暂存":
            if handling != "待补资料":
                raise BriefingError("暂存的处理固定为待补资料")
            handling = "待补资料"
        else:
            if not isinstance(handling, str) or handling not in HANDLINGS:
                raise BriefingError("处理 必须是：" + "、".join(HANDLINGS))
        return {"主题": topic, "事项": item, "口径": scope, "处理": handling}
    if action == "同意":
        if keys != {"主题", "事项"}:
            raise BriefingError("输入字段必须恰为：主题、事项")
        return {
            "主题": _validate_topic(data.get("主题")),
            "事项": _validate_text(data.get("事项"), "事项", 40),
        }
    if action == "异议":
        if keys != {"主题", "事项", "口径说明"}:
            raise BriefingError("输入字段必须恰为：主题、事项、口径说明")
        return {
            "主题": _validate_topic(data.get("主题")),
            "事项": _validate_text(data.get("事项"), "事项", 40),
            "口径说明": _validate_text(data.get("口径说明"), "口径说明", 120),
        }
    raise BriefingError("不支持的记录动作")


def _compute_event_id(payload_without_id):
    return _sha256(_canonical(payload_without_id))[:24]


def _seal_event(body):
    event = dict(body)
    event["id"] = _compute_event_id(body)
    _validate_event(event, event["id"], body["账本"])
    return event


def _stored_text(value, field, max_len):
    try:
        cleaned = _validate_text(value, field, max_len)
    except BriefingError as exc:
        raise RecordDataError("专属事件字段非法：" + str(exc)) from None
    if cleaned != value:
        raise RecordDataError("专属事件字段不规范")
    return cleaned


def _validate_event(payload, item_id, ledger):
    if not isinstance(payload, dict):
        raise RecordDataError("专属设置项事件内容不是对象")
    kind = payload.get("kind")
    if kind not in KINDS:
        raise RecordDataError("专属事件类型非法")
    common = {"v", "kind", "主题", "事项", "操作人", "账本", "id"}
    if kind in ("暂存", "提议"):
        expected = common | {"口径", "处理", "父"}
    elif kind == "同意":
        expected = common | {"目标"}
    else:
        expected = common | {"目标", "口径说明"}
    if set(payload) != expected:
        raise RecordDataError("专属事件字段不符合约定")
    if type(payload.get("v")) is not int or payload.get("v") != SCHEMA_VERSION:
        raise RecordDataError("专属事件版本不支持")
    topic = payload.get("主题")
    if not isinstance(topic, str) or topic not in TOPICS:
        raise RecordDataError("专属事件主题非法")
    _stored_text(payload.get("事项"), "事项", 40)
    actor = payload.get("操作人")
    if not isinstance(actor, str) or not ACTOR_RE.fullmatch(actor):
        raise RecordDataError("专属事件操作人摘要非法")
    if payload.get("账本") != ledger:
        raise RecordDataError("专属事件不属于当前账本")
    eid = payload.get("id")
    if not isinstance(eid, str) or not EVENT_ID_RE.fullmatch(eid):
        raise RecordDataError("专属事件编号非法")
    if item_id != eid:
        raise RecordDataError("专属设置项编号与事件不一致")
    body = {key: value for key, value in payload.items() if key != "id"}
    if _compute_event_id(body) != eid:
        raise RecordDataError("专属事件校验摘要不一致")
    if kind in ("暂存", "提议"):
        _stored_text(payload.get("口径"), "口径", 120)
        handling = payload.get("处理")
        if not isinstance(handling, str) or handling not in HANDLINGS:
            raise RecordDataError("专属事件处理枚举非法")
        if kind == "暂存" and handling != "待补资料":
            raise RecordDataError("暂存事件的处理必须为待补资料")
        parents = payload.get("父")
        if not isinstance(parents, list) or len(parents) > 100:
            raise RecordDataError("专属事件父版本非法")
        if any(not isinstance(p, str) or not EVENT_ID_RE.fullmatch(p) for p in parents):
            raise RecordDataError("专属事件父版本编号非法")
        if parents != sorted(set(parents)) or eid in parents:
            raise RecordDataError("专属事件父版本不规范")
    else:
        target = payload.get("目标")
        if not isinstance(target, str) or not EVENT_ID_RE.fullmatch(target):
            raise RecordDataError("专属事件目标版本非法")
        if kind == "异议":
            _stored_text(payload.get("口径说明"), "口径说明", 120)
    return payload


def _metadata_cell_text(value, field):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for segment in value:
            if (not isinstance(segment, dict)
                    or not isinstance(segment.get("text"), str)):
                raise RecordDataError("专属记录元数据字段格式非法：" + field)
            parts.append(segment["text"])
        return "".join(parts)
    if isinstance(value, dict) and isinstance(value.get("text"), str):
        return value["text"]
    raise RecordDataError("专属记录元数据字段格式非法：" + field)


def _verify_record_metadata(binding, entry, metadata):
    rid, setting_item, value_text, event = entry
    meta = metadata.get(rid)
    if not isinstance(meta, dict):
        raise RecordDataError("专属记录缺少官方元数据，已停止")
    fields = meta.get("fields")
    if not isinstance(fields, dict):
        raise RecordDataError("专属记录元数据缺少字段内容，已停止")
    if (_metadata_cell_text(fields.get("设置项"), "设置项") != setting_item
            or _metadata_cell_text(fields.get("值"), "值") != value_text):
        raise RecordDataError("专属记录内容与官方元数据不一致，已停止")
    for key, label in (("created_by_id", "创建人"), ("last_modified_by_id", "最后编辑人")):
        open_id = meta.get(key)
        if not isinstance(open_id, str) or not open_id.strip():
            raise RecordDataError("专属记录元数据缺少" + label + "，已停止")
        if not hmac.compare_digest(
                _actor_digest_for(binding, open_id), event["操作人"]):
            raise RecordDataError(
                "专属记录" + label + "与事件声明操作人不一致，已停止")
    created_time = meta.get("created_time")
    modified_time = meta.get("last_modified_time")
    if (type(created_time) is not int or created_time <= 0
            or type(modified_time) is not int or modified_time < created_time):
        raise RecordDataError("专属记录元数据时间非法，已停止")


def _read_all(client):
    binding, actor, ledger = _context(client)
    rows = client.list("系统设置", ["设置项", "值"])
    if not isinstance(rows, list):
        raise BriefingError("系统设置读取结果结构非法")
    entries = []
    for row in rows:
        if not isinstance(row, dict):
            raise BriefingError("系统设置读取行结构非法")
        setting_item = _api.cell_text(row.get("设置项"))
        if not isinstance(setting_item, str) or not setting_item.startswith(PREFIX):
            continue
        value_text = _api.cell_text(row.get("值"))
        if not value_text:
            raise RecordDataError("专属设置项缺少事件内容")
        try:
            payload = json.loads(value_text)
        except ValueError:
            raise RecordDataError("专属设置项事件内容不是有效 JSON") from None
        if not isinstance(payload, dict):
            raise RecordDataError("专属设置项事件内容不是对象")
        if value_text != _canonical(payload):
            raise RecordDataError("专属设置项事件内容不是规范格式")
        suffix = setting_item[len(PREFIX):]
        event = _validate_event(payload, suffix, ledger)
        rid = row.get("_record_id")
        if not isinstance(rid, str) or not rid:
            raise RecordDataError("专属设置项缺少记录标识，无法核对记录人")
        entries.append((rid, setting_item, value_text, event))
    events = {}
    record_ids = {}
    if entries:
        meta_fn = getattr(client, "briefing_record_metadata", None)
        if not callable(meta_fn):
            raise RecordDataError("账本客户端不支持核对专属记录元数据，已停止")
        try:
            metadata = meta_fn(list(dict.fromkeys(entry[0] for entry in entries)))
        except BriefingError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise RecordDataError(
                "无法核对专属记录官方元数据，已停止：" + _safe(str(exc))) from None
        if not isinstance(metadata, dict):
            raise RecordDataError("专属记录官方元数据结构非法，已停止")
        for entry in entries:
            _verify_record_metadata(binding, entry, metadata)
            rid, _setting_item, _value_text, event = entry
            eid = event["id"]
            prev = events.get(eid)
            if prev is not None:
                if prev != event:
                    raise RecordDataError("专属事件编号重复且内容不一致")
                continue
            events[eid] = event
            record_ids[eid] = rid
    items = _reconstruct(events)
    return {
        "binding": binding,
        "actor": actor,
        "ledger": ledger,
        "events": events,
        "items": items,
        "record_ids": record_ids,
    }


def _reconstruct(events):
    versions_all = {
        eid: event for eid, event in events.items()
        if event["kind"] in ("暂存", "提议")
    }
    by_key = {}
    for eid, event in versions_all.items():
        key = (event["主题"], event["事项"])
        by_key.setdefault(key, {})[eid] = event
    children = {key: {} for key in by_key}
    for key, versions in by_key.items():
        for eid, event in versions.items():
            for parent in event["父"]:
                if parent not in versions_all:
                    raise RecordDataError("专属事件父版本不存在")
                if parent not in versions:
                    raise RecordDataError("专属事件父版本与事项不一致")
                children[key].setdefault(parent, set()).add(eid)
    for event in events.values():
        if event["kind"] in ("暂存", "提议"):
            continue
        target = event["目标"]
        if target not in versions_all:
            raise RecordDataError("专属事件目标版本不存在")
        tgt = versions_all[target]
        if tgt["主题"] != event["主题"] or tgt["事项"] != event["事项"]:
            raise RecordDataError("专属事件目标事项不一致")
        if tgt["kind"] != "提议":
            raise RecordDataError("暂存版本不得被同意或异议")
        if event["操作人"] == tgt["操作人"]:
            raise RecordDataError("提议人不得自签同意或异议")
    items = {}
    for key, versions in by_key.items():
        indeg = {eid: len(event["父"]) for eid, event in versions.items()}
        queue = [eid for eid, deg in indeg.items() if deg == 0]
        visited = 0
        while queue:
            cur = queue.pop()
            visited += 1
            for child in children[key].get(cur, ()):
                indeg[child] -= 1
                if indeg[child] == 0:
                    queue.append(child)
        if visited != len(versions):
            raise RecordDataError("专属事件版本关系存在环")
        heads = sorted(
            eid for eid in versions
            if not (children[key].get(eid, set()) & set(versions))
        )
        items[key] = {"versions": set(versions), "heads": heads}
    return items


def _head_id(item_info, topic, item):
    if len(item_info["heads"]) > 1:
        raise ConflictError(f"事项 {topic}/{item} 存在并发冲突（同父多分支），请重新提议解决")
    if not item_info["heads"]:
        raise RecordDataError("事项缺少有效版本")
    return item_info["heads"][0]


def _dissent_notes(state, head_id):
    notes = {
        event["口径说明"]
        for event in state["events"].values()
        if event["kind"] == "异议" and event["目标"] == head_id
    }
    return sorted(notes)


def _compose_scope(head, notes):
    if not notes:
        return head["口径"]
    parts = ["原提议：" + head["口径"]]
    parts.extend("异议：" + note for note in notes)
    return "；".join(parts)


def _derive_conflict_item(state, key, info):
    branches = []
    handlings = set()
    for index, head_id in enumerate(info["heads"], 1):
        head = state["events"][head_id]
        handlings.add(head["处理"])
        if head["kind"] == "暂存":
            detail = "暂存（处理：{}）：{}".format(head["处理"], head["口径"])
        else:
            notes = _dissent_notes(state, head_id)
            detail = "提议（处理：{}）：{}".format(
                head["处理"], _compose_scope(head, notes))
        branches.append("分支{}[{}]：{}".format(index, head_id[:8], detail))
    handling = next(iter(handlings)) if len(handlings) == 1 else "待补资料"
    return {
        "主题": key[0],
        "事项": key[1],
        "口径": "并发冲突（同父多分支，待重新提议合并）：" + "；".join(branches),
        "处理": handling,
        "状态": "有分歧",
        "我已确认": False,
        "人数": 0,
    }


def _derive_item(state, key):
    info = state["items"].get(key)
    if info is None:
        return None
    if len(info["heads"]) > 1:
        return _derive_conflict_item(state, key, info)
    head_id = _head_id(info, key[0], key[1])
    head = state["events"][head_id]
    actor = state["actor"]
    if head["kind"] == "暂存":
        return {
            "主题": head["主题"],
            "事项": head["事项"],
            "口径": head["口径"],
            "处理": head["处理"],
            "状态": "待补充",
            "我已确认": False,
            "人数": 0,
        }
    agree = set()
    dissent = set()
    for event in state["events"].values():
        if event["kind"] in ("同意", "异议") and event["目标"] == head_id:
            if event["kind"] == "同意":
                agree.add(event["操作人"])
            else:
                dissent.add(event["操作人"])
    confirmed = ({head["操作人"]} | agree) - dissent
    if dissent:
        status = "有分歧"
    elif len(confirmed) >= 2:
        status = "已确认"
    else:
        status = "待另一人确认"
    return {
        "主题": head["主题"],
        "事项": head["事项"],
        "口径": _compose_scope(head, _dissent_notes(state, head_id)),
        "处理": head["处理"],
        "状态": status,
        "我已确认": actor in confirmed,
        "人数": len(confirmed),
    }


def load(client):
    """读取当前绑定账本中专属追加事件还原出的当前事项列表。

    并发同父多头事项以“有分歧”返回并在口径中列出各分支，不阻塞其他事项。
    """
    state = _read_all(client)
    out = []
    for key in sorted(state["items"], key=lambda k: (TOPICS.index(k[0]), k[1])):
        out.append(_derive_item(state, key))
    return out


def _target_sets(state, head_id):
    agree = set()
    dissent = set()
    for event in state["events"].values():
        if event["kind"] in ("同意", "异议") and event["目标"] == head_id:
            if event["kind"] == "同意":
                agree.add(event["操作人"])
            else:
                dissent.add(event["操作人"])
    return agree, dissent


def _digest_plan(action, actor, ledger, topic, item, heads, parsed, event, current):
    payload = {
        "v": 1,
        "动作": action,
        "身份": actor,
        "账本": ledger,
        "主题": topic,
        "事项": item,
        "当前版本": list(heads),
        "当前状态": current["状态"] if current else None,
        "请求": parsed,
        "拟追加": event,
    }
    return _sha256(_canonical(payload))[:16]


def _plan(client, action, data):
    parsed = _parse_input(action, data)
    state = _read_all(client)
    actor = state["actor"]
    ledger = state["ledger"]
    topic = parsed["主题"]
    item = parsed["事项"]
    key = (topic, item)
    info = state["items"].get(key)
    conflict = bool(info and len(info["heads"]) > 1)
    heads = sorted(info["heads"]) if info else []
    if conflict and action != "提议":
        raise ConflictError("该事项存在并发冲突，请先重新提议合并")
    current = _derive_item(state, key) if info else None
    plan = {
        "action": action,
        "parsed": parsed,
        "state": state,
        "actor": actor,
        "ledger": ledger,
        "topic": topic,
        "item": item,
        "key": key,
        "conflict": conflict,
        "heads": heads,
        "current": current,
        "append": True,
        "event": None,
        "target": None,
        "new_status": None,
        "new_count": None,
        "new_mine": None,
        "note": None,
    }
    if action in ("暂存", "提议"):
        if action == "暂存" and info and not conflict and current is not None:
            head = state["events"][heads[0]]
            if head["kind"] != "暂存":
                raise BriefingError("该事项已有提议记录，暂存不能覆盖，请使用提议修订")
            if head["口径"] == parsed["口径"] and head["处理"] == parsed["处理"]:
                plan["append"] = False
                plan["new_status"] = current["状态"]
                plan["new_count"] = current["人数"]
                plan["new_mine"] = current["我已确认"]
                plan["note"] = "当前暂存内容相同，无需重复写入"
                return _finish_plan(plan)
        if (action == "提议" and info and not conflict and current is not None):
            head = state["events"][heads[0]]
            if (head["kind"] == "提议"
                    and head["口径"] == parsed["口径"]
                    and head["处理"] == parsed["处理"]
                    and current["状态"] in ("待另一人确认", "已确认")):
                plan["append"] = False
                plan["new_status"] = current["状态"]
                plan["new_count"] = current["人数"]
                plan["new_mine"] = current["我已确认"]
                plan["note"] = "当前版本内容与处理相同，无需重复提议（不重置确认）"
                return _finish_plan(plan)
        if action == "暂存":
            parents = [heads[0]] if heads else []
        else:
            parents = list(heads)
        body = {
            "v": SCHEMA_VERSION,
            "kind": action,
            "主题": topic,
            "事项": item,
            "口径": parsed["口径"],
            "处理": parsed["处理"],
            "父": parents,
            "操作人": actor,
            "账本": ledger,
        }
        event = _seal_event(body)
        plan["event"] = event
        if action == "暂存":
            plan["new_status"] = "待补充"
            plan["new_count"] = 0
            plan["new_mine"] = False
        else:
            plan["new_status"] = "待另一人确认"
            plan["new_count"] = 1
            plan["new_mine"] = True
        if conflict:
            plan["note"] = f"并发冲突：将基于 {len(heads)} 个并列分支重新提议合并"
        return _finish_plan(plan)

    if not info:
        raise BriefingError("该事项尚未登记，请先提议")
    if conflict:
        raise ConflictError("该事项存在并发冲突，请先重新提议合并")
    if len(info["heads"]) != 1:
        raise RecordDataError("事项版本状态异常")
    head_id = info["heads"][0]
    head = state["events"][head_id]
    if head["kind"] != "提议":
        raise BriefingError("该事项尚为暂存（待补充），请先提议")
    if actor == head["操作人"]:
        if action == "同意":
            raise BriefingError("提议人不能自己同意自己的提议，需另一不同用户确认")
        raise BriefingError("提议人不能对自己的提议提出异议，请重新提议")
    agree, dissent = _target_sets(state, head_id)
    plan["target"] = head_id
    if action == "同意":
        if actor in dissent:
            raise BriefingError("你已对该版本提出异议，请重新提议")
        if dissent:
            raise ConflictError("该版本存在异议（有分歧），请重新提议")
        if actor in agree:
            plan["append"] = False
            plan["new_status"] = current["状态"]
            plan["new_count"] = current["人数"]
            plan["new_mine"] = True
            plan["note"] = "你已确认该版本，无需重复写入"
            return _finish_plan(plan)
        body = {
            "v": SCHEMA_VERSION,
            "kind": "同意",
            "主题": topic,
            "事项": item,
            "目标": head_id,
            "操作人": actor,
            "账本": ledger,
        }
        event = _seal_event(body)
        confirmed = ({head["操作人"]} | agree | {actor}) - dissent
        plan["event"] = event
        plan["new_status"] = "已确认" if len(confirmed) >= 2 else "待另一人确认"
        plan["new_count"] = len(confirmed)
        plan["new_mine"] = True
        return _finish_plan(plan)
    # 异议
    if actor in dissent:
        plan["append"] = False
        plan["new_status"] = current["状态"]
        plan["new_count"] = current["人数"]
        plan["new_mine"] = False
        plan["note"] = "你已对该版本提出异议，无需重复写入"
        return _finish_plan(plan)
    body = {
        "v": SCHEMA_VERSION,
        "kind": "异议",
        "主题": topic,
        "事项": item,
        "目标": head_id,
        "口径说明": parsed["口径说明"],
        "操作人": actor,
        "账本": ledger,
    }
    event = _seal_event(body)
    confirmed = ({head["操作人"]} | agree) - (dissent | {actor})
    plan["event"] = event
    plan["new_status"] = "有分歧"
    plan["new_count"] = len(confirmed)
    plan["new_mine"] = False
    return _finish_plan(plan)


def _finish_plan(plan):
    plan["digest"] = _digest_plan(
        plan["action"], plan["actor"], plan["ledger"],
        plan["topic"], plan["item"], plan["heads"], plan["parsed"],
        plan["event"], plan["current"],
    )
    return plan


def _input_from_event(event):
    kind = event["kind"]
    if kind in ("暂存", "提议"):
        return {
            "主题": event["主题"],
            "事项": event["事项"],
            "口径": event["口径"],
            "处理": event["处理"],
        }
    if kind == "同意":
        return {"主题": event["主题"], "事项": event["事项"]}
    return {
        "主题": event["主题"],
        "事项": event["事项"],
        "口径说明": event["口径说明"],
    }


def verify_append_event(client, setting_item, value):
    """专属追加写前校验：严格结构、编号、当前身份/账本、目标与只读计划完全一致。

    可被 账本接口.Client.append_briefing_event 调用；已存在的同编号同内容事件幂等返回。
    """
    if not isinstance(setting_item, str) or not setting_item.startswith(PREFIX):
        raise BriefingError("只允许追加业务摸底专属设置项")
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise BriefingError("业务摸底事件文本非法")
    try:
        payload = json.loads(value)
    except ValueError:
        raise BriefingError("业务摸底事件必须是有效 JSON") from None
    if not isinstance(payload, dict):
        raise BriefingError("业务摸底事件必须是 JSON 对象")
    if value != _canonical(payload):
        raise BriefingError("业务摸底事件内容不是规范格式")
    state = _read_all(client)
    suffix = setting_item[len(PREFIX):]
    event = _validate_event(payload, suffix, state["ledger"])
    if event["操作人"] != state["actor"]:
        raise BriefingError("事件操作人与当前已验证身份不一致，禁止写入伪造执行者")
    existing = state["events"].get(event["id"])
    if existing is not None:
        if existing != event:
            raise RecordDataError("专属事件编号重复且内容不一致")
        return {
            "existing": True,
            "event": event,
            "actor": state["actor"],
            "ledger": state["ledger"],
            "record_id": state["record_ids"].get(event["id"]),
        }
    data = _input_from_event(event)
    plan = _plan(client, event["kind"], data)
    if not plan["append"] or plan["event"] != event:
        raise BriefingError(
            "事件与当前状态重算的只读计划不一致，禁止写入非当前目标或非法动作")
    if plan["actor"] != state["actor"] or plan["ledger"] != state["ledger"]:
        raise BriefingError("当前身份或账本在核对期间发生变化，已停止")
    return {
        "existing": False,
        "event": event,
        "actor": plan["actor"],
        "ledger": plan["ledger"],
    }


def _verify_applied_state(state, actor, ledger, event):
    if state["actor"] != actor or state["ledger"] != ledger:
        raise BriefingError(
            "写入后身份或绑定发生变化，请先运行查看确认当前状态后再决定是否重试")
    if state["events"].get(event["id"]) != event:
        raise ConflictError(
            "写入后读回未找到本次事件，请先运行查看确认当前状态后再决定是否重试")
    info = state["items"].get((event["主题"], event["事项"]))
    if info and len(info["heads"]) > 1:
        raise ConflictError(
            "追加后读回发现并发冲突（同父多分支），本次事件已保留，"
            "请先运行查看核对后重新提议解决")
    if event["kind"] in ("暂存", "提议"):
        if not info or info["heads"] != [event["id"]]:
            raise ConflictError(
                "追加后读回发现并发冲突：事项版本被并发修改，本次事件已保留，"
                "请先运行查看核对后重新提议")
        return
    target = event["目标"]
    if not info or info["heads"] != [target]:
        raise ConflictError(
            f"追加后读回发现并发冲突：事项版本已变化，本次{event['kind']}未作用于当前版本，"
            "本次事件已保留，请先运行查看核对后重新提议")
    agree, dissent = _target_sets(state, target)
    if event["kind"] == "同意":
        if actor not in agree or actor in dissent:
            raise ConflictError(
                "追加后读回未确认本次同意生效，请先运行查看确认当前状态后再决定是否重试")
    else:
        if actor not in dissent:
            raise ConflictError(
                "追加后读回未确认本次异议生效，请先运行查看确认当前状态后再决定是否重试")


def verify_after_append(client, event, actor, ledger):
    """专属追加写后读回核对：冲突/缺失/版本变化都失败关闭。"""
    state = _read_all(client)
    _verify_applied_state(state, actor, ledger, event)


def _preview_lines(plan):
    lines = ["预演（未写入）：" + plan["action"]]
    lines.append("主题：" + _safe(plan["topic"]))
    lines.append("事项：" + _safe(plan["item"]))
    current = plan["current"]
    if current is None:
        lines.append("当前：尚无记录")
    else:
        lines.append(
            "当前：状态={}；处理={}；人数={}；我已确认={}".format(
                current["状态"], current["处理"], current["人数"],
                "是" if current["我已确认"] else "否"))
        # 当前口径全文：有分歧时已包含原提议与全部异议说明，供答复者核对同一版本。
        lines.append("当前口径：" + _safe(current["口径"]))
        if plan["conflict"]:
            lines.append(
                "当前并发冲突：{} 个并列分支，本次提议将合并全部并列分支".format(
                    len(plan["heads"])))
    if plan["action"] in ("暂存", "提议"):
        lines.append("拟登记口径：" + _safe(plan["parsed"]["口径"]))
        lines.append("拟登记处理：" + _safe(plan["parsed"]["处理"]))
    elif plan["action"] == "异议":
        lines.append("异议说明：" + _safe(plan["parsed"]["口径说明"]))
    if plan["note"]:
        lines.append("说明：" + _safe(plan["note"]))
    if plan["append"]:
        lines.append(
            "影响：{} → {}（人数 {}，我已确认={}）".format(
                "尚无记录" if current is None else current["状态"],
                plan["new_status"], plan["new_count"],
                "是" if plan["new_mine"] else "否",
            ))
    else:
        lines.append("影响：无变更，不写入")
    lines.append("本次摘要：" + plan["digest"])
    lines.append("确认方式：重新执行同一命令并加 --确认 " + plan["digest"])
    return lines


def _apply_plan(client, plan):
    if not plan["append"]:
        fresh = _plan(client, plan["action"], plan["parsed"])
        if fresh["digest"] != plan["digest"]:
            raise ConflictError("当前状态已变化（并发冲突），请重新预演")
        return _derive_item(fresh["state"], fresh["key"]), "无需写入，当前状态未变"
    event = plan["event"]
    setting_item = PREFIX + event["id"]
    value = _canonical(event)
    append_fn = getattr(client, "append_briefing_event", None)
    if not callable(append_fn):
        raise BriefingError("账本客户端不支持业务摸底专属追加")
    try:
        append_fn(setting_item, value)
    except Exception as exc:  # noqa: BLE001
        raise BriefingError(
            "追加结果未确认（可能已写入），请先运行查看确认当前状态后再决定是否重试："
            + _safe(str(exc))) from None
    try:
        fresh = _read_all(client)
    except Exception as exc:  # noqa: BLE001
        raise BriefingError(
            "追加已发出但读回临时失败，请先运行查看确认当前状态后再决定是否重试："
            + _safe(str(exc))) from None
    _verify_applied_state(fresh, plan["actor"], plan["ledger"], event)
    derived = _derive_item(fresh, plan["key"])
    return derived, "已写入并读回核对"


def _read_stdin_data():
    raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
    if len(raw) > MAX_STDIN_BYTES:
        raise BriefingError("标准输入数据过大")
    if not raw:
        raise BriefingError("标准输入没有数据")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise BriefingError("标准输入不是有效 UTF-8") from None
    try:
        data = json.loads(text)
    except ValueError:
        raise BriefingError("标准输入不是有效 JSON") from None
    if not isinstance(data, dict):
        raise BriefingError("输入必须是 JSON 对象")
    return data


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="摸底记录.py", description="业务摸底记录（账本专属追加事件，双人确认）")
    sub = parser.add_subparsers(dest="命令")
    sub.add_parser("查看", help="只读查看当前事项")
    for name in ("暂存", "提议", "同意", "异议"):
        p = sub.add_parser(name, help=name)
        p.add_argument("--数据", dest="数据", required=True, help="标准输入 JSON，固定传 -")
        p.add_argument("--确认", dest="确认", default=None, help="预演摘要")
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.命令:
        parser.print_usage(sys.stderr)
        return 2
    try:
        client = _api.Client()
        if args.命令 == "查看":
            items = load(client)
            print(json.dumps(items, ensure_ascii=False, indent=2))
            return 0
        if args.数据 != "-":
            raise BriefingError("--数据 只接受 -（标准输入）")
        data = _read_stdin_data()
        plan = _plan(client, args.命令, data)
        if args.确认 is None:
            for line in _preview_lines(plan):
                print(_safe(line))
            return 0
        confirm = args.确认
        if not isinstance(confirm, str) or not DIGEST_RE.fullmatch(confirm):
            raise BriefingError("确认摘要格式非法")
        if not hmac.compare_digest(confirm, plan["digest"]):
            raise BriefingError("确认摘要与当前预演不一致或已过期，请重新预演后再确认")
        item, message = _apply_plan(client, plan)
        print("结果：" + _safe(message))
        print("状态：" + item["状态"])
        print("处理：" + item["处理"])
        print("人数：{}".format(item["人数"]))
        print("我已确认：" + ("是" if item["我已确认"] else "否"))
        return 0
    except BriefingError as exc:
        print("错误：" + _safe(str(exc)), file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print("错误：" + _safe(str(exc)), file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print("错误：执行异常（" + exc.__class__.__name__ + "）", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
