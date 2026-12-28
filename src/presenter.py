"""把查询结果、目录口径和执行轨迹整理为统一响应。"""
from __future__ import annotations

import json
import math
import re
from datetime import date, timedelta

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

if __package__ == "src":
    from .attribution_engine import PARTIAL_EVIDENCE_BADGE
    from .chart_recommender import build_caliber_card, recommend_chart
    from .intake_router import checklist_verification_notices
    from .catalog.store import CatalogStore, _text
    from .engine.direct_compiler import _enum_code
    from .project_paths import DEFAULT_AS_OF
    from .security_policy import SQLExecutionError
    from .verifier import _SQLAnalysis, _uses_aggregate
else:
    from attribution_engine import PARTIAL_EVIDENCE_BADGE
    from chart_recommender import build_caliber_card, recommend_chart
    from intake_router import checklist_verification_notices
    from catalog.store import CatalogStore, _text
    from engine.direct_compiler import _enum_code
    from project_paths import DEFAULT_AS_OF
    from security_policy import SQLExecutionError
    from verifier import _SQLAnalysis, _uses_aggregate


_GRAIN_LABEL = {"month": "月份", "quarter": "季度", "year": "年份"}
_CALC_LABEL = {"mom": "环比", "yoy": "同比", "share": "占比", "ratio": "比值", "diff": "差值"}
_HAN = re.compile(r"[\u3400-\u9fff]")


def _field(catalog, reference):
    table, _, column = (reference or "").rpartition(".")
    return catalog.get_field(table, column) if table else None


def _clarification_options(clarification, catalog):
    if not clarification:
        return clarification
    groups = []
    for ambiguity in clarification.get("ambiguities") or ():
        if ambiguity.get("ambiguity_type") != "time_field_conflict":
            groups.append(ambiguity)
            continue
        candidates = []
        for candidate in ambiguity.get("candidates") or ():
            field = _field(catalog, candidate.get("field")) or {}
            name = field.get("name") or field.get("business_name") or candidate.get("label")
            description = candidate.get("description") or field.get("description")
            aliases = list(dict.fromkeys(alias for alias in field.get("time_aliases") or ()
                                         if alias and alias not in {name, field.get("business_name")}))
            details = [description] if description and description != name else []
            if aliases:
                details.append(f"常用称呼：{'、'.join(aliases)}")
            if name and (description or aliases):
                candidate = {**candidate, "label": f"{name}（{'；'.join(details)}）" if details else name}
                candidate.pop("description", None)
            candidates.append(candidate)
        groups.append({**ambiguity, "candidates": candidates})
    if groups == clarification.get("ambiguities"):
        return clarification
    options = [item for group in groups for item in group.get("candidates") or () if item.get("label")]
    heading = clarification["answer_text"].partition("\n")[0]
    answer = "\n".join([heading, *(f"{index}. {item['label']}" for index, item in enumerate(options, 1))])
    return {**clarification, "ambiguities": groups, "options": options, "answer_text": answer}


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
    if isinstance(value, float) and not math.isfinite(value):
        return "非有限数值"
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


def build_query_conditions_summary(checklist, catalog) -> str | None:
    if not checklist or checklist.get("intent") in {"reject", "clarify_needed", "policy_qa"}:
        return None
    metric_names = {}
    for item in checklist.get("metrics") or ():
        card = catalog.get_metric(item.get("metric_id")) or {}
        name = card.get("name") or item.get("raw_text")
        metric_names.update((key, name) for key in (item.get("id"), item.get("metric_id")) if key and name)

    def qualified_label(item, label):
        names = list(dict.fromkeys(metric_names[key] for key in item.get("applies_to_metrics") or () if key in metric_names))
        return f"{'、'.join(names)}：{label}" if names else label

    def dates(item):
        mode = item.get("time_mode")
        start, end = _date(item.get("start")), _date(item.get("end_exclusive"))
        if mode == "as_of_snapshot":
            period = f"截至观测日（{item.get('as_of') or DEFAULT_AS_OF}）"
        elif end:
            last_day = end - timedelta(days=1)
            period = f"{start} 至 {last_day}" if start else f"截至 {last_day}"
        else:
            period = f"自 {start} 起" if start else item.get("raw_text") or "待确认"
        field = _field(catalog, item.get("time_event")) or {}
        label = field.get("business_name")
        return qualified_label(item, f"{period}（{label}）" if label else period)

    def filter_label(item, target=None):
        ref = item.get("field") or ""
        if ref and "." not in ref and target:
            ref = f"{target}.{ref}"
        field = _field(catalog, ref) or {}
        label = field.get("business_name")
        operator = item.get("operator")
        if not label or not operator:
            return item.get("raw_text") or label or "待确认"
        if operator in {"is_null", "is_not_null"}:
            return f"{label}{'为空' if operator == 'is_null' else '不为空'}"
        table, _, column = ref.rpartition(".")
        enum_info = catalog.get_enum_and_cleaning(table, column)
        value = item.get("value")
        values = value if isinstance(value, (list, tuple)) else [value]

        def display(value):
            code = _enum_code(value, enum_info)
            enum = enum_info["enums"].get(str(code), {})
            return enum.get("label") or (str(value) if value is not None else "空")

        operator = {"in": "属于", "not_in": "不属于", "!=": "≠", ">=": "≥", "<=": "≤"}.get(operator, operator)
        return qualified_label(item, f"{label}{operator}{'、'.join(map(display, values))}")

    clauses = []
    for key, heading, formatter in (("time_conditions", "时间", dates), ("filters", "筛选", filter_label)):
        entries = [formatter(item) for item in checklist.get(key) or ()]
        if entries:
            clauses.append(f"{heading} {'、'.join(entries)}")
    groups = []
    for item in checklist.get("group_by") or ():
        field = _field(catalog, item.get("field")) or {}
        grain = _GRAIN_LABEL.get(item.get("grain"))
        label = field.get("business_name")
        if grain and label and field.get("time_grain") != item["grain"]:
            label += f"（按{grain}）"
        groups.append(qualified_label(item, label or grain or item.get("raw_text") or "待确认"))
    clauses.append("分组 " + ("、".join(groups) if groups else "无"))
    for item in checklist.get("exists_conditions") or ():
        target = item.get("target_table")
        table = catalog.get_table(target) or {}
        parts = [filter_label(condition, target) for condition in item.get("filters") or ()]
        parts.extend(dates(condition) for condition in item.get("time_conditions") or ())
        relation = {"after_main": "晚于主事件", "before_main": "早于主事件", "during_main": "与主事件同周期"}
        if item.get("temporal_relation") in relation:
            parts.append(relation[item["temporal_relation"]])
        raw = item.get("raw_text")
        if raw and not parts:
            label = raw
        else:
            label = ("不存在" if item.get("negated") else "存在") + (table.get("name") or raw or "关联记录")
            if parts:
                label += f"（{'、'.join(parts)}）"
        clauses.append(f"存在性条件 {qualified_label(item, label)}")
    for key, heading in (("aggregate_conditions", "聚合条件"), ("derived_calcs", "派生计算")):
        labels = [item.get("raw_text") or _CALC_LABEL.get(item.get("calc_type")) or item.get("agg_expr")
                  for item in checklist.get(key) or ()]
        if any(labels):
            clauses.append(f"{heading} {'、'.join(filter(None, labels))}")
    if sort := checklist.get("sort_limit"):
        limit, direction = sort.get("limit"), str(sort.get("order") or "").lower()
        label = f"前{limit}名" if limit is not None else sort.get("raw_text")
        order = {"asc": "升序", "desc": "降序"}.get(direction)
        key = sort.get("by")
        by = None
        if isinstance(key, str):
            by = metric_names.get(key) or (_field(catalog, key) or {}).get("business_name")
        if order or by:
            detail = " ".join(filter(None, [by, order]))
            label = f"{label}（{detail}）" if label else detail
        if label:
            clauses.append(f"排序 {label}")
    return "本次查询条件：" + "；".join(clauses)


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


def present_result(query_state: dict, catalog: CatalogStore, *, as_of: str = DEFAULT_AS_OF, recorder=None) -> dict:
    catalog.reload_if_changed()
    checklist = query_state.get("checklist") or {}
    execution = query_state.get("execution_result") or {}
    verification = dict(query_state.get("verification") or {})
    sql = query_state.get("sql")
    status = query_state.get("status", "error")
    attribution = query_state.get("attribution_report")
    partial_evidence = bool(status == "answered" and attribution and attribution.get("unverified_evidence_ids"))
    checked_notices = verification.get("checklist_notices")
    if sql and checked_notices is not None and (verification.get("passed") or verification.get("level") == "unverified"):
        notices = checked_notices
    else:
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
                                  else "partial_evidence" if partial_evidence and verification.get("passed")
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
    clarification = _clarification_options(query_state.get("clarification"), catalog)
    if clarification:
        answer = clarification["answer_text"]
    if attribution:
        periods = attribution["baseline_vs_target_period"]
        target = periods["target"]
        findings = []
        for item in attribution.get("key_findings") or []:
            title = item.get("title") or "归因发现"
            findings.append(f"**{title}**  " + " ".join(filter(None, (
                item.get("conclusion"), item.get("contribution_summary"),
            ))))
        funnel = attribution.get("funnel_conversion_table") or {}
        drag = [
            f"{label}为「{stage['stage_label']}」，对整体转化率的影响为 {stage['rate_effect'] * 100:+.4g} 个百分点。"
            for key, label in (("top_drag_stage", "最大拖累环节"), ("secondary_drag_stage", "次要拖累环节"))
            if (stage := funnel.get(key))
        ]
        answer = "\n\n".join(filter(None, [
            f"{PARTIAL_EVIDENCE_BADGE}。报告引用了仅通过可执行性检查的试跑结果。"
            if partial_evidence and not fallback else None,
            f"目标期为 {target['start']} 至 {target['end_exclusive']}（不含结束日）。{periods['baseline_notice']}",
            attribution.get("summary"), funnel.get("notice"), *drag, *findings, attribution.get("limitations"), answer,
        ]))
    if empty_message:
        explanation = query_state.get("policy_answer") or ""
        answer = "\n\n".join(part for part in (empty_message, explanation) if part)
    elif not answer and verification.get("empty_data_message"):
        answer = verification["empty_data_message"]
    elif not answer and sql:
        answer = "查询已完成，结果如下。"
    badge = ("答案未核实" if fallback else "安全拦截" if status == "rejected" else
             "待确认" if status == "clarified" else PARTIAL_EVIDENCE_BADGE if verification.get("status") == "partial_evidence"
             else "已核实" if verification.get("status") == "passed" and (sql or attribution) else None)
    unverified_reason = query_state.get("unverified_reason")
    summary = build_query_conditions_summary(checklist, catalog) if sql and status != "rejected" else None
    notes = list(dict.fromkeys(checklist.get("chosen_caliber_notes") or ()))
    caliber = "；".join(notes) + "。" if notes else None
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
    response = {
        "attribution_report": attribution,
        "status": status, "verification_badge": badge, "unverified_reason": unverified_reason,
        "answer_text": answer, "sql": sql, "columns": columns, "raw_columns": columns,
        "query_conditions_summary": summary, "chosen_caliber_notice": caliber,
        "display_columns": [label for label, _ in meta], "rows": rows, "formatted_rows": formatted,
        "truncated": bool(execution.get("truncated")),
        "data_cutoff_notice": notice, "metric_summary": metrics, "citations": citations,
        "policy_citations": documents, "used_tables": used_tables, "used_fields": used_fields,
        "checklist": checklist, "route": query_state.get("route"), "route_reason": query_state.get("route_reason"),
        "verification": verification, "tool_trace": query_state.get("tool_trace") or [],
        "trace_steps": query_state.get("trace_steps") or [], "clarification": clarification,
        "rejection": query_state.get("rejection"), "llm_call_count": query_state.get("llm_call_count", 0),
        "total_tokens": query_state.get("total_tokens", 0), "token_usage": query_state.get("token_usage") or {},
        "tool_calls_total": query_state.get("tool_calls_total", 0), "tool_calls_valid": query_state.get("tool_calls_valid", 0),
        "latency_ms": query_state.get("latency_ms", 0), "catalog_revision": _catalog_revision(catalog),
        "shadow_comparison": query_state.get("shadow_comparison"),
        "verified_qa_cache_disabled": partial_evidence or query_state.get("verified_qa_cache_disabled", False),
        "verified_qa_references": query_state.get("verified_qa_references") or [],
        "chart_spec": None, "caliber_card": None,
    }
    if recorder:
        recorder.finish_step(recorder.last_seq(), output_summary=badge or "已整理回答")
    if sql and not attribution and query_state.get("route") not in {"policy_qa", "attribution_loop"} and (
        status in {"answered", "no_data", "unverified_fallback"}
    ):
        if recorder:
            recorder.link(recorder.last_seq(), "chart")
            chart_step = recorder.start_step("chart", input_summary=f"查数结果 {len(rows)} 行 × {len(columns)} 列（核对标记：{badge or '未标记'}）")
        chart_rows = [] if status == "no_data" else rows
        spec = recommend_chart(checklist, columns, chart_rows, catalog, verification_badge=badge,
                               value_units=dict(zip(columns, (unit for _, unit in meta))))
        response.update(chart_spec=spec, caliber_card=build_caliber_card(checklist, used_tables, catalog, as_of=as_of))
        if recorder:
            recorder.finish_step(chart_step, output_summary=spec.get("unverified_chart_warning") or "已推荐展示方式",
                                 raw_output={"图表规格": spec, "口径卡": response["caliber_card"]})
    # JSON 接口以空值表示不可用数值，显示列保留中文说明。
    if any(isinstance(value, float) and not math.isfinite(value) for row in rows for value in row):
        response["rows"] = [[None if isinstance(value, float) and not math.isfinite(value) else value
                            for value in row] for row in rows]
    return response
