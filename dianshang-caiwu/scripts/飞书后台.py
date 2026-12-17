#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书后台浏览器入口。

线上入口：`--真实后台` + `--范围`，仅生成固定官方入口
  https://open.feishu.cn/app/{应用编号}/auth
  https://open.feishu.cn/app/{应用编号}/version
使用隔离、可见的 Playwright 浏览器，不连接远程调试端口、不读取/保存凭证；登录页、目标不一致、
非官方跳转、页面对象/权限/状态不确定时立即停止并交宿主自带浏览器按 references/飞书后台.md 操作。
合伙人邀请不提供线上脚本入口，只由宿主浏览器在本账分享面板按确认目标与权限执行。
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import 安装环境 as envmod  # noqa: E402

SCRIPT_VERSION = 1
OFFICIAL_ORIGIN = "https://open.feishu.cn"
OFFICIAL_HOST = "open.feishu.cn"
LOGIN_HOSTS = frozenset({"accounts.feishu.cn", "passport.feishu.cn"})
LOGIN_WAIT_SECONDS = 180
LOGIN_HEADINGS = ("登录", "飞书登录", "扫码登录", "立即登录")
OFFICIAL_SUBRESOURCE_SUFFIXES = (".feishu.cn", ".feishucdn.com")
APP_ID_RE = re.compile(r"^cli_[A-Za-z0-9]{3,64}$")
ALLOWED_PARTNER_ROLES = ("可阅读", "可编辑")
PERMISSION_STATUSES = ("未申请", "待审批", "已开通", "已拒绝")
VERSION_STATUSES = ("未提交", "草稿", "待审核", "已发布", "已拒绝")
PAGE_HEADING_ALIASES = {
    "权限管理": ("权限管理", "权限配置"),
    "版本管理": ("版本管理", "版本管理与发布", "版本详情"),
}
APPROVAL_WORDS = ("同意", "通过", "批准", "审批")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")

# 固定表：接口实际需要的最小多维表格权限（逐项对照本机 lark-cli 1.0.101 声明与官方文档）。
PERMISSIONS = (
    {
        "代码": "base:app:read",
        "显示名": "获取多维表格信息",
        "理由": "核对已绑定经营账多维表格信息，用于账本接入与只读检查",
        "依据": "scripts/账本接口.py（+base-get）",
    },
    {
        "代码": "base:table:read",
        "显示名": "获取数据表信息",
        "理由": "核对已绑定经营账的 23 张数据表是否齐备",
        "依据": "scripts/账本接口.py（+table-list）",
    },
    {
        "代码": "base:field:read",
        "显示名": "获取字段信息",
        "理由": "核对已绑定经营账 23 张表的字段是否齐备",
        "依据": "scripts/账本接入.py（+field-list）",
    },
    {
        "代码": "base:record:read",
        "显示名": "检索特定记录",
        "理由": "读取已绑定经营账记录，用于查账、核对与只读预演",
        "依据": "scripts/账本接口.py（+record-list/+record-get）",
    },
    {
        "代码": "base:record:create",
        "显示名": "新增记录",
        "理由": "在已绑定经营账登记经确认的业务记录并读回",
        "依据": "scripts/账本接口.py（+record-batch-create）",
    },
    {
        "代码": "base:record:update",
        "显示名": "更新记录",
        "理由": "更新已绑定经营账中经确认的业务记录并读回",
        "依据": "scripts/账本接口.py（+record-batch-update）",
    },
    {
        "代码": "base:record:delete",
        "显示名": "删除记录",
        "理由": "删除已绑定经营账中经确认的收支流水记录（脚本入口另有确认）",
        "依据": "scripts/账本接口.py（+record-delete）",
    },
)
PERMISSION_CODES = tuple(item["代码"] for item in PERMISSIONS)
SCOPE_KEYS = frozenset({"企业", "应用", "应用编号", "账本", "权限"})
VERSION_KEYS = frozenset({"版本号", "更新说明"})
INVITE_KEYS = frozenset({"账本", "合伙人", "权限"})


class StopError(RuntimeError):
    code = "E_GUARD"
    exit_code = 3
    display_status = "已停止"

    def __init__(self, message, result=None, display_status=None):
        super().__init__(message)
        self.result = result or {}
        if display_status is not None:
            self.display_status = display_status


class ScopeError(StopError):
    code = "E_SCOPE"
    exit_code = 2


class GuardError(StopError):
    code = "E_GUARD"
    exit_code = 3


class LoginRequired(StopError):
    code = "E_LOGIN_REQUIRED"
    exit_code = 4


class ConfirmError(StopError):
    code = "E_CONFIRM"
    exit_code = 5


class PendingError(StopError):
    code = "E_PENDING"
    exit_code = 6
    display_status = "待审批"


class RejectedError(StopError):
    code = "E_REJECTED"
    exit_code = 7
    display_status = "已拒绝"


class TargetUnverified(StopError):
    code = "E_TARGET_UNVERIFIED"
    exit_code = 8


class MissingError(StopError):
    code = "E_MISSING"
    exit_code = 9


class NotSubmitted(StopError):
    code = "E_NOT_SUBMITTED"
    exit_code = 10


class HostOnlyError(StopError):
    code = "E_HOST_ONLY"
    exit_code = 11


def _no_duplicate_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("重复键")
        out[key] = value
    return out


def _load_json_object(path, label):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"),
                          object_pairs_hook=_no_duplicate_keys)
    except (OSError, ValueError):
        raise ScopeError(f"{label}无法读取或不是合法 JSON 对象") from None
    if not isinstance(data, dict):
        raise ScopeError(f"{label}必须是 JSON 对象")
    return data


def _load_stdin_object(label):
    try:
        data = json.loads(sys.stdin.read(), object_pairs_hook=_no_duplicate_keys)
    except ValueError:
        raise ScopeError(f"{label}不是合法 JSON 对象") from None
    if not isinstance(data, dict):
        raise ScopeError(f"{label}必须是 JSON 对象")
    return data


def _text(value, label, max_length, allow_newline=False):
    if not isinstance(value, str):
        raise ScopeError(f"{label}必须是文本")
    text = value.strip()
    if not text or len(text) > max_length:
        raise ScopeError(f"{label}不能为空且不得超过 {max_length} 字")
    forbidden = "\r\t" if allow_newline else "\r\n\t"
    if any(ch in text for ch in forbidden):
        raise ScopeError(f"{label}含有不允许的控制字符")
    return text


def load_scope(path):
    raw = _load_json_object(path, "范围文件")
    if set(raw) != SCOPE_KEYS:
        raise ScopeError("范围文件键必须恰为：企业、应用、应用编号、账本、权限")
    app_id = _text(raw["应用编号"], "应用编号", 80)
    if not APP_ID_RE.fullmatch(app_id):
        raise ScopeError("应用编号格式不正确（应为已验证的 cli_ 开头应用编号）")
    scope = {
        "企业": _text(raw["企业"], "企业", 100),
        "应用": _text(raw["应用"], "应用", 100),
        "应用编号": app_id,
        "账本": _text(raw["账本"], "账本", 100),
        "权限": {},
    }
    perms = raw["权限"]
    if not isinstance(perms, dict):
        raise ScopeError("权限必须是“权限代码→申请理由”的对象")
    if set(perms) != set(PERMISSION_CODES):
        extra = sorted(set(perms) - set(PERMISSION_CODES))
        missing = sorted(set(PERMISSION_CODES) - set(perms))
        if extra:
            raise ScopeError("权限清单含白名单外权限：" + "、".join(extra))
        raise ScopeError("权限清单缺少固定权限：" + "、".join(missing))
    for code in PERMISSION_CODES:
        scope["权限"][code] = _text(perms[code], f"权限 {code} 的申请理由", 200)
    return scope


def load_version(path):
    raw = _load_json_object(path, "版本文件")
    if set(raw) != VERSION_KEYS:
        raise ScopeError("版本文件键必须恰为：版本号、更新说明")
    return {
        "版本号": _text(raw["版本号"], "版本号", 40),
        "更新说明": _text(raw["更新说明"], "更新说明", 500, allow_newline=True),
    }


def load_invite(path_or_dash, scope):
    raw = _load_stdin_object("邀请对象") if path_or_dash == "-" else _load_json_object(path_or_dash, "邀请对象")
    if set(raw) != INVITE_KEYS:
        raise ScopeError("邀请对象键必须恰为：账本、合伙人、权限")
    ledger = _text(raw["账本"], "账本", 100)
    if ledger != scope["账本"]:
        raise ScopeError("邀请对象不是确认范围内这本账")
    partner = _text(raw["合伙人"], "合伙人", 120)
    role = _text(raw["权限"], "权限", 20)
    if role not in ALLOWED_PARTNER_ROLES:
        raise ScopeError("合伙人权限只允许：可阅读、可编辑")
    return {"账本": ledger, "合伙人": partner, "权限": role}


def app_url(app_id, section):
    if not isinstance(app_id, str) or not APP_ID_RE.fullmatch(app_id):
        raise ScopeError("应用编号格式不正确")
    if section not in ("auth", "version"):
        raise ScopeError("不支持的官方入口")
    return f"{OFFICIAL_ORIGIN}/app/{quote(app_id, safe='')}/{section}"


_PROTECTED_TOKENS = tuple(sorted(set(PERMISSION_CODES) | set(PERMISSION_STATUSES)
                                  | set(VERSION_STATUSES) | set(ALLOWED_PARTNER_ROLES),
                                  key=len, reverse=True))


def _safe_text(text):
    """对自由文本脱敏；权限代码、状态与摘要等协议值保持原样。"""
    value = str(text)
    placeholders = {}
    for index, token in enumerate(_PROTECTED_TOKENS):
        if token and token in value:
            placeholder = f"@@{index}@@"
            while placeholder in value:
                placeholder += "#"
            placeholders[placeholder] = token
            value = value.replace(token, placeholder)
    value = envmod.redact(value)
    for placeholder, token in placeholders.items():
        value = value.replace(placeholder, token)
    return value


def _mask_partner(partner):
    if not isinstance(partner, str) or len(partner) <= 1:
        return "<已隐藏>"
    return partner[0] + "***"


def _digest(action, scope, payload, observed):
    body = {
        "脚本版本": SCRIPT_VERSION,
        "动作": action,
        "范围": scope,
        "输入": payload,
        "现状": observed,
        "固定权限": list(PERMISSION_CODES),
    }
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _playwright_api():
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import expect, sync_playwright
    except Exception:
        raise GuardError("本机未安装 Playwright；不自动安装，请改用宿主自带浏览器按 references/飞书后台.md 操作") from None
    return sync_playwright, expect, PlaywrightError


def _browser_launch_options():
    """读取浏览器环境模块提供的启动参数；缺失、异常或选项非法一律停止，禁止退回默认启动。"""
    try:
        import 浏览器环境
    except Exception:
        raise GuardError("浏览器环境组件缺失或不可用，已停止；请助手运行 --确认安装浏览器") from None
    getter = getattr(浏览器环境, "browser_launch_kwargs", None)
    if not callable(getter):
        raise GuardError("浏览器环境组件缺少启动参数校验，已停止；请助手运行 --确认安装浏览器")
    try:
        raw = getter()
    except Exception:
        raise GuardError("浏览器环境校验失败，已停止；请助手运行 --确认安装浏览器") from None
    if not isinstance(raw, dict) or set(raw) != {"executable_path"}:
        raise GuardError("浏览器启动参数不合法，已停止；请助手运行 --确认安装浏览器")
    path = raw.get("executable_path")
    if not (isinstance(path, str) and path.strip() and Path(path).is_absolute()):
        raise GuardError("浏览器启动路径不合法，已停止；请助手运行 --确认安装浏览器")
    return {"executable_path": path}


class ConsolePage:
    """页面语义守卫：只按域名、URL、应用的精确文本、角色与可访问名称操作。"""

    def __init__(self, page, expect, pw_error, scope, section):
        self.page = page
        self.expect = expect
        self.pw_error = pw_error
        self.scope = scope
        self.section = section

    def _expect_errors(self):
        return (self.pw_error, AssertionError)

    def one(self, locator, label):
        try:
            self.expect(locator).to_have_count(1, timeout=4000)
            self.expect(locator).to_be_visible(timeout=4000)
            self.expect(locator).to_be_enabled(timeout=4000)
        except self._expect_errors():
            raise GuardError(f"页面缺少唯一可用的「{label}」，已停止") from None
        return locator

    def _visible_exact_text_in(self, root, text):
        try:
            locator = root.get_by_text(text, exact=True)
            count = locator.count()
            for i in range(min(count, 8)):
                if locator.nth(i).is_visible():
                    return True
        except self._expect_errors():
            raise GuardError("无法核对页面文本，已停止") from None
        return False

    def _visible_exact_text(self, text):
        return self._visible_exact_text_in(self.page, text)

    def is_login_page(self):
        try:
            parsed = urlsplit(self.page.url)
        except ValueError:
            return True
        if parsed.hostname in LOGIN_HOSTS:
            return True
        path = parsed.path.lower()
        if any(word in path for word in ("login", "passport", "sso")):
            return True
        for role in ("heading", "button"):
            for name in LOGIN_HEADINGS:
                try:
                    if self.page.get_by_role(role, name=name, exact=True).count():
                        return True
                except self._expect_errors():
                    continue
        return False

    def stop_if_login(self):
        if self.is_login_page():
            raise LoginRequired("当前是登录页；脚本不代填账号/密码、不点击登录、不读取登录态，请改用宿主浏览器按 references/飞书后台.md 操作")

    def verify_location(self):
        parsed = urlsplit(self.page.url)
        expected = f"/app/{self.scope['应用编号']}/{self.section}"
        if (parsed.scheme != "https" or parsed.hostname != OFFICIAL_HOST
                or parsed.path != expected):
            raise TargetUnverified("页面地址不是确认的官方应用入口，已停止；请改用宿主浏览器核验目标")
        if parsed.username is not None or parsed.password is not None:
            raise TargetUnverified("页面地址含不允许的认证信息，已停止")

    def verify_identity(self):
        for label, value in (("企业", self.scope["企业"]),
                             ("应用", self.scope["应用"]),
                             ("应用编号", self.scope["应用编号"])):
            if not self._visible_exact_text(value):
                raise TargetUnverified(f"页面上无法确认{label}与范围一致，已停止；请宿主核验精确目标")

    def verify_page(self, heading):
        self.stop_if_login()
        self.verify_location()
        self.verify_identity()
        aliases = PAGE_HEADING_ALIASES.get(heading, (heading,))
        if not any(self._visible_exact_text(text) for text in aliases):
            raise TargetUnverified(f"页面对象不是「{heading}」，已停止；请宿主核验精确目标")

    def _visible_count(self, locator):
        try:
            count = locator.count()
            visible = 0
            for i in range(count):
                if locator.nth(i).is_visible():
                    visible += 1
            return visible
        except self._expect_errors():
            raise GuardError("无法核对页面控件，已停止") from None

    def _visible_dialogs(self):
        dialogs = self.page.get_by_role("dialog")
        try:
            count = dialogs.count()
            visible = []
            for i in range(count):
                item = dialogs.nth(i)
                if item.is_visible():
                    visible.append(item)
            return visible
        except self._expect_errors():
            raise GuardError("无法核对页面弹窗，已停止") from None

    def _wait_for_dialog(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            dialogs = self._visible_dialogs()
            if len(dialogs) > 1:
                raise GuardError("出现多个弹窗，已停止")
            if len(dialogs) == 1:
                return dialogs[0]
            if time.monotonic() >= deadline:
                return None
            try:
                self.page.wait_for_timeout(100)
            except self._expect_errors():
                raise GuardError("页面不可用，无法等待弹窗，已停止") from None

    def _guard_no_approval_buttons(self, root):
        try:
            buttons = root.get_by_role("button")
            count = buttons.count()
            for i in range(count):
                button = buttons.nth(i)
                if not button.is_visible():
                    continue
                name = (button.inner_text() or "").strip()
                if any(word in name for word in APPROVAL_WORDS):
                    raise GuardError("出现审批类按钮，已停止；不代替审批")
        except GuardError:
            raise
        except self._expect_errors():
            raise GuardError("无法核对弹窗按钮，已停止") from None

    def _dialog_action_button(self, dialog, *, allowed, required=None,
                              ignored=("取消", "关闭")):
        self._guard_no_approval_buttons(dialog)
        found = []
        try:
            buttons = dialog.get_by_role("button")
            for i in range(buttons.count()):
                button = buttons.nth(i)
                if not button.is_visible():
                    continue
                name = (button.inner_text() or "").strip()
                if name in allowed:
                    found.append((name, button))
                elif name in ignored:
                    continue
                else:
                    raise GuardError("弹窗出现未预期按钮，已停止")
        except GuardError:
            raise
        except self._expect_errors():
            raise GuardError("无法核对弹窗按钮，已停止") from None
        if required is not None:
            matches = [button for name, button in found if name == required]
            if len(matches) != 1:
                raise GuardError("弹窗操作按钮不唯一，已停止")
            return matches[0]
        if len(found) != 1:
            raise GuardError("弹窗提交按钮不唯一，已停止")
        return found[0][1]

    def _row_reason_field(self, row, code):
        label = row.get_by_label("申请理由", exact=True)
        try:
            count = label.count()
        except self._expect_errors():
            raise GuardError("无法核对申请理由输入框，已停止") from None
        if count == 0:
            return None
        if count != 1:
            raise GuardError(f"「{code}」申请理由输入框不唯一，已停止")
        return self.one(label, f"「{code}」申请理由")

    def _fill_reason(self, field, expected, code):
        if not isinstance(expected, str) or not expected:
            raise GuardError("申请理由为空，已停止")
        try:
            field.fill(expected)
            if field.input_value() != expected:
                raise GuardError(f"权限「{code}」申请理由填写不一致，已停止")
        except GuardError:
            raise
        except self._expect_errors():
            raise GuardError(f"权限「{code}」申请理由无法填写，已停止") from None

    def detect_permission_branch(self):
        batch_visible = self._visible_count(
            self.page.get_by_role("button", name="批量开通", exact=True)
        )
        save_visible = self._visible_count(
            self.page.get_by_role("button", name="保存", exact=True)
        )
        official_heading = self._visible_exact_text("权限配置")
        legacy_heading = self._visible_exact_text("权限管理")
        if batch_visible > 1:
            raise GuardError("批量开通按钮不唯一，已停止")
        if batch_visible == 1 and save_visible > 0:
            raise GuardError("权限页面同时出现批量开通与逐项保存，无法确认对象，已停止")
        if batch_visible == 1:
            return "official"
        if official_heading:
            if save_visible > 0:
                raise GuardError("权限页面同时出现权限配置与逐项保存，无法确认对象，已停止")
            return "official"
        if legacy_heading:
            if save_visible >= 1:
                return "legacy"
            # 官方批量开通按钮可能勾选后才出现；后续只按精确选择器操作，缺失即停止。
            return "official"
        raise GuardError("无法唯一确认权限页面对象，已停止")

    def detect_version_branch(self):
        official = any(self._visible_exact_text(text)
                       for text in ("版本管理与发布", "版本详情"))
        if official:
            return "official"
        if self._visible_exact_text("版本管理"):
            return "legacy"
        raise TargetUnverified("页面对象不是版本管理，已停止；请宿主核验精确目标")

    def collect_checked_permissions(self, actions):
        search = self.one(self.page.get_by_label("搜索权限", exact=True), "搜索权限输入框")
        try:
            search.fill("")
            self.expect(self.page.get_by_role("rowheader").first).to_be_visible(timeout=2000)
        except self._expect_errors():
            raise GuardError("无法显示权限列表以核对勾选项，已停止") from None
        checked = []
        try:
            boxes = self.page.get_by_role("checkbox")
            for i in range(boxes.count()):
                box = boxes.nth(i)
                if not box.is_checked():
                    continue
                row = box.locator("xpath=ancestor::*[@role='row' or local-name()='tr'][1]")
                if row.count() != 1:
                    raise GuardError("已勾选项无法归属唯一权限行，已停止")
                headers = row.get_by_role("rowheader")
                if headers.count() != 1:
                    raise GuardError("已勾选项无法对应唯一权限，已停止")
                code = headers.first.inner_text().strip()
                if code not in PERMISSION_CODES:
                    raise GuardError("检测到白名单外权限被勾选，已停止")
                checked.append(code)
        except GuardError:
            raise
        except self._expect_errors():
            raise GuardError("无法核对已勾选权限，已停止") from None
        if len(checked) != len(actions) or set(checked) != set(actions):
            raise GuardError("已勾选权限与计划不一致，已停止")

    def apply_permissions_official(self, scope, actions):
        self.verify_page("权限管理")
        for code in actions:
            self.verify_page("权限管理")
            row = self.permission_row(code)
            if self.permission_status(row, code) != "未申请":
                raise ConfirmError(f"权限「{code}」状态在确认后变化，已停止")
            checkbox = self.one(row.get_by_role("checkbox"), f"「{code}」勾选框")
            if checkbox.is_checked():
                raise GuardError(f"权限「{code}」勾选框状态异常，已停止")
            try:
                checkbox.check()
            except (self.pw_error, AssertionError):
                raise GuardError(f"权限「{code}」勾选失败，已停止") from None
            if not checkbox.is_checked():
                raise GuardError(f"权限「{code}」勾选框未生效，已停止")
            row = self.permission_row(code)
            if self.permission_status(row, code) != "未申请":
                raise ConfirmError(f"权限「{code}」状态在勾选后变化，已停止")
            reason_box = self._row_reason_field(row, code)
            if reason_box is not None:
                self._fill_reason(reason_box, scope["权限"][code], code)
        self.verify_page("权限管理")
        self.collect_checked_permissions(actions)
        self.verify_page("权限管理")
        button = self.one(
            self.page.get_by_role("button", name="批量开通", exact=True), "批量开通"
        )
        try:
            button.click()
        except (self.pw_error, AssertionError):
            raise GuardError("无法点击批量开通，已停止") from None
        dialog = self._wait_for_dialog(1.0)
        if dialog is None:
            return
        self.submit_batch_dialog(dialog, scope, actions)

    def submit_batch_dialog(self, dialog, scope, actions):
        self._guard_no_approval_buttons(dialog)
        visible_codes = []
        try:
            headers = dialog.get_by_role("rowheader")
            for i in range(headers.count()):
                header = headers.nth(i)
                if not header.is_visible():
                    continue
                code = header.inner_text().strip()
                if code not in actions:
                    raise GuardError("弹窗含计划外权限，已停止")
                visible_codes.append(code)
        except GuardError:
            raise
        except self._expect_errors():
            raise GuardError("无法读取弹窗权限清单，已停止") from None
        if len(visible_codes) != len(actions) or set(visible_codes) != set(actions):
            raise GuardError("弹窗权限清单与计划不一致，已停止")
        for code in actions:
            row = self.one(
                dialog.get_by_role("row").filter(
                    has=self.page.get_by_role("rowheader", name=code, exact=True)
                ),
                f"弹窗「{code}」权限行",
            )
            reason_box = self._row_reason_field(row, code)
            if reason_box is None:
                raise GuardError("弹窗缺少申请理由输入框，已停止")
            self._fill_reason(reason_box, scope["权限"][code], code)
        self.verify_page("权限管理")
        self._guard_no_approval_buttons(dialog)
        submit = self._dialog_action_button(
            dialog,
            allowed={"提交申请", "确认开通", "确定", "提交"},
        )
        try:
            submit.click()
            self.expect(dialog).to_be_hidden(timeout=4000)
        except (self.pw_error, AssertionError):
            raise GuardError("弹窗提交未得到确定结果，已停止") from None

    def read_availability_scope(self):
        locator = self.one(self.page.get_by_label("可用范围", exact=True), "可用范围")
        try:
            tag = locator.evaluate("el => el.tagName.toLowerCase()")
            if tag in ("input", "textarea", "select"):
                value = locator.input_value().strip()
            else:
                value = locator.inner_text().strip()
        except self._expect_errors():
            raise GuardError("无法读取可用范围，已停止") from None
        if not value:
            raise GuardError("可用范围为空，已停止")
        return value

    def read_current_application_reason(self):
        return self._read_version_summary("当前申请理由")

    def publish_version_official(self, scope, version):
        self.verify_page("版本管理")
        create = self.one(
            self.page.get_by_role("button", name="创建版本", exact=True), "创建版本"
        )
        try:
            create.click()
        except (self.pw_error, AssertionError):
            raise GuardError("无法打开版本详情，已停止") from None
        self.verify_page("版本管理")
        if not self._visible_exact_text("版本详情"):
            raise TargetUnverified("未进入版本详情页面，已停止；请宿主核验精确目标")
        baseline_scope = self.read_availability_scope()
        v_input = self.one(self.page.get_by_label("应用版本号", exact=True), "应用版本号")
        n_input = self.one(self.page.get_by_label("更新说明", exact=True), "更新说明")
        r_input = self.one(self.page.get_by_label("申请理由", exact=True), "申请理由")
        try:
            v_input.fill(version["版本号"])
            n_input.fill(version["更新说明"])
            r_input.fill(version["更新说明"])
            if (v_input.input_value() != version["版本号"]
                    or n_input.input_value() != version["更新说明"]
                    or r_input.input_value() != version["更新说明"]):
                raise GuardError("版本详情字段填写不一致，已停止")
        except GuardError:
            raise
        except self._expect_errors():
            raise GuardError("版本详情无法填写，已停止") from None
        if self.read_availability_scope() != baseline_scope:
            raise GuardError("可用范围发生变化，已停止")
        self.verify_page("版本管理")
        save = self.one(self.page.get_by_role("button", name="保存", exact=True), "保存")
        try:
            save.click()
        except (self.pw_error, AssertionError):
            raise GuardError("保存版本详情失败，已停止") from None
        dialog = self._wait_for_dialog(4.0)
        if dialog is None:
            raise GuardError("保存后未出现申请线上发布弹窗，已停止")
        self._guard_no_approval_buttons(dialog)
        if not self._visible_exact_text_in(dialog, version["版本号"]):
            raise TargetUnverified("弹窗目标版本与确认不一致，已停止")
        self.verify_location()
        self.verify_identity()
        apply_button = self._dialog_action_button(
            dialog, allowed={"申请线上发布"}, required="申请线上发布"
        )
        try:
            apply_button.click()
            self.expect(dialog).to_be_hidden(timeout=5000)
        except (self.pw_error, AssertionError):
            raise GuardError("申请线上发布未得到确定结果，已停止") from None
        try:
            self.page.reload(wait_until="domcontentloaded", timeout=10000)
        except Exception:
            raise GuardError("发布后无法重新核对版本状态，已停止") from None
        return baseline_scope

    def permission_row(self, code):
        search = self.one(self.page.get_by_label("搜索权限", exact=True), "搜索权限输入框")
        try:
            search.fill(code)
            self.expect(self.page.get_by_role("rowheader")).to_have_count(1, timeout=3000)
        except self._expect_errors():
            raise GuardError(f"搜索权限「{code}」未得到唯一结果，已停止") from None
        header = self.one(self.page.get_by_role("rowheader"), "权限名称")
        if header.inner_text().strip() != code:
            raise GuardError("搜索结果与目标权限不一致，已停止")
        return self.one(
            self.page.get_by_role("row").filter(
                has=self.page.get_by_role("rowheader", name=code, exact=True)
            ),
            f"「{code}」权限行",
        )

    def permission_status(self, row, code):
        cell = self.one(row.get_by_role("cell").first, f"「{code}」状态")
        status = cell.inner_text().strip()
        if status not in PERMISSION_STATUSES:
            raise GuardError(f"权限「{code}」状态异常，已停止")
        return status

    def read_permission_states(self):
        states = {}
        for code in PERMISSION_CODES:
            row = self.permission_row(code)
            states[code] = self.permission_status(row, code)
        return states

    def _read_version_summary(self, prefix):
        pattern = re.compile("^" + re.escape(prefix) + "：")
        locator = self.page.get_by_role("heading", level=3).filter(has_text=pattern)
        try:
            self.expect(locator).to_have_count(1, timeout=4000)
            text = locator.inner_text().strip()
        except self._expect_errors():
            raise GuardError(f"页面缺少唯一的「{prefix}」，已停止；请改用宿主浏览器动态核对页面") from None
        if "：" not in text:
            raise GuardError(f"「{prefix}」内容无法辨认，已停止")
        value = text.split("：", 1)[1].strip()
        if not value:
            raise GuardError(f"「{prefix}」为空，已停止")
        return None if value == "无" else value

    def read_version_state(self):
        self.stop_if_login()
        self.verify_location()
        hits = []
        try:
            for status in VERSION_STATUSES:
                count = self.page.get_by_role(
                    "heading", level=2, name=f"版本状态：{status}", exact=True
                ).count()
                if count > 1:
                    raise GuardError("版本状态不唯一，已停止")
                if count == 1:
                    hits.append(status)
        except self._expect_errors():
            raise GuardError("无法读取版本状态，已停止") from None
        if len(hits) != 1:
            raise GuardError("无法唯一确认版本状态，已停止")
        state = {
            "状态": hits[0],
            "版本号": self._read_version_summary("当前版本号"),
            "更新说明": self._read_version_summary("当前更新说明"),
        }
        if state["状态"] != "未提交" and (state["版本号"] is None or state["更新说明"] is None):
            raise GuardError("版本状态缺少当前版本号或更新说明，已停止；请宿主浏览器动态核对")
        return state

    def require_ledger_share_panel(self, ledger):
        if not self._visible_exact_text(ledger):
            raise TargetUnverified("无法确认目标账本；请宿主核验精确目标后再继续")
        try:
            button = self.one(self.page.get_by_role("button", name="分享", exact=True), "分享按钮")
        except GuardError:
            raise TargetUnverified("无法确认本账分享面板；请宿主核验精确目标后再继续") from None
        try:
            button.click()
            dialog = self.one(self.page.get_by_role("dialog"), "分享面板")
        except self._expect_errors():
            raise TargetUnverified("无法打开本账分享面板；请宿主核验精确目标后再继续") from None
        if not dialog.get_by_role("heading", level=2, name=f"分享：{ledger}", exact=True).count():
            raise TargetUnverified("分享面板不是确认的这本账；请宿主核验精确目标后再继续")
        return dialog

    def member_row(self, table, partner):
        try:
            count = table.get_by_role("rowheader", name=partner, exact=True).count()
        except self._expect_errors():
            raise GuardError("无法读取协作者列表，已停止") from None
        if count > 1:
            raise GuardError("协作者列表出现重复对象，已停止")
        if count == 0:
            return None
        return self.one(
            table.get_by_role("row").filter(
                has=self.page.get_by_role("rowheader", name=partner, exact=True)
            ),
            "协作者行",
        )

    def member_role(self, row):
        cell = self.one(row.get_by_role("cell").first, "协作者权限")
        return cell.inner_text().strip()


class BrowserSession:
    """隔离浏览器会话；请求拦截入口仅由外部调用注入，不存在于 CLI。"""

    def __init__(self, scope, test_router=None):
        self.scope = scope
        self.test_router = test_router
        self.pw = None
        self.browser = None
        self.context = None
        self.blocked_external = False

    def __enter__(self):
        sync_playwright, self.expect, self.pw_error = _playwright_api()
        self.pw = sync_playwright().start()
        try:
            # 真实后台：有界可见窗口、临时隔离上下文；请求拦截：无头隔离上下文。
            # 浏览器环境仅用于线上模式；请求拦截沿用 Playwright 默认浏览器。
            launch_options = {} if self.test_router is not None else _browser_launch_options()
            self.browser = self.pw.chromium.launch(
                headless=self.test_router is not None, **launch_options
            )
            self.context = self.browser.new_context(
                locale="zh-CN",
                viewport={"width": 1280, "height": 800},
                service_workers="block",
            )
            self.context.route("**/*", self._route)
        except Exception:
            self._close()
            raise GuardError("浏览器启动失败，已停止") from None
        return self

    def _route(self, route, request):
        try:
            if self.test_router is not None:
                result = self.test_router.handle(
                    request.method, request.url, request.resource_type,
                    request.post_data if request.resource_type in ("fetch", "xhr", "document") else None,
                )
                if result is None:
                    self.blocked_external = True
                    route.abort()
                    return
                status, headers, body = result
                route.fulfill(status=status, headers=headers, body=body or "")
                return
            parsed = urlsplit(request.url)
            if parsed.scheme in ("data", "blob"):
                route.continue_()
                return
            if parsed.scheme != "https":
                route.abort()
                return
            is_document = request.resource_type == "document"
            if is_document:
                if parsed.hostname == OFFICIAL_HOST or parsed.hostname in LOGIN_HOSTS:
                    route.continue_()
                else:
                    self.blocked_external = True
                    route.abort()
                return
            if (parsed.hostname == OFFICIAL_HOST
                    or any((parsed.hostname or "").endswith(s) for s in OFFICIAL_SUBRESOURCE_SUFFIXES)):
                route.continue_()
            else:
                route.abort()
        except Exception:
            try:
                route.abort()
            except Exception:
                pass

    def _open(self, url, section):
        if self.blocked_external:
            raise TargetUnverified("检测到非官方域名跳转，已停止；请宿主核验精确目标")
        try:
            page = self.context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=15000)
        except Exception:
            if self.blocked_external:
                raise TargetUnverified("检测到非官方域名跳转，已停止；请宿主核验精确目标") from None
            raise GuardError("页面无法打开，已停止；请改用宿主浏览器核验") from None
        if self.blocked_external:
            raise TargetUnverified("检测到非官方域名跳转，已停止；请宿主核验精确目标")
        return ConsolePage(page, self.expect, self.pw_error, self.scope, section)

    def _wait_for_login(self, page):
        timeout = max(0.1, float(LOGIN_WAIT_SECONDS))
        deadline = time.monotonic() + timeout
        if self.test_router is None:
            sys.stderr.write("等待本人在可见浏览器完成飞书官方登录（不读取、不代填登录态）...\n")
            sys.stderr.flush()
        while time.monotonic() < deadline:
            if self.blocked_external:
                raise TargetUnverified("登录过程跳转到非官方域名，已停止；请改用宿主浏览器核验目标") from None
            try:
                if not page.is_login_page():
                    break
            except GuardError:
                pass
            try:
                page.page.wait_for_timeout(200)
            except Exception:
                raise LoginRequired("登录窗口已关闭或不可用；请改用宿主自带浏览器按 references/飞书后台.md 操作") from None
        else:
            raise LoginRequired("等待本人登录超时或页面仍不确定；未读取登录态，请改用宿主自带浏览器按 references/飞书后台.md 操作") from None
        if self.blocked_external:
            raise TargetUnverified("登录过程跳转到非官方域名，已停止；请改用宿主浏览器核验目标") from None

    def open_console(self, section):
        url = app_url(self.scope["应用编号"], section)
        page = self._open(url, section)
        if page.is_login_page():
            self._wait_for_login(page)
            try:
                page.page.close()
            except Exception:
                pass
            # 登录后重新打开固定官方入口，重新核对域名、企业、应用与页面对象。
            page = self._open(url, section)
        return page

    def open_invite_test(self):
        if self.test_router is None:
            raise HostOnlyError("邀请合伙人只由宿主自带浏览器在本账分享面板执行；脚本不提供线上邀请入口")
        url = self.test_router.entry_url("invite", self.scope)
        return self._open(url, "invite")

    def _close(self):
        for closer in (
            lambda: self.context.close() if self.context is not None else None,
            lambda: self.browser.close() if self.browser is not None else None,
            lambda: self.pw.stop() if self.pw is not None else None,
        ):
            try:
                closer()
            except Exception:
                pass

    def __exit__(self, exc_type, exc, tb):
        self._close()
        return False


def _permission_plan(states):
    plan = {}
    actions = []
    rejected = []
    for code in PERMISSION_CODES:
        status = states[code]
        if status == "已开通":
            plan[code] = "已有，跳过"
        elif status == "待审批":
            plan[code] = "待审批，不重复申请"
        elif status == "已拒绝":
            plan[code] = "已拒绝，停止"
            rejected.append(code)
        else:
            plan[code] = "申请"
            actions.append(code)
    return plan, actions, rejected


def _check_confirm(args):
    if args.确认 is None:
        return
    if not DIGEST_RE.fullmatch(args.确认):
        raise ConfirmError("确认摘要格式不正确，已停止")


def _compare_digest(args, action, scope, payload, observed):
    expected = _digest(action, scope, payload, observed)
    if args.确认 is not None and not hmac.compare_digest(args.确认, expected):
        raise ConfirmError("确认摘要与当前预演不一致，请重新预演后再确认")
    return expected


def run_check(session, scope):
    page = session.open_console("auth")
    page.verify_page("权限管理")
    states = page.read_permission_states()
    page = session.open_console("version")
    page.verify_page("版本管理")
    version_state = page.read_version_state()
    return {
        "动作": "检查",
        "状态": "完成",
        "结果": {
            "企业": _safe_text(scope["企业"]),
            "应用": _safe_text(scope["应用"]),
            "应用编号": "已核对",
            "权限": states,
            "版本状态": version_state["状态"],
        },
        "错误码": None,
    }


def inspect_permission_states(session, scope):
    """只读复核当前权限状态（同一浏览器会话、独立页面）。"""
    page = session.open_console("auth")
    page.verify_page("权限管理")
    return page.read_permission_states()


def inspect_version_state(session, scope):
    """只读复核当前版本状态（同一浏览器会话、独立页面）。"""
    page = session.open_console("version")
    page.verify_page("版本管理")
    return page.read_version_state()


def run_apply_permissions(session, scope, args, *, allow_pending=False):
    page = session.open_console("auth")
    page.verify_page("权限管理")
    states = page.read_permission_states()
    plan, actions, rejected = _permission_plan(states)
    observed = {"权限现状": states}
    payload = {"权限": scope["权限"]}
    if rejected:
        raise GuardError("存在已拒绝权限，需人工核对，已停止", result={"计划": plan})
    if args.确认 is None:
        expected = _digest("申请权限", scope, payload, observed)
        return {
            "动作": "申请权限",
            "状态": "预演",
            "摘要": expected,
            "结果": {"企业": _safe_text(scope["企业"]), "应用": _safe_text(scope["应用"]),
                     "计划": plan, "需申请": actions, "权限现状": states},
            "错误码": None,
        }
    _check_confirm(args)
    _compare_digest(args, "申请权限", scope, payload, observed)
    completed = []
    try:
        if actions:
            branch = page.detect_permission_branch()
            if branch == "official":
                page.apply_permissions_official(scope, actions)
            else:
                for code in actions:
                    row = page.permission_row(code)
                    current = page.permission_status(row, code)
                    if current != "未申请":
                        raise ConfirmError(f"权限「{code}」状态在确认后变化，已停止")
                    checkbox = page.one(row.get_by_role("checkbox"), f"「{code}」勾选框")
                    if checkbox.is_checked():
                        raise GuardError(f"权限「{code}」勾选框状态异常，已停止")
                    checkbox.check()
                    reason_box = page.one(row.get_by_label("申请理由", exact=True),
                                          f"「{code}」申请理由")
                    reason_box.fill(scope["权限"][code])
                    if reason_box.input_value() != scope["权限"][code]:
                        raise GuardError(f"权限「{code}」申请理由填写不一致，已停止")
                    # 每次变更前重新核对同一企业/应用/页面目标与精确权限行。
                    page.verify_page("权限管理")
                    if page.permission_status(row, code) != "未申请":
                        raise ConfirmError(f"权限「{code}」状态在提交前变化，已停止")
                    save = page.one(row.get_by_role("button", name="保存", exact=True),
                                    f"「{code}」保存")
                    try:
                        save.click()
                        page.expect(row.get_by_role("cell").first).not_to_have_text(
                            "未申请", timeout=3000
                        )
                    except (page.pw_error, AssertionError):
                        raise GuardError(f"权限「{code}」保存失败或状态未变化，已停止",
                                         result={"已完成": list(completed)}) from None
                    page.verify_page("权限管理")
                    try:
                        new_status = page.permission_status(row, code)
                    except GuardError:
                        raise GuardError(f"权限「{code}」保存失败或状态异常，已停止",
                                         result={"已完成": list(completed)}) from None
                    if new_status == "未申请":
                        raise GuardError(f"权限「{code}」保存后仍未生效，已停止",
                                         result={"已完成": list(completed)})
                    completed.append(code)
                    if new_status == "已拒绝":
                        raise GuardError(f"权限「{code}」被拒绝，已停止",
                                         result={"已完成": list(completed),
                                                 "权限现状": {code: new_status}})
    except (GuardError, ConfirmError, TargetUnverified) as exc:
        if session.blocked_external and not isinstance(exc, TargetUnverified):
            raise TargetUnverified("检测到非官方域名跳转，已停止；请宿主核验精确目标") from None
        if "已完成" not in exc.result:
            exc.result["已完成"] = list(completed)
        raise
    if actions:
        try:
            page.page.reload(wait_until="domcontentloaded", timeout=10000)
        except Exception:
            raise GuardError("保存后无法重新核对权限状态，已停止",
                             result={"已完成": list(completed)}) from None
        page.stop_if_login()
        page.verify_location()
        page.verify_identity()
        if not (page._visible_exact_text("权限管理")
                or page._visible_exact_text("权限配置")):
            raise TargetUnverified("保存后页面对象不是权限管理，已停止")
        final_states = page.read_permission_states()
        not_changed = [code for code in actions if final_states[code] == "未申请"]
        rejected_now = [code for code in actions if final_states[code] == "已拒绝"]
        completed = [code for code in actions
                     if final_states[code] in ("待审批", "已开通")]
        if not_changed or rejected_now:
            raise GuardError("权限未全部生效，已停止",
                             result={"已完成": completed, "权限": final_states,
                                     "未满足": [code for code in PERMISSION_CODES
                                                if final_states[code] != "已开通"]})
        unexpected = [code for code in PERMISSION_CODES
                      if code not in actions and final_states[code] != states[code]]
        if unexpected:
            raise GuardError("检测到计划外权限状态变化，已停止",
                             result={"已完成": completed, "权限": final_states,
                                     "计划外变化": unexpected})
    else:
        final_states = states
    unmet = [code for code in PERMISSION_CODES if final_states[code] != "已开通"]
    if not unmet:
        return {
            "动作": "申请权限",
            "状态": "完成",
            "结果": {"企业": _safe_text(scope["企业"]), "应用": _safe_text(scope["应用"]),
                     "已完成": completed, "权限": final_states},
            "错误码": None,
        }
    if all(final_states[code] in ("已开通", "待审批") for code in PERMISSION_CODES):
        if allow_pending:
            return {
                "动作": "申请权限",
                "状态": "待审批",
                "结果": {"企业": _safe_text(scope["企业"]), "应用": _safe_text(scope["应用"]),
                         "已完成": completed, "权限": final_states, "未满足": unmet},
                "错误码": None,
            }
        raise PendingError("权限已提交，等待管理员审批；不要代替审批",
                           result={"已完成": completed, "权限": final_states, "未满足": unmet})
    raise GuardError("权限未全部生效，已停止",
                     result={"已完成": completed, "权限": final_states, "未满足": unmet})


def _version_matches(state, version):
    return (state.get("版本号") == version["版本号"]
            and state.get("更新说明") == version["更新说明"])


def _version_summary(state):
    return {
        "版本状态": state["状态"],
        "版本号": _safe_text(state["版本号"]) if state["版本号"] is not None else "无",
        "更新说明": _safe_text(state["更新说明"]) if state["更新说明"] is not None else "无",
    }


def _classify_version_state(state, version):
    status = state["状态"]
    current_version = state["版本号"]
    same_version = current_version == version["版本号"]
    same_note = state["更新说明"] == version["更新说明"]
    if status == "未提交":
        return "create", "创建版本并发布"
    if status == "草稿":
        return "stop_draft", "存在草稿，交宿主核对后续接"
    if status == "待审核":
        if same_version and same_note:
            return "pending_same", "已有相同待审版本，不重复创建"
        return "stop_other", "存在其他待审版本，已停止"
    if status == "已发布":
        if same_version and same_note:
            return "published_same", "已发布目标版本，无需变更"
        if same_version:
            return "stop_note", "同版本号已发布但更新说明不同，已停止"
        return "create", "创建并发布目标新版本"
    if status == "已拒绝":
        return "rejected", "目标状态已拒绝，停止"
    return "unknown", "版本状态异常"


def _raise_version_terminal(kind, state, plan, safe_version=None):
    result = {"版本状态": state["状态"], "当前版本": _version_summary(state), "计划": plan}
    if safe_version is not None:
        result["版本"] = safe_version
    if kind == "pending_same":
        raise PendingError("目标版本待审核；不要代替审批，等待后再运行待审恢复",
                           result=result, display_status="待审核")
    if kind == "rejected":
        raise RejectedError("版本申请已被拒绝，不自动重提", result=result)
    if kind == "stop_draft":
        raise TargetUnverified("存在草稿版本，脚本不自动覆盖；请宿主核对后续接", result=result)
    if kind == "stop_other":
        raise TargetUnverified("存在其他待审版本，不能当作本次目标；请宿主核对", result=result)
    if kind == "stop_note":
        raise TargetUnverified("同版本号已发布但更新说明不同，不覆盖；请宿主核对", result=result)
    raise GuardError("版本目标状态无法确认，已停止；请宿主浏览器动态核对", result=result)


def run_publish_version(session, scope, version, args, *, allow_pending=False):
    page = session.open_console("version")
    page.verify_page("版本管理")
    state = page.read_version_state()
    kind, plan = _classify_version_state(state, version)
    observed = {
        "版本状态": state["状态"],
        "当前版本号": state["版本号"],
        "当前更新说明": state["更新说明"],
    }
    payload = {"版本号": version["版本号"], "更新说明": version["更新说明"]}
    safe_version = {"版本号": _safe_text(version["版本号"]),
                    "更新说明": _safe_text(version["更新说明"])}
    safe_state = _version_summary(state)
    if args.确认 is None:
        if kind in ("stop_draft", "stop_other", "stop_note", "pending_same", "rejected", "unknown"):
            _raise_version_terminal(kind, state, plan, safe_version)
        return {
            "动作": "发布版本",
            "状态": "预演",
            "摘要": _digest("发布版本", scope, payload, observed),
            "结果": {"企业": _safe_text(scope["企业"]), "应用": _safe_text(scope["应用"]),
                     "计划": plan, "版本状态": state["状态"],
                     "当前版本": safe_state, "目标版本": safe_version},
            "错误码": None,
        }
    _check_confirm(args)
    _compare_digest(args, "发布版本", scope, payload, observed)
    if kind in ("stop_draft", "stop_other", "stop_note", "pending_same", "rejected", "unknown"):
        _raise_version_terminal(kind, state, plan, safe_version)
    if kind == "published_same":
        return {"动作": "发布版本", "状态": "完成",
                "结果": {"计划": plan, "版本状态": state["状态"],
                         "版本": safe_version, "当前版本": safe_state},
                "错误码": None}

    page.verify_page("版本管理")
    branch = page.detect_version_branch()
    baseline_scope = None
    if branch == "official":
        try:
            baseline_scope = page.publish_version_official(scope, version)
        except (GuardError, TargetUnverified) as exc:
            if session.blocked_external and not isinstance(exc, TargetUnverified):
                raise TargetUnverified("检测到非官方域名跳转，已停止；请宿主核验精确目标") from None
            raise
        if session.blocked_external:
            raise TargetUnverified("检测到非官方域名跳转，已停止；请宿主核验精确目标")
    else:
        create = page.one(page.page.get_by_role("button", name="创建版本", exact=True), "创建版本")
        try:
            create.click()
        except (page.pw_error, AssertionError):
            raise GuardError("无法打开创建版本表单，已停止") from None
        v_input = page.one(page.page.get_by_label("版本号", exact=True), "版本号")
        n_input = page.one(page.page.get_by_label("更新说明", exact=True), "更新说明")
        v_input.fill(version["版本号"])
        n_input.fill(version["更新说明"])
        if v_input.input_value() != version["版本号"] or n_input.input_value() != version["更新说明"]:
            raise GuardError("版本字段填写不一致，已停止")
        # 发布前再次核对同一企业/应用/版本页面，避免中途换目标。
        page.verify_page("版本管理")
        publish = page.one(page.page.get_by_role("button", name="发布", exact=True), "发布")
        try:
            publish.click()
            page.expect(
                page.page.get_by_role("heading", level=3,
                                      name=f"当前版本号：{version['版本号']}", exact=True)
            ).to_have_count(1, timeout=5000)
        except (page.pw_error, AssertionError):
            if session.blocked_external:
                raise TargetUnverified("检测到非官方域名跳转，已停止；请宿主核验精确目标") from None
            raise GuardError("发布操作未得到确定性的目标版本结果，已停止") from None
        if session.blocked_external:
            raise TargetUnverified("检测到非官方域名跳转，已停止；请宿主核验精确目标")
    page.verify_page("版本管理")
    new_state = page.read_version_state()
    if not _version_matches(new_state, version):
        raise TargetUnverified("发布后版本号或更新说明与确认不一致，已停止；请宿主核验",
                               result={"当前版本": _version_summary(new_state)})
    if branch == "official":
        reason = page.read_current_application_reason()
        if reason != version["更新说明"]:
            raise TargetUnverified("发布后申请理由与确认更新说明不一致，已停止",
                                   result={"当前版本": _version_summary(new_state)})
        if page.read_availability_scope() != baseline_scope:
            raise TargetUnverified("发布后可用范围发生变化，已停止",
                                   result={"当前版本": _version_summary(new_state)})
    result = {"计划": plan, "版本状态": new_state["状态"],
              "版本": safe_version, "当前版本": _version_summary(new_state)}
    if new_state["状态"] == "已发布":
        return {"动作": "发布版本", "状态": "完成", "结果": result, "错误码": None}
    if new_state["状态"] == "待审核":
        if allow_pending:
            return {"动作": "发布版本", "状态": "待审核", "结果": result, "错误码": None}
        raise PendingError("目标版本已提交，等待审核；不要代替审批，等待后再运行待审恢复",
                           result=result, display_status="待审核")
    if new_state["状态"] == "已拒绝":
        raise RejectedError("目标版本已被拒绝，不自动重提", result=result)
    raise GuardError("发布后版本状态异常，已停止", result=result)


def run_pending_recovery(session, scope, version):
    page = session.open_console("version")
    page.verify_page("版本管理")
    state = page.read_version_state()
    safe_version = {"版本号": _safe_text(version["版本号"]),
                    "更新说明": _safe_text(version["更新说明"])}
    result = {"版本状态": state["状态"], "当前版本": _version_summary(state),
              "目标版本": safe_version}
    matches = _version_matches(state, version)
    status = state["状态"]
    if status == "已发布":
        if not matches:
            raise TargetUnverified("当前已发布的是其他版本或不同说明，不能视为本次完成",
                                   result=result)
        return {"动作": "待审恢复", "状态": "完成", "结果": result, "错误码": None}
    if status == "待审核":
        if not matches:
            raise TargetUnverified("待审核的是其他版本或不同说明，不当作本次提交", result=result)
        raise PendingError("目标版本待审核；不要代替审批，等待后再运行待审恢复",
                           result=result, display_status="待审核")
    if status == "已拒绝":
        if matches:
            raise RejectedError("目标版本申请已被拒绝，不自动重提", result=result)
        raise TargetUnverified("已拒绝的是其他版本或不同说明，请宿主核对", result=result)
    if status == "草稿":
        raise TargetUnverified("存在草稿版本，脚本不自动覆盖；请宿主核对后续接", result=result)
    if status == "未提交":
        raise NotSubmitted("尚未提交目标版本", result=result)
    raise GuardError("版本状态异常，已停止", result=result)


def run_recheck_permissions(session, scope):
    page = session.open_console("auth")
    page.verify_page("权限管理")
    states = page.read_permission_states()
    unmet = [code for code in PERMISSION_CODES if states[code] != "已开通"]
    if not unmet:
        return {"动作": "复查授权", "状态": "完成", "结果": {"权限": states}, "错误码": None}
    result = {"权限": states, "未满足": unmet}
    if any(states[code] == "待审批" for code in unmet):
        raise PendingError("仍有权限待审批；不要代替审批", result=result)
    raise MissingError("仍有权限未开通，请回到权限管理逐项处理", result=result)


def run_invite_partner(session, scope, invite, args):
    if session.test_router is None:
        raise HostOnlyError("邀请合伙人只由宿主自带浏览器在本账分享面板执行；脚本不提供线上邀请入口")
    page = session.open_invite_test()
    page.stop_if_login()
    dialog = page.require_ledger_share_panel(scope["账本"])
    table = page.one(dialog.get_by_role("table", name="协作者", exact=True), "协作者列表")
    existing_row = page.member_row(table, invite["合伙人"])
    existing = page.member_role(existing_row) if existing_row is not None else None
    safe_result = {"账本": _safe_text(scope["账本"]),
                   "合伙人": _mask_partner(invite["合伙人"]), "权限": invite["权限"]}
    if existing is not None and existing != invite["权限"]:
        raise TargetUnverified("该合伙人已存在不同权限，脚本不自动修改；请宿主核对处理",
                               result={**safe_result, "现有权限": existing})
    no_change = existing == invite["权限"]
    plan = "无需变更（已有相同权限）" if no_change else "在本账分享面板添加协作者"
    observed = {"账本": scope["账本"], "合伙人权限": existing if existing is not None else "未添加"}
    payload = {"账本": invite["账本"], "合伙人": invite["合伙人"], "权限": invite["权限"]}
    if args.确认 is None:
        return {"动作": "邀请合伙人", "状态": "预演",
                "摘要": _digest("邀请合伙人", scope, payload, observed),
                "结果": {**safe_result, "计划": plan,
                         "现有权限": existing if existing is not None else "未添加"},
                "错误码": None}
    _check_confirm(args)
    _compare_digest(args, "邀请合伙人", scope, payload, observed)
    if no_change:
        return {"动作": "邀请合伙人", "状态": "完成", "结果": {**safe_result, "计划": plan},
                "错误码": None}
    partner_input = page.one(dialog.get_by_label("添加协作者", exact=True), "添加协作者")
    partner_input.fill(invite["合伙人"])
    if partner_input.input_value() != invite["合伙人"]:
        raise GuardError("协作者账号填写不一致，已停止")
    role_select = page.one(dialog.get_by_label("权限", exact=True), "权限选择")
    try:
        selected = role_select.select_option(label=invite["权限"])
    except (page.pw_error, AssertionError):
        raise GuardError("无法选择确认的权限等级，已停止") from None
    if not selected or selected[0] != invite["权限"]:
        raise GuardError("权限等级选择与确认不一致，已停止")
    add = page.one(dialog.get_by_role("button", name="添加", exact=True), "添加协作者按钮")
    try:
        add.click()
        page.expect(table.get_by_role("rowheader", name=invite["合伙人"], exact=True)).to_have_count(
            1, timeout=3000
        )
    except (page.pw_error, AssertionError):
        raise GuardError("添加后未看到目标协作者，已停止") from None
    row = page.member_row(table, invite["合伙人"])
    if row is None or page.member_role(row) != invite["权限"]:
        raise GuardError("协作者权限读回不一致，已停止")
    return {"动作": "邀请合伙人", "状态": "完成", "结果": {**safe_result, "计划": plan},
            "错误码": None}


def _print_json(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="飞书后台.py",
        description="飞书后台浏览器入口（线上需 --真实后台；邀请合伙人不提供线上脚本入口）",
        allow_abbrev=False,
    )
    parser.add_argument(
        "动作",
        choices=("权限清单", "检查", "申请权限", "发布版本", "待审恢复", "复查授权", "邀请合伙人"),
    )
    parser.add_argument("--真实后台", dest="真实后台", action="store_true",
                        help="显式使用固定官方后台入口（仅官方域名与已验证应用编号）")
    parser.add_argument("--范围", dest="范围", default=None, help="确认范围 JSON 文件")
    parser.add_argument("--版本", dest="版本", default=None, help="确认版本 JSON 文件（发布版本用）")
    parser.add_argument("--邀请", dest="邀请", default=None, help="邀请对象 JSON 文件，或 - 从标准输入读取")
    parser.add_argument("--确认", dest="确认", default=None, help="按预演摘要确认执行；省略时只预演")
    return parser


def _validate_cli_args(args, allow_test_invite=False):
    action = args.动作
    if action == "权限清单":
        if any(v is not None and v is not False for v in (
                args.真实后台, args.范围, args.版本, args.邀请, args.确认)):
            raise ScopeError("权限清单不接受其他参数")
        return None
    if action == "邀请合伙人":
        if not allow_test_invite:
            raise HostOnlyError("邀请合伙人只由宿主自带浏览器在本账分享面板执行；脚本不提供线上邀请入口")
        if not args.真实后台:
            raise ScopeError("需要显式 --真实后台")
        if not args.范围:
            raise ScopeError("缺少 --范围")
        if not args.邀请:
            raise ScopeError("邀请合伙人需要 --邀请")
        if args.版本 is not None:
            raise ScopeError("只有发布版本/待审恢复接受 --版本")
        return load_scope(args.范围)
    if not args.真实后台:
        raise ScopeError("线上入口需显式 --真实后台")
    if not args.范围:
        raise ScopeError("缺少 --范围")
    if action in ("发布版本", "待审恢复") and not args.版本:
        raise ScopeError(f"{action}需要 --版本（用于核对本次目标版本号与说明）")
    if action not in ("发布版本", "待审恢复") and args.版本 is not None:
        raise ScopeError("只有发布版本/待审恢复接受 --版本")
    if args.邀请 is not None:
        raise ScopeError("只有邀请合伙人接受 --邀请")
    if action in ("检查", "待审恢复", "复查授权") and args.确认 is not None:
        raise ScopeError("只读动作不接受 --确认")
    scope = load_scope(args.范围)
    return scope


def main(argv=None, test_router=None):
    """CLI 入口。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    action = args.动作
    try:
        scope = _validate_cli_args(args, allow_test_invite=test_router is not None)
        if action == "权限清单":
            _print_json({
                "动作": "权限清单",
                "状态": "完成",
                "权限": [dict(item) for item in PERMISSIONS],
            })
            return 0
        if action == "邀请合伙人":
            invite = load_invite(args.邀请, scope)
            _check_confirm(args)
            with BrowserSession(scope, test_router=test_router) as session:
                result = run_invite_partner(session, scope, invite, args)
            _print_json(result)
            return 0
        version = load_version(args.版本) if action in ("发布版本", "待审恢复") else None
        _check_confirm(args)
        with BrowserSession(scope, test_router=test_router) as session:
            if action == "检查":
                result = run_check(session, scope)
            elif action == "申请权限":
                result = run_apply_permissions(session, scope, args)
            elif action == "发布版本":
                result = run_publish_version(session, scope, version, args)
            elif action == "待审恢复":
                result = run_pending_recovery(session, scope, version)
            elif action == "复查授权":
                result = run_recheck_permissions(session, scope)
            else:
                raise ScopeError("未知动作")
        _print_json(result)
        return 0
    except StopError as exc:
        _print_json({
            "动作": action,
            "状态": getattr(exc, "display_status", "已停止"),
            "错误码": exc.code,
            "说明": _safe_text(str(exc)),
            "结果": exc.result,
        })
        return exc.exit_code
    except Exception as exc:
        _print_json({
            "动作": action,
            "状态": "已停止",
            "错误码": "E_INTERNAL",
            "说明": "运行异常，已停止",
            "结果": {"异常类型": type(exc).__name__},
        })
        return 3


if __name__ == "__main__":
    sys.exit(main())
