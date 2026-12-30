"""把查询结果、目录口径和执行轨迹整理为统一响应。"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import walk_in_scope

if __package__ == "src":
    from .attribution_engine import PARTIAL_EVIDENCE_BADGE
    from .chart_recommender import _parse_delivered_sql, build_caliber_card, recommend_chart
    from .intake_router import checklist_verification_notices
    from .catalog.store import CatalogStore, _text
    from .engine.direct_compiler import _enum_code
    from .project_paths import DEFAULT_AS_OF
    from .security_policy import SQLExecutionError, sql_identifier
    from .verifier import (_SQLAnalysis, _conjuncts, _literal_value, _predicate, _set_branches, _shifted_time_expression,
                           _sqlite_time_literals, _time_grain, _uses_aggregate, _unwrap)
else:
    from attribution_engine import PARTIAL_EVIDENCE_BADGE
    from chart_recommender import _parse_delivered_sql, build_caliber_card, recommend_chart
    from intake_router import checklist_verification_notices
    from catalog.store import CatalogStore, _text
    from engine.direct_compiler import _enum_code
    from project_paths import DEFAULT_AS_OF
    from security_policy import SQLExecutionError, sql_identifier
    from verifier import (_SQLAnalysis, _conjuncts, _literal_value, _predicate, _set_branches, _shifted_time_expression,
                          _sqlite_time_literals, _time_grain, _uses_aggregate, _unwrap)


_GRAIN_LABEL = {"month": "月份", "quarter": "季度", "year": "年份"}
_CALC_LABEL = {"mom": "环比", "yoy": "同比", "share": "占比", "ratio": "比值", "diff": "差值"}
_HAN = re.compile(r"[\u3400-\u9fff]")
_ISO_MONTH = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")
_UNLISTED_CONDITIONS = "另有条件未列出，请查看 SQL"
_CLEANING_WRAPPERS = (exp.Lower, exp.Upper, exp.Trim, exp.Coalesce, exp.Nullif)
_NAME_LOOKUP_LIMIT = 500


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
    result = []
    for projection in analysis.tree.selects:
        expression = projection.unalias()
        _, origin = analysis.origin(scope, expression)
        result.append((_projection_field(analysis, scope, expression), origin,
                       expression.find(exp.AggFunc) is not None or _uses_aggregate(analysis, scope, expression)))
    return result


def _projection_field(analysis, scope, projection):
    refs = analysis.refs(scope, projection)
    if len(refs) == 1:
        return ".".join(next(iter(refs)))
    return None


def _column_meta(columns, checklist, metrics, catalog, projections, route, used_tables):
    groups = checklist.get("group_by", ())
    calculations = checklist.get("derived_calcs", ())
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
        if isinstance(projection, exp.Count) or isinstance(projection, exp.Filter) and isinstance(projection.this, exp.Count):
            meta.append(("数量", "笔"))
        elif column:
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


def _add_identifier_names(formatted, rows, projections, catalog, context):
    execute = getattr(catalog.db_connector, "execute_readonly", None)
    if not callable(execute) or not rows or not projections:
        return
    selected = {ref for ref, _, _ in projections if ref}
    by_column, batches = {}, {}
    total = 0
    for index, (ref, origin, aggregate) in enumerate(projections):
        if aggregate or not isinstance(origin, exp.Column) or not ref:
            continue
        lookup = catalog.identifier_name_lookup(*ref.rsplit(".", 1))
        if not lookup or f"{lookup[0]}.{lookup[2]}" in selected:
            continue
        by_column[index] = lookup
        identifiers = batches.setdefault(lookup, {})
        for row in rows:
            if index >= len(row):
                continue
            value = row[index]
            if type(value) in (str, int, float) and (not isinstance(value, float) or math.isfinite(value)):
                if value not in identifiers:
                    total += 1
                    if total > _NAME_LOOKUP_LIMIT:
                        return
                    identifiers[value] = None
    if not total:
        return

    statements, parameters, targets = [], [], []
    for lookup, identifiers in batches.items():
        if not identifiers:
            continue
        table, key, name = map(sql_identifier, lookup)
        values = ", ".join("(?)" for _ in identifiers)
        statements.append(f"SELECT {len(targets)}, ids.column1, dim.{name} FROM (VALUES {values}) AS ids "
                          f"JOIN {table} AS dim ON dim.{key} = ids.column1 GROUP BY ids.column1 HAVING COUNT(*) = 1")
        targets.append(lookup)
        parameters.extend(identifiers)
    try:
        result = execute(" UNION ALL ".join(statements), parameters, max_rows=total, timeout_seconds=1, context=context)
    except SQLExecutionError:
        return
    if result.get("truncated"):
        return
    names = {(targets[batch], identifier): name for batch, identifier, name in result.get("rows", ())
             if name is not None and str(name).strip()}
    for row, display in zip(rows, formatted):
        for index, lookup in by_column.items():
            if index < len(row) and type(value := row[index]) in (str, int, float):
                if (name := names.get((lookup, value))) is not None:
                    display[index] = f"{value}（{name}）"


def _date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _is_time_field(field):
    return field and (field.get("time_grain") or field.get("time_role") or field.get("semantic_role") == "time"
                      or str(field.get("type", "")).upper() in {"DATE", "DATETIME", "TIMESTAMP"})


def _iso_boundary(value):
    if not isinstance(value, str):
        return False
    day = _date(value)
    if day:
        return day.isoformat() == value
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return False
    return value[:10] == moment.date().isoformat() and value[10:11] in {" ", "T"}


def _time_boundary(value, grain):
    if not isinstance(value, str):
        return False
    if grain == "day":
        return _iso_boundary(value) and _date(value) is not None
    if grain == "month":
        return _ISO_MONTH.fullmatch(value) is not None
    return bool(_ISO_MONTH.fullmatch(value)) or _iso_boundary(value)


def _sql_literal(node):
    node = _unwrap(node)
    if isinstance(node, exp.Date) and list(node.iter_expressions()) == [node.this]:
        value = _literal_value(node.this)
        return value if (day := _date(value)) and day.isoformat() == value else None
    return _literal_value(node)


def _physical_ref(analysis, scope, node):
    if isinstance(node, exp.Column):
        sources = analysis._sources_for(scope, node, outer=False)
        if len(sources) == 1 and isinstance(sources[0], exp.Table):
            return sources[0].name.casefold(), node.name.casefold()
    return None


def _clean_origin(analysis, scope, node):
    scope, node = analysis.origin(scope, node)
    seen = set()
    while isinstance(node, (exp.Cast, *_CLEANING_WRAPPERS)) and id(node) not in seen:
        seen.add(id(node))
        if not isinstance(node, exp.Cast) and any(
            item is not node.this and not isinstance(_unwrap(item), exp.Null) and _sql_literal(item) is None
            for item in node.iter_expressions()
        ):
            break
        scope, node = analysis.origin(scope, node.this)
    return scope, node


def _group_time_grain(analysis, scope, origin):
    cooked = _sqlite_time_literals(analysis, scope, origin)
    grain = _time_grain(cooked)
    if not grain or _shifted_time_expression(analysis, scope, origin):
        return None
    for node in cooked.walk():
        if isinstance(node, (exp.Substring, exp.TimeToStr, exp.Date)):
            operand = _unwrap(node.this)
        elif isinstance(node, exp.Anonymous) and node.name.casefold() == "strftime" and len(node.expressions) >= 2:
            operand = _unwrap(node.expressions[1])
        else:
            continue
        while isinstance(operand, (exp.TsOrDsToTimestamp, exp.Date)) and list(operand.iter_expressions()) == [operand.this]:
            operand = _unwrap(operand.this)
        if not _physical_ref(analysis, *analysis.origin(scope, operand)):
            return None
    return grain


def _date_labels(bounds):
    labels = []
    operators = {"=": "等于", ">=": "不早于", ">": "晚于", "<=": "不晚于", "<": "早于"}
    for label, terms in bounds.values():
        lower = [(op, values[0]) for op, values in terms if op in {">", ">="}]
        upper = [(op, values[0]) for op, values in terms if op in {"<", "<="}]
        if len(lower) == len(upper) == 1 and len(terms) == 2:
            (start_op, start), (end_op, end) = lower[0], upper[0]
            labels.append(f"{start}（{'含' if start_op == '>=' else '不含'}）至 "
                          f"{end}（{'含' if end_op == '<=' else '不含'}）（{label}）")
            continue
        for op, values in terms:
            period = f"{values[0]} 至 {values[1]}（含两端）" if op == "between" else f"{operators[op]} {values[0]}"
            labels.append(f"{period}（{label}）")
    return labels


def _confirmed_caliber_labels(checklist, catalog):
    labels = []
    for section, key, lookup in (("metrics", "metric_id", catalog.get_metric),
                                 ("time_conditions", "time_event", lambda ref: _field(catalog, ref))):
        for item in checklist.get(section) or ():
            if item.get("user_confirmed") is True:
                metadata = lookup(item.get(key)) or {}
                label = item.get("confirmed_label") or metadata.get("business_name") or metadata.get("name")
                if label:
                    labels.append(label)
    return list(dict.fromkeys(labels))


def _query_source_scopes(analysis, outer):
    pending, seen = [outer], set()
    while pending:
        scope = pending.pop()
        if scope in seen:
            continue
        seen.add(scope)
        yield scope
        sources = (*analysis.sources[scope].values(), *_set_branches(scope))
        pending.extend(source for source in reversed(sources) if source in analysis.active_scopes)


def _exists_label(analysis, term):
    negated = isinstance(term, exp.Not)
    exists = _unwrap(term.this) if negated else term
    if not isinstance(exists, exp.Exists):
        return None
    select = _unwrap(exists.this)
    scope = analysis.scopes_by_expression.get(id(select))
    seen = []
    while scope is not None and scope not in seen:
        seen.append(scope)
        source = scope.expression.args.get("from_") or scope.expression.args.get("from")
        source = analysis.sources[scope].get(source.this.alias_or_name.casefold()) if source else None
        if isinstance(source, exp.Table):
            table = analysis.catalog.get_table(source.name.casefold()) or {}
            name = table.get("name")
            if name and _HAN.search(name):
                label = f"{'不' if negated else ''}存在关联记录：{name}"
                inner, complete = _exists_conditions(analysis, seen)
                return f"{label}（{'、'.join(inner)}）" if inner else label, complete
            break
        scope = source
    return None


def _exists_conditions(analysis, scopes):
    """子查询里除关联键以外的条件。"""
    bounds, filters, complete = {}, [], True
    for scope, clause in ((scope, scope.expression.args.get(name)) for scope in scopes for name in ("where", "having")):
        for term in _conjuncts(clause.this) if clause else ():
            sides = [_unwrap(side) for side in (term.args.get("this"), term.args.get("expression"))]
            if isinstance(term, exp.EQ) and all(isinstance(side, exp.Column) for side in sides):
                continue
            complete &= _describe_predicate(analysis, scope, term, bounds, filters)
    return [*_date_labels(bounds), *filters], complete


def _filter_label(catalog, ref, label, op, values):
    if op in {"is_null", "is_not_null"}:
        return f"{label}{'为空' if op == 'is_null' else '不为空'}"
    if op == "between":
        return f"{label}介于 {values[0]} 至 {values[1]}（含两端）"
    operator = {"in": "属于", "not_in": "不属于", "!=": "≠", ">=": "≥", "<=": "≤"}.get(op, op)
    info = catalog.get_enum_and_cleaning(*ref)
    shown = [info["enums"].get(str(_enum_code(value, info)), {}).get("label") or str(value)
             for value in values]
    return f"{label}{operator}{'、'.join(dict.fromkeys(shown))}"


def _aggregates_rows(expression):
    """窗口函数不减少行数，子查询里的聚合不影响当前层。"""
    return any(isinstance(node, exp.AggFunc) and not isinstance(node.find_ancestor(exp.Window, exp.Select), exp.Window)
               for node in walk_in_scope(expression))


def _result_group_scopes(analysis, outer):
    """决定最终结果粒度的分组层。外层已经汇总成一行时，里层分组不算结果分组。"""
    pending, seen, grouped = [outer], set(), []
    while pending:
        scope = pending.pop()
        if scope in seen:
            continue
        seen.add(scope)
        if scope.expression.args.get("group") is not None:
            grouped.append(scope)
        elif branches := _set_branches(scope):
            pending.extend(reversed(branches))
        elif not any(_aggregates_rows(item) for item in scope.expression.selects):
            pending.extend(source for source in reversed(tuple(analysis.sources[scope].values()))
                           if source in analysis.active_scopes)
    return grouped


def _describe_predicate(analysis, scope, term, bounds, filters):
    if exists := _exists_label(analysis, term):
        filters.append(exists[0])
        return exists[1]
    predicate = _predicate(term, literal=lambda node: _sql_literal(_sqlite_time_literals(analysis, scope, node)))
    if not predicate:
        return False
    subject, op, values = predicate
    origin_scope, origin = _clean_origin(analysis, scope, subject)
    ref = _physical_ref(analysis, origin_scope, origin)
    grain = None
    if ref is None:
        refs = analysis.refs(origin_scope, origin)
        if len(refs) != 1 or (grain := _group_time_grain(analysis, origin_scope, origin)) not in {"month", "day"}:
            return False
        ref = next(iter(refs))
    field = analysis.catalog.get_field(*ref) or {}
    label = field.get("business_name") or field.get("name")
    if not label:
        return False
    if _is_time_field(field) and op in {"=", ">=", ">", "<=", "<", "between"}:
        if grain == "month":
            label += "按月份"
        elif grain == "day":
            label += "按日"
        valid = all(_time_boundary(value, grain) for value in values)
        if valid:
            key = (scope, subject.sql(dialect="sqlite", normalize=True))
            bounds.setdefault(key, (label, []))[1].append((op, values))
        return valid
    if grain:
        return False
    filters.append(_filter_label(analysis.catalog, ref, label, op, values))
    return True


def _sql_query_clauses(sql, catalog):
    """从实际数据来源提取可展示的筛选条件与分组。"""
    statement = _parse_delivered_sql(sql)
    if statement is None:
        return {}, None, True
    try:
        analysis = _SQLAnalysis(statement, catalog)
    except (SqlglotError, RecursionError):
        return {}, None, True
    if not analysis.scopes:
        return {}, None, True
    outer = analysis.scopes[-1]
    scopes = list(_query_source_scopes(analysis, outer))
    has_date_filter = any(_is_time_field(catalog.get_field(*ref)) for scope, clause in analysis.conditions()
                          for ref in analysis.refs(scope, clause))
    bounds, filters, groups = {}, [], []
    # 存在性等子查询中的 CTE 条件不能作为主查询的筛选条件直接列出。
    unlisted = any(scope.is_cte and scope not in scopes and (scope.expression.args.get("where")
                   or scope.expression.args.get("having")) for scope in analysis.active_scopes)
    for scope in scopes:
        for clause_name in ("where", "having"):
            if clause := scope.expression.args.get(clause_name):
                if clause_name == "having":
                    has_date_filter |= any(_is_time_field(catalog.get_field(*ref)) for ref in analysis.refs(scope, clause))
                for term in _conjuncts(clause.this):
                    if not _describe_predicate(analysis, scope, term, bounds, filters):
                        unlisted = True
    grouped = _result_group_scopes(analysis, outer)
    for scope in grouped:
        for item in analysis.group_expressions(scope):
            origin_scope, origin = _clean_origin(analysis, scope, item)
            refs = analysis.refs(origin_scope, origin)
            if len(refs) != 1:
                continue
            field = catalog.get_field(*next(iter(refs))) or {}
            label = field.get("business_name") or field.get("name")
            if not label:
                continue
            if isinstance(origin, exp.Column):
                if not _physical_ref(analysis, origin_scope, origin):
                    continue
                grain = field.get("time_grain") if _is_time_field(field) else None
            elif not _is_time_field(field) or not (grain := _group_time_grain(analysis, origin_scope, origin)):
                continue
            grain_label = _GRAIN_LABEL.get(grain)
            groups.append(f"{label}（按{grain_label}）" if grain_label else label)
    if isinstance(outer.expression, exp.Select) and not grouped:
        groups.append("无")
    return {"时间": _date_labels(bounds), "筛选": filters, "分组": groups}, has_date_filter, unlisted


def build_query_conditions_summary(checklist, catalog, *, sql=None, as_of=None) -> str | None:
    checklist = checklist or {}
    if checklist.get("intent") in {"reject", "clarify_needed", "policy_qa"}:
        return None
    if isinstance(sql, str) and sql.strip():
        clauses, has_date_filter, unlisted = _sql_query_clauses(sql, catalog)
        times = checklist.get("time_conditions") or ()
        observation = as_of or next((item["as_of"] for item in times if item.get("as_of")), None)
        if has_date_filter is False:
            snapshots = list(dict.fromkeys(
                item.get("as_of") or observation or DEFAULT_AS_OF
                for item in times if item.get("time_mode") == "as_of_snapshot"
            ))
            if snapshots:
                clauses["时间"] = [f"截至观测日（{day}）" for day in snapshots]
                if observation in snapshots:
                    observation = None
        if observation:
            clauses["观测日"] = [observation]
        clauses["已确认口径"] = _confirmed_caliber_labels(checklist, catalog)
        sections = [f"{heading} {'、'.join(dict.fromkeys(labels))}" for heading, labels in clauses.items() if labels]
        if unlisted:
            sections.append(_UNLISTED_CONDITIONS)
        return "本次查询条件：" + "；".join(sections) if sections else None
    if not checklist:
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


def present_result(query_state: dict, catalog: CatalogStore, *, as_of: str = DEFAULT_AS_OF, recorder=None,
                   context=None) -> dict:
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
    advisory_hints = []
    for hint in verification.get("advisory_hints") or ():
        if hint not in advisory_hints:
            advisory_hints.append(hint)
    used_tables = query_state.get("used_tables") or verification.get("used_tables") or []
    used_fields = query_state.get("used_fields") or ([] if fallback else verification.get("used_fields") or [])
    columns, rows = execution.get("columns", []), execution.get("rows", [])
    show_chart = sql and not attribution and query_state.get("route") not in {"policy_qa", "attribution_loop"} and (
        status in {"answered", "no_data", "unverified_fallback"}
    )
    display_checklist, card = checklist, None
    if show_chart:
        unused = [*(checklist.get("unused_inferred_metrics") or ()), *(verification.get("unused_inferred_metrics") or ())]
        card = build_caliber_card({**checklist, "unused_inferred_metrics": unused}, used_tables, catalog,
                                  as_of=as_of, sql=sql, advisory_hints=advisory_hints)
        adopted = {item["metric_id"] for item in (card or {}).get("metrics", ())}
        display_checklist = {**checklist, "metrics": [item for item in checklist.get("metrics") or ()
                                                      if not item.get("metric_id") or item["metric_id"] in adopted]}
    metrics = _metric_summary(display_checklist, catalog)
    projections = _projections(sql, columns, catalog)
    meta = _column_meta(columns, display_checklist, metrics, catalog, projections, query_state.get("route"), used_tables)
    formatted = [[_format(value, meta[index][1] or "") if index < len(meta) else str(value)
                  for index, value in enumerate(row)] for row in rows]
    _add_identifier_names(formatted, rows, projections, catalog, context)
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
    summary = build_query_conditions_summary(display_checklist, catalog, sql=sql, as_of=as_of) if sql and status != "rejected" else None
    notes = list(dict.fromkeys(checklist.get("chosen_caliber_notes") or ())) if not sql else []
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
        "verification": verification, "advisory_hints": advisory_hints, "tool_trace": query_state.get("tool_trace") or [],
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
    if show_chart:
        if recorder:
            recorder.link(recorder.last_seq(), "chart")
            chart_step = recorder.start_step("chart", input_summary=f"查数结果 {len(rows)} 行 × {len(columns)} 列（核对标记：{badge or '未标记'}）")
        chart_rows = [] if status == "no_data" else rows
        spec = recommend_chart(display_checklist, columns, chart_rows, catalog, verification_badge=badge,
                               value_units=dict(zip(columns, (unit for _, unit in meta))))
        response.update(chart_spec=spec, caliber_card=card)
        if recorder:
            recorder.finish_step(chart_step, output_summary=spec.get("unverified_chart_warning") or "已推荐展示方式",
                                 raw_output={"图表规格": spec, "口径卡": response["caliber_card"]})
    # JSON 接口以空值表示不可用数值，显示列保留中文说明。
    if any(isinstance(value, float) and not math.isfinite(value) for row in rows for value in row):
        response["rows"] = [[None if isinstance(value, float) and not math.isfinite(value) else value
                            for value in row] for row in rows]
    return response
