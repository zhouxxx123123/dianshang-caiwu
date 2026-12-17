#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务摸底与现有脚本的轻量联动。

只调用冻结合同：业务摸底.assess(client, action, data) 与摸底记录.load。
真实账面读取统一用账本接口.Client，不把 post_io.Client 直接作摸底读者。
"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

ASSESS_KEYS = frozenset({"提问", "提醒", "阻断", "利润完整性"})
PROFIT_STATES = frozenset({"未发现缺口", "利润不完整"})


class 摸底读取错误(RuntimeError):
    """摸底读取或返回结构不符合合同时抛出；调用方按只写关闭、只读提示处理。"""


def _reader_client(client=None):
    import 账本接口 as api

    if isinstance(client, api.Client):
        return client
    if client is not None:
        try:
            import post_io
            is_post_io = isinstance(client, post_io.Client)
        except Exception:
            is_post_io = False
        if not is_post_io:
            return client
    try:
        return api.Client()
    except Exception as exc:
        raise 摸底读取错误("无法创建账本接口.Client") from exc


def _validate(result):
    if not isinstance(result, dict):
        raise 摸底读取错误("业务摸底返回不是对象")
    if set(result) != ASSESS_KEYS:
        raise 摸底读取错误("业务摸底返回字段不符合约定")
    for key in ("提问", "提醒", "阻断"):
        value = result[key]
        if not isinstance(value, list):
            raise 摸底读取错误(f"业务摸底 {key} 不是列表")
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise 摸底读取错误(f"业务摸底 {key} 含空项或非文本")
    if len(result["提问"]) > 3:
        raise 摸底读取错误("业务摸底 提问 超过 3 条")
    if result["利润完整性"] not in PROFIT_STATES:
        raise 摸底读取错误("业务摸底 利润完整性 取值非法")
    return result


def assess(client, action, data=None):
    """调用合同评估函数并校验结构；读取失败抛摸底读取错误。"""
    if not isinstance(action, str) or not action.strip():
        raise 摸底读取错误("摸底动作名非法")
    reader = _reader_client(client)
    try:
        import 业务摸底
        result = 业务摸底.assess(reader, action, data)
    except 摸底读取错误:
        raise
    except Exception as exc:
        raise 摸底读取错误("业务摸底读取失败") from exc
    return _validate(result)


def _clean_items(items):
    out = []
    seen = set()
    for item in items:
        text = item.strip() if isinstance(item, str) else ""
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def lines(result):
    out = ["【业务摸底】", f"利润完整性：{result['利润完整性']}"]
    seen = set()
    for key, label in (
        ("提问", "提问："),
        ("提醒", "提醒："),
        ("阻断", "阻断（仅影响相关动作）："),
    ):
        items = [item for item in _clean_items(result[key]) if item not in seen]
        if items:
            out.append(label)
            out.extend(f"- {item}" for item in items)
            seen.update(items)
    return out


def show(result, file=None):
    print("\n".join(lines(result)), file=sys.stdout if file is None else file)


def read_failure_text(*, read_only):
    if read_only:
        return "业务摸底读取失败：利润完整性未知，不得视为完整利润；保留原只读结果。"
    return "业务摸底读取失败：利润完整性未知，已阻断写入，不提供可执行摘要，未写入。"


def show_failure(text, file=None):
    stream = sys.stdout if file is None else file
    print("【业务摸底】\n利润完整性：未知（读取失败，不得视为完整利润）\n" + text,
          file=stream)


def blocked(result):
    return bool(result and result.get("阻断"))
