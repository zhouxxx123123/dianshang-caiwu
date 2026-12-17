#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""经营账统一入口：调度 账目/进销/运营/仓配 四模块与只读检查。

写动作默认预演；同参数加 --确认 <摘要> 才执行；删除仅限收支流水且另需 --yes。
业务模块只提供业务参数与白名单步骤，本脚本统一校验、串行、防重、写后回读与失败报告。
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import importlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import 账本接口 as api  # noqa: E402
import 摸底联动  # noqa: E402

MODULE_NAMES = ("账目", "进销", "运营", "仓配")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
RESERVED_DATA_KEYS = frozenset({
    "操作", "步骤", "计划", "操作计划", "待执行", "计划步骤", "字段计划",
    "actions", "steps", "plan",
})
# 各表的月份归属字段：已结账保护按这些字段判断记录属于哪个月。
MONTH_ANCHOR_FIELDS = {
    "收支流水": ("日期",),
    "报销垫付": ("垫付日期",),
    "采购单": ("下单日期",),
    "采购明细": ("到货日期",),
    "订单": ("支付时间",),
    "订单行": ("支付时间",),
    "库存调整": ("日期",),
    "调拨单": ("日期",),
    "置换合作": ("寄出日期",),
    "平台结算单": ("结算日",),
    "日经营": ("日期",),
    "月度经营": ("月份",),
}
DATE_KINDS = (api.KIND_DATETIME, api.KIND_DAY, api.KIND_MONTH)


class _PlanReader:
    """给业务模块的只读视图：只暴露 client.list，不能写入。"""

    def __init__(self, client):
        self._client = client

    def list(self, table, fields):
        return self._client.list(table, fields)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="记一笔.py",
        description="经营账记账入口（写动作默认预演，确认需摘要；删除另需 --yes）",
        allow_abbrev=False,
    )
    parser.add_argument("动作", help="动作中文名；另有只读动作 检查")
    parser.add_argument("--数据", dest="data", default=None, help="业务参数 JSON 文件路径，或 - 从标准输入读取")
    parser.add_argument("--月", dest="month", default=None, help="覆盖 data[\"月\"]，格式 YYYY-MM")
    parser.add_argument("--全部", dest="all_flag", action="store_true", help="覆盖 data[\"全部\"]=true")
    parser.add_argument("--文件", dest="file", default=None, help="覆盖 data[\"文件\"]=路径")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true", help="只预演，不写入")
    parser.add_argument("--确认", dest="confirm", default=None, help="按本次预演摘要确认执行")
    parser.add_argument("--yes", dest="yes", action="store_true", help="删除操作执行时的第二道确认")
    return parser


def _default_state_dir():
    return Path(tempfile.gettempdir()) / f"记一笔-{api.binding_lock_key()}"


def _make_client(client_factory):
    if client_factory is not None:
        return client_factory()
    try:
        return api.Client()
    except (ValueError, RuntimeError, OSError) as exc:
        raise RuntimeError(f"无法创建账本客户端：{exc}") from exc


def _no_duplicate_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"数据 JSON 含重复键：{key}")
        out[key] = value
    return out


def _reject_plan_injection(node, path="数据"):
    if isinstance(node, dict):
        keys = set(node)
        bad = keys & RESERVED_DATA_KEYS
        if bad:
            raise ValueError(f"{path} 含禁止手传的计划字段：{'、'.join(sorted(bad))}")
        if "动作" in keys and "表" in keys:
            raise ValueError(f"{path} 禁止手传操作计划步骤")
        for key, value in node.items():
            _reject_plan_injection(value, f"{path}.{key}")
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            _reject_plan_injection(item, f"{path}[{idx}]")


def _load_data(data_path):
    if data_path is None:
        return {}
    if data_path == "-":
        raw = sys.stdin.read()
    else:
        path = Path(data_path)
        if not path.is_file():
            raise ValueError(f"数据文件不存在：{data_path}")
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"无法读取数据文件：{exc}") from exc
    try:
        obj = json.loads(raw, object_pairs_hook=_no_duplicate_pairs)
    except json.JSONDecodeError as exc:
        raise ValueError(f"数据不是合法 JSON：{exc.msg}") from exc
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(obj, dict):
        raise ValueError("数据必须是 JSON 对象（中文键）")
    for key in obj:
        if not isinstance(key, str) or not key:
            raise ValueError("数据键必须是非空字符串")
    _reject_plan_injection(obj)
    return obj


def _apply_overrides(data, args):
    if args.month is not None:
        data["月"] = args.month
    if args.all_flag:
        data["全部"] = True
    if args.file is not None:
        data["文件"] = args.file
    return data


def _resolve_modules(modules):
    if modules is not None:
        if not isinstance(modules, dict):
            raise RuntimeError("业务模块必须以名称映射提供")
        return dict(modules)
    loaded = {}
    for name in MODULE_NAMES:
        try:
            loaded[name] = importlib.import_module(name)
        except Exception as exc:
            raise RuntimeError(f"无法加载业务模块 {name}：{exc}") from exc
    return loaded


def _validate_modules(module_map):
    if set(module_map) != set(MODULE_NAMES):
        missing = [n for n in MODULE_NAMES if n not in module_map]
        extra = sorted(set(module_map) - set(MODULE_NAMES))
        parts = []
        if missing:
            parts.append("缺少：" + "、".join(missing))
        if extra:
            parts.append("多出：" + "、".join(extra))
        raise RuntimeError("业务模块不完整：" + "；".join(parts))
    dispatch = {}
    for name in MODULE_NAMES:
        module = module_map[name]
        actions = getattr(module, "ACTIONS", None)
        plan_fn = getattr(module, "plan", None)
        if not isinstance(actions, frozenset) or not actions:
            raise RuntimeError(f"模块 {name} 的 ACTIONS 必须是非空 frozenset")
        if not callable(plan_fn):
            raise RuntimeError(f"模块 {name} 缺少可调用 plan")
        for act in actions:
            if not isinstance(act, str) or not act or act != act.strip():
                raise RuntimeError(f"模块 {name} 的动作名非法")
            if act == "检查":
                raise RuntimeError(f"模块 {name} 不得占用保留动作 检查")
            if not CJK_RE.search(act):
                raise RuntimeError(f"模块 {name} 的动作名必须保留中文：{act}")
            if act in dispatch:
                raise RuntimeError(f"动作名重复（{dispatch[act][0]} 与 {name}）：{act}")
            dispatch[act] = (name, module)
    return dispatch


def _step_error(idx, msg):
    return ValueError(f"第 {idx} 步：{msg}")


def _validate_record_id(value, idx):
    if not isinstance(value, str) or not api.RECORD_RE.fullmatch(value):
        raise _step_error(idx, "记录 ID 非法")
    return value


def _validate_fields(table, allowed, fields_raw, idx):
    if not isinstance(fields_raw, dict) or not fields_raw:
        raise _step_error(idx, "字段必须是非空对象")
    out = {}
    for field, value in fields_raw.items():
        if not isinstance(field, str) or not field:
            raise _step_error(idx, "字段名必须是非空字符串")
        if (table, field) in api.SENSITIVE_FIELDS:
            raise _step_error(idx, f"禁止写入敏感字段 {table}.{field}")
        if field not in allowed:
            raise _step_error(idx, f"字段不在业务白名单或属公式/系统字段：{table}.{field}")
        try:
            out[field] = api.normalize_field_value(
                table, field, value, from_plan=True, allow_placeholder=True)
        except ValueError as exc:
            raise _step_error(idx, str(exc)) from exc
    return out


def _check_placeholders(table, fields, create_codes, idx):
    for field, value in fields.items():
        if api.FIELD_SPECS[table].get(field) != api.KIND_LINK:
            continue
        for item in value:
            if not item.startswith("@"):
                continue
            code = item[1:]
            if code not in create_codes:
                raise _step_error(idx, f"关联占位符引用未知或未先创建的代号：{code}")


def _validate_step(module_name, module_tables, step, idx, create_codes):
    if not isinstance(step, dict):
        raise _step_error(idx, "步骤必须是对象")
    act = step.get("动作")
    if act not in ("新增", "修改", "删除"):
        raise _step_error(idx, f"动作非法：{act!r}")
    expected_keys = {
        "新增": {"动作", "表", "代号", "字段"},
        "修改": {"动作", "表", "记录", "字段", "原值"},
        "删除": {"动作", "表", "记录", "原值"},
    }[act]
    if set(step) != expected_keys:
        raise _step_error(idx, "步骤字段必须且只能是 " + "/".join(sorted(expected_keys)))
    table = step.get("表")
    if not isinstance(table, str) or table not in module_tables:
        raise _step_error(idx, f"模块 {module_name} 不允许写表：{table!r}")
    allowed = module_tables[table]
    if act == "删除":
        if table != "收支流水":
            raise _step_error(idx, "删除仅允许收支流水")
        rid = _validate_record_id(step.get("记录"), idx)
        orig = step.get("原值")
        if not isinstance(orig, dict) or not orig:
            raise _step_error(idx, "删除必须提供非空原值快照")
        for field, value in orig.items():
            if not isinstance(field, str) or field not in allowed:
                raise _step_error(idx, f"删除原值含非安全业务字段：{table}.{field!r}")
            try:
                api.ensure_json_serializable(value, f"原值.{field}")
            except ValueError as exc:
                raise _step_error(idx, str(exc)) from exc
        return {"动作": "删除", "表": table, "记录": rid, "原值": copy.deepcopy(orig)}
    if act == "新增":
        code = step.get("代号")
        if not isinstance(code, str) or not api.CODE_RE.fullmatch(code) or len(code) > 64:
            raise _step_error(idx, "代号非法")
        if code in create_codes:
            raise _step_error(idx, f"代号重复：{code}")
        fields = _validate_fields(table, allowed, step.get("字段"), idx)
        _check_placeholders(table, fields, create_codes, idx)
        create_codes.add(code)
        return {"动作": "新增", "表": table, "代号": code, "字段": fields}
    rid = _validate_record_id(step.get("记录"), idx)
    fields = _validate_fields(table, allowed, step.get("字段"), idx)
    orig = step.get("原值")
    if not isinstance(orig, dict) or set(orig) != set(fields):
        raise _step_error(idx, "原值键必须与字段键一一对应")
    for field, value in orig.items():
        try:
            api.ensure_json_serializable(value, f"原值.{field}")
        except ValueError as exc:
            raise _step_error(idx, str(exc)) from exc
    _check_placeholders(table, fields, create_codes, idx)
    return {
        "动作": "修改", "表": table, "记录": rid,
        "字段": fields, "原值": copy.deepcopy(orig),
    }


def _validate_plan(module_name, action, plan):
    if not isinstance(plan, dict):
        raise ValueError("业务模块计划必须是对象")
    if set(plan) != {"说明", "操作", "需过账"}:
        raise ValueError("业务模块计划字段必须且只能是 说明/操作/需过账")
    desc = plan["说明"]
    try:
        api.ensure_json_serializable(desc, "说明")
    except ValueError as exc:
        raise ValueError(f"说明不可序列化：{exc}") from exc
    needs_post = plan["需过账"]
    if not isinstance(needs_post, bool):
        raise ValueError("需过账必须为布尔值")
    ops = plan["操作"]
    if not isinstance(ops, list):
        raise ValueError("操作必须为列表")
    module_tables = api.WRITABLE_BY_MODULE[module_name]
    normalized = []
    create_codes = set()
    for idx, step in enumerate(ops, 1):
        normalized.append(_validate_step(module_name, module_tables, step, idx, create_codes))
    return {"说明": desc, "操作": normalized, "需过账": needs_post}


def _compute_digest(module_name, action, desc, steps, needs_post):
    payload = {
        "目标": {
            "基座": api.bound_base_token(),
            "模块": module_name,
            "动作": action,
        },
        "说明": desc,
        "原步骤": steps,
        "操作状态": {
            "有操作": bool(steps),
            "操作数": len(steps),
            "需过账": needs_post,
        },
    }
    raw = api.canonical_json(payload)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _counts(steps):
    counts = {"新增": 0, "修改": 0, "删除": 0}
    for step in steps:
        counts[step["动作"]] += 1
    return counts


def _counts_text(steps):
    counts = _counts(steps)
    return f"共 {len(steps)} 项（新增 {counts['新增']}、修改 {counts['修改']}、删除 {counts['删除']}）"


def _print_plan_summary(desc, steps, digest, needs_post, *, show_digest=True):
    print("说明：")
    if isinstance(desc, str):
        text = desc if desc else "（无）"
        text = api.redact_identifiers(text)
        for line in text.splitlines() or [""]:
            print(line)
    else:
        print(api.redact_identifiers(json.dumps(
            desc, ensure_ascii=False, indent=2, sort_keys=True)))
    print(f"操作：{_counts_text(steps)}")
    if show_digest:
        print(f"摘要：{digest}")
    else:
        print("摘要：已阻断，不提供可执行摘要")
    print(f"需过账：{'是' if needs_post else '否'}")


def _anchor_date_fields(table):
    return MONTH_ANCHOR_FIELDS.get(table, ())


def _history_fields(table):
    if table == "收支流水":
        return {"摘要", "备注"}
    if table == "订单":
        return {"导入批次"}
    if table == "订单行":
        return {"导入批次", "库存口径"}
    return set()


def _is_history(table, row):
    if table == "收支流水":
        summary = api.cell_text(row.get("摘要"))
        note = api.cell_text(row.get("备注"))
        return (summary.startswith("【历史支出】") or summary.startswith("历史支出")
                or "历史支出" in summary or "历史支出" in note)
    if table == "订单":
        return api.cell_text(row.get("导入批次")).startswith("历史订单")
    if table == "订单行":
        return (api.cell_text(row.get("导入批次")).startswith("历史订单")
                or api.cell_text(row.get("库存口径")) == "历史不出库")
    return False


def _record_problem(record_id, row):
    if not isinstance(row, dict):
        return "返回记录结构非法"
    if not row:
        return "返回空记录"
    actual = row.get("_record_id")
    if not isinstance(actual, str) or not actual:
        return "缺少记录 ID"
    if actual != record_id:
        return f"记录 ID 不一致（返回 {actual}）"
    return None


def _get_record(client, table, record_id, fields):
    field_list = sorted(set(fields))
    if hasattr(client, "get"):
        return client.get(table, record_id, field_list)
    rows = client.list(table, field_list)
    for row in rows:
        if row.get("_record_id") == record_id:
            return row
    return None


def _check_target(client, step, idx, fail):
    table = step["表"]
    act = step["动作"]
    rid = step["记录"]
    needed = set(_history_fields(table))
    needed.update(_anchor_date_fields(table))
    if act == "修改":
        needed.update(step["原值"].keys())
        needed.update(step["字段"].keys())
    else:
        needed.update(api.FIELD_SPECS[table])
    try:
        current = _get_record(client, table, rid, needed)
    except Exception as exc:
        raise fail(f"第 {idx} 步读取目标失败：{exc}") from exc
    if current is None:
        raise fail(f"第 {idx} 步目标记录不存在：{table}.{rid}")
    if not isinstance(current, dict):
        raise fail(f"第 {idx} 步目标记录非法（返回记录结构非法）：{table}.{rid}")
    if _is_history(table, current):
        raise fail(f"第 {idx} 步历史记录禁止{act}：{table}.{rid}")
    for field, expected in step["原值"].items():
        if not api.values_equal(table, field, expected, current.get(field)):
            raise fail(f"第 {idx} 步目标记录已变化或原值不一致：{table}.{field}")
    if act == "删除":
        for link_field in ("关联采购单", "关联结算单"):
            if api.cell_link_ids(current.get(link_field)):
                raise fail(f"第 {idx} 步记录关联了{link_field}，禁止删除")
        try:
            claims = client.list("报销垫付", ["关联流水"])
        except Exception as exc:
            raise fail(f"第 {idx} 步读取报销垫付关联失败：{exc}") from exc
        for row in claims:
            if rid in api.cell_link_ids(row.get("关联流水")):
                raise fail(f"第 {idx} 步记录被报销垫付引用，禁止删除")
    return current


def _month_of_value(kind, value):
    if value is None or value == "" or value == []:
        return None
    if kind == api.KIND_MONTH:
        text = api.cell_text(value)
        return text if api.MONTH_RE.fullmatch(text) else None
    if kind == api.KIND_DAY:
        text = api.cell_text(value)
        if api.DATE_ONLY_RE.fullmatch(text):
            return text[:7]
        return None
    # 调用方仅在 kind in DATE_KINDS 后传参，剩余的日期类型即 KIND_DATETIME。
    if isinstance(value, str):
        match = re.match(r"^(\d{4}-\d{2})-\d{2}", value)
        if match and api.MONTH_RE.fullmatch(match.group(1)):
            return match.group(1)
    try:
        return api.parse_datetime_any(value).strftime("%Y-%m")
    except ValueError:
        return None


def _months_for_step(step, current):
    table = step["表"]
    if table not in MONTH_ANCHOR_FIELDS:
        return set()
    anchors = set(_anchor_date_fields(table))
    fields = step.get("字段") or {}
    months = set()

    def add_month(field, value):
        kind = api.FIELD_SPECS[table].get(field)
        if kind not in DATE_KINDS:
            return
        month = _month_of_value(kind, value)
        if month:
            months.add(month)

    if step["动作"] == "新增":
        anchor_seen = False
        for field in anchors:
            if field in fields:
                anchor_seen = True
                add_month(field, fields[field])
        if not anchor_seen:
            for field, value in fields.items():
                add_month(field, value)
        return months
    if current:
        for field in anchors:
            add_month(field, current.get(field))
    if step["动作"] == "修改":
        for field, value in fields.items():
            add_month(field, value)
            if current:
                kind = api.FIELD_SPECS[table].get(field)
                if kind in DATE_KINDS:
                    old = _month_of_value(kind, current.get(field))
                    if old:
                        months.add(old)
    return months


def _closed_months(client):
    rows = client.list("月度经营", ["月份", "结账状态"])
    closed = set()
    for row in rows:
        month = api.cell_text(row.get("月份")).strip()
        status = api.cell_text(row.get("结账状态")).strip()
        if month and status == "已结账":
            closed.add(month)
    return closed


def _preflight(client, steps):
    closed_cache = None
    delete_snapshots = []
    for idx, step in enumerate(steps, 1):
        current = None
        if step["动作"] in ("修改", "删除"):
            current = _check_target(client, step, idx, ValueError)
        months = _months_for_step(step, current)
        if months:
            if closed_cache is None:
                try:
                    closed_cache = _closed_months(client)
                except Exception as exc:
                    raise RuntimeError(f"读取月度结账状态失败：{exc}") from exc
            for month in sorted(months):
                if month in closed_cache:
                    raise ValueError(
                        f"第 {idx} 步：{month} 已结账，禁止{step['动作']}")
        if step["动作"] in ("修改", "删除"):
            problem = _record_problem(step["记录"], current)
            if problem:
                raise ValueError(
                    f"第 {idx} 步目标记录非法：{step['表']}.{step['记录']}（{problem}）")
        if step["动作"] == "删除":
            table = step["表"]
            snapshot = {
                field: current.get(field)
                for field in sorted(api.FIELD_SPECS[table])
            }
            delete_snapshots.append({
                "表": table, "记录": step["记录"], "原值": snapshot,
            })
    return {"删除前值": delete_snapshots}


def _resolve_links(table, fields, code_to_rid, idx):
    out = {}
    for field, value in fields.items():
        if api.FIELD_SPECS[table].get(field) != api.KIND_LINK:
            out[field] = value
            continue
        resolved = []
        for item in value:
            if item.startswith("@"):
                code = item[1:]
                resolved.append(code_to_rid[code])
            else:
                resolved.append(item)
        out[field] = resolved
    return out


def _readback_check(client, table, rid, expected_fields, idx):
    try:
        row = _get_record(client, table, rid, expected_fields.keys())
    except Exception as exc:
        raise RuntimeError(f"第 {idx} 步写后读回失败：{exc}") from exc
    if row is None:
        raise RuntimeError(f"第 {idx} 步写后读不回记录：{table}.{rid}")
    problem = _record_problem(rid, row)
    if problem:
        raise RuntimeError(
            f"第 {idx} 步写后读回记录非法：{table}.{rid}（{problem}）")
    for field, expected in expected_fields.items():
        if not api.values_equal(table, field, expected, row.get(field)):
            raise RuntimeError(f"第 {idx} 步写后读回不一致：{table}.{field}")


def _execute_steps(client, steps, done, on_progress):
    code_to_rid = {}

    def progress(idx, phase):
        on_progress(idx, phase, done)

    def run_create(idx, step, table):
        code = step["代号"]
        fields = _resolve_links(table, step["字段"], code_to_rid, idx)
        try:
            rid = client.create(table, fields)
        except Exception as exc:
            raise RuntimeError(f"第 {idx} 步新增失败：{exc}") from exc
        if not isinstance(rid, str) or not api.RECORD_RE.fullmatch(rid):
            raise RuntimeError(f"第 {idx} 步新增未返回有效记录 ID")
        done.append({"动作": "新增", "表": table, "记录": rid, "代号": code})
        code_to_rid[code] = rid
        progress(idx, "已落表")
        _readback_check(client, table, rid, fields, idx)

    def run_update(idx, step, table):
        rid = step["记录"]
        fields = _resolve_links(table, step["字段"], code_to_rid, idx)
        try:
            client.update(table, rid, fields)
        except Exception as exc:
            raise RuntimeError(f"第 {idx} 步修改失败：{exc}") from exc
        done.append({"动作": "修改", "表": table, "记录": rid})
        progress(idx, "已落表")
        _readback_check(client, table, rid, fields, idx)

    def run_delete(idx, step, table):
        rid = step["记录"]
        try:
            client.delete(table, rid)
        except Exception as exc:
            raise RuntimeError(f"第 {idx} 步删除失败：{exc}") from exc
        done.append({"动作": "删除", "表": table, "记录": rid})
        progress(idx, "已落表")
        try:
            row = _get_record(client, table, rid, ["摘要"])
        except Exception as exc:
            raise RuntimeError(f"第 {idx} 步删除后无法读回确认：{exc}") from exc
        if row is not None:
            problem = _record_problem(rid, row)
            if problem:
                raise RuntimeError(
                    f"第 {idx} 步删除后读回记录非法：{table}.{rid}（{problem}）")
            raise RuntimeError(f"第 {idx} 步删除后仍能读回记录：{table}.{rid}")

    runners = {"新增": run_create, "修改": run_update, "删除": run_delete}
    for idx, step in enumerate(steps, 1):
        act = step["动作"]
        table = step["表"]
        if act in ("修改", "删除"):
            current = _check_target(client, step, idx, RuntimeError)
            problem = _record_problem(step["记录"], current)
            if problem:
                raise RuntimeError(
                    f"第 {idx} 步目标记录非法：{table}.{step['记录']}（{problem}）")
        progress(idx, "开始")
        runners[act](idx, step, table)
        progress(idx, "完成")
    return done


class _WriteLock:
    def __init__(self, state_dir):
        self.state_dir = Path(state_dir)
        self.fd = None
        self.path = self.state_dir / "写入.lock"

    def __enter__(self):
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.state_dir, 0o700)
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
            raise ValueError("同机另一次写入正在进行，拒绝并发执行") from exc
        except OSError as exc:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
            raise RuntimeError(f"无法创建写入锁：{exc}") from exc
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
            self.fd = None
        return False


def _receipt_path(state_dir, digest):
    return Path(state_dir) / f"回执-{digest}.json"


def _write_receipt(state_dir, digest, payload):
    path = _receipt_path(state_dir, digest)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _format_done(done):
    if not done:
        return "无"
    parts = []
    for item in done:
        if not isinstance(item, dict):
            continue
        code = f"（代号 {item['代号']}）" if item.get("代号") else ""
        record = api.redact_identifiers(str(item.get("记录") or ""))
        parts.append(f"{item.get('动作')} {item.get('表')} {record}{code}")
    return "；".join(parts) if parts else "无"


def _reject_existing_receipt(state_dir, digest):
    path = _receipt_path(state_dir, digest)
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    status = data.get("状态") if isinstance(data, dict) else None
    done = data.get("已完成") if isinstance(data, dict) else []
    if status == "已完成":
        raise ValueError(f"该摘要已执行完成，拒绝重复执行（回执：{path}）")
    step = None
    if isinstance(data, dict):
        step = data.get("正在执行步骤") or data.get("中断步骤")
    step_text = f"中断步骤：第 {step} 步（该步结果未确认）；" if step else ""
    raise ValueError(
        f"该摘要上次写入状态为「{status or '未知'}」，拒绝盲重试；"
        f"{step_text}已完成：{_format_done(done)}；"
        f"核对办法：按已完成步骤在飞书表核对，人工确认后重新预演；回执：{path}"
    )


def _run_check(client):
    base = client.base_info()
    base_meta = base.get("base") if isinstance(base, dict) and isinstance(base.get("base"), dict) else base
    tables = client.tables()
    table_map = api.bound_table_ids()
    expected = set(table_map)
    actual = set(tables)
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    mismatched = [
        name for name in sorted(expected & actual)
        if (tables.get(name) or {}).get("id") != table_map[name]
    ]
    if missing or extra or mismatched:
        parts = []
        if missing:
            parts.append("缺少表：" + "、".join(missing))
        if extra:
            parts.append("多出表：" + "、".join(extra))
        if mismatched:
            parts.append("表映射不一致：" + "、".join(mismatched))
        raise RuntimeError("目标表核对失败：" + "；".join(parts))
    counts = {name: (tables.get(name) or {}).get("records_count") for name in table_map}
    monthly = client.list("月度经营", ["月份", "结账状态"])
    products = client.list("商品", ["规格ID", "标准大货成本"])
    gaps = []
    if counts.get("库存余额") == 0:
        gaps.append("库存余额 0 行（期初库存未建立）")
    if counts.get("库存成本流水") == 0:
        gaps.append("库存成本流水 0 行")
    if counts.get("采购单") == 0 or counts.get("采购明细") == 0:
        gaps.append(
            f"采购单 {counts.get('采购单')} 行、采购明细 {counts.get('采购明细')} 行")
    month_status = {}
    for row in monthly:
        month = api.cell_text(row.get("月份")).strip()
        if month:
            month_status[month] = api.cell_text(row.get("结账状态")).strip()
    blank_months = []
    open_months = []
    for month in sorted(month_status):
        status = month_status.get(month, "")
        if status == "":
            blank_months.append(month)
        elif status != "已结账":
            open_months.append(f"{month}（{status}）")
    if blank_months:
        gaps.append("、".join(blank_months) + " 结账状态空")
    if open_months:
        gaps.append("、".join(open_months) + " 未结账")
    missing_cost = 0
    for row in products:
        if api.cell_text(row.get("标准大货成本")) == "":
            missing_cost += 1
    if missing_cost:
        gaps.append(f"缺标准大货成本 {missing_cost} 个规格")
    key_names = (
        "商品", "订单", "订单行", "收支流水", "采购单", "采购明细",
        "库存余额", "库存成本流水", "月度经营", "日经营",
    )
    count_text = "、".join(
        f"{name} {counts.get(name) if counts.get(name) is not None else '未知'}"
        for name in key_names
    )
    title = base_meta.get("name") if isinstance(base_meta, dict) else None
    print("目标：" + (api.redact_text(title) if isinstance(title, str) and title.strip() else "经营账"))
    print("账户：用户态可读（--as user）")
    print("表：23/23 可读，映射一致")
    print("关键表计数：" + count_text)
    print("开账缺口：" + ("；".join(gaps) if gaps else "无"))
    return 0


def _assess_for_action(client, action, data, *, read_only):
    try:
        result = 摸底联动.assess(client, action, data)
    except 摸底联动.摸底读取错误 as exc:
        text = 摸底联动.read_failure_text(read_only=read_only)
        if read_only:
            摸底联动.show_failure(text, sys.stdout)
            return None
        raise ValueError(text) from exc
    摸底联动.show(result, sys.stdout)
    return result


def _run_action(args, client_factory, modules, state_dir):
    action = args.动作
    if action == "检查":
        if (args.data is not None or args.month is not None or args.all_flag
                or args.file is not None or args.dry_run
                or args.confirm is not None or args.yes):
            raise ValueError("检查 不接受业务参数或确认参数")
        client = _make_client(client_factory)
        _assess_for_action(client, "检查", None, read_only=True)
        return _run_check(client)

    if args.dry_run and args.confirm is not None:
        raise ValueError("--dry-run 与 --确认 不能同时使用")
    if args.month is not None and not api.MONTH_RE.fullmatch(args.month):
        raise ValueError("--月 格式必须为 YYYY-MM")
    confirm = None
    if args.confirm is not None:
        if not isinstance(args.confirm, str) or not args.confirm.strip():
            raise ValueError("--确认 必须提供本次摘要")
        confirm = args.confirm.strip()
        if not DIGEST_RE.fullmatch(confirm):
            raise ValueError("--确认 摘要格式不正确")
    if args.yes and confirm is None:
        raise ValueError("--yes 只能与 --确认 一起用于删除")

    data = _apply_overrides(_load_data(args.data), args)
    module_map = _resolve_modules(modules)
    dispatch = _validate_modules(module_map)
    if action not in dispatch:
        raise ValueError(f"未知动作：{action}")
    module_name, module = dispatch[action]
    client = _make_client(client_factory)
    reader = _PlanReader(client)

    def build_plan():
        fresh_data = copy.deepcopy(data)
        try:
            raw_plan = module.plan(reader, action, fresh_data)
        except ValueError:
            raise
        except Exception as exc:
            raise RuntimeError(f"业务模块计划失败：{exc}") from exc
        normalized = _validate_plan(module_name, action, raw_plan)
        digest = _compute_digest(
            module_name, action, normalized["说明"],
            normalized["操作"], normalized["需过账"])
        return normalized, digest

    if confirm is None:
        plan, digest = build_plan()
        desc = plan["说明"]
        steps = plan["操作"]
        needs_post = plan["需过账"]
        write_related = bool(steps) or bool(needs_post)
        assessment = _assess_for_action(
            client, action, data, read_only=not write_related)
        blocked = bool(write_related and 摸底联动.blocked(assessment))
        delete_count = sum(1 for step in steps if step["动作"] == "删除")
        if steps:
            _preflight(client, steps)
            _print_plan_summary(desc, steps, digest, needs_post,
                                show_digest=not blocked)
            if blocked:
                print("状态：预演（已登记未决事项阻断相关动作），未写入；不提供可执行摘要。")
            else:
                print("状态：预演，未写入。确认无误后使用同参数加 --确认 <摘要> 执行。")
                if delete_count:
                    print("提示：本次包含删除操作，执行时还必须加 --yes；删除前值会在执行确认时留存。")
        else:
            _print_plan_summary(desc, steps, digest, needs_post,
                                show_digest=not blocked)
            if blocked:
                print("状态：只读或 0 项操作（含阻断提示），不执行写入；不提供可执行摘要。")
            else:
                print("状态：只读或 0 项操作，不执行写入；--确认 不适用。")
        return 0

    work_dir = Path(state_dir) if state_dir is not None else _default_state_dir()
    with _WriteLock(work_dir):
        _reject_existing_receipt(work_dir, confirm)
        plan, digest = build_plan()
        if digest != confirm:
            raise ValueError("摘要与重新预演不一致（账面或业务参数已变化），未写入；请重新预演")
        desc = plan["说明"]
        steps = plan["操作"]
        needs_post = plan["需过账"]
        if not steps:
            raise ValueError("重新预演为 0 项操作，不写入；请重新预演")
        delete_count = sum(1 for step in steps if step["动作"] == "删除")
        if delete_count and not args.yes:
            raise ValueError("本次包含删除操作，确认执行必须同时加 --yes")
        if args.yes and not delete_count:
            raise ValueError("本次没有删除操作，--yes 不适用")
        assessment = _assess_for_action(client, action, data, read_only=False)
        if 摸底联动.blocked(assessment):
            raise ValueError("已登记未决事项阻断相关动作，未写入")
        pre = _preflight(client, steps)
        receipt = {
            "摘要": digest,
            "模块": module_name,
            "动作": action,
            "状态": "写入中",
            "步骤计数": _counts(steps),
            "已完成": [],
            "删除前值": pre["删除前值"],
            "正在执行步骤": None,
        }
        _write_receipt(work_dir, digest, receipt)
        done = []

        def persist_progress(step_idx, phase, progress_done):
            receipt["已完成"] = copy.deepcopy(progress_done)
            if phase == "完成":
                receipt["最后完成步骤"] = step_idx
                receipt["正在执行步骤"] = None
            else:
                receipt["正在执行步骤"] = step_idx
            _write_receipt(work_dir, digest, receipt)

        failure = None
        try:
            _execute_steps(client, steps, done, persist_progress)
        except Exception as exc:
            failure = str(exc) or exc.__class__.__name__
        if failure is not None:
            interrupted = receipt.get("正在执行步骤")
            receipt.update({"状态": "部分完成", "已完成": copy.deepcopy(done), "错误": failure})
            if interrupted is not None:
                receipt["中断步骤"] = interrupted
            receipt["正在执行步骤"] = None
            receipt_error = None
            try:
                _write_receipt(work_dir, digest, receipt)
            except Exception as exc:
                receipt_error = str(exc) or exc.__class__.__name__
            step_text = f"（中断步骤：第 {interrupted} 步，该步结果未确认）" if interrupted is not None else ""
            print(f"错误：写入中止。{api.redact_identifiers(str(failure))}{step_text}",
                  file=sys.stderr)
            print(f"已完成：{_format_done(done)}", file=sys.stderr)
            print("核对办法：按上列已完成步骤在飞书表核对已写入内容；本次不自动删除、不自动重试，请人工核对后重新预演。", file=sys.stderr)
            if receipt_error:
                print(f"回执更新失败：{receipt_error}", file=sys.stderr)
            if pre["删除前值"]:
                print("删除前值已保存在本次回执中。", file=sys.stderr)
            return 1
        receipt.update({"状态": "已完成", "已完成": copy.deepcopy(done)})
        receipt.pop("错误", None)
        receipt["正在执行步骤"] = None
        try:
            _write_receipt(work_dir, digest, receipt)
        except Exception as exc:
            print(f"错误：写入已完成但回执保存失败：{api.redact_identifiers(str(exc))}",
                  file=sys.stderr)
            print(f"已完成：{_format_done(done)}", file=sys.stderr)
            print("核对办法：按上列已完成步骤在飞书表核对；请勿再次确认同一摘要，先重新预演。", file=sys.stderr)
            return 1
        _print_plan_summary(desc, steps, digest, needs_post)
        print("状态：已完成写入，并逐条写后读回核对通过。")
        if delete_count:
            print("删除前值已留存于本次回执。")
        if needs_post:
            print("下一步：成本过账需另行运行 成本.py 预演，再按摘要运行 成本.py 过账；本次未自动过账。")
    return 0


def main(argv=None, *, client_factory=None, modules=None, state_dir=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        action = args.动作
        if not action or action != action.strip():
            raise ValueError("动作名称非法")
        return _run_action(args, client_factory, modules, state_dir)
    except ValueError as exc:
        print(f"错误：{api.redact_identifiers(str(exc))}", file=sys.stderr)
        return 2
    except (RuntimeError, OSError) as exc:
        print(f"错误：{api.redact_identifiers(str(exc))}", file=sys.stderr)
        return 1
    except Exception as exc:  # 最后防线：不打印堆栈，不带出隐私值
        print(f"错误：执行异常：{api.redact_identifiers(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
