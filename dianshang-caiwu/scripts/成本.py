#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""成本命令行入口（中文）。

命令：
  试算  --事件 <events.json|jsonl> [--截至 YYYY-MM] [--输出 <path>]
  对账  [--截至 YYYY-MM] [--附加事件 <extra.json>] [--输出 <path>]
  预演  [--截至 YYYY-MM] [--附加事件 <extra.json>] [--输出 <path>]
  过账  --摘要 <digest> [--截至 YYYY-MM] [--附加事件 <extra.json>]

不访问飞书的试算只用事件文件；飞书命令只调用 posting 接口，过账前必须显式传预演摘要。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import 成本来源  # noqa: E402
import 摸底联动  # noqa: E402

MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def load_events(path):
    p = Path(path)
    text = p.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith("[") or text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            if exc.msg != "Extra data":
                raise
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
        else:
            if isinstance(data, dict) and isinstance(data.get("events"), list):
                data = data["events"]
            elif isinstance(data, dict):
                data = [data]
            rows = data
    else:
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"事件文件第 {idx + 1} 条不是对象")
    return rows


def _validate_unique(events):
    seen = set()
    for event in events:
        成本来源.validate_event_basics(event)
        eid = event["id"]
        if eid in seen:
            raise ValueError(f"重复事件编号：{eid}")
        seen.add(eid)
    return events


def _check_until(until):
    if until is None:
        return None
    if not MONTH_RE.match(until):
        raise ValueError(f"--截至 必须是 YYYY-MM：{until!r}")
    return until


def _filter_until(events, until):
    if until is None:
        return list(events)
    return [e for e in events if str(e.get("time", ""))[:7] <= until]


def _select_built(built, until):
    until = _check_until(until)
    if until is None:
        return built
    out = dict(built)
    existing_events = _filter_until(built["existing_events"], until)
    new_events = _filter_until(built["new_events"], until)
    out["existing_events"] = existing_events
    out["new_events"] = new_events
    out["events"] = existing_events + new_events
    out["posted_entries"] = [
        e for e in built.get("posted_entries", [])
        if str(e.get("event", {}).get("time", ""))[:7] <= until
    ]
    out["existing_posted"] = len(existing_events)
    line_meta = built.get("line_meta") or {}
    missing_rows = {}
    for lid, row in (built.get("missing_price_rows") or {}).items():
        pay_month = row.get("pay_month") or (line_meta.get(lid) or {}).get("pay_month")
        if pay_month and pay_month <= until:
            missing_rows[lid] = row
    out["missing_price_rows"] = missing_rows
    pay_month_map = built.get("order_pay_month_by_id") or {}
    order_net_totals = built.get("order_net_totals") or {}
    if pay_month_map:
        out["order_net_totals"] = {
            oid: amount for oid, amount in order_net_totals.items()
            if pay_month_map.get(oid) and pay_month_map[oid] <= until
        }
    out["_until"] = until
    return out


def _count_status(rows):
    counts = {}
    for row in rows or []:
        status = row.get("status", "未知")
        counts[status] = counts.get(status, 0) + 1
    return counts


def _event_summary(rows):
    exceptions = []
    for row in rows or []:
        if row.get("status") != "已过账" or row.get("amount") is None:
            exceptions.append({
                "id": row.get("id"),
                "type": row.get("type"),
                "status": row.get("status"),
                "amount": row.get("amount"),
                "sku": row.get("sku"),
                "order_id": row.get("order_id"),
                "line_id": row.get("line_id"),
            })
    return exceptions


def _json_equal(left, right):
    return json.dumps(left, ensure_ascii=False, sort_keys=True) == json.dumps(
        right, ensure_ascii=False, sort_keys=True)


def run_trial(event_path, until=None):
    import fifo

    until = _check_until(until)
    events = load_events(event_path)
    _validate_unique(events)
    events = _filter_until(events, until)
    ordered = [e for _, e in sorted(enumerate(events), key=lambda x: (x[1]["time"], x[0]))]
    rows = fifo.replay(ordered)
    return {
        "results": rows,
        "counts": _count_status(rows),
        "missing_price": 成本来源.missing_price_report({}, rows),
    }


def _assess_data(until):
    return {"截至": until} if until else None


def _assess_readonly(client, action, until):
    try:
        result = 摸底联动.assess(client, action, _assess_data(until))
    except 摸底联动.摸底读取错误:
        摸底联动.show_failure(摸底联动.read_failure_text(read_only=True), sys.stderr)
        return None
    摸底联动.show(result, sys.stderr)
    return result


def _assess_write(client, action, until):
    try:
        result = 摸底联动.assess(client, action, _assess_data(until))
    except 摸底联动.摸底读取错误 as exc:
        raise ValueError(摸底联动.read_failure_text(read_only=False)) from exc
    摸底联动.show(result, sys.stderr)
    return result


def run_reconcile(extra_path=None, until=None):
    import fifo
    import posting

    client = posting.Client()
    _assess_readonly(client, "成本对账", until)
    extra = load_events(extra_path) if extra_path else []
    built = _select_built(
        成本来源.build_events(client, extra_events=extra, fifo_module=fifo), until)
    rows = fifo.replay(built["events"])
    by_id = {row.get("id"): row for row in rows}

    ledger_mismatches = []
    for entry in built.get("posted_entries", []):
        event = entry["event"]
        eid = event["id"]
        stored = entry.get("stored_result")
        row = by_id.get(eid)
        if stored is None:
            ledger_mismatches.append({"id": eid, "field": "过账结果", "reason": "既有已过账流水缺少过账结果"})
            continue
        if row is None:
            ledger_mismatches.append({"id": eid, "field": "行", "reason": "重放结果缺少该事件"})
            continue
        for field in ("status", "amount", "balance_qty", "balance_amount", "lots"):
            if field in stored and not _json_equal(stored.get(field), row.get(field)):
                ledger_mismatches.append({
                    "id": eid, "field": field,
                    "stored": stored.get(field), "replayed": row.get(field),
                })

    missing_report = 成本来源.missing_price_report(built, rows)
    report = {
        "existing_posted": built["existing_posted"],
        "new_events": len(built["new_events"]),
        "summary": _count_status(rows),
        "missing_price": missing_report,
        "缺进价询问": 成本来源.missing_price_inquiry(missing_report),
        "exceptions": _event_summary(rows),
        "ledger_mismatches": ledger_mismatches,
        "issues": built["issues"],
        "notices": built["notices"],
        "legacy_rows": built["legacy_rows"],
        "nonposted_rows": built["nonposted_rows"],
    }
    return report


def run_preview(extra_path=None, until=None):
    import fifo
    import posting

    client = posting.Client()
    assessment = _assess_write(client, "成本预演", until)
    extra = load_events(extra_path) if extra_path else []
    built = _select_built(
        成本来源.build_events(client, extra_events=extra, fifo_module=fifo), until)
    if built["issues"]:
        raise ValueError("存在阻断问题，禁止预演：" + "；".join(built["issues"][:5]))
    plan = posting.plan(client, built["events"])
    if not isinstance(plan, dict):
        raise ValueError("posting.plan 必须返回 dict")
    report = dict(plan)
    rows = plan.get("results") if isinstance(plan.get("results"), list) else []
    report["digest"] = plan.get("digest")
    missing_report = 成本来源.missing_price_report(built, rows)
    report["missing_price"] = missing_report
    report["缺进价询问"] = 成本来源.missing_price_inquiry(missing_report)
    report["补价预览"] = 成本来源.present_adjustments(built, plan.get("adjustments") or [])
    report["existing_posted"] = built["existing_posted"]
    report["new_events"] = len(built["new_events"])
    report["issues"] = built["issues"]
    report["notices"] = built["notices"]
    if 摸底联动.blocked(assessment):
        report.pop("digest", None)
        report["摸底阻断"] = list(assessment["阻断"])
    return report


def _confirm_adjustments(built, plan, digest):
    expected_ids = [
        ev.get("id") for ev in (built.get("new_events") or [])
        if isinstance(ev, dict) and ev.get("type") == "成本调整"
    ]
    adjustments = plan.get("adjustments") or []
    if not expected_ids or not adjustments:
        raise ValueError("成本调整明细为空或缺失，禁止过账")
    adj_ids = [
        adj.get("event_id") if isinstance(adj, dict) else None for adj in adjustments
    ]
    if (len(adj_ids) != len(expected_ids) or len(set(adj_ids)) != len(expected_ids)
            or set(adj_ids) != set(expected_ids)):
        raise ValueError("成本调整明细与实际新调整事件不一一对应，禁止过账")
    details = 成本来源.present_adjustments(built, adjustments)
    if len(details) != len(expected_ids) or set(item.get("事件编号") for item in details) != set(expected_ids):
        raise ValueError("成本调整明细展示与实际新调整事件不一一对应，禁止过账")
    if not (hasattr(sys.stdin, "isatty") and sys.stdin.isatty()):
        raise ValueError("成本调整过账必须在交互终端按本次摘要明确确认，非交互拒绝")
    lines = [f"本次包含成本调整 {len(details)} 项（已重读核对摘要）："]
    for item in details:
        lines.append(
            f"- 订单 {item.get('订单ID')} / 行 {item.get('订单行')} / 数量 {item.get('数量')} / "
            f"采购批 {item.get('采购批')}：原月 {item.get('原月')}（{item.get('原月结账状态')}），"
            f"调整月 {item.get('调整月')}（{item.get('调整月结账状态')}）；{item.get('口径')}；"
            f"调整前 {item.get('before')} → 调整后 {item.get('after')}，"
            f"成本影响 {item.get('impact')}，利润变化 {item.get('利润变化')}")
    lines.append(f"本次预演摘要：{digest}")
    lines.append(f"确认按本次摘要过账，请输入完整摘要 {digest}（其他任何输入取消）：")
    try:
        answer = input("\n".join(lines))
    except (EOFError, KeyboardInterrupt) as exc:
        raise ValueError("未取得明确确认，已取消成本调整过账") from exc
    if answer.strip() != digest:
        raise ValueError("确认内容与本次摘要不一致，已取消成本调整过账")


def run_apply(extra_path=None, until=None, digest=None):
    if not isinstance(digest, str) or not digest.strip():
        raise ValueError("过账必须显式提供 --摘要（预演 digest），不能用 confirmed 或空值替代")
    digest = digest.strip()
    import fifo
    import posting

    client = posting.Client()
    assessment = _assess_write(client, "成本过账", until)
    if 摸底联动.blocked(assessment):
        raise ValueError("已登记未决事项阻断相关动作，未写入")
    extra = load_events(extra_path) if extra_path else []
    built = _select_built(
        成本来源.build_events(client, extra_events=extra, fifo_module=fifo), until)
    if built["issues"]:
        raise ValueError("存在待核对问题，禁止过账：" + "；".join(built["issues"][:5]))
    has_adjustment = False
    for event in built["new_events"]:
        if event.get("type") == "成本调整":
            if event.get("confirmed") is not True or not str(event.get("reason", "")).strip():
                raise ValueError(f"成本调整未明确确认或缺少原因：{event.get('id')}")
            has_adjustment = True
    if has_adjustment:
        plan = posting.plan(client, built["events"])
        if not isinstance(plan, dict):
            raise ValueError("posting.plan 必须返回 dict")
        if plan.get("digest") != digest:
            raise ValueError("摘要与重新预演不一致，请重新预演后再确认过账")
        _confirm_adjustments(built, plan, digest)
    assessment = _assess_write(client, "成本过账", until)
    if 摸底联动.blocked(assessment):
        raise ValueError("已登记未决事项阻断相关动作，未写入")
    return posting.apply(client, built["events"], digest)


def _write_json(data, out_path=None):
    text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    if out_path:
        Path(out_path).write_text(text + "\n", encoding="utf-8")
    import 账本绑定 as bindmod
    print(bindmod.redact_identifiers(text))


def build_parser():
    parser = argparse.ArgumentParser(prog="成本.py", description="分仓批次成本命令行（离线试算/只读对账/预演/确认过账）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_trial = sub.add_parser("试算", help="离线重放事件文件，不访问飞书")
    p_trial.add_argument("--事件", dest="events", required=True, help="事件 JSON 数组或 JSONL")
    p_trial.add_argument("--截至", dest="until", default=None, help="只重放该月份及之前 YYYY-MM")
    p_trial.add_argument("--输出", dest="out", default=None, help="结果 JSON 输出路径")

    p_reconcile = sub.add_parser("对账", help="飞书只读核对，不写入")
    p_reconcile.add_argument("--截至", dest="until", default=None)
    p_reconcile.add_argument("--附加事件", dest="extra", default=None, help="显式售后/补价事件 JSON")
    p_reconcile.add_argument("--输出", dest="out", default=None)

    p_preview = sub.add_parser("预演", help="调用 posting.plan 生成 digest，不写入")
    p_preview.add_argument("--截至", dest="until", default=None)
    p_preview.add_argument("--附加事件", dest="extra", default=None)
    p_preview.add_argument("--输出", dest="out", default=None)

    p_apply = sub.add_parser("过账", help="必须传预演 --摘要，由 posting.apply 重新预演并确认后写入")
    p_apply.add_argument("--摘要", dest="digest", required=True, help="预演输出的 digest；不接受 confirmed 代替")
    p_apply.add_argument("--截至", dest="until", default=None)
    p_apply.add_argument("--附加事件", dest="extra", default=None)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "过账":
            result = run_apply(args.extra, args.until, args.digest)
            _write_json(result)
        elif args.command == "试算":
            result = run_trial(args.events, args.until)
            _write_json(result, args.out)
        elif args.command == "对账":
            result = run_reconcile(args.extra, args.until)
            _write_json(result, args.out)
        else:
            result = run_preview(args.extra, args.until)
            _write_json(result, args.out)
    except ValueError as exc:
        try:
            import 账本绑定 as bindmod
            message = bindmod.redact_identifiers(str(exc))
        except Exception:
            message = "操作失败"
        print(f"错误：{message}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
