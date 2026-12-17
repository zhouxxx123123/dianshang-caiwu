#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""首次运行入口：只读状态引导、显式确认安装 CLI、官方交互配置与登录。

无参只读探测；任何本地变更都要显式确认。不打印或落盘任何令牌/凭证/业务标识。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import 安装环境 as envmod  # noqa: E402
import 账本绑定 as bindmod  # noqa: E402

REQUIRED_SKILL_FILES = (
    "SKILL.md",
    "references/安装引导.md",
    "references/首次使用.md",
    "scripts/安装.py",
    "scripts/安装环境.py",
    "scripts/账本绑定.py",
    "scripts/账本接入.py",
    "scripts/记一笔.py",
    "scripts/账本接口.py",
    "scripts/post_io.py",
    "scripts/账目.py",
    "scripts/进销.py",
    "scripts/运营.py",
    "scripts/仓配.py",
    "scripts/售后.py",
    "scripts/成本.py",
    "scripts/成本来源.py",
    "scripts/月末核对.py",
    "scripts/fifo.py",
    "scripts/posting.py",
)


def _fcntl_available():
    return importlib.util.find_spec("fcntl") is not None


def _skills_complete(skill_root):
    """检查本次运行必需的文件（不含尚未生成的说明文档），并验证脚本可编译。"""
    for rel in REQUIRED_SKILL_FILES:
        path = skill_root / rel
        try:
            if not path.is_file() or path.stat().st_size <= 0:
                return False
            if rel.endswith(".py"):
                source = path.read_text(encoding="utf-8")
                compile(source, rel, "exec")
        except (OSError, SyntaxError, UnicodeError):
            return False
    return True


def _s1_gate(skill_root=None):
    """S1 共用门禁：系统、Python、fcntl 与技能文件完整性。返回固定提示或 None。"""
    if platform.system() not in ("Darwin", "Linux"):
        return "当前系统不受支持（仅支持 macOS / Linux），已停在环境检查；未做任何修改。"
    if sys.version_info < (3, 11):
        return "需要 Python 3.11 或以上；请先准备 Python 后重跑安装检查；未做任何修改。"
    if not _fcntl_available():
        return "缺少运行依赖 fcntl（仅支持 macOS / Linux）；已停在环境检查；未做任何修改。"
    root = skill_root if skill_root is not None else _scripts_dir().parent
    if not _skills_complete(root):
        return "技能文件不完整或损坏，已停在环境检查；请重新放置完整安装包后重跑；未做任何修改。"
    return None


def _scripts_dir():
    return _HERE


def _binding_path():
    return bindmod.binding_path()


def _run_capture(argv, cwd=None, timeout=180):
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "命令超时"
    except OSError:
        return 127, "", "命令无法启动"


def _parse_json(text):
    try:
        return json.loads(text or "")
    except ValueError:
        return None


def _app_config_state(cli):
    """只读判断应用配置状态：configured / not_configured / error。

    探测失败一律视为 error，不当作未配置，绝不覆盖。
    仅当 profile list 为空且 auth status 明确返回 config/not_configured 时判为未配置。
    """
    rc, out, err = _run_capture([cli, "profile", "list"], timeout=30)
    if rc != 0:
        return "error", "无法读取本机应用配置列表"
    profiles = _parse_json(out)
    if not isinstance(profiles, list):
        return "error", "本机应用配置列表返回格式异常"
    for item in profiles:
        if (isinstance(item, dict)
                and isinstance(item.get("appId"), str)
                and item["appId"].strip()):
            return "configured", ""
    rc, out, err = _run_capture([cli, "auth", "status"], timeout=30)
    payload = _parse_json(out) if out.strip() else _parse_json(err)
    if rc == 0:
        if not isinstance(payload, dict):
            return "error", "应用状态返回格式异常"
        app_id = payload.get("appId")
        if isinstance(app_id, str) and app_id.strip():
            return "configured", ""
        return "error", "应用状态缺少必要信息"
    if isinstance(payload, dict) and payload.get("ok") is False:
        error = payload.get("error")
        if (isinstance(error, dict)
                and error.get("type") == "config"
                and error.get("subtype") == "not_configured"):
            return "not_configured", ""
    return "error", "应用配置状态探测异常"


LEGACY_READ_SCOPES = ("bitable:app", "bitable:app:readonly")
LEGACY_WRITE_SCOPES = ("bitable:app",)


def _required_permission_codes():
    """延迟导入共享权限定义；不要求安装 Playwright。"""
    try:
        import 飞书后台
    except Exception:
        return None
    codes = getattr(飞书后台, "PERMISSION_CODES", None)
    if not isinstance(codes, (tuple, list)) or not codes:
        return None
    cleaned = tuple(code for code in codes
                    if isinstance(code, str) and code.strip())
    if len(cleaned) != len(codes) or len(set(cleaned)) != len(cleaned):
        return None
    return cleaned


def _split_permission_codes(codes):
    read = tuple(code for code in codes if code.endswith(":read"))
    write = tuple(code for code in codes if not code.endswith(":read"))
    return read, write


def _missing_permissions(codes, granted, legacy):
    return tuple(code for code in codes
                 if code not in granted
                 and not any(alias in granted for alias in legacy))


def _permission_gaps(granted):
    required = _required_permission_codes()
    if required is None:
        return None
    read_codes, write_codes = _split_permission_codes(required)
    return (
        _missing_permissions(read_codes, granted, LEGACY_READ_SCOPES),
        _missing_permissions(write_codes, granted, LEGACY_WRITE_SCOPES),
        len(read_codes),
        len(write_codes),
    )


def _local_granted_scopes(cli):
    rc, out, _ = _run_capture([cli, "auth", "status"], timeout=30)
    if rc == 0:
        payload = _parse_json(out)
        if isinstance(payload, dict):
            return envmod.scope_tokens(payload)
    return frozenset()


def _print_permission_lines(read_missing, write_missing, read_total, write_total,
                            prefix=""):
    if read_missing:
        print(prefix + "读表权限：未满足（缺少 %d/%d 项；下一步：运行 "
              "python3 -IB scripts/安装.py --确认登录 按需补授权；已授权项不重复申请）"
              % (len(read_missing), read_total))
    else:
        print(prefix + "读表权限：已满足（%d/%d，兼容旧版上位授权）"
              % (read_total, read_total))
    if write_missing:
        print(prefix + "写入权限：未验证（缺少 %d/%d 项授权，不阻断只读；"
              "写账前运行 --确认登录 按需补授权）"
              % (len(write_missing), write_total))
    else:
        print(prefix + "写入权限：未验证（已授权但未实证；本次只读，未做任何写入）")


def _interactive(argv):
    try:
        proc = subprocess.run(argv, timeout=900)
        return proc.returncode
    except subprocess.TimeoutExpired:
        return 124
    except OSError:
        return 127


def _check_python():
    if sys.version_info >= (3, 11):
        return True
    print("1. 运行环境：需要 Python 3.11 或以上，当前版本不满足。")
    return False


def _find_or_fail():
    """无参与登录只接受校验过的私有官方 CLI；找不到返回 None 并引导安装。"""
    try:
        path = _verified_cli(install=False)
    except Exception:
        return None
    if (isinstance(path, str) and os.path.isabs(path) and os.path.isfile(path)
            and os.access(path, os.X_OK)):
        return path
    return None


def _binding_present():
    """含断链符号链接在内，存在即交 账本接入.py 判定；本端不重复校验。"""
    return os.path.lexists(str(_binding_path()))


def _run_bridge(args):
    script = _scripts_dir() / "账本接入.py"
    if not script.is_file():
        return 127, "", "账本接入组件未就绪（缺少 scripts/账本接入.py）"
    return _run_capture(
        [sys.executable, "-IB", str(script), *args],
        cwd=_scripts_dir(),
        timeout=300,
    )


def _run_check():
    script = _scripts_dir() / "记一笔.py"
    if not script.is_file():
        return 127, "", "记账入口未就绪（缺少 scripts/记一笔.py）"
    return _run_capture(
        [sys.executable, "-IB", str(script), "检查"],
        cwd=_scripts_dir(),
        timeout=300,
    )


def _verified_cli(install=False):
    verifier = getattr(envmod, "verified_cli", None)
    if not callable(verifier):
        raise RuntimeError("缺少官方 CLI 校验入口")
    return verifier(install=install)


def _do_install_cli():
    if not _check_python():
        return 1
    try:
        existing = _verified_cli(install=False)
    except Exception:
        existing = None
    try:
        path = _verified_cli(install=True)
    except Exception:
        print("安装飞书命令行工具未完成（可能是网络或校验失败），未修改系统；"
              "请检查网络后重跑 --确认安装CLI。")
        return 1
    if not (isinstance(path, str) and os.path.isabs(path)):
        print("飞书命令行工具安装结果异常，已停止；未视为完成。")
        return 1
    if existing and os.path.realpath(existing) == os.path.realpath(path):
        print("已找到校验过的飞书命令行工具（lark-cli），沿用现有环境，不覆盖。")
        return 0
    print("已安装并校验官方固定版本飞书命令行工具，位置在本地用户私有目录。")
    return 0


def _do_attach_app(new_app, enterprise, app_name, confirm):
    if not _check_python():
        return 1
    try:
        cli = _verified_cli(install=False)
    except Exception:
        cli = None
    if not (isinstance(cli, str) and os.path.isabs(cli) and os.path.isfile(cli)):
        print("尚未找到校验过的官方命令行工具，已停止；下一步：请助手运行 "
              "python3 -IB scripts/安装.py --确认安装CLI")
        return 1
    import 自动配置
    for value, label in ((enterprise, "企业"), (app_name, "应用")):
        err = 自动配置._validate_name(value, label)
        if err:
            print(err)
            return 2
    if not new_app:
        return 自动配置.运行(enterprise, app_name, cli=cli, 确认=confirm)
    if confirm is not None:
        print("新建应用后请按预演摘要运行 --确认接入应用 --确认 <摘要>；本次未新建、未写入。")
        return 5
    try:
        import 应用接入
        acquire = 应用接入._acquire_lock
        release = 应用接入._release_lock
    except Exception:
        print("新建应用锁组件未就绪（缺少 scripts/应用接入.py），已停止；未新建、未写入。")
        return 1
    try:
        fd = acquire()
    except Exception:
        print("已有另一个应用接入流程正在进行，已停止；未新建、未写入。")
        return 1
    try:
        state, detail = _app_config_state(cli)
        if state == "configured":
            print("本机已有应用配置，不覆盖；如需切换请使用官方 lark-cli 配置命令。")
            return 1
        if state == "error":
            print("无法确认本机是否已有应用配置，已停止；不会当作未配置，也不会覆盖；请检查官方 CLI 状态后重跑。")
            return 1
        print("将进入官方新建应用交互流程（仅因你显式确认新应用）；请在浏览器/终端按提示完成。")
        rc = _interactive([cli, "config", "init", "--new"])
        if rc != 0:
            print("官方配置流程未完成，未确认写入应用配置；重跑本命令可续接。")
            return 1
        state, detail = _app_config_state(cli)
        if state == "error":
            print("官方流程已结束但配置状态探测异常，已停止；不会视作未配置，也不会覆盖；请检查官方 CLI 状态后重跑。")
            return 1
        if state != "configured":
            print("官方流程结束后仍未检测到应用配置；请重跑本命令或查看官方提示。")
            return 1
    finally:
        try:
            release(fd)
        except Exception:
            pass
    print("应用配置完成。接下来自动核对目标应用并预演（只读，不取凭证、不写入）：")
    return 自动配置.运行(enterprise, app_name, cli=cli, 确认=None)


def _do_install_browser():
    if not _check_python():
        return 1
    try:
        import 浏览器环境
    except Exception:
        print("浏览器环境组件未就绪（缺少 scripts/浏览器环境.py），已停止；未安装任何内容。")
        return 1
    installer = getattr(浏览器环境, "ensure_browser", None)
    if not callable(installer):
        print("浏览器环境组件不可用，已停止；未安装任何内容。")
        return 1
    try:
        path = installer(install=True)
    except Exception:
        print("浏览器运行环境安装未完成（可能是网络或校验失败），未修改系统；"
              "请检查网络后重跑 --确认安装浏览器。")
        return 1
    if not (isinstance(path, str) and os.path.isabs(path) and os.path.isfile(path)):
        print("浏览器运行环境安装结果异常，已停止；未视为完成。")
        return 1
    print("本地浏览器运行环境已就绪。下一步：python3 -IB scripts/安装.py "
          "--确认接入应用 --企业 企业名 --应用 应用名（先只读预演）")
    return 0


def _do_login():
    if not _check_python():
        return 1
    cli = _find_or_fail()
    if not cli:
        print("尚未找到校验过的官方命令行工具。下一步：请助手运行 python3 -IB scripts/安装.py --确认安装CLI")
        return 1
    state, detail = _app_config_state(cli)
    if state == "not_configured":
        print("尚未配置应用。下一步：先运行 --确认接入应用 --企业 企业名 --应用 应用名"
              "（只读预演），或 --确认新应用 --企业 企业名 --应用 应用名。")
        return 1
    if state == "error":
        print("无法确认本机应用配置状态，已停止；不会当作未配置，也不会覆盖；请检查官方 CLI 状态后重跑。")
        return 1
    required = _required_permission_codes()
    if required is None:
        print("缺少权限代码定义（飞书后台.py），无法核查或申请授权；已停止，请补齐安装包后重跑；未做任何修改。")
        return 1
    read_codes, write_codes = _split_permission_codes(required)
    identity_ok = False
    try:
        identity, granted = envmod.identity_and_scopes(cli)
        identity_ok = True
    except Exception:
        granted = _local_granted_scopes(cli)
    read_missing = _missing_permissions(read_codes, granted, LEGACY_READ_SCOPES)
    write_missing = _missing_permissions(write_codes, granted, LEGACY_WRITE_SCOPES)
    if identity_ok and not read_missing and not write_missing:
        print("本人登录：已通过；读表权限：已满足；写入权限：未验证（已授权但未实证）。"
              "跳过重复登录。")
        return 0
    if identity_ok:
        print("本人登录：已通过。")
        _print_permission_lines(read_missing, write_missing,
                                len(read_codes), len(write_codes))
        print("将只申请缺少的权限代码（已授权不重复申请）；请在官方浏览器按提示完成，不会输出令牌。")
        codes_to_request = list(read_missing) + list(write_missing)
    else:
        print("本人登录：未通过或未登录。")
        print("将进入官方登录授权流程，只申请所需权限代码（已授权不重复申请）；"
              "请在官方浏览器按提示完成，不会输出令牌。")
        codes_to_request = list(read_missing) + list(write_missing)
    if not codes_to_request:
        # 旧版上位授权已覆盖全部所需权限但登录态失效：只申请一项最小读权限用于重新登录，
        # 不重复申请整套已授权代码。
        codes_to_request = [read_codes[0]] if read_codes else [required[0]]
    rc = _interactive([
        cli, "auth", "login",
        "--scope", " ".join(codes_to_request),
    ])
    if rc != 0:
        print("登录未完成或已取消；重跑 --确认登录 可续接。")
        return 1
    try:
        identity, granted = envmod.identity_and_scopes(cli)
    except Exception:
        print("登录后身份验证未通过（当前账号未授权或网络不可用）；请重跑 --确认登录。")
        return 1
    read_missing = _missing_permissions(read_codes, granted, LEGACY_READ_SCOPES)
    write_missing = _missing_permissions(write_codes, granted, LEGACY_WRITE_SCOPES)
    print("本人登录：已通过。")
    _print_permission_lines(read_missing, write_missing,
                            len(read_codes), len(write_codes))
    if read_missing:
        print("读表权限仍缺少 %d 项；请重跑 --确认登录 按需补授权。写入权限：未验证。"
              % len(read_missing))
        return 1
    if write_missing:
        print("读表权限已满足；写入权限仍缺少 %d 项（未验证，不影响只读接入）；"
              "确需写账时再运行 --确认登录 按需补授权。" % len(write_missing))
        return 0
    print("读表权限已满足；写入权限已授权但未实证（本次只读，未做任何写入）。")
    return 0


def _do_status():
    print("电商财务安装检查（全程只读：不安装、不登录、不写入）")
    if not _check_python():
        return 1
    print("1. 运行环境：可用（系统、Python、fcntl、技能文件已核验）")
    cli = _find_or_fail()
    if not cli:
        print("2. 飞书命令行工具：未找到（无校验过的官方命令行工具）。下一步："
              "请助手运行 python3 -IB scripts/安装.py --确认安装CLI")
        return 1
    print("2. 飞书命令行工具：已找到（优先复用现有环境）")
    state, detail = _app_config_state(cli)
    if state == "not_configured":
        print("3. 应用配置：未配置。下一步：运行 --确认接入应用 --企业 企业名 --应用 应用名"
              "（只读预演）；确需新建再运行 --确认新应用 --企业 企业名 --应用 应用名"
              "（不会自动新建）")
        return 1
    if state == "error":
        print("3. 应用配置：探测异常，已停止（不会当作未配置，也不会覆盖）；"
              "请检查官方 CLI 状态后重跑。")
        return 1
    print("3. 应用配置：已配置（不覆盖）")
    try:
        identity, granted = envmod.identity_and_scopes(cli)
    except Exception:
        print("4. 本人登录：未通过或未登录。下一步：重跑 python3 -IB scripts/安装.py --确认登录；"
              "如已切换账号，请先确认当前账号，身份或只读授权不足时重新登录后再续接。")
        return 1
    print("4. 本人登录：已通过（当前账号、企业、应用一致）")
    gaps = _permission_gaps(granted)
    if gaps is None:
        print("读表权限：未核验（缺少权限代码定义 飞书后台.py）；已停止，"
              "请补齐安装包后重跑；未做任何修改。")
        return 1
    read_missing, write_missing, read_total, write_total = gaps
    _print_permission_lines(read_missing, write_missing, read_total, write_total)
    if read_missing:
        print("读表实证：未进行（读表权限未满足，不虚报可读）；写入权限：未验证。")
        return 1

    if not _binding_present():
        print("5. 账本绑定：未绑定。下一步：把飞书多维表格 /base/ 链接经标准输入传给 "
              "python3 -IB scripts/账本接入.py --从链接（只读预演，含确认摘要）")
        print("   查看预演后，再用 python3 -IB scripts/账本接入.py --从链接 --确认 <摘要> "
              "保存本机绑定（链接同样经标准输入传入）。")
        print("   读表实证：未进行（账本未绑定，不虚报可读）；写入权限：未验证。")
        return 1
    print("5. 账本绑定：已存在，交由 账本接入.py 核验身份、权限与 23 表一致性")
    rc, out, err = _run_bridge(["--核验"])
    if rc != 0:
        print("   账本核验未通过：当前账号/企业/应用与绑定不一致，或 23 表不可读；"
              "失败输出不回显。切换账号会停下；处理后重跑本命令续接。")
        print("   读表实证：未通过；写入权限：未验证。")
        return 1
    print("   已通过：当前账号、企业、应用与绑定一致，23 表一致可读")

    rc, out, err = _run_check()
    if rc != 0:
        print("6. 读表实证：未通过（失败输出不回显）；请按官方提示处理或重跑本命令。")
        print("   写入权限：未验证（本次只读，未做写入）")
        print("   资料：未核验（检查未通过）")
        return 1
    print("6. 读表实证与记账检查（本包 记一笔.py 检查，输出已脱敏）：")
    redacted = envmod.redact((out or "").strip())
    gaps_text = ""
    for line in redacted.splitlines():
        print("   " + line)
        if line.startswith("开账缺口："):
            gaps_text = line.split("：", 1)[1].strip()
    if err.strip():
        for line in envmod.redact(err.strip()).splitlines():
            print("   " + line)
    print("   读表实证：通过（23 表可读，来自本包只读检查）")
    print("   写入权限：未验证（本次只读，未做任何写入）")
    if gaps_text and gaps_text != "无":
        print("   资料：未补齐（见上方开账缺口，仅提示，不写入）")
    else:
        print("   资料：未发现缺口（写入权限仍未验证）")
    print("只读检查完成；写入权限未验证。")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="安装.py",
        description="电商财务首次运行入口：无参只读检查；变更步骤需显式确认。",
        allow_abbrev=False,
    )
    parser.add_argument("--确认安装CLI", dest="install_cli", action="store_true",
                        help="显式确认安装官方固定校验和的飞书命令行工具到用户私有目录")
    parser.add_argument("--确认接入应用", dest="attach_app", action="store_true",
                        help="只读预演；追加 --确认 <摘要> 后接入已有应用并自动申请权限、发布")
    parser.add_argument("--企业", dest="enterprise", default=None,
                        help="企业的中文名称（接入应用必填）")
    parser.add_argument("--应用", dest="app_name", default=None,
                        help="应用的中文名称（接入应用必填）")
    parser.add_argument("--确认", dest="confirm", default=None,
                        help="按预演摘要确认本次变更；省略时只读预演")
    parser.add_argument("--确认新应用", dest="new_app", action="store_true",
                        help="显式确认走官方交互新建应用（已有配置不覆盖），完成后接续自动预演")
    parser.add_argument("--确认安装浏览器", dest="install_browser", action="store_true",
                        help="显式确认安装本地缺少的浏览器运行环境")
    parser.add_argument("--确认登录", dest="login", action="store_true",
                        help="显式确认走官方交互登录并核验身份")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    chosen = [
        name for name in ("install_cli", "attach_app", "new_app", "install_browser", "login")
        if getattr(args, name)
    ]
    if len(chosen) > 1:
        parser.error("一次只能确认一个步骤")
    if (args.enterprise is not None or args.app_name is not None
            or args.confirm is not None) and not (args.attach_app or args.new_app):
        parser.error("--企业/--应用/--确认 只用于 --确认接入应用 或 --确认新应用")
    gate = _s1_gate()
    if gate:
        print(gate)
        return 1
    if args.install_cli:
        return _do_install_cli()
    if args.attach_app:
        return _do_attach_app(False, args.enterprise, args.app_name, args.confirm)
    if args.new_app:
        return _do_attach_app(True, args.enterprise, args.app_name, args.confirm)
    if args.install_browser:
        return _do_install_browser()
    if args.login:
        return _do_login()
    return _do_status()


if __name__ == "__main__":
    sys.exit(main())
