#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""浏览器运行环境：复用或私有安装 Playwright + Chromium/Chrome。

仅使用 Python 标准库。默认严格只读；只有显式 install=True 才在用户私有目录
建立隔离环境。不读取凭证/登录态/剪贴板/网络报文，不修改全局目录，不自动提权。
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

__all__ = ["BrowserEnvError", "ensure_browser", "browser_launch_kwargs"]

PLAYWRIGHT_VERSION = "1.66.0"
GREENLET_VERSION = "3.5.6"
PYPI_INDEX = "https://pypi.org/simple"
SUPPORTED_PYTHON = frozenset({(3, 11), (3, 12), (3, 13), (3, 14)})
_PRIVATE_REL = (".local", "share", "dianshang-caiwu", "browser-env")

# 官方 PyPI 元数据中的固定版本 wheel sha256。
# 只列 macOS / Linux 平台；其他平台由 pip 哈希校验拒绝或明确报错。
PLAYWRIGHT_SHA256 = (
    "a4e42c37b75ba20e0944d1256b80a6e7157a409aa7bd6d9c43c82d7d8c9e255c",
    "b54c2f7908be95aa443ff74fd1c0f842ca87b0bef008652c339e5ae27e48bf9d",
    "48746d5da5a39902c83afb07e0cb800ce056cfcfeccf184f828114202f0e0594",
    "1c761e39d5b665e38d99abf939781ea41d4d23a18c161683816c353d9726a143",
    "105f31249b7033963135601b312c7433389845bd2cabbd73e2f5fd6e2b3e67f3",
)
GREENLET_SHA256 = (
    "a6a4b98a9132e0f45c9fc245a63894cfd8c45fb7a0d6bffc5eab3ec327cf7324",
    "45bfd2b51e38aaa5f9849f114d9c7c1d75f69187c849b3549cd64c465283abfa",
    "1c20ea32a73d17b9b60e3371240e17b0068120c98a5ec01a224a7dd8c89733ba",
    "a5876d0a60355af98d535c47f6cd6eb0f8a432396dab26845d380b92f8412422",
    "e85880b538e59a59f55117b81f208a6660ad5ac328aad9305f812d9b8bc67a0f",
    "975736b002ed080d124cf81a79cb7e05cb26d6b3f5c7a7b651c0fcce70353aa1",
    "f96f0e30b5a95c7631b12bfe214cbc90ec8fe8cfa36920596c10514a65743519",
    "c75116c9de79949de23006e2d9b35ee82874c594fcf5c0311b439acaa14b8441",
    "f98e8215e172f567ce80eeaed9107fb4d32b6c44f26983d9b8334658136a205a",
    "8cddea1b8339451c2fb3388e138347b6126744f33b611bdb55b7357361cfef46",
    "c59acfa8eb73a1e0d484392dc002bdf001fd4ce73394e0132df3d1ab6093d7cb",
    "9a09d59bef1db94f384b5bcc2d523694d338f3df6b757aeeaf7baca5d0c0be88",
)

_PROBE_CODE = """
import json
from playwright.sync_api import sync_playwright
pw = sync_playwright().start()
try:
    print(json.dumps({"executable": pw.chromium.executable_path}))
finally:
    pw.stop()
"""
_STRIPPED_PROBE_ENV = (
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "PYTHONUSERBASE",
    "PLAYWRIGHT_DOWNLOAD_HOST",
    "PLAYWRIGHT_DOWNLOAD_CONNECTION_TIMEOUT",
    "PLAYWRIGHT_BROWSERS_PATH",
    "XDG_CACHE_HOME",
)
_STRIPPED_INSTALL_ENV = (
    *_STRIPPED_PROBE_ENV,
    "PYTHONSAFEPATH",
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
    "PIP_TRUSTED_HOST",
    "PIP_FIND_LINKS",
    "PIP_NO_INDEX",
    "PIP_REQUIRE_VIRTUALENV",
    "PIP_CONFIG_FILE",
    "PLAYWRIGHT_BROWSERS_PATH",
    "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD",
)


class BrowserEnvError(RuntimeError):
    """浏览器运行环境不可用或安装失败；消息可直接展示给用户。"""


def _platform():
    return sys.platform


def _check_platform():
    if _platform() not in ("darwin", "linux"):
        raise BrowserEnvError("当前系统不受支持（仅支持 macOS / Linux），已停止。")


def _check_python():
    if sys.version_info[:2] not in SUPPORTED_PYTHON:
        raise BrowserEnvError("当前 Python 版本不受支持（需要 3.11–3.14），已停止。")


def _home(env):
    raw = env.get("HOME")
    if not isinstance(raw, str) or not raw.strip():
        raw = os.path.expanduser("~")
    if not isinstance(raw, str) or not raw.strip():
        raise BrowserEnvError("用户主目录不可用，无法使用私有浏览器环境。")
    home = Path(raw).expanduser()
    if not home.is_absolute():
        raise BrowserEnvError("用户主目录不是绝对路径，已停止。")
    return home


def _private_root(env):
    return _home(env) / Path(*_PRIVATE_REL)


def _is_within(path, parent):
    try:
        return Path(path).resolve(strict=False).is_relative_to(
            Path(parent).resolve(strict=False)
        )
    except (OSError, ValueError):
        return False


def _is_executable(path):
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        return False
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _uid():
    return os.getuid() if hasattr(os, "getuid") else None


def _path_tree_safe(root, target, allowed_uids):
    """目标解析后必须在 root 内；沿途目录/文件属主受信且组/其他不可写。"""
    try:
        rroot = Path(root).resolve(strict=True)
        tpath = Path(target).resolve(strict=True)
    except OSError:
        return False
    if tpath == rroot or not tpath.is_relative_to(rroot):
        return False
    cur = tpath
    while True:
        try:
            st = cur.stat()
        except OSError:
            return False
        if _uid() is not None and st.st_uid not in allowed_uids:
            return False
        if st.st_mode & 0o022:
            return False
        if cur == rroot:
            return True
        parent = cur.parent
        if not parent.is_relative_to(rroot):
            return False
        cur = parent


def _system_path_tree_safe(root, target, allowed_uids):
    """受信系统目录：拒绝其他用户可写和越界软链；允许系统安装器留下的组可写。"""
    try:
        rroot = Path(root).resolve(strict=True)
        tpath = Path(target).resolve(strict=True)
    except OSError:
        return False
    if tpath == rroot or not tpath.is_relative_to(rroot):
        return False
    cur = tpath
    while True:
        try:
            st = cur.stat()
        except OSError:
            return False
        if _uid() is not None and st.st_uid not in allowed_uids:
            return False
        if st.st_mode & 0o002:
            return False
        if cur == rroot:
            return True
        parent = cur.parent
        if not parent.is_relative_to(rroot):
            return False
        cur = parent


def _executable_in_safe_dir(path, allowed_uids):
    try:
        resolved = Path(path).resolve(strict=True)
    except OSError:
        return False
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return False
    return _path_tree_safe(resolved.parent, resolved, allowed_uids)


def _python_executable_safe(path):
    if not _is_executable(path):
        return False
    uid = _uid()
    allowed = {uid, 0} if uid is not None else {0}
    return _executable_in_safe_dir(path, allowed)


def _venv_metadata(venv_dir):
    cfg = venv_dir / "pyvenv.cfg"
    if cfg.is_symlink() or not cfg.is_file():
        return None, None
    try:
        st = cfg.stat()
    except OSError:
        return None, None
    uid = _uid()
    if uid is not None and st.st_uid != uid:
        return None, None
    if st.st_mode & 0o022:
        return None, None
    try:
        text = cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    home = None
    executable = None
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().lower()
        raw = value.strip()
        if not raw:
            continue
        if key == "home":
            candidate = Path(raw).expanduser()
            if candidate.is_absolute():
                home = candidate
        elif key == "executable":
            candidate = Path(raw).expanduser()
            if candidate.is_absolute():
                executable = candidate
    return home, executable


def _venv_python_safe(env_dir, python_path):
    uid = _uid()
    if uid is None:
        return False
    for directory in (env_dir, env_dir / "venv", env_dir / "venv" / "bin"):
        if directory.is_symlink():
            return False
        try:
            st = directory.stat()
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
            return False
        if st.st_mode & 0o022:
            return False
    home, executable = _venv_metadata(env_dir / "venv")
    if home is None and executable is None:
        return False
    py = Path(python_path)
    if not py.is_absolute() or not py.exists():
        return False
    try:
        if py.parent.resolve(strict=True) != (env_dir / "venv" / "bin").resolve(strict=True):
            return False
    except OSError:
        return False
    if py.is_symlink():
        try:
            target = py.resolve(strict=True)
        except OSError:
            return False
        allowed = False
        if home is not None and target.is_relative_to(home.resolve(strict=False)):
            allowed = True
        if executable is not None:
            try:
                expected = executable.resolve(strict=False)
            except OSError:
                expected = None
            if expected is not None and target == expected:
                allowed = True
        if not allowed:
            return False
        return _executable_in_safe_dir(target, {uid, 0})
    try:
        resolved = py.resolve(strict=True)
    except OSError:
        return False
    if not resolved.is_relative_to(env_dir.resolve(strict=False)):
        return False
    return _executable_in_safe_dir(resolved, {uid})


def _private_browser_safe(exe, browsers_root):
    uid = _uid()
    if uid is None or not _is_executable(exe):
        return False
    try:
        root = Path(browsers_root)
        if root.is_symlink() or not root.is_dir():
            return False
    except OSError:
        return False
    return _path_tree_safe(root, exe, {uid})


def _current_browser_safe(exe, env):
    uid = _uid()
    if uid is None or not _is_executable(exe):
        return False
    return _path_tree_safe(_home(env), exe, {uid})


def _current_python():
    raw = sys.executable
    if not isinstance(raw, str) or not raw:
        return ""
    return os.path.abspath(raw)


def _private_root_checked(env, *, create):
    home = _home(env)
    if not home.exists():
        if create:
            raise BrowserEnvError("用户主目录不存在，无法安装浏览器运行环境。")
        return None
    if not home.is_dir() or home.is_symlink():
        raise BrowserEnvError("用户主目录异常，已停止。")
    cur = home
    for part in _PRIVATE_REL:
        nxt = cur / part
        if nxt.is_symlink():
            raise BrowserEnvError("浏览器私有目录路径包含符号链接，已停止。")
        if nxt.exists() and not nxt.is_dir():
            raise BrowserEnvError("浏览器私有目录路径被文件占用，已停止。")
        if not nxt.exists():
            if not create:
                return None
            try:
                nxt.mkdir(mode=0o700)
                os.chmod(nxt, 0o700)
            except OSError:
                raise BrowserEnvError("无法创建浏览器私有目录，已停止。") from None
        cur = nxt
    root = cur
    if not root.exists():
        return None
    if root.is_symlink() or not root.is_dir():
        raise BrowserEnvError("浏览器私有目录异常，已停止。")
    try:
        st = root.stat()
    except OSError:
        raise BrowserEnvError("无法读取浏览器私有目录状态，已停止。") from None
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise BrowserEnvError("浏览器私有目录不属于当前用户，已停止。")
    if st.st_mode & 0o077:
        raise BrowserEnvError("浏览器私有目录权限不安全，已停止。")
    if not _is_within(root, home):
        raise BrowserEnvError("浏览器私有目录不在用户主目录内，已停止。")
    return root


def _run(argv, env, timeout=30):
    try:
        proc = subprocess.run(
            argv,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", ""
    except OSError:
        return 127, "", ""


def _must_run(argv, env, label, timeout=900):
    rc, _out, _err = _run(argv, env, timeout=timeout)
    if rc != 0:
        raise BrowserEnvError(
            f"安装浏览器运行环境失败：{label}未成功，原环境未改动。"
        )


def _probe_playwright(python_path, env, browsers_path=None, private_env_dir=None):
    """返回 (是否可导入 Playwright, 已核验 Chromium 绝对路径或 None)。"""
    if private_env_dir is not None:
        if not _venv_python_safe(private_env_dir, python_path):
            return False, None
    elif not _python_executable_safe(python_path):
        return False, None
    penv = dict(env)
    for key in _STRIPPED_PROBE_ENV:
        penv.pop(key, None)
    if browsers_path is not None:
        penv["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers_path)
    rc, out, _err = _run(
        [python_path, "-I", "-B", "-c", _PROBE_CODE], penv, timeout=25
    )
    if rc != 0:
        return False, None
    lines = [line.strip() for line in (out or "").splitlines() if line.strip()]
    if not lines:
        return False, None
    try:
        data = json.loads(lines[-1])
    except ValueError:
        return False, None
    if not isinstance(data, dict):
        return False, None
    exe = data.get("executable")
    if not isinstance(exe, str) or not exe:
        return True, None
    if browsers_path is not None:
        if not _private_browser_safe(exe, browsers_path):
            return True, None
    elif private_env_dir is not None:
        if not _private_browser_safe(exe, private_env_dir / "browsers"):
            return True, None
    else:
        if not _current_browser_safe(exe, env):
            return True, None
    try:
        return True, str(Path(exe).resolve())
    except OSError:
        return True, None


def _system_browser_paths(env):
    home = _home(env)
    plat = _platform()
    if plat == "darwin":
        return [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            str(home / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            str(home / "Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
    if plat == "linux":
        # 只认固定系统目录，绝不从 PATH 猜测浏览器。
        return [
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/local/bin/google-chrome",
            "/usr/local/bin/chromium",
            "/snap/bin/chromium",
        ]
    return []


def _system_browser_roots(env):
    home = _home(env)
    if _platform() == "darwin":
        return ["/Applications", str(home / "Applications")]
    if _platform() == "linux":
        return [
            "/usr/bin",
            "/usr/local/bin",
            "/opt/google/chrome",
            "/opt/chromium",
            "/usr/lib/chromium",
            "/usr/lib/chromium-browser",
            "/usr/lib64/chromium",
            "/snap",
        ]
    return []


def _system_browser(env):
    uid = _uid()
    allowed = {uid, 0} if uid is not None else {0}
    roots = []
    for raw in _system_browser_roots(env):
        try:
            roots.append(Path(raw).resolve(strict=True))
        except OSError:
            continue
    for candidate in _system_browser_paths(env):
        if not isinstance(candidate, str) or not os.path.isabs(candidate):
            continue
        try:
            resolved = Path(candidate).resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            continue
        for root in roots:
            if resolved == root or not resolved.is_relative_to(root):
                continue
            if _system_path_tree_safe(root, resolved, allowed):
                return str(resolved)
    return None


def _is_usable_python(python_path, env):
    imported, exe = _probe_playwright(python_path, env)
    if not imported:
        return False
    if exe:
        return True
    return _system_browser(env) is not None


def _requirements_text():
    def block(name, version, hashes):
        lines = [f"{name}=={version} \\"]
        for idx, digest in enumerate(hashes):
            suffix = " \\" if idx < len(hashes) - 1 else ""
            lines.append(f"    --hash=sha256:{digest}{suffix}")
        return lines

    lines = block("playwright", PLAYWRIGHT_VERSION, PLAYWRIGHT_SHA256)
    lines.extend(block("greenlet", GREENLET_VERSION, GREENLET_SHA256))
    return "\n".join(lines) + "\n"


def _install_env(env, work, extra=None):
    out = dict(env)
    for key in _STRIPPED_INSTALL_ENV:
        out.pop(key, None)
    out.update({
        "PYTHONNOUSERSITE": "1",
        "PIP_NO_INPUT": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_CACHE_DIR": "1",
        "PIP_CONFIG_FILE": os.devnull,
        "TMPDIR": str(work / "tmp"),
        "XDG_CACHE_HOME": str(work / "cache"),
        "PIP_CACHE_DIR": str(work / "cache" / "pip"),
    })
    if extra:
        out.update(extra)
    return out


@contextlib.contextmanager
def _install_lock(root):
    try:
        import fcntl
    except ImportError:
        raise BrowserEnvError("当前系统不支持安装文件锁，已停止。") from None
    path = root / "install.lock"
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        raise BrowserEnvError("无法创建浏览器环境安装锁，已停止。") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_current(root):
    link = root / "current"
    if not link.exists() and not link.is_symlink():
        return "absent", None
    if not link.is_symlink():
        raise BrowserEnvError("浏览器私有环境入口异常，已停止。")
    try:
        target = os.readlink(link)
    except OSError:
        raise BrowserEnvError("浏览器私有环境入口异常，已停止。") from None
    target_path = Path(target)
    if not target_path.is_absolute():
        target_path = root / target_path
    if not _is_within(target_path, root):
        raise BrowserEnvError("浏览器私有环境入口越界，已停止。")
    if not target_path.is_dir():
        return "broken", target_path
    return "ok", target_path


def _private_state(root, env):
    state, env_dir = _read_current(root)
    if state != "ok":
        return state, None, None
    py = env_dir / "venv" / "bin" / "python3"
    py_str = str(py)
    if not _is_executable(py_str):
        return "broken", None, None
    imported, exe = _probe_playwright(py_str, env, private_env_dir=env_dir)
    if not imported:
        return "broken", None, None
    if exe:
        return "usable", py_str, exe
    if _system_browser(env):
        return "usable", py_str, None
    return "broken", None, None


def _write_env_pth(venv_dir, browsers_path):
    targets = []
    for name in ("lib", "lib64"):
        lib = venv_dir / name
        if lib.is_dir():
            targets.extend(
                p for p in sorted(lib.glob("python*/site-packages")) if p.is_dir()
            )
    if not targets:
        raise BrowserEnvError(
            "安装浏览器运行环境失败：隔离环境结构异常，原环境未改动。"
        )
    content = (
        "# generated by 浏览器环境.py; only for this private environment\n"
        f"import os; os.environ['PLAYWRIGHT_BROWSERS_PATH'] = {str(browsers_path)!r}\n"
    )
    for target in targets:
        path = target / "dianshang_caiwu_browser_env.pth"
        try:
            path.write_text(content, encoding="utf-8")
            os.chmod(path, 0o600)
        except OSError:
            raise BrowserEnvError(
                "安装浏览器运行环境失败：无法写入隔离环境配置，原环境未改动。"
            ) from None


def _install_private(root, env):
    with _install_lock(root):
        current = _current_python()
        if _is_usable_python(current, env):
            return current
        state, py, _exe = _private_state(root, env)
        if state == "usable":
            return py
        if not _python_executable_safe(current):
            raise BrowserEnvError("当前 Python 不可用或不安全，无法安装浏览器运行环境。")

        token = uuid.uuid4().hex[:12]
        final_dir = root / f"env-{token}"
        if final_dir.exists():
            raise BrowserEnvError(
                "安装浏览器运行环境失败：目标目录冲突，原环境未改动。"
            )
        staging = Path(tempfile.mkdtemp(prefix=f".staging-{token}-", dir=str(root)))
        os.chmod(staging, 0o700)
        link_tmp = root / f".current-{token}"
        published = False
        switched = False
        try:
            work = staging / ".work"
            (work / "tmp").mkdir(parents=True, mode=0o700)
            (work / "cache").mkdir(parents=True, mode=0o700)
            venv_dir = staging / "venv"
            browsers_stage = staging / "browsers"

            base_env = _install_env(env, work)
            _must_run(
                [current, "-I", "-B", "-m", "venv", str(venv_dir)],
                base_env,
                "创建隔离 Python 环境",
            )
            venv_python = venv_dir / "bin" / "python3"
            if not _is_executable(str(venv_python)):
                raise BrowserEnvError(
                    "安装浏览器运行环境失败：隔离环境不可用，原环境未改动。"
                )

            req = staging / "requirements.txt"
            try:
                req.write_text(_requirements_text(), encoding="utf-8")
                os.chmod(req, 0o600)
            except OSError:
                raise BrowserEnvError(
                    "安装浏览器运行环境失败：无法写入依赖清单，原环境未改动。"
                ) from None

            pip_env = _install_env(env, work)
            _must_run([
                str(venv_python), "-I", "-B", "-m", "pip", "install",
                "--isolated", "--no-input", "--disable-pip-version-check",
                "--no-cache-dir", "--only-binary=:all:", "--require-hashes",
                "--index-url", PYPI_INDEX, "-r", str(req),
            ], pip_env, "安装固定版本 Playwright")

            system_browser = _system_browser(env)
            downloaded = system_browser is None
            if downloaded:
                pw_env = _install_env(env, work, {
                    "PLAYWRIGHT_BROWSERS_PATH": str(browsers_stage),
                    "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "0",
                })
                _must_run([
                    str(venv_python), "-I", "-B", "-m", "playwright",
                    "install", "chromium",
                ], pw_env, "安装私有 Chromium")

            imported, exe = _probe_playwright(
                str(venv_python), env,
                browsers_path=(browsers_stage if downloaded else None),
                private_env_dir=staging,
            )
            if not imported:
                raise BrowserEnvError(
                    "安装浏览器运行环境失败：隔离环境不可用，原环境未改动。"
                )
            if downloaded:
                if not exe or not _is_within(exe, browsers_stage):
                    raise BrowserEnvError(
                        "安装浏览器运行环境失败：私有浏览器未就绪，原环境未改动。"
                    )
            elif not exe and system_browser is None:
                raise BrowserEnvError(
                    "安装浏览器运行环境失败：未找到可用浏览器，原环境未改动。"
                )

            shutil.rmtree(work, ignore_errors=True)
            final_browsers = final_dir / "browsers"
            _write_env_pth(venv_dir, final_browsers)
            try:
                os.replace(staging, final_dir)
            except OSError:
                raise BrowserEnvError(
                    "安装浏览器运行环境失败：无法发布隔离环境，原环境未改动。"
                ) from None
            published = True

            final_python = final_dir / "venv" / "bin" / "python3"
            imported, exe = _probe_playwright(
                str(final_python), env, private_env_dir=final_dir
            )
            if not imported:
                raise BrowserEnvError(
                    "安装浏览器运行环境失败：隔离环境自检未通过，原环境未改动。"
                )
            if downloaded:
                if not exe or not _is_within(exe, final_browsers):
                    raise BrowserEnvError(
                        "安装浏览器运行环境失败：私有浏览器自检未通过，原环境未改动。"
                    )
            elif not exe and system_browser is None:
                raise BrowserEnvError(
                    "安装浏览器运行环境失败：浏览器自检未通过，原环境未改动。"
                )

            try:
                os.symlink(final_dir.name, link_tmp)
                os.replace(link_tmp, root / "current")
            except OSError:
                raise BrowserEnvError(
                    "安装浏览器运行环境失败：无法切换私有环境，原环境未改动。"
                ) from None
            switched = True
            return str(final_python)
        except BaseException:
            try:
                if link_tmp.is_symlink() or link_tmp.exists():
                    link_tmp.unlink()
            except OSError:
                pass
            if published and not switched:
                shutil.rmtree(final_dir, ignore_errors=True)
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise


def ensure_browser(install=False):
    """返回可用 Python 绝对路径；install=False 严格只读，缺失抛 BrowserEnvError。"""
    if not isinstance(install, bool):
        raise BrowserEnvError("安装参数无效，已停止。")
    _check_platform()
    _check_python()
    env = dict(os.environ)
    current = _current_python()
    if _is_usable_python(current, env):
        return current
    root = _private_root_checked(env, create=False)
    if root is not None:
        state, py, _exe = _private_state(root, env)
        if state == "usable":
            return py
        if state == "broken" and not install:
            raise BrowserEnvError("已有浏览器私有环境不可用；请确认后重新安装。")
    if not install:
        raise BrowserEnvError(
            "缺少可用的浏览器运行环境；请确认后安装到用户私有目录。"
        )
    root = _private_root_checked(env, create=True)
    return _install_private(root, env)


def browser_launch_kwargs():
    """返回 Chromium 启动选项：仅 {"executable_path": 绝对路径} 或 {}。"""
    _check_platform()
    env = dict(os.environ)
    current = _current_python()
    imported, exe = _probe_playwright(current, env)
    if imported:
        if exe:
            return {"executable_path": exe}
        system = _system_browser(env)
        if system:
            return {"executable_path": system}
    root = _private_root_checked(env, create=False)
    if root is not None:
        state, _py, private_exe = _private_state(root, env)
        if state == "usable":
            if private_exe:
                return {"executable_path": private_exe}
            system = _system_browser(env)
            if system:
                return {"executable_path": system}
    if not imported:
        system = _system_browser(env)
        if system:
            return {"executable_path": system}
    raise BrowserEnvError(
        "未找到可用的 Chrome/Chromium 浏览器；请确认后安装浏览器运行环境。"
    )
