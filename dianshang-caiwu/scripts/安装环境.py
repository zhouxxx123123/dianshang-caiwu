#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安装环境：查找/安装 lark-cli、核验真实身份、脱敏输出。

仅使用 Python 标准库。安装器不依赖 npm，不读取或打印任何密钥/令牌。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

CLI_VERSION = "1.0.101"
RELEASE_URL = (
    "https://github.com/larksuite/cli/releases/download/"
    f"v{CLI_VERSION}/lark-cli-{CLI_VERSION}-{{platform}}.tar.gz"
)
# 官方 releases/v1.0.101/checksums.txt。
RELEASE_SHA256 = {
    "darwin-arm64": "c59d07d9de7e3179c29129c2d5334abc6820b2ae656d99f60b0a653c835e58d8",
    "darwin-amd64": "c87827a0fc615465d40a891b21cc1699da882bd567691b1a757fe2cbb4865c2b",
    "linux-arm64": "0d464632c2ab595c454de36f42f0d85d7e2f26dbc5254cd863effaabc0fcba8a",
    "linux-amd64": "39bdfb5e290bd81061117b66d994f2cdf160a23139ee7bb2e01301c4e3253334",
}
_ID_PATTERNS = (
    re.compile(r"\bcli_[A-Za-z0-9]+\b"),
    re.compile(r"\bou_[A-Za-z0-9]+\b"),
    re.compile(r"\bon_[A-Za-z0-9]+\b"),
    re.compile(r"\btbl[A-Za-z0-9]+\b"),
    re.compile(r"\brec[A-Za-z0-9_-]+\b"),
)
_LONG_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-]))"
    r"[A-Za-z0-9_-]*\d[A-Za-z0-9_-]*"
)
_KV_SECRET = re.compile(
    r"(?i)((?:app[_-]?secret|access[_-]?token|refresh[_-]?token|"
    r"tenant[_-]?access[_-]?token|user[_-]?access[_-]?token|token|secret|"
    r"password|authorization)\s*[:=：]\s*[\"']?)[^\s\"',;}]+"
)
_BEARER = re.compile(r"(?i)(bearer\s+)[^\s\"',;}]+")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_ID_NUMBER = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_ID_LINE = re.compile(
    r"(?i)((?:app|tenant|user|base)[_-]?(?:id|key)\s*[:=：]\s*[\"']?)[^\s\"',;}]+"
)


def redact(text):
    """把文本中的标识、令牌、联系方式统一替换为占位符。"""
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    out = _BEARER.sub("<已隐藏>", text)
    out = _KV_SECRET.sub(r"\1<已隐藏>", out)
    out = _ID_LINE.sub(r"\1<已隐藏>", out)
    for pattern in _ID_PATTERNS:
        out = pattern.sub("<已隐藏>", out)
    out = _EMAIL.sub("<已隐藏>", out)
    out = _PHONE.sub("<已隐藏>", out)
    out = _ID_NUMBER.sub("<已隐藏>", out)
    out = _LONG_TOKEN.sub("<已隐藏>", out)
    return out


def _home(env=None, home=None):
    if home is not None:
        return Path(home).expanduser()
    env = os.environ if env is None else env
    raw = env.get("HOME") or os.path.expanduser("~")
    return Path(raw)


def find_cli(env=None, home=None, system_paths=None):
    """返回可执行 lark-cli 的绝对路径；优先复用本机现有环境。"""
    env = os.environ if env is None else env
    base = _home(env, home)
    candidates = []
    which = shutil.which(
        "lark-cli", path=env.get("PATH", os.defpath) if env is not None else None
    )
    if which:
        candidates.append(which)
    candidates.extend([
        base / ".local" / "bin" / "lark-cli",
        base / ".npm-global" / "bin" / "lark-cli",
        *(Path(p) for p in (
            ("/usr/local/bin/lark-cli", "/opt/homebrew/bin/lark-cli")
            if system_paths is None else system_paths
        )),
        base / ".local" / "share" / "dianshang-caiwu" / "tools"
        / f"lark-cli-{CLI_VERSION}" / "lark-cli",
    ])
    seen = set()
    for candidate in candidates:
        if not candidate:
            continue
        path = os.path.abspath(os.path.expanduser(str(candidate)))
        if path in seen:
            continue
        seen.add(path)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise RuntimeError("未找到可用的 lark-cli")


def _run_json(cli, args, label):
    try:
        proc = subprocess.run(
            [cli, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(f"{label}无法执行") from None
    if proc.returncode != 0:
        raise RuntimeError(f"{label}未通过") from None
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        raise RuntimeError(f"{label}返回格式异常") from None
    if not isinstance(data, dict):
        raise RuntimeError(f"{label}返回结构异常") from None
    return data


def _nonempty_str(value):
    return isinstance(value, str) and bool(value.strip())


def _verified_status(cli):
    if not _nonempty_str(cli) or not os.path.isabs(cli):
        raise RuntimeError("飞书命令行工具路径无效")
    status = _run_json(cli, ["auth", "status", "--verify"], "登录身份验证")
    if status.get("verified") is not True:
        raise RuntimeError("登录身份未通过服务端验证")
    if status.get("identity") != "user":
        raise RuntimeError("当前身份不是用户态")
    app_id = status.get("appId")
    identities = status.get("identities")
    user = identities.get("user") if isinstance(identities, dict) else None
    if not _nonempty_str(app_id) or not isinstance(user, dict):
        raise RuntimeError("登录身份信息不完整")
    if user.get("available") is not True or user.get("verified") is not True:
        raise RuntimeError("当前用户身份不可用或未验证")
    if not _nonempty_str(user.get("openId")):
        raise RuntimeError("当前用户身份缺少必要标识")
    return status


def scope_tokens(status):
    """从 auth status 结果提取已授权 scope 集合；不含原值输出。"""
    if not isinstance(status, dict):
        return frozenset()
    identities = status.get("identities")
    user = identities.get("user") if isinstance(identities, dict) else None
    raw = user.get("scope") if isinstance(user, dict) else None
    if isinstance(raw, str):
        parts = raw.replace(",", " ").split()
        return frozenset(part for part in parts if part)
    if isinstance(raw, list):
        return frozenset(part.strip() for part in raw
                         if isinstance(part, str) and part.strip())
    return frozenset()


def _identity_from_status(cli, status):
    app_id = status.get("appId")
    identities = status.get("identities")
    user = identities.get("user") if isinstance(identities, dict) else None
    open_id = user.get("openId") if isinstance(user, dict) else None
    info = _run_json(
        cli,
        ["api", "GET", "/open-apis/authen/v1/user_info", "--as", "user"],
        "本人信息读取",
    )
    if "ok" in info:
        # lark-cli 1.0.101+ 包装为 {ok, identity, data}
        if info.get("ok") is not True or info.get("identity") != "user":
            raise RuntimeError("本人信息读取失败")
    elif info.get("code") != 0:
        raise RuntimeError("本人信息读取失败")
    data = info.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("本人信息结构异常")
    tenant_key = data.get("tenant_key")
    info_open_id = data.get("open_id")
    if not (_nonempty_str(tenant_key) and _nonempty_str(info_open_id)):
        raise RuntimeError("本人信息缺少必要字段")
    if info_open_id != open_id:
        raise RuntimeError("身份核验结果不一致")
    # 以 app_id + open_id + tenant_key 识别当前用户，不依赖员工编号 user_id，
    # 也不额外申请通讯录权限；返回键沿用账本接入的既有契约键名。
    return {
        "app_id": app_id,
        "user_id": info_open_id,
        "tenant_key": tenant_key,
    }


def verified_identity(cli):
    """核验当前登录用户，返回恰含 app_id/user_id/tenant_key 的字典。

    任何一项未验证、缺失或不一致都抛异常停下，不填假值，不在异常里带原值。
    """
    status = _verified_status(cli)
    return _identity_from_status(cli, status)


def identity_and_scopes(cli):
    """一次验证返回 (身份字典, 已授权 scope 集合)，不打印任何原值。"""
    status = _verified_status(cli)
    identity = _identity_from_status(cli, status)
    return identity, scope_tokens(status)


def granted_scopes(cli):
    status = _verified_status(cli)
    return scope_tokens(status)


def _norm_arch(machine):
    value = (machine or "").lower()
    if value in ("arm64", "aarch64"):
        return "arm64"
    if value in ("x86_64", "amd64", "x64"):
        return "amd64"
    raise RuntimeError("当前处理器架构不受支持")


def _http_get(url):
    request = urllib.request.Request(
        url, headers={"User-Agent": "dianshang-caiwu-installer/1"}
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        return response.read()


def _extract_cli(blob):
    try:
        archive = tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz")
    except (tarfile.TarError, OSError):
        raise RuntimeError("官方安装包格式无法识别") from None
    with archive:
        member = None
        for item in archive.getmembers():
            if not item.isfile():
                continue
            name = item.name.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                continue
            if name.rsplit("/", 1)[-1] == "lark-cli":
                member = item
                break
        if member is None:
            raise RuntimeError("官方安装包内未找到 lark-cli")
        if member.size <= 0 or member.size > 200 * 1024 * 1024:
            raise RuntimeError("官方安装包文件大小异常")
        extracted = archive.extractfile(member)
        if extracted is None:
            raise RuntimeError("官方安装包读取失败")
        data = extracted.read()
        if not data:
            raise RuntimeError("官方安装包内容为空")
        return data


def install_cli(
    env=None,
    home=None,
    opener=None,
    system_name=None,
    machine=None,
    manifest=None,
    version=CLI_VERSION,
    system_paths=None,
):
    """无可用 CLI 时下载官方固定版本、校验 sha256 并装入用户私有目录。"""
    base = _home(env, home)
    try:
        return find_cli(env=env, home=base, system_paths=system_paths)
    except RuntimeError:
        pass
    manifest = RELEASE_SHA256 if manifest is None else manifest
    sysname = (system_name or platform.system()).lower()
    arch = _norm_arch(machine or platform.machine())
    key = f"{sysname}-{arch}"
    expected = manifest.get(key)
    if not _nonempty_str(expected):
        raise RuntimeError("当前平台没有固定的官方校验和")
    url = RELEASE_URL.format(platform=key)
    try:
        blob = (opener or _http_get)(url)
    except Exception:
        raise RuntimeError("官方安装包下载失败") from None
    if not isinstance(blob, (bytes, bytearray)):
        raise RuntimeError("官方安装包内容异常")
    actual = hashlib.sha256(bytes(blob)).hexdigest()
    if actual != expected:
        raise RuntimeError("官方安装包校验和不匹配，已拒绝安装")
    binary = _extract_cli(bytes(blob))
    tools_root = (
        base / ".local" / "share" / "dianshang-caiwu" / "tools"
        / f"lark-cli-{version}"
    )
    tools_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(tools_root, 0o700)
    dest = tools_root / "lark-cli"
    fd, tmp_path = tempfile.mkstemp(prefix=".lark-cli-", dir=str(tools_root))
    try:
        os.fchmod(fd, 0o700)
        with os.fdopen(fd, "wb") as handle:
            handle.write(binary)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
        os.chmod(dest, 0o700)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise RuntimeError("飞书命令行工具安装失败") from None
    return os.path.abspath(str(dest))


_MAX_TRUST_ARCHIVE_BYTES = 512 * 1024 * 1024


class _TrustMissing(RuntimeError):
    """纯内容/缺失问题：install=True 可重装。"""


class _TrustUnsafe(RuntimeError):
    """软链、归属或权限不安全：一律拒绝，不自动修复。"""


def _uid():
    return os.getuid() if hasattr(os, "getuid") else None


def _check_dir(path, *, strict):
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        raise _TrustMissing("可信官方 CLI 目录不存在") from None
    except OSError:
        raise _TrustMissing("可信官方 CLI 目录无法读取") from None
    if stat.S_ISLNK(st.st_mode):
        raise _TrustUnsafe("可信官方 CLI 目录不能是软链接")
    if not stat.S_ISDIR(st.st_mode):
        raise _TrustUnsafe("可信官方 CLI 目录异常")
    if _uid() is not None and st.st_uid != _uid():
        raise _TrustUnsafe("可信官方 CLI 目录归属异常")
    mode = stat.S_IMODE(st.st_mode)
    if strict:
        if mode & 0o077 or (mode & 0o700) != 0o700:
            raise _TrustUnsafe("可信官方 CLI 目录权限不安全")
    elif mode & 0o022:
        raise _TrustUnsafe("可信官方 CLI 上级目录权限不安全")
    return st


def _read_trusted_file(path, *, executable):
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        raise _TrustMissing("可信官方 CLI 文件不存在") from None
    except OSError:
        raise _TrustMissing("可信官方 CLI 文件无法读取") from None
    if stat.S_ISLNK(st.st_mode):
        raise _TrustUnsafe("可信官方 CLI 文件不能是软链接")
    if not stat.S_ISREG(st.st_mode):
        raise _TrustUnsafe("可信官方 CLI 文件类型异常")
    if _uid() is not None and st.st_uid != _uid():
        raise _TrustUnsafe("可信官方 CLI 文件归属异常")
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        raise _TrustUnsafe("可信官方 CLI 文件权限不安全")
    if executable and not (mode & 0o100):
        raise _TrustUnsafe("可信官方 CLI 文件不可执行")
    if not executable and not (mode & 0o400):
        raise _TrustUnsafe("可信官方 CLI 缓存不可读取")
    limit = 200 * 1024 * 1024 if executable else _MAX_TRUST_ARCHIVE_BYTES
    if st.st_size <= 0 or st.st_size > limit:
        raise _TrustMissing("可信官方 CLI 文件大小异常")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        raise _TrustMissing("可信官方 CLI 文件无法读取") from None
    try:
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(limit + 1)
    except OSError:
        raise _TrustMissing("可信官方 CLI 文件无法读取") from None
    if not data or len(data) > limit:
        raise _TrustMissing("可信官方 CLI 文件大小异常")
    return data


def _trust_paths(base, key):
    local_dir = base / ".local"
    share_dir = local_dir / "share"
    private = share_dir / "dianshang-caiwu"
    tools_parent = private / "tools"
    tools_root = tools_parent / f"lark-cli-{CLI_VERSION}"
    cache_parent = private / "cache"
    cache_root = cache_parent / f"lark-cli-{CLI_VERSION}"
    archive = cache_root / f"lark-cli-{CLI_VERSION}-{key}.tar.gz"
    binary = tools_root / "lark-cli"
    return {
        "local": local_dir,
        "share": share_dir,
        "private": private,
        "tools_parent": tools_parent,
        "tools_root": tools_root,
        "cache_parent": cache_parent,
        "cache_root": cache_root,
        "archive": archive,
        "binary": binary,
    }


def _verify_existing_cli(base, key, expected):
    _check_dir(base, strict=False)
    paths = _trust_paths(base, key)
    _check_dir(paths["local"], strict=False)
    _check_dir(paths["share"], strict=False)
    for name in ("private", "tools_parent", "tools_root", "cache_parent", "cache_root"):
        _check_dir(paths[name], strict=True)
    archive_bytes = _read_trusted_file(paths["archive"], executable=False)
    if hashlib.sha256(archive_bytes).hexdigest() != expected:
        raise _TrustMissing("官方 CLI 压缩包校验和不匹配")
    try:
        extracted = _extract_cli(archive_bytes)
    except RuntimeError:
        raise _TrustMissing("官方 CLI 压缩包内容无效") from None
    binary_bytes = _read_trusted_file(paths["binary"], executable=True)
    if binary_bytes != extracted:
        raise _TrustMissing("官方 CLI 二进制与缓存压缩包不一致")
    return os.path.abspath(str(paths["binary"]))


def _ensure_dir(path, *, strict):
    try:
        _check_dir(path, strict=strict)
        return
    except _TrustMissing:
        pass
    try:
        os.mkdir(str(path), 0o700)
        os.chmod(str(path), 0o700)
    except FileExistsError:
        _check_dir(path, strict=strict)
    except OSError:
        raise RuntimeError("可信官方 CLI 目录创建失败") from None


def _check_existing_destination(path):
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        return
    except OSError:
        raise _TrustUnsafe("可信官方 CLI 目标路径无法读取") from None
    if stat.S_ISLNK(st.st_mode):
        raise _TrustUnsafe("可信官方 CLI 目标路径不能是软链接")
    if not stat.S_ISREG(st.st_mode):
        raise _TrustUnsafe("可信官方 CLI 目标路径类型异常")
    if _uid() is not None and st.st_uid != _uid():
        raise _TrustUnsafe("可信官方 CLI 目标路径归属异常")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise _TrustUnsafe("可信官方 CLI 目标路径权限不安全")


def _precheck_install_layout(base, key):
    try:
        _check_dir(base, strict=False)
    except _TrustMissing:
        raise RuntimeError("用户主目录不存在，已停止") from None
    paths = _trust_paths(base, key)
    for name in ("local", "share"):
        try:
            _check_dir(paths[name], strict=False)
        except _TrustMissing:
            pass
    for name in ("private", "tools_parent", "tools_root", "cache_parent", "cache_root"):
        try:
            _check_dir(paths[name], strict=True)
        except _TrustMissing:
            pass
    _check_existing_destination(paths["archive"])
    _check_existing_destination(paths["binary"])
    return paths


def _ensure_install_layout(base, key):
    _precheck_install_layout(base, key)
    paths = _trust_paths(base, key)
    _ensure_dir(paths["local"], strict=False)
    _ensure_dir(paths["share"], strict=False)
    for name in ("private", "tools_parent", "tools_root", "cache_parent", "cache_root"):
        _ensure_dir(paths[name], strict=True)
    return paths


def _select_trusted_blob(paths, key, expected, opener):
    try:
        cached = _read_trusted_file(paths["archive"], executable=False)
        if hashlib.sha256(cached).hexdigest() == expected:
            try:
                extracted = _extract_cli(cached)
            except RuntimeError:
                extracted = None
            if extracted is not None:
                return cached, extracted, True
    except _TrustUnsafe:
        raise
    except _TrustMissing:
        pass
    url = RELEASE_URL.format(platform=key)
    try:
        blob = (opener or _http_get)(url)
    except Exception:
        raise RuntimeError("官方安装包下载失败") from None
    if not isinstance(blob, (bytes, bytearray)):
        raise RuntimeError("官方安装包内容异常")
    blob = bytes(blob)
    if len(blob) > _MAX_TRUST_ARCHIVE_BYTES:
        raise RuntimeError("官方安装包内容异常")
    if hashlib.sha256(blob).hexdigest() != expected:
        raise RuntimeError("官方安装包校验和不匹配，已拒绝安装")
    try:
        binary = _extract_cli(blob)
    except RuntimeError:
        raise RuntimeError("官方安装包内未找到可用的 lark-cli") from None
    return blob, binary, False


def _atomic_private_write(path, data, mode):
    _check_existing_destination(path)
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".trusted-", dir=str(path.parent))
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, mode)
    except Exception:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise RuntimeError("可信官方 CLI 安装失败") from None


def _install_verified_cli(base, key, expected, opener):
    paths = _precheck_install_layout(base, key)
    blob, binary, from_cache = _select_trusted_blob(paths, key, expected, opener)
    paths = _ensure_install_layout(base, key)
    if not from_cache:
        _atomic_private_write(paths["archive"], blob, 0o600)
    _atomic_private_write(paths["binary"], binary, 0o700)
    return _verify_existing_cli(base, key, expected)


def verified_cli(install=False, *, env=None, home=None, opener=None,
                 system_name=None, machine=None, manifest=None):
    """返回受信用户私有固定版本官方 CLI 的绝对路径。

    只接受受用户私有、权限安全、非软链的固定版本安装；必须同时有经
    RELEASE_SHA256 验真的官方压缩包缓存，且提取内容与实际二进制逐字节一致。
    install=False 无信任依据时抛 RuntimeError；install=True 使用已验证缓存或
    官方固定校验下载后原子安装。不读取 PATH 候选，不改 find_cli/install_cli 契约。
    """
    manifest = RELEASE_SHA256 if manifest is None else manifest
    sysname = (system_name or platform.system()).lower()
    arch = _norm_arch(machine or platform.machine())
    key = f"{sysname}-{arch}"
    expected = manifest.get(key)
    if not _nonempty_str(expected):
        raise RuntimeError("当前平台没有固定的官方校验和")
    base = _home(env, home)
    try:
        return _verify_existing_cli(base, key, expected)
    except _TrustUnsafe as exc:
        raise RuntimeError(str(exc)) from None
    except _TrustMissing as exc:
        if not install:
            raise RuntimeError(str(exc)) from None
    return _install_verified_cli(base, key, expected, opener)
