"""从只读数据库生成待人工审核的统一语义目录。"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from importlib.util import find_spec
from os import PathLike
from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
if find_spec("db_connector") is not None:
    from catalog.store import CatalogStore
    from db_connector import QueryTimeoutError, SQLiteConnector
    from security_policy import SQLExecutionError, SecurityViolationError, is_sensitive_column, load_security_baseline, sql_identifier
else:
    from src.catalog.store import CatalogStore
    from src.db_connector import QueryTimeoutError, SQLiteConnector
    from src.security_policy import SQLExecutionError, SecurityViolationError, is_sensitive_column, load_security_baseline, sql_identifier


_ENUM_LIMIT = 30
_SAMPLE_TIMEOUT = 5
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_WHITESPACE = " \t\n\r\v\f"


def _read_comments(comments):
    if comments is None:
        return {}
    if isinstance(comments, Mapping):
        return comments
    path = Path(comments)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        if path.suffix.casefold() == ".csv":
            return {
                ".".join(filter(None, (row["table"], row.get("column")))): row
                for row in csv.DictReader(stream)
            }
        if path.suffix.casefold() in {".md", ".markdown"}:
            result = {}
            header = []
            for line in stream:
                if not line.strip().startswith("|"):
                    continue
                cells = [cell.strip().strip("`") for cell in line.strip().strip("|").split("|")]
                if "table" in cells:
                    header = cells
                elif header and len(header) == len(cells) and not all(re.fullmatch(r"[: -]+", cell) for cell in cells):
                    row = dict(zip(header, cells))
                    result[".".join(filter(None, (row["table"], row.get("column"))))] = row
            return result
    raise ValueError("注释文件须为 CSV 或 Markdown 表格，至少包含 table 列")


def _naming(comment, name):
    if isinstance(comment, str):
        return name, comment
    comment = comment or {}
    return comment.get("business_name") or comment.get("name") or name, comment.get("description") or comment.get("comment") or ""


def _field_roles(name, declared, pk):
    name = name.casefold()
    declared = declared.upper()
    if pk:
        return "primary_key", None, None, 20
    temporal = re.match(r"^(?:DATE|DATETIME|TIMESTAMP|TIME)\b", declared)
    if temporal or re.search(r"(?:^|_)(date|time|timestamp|at|month|year)$", name):
        role = "technical" if name.startswith(("created_", "updated_", "deleted_")) else "event"
        grain = ("month" if name == "month" or name.endswith("_month") else
                 "year" if name == "year" or name.endswith("_year") else
                 "date" if declared == "DATE" or name == "date" or name.endswith("_date") else "timestamp")
        return "time", role, grain, 65
    if name in {"id", "code"} or name.endswith(("_id", "_code")):
        return "dimension", None, None, 55
    if re.search(r"(?:^|_)(amt|amount|cnt|count|rate|total|qty|quantity)$", name):
        return "measure", None, None, 70
    return "dimension", None, None, 85


def _relations(foreign_keys, tables):
    def physical_name(name, registered):
        if name in registered:
            return name
        matches = [item for item in registered if item.translate(_ASCII_LOWER) == name.translate(_ASCII_LOWER)]
        return matches[0] if len(matches) == 1 else name

    groups = defaultdict(list)
    for key in foreign_keys:
        source = physical_name(key["from_table"], tables)
        target = physical_name(key["to_table"], tables)
        groups[source, target, key.get("id", key["from_column"])].append(key)
    relations, notices = [], []
    for (source, target, _), keys in groups.items():
        if source not in tables or target not in tables:
            notices.append(f"{source} → {target} 的物理外键引用了不存在的表，请核对数据库定义。")
            continue
        target_pk = tables[target]["primary_key"]
        left_fields, right_fields = tables[source]["fields"], tables[target]["fields"]
        pairs = []
        for key in sorted(keys, key=lambda item: item.get("seq", 0)):
            position = key.get("seq", 0)
            right = key.get("to_column") or (target_pk[position] if position < len(target_pk) else "")
            pairs.append({"from_column": physical_name(key["from_column"], left_fields),
                          "to_column": physical_name(right, right_fields)})
        if any(pair["from_column"] not in left_fields or pair["to_column"] not in right_fields for pair in pairs):
            notices.append(f"{source} → {target} 的物理外键引用了不存在的列，请核对数据库定义。")
            continue
        source_columns = {pair["from_column"] for pair in pairs}
        source_pk = set(tables[source]["primary_key"])
        unique_source = bool(source_pk and source_pk <= source_columns)
        nullable = any(tables[source]["fields"][column]["nullable"] for column in source_columns)
        for left, right, columns, card in (
            (source, target, pairs, "1:1" if unique_source else "N:1"),
            (target, source, [{"from_column": pair["to_column"], "to_column": pair["from_column"]}
                              for pair in pairs], "1:1" if unique_source else "1:N"),
        ):
            if source == target and columns is not pairs and columns == pairs:
                continue
            relation_id = f"fk_{len(relations) + 1}"
            risk = card == "1:N"
            relations.append({
                "relation_id": relation_id, "from_table": left, "to_table": right,
                **columns[0], "join_columns": columns, "cardinality": card,
                "relation_kind": "foreign_key_1n" if not unique_source else "foreign_key_11",
                "fanout_risk": risk, "fanout_note": "一条记录可能匹配多条记录，请检查聚合粒度。" if risk else "",
                "label": f"{left} 关联 {right}", "source": "physical_fk",
                "time_field": None, "valid_interval": None, "nullable": nullable,
            })
    return relations, notices


def _sample_column(connector, table, column):
    name = sql_identifier(column)
    # SQLite 的 NOCASE 声明会隐藏大小写差异，按原始值分组再识别清洗候选。
    value = f"{name} COLLATE BINARY" if connector.dialect_name == "sqlite" else name
    sql = (f"SELECT {value}, COUNT(*) FROM {sql_identifier(table)} WHERE {name} IS NOT NULL "
           f"GROUP BY {value} ORDER BY COUNT(*) DESC, {value} LIMIT {_ENUM_LIMIT + 1}")
    result = connector.execute_readonly(sql, max_rows=_ENUM_LIMIT + 1, timeout_seconds=_SAMPLE_TIMEOUT)
    if not result.get("ok") or result.get("truncated"):
        raise SQLExecutionError("抽样查询未返回完整结果")
    rows = result["rows"]
    if len(rows) > _ENUM_LIMIT:
        return None, None, "唯一值超过 30 个"
    if not rows:
        return None, None, "无非空值"
    if any(not isinstance(raw, str) for raw, _ in rows):
        return None, None, "含非文本值"
    has_padding = any(raw != raw.strip(_WHITESPACE) for raw, _ in rows)
    mixed_case = any(raw != raw.translate(_ASCII_LOWER) for raw, _ in rows) and any(
        re.search(r"[a-z]", raw) for raw, _ in rows
    )
    normalize_codes = has_padding or mixed_case
    values, dirty = {}, []
    for raw, count in rows:
        code = raw.strip(_WHITESPACE).translate(_ASCII_LOWER) if normalize_codes else raw
        entry = values.setdefault(code, {"label": code or "空白文本", "aliases": [], "sample_count": 0})
        entry["aliases"].append(raw)
        entry["sample_count"] += count
        if raw != code:
            dirty.append(raw)
    rule = None
    if dirty:
        rule = {
            "rule_id": f"{table}.{column}", "table": table, "field": column,
            "mode": "lower_trim", "rule": f"lower(trim({name}))", "fallback": None,
            "note": "自动检测到大小写或首尾空白差异，请审核规范值。",
            "dirty_examples": dirty, "review_status": "pending_review",
        }
        if connector.dialect_name == "sqlite" and any(raw.strip() != raw.strip(" ") for raw in dirty):
            rule.update(mode="expression", rule=f"lower(trim({name}, char(9, 10, 11, 12, 13, 32)))")
    return values, rule, f"抽样 {len(rows)} 个原始值，得到 {len(values)} 个候选规范值"


def bootstrap_catalog(db_path_or_connector, output_dir, *, comments=None, as_of=None, llm_namer=None) -> dict:
    """生成目录与摘要。可选命名回调接收表名及非敏感字段副本，返回字段名到展示名的映射。"""
    connector = (SQLiteConnector(db_path_or_connector) if isinstance(db_path_or_connector, (str, PathLike))
                 else db_path_or_connector)
    comments = _read_comments(comments)
    timestamp = datetime.now(timezone.utc)
    observation = date.fromisoformat(as_of).isoformat() if as_of is not None else timestamp.date().isoformat()
    meta = {"version": 1, "revision": 1, "updated_at": timestamp.isoformat()}
    tables, enums, cleaning, samples, pending = {}, {}, [], [], []
    for table, physical in connector.get_physical_schema().items():
        primary_key = [col["name"] for col in sorted(physical, key=lambda col: col["pk"]) if col["pk"]]
        table_name, table_comment = _naming(comments.get(table), table)
        fields = {}
        timed_out = False
        for col in physical:
            column = col["name"]
            qualified = f"{table}.{column}"
            display_name, description = _naming(comments.get(qualified), column)
            role, time_role, grain, priority = _field_roles(column, col["type"], col["pk"])
            sensitive = is_sensitive_column(table, column)
            if isinstance(connector, SQLiteConnector) and connector.sensitive is not None:
                sensitive |= is_sensitive_column(table, column, sensitive=connector.sensitive)
            if sensitive:
                priority = 100
            field = fields[column] = {
                "column": column, "type": col["type"], "nullable": not bool(col["notnull"]),
                "primary_key": col["pk"], "default": col["dflt_value"],
                "business_name": display_name, "description": description, "short_aliases": [],
                "semantic_role": role, "time_role": time_role, "time_grain": grain, "time_aliases": [],
                "name_source": "auto_extracted", "review_status": "pending_review", "review_priority": priority,
                "status": "active", "sensitive": sensitive, "exposed": not sensitive,
            }
            if "." not in table and any(token in col["type"].upper() for token in ("CHAR", "CLOB", "TEXT", "STRING")):
                if sensitive:
                    note = "敏感字段，已跳过抽样"
                elif timed_out:
                    note = "本表此前抽样超时，已跳过"
                else:
                    try:
                        values, rule, note = _sample_column(connector, table, column)
                        if values:
                            enums[qualified] = values
                        if rule:
                            cleaning.append(rule)
                            field["review_priority"] = max(field["review_priority"], 95)
                    except (QueryTimeoutError, TimeoutError):
                        timed_out, note = True, "抽样超时，已跳过本表其余字段，请人工补填"
                    except (SecurityViolationError, SQLExecutionError):
                        note = "抽样未能完成，请人工补填"
                samples.append({"field": qualified, "notice": note})
            pending.append({"field": qualified, "review_priority": field["review_priority"]})
        if llm_namer is not None:
            visible = {name: dict(field) for name, field in fields.items() if not field["sensitive"]}
            suggested = llm_namer(table, visible) if visible else {}
            if not isinstance(suggested, Mapping):
                raise ValueError("可选命名回调须返回字段名到展示名的映射")
            for column, value in suggested.items():
                if column in visible and f"{table}.{column}" not in comments and isinstance(value, str) and value.strip():
                    fields[column]["business_name"] = value.strip()
        times = [(name, field) for name, field in fields.items() if field["time_role"] and not field["sensitive"]]
        times.sort(key=lambda pair: (pair[1]["time_role"] == "technical", pair[1]["nullable"]))
        tables[table] = {
            "table": table, "class_id": table, "name": table_name, "description": table_comment,
            "domain_id": None, "primary_key": primary_key, "default_time_field": times[0][0] if times else None,
            "source_aliases": [table], "search_aliases": [], "usage_scope": "default",
            "field_relationships": [], "fields": fields,
        }
    relations, relation_notices = _relations(connector.get_foreign_keys(), tables)
    pending.sort(key=lambda item: (-item["review_priority"], item["field"]))
    data = {
        "entities.json": {**meta, "tables": tables, "scopes": {"all": list(tables)}},
        "relations.json": {**meta, "relations": relations},
        "enums_and_cleaning.json": {**meta, "enums": enums, "cleaning_rules": cleaning},
        "metrics.json": {**meta, "domains": [], "conflict_groups": {}, "metrics": []},
        "policies_and_rules.json": {
            **meta, "guardrail_rules": {
                "version": 2, "security_rules": [
                    {"id": "read_only", "kind": "read_only", "description": "仅允许执行只读查询。",
                     "hard_patterns": [r"(?:^|\s)(?:insert\s+into|delete\s+from|drop\s+table|alter\s+table)\s+\w",
                                       r"(?:^|\s)update\s+\w+\s+set\s+\w"]},
                    {"id": "sensitive_columns", "kind": "sensitive_column", "description": "禁止访问目录标记的敏感字段。"},
                ],
                "sensitive_column_aliases": {}, "in_domain_patterns": [],
            },
            "synonym_groups": [], "intent_examples": {}, "table_selection_policies": [],
            "temporal_point_policy": {}, "attribution_guidance": [], "selection_notes": [],
            "domains": [], "metric_domains": [], "latest_date_roles": ["event", "snapshot", "effective"],
            "data_quality_rules": {"system_rules": {"physical_schema_drift": True,
                                                   "primary_key_uniqueness": True, "foreign_key_integrity": True}},
        },
        "security_baseline.json": load_security_baseline(),
    }
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    for filename, payload in data.items():
        (output / filename).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    handbook = (
        "# 使用手册\n\n## [DOC-DATA-SCOPE] 数据范围\n请补充数据来源、更新频率和适用范围。\n\n"
        "## [DOC-METRIC-RULES] 指标口径\n请补充计算规则、统计时间和适用条件。\n\n"
        "## [DOC-ACCESS] 数据访问\n仅允许只读查询，敏感字段须按目录规则屏蔽。\n"
    )
    (output / "handbook.md").write_text(handbook, encoding="utf-8")
    CatalogStore(output, db_connector=connector)
    lines = ["# 目录冷启动审校摘要", "", f"观测日 {observation}", "",
             f"已生成 {len(tables)} 张表、{len(pending)} 个待审字段、{len(enums)} 组候选枚举。", "",
             "## 待审字段（优先级从高到低）", ""]
    lines.extend(f"- {item['field']}（{item['review_priority']}）" for item in pending)
    lines.extend(["", "## 枚举抽样情况", ""])
    lines.extend(f"- {item['field']}：{item['notice']}" for item in samples)
    if not samples:
        lines.append("无符合抽样条件的文本字段。")
    if relation_notices:
        lines.extend(["", "## 待核对的物理外键", "", *(f"- {note}" for note in relation_notices)])
    (output / "bootstrap_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"table_count": len(tables), "relation_count": len(relations), "enum_count": len(enums),
            "pending_review_fields": pending, "samples": samples, "relation_notices": relation_notices, "as_of": observation,
            "files": [*data, "handbook.md", "bootstrap_summary.md"]}


def _model_namer(table, fields):
    if find_spec("db_connector") is not None:
        from llm_audit import call_llm_audited, suppress_audit_disk_logging
    else:
        from src.llm_audit import call_llm_audited, suppress_audit_disk_logging
    source = {"table": table, "fields": {name: {"type": field["type"], "description": field["description"]}
                                         for name, field in fields.items()}}
    messages = [
        {"role": "system", "content": "为字段生成简短中文展示名。只返回字段名到展示名的 JSON 对象。"},
        {"role": "user", "content": json.dumps(source, ensure_ascii=False)},
    ]
    with suppress_audit_disk_logging():
        result = call_llm_audited("目录字段命名", table, messages, response_format={"type": "json_object"})
    return json.loads(result["content"])


def main(argv=None):
    parser = argparse.ArgumentParser(description="从只读数据库生成待审语义目录")
    parser.add_argument("--db", required=True, help="SQLite 数据库路径")
    parser.add_argument("--out", required=True, help="目录输出路径")
    parser.add_argument("--comments", help="可选 CSV 或 Markdown 注释文件")
    parser.add_argument("--as-of", help="观测日（YYYY-MM-DD）")
    parser.add_argument("--llm-naming", action="store_true", help="使用已配置的模型按表建议中文字段名")
    args = parser.parse_args(argv)
    try:
        summary = bootstrap_catalog(args.db, args.out, comments=args.comments, as_of=args.as_of,
                                    llm_namer=_model_namer if args.llm_naming else None)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"生成目录失败：{error}\n")
    print(f"目录初稿已生成，共 {summary['table_count']} 张表，审校摘要见 bootstrap_summary.md。")


if __name__ == "__main__":
    main()
