#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机账本绑定：统一目录、安全读取、原子保存、摘要与脱敏。

绑定文件只保存本机身份三项、账本标识、23 张表的名称到表标识映射与绑定时间，
不保存链接、名称、凭据或业务记录。目录与文件权限分别收紧为 0700 与 0600。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path

APP_NAME = "dianshang-caiwu"
CONFIG_DIR_REL = (".config", APP_NAME)
DATA_DIR_REL = (".local", "share", APP_NAME)

TABLE_NAMES = (
    "成员",
    "往来单位",
    "系统设置",
    "仓库",
    "资金账户",
    "包装成本标准",
    "商品",
    "采购单",
    "采购明细",
    "订单",
    "订单行",
    "库存调整",
    "调拨单",
    "库存成本流水",
    "置换合作",
    "库存余额",
    "平台结算单",
    "收支流水",
    "报销垫付",
    "日经营",
    "月度经营",
    "系列经营",
    "分账规则",
)
IDENTITY_KEYS = ("app_id", "user_id", "tenant_key")
BINDING_KEYS = frozenset({
    "version", "app_id", "user_id", "tenant_key",
    "base_token", "tables", "bound_at",
})
BINDING_VERSION = 1
BASE_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{16,64}$")
TABLE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


class LedgerError(RuntimeError):
    """账本操作失败；消息可直接给经营者看，不含账本或身份原值。"""


class NotBoundError(LedgerError):
    """本机尚未完成账本绑定。"""


class BindingError(LedgerError):
    """本机绑定文件缺失、结构非法或不安全。"""


def home():
    raw = os.environ.get("HOME") or os.path.expanduser("~")
    return Path(raw)


def config_dir():
    return home().joinpath(*CONFIG_DIR_REL)


def data_dir():
    return home().joinpath(*DATA_DIR_REL)


def binding_path():
    return config_dir() / "binding.json"


def attach_lock_path():
    return config_dir() / "attach.lock"


def attach_progress_path():
    return config_dir() / "attach-progress.json"


def _nonempty_text(value):
    return (isinstance(value, str) and bool(value.strip())
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value))


def validate_identity(ident, label="身份"):
    if not isinstance(ident, dict) or set(ident) != set(IDENTITY_KEYS):
        raise BindingError(label + "字段不符合约定")
    out = {}
    for key in IDENTITY_KEYS:
        value = ident.get(key)
        if not _nonempty_text(value):
            raise BindingError(label + "含空值或非法字符")
        out[key] = value
    return out


def validate_tables(tables):
    if not isinstance(tables, dict) or set(tables) != set(TABLE_NAMES):
        raise BindingError("表清单必须恰为固定 23 表")
    out = {}
    seen = set()
    for name in TABLE_NAMES:
        tid = tables.get(name)
        if not isinstance(tid, str) or not TABLE_ID_RE.fullmatch(tid):
            raise BindingError("表标识非法")
        if tid in seen:
            raise BindingError("表标识重复")
        seen.add(tid)
        out[name] = tid
    return out


def validate_binding(data):
    if not isinstance(data, dict) or set(data) != set(BINDING_KEYS):
        raise BindingError("本机绑定文件结构非法或含不允许字段")
    if data.get("version") != BINDING_VERSION:
        raise BindingError("本机绑定版本不支持")
    ident = validate_identity(
        {k: data.get(k) for k in IDENTITY_KEYS}, "本机绑定身份")
    base_token = data.get("base_token")
    if not isinstance(base_token, str) or not BASE_TOKEN_RE.fullmatch(base_token):
        raise BindingError("本机绑定账本标识非法")
    tables = validate_tables(data.get("tables"))
    bound_at = data.get("bound_at")
    if not _nonempty_text(bound_at):
        raise BindingError("本机绑定时间非法")
    try:
        _dt.datetime.fromisoformat(bound_at)
    except ValueError:
        raise BindingError("本机绑定时间非法") from None
    return {
        "version": BINDING_VERSION,
        **ident,
        "base_token": base_token,
        "tables": tables,
        "bound_at": bound_at,
    }


def _check_secure_dir(path, label="本机目录"):
    parent = path.parent
    if os.path.lexists(parent):
        try:
            pst = os.lstat(parent)
        except OSError as exc:
            raise BindingError("无法检查" + label) from exc
        if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
            raise BindingError(label + "上级不是安全普通目录，已停止")
        if pst.st_uid != os.getuid():
            raise BindingError(label + "上级归属异常，已停止")
    if os.path.lexists(path):
        try:
            st = os.lstat(path)
        except OSError as exc:
            raise BindingError("无法检查" + label) from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise BindingError(label + "不是安全普通目录，已停止")
        if st.st_uid != os.getuid():
            raise BindingError(label + "归属异常，已停止")
        try:
            os.chmod(path, 0o700)
        except OSError as exc:
            raise BindingError("无法收紧" + label + "权限") from exc
        return
    try:
        parent.mkdir(parents=True, exist_ok=True)
        path.mkdir(mode=0o700, exist_ok=True)
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise BindingError(label + "不是安全普通目录，已停止")
        if st.st_uid != os.getuid():
            raise BindingError(label + "归属异常，已停止")
        os.chmod(path, 0o700)
    except BindingError:
        raise
    except OSError as exc:
        raise BindingError("无法创建" + label) from exc


def _check_read_only_dir(path, label):
    if not os.path.lexists(path):
        raise BindingError(label + "不存在，已停止")
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise BindingError("无法检查" + label) from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise BindingError(label + "不是安全普通目录，已停止")
    if st.st_uid != os.getuid():
        raise BindingError(label + "归属异常，已停止")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise BindingError(label + "权限过宽，已停止")
    return st


def ensure_config_dir():
    _check_secure_dir(config_dir(), "本机绑定目录")


def load_binding(optional=False):
    path = binding_path()
    if not os.path.lexists(path):
        if optional:
            return None
        raise NotBoundError("尚未完成本机账本绑定")
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise BindingError("无法检查本机绑定文件") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise BindingError("本机绑定路径不是普通文件，已停止")
    if st.st_uid != os.getuid():
        raise BindingError("本机绑定文件归属异常，已停止")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise BindingError("本机绑定文件权限过宽（应为 0600），已停止")
    _check_read_only_dir(path.parent, "本机绑定目录")
    upper = path.parent.parent
    if os.path.lexists(upper):
        try:
            ust = os.lstat(upper)
        except OSError as exc:
            raise BindingError("无法检查本机配置目录") from exc
        if stat.S_ISLNK(ust.st_mode) or not stat.S_ISDIR(ust.st_mode):
            raise BindingError("本机配置目录不是安全普通目录，已停止")
        if ust.st_uid != os.getuid():
            raise BindingError("本机配置目录归属异常，已停止")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BindingError("无法读取本机绑定文件") from exc
    return validate_binding(data)


def save_binding(data):
    record = validate_binding(data)
    path = binding_path()
    ensure_config_dir()
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=".binding.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError as exc:
            raise LedgerError("检测到已有本机绑定，未覆盖") from exc
        except OSError as exc:
            raise LedgerError("无法写入本机绑定文件") from exc
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except LedgerError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LedgerError("无法写入本机绑定文件") from exc
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return record


def binding_summary(identity, base_token, tables):
    ident = validate_identity(identity, "身份")
    if not isinstance(base_token, str) or not BASE_TOKEN_RE.fullmatch(base_token):
        raise BindingError("账本标识格式非法")
    clean_tables = validate_tables(tables)
    payload = {
        "动作": "绑定经营账",
        "identity": {k: ident[k] for k in IDENTITY_KEYS},
        "base_token": base_token,
        "tables": dict(sorted(clean_tables.items())),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def ledger_key(base_token=None):
    token = base_token
    if token is None:
        token = load_binding()["base_token"]
    if not isinstance(token, str) or not token:
        raise LedgerError("账本标识非法")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _binding_secrets(binding):
    secrets = []
    if isinstance(binding, dict):
        for key in ("base_token", *IDENTITY_KEYS):
            item = binding.get(key)
            if isinstance(item, str) and item:
                secrets.append(item)
        tables = binding.get("tables")
        if isinstance(tables, dict):
            secrets.extend(
                item for item in tables.values()
                if isinstance(item, str) and item)
    return secrets


def _replace_secrets(value, binding):
    for secret in sorted(set(_binding_secrets(binding)), key=len, reverse=True):
        value = value.replace(secret, "<已隐藏>")
    value = re.sub(r"\b(?:tbl|rec)[A-Za-z0-9_-]+\b", "<已隐藏>", value)
    value = re.sub(r"\b(?:cli_|ou_|on_)[A-Za-z0-9]+\b", "<已隐藏>", value)
    return value


def redact_identifiers(text, binding=None):
    """只遮住账本、表、记录与身份标识，保留摘要与业务数值。"""
    value = "" if text is None else str(text)
    if binding is None:
        try:
            binding = load_binding(optional=True)
        except Exception:  # noqa: BLE001
            binding = None
    return _replace_secrets(value, binding)


def redact(text, binding=None):
    value = "" if text is None else str(text)
    try:
        import 安装环境
        value = 安装环境.redact(value)
    except Exception:  # noqa: BLE001
        pass
    if binding is None:
        try:
            binding = load_binding(optional=True)
        except Exception:  # noqa: BLE001
            binding = None
    return _replace_secrets(value, binding)
