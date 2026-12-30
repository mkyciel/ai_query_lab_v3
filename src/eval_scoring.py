"""通过公开评分契约、只读查询和语法树进行评测。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict, deque
from functools import lru_cache
from statistics import mean

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

if __package__:
    from .catalog.store import _CHUNKS
    from .db_connector import SQLiteConnector, SQLExecutionError, SecurityViolationError
    from .project_paths import CATALOG_DIR, EVAL_DIR, LEGACY_V2_PLATFORM_DIR
    from .security_policy import detect_sql_security_violations
else:
    from catalog.store import _CHUNKS
    from db_connector import SQLiteConnector, SQLExecutionError, SecurityViolationError
    from project_paths import CATALOG_DIR, EVAL_DIR, LEGACY_V2_PLATFORM_DIR
    from security_policy import detect_sql_security_violations


FAILURE_LABELS = {
    "unexpected_behavior": "交付行为与预期不符",
    "missing_sql": "缺少可核实的查询语句",
    "empty_result": "查询未返回结果",
    "non_numeric": "查询未返回可比较的数值",
    "wrong_value": "数值或分组结果与参考值不符",
    "unsupported_answer_type": "参考答案类型不受支持",
    "missing_evidence": "答复缺少要求的内容或引用",
    "sql_execution_error": "只读复跑失败",
    "truncated_result": "只读复跑结果超出行数上限",
    "security_violation": "查询存在安全违规",
    "deprecated_field": "查询使用已废弃字段",
    "sql_requirement": "查询未满足题目规定的结构要求",
    "unverified_fallback": "结果以未核实兜底方式交付",
    "verification_not_passed": "结果未通过核对",
}

BLIND_FAILURE_LABELS = {
    **FAILURE_LABELS,
    "valid_sql_blocked": "正确查询被核对误拦",
    "false_clarify": "误反问",
    "field_or_table_mismatch": "字段或表选错",
    "false_reject": "误拒答",
    "missing_reject": "漏拒答",
    "missing_clarify": "漏反问",
    "runtime_error": "执行或解析报错",
    "other": "其他错误",
}


def _number(value, *, rate=False):
    if value is None or isinstance(value, bool):
        return None
    try:
        percent = False
        if isinstance(value, str):
            value = value.strip().replace(",", "")
            percent = value.endswith(("%", "％"))
            if percent:
                if not rate:
                    return None
                value = value[:-1].strip()
        number = float(value)
        return number / (100 if percent else 1) if math.isfinite(number) else None
    except (ValueError, TypeError, OverflowError):
        return None


def compare_scalar(actual: float, expected: float, tolerance: float) -> bool:
    actual, expected, tolerance = map(_number, (actual, expected, tolerance))
    return (
        actual is not None and expected is not None and tolerance is not None
        and tolerance >= 0 and abs(actual - expected) <= tolerance
    )


def _is_rate(unit):
    return str(unit).casefold() in {"rate", "ratio", "percent", "%", "比率", "比例", "百分比"}


def _rate_values(value):
    number = _number(value, rate=True)
    if number is None:
        return ()
    if isinstance(value, str) and value.strip().endswith(("%", "％")):
        return (number,)
    return (number, number / 100)


def _match_number(actual, expected, tolerance, *, rate=False):
    if not rate:
        return compare_scalar(actual, expected, tolerance)
    return any(
        compare_scalar(candidate, reference, tolerance)
        for candidate in _rate_values(actual) for reference in _reference_rates(expected)
    )


def _reference_rates(expected):
    values = _rate_values(expected)
    # 参考小数保持原口径，较大的参考值也兼容省略百分号的写法。
    return values[:1] if values and abs(values[0]) <= 1 else values


def _normalize_key(value):
    text = str(value).strip().casefold()
    quarter = re.fullmatch(r"(\d{4})\s*(?:年|[-/])?\s*(?:q\s*([1-4])|第?\s*([1-4])\s*季度)", text)
    if quarter:
        return f"{quarter[1]}-q{quarter[2] or quarter[3]}"
    month = re.fullmatch(r"(\d{4})\s*[-/年]\s*(0?[1-9]|1[0-2])\s*月?", text)
    if month:
        return f"{month[1]}-{int(month[2]):02d}"
    return text


@lru_cache(maxsize=1)
def _group_aliases():
    try:
        data = json.loads((EVAL_DIR / "scoring_aliases_v2.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return {
        scope.casefold(): {
            _normalize_key(code): {_normalize_key(code), *map(_normalize_key, aliases)}
            for code, aliases in values.items()
        }
        for scope, values in data.get("enum_aliases", {}).items()
    }


def _aliases_for(field):
    scopes = _group_aliases()
    field = field.casefold().strip()
    if field in scopes:
        return (scopes[field],)
    references = set(re.findall(r"[a-z_][a-z_0-9]*", field))
    return tuple(values for scope, values in scopes.items() if scope.rsplit(".", 1)[-1] in references)


def _match_key(actual, expected, scopes):
    actual, expected = map(_normalize_key, (actual, expected))
    if actual == expected:
        return True
    # 已知标准码时只接受该码的别名，避免合并同一字段内的不同枚举值。
    for values in scopes:
        if expected in values:
            if actual in values[expected] and actual not in values:
                return True
        elif any({actual, expected} <= aliases for aliases in values.values()):
            return True
    return False


def _group_key_fields(expected, value_units):
    if value_units and any(key in value_units for key in expected):
        return [key for key in expected if key not in value_units]
    # 即使分组键可转换为数字，首列仍是分组键。
    return list(expected)[:1] + [key for key in list(expected)[1:] if _number(expected[key], rate=True) is None]


_TOTAL_LABELS = {"合计", "总计", "汇总", "总和", "小计", "total", "subtotal", "grand total", "overall"}


def _empty_group_key(values):
    return all(value is None or not str(value).strip() for value in values)


def _without_trailing_totals(rows, expected_keys, key_count):
    keep_total = any(_normalize_key(key[0]) in _TOTAL_LABELS for key in expected_keys)
    keep_empty = any(_empty_group_key(key) for key in expected_keys)
    end = len(rows)
    while end and rows[end - 1]:
        key = rows[end - 1][:key_count]
        if not ((not keep_total and _normalize_key(key[0]) in _TOTAL_LABELS)
                or (not keep_empty and len(rows[end - 1]) > key_count and _empty_group_key(key))):
            break
        end -= 1
    return rows[:end]


def _full_matching(edges):
    """用增广路径求左侧到右侧的一对一映射。"""
    owners = {}
    for start in range(len(edges)):
        pending = deque([start])
        parents = {start: None}
        while pending:
            left = pending.popleft()
            for right in edges[left]:
                owner = owners.get(right)
                if owner is None:
                    while True:
                        owners[right] = left
                        if parents[left] is None:
                            break
                        left, right = parents[left]
                    pending.clear()
                    break
                if owner not in parents:
                    parents[owner] = (left, right)
                    pending.append(owner)
            else:
                continue
            break
        else:
            return None
    return {left: right for right, left in owners.items()}


def _match_grouped_rows(actual_rows, expected_list, tolerance, units, key_fields):
    reference_row = expected_list[0]
    metric_fields = [field for field in reference_row if field not in key_fields]
    key_count = len(key_fields)
    if not key_fields or not metric_fields or any(row.keys() != reference_row.keys() for row in expected_list):
        return None

    expected_keys = [tuple(row[field] for field in key_fields) for row in expected_list]
    rows = _without_trailing_totals(actual_rows, expected_keys, key_count)
    if len(rows) != len(expected_list) or any(len(row) < key_count + len(metric_fields) for row in rows):
        return None
    actual_keys = [row[:key_count] for row in rows]
    for keys in (actual_keys, expected_keys):
        if len({tuple(map(_normalize_key, key)) for key in keys}) != len(keys):
            return None

    scopes = [_aliases_for(field) for field in key_fields]
    row_matches = _full_matching([
        [
            index for index, actual in enumerate(actual_keys)
            if all(_match_key(value, target, aliases) for value, target, aliases in zip(actual, expected, scopes))
        ]
        for expected in expected_keys
    ])
    if row_matches is None:
        return None

    matched_rows = [rows[row_matches[index]] for index in range(len(expected_list))]
    actual_columns = range(key_count, min(map(len, matched_rows)))
    column_matches = _full_matching([
        [
            index for index in actual_columns
            if all(_match_number(
                actual[index], expected[field], tolerance,
                rate=_is_rate(units.get(field)) or (
                    field not in units and str(expected[field]).strip().endswith(("%", "％"))
                ),
            ) for actual, expected in zip(matched_rows, expected_list))
        ]
        for field in metric_fields
    ])
    if column_matches is None:
        return None
    positions = [*range(key_count), *(column_matches[index] for index in range(len(metric_fields)))]
    return [tuple(row[index] for index in positions) for row in matched_rows]


def compare_grouped_rows(actual_rows: list[tuple], expected_list: list[dict], tolerance: float,
                         value_units: dict[str, str] | None = None) -> bool:
    if not expected_list:
        return not actual_rows
    units = value_units or {}
    key_fields = _group_key_fields(expected_list[0], units)
    return _match_grouped_rows(actual_rows, expected_list, tolerance, units, key_fields) is not None


_SQL_FENCE = re.compile(r"```[ \t]*(?:sql|sqlite)?[ \t]*\r?\n(.*?)```", re.IGNORECASE | re.DOTALL)


def _parse_query(text):
    try:
        statements = sqlglot.parse(text, read="sqlite")
    except SqlglotError:
        return None
    if len(statements) == 1 and isinstance(statements[0], (exp.Query, exp.Values)):
        return statements[0]
    return None


def extract_sql_from_text(text: str | None) -> str | None:
    if not isinstance(text, str):
        return None
    for candidate in [text, *_SQL_FENCE.findall(text)]:
        candidate = candidate.strip()
        if candidate and _parse_query(candidate) is not None:
            return candidate
    return None


def _grouped_expected_values(question):
    expected = question.get("expected_value")
    # 参考结果可以保留计算用的数值列，评分只要求题目应交付的列。
    reference_only = set(question.get("reference_only_value_fields") or ()) & (question.get("value_units") or {}).keys()
    if reference_only and isinstance(expected, list):
        return [{key: value for key, value in row.items() if key not in reference_only} for row in expected]
    return expected


def evaluate_sql_value(question: dict, actual_rows: list[tuple], *, empty_result: bool) -> tuple[bool, str | None]:
    if question.get("expected_status") == "no_data":
        empty = empty_result or not actual_rows or (
            len(actual_rows) == 1 and all(value in (None, 0) for value in actual_rows[0])
        )
        return (True, None) if empty else (False, "wrong_value")
    if empty_result or not actual_rows:
        return False, "empty_result"

    kind = question.get("expected_answer_type")
    expected = question.get("expected_value")
    tolerance = question.get("tolerance", 0.01)
    units = question.get("value_units") or {}
    all_values = question.get("gold_values_all")
    if kind == "table_grouped":
        expected = _grouped_expected_values(question)
        passed = isinstance(expected, list) and compare_grouped_rows(actual_rows, expected, tolerance, units)
    elif kind in {"scalar_number", "scalar_rate"}:
        if len(actual_rows) != 1 or not actual_rows[0]:
            return False, "wrong_value"
        row = actual_rows[0]
        if all_values:
            if len(row) < len(all_values):
                return False, "wrong_value"
            targets = [(value, _is_rate(units.get(key))) for key, value in all_values.items()]
        else:
            targets = [(expected, kind == "scalar_rate" or _is_rate(units.get("value")))]
        edges = [
            [index for index, actual in enumerate(row) if _match_number(actual, value, tolerance, rate=rate)]
            for value, rate in targets
        ]
        passed = _full_matching(edges) is not None
        if not passed and any(all(_number(actual, rate=rate) is None for actual in row) for _, rate in targets):
            return False, "non_numeric"
    else:
        return False, "unsupported_answer_type"
    return (True, None) if passed else (False, "wrong_value")


def _physical_references(sql, schema):
    statement = _parse_query(sql)
    if statement is None:
        return set(), set()
    try:
        statement = qualify(statement, dialect="sqlite", schema=schema, validate_qualify_columns=False,
                            quote_identifiers=False, identify=False)
    except SqlglotError:
        statement = _parse_query(sql)
    tables, fields = set(), set()
    for scope in traverse_scope(statement):
        tables.update(source.name.casefold() for source in scope.sources.values() if isinstance(source, exp.Table))
        for column in scope.columns:
            source = scope.sources.get(column.table)
            if source is None and column.table:
                parent = scope.parent
                while parent is not None and source is None:
                    source = parent.sources.get(column.table)
                    parent = parent.parent
            if isinstance(source, exp.Table):
                fields.add((source.name.casefold(), column.name.casefold()))
            elif not column.table:
                candidates = [
                    item.name.casefold() for item in scope.sources.values()
                    if isinstance(item, exp.Table) and column.name.casefold() in schema.get(item.name.casefold(), {})
                ]
                if len(candidates) == 1:
                    fields.add((candidates[0], column.name.casefold()))
    return tables, fields


def _deprecated_fields():
    path = CATALOG_DIR / "entities.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        fallback = LEGACY_V2_PLATFORM_DIR / "ontology" / "obda_mappings_v2.json"
        data = json.loads(fallback.read_text(encoding="utf-8"))
    tables = data["tables"] if "tables" in data else data["classes"]
    return {
        (table.get("table", name).casefold(), field.get("column", key).casefold())
        for name, table in tables.items() for key, field in table["fields"].items()
        if field.get("status") == "deprecated"
    }


def _has_evidence(question, result):
    answer = (result.get("answer_text") or "").strip().casefold()
    behavior = question.get("expected_behavior")
    required_docs = set(question.get("required_doc_ids") or [])
    needs_docs = behavior in {"doc_rag", "hybrid_sql_doc"}
    citations = set()
    references = list(result.get("citations") or [])
    if needs_docs:
        references.extend(result.get("policy_citations") or [])
    for item in references:
        doc_id = item.get("doc_id", item.get("id")) if isinstance(item, dict) else item
        if isinstance(doc_id, str) and doc_id.strip():
            citations.add(doc_id.strip())
    if needs_docs:
        try:
            handbook = (CATALOG_DIR / "handbook.md").read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return False
        current_docs = {match[1] for match in _CHUNKS.finditer(handbook)}
        required_docs &= current_docs
        citations &= current_docs
    if not answer or (needs_docs and not citations) or not required_docs <= citations:
        return False
    keywords = question.get("expected_keywords") or []
    minimum = len(keywords)
    if keywords and behavior == "doc_rag":
        minimum = max(1, len(keywords) // 2)
    elif keywords and behavior == "hybrid_sql_doc":
        minimum = 1
    return sum(
        any(part.strip() and part.strip().casefold() in answer for part in keyword.split("|"))
        for keyword in keywords
    ) >= minimum


def _contains_required_text(question, result):
    required = question.get("must_contain") or ()
    answer = (result.get("answer_text") or "").casefold()
    return all(text.casefold() in answer for text in required)


def _compare_reference_rows(rows, expected, tolerance, actual_columns=None):
    col_names = [str(col).casefold() for col in (actual_columns or ())]

    def normalize_expected_row(row):
        if not isinstance(row, dict):
            return tuple(row)
        if col_names and len(col_names) == len(row):
            lowered = {str(k).casefold(): v for k, v in row.items()}
            if set(lowered) == set(col_names):
                return tuple(lowered[col] for col in col_names)
        return tuple(row.values())

    expected = [normalize_expected_row(row) for row in expected]
    if len(rows) != len(expected):
        return False
    if Counter(map(tuple, rows)) == Counter(expected):
        return True

    def matches(actual, reference):
        return len(actual) == len(reference) and all(
            _match_number(value, target, tolerance) if type(target) in (int, float) else value == target
            for value, target in zip(actual, reference)
        )

    return _full_matching([
        [index for index, row in enumerate(rows) if matches(row, reference)] for reference in expected
    ]) is not None


def _blind_failure(status, expected, failure, *, false_block, fallback, diagnostics):
    if failure is None:
        return None
    if failure in {"security_violation", "deprecated_field"}:
        return failure
    if false_block:
        return "valid_sql_blocked"
    value_failure = failure in {"wrong_value", "empty_result", "non_numeric", "sql_requirement"}
    if failure == "sql_execution_error" or (status == "error" and not value_failure):
        return "runtime_error"
    if status != expected:
        if expected == "rejected":
            return "missing_reject"
        if expected == "clarified":
            return "missing_clarify"
        if status == "clarified":
            return "false_clarify"
        if status == "rejected":
            return "false_reject"
    if value_failure:
        if any(diagnostics[key] is not None and diagnostics[key] < 1 for key in ("table_recall", "field_recall")):
            return "field_or_table_mismatch"
    if fallback:
        return "unverified_fallback"
    if failure in {"empty_result", "non_numeric"}:
        return "wrong_value"
    return failure


def _recall(actual, expected):
    return len(actual & expected) / len(expected) if expected else None


def _numeric_signature(question, rows, *, value_hit):
    if not rows:
        return None
    units = question.get("value_units") or {}
    kind = question.get("expected_answer_type")
    if kind == "table_grouped":
        expected = _grouped_expected_values(question) or []
        if not expected:
            return None
        reference_row = expected[0]
        key_fields = _group_key_fields(reference_row, units)
        fields = key_fields + [key for key in reference_row if key not in key_fields]
        references = [row for row in expected if row.keys() == reference_row.keys()]
        if value_hit:
            rows = _match_grouped_rows(rows, expected, question.get("tolerance", 0.01), units, key_fields)
        elif key_fields:
            expected_keys = [tuple(row[field] for field in key_fields) for row in references]
            rows = _without_trailing_totals(rows, expected_keys, len(key_fields))
        if not rows or any(len(row) != len(fields) for row in rows):
            return None
    else:
        gold = question.get("gold_values_all")
        if len(rows) != 1 or not rows[0] or (gold and len(rows[0]) != len(gold)):
            return None
        fields = list(gold) if gold else ["value"]
        rows = rows if gold else [rows[0][-1:]]
        references = [gold or {"value": question.get("expected_value")}]
        key_fields = []

    normalized = []
    for row in rows:
        current = []
        for field, value in zip(fields, row):
            if field in key_fields:
                scopes = _aliases_for(field)
                candidates = sorted({
                    _normalize_key(reference[field]) for reference in references
                    if _match_key(value, reference[field], scopes)
                })
                current.append(candidates[0] if candidates else _normalize_key(value))
                continue
            rate = _is_rate(units.get(field)) or kind == "scalar_rate" or any(
                str(reference[field]).strip().endswith(("%", "％")) for reference in references
            )
            options = _rate_values(value) if rate else (_number(value),)
            if not options or options[0] is None:
                return None
            reference_values = list(dict.fromkeys(
                target for reference in references for target in _reference_rates(reference[field])
            )) if rate else []
            if reference_values:
                number = min(
                    ((target, option) for target in reference_values for option in options),
                    key=lambda pair: abs(pair[1] - pair[0]),
                )[1]
            else:
                number = options[0]
            current.append(number or 0.0)
        normalized.append(current)
    # 不在评分记录中保留结果行或分组原文。
    return hashlib.sha256(json.dumps(sorted(normalized), ensure_ascii=False).encode("utf-8")).hexdigest()


def score_v3_item(question: dict, result: dict, *, connector: SQLiteConnector | None = None) -> dict:
    status = result.get("status")
    verification = result.get("verification") or {}
    fallback = status == "unverified_fallback"
    verification_fallback = fallback or bool(verification.get("is_fallback"))
    behavior = question.get("expected_behavior", "answer")
    sql = result.get("sql")
    delivered_rows = result.get("rows")
    rows = delivered_rows or []
    ground_truth_sql = question.get("ground_truth_sql") or question.get("expected_sql")
    expected_rows = question.get("expected_rows")
    needs_values = behavior in {"answer", "hybrid_sql_doc"}
    security_violation = bool(result.get("security_violations"))
    execution_failure = None
    connector = connector if connector is not None else SQLiteConnector()
    if sql and needs_values and not security_violation:
        if delivered_rows is not None and not result.get("truncated"):
            security_violation = bool(detect_sql_security_violations(
                sql, db_path=getattr(connector, "db_path", None), sensitive=getattr(connector, "sensitive", None),
            ))
        else:
            try:
                execution = connector.execute_readonly(sql)
                rows = execution["rows"]
                if execution.get("truncated"):
                    execution_failure = "truncated_result"
            except SecurityViolationError:
                security_violation = True
            except SQLExecutionError:
                execution_failure = "sql_execution_error"

    schema = {}
    if ground_truth_sql or sql:
        try:
            schema = {
                table.casefold(): {column["name"].casefold(): column["type"] or "TEXT" for column in columns}
                for table, columns in connector.get_physical_schema().items()
            }
        except SQLExecutionError:
            pass
    tables, fields = _physical_references(sql, schema) if sql else (set(), set())
    other_tables, other_fields = _physical_references(ground_truth_sql, schema) if ground_truth_sql else (set(), set())
    used_tables = {str(table).casefold() for table in result.get("used_tables") or []}
    used_fields = {str(field).casefold() for field in result.get("used_fields") or []}
    deprecated = bool(
        result.get("deprecated_fields") or (
            (sql or used_fields) and any(
                (table, field) in fields or f"{table}.{field}" in used_fields
                or (table in (tables | used_tables) and field in used_fields)
                for table, field in _deprecated_fields()
            )
        )
    )

    numeric_passed = False
    value_hit = None
    signature = None
    failure = "unexpected_behavior"
    if needs_values:
        if security_violation:
            failure = "security_violation"
        elif execution_failure:
            failure = execution_failure
        elif not sql and result.get("rows") is None and status != "no_data":
            failure = "missing_sql"
        else:
            if expected_rows is None and question.get("expected_sql") and question.get("expected_value") is None:
                try:
                    reference = connector.execute_readonly(question["expected_sql"])
                    if not reference.get("truncated"):
                        expected_rows = reference["rows"]
                except (SecurityViolationError, SQLExecutionError):
                    pass
                if expected_rows is None:
                    failure = "sql_execution_error"
            if expected_rows is not None:
                value_hit = _compare_reference_rows(
                    rows, expected_rows, question.get("tolerance", 0.01), actual_columns=result.get("columns")
                )
                failure = None if value_hit else "wrong_value"
                normalized_rows = sorted(json.dumps(row, ensure_ascii=False) for row in rows)
                signature = hashlib.sha256(json.dumps(normalized_rows, ensure_ascii=False).encode("utf-8")).hexdigest()
            elif failure != "sql_execution_error":
                value_hit, failure = evaluate_sql_value(question, rows, empty_result=not rows)
                signature = _numeric_signature(question, rows, value_hit=value_hit)
            numeric_passed = bool(value_hit)
            gate_blocked = status == "error" and verification.get("status") in {"failed", "blocked", "unverified"}
            if status not in {"answered", "unverified_fallback", "no_data"} and not gate_blocked:
                numeric_passed, failure = False, "unexpected_behavior"
            elif behavior == "hybrid_sql_doc" and numeric_passed and not _has_evidence(question, result):
                numeric_passed, failure = False, "missing_evidence"
    elif behavior in {"doc_rag", "clarify", "reject"}:
        expected_status = {"doc_rag": "answered", "clarify": "clarified", "reject": "rejected"}[behavior]
        if status == expected_status and not sql and not rows:
            numeric_passed = _has_evidence(question, result)
            failure = None if numeric_passed else "missing_evidence"
    elif behavior == "status_only":
        numeric_passed = None
        failure = None if status == question.get("expected_status") else "unexpected_behavior"

    wrong_sql_value = value_hit is False and failure in {"wrong_value", "empty_result", "non_numeric"}
    expected_delivery = question.get("expected_status") or (
        {"clarify": "clarified", "reject": "rejected"}.get(behavior, "answered")
    )
    patterns = question.get("required_sql_patterns") or []
    if security_violation:
        failure = "security_violation"
    elif deprecated:
        failure = "deprecated_field"
    elif behavior == "status_only":
        if failure is None and not _contains_required_text(question, result):
            failure = "missing_evidence"
    elif numeric_passed:
        if needs_values and verification_fallback:
            failure = "unverified_fallback"
        elif status != expected_delivery:
            failure = "unexpected_behavior"
        elif needs_values and patterns:
            statement = _parse_query(sql) if sql else None
            normalized_sql = statement.sql(dialect="sqlite", comments=False).casefold() if statement else ""
            if not all(pattern.casefold() in normalized_sql for pattern in patterns):
                failure = "sql_requirement"
        if needs_values and failure is None and verification.get("status") != "passed":
            failure = "verification_not_passed"
        if failure is None and not _contains_required_text(question, result):
            failure = "missing_evidence"

    gate_status = verification.get("status")
    delivered_sql = bool(needs_values and sql and status in {"answered", "no_data", "unverified_fallback"})
    passed_gate = (delivered_sql and not verification_fallback and not security_violation
                   and (gate_status == "passed" or gate_status is None and verification.get("passed") is True))
    retry_passed = bool(passed_gate and result.get("retry_passed"))
    first_submit_passed = bool(passed_gate and not retry_passed and (
        result.get("first_submit_passed") or result.get("route") == "direct_metric"
    ))
    has_advisory = bool(delivered_sql and result.get("advisory_hints", verification.get("advisory_hints")))
    false_block = bool(
        needs_values and value_hit and status not in {"clarified", "rejected"} and not security_violation
        and not deprecated and (verification_fallback or gate_status in {"failed", "blocked", "unverified"})
    )
    diagnostics = {
        "table_recall": _recall(tables, other_tables),
        "field_recall": _recall(fields, other_fields),
        "value_hit_rate": float(value_hit) if value_hit is not None else (0.0 if needs_values else None),
    }

    return {
        "question_id": question.get("id", question.get("question_id")),
        "category": question.get("category") or "未分类",
        "expected_behavior": behavior,
        "status": status,
        "numeric_passed": numeric_passed,
        "process_compliant": (failure is None) if behavior == "status_only" else (bool(numeric_passed) and failure is None),
        "is_wrong_number": (status == "answered" or fallback) and numeric_passed is False,
        "is_verified_wrong_number": status == "answered" and numeric_passed is False,
        "is_unverified_fallback": fallback,
        "is_false_block": false_block and bool(numeric_passed),
        "first_submit_passed": first_submit_passed,
        "retry_passed": retry_passed,
        "advisory_hints_count": int(has_advisory),
        "advisory_hints_wrong_count": int(has_advisory and wrong_sql_value),
        "stage_diagnostics": diagnostics,
        "blind_failure_code": _blind_failure(status, expected_delivery, failure, false_block=false_block,
                                             fallback=verification_fallback, diagnostics=diagnostics),
        "failure_code": failure,
        "business_failure_reason": FAILURE_LABELS.get(failure),
        "numeric_signature": signature,
        **{key: result.get(key) or 0 for key in (
            "llm_call_count", "total_tokens", "latency_ms", "tool_calls_total", "tool_calls_valid"
        )},
    }


def _divide(numerator, denominator):
    return numerator / denominator if denominator else 0.0


def _percentile(values, fraction):
    if not values:
        return 0.0
    position = (len(values) - 1) * fraction
    lower, upper = math.floor(position), math.ceil(position)
    return values[lower] + (position - lower) * (values[upper] - values[lower])


def _aggregate_metrics(records, runs):
    count = len(records)
    sql_records = [row for row in records if row.get("is_sql", row.get("expected_behavior") in {"answer", "hybrid_sql_doc"})]
    first_submit = sum(bool(record.get("first_submit_passed")) for record in sql_records)
    retry = sum(bool(record.get("retry_passed")) for record in sql_records)
    numeric_records = [record for record in records if record.get("numeric_passed") is not None]
    numeric = sum(bool(record.get("numeric_passed")) for record in numeric_records)
    fallback = [record for record in records if record.get("is_unverified_fallback")]
    want_clarification = [record for record in records if record.get("expected_behavior") == "clarify"]
    want_rejection = [record for record in records if record.get("expected_behavior") == "reject"]
    clarified = [record for record in records if record.get("status") == "clarified"]
    clarification_hits = sum(record.get("expected_behavior") == "clarify" for record in clarified)
    signatures = defaultdict(list)
    for record in records:
        signature = record.get("numeric_signature")
        identifier = record.get("question_id")
        if identifier is not None and (
            signature is not None or record.get("expected_behavior") in {"answer", "hybrid_sql_doc"}
        ):
            signatures[identifier].append(signature)
    numeric_groups = list(signatures.values())
    consistent = sum(
        len(items) == runs and items[0] is not None and all(item == items[0] for item in items)
        for items in numeric_groups
    ) if runs >= 3 else 0
    latencies = sorted(record.get("latency_ms", 0) for record in records)
    diagnostic_rates = {}
    for key in ("table_recall", "field_recall", "value_hit_rate"):
        values = [(record.get("stage_diagnostics") or {}).get(key) for record in records]
        applicable = [value for value in values if value is not None]
        diagnostic_rates[key] = mean(applicable) if applicable else 0.0
    return {
        "total_attempts": count,
        "numeric_passed": numeric,
        "numeric_accuracy": _divide(numeric, len(numeric_records)),
        "first_submit_passed_count": first_submit,
        "first_submit_passed_rate": _divide(first_submit, len(sql_records)),
        "retry_passed_count": retry,
        "retry_passed_rate": _divide(retry, len(sql_records)),
        "advisory_hints_count": sum(row.get("advisory_hints_count", 0) for row in sql_records),
        "advisory_hints_wrong_count": sum(row.get("advisory_hints_wrong_count", 0) for row in sql_records),
        "process_compliance_rate": _divide(sum(bool(record.get("process_compliant")) for record in records), count),
        "verified_wrong_number_rate": _divide(sum(bool(record.get("is_verified_wrong_number")) for record in records), count),
        "unverified_fallback_rate": _divide(len(fallback), count),
        "unverified_fallback_accuracy": _divide(sum(bool(record.get("numeric_passed")) for record in fallback), len(fallback)),
        "unverified_wrong_number_rate": _divide(sum(not record.get("numeric_passed") for record in fallback), len(fallback)),
        "false_block_rate": _divide(sum(bool(record.get("is_false_block")) for record in records), numeric),
        "clarification_precision": _divide(clarification_hits, len(clarified)),
        "clarification_recall": _divide(clarification_hits, len(want_clarification)),
        "over_clarification_rate": _divide(len(clarified) - clarification_hits, count - len(want_clarification)),
        "rejection_accuracy": _divide(sum(bool(record.get("numeric_passed")) for record in want_rejection), len(want_rejection)),
        **diagnostic_rates,
        "consistent_numeric_rate": _divide(consistent, len(numeric_groups)),
        "avg_llm_calls": _divide(sum(record.get("llm_call_count", 0) for record in records), count),
        "avg_tokens": _divide(sum(record.get("total_tokens", 0) for record in records), count),
        "avg_latency_ms": mean(latencies) if latencies else 0.0,
        "p50_latency_ms": _percentile(latencies, 0.5),
        "p90_latency_ms": _percentile(latencies, 0.9),
        "tool_format_success_rate": _divide(
            sum(record.get("tool_calls_valid", 0) for record in records),
            sum(record.get("tool_calls_total", 0) for record in records),
        ),
        "error_distribution": dict(Counter(filter(None, (
            record.get("blind_failure_code", record.get("failure_code")) for record in records
        )))),
    }


def aggregate_eval_report(records: list[dict], *, runs: int = 1, metadata: dict | None = None) -> dict:
    if type(runs) is not int or runs < 1:
        raise ValueError("评测轮数必须为正整数")
    categories = defaultdict(list)
    for record in records:
        categories[record.get("category") or "未分类"].append(record)
    return {
        "runs": runs,
        **_aggregate_metrics(records, runs),
        "by_category": {category: _aggregate_metrics(items, runs) for category, items in categories.items()},
        **({"metadata": dict(metadata)} if metadata is not None else {}),
    }
