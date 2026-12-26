"""以 SQLite 只读安全检查、目录元数据和 SQL AST 核对可交付结果。"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope, walk_in_scope

if __package__ == "src":
    from .catalog.store import CatalogStore, _grams, _has_term, _text
    from .db_connector import SQLiteConnector
    from .engine.direct_compiler import (
        DirectCompilationError, _cleaning_rules, _covered_filter, _enum_code, compile_direct_metric,
    )
    from .project_paths import DEFAULT_AS_OF
    from .security_policy import (
        SQLExecutionError, detect_sql_security_violations, effective_sensitive_columns, is_sensitive_column, sql_identifier,
    )
    from .time_resolver import _shift_month, normalize_period_bounds
else:
    from catalog.store import CatalogStore, _grams, _has_term, _text
    from db_connector import SQLiteConnector
    from engine.direct_compiler import (
        DirectCompilationError, _cleaning_rules, _covered_filter, _enum_code, compile_direct_metric,
    )
    from project_paths import DEFAULT_AS_OF
    from security_policy import (
        SQLExecutionError, detect_sql_security_violations, effective_sensitive_columns, is_sensitive_column, sql_identifier,
    )
    from time_resolver import _shift_month, normalize_period_bounds


@dataclass
class VerificationResult:
    level: str = "passed"
    passed: bool = True
    is_security_block: bool = False
    is_empty_no_data: bool = False
    empty_data_message: str | None = None
    issues: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    retry_prompt: str = ""
    used_tables: list[str] = field(default_factory=list)
    used_fields: list[str] = field(default_factory=list)
    semantic_review_triggered: bool = False
    ast_untraced_columns: list[str] = field(default_factory=list)

    def add(self, rule, message, severity="failed", user_message=None):
        issue = {
            "rule_id": rule, "severity": severity, "message_for_model": message,
            "message_for_user": user_message or message,
        }
        if issue not in self.issues:
            self.issues.append(issue)
        if severity == "note" and message not in self.notes:
            self.notes.append(message)

    def finish(self):
        self.is_security_block = any(issue["severity"] == "security_blocked" for issue in self.issues)
        failed = [issue["message_for_model"] for issue in self.issues if issue["severity"] == "failed"]
        self.passed = not (self.is_security_block or failed)
        if self.is_security_block:
            self.level = "security_blocked"
        elif failed:
            self.level = "failed"
            self.retry_prompt = "\n".join(dict.fromkeys(failed))
        elif self.notes:
            self.level = "passed_with_notes"
        if not self.passed:
            self.is_empty_no_data = False
            self.empty_data_message = None
        return asdict(self)


class _SQLAnalysis:
    """按作用域追踪 CTE、子查询、输出列和物理来源。"""

    def __init__(self, tree, catalog):
        self.tree = tree
        self.catalog = catalog
        self.scopes = traverse_scope(tree)
        self.sources = {
            scope: {name.casefold(): source for name, (_, source) in scope.selected_sources.items()}
            for scope in self.scopes
        }
        self.tables = {source.name.casefold() for sources in self.sources.values()
                       for source in sources.values() if isinstance(source, exp.Table)}
        # 物理表匹配遵循 SQLite 的标识符大小写规则。
        self.schemas = {}
        for table in self.tables:
            entry = catalog.get_table(table)
            self.schemas[table] = set(entry["fields"]) if entry else set()
        self.fields = set()
        self.untraced = set()
        self.active_scopes = set()
        if self.scopes:
            self._activate(self.scopes[-1])
        for scope in self.scopes:
            for node in walk_in_scope(scope.expression):
                if isinstance(node, exp.Column) and not node.is_star:
                    resolved = self.refs(scope, node)
                    if resolved:
                        self.fields.update(resolved)
                    elif not self._known_output(scope, node):
                        self.untraced.add(node.sql(dialect="sqlite"))
            for projection in scope.expression.selects:
                if projection.is_star:
                    qualifier = projection.table if isinstance(projection, exp.Column) else None
                    for name in self._star_names(scope, projection):
                        self.fields.update(self.refs(scope, exp.column(name, table=qualifier)))

    def _activate(self, scope):
        if scope in self.active_scopes:
            return
        self.active_scopes.add(scope)
        for source in [*self.sources.get(scope, {}).values(), *scope.subquery_scopes, *_set_branches(scope)]:
            if isinstance(source, Scope):
                self._activate(source)

    def _source_names(self, source, seen):
        if isinstance(source, exp.Table):
            return self.schemas.get(source.name.casefold(), ())
        if source in seen:
            return ()
        expression = source.expression
        if isinstance(expression, exp.SetOperation) and _set_branches(source):
            return [name.casefold() for name in source.outer_columns] or self._source_names(
                _set_branches(source)[0], seen | {source}
            )
        return [name.casefold() for name in source.outer_columns] or [
            name for projection in expression.selects
            for name in (self._star_names(source, projection, seen | {source}) if projection.is_star
                         else [projection.alias_or_name.casefold()])
        ]

    def _star_names(self, scope, projection, seen=frozenset()):
        sources = self.sources.get(scope, {})
        names = [projection.table.casefold()] if isinstance(projection, exp.Column) and projection.table else sources
        return [column for name in names if name in sources for column in self._source_names(sources[name], seen)]

    def _alias(self, scope, column):
        if column.table:
            return None
        parent = column.parent
        while parent is not None and parent is not scope.expression:
            if isinstance(parent, (exp.Where, exp.Group, exp.Order, exp.Having, exp.Join)):
                return next((item.this for item in scope.expression.selects if isinstance(item, exp.Alias)
                             and item.alias.casefold() == column.name.casefold()), None)
            parent = parent.parent
        return None

    def _sources_for(self, scope, column, *, outer=True):
        name = column.name.casefold()
        table = column.table.casefold()
        sources = self.sources.get(scope, {})
        if table in sources:
            return [sources[table]]
        if not table:
            local = [source for source in sources.values() if name in self._source_names(source, frozenset())]
            if local:
                return local
        if outer and scope.can_be_correlated and scope.parent:
            return self._sources_for(scope.parent, column)
        return []

    def _projected(self, source, name):
        if not isinstance(source, Scope):
            return []
        if isinstance(source.expression, exp.SetOperation):
            names = list(self._source_names(source, frozenset()))
            if name not in names:
                return []
            position = names.index(name)
            return [(branch, branch.expression.selects[position].unalias())
                    for branch in _set_branches(source) if position < len(branch.expression.selects)]
        projections = source.expression.selects
        outer_columns = [column.casefold() for column in source.outer_columns]
        if name in outer_columns:
            position = outer_columns.index(name)
            if position < len(projections) and not projections[position].is_star:
                return [(source, projections[position].unalias())]
        explicit = [(source, item.unalias()) for item in projections
                    if not item.is_star and item.alias_or_name.casefold() == name]
        if explicit:
            return explicit
        for item in projections:
            if item.is_star and name in self._star_names(source, item):
                table = item.table if isinstance(item, exp.Column) else None
                return [(source, exp.column(name, table=table))]
        return []

    def _known_output(self, scope, column):
        sources = self._sources_for(scope, column)
        return (self._alias(scope, column) is not None or len(sources) == 1
                and bool(self._projected(sources[0], column.name.casefold())))

    def refs(self, scope, expression, seen=frozenset()):
        refs = set()
        for column in walk_in_scope(expression):
            if not isinstance(column, exp.Column) or column.is_star:
                continue
            name = column.name.casefold()
            marker = (scope, column.table.casefold(), name)
            if marker in seen:
                continue
            sources = self._sources_for(scope, column)
            if len(sources) == 1:
                source = sources[0]
                if isinstance(source, exp.Table):
                    refs.add((source.name.casefold(), name))
                else:
                    for origin, projected in self._projected(source, name):
                        refs.update(self.refs(origin, projected, seen | {marker}))
            elif not sources and (alias := self._alias(scope, column)) is not None:
                refs.update(self.refs(scope, alias, seen | {marker}))
        return refs

    def origin(self, scope, expression):
        """追踪单一投影，保留其清洗或时间粒度表达式。"""
        seen = set()
        while isinstance(expression, (exp.Column, exp.Paren)):
            if isinstance(expression, exp.Paren):
                expression = expression.this
                continue
            marker = (scope, expression.table.casefold(), expression.name.casefold())
            if marker in seen:
                break
            seen.add(marker)
            sources = self._sources_for(scope, expression)
            projections = self._projected(sources[0], expression.name.casefold()) if len(sources) == 1 else []
            if len(projections) == 1:
                scope, expression = projections[0]
            elif not sources and (alias := self._alias(scope, expression)) is not None:
                expression = alias
            else:
                break
        return scope, expression

    def source_tables(self, source, seen=frozenset()):
        if isinstance(source, exp.Table):
            return {source.name.casefold()}
        if source in seen:
            return set()
        return {table for nested in [*self.sources.get(source, {}).values(), *_set_branches(source)]
                for table in self.source_tables(nested, seen | {source})}

    def group_expressions(self, scope):
        group = scope.expression.args.get("group")
        if group is None:
            return []
        selections = scope.expression.selects
        return [
            selections[int(item.this) - 1].unalias()
            if isinstance(item, exp.Literal) and item.is_int and 1 <= int(item.this) <= len(selections) else item
            for item in group.expressions
        ]

    def conditions(self, *, filters=False, scopes=None):
        for scope in self.scopes:
            if scope not in (self.active_scopes if scopes is None else scopes) or not isinstance(scope.expression, exp.Select):
                continue
            where = scope.expression.args.get("where")
            if where is not None:
                yield scope, where.this
            for join in scope.expression.args.get("joins", ()):
                if join.args.get("on") is not None:
                    yield scope, join.args["on"]
            if filters:
                for node in walk_in_scope(scope.expression):
                    if isinstance(node, exp.Filter) and isinstance(node.this, exp.AggFunc):
                        yield scope, node.expression.this
                    if isinstance(node, exp.Case) and node.find_ancestor(exp.AggFunc):
                        for branch in node.args.get("ifs", ()):
                            term = branch.this
                            yield scope, exp.EQ(this=node.this.copy(), expression=term.copy()) if node.this else term


_OPERATORS = {
    exp.EQ: "=", exp.NEQ: "!=", exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=",
}
_REVERSE = {">": "<", ">=": "<=", "<": ">", "<=": ">=", "=": "=", "!=": "!="}


def _set_branches(scope):
    return getattr(scope, "set_operation_scopes", getattr(scope, "union_scopes", ()))


def _unwrap(node):
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _conjuncts(node):
    node = _unwrap(node)
    if isinstance(node, exp.And):
        yield from _conjuncts(node.left)
        yield from _conjuncts(node.right)
    else:
        yield node


def _literal_value(node):
    node = _unwrap(node)
    if isinstance(node, (exp.Literal, exp.Boolean, exp.Neg)):
        value = node.to_py()
        return float(value) if isinstance(value, Decimal) else value
    return None


def _predicate(node):
    node = _unwrap(node)
    op = _OPERATORS.get(type(node))
    if op:
        left, right = _unwrap(node.left), _unwrap(node.right)
        value = _literal_value(right)
        if value is not None:
            return left, op, (value,)
        value = _literal_value(left)
        if value is not None:
            return right, _REVERSE[op], (value,)
    if isinstance(node, exp.Not) and isinstance(_unwrap(node.this), (exp.In, exp.Is)):
        term = _predicate(node.this)
        if term:
            return term[0], {"in": "not_in", "is_null": "is_not_null"}[term[1]], term[2]
    if isinstance(node, exp.In) and node.expressions and not node.args.get("query"):
        values = tuple(_literal_value(item) for item in node.expressions)
        if None not in values:
            return _unwrap(node.this), "in", values
    if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
        return _unwrap(node.this), "is_null", ()
    return None


def _field_ref(analysis, field_name):
    if not isinstance(field_name, str) or not field_name:
        return None
    table, _, name = field_name.casefold().rpartition(".")
    if table:
        return table, name
    tables = [table for table, fields in analysis.schemas.items() if name in fields]
    return (tables[0], name) if len(tables) == 1 else None


def _physical_field(ref):
    return ".".join(ref) if ref else "未映射字段"


def _enum_info(catalog, ref):
    return catalog.get_enum_and_cleaning(*ref) if ref else {"enums": {}, "cleaning_rules": []}


def _matches_values(expected_op, expected, actual_op, actual, info):
    if expected_op in {"is_null", "is_not_null"}:
        return expected_op == actual_op
    if expected_op in {"=", "in", "!=", "not_in"}:
        positive = {"=", "in"}
        negative = {"!=", "not_in"}
        if not ((expected_op in positive and actual_op in positive)
                or (expected_op in negative and actual_op in negative)):
            return False
        return {_enum_code(value, info) for value in expected} == {_enum_code(value, info) for value in actual}
    return expected_op == actual_op and actual == expected


def _options(analysis, scope, node):
    """将同字段的等值析取识别为一条集合筛选。"""
    node = _unwrap(node)
    if not isinstance(node, exp.Or):
        return _predicate(node)
    left, right = _options(analysis, scope, node.left), _options(analysis, scope, node.right)
    if (left and right and left[1] in {"=", "in"} and right[1] in {"=", "in"}
            and left[0] == right[0] and analysis.refs(scope, left[0])):
        return left[0], "in", left[2] + right[2]
    return None


def _filter_evidence(analysis, ref, operator, value, *, scopes=None):
    info = _enum_info(analysis.catalog, ref)
    if operator in {"in", "not_in"} and not isinstance(value, (list, tuple)):
        return []
    values = tuple(value) if operator in {"in", "not_in"} else (value,)
    matches = []
    for scope, root in analysis.conditions(filters=True, scopes=scopes):
        for term in _conjuncts(root):
            predicate = _options(analysis, scope, term)
            if predicate:
                column, op, sql_values = predicate
                if analysis.refs(scope, column) != {ref}:
                    continue
                if _matches_values(operator, values, op, sql_values, info):
                    matches.append((scope, column, op, sql_values))
    return matches


def _day(value):
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value + "-01" if len(value) == 7 else value)
    except ValueError:
        return None


def _midnight_boundary(value):
    day = _day(value)
    if day is not None or not isinstance(value, str):
        return day
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None and moment.time() == datetime.min.time():
        return moment.date()
    return None


def _time_grain(node):
    node = _unwrap(node)
    if isinstance(node, exp.Substring):
        if _literal_value(node.args.get("start")) == 1:
            return {4: "year", 7: "month", 10: "day"}.get(_literal_value(node.args.get("length")))
    if isinstance(node, exp.TimeToStr):
        return {"%Y": "year", "%Y-%m": "month", "%Y-%m-%d": "day"}.get(_literal_value(node.args.get("format")))
    if isinstance(node, exp.Anonymous):
        if node.name.casefold() == "strftime" and node.expressions:
            return {"%Y": "year", "%Y-%m": "month", "%Y-%m-%d": "day"}.get(_literal_value(node.expressions[0]))
        if node.name.casefold() == "printf" and len(node.expressions) == 3:
            template, year, quarter = node.expressions
            if (_literal_value(template) in {"%s-Q%d", "%04d-Q%d"} and _time_grain(year) == "year"
                    and next(quarter.find_all(exp.Div), None) is not None):
                return "quarter"
    if isinstance(node, (exp.Date, exp.TsOrDsToDate)):
        return "day"
    return None


def _time_operand(analysis, scope, node, ref):
    if analysis.refs(scope, node) != {ref}:
        return False
    _, origin = analysis.origin(scope, node)
    if isinstance(origin, exp.Column) or _time_grain(origin) in {"day", "month", "year"}:
        return True
    return isinstance(origin, exp.DPipe) and isinstance(origin.this, exp.Column) and _literal_value(origin.expression) == "-01"


def _time_bounds(condition, as_of):
    start, end = condition.get("start"), condition.get("end_exclusive")
    if not (start or end) and condition.get("raw_text") and condition.get("time_mode") != "as_of_snapshot":
        bounds = normalize_period_bounds(condition["raw_text"], condition.get("as_of") or as_of) or {}
        return bounds.get("start"), bounds.get("end_exclusive")
    return start, end


def _check_times(checklist, analysis, result, as_of):
    conditions_by_scope = {}
    for scope, root in analysis.conditions():
        conditions_by_scope.setdefault(scope, []).extend(_conjuncts(root))
    for condition in checklist.get("time_conditions") or []:
        event = condition.get("time_event")
        ref = _field_ref(analysis, event)
        start, end = _time_bounds(condition, as_of)
        mode = condition.get("time_mode") or "range"
        if not (start or end):
            continue
        start_day, end_day = _day(start), _day(end)
        if mode == "up_to_as_of" and end is None:
            reference = _day(condition.get("as_of") or as_of)
            end_day = reference + timedelta(days=1) if reference else None
        find_time_column = not event and start_day is not None and end_day is not None
        if not event and not find_time_column:
            fields = {(analysis.catalog.get_metric(item.get("metric_id")) or {}).get("default_time_field")
                      for item in _checklist_metrics(checklist, condition)}
            if len(fields) == 1:
                event = next(iter(fields))
                ref = _field_ref(analysis, event)
        windows = {"prev_1_month": -1, "prev_1_year": -12}
        metrics = condition.get("applies_to_metrics")
        starts = {start_day}
        if start_day:
            starts.update(_shift_month(start_day, windows[item["extra_window_needed"]])
                          for item in checklist.get("derived_calcs") or []
                          if item.get("extra_window_needed") in windows
                          and (not metrics or item.get("base_metric") in metrics))
        wrong_end, accepted = False, False
        for scope, terms in conditions_by_scope.items():
            bounds_by_column = {}
            for term in terms:
                predicate = _predicate(term)
                if not predicate:
                    continue
                operand, op, values = predicate
                if len(values) != 1 or op not in {">=", ">", "<", "<="}:
                    continue
                column = ref
                if find_time_column:
                    refs = analysis.refs(scope, operand)
                    if len(refs) != 1:
                        continue
                    column = next(iter(refs))
                if column is None or not _time_operand(analysis, scope, operand, column):
                    continue
                metadata = analysis.catalog.get_field(*column) or {}
                native_grain = metadata.get("time_grain")
                if find_time_column and (not native_grain or metadata.get("time_role") == "technical"
                                         or metadata.get("status") == "deprecated"):
                    continue
                value = values[0]
                boundary = _midnight_boundary(value)
                if not boundary:
                    continue
                _, origin = analysis.origin(scope, operand)
                grain = _time_grain(origin)
                month_operand = grain == "month" or native_grain == "month" and isinstance(origin, exp.Column)
                if month_operand != (len(value) == 7):
                    continue
                if grain == "year" or grain == "month" and boundary.day != 1:
                    continue
                if (op == "<=" and native_grain in {"timestamp", "datetime"}
                        and isinstance(origin, exp.Column) and len(value) == 10):
                    wrong_end = True
                lower, upper = bounds_by_column.setdefault(column, ([], []))
                (lower if op in {">=", ">"} else upper).append((boundary, op))
            for lower, upper in bounds_by_column.values():
                lower_ok = start is None and mode == "up_to_as_of" or (
                    bool(lower) and start_day is not None and max(lower) in {(day, ">=") for day in starts}
                    and all(op != ">" or boundary < max(lower)[0] for boundary, op in lower)
                )
                upper_ok = bool(upper) and end_day is not None and min(upper) == (end_day, "<")
                accepted |= lower_ok and upper_ok
        if not accepted or wrong_end:
            label = event or ("目录中的时间字段" if find_time_column else "未映射时间字段")
            result.add("V3", f"SQL 中的时间条件与查询清单不一致：清单要求「{label}」范围为 "
                       f"[{start or '不限'}, {end or (end_day.isoformat() if end_day else '待确认')})，"
                       "请修正时间起止条件（注意带时分秒字段须用小于结束次日）。")


def _checklist_metrics(checklist, condition):
    applies = condition.get("applies_to_metrics")
    return [metric for metric in checklist.get("metrics") or [] if not applies or metric.get("id") in applies]


def _semijoin_links(analysis, outer, inner, term, local):
    boundary, links = {}, {}

    def add_keys(edges, left_scope, left, right_scope, right):
        if not (_key_expression(analysis, left_scope, left) and _key_expression(analysis, right_scope, right)):
            return
        left_refs, right_refs = analysis.refs(left_scope, left), analysis.refs(right_scope, right)
        if len(left_refs) == len(right_refs) == 1:
            (parent, parent_column), (child, child_column) = next(iter(left_refs)), next(iter(right_refs))
            edges.setdefault((parent, child), set()).add((parent_column, child_column))

    if isinstance(term, exp.In) and len(inner.expression.selects) == 1:
        add_keys(boundary, outer, term.this, inner, inner.expression.selects[0].unalias())
    for scope, predicate in analysis.conditions(scopes=local):
        if isinstance(predicate.parent, exp.Join) and predicate.parent.side in {"LEFT", "RIGHT", "FULL"}:
            continue
        for part in _conjuncts(predicate):
            if not isinstance(part, exp.EQ) or not all(isinstance(side, exp.Column) for side in (part.left, part.right)):
                continue
            left, right = (analysis._sources_for(scope, side, outer=False) for side in (part.left, part.right))
            if left and right:
                add_keys(links, scope, part.left, scope, part.right)
                add_keys(links, scope, part.right, scope, part.left)
            elif scope is inner and bool(left) != bool(right):
                outer_column, inner_column = (part.right, part.left) if left else (part.left, part.right)
                add_keys(boundary, outer, outer_column, inner, inner_column)
    return boundary, links


def _semijoin_key_path(analysis, boundary, links, target, hint):
    def catalog_edges(edges):
        for (parent, child), keys in edges.items():
            relation = _relation(analysis, parent, child)
            if relation:
                required = {(pair["from_column"], pair["to_column"]) for pair in relation["join_columns"]}
                if required and required <= keys:
                    yield parent, child, any(hint in pair for pair in required)

    hint = hint.rsplit(".", 1)[-1].casefold() if isinstance(hint, str) else ""
    internal = list(catalog_edges(links))
    pending = [(child, matched) for _, child, matched in catalog_edges(boundary)]
    seen = set()
    while pending:
        table, matched = pending.pop()
        if (table, matched) in seen:
            continue
        if table == target:
            if matched or not hint:
                return True
            continue
        seen.add((table, matched))
        pending.extend((child, matched or edge_matches) for parent, child, edge_matches in internal if parent == table)
    return False


def _field_texts(catalog, ref):
    field = catalog.get_field(*ref) or {}
    return (field.get("business_name"), *(field.get("short_aliases") or []), field.get("description"))


def _shares_term(raw, terms):
    """使用目录文本中的中文词根或字母、数字词元核对映射。"""
    han = _grams(_text(raw))
    words = set(re.findall(r"[a-z0-9]+", raw.casefold()))
    for term in terms:
        if term and (han & _grams(_text(term))
                     or words.intersection(re.findall(r"[a-z0-9]+", term.casefold()))):
            return True
    return False


def _natural_predicate_matches(catalog, ref, operator, values, predicate):
    raw = _text(predicate)
    synonyms = set(catalog._synonyms(raw))

    def mentioned(term):
        return term is not None and (_has_term(_text(term), raw) or _text(term) in synonyms)

    info = _enum_info(catalog, ref)
    if info["enums"]:
        codes = {code for code, entry in info["enums"].items()
                 if any(mentioned(term) for term in (code, entry.get("label"), *entry.get("aliases", ())))}
        return (operator in {"=", "in"} and bool(codes)
                and {_enum_code(value, info) for value in values} == codes)
    return bool(values) and _shares_term(predicate, _field_texts(catalog, ref)) and all(map(mentioned, values))


def _existence_evidence(analysis, condition):
    """返回存在性核对及是否仍可复核自然语言限定。"""
    target = (condition.get("target_table") or "").casefold()
    if not target:
        return False, False
    predicate = str(condition.get("predicate") or "").strip()
    try:
        expected = sqlglot.parse_one(predicate, read="sqlite") if predicate else None
    except SqlglotError:
        expected = None
    specifications = [_predicate(part) for part in _conjuncts(expected)] if expected is not None else []
    structured = bool(specifications) and all(term and isinstance(term[0], exp.Column) for term in specifications)
    natural = bool(predicate) and not structured and not re.search(
        r"[=<>!]|\b(?:IN|IS|LIKE|BETWEEN|GLOB|REGEXP)\b", predicate, re.I
    )
    reviewable = False
    by_expression = {id(scope.expression): scope for scope in analysis.scopes}
    for outer, root in analysis.conditions(filters=True):
        for term in _conjuncts(root):
            negated = isinstance(term, exp.Not)
            term = _unwrap(term.this) if negated else term
            if negated != bool(condition.get("negated")):
                continue
            if isinstance(term, exp.Exists):
                query = _unwrap(term.this)
            elif isinstance(term, exp.In) and term.args.get("query"):
                query = term.args["query"].this
            else:
                continue
            inner = by_expression.get(id(query))
            if inner is None or target not in analysis.source_tables(inner):
                continue
            local = {inner}
            pending = [inner]
            while pending:
                current = pending.pop()
                for source in analysis.sources.get(current, {}).values():
                    if isinstance(source, Scope) and source not in local:
                        local.add(source)
                        pending.append(source)
            boundary, links = _semijoin_links(analysis, outer, inner, term, local)
            if not _semijoin_key_path(analysis, boundary, links, target, condition.get("join_hint")):
                continue
            if not predicate:
                return True, False
            if natural:
                for scope, root in analysis.conditions(scopes=local):
                    if isinstance(root.parent, exp.Join) and root.parent.side in {"LEFT", "RIGHT", "FULL"}:
                        continue
                    for part in _conjuncts(root):
                        spec = _options(analysis, scope, part)
                        operand = spec[0] if spec else part
                        refs = analysis.refs(scope, operand)
                        if not refs or any(table != target for table, _ in refs) or not all(
                            analysis._sources_for(scope, column, outer=False)
                            for column in walk_in_scope(operand) if isinstance(column, exp.Column)
                        ):
                            continue
                        reviewable = True
                        if spec and len(refs) == 1 and _natural_predicate_matches(
                            analysis.catalog, next(iter(refs)), spec[1], spec[2], predicate
                        ):
                            return True, False
            elif structured:
                for column, operator, values in specifications:
                    value = values if operator in {"in", "not_in"} else (values[0] if values else None)
                    if not _filter_evidence(analysis, (target, column.name.casefold()), operator, value, scopes=local):
                        break
                else:
                    return True, False
    return False, reviewable


def _check_filters(checklist, sql, analysis, result, semantic_reviewer, unresolved_groups):
    pending = []
    reviewable_exists = set()
    for condition in checklist.get("filters") or []:
        field_name = condition.get("field")
        ref = _field_ref(analysis, field_name)
        matches = _filter_evidence(analysis, ref, condition.get("operator"), condition.get("value")) if ref else []
        if matches:
            continue
        metrics = _checklist_metrics(checklist, condition)
        notes = [_covered_filter(analysis.catalog, metric.get("metric_id"), condition) for metric in metrics]
        if notes and all(notes):
            for note in notes:
                result.add("V4", note, "note")
        else:
            pending.append(("filters", condition, ref))
    for condition in checklist.get("exists_conditions") or []:
        covered, reviewable = _existence_evidence(analysis, condition)
        if covered:
            continue
        raw = condition.get("raw_text") or ""
        metrics = _checklist_metrics(checklist, condition)
        coverage = [analysis.catalog.check_term_in_metric_definition(metric.get("metric_id"), raw, None, None)
                    for metric in metrics] if raw else []
        if (not condition.get("predicate") and coverage and not condition.get("negated")
                and all(item.get("covered") for item in coverage)):
            for item in coverage:
                result.add("V4", f"「{raw}」已包含在所选指标的固定口径中。{item.get('evidence') or ''}", "note")
            continue
        if reviewable:
            reviewable_exists.add(len(pending))
        pending.append(("exists_conditions", condition, None))

    pending.extend(("group_by", dimension, candidates) for dimension, candidates in unresolved_groups)
    nested = len(analysis.active_scopes) >= 3 or next(analysis.tree.find_all(exp.Window), None) is not None
    complex_sql = nested or analysis.untraced or next(analysis.tree.find_all(exp.Case), None) is not None
    reviewed = {}
    unmapped = any(section == "filters" and ref is None for section, _, ref in pending)
    if semantic_reviewer is not None and (
        unmapped or reviewable_exists or unresolved_groups or pending and complex_sql or nested and analysis.untraced
    ):
        result.semantic_review_triggered = True
        try:
            conditions = [dict(condition, section=section) for section, condition, _ in pending]
            for index, (section, _, candidates) in enumerate(pending):
                if section == "group_by":
                    conditions[index]["candidate_fields"] = [_physical_field(ref) for ref in candidates]
            response = semantic_reviewer(checklist=checklist, sql=sql, unresolved_conditions=conditions,
                                         ast_untraced_columns=sorted(analysis.untraced))
            if isinstance(response, dict):
                for section in ("filters", "exists_conditions", "group_by"):
                    if isinstance(response.get(section), list):
                        reviewed.update({(section, item["index"]): item for item in response[section]
                                         if isinstance(item, dict) and type(item.get("index")) is int})
        except Exception:
            # 复核失败时保留静态核对结论。
            pass
    for index, (section, condition, ref) in enumerate(pending):
        raw = condition.get("raw_text") or condition.get("field") or condition.get("target_table") or "未映射条件"
        candidate = reviewed.get((section, index), {})
        if section == "filters":
            alternative = _field_ref(analysis, candidate.get("field"))
            if ref is None and alternative and analysis.catalog.get_field(*alternative):
                matches = _filter_evidence(analysis, alternative, condition.get("operator"), condition.get("value"))
                if matches:
                    continue
            label = condition.get("field") or _physical_field(ref)
            result.add("V4", f"SQL 遗漏了查询清单中的筛选条件「{raw}」（对应字段 {label}），"
                       "该条件未包含在所选指标固定口径中，请补充该条件后重试。")
        elif section == "group_by":
            alternative = _field_ref(analysis, candidate.get("field"))
            if alternative is None and candidate.get("covered") is True and len(ref) == 1:
                alternative = ref[0]
            if alternative in ref:
                _check_group_interval(analysis, result, condition, alternative)
            else:
                _missing_group(analysis, result, condition, None)
        elif index not in reviewable_exists or candidate.get("covered") is not True:
            result.add("V4", f"SQL 遗漏了查询清单中的存在性条件「{raw}」，"
                       "请按目录关联键补充相关 EXISTS 或 NOT EXISTS 子查询及子表筛选条件后重试。")


def _relation(analysis, left, right):
    paths = analysis.catalog.find_join_paths([left, right], max_hops=1)
    return paths[0]["steps"][0] if paths and paths[0].get("steps") else None


def _contains_interval(analysis, conditions, event, history, interval):
    start = (history, interval["valid_from"])
    end = (history, interval["valid_to"])
    checks = {
        start: (">=" if interval.get("from_inclusive", True) else ">"),
        end: ("<=" if interval.get("to_inclusive", False) else "<"),
    }
    matched = set()
    for scope, root in conditions:
        for term in _conjuncts(root):
            op = _OPERATORS.get(type(term))
            if not op:
                continue
            for left, right, direction in ((term.left, term.right, op), (term.right, term.left, _REVERSE[op])):
                if not _time_operand(analysis, scope, left, event):
                    continue
                _, origin = analysis.origin(scope, left)
                if _time_grain(origin) in {"year", "month"}:
                    continue
                for ref, comparison in checks.items():
                    if direction == comparison and analysis.refs(scope, right) == {ref}:
                        matched.add(ref)
        if matched == {start, end}:
            return True
    return False


def _missing_group(analysis, result, dimension, ref):
    label = dimension.get("field") or "未映射字段"
    raw = dimension.get("raw_text") or label
    metadata = analysis.catalog.get_field(*ref) if ref else {}
    parent = (metadata or {}).get("rollup_parent")
    suffix = f"目录中的上卷字段「{parent}」粒度更粗。" if parent else ""
    result.add("V5", f"SQL 的分组维度与要求不符：清单要求按「{raw}」（{label}）分组，"
               f"当前 SQL 缺少该分组或粒度不匹配，请修正。{suffix}")


def _check_group_interval(analysis, result, dimension, ref):
    point = dimension.get("point_in_time")
    if point:
        event = _field_ref(analysis, point)
        relation = _relation(analysis, event[0], ref[0]) if event else None
        interval = relation.get("valid_interval") if relation else None
        if not interval or not _contains_interval(analysis, analysis.conditions(), event, ref[0], interval):
            raw = dimension.get("raw_text") or _physical_field(ref)
            result.add("V5", f"历史时点分组「{raw}」缺少有效版本的生效和失效区间条件，"
                       f"请用「{point}」按目录登记的边界关联历史版本。")


def _check_groups(checklist, analysis, result):
    grouped = {}
    for scope in analysis.active_scopes:
        for expression in analysis.group_expressions(scope):
            refs = analysis.refs(scope, expression)
            if len(refs) != 1:
                continue
            ref = next(iter(refs))
            _, origin = analysis.origin(scope, expression)
            grain = _time_grain(origin)
            grains = grouped.setdefault(ref, set())
            grains.add(grain or "raw")
            if isinstance(origin, exp.Column) and (analysis.catalog.get_field(*ref) or {}).get("time_grain") == "month":
                grains.add("month")

    output = analysis.scopes[-1] if analysis.scopes else None
    output_refs = set()
    if output:
        for item in output.expression.selects:
            if item.is_star:
                qualifier = item.table if isinstance(item, exp.Column) else None
                for name in analysis._star_names(output, item):
                    output_refs.update(analysis.refs(output, exp.column(name, table=qualifier)))
            else:
                _, origin = analysis.origin(output, item.unalias())
                if not next(origin.find_all(exp.AggFunc), None):
                    output_refs.update(analysis.refs(output, item))
    unresolved = []
    for dimension in checklist.get("group_by") or []:
        field_name = dimension.get("field")
        ref = _field_ref(analysis, field_name)
        grain = dimension.get("grain") or "raw"
        candidates = sorted(field for field in output_refs & grouped.keys()
                            if (not field_name and not dimension.get("grain")) or grain in grouped[field])
        if field_name:
            if ref in candidates:
                _check_group_interval(analysis, result, dimension, ref)
            else:
                _missing_group(analysis, result, dimension, ref)
        elif candidates:
            raw = dimension.get("raw_text") or ""
            match = next((field for field in candidates if _shares_term(raw, _field_texts(analysis.catalog, field))), None)
            if match:
                _check_group_interval(analysis, result, dimension, match)
            else:
                unresolved.append((dimension, candidates))
        else:
            _missing_group(analysis, result, dimension, None)
    return unresolved


def _join_side(analysis, scope, operand, target):
    columns = [node for node in walk_in_scope(operand) if isinstance(node, exp.Column) and not node.is_star]
    if not columns:
        return None
    aliases = set()
    for column in columns:
        if column.table:
            aliases.add(column.table.casefold())
        else:
            owners = analysis._sources_for(scope, column, outer=False)
            aliases.update(name for name, source in analysis.sources[scope].items()
                           if any(source is owner for owner in owners))
    if len(aliases) != 1:
        return None
    alias = next(iter(aliases))
    return alias, alias == target


def _key_expression(analysis, scope, expression):
    _, origin = analysis.origin(scope, expression)
    return isinstance(origin, exp.Column)


def _source_unique(analysis, source, columns, refs):
    if not isinstance(source, Scope) or not isinstance(source.expression, exp.Select):
        return False
    selected = source.expression.selects
    group = analysis.group_expressions(source)
    if not group and source.expression.args.get("distinct"):
        group = [item.unalias() for item in selected]
    if not group:
        return False
    keys = [analysis._projected(source, column.name.casefold())[0][1]
            for column in columns if isinstance(column, exp.Column)
            and len(analysis._projected(source, column.name.casefold())) == 1]
    return all(
        any(expression == key or (
            isinstance(analysis.origin(source, expression)[1], exp.Column)
            and isinstance(analysis.origin(source, key)[1], exp.Column)
            and analysis.refs(source, expression) == analysis.refs(source, key)
            and analysis.refs(source, key) <= refs
        ) for key in keys)
        for expression in group
    )


def _deduplicates_parent(analysis, scope, parent):
    expressions = analysis.group_expressions(scope)
    if not expressions and scope.expression.args.get("distinct"):
        expressions = [item.unalias() for item in scope.expression.selects]
    if not expressions:
        return False
    refs = [analysis.refs(scope, expression) for expression in expressions]
    primary = (analysis.catalog.get_table(parent) or {}).get("primary_key") or []
    return (bool(primary) and all(all(table == parent for table, _ in keys) for keys in refs)
            and all({(parent, column)} in refs for column in primary))


def _unsafe_aggregate(analysis, scope, parent, count_parent):
    seen = set()
    pending = [scope]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        for node in walk_in_scope(current.expression):
            if not isinstance(node, (exp.Sum, exp.Count)):
                continue
            if isinstance(node, exp.Count) and isinstance(node.this, exp.Distinct):
                continue
            if isinstance(node.this, exp.Star) and count_parent:
                return True
            if any(table == parent for table, _ in analysis.refs(current, node)):
                return True
        if not _deduplicates_parent(analysis, current, parent):
            pending.extend(consumer for consumer in analysis.active_scopes
                           if any(source is current for source in analysis.sources.get(consumer, {}).values()))
    return False


def _check_joins(checklist, analysis, result):
    metrics = [analysis.catalog.get_metric(item.get("metric_id")) or {} for item in checklist.get("metrics") or []]
    metric_tables = {item["source_table"] for item in metrics if item.get("source_table")}
    for scope in analysis.scopes:
        if not isinstance(scope.expression, exp.Select):
            continue
        sources = analysis.sources[scope]
        from_clause = scope.expression.args.get("from_") or scope.expression.args.get("from")
        base_alias = from_clause.this.alias_or_name.casefold() if from_clause else None
        from_source = sources.get(base_alias)
        count_tables = metric_tables or (analysis.source_tables(from_source) if from_source is not None else set())
        previous = {base_alias} if base_alias else set()
        for join in scope.expression.args.get("joins", ()):
            target = join.this.alias_or_name.casefold()
            on = join.args.get("on")
            pairs = {}
            if target not in sources:
                continue
            for term in _conjuncts(on) if on is not None else ():
                if not isinstance(term, exp.EQ):
                    continue
                left, right = term.left, term.right
                left_side = _join_side(analysis, scope, left, target)
                right_side = _join_side(analysis, scope, right, target)
                if not left_side or not right_side or left_side[1] == right_side[1]:
                    continue
                if left_side[1]:
                    left, right, left_side = right, left, right_side
                alias = left_side[0]
                if alias in previous:
                    pairs.setdefault(alias, []).append((left, right))
            if not pairs:
                right_tables = "、".join(sorted(analysis.source_tables(sources[target]))) or target
                result.add("V6", f"表「{right_tables}」的关联缺少可核实的目录关联键，请用 ON 指定关联条件。")
            for alias, operands in pairs.items():
                left_source, right_source = sources[alias], sources[target]
                _check_join_pair(analysis, result, scope, left_source, right_source, operands, count_tables)
            previous.add(target)


def _check_join_pair(analysis, result, scope, left_source, right_source, operands, count_tables):
    table_pairs = {}
    for left, right in operands:
        left_refs, right_refs = analysis.refs(scope, left), analysis.refs(scope, right)
        if len(left_refs) == len(right_refs) == 1:
            left_ref, right_ref = next(iter(left_refs)), next(iter(right_refs))
            table_pairs.setdefault((left_ref[0], right_ref[0]), []).append((left_ref, right_ref, left, right))
    if not table_pairs:
        result.add("V6", "无法追溯关联条件的物理字段，请按目录使用可核实的关联键。")
        return
    for (left, right), pairs in table_pairs.items():
        left_refs, right_refs = {pair[0] for pair in pairs}, {pair[1] for pair in pairs}
        left_unique = _source_unique(analysis, left_source, [pair[2] for pair in pairs], left_refs)
        right_unique = _source_unique(analysis, right_source, [pair[3] for pair in pairs], right_refs)
        if left == right and left_source is right_source and (left_unique or right_unique):
            continue
        relation = _relation(analysis, left, right)
        catalog_keys = {(pair["from_column"], pair["to_column"]) for pair in relation["join_columns"]} if relation else set()
        actual = {(a[1], b[1]) for a, b, x, y in pairs if _key_expression(analysis, scope, x)
                  and _key_expression(analysis, scope, y)}
        if not catalog_keys or not catalog_keys <= actual:
            result.add("V6", f"表「{left}」与「{right}」的关联键未在目录中登记，请按目录关联路径改写。")
            continue
        interval = relation.get("valid_interval")
        if interval:
            history = relation.get("valid_interval_table", right)
            time_table = relation.get("time_table", left)
            event = (time_table, relation["time_field"])
            conditions = list(analysis.conditions(scopes={scope}))
            candidates = [event]
            for condition_scope, root in conditions:
                for term in _conjuncts(root):
                    if type(term) in _OPERATORS:
                        refs = analysis.refs(condition_scope, term)
                        if any(table == history and column in {interval["valid_from"], interval["valid_to"]}
                               for table, column in refs):
                            candidates.extend(ref for ref in refs if ref[0] == time_table
                                              and (analysis.catalog.get_field(*ref) or {}).get("time_grain"))
            if any(_contains_interval(analysis, conditions, candidate, history, interval) for candidate in candidates):
                continue
        cardinality = relation["cardinality"].split(":")
        risks = []
        if relation.get("fanout_risk") and cardinality[-1] == "N":
            risks.append((left, right, right_unique))
        if cardinality[0] == "N":
            reverse = _relation(analysis, right, left)
            if reverse and reverse.get("fanout_risk"):
                risks.append((right, left, left_unique))
        if interval:
            risks.append((time_table, history, left_unique if history == left else right_unique))
        for parent, child, unique in risks:
            if not unique and _unsafe_aggregate(analysis, scope, parent, parent in count_tables):
                result.add("V6", f"表「{parent}」与「{child}」存在一对多关联风险，直接关联汇总会导致数据翻倍，"
                           "请改用 EXISTS 子查询、先在子表聚合或按主键去重。")


def _normalizer(node):
    node = _unwrap(node)
    return isinstance(node, exp.Lower) and isinstance(_unwrap(node.this), exp.Trim)


def _enum_variants(info, value, rule):
    code = _enum_code(value, info)
    matches = {example for example in rule.get("dirty_examples", ()) if _enum_code(example, info) == code}
    return matches | {code}


def _case_covers(node, info, variants):
    if not isinstance(node, exp.Case):
        return False
    normalized = _normalizer(node.this) or any(_normalizer(part) for part in node.walk())
    if not normalized:
        return False
    mappings = {}
    for branch in node.args.get("ifs", ()):
        output = _literal_value(branch.args.get("true"))
        if not isinstance(output, str):
            continue
        if node.this is not None:
            raw = _literal_value(branch.this)
            values = (raw,) if raw is not None else ()
        else:
            predicate = _predicate(branch.this)
            values = predicate[2] if predicate and predicate[1] in {"=", "in"} and _normalizer(predicate[0]) else ()
        mappings.update((value, output) for value in values)
    default = node.args.get("default")
    return all(
        mappings.get(value.strip().lower(),
                     value.strip().lower() if _normalizer(default) else _literal_value(default))
        == _enum_code(value, info)
        for value in variants if isinstance(value, str)
    )


def _cleaned(analysis, scope, expression, info, rule, values):
    _, origin = analysis.origin(scope, expression)
    mode = rule.get("mode")
    if mode == "enum_case_map":
        variants = set()
        for value in values or tuple(info["enums"]):
            variants.update(_enum_variants(info, value, rule))
        if _case_covers(origin, info, variants):
            return True
        if _normalizer(origin) and all(not isinstance(value, str) or value.strip().lower() == _enum_code(value, info)
                                       for value in variants):
            return True
        return isinstance(origin, exp.Column) and bool(values) and variants <= set(values)
    raw_variants = (isinstance(origin, exp.Column) and bool(values) and bool(info["enums"])
                    and all(_enum_variants(info, value, rule) <= set(values) for value in values))
    if mode == "lower_trim":
        return _normalizer(origin) or raw_variants
    if mode == "expression":
        try:
            template = sqlglot.parse_one(rule["rule"], read="sqlite")
        except SqlglotError:
            return False
        normalize = lambda tree: tree.transform(lambda node: exp.column(node.name.casefold())
                                                 if isinstance(node, exp.Column) else node)
        return normalize(origin) == normalize(template) or raw_variants
    return False


def _check_cleaning(analysis, result):
    clean_fields = {}
    for ref in analysis.fields:
        info = _enum_info(analysis.catalog, ref)
        rules = _cleaning_rules(info)
        if rules:
            clean_fields[ref] = (info, rules)
    if not clean_fields:
        return

    def check(scope, node, values, action):
        refs = analysis.refs(scope, node)
        if len(refs) != 1:
            return
        ref = next(iter(refs))
        if ref in clean_fields:
            info, rules = clean_fields[ref]
            if not all(_cleaned(analysis, scope, node, info, rule, values) for rule in rules):
                result.add("V7", f"字段「{_physical_field(ref)}」存在脏码值，请按目录清洗规则规范化后再{action}。")

    for scope, root in analysis.conditions(filters=True):
        for term in _conjuncts(root):
            predicate = _options(analysis, scope, term)
            if predicate and predicate[1] not in {"is_null", "is_not_null"}:
                check(scope, predicate[0], predicate[2], "筛选")
    for scope in analysis.active_scopes:
        for expression in analysis.group_expressions(scope):
            check(scope, expression, (), "分组")


def _latest_outside(checklist, analysis, as_of):
    conditions = checklist.get("time_conditions") or []
    if not conditions:
        return None
    starts = []
    time_tables = set()
    for condition in conditions:
        if condition.get("time_mode") == "as_of_snapshot":
            return None
        start, end = _time_bounds(condition, as_of)
        if not (start or end):
            continue
        if not start and condition.get("time_mode") == "up_to_as_of" and any(
            other.get("start") and all(other.get(key) == condition.get(key)
                                      for key in ("raw_text", "time_event", "applies_to_metrics"))
            for other in conditions
        ):
            # 同一周期附加的观测日上界不构成独立周期。
            continue
        if (start_date := _day(start)) is None:
            return None
        starts.append(start_date)
        ref = _field_ref(analysis, condition.get("time_event"))
        if ref:
            time_tables.add(ref[0])
    if not starts:
        return None
    latest = analysis.catalog.get_table_max_dates(as_of)
    if any(_day(latest.get(table)) is None for table in time_tables):
        return None
    dates = [day for table in (time_tables or analysis.tables) if (day := _day(latest.get(table))) is not None]
    if dates and min(starts) > max(dates):
        return max(dates)
    return None


def _check_empty(checklist, analysis, execution, connector, result, as_of, sensitive):
    if not execution or execution.get("ok") is False or execution.get("truncated"):
        return
    rows = execution.get("rows")
    if rows is None or (rows and not (len(rows) == 1 and all(value in (None, 0) for value in rows[0]))):
        return
    try:
        latest = _latest_outside(checklist, analysis, as_of)
    except SQLExecutionError:
        result.add("V7", "无法核实数据的最新日期，请确认查询数据范围后重试。")
        return
    if latest:
        result.is_empty_no_data = True
        result.empty_data_message = f"该周期暂无数据，最新数据到 {latest:%Y年%m月%d日}"
        return
    seen = set()
    for scope, root in analysis.conditions(filters=True):
        for leaf in _conjuncts(root):
            predicate = _predicate(leaf)
            if not predicate or predicate[1] != "=" or not isinstance(predicate[2][0], str):
                continue
            expression, _, (value,) = predicate
            refs = analysis.refs(scope, expression)
            if len(refs) != 1:
                continue
            table, column = next(iter(refs))
            if (not analysis.catalog.get_field(table, column)
                    or is_sensitive_column(table, column, sensitive=sensitive)):
                continue
            _, origin = analysis.origin(scope, expression)
            if isinstance(origin, exp.Column):
                operand = sql_identifier(column)
            else:
                info = _enum_info(analysis.catalog, (table, column))
                rules = _cleaning_rules(info)
                if not rules or not all(_cleaned(analysis, scope, expression, info, rule, (value,)) for rule in rules):
                    continue
                operand = origin.transform(lambda node: exp.column(column, quoted=True)
                                           if isinstance(node, exp.Column) else node).sql(dialect="sqlite")
            probe_key = (table, operand, value)
            if probe_key in seen:
                continue
            seen.add(probe_key)
            probe = f"SELECT 1 FROM {sql_identifier(table)} WHERE {operand} = ? LIMIT 1"
            try:
                found = connector.execute_readonly(probe, [value], max_rows=1)
            except SQLExecutionError:
                result.add("V7", f"无法核实「{table}.{column}」的筛选码值，请调用 lookup_field_values 核对后重试。")
                continue
            if not found.get("rows"):
                result.add("V7", f"筛选条件「{table}.{column}={value}」在数据库中不存在该取值，"
                           "请调用 lookup_field_values 核对真实码值后重写 SQL。")
    if not rows or all(value is None for value in rows[0]):
        result.empty_data_message = "没有符合条件的记录"


def _uses_aggregate(analysis, scope, expression, seen=frozenset()):
    marker = (scope, id(expression))
    if marker in seen:
        return False
    for node in walk_in_scope(expression):
        if isinstance(node, exp.AggFunc):
            return True
        if isinstance(node, exp.Column):
            origin_scope, origin = analysis.origin(scope, node)
            if (origin_scope, id(origin)) != (scope, id(node)) and _uses_aggregate(
                analysis, origin_scope, origin, seen | {marker}
            ):
                return True
    return False


def _check_shape(checklist, analysis, execution, result):
    if checklist.get("aggregate_conditions") and not any(
        clause is not None and _uses_aggregate(analysis, scope, clause.this)
        for scope in analysis.active_scopes for clause in (
            scope.expression.args.get("having"), scope.expression.args.get("where"),
        )
    ):
        result.add("V7", "查询清单要求按聚合值筛选，请添加 HAVING 或在外层查询中筛选已计算的聚合值。")
    sort = checklist.get("sort_limit")
    if sort:
        if not analysis.tree.args.get("order"):
            result.add("V7", "查询清单要求排序，请在交付查询中添加 ORDER BY。")
        expected = sort.get("limit")
        if expected is not None:
            limit = analysis.tree.args.get("limit")
            actual = limit.expression if limit is not None else None
            if not isinstance(actual, exp.Literal) or not actual.is_int or str(actual.this) != str(expected):
                result.add("V7", f"查询清单要求限制返回 {expected} 行，请在交付查询中添加匹配的 LIMIT。")
    if not execution or execution.get("ok") is False:
        return
    if checklist.get("group_by") and not any(analysis.group_expressions(scope) for scope in analysis.active_scopes):
        result.add("V7", "查询清单要求分组结果，请添加 GROUP BY 并按维度逐行返回。")
    derived = checklist.get("derived_calcs") or []
    if any(item.get("calc_type") in {"mom", "yoy", "share"} for item in derived) and len(execution.get("columns") or []) < 2:
        result.add("V7", "查询清单要求环比、同比或占比，请在结果中同时返回基础值和派生计算列。")


def _check_direct(checklist, analysis, catalog, result, as_of):
    try:
        compiled = compile_direct_metric(checklist, catalog, as_of=as_of)
    except DirectCompilationError as error:
        result.add("V4", f"直算未能消费完整查询清单。{error}")
        return
    expected = sqlglot.parse_one(compiled["sql"], read="sqlite")
    # 允许调用方改变排版和标识符引号，保留全部 SQL 语义以校验清单消费。
    def normalized(tree):
        return tree.transform(lambda node: exp.to_identifier(node.name.casefold())
                              if isinstance(node, exp.Identifier) else node)
    if normalized(expected) != normalized(analysis.tree):
        result.add("V4", "交付 SQL 与查询清单重新编译的 SQL 不一致，请按清单重新生成直算 SQL。")
        return
    for note in compiled["covered_by_metric_notes"]:
        result.add("V4", note, "note")


def verify_before_delivery(
    checklist: dict, sql: str, execution_result: dict | None, catalog: CatalogStore, connector: SQLiteConnector,
    *, path_type: str = "tool_loop", as_of: str = DEFAULT_AS_OF, semantic_reviewer=None,
) -> dict:
    """返回交付判定、退回指引与可追溯的表字段。

    可选复核器接收 SQL、清单、未确认条件及未追溯字段。
    返回各清单分组的候选映射或确认结果，索引对应未确认条件列表，
    仍须满足 AST 核对的实际分组、子查询关联键和筛选条件。
    """
    result = VerificationResult()
    catalog_dir = getattr(catalog, "catalog_dir", None)
    try:
        sensitive = effective_sensitive_columns(entities_path=catalog_dir / "entities.json" if catalog_dir else None)
    except SQLExecutionError as error:
        result.add("V1", str(error), "security_blocked")
        return result.finish()
    sensitive |= frozenset(getattr(connector, "sensitive", None) or ())
    violations = detect_sql_security_violations(
        sql, db_path=getattr(connector, "db_path", None), sensitive=sensitive,
    )
    precompile_error = "无法预编译 SQL 并核实访问权限，请检查数据库、表名、列名和语法"
    for violation in violations:
        if violation not in {precompile_error, "请提供要执行的 SQL", "SQL 语法无法解析，请检查查询语句"}:
            result.add("V1", violation, "security_blocked")
    if result.issues:
        return result.finish()
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
        analysis = _SQLAnalysis(tree, catalog)
    except (SqlglotError, TypeError):
        result.add("V1", "SQL 无法解析，请修正查询语法后重试。")
        return result.finish()
    result.used_tables = sorted(analysis.tables)
    result.used_fields = sorted(_physical_field(ref) for ref in analysis.fields)
    result.ast_untraced_columns = sorted(analysis.untraced)
    if any(table.startswith(("sqlite_", "pragma_")) for table in analysis.tables):
        result.add("V1", "禁止直接读取 SQLite 内部结构目录", "security_blocked")
        return result.finish()
    for table, column in sorted(analysis.fields):
        if is_sensitive_column(table, column, sensitive=sensitive):
            result.add("V1", "查询试图读取受限列，请显式选择可访问的列", "security_blocked")
            return result.finish()
    for table in result.used_tables:
        if catalog.get_table(table) is None:
            result.add("V2", f"SQL 使用了目录中未登记或当前范围内不可用的表「{table}」，请按目录选择数据来源。")
    for table, column in sorted(analysis.fields):
        metadata = catalog.get_field(table, column) or {}
        if metadata.get("status") == "deprecated":
            replacement = metadata.get("replaced_by")
            action = f"请改用现行替代字段「{replacement}」后重试。" if replacement else "请查阅目录选择现行字段后重试。"
            result.add("V2", f"SQL 使用了已废弃字段「{table}.{column}」，{action}")
    if violations and not result.issues:
        result.add("V1", "SQL 未通过只读预编译，请检查表、字段和查询语法后重试。")
    if result.issues:
        return result.finish()
    if path_type == "direct_metric":
        _check_direct(checklist, analysis, catalog, result, as_of)
    else:
        _check_times(checklist, analysis, result, as_of)
        unresolved_groups = _check_groups(checklist, analysis, result) if checklist.get("group_by") else []
        _check_filters(checklist, sql, analysis, result, semantic_reviewer, unresolved_groups)
        _check_joins(checklist, analysis, result)
        _check_cleaning(analysis, result)
        _check_shape(checklist, analysis, execution_result, result)
    if not any(issue["severity"] == "failed" for issue in result.issues):
        _check_empty(checklist, analysis, execution_result, connector, result, as_of, sensitive)
    return result.finish()
