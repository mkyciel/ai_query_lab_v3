"""把查询结果、目录口径和执行轨迹整理为统一响应。"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

if __package__ == "src":
    from .intake_router import checklist_verification_notices
    from .catalog.store import CatalogStore, _text
    from .project_paths import DEFAULT_AS_OF
    from .security_policy import SQLExecutionError
    from .verifier import _SQLAnalysis, _uses_aggregate
else:
    from intake_router import checklist_verification_notices
    from catalog.store import CatalogStore, _text
    from project_paths import DEFAULT_AS_OF
    from security_policy import SQLExecutionError
    from verifier import _SQLAnalysis, _uses_aggregate


_GRAIN_LABEL = {"month": "月份", "quarter": "季度", "year": "年份"}
_CALC_LABEL = {"mom": "环比", "yoy": "同比", "share": "占比", "ratio": "比值", "diff": "差值"}
_HAN = re.compile(r"[\u3400-\u9fff]")


def _field(catalog, reference):
    table, _, column = (reference or "").rpartition(".")
    return catalog.get_field(table, column) if table else None


def _metric_summary(checklist, catalog):
    result = []
    for item in checklist.get("metrics", ()):
        metric = catalog.get_metric(item.get("metric_id"))
        if metric:
            result.append({key: metric[key] for key in ("metric_id", "name", "unit", "business_definition",
                                                        "calculation_notes", "default_time_field") if key in metric})
        else:
            result.append({"metric_id": None, "name": item.get("raw_text") or "查询数值"})
    return result


def _projections(sql, columns, catalog):
    if not sql or not columns:
        return []
    try:
        analysis = _SQLAnalysis(sqlglot.parse_one(sql, read="sqlite"), catalog)
        if not analysis.scopes or len(analysis.tree.selects) != len(columns):
            return []
    except (SqlglotError, TypeError, AttributeError):
        return []
    scope = analysis.scopes[-1]
    return [(_projection_field(analysis, scope, projection), projection,
             projection.find(exp.AggFunc) is not None or _uses_aggregate(analysis, scope, projection))
            for projection in analysis.tree.selects]


def _projection_field(analysis, scope, projection):
    refs = analysis.refs(scope, projection)
    if len(refs) == 1:
        return ".".join(next(iter(refs)))
    return None


def _column_meta(columns, checklist, metrics, catalog, sql, route, used_tables):
    groups = checklist.get("group_by", ())
    calculations = checklist.get("derived_calcs", ())
    projections = _projections(sql, columns, catalog)
    meta = []
    metric_index = 0
    calc_index = 0
    for index, name in enumerate(columns):
        ref, projection, aggregate = projections[index] if projections else (None, None, False)
        column = _field(catalog, ref)
        if column is None:
            matches = [field for table in used_tables if (field := catalog.get_field(table, str(name)))]
            column = matches[0] if len(matches) == 1 else None
        normalized = _text(name)
        group = next((item for item in groups if item.get("field") and item["field"] == ref and not aggregate), None)
        if group is None and index < len(groups) and (route == "direct_metric" or not aggregate):
            group = groups[index]
        if group:
            field = _field(catalog, group.get("field")) or column or {}
            label = _GRAIN_LABEL.get(group.get("grain")) or field.get("business_name") or group.get("raw_text")
            meta.append((label or "分组维度", field.get("unit_or_enum", "")))
            continue
        metric = next((item for item in metrics if normalized in {
            _text(item.get("metric_id") or ""), _text(item.get("name") or ""),
        }), None)
        # 默认编译器与模型聚合的测量列按清单顺序对应，原始字段输出优先保留字段名称。
        plain_field = not aggregate and column and projection and isinstance(projection.unalias(), exp.Column)
        if metric is None and metric_index < len(metrics) and (not plain_field or normalized == "val"):
            metric = metrics[metric_index]
        if metric:
            metric_index += 1
            meta.append((metric["name"], metric.get("unit", "")))
            continue
        if calculations and calc_index < len(calculations) and not plain_field:
            calculation = calculations[calc_index]
            calc_index += 1
            kind = calculation.get("calc_type")
            meta.append((_CALC_LABEL.get(kind) or "对比值", "%" if kind in {"mom", "yoy", "share", "ratio"} else ""))
            continue
        if column:
            meta.append((column.get("business_name") or f"结果列 {index + 1}", column.get("unit_or_enum", "")))
        elif projection and projection.find(exp.Count):
            meta.append(("数量", "笔"))
        else:
            meta.append((str(name) if _HAN.search(str(name)) else f"结果列 {index + 1}", ""))
    return meta


def _format(value, unit):
    if value is None:
        return "—"
    if type(value) not in (float, int):
        return str(value)
    if "百分数" in unit:
        return f"{value:.2f}%"
    if "%" in unit or "小数比例" in unit or unit == "比例":
        return f"{value:.2%}"
    if any(name in unit for name in ("元", "人民币")):
        return f"{value:,.2f}"
    if unit in {"笔", "人", "件", "张", "期", "次", "条", "个"}:
        return f"{value:,.0f}"
    return str(value)


def _date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _cutoff(checklist, catalog, used_tables, as_of, execution, verification):
    if not execution or not used_tables or not checklist.get("time_conditions"):
        return None, None
    try:
        latest = catalog.get_table_max_dates(as_of)
    except SQLExecutionError:
        return None, None
    cutoffs, starts_after_latest = [], []
    for condition in checklist["time_conditions"]:
        time_table = (condition.get("time_event") or "").rpartition(".")[0]
        dated_tables = [time_table] if time_table in used_tables else used_tables
        dates = [day for table in dated_tables if (day := _date(latest.get(table)))]
        day = min(dates, default=None)
        end, start = _date(condition.get("end_exclusive")), _date(condition.get("start"))
        if not day or not end:
            continue
        if end > day + timedelta(days=1):
            cutoffs.append(day)
        starts_after_latest.append(bool(start and start > day))
    if not cutoffs:
        return None, None
    day = min(cutoffs)
    notice = f"数据截至 {day.isoformat()}"
    rows = execution.get("rows")
    empty = verification.get("is_empty_no_data") or not rows or (
        len(rows) == 1 and all(value is None or value == 0 for value in rows[0])
    )
    if empty and starts_after_latest and all(starts_after_latest):
        return notice, f"该周期暂无数据，最新数据到 {day.year}年{day.month}月{day.day}日"
    return notice, None


def _catalog_revision(catalog):
    fallback = catalog._data["entities"].get("revision", 0)
    try:
        history = (catalog.catalog_dir / "revisions" / "changelog.jsonl").read_bytes()
    except FileNotFoundError:
        return fallback
    try:
        revisions = [json.loads(line)["revision"] for line in history.splitlines() if line.strip()]
        if any(type(revision) is not int for revision in revisions):
            raise ValueError("版本号必须是整数")
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError(f"版本变更日志 changelog.jsonl 无法解析（{error}）") from error
    return max(revisions, default=fallback)


def present_result(query_state: dict, catalog: CatalogStore, *, as_of: str = DEFAULT_AS_OF) -> dict:
    catalog.reload_if_changed()
    checklist = query_state.get("checklist") or {}
    execution = query_state.get("execution_result") or {}
    verification = dict(query_state.get("verification") or {})
    sql = query_state.get("sql")
    status = query_state.get("status", "error")
    notices = checklist_verification_notices(checklist) if sql or status == "error" else []
    if notices and status in {"answered", "no_data"}:
        status = "unverified_fallback"
        verification.update(level="unverified", passed=False)
    fallback = status == "unverified_fallback"
    if not sql and verification.get("level") != "security_blocked" and (
        status in {"clarified", "rejected"} or query_state.get("route") == "policy_qa"
    ):
        verification = {"level": "passed", "passed": True, "status": "skipped", "issues": [], "notes": []}
    elif verification:
        verification["status"] = ("blocked" if verification.get("level") == "security_blocked"
                                  else "passed" if verification.get("passed") else "failed")
    if fallback:
        verification["is_fallback"] = True
        verification["status"] = "failed"
    used_tables = query_state.get("used_tables") or verification.get("used_tables") or []
    used_fields = query_state.get("used_fields") or ([] if fallback else verification.get("used_fields") or [])
    columns, rows = execution.get("columns", []), execution.get("rows", [])
    metrics = _metric_summary(checklist, catalog)
    meta = _column_meta(columns, checklist, metrics, catalog, sql, query_state.get("route"), used_tables)
    formatted = [[_format(value, meta[index][1] or "") if index < len(meta) else str(value)
                  for index, value in enumerate(row)] for row in rows]
    notice, empty_message = _cutoff(checklist, catalog, used_tables, as_of, execution, verification)
    answer = query_state.get("answer_text") or ""
    if empty_message:
        explanation = query_state.get("policy_answer") or ""
        answer = "\n\n".join(part for part in (empty_message, explanation) if part)
    elif not answer and verification.get("empty_data_message"):
        answer = verification["empty_data_message"]
    elif not answer and sql:
        answer = "查询已完成，结果如下。"
    badge = ("答案未核实" if fallback else "安全拦截" if status == "rejected" else
             "待确认" if status == "clarified" else "已核实" if verification.get("status") == "passed" and sql else None)
    unverified_reason = query_state.get("unverified_reason")
    if fallback:
        shown_reason = unverified_reason
        missing_notices = [notice for notice in notices if notice not in (shown_reason or "")]
        unverified_reason = " ".join(filter(None, [*missing_notices, shown_reason])) or None
        if answer.startswith("答案未核实"):
            answer = answer.removeprefix("答案未核实").lstrip("。\n ")
            if shown_reason and answer.startswith(shown_reason):
                answer = answer.removeprefix(shown_reason).strip()
        answer = "\n".join(part for part in ("答案未核实", unverified_reason, answer) if part)
    elif status == "error" and notices:
        answer = "\n".join([answer, *(notice for notice in notices if notice not in answer)]).strip()
    if execution.get("truncated"):
        answer += f"\n当前展示 {len(rows)} 行，查询结果已截断。"
    if isinstance(query_state.get("policy_citations"), list):
        documents = query_state["policy_citations"]
    else:
        documents = []
    citations = [*dict.fromkeys([*documents, *used_tables])]
    return {
        "status": status, "verification_badge": badge, "unverified_reason": unverified_reason,
        "answer_text": answer, "sql": sql, "columns": columns, "raw_columns": columns,
        "display_columns": [label for label, _ in meta], "rows": rows, "formatted_rows": formatted,
        "truncated": bool(execution.get("truncated")),
        "data_cutoff_notice": notice, "metric_summary": metrics, "citations": citations,
        "policy_citations": documents, "used_tables": used_tables, "used_fields": used_fields,
        "checklist": checklist, "route": query_state.get("route"), "route_reason": query_state.get("route_reason"),
        "verification": verification, "tool_trace": query_state.get("tool_trace") or [],
        "trace_steps": query_state.get("trace_steps") or [], "clarification": query_state.get("clarification"),
        "rejection": query_state.get("rejection"), "llm_call_count": query_state.get("llm_call_count", 0),
        "total_tokens": query_state.get("total_tokens", 0), "token_usage": query_state.get("token_usage") or {},
        "latency_ms": query_state.get("latency_ms", 0), "catalog_revision": _catalog_revision(catalog),
        "shadow_comparison": query_state.get("shadow_comparison"),
        "verified_qa_cache_disabled": query_state.get("verified_qa_cache_disabled", False),
    }
