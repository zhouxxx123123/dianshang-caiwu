#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""应用接入：只读核对本人授权的指定已有飞书应用，确认后经正常界面取凭证直传官方 CLI。

复用 `飞书后台.BrowserSession` 的单一隔离浏览器与域名/请求拦截；进入上下文只做
只读打开、唯一目标核对与配置探测，不显示密钥、不写入。`attach()` 仅在锁内复核唯一
目标，必要时通过正常可见界面显示目标字段，将 App Secret 直接经匿名标准输入交给
受信官方 CLI，并回读 appId；任何不确定、已有其他配置、并发或越界均安全停止。
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import 飞书后台 as backend  # noqa: E402
import 安装环境 as envmod  # noqa: E402
import 账本绑定 as bindmod  # noqa: E402

OFFICIAL_ORIGIN = "https://open.feishu.cn"
OFFICIAL_HOST = "open.feishu.cn"
APP_LIST_URL = OFFICIAL_ORIGIN + "/app"
APP_ID_RE = re.compile(r"^cli_[A-Za-z0-9]{3,64}$")
LEDGER_NAME = "经营账"
CLI_TIMEOUT_SECONDS = 180
READ_TIMEOUT_SECONDS = 30
UI_WAIT_SECONDS = 5.0
PAGE_TIMEOUT_MS = 5000
CREDENTIALS_HEADING = "凭证与基础信息"
CREDENTIALS_NAV = "凭证与基础信息"
APP_ID_LABEL = "App ID"
APP_SECRET_LABEL = "App Secret"
SHOW_SECRET_LABEL = "显示"
CHALLENGE_MARKERS = (
    "登录", "飞书登录", "扫码登录", "立即登录",
    "安全验证", "身份验证", "验证码", "扫码验证",
    "完成验证", "请验证身份", "验证身份",
)
FORBIDDEN_MARKERS = ("无权限", "无权访问", "没有权限", "访问受限", "权限不足")
CHALLENGE_PATH_WORDS = ("login", "passport", "sso", "captcha", "verify", "verification", "security")
NAV_ROLES = ("link", "button", "tab", "menuitem")


class 应用接入错误(RuntimeError):
    """接入失败；消息固定且不含应用编号、密钥或页面原文。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _error(code, message):
    return 应用接入错误(code, message)


def _name(value, label):
    if not isinstance(value, str):
        raise _error("E_INPUT", f"{label}必须是非空中文名称")
    text = value.strip()
    if (not text or len(text) > 100
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)):
        raise _error("E_INPUT", f"{label}必须是非空中文名称")
    return text


def _basic_cli_path(value):
    if not isinstance(value, str) or not value.strip():
        raise _error("E_INPUT", "官方 CLI 路径不正确")
    path = value.strip()
    if not os.path.isabs(path) or any(ord(ch) < 32 for ch in path):
        raise _error("E_INPUT", "官方 CLI 路径必须是绝对路径")
    path = os.path.abspath(path)
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise _error("E_CLI", "官方 CLI 不可用，已停止")
    return path


def _cli_path(value, test_mode=False):
    path = _basic_cli_path(value)
    if test_mode:
        return path
    try:
        trusted = envmod.verified_cli()
    except Exception:
        raise _error("E_CLI", "官方 CLI 未通过受信固定版本校验，已停止") from None
    if not isinstance(trusted, str) or not os.path.isabs(trusted):
        raise _error("E_CLI", "官方 CLI 未通过受信固定版本校验，已停止")
    if path != trusted:
        raise _error("E_CLI", "官方 CLI 与受信固定版本不一致，已停止")
    return path


def _lock_path():
    return bindmod.attach_lock_path()


def _acquire_lock():
    path = _lock_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        raise _error("E_LOCKED", "无法创建接入锁，已停止") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise _error("E_LOCKED", "已有另一个应用接入流程正在进行，已停止") from None
    return fd


def _release_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _run_capture(argv, timeout=READ_TIMEOUT_SECONDS):
    try:
        proc = subprocess.run(
            argv,
            capture_output=True, text=True, encoding="utf-8",
            timeout=timeout, close_fds=True,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None, "", ""


def _parse_json(text):
    try:
        return json.loads(text or "")
    except ValueError:
        return None


def _probe_config(cli):
    """只读探测：返回 ('configured', app_id) 或 ('not_configured', None)。

    任何异常、格式不符或本机存在多个配置一律拒绝，不视为未配置。
    """
    rc, out, err = _run_capture([cli, "profile", "list"], READ_TIMEOUT_SECONDS)
    if rc != 0:
        raise _error("E_CONFIG_STATE", "无法确认本机应用配置状态，已停止")
    profiles = _parse_json(out)
    if not isinstance(profiles, list):
        raise _error("E_CONFIG_STATE", "本机应用配置状态格式异常，已停止")
    if profiles:
        if len(profiles) != 1 or not isinstance(profiles[0], dict):
            raise _error("E_CONFIG_AMBIGUOUS", "本机存在多个或不明确的应用配置，已停止")
        app_id = profiles[0].get("appId")
        if not isinstance(app_id, str) or not app_id.strip():
            raise _error("E_CONFIG_STATE", "本机应用配置状态不完整，已停止")
        app_id = app_id.strip()
        if not APP_ID_RE.fullmatch(app_id):
            raise _error("E_CONFIG_STATE", "本机应用配置状态异常，已停止")
        return "configured", app_id
    rc, out, err = _run_capture([cli, "auth", "status"], READ_TIMEOUT_SECONDS)
    raw = out.strip() or err.strip()
    payload = _parse_json(raw) if raw else None
    if rc == 0:
        if not isinstance(payload, dict):
            raise _error("E_CONFIG_STATE", "本机应用状态格式异常，已停止")
        app_id = payload.get("appId")
        if isinstance(app_id, str) and app_id.strip():
            app_id = app_id.strip()
            if not APP_ID_RE.fullmatch(app_id):
                raise _error("E_CONFIG_STATE", "本机应用状态异常，已停止")
            return "configured", app_id
        raise _error("E_CONFIG_STATE", "本机应用状态缺少必要信息，已停止")
    if isinstance(payload, dict) and payload.get("ok") is False:
        error = payload.get("error")
        if (isinstance(error, dict)
                and error.get("type") == "config"
                and error.get("subtype") == "not_configured"):
            return "not_configured", None
    raise _error("E_CONFIG_STATE", "本机应用配置状态探测异常，已停止")


def _map_backend_error(exc):
    code = getattr(exc, "code", "")
    if code == "E_LOGIN_REQUIRED":
        return _error("E_LOGIN_TIMEOUT", "等待本人完成官方登录超时或页面仍不确定，已停止")
    if code == "E_TARGET_UNVERIFIED":
        return _error("E_TARGET_UNVERIFIED", "检测到非官方域名跳转或目标无法确认，已停止")
    return _error("E_BROWSER", "浏览器页面无法确认，已停止")


def _check_blocked(session):
    if session.blocked_external:
        raise _error("E_TARGET_UNVERIFIED", "检测到非官方域名跳转，已停止")


def _sleep_page(console, seconds=0.1):
    try:
        console.page.wait_for_timeout(max(1, int(seconds * 1000)))
    except Exception:
        raise _error("E_BROWSER", "浏览器页面已关闭或不可用，已停止") from None


def _close_console(console):
    try:
        console.page.close()
    except Exception:
        pass


def _visible_items_now(locator, limit=50):
    try:
        total = locator.count()
    except Exception:
        raise _error("E_UI_TARGET", "页面无法核对，已停止") from None
    if total > limit:
        raise _error("E_UI_TARGET", "页面目标过多，无法唯一确认，已停止")
    found = []
    for index in range(total):
        item = locator.nth(index)
        try:
            if item.is_visible():
                found.append(item)
        except Exception:
            raise _error("E_UI_TARGET", "页面无法核对，已停止") from None
    return found


def _wait_visible_items(console, locator, timeout=None):
    deadline = time.monotonic() + (UI_WAIT_SECONDS if timeout is None else timeout)
    while True:
        items = _visible_items_now(locator)
        if items or time.monotonic() >= deadline:
            return items
        _sleep_page(console, 0.1)


def _visible_text_now(page, text):
    try:
        locator = page.get_by_text(text, exact=True)
        total = locator.count()
    except Exception:
        raise _error("E_UI_TARGET", "页面无法核对，已停止") from None
    for index in range(min(total, 50)):
        try:
            if locator.nth(index).is_visible():
                return True
        except Exception:
            raise _error("E_UI_TARGET", "页面无法核对，已停止") from None
    return False


def _page_url(console):
    try:
        return urlsplit(console.page.url)
    except Exception:
        raise _error("E_TARGET_UNVERIFIED", "页面地址无法确认，已停止") from None


def _challenge_kind(console):
    try:
        if console.is_login_page():
            parsed = _page_url(console)
            if (parsed.hostname in backend.LOGIN_HOSTS
                    or "login" in parsed.path.lower()
                    or "passport" in parsed.path.lower()
                    or "sso" in parsed.path.lower()):
                return "login"
            for marker in backend.LOGIN_HEADINGS:
                for role in ("heading", "button"):
                    if _visible_items_now(
                            console.page.get_by_role(role, name=marker, exact=True)):
                        return "login"
                if _visible_text_now(console.page, marker):
                    return "login"
            return "verify"
    except 应用接入错误:
        raise
    except Exception:
        raise _error("E_UI_TARGET", "无法确认登录或验证页面，已停止") from None
    parsed = _page_url(console)
    if parsed.hostname in backend.LOGIN_HOSTS:
        return "login"
    path = parsed.path.lower()
    if any(word in path for word in CHALLENGE_PATH_WORDS):
        if any(word in path for word in ("login", "passport", "sso")):
            return "login"
        return "verify"
    page = console.page
    for marker in CHALLENGE_MARKERS:
        try:
            for role in ("heading", "button"):
                if _visible_items_now(page.get_by_role(role, name=marker, exact=True)):
                    return "login" if marker in backend.LOGIN_HEADINGS else "verify"
        except 应用接入错误:
            raise
        except Exception:
            raise _error("E_UI_TARGET", "无法确认登录或验证页面，已停止") from None
    return None


def _is_unauthorized(console):
    for marker in FORBIDDEN_MARKERS:
        if _visible_text_now(console.page, marker):
            return True
    return False


def _wait_while_challenge(session, console, deadline):
    kind = _challenge_kind(console)
    while kind is not None:
        _check_blocked(session)
        if time.monotonic() >= deadline:
            if kind == "login":
                raise _error("E_LOGIN_TIMEOUT", "等待本人完成官方登录超时或页面仍不确定，已停止")
            raise _error("E_VERIFY_TIMEOUT", "等待本人完成安全验证超时或页面仍不确定，已停止")
        _sleep_page(console, 0.15)
        kind = _challenge_kind(console)


def _open_ready(session, url, section):
    deadline = time.monotonic() + max(0.1, float(getattr(backend, "LOGIN_WAIT_SECONDS", 180)))
    while True:
        _check_blocked(session)
        try:
            console = session._open(url, section)
        except backend.StopError as exc:
            raise _map_backend_error(exc) from None
        except Exception:
            raise _error("E_BROWSER", "页面无法打开，已停止") from None
        try:
            _check_blocked(session)
            if _is_unauthorized(console):
                raise _error("E_FORBIDDEN", "当前账号无权访问目标应用，已停止")
            kind = _challenge_kind(console)
            if kind is not None:
                _wait_while_challenge(session, console, deadline)
                _check_blocked(session)
                _close_console(console)
                continue
            _check_blocked(session)
            return console
        except 应用接入错误:
            _close_console(console)
            raise
        except Exception:
            _close_console(console)
            raise _error("E_TARGET_UNVERIFIED", "目标页面无法确认，已停止") from None


def _verify_url(console, kind, app_id=None):
    parsed = _page_url(console)
    if (parsed.scheme != "https" or parsed.hostname != OFFICIAL_HOST
            or parsed.username is not None or parsed.password is not None):
        raise _error("E_TARGET_UNVERIFIED", "页面不是官方开发者后台地址，已停止")
    path = parsed.path
    if kind == "home":
        if path not in ("/app", "/app/"):
            raise _error("E_TARGET_UNVERIFIED", "当前不是官方应用列表页，已停止")
        return parsed
    if not isinstance(app_id, str) or not APP_ID_RE.fullmatch(app_id):
        raise _error("E_TARGET_UNVERIFIED", "目标应用编号无法确认，已停止")
    base = f"/app/{app_id}"
    if kind == "app_any":
        if not (path == base or path == base + "/" or path.startswith(base + "/")):
            raise _error("E_TARGET_UNVERIFIED", "页面路径不属于已核目标应用，已停止")
        return parsed
    if kind == "credentials":
        if path in (base, base + "/"):
            return parsed
        if not path.startswith(base + "/"):
            raise _error("E_TARGET_UNVERIFIED", "页面路径不属于已核目标应用，已停止")
        rest = path[len(base) + 1:]
        if not rest or rest.startswith("/"):
            raise _error("E_TARGET_UNVERIFIED", "页面路径不属于已核目标应用，已停止")
        return parsed
    raise _error("E_TARGET_UNVERIFIED", "页面目标无法确认，已停止")


def _verify_identity(console, enterprise, app, app_id=None, timeout=None):
    deadline = time.monotonic() + (UI_WAIT_SECONDS if timeout is None else timeout)
    while True:
        values = [("企业", enterprise), ("应用", app)]
        if app_id is not None:
            values.append(("应用编号", app_id))
        missing = [label for label, value in values if not _visible_text_now(console.page, value)]
        if not missing:
            return
        if time.monotonic() >= deadline:
            raise _error("E_TARGET_UNVERIFIED", "页面企业、应用或应用编号与确认目标不一致，已停止")
        _sleep_page(console, 0.1)


def _assert_page_ready(session, console):
    _check_blocked(session)
    if _is_unauthorized(console):
        raise _error("E_FORBIDDEN", "当前账号无权访问目标应用，已停止")
    if _challenge_kind(console) is not None:
        _wait_while_challenge(
            session, console,
            time.monotonic() + max(0.1, float(getattr(backend, "LOGIN_WAIT_SECONDS", 180))),
        )
        _check_blocked(session)


def _click_and_wait(session, console, target, predicate, description):
    try:
        target.click(timeout=PAGE_TIMEOUT_MS)
    except Exception:
        _check_blocked(session)
        raise _error("E_TARGET_UNVERIFIED", f"无法打开{description}，已停止") from None
    deadline = time.monotonic() + UI_WAIT_SECONDS
    challenge_deadline = time.monotonic() + max(0.1, float(getattr(backend, "LOGIN_WAIT_SECONDS", 180)))
    while True:
        _check_blocked(session)
        if _is_unauthorized(console):
            raise _error("E_FORBIDDEN", "当前账号无权访问目标应用，已停止")
        if _challenge_kind(console) is not None:
            _wait_while_challenge(session, console, challenge_deadline)
            _check_blocked(session)
            continue
        if predicate(console):
            return
        if time.monotonic() >= deadline:
            raise _error("E_TARGET_UNVERIFIED", f"未能确认{description}页面，已停止")
        _sleep_page(console, 0.1)


def _visible_role_matches(console, role, name):
    try:
        locator = console.page.get_by_role(role, name=name, exact=True)
    except Exception:
        raise _error("E_UI_TARGET", "页面控件无法核对，已停止") from None
    return _visible_items_now(locator)


def _wait_unique_named(console, roles, name, description, timeout=None):
    deadline = time.monotonic() + (UI_WAIT_SECONDS if timeout is None else timeout)
    while True:
        found = []
        for role in roles:
            for (role_name, item) in [(role, it) for it in _visible_role_matches(console, role, name)]:
                found.append((role_name, item))
        if len(found) > 1:
            raise _error("E_UI_TARGET", f"页面存在多个{description}，已停止")
        if len(found) == 1:
            return found[0]
        if time.monotonic() >= deadline:
            raise _error("E_UI_TARGET", f"页面缺少唯一可用的{description}，已停止")
        _sleep_page(console, 0.1)


def _validate_app_href(console, href):
    if not isinstance(href, str) or not href.strip():
        raise _error("E_TARGET_UNVERIFIED", "应用链接地址无法确认，已停止")
    try:
        resolved = urljoin(console.page.url, href.strip())
        parsed = urlsplit(resolved)
    except Exception:
        raise _error("E_TARGET_UNVERIFIED", "应用链接地址无法确认，已停止") from None
    if (parsed.scheme != "https" or parsed.hostname != OFFICIAL_HOST
            or parsed.username is not None or parsed.password is not None):
        raise _error("E_TARGET_UNVERIFIED", "应用链接不是官方地址，已停止")
    match = re.fullmatch(r"/app/(cli_[A-Za-z0-9]{3,64})/?", parsed.path)
    if not match:
        raise _error("E_TARGET_UNVERIFIED", "应用链接路径不含可确认的应用编号，已停止")
    return match.group(1)


def _validate_credentials_href(console, href, app_id):
    if not isinstance(href, str) or not href.strip():
        raise _error("E_TARGET_UNVERIFIED", "凭证页面链接地址无法确认，已停止")
    try:
        resolved = urljoin(console.page.url, href.strip())
        parsed = urlsplit(resolved)
    except Exception:
        raise _error("E_TARGET_UNVERIFIED", "凭证页面链接地址无法确认，已停止") from None
    if (parsed.scheme != "https" or parsed.hostname != OFFICIAL_HOST
            or parsed.username is not None or parsed.password is not None):
        raise _error("E_TARGET_UNVERIFIED", "凭证页面链接不是官方地址，已停止")
    base = f"/app/{app_id}"
    if parsed.path in (base, base + "/"):
        return base
    prefix = base + "/"
    if (not parsed.path.startswith(prefix)
            or len(parsed.path) <= len(prefix)
            or parsed.path[len(prefix):].startswith("/")):
        raise _error("E_TARGET_UNVERIFIED", "凭证页面链接路径不属于已核目标应用，已停止")
    return parsed.path


def _verify_credentials_page(console, enterprise, app, app_id, session):
    _assert_page_ready(session, console)
    _verify_url(console, "credentials", app_id)
    _verify_identity(console, enterprise, app, app_id)
    deadline = time.monotonic() + UI_WAIT_SECONDS
    while not _visible_text_now(console.page, CREDENTIALS_HEADING):
        if time.monotonic() >= deadline:
            raise _error("E_TARGET_UNVERIFIED", "页面对象不是凭证与基础信息，已停止")
        _sleep_page(console, 0.1)


def _open_credentials_flow(session, enterprise, app, expected_app_id=None):
    console = _open_ready(session, APP_LIST_URL, "app_list")
    try:
        _assert_page_ready(session, console)
        _verify_url(console, "home")
        _verify_identity(console, enterprise, app)
        link_locator = console.page.get_by_role("link", name=app, exact=True)
        links = _wait_visible_items(console, link_locator)
        if len(links) == 0:
            raise _error("E_APP_NOT_FOUND", "未找到与确认名称一致的应用，已停止")
        if len(links) > 1:
            raise _error("E_APP_AMBIGUOUS", "找到多个同名应用，已停止")
        link = links[0]
        try:
            href = link.get_attribute("href")
        except Exception:
            raise _error("E_TARGET_UNVERIFIED", "无法确认应用链接，已停止") from None
        app_id = _validate_app_href(console, href)
        if expected_app_id is not None and app_id != expected_app_id:
            raise _error("E_TARGET_UNVERIFIED", "目标应用与进入时核对的不一致，已停止")
        _assert_page_ready(session, console)
        _verify_url(console, "home")
        _verify_identity(console, enterprise, app)
        again = _visible_items_now(link_locator)
        if len(again) != 1:
            raise _error("E_APP_AMBIGUOUS", "应用候选在点击前发生变化，已停止")
        link = again[0]
        _click_and_wait(
            session, console, link,
            lambda c: _path_has_app(c, app_id),
            "目标应用",
        )
        _verify_url(console, "app_any", app_id)
        _verify_identity(console, enterprise, app, app_id)

        role, nav = _wait_unique_named(console, NAV_ROLES, CREDENTIALS_NAV, "“凭证与基础信息”入口")
        href = None
        try:
            href = nav.get_attribute("href")
        except Exception:
            href = None
        expected_path = None
        if href:
            expected_path = _validate_credentials_href(console, href, app_id)

        _assert_page_ready(session, console)
        _verify_url(console, "app_any", app_id)
        _verify_identity(console, enterprise, app, app_id)
        _click_and_wait(
            session, console, nav,
            lambda c: _on_credentials_path(c, app_id, expected_path),
            "凭证与基础信息",
        )
        _verify_credentials_page(console, enterprise, app, app_id, session)
        return console, app_id
    except Exception:
        _close_console(console)
        raise


def _path_has_app(console, app_id):
    try:
        path = urlsplit(console.page.url).path
    except Exception:
        return False
    base = f"/app/{app_id}"
    return path == base or path == base + "/" or path.startswith(base + "/")


def _visible_heading_now(console, text):
    try:
        locator = console.page.get_by_role("heading", name=text, exact=True)
        return bool(_visible_items_now(locator))
    except 应用接入错误:
        raise
    except Exception:
        raise _error("E_UI_TARGET", "页面标题无法核对，已停止") from None


def _on_credentials_path(console, app_id, expected_path=None):
    try:
        path = urlsplit(console.page.url).path
    except Exception:
        return False
    base = f"/app/{app_id}"
    deeper = (
        path.startswith(base + "/")
        and len(path) > len(base) + 1
        and not path[len(base) + 1:].startswith("/")
    )
    if not (path in (base, base + "/") or deeper):
        return False
    if expected_path is not None:
        if expected_path.rstrip("/") == base:
            return _visible_heading_now(console, CREDENTIALS_HEADING)
        return path == expected_path
    if deeper:
        return True
    return _visible_heading_now(console, CREDENTIALS_HEADING)


def _unique_field(console, label):
    locator = console.page.get_by_label(label, exact=True)
    items = _wait_visible_items(console, locator)
    if len(items) != 1:
        raise _error("E_UI_TARGET", f"页面缺少唯一可用的「{label}」字段，已停止")
    try:
        if not items[0].is_enabled():
            raise _error("E_UI_TARGET", f"页面「{label}」字段不可用，已停止")
    except 应用接入错误:
        raise
    except Exception:
        raise _error("E_UI_TARGET", f"页面「{label}」字段无法核对，已停止") from None
    return items[0]


def _read_app_id_field(console, expected_app_id):
    field = _unique_field(console, APP_ID_LABEL)
    try:
        value = field.input_value().strip()
    except Exception:
        raise _error("E_UI_TARGET", "无法读取目标 App ID 字段，已停止") from None
    if not APP_ID_RE.fullmatch(value) or value != expected_app_id:
        raise _error("E_TARGET_UNVERIFIED", "页面 App ID 与应用路径不一致，已停止")


def _find_show_button(console, secret_field):
    try:
        field_id = secret_field.get_attribute("id")
    except Exception:
        raise _error("E_UI_TARGET", "无法核对目标 App Secret 控件，已停止") from None
    container = secret_field
    for _ in range(6):
        try:
            container = container.locator("xpath=..")
            buttons = container.get_by_role("button", name=SHOW_SECRET_LABEL, exact=True)
            total = buttons.count()
        except Exception:
            raise _error("E_UI_TARGET", "无法核对目标 App Secret 显示控件，已停止") from None
        if total > 50:
            raise _error("E_UI_TARGET", "目标显示控件过多，无法唯一确认，已停止")
        visible = []
        for index in range(total):
            button = buttons.nth(index)
            try:
                if button.is_visible():
                    visible.append(button)
            except Exception:
                raise _error("E_UI_TARGET", "无法核对目标 App Secret 显示控件，已停止") from None
        if len(visible) == 1:
            button = visible[0]
            try:
                aria = button.get_attribute("aria-controls")
            except Exception:
                raise _error("E_UI_TARGET", "无法核对目标 App Secret 显示控件，已停止") from None
            if aria:
                if field_id and aria == field_id:
                    return button
                continue
            try:
                inputs = container.locator("input")
                total_inputs = inputs.count()
                if total_inputs > 20:
                    continue
                visible_inputs = sum(1 for i in range(total_inputs)
                                     if inputs.nth(i).is_visible())
            except Exception:
                raise _error("E_UI_TARGET", "无法核对目标 App Secret 字段，已停止") from None
            if visible_inputs == 1:
                return button
        elif len(visible) > 1:
            continue
    raise _error("E_UI_TARGET", "页面缺少唯一的目标 App Secret“显示”控件，已停止")


def _reveal_secret(console, enterprise, app, app_id, session):
    field = _unique_field(console, APP_SECRET_LABEL)
    button = _find_show_button(console, field)
    _verify_credentials_page(console, enterprise, app, app_id, session)
    try:
        button.click(timeout=PAGE_TIMEOUT_MS)
    except Exception:
        _check_blocked(session)
        raise _error("E_UI_TARGET", "无法通过正常界面显示应用密钥，已停止") from None
    deadline = time.monotonic() + UI_WAIT_SECONDS
    while True:
        try:
            field_type = field.get_attribute("type")
            visible = field.is_visible()
        except Exception:
            raise _error("E_UI_TARGET", "无法确认应用密钥显示状态，已停止") from None
        if visible and (field_type or "").lower() != "password":
            break
        if time.monotonic() >= deadline:
            raise _error("E_UI_TARGET", "未能通过正常界面显示应用密钥，已停止")
        _sleep_page(console, 0.1)
    _verify_credentials_page(console, enterprise, app, app_id, session)
    _read_app_id_field(console, app_id)
    try:
        secret = field.input_value()
    except Exception:
        raise _error("E_UI_TARGET", "无法读取目标 App Secret 字段，已停止") from None
    if (not isinstance(secret, str) or not secret or len(secret) > 512
            or any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in secret)
            or "*" in secret):
        raise _error("E_UI_TARGET", "应用密钥不是可用的明文，已停止")
    return secret


def _run_config_init(cli, app_id, secret):
    argv = [
        cli, "config", "init",
        "--app-id", app_id,
        "--brand", "feishu",
        "--app-secret-stdin",
    ]
    payload = None
    proc = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            close_fds=True,
        )
        payload = (secret + "\n").encode("utf-8")
        proc.communicate(input=payload, timeout=CLI_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                proc.kill()
                proc.communicate()
            except Exception:
                pass
        raise _error("E_CLI_FAILED", "官方 CLI 接入超时，未确认写入配置，已停止") from None
    except (OSError, ValueError):
        raise _error("E_CLI_FAILED", "官方 CLI 接入未完成，未确认写入配置，已停止") from None
    finally:
        payload = None
    if proc is None or proc.returncode != 0:
        raise _error("E_CLI_FAILED", "官方 CLI 接入未完成，未确认写入配置；失败输出不回显")
    return True


def _build_scope(enterprise, app, app_id, ledger, permissions):
    if ledger != LEDGER_NAME:
        raise _error("E_SCOPE", "账本范围不正确，已停止")
    if not isinstance(permissions, dict):
        raise _error("E_SCOPE", "权限必须是权限代码到申请理由的对象")
    required = set(backend.PERMISSION_CODES)
    if set(permissions) != required:
        extra = sorted(set(permissions) - required)
        if extra:
            raise _error("E_SCOPE", "权限清单含白名单外权限，已停止")
        raise _error("E_SCOPE", "权限清单缺少固定权限，已停止")
    cleaned = {}
    for code in backend.PERMISSION_CODES:
        value = permissions[code]
        if not isinstance(value, str):
            raise _error("E_SCOPE", "权限申请理由格式不正确，已停止")
        text = value.strip()
        if (not text or len(text) > 200
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)):
            raise _error("E_SCOPE", "权限申请理由格式不正确，已停止")
        cleaned[code] = text
    return {
        "企业": enterprise,
        "应用": app,
        "应用编号": app_id,
        "账本": ledger,
        "权限": cleaned,
    }


class 接入会话:
    """只读核对后的会话句柄；不含密钥属性，repr 不暴露应用编号。"""

    def __init__(self, browser, enterprise, app, app_id, cli, configured, test_mode):
        self.browser = browser
        self._企业 = enterprise
        self._应用 = app
        self._应用编号 = app_id
        self._cli = cli
        self._test_mode = bool(test_mode)
        self.configured = bool(configured)
        self._closed = False

    @property
    def 企业(self):
        return self._企业

    @property
    def 应用(self):
        return self._应用

    def __repr__(self):
        return "<接入会话>"

    __str__ = __repr__

    def scope(self, 账本, 权限):
        scope = _build_scope(self._企业, self._应用, self._应用编号, 账本, 权限)
        self.browser.scope = scope
        return scope

    def _verify_target_page(self):
        if self._closed:
            raise _error("E_BROWSER", "接入会话已结束，已停止")
        return _open_credentials_flow(
            self.browser, self._企业, self._应用, expected_app_id=self._应用编号
        )

    def attach(self):
        if self._closed:
            raise _error("E_BROWSER", "接入会话已结束，已停止")
        fd = _acquire_lock()
        try:
            state, existing = _probe_config(self._cli)
            if state == "configured":
                if existing != self._应用编号:
                    raise _error("E_CONFIG_OTHER", "本机已有其他应用配置，禁止覆盖，已停止")
                console, found = self._verify_target_page()
                try:
                    if found != self._应用编号:
                        raise _error("E_TARGET_UNVERIFIED", "目标应用与进入时核对的不一致，已停止")
                finally:
                    _close_console(console)
                self.configured = True
                return True

            console, found = self._verify_target_page()
            try:
                if found != self._应用编号:
                    raise _error("E_TARGET_UNVERIFIED", "目标应用与进入时核对的不一致，已停止")
                _read_app_id_field(console, self._应用编号)
                state2, existing2 = _probe_config(self._cli)
                if state2 == "configured":
                    if existing2 != self._应用编号:
                        raise _error("E_CONFIG_OTHER", "本机已有其他应用配置，禁止覆盖，已停止")
                    self.configured = True
                    return True
                secret = _reveal_secret(
                    console, self._企业, self._应用, self._应用编号, self.browser
                )
                try:
                    state_before_write, existing_before_write = _probe_config(self._cli)
                    if state_before_write == "configured":
                        if existing_before_write != self._应用编号:
                            raise _error("E_CONFIG_OTHER", "本机已有其他应用配置，禁止覆盖，已停止")
                        self.configured = True
                        return True
                    self._cli = _cli_path(self._cli, self._test_mode)
                    _run_config_init(self._cli, self._应用编号, secret)
                finally:
                    secret = None
                state3, readback = _probe_config(self._cli)
                if state3 != "configured":
                    raise _error("E_READBACK_MISMATCH", "应用配置回读失败，已停止；未继续覆盖")
                if readback != self._应用编号:
                    raise _error("E_READBACK_MISMATCH", "应用配置回读不一致，已停止；未继续覆盖")
                self.configured = True
                return True
            finally:
                _close_console(console)
        finally:
            _release_lock(fd)


@contextlib.contextmanager
def 接入已有应用(企业, 应用, *, cli, test_router=None):
    """只读打开并核验指定已有应用；返回上下文会话，退出时关闭浏览器与清理。"""
    enterprise = _name(企业, "企业")
    app = _name(应用, "应用")
    test_mode = test_router is not None
    cli_path = _cli_path(cli, test_mode)
    state, existing_app_id = _probe_config(cli_path)

    session = None
    conn = None
    try:
        partial_scope = {
            "企业": enterprise,
            "应用": app,
            "应用编号": "",
            "账本": LEDGER_NAME,
            "权限": {},
        }
        session = backend.BrowserSession(partial_scope, test_router=test_router)
        try:
            session.__enter__()
        except backend.StopError as exc:
            raise _map_backend_error(exc) from None
        except Exception:
            raise _error("E_BROWSER", "浏览器无法启动，已停止") from None
        console, app_id = _open_credentials_flow(session, enterprise, app)
        try:
            if existing_app_id is not None and existing_app_id != app_id:
                raise _error("E_CONFIG_OTHER", "本机已有其他应用配置，禁止覆盖，已停止")
            configured = existing_app_id == app_id
        finally:
            _close_console(console)
        conn = 接入会话(session, enterprise, app, app_id, cli_path, configured, test_mode)
        yield conn
    finally:
        if conn is not None:
            conn._closed = True
        if session is not None:
            try:
                session.__exit__(None, None, None)
            except Exception:
                pass
