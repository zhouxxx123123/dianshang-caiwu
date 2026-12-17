#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账本接入：首次绑定、只读核验与读写门禁。

首次绑定时由助手把飞书多维表格的 /base/ 链接经标准输入传入本脚本：
  --从链接            只读预演（身份核验、23 表精确发现、必要字段校验、摘要）
  --从链接 --确认 <摘要>  复核后原子保存本机绑定
  --核验              按本机绑定只读复核身份、账本与 23 表映射
本模块不保存凭证，不向终端打印链接、账本标识、表标识或身份原值。
"""
from __future__ import annotations

import datetime as _dt
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import 账本绑定 as _binding  # noqa: E402

LedgerError = _binding.LedgerError
NotBoundError = _binding.NotBoundError


class PermissionDenied(LedgerError):
    pass


class LedgerNotFound(LedgerError):
    pass


class SchemaMismatch(LedgerError):
    pass


class IdentityError(LedgerError):
    pass


IDENTITY_KEYS = _binding.IDENTITY_KEYS
TABLE_NAMES = _binding.TABLE_NAMES
BINDING_VERSION = _binding.BINDING_VERSION
DEFAULT_LARK_CANDIDATES = (
    os.path.expanduser("~/.npm-global/bin/lark-cli"),
    os.path.expanduser("~/.local/bin/lark-cli"),
    "/usr/local/bin/lark-cli",
    "/opt/homebrew/bin/lark-cli",
)
READ_COMMANDS = frozenset({
    "+base-get", "+table-list", "+field-list", "+record-list", "+record-get",
})
WRITE_COMMANDS = frozenset({
    "+record-batch-create", "+record-batch-update", "+record-delete",
    "+record-upsert",
})
REQUIRED_FIELDS = {
    "成员": ("姓名", "角色", "状态"),
    "往来单位": ("名称", "类型"),
    "系统设置": ("设置项", "值"),
    "仓库": ("仓库名", "状态"),
    "资金账户": ("账户名", "状态"),
    "包装成本标准": ("材料名", "单价", "单位"),
    "商品": ("款名", "规格ID", "商品ID"),
    "采购单": ("名称", "下单日期", "供应商"),
    "采购明细": ("所属采购单", "货品", "数量", "单价"),
    "订单": ("订单ID", "支付时间", "发货状态", "售后状态"),
    "订单行": ("订单", "订单ID文本", "规格ID", "商品", "件数", "支付金额"),
    "库存调整": ("摘要", "日期", "类型", "货品", "仓库"),
    "调拨单": ("日期", "货品", "数量", "调出仓库", "调入仓库", "状态"),
    "库存成本流水": ("事件编号", "事件内容", "写入状态", "过账时间", "类型", "数量"),
    "置换合作": ("博主昵称", "合作形式", "寄出商品", "数量", "状态"),
    "库存余额": ("货品", "所属仓库"),
    "平台结算单": ("周期", "结算日", "平台应结订单金额", "平台佣金", "实际到账"),
    "收支流水": ("摘要", "日期", "方向", "金额", "分类"),
    "报销垫付": ("事由", "垫付日期", "垫付人", "状态", "还款金额"),
    "日经营": ("日期", "推广花费", "订单已导入", "单号已回填", "已盘点", "平台结算已核"),
    "月度经营": ("月份", "销售目标", "毛利率目标", "推广预算", "结账状态", "结账后调整"),
    "系列经营": ("系列", "销售额"),
    "分账规则": ("分账成员", "比例", "分账基数"),
}
USAGE = """用法:
  python3 -IB scripts/账本接入.py --从链接             从标准输入读飞书 /base/ 链接，只读预演并给出确认摘要
  python3 -IB scripts/账本接入.py --从链接 --确认 <摘要>  复核后保存本机绑定（链接同样经标准输入传入）
  python3 -IB scripts/账本接入.py --核验               身份、绑定与 23 表完全一致才返回 0
  python3 -IB scripts/账本接入.py --help
"""
MAX_LINK_BYTES = 4096
_OFFICIAL_HOST_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:feishu\.cn|larksuite\.com|larkoffice\.com)$",
    re.IGNORECASE,
)
_BASE_PATH_RE = re.compile(r"^/base/([A-Za-z0-9]{16,64})$")


def binding_path():
    return _binding.binding_path()


def load_binding(optional=False):
    return _binding.load_binding(optional=optional)


def _env_module():
    try:
        import 安装环境
    except Exception as exc:  # noqa: BLE001
        raise LedgerError("找不到可用的安装环境模块（安装环境.py）") from exc
    return 安装环境


def _legacy_cli_paths():
    """读取 post_io.LARK_CLI 兼容开关：显式改过的替身路径优先且不回退生产 CLI。"""
    try:
        import post_io
    except Exception:
        return None, None
    return getattr(post_io, "LARK_CLI", None), getattr(post_io, "_DEFAULT_LARK_CLI", None)


def resolve_cli(explicit=None):
    if explicit is not None:
        path = os.path.abspath(str(explicit))
        if not (os.path.isfile(path) and os.access(path, os.X_OK)):
            raise LedgerError("指定的 lark-cli 不可执行")
        return path
    legacy, legacy_default = _legacy_cli_paths()
    if isinstance(legacy, str) and legacy != legacy_default:
        path = os.path.abspath(os.path.expanduser(legacy.strip()))
        if legacy.strip() and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
        raise LedgerError("指定的旧 lark-cli 路径不可执行，未回退到其他 CLI")
    try:
        env = _env_module()
    except LedgerError:
        env = None
    if env is not None:
        path = env.find_cli()
        if (not isinstance(path, str) or not os.path.isabs(path)
                or not os.path.isfile(path) or not os.access(path, os.X_OK)):
            raise LedgerError("安装环境.find_cli 未返回可执行的 lark-cli 绝对路径")
        return path
    candidates = list(DEFAULT_LARK_CANDIDATES)
    if isinstance(legacy, str) and legacy.strip():
        candidates.insert(0, legacy)
    which = shutil.which("lark-cli")
    if which:
        candidates.append(which)
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return os.path.abspath(path)
    raise LedgerError("找不到可执行的 lark-cli（仅使用本机已登录用户）")


def verified_user_identity(cli):
    env = _env_module()
    try:
        ident = env.verified_identity(cli)
    except LedgerError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise IdentityError("身份核验未通过，已停止") from exc
    if not isinstance(ident, dict) or set(ident) != set(IDENTITY_KEYS):
        raise IdentityError("身份核验返回字段不符合约定，已停止")
    out = {}
    for key in IDENTITY_KEYS:
        val = ident.get(key)
        if not isinstance(val, str) or not val.strip():
            raise IdentityError("身份核验返回空值，已停止")
        out[key] = val
    return out


def redact_text(text, binding=None):
    return _binding.redact(text, binding=binding)


def _scrub(text):
    return redact_text(text)


def _extract_error(payload, proc):
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict):
        msg = err.get("message") or err.get("type")
    elif err:
        msg = str(err)
    else:
        msg = None
    if not msg:
        stderr = getattr(proc, "stderr", "")
        msg = (stderr if isinstance(stderr, str) else "").strip()[:200] or "未知错误"
    return redact_text(str(msg))[:300]


def _classify_error(msg):
    low = msg.lower()
    if any(k in low for k in (
            "permission", "forbidden", "denied", "unauthorized",
            "无权限", "没有权限", "权限不足", "无访问权限", "403")):
        return PermissionDenied("无权限访问经营账：" + msg)
    if any(k in low for k in (
            "not found", "not_found", "not exist", "不存在", "404")):
        return LedgerNotFound("经营账或表不可见：" + msg)
    return LedgerError("lark-cli 调用失败：" + msg)


def execute_lark(cli, args, *, write=False, timeout=120, runner=None):
    """统一执行与解析：超时/非法结构/错误输出收口，成功必须 identity=user，不自动重试。"""
    if not isinstance(args, (list, tuple)) or not args:
        raise LedgerError("lark-cli 参数非法")
    if any(isinstance(a, str) and a == "--as" for a in args):
        raise LedgerError("不得自行传入 --as，身份固定为用户态")
    args = list(args)
    if not write and any(isinstance(a, str) and a in WRITE_COMMANDS for a in args):
        raise LedgerError("只读探测禁止写命令")
    argv = [cli, *args, "--as", "user"]
    try:
        if runner is not None:
            proc = runner(argv)
        else:
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired:
        if write:
            raise LedgerError(
                "lark-cli 写入超时：结果未知，可能已提交，请先读回核对；不会自动重试") from None
        raise LedgerError("lark-cli 只读超时：操作未完成，不会自动重试") from None
    except OSError:
        raise LedgerError("无法启动 lark-cli") from None
    except subprocess.SubprocessError:
        raise LedgerError("lark-cli 执行失败，不会自动重试") from None
    if proc is None or not hasattr(proc, "returncode"):
        raise LedgerError("lark-cli 执行结果非法")
    code = getattr(proc, "returncode", None)
    stdout = getattr(proc, "stdout", "")
    if not isinstance(stdout, str):
        stdout = ""
    try:
        payload = json.loads(stdout or "{}")
    except ValueError:
        raise LedgerError("lark-cli 返回非 JSON（退出码 %s）" % code) from None
    if not isinstance(payload, dict):
        raise LedgerError("lark-cli 返回结构非法")
    if code != 0 or not payload.get("ok"):
        raise _classify_error(_extract_error(payload, proc))
    if payload.get("identity") != "user":
        raise IdentityError("lark-cli 身份不是用户态，已停止")
    return payload


def call_read(args, *, cli, runner=None):
    return execute_lark(cli, args, write=False, runner=runner)


def _check_exact_tables(found, expected_ids=None):
    missing = sorted(set(TABLE_NAMES) - set(found))
    extra = sorted(set(found) - set(TABLE_NAMES))
    ids = list(found.values())
    duplicate = len(ids) != len(set(ids))
    if missing or extra or len(found) != len(TABLE_NAMES) or duplicate:
        parts = []
        if missing:
            parts.append("缺少表：" + "、".join(missing))
        if extra:
            parts.append("多出表：" + "、".join(extra))
        if duplicate:
            parts.append("表标识不唯一")
        raise SchemaMismatch("23 表核验未通过（" + "；".join(parts) + "）")
    if expected_ids is not None:
        if set(expected_ids) != set(TABLE_NAMES):
            raise SchemaMismatch("本机绑定表清单不是固定 23 表")
        mismatch = sorted(
            name for name in TABLE_NAMES
            if found[name] != expected_ids.get(name)
        )
        if mismatch:
            raise SchemaMismatch(
                "23 表映射与绑定不一致：" + "、".join(mismatch))


def _list_tables(cli, base_token, runner=None):
    found = {}
    seen_ids = set()
    offset = 0
    while True:
        payload = call_read([
            "base", "+table-list", "--base-token", base_token,
            "--limit", "50", "--offset", str(offset),
        ], cli=cli, runner=runner)
        data = payload.get("data") or {}
        rows = data.get("tables")
        if not isinstance(rows, list):
            raise SchemaMismatch("table-list 返回结构非法")
        for item in rows:
            if not isinstance(item, dict):
                raise SchemaMismatch("table-list 含非法条目")
            name = item.get("name") or item.get("table_name")
            tid = item.get("id") or item.get("table_id")
            if not isinstance(name, str) or not name or not isinstance(tid, str) or not tid:
                raise SchemaMismatch("table-list 含缺少名称或表标识的表")
            if name in found or tid in seen_ids:
                raise SchemaMismatch("table-list 含重复表名或表标识")
            found[name] = tid
            seen_ids.add(tid)
        total = data.get("total")
        if data.get("has_more") and rows:
            offset += len(rows)
            continue
        if isinstance(total, int) and rows and offset + len(rows) < total:
            offset += len(rows)
            continue
        break
    return found


def _list_fields(cli, base_token, table_id, runner=None):
    names = set()
    offset = 0
    while True:
        payload = call_read([
            "base", "+field-list", "--base-token", base_token,
            "--table-id", table_id, "--limit", "100", "--offset", str(offset),
        ], cli=cli, runner=runner)
        data = payload.get("data") or {}
        items = data.get("fields")
        if items is None:
            items = data.get("items")
        if not isinstance(items, list):
            raise SchemaMismatch("field-list 返回结构非法")
        for item in items:
            if isinstance(item, dict):
                fname = item.get("field_name") or item.get("name")
                if isinstance(fname, str) and fname:
                    names.add(fname)
        total = data.get("total")
        if data.get("has_more") and items:
            offset += len(items)
            continue
        if isinstance(total, int) and items and offset + len(items) < total:
            offset += len(items)
            continue
        break
    return names


def _probe_fields(cli, base_token, tables, runner=None):
    checked = 0
    for table, required in REQUIRED_FIELDS.items():
        tid = tables.get(table)
        if not isinstance(tid, str) or not tid:
            raise SchemaMismatch("缺少表：" + table)
        names = _list_fields(cli, base_token, tid, runner=runner)
        missing = [f for f in required if f not in names]
        if missing:
            raise SchemaMismatch(
                "表「%s」缺少必要字段：%s" % (table, "、".join(missing)))
        checked += 1
    return checked


def probe_ledger(cli, base_token, expected_tables=None, runner=None):
    payload = call_read([
        "base", "+base-get", "--base-token", base_token,
    ], cli=cli, runner=runner)
    data = payload.get("data") or {}
    base = data.get("base") if isinstance(data.get("base"), dict) else data
    if not isinstance(base, dict) or base.get("base_token") != base_token:
        raise SchemaMismatch("目标账本标识不一致，已拒绝")
    found = _list_tables(cli, base_token, runner=runner)
    _check_exact_tables(found, expected_ids=expected_tables)
    field_tables = _probe_fields(cli, base_token, found, runner=runner)
    return {
        "name": base.get("name") if isinstance(base.get("name"), str) else "",
        "tables": found,
        "field_tables": field_tables,
    }


def parse_base_link(raw):
    """严格解析官方飞书 /base/ 链接，只返回账本标识；错误消息不回显链接。"""
    if not isinstance(raw, str):
        raise LedgerError("链接格式非法")
    text = raw.strip()
    if not text or len(text) > 2048:
        raise LedgerError("链接为空或过长")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise LedgerError("链接含非法字符")
    if "\\" in text:
        raise LedgerError("链接格式非法")
    try:
        parts = urlsplit(text)
    except ValueError:
        raise LedgerError("链接格式非法") from None
    if parts.scheme.lower() != "https":
        raise LedgerError("只接受 https 飞书多维表格链接")
    if parts.username or parts.password:
        raise LedgerError("链接不得包含用户信息")
    try:
        port = parts.port
    except ValueError:
        raise LedgerError("链接端口非法") from None
    if port is not None:
        raise LedgerError("链接不得指定端口")
    host = (parts.hostname or "").lower()
    if not _OFFICIAL_HOST_RE.fullmatch(host):
        raise LedgerError("不是官方飞书多维表格域名，已拒绝")
    if parts.fragment:
        raise LedgerError("链接不得带片段标识")
    match = _BASE_PATH_RE.fullmatch(parts.path or "")
    if not match:
        raise LedgerError("不是飞书 /base/ 链接，已拒绝")
    token = match.group(1)
    if not _binding.BASE_TOKEN_RE.fullmatch(token):
        raise LedgerError("账本标识格式非法")
    return token


def read_link_from_stdin(stream=None):
    source = sys.stdin if stream is None else stream
    try:
        data = source.read(MAX_LINK_BYTES + 1)
    except (OSError, UnicodeError):
        raise LedgerError("无法读取标准输入") from None
    if not isinstance(data, str):
        raise LedgerError("标准输入内容非法")
    if len(data) > MAX_LINK_BYTES:
        raise LedgerError("标准输入内容过长")
    lines = [line.strip() for line in data.splitlines() if line.strip()]
    if len(lines) != 1:
        raise LedgerError("标准输入需提供且仅提供一行飞书 /base/ 链接")
    return parse_base_link(lines[0])


def _validate_binding(data):
    return _binding.validate_binding(data)


def binding_summary(identity, base_token, tables):
    return _binding.binding_summary(identity, base_token, tables)


def build_preview_from_token(token, runner=None):
    binding = load_binding(optional=True)
    cli = resolve_cli()
    identity = verified_user_identity(cli)
    if binding is not None:
        if any(binding[k] != identity[k] for k in IDENTITY_KEYS):
            raise IdentityError("本机已绑定其他身份，拒绝读取账本")
        if binding["base_token"] != token:
            raise LedgerError("本机已绑定其他账本，拒绝读取其他账本")
        probe = probe_ledger(
            cli, token, expected_tables=binding["tables"], runner=runner)
        same_identity = True
        same_target = True
    else:
        probe = probe_ledger(cli, token, expected_tables=None, runner=runner)
        same_identity = None
        same_target = None
    tables = dict(probe["tables"])
    summary = binding_summary(identity, token, tables)
    return {
        "binding": binding,
        "identity": identity,
        "probe": probe,
        "tables": tables,
        "base_token": token,
        "summary": summary,
        "same_identity": same_identity,
        "same_target": same_target,
        "binding_record": {
            "version": BINDING_VERSION,
            **{k: identity[k] for k in IDENTITY_KEYS},
            "base_token": token,
            "tables": tables,
            "bound_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        },
    }


def confirm_binding(token, summary, runner=None):
    if not isinstance(summary, str) or not summary.strip():
        raise LedgerError("缺少确认摘要")
    result = build_preview_from_token(token, runner=runner)
    if not hmac.compare_digest(result["summary"], summary.strip()):
        raise LedgerError("确认摘要不一致，请重新只读预演")
    existing = result["binding"]
    record = result["binding_record"]
    if existing is not None:
        same = (all(existing[k] == record[k] for k in IDENTITY_KEYS)
                and existing["base_token"] == record["base_token"]
                and existing["tables"] == record["tables"])
        if not same:
            raise LedgerError("本机已绑定其他身份或账本，拒绝覆盖")
        return {"status": "unchanged", "summary": result["summary"]}
    try:
        _binding.save_binding(record)
    except _binding.LedgerError:
        raise
    return {"status": "bound", "summary": result["summary"]}


def verify_binding(runner=None):
    binding = load_binding(optional=False)
    cli = resolve_cli()
    identity = verified_user_identity(cli)
    if any(identity[k] != binding[k] for k in IDENTITY_KEYS):
        raise IdentityError("当前身份与本机绑定不一致，已停止")
    probe_ledger(cli, binding["base_token"],
                 expected_tables=binding["tables"], runner=runner)
    return {"tables": len(TABLE_NAMES), "field_tables": len(REQUIRED_FIELDS)}


def _command_base_token(args, expected=None):
    values = []
    idx = 0
    while idx < len(args):
        item = args[idx]
        if isinstance(item, str):
            if item == "--base-token":
                if idx + 1 >= len(args):
                    raise LedgerError("--base-token 缺少有效值，已拒绝")
                val = args[idx + 1]
                if not isinstance(val, str) or not val or val.startswith("--"):
                    raise LedgerError("--base-token 缺少有效值，已拒绝")
                values.append(val)
                idx += 2
                continue
            if item.startswith("--base-token="):
                val = item.split("=", 1)[1]
                if not val:
                    raise LedgerError("--base-token 缺少有效值，已拒绝")
                values.append(val)
        idx += 1
    if len(values) != 1:
        raise LedgerError("账本目标必须且只能指定一次，已拒绝")
    if expected is not None and values[0] != expected:
        raise LedgerError("命令账本目标与客户端目标不一致，已拒绝")
    return values[0]


def _subcommand(args):
    subs = [a for a in args if isinstance(a, str) and a.startswith("+")]
    if len(subs) != 1:
        raise LedgerError("无法判定账本命令读写类型，已拒绝")
    return subs[0]


def _require_identity(cli, binding, message):
    cli = cli or resolve_cli()
    identity = verified_user_identity(cli)
    if any(identity[k] != binding[k] for k in IDENTITY_KEYS):
        raise IdentityError(message)
    return cli


def require_read_target(cli, base_token):
    binding = load_binding(optional=False)
    if binding["base_token"] != base_token:
        raise LedgerError("绑定账本与本次读取目标不一致，已停止读取")
    _require_identity(cli, binding, "当前身份与本机绑定不一致，已停止读取")


def require_write_target(cli, base_token):
    binding = load_binding(optional=False)
    if binding["base_token"] != base_token:
        raise LedgerError("绑定账本与本次写入目标不一致，已停止写入")
    _require_identity(cli, binding, "当前身份与本机绑定不一致，已停止写入")


def gate_call(args, *, cli=None, base_token=None):
    """统一门禁：必须已绑定；目标、身份、读写白名单全部通过才放行。"""
    if not isinstance(args, (list, tuple)) or not args:
        raise LedgerError("账本命令非法")
    target = _command_base_token(args, expected=base_token)
    binding = load_binding(optional=False)
    if binding["base_token"] != target:
        raise LedgerError("命令账本目标与本机绑定不一致，已拒绝")
    sub = _subcommand(args)
    if sub in WRITE_COMMANDS:
        require_write_target(cli, target)
        return True
    if sub in READ_COMMANDS:
        require_read_target(cli, target)
        return False
    raise LedgerError("不在白名单的账本命令，已拒绝")


def _safe_print(text, stream=sys.stdout):
    stream.write(_scrub(text) + "\n")


def _preview_text(result):
    binding = result["binding"]
    if binding is None:
        bind_line = "本机绑定：未绑定"
    elif result.get("same_target"):
        bind_line = "本机绑定：已绑定同一账本与身份（确认时无需改写）"
    elif result.get("same_identity"):
        bind_line = "本机绑定：已绑定其他账本（确认时将拒绝覆盖）"
    else:
        bind_line = "本机绑定：已绑定其他身份（确认时将拒绝覆盖）"
    return "\n".join([
        "只读预演（未写入飞书，未写入本机绑定）",
        "身份：用户态已核验",
        bind_line,
        "账本：23/23 表名称与数量一致，表标识唯一且可见",
        "必要字段：%d/%d 表通过" % (
            result["probe"]["field_tables"], len(REQUIRED_FIELDS)),
        "说明：只做只读探测，不代表写入权限；本次未执行任何写入",
        "确认摘要：" + result["summary"],
        "确认绑定：python3 -IB scripts/账本接入.py --从链接 --确认 " + result["summary"],
    ])


def _fail(exc):
    _safe_print("错误：" + redact_text(str(exc)), sys.stderr)
    return 1


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["-h"], ["--help"]):
        _safe_print(USAGE.rstrip())
        return 0
    if not args:
        try:
            binding = load_binding(optional=True)
        except LedgerError as exc:
            return _fail(exc)
        except Exception as exc:  # noqa: BLE001
            return _fail(LedgerError("操作异常：" + str(exc)))
        if binding is None:
            _safe_print("账本绑定：未绑定。下一步：把飞书多维表格 /base/ 链接经标准输入传给 "
                        "python3 -IB scripts/账本接入.py --从链接 只读预演；"
                        "查看预演摘要后再用 --从链接 --确认 <摘要> 保存本机绑定。")
        else:
            _safe_print("账本绑定：已绑定。请运行 python3 -IB scripts/账本接入.py --核验 复核。")
        return 0
    if args == ["--核验"]:
        try:
            verify_binding()
        except LedgerError as exc:
            return _fail(exc)
        except Exception as exc:  # noqa: BLE001
            return _fail(LedgerError("操作异常：" + str(exc)))
        _safe_print("核验通过：身份与本机绑定一致；23/23 表映射一致；"
                    "必要字段通过；只读核验，未写入")
        return 0
    if args[0] == "--从链接":
        if len(args) == 1:
            try:
                token = read_link_from_stdin()
                result = build_preview_from_token(token)
            except LedgerError as exc:
                return _fail(exc)
            except Exception as exc:  # noqa: BLE001
                return _fail(LedgerError("操作异常：" + str(exc)))
            _safe_print(_preview_text(result))
            return 0
        if (len(args) == 3 and args[1] == "--确认"
                and isinstance(args[2], str) and args[2].strip()
                and not args[2].startswith("--")):
            try:
                token = read_link_from_stdin()
                result = confirm_binding(token, args[2])
            except LedgerError as exc:
                return _fail(exc)
            except Exception as exc:  # noqa: BLE001
                return _fail(LedgerError("操作异常：" + str(exc)))
            if result["status"] == "unchanged":
                _safe_print("本机绑定已一致，无需改写（未写入飞书）")
            else:
                _safe_print("已写入本机绑定（仅本机，未写入飞书）")
                _safe_print("确认摘要：" + result["summary"])
            return 0
        _safe_print("错误：未知参数。" + USAGE, sys.stderr)
        return 2
    _safe_print("错误：未知参数。" + USAGE, sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
