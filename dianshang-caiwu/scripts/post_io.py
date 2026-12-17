"""飞书多维表格读写网关与单元格辅助；仅使用标准库和 lark-cli。

账本标识与表映射统一从本机绑定读取；未绑定时不发起任何业务调用。
"""

import json
import os
import shutil
import subprocess

import 账本绑定 as _binding

SUPPORTED_TABLES = (
    "商品", "采购单", "采购明细", "订单", "订单行", "库存调整",
    "调拨单", "库存成本流水", "库存余额", "置换合作", "月度经营",
    "仓库", "包装成本标准",
)

LARK_CLI = shutil.which("lark-cli") or os.path.expanduser("~/.npm-global/bin/lark-cli")
_DEFAULT_LARK_CLI = LARK_CLI


def bound_base_token():
    return _binding.load_binding()["base_token"]


def bound_table_ids():
    return dict(_binding.load_binding()["tables"])


def binding_lock_key():
    return _binding.ledger_key()


def redact_identifiers(text):
    return _binding.redact_identifiers(text)


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def table_id(table):
    tables = bound_table_ids()
    if table in SUPPORTED_TABLES and isinstance(table, str):
        return tables[table]
    if isinstance(table, str) and table in {tables[n] for n in SUPPORTED_TABLES}:
        return table
    raise ValueError(f"不允许访问的表: {table!r}")


def link_ids(value):
    out = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                rid = item.get("id") or item.get("record_id")
                if rid:
                    out.append(str(rid))
            elif isinstance(item, str) and item:
                out.append(item)
    elif isinstance(value, dict):
        rid = value.get("id") or value.get("record_id")
        if rid:
            out.append(str(rid))
    elif isinstance(value, str) and value:
        out.append(value)
    return out


def single(value):
    if isinstance(value, list):
        return single(value[0]) if value else ""
    if isinstance(value, dict):
        for key in ("text", "name", "value", "id"):
            if value.get(key) is not None:
                return single(value[key])
        return ""
    if value is None:
        return ""
    return str(value).strip()


def text(value):
    return single(value)


def number(value):
    v = single(value)
    if v == "":
        return None
    try:
        d = float(v.replace(",", ""))
    except ValueError:
        return None
    return int(d) if d.is_integer() else d


class Client:
    """通过 lark-cli 用户态读写本机绑定的多维表格。"""

    def __init__(self, base_token=None):
        bound = bound_base_token()
        if base_token is not None and base_token != bound:
            raise RuntimeError("只允许操作本机已绑定的账本")
        self.base_token = bound
        self._lark_cli = None

    def _call(self, args):
        import 账本接入
        try:
            cli = 账本接入.resolve_cli()
            write = 账本接入.gate_call(args, cli=cli, base_token=self.base_token)
            return 账本接入.execute_lark(cli, args, write=write)
        except 账本接入.LedgerError as exc:
            raise RuntimeError(str(exc)) from exc

    def list(self, table, fields):
        tid = table_id(table)
        if not isinstance(fields, (list, tuple)):
            raise ValueError("fields 必须是字段名列表")
        rows = []
        offset = 0
        limit = 200
        while True:
            args = [
                "base", "+record-list", "--base-token", self.base_token,
                "--table-id", tid, "--limit", str(limit), "--offset", str(offset),
                "--format", "json",
            ]
            for name in fields:
                if not isinstance(name, str) or not name:
                    raise ValueError("字段名非法")
                args.extend(["--field-id", name])
            payload = self._call(args)
            data = payload.get("data") or {}
            names = data.get("fields") or []
            record_ids = data.get("record_id_list") or []
            matrix = data.get("data") or []
            for idx, values in enumerate(matrix):
                row = dict(zip(names, values))
                row["_record_id"] = record_ids[idx] if idx < len(record_ids) else None
                rows.append(row)
            if not data.get("has_more"):
                break
            if not matrix:
                break
            offset += len(matrix)
        return rows

    def create(self, table, fields):
        tid = table_id(table)
        if not isinstance(fields, dict):
            raise ValueError("fields 必须是字典")
        clean = {k: v for k, v in fields.items() if v is not None}
        body = {"fields": list(clean.keys()), "rows": [list(clean.values())]}
        payload = self._call([
            "base", "+record-batch-create", "--base-token", self.base_token,
            "--table-id", tid, "--json", json.dumps(body, ensure_ascii=False),
        ])
        data = payload.get("data") or {}
        ids = data.get("record_id_list") or []
        if not ids:
            records = data.get("records") or []
            if records and isinstance(records[0], dict):
                rid = records[0].get("record_id") or records[0].get("id")
                if rid:
                    return rid
            raise RuntimeError("创建记录未返回 record_id")
        return ids[0]

    def update(self, table, record_id, fields):
        tid = table_id(table)
        if not isinstance(record_id, str) or not record_id:
            raise ValueError("record_id 非法")
        body = {"record_id_list": [record_id], "patch": fields}
        self._call([
            "base", "+record-batch-update", "--base-token", self.base_token,
            "--table-id", tid, "--json", json.dumps(body, ensure_ascii=False),
        ])
        return record_id


__all__ = [
    "SUPPORTED_TABLES", "LARK_CLI", "Client",
    "bound_base_token", "bound_table_ids", "binding_lock_key", "redact_identifiers",
    "canonical", "table_id", "link_ids", "single", "text", "number",
]
