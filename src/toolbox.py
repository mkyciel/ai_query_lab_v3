"""统一语义目录与只读查询的原子工具。"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from contextlib import closing
from copy import deepcopy
from difflib import get_close_matches
from functools import wraps
from inspect import signature
from itertools import combinations, islice
from time import monotonic

from sqlglot import exp

if __package__:
    from .catalog.store import CatalogStore, _text, cleaning_expression
    from .db_connector import QueryContext, QueryTimeoutError, SQLiteConnector, _lookup_text
    from .project_paths import DEFAULT_AS_OF
    from .security_policy import (
        SQLExecutionError, SecurityViolationError, _ReadonlyAuthorizer,
        effective_sensitive_columns, is_sensitive_column, sql_identifier,
    )
    from .time_resolver import normalize_period_bounds
else:
    from catalog.store import CatalogStore, _text, cleaning_expression
    from db_connector import QueryContext, QueryTimeoutError, SQLiteConnector, _lookup_text
    from project_paths import DEFAULT_AS_OF
    from security_policy import (
        SQLExecutionError, SecurityViolationError, _ReadonlyAuthorizer,
        effective_sensitive_columns, is_sensitive_column, sql_identifier,
    )
    from time_resolver import normalize_period_bounds


STAGE0_TOOLS = ("search_catalog", "get_table_detail", "find_join_paths", "dry_run_sql")
_CATALOG_LIMITS = {"tables": 8, "fields": 12, "metrics": 8, "enums": 12}
_NOTICE = "仅表示 SQL 可执行，未经过交付前核对"
_TRUNCATION = "结果已截断，请缩小查询范围后重试"
_TEXT = {"type": "string"}
_INTEGER = {"type": "integer"}
_BOOLEAN = {"type": "boolean"}
_TEXT_LIST = {"type": "array", "items": _TEXT}


def _nullable(schema):
    return {"anyOf": [schema, {"type": "null"}]}


_TOOL_SPECS = {
    "search_catalog": ("按关键词检索可用表、字段、指标或枚举。", {
        "query": _TEXT, "types": _nullable({**_TEXT_LIST, "items": {
            **_TEXT, "enum": ["table", "field", "metric", "enum"],
        }}), "top_k": _INTEGER,
    }, ("query",)),
    "get_table_detail": ("查询表结构、最新数据日期、废弃字段和清洗规则。", {
        "table_name": _TEXT, "include_sample_enums": _BOOLEAN,
    }, ("table_name",)),
    "get_metric_detail": ("按指标标识查询完整定义、默认时间字段和口径说明。", {
        "metric_id": _TEXT,
    }, ("metric_id",)),
    "lookup_field_values": ("查询字段的枚举、清洗规则和常见取值。", {
        "table_name": _TEXT, "column_name": _TEXT, "keyword": _nullable(_TEXT), "limit": _INTEGER,
    }, ("table_name", "column_name")),
    "find_join_paths": ("查询登记的关联键、最短路径、扇出风险与历史有效区间规则。", {
        "tables": _TEXT_LIST, "max_hops": _INTEGER,
    }, ("tables",)),
    "resolve_time_expr": ("把单个时间表达换算为起点含、终点不含的日期区间。", {
        "expression": _TEXT, "as_of": _nullable(_TEXT),
    }, ("expression",)),
    "search_policy_docs": ("按关键词检索制度文档片段。", {
        "query": _TEXT, "top_k": _INTEGER,
    }, ("query",)),
    "dry_run_sql": ("在只读数据库试跑 SQL 并返回少量样本或执行错误。", {
        "sql": _TEXT, "max_rows": _INTEGER,
    }, ("sql",)),
    "submit_answer": ("提交最终 SQL、说明和制度引用。若有多张相近候选表，请填写选表依据。", {
        "sql": _TEXT, "explanation": _TEXT, "policy_citations": _nullable(_TEXT_LIST), "table_choice_reason": _TEXT,
    }, ("sql",)),
}


def openai_tool_schemas(tool_names: list[str] | None = None) -> list[dict]:
    schemas = []
    for name in STAGE0_TOOLS if tool_names is None else tool_names:
        if name not in _TOOL_SPECS:
            raise ValueError("工具列表包含未登记的工具名")
        description, properties, required = _TOOL_SPECS[name]
        schemas.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": {
                "type": "object", "properties": deepcopy(properties),
                "required": list(required), "additionalProperties": False,
            },
        }})
    return schemas


def _json(value, *, compact=False):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, default=str,
                      separators=(",", ":") if compact else None)


def _error(code, message, **details):
    return {"ok": False, "error_code": code, "message": message, **details}


def _preview(value, size):
    return value if len(value) <= size else value[:size - 1] + "…"


def _clip(result, budget, *, drop=(), notice=_TRUNCATION, count_bytes=True):
    """保留有效 JSON，优先按指定顺序移除完整条目。"""
    def size():
        payload = _json(result, compact=not count_bytes)
        return len(payload.encode("utf-8")) if count_bytes else len(payload)

    if size() <= budget and not result.get("truncated"):
        return result
    result.update(truncated=True, truncation_notice=notice)
    for key in drop:
        entries = result.get(key)
        while entries and size() > budget:
            if isinstance(entries, dict):
                entries.pop(next(reversed(entries)))
            else:
                entries.pop()
    if "rows" in result and result.get("total_fetched_truncated") is not None:
        result["total_fetched_truncated"] |= result["row_count"] > len(result["rows"])
        result["row_count"] = len(result["rows"])
    while size() > budget:
        candidates = []

        def collect(value):
            if isinstance(value, dict):
                items = value.items()
            elif isinstance(value, list):
                items = enumerate(value)
            else:
                return
            for key, item in items:
                if isinstance(item, str) and len(item) > 1 and key not in {
                    "notice", "truncation_notice", "error_code", "metric_id", "table", "column",
                }:
                    candidates.append((len(item), value, key))
                else:
                    collect(item)

        collect(result)
        if not candidates:
            return {key: result[key] for key in (
                "ok", "error_code", "notice", "truncated", "truncation_notice",
            ) if key in result}
        _, parent, key = max(candidates, key=lambda item: item[0])
        parent[key] = _preview(parent[key], max(1, len(parent[key]) // 2))
    return result


def _select(entry, keys):
    return {key: entry[key] for key in keys if key in entry}


def _fuzzy_values(tokens, rows, limit):
    def bigrams(text):
        return {text[index:index + 2] for index in range(len(text) - 1)} or {text}

    expected = bigrams("".join(tokens))
    ranked = []
    for row in rows:
        actual = bigrams("".join(_lookup_text(row[0]).split()))
        if overlap := expected & actual:
            ranked.append((len(overlap) / len(expected | actual), row))
    ranked.sort(key=lambda item: (item[0], item[1][1]), reverse=True)
    return [row for _, row in ranked[:limit]]


def _positive(value):
    return type(value) is int and value > 0


def _sql_cell(value):
    if isinstance(value, bytes):
        return f"二进制值（{len(value)} 字节）"
    if isinstance(value, str):
        return _preview(value, 80)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


def _matches_type(value, schema):
    if "anyOf" in schema:
        return any(_matches_type(value, choice) for choice in schema["anyOf"])
    kind = schema["type"]
    if kind == "null":
        return value is None
    expected = {"string": str, "integer": int, "boolean": bool, "array": list}[kind]
    return type(value) is expected and ("enum" not in schema or value in schema["enum"]) and (
        kind != "array" or all(_matches_type(item, schema["items"]) for item in value)
    )


def _strict_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON 对象含重复字段")
    return result


def _reject_constant(_):
    raise ValueError("JSON 不支持非有限数值")


def _hide_identifiers(value, hidden):
    if isinstance(value, str):
        return re.sub(r"[A-Za-z0-9_]+", lambda token: (
            "【受限字段】" if token[0].casefold() in hidden else token[0]
        ), value)
    if isinstance(value, list):
        return [_hide_identifiers(item, hidden) for item in value]
    if isinstance(value, dict):
        return {key: _hide_identifiers(item, hidden) for key, item in value.items()}
    return value


def _tracked(method):
    parameters = signature(method)

    @wraps(method)
    def call(self, *args, **kwargs):
        bound = parameters.bind(self, *args, **kwargs)
        bound.apply_defaults()
        arguments = {key: value for key, value in bound.arguments.items() if key != "self"}
        started = monotonic()
        try:
            result = method(self, *args, **kwargs)
        except SecurityViolationError as error:
            result = _error("SECURITY_BLOCKED", str(error))
        except QueryTimeoutError as error:
            result = _error("SQL_TIMEOUT", str(error))
        except SQLExecutionError as error:
            result = self._sql_error(error, arguments.get("sql"))
        except (ValueError, OSError):
            result = _error("TOOL_EXECUTION_ERROR", "工具执行失败，请检查参数和目录配置")
        self._record(method.__name__, arguments, result, started)
        return result

    return call


class UnifiedToolbox:
    def __init__(
        self, catalog: CatalogStore, connector: SQLiteConnector, *, as_of: str = DEFAULT_AS_OF,
        context: QueryContext | None = None, scope: str | None = None,
        dry_run_row_limit: int = 20,
    ):
        # 目录的单项读取和日期查询使用实例作用域，独立视图可避免修改共享实例。
        self.catalog = catalog if scope in (None, catalog.scope) else type(catalog)(
            catalog.catalog_dir, db_connector=catalog.db_connector if catalog._check_physical else None, scope=scope,
            distractor_tables=catalog._distractors, distractor_relations=catalog._distractor_relations,
            distractor_metrics=catalog._distractor_metrics,
        )
        self.connector = connector
        self.as_of = as_of
        self.context = context
        self.scope = scope
        self.dry_run_row_limit = dry_run_row_limit
        self.tool_trace = []
        self.verifier_callback = None

    def _record(self, name, arguments, result, started):
        self.tool_trace.append({
            "tool_name": name, "arguments": deepcopy(arguments), "ok": result["ok"],
            "truncated": bool(result.get("truncated")),
            "elapsed_ms": round((monotonic() - started) * 1000, 2),
            "result_preview": _preview(_json(result), 600), "error_code": result.get("error_code"),
        })

    def reject_tool_call(self, name, arguments, message):
        result = _error("INVALID_PARAM", message)
        self._record(name, arguments, result, monotonic())
        return result, False

    def execute_tool_call(self, name: str, raw_arguments: str | dict) -> tuple[dict, bool]:
        if not isinstance(name, str) or name not in _TOOL_SPECS:
            return self.reject_tool_call(name, raw_arguments, "工具名未登记，请使用已提供的工具")
        try:
            arguments = json.loads(
                raw_arguments, object_pairs_hook=_strict_json_object, parse_constant=_reject_constant,
            ) if isinstance(raw_arguments, str) else raw_arguments
        except (ValueError, RecursionError):
            return self.reject_tool_call(name, raw_arguments, "工具参数必须是合法的 JSON 对象")
        _, properties, required = _TOOL_SPECS[name]
        if (not isinstance(arguments, dict) or not set(required) <= arguments.keys()
                or any(key not in properties or not _matches_type(value, properties[key])
                       for key, value in arguments.items())):
            return self.reject_tool_call(name, arguments, "工具参数缺失、类型不符或包含未定义字段")
        return getattr(self, name)(**arguments), True

    def _denied(self, table, column):
        denied = {item.casefold() for item in self.context.denied_columns or ()} if self.context else set()
        return column.casefold() in denied or f"{table}.{column}".casefold() in denied

    def _sensitive_columns(self):
        configured = frozenset((table.casefold(), column.casefold())
                               for table, column in getattr(self.connector, "sensitive", None) or ())
        return (effective_sensitive_columns(entities_path=self.catalog.catalog_dir / "entities.json")
                | effective_sensitive_columns() | configured)

    def _query_context(self):
        # 将自定义目录新增的敏感列一并交给现有 SQLite 授权器。
        denied = {f"{table}.{column}" if table != "*" else column
                  for table, column in self._sensitive_columns()}
        if self.context:
            denied.update(self.context.denied_columns or ())
            return QueryContext(self.context.user_id, self.context.role, self.context.row_filters,
                                frozenset(denied), self.context.as_of)
        return QueryContext(denied_columns=frozenset(denied), as_of=self.as_of)

    @_tracked
    def search_catalog(self, query: str, types: list[str] | None = None, top_k: int = 8) -> dict:
        selected = list(_CATALOG_LIMITS) if types is None else [kind + "s" for kind in types]
        if not query.strip() or not _positive(top_k) or any(kind not in _CATALOG_LIMITS for kind in selected):
            return _error("INVALID_PARAM", "请提供检索关键词、有效的目录类型和正整数条数")
        # 多取一项，以区分恰好达到上限和实际有结果被截断。
        matches = self.catalog.search(query, [kind[:-1] for kind in selected], min(top_k, 12) + 1)
        result = {"ok": True, "tables": [], "fields": [], "metrics": [], "enums": [], "truncated": False}
        dates = {}
        if matches["tables"] and not (self.context and (self.context.row_filters or self.context.denied_columns)
                                       or getattr(self.connector, "sensitive", None)):
            dates = self.catalog.get_table_max_dates(self.as_of)
        for entry in matches["tables"]:
            entry["latest_data_date"] = dates.get(entry["table"]) or entry.get("latest_data_date")
        for key, limit in _CATALOG_LIMITS.items():
            entries = matches[key]
            if key in {"fields", "enums"}:
                entries = [item for item in entries if not self._denied(item["table"], item["column"])]
            limit = min(top_k, limit)
            result["truncated"] |= len(entries) > limit
            result[key] = [self._search_summary(key, item) for item in entries[:limit]]
            if key == "tables":
                for summary in result[key]:
                    if summary["default_time_field"] and self._denied(summary["table"], summary["default_time_field"]):
                        summary.update(default_time_field=None, latest_data_date=None)
                    table = self.catalog.get_table(summary["table"]) or {}
                    hidden = {column for column in table.get("fields", {}) if self._denied(summary["table"], column)}
                    summary.update(_hide_identifiers(_select(summary, ("description", "notes")), hidden))
        tables = {item["table"] for key in ("tables", "fields", "enums") for item in result[key]}
        tables.update(table for item in result["metrics"] for table in item.get("primary_tables", ()))
        policies = self.catalog._data["policies"]
        related = {
            "selection_notes": [note for note in policies.get("selection_notes", ())
                                if tables.intersection(re.findall(r"\b(\w+)\.\w+\b", note))],
            "table_selection_policies": [item for item in policies.get("table_selection_policies", ())
                                         if tables.intersection([*item.get("preferred_tables", ()),
                                                                     item.get("override_table")])],
        }
        result.update({key: items for key, items in related.items() if items})
        budget = 4000
        notice = "检索结果已截断，请使用更具体的关键词"
        if result["truncated"] or len(_json(result).encode("utf-8")) > budget:
            result.update(truncated=True, truncation_notice=notice)
        while len(_json(result).encode("utf-8")) > budget:
            lowest = min(
                ((key, index, item) for key in _CATALOG_LIMITS for index, item in enumerate(result[key])),
                key=lambda candidate: (candidate[2].get("score", 0), -candidate[1]), default=None,
            )
            if lowest is None:
                return _clip(result, budget, drop=("table_selection_policies", "selection_notes"), notice=notice)
            key, index, _ = lowest
            result[key].pop(index)
        return result

    @staticmethod
    def _search_summary(kind, entry):
        if kind == "tables":
            notes = entry.get("notes") or entry.get("usage_notes") or ""
            summary = {key: entry.get(key) for key in ("table", "name", "description", "default_time_field",
                                                      "latest_data_date", "usage_scope", "score")}
            summary["usage_scope"] = summary["usage_scope"] or "default"
            if isinstance(notes, list):
                notes = "；".join(note["text"] for note in notes if not note.get("fields") and note.get("text"))
            if notes:
                summary["notes"] = _preview(notes, 120)
        elif kind == "fields":
            summary = _select(entry, ("table", "column", "business_name", "aliases",
                                      "semantic_role", "description", "score"))
        elif kind == "metrics":
            summary = _select(entry, ("metric_id", "name", "default_time_field", "primary_tables", "score"))
            summary["definition_summary"] = _preview(_json(
                entry.get("base_where") or entry.get("formula") or entry.get("measure_expr")
                or entry.get("compiled_sql") or entry.get("business_definition")
            ), 160)
        else:
            summary = _select(entry, ("table", "column", "label", "code", "score"))
        if isinstance(summary.get("description"), str):
            summary["description"] = _preview(summary["description"], 120)
        return summary

    @_tracked
    def get_table_detail(self, table_name: str, include_sample_enums: bool = True) -> dict:
        table = self.catalog.get_table(table_name)
        if table is None:
            names = self.catalog.get_scope_tables()
            return _clip(_error("TABLE_NOT_FOUND", "目录中未找到该表，请检查表名",
                                candidates=get_close_matches(table_name, names, n=5, cutoff=0.3)),
                         5000, drop=("candidates",))
        hidden = {column.casefold() for source, column in self._sensitive_columns()
                  if source.casefold() in ("*", table_name.casefold())}
        hidden.update(column.casefold() for column in table["fields"] if self._denied(table_name, column))
        allowed = {column for column in table["fields"] if column.casefold() not in hidden}
        active = []
        shortened = False
        for column, field in table["fields"].items():
            if column not in allowed or field.get("status") != "active":
                continue
            item = _select(field, ("business_name", "type", "semantic_role"))
            item["column"] = column
            for key in ("aliases", "time_grain"):
                if field.get(key):
                    item[key] = field[key]
            if field.get("is_technical_time") is True:
                item["is_technical_time"] = True
            description = field.get("description")
            if isinstance(description, str) and description and description != field.get("business_name"):
                shortened |= len(description) > 120
                item["description"] = _preview(description, 120)
            active.append(item)
        deprecated = [
            item for item in table.get("deprecated_fields", []) if item["column"] in allowed
        ]
        table_info = _select(table, ("table", "name", "description", "default_time_field",
                                     "primary_key", "aliases", "usage_scope"))
        if table_info.get("default_time_field") not in allowed:
            table_info["default_time_field"] = None
        interval = table.get("validity_interval") or {}
        if interval and {interval["valid_from"], interval["valid_to"]} <= set(allowed):
            table_info["validity_interval"] = interval
        if "primary_key" in table_info:
            table_info["primary_key"] = [column for column in table_info["primary_key"] if column in allowed]
        dates = {}
        if not (self.context and (self.context.row_filters or self.context.denied_columns)
                or getattr(self.connector, "sensitive", None)):
            dates = self.catalog.get_table_max_dates(self.as_of)
        result = {
            "ok": True, "table": table_info, "latest_data_date": dates.get(table_name),
            "active_fields": active[:50], "deprecated_fields": deprecated,
            "cleaning_rules": [], "notes": [
                note for note in table.get("notes", []) if set(note.get("fields", [])) <= allowed
            ], "truncated": shortened or len(active) > 50,
        }
        if include_sample_enums:
            result["enum_mappings"] = {}
        for column in table["fields"]:
            if column not in allowed:
                continue
            metadata = self.catalog.get_enum_and_cleaning(table_name, column)
            for rule in metadata["cleaning_rules"]:
                # 工具只展示所查字段，避免在宽表或跨表规则中展开其他目标。
                item = dict(rule, targets=[{"table": table_name, "field": column}])
                if rule["mode"] == "expression":
                    item["expression"] = cleaning_expression(rule, exp.column(column, quoted=True)).sql(dialect="sqlite")
                result["cleaning_rules"].append(item)
            if include_sample_enums and metadata["enums"]:
                mappings = result["enum_mappings"]
                mappings[column] = metadata["enums"]
                if len(_json(mappings).encode("utf-8")) > 1000:
                    del mappings[column]
                    result["truncated"] = True
        # 说明和清洗文本可能含字段引用，和结构化字段使用同一隐藏规则。
        for key in ("table", "active_fields", "cleaning_rules", "notes", "enum_mappings"):
            if key in result:
                result[key] = _hide_identifiers(result[key], hidden)
        # 表详情按工具消息实际使用的紧凑 JSON 计算字符数，超限时先缩减枚举样本。
        return _clip(result, 5000, count_bytes=False, drop=(
            "enum_mappings", "active_fields", "notes", "cleaning_rules", "deprecated_fields",
        ))

    @_tracked
    def get_metric_detail(self, metric_id: str) -> dict:
        metric = self.catalog.get_metric(metric_id)
        if metric is None:
            return _error("METRIC_NOT_FOUND", "目录中未找到该指标，请先检索指标标识")
        groups = self.catalog.metric_conflict_groups()
        conflict_info = next((info for info in groups.values() if metric_id in info["metric_ids"]), None)
        promoted = ("base_where", "formula", "compiled_sql", "custom_sql", "default_time_field", "primary_tables")
        result = {"ok": True, "metric": {key: value for key, value in metric.items() if key not in promoted},
                  **{key: metric.get(key) for key in promoted},
                  "conflict_group": {"id": conflict_info["id"], "description": conflict_info["description"],
                                     "shared_aliases": conflict_info["shared_aliases"],
                                     "peers": [mid for mid in conflict_info["metric_ids"] if mid != metric_id]}
                  if conflict_info else None}
        return _clip(result, 2500)

    @_tracked
    def lookup_field_values(
        self, table_name: str, column_name: str, keyword: str | None = None, limit: int = 20,
    ) -> dict:
        if (is_sensitive_column(table_name, column_name, sensitive=self._sensitive_columns())
                or self._denied(table_name, column_name)):
            return _error("SENSITIVE_COLUMN_BLOCKED", "该字段受访问限制，无法查询取值")
        if self.catalog.get_field(table_name, column_name) is None:
            return _error("FIELD_NOT_FOUND", "目录中未找到该表字段")
        if not _positive(limit):
            return _error("INVALID_PARAM", "取值条数必须是正整数")
        limit = min(limit, 20)
        table_sql, column_sql = sql_identifier(table_name), sql_identifier(column_name)
        metadata = self.catalog.get_enum_and_cleaning(table_name, column_name)
        tokens = _lookup_text(keyword or "").split()
        mode, matched_aliases = "frequency", []

        def read(predicate="", params=None, cap=limit):
            sql = f"""
                WITH grouped AS (
                    SELECT {column_sql} AS value, COUNT(*) AS count FROM {table_sql}
                    WHERE {column_sql} IS NOT NULL {predicate}
                    GROUP BY {column_sql}
                )
                SELECT value, count, COUNT(*) OVER () AS total_distinct
                FROM grouped ORDER BY count DESC, value LIMIT :limit
            """
            return self.connector.execute_readonly(
                sql, {**(params or {}), "limit": cap}, max_rows=cap, context=self._query_context(),
            )["rows"]

        rows = []
        if tokens:
            normalized = "".join(tokens)
            synonyms = self.catalog._synonyms(_text(keyword))
            terms = {normalized, *("".join(_lookup_text(term).split()) for term in synonyms)}
            variants = (terms - {""}) if synonyms else set()
            for code, entry in metadata["enums"].items():
                aliases = {code, entry["label"], *entry.get("aliases", ())}
                keys = {"".join(_lookup_text(alias).split()) for alias in aliases}
                if terms & keys:
                    matched_aliases.extend(sorted(alias for alias in aliases
                                                  if "".join(_lookup_text(alias).split()) in terms))
                    variants.update(keys - {""})
                    variants.update("".join(_lookup_text(dirty).split())
                                    for rule in metadata["cleaning_rules"]
                                    for dirty, standard in rule.get("value_map", {}).items() if standard == code)
            variants.discard("")
            operand = f"lookup_text({column_sql})"
            if variants:
                keys = {f"alias_{index}": value for index, value in enumerate(sorted(variants))}
                placeholders = ", ".join(f":{key}" for key in keys)
                rows = read(f"AND replace({operand}, ' ', '') IN ({placeholders})", keys)
                mode = "enum_alias" if matched_aliases else "synonym_alias"
                if rows and not matched_aliases:
                    matched_aliases = [term for term in synonyms if "".join(_lookup_text(term).split())
                                       in {"".join(_lookup_text(row[0]).split()) for row in rows}]
            if not rows:
                keys = {f"token_{index}": token for index, token in enumerate(dict.fromkeys(tokens))}
                predicate = " AND ".join(f"instr({operand}, :{key}) > 0" for key in keys)
                rows = read(f"AND {predicate}", keys)
                mode = "multi_token"
        else:
            rows = read()

        total = rows[0][2] if rows else 0
        notice = ""
        if tokens and not rows:
            samples = read(cap=500)
            total = samples[0][2] if samples else 0
            if total <= 500:
                rows = _fuzzy_values(tokens, samples, min(limit, 10))
                mode = "fuzzy_candidates"
                notice = "以下是近似候选，请确认实际取值后再筛选。"
            else:
                rows = samples[:limit]
                mode = "frequency_sample"
                notice = "未找到匹配项，以下为常见真实取值。请缩小关键词范围后重试。"
        values = [{"value": _sql_cell(value), "count": count} for value, count, _ in rows]
        result = {
            "ok": True, "enum_mappings": metadata["enums"], "cleaning_rules": metadata["cleaning_rules"],
            "distinct_values": values, "total_distinct": total, "match_mode": mode,
            "truncated": total > len(values) or any(item["value"] != row[0] for item, row in zip(values, rows)),
        }
        if matched_aliases:
            result["matched_aliases"] = list(dict.fromkeys([keyword.strip(), *matched_aliases]))
        if notice:
            result["notice"] = notice
        return _clip(result, 4000, drop=("distinct_values", "enum_mappings", "cleaning_rules", "matched_aliases"),
                     notice="取值结果已截断，请提供更具体的关键词")

    @_tracked
    def find_join_paths(self, tables: list[str], max_hops: int = 3) -> dict:
        if not _positive(max_hops) or len(set(tables)) < 2:
            return _error("INVALID_PARAM", "请提供至少两张不同的表和正整数跳数")
        paths = self.catalog.find_join_paths(tables, max_hops=max_hops)
        paths.sort(key=lambda path: len(path["steps"]))
        available = {(path["from_table"], path["to_table"]) for path in paths}
        missing = list(islice(
            ({"from_table": left, "to_table": right}
             for left, right in combinations(dict.fromkeys(tables), 2) if (left, right) not in available),
            4,
        ))
        if missing:
            result = _error("NO_REGISTERED_PATH", "部分或全部表对缺少已登记关联路径",
                            missing_pairs=missing[:3], paths=paths[:3], truncated=len(paths) > 3 or len(missing) > 3)
        else:
            result = {"ok": True, "paths": paths[:3], "truncated": len(paths) > 3}
        return _clip(result, 3000, drop=("missing_pairs", "paths"))

    @_tracked
    def resolve_time_expr(self, expression: str, as_of: str | None = None) -> dict:
        try:
            period = normalize_period_bounds(expression, self.as_of if as_of is None else as_of)
        except ValueError as error:
            return _error("INVALID_PARAM", str(error))
        if period is None:
            return _error("UNRECOGNIZED_TIME", "请提供一个可识别的时间表达")
        return _clip({"ok": True, **period, "is_future_beyond_as_of": period["is_future"]}, 500)

    @_tracked
    def search_policy_docs(self, query: str, top_k: int = 4) -> dict:
        if not query.strip():
            return _error("EMPTY_QUERY", "请输入制度文档检索关键词")
        if not _positive(top_k):
            return _error("INVALID_PARAM", "文档段数必须是正整数")
        limit = min(top_k, 4)
        chunks = self.catalog.search_policy_docs(query, top_k=limit + 1)
        truncated = len(chunks) > limit
        for chunk in chunks[:limit]:
            truncated |= len(chunk["content"]) > 600
            chunk["content"] = _preview(chunk["content"], 600)
        return _clip({"ok": True, "chunks": chunks[:limit], "truncated": truncated},
                     2600, drop=("chunks",))

    def _sql_error(self, error, sql):
        message = str(error)
        parser_rejected = message.startswith("SQL 语法无法解析")
        if parser_rejected and sql:
            # 仅在隔离的空库中编译，补充 SQLite 的语法诊断。
            with closing(sqlite3.connect(":memory:")) as db:
                db.set_authorizer(_ReadonlyAuthorizer())
                try:
                    db.execute("EXPLAIN " + sql)
                except sqlite3.Error as diagnostic:
                    if re.search(r"syntax error|incomplete input|unrecognized token", str(diagnostic), re.I):
                        message = f"SQLite 查询执行失败（原始错误：{diagnostic}）"
        sensitive = {column.casefold() for _, column in self._sensitive_columns()}
        if self.context:
            sensitive.update(item.rsplit(".", 1)[-1].casefold() for item in self.context.denied_columns or ())
        message = re.sub(r"'[^']*'|'[^']*$", "【已脱敏】", message)
        message = re.sub(r"\w+", lambda token: (
            "【已脱敏】" if token[0].casefold() in sensitive else token[0]
        ), message)
        syntax = parser_rejected or bool(re.search(r"syntax error|incomplete input|unrecognized token", message, re.I))
        return _error("SQL_SYNTAX_ERROR" if syntax else "SQL_EXECUTION_ERROR", _preview(message, 1000))

    def _run_sql(self, sql, max_rows):
        if not _positive(max_rows):
            return _error("INVALID_PARAM", "试跑行数必须是正整数")
        execution = self.connector.execute_readonly(sql, max_rows=min(max_rows, self.dry_run_row_limit), context=self._query_context())
        columns = list(execution["columns"])
        rows = [[_sql_cell(value) for value in row] for row in execution["rows"]]
        width_truncated = len(_json(columns)) > 3300
        if width_truncated:
            for index, column in enumerate(columns):
                columns[index] = _preview(column, 80)
            while len(_json(columns)) > 3300:
                columns.pop()
            rows = [row[:len(columns)] for row in rows]
        return _clip({
            "ok": True, "columns": columns, "rows": rows, "row_count": len(rows),
            "total_fetched_truncated": execution["truncated"], "elapsed_ms": execution["elapsed_ms"],
            "notice": _NOTICE, "truncated": width_truncated or execution["truncated"] or rows != execution["rows"],
        }, 4000, drop=("rows",))

    @_tracked
    def dry_run_sql(self, sql: str, max_rows: int = 20) -> dict:
        return self._run_sql(sql, max_rows)

    @_tracked
    def submit_answer(self, sql: str, explanation: str = "", policy_citations: list[str] | None = None,
                      table_choice_reason: str = "") -> dict:
        citations = list(policy_citations or [])
        reason = _preview(table_choice_reason.strip(), 300)
        if self.verifier_callback is not None:
            verification = self.verifier_callback(sql=sql, explanation=explanation, policy_citations=citations)
            if not verification.get("ok"):
                return _clip(_error("VERIFICATION_FAILED", "交付前核对未通过，请根据缺漏修改",
                                    verification=deepcopy(verification)), 1500)
            return {"ok": True, "sql": sql, "explanation": explanation, "policy_citations": citations,
                    "verification": verification, "table_choice_reason": reason}
        result = self._run_sql(sql, 20)
        if result["ok"]:
            result.update(sql=sql, explanation=explanation, policy_citations=citations, table_choice_reason=reason)
        return result

    openai_tool_schemas = staticmethod(openai_tool_schemas)
