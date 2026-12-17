#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动接入编排（单一浏览器会话）。

只接收企业名称与应用名称：默认只读预演并输出摘要，不取秘密、不写入；
追加确认摘要后在同一浏览器会话内完成：接入已有应用（仅在确认后）、
按现状申请权限、按现有版本生成下一版本与发布说明并发布、待审与复查。
本机私有进度标记只保存范围哈希、原版摘要、拟发版本号、发布说明与权限代号，
不含应用编号、密钥或令牌；仅在确认后、权限提交前原子写入，读回匹配后清理。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import 飞书后台  # noqa: E402
import 账本绑定 as bindmod  # noqa: E402

ACCOUNT = "经营账"
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_NAME_MAX = 100
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_BROWSER_ENV_FLAG = "DIANSHANG_BROWSER_ENV_READY"
MARKER_KEYS = frozenset({
    "版本", "范围哈希", "原版摘要", "拟发版本号", "发布说明", "权限代号",
})

_ATTACH_ERRORS = {
    "E_INPUT": ("企业或应用名称格式不正确，已停止；请填写非空中文名称后重跑。", 2),
    "E_CLI": ("官方飞书命令行工具不可用，已停止；请助手先运行 --确认安装CLI。", 3),
    "E_LOCKED": ("已有另一个应用接入流程正在进行，已停止；请等待其结束后重跑。", 3),
    "E_CONFIG_STATE": ("无法确认本机应用配置状态，已停止；不会覆盖；请检查官方 CLI 后重跑。", 3),
    "E_CONFIG_AMBIGUOUS": ("本机存在多个配置，无法唯一确认，已停止；请由助手核对官方 CLI 配置后重跑。", 3),
    "E_CONFIG_OTHER": ("本机已有其他应用配置，禁止覆盖，已停止；如需切换请先由助手核对官方 CLI 配置。", 3),
    "E_APP_NOT_FOUND": ("未找到与企业、应用名称一致的应用，已停止；请核对名称后重跑。", 3),
    "E_APP_AMBIGUOUS": ("找到多个同名应用，无法唯一确认，已停止；请由管理员消除同名后重跑。", 3),
    "E_FORBIDDEN": ("当前账号无权访问目标企业或应用，已停止；请由有权限的本人账号在本机重跑。", 8),
    "E_LOGIN_TIMEOUT": ("等待本人完成官方登录超时或页面仍不确定，已停止；请在可见浏览器由本人完成登录后重跑（不读取登录态）。", 4),
    "E_VERIFY_TIMEOUT": ("等待本人完成安全验证超时，已停止；请由本人完成验证后重跑。", 4),
    "E_BROWSER": ("浏览器无法启动或页面无法确认，已停止；请助手先运行 --确认安装浏览器 后重跑。", 3),
    "E_UI_TARGET": ("后台页面目标或控件无法唯一确认，已停止；请在官方后台核对后重跑。", 3),
    "E_TARGET_UNVERIFIED": ("页面目标、企业、应用或跳转域名与本次确认不一致，已停止；请核对后重跑。", 8),
    "E_READBACK_MISMATCH": ("应用配置回读失败或与本机目标不一致，已停止；未继续覆盖，请检查官方 CLI 后重跑。", 3),
    "E_CLI_FAILED": ("官方 CLI 接入未完成，未确认写入应用配置；失败输出不回显，重跑本命令可续接。", 1),
    "E_SCOPE": ("接入范围或权限清单不符合要求，已停止；未继续写入。", 2),
}


class _Stop(Exception):
    def __init__(self, message, code=3):
        super().__init__(message)
        self.message = message
        self.code = code


def _emit(输出, text):
    if 输出 is not None:
        输出(text)
    else:
        print(text)


def _safe_text(text):
    try:
        return 飞书后台._safe_text(text)
    except Exception:
        return str(text)


def _permission_reasons():
    return {item["代码"]: item["理由"] for item in 飞书后台.PERMISSIONS}


def _validate_name(value, label):
    if not isinstance(value, str):
        return f"{label}必须是非空中文名称。"
    text = value.strip()
    if not text or len(text) > _NAME_MAX:
        return f"{label}必须是非空中文名称（不超过 {_NAME_MAX} 字）。"
    if any(ch in "\r\n\t" for ch in text):
        return f"{label}含有不允许的控制字符，已停止。"
    if not _CJK_RE.search(text):
        return f"{label}必须填写中文名称，不能只填编号或英文标识。"
    return None


def _validate_inputs(企业, 应用, cli, 确认):
    for value, label in ((企业, "企业"), (应用, "应用")):
        err = _validate_name(value, label)
        if err:
            return err
    if not (isinstance(cli, str) and os.path.isabs(cli) and os.path.isfile(cli)
            and os.access(cli, os.X_OK)):
        return "官方飞书命令行工具不可用，已停止；请先运行 --确认安装CLI。"
    if 确认 is not None and not (isinstance(确认, str) and DIGEST_RE.fullmatch(确认)):
        return "确认摘要格式不正确，已停止；请重新预演后再确认。"
    return None


def _trusted_cli_error(cli):
    """真实入口只接受安装环境核验过的私有 CLI。"""
    try:
        import 安装环境
        verifier = getattr(安装环境, "verified_cli", None)
        if not callable(verifier):
            raise RuntimeError("no verifier")
        trusted = verifier(install=False)
    except Exception:
        return "尚未找到校验过的官方命令行工具，已停止；下一步：请助手运行 python3 -IB scripts/安装.py --确认安装CLI。"
    if not (isinstance(trusted, str) and trusted
            and os.path.realpath(trusted) == os.path.realpath(cli)):
        return "官方命令行工具不是已校验的私有版本，已停止；请助手运行 python3 -IB scripts/安装.py --确认安装CLI。"
    return None


def _has_playwright():
    try:
        import playwright.sync_api  # noqa: F401
    except Exception:
        return False
    return True


def _browser_env_python():
    try:
        import 浏览器环境
    except Exception:
        return None
    getter = getattr(浏览器环境, "ensure_browser", None)
    if not callable(getter):
        return None
    try:
        path = getter(install=False)
    except Exception:
        return None
    if not (isinstance(path, str) and os.path.isabs(path) and os.path.isfile(path)):
        return None
    return path


def _reexec_in_browser_env(企业, 应用, 确认, emit):
    """当前解释器缺 Playwright 时，用浏览器环境解释器 -IB 重跑同一确认入口。"""
    if os.environ.get(_BROWSER_ENV_FLAG) == "1":
        emit("浏览器运行环境不可用（Playwright 导入失败），已停止；请先运行 --确认安装浏览器。")
        return 3
    env_python = _browser_env_python()
    if env_python is None:
        emit("浏览器运行环境未就绪，已停止；下一步：python3 -IB scripts/安装.py --确认安装浏览器")
        return 3
    installer = _HERE / "安装.py"
    if not installer.is_file():
        emit("缺少 scripts/安装.py，无法在浏览器环境中继续，已停止。")
        return 3
    argv = [
        env_python, "-IB", str(installer),
        "--确认接入应用", "--企业", 企业, "--应用", 应用,
    ]
    if 确认 is not None:
        argv += ["--确认", 确认]
    env = dict(os.environ)
    env[_BROWSER_ENV_FLAG] = "1"
    try:
        proc = subprocess.run(argv, env=env)
    except OSError:
        emit("浏览器运行环境无法启动，已停止；请先运行 --确认安装浏览器。")
        return 3
    return proc.returncode


def _load_attach():
    try:
        import 应用接入
    except Exception:
        return None
    fn = getattr(应用接入, "接入已有应用", None)
    return fn if callable(fn) else None


def _attach_error_preset(exc, *, attaching=False):
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code in _ATTACH_ERRORS:
        return _ATTACH_ERRORS[code]
    if attaching:
        return "接入已有应用未完成，未确认写入应用配置；失败输出不回显，重跑本命令可续接。", 1
    return "无法核对目标应用或本机配置状态，已停止；不会覆盖；请检查后重跑。", 3


def _stop_preset(exc):
    """把后台守卫异常映射为固定提示，不输出原始异常文本。"""
    name = type(exc).__name__
    code = getattr(exc, "exit_code", 3)
    if name == "LoginRequired":
        return "可见浏览器停在登录页；不代填、不读取登录态，已停止。请本人完成登录后重跑。", 4
    if name == "TargetUnverified":
        return "页面目标或企业/应用与确认不一致，已停止；未继续写入。请核对后重跑。", 8
    if name == "ConfirmError":
        return "状态已变化或确认摘要不一致，请重新预演后再确认；未继续写入。", 5
    if name == "PendingError":
        return "仍有权限或版本待管理员审批；不代替审批，已停止等待。", 6
    if name == "RejectedError":
        return "权限或版本申请已被拒绝，不自动重提；请人工核对。", 7
    if name == "MissingError":
        return "仍有权限未开通，请回到权限管理逐项处理；未视为完成。", 9
    if name == "HostOnlyError":
        return "当前动作只允许宿主浏览器执行，已停止。", 11
    if name == "NotSubmitted":
        return "目标版本尚未提交，未视为完成。", 10
    if name == "ScopeError":
        return "范围或输入不符合要求，已停止；未继续写入。", 2
    if isinstance(code, int) and code > 0:
        return "后台页面状态与预期不一致或操作未得到确定结果，已停止；未视为完成。", code
    return "后台页面状态与预期不一致或操作未得到确定结果，已停止；未视为完成。", 3


def _next_version_number(current):
    if current in (None, "", "无"):
        return "1.0.0"
    if not isinstance(current, str):
        raise ValueError("bad version")
    match = re.fullmatch(r"(v?)(\d+(?:\.\d+)*)", current.strip())
    if not match:
        raise ValueError("unsupported version")
    parts = match.group(2).split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    result = match.group(1) + ".".join(parts)
    if len(result) > 40:
        raise ValueError("version too long")
    return result


def _target_note(actions):
    if actions:
        return "同步经营账所需权限：" + "、".join(actions)
    return "同步应用配置与经营账所需权限"


def _scope_hash(scope):
    body = {key: scope[key] for key in ("企业", "应用", "应用编号", "账本", "权限")}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _marker_path():
    return bindmod.attach_progress_path()


def _read_marker(scope):
    path = _marker_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        raise _Stop("本机自动接入进度标记无法读取，已停止；请重新预演后再确认。", 3) from None
    try:
        data = json.loads(text)
    except ValueError:
        raise _Stop("本机自动接入进度标记异常，已停止；请重新预演后再确认。", 3) from None
    if (not isinstance(data, dict) or set(data) != MARKER_KEYS
            or data.get("版本") != 1
            or not isinstance(data.get("范围哈希"), str)
            or not DIGEST_RE.fullmatch(data["范围哈希"])
            or not isinstance(data.get("原版摘要"), str)
            or not DIGEST_RE.fullmatch(data["原版摘要"])
            or not isinstance(data.get("拟发版本号"), str)
            or not data["拟发版本号"].strip() or len(data["拟发版本号"]) > 40
            or not isinstance(data.get("发布说明"), str)
            or not data["发布说明"].strip() or len(data["发布说明"]) > 500
            or not isinstance(data.get("权限代号"), list)
            or any(not isinstance(item, str) or item not in 飞书后台.PERMISSION_CODES
                   for item in data["权限代号"])):
        raise _Stop("本机自动接入进度标记异常，已停止；请重新预演后再确认。", 3)
    if not hmac.compare_digest(data["范围哈希"], _scope_hash(scope)):
        return None
    return data


def _write_marker(scope, digest, target, actions):
    data = {
        "版本": 1,
        "范围哈希": _scope_hash(scope),
        "原版摘要": digest,
        "拟发版本号": target["版本号"],
        "发布说明": target["更新说明"],
        "权限代号": [code for code in 飞书后台.PERMISSION_CODES if code in set(actions)],
    }
    path = _marker_path()
    tmp_path = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".auto-progress-", dir=str(path.parent))
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    except Exception:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise _Stop("无法保存自动接入进度标记，已停止；未继续提交权限或发布。", 3) from None
    return data


def _clear_marker():
    try:
        os.unlink(_marker_path())
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _marker_target(marker):
    return {"版本号": marker["拟发版本号"], "更新说明": marker["发布说明"]}


def _version_matches_state(state, target):
    return (isinstance(target, dict)
            and state.get("版本号") == target.get("版本号")
            and state.get("更新说明") == target.get("更新说明"))


def _plan_version(version_state, *, actions, marker):
    status = version_state["状态"]
    if status == "已拒绝":
        raise _Stop("版本申请已被拒绝，不自动重提；请人工核对。", 7)
    if status == "草稿":
        raise _Stop("存在草稿版本，脚本不自动覆盖；请先在后台核对处理后重跑。", 3)
    if status not in ("未提交", "已发布", "待审核"):
        raise _Stop("版本状态无法确认，已停止；请先在后台核对。", 3)
    note = _target_note(actions)
    marker_target = _marker_target(marker) if marker is not None else None
    if status == "待审核":
        if marker_target is None or not _version_matches_state(version_state, marker_target):
            raise _Stop("存在其他或未知的待审核版本，无法确认是本次目标，已停止；不视为本次完成。", 3)
        if actions:
            raise _Stop("存在本次待审核版本且仍有未申请权限，不额外提交；请等待审核完成后重试。", 6)
        return {"目标版本": None, "说明": marker_target["更新说明"],
                "计划": "本次待审核版本，不重复提交", "清标记": False}
    if status == "未提交":
        if marker_target is not None:
            if _base_version_of(marker_target["版本号"]) is not None:
                raise _Stop("后台版本与本机进度不一致，不覆盖；请重新预演核对。", 3)
            return {"目标版本": marker_target, "说明": marker_target["更新说明"],
                    "计划": "继续发布本次已确认版本", "清标记": False}
        return {"目标版本": {"版本号": _next_version_number(None), "更新说明": note},
                "说明": note, "计划": "创建并发布版本", "清标记": False}
    # 已发布
    if marker_target is not None:
        if _version_matches_state(version_state, marker_target):
            if actions:
                return {"目标版本": _next_version(version_state, note), "说明": note,
                        "计划": "创建并发布版本", "清标记": True}
            return {"目标版本": None, "说明": marker_target["更新说明"],
                    "计划": "本次已发布完成，无需变更", "清标记": False}
        base = _base_version_of(marker_target["版本号"])
        if base is None or version_state.get("版本号") != base:
            raise _Stop("后台已发布版本已变化，与本机进度不一致，不覆盖；请重新预演核对。", 3)
        return {"目标版本": marker_target, "说明": marker_target["更新说明"],
                "计划": "继续发布本次已确认版本", "清标记": False}
    if actions:
        return {"目标版本": _next_version(version_state, note), "说明": note,
                "计划": "创建并发布版本", "清标记": False}
    return {"目标版本": None, "说明": note, "计划": "已发布，无需变更", "清标记": False}


def _next_version(version_state, note):
    try:
        next_no = _next_version_number(version_state.get("版本号"))
    except ValueError:
        raise _Stop("无法从现有版本号生成下一版本号，已停止；请先在后台核对版本号。", 3) from None
    return {"版本号": next_no, "更新说明": note}


def _base_version_of(target_version):
    """由拟定下一版本号反推原已发布版本号；初始版本（末位为 0/无法反推）返回 None。"""
    if not isinstance(target_version, str):
        return None
    match = re.fullmatch(r"(v?)(\d+(?:\.\d+)*)", target_version.strip())
    if not match:
        return None
    parts = match.group(2).split(".")
    last = int(parts[-1])
    if last <= 0:
        return None
    parts[-1] = str(last - 1)
    return match.group(1) + ".".join(parts)


def _compute_digest(scope, configured, perm_states, version_state, actions, target):
    payload = {
        "接入配置": "沿用同一应用配置" if configured else "接入已有应用",
        "权限申请": list(actions),
        "权限现状": perm_states,
        "目标版本": target,
        "版本现状": version_state,
    }
    observed = {"配置已存在": bool(configured)}
    return 飞书后台._digest("自动接入与发布", scope, payload, observed)


def _format_preview(企业, 应用, scope, configured, perm_states, actions, version_plan,
                    digest):
    lines = [
        "电商财务 · 自动接入预演（只读：未取秘密、未写入、未申请、未发布）",
        f"企业：{_safe_text(scope['企业'])}",
        f"应用：{_safe_text(scope['应用'])}",
        "可见界面核对：确认当前页面企业、应用与应用编号与本次一致（不显示应用编号）",
    ]
    if configured:
        lines.append("应用配置：本机已配置同一应用；确认后沿用，不重复显示凭证、不写入")
    else:
        lines.append("应用配置：本机未配置该应用；确认后由本人在官方后台一次接入，凭证仅本地直传官方 CLI")
    statuses = "、".join(f"{code}={perm_states[code]}" for code in 飞书后台.PERMISSION_CODES)
    lines.append(f"权限现状：{statuses}")
    lines.append("需申请权限：" + ("、".join(actions) if actions else "无"))
    pending_codes = [c for c in 飞书后台.PERMISSION_CODES if perm_states[c] == "待审批"]
    lines.append("待审批权限：" + ("、".join(pending_codes) if pending_codes else "无"))
    lines.append(f"版本现状：{version_plan['状态']}")
    if version_plan["目标版本"] is not None:
        tv = version_plan["目标版本"]
        lines.append(f"目标版本：{tv['版本号']}")
        lines.append(f"发布说明：{tv['更新说明']}")
    lines.append(f"应用发布：{version_plan['计划']}")
    lines.append(f"确认摘要：{digest}")
    lines.append("确认命令：python3 -IB scripts/安装.py --确认接入应用 "
                 "--企业 企业名 --应用 应用名 --确认 <摘要>")
    lines.append("说明：摘要绑定本次应用、权限差异与目标版本；状态变化后旧摘要失效，须重新预演。")
    return lines


def _format_result(企业, 应用, scope, configured_before, attached_now,
                   perm_states, version_state):
    lines = [
        "电商财务 · 自动接入结果",
        f"企业：{_safe_text(scope['企业'])}",
        f"应用：{_safe_text(scope['应用'])}",
    ]
    if attached_now:
        lines.append("应用配置：本次已接入同一应用（凭证仅本地直传官方 CLI）")
    elif configured_before:
        lines.append("应用配置：沿用本机同一应用配置，未重复显示凭证、未写入")
    else:
        lines.append("应用配置：未接入")
    version_status = version_state["状态"]
    if version_status == "已发布":
        lines.append("应用发布：已发布")
    elif version_status == "待审核":
        lines.append("应用发布：待审核（等待管理员审核，不代替审批）")
    elif version_status == "已拒绝":
        lines.append("应用发布：已拒绝（不自动重提）")
    elif version_status == "草稿":
        lines.append("应用发布：草稿（不自动覆盖）")
    else:
        lines.append(f"应用发布：{version_status}")
    if version_state.get("版本号") is not None:
        lines.append(f"当前版本：{_safe_text(version_state['版本号'])}")
    statuses = "、".join(f"{code}={perm_states[code]}" for code in 飞书后台.PERMISSION_CODES)
    lines.append(f"权限明细：{statuses}")
    if all(perm_states[c] == "已开通" for c in 飞书后台.PERMISSION_CODES):
        lines.append("权限授权：已开通")
    elif any(perm_states[c] == "已拒绝" for c in 飞书后台.PERMISSION_CODES):
        lines.append("权限授权：已拒绝（不自动重提）")
    elif any(perm_states[c] == "待审批" for c in 飞书后台.PERMISSION_CODES):
        lines.append("权限授权：待审批（等待管理员审批，不代替审批）")
    else:
        lines.append("权限授权：未满足")
    return lines


def _classify_final(perm_states, version_state, marker):
    perm_statuses = set(perm_states.values())
    version_status = version_state["状态"]
    if "已拒绝" in perm_statuses or version_status == "已拒绝":
        return 7, "未完成：存在已拒绝项，不自动重提，请人工核对。"
    if version_status == "草稿":
        return 3, "未完成：存在草稿版本，脚本不自动覆盖。"
    if version_status == "待审核":
        if marker is None or not _version_matches_state(version_state, _marker_target(marker)):
            return 3, "未完成：存在其他或未知的待审核版本，不视为本次完成。"
    if version_status == "已发布" and marker is not None:
        if not _version_matches_state(version_state, _marker_target(marker)):
            return 3, "未完成：已发布版本与本次确认目标不一致，不视为完成。"
    if all(s == "已开通" for s in perm_states.values()) and version_status == "已发布":
        return 0, "已完成：应用已发布，所需权限已全部开通。"
    if perm_statuses <= {"已开通", "待审批"} and version_status in ("已发布", "待审核"):
        if perm_statuses & {"待审批"} or version_status == "待审核":
            pending = []
            if version_status == "待审核":
                pending.append("应用版本待审核")
            if perm_statuses & {"待审批"}:
                pending.append("权限待审批")
            return 6, "等待管理员处理（" + "、".join(pending) + "）；未代替审批，未视为完成。"
    return 3, "未全部完成：应用发布或权限授权仍有未满足项，未视为成功。"


def _inside(conn, 企业, 应用, 确认, emit):
    scope = conn.scope(ACCOUNT, _permission_reasons())
    if not isinstance(scope, dict) or set(scope) != 飞书后台.SCOPE_KEYS:
        raise _Stop("接入范围格式异常，已停止；未继续写入。", 2)
    browser = conn.browser
    configured = bool(conn.configured)
    marker = _read_marker(scope)

    try:
        perm_initial = 飞书后台.inspect_permission_states(browser, scope)
        version_initial = 飞书后台.inspect_version_state(browser, scope)
    except Exception as exc:
        msg, code = _stop_preset(exc)
        raise _Stop(msg, code) from None

    plan_map, actions, rejected = 飞书后台._permission_plan(perm_initial)
    if rejected:
        raise _Stop("存在已拒绝权限，需人工核对，已停止；不会自动重提。", 7)
    version_plan = _plan_version(version_initial, actions=actions, marker=marker)
    version_plan["状态"] = version_initial["状态"]
    target = version_plan["目标版本"]

    # 预演与过期摘要只读：不在这些路径清理进度标记；仅在确认摘要有效并读回匹配后清理。
    write_needed = (not configured) or bool(actions) or target is not None
    digest = _compute_digest(scope, configured, perm_initial, version_initial, actions, target)

    if 确认 is None:
        if write_needed:
            for line in _format_preview(企业, 应用, scope, configured, perm_initial,
                                        actions, version_plan, digest):
                emit(line)
            return 0
        code, summary = _classify_final(perm_initial, version_initial, marker)
        for line in _format_result(企业, 应用, scope, configured, False,
                                   perm_initial, version_initial):
            emit(line)
        emit(summary)
        return code

    if not hmac.compare_digest(确认, digest):
        emit("确认摘要与当前预演不一致或状态已变化，请重新预演后再确认；未做任何修改。")
        return 5

    attached_now = False
    if not configured:
        try:
            ok = conn.attach()
        except Exception as exc:
            msg, code = _attach_error_preset(exc, attaching=True)
            emit(msg)
            return code
        if ok is not True:
            emit("接入已有应用未得到确定的成功结果，未确认写入应用配置；重跑本命令可续接。")
            return 1
        attached_now = True

    if actions or target is not None:
        # 确认后、权限提交前原子写入本次进度标记；不含明文标识、密钥或令牌。
        if target is None:
            raise _Stop("自动接入进度标记缺少目标版本，已停止；未继续提交权限或发布。", 3)
        marker = _write_marker(scope, 确认, target, actions)

    if actions:
        inner_confirm = 飞书后台._digest(
            "申请权限", scope, {"权限": scope["权限"]},
            {"权限现状": perm_initial},
        )
        try:
            飞书后台.run_apply_permissions(
                browser, scope, SimpleNamespace(确认=inner_confirm), allow_pending=True
            )
        except Exception as exc:
            msg, code = _stop_preset(exc)
            raise _Stop(msg, code) from None

    if target is not None:
        version_args_confirm = 飞书后台._digest(
            "发布版本", scope,
            {"版本号": target["版本号"], "更新说明": target["更新说明"]},
            {"版本状态": version_initial["状态"],
             "当前版本号": version_initial["版本号"],
             "当前更新说明": version_initial["更新说明"]},
        )
        try:
            飞书后台.run_publish_version(
                browser, scope, target,
                SimpleNamespace(确认=version_args_confirm), allow_pending=True,
            )
        except Exception as exc:
            msg, code = _stop_preset(exc)
            raise _Stop(msg, code) from None

    # 同会话复查：发布状态与授权结果分别读回，不混为一个成功标志。
    try:
        perm_final = 飞书后台.inspect_permission_states(browser, scope)
        version_final = 飞书后台.inspect_version_state(browser, scope)
    except Exception as exc:
        msg, code = _stop_preset(exc)
        raise _Stop(msg, code) from None

    if (marker is not None and version_final["状态"] == "已发布"
            and _version_matches_state(version_final, _marker_target(marker))):
        _clear_marker()
        marker = None

    for line in _format_result(企业, 应用, scope, configured, attached_now,
                               perm_final, version_final):
        emit(line)
    code, summary = _classify_final(perm_final, version_final, marker)
    emit(summary)
    return code


def 运行(企业, 应用, *, cli, 确认=None, test_router=None, 输出=None):
    """执行自动接入编排；返回进程退出码。输出不含凭证、令牌或应用编号。"""
    emit = lambda text: _emit(输出, text)  # noqa: E731
    invalid = _validate_inputs(企业, 应用, cli, 确认)
    if invalid:
        emit(invalid)
        return 2
    if test_router is None:
        trusted_error = _trusted_cli_error(cli)
        if trusted_error:
            emit(trusted_error)
            return 3
        if not _has_playwright():
            return _reexec_in_browser_env(企业.strip(), 应用.strip(), 确认, emit)

    attach_fn = _load_attach()
    if attach_fn is None:
        emit("自动接入组件未就绪（缺少 scripts/应用接入.py），已停止；未做任何修改。")
        return 3
    try:
        with attach_fn(企业.strip(), 应用.strip(), cli=cli,
                       test_router=test_router) as conn:
            return _inside(conn, 企业, 应用, 确认, emit)
    except _Stop as exc:
        emit(exc.message)
        return exc.code
    except Exception as exc:
        msg, code = _attach_error_preset(exc)
        emit(msg)
        return code
