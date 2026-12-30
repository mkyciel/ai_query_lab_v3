"""以 SQLite 只读安全检查、目录元数据和 SQL AST 核对可交付结果。"""

from __future__ import annotations

import operator
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import combinations, islice, product
from unicodedata import normalize

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope, walk_in_scope

if __package__ == "src":
    from .catalog.store import (CatalogStore, _grams, _has_term, _metric_tables, _text, cleaning_expression, explicit_table_aliases,
                                is_business_time, is_validity_column, measure_kind, unit_kind)
    from .db_connector import SQLiteConnector
    from .engine.direct_compiler import (
        DirectCompilationError, _cleaned_column, _cleaning_rules, _covered_filter, _current_as_of, _current_stock_snapshot,
        _enum_code, compile_direct_metric,
    )
    from .intake_router import (
        _COUNT_QUESTION, _GENERIC_MEAN, _QUANTITY,
        _explicit_temporal_relation, _field_term_matches, _is_query_framing, _main_table, _measure_columns,
        _measure_requirement, _names, _original_spans, _source_covers_term, _unfiltered_scope,
        checklist_verification_notices, has_checklist_requirements,
    )
    from .project_paths import DEFAULT_AS_OF
    from .security_policy import (
        SQLExecutionError, detect_sql_security_violations, effective_sensitive_columns, is_sensitive_column, sql_identifier,
    )
    from .time_resolver import _event_window, _shift_month, extract_time_coverage
else:
    from catalog.store import (CatalogStore, _grams, _has_term, _metric_tables, _text, cleaning_expression, explicit_table_aliases,
                                is_business_time, is_validity_column, measure_kind, unit_kind)
    from db_connector import SQLiteConnector
    from engine.direct_compiler import (
        DirectCompilationError, _cleaned_column, _cleaning_rules, _covered_filter, _current_as_of, _current_stock_snapshot,
        _enum_code, compile_direct_metric,
    )
    from intake_router import (
        _COUNT_QUESTION, _GENERIC_MEAN, _QUANTITY,
        _explicit_temporal_relation, _field_term_matches, _is_query_framing, _main_table, _measure_columns,
        _measure_requirement, _names, _original_spans, _source_covers_term, _unfiltered_scope,
        checklist_verification_notices, has_checklist_requirements,
    )
    from project_paths import DEFAULT_AS_OF
    from security_policy import (
        SQLExecutionError, detect_sql_security_violations, effective_sensitive_columns, is_sensitive_column, sql_identifier,
    )
    from time_resolver import _event_window, _shift_month, extract_time_coverage


DOWNGRADE_ADVISORY_HINTS_TO_UNVERIFIED = False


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
    checklist_notices: list[str] | None = None
    advisory_hints: list[dict] = field(default_factory=list)
    # 仅供核对过程使用，不带类型标注，不进入返回结果。
    base_period_end = None
    observation_terms = ()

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
        unverified = any(issue["severity"] == "unverified" for issue in self.issues)
        self.passed = not (self.is_security_block or failed or unverified)
        if self.is_security_block:
            self.level = "security_blocked"
        elif failed:
            self.level = "failed"
            self.retry_prompt = "\n".join(dict.fromkeys(failed))
        elif unverified:
            self.level = "unverified"
        elif self.notes:
            self.level = "passed_with_notes"
        if not self.passed:
            self.is_empty_no_data = False
            self.empty_data_message = None
        return asdict(self)


def flow_verification_checks(verification):
    issues = verification.get("issues") or ()
    blocked = verification.get("level") == "security_blocked"
    return [
        {"rule": f"V{index}", "passed": (not any(issue.get("severity") != "note" for issue in relevant)
                                        if relevant else None if blocked and index != 1 else True),
         "message": "；".join(issue.get("message_for_user") or issue.get("message_for_model") or ""
                              for issue in relevant) or ("安全拦截后未继续核对" if blocked and index != 1 else "未发现问题")}
        for index in range(8)
        for relevant in [[issue for issue in issues if issue.get("rule_id") == f"V{index}"]]
    ]


class _SQLAnalysis:
    """按作用域追踪 CTE、子查询、输出列和物理来源。"""

    def __init__(self, tree, catalog):
        self.tree = tree
        self.catalog = catalog
        self.scopes = traverse_scope(tree)
        self.scopes_by_expression = {id(scope.expression): scope for scope in self.scopes}
        self.sources = {
            scope: {
                name.casefold(): self.scopes_by_expression.get(id(source.expression), source)
                if isinstance(source, Scope) else source
                for name, (_, source) in scope.selected_sources.items()
            }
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
        self.active_tables = {source.name.casefold() for scope in self.active_scopes
                              for source in self.sources[scope].values() if isinstance(source, exp.Table)}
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

    def _has_outer_reference(self, scope):
        outer_scopes = set()
        ancestor = scope.parent
        while ancestor is not None:
            outer_scopes.add(ancestor)
            ancestor = ancestor.parent
        for inner in scope.traverse():
            for column in walk_in_scope(inner.expression):
                if not isinstance(column, exp.Column) or column.is_star:
                    continue
                origin = inner
                while origin is not None:
                    if self._sources_for(origin, column, outer=False):
                        if origin in outer_scopes and self._known_output(origin, column):
                            return True
                        break
                    if not origin.can_be_correlated or self._alias(origin, column) is not None:
                        break
                    origin = origin.parent
        return False

    def outer_time_scopes(self):
        """只沿与外层结果相关的来源路径收集时间证据。"""
        scopes = set()
        pending = self.scopes[-1:]
        while pending:
            scope = pending.pop()
            if scope in scopes:
                continue
            parent = scope.expression.parent
            while isinstance(parent, (exp.Paren, exp.Subquery)):
                parent = parent.parent
            if isinstance(parent, exp.Exists) and not self._has_outer_reference(scope):
                continue
            scopes.add(scope)
            pending.extend(source for source in (
                *self.sources[scope].values(), *scope.subquery_scopes, *_set_branches(scope),
            ) if isinstance(source, Scope))
        return scopes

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
                and column.name.casefold() in self._source_names(sources[0], frozenset()))

    def _scalar_projection(self, expression):
        expression = _unwrap(expression.unalias())
        if isinstance(expression, exp.Subquery) and isinstance(expression.this, exp.Select):
            scope = self.scopes_by_expression.get(id(expression.this))
            if scope and len(expression.this.selects) == 1 and not expression.this.selects[0].is_star:
                return scope, expression.this.selects[0].unalias()
        return None

    def refs(self, scope, expression, seen=frozenset()):
        if projection := self._scalar_projection(expression):
            return self.refs(*projection, seen)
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
        while True:
            expression = _unwrap(expression)
            if projection := self._scalar_projection(expression):
                scope, expression = projection
                continue
            if not isinstance(expression, exp.Column):
                break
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
_COMPARISONS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}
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
        try:
            value = node.to_py()
        except ValueError:
            return None
        return float(value) if isinstance(value, Decimal) else value
    return None


def _predicate(node, literal=_literal_value):
    node = _unwrap(node)
    op = _OPERATORS.get(type(node))
    if op:
        left, right = _unwrap(node.left), _unwrap(node.right)
        value = literal(right)
        if value is not None:
            return left, op, (value,)
        value = literal(left)
        if value is not None:
            return right, _REVERSE[op], (value,)
    if isinstance(node, exp.Not) and isinstance(_unwrap(node.this), (exp.In, exp.Is)):
        term = _predicate(node.this, literal)
        if term:
            return term[0], {"in": "not_in", "is_null": "is_not_null"}[term[1]], term[2]
    if isinstance(node, exp.In) and node.expressions and not node.args.get("query"):
        values = tuple(literal(item) for item in node.expressions)
        if None not in values:
            return _unwrap(node.this), "in", values
    if isinstance(node, exp.Between):
        values = tuple(literal(bound) for bound in list(node.iter_expressions())[1:3])
        if None not in values:
            return _unwrap(node.this), "between", values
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


def _normalize_filter_operator(operator, value):
    if not isinstance(operator, str):
        return None
    operator = re.sub(r"[\s_]+", "_", operator.strip().casefold())
    operator = {"<>": "!=", "==": "=", "eq": "=", "ne": "!=", "neq": "!=",
                "gt": ">", "gte": ">=", "ge": ">=", "lt": "<", "lte": "<=", "le": "<="}.get(operator, operator)
    if isinstance(value, (list, tuple)):
        return {"=": "in", "!=": "not_in"}.get(operator, operator)
    return operator


def _scalar_filter_values(values):
    return isinstance(values, (list, tuple)) and all(type(value) in {str, bool, int, float} for value in values)


def _filter_values(operator, value):
    if operator in {"is_null", "is_not_null"}:
        return () if value is None else None
    if operator in {"in", "not_in", "between"}:
        if _scalar_filter_values(value) and (len(value) == 2 if operator == "between" else value):
            return tuple(value)
        return None
    return (value,) if _scalar_filter_values((value,)) else None


def _matches_values(expected_op, expected, actual_op, actual, info):
    # 调用者传入已拆开的取值序列，统一拦截嵌套容器和其他非标量值。
    if not (_scalar_filter_values(expected) and _scalar_filter_values(actual)):
        return False
    if expected_op in {"is_null", "is_not_null"}:
        return expected_op == actual_op
    if expected_op in {"=", "in", "!=", "not_in"}:
        positive = {"=", "in"}
        negative = {"!=", "not_in"}
        if not ((expected_op in positive and actual_op in positive)
                or (expected_op in negative and actual_op in negative)):
            return False
        def code(value):
            if type(value) in {int, bool} or isinstance(value, float) and value.is_integer():
                key = str(int(value))
                if key in info["enums"]:
                    return key
            return _enum_code(value, info)

        return {code(value) for value in expected} == {code(value) for value in actual}
    return expected_op == actual_op and tuple(actual) == tuple(expected)


def _options(analysis, scope, node, literal=_literal_value):
    """将同字段的等值析取识别为一条集合筛选。"""
    node = _unwrap(node)
    if not isinstance(node, exp.Or):
        return _predicate(node, literal)
    left = _options(analysis, scope, node.left, literal)
    right = _options(analysis, scope, node.right, literal)
    if (left and right and left[1] in {"=", "in"} and right[1] in {"=", "in"}
            and left[0] == right[0] and analysis.refs(scope, left[0])):
        return left[0], "in", left[2] + right[2]
    return None


def _filter_evidence(analysis, ref, operator, value, *, scopes=None, aggregate_filters=True, extra=()):
    conditions = (*analysis.conditions(filters=aggregate_filters, scopes=scopes), *extra)
    return _matching_filter_predicates(analysis, ref, operator, value, _filter_predicates(analysis, conditions))


def _filter_predicates(analysis, conditions):
    for scope, root in conditions:
        for term in _conjuncts(root):
            predicate = _options(analysis, scope, term) or _constant_join_filter(analysis, scope, term, root.parent)
            if predicate:
                yield scope, *predicate


def _matching_filter_predicates(analysis, ref, operator, value, predicates):
    info = _enum_info(analysis.catalog, ref)
    operator = _normalize_filter_operator(operator, value)
    values = _filter_values(operator, value)
    if values is None:
        return []
    return [(scope, column, op, actual) for scope, column, op, actual in predicates
            if analysis.refs(scope, column) == {ref}
            and _matches_values(operator, values, op, actual, info)]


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


_TIME_LITERAL = re.compile(r"(?:[0-9]{1,4}(?:-[0-9]{2}(?:-[0-9]{2})?)?|%[Ymd][%YmdQq0-9 -]*|-[Qq]|-01)")


def _sqlite_time_literals(analysis, scope, expression):
    """按 SQLite 的解释处理未解析为列的双引号日期、月份和格式串。"""
    def resolve(node):
        if (isinstance(node, exp.Column) and not node.table and node.this.args.get("quoted")
                and _TIME_LITERAL.fullmatch(node.name) and not analysis._sources_for(scope, node)
                and not any(item.alias.casefold() == node.name.casefold() for item in scope.expression.selects)):
            return exp.Literal.string(node.name)
        return node

    if any(column.this.args.get("quoted") for column in expression.find_all(exp.Column)):
        return expression.transform(resolve)
    return expression


def _strftime_format(node):
    if isinstance(node, exp.TimeToStr):
        return _literal_value(node.args.get("format"))
    if isinstance(node, exp.Anonymous) and node.name.casefold() == "strftime" and node.expressions:
        return _literal_value(node.expressions[0])
    return None


_QUARTER_MATH = {exp.Add: operator.add, exp.Sub: operator.sub, exp.Mul: operator.mul}
_QUARTER_COMPARISON = {
    exp.EQ: operator.eq, exp.NEQ: operator.ne, exp.GT: operator.gt, exp.GTE: operator.ge,
    exp.LT: operator.lt, exp.LTE: operator.le,
}


def _month_expression_value(node, month):
    """仅求值可静态核实的取月、算术及 CASE 分支。"""
    node = _unwrap(node)
    literal = _literal_value(node)
    if literal is not None:
        return literal
    if _strftime_format(node) == "%m" or (
        isinstance(node, exp.Substring) and _literal_value(node.args.get("start")) == 6
        and _literal_value(node.args.get("length")) == 2
    ):
        return f"{month:02d}"
    if isinstance(node, exp.Cast):
        data_type = exp.DataType.Type
        conversion = {data_type.INT: int, data_type.BIGINT: int, data_type.SMALLINT: int,
                      data_type.TEXT: str}.get(node.to.this)
        if conversion:
            return conversion(_month_expression_value(node.this, month))
    if isinstance(node, exp.Case):
        operand = _month_expression_value(node.this, month) if node.this is not None else None
        for branch in node.args["ifs"]:
            value = _month_expression_value(branch.this, month)
            if (value == operand if node.this is not None else bool(value)):
                return _month_expression_value(branch.args["true"], month)
        return _month_expression_value(node.args.get("default"), month)
    if isinstance(node, exp.In) and node.expressions:
        value = _month_expression_value(node.this, month)
        return any(value == _month_expression_value(item, month) for item in node.expressions)
    if type(node) in _QUARTER_MATH or isinstance(node, exp.Div):
        left, right = (int(value) if isinstance(value, str) else value for value in (
            _month_expression_value(node.this, month), _month_expression_value(node.expression, month),
        ))
        if isinstance(node, exp.Div):
            return int(left / right) if type(left) is int and type(right) is int else left / right
        return _QUARTER_MATH[type(node)](left, right)
    if type(node) in _QUARTER_COMPARISON:
        left = _month_expression_value(node.this, month)
        right = _month_expression_value(node.expression, month)
        if isinstance(left, str) != isinstance(right, str):
            # SQLite 将数值字面量和字符字面量按存储类型排序。
            left, right = (isinstance(left, str), left), (isinstance(right, str), right)
        return _QUARTER_COMPARISON[type(node)](left, right)
    if isinstance(node, (exp.And, exp.Or)):
        left = bool(_month_expression_value(node.this, month))
        right = bool(_month_expression_value(node.expression, month))
        return left and right if isinstance(node, exp.And) else left or right
    raise ValueError


def _quarter_expression(node):
    node = _unwrap(node)
    if not isinstance(node, (exp.Case, exp.Div, exp.Add, exp.Sub, exp.Cast)):
        return False
    try:
        periods = [str(_month_expression_value(node, month)) for month in range(1, 13)]
    except (ValueError, TypeError, ZeroDivisionError, OverflowError):
        return False
    return all(re.fullmatch(rf"(?:[Qq第])?{(index // 3) + 1}(?:季度)?", period)
               for index, period in enumerate(periods))


def _concat_parts(node):
    node = _unwrap(node)
    if isinstance(node, (exp.DPipe, exp.Concat)):
        for operand in (node.this, node.expression) if isinstance(node, exp.DPipe) else node.expressions:
            yield from _concat_parts(operand)
    else:
        yield node


def _time_grain(node):
    node = _unwrap(node)
    if isinstance(node, exp.Substring):
        if _literal_value(node.args.get("start")) == 1:
            return {4: "year", 7: "month", 10: "day"}.get(_literal_value(node.args.get("length")))
    if grain := {"%Y": "year", "%Y-%m": "month", "%Y-%m-%d": "day"}.get(_strftime_format(node)):
        return grain
    if _quarter_expression(node):
        return "quarter"
    if isinstance(node, (exp.DPipe, exp.Concat)):
        head, *tail = _concat_parts(node)
        if tail and (_time_grain(head) == "year" or _strftime_format(head) in {"%Y-Q", "%YQ", "%Y-"}) and (
            _quarter_expression(tail[-1]) and all(isinstance(part, exp.Literal) for part in tail[:-1])
        ):
            return "quarter"
    if isinstance(node, exp.Anonymous):
        if node.name.casefold() == "printf" and len(node.expressions) == 3:
            template, year, quarter = node.expressions
            if (_literal_value(template) in {"%s-Q%d", "%04d-Q%d"} and _time_grain(year) == "year"
                    and _quarter_expression(quarter)):
                return "quarter"
    if isinstance(node, (exp.Date, exp.TsOrDsToDate)):
        return "day"
    return None


def _calendar_part(node):
    node = _unwrap(node)
    while isinstance(node, exp.Cast):
        node = _unwrap(node.this)
    if _time_grain(node) == "year":
        return "year"
    if _strftime_format(node) == "%m" or (
        isinstance(node, exp.Substring) and _literal_value(node.args.get("start")) == 6
        and _literal_value(node.args.get("length")) == 2
    ):
        return "month"
    return None


def _shifted_time_expression(analysis, scope, expression, seen=frozenset()):
    for node in walk_in_scope(expression):
        if isinstance(node, exp.Anonymous):
            name = node.name.casefold()
            if name in {"date", "datetime", "strftime", "julianday", "unixepoch", "time"}:
                modifiers = node.expressions[2 if name == "strftime" else 1:]
                for modifier in modifiers:
                    value = _literal_value(_sqlite_time_literals(analysis, scope, modifier))
                    if not isinstance(value, str) or not re.fullmatch(
                        r"[+-]?0+(?:\.0+)?\s+(?:seconds?|minutes?|hours?|days?|months?|years?)|start of (?:day|month)",
                        value.casefold(),
                    ):
                        return True
        elif isinstance(node, exp.Column):
            origin_scope, origin = analysis.origin(scope, node)
            marker = (origin_scope, id(origin))
            if origin is not node and marker not in seen and _shifted_time_expression(
                analysis, origin_scope, origin, seen | {marker},
            ):
                return True
    return False


def _time_operand(analysis, scope, node, ref):
    if analysis.refs(scope, node) != {ref}:
        return False
    origin_scope, origin = analysis.origin(scope, node)
    origin = _sqlite_time_literals(analysis, origin_scope, origin)
    if isinstance(origin, exp.Column) or _time_grain(origin) in {"day", "month", "year"}:
        return True
    return isinstance(origin, exp.DPipe) and isinstance(origin.this, exp.Column) and _literal_value(origin.expression) == "-01"


def _snapshot_time_condition(checklist, catalog, condition, as_of):
    return condition.get("time_mode") == "as_of_snapshot" or _current_stock_snapshot(
        condition, [catalog.get_metric(item.get("metric_id")) or {} for item in _checklist_metrics(checklist, condition)],
        _current_as_of(catalog), as_of,
    )


def _strict_metric(item, checklist):
    return item.get("user_confirmed") is True or item.get("match") in {"exact", "alias"} and not any(
        entry.get("ambiguity_type") == "metric_conflict"
        and any(candidate.get("metric_id") == item.get("metric_id") for candidate in entry.get("candidates") or ())
        for entry in checklist.get("ambiguities") or ()
    )


def _names_time_field(checklist, condition, catalog):
    """原文写出目录登记的时间名称才算指定了时间字段。"""
    table, _, column = str(condition.get("time_event") or "").rpartition(".")
    entry = (catalog.get_field(table, column) or {}) if table else {}
    # 入口没有留下原文片段时，回到整句问题里找。
    text = str(condition.get("evidence_text") or checklist.get("question") or "") + str(condition.get("raw_text") or "")
    names = [name for name in (entry.get("business_name"), *(entry.get("aliases") or ())) if isinstance(name, str)]
    spoken = re.findall(r"(?:按照?|以)([\u4e00-\u9fff]{2,8}?(?:时间|日期|日))", text)
    return any(name in text for name in names if re.search(r"时间|日期|日$", name)) or any(
        phrase in name or name in phrase for phrase in spoken for name in names)


def _strict_time(checklist, condition, catalog):
    return (condition.get("user_confirmed") is True
            or ("time_event_explicit" not in condition and bool(condition.get("time_event")))
            or bool(condition.get("time_event_explicit")) and _names_time_field(checklist, condition, catalog)
            or any(_strict_metric(item, checklist) for item in _checklist_metrics(checklist, condition)))


def _soft_binding(item):
    return isinstance(item, dict) and item.get("match") in {"alias", "inferred"}


def _check_time_ranges(checklist, analysis, result, as_of, *, scopes=None, aggregate_filters=True, extra=(),
                       matched_snapshots=None):
    if scopes is None:
        scopes = analysis.outer_time_scopes()
    conditions_by_scope = {}
    for scope, root in (*analysis.conditions(filters=aggregate_filters, scopes=scopes), *extra):
        # WHERE、连接条件与各聚合筛选分别成组，避免拿另一指标的 CASE 边界凑成一组。
        local = conditions_by_scope.setdefault(scope, [])
        if isinstance(root.parent, (exp.Where, exp.Join)) and root.parent.parent is scope.expression:
            if not local:
                local.append([])
            local[0].extend(_conjuncts(root))
        else:
            if not local:
                local.append([])
            local.append(list(_conjuncts(root)))
    covered = set()
    for condition in checklist.get("time_conditions") or []:
        strict = _strict_time(checklist, condition, analysis.catalog)
        event = condition.get("time_event") if strict else None
        metric_items = _checklist_metrics(checklist, condition)
        if strict and not event:
            defaults = {(analysis.catalog.get_metric(item.get("metric_id")) or {}).get("default_time_field")
                        for item in metric_items if _strict_metric(item, checklist)} - {None}
            if len(defaults) == 1:
                event = next(iter(defaults))
        ref = _field_ref(analysis, event)
        start, end = condition.get("start"), condition.get("end_exclusive")
        mode = condition.get("time_mode") or "range"
        if _snapshot_time_condition(checklist, analysis.catalog, condition, as_of):
            continue
        if not (start or end or mode == "up_to_as_of" and condition.get("as_of")):
            result.add("V3", f"时间条件「{condition.get('raw_text') or '未命名'}」缺少可核实的起止日期。")
            continue
        start_day, end_day = _day(start), _day(end)
        if mode == "up_to_as_of" and end is None:
            reference = _day(condition.get("as_of") or as_of)
            end_day = reference + timedelta(days=1) if reference else None
        find_time_column = not event and (start_day is not None or end_day is not None)
        source = (checklist.get("requested_source") or {}).get("table")
        hinted_ref = _field_ref(analysis, condition.get("time_event"))
        date_table = source if find_time_column and hinted_ref and hinted_ref[0] == source else None
        single_day_snapshot = not strict and start_day is not None and end_day == start_day + timedelta(days=1)
        windows = {"prev_1_month": -1, "prev_1_quarter": -3, "prev_1_year": -12}
        metrics = {item.get(key) for item in metric_items for key in ("id", "metric_id")} - {None}
        starts = {start_day}
        calculations = [item for item in checklist.get("derived_calcs") or ()
                        if (not condition.get("applies_to_metrics") or not item.get("base_metric")
                            or metrics.intersection((item.get("base_metric"), item.get("compare_metric"))))]
        if start_day:
            starts.update(_shift_month(start_day, windows[item["extra_window_needed"]])
                          for item in calculations if item.get("extra_window_needed") in windows)
        prior = (_shift_month(start_day, -12), _shift_month(end_day, -12)) if start_day and end_day and any(
            item.get("calc_type") == "yoy" for item in calculations
        ) else None
        wrong_end = False
        combined_window, current, previous = set(), set(), set()
        for scope, (base, *conditional) in conditions_by_scope.items():
            for terms in (base, *([*base, *branch] for branch in conditional)):
                accepted_here, wrong_end_here = _ranges_in_terms(
                    analysis, scope, terms, ref, find_time_column, mode, start_day, end_day,
                    {prior[0]} if prior else starts, date_table=date_table, whole_validity=single_day_snapshot,
                )
                if prior:
                    combined_window |= accepted_here
                    current |= _ranges_in_terms(
                        analysis, scope, terms, ref, find_time_column, mode, start_day, end_day, {start_day},
                        date_table=date_table, whole_validity=single_day_snapshot,
                    )[0]
                    previous |= _ranges_in_terms(
                        analysis, scope, terms, ref, find_time_column, mode, prior[0], prior[1], {prior[0]},
                        date_table=date_table, whole_validity=single_day_snapshot,
                    )[0]
                else:
                    current |= accepted_here
                wrong_end |= wrong_end_here
        accepted = (combined_window or (current & previous)) if prior else current
        if (not accepted and not prior and calculations and len(starts) == 1 and start_day and end_day
                and any(isinstance(node, (exp.Lag, exp.Lead)) for node in analysis.tree.walk())):
            # 计算环比需要更早的基期。只放宽起点，终点仍须一致。
            for scope, (base, *conditional) in conditions_by_scope.items():
                for terms in (base, *([*base, *branch] for branch in conditional)):
                    accepted |= _ranges_in_terms(analysis, scope, terms, ref, find_time_column, mode, start_day, end_day,
                                                 starts, date_table=date_table, earlier_start=True, whole_validity=single_day_snapshot)[0]
            if accepted:
                result.base_period_end = start_day
        if not accepted and single_day_snapshot:
            # 指定某一天、来源是有效期表时，核对这一天有效的版本。
            snapshot = {"time_conditions": [{**condition, "time_mode": "as_of_snapshot", "time_event": None,
                                             "as_of": start_day.isoformat()}], "metrics": [],
                        "requested_source": checklist.get("requested_source")}
            if terms := _validity_snapshot_terms(snapshot, analysis, as_of, scopes=scopes):
                if matched_snapshots is not None:
                    matched_snapshots.update(terms)
                continue
        if not accepted or wrong_end and not find_time_column:
            label = event or ("目录中的时间字段" if find_time_column else "未映射时间字段")
            result.add("V3", f"SQL 中的时间条件与查询清单不一致：清单要求「{label}」范围为 "
                       f"[{start or '不限'}, {end or (end_day.isoformat() if end_day else '待确认')})，"
                       "请修正时间起止条件（注意带时分秒字段须用小于结束次日）。")
        covered.update(accepted)
    return covered


def _ranges_in_terms(analysis, scope, terms, ref, find_time_column, mode, start_day, end_day, starts, *, date_table=None,
                     earlier_start=False, whole_validity=False):
    bounds_by_column = {}
    accepted, wrong_end = set(), False
    predicates = []

    def literal(node):
        return _literal_value(_sqlite_time_literals(analysis, scope, node))

    for term in terms:
        if isinstance(term, exp.Between):
            predicates.extend((term.this, op, (literal(bound),))
                              for op, bound in zip((">=", "<="), list(term.iter_expressions())[1:3]))
        elif predicate := _predicate(term, literal):
            predicates.append(predicate)
    for predicate in predicates:
        operand, op, values = predicate
        if len(values) != 1 or op not in {"=", ">=", ">", "<", "<="}:
            continue
        column = ref
        if find_time_column:
            refs = analysis.refs(scope, operand)
            if len(refs) != 1:
                continue
            column = next(iter(refs))
            # 问某一天的状态须看整段有效期；问一段时间内的变更，按生效日统计是对的。
            interval = _validity_interval(analysis, column[0]) if whole_validity else None
            if interval and column[1] in (interval["valid_from"], interval["valid_to"]):
                continue
            if date_table and column[0] != date_table:
                continue
        if column is None or not _time_operand(analysis, scope, operand, column):
            continue
        metadata = analysis.catalog.get_field(*column) or {}
        native_grain = metadata.get("time_grain")
        if find_time_column and (not is_business_time(metadata)
                                 or metadata.get("status") == "deprecated"):
            continue
        value = values[0]
        origin_scope, origin = analysis.origin(scope, operand)
        grain = _time_grain(_sqlite_time_literals(analysis, origin_scope, origin))
        year_operand = grain == "year" and re.fullmatch(r"[0-9]{4}", str(value))
        if year_operand:
            value = f"{value}-01-01"
        boundary = _midnight_boundary(value)
        if not boundary:
            continue
        month_operand = grain == "month" or native_grain == "month" and isinstance(origin, exp.Column)
        if month_operand != (len(value) == 7):
            continue
        if grain == "year" and not year_operand:
            continue
        if (op == "<=" and native_grain in {"timestamp", "datetime"}
                and isinstance(origin, exp.Column) and len(value) == 10):
            wrong_end = True
        lower, upper = bounds_by_column.setdefault(column, ([], []))
        subsequent = None
        if op == "=" or (op in {">", "<="} and (month_operand or year_operand)):
            try:
                subsequent = (_shift_month(boundary, 12 if year_operand else 1) if year_operand or month_operand
                              else boundary + timedelta(days=1))
            except (ValueError, OverflowError):
                continue
        if op == "=":
            if grain == "day" or native_grain in {"day", "date"} or month_operand or year_operand:
                lower.append((boundary, ">="))
                upper.append((subsequent, "<"))
            continue
        if op == "<=" and (month_operand or year_operand):
            boundary, op = subsequent, "<"
        elif op == ">" and (month_operand or year_operand):
            boundary, op = subsequent, ">="
        (lower if op in {">=", ">"} else upper).append((boundary, op))
    for column, (lower, upper) in bounds_by_column.items():
        lower_ok = start_day is None and mode == "up_to_as_of" or (
            bool(lower) and start_day is not None and (
                max(lower) in {(day, ">=") for day in starts} or earlier_start and max(lower)[0] < start_day)
            and all(op != ">" or boundary < max(lower)[0] for boundary, op in lower)
        )
        upper_ok = bool(upper) and end_day is not None and min(upper) == (end_day, "<")
        if lower_ok and upper_ok:
            accepted.add(column)
    return accepted, wrong_end


def _checklist_metrics(checklist, condition):
    applies = condition.get("applies_to_metrics")
    return [metric for metric in checklist.get("metrics") or []
            if not applies or metric.get("id") in applies or metric.get("metric_id") in applies]


def _canonical_expression(analysis, scope, expression):
    scope, expression = analysis.origin(scope, _unwrap(expression))

    def resolve(node):
        if isinstance(node, exp.Column):
            refs = analysis.refs(scope, node)
            if len(refs) == 1:
                table, name = next(iter(refs))
                return exp.column(name, table=table)
        return _unwrap(node)

    return expression.transform(resolve).sql(dialect="sqlite", normalize=True)


def _time_filter_nodes(analysis, scope, root):
    for term in walk_in_scope(root):
        if not isinstance(term, (*_OPERATORS, exp.Between, exp.In)):
            continue
        refs = {ref for ref in analysis.refs(scope, term)
                if is_business_time(analysis.catalog.get_field(*ref))}
        if not refs:
            continue
        # 目录关联中的有效期两端通常与另一列比较，不构成用户日期窗口。
        detected = _sqlite_time_literals(analysis, scope, term)
        values = [value for value in detected.find_all(exp.Literal) if value.is_string]
        functions = any(
            isinstance(node, (exp.Date, exp.CurrentDate, exp.CurrentTimestamp, exp.TsOrDsToDate))
            or isinstance(node, exp.Anonymous) and node.name.casefold() in {"date", "datetime", "julianday", "unixepoch"}
            for node in walk_in_scope(term)
        )
        transformed_time = any(_time_grain(node) in {"year", "month", "quarter", "day"}
                               for node in walk_in_scope(detected))
        if (any(_day(value.this) or re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}", value.this) for value in values)
                or functions and len(refs) == 1
                or transformed_time and any(re.fullmatch(r"[0-9]{4}(?:-Q[1-4])?", str(value.this))
                                            for value in detected.find_all(exp.Literal))):
            yield term, refs


def _date_signature(analysis, scope, term):
    term = _sqlite_time_literals(analysis, scope, term)

    def canonical(node):
        if isinstance(node, exp.Anonymous) and node.name.casefold() == "date" and len(node.expressions) == 2:
            day, shift = map(_literal_value, node.expressions)
            count = re.fullmatch(r"([+-]\d+)\s+days?", shift, re.I) if isinstance(shift, str) else None
            if count and (boundary := _day(day)):
                try:
                    node = exp.Literal.string((boundary + timedelta(days=int(count[1]))).isoformat())
                except (ValueError, OverflowError):
                    pass
        return _canonical_expression(analysis, scope, node)

    op = _OPERATORS.get(type(term))
    if op:
        left, right = term.left, term.right
        if not analysis.refs(scope, left) and analysis.refs(scope, right):
            left, right, op = right, left, _REVERSE[op]
        return f"{canonical(left)} {op} {canonical(right)}"
    return canonical(term)


def _registered_interval_comparison(analysis, scope, term):
    if type(term) not in _OPERATORS:
        return False
    left, right = analysis.refs(scope, term.left), analysis.refs(scope, term.right)
    if len(left) != 1 or len(right) != 1:
        return False
    lhs, rhs = next(iter(left)), next(iter(right))
    for event, edge in ((lhs, rhs), (rhs, lhs)):
        if event[0] == edge[0]:
            continue
        relation = _relation(analysis, event[0], edge[0]) or {}
        interval = relation.get("valid_interval") or {}
        if (interval and relation.get("valid_interval_table", edge[0]) == edge[0]
                and relation.get("time_table", event[0]) == event[0]
                and edge[1] in {interval["valid_from"], interval["valid_to"]}
                and (analysis.catalog.get_field(*event) or {}).get("time_grain")):
            return True
    return False


def _date_signatures(analysis):
    return {_date_signature(analysis, scope, term)
            for scope, root in analysis.conditions(filters=True)
            for term, _ in _time_filter_nodes(analysis, scope, root)}


def _validity_interval(analysis, table):
    """读取目录登记的有效期。没有登记的表不按列名推断。"""
    return (analysis.catalog.get_table(table) or {}).get("validity_interval")


def _validity_snapshot_terms(checklist, analysis, as_of, result=None, *, scopes=None):
    """返回符合登记边界的有效期条件。列用对而比较符不符时，在 result 中写明应有写法。"""
    allowed = set()
    for item in checklist.get("time_conditions") or ():
        if item.get("time_mode") != "as_of_snapshot" or not (observed := _day(item.get("as_of") or as_of)):
            continue
        event = _field_ref(analysis, item.get("time_event"))
        requested = (checklist.get("requested_source") or {}).get("table")
        tables = {requested or event[0]} if requested or event else {
            _main_table(analysis.catalog.get_metric(metric.get("metric_id")) or {})
            for metric in _checklist_metrics(checklist, item)
        } - {None}
        for scope, root in analysis.conditions(scopes=scopes):
            if not isinstance(root.parent, exp.Where):
                continue
            from_clause = scope.expression.args.get("from_") or scope.expression.args.get("from")
            source = analysis.sources[scope].get(from_clause.this.alias_or_name.casefold()) if from_clause else None
            mains = tables or (analysis.source_tables(source) if source is not None else set())
            by_binding = {}
            for node in _conjuncts(root):
                term, null_check = _nullable_boundary(node)
                if term is None or not (predicate := _predicate(
                    term, lambda value: _literal_value(_sqlite_time_literals(analysis, scope, value)),
                )):
                    continue
                operand, op, values = predicate
                ref = _interval_operand(analysis, scope, operand)
                if (not ref or ref[0][0] not in mains or op not in {"<", "<=", ">=", ">"}
                        or len(values) != 1 or _midnight_boundary(values[0]) != observed):
                    continue
                if null_check is not None and _interval_operand(analysis, scope, null_check.this) != ref:
                    continue
                (table, column), binding = ref
                by_binding.setdefault((table, binding), {}).setdefault(column, []).append((term, op, null_check))
            for (table, _), terms in by_binding.items():
                interval = _validity_interval(analysis, table)
                if not interval or terms.keys().isdisjoint((interval["valid_from"], interval["valid_to"])):
                    continue
                misused = []
                for key, expected in (("valid_from", "<=" if interval["from_inclusive"] else "<"),
                                      ("valid_to", ">=" if interval["to_inclusive"] else ">")):
                    column = interval[key]
                    nullable = (analysis.catalog.get_field(table, column) or {}).get("nullable")
                    # 空值写法只对允许为空的列有影响，须与目录登记的长期有效表示一致。
                    open_end = key == "valid_to" and interval["open_end_null"]
                    if column not in terms or any(op != expected or nullable and (null_check is not None) != open_end
                                                  for _, op, null_check in terms[column]):
                        misused.append(f"{column} {expected} 观测日"
                                       + ("（或为空）" if nullable and open_end else ""))
                if misused and result is None:
                    continue
                if misused:
                    result.add("V3", f"「{(analysis.catalog.get_table(table) or {}).get('name') or table}」的有效期条件"
                               f"与目录登记不符，应写成 {'、'.join(misused)}，请修正后重试。")
                # 写错的边界已单独说明，不再要求移除，以免与上面的提示相反。
                allowed.update((scope, id(term)) for key in ("valid_from", "valid_to")
                               for term, _, _ in terms.get(interval[key], ()))
    return allowed


def _snapshot_requirements(checklist, analysis, result, as_of):
    allowed = set()
    actual = None
    required_measures = None
    current_as_of = _current_as_of(analysis.catalog)
    for metric in checklist.get("metrics") or ():
        snapshots = [item for item in checklist.get("time_conditions") or ()
                     if item.get("time_mode") == "as_of_snapshot" and metric in _checklist_metrics(checklist, item)]
        card = analysis.catalog.get_metric(metric.get("metric_id")) or {}
        if not card:
            continue
        observed_days = {item.get("as_of") or as_of for item in snapshots} or {current_as_of}
        for observed in observed_days:
            historical = observed != current_as_of and bool(snapshots)
            if historical and (_day(observed) is None or observed > current_as_of):
                result.add("V3", "快照观测日无效或晚于当前观测日。")
                continue
            if not historical and not any(
                card.get(key) for key in ("base_where", "custom_sql")
            ) and not card.get("depends_on"):
                continue
            sample = {"metrics": [metric], "time_conditions": (
                [{"time_mode": "as_of_snapshot", "as_of": observed}] if historical else []
            )}
            try:
                compiled = compile_direct_metric(sample, analysis.catalog, as_of=current_as_of)
                expected = _SQLAnalysis(sqlglot.parse_one(compiled["sql"], read="sqlite"), analysis.catalog)
            except DirectCompilationError:
                if historical:
                    result.add("V3", "目录中没有与所选指标和观测日匹配的历史快照配置。")
                continue
            predicates = _date_signatures(expected)
            allowed.update(predicates)
            if historical:
                if actual is None:
                    actual = _date_signatures(analysis)
                scope = expected.scopes[-1]
                measure = _canonical_expression(expected, scope, scope.expression.selects[-1].unalias())
                if required_measures is None:
                    required_measures = {_canonical_expression(analysis, current, node.unalias())
                                         for current in analysis.active_scopes for node in current.expression.selects}
                if predicates - actual or measure not in required_measures:
                    result.add("V3", f"SQL 未体现指标在 {observed} 的目录历史快照口径。")
    return allowed


def _metric_time_cards(catalog, metric_id):
    pending, seen = [(metric_id, False)], set()
    while pending:
        identifier, component = pending.pop()
        if identifier in seen or not (card := catalog.get_metric(identifier)):
            continue
        seen.add(identifier)
        yield card, component
        pending.extend((child, True) for child in (
            *(card.get("depends_on") or ()), card.get("numerator_id"), card.get("denominator_id"),
        ) if child)


def _registered_time_signatures(card, catalog, bindings):
    def terms(value):
        return [value] if isinstance(value, str) else list(value or ())

    def query(source, predicates):
        if source and predicates:
            return f"SELECT 1 FROM {source} WHERE " + " AND ".join(f"({item})" for item in predicates)
        return None

    table = (card.get("source_table") or (card.get("default_time_field") or "").rpartition(".")[0]
             or next(iter(card.get("primary_tables") or ()), None))
    statements = (
        query(sql_identifier(table) if table else None, terms(card.get("base_where"))),
        card.get("custom_sql"),
    )
    allowed = set()
    for statement in filter(None, statements):
        try:
            tree = sqlglot.parse_one(statement, read="sqlite")
        except SqlglotError:
            continue
        tree = tree.transform(lambda node: exp.Literal.string(bindings[node.name])
                              if isinstance(node, exp.Placeholder) and bindings.get(node.name) else node)
        template = _SQLAnalysis(tree, catalog)
        allowed.update(_date_signatures(template))
        allowed.update(_fixed_signature(template, scope, term, bindings.get("as_of") or DEFAULT_AS_OF)
                       for scope, root in template.conditions(filters=True)
                       for term, _ in _time_filter_nodes(template, scope, root))
    return allowed


def _component_time_terms(analysis, groups, periods):
    allowed = set()
    for (scope, _), (root, conditions) in groups.items():
        conjuncts = {id(term) for term in _conjuncts(root)}
        for ref, bounds in periods.items():
            terms = [term for term, refs in conditions if refs == {ref} and id(term) in conjuncts]
            for start, end in bounds:
                singles, remaining = [], []
                for term in terms:
                    accepted, wrong_end = _ranges_in_terms(
                        analysis, scope, [term], ref, False, "range", start, end, {start},
                    )
                    (singles if accepted and not wrong_end else remaining).append(term)
                allowed.update((scope, id(term)) for term in singles)
                for window in combinations(remaining, 2):
                    accepted, wrong_end = _ranges_in_terms(
                        analysis, scope, window, ref, False, "range", start, end, {start},
                    )
                    if accepted and not wrong_end:
                        allowed.update((scope, id(term)) for term in window)
    return allowed


def _aligned_time_terms(checklist, analysis, groups, matched_events):
    if not matched_events or not groups:
        return set()
    windows = [
        (event, start, end) for item in checklist.get("time_conditions") or ()
        if item.get("time_mode") != "as_of_snapshot"
        and (start := _midnight_boundary(item.get("start"))) and (end := _midnight_boundary(item.get("end_exclusive")))
        and start < end and (event := _field_ref(analysis, item.get("time_event"))) in matched_events
    ]
    if not windows:
        return set()
    periods = {}
    differences = ((scope, node) for scope, node in _projected_nodes(analysis)
                   if isinstance(node, exp.Sub) and all(_aggregate_value(analysis, scope, operand)
                                                       for operand in (node.left, node.right)))
    for scope, expression in (*_ratio_divisions(analysis, scalar_cte_only=True), *differences):
        components = []
        for operand in (expression.this, expression.expression):
            sources = {origin for origin, *_ in _comparison_measures(analysis, scope, operand, None)}
            if len(sources) != 1:
                break
            source = next(iter(sources))
            if not _scalar_aggregate(source) or len(analysis.sources[source]) != 1:
                break
            table = next(iter(analysis.sources[source].values()))
            if not isinstance(table, exp.Table):
                break
            name = table.name.casefold()
            default = (analysis.catalog.get_table(name) or {}).get("default_time_field")
            defaults = {event for event, _, _ in windows if event[0] == name} or {
                ref for item in checklist.get("metrics") or ()
                if (ref := _field_ref(analysis, (analysis.catalog.get_metric(item.get("metric_id")) or {})
                                      .get("default_time_field"))) and ref[0] == name
            }
            if not defaults and default:
                defaults.add(_field_ref(analysis, default if "." in default else f"{name}.{default}"))
            if len(defaults) != 1 or None in defaults:
                break
            components.append((source, next(iter(defaults))))
        if len(components) != 2:
            continue
        (left, left_ref), (right, right_ref) = components
        joins = scope.expression.args.get("joins", ())
        if left_ref[0] == right_ref[0]:
            continue
        pair = {left_ref[0], right_ref[0]}
        relation_kinds = {edge.get("relation_kind", "") for edge in analysis.catalog._data["relations"]["relations"]
                          if {edge["from_table"], edge["to_table"]} == pair}
        if isinstance(expression, exp.Div):
            if (set(analysis.sources[scope].values()) != {left, right}
                    or len(joins) != 1 or joins[0].kind not in {"", "CROSS"}
                    or any(joins[0].args.get(key) for key in ("on", "using", "side", "method"))
                    or any(kind.startswith("foreign_key") for kind in relation_kinds)):
                continue
        elif ("dws_aggregation" not in relation_kinds
              and not any(item.get("calc_type") == "difference" for item in checklist.get("derived_calcs") or ())):
            continue
        for (primary, primary_ref), (secondary, secondary_ref) in (components, components[::-1]):
            where = primary.expression.args.get("where")
            if where is None:
                continue
            for event, start, end in windows:
                if event != primary_ref:
                    continue
                accepted, wrong_end = _ranges_in_terms(
                    analysis, primary, tuple(_conjuncts(where.this)), event, False, "range", start, end, {start},
                )
                if accepted and not wrong_end:
                    periods.setdefault(secondary, {}).setdefault(secondary_ref, set()).add((start, end))
    allowed = set()
    for scope, scoped_periods in periods.items():
        where = scope.expression.args.get("where")
        key = (scope, id(where.this)) if where is not None else None
        if key in groups:
            allowed.update(_component_time_terms(analysis, {key: groups[key]}, scoped_periods))
    return allowed


_PERIOD_LABEL = re.compile(r"(19\d{2}|20\d{2})(?:[-年]?(?:Q|第)?([1-4])(?:季度)?|[-年](\d{2}|\d(?=月))月?(?:-?(\d{2})日?)?)?年?")


def _period_label_start(value):
    """识别结果里的周期标签，如 2025-Q4、2025年第4季度、2025-12。"""
    match = _PERIOD_LABEL.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return None
    year, quarter, month, day = match.groups()
    try:
        return date(int(year), int(quarter) * 3 - 2 if quarter else int(month or 1), int(day or 1))
    except ValueError:
        return None


def _check_base_period_rows(result, execution_result):
    period_start = result.base_period_end
    if period_start and any((start := _period_label_start(value)) and start < period_start
                     for row in (execution_result or {}).get("rows") or () for value in row):
        result.add("V3", f"结果里还有 {period_start.isoformat()} 之前的周期。基期只用于计算对比，请在最外层只保留所问周期。")


def _check_observation_bounds(result, analysis, connector, execution_result):
    """去掉“截至观测日”的上限后结果不变，才说明它没有改变统计范围。"""
    if connector is None or not result.observation_terms:
        return
    fields = "、".join(sorted({_physical_field(ref) for _, ref in result.observation_terms}))
    texts = {term.sql(dialect="sqlite") for term, _ in result.observation_terms}
    tree = analysis.tree.transform(
        lambda node: exp.true() if isinstance(node, exp.Predicate) and node.sql(dialect="sqlite") in texts else node
    )
    try:
        unbounded = connector.execute_readonly(tree.sql(dialect="sqlite"))
    except (SQLExecutionError, sqlite3.Error):
        unbounded = None
    rows = lambda value: sorted(repr(tuple(row)) for row in (value or {}).get("rows") or ())
    if unbounded is None or rows(unbounded) != rows(execution_result):
        result.add("V3", f"「{fields}」截至观测日的条件改变了结果，可能排除了该日期为空的记录，请移除这个条件。")


def _observation_bound(analysis, scope, term, ref, as_of):
    """截至观测日（含当天），或取观测日当天的快照，不改变统计范围。"""
    spec = _predicate(term, lambda node: _literal_value(_sqlite_time_literals(analysis, scope, node)))
    observed = _day(as_of)
    if not spec or not observed or len(spec[2]) != 1 or not _time_operand(analysis, scope, spec[0], ref):
        return False
    value = str(spec[2][0])
    op = spec[1]
    if op == "=":
        table = analysis.catalog.get_table(ref[0]) or {}
        metadata = analysis.catalog.get_field(*ref) or {}
        return (value == as_of and not table.get("validity_interval") and not table.get("default_time_field")
                and is_business_time(metadata) and metadata.get("time_grain") == "date")
    if op == "<":
        return _midnight_boundary(value) == observed + timedelta(days=1)
    if op != "<=":
        return False
    if value == as_of:
        return True
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return False
    return (moment.tzinfo is None and moment.date() == observed
            and moment.time().isoformat(timespec="seconds") == "23:59:59")


def _observation_cutoff(analysis, scope, term, ref, as_of, periods):
    def literal(node):
        if isinstance(node, exp.Anonymous) and node.name.casefold() == "date" and len(node.expressions) == 2:
            day, shift = (_literal_value(_sqlite_time_literals(analysis, scope, arg)) for arg in node.expressions)
            if day == as_of and isinstance(shift, str) and re.fullmatch(r"\+1\s+days?", shift, re.I):
                if observed := _day(as_of):
                    return (observed + timedelta(days=1)).isoformat()
        return _literal_value(_sqlite_time_literals(analysis, scope, node))

    spec = _predicate(term, literal)
    if not spec:
        return False
    operand, op, values = spec
    observed = _day(as_of)
    if not observed or len(values) != 1 or not _time_operand(analysis, scope, operand, ref):
        return False
    boundary = _midnight_boundary(values[0])
    tomorrow = observed + timedelta(days=1)
    if (op, boundary) not in {("<", observed), ("<=", observed), ("<", tomorrow)}:
        return False
    return all((end := _day(period.get("end_exclusive"))) is None or end <= boundary for period in periods)


def _check_times(checklist, analysis, result, as_of):
    snapshot_terms = set()
    matched_events = _check_time_ranges(checklist, analysis, result, as_of, matched_snapshots=snapshot_terms)
    requested_fields = set(matched_events)
    requested_fields.update(ref for item in checklist.get("time_conditions") or ()
                            if _strict_time(checklist, item, analysis.catalog)
                            and not _snapshot_time_condition(checklist, analysis.catalog, item, as_of)
                            and (ref := _field_ref(analysis, item.get("time_event"))))
    child_scopes, joined_children, relative_terms = set(), {}, set()
    for condition in checklist.get("exists_conditions") or ():
        target = (condition.get("target_table") or "").casefold()
        parsed_periods = [item for item in condition.get("time_conditions") or () if item.get("span")]
        if parsed_periods:
            _check_time_ranges({"time_conditions": parsed_periods}, analysis, result, as_of,
                               scopes=analysis.active_scopes)
        for local, extra, _, _ in (*_subquery_existence_paths(analysis, condition, target),
                                   *_joined_existence_paths(analysis, condition, target)):
            child_scopes.update(local)
            if window := _requested_event_window(condition):
                main_refs, inner_refs = _exists_event_refs(analysis, checklist, condition, target, (), "after_main")
                relative_terms.update(_relative_event_terms(
                    analysis, (*analysis.conditions(scopes=local), *extra), main_refs, inner_refs, window,
                ))
            for scope, _ in extra:
                joined_children.setdefault(scope, set()).add(target)
    strict_metrics = [item for item in checklist.get("metrics") or () if _strict_metric(item, checklist)]
    allowed = _snapshot_requirements({**checklist, "metrics": strict_metrics}, analysis, result, as_of)
    snapshot_terms.update(_validity_snapshot_terms(checklist, analysis, as_of, result))
    for item in checklist.get("time_conditions") or ():
        observed = _day(item.get("as_of") or as_of)
        if (item.get("time_mode") != "as_of_snapshot" or not observed
                or any(metric in strict_metrics for metric in _checklist_metrics(checklist, item))
                or observed.isoformat() == _current_as_of(analysis.catalog)):
            continue
        if observed.isoformat() > _current_as_of(analysis.catalog):
            result.add("V3", "快照观测日晚于当前观测日。")
            continue
        snapshot = {**checklist, "metrics": strict_metrics, "time_conditions": [
            item if _strict_time(checklist, item, analysis.catalog) else {**item, "time_event": None},
        ]}
        if not _validity_snapshot_terms(snapshot, analysis, as_of, result):
            period = {**item, "time_mode": "up_to_as_of", "start": None, "end_exclusive": None, "as_of": observed.isoformat()}
            _check_time_ranges({**checklist, "time_conditions": [period]}, analysis, result, as_of)
    if not strict_metrics and not any(
        item.get("user_confirmed") is True or item.get("time_event_explicit", bool(item.get("time_event")))
        for item in checklist.get("time_conditions") or ()
    ):
        return
    component_periods = {}
    for metric in checklist.get("metrics") or ():
        periods = [period for period in checklist.get("time_conditions") or ()
                   if metric in _checklist_metrics(checklist, period)]
        for card, component in _metric_time_cards(analysis.catalog, metric.get("metric_id")):
            for period in periods or ({},):
                start, end = period.get("start"), period.get("end_exclusive")
                if _snapshot_time_condition(checklist, analysis.catalog, period, as_of):
                    start = end = None
                allowed.update(_registered_time_signatures(card, analysis.catalog, {
                    "as_of": period.get("as_of") or as_of, "period_start": start, "period_end": end,
                }))
                ref = _field_ref(analysis, card.get("default_time_field"))
                if ref and (component or ref[0] != _main_table(card)) and _day(start) and _day(end):
                    component_periods.setdefault(ref, set()).add((_day(start), _day(end)))
    explicit_filters = set()
    for condition in [*(checklist.get("filters") or ()), *(
        item for exists in checklist.get("exists_conditions") or () for item in exists.get("filters") or ()
    )]:
        if not isinstance(condition, dict):
            continue
        ref = _field_ref(analysis, condition.get("field"))
        if ref:
            explicit_filters.update((scope, _canonical_expression(analysis, scope, operand), op, values)
                                    for scope, operand, op, values in _filter_evidence(
                                        analysis, ref, condition.get("operator"), condition.get("value"),
                                    ))
    snapshot_fields = {ref for item in checklist.get("time_conditions") or ()
                       if _snapshot_time_condition(checklist, analysis.catalog, item, as_of)
                       and (ref := _field_ref(analysis, item.get("time_event")))}
    known_events = set(requested_fields)
    for item in checklist.get("metrics") or ():
        card = analysis.catalog.get_metric(item.get("metric_id")) or {}
        if ref := _field_ref(analysis, card.get("default_time_field")):
            known_events.add(ref)
    anchor_tables = {ref[0] for ref in known_events}
    for scope in analysis.active_scopes:
        for expression in (*scope.expression.selects, *analysis.group_expressions(scope)):
            known_events.update(analysis.refs(scope, expression))
    date_groups = {}
    for scope, root in analysis.conditions(filters=True):
        for term in _conjuncts(root):
            if type(term) in _OPERATORS and analysis.refs(scope, term.left) and analysis.refs(scope, term.right):
                known_events.update(analysis.refs(scope, term))
        if scope in child_scopes:
            continue
        for term, refs in _time_filter_nodes(analysis, scope, root):
            unexpected = {ref for ref in refs - requested_fields if ref[0] not in joined_children.get(scope, ())
                          and is_business_time(analysis.catalog.get_field(*ref))}
            if (not unexpected or (scope, id(term)) in snapshot_terms or (scope, id(term)) in relative_terms
                    or _registered_interval_comparison(analysis, scope, term)
                    or _date_signature(analysis, scope, term) in allowed
                    or _fixed_signature(analysis, scope, term, as_of) in allowed):
                continue
            if (spec := _predicate(term)) and (
                scope, _canonical_expression(analysis, scope, spec[0]), spec[1], spec[2]
            ) in explicit_filters:
                continue
            date_groups.setdefault((scope, id(root)), (root, []))[1].append((term, unexpected))
    allowed_terms = _component_time_terms(analysis, date_groups, component_periods)
    allowed_terms.update(_aligned_time_terms(checklist, analysis, date_groups, matched_events))
    dated_terms = [(scope, term, refs) for (scope, _), (_, terms) in date_groups.items()
                   for term, refs in terms if (scope, id(term)) not in allowed_terms]
    for scope, term, unexpected in dated_terms:
        if len(unexpected) == 1:
            ref = next(iter(unexpected))
            if not strict_metrics and _observation_bound(analysis, scope, term, ref, as_of):
                result.observation_terms = (*result.observation_terms, (term, ref))
                continue
            from_clause = scope.expression.args.get("from_") or scope.expression.args.get("from")
            source = analysis.sources[scope].get(from_clause.this.alias_or_name.casefold()) if from_clause else None
            local_tables = analysis.source_tables(source) if source is not None else set()
            scope_tables = {table for src in analysis.sources[scope].values() for table in analysis.source_tables(src)}
            if (ref[0] in (anchor_tables or local_tables or scope_tables) or (ref[0] in scope_tables and any(
                item.get("as_of") for item in checklist.get("time_conditions") or ()
            ))) and (ref in known_events - snapshot_fields
                    and sum(ref in refs for _, _, refs in dated_terms) == 1 and _observation_cutoff(
                analysis, scope, term, ref, as_of, checklist.get("time_conditions") or (),
            )):
                continue
        result.add("V3", f"SQL 对「{'、'.join(sorted(map(_physical_field, unexpected)))}」添加了清单未要求的日期范围，"
                   "请移除额外日期筛选。")


def _semijoin_links(analysis, outer, inner, term, local, *, check_interval=False):
    boundary, links = {}, {}
    conditions = [(scope, root) for scope, root in analysis.conditions(scopes=local)
                  if not (isinstance(root.parent, exp.Join) and root.parent.side in {"LEFT", "RIGHT", "FULL"})]

    def add_keys(edges, left_scope, left, right_scope, right):
        if not (_key_expression(analysis, left_scope, left) and _key_expression(analysis, right_scope, right)):
            return
        left_refs, right_refs = analysis.refs(left_scope, left), analysis.refs(right_scope, right)
        if len(left_refs) == len(right_refs) == 1:
            (parent, parent_column), (child, child_column) = next(iter(left_refs)), next(iter(right_refs))
            if check_interval and (relation := _relation(analysis, parent, child)) and relation.get("valid_interval"):
                history, event_table = relation["valid_interval_table"], relation["time_table"]
                lhs, rhs = _interval_operand(analysis, left_scope, left), _interval_operand(analysis, right_scope, right)
                if not lhs or not rhs:
                    return
                event_binding, history_binding = (lhs[1], rhs[1]) if event_table == parent else (rhs[1], lhs[1])
                if not _contains_interval(analysis, conditions, (event_table, relation["time_field"]),
                                          history, relation["valid_interval"], {history_binding}, {event_binding}):
                    return
            edges.setdefault((parent, child), set()).add((parent_column, child_column))

    if isinstance(term, exp.In) and len(inner.expression.selects) == 1:
        add_keys(boundary, outer, term.this, inner, inner.expression.selects[0].unalias())
    for scope, predicate in conditions:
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


def _semijoin_key_path(analysis, boundary, links, target, hint, *, foreign_keys_only=False, temporal_target=False):
    def catalog_edges(edges):
        for (parent, child), keys in edges.items():
            relation = _relation(analysis, parent, child)
            if (relation and (not foreign_keys_only or relation.get("relation_kind", "").startswith("foreign_key"))
                    and (not temporal_target or child != target or relation.get("valid_interval_table") == target)):
                required = {(pair["from_column"], pair["to_column"]) for pair in relation["join_columns"]}
                if required and required <= keys:
                    event = None
                    if temporal_target and child == target:
                        interval = relation["valid_interval"]
                        event = ((relation["time_table"], relation["time_field"]),
                                 {interval["valid_from"], interval["valid_to"]})
                    yield parent, child, any(hint in pair for pair in required), event

    hint = hint.rsplit(".", 1)[-1].casefold() if isinstance(hint, str) else ""
    internal = list(catalog_edges(links))
    pending = [(child, matched, event) for _, child, matched, event in catalog_edges(boundary)]
    seen = set()
    while pending:
        table, matched, event = pending.pop()
        if (table, matched) in seen:
            continue
        if table == target:
            if matched or not hint:
                return event if temporal_target else True
            continue
        seen.add((table, matched))
        pending.extend((child, matched or edge_matches, event)
                       for parent, child, edge_matches, event in internal if parent == table)
    return False


def _field_texts(catalog, ref):
    field = catalog.get_field(*ref) or {}
    return (field.get("business_name"), *(field.get("aliases") or []), field.get("description"))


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
    field_terms = _field_texts(catalog, ref)
    if (operator, values) in {(">", (0,)), (">=", (1,))} and not re.search(r"\d", raw):
        return _mentions_quantity(catalog, ref, raw) and (
            operator == ">" or "INT" in catalog.get_field(*ref).get("type", "").upper()
        )
    return (operator in {"=", "in", ">", ">=", "<", "<="} and bool(values)
            and _shares_term(predicate, field_terms) and all(map(mentioned, values)))


def _mentions_quantity(catalog, ref, raw):
    field = catalog.get_field(*ref) or {}
    term = re.sub(r"^(?:(?:是否|曾经|曾|已经)?(?:出现过|发生过|有过|存在)|曾经)+", "", _text(raw))
    return (field.get("semantic_role") == "measure" and len(term) >= 2 and not re.search(r"\d", term)
            and any(name and _has_term(term, _text(name)) for name in _field_texts(catalog, ref)))


def _fixed_event_enum(catalog, target, predicate):
    """由目录表别名定位主体，再用指标名称和唯一固定枚举确定事件状态。"""
    table = catalog.get_table(target) or {}
    raw = _text(predicate)
    variants = {raw, re.sub(r"(?<=[\u4e00-\u9fff])[过了](?=[\u4e00-\u9fff])", "", raw)}
    subjects = {_text(name) for name in (table.get("name"), *table.get("aliases", ()))
                if name and len(_text(name)) >= 2}
    actions = {phrase.replace(subject, "", 1).strip("的") for phrase in variants for subject in subjects
               if _has_term(subject, phrase)}
    actions = {action for action in actions if len(action) >= 2}
    if not actions:
        return set()
    actions.update(word for action in tuple(actions) for word in catalog._synonyms(action))
    matches = set()
    for card in catalog.list_metrics():
        aliases = (card["name"], *card.get("aliases", ()))
        if card.get("source_table") != target or not any(
            _has_term(action, _text(alias)) for action in actions for alias in aliases
        ):
            continue
        predicates = list(catalog._resolved_metric_predicates(card, base_only=True))
        if len(predicates) == 1:
            _, column, literal, term, table = predicates[0]
            ref = (table, column.name)
            if isinstance(term, exp.EQ) and literal.this in _enum_info(catalog, ref)["enums"]:
                matches.add((ref, literal.this))
    return matches if len(matches) == 1 else set()


def _inferred_filter_contradicts(catalog, candidate, op, values, raw, event_enum):
    info = _enum_info(catalog, candidate)
    values = tuple(_enum_code(value, info) for value in values)
    goal = {code for ref, code in event_enum if candidate == ref}
    goal.update(code for code in info["enums"]
                if _natural_predicate_matches(catalog, candidate, "=", (code,), raw))
    quantity = _mentions_quantity(catalog, candidate, raw)
    if op == "is_null" and (goal or quantity):
        return True
    if goal and (
        op in {"!=", "not_in"} and goal.intersection(values) or op in {"=", "in"} and not goal.intersection(values)
    ):
        return True
    if quantity and values and all(type(value) in {int, float} for value in values):
        return (op in {"<", "<=", "=", "in"} and max(values) <= 0
                or op == "<" and max(values) <= 1 and "INT" in catalog.get_field(*candidate).get("type", "").upper())
    return False


def _exists_filter_covered(analysis, ref, operator, value, local, extra):
    operator = _normalize_filter_operator(operator, value)
    if not _filter_evidence(analysis, ref, operator, value, scopes=local, aggregate_filters=False, extra=extra):
        return False
    if operator not in {"=", "in"}:
        return True
    info = _enum_info(analysis.catalog, ref)
    required = {_enum_code(item, info) for item in (value if operator == "in" else (value,))}
    for scope, root in (*analysis.conditions(scopes=local), *extra):
        for term in _conjuncts(root):
            spec = _options(analysis, scope, term)
            if not spec or analysis.refs(scope, spec[0]) != {ref}:
                continue
            _, actual_op, values = spec
            if actual_op in {"!=", "not_in"} and any(_enum_code(item, info) in required for item in values):
                return False
    return True


def _child_filter_specs(analysis, target, local, extra):
    association_keys = {pair["from_column"] for table in analysis.tables - {target}
                        if (relation := _relation(analysis, target, table))
                        for pair in relation["join_columns"]}
    def local_spec(scope, term):
        def literal(node):
            if (isinstance(node, exp.Column) and not node.table and isinstance(node.this, exp.Identifier)
                    and node.this.args.get("quoted") and not analysis._sources_for(scope, node)
                    and not analysis._known_output(scope, node)):
                return node.name
            return _literal_value(node)

        if spec := _options(analysis, scope, term, literal):
            refs = analysis.refs(scope, spec[0])
            if len(refs) != 1:
                return None
            ref = next(iter(refs))
            field = analysis.catalog.get_field(*ref) if ref[0] == target and ref[1] not in association_keys else None
            if field and (spec[1] != "is_not_null" or field.get("nullable") is not False):
                return ref, spec[1], spec[2]
        return None

    def alternatives(scope, term):
        term = _unwrap(term)
        if spec := local_spec(scope, term):
            return [spec]
        if isinstance(term, exp.And):
            return [spec for branch in _conjuncts(term) for spec in alternatives(scope, branch)]
        if isinstance(term, exp.Or):
            branches = [alternatives(scope, branch) for branch in term.flatten()]
            if all(branches):
                return [spec for branch in branches for spec in branch]
        return []

    for scope, root in (*analysis.conditions(scopes=local), *extra):
        if isinstance(root.parent, exp.Join) and root.parent.side in {"LEFT", "RIGHT", "FULL"} and (scope, root) not in extra:
            continue
        for term in _conjuncts(root):
            yield from alternatives(scope, term)


def _structured_exists_filters(analysis, condition, target, local, extra):
    reviewable = False
    actual = None
    fixed_codes = None
    catalog = analysis.catalog
    for item in condition.get("filters") or ():
        if not isinstance(item, dict):
            return False, False, False
        value = item.get("value")
        operator = _normalize_filter_operator(item.get("operator"), value)
        if _filter_values(operator, value) is None and (value is not None or operator is not None):
            return False, False, False
        field = item.get("field") or ""
        ref = _field_ref(analysis, field if "." in field else f"{target}.{field}")
        exact = ref and operator and _exists_filter_covered(analysis, ref, operator, value, local, extra)
        enums = _enum_info(catalog, ref)["enums"]
        known_value = not enums or operator in {"is_null", "is_not_null"} or all(
            str(part) in enums for part in (value if isinstance(value, (list, tuple)) else (value,))
        )
        if item.get("match") in {"exact", "alias"} and known_value:
            if not exact:
                return False, False, False
            continue
        if actual is None:
            actual = list(_child_filter_specs(analysis, target, local, extra))
        if not actual:
            if not exact:
                return False, False, False
            continue
        raw = item.get("raw_text") or condition.get("raw_text") or ""
        natural = any(_natural_predicate_matches(catalog, candidate, op, values, raw)
                      for candidate, op, values in actual)
        event_enum = _fixed_event_enum(catalog, target, raw) if raw and not natural else set()
        if any(_inferred_filter_contradicts(catalog, candidate, op, values, raw, event_enum)
               for candidate, op, values in actual):
            return False, False, True
        enum_match = any(op in {"=", "in"} and {(candidate, _enum_code(value, _enum_info(catalog, candidate)))
                                                for value in values} == event_enum
                         for candidate, op, values in actual)
        if natural or enum_match or exact and not event_enum and known_value:
            continue
        if known_value and enums and any(
            _natural_predicate_matches(catalog, ref, "=", (code,), raw) for code in enums
        ):
            return False, False, False
        for candidate, op, values in actual:
            if op not in {"=", "in"} or not values:
                continue
            info = _enum_info(catalog, candidate)
            if not all(_enum_code(part, info) in info["enums"] for part in values):
                continue
            # 同一枚举字段已有有效取值，或现用取值是目录中的同表固定事件口径。
            if fixed_codes is None:
                fixed_codes = {((table, column.name.casefold()), _literal_value(literal))
                               for card in catalog.list_metrics() if card.get("source_table") == target
                               for _, column, literal, term, table in catalog._resolved_metric_predicates(
                                   card, base_only=True,
                               ) if table == target and isinstance(term, exp.EQ)}
            covered_by_event = all((candidate, _enum_code(part, info)) in fixed_codes for part in values)
            if (candidate == ref and not known_value or covered_by_event) and _exists_filter_covered(
                analysis, candidate, op, values if op == "in" else values[0], local, extra,
            ):
                break
        else:
            reviewable = True
    return not reviewable, reviewable, False


def _exists_point_condition(analysis, target, item, interval_evidence):
    if not interval_evidence or item.get("start") or item.get("end_exclusive"):
        return False
    point, boundaries = interval_evidence
    field = item.get("time_event")
    if field:
        ref = _field_ref(analysis, field if "." in field else f"{target}.{field}")
        if ref != point and ref not in {(target, boundary) for boundary in boundaries}:
            return False
    text = _text(item.get("raw_text") or "")
    match = re.fullmatch(r"(?:在|于|按)?(.*?)(?:当天|当日|当时|时点|该日)", text)
    if not match:
        return False
    coverage = extract_time_coverage(match[1])
    if coverage["resolved"] or coverage["unrecognized"]:
        return False
    metadata = analysis.catalog.get_field(*point) or {}
    labels = (point[1], metadata.get("name"), *_field_texts(analysis.catalog, point))
    return not match[1] or any(label and _has_term(_text(label), match[1]) for label in labels)


def _requested_event_window(condition):
    for text in (condition.get("temporal_evidence"), condition.get("raw_text"),
                 *(item.get("raw_text") for item in condition.get("time_conditions") or ())):
        if window := _event_window(text):
            return window
    return None


def _event_date_operand(analysis, scope, node):
    origin, node = analysis.origin(scope, node)
    shift = (0, None)
    if isinstance(node, exp.Anonymous) and node.name.casefold() in {"date", "datetime", "julianday"}:
        if len(node.expressions) not in {1, 2}:
            return None, shift
        node, *modifiers = node.expressions
        if modifiers:
            literal = _literal_value(modifiers[0])
            offset = re.fullmatch(r"([+-]?\d+)\s+(day|month)s?", literal, re.I) if isinstance(literal, str) else None
            if not offset:
                return None, shift
            shift = int(offset[1]), offset[2].casefold() + "s"
    return _interval_operand(analysis, origin, node), shift


def _relative_event_terms(analysis, conditions, main_refs, inner_refs, window):
    """逐查询层匹配同一对子表事件和外层事件的起止边界。"""
    _, count, unit = window
    boundaries = {}
    allowed = set()
    for scope, root in conditions:
        for term in _conjuncts(root):
            if isinstance(term, exp.Between) and isinstance(delta := _unwrap(term.this), exp.Sub) and unit == "days":
                operands = delta.left, delta.right
                if all(isinstance(node, exp.Anonymous) and node.name.casefold() == "julianday" for node in operands):
                    child, main = (_event_date_operand(analysis, scope, node) for node in operands)
                    if (child[0] and child[0][0] in inner_refs and not child[1][0]
                            and main[0] and main[0][0] in main_refs and not main[1][0]
                            and tuple(map(_literal_value, list(term.iter_expressions())[1:3])) == (0, count)):
                        allowed.add((scope, id(term)))
                continue
            if (op := _OPERATORS.get(type(term))) not in {">", ">=", "<", "<="}:
                continue
            child, main = (_event_date_operand(analysis, scope, node) for node in (term.left, term.right))
            if child[0] and child[0][0] in main_refs:
                child, main, op = main, child, _REVERSE[op]
            if (not child[0] or child[0][0] not in inner_refs or child[1][0]
                    or not main[0] or main[0][0] not in main_refs):
                continue
            starts, ends = boundaries.setdefault((scope, child[0], main[0]), (set(), set()))
            if not main[1][0] and op in {">", ">="}:
                starts.add((scope, id(term)))
            elif main[1] == (count, unit) and op in {"<", "<="}:
                ends.add((scope, id(term)))
    allowed.update(term for starts, ends in boundaries.values() if starts and ends for term in starts | ends)
    return allowed


def _exists_event_refs(analysis, checklist, condition, target, times, relation):
    table = analysis.catalog.get_table(target) or {}
    main_metrics = _checklist_metrics(checklist, condition)
    main_refs = {ref for item in checklist.get("time_conditions") or ()
                 if any(metric in _checklist_metrics(checklist, item) for metric in main_metrics)
                 if (ref := _field_ref(analysis, item.get("time_event"))) and ref[0] != target}
    if not main_refs:
        main_refs = {ref for item in main_metrics
                     if (ref := _field_ref(analysis, (analysis.catalog.get_metric(item.get("metric_id")) or {})
                                           .get("default_time_field"))) and ref[0] != target}
    if not main_refs:
        main_refs = {ref for item in checklist.get("time_conditions") or ()
                     if (ref := _field_ref(analysis, item.get("time_event"))) and ref[0] != target}
    # 观察窗口的时间列与先后比较基准可以不同。只有同一主表上的现行业务时间可作基准。
    if relation in {"after_main", "before_main"}:
        raw = _text(condition.get("raw_text") or "")
        table_refs = {(name, column) for name in {table for table, _ in main_refs}
                      if (source := analysis.catalog.get_table(name))
                      for column, field in source["fields"].items()
                      if is_business_time(field) and field.get("status") == "active"
                      and not is_validity_column(source, column)}
        named = {ref for ref in table_refs if any(
            term and _has_term(_text(term), raw)
            for term in ((analysis.catalog.get_field(*ref) or {}).get("aliases") or ())
        )}
        main_refs = named or table_refs or main_refs
    inner_refs = {_field_ref(analysis, item.get("time_event")) for item in times}
    if not inner_refs:
        inner_refs = {(target, name) for name, field in table.get("fields", {}).items()
                      if is_business_time(field) and not is_validity_column(table, name)
                      and field.get("status") != "deprecated"}
    return main_refs, inner_refs


def _structured_exists_matches(analysis, checklist, condition, target, local, as_of, extra, ordinary_fk,
                               *, relation_sources=(), interval_evidence=None):
    table = analysis.catalog.get_table(target) or {}
    times = []
    for item in condition.get("time_conditions") or ():
        if _exists_point_condition(analysis, target, item, interval_evidence) or _event_window(item.get("raw_text")):
            continue
        event = item.get("time_event") or table.get("default_time_field")
        if item.get("time_mode") == "as_of_snapshot":
            if (item.get("as_of") or as_of) != _current_as_of(analysis.catalog):
                return False
            continue
        if not event:
            return False
        times.append(dict(item, time_event=event if "." in event else f"{target}.{event}"))
    trial = VerificationResult()
    _check_time_ranges({"time_conditions": times}, analysis, trial, as_of,
                       scopes=local, aggregate_filters=False, extra=extra)
    if trial.issues:
        return False
    window = _requested_event_window(condition)
    relation = "after_main" if window else condition.get("temporal_relation")
    if relation is None:
        return True
    main_refs, inner_refs = _exists_event_refs(analysis, checklist, condition, target, times, relation)
    conditions = (*analysis.conditions(scopes=local), *extra, *analysis.conditions(scopes=relation_sources))
    if window:
        return bool(_relative_event_terms(analysis, conditions, main_refs, inner_refs, window))
    if relation == "during_main":
        if interval_evidence:
            return True
        for item in checklist.get("time_conditions") or ():
            if (_field_ref(analysis, item.get("time_event")) not in main_refs
                    or not (item.get("start") and item.get("end_exclusive"))):
                continue
            if any(time.get("start") and time.get("end_exclusive")
                   and item["start"] <= time["start"] < time["end_exclusive"] <= item["end_exclusive"]
                   for time in times):
                return True
            for ref in inner_refs:
                bound = {**item, "time_event": _physical_field(ref)}
                evidence = VerificationResult()
                _check_time_ranges({"time_conditions": [bound]}, analysis, evidence, as_of,
                                   scopes=local, aggregate_filters=False, extra=extra)
                if not evidence.issues:
                    return True
        return False
    expected = {"after_main": {">", ">="}, "before_main": {"<", "<="}}.get(relation)
    if expected is None:
        return False
    found_comparison = False
    for scope, root in conditions:
        for term in _conjuncts(root):
            op = _OPERATORS.get(type(term))
            if op not in {">", ">=", "<", "<="}:
                continue
            left, right = analysis.refs(scope, term.left), analysis.refs(scope, term.right)
            if len(left) != 1 or len(right) != 1:
                continue
            if left <= inner_refs and right <= main_refs:
                found_comparison = True
                if op in expected:
                    return True
            if right <= inner_refs and left <= main_refs:
                found_comparison = True
                if _REVERSE[op] in expected:
                    return True
    return (ordinary_fk and relation == "after_main" and not found_comparison and not condition.get("time_conditions")
            and not condition.get("temporal_evidence")
            and not _explicit_temporal_relation(condition.get("raw_text")))


def _source_scopes(analysis, source):
    local = set()
    pending = [source]
    while pending:
        current = pending.pop()
        if not isinstance(current, Scope) or current in local:
            continue
        local.add(current)
        pending.extend([*analysis.sources.get(current, {}).values(), *_set_branches(current)])
    return local


def _counts_distinct_keys(analysis, scope, keys):
    aggregates = [node for item in scope.expression.selects for node in walk_in_scope(item)
                  if isinstance(node, exp.AggFunc)]
    allowed = [{ref} for ref in keys]
    return bool(aggregates) and all(
        isinstance(node, exp.Count) and isinstance(node.this, exp.Distinct) and len(node.this.expressions) == 1
        and _key_expression(analysis, scope, node.this.expressions[0])
        and analysis.refs(scope, node.this.expressions[0]) in allowed
        for node in aggregates
    )


def _reversed_existence(analysis, checklist, condition, target, as_of):
    if condition.get("negated") or condition.get("predicate") or not analysis.scopes:
        return False
    outer = analysis.scopes[-1]
    where = outer.expression.args.get("where")
    from_clause = outer.expression.args.get("from_") or outer.expression.args.get("from")
    base = analysis.sources[outer].get(from_clause.this.alias_or_name.casefold()) if from_clause else None
    if not where or base is None or analysis.source_tables(base) != {target}:
        return False
    catalog = analysis.catalog
    metrics = _checklist_metrics(checklist, condition)
    cards = [card for item in metrics if (card := catalog.get_metric(item.get("metric_id")))]
    times = checklist.get("time_conditions") or ()
    filters = [item for item in checklist.get("filters") or () if isinstance(item, dict)]
    owner_tables = {ref[0] for item, key in [*((item, "field") for item in filters),
                                             *((item, "time_event") for item in times)]
                    if (ref := _field_ref(analysis, item.get(key)))} - {target}
    if not owner_tables:
        owner_tables = {card.get("source_table") for card in cards} - {None, target}
    if len(owner_tables) != 1 or any(card.get("aggregation") not in {"COUNT", "COUNT_DISTINCT"} for card in cards):
        return False
    main = next(iter(owner_tables))
    relation = _relation(analysis, target, main) or {}
    if not relation.get("relation_kind", "").startswith("foreign_key"):
        return False
    pairs = {(pair["from_column"], pair["to_column"]) for pair in relation["join_columns"]}
    pk = (catalog.get_table(main) or {}).get("primary_key") or []
    keys = {(target, foreign) for foreign, primary in pairs if pk == [primary]}
    if not keys or not _counts_distinct_keys(analysis, outer, keys):
        return False
    for card in cards:
        if card["aggregation"] == "COUNT":
            if card.get("source_table") != main:
                return False
        elif (measure := _field_ref(analysis, (card.get("measure_expr") or "").strip())) not in keys | {(main, pk[0])}:
            source = card.get("source_table")
            if (source, card.get("measure_expr")) not in keys | {(main, pk[0])}:
                return False

    matched, _, _ = _structured_exists_filters(analysis, condition, target, {outer}, ())
    if not matched:
        return False
    explicit = []
    for item in filters:
        ref = _field_ref(analysis, item.get("field"))
        if not ref or ref[0] not in {main, target} or not item.get("operator"):
            return False
        explicit.append((ref, item["operator"], item.get("value")))
    for card in cards:
        for _, column, literal, predicate, table in catalog._resolved_metric_predicates(card, base_only=True):
            op = _OPERATORS.get(type(predicate))
            if op and table in {main, target}:
                explicit.append(((table, column.name.casefold()), op, _literal_value(literal)))
    for term in _conjuncts(where.this):
        if not isinstance(term, exp.Exists):
            continue
        inner = analysis.scopes_by_expression.get(id(_unwrap(term.this)))
        if inner is None or analysis.source_tables(inner) != {main} or inner.expression.args.get("offset") is not None:
            continue
        limit = inner.expression.args.get("limit")
        if limit is not None and _literal_value(limit.expression) == 0:
            continue
        local = _source_scopes(analysis, inner)
        boundary, _ = _semijoin_links(analysis, outer, inner, term, local)
        if not pairs <= boundary.get((target, main), set()):
            continue
        if not all(_exists_filter_covered(analysis, ref, op, value, {outer} if ref[0] == target else local, ())
                   for ref, op, value in explicit):
            continue
        trial = VerificationResult()
        for table, scopes in ((main, local), (target, {outer})):
            selected = [item for item in times if (ref := _field_ref(analysis, item.get("time_event"))) and ref[0] == table]
            _check_time_ranges({**checklist, "time_conditions": selected}, analysis, trial, as_of,
                               scopes=scopes, aggregate_filters=False)
        if (not trial.issues and all((ref := _field_ref(analysis, item.get("time_event"))) and ref[0] in {main, target}
                                     and item.get("time_mode") != "as_of_snapshot" for item in times)
                and _structured_exists_matches(analysis, checklist, condition, target, {outer}, as_of, (), False,
                                               relation_sources=local)):
            return True
    return False


def _subquery_existence_paths(analysis, condition, target):
    for outer, root in analysis.conditions():
        if isinstance(root.parent, exp.Join) and root.parent.side in {"LEFT", "RIGHT", "FULL"}:
            continue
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
            inner = analysis.scopes_by_expression.get(id(query))
            if inner is None or target not in analysis.source_tables(inner):
                continue
            local = _source_scopes(analysis, inner)
            if isinstance(term, exp.In) and any(
                scope.expression.args.get("limit") is not None or scope.expression.args.get("offset") is not None
                for scope in local
            ):
                continue
            if isinstance(term, exp.Exists) and (inner.expression.args.get("offset") is not None or (
                (limit := inner.expression.args.get("limit")) and _literal_value(limit.expression) == 0
            )):
                continue
            boundary, links = _semijoin_links(analysis, outer, inner, term, local, check_interval=True)
            hint = condition.get("join_hint")
            ordinary_fk = _semijoin_key_path(analysis, boundary, links, target, hint, foreign_keys_only=True)
            if ordinary_fk or _semijoin_key_path(analysis, boundary, links, target, hint):
                interval_evidence = not ordinary_fk and _semijoin_key_path(
                    analysis, boundary, links, target, hint, temporal_target=True,
                )
                yield local, (), ordinary_fk, interval_evidence


def _antijoin_filter(analysis, scope, alias, right_keys):
    where = scope.expression.args.get("where")
    if not where:
        return False
    found = False
    for term in _conjuncts(where.this):
        if (isinstance(term, exp.Is) and isinstance(term.expression, exp.Null)
                and isinstance(operand := _unwrap(term.this), exp.Column)
                and any(operand.name.casefold() == key.name.casefold() for key in right_keys)
                and _join_side(analysis, scope, operand, alias) == (alias, True)):
            found = True
        elif any(_join_side(analysis, scope, node, alias) == (alias, True)
                 for node in walk_in_scope(term) if isinstance(node, exp.Column)):
            return False
    return found


def _distinct_parent_count(analysis, scope, parent):
    primary = (analysis.catalog.get_table(parent) or {}).get("primary_key") or ()
    if len(primary) != 1 or _unsafe_aggregate(analysis, scope, parent, True):
        return False
    for node in walk_in_scope(scope.expression):
        if isinstance(node, exp.Count) and isinstance(node.this, exp.Distinct) and len(node.this.expressions) == 1:
            operand = node.this.expressions[0]
            if _key_expression(analysis, scope, operand) and analysis.refs(scope, operand) == {(parent, primary[0])}:
                return True
    return False


def _joined_existence_paths(analysis, condition, target):
    negated = bool(condition.get("negated"))
    for scope in analysis.active_scopes:
        sources = analysis.sources[scope]
        aliases = [alias for alias, source in sources.items() if target in analysis.source_tables(source)]
        if len(aliases) != 1:
            continue
        alias = aliases[0]
        source = sources[alias]
        local = _source_scopes(analysis, source)
        _, links = _semijoin_links(analysis, scope, scope, None, local)
        from_clause = scope.expression.args.get("from_") or scope.expression.args.get("from")
        target_is_base = from_clause and from_clause.this.alias_or_name.casefold() == alias
        for join in scope.expression.args.get("joins", ()):
            on = join.args.get("on")
            reversed_join = target_is_base and not negated
            if ((join.this.alias_or_name.casefold() != alias and not reversed_join) or on is None
                    or (join.side != "LEFT" if negated else join.side not in {"", "INNER"})):
                continue
            boundary, keys, refs = {}, [], set()
            bound_keys = {}
            for term in _conjuncts(on):
                if not isinstance(term, exp.EQ) or not all(
                    isinstance(operand, exp.Column) and _key_expression(analysis, scope, operand)
                    for operand in (term.left, term.right)
                ):
                    continue
                left, right = term.left, term.right
                if _join_side(analysis, scope, left, alias) == (alias, True):
                    left, right = right, left
                left_side = _join_side(analysis, scope, left, alias)
                if (_join_side(analysis, scope, right, alias) != (alias, True)
                        or not left_side or left_side[1]):
                    continue
                lhs, rhs = analysis.refs(scope, left), analysis.refs(scope, right)
                if len(lhs) == len(rhs) == 1:
                    (parent, pk), (child, fk) = next(iter(lhs)), next(iter(rhs))
                    boundary.setdefault((parent, child), set()).add((pk, fk))
                    bound_keys.setdefault((left_side[0], parent, child), set()).add((pk, fk))
                    keys.append(right)
                    refs.update(rhs)
            hint = condition.get("join_hint")
            ordinary_fk = _semijoin_key_path(analysis, boundary, links, target, hint, foreign_keys_only=True)
            if not ordinary_fk and not _semijoin_key_path(analysis, boundary, links, target, hint):
                continue
            extra = [(scope, on)]
            interval_evidence = False
            if not (negated or reversed_join) and join.kind in {"", "INNER"} and isinstance(source, exp.Table):
                for (parent_alias, parent, child), pairs in bound_keys.items():
                    relation = _relation(analysis, parent, child) or {}
                    interval = relation.get("valid_interval")
                    if (child != target or relation.get("valid_interval_table") != target or not interval
                            or relation.get("cardinality") not in {"N:1", "1:1"}):
                        continue
                    evidence = _semijoin_key_path(analysis, {(parent, child): pairs}, {}, target, hint,
                                                  temporal_target=True)
                    if evidence and _contains_interval(
                        analysis, extra, evidence[0], target, interval,
                        {(id(source), alias)}, {(id(sources[parent_alias]), parent_alias)},
                    ):
                        interval_evidence = evidence
                        break
            if negated:
                if not _antijoin_filter(analysis, scope, alias, keys):
                    continue
            else:
                joined_parent = sources.get(join.this.alias_or_name.casefold())
                if reversed_join:
                    if not boundary or not all(parent in analysis.source_tables(joined_parent) for parent, _ in boundary):
                        continue
                    projections = scope.expression.selects
                    distinct_keys = (scope.expression.args.get("distinct") and len(projections) == len(refs)
                                     and all(_key_expression(analysis, scope, item.unalias()) for item in projections)
                                     and set().union(*(analysis.refs(scope, item) for item in projections)) == refs)
                    if not distinct_keys and not _counts_distinct_keys(analysis, scope, refs):
                        continue
                elif not (interval_evidence or _source_unique(analysis, source, keys)
                          or any(_distinct_parent_count(analysis, scope, parent) for parent, _ in boundary)):
                    continue
                if where := scope.expression.args.get("where"):
                    extra.append((scope, where.this))
            yield local, extra, ordinary_fk, interval_evidence


def _existence_evidence(analysis, condition, checklist, as_of):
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
    has_structured = bool(condition.get("filters") or condition.get("time_conditions")
                          or condition.get("temporal_relation") or _requested_event_window(condition))
    reviewable = contradicted_path = False
    for local, extra, ordinary_fk, interval_evidence in (*_subquery_existence_paths(analysis, condition, target),
                                                         *_joined_existence_paths(analysis, condition, target)):
        if has_structured:
            if not _structured_exists_matches(analysis, checklist, condition, target, local, as_of, extra, ordinary_fk,
                                              interval_evidence=interval_evidence):
                continue
            if condition.get("filters") or condition.get("time_conditions") or not predicate:
                matched, needs_review, contradicted = _structured_exists_filters(analysis, condition, target, local, extra)
                if matched:
                    return True, False
                reviewable |= needs_review
                contradicted_path |= contradicted
                continue
        if not predicate:
            return True, False
        if natural:
            matched, contradicted, reviewable_path = False, False, False
            event_enum = _fixed_event_enum(analysis.catalog, target, predicate)
            for scope, root in (*analysis.conditions(scopes=local), *extra):
                if isinstance(root.parent, exp.Join) and root.parent.side in {"LEFT", "RIGHT", "FULL"} and not extra:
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
                    if spec and len(refs) == 1 and _inferred_filter_contradicts(
                        analysis.catalog, next(iter(refs)), spec[1], spec[2], predicate, event_enum,
                    ):
                        contradicted = True
                        continue
                    reviewable_path = True
                    if spec and len(refs) == 1 and _natural_predicate_matches(
                        analysis.catalog, next(iter(refs)), spec[1], spec[2], predicate
                    ):
                        matched = True
            if matched and not contradicted:
                return True, False
            reviewable |= reviewable_path and not contradicted
            contradicted_path |= contradicted
        elif structured:
            for column, operator, values in specifications:
                value = values if operator in {"in", "not_in"} else (values[0] if values else None)
                if not _exists_filter_covered(analysis, (target, column.name.casefold()), operator, value, local, extra):
                    break
            else:
                return True, False
    if _reversed_existence(analysis, checklist, condition, target, as_of):
        return True, False
    return False, reviewable and not contradicted_path


def _explicit_filter_sources(catalog, raw, question):
    raw, question = _text(raw), _text(question)
    return {table["table"] for table in catalog.list_tables() if any(
        _has_term(name, raw) or re.search(rf"{re.escape(name)}(?:的|里|中)?{re.escape(raw)}", question)
        for term in (table.get("name"), *explicit_table_aliases(table))
        if term and (name := _text(term))
    )}


_FILTER_NUMBER = r"[+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?"


def _filter_literal_mentioned(value, raw):
    if type(value) in {int, float}:
        numbers = re.findall(rf"(?<![a-z0-9_.]){_FILTER_NUMBER}(?![a-z0-9_.])", raw)
        return any(Decimal(number) == Decimal(str(value)) for number in numbers)
    return isinstance(value, str) and _has_term(_text(value), raw)


def _enum_filter_terms(entry):
    return {_text(term) for term in (entry.get("label"), *entry.get("aliases", ())) if term}


def _enum_value_set(catalog, ref, operator, value, *, classification_only=False):
    if operator not in {"=", "in", "!=", "not_in"}:
        return set()
    values = value if operator in {"in", "not_in"} else (value,)
    if not isinstance(values, (list, tuple)) or not values:
        return set()
    info = _enum_info(catalog, ref)
    codes = set()
    groups = [set(map(_text, group)) for group in catalog._data["policies"].get("synonym_groups", ())]
    for item in values:
        if type(item) not in {str, int, float}:
            return set()
        word = _text(item)
        if classification_only and (not isinstance(item, str) or re.fullmatch(_FILTER_NUMBER, word)):
            return set()
        related = {word}.union(*(group for group in groups if word in group))
        matches = {code for code, entry in info["enums"].items()
                   if related & _enum_filter_terms(entry)
                   or not classification_only and _enum_code(item, info) == code}
        if not matches:
            return set()
        codes.update(matches)
    return codes


def _identifier_field(catalog, ref):
    table = catalog.get_table(ref[0]) or {}
    column = ref[1]
    if column in table.get("primary_key", ()) or (catalog.get_field(*ref) or {}).get("primary_key"):
        return True
    return any(field.get("column") == column for field, _ in _foreign_key_fields(catalog, {ref[0]: table}))


def _equivalent_filter_predicate(catalog, original, ref, condition, op, actual):
    wording = condition.get("raw_text") or ""
    raw = _text(wording)
    operator, value = condition.get("operator"), condition.get("value")
    if not raw or operator in {"is_null", "is_not_null"}:
        return False
    if operator in {"in", "not_in"} and not isinstance(value, (list, tuple)):
        return False
    field = catalog.get_field(*ref)
    if not field or field.get("status") != "active" or not field.get("exposed", True) or field.get("sensitive"):
        return False
    names = (field.get("business_name"), *field.get("aliases", ()))
    unit = field.get("unit")
    # 短问句有时只保留数值和单位。用目录单位或计数字段名称核对量词。
    units = {match[1] for name in names if name
             and (match := re.fullmatch(r"([\u3400-\u9fff]{1,3})(?:数量|数)", _text(name)))}
    if isinstance(unit, str) and re.fullmatch(r"[\u3400-\u9fff]+", _text(unit)):
        units.add(_text(unit))
    quantity = re.fullmatch(rf"{_FILTER_NUMBER}([\u3400-\u9fff]+)", raw)
    field_matches = _shares_term(wording, (*names, ref[1], field.get("description"))) or bool(
        quantity and quantity[1] in units
    )
    info = _enum_info(catalog, ref)
    entries = info["enums"]
    synonyms = set(catalog._synonyms(raw))
    mentioned = {code for code, entry in entries.items() if any(
        _has_term(term, raw) or term in synonyms for term in _enum_filter_terms(entry)
    )}
    actual_codes = {_enum_code(item, info) for item in actual}
    if not (field_matches or (mentioned and mentioned == actual_codes)):
        return False
    if value is None:
        if operator is None and re.search(r"不等于|不是|不为|排除|剔除|不含|大于|小于|至少|至多", raw):
            return False
        return (operator in {None, "="} and op in {"=", "in"}
                and (mentioned == actual_codes and bool(mentioned)
                     or len(actual) == 1 and _filter_literal_mentioned(actual[0], raw)))
    expected = tuple(value) if operator in {"in", "not_in"} else (value,)
    original_info = _enum_info(catalog, original)
    translated = []
    for item in expected:
        if isinstance(item, (list, dict, tuple)):
            return False
        original_entry = original_info["enums"].get(_enum_code(item, original_info))
        if original_entry and entries:
            words = _enum_filter_terms(original_entry)
            related = words.union(*(catalog._synonyms(word) for word in words))
            matches = [code for code, entry in entries.items() if related & _enum_filter_terms(entry)]
            if len(matches) != 1:
                return False
            item = matches[0]
        elif not entries and isinstance(item, str) and re.fullmatch(_FILTER_NUMBER, _text(item)):
            item = next((literal for literal in actual if type(literal) in {int, float}
                         and _filter_literal_mentioned(literal, _text(item))), item)
        translated.append(item)
    return (not mentioned or mentioned == actual_codes) and _matches_values(
        operator, tuple(translated), op, actual, info,
    )


def _equivalent_enum_filter(catalog, ref, condition, op, actual, *, classification_only):
    field = catalog.get_field(*ref)
    if (not field or field.get("status") != "active" or not field.get("exposed", True)
            or field.get("sensitive") or _identifier_field(catalog, ref)):
        return False
    operator = condition.get("operator")
    codes = _enum_value_set(catalog, ref, operator, condition.get("value"), classification_only=classification_only)
    return bool(codes) and _matches_values(operator, tuple(codes), op, actual, _enum_info(catalog, ref))


def _physical_filter_predicates(analysis, predicates):
    for scope, column, op, values in predicates:
        origin_scope, origin = analysis.origin(scope, column)
        if _normalizer(origin):
            _, origin = analysis.origin(origin_scope, _unwrap(origin.this).this)
        refs = analysis.refs(scope, column)
        if isinstance(origin, exp.Column) and len(refs) == 1:
            yield next(iter(refs)), op, values


def _ratio_operand_scopes(analysis, scope, operand):
    selected = set()
    root = _unwrap(operand)
    for current, node in [(scope, root), *_projected_nodes(analysis, [(scope, root)])]:
        if current is not scope:
            selected.add(current)
        if isinstance(node, exp.Column):
            selected.update(source for source in analysis._sources_for(current, node) if isinstance(source, Scope))
    return {source for current in selected for source in _source_scopes(analysis, current)}


def _result_filter_predicates(analysis):
    ratio_branches = []
    for scope, division in _ratio_divisions(analysis):
        numerator = _ratio_operand_scopes(analysis, scope, division.this)
        denominator = _ratio_operand_scopes(analysis, scope, division.expression)
        left, right = numerator - denominator, denominator - numerator
        if left or right:
            ratio_branches.append((left, right))
    scopes = None
    if ratio_branches:
        branch_scopes = set().union(*(numerator | denominator for numerator, denominator in ratio_branches))
        scopes = _source_scopes(analysis, analysis.scopes[-1]) - branch_scopes
    yield from _filter_predicates(analysis, analysis.conditions(scopes=scopes))
    for numerator, denominator in ratio_branches:
        denominator_filters = tuple(_filter_predicates(analysis, analysis.conditions(scopes=denominator)))
        for scope, column, op, values in _filter_predicates(analysis, analysis.conditions(scopes=numerator)):
            refs = analysis.refs(scope, column)
            if len(refs) != 1:
                continue
            info = _enum_info(analysis.catalog, next(iter(refs)))
            if all(_matches_values(op, values, actual_op, actual, info)
                   for other, operand, actual_op, actual in denominator_filters
                   if analysis.refs(other, operand) == refs):
                yield scope, column, op, values
    yield from _filter_predicates(analysis, _projected_aggregate_filters(analysis, ratio_only=True))


def _check_filters(checklist, sql, analysis, result, semantic_reviewer, unresolved_groups, as_of, question):
    pending = []
    reviewable_exists = set()
    physical_predicates = None
    predicates = tuple(_result_filter_predicates(analysis)) if checklist.get("filters") else ()
    for condition in checklist.get("filters") or []:
        if not isinstance(condition, dict):
            result.add("V4", "查询清单中的筛选条件格式有误，请重新生成筛选条件后重试。")
            continue
        value = condition.get("value")
        operator = _normalize_filter_operator(condition.get("operator"), value)
        field_name = condition.get("field")
        if _filter_values(operator, value) is None and (value is not None or operator in {"in", "not_in", "between"}):
            label = field_name or condition.get("raw_text") or "未映射字段"
            result.add("V4", f"查询清单中的筛选条件「{label}」取值格式有误，请按运算符提供标量或一维取值列表。",
                       "note" if condition.get("match") == "unmapped" or not field_name else "failed")
            continue
        condition = {**condition, "operator": operator}
        ref = _field_ref(analysis, field_name)
        matches = _matching_filter_predicates(analysis, ref, condition.get("operator"), condition.get("value"),
                                              predicates) if ref else []
        if matches:
            continue
        metrics = _checklist_metrics(checklist, condition)
        notes = [None if metric.get("match") == "inferred" and not _strict_metric(metric, checklist)
                 else _covered_filter(analysis.catalog, metric.get("metric_id"), condition) for metric in metrics]
        if notes and all(notes):
            for note in notes:
                result.add("V4", note, "note")
        else:
            pending.append(("filters", condition, ref))
    for condition in checklist.get("exists_conditions") or []:
        covered, reviewable = _existence_evidence(analysis, condition, checklist, as_of)
        if covered:
            continue
        raw = condition.get("raw_text") or ""
        metrics = _checklist_metrics(checklist, condition)
        coverage = [analysis.catalog.check_term_in_metric_definition(metric.get("metric_id"), raw, None, None)
                    for metric in metrics] if raw else []
        if (not any(condition.get(key) for key in ("predicate", "filters", "time_conditions", "temporal_relation"))
                and coverage and not condition.get("negated")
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
            explicit_sources = _explicit_filter_sources(analysis.catalog, raw, question) if condition.get("raw_text") else set()
            on_key = ref is not None and _identifier_field(analysis.catalog, ref)
            wrong_source = ref is None or ref[0] not in analysis.active_tables
            if condition.get("raw_text") and (wrong_source or on_key) and not explicit_sources:
                if physical_predicates is None:
                    physical_predicates = tuple(_physical_filter_predicates(analysis, predicates))
                if any(
                    _equivalent_enum_filter(analysis.catalog, actual_field, condition, op, values,
                                            classification_only=on_key)
                    or wrong_source and not on_key and
                    _equivalent_filter_predicate(analysis.catalog, ref, actual_field, condition, op, values)
                    for actual_field, op, values in physical_predicates
                ):
                    continue
            alternative = _field_ref(analysis, candidate.get("field"))
            if (ref is None and alternative and (not explicit_sources or alternative[0] in explicit_sources)
                    and analysis.catalog.get_field(*alternative)):
                matches = _matching_filter_predicates(analysis, alternative, condition.get("operator"),
                                                      condition.get("value"), predicates)
                if matches:
                    continue
            label = condition.get("field") or _physical_field(ref)
            if condition.get("match") == "unmapped" or not condition.get("field"):
                result.add("V4", f"入口筛选条件「{raw}」未能与目录字段及 SQL 对应，请核对实际筛选范围。", "note")
            else:
                result.add("V4", f"SQL 遗漏了查询清单中的筛选条件「{raw}」（对应字段 {label}），"
                           "该条件未包含在所选指标固定口径中，请补充该条件后重试。")
        elif section == "group_by":
            alternative = _field_ref(analysis, candidate.get("field"))
            if alternative is None and candidate.get("covered") is True and len(ref) == 1:
                alternative = next(iter(ref))
            if alternative in ref:
                _check_group_interval(analysis, result, condition, alternative, ref[alternative])
            else:
                _missing_group(analysis, result, condition, None)
        elif index not in reviewable_exists or candidate.get("covered") is not True:
            result.add("V4", f"SQL 遗漏了查询清单中的存在性条件「{raw}」，"
                       "请核对是否需要按目录关联键补充存在性判断及子表筛选。", "note")


def _relation(analysis, left, right):
    paths = analysis.catalog.find_join_paths([left, right], max_hops=1)
    return paths[0]["steps"][0] if paths and paths[0].get("steps") else None


def _interval_operand(analysis, scope, operand):
    origin, column = analysis.origin(scope, operand)
    while True:
        column = _unwrap(column)
        if isinstance(column, exp.Date) and set(column.args) <= {"this"}:
            column = column.this
        elif (isinstance(column, exp.Substring) and _literal_value(column.args.get("start")) == 1
              and _literal_value(column.args.get("length")) == 10):
            column = column.this
        else:
            break
    if not isinstance(column, exp.Column):
        return None
    refs = analysis.refs(origin, column)
    sources = analysis._sources_for(origin, column)
    if len(refs) == len(sources) == 1:
        alias = column.table.casefold()
        owner = origin
        while not alias and owner is not None:
            aliases = [name for name, source in analysis.sources[owner].items() if source is sources[0]]
            if aliases:
                alias = aliases[0]
                break
            owner = owner.parent
        return next(iter(refs)), (id(sources[0]), alias)
    return None


def _nullable_boundary(term):
    if not isinstance(term, exp.Or):
        return term, None
    comparison, null_check = map(_unwrap, (term.left, term.right))
    if isinstance(comparison, exp.Is):
        comparison, null_check = null_check, comparison
    if not isinstance(null_check, exp.Is) or not isinstance(null_check.expression, exp.Null):
        return None, None
    return comparison, null_check


def _contains_interval(analysis, conditions, event, history, interval, history_bindings=(), event_bindings=()):
    start = (history, interval["valid_from"])
    end = (history, interval["valid_to"])
    # 两端是否含当天以历史表登记的有效期为准，关联关系只说明用哪个事件时间去匹配。
    definition = _validity_interval(analysis, history) or {}
    if (definition.get("valid_from"), definition.get("valid_to")) == (start[1], end[1]):
        interval = definition
    checks = {
        start: (">=" if interval.get("from_inclusive", True) else ">"),
        end: ("<=" if interval.get("to_inclusive", False) else "<"),
    }
    matched = {}
    for scope, root in conditions:
        for term in _conjuncts(root):
            term, null_check = _nullable_boundary(term)
            op = _OPERATORS.get(type(term))
            if not op:
                continue
            lhs, rhs = (_interval_operand(analysis, scope, node) for node in (term.left, term.right))
            if not lhs or not rhs:
                continue
            if rhs[0] == event:
                lhs, rhs, op = rhs, lhs, _REVERSE[op]
            if null_check is not None and (rhs[0] != end or _interval_operand(analysis, scope, null_check.this) != rhs):
                continue
            if (lhs[0] == event and checks.get(rhs[0]) == op and (not history_bindings or rhs[1] in history_bindings)
                    and (not event_bindings or lhs[1] in event_bindings)):
                pair = (lhs[1], rhs[1])
                matched.setdefault(pair, set()).add(rhs[0])
                if matched[pair] == {start, end}:
                    return True
    return False


def _missing_group(analysis, result, dimension, ref):
    label = dimension.get("field") or "未映射字段"
    raw = dimension.get("raw_text") or label
    metadata = analysis.catalog.get_field(*ref) if ref else {}
    description = (metadata or {}).get("description")
    suffix = f"字段说明：{description}" if description else ""
    result.add("V5", f"SQL 的分组维度与要求不符：清单要求按「{raw}」（{label}）分组，"
               f"当前 SQL 缺少该分组或粒度不匹配，请修正。{suffix}")


def _check_group_interval(analysis, result, dimension, ref, group_sources):
    point = dimension.get("point_in_time")
    if not point:
        return
    history = ref[0]
    explicit = _field_ref(analysis, point)
    candidates = []
    # 同一张事件表可以按多个事件时间关联历史表，逐条读取登记关系，不能只看其中一条。
    for relation in analysis.catalog._data["relations"]["relations"]:
        event = (relation["from_table"], relation.get("time_field"))
        if relation["to_table"] != history or not relation.get("valid_interval") or not analysis.catalog.get_field(*event):
            continue
        if explicit:
            if event != explicit:
                continue
        else:
            if event[0] not in analysis.tables:
                continue
            names = (event[1], *_field_texts(analysis.catalog, event),
                     *(analysis.catalog.get_field(*event).get("aliases") or ()))
            if not any(name and _has_term(_text(name), _text(point)) for name in names) and not re.fullmatch(
                r"当时|时点|当日|当期|该时点|该日", point,
            ):
                continue
        candidates.append((event, relation))
    raw = dimension.get("raw_text") or _physical_field(ref)
    for event, relation in candidates:
        for scope, bindings in group_sources.items():
            if not _contains_interval(analysis, analysis.conditions(scopes={scope}), event, history,
                                      relation["valid_interval"], bindings):
                continue
            if scope.is_subquery:
                boundary, _ = _semijoin_links(analysis, scope.parent, scope, None, {scope})
                keys = {(pair["from_column"], pair["to_column"]) for pair in relation["join_columns"]}
                if not keys or not keys <= boundary.get((event[0], history), set()):
                    continue
            if len(candidates) > 1:
                result.add("V5", f"历史时点分组「{raw}」没有指明事件，本次按「{_physical_field(event)}」关联历史版本。", "note")
            return
    events = "」或「".join(_physical_field(event) for event, _ in candidates) or point
    result.add("V5", f"历史时点分组「{raw}」缺少有效版本的生效和失效区间条件，"
               f"请用「{events}」按目录登记的边界关联历史版本。")


_GROUP_FORMATS = {
    "month": re.compile(r"([1-9][0-9]{3})(?:-(0[1-9]|1[0-2])|年(0?[1-9]|1[0-2])月)"),
    "quarter": re.compile(r"(?:([1-9][0-9]{3})(?:-|年)?)?(?:[Qq]([1-4])|第([1-4])季度)"),
    "year": re.compile(r"([1-9][0-9]{3})年?"),
}


def _time_group_shape(checklist, dimension, ref, execution, positions, *, complete=False):
    grain = dimension["grain"]
    rows = (execution or {}).get("rows") or ()
    if not rows or execution.get("ok") is False:
        return False
    step = {"month": 1, "quarter": 3, "year": 12}[grain]
    periods = set()
    for condition in checklist.get("time_conditions") or ():
        if condition.get("time_event") not in {None, _physical_field(ref)}:
            continue
        start, end = _day(condition.get("start")), _day(condition.get("end_exclusive"))
        if start and end and start < end:
            last = end - timedelta(days=1)
            periods.update(range(start.year * 12 // step + (start.month - 1) // step,
                                 last.year * 12 // step + (last.month - 1) // step + 1))
    single = len(periods) == 1 or str((checklist.get("sort_limit") or {}).get("limit")) == "1"
    for index in positions:
        values = [_GROUP_FORMATS[grain].fullmatch(str(row[index]).strip()) if index < len(row) else None
                  for row in rows]
        if not all(values):
            continue
        keys = {(int(match[1]) if match[1] else None, next((int(part) for part in match.groups()[1:] if part), 1))
                for match in values}
        if len(keys) < (1 if single else 2):
            continue
        if len(checklist["group_by"]) == 1 and len(keys) != len(rows):
            continue
        if len({year is None for year, _ in keys}) > 1:
            continue
        dated = {year * 12 // step + period - 1 for year, period in keys if year is not None}
        if complete and (not periods or dated != periods):
            continue
        if periods and (len(keys) > len(periods) or not dated <= periods):
            continue
        return True
    return False


def _check_groups(checklist, analysis, result, execution_result=None):
    grouped = {}
    group_sources = {}
    unknown = {}
    month_parts = {}
    month_positions = {}
    shifted_groups = set()
    check_quarters = any(item.get("grain") == "quarter" for item in checklist.get("group_by") or ())
    check_months = any(item.get("grain") == "month" for item in checklist.get("group_by") or ())
    check_intervals = any(item.get("point_in_time") for item in checklist.get("group_by") or ())
    for scope in analysis.active_scopes:
        for expression in analysis.group_expressions(scope):
            refs = analysis.refs(scope, expression)
            if len(refs) != 1:
                continue
            ref = next(iter(refs))
            origin_scope, origin = analysis.origin(scope, expression)
            scopes = group_sources.setdefault(ref, {})
            if check_intervals:
                pending = [(origin_scope, origin)]
                seen = set()
                while pending:
                    target_scope, target = pending.pop()
                    key = (target_scope, id(target))
                    if key in seen:
                        continue
                    seen.add(key)
                    binding = _interval_operand(analysis, target_scope, target)
                    if binding and binding[0] == ref:
                        for group_scope in (scope, origin_scope, target_scope):
                            scopes.setdefault(group_scope, set()).add(binding[1])
                    if not isinstance(target, exp.Column):
                        pending.extend(analysis.origin(target_scope, column) for column in walk_in_scope(target)
                                       if isinstance(column, exp.Column) and analysis.refs(target_scope, column) == {ref})
            grain = _time_grain(_sqlite_time_literals(analysis, origin_scope, origin))
            if check_months and _calendar_part(_sqlite_time_literals(analysis, origin_scope, origin)) == "month" and (
                (analysis.catalog.get_field(*ref) or {}).get("time_grain")
                and not _shifted_time_expression(analysis, origin_scope, origin)
            ):
                month_parts.setdefault(ref, set()).add((origin_scope, _canonical_expression(analysis, origin_scope, origin)))
            if check_quarters and _shifted_time_expression(analysis, origin_scope, origin):
                shifted_groups.add((ref, _canonical_expression(analysis, scope, expression)))
                if grain == "quarter":
                    grain = None
            grains = grouped.setdefault(ref, set())
            grains.add(grain or "raw")
            if isinstance(origin, exp.Column) and (analysis.catalog.get_field(*ref) or {}).get("time_grain") == "month":
                grains.add("month")
            elif grain is None:
                unknown.setdefault(ref, set()).add(_canonical_expression(analysis, scope, expression))

    output = analysis.scopes[-1] if analysis.scopes else None
    output_refs = set()
    output_positions = {}
    calendar_groups = _calendar_output_groups(analysis, output) if output and grouped else set()
    if output:
        projections = output.expression.selects
        if len(projections) == 1 and projections[0].is_star:
            qualifier = projections[0].table if isinstance(projections[0], exp.Column) else None
            columns = (execution_result or {}).get("columns") or ()
            if columns and len(set(columns)) == len(columns):
                projections = [exp.column(column, table=qualifier) for column in columns]
        for index, item in enumerate(projections):
            if item.is_star:
                qualifier = item.table if isinstance(item, exp.Column) else None
                for name in analysis._star_names(output, item):
                    output_refs.update(analysis.refs(output, exp.column(name, table=qualifier)))
            else:
                _, origin = analysis.origin(output, item.unalias())
                if not next(origin.find_all(exp.AggFunc), None):
                    refs = analysis.refs(output, item)
                    output_refs.update(refs)
                    if len(refs) == 1 and not any(projection.is_star for projection in projections):
                        ref = next(iter(refs))
                        signature = _canonical_expression(analysis, output, item.unalias())
                        if signature in unknown.get(ref, ()):
                            output_positions.setdefault(ref, []).append((index, (ref, signature) in shifted_groups))
                        if ref in month_parts and any(
                            (source, _canonical_expression(analysis, source, column_origin)) in month_parts[ref]
                            for node in walk_in_scope(item) if isinstance(node, exp.Column)
                            for source, column_origin in (analysis.origin(output, node),)
                        ):
                            month_positions.setdefault(ref, []).append(index)
    aligned = set()
    # 独立分组的指标可以在外层按同粒度分组键对齐，并共同展示其中一列。
    for scope, root in analysis.conditions():
        for term in _conjuncts(root):
            if not isinstance(term, exp.EQ):
                continue
            left, right = analysis.refs(scope, term.left), analysis.refs(scope, term.right)
            if len(left) == len(right) == 1:
                for displayed, hidden in ((next(iter(left)), next(iter(right))),
                                          (next(iter(right)), next(iter(left)))):
                    if displayed in output_refs:
                        aligned.update((hidden, grain) for grain in (
                            grouped.get(displayed, set()) & grouped.get(hidden, set()) - {"raw"}
                        ))
    unresolved = []
    for dimension in checklist.get("group_by") or []:
        field_name = dimension.get("field")
        ref = _field_ref(analysis, field_name)
        if _soft_binding(dimension):
            if ref in group_sources and _field_ref(analysis, dimension.get("point_in_time")):
                _check_group_interval(analysis, result, dimension, ref, group_sources[ref])
            continue
        grain = dimension.get("grain") or "raw"
        candidates = sorted(field for field in output_refs & grouped.keys()
                            if (not field_name and not dimension.get("grain")) or grain in grouped[field])
        if grain in _GROUP_FORMATS:
            candidates = sorted(set(candidates) | {field for field, aligned_grain in calendar_groups
                                                   if aligned_grain == grain and field in grouped} | {
                field for field, positions in output_positions.items() if (not field_name or field == ref)
                and _time_group_shape(checklist, dimension, field, execution_result, [
                    index for index, shifted in positions if not shifted or grain != "quarter"
                ])
            })
        if grain == "month":
            candidates = sorted(set(candidates) | {
                field for field, positions in month_positions.items() if (not field_name or field == ref)
                and _time_group_shape(checklist, dimension, field, execution_result, positions, complete=True)
            })
        if field_name:
            if ref in candidates or dimension.get("applies_to_metrics") and (ref, grain) in aligned:
                _check_group_interval(analysis, result, dimension, ref, group_sources[ref])
            else:
                _missing_group(analysis, result, dimension, ref)
        elif candidates:
            raw = dimension.get("raw_text") or ""
            match = next((field for field in candidates if _shares_term(raw, _field_texts(analysis.catalog, field))), None)
            if match is None and grain in _GROUP_FORMATS and len(candidates) == 1:
                metadata = analysis.catalog.get_field(*candidates[0]) or {}
                if is_business_time(metadata):
                    match = candidates[0]
            if match:
                _check_group_interval(analysis, result, dimension, match, group_sources[match])
            else:
                unresolved.append((dimension, {field: group_sources[field] for field in candidates}))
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


def _local_key_sql(analysis, scope, expression):
    """保留当前层的输入列身份，避免把同源的不同计算混为同一个键。"""
    aliases = {column.name.casefold(): alias for column in expression.find_all(exp.Column)
               if not analysis._sources_for(scope, column, outer=False)
               and (alias := analysis._alias(scope, column)) is not None}
    expanded = expression.transform(
        lambda node: exp.Paren(this=aliases[node.name.casefold()].copy())
        if isinstance(node, exp.Column) and not node.table and node.name.casefold() in aliases else node
    ) if aliases else expression

    def resolve(node):
        if not isinstance(node, exp.Column):
            return node
        owners = analysis._sources_for(scope, node, outer=False)
        names = [name for name, source in analysis.sources[scope].items()
                 if len(owners) == 1 and source is owners[0]]
        return exp.column(node.name.casefold(), table=node.table.casefold() or (names[0] if len(names) == 1 else None))

    return _unwrap(expanded).transform(resolve).sql(dialect="sqlite", normalize=True)


def _source_unique(analysis, source, columns):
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
    return {_local_key_sql(analysis, source, expression) for expression in group} <= {
        _local_key_sql(analysis, source, key) for key in keys
    }


def _single_matching_row(analysis, scope, alias, columns):
    """唯一约束中除关联列外的其余列都限定为单个值时，每个关联键至多命中一行。"""
    source = analysis.sources[scope][alias]
    fixed = {(scope, source): {column.name.casefold() for column in columns if isinstance(column, exp.Column)}}
    if isinstance(source, Scope):
        inner = list(analysis.sources[source].values())
        if (not isinstance(source.expression, exp.Select) or len(inner) != 1 or not isinstance(inner[0], exp.Table)
                or source.expression.args.get("joins")):
            return False
        projected = [analysis._projected(source, name) for name in fixed.pop((scope, source))]
        fixed[source, inner[0]] = {item[0][1].name.casefold() for item in projected
                                   if len(item) == 1 and isinstance(item[0][1], exp.Column)}
    (owner, table), names = next(iter(fixed.items()))
    where = owner.expression.args.get("where")
    roots = [where.this] if where is not None else []
    # 外连接上的限定只作用于被关联的一侧，不能当作主表已经过滤。
    roots.extend(join.args["on"] for join in owner.expression.args.get("joins", ()) if join.args.get("on") is not None and (
        not join.side or join.side == "LEFT" and analysis.sources[owner].get(join.alias_or_name.casefold()) is table))
    for root in roots:
        for term in _conjuncts(root):
            predicate = _predicate(term)
            if (predicate and predicate[1] == "=" and isinstance(predicate[0], exp.Column)
                    and any(item is table for item in analysis._sources_for(owner, predicate[0], outer=False))):
                names.add(predicate[0].name.casefold())
    return any(key <= names for key in analysis.catalog.get_unique_keys(table.name.casefold()))


def _grouped_join_keys(analysis, source, operands, seen=frozenset()):
    if not isinstance(source, Scope) or source in seen or not isinstance(source.expression, exp.Select):
        return False, False
    groups = analysis.group_expressions(source)
    if not groups:
        parents = analysis.sources[source]
        if len(parents) != 1 or source.expression.args.get("joins"):
            return False, False
        # 沿单一来源代入投影。外层的计算会作为表达式保留，
        # 仅透传列在递归到聚合层后仍为无损等值比较。
        projections = []
        for operand in operands:
            columns = {}
            for column in walk_in_scope(operand):
                if not isinstance(column, exp.Column):
                    continue
                projected = analysis._projected(source, column.name.casefold())
                if len(projected) != 1 or not isinstance(projected[0][1], exp.Expression):
                    break
                columns[column] = exp.Paren(this=projected[0][1].copy())
            else:
                projections.append(operand.transform(lambda node: columns.get(node, node).copy()
                                                     if isinstance(node, exp.Column) else node))
        if operands and not projections:
            return False, False
        return _grouped_join_keys(analysis, next(iter(parents.values())), projections, seen | {source})
    if not any(
        isinstance(node, exp.AggFunc) for item in source.expression.selects for node in walk_in_scope(item)
    ):
        return False, False
    keys = {_local_key_sql(analysis, source, expression) for expression in groups}
    direct = set()
    matched = not operands
    for operand in operands:
        operand = _unwrap(operand)
        columns = [node for node in walk_in_scope(operand) if isinstance(node, exp.Column) and not node.is_star]
        used = set()
        for column in columns:
            projections = analysis._projected(source, column.name.casefold())
            if len(projections) != 1:
                break
            scope, expression = projections[0]
            used.add(_local_key_sql(analysis, scope, expression))
        else:
            if used and used <= keys:
                matched = True
                if isinstance(operand, exp.Column):
                    direct.update(used)
    return matched, keys <= direct


def _pure_synthetic_source(analysis, source):
    pending = [source]
    seen = set()
    while pending:
        current = pending.pop()
        if not isinstance(current, Scope) or not isinstance(current.expression, (exp.Select, exp.SetOperation, exp.Values)):
            return False
        if current not in seen:
            seen.add(current)
            pending.extend([*analysis.sources.get(current, {}).values(), *current.subquery_scopes, *_set_branches(current)])
    return True


def _synthetic_join_side(analysis, left, right, operands):
    if not all(isinstance(_unwrap(node), exp.Column) for pair in operands for node in pair):
        return None
    for side, skeleton, aggregate in ((0, left, right), (1, right, left)):
        if (_pure_synthetic_source(analysis, skeleton) and analysis.source_tables(aggregate)
                and all(_grouped_join_keys(analysis, aggregate, [pair[1 - side] for pair in operands]))):
            return side
    return None


def _literal_set_rows(query):
    if isinstance(query, exp.Select) and len(query.selects) == 1 and not any(
        value for key, value in query.args.items() if key not in {"expressions", "alias"}
    ):
        value = _literal_value(query.selects[0].unalias())
        return (value,) if value is not None else ()
    if isinstance(query, exp.Union) and not any(
        value for key, value in query.args.items() if key not in {"this", "expression", "distinct", "alias"}
    ):
        left, right = _literal_set_rows(query.left), _literal_set_rows(query.right)
        if left and right:
            rows = left + right
            return tuple(dict.fromkeys(rows)) if query.args.get("distinct") else rows
    return ()


def _constant_join_filter(analysis, scope, term, join):
    if (not isinstance(join, exp.Join) or join.side or join.method or join.kind not in {"", "INNER"}
            or not isinstance(term, exp.EQ) or _unwrap(join.args.get("on")) is not term):
        return None
    for column, constant in ((term.left, term.right), (term.right, term.left)):
        column, constant = _unwrap(column), _unwrap(constant)
        if not isinstance(constant, exp.Column) or not isinstance(column, exp.Column):
            continue
        sources = analysis._sources_for(scope, constant, outer=False)
        target = join.this.alias_or_name.casefold()
        left, right = (_join_side(analysis, scope, operand, target) for operand in (column, constant))
        if len(sources) != 1 or not left or not right or left[1] == right[1]:
            continue
        source = sources[0]
        if (not isinstance(source, Scope) or not source.is_cte or len(analysis.refs(scope, column)) != 1
                or [constant.name.casefold()] != list(analysis._source_names(source, frozenset()))):
            continue
        values = _literal_set_rows(source.expression)
        # SQLite 的类型亲和性和常用排序规则可能让不同字面量同时匹配同一行。
        keys = set()
        for value in values:
            if isinstance(value, str):
                if re.fullmatch(r"\s*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\s*", value):
                    value = float(value)
                else:
                    value = value.rstrip(" ").casefold()
            else:
                try:
                    value = float(value)
                except OverflowError:
                    return None
            keys.add(value)
        if values and len(keys) == len(values):
            return column, "in", values
    return None


def _calendar_output_groups(analysis, output, expressions=None):
    alignments = {}
    for scope in analysis.active_scopes:
        for _, target, pairs in _join_key_pairs(analysis, scope):
            sources = analysis.sources[scope]
            for alias, operands in pairs.items():
                side = _synthetic_join_side(analysis, sources[alias], sources[target], operands)
                if side is None:
                    continue
                skeleton_alias = (alias, target)[side]
                for pair in operands:
                    skeleton, key = (_unwrap(pair[side]), _unwrap(pair[1 - side]))
                    refs = analysis.refs(scope, key)
                    if len(refs) != 1:
                        continue
                    ref = next(iter(refs))
                    origin_scope, origin = analysis.origin(scope, key)
                    grain = _time_grain(_sqlite_time_literals(analysis, origin_scope, origin))
                    field = analysis.catalog.get_field(*ref) or {}
                    if isinstance(origin, exp.Column):
                        grain = field.get("time_grain")
                    if grain in _GROUP_FORMATS and field.get("time_grain") and not _shifted_time_expression(
                        analysis, origin_scope, origin,
                    ):
                        alignments.setdefault((scope, skeleton_alias, skeleton.name.casefold()), set()).add((ref, grain))

    matched = set()
    if not alignments:
        return matched
    # 只沿直接投影追踪，避免把经过变换的展示列当成同一个分组键。
    pending = [(output, expression) for expression in (
        _output_expressions(analysis, output) if expressions is None else expressions
    )]
    seen = set()
    while pending:
        scope, expression = pending.pop()
        column = _unwrap(expression)
        if not isinstance(column, exp.Column):
            continue
        name, qualifier = column.name.casefold(), column.table.casefold()
        marker = (scope, name, qualifier)
        if marker in seen:
            continue
        seen.add(marker)
        owners = analysis._sources_for(scope, column, outer=False)
        if len(owners) != 1:
            continue
        for alias, source in analysis.sources[scope].items():
            if source is owners[0] and (not qualifier or alias == qualifier):
                matched.update(alignments.get((scope, alias, name), ()))
        projections = analysis._projected(owners[0], name)
        if len(projections) == 1:
            pending.extend(projections)
    return matched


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


def _join_key_pairs(analysis, scope):
    if not isinstance(scope.expression, exp.Select):
        return
    sources = analysis.sources.get(scope, {})
    from_clause = scope.expression.args.get("from_") or scope.expression.args.get("from")
    base_alias = from_clause.this.alias_or_name.casefold() if from_clause else None
    previous = {base_alias} if base_alias in sources else set()
    for join in scope.expression.args.get("joins", ()):
        target = join.this.alias_or_name.casefold()
        if target not in sources:
            continue
        pairs = {}
        on = join.args.get("on")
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
        yield join, target, pairs
        previous.add(target)


def _scalar_aggregate(source):
    if not isinstance(source, Scope) or not isinstance(source.expression, exp.Select):
        return False
    select = source.expression
    return select.args.get("group") is None and any(
        isinstance(node, exp.AggFunc) and not node.find_ancestor(exp.Window)
        for projection in select.selects for node in walk_in_scope(projection)
    )


def _scalar_aggregate_cte(source):
    return isinstance(source, Scope) and source.is_cte and _scalar_aggregate(source)


def _check_joins(checklist, analysis, result):
    metrics = [analysis.catalog.get_metric(item.get("metric_id")) or {} for item in checklist.get("metrics") or []
               if item.get("match") != "inferred" or _strict_metric(item, checklist)]
    metric_tables = {item["source_table"] for item in metrics if item.get("source_table")} & analysis.active_tables
    bound_groups = {(_field_ref(analysis, item.get("field")), item.get("grain"))
                    for item in checklist.get("group_by") or [] if item.get("applies_to_metrics")
                    and item.get("grain") in {"month", "quarter", "year"}}
    for scope in analysis.scopes:
        if not isinstance(scope.expression, exp.Select):
            continue
        sources = analysis.sources[scope]
        from_clause = scope.expression.args.get("from_") or scope.expression.args.get("from")
        base_alias = from_clause.this.alias_or_name.casefold() if from_clause else None
        from_source = sources.get(base_alias)
        count_tables = metric_tables or (analysis.source_tables(from_source) if from_source is not None else set())
        scalar_left = _scalar_aggregate(from_source)
        for join, target, pairs in _join_key_pairs(analysis, scope):
            if _constant_join_filter(analysis, scope, _unwrap(join.args.get("on")), join):
                scalar_left = False
                continue
            scalar_right = _scalar_aggregate(sources[target])
            scalar_cross = (scalar_left and scalar_right and join.kind in {"", "CROSS"}
                            and not (join.side or join.method or join.args.get("on") or join.args.get("using")))
            scalar_left = scalar_left and scalar_right and join.side != "FULL"
            if not pairs and not scalar_cross:
                right_tables = "、".join(sorted(analysis.source_tables(sources[target]))) or target
                result.add("V6", f"表「{right_tables}」的关联缺少可核实的目录关联键，请用 ON 指定关联条件。")
            for alias, operands in pairs.items():
                left_source, right_source = sources[alias], sources[target]
                if _synthetic_join_side(analysis, left_source, right_source, operands) is not None:
                    continue
                if join.side == "LEFT" and _ranked_primary_key_join(analysis, scope, target, join.args["on"], operands):
                    continue
                anti = join.side == "LEFT" and _antijoin_filter(
                    analysis, scope, target, [right for _, right in operands if isinstance(right, exp.Column)],
                )
                _check_join_pair(analysis, result, scope, alias, target, operands, count_tables, bound_groups, anti)


def _check_semijoin_keys(analysis, result):
    for outer, root in analysis.conditions(filters=True):
        for term in walk_in_scope(root):
            if isinstance(term, exp.Exists):
                query = _unwrap(term.this)
            elif isinstance(term, exp.In) and isinstance(term.args.get("query"), exp.Subquery):
                query = term.args["query"].this
            else:
                continue
            inner = analysis.scopes_by_expression.get(id(query))
            if inner is None:
                continue
            local = _source_scopes(analysis, inner)
            boundary, _ = _semijoin_links(analysis, outer, inner, term, local)
            verified, _ = _semijoin_links(analysis, outer, inner, term, local, check_interval=True)
            for left, right in boundary:
                if left == right:
                    continue
                relation = _relation(analysis, left, right) or {}
                required = {(pair["from_column"], pair["to_column"]) for pair in relation.get("join_columns", ())}
                if not required or not required <= verified.get((left, right), set()):
                    result.add("V6", f"子查询「{left}」与「{right}」未使用完整的目录关联键或有效区间。")


def _ranked_primary_key_join(analysis, scope, alias, on, operands):
    ranked = analysis.sources[scope][alias]
    if not isinstance(ranked, Scope):
        return False
    windows = []
    for term in _conjuncts(on):
        spec = _predicate(term)
        if spec and spec[1:] == ("=", (1,)) and isinstance(spec[0], exp.Column) and (
            _join_side(analysis, scope, spec[0], alias) == (alias, True)
        ):
            source, window = analysis.origin(scope, spec[0])
            if source is ranked and isinstance(window, exp.Window) and isinstance(window.this, exp.RowNumber) and (
                window.args.get("order") is not None
            ):
                windows.append(window)
    if not windows:
        return False

    def local_key(column):
        column = _unwrap(column)
        side = _join_side(analysis, ranked, column, "") if isinstance(column, exp.Column) else None
        return (side[0], column.name.casefold()) if side else None

    refs = set()
    keys = set()
    for left, right in operands:
        left, right = map(_unwrap, (left, right))
        if not all(isinstance(node, exp.Column) and _key_expression(analysis, scope, node) for node in (left, right)):
            return False
        fields = analysis.refs(scope, left)
        if len(fields) != 1 or fields != analysis.refs(scope, right):
            return False
        projections = analysis._projected(ranked, right.name.casefold())
        if len(projections) != 1 or (key := local_key(projections[0][1])) is None:
            return False
        keys.add(key)
        refs.update(fields)
    tables = {table for table, _ in refs}
    if len(tables) != 1:
        return False
    parent = next(iter(tables))
    primary = (analysis.catalog.get_table(parent) or {}).get("primary_key") or ()
    return refs == {(parent, column.casefold()) for column in primary} and any(
        keys == {local_key(column) for column in window.args.get("partition_by") or ()} for window in windows
    )


def _month_key_has_fixed_year(analysis, scope, column):
    scope, month = analysis.origin(scope, column)
    where = scope.expression.args.get("where")
    if not where or not isinstance(month, exp.Substring) or _time_grain(month) != "month":
        return False
    refs = analysis.refs(scope, month.this)
    if len(refs) != 1 or not (analysis.catalog.get_field(*next(iter(refs))) or {}).get("time_grain"):
        return False
    key = _local_key_sql(analysis, scope, month.this)
    bounds = {}
    for term in _conjuncts(where.this):
        spec = _predicate(_sqlite_time_literals(analysis, scope, term))
        if spec and spec[1] in {">=", "<"} and _local_key_sql(analysis, scope, spec[0]) == key:
            if day := _day(spec[2][0]):
                bounds.setdefault(spec[1], []).append(day)
    start, end = max(bounds.get(">=", ()), default=None), min(bounds.get("<", ()), default=None)
    return bool(start and end and start < end and start.year == (end - timedelta(days=1)).year)


def _lossless_group_operand(analysis, scope, operand):
    node = _unwrap(operand)
    if _strftime_format(node) == "%Y-%m" and isinstance(node, exp.Anonymous) and len(node.expressions) == 3:
        _, value, modifier = node.expressions
        parts = list(_concat_parts(value))
        shift = _literal_value(modifier)
        if (len(parts) == 2 and isinstance(parts[0], exp.Column) and _literal_value(parts[1]) == "-01"
                and isinstance(shift, str) and re.fullmatch(r"[+-]\d+\s+(?:months?|years?)", shift)
                and _time_grain(analysis.origin(scope, parts[0])[1]) == "month"
                and any((analysis.catalog.get_field(*ref) or {}).get("time_grain")
                        for ref in analysis.refs(scope, parts[0]))):
            # 先补为月初再平移整月，可保留完整月键。
            return parts[0]
    if _previous_year_month_text(analysis, scope, node):
        return _unwrap(list(_concat_parts(node))[1].this)
    parts = list(_concat_parts(node))
    if len(parts) == 2 and isinstance(parts[0], exp.Literal) and parts[0].is_string and re.fullmatch(
        r"\d{4}-", parts[0].this,
    ):
        month = parts[1]
        if (isinstance(month, exp.Substring) and isinstance(month.this, exp.Column)
                and _literal_value(month.args.get("start")) == 6 and _literal_value(month.args.get("length")) == 2
                and _month_key_has_fixed_year(analysis, scope, month.this)):
            return month.this
    return operand


def _join_output_aliases(analysis, scope):
    aliases = set()
    for item in scope.expression.selects:
        if item.is_star:
            aliases.update((item.table.casefold(),) if isinstance(item, exp.Column) and item.table
                           else analysis.sources[scope])
        for node in walk_in_scope(item):
            if isinstance(node, exp.Column) and not node.is_star:
                if side := _join_side(analysis, scope, node, ""):
                    aliases.add(side[0])
            elif isinstance(node, exp.AggFunc) and node.find(exp.Column) is None:
                aliases.update(analysis.sources[scope])
    return aliases or set(analysis.sources[scope])


def _check_join_pair(analysis, result, scope, left_alias, right_alias, operands, count_tables, bound_groups, anti=False):
    left_source, right_source = (analysis.sources[scope][alias] for alias in (left_alias, right_alias))
    table_pairs = {}
    for left, right in operands:
        left_refs, right_refs = analysis.refs(scope, left), analysis.refs(scope, right)
        if len(left_refs) == len(right_refs) == 1:
            left_ref, right_ref = next(iter(left_refs)), next(iter(right_refs))
            table_pairs.setdefault((left_ref[0], right_ref[0]), []).append((left_ref, right_ref, left, right))
    if not table_pairs:
        result.add("V6", "无法追溯关联条件的物理字段，请按目录使用可核实的关联键。")
        return
    left_keys, right_keys = ([pair[index] for pair in operands] for index in (0, 1))
    grouped_left, unique_left = _grouped_join_keys(
        analysis, left_source, [_lossless_group_operand(analysis, scope, key) for key in left_keys])
    grouped_right, unique_right = _grouped_join_keys(
        analysis, right_source, [_lossless_group_operand(analysis, scope, key) for key in right_keys])
    if all(_grouped_join_keys(analysis, source, ())[0] for source in (left_source, right_source)) and not anti:
        used = _join_output_aliases(analysis, scope)
        if (left_alias in used and not unique_right) or (right_alias in used and not unique_left):
            result.add("V6", "聚合结果的关联未保留对侧完整分组键，可能重复累计输出来源的行。"
                       "请使用无损的分组键等值关联，或先按关联键重新汇总。")
            return
    for (left, right), pairs in table_pairs.items():
        left_refs, right_refs = {pair[0] for pair in pairs}, {pair[1] for pair in pairs}
        left_unique, right_unique = (
            _source_unique(analysis, source, columns) or _single_matching_row(analysis, scope, alias, columns)
            for source, alias, columns in ((left_source, left_alias, [pair[2] for pair in pairs]),
                                           (right_source, right_alias, [pair[3] for pair in pairs]))
        )
        right_unique = right_unique or anti
        if (left == right and grouped_left and grouped_right and (unique_left or unique_right)
                and analysis.source_tables(left_source) == analysis.source_tables(right_source) == {left}):
            continue
        if left == right and left_source is right_source and (left_unique or right_unique):
            continue
        if left_unique and right_unique and any(
            left_ref == right_ref and grain in {"month", "quarter", "year"}
            and _time_grain(analysis.origin(scope, right_expr)[1]) == grain
            for left_ref, right_ref, left_expr, right_expr in pairs
            if (grain := _time_grain(analysis.origin(scope, left_expr)[1]))
        ):
            continue
        if left_unique and right_unique and any(
            (left_ref, grain) in bound_groups and (right_ref, grain) in bound_groups
            and _time_grain(analysis.origin(scope, right_expr)[1]) == grain
            for left_ref, right_ref, left_expr, right_expr in pairs
            if (grain := _time_grain(analysis.origin(scope, left_expr)[1]))
        ):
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
    return ((isinstance(node, exp.Lower) and isinstance(inner := _unwrap(node.this), exp.Trim)
             and not inner.args.get("expression") and not inner.args.get("position"))
            or (isinstance(node, exp.Trim) and not node.args.get("expression") and not node.args.get("position")
                and isinstance(_unwrap(node.this), exp.Lower)))


def _enum_variants(info, value, rule):
    code = _enum_code(value, info)
    return {code, *(dirty for dirty, target in rule.get("value_map", {}).items() if target == code)}


_CLEANING_FUNCTIONS = frozenset({
    "abs", "char", "coalesce", "glob", "ifnull", "iif", "instr", "length", "like", "lower", "ltrim", "nullif",
    "replace", "round", "rtrim", "substr", "substring", "trim", "upper",
})


def _equivalent_cleaning(origin, info, rule, values, operator):
    """在隔离的内存连接中验证规范码的含义及其变体。"""
    if origin is None:
        return False
    codes = set(info["enums"]) | set(rule["value_map"].values())
    # 规范码分支和脏值分支均含列引用、比较与返回值。
    limit = min(2000, 150 + 24 * (len(rule["value_map"]) + 2 * len(codes)))
    nodes = list(islice(origin.walk(), limit + 1))
    columns = {node.name.casefold() for node in nodes if isinstance(node, exp.Column)}
    if len(nodes) > limit or len(columns) != 1 or any(
        isinstance(node, (exp.Query, exp.Table, exp.AggFunc, exp.Window, exp.Placeholder, exp.Parameter))
        for node in nodes
    ):
        return False
    scalar = origin.transform(lambda node: exp.Placeholder(this="sample") if isinstance(node, exp.Column) else node)
    normalized_sql = "SELECT " + scalar.sql(dialect="sqlite")
    if operator in _REVERSE:
        comparison = next(cls for cls, symbol in _OPERATORS.items() if symbol == operator)
        scalar = comparison(this=scalar, expression=exp.convert(values[0]))
    elif operator in {"in", "not_in"}:
        scalar = exp.In(this=scalar, expressions=[exp.convert(value) for value in values])
        if operator == "not_in":
            scalar = exp.Not(this=scalar)
    elif operator == "between":
        scalar = exp.and_(exp.GTE(this=scalar, expression=exp.convert(values[0])),
                          exp.LTE(this=scalar.copy(), expression=exp.convert(values[1])))
    elif operator:
        return False
    statement = "SELECT " + scalar.sql(dialect="sqlite")
    if len(statement) > 65536:
        return False
    selected = {_enum_code(value, info) for value in values}
    fallback = rule.get("fallback")
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            if hasattr(db, "setlimit"):
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
            db.set_authorizer(lambda action, _argument, name, *_context: sqlite3.SQLITE_OK if (
                action == sqlite3.SQLITE_SELECT or action == sqlite3.SQLITE_FUNCTION and name in _CLEANING_FUNCTIONS
            ) else sqlite3.SQLITE_DENY)

            def evaluate(sql, sample):
                return db.execute(sql, {"sample": sample}).fetchone()[0]

            for code in codes:
                variants = _enum_variants(info, code, rule)
                canonical = evaluate(normalized_sql, code)
                # 无显式筛选时，保留可与字典规范码对应的稳定分组值。
                label = info["enums"].get(code, {}).get("label")
                normalized = str(canonical).strip().casefold()
                if canonical is None or normalized not in {term.strip().casefold() for term in (code, label)
                                                           if term is not None}:
                    return False
                if operator:
                    canonical_match = evaluate(statement, code)
                    if canonical_match is None or any(evaluate(statement, value) != canonical_match
                                                      for value in variants - {code}):
                        return False
                    if operator in {"=", "in", "!=", "not_in"}:
                        expected = (code in selected) != (operator in {"!=", "not_in"})
                        if bool(canonical_match) != expected:
                            return False
                elif any(evaluate(normalized_sql, value) != canonical for value in variants - {code}):
                    return False
            if fallback is not None:
                unknown = "\x01"
                while unknown in codes or unknown in rule["value_map"]:
                    unknown += "\x01"
                # 对分组核对兜底值，对筛选核对兜底值是否进入结果。
                if not operator:
                    if evaluate(normalized_sql, unknown) != evaluate(normalized_sql, fallback):
                        return False
                elif operator in {"=", "in", "!=", "not_in"}:
                    expected = (fallback in selected) != (operator in {"!=", "not_in"})
                    if bool(evaluate(statement, unknown)) != expected:
                        return False
    except (sqlite3.Error, SqlglotError, ValueError, OverflowError):
        return False
    return True


def _cleaned(analysis, scope, expression, info, rule, values, operator=None):
    _, origin = analysis.origin(scope, expression)
    mode = rule.get("mode")
    if origin is None:
        return False
    if mode == "enum_case_map":
        if isinstance(origin, exp.Column) and values and operator in {"=", "in"} and not (
                rule.get("fallback") in {_enum_code(value, info) for value in values}):
            if all(_enum_variants(info, value, rule) <= set(values) for value in values):
                return True
        return _equivalent_cleaning(origin, info, rule, values, operator)
    if mode == "expression":
        try:
            template = cleaning_expression(rule, exp.column("_value"))
            if rule.get("fallback") is not None:
                template = exp.Coalesce(this=template, expressions=[exp.convert(rule["fallback"])])
        except SqlglotError:
            return False
        refs = analysis.refs(scope, expression)
        normalize = lambda tree: _unwrap(tree).transform(
            lambda node: exp.column("_value") if isinstance(node, exp.Column) else _unwrap(node))
        return len(refs) == 1 and normalize(origin) == normalize(template)
    return False


def _matches_canonical_cleaning(analysis, origin_scope, origin, ref, info):
    """直接比对规范 AST，匹配时跳过 SQLite 采样。"""
    if origin is None:
        return False
    source_column = None
    for column in origin.find_all(exp.Column):
        key = (column.table.casefold(), column.name.casefold())
        if source_column is None:
            if analysis.refs(origin_scope, column) != {ref} or not isinstance(
                analysis.origin(origin_scope, column)[1], exp.Column
            ):
                return False
            source_column = key
        elif source_column != key:
            return False

    def without_parentheses(node):
        tree = _unwrap(node).copy()
        for paren in list(tree.find_all(exp.Paren)):
            paren.replace(paren.this)
        return tree

    try:
        expected = sqlglot.parse_one(_cleaned_column("_value", info, max_sql_length=262144), read="sqlite")
        actual = without_parentheses(origin).transform(
            lambda node: exp.column("_value") if isinstance(node, exp.Column) else node)
        return actual == without_parentheses(expected)
    except (DirectCompilationError, SqlglotError, RecursionError):
        return False


def _cleaning_matches(analysis, scope, expression, ref, info, values, operator=None):
    origin_scope, origin = analysis.origin(scope, expression)
    if _matches_canonical_cleaning(analysis, origin_scope, origin, ref, info):
        return True
    rules = _cleaning_rules(info)
    return len(rules) == 1 and _cleaned(analysis, scope, expression, info, rules[0], values, operator)


def _check_cleaning(analysis, result):
    clean_fields = {}
    for ref in analysis.fields:
        info = _enum_info(analysis.catalog, ref)
        if _cleaning_rules(info):
            clean_fields[ref] = info
    if not clean_fields:
        return

    def check(scope, node, values, action, operator=None):
        refs = analysis.refs(scope, node)
        if len(refs) != 1:
            return
        ref = next(iter(refs))
        if ref in clean_fields:
            if not _cleaning_matches(analysis, scope, node, ref, clean_fields[ref], values, operator):
                result.add("V7", f"字段「{_physical_field(ref)}」存在脏码值，请按目录清洗规则规范化后再{action}。")

    for scope, column, op, values in _filter_predicates(analysis, analysis.conditions(filters=True)):
        if op not in {"is_null", "is_not_null"}:
            check(scope, column, values, "筛选", op)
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
        start, end = condition.get("start"), condition.get("end_exclusive")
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
        ref = _field_ref(analysis, condition.get("time_event")) if _strict_time(checklist, condition, analysis.catalog) else None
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
                if not _cleaning_rules(info) or not _cleaning_matches(
                    analysis, scope, expression, (table, column), info, (value,)
                ):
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


def _conditional_years(analysis, scope, expression):
    predicates = [expression.expression.this] if isinstance(expression, exp.Filter) else []
    for case in expression.find_all(exp.Case):
        predicates.extend(exp.EQ(this=case.this.copy(), expression=branch.this.copy()) if case.this else branch.this
                          for branch in case.args["ifs"])
    years = set()
    for predicate in predicates:
        for term in _conjuncts(predicate):
            spec = _predicate(_sqlite_time_literals(analysis, scope, term))
            if not spec or spec[1] != "=" or not re.fullmatch(r"[1-9][0-9]{3}", str(spec[2][0])):
                continue
            operand, _, (year,) = spec
            source, origin = analysis.origin(scope, operand)
            refs = analysis.refs(scope, operand)
            if len(refs) == 1 and _calendar_part(_sqlite_time_literals(analysis, source, origin)) == "year" and (
                not _shifted_time_expression(analysis, source, origin)
            ):
                years.add((next(iter(refs)), int(year)))
    return years


def _previous_period_order(analysis, scope, window):
    order = window.args.get("order")
    if not order or not order.expressions:
        return False
    leading_order = order.expressions[0]
    if bool(leading_order.args.get("desc")) != isinstance(window.this, exp.Lead):
        return False
    key = leading_order.this
    refs = analysis.refs(scope, key)
    if not refs:
        return bool(_calendar_output_groups(analysis, scope, (key,)))
    origin_scope, origin = analysis.origin(scope, key)
    return (all((analysis.catalog.get_field(*ref) or {}).get("time_grain") for ref in refs)
            and not _uses_aggregate(analysis, origin_scope, origin)
            and (isinstance(origin, exp.Column) or bool(_time_grain(_sqlite_time_literals(analysis, origin_scope, origin)))))


def _comparison_measures(analysis, scope, expression, grain, bindings=(), seen=frozenset(), *, month_over_month=False):
    expression = _unwrap(expression)
    if projection := analysis._scalar_projection(expression):
        scope, expression = projection
    marker = (scope, id(expression))
    if marker in seen:
        return
    seen = seen | {marker}
    if isinstance(expression, exp.Column):
        origins = analysis._sources_for(scope, expression)
        if len(origins) == 1:
            projections = analysis._projected(origins[0], expression.name.casefold())
            if len(projections) == 1:
                side = _join_side(analysis, scope, expression, "")
                local = (*bindings, (scope, side[0])) if side else bindings
                origin_scope, origin = projections[0]
                yield from _comparison_measures(analysis, origin_scope, origin, grain, local, seen,
                                                month_over_month=month_over_month)
        return
    if isinstance(expression, exp.Window) and isinstance(expression.this, (exp.Lag, exp.Lead)):
        shift = expression.this.args.get("offset")
        offset = _literal_value(shift) if shift is not None else 1
        expected = 1 if month_over_month else {"month": 12, "quarter": 4, "year": 1}.get(grain)
        valid_offset = offset == expected or not month_over_month and offset == 1 and expression.args.get("partition_by")
        if valid_offset and _previous_period_order(analysis, scope, expression):
            for origin, bound, periods, _, years in _comparison_measures(
                analysis, scope, expression.this.this, grain, bindings, seen, month_over_month=month_over_month,
            ):
                yield origin, bound, periods, True, years
        return
    if isinstance(expression, exp.AggFunc) or isinstance(expression, exp.Filter) and isinstance(expression.this, exp.AggFunc):
        predicates = [expression]
        for case in expression.find_all(exp.Case):
            if case.this:
                predicates.extend(exp.EQ(this=case.this.copy(), expression=branch.this.copy()) for branch in case.args["ifs"])
        periods = frozenset(_date_signature(analysis, scope, term) for predicate in predicates
                            for term, _ in _time_filter_nodes(analysis, scope, predicate))
        yield scope, bindings, periods, False, _conditional_years(analysis, scope, expression)
        return
    for child in expression.iter_expressions():
        yield from _comparison_measures(analysis, scope, child, grain, bindings, seen, month_over_month=month_over_month)


def _previous_year_month_text(analysis, scope, expression):
    parts = list(_concat_parts(expression))
    if len(parts) != 2:
        return None
    year, suffix = parts
    if not isinstance(suffix, exp.Substring):
        return None
    if isinstance(year, exp.Cast) and year.to.this == exp.DataType.Type.TEXT:
        shift = _unwrap(year.this)
    elif (isinstance(year, exp.Anonymous) and year.name.casefold() == "printf" and len(year.expressions) == 2
          and _literal_value(year.expressions[0]) == "%04d"):
        shift = _unwrap(year.expressions[1])
    else:
        return None
    if not isinstance(shift, exp.Sub) or _literal_value(shift.right) != 1:
        return False
    prefix = _unwrap(shift.left)
    if isinstance(prefix, exp.Cast):
        prefix = _unwrap(prefix.this)
    return (isinstance(prefix, exp.Substring) and _literal_value(prefix.args.get("start")) == 1
            and _literal_value(prefix.args.get("length")) == 4
            and _literal_value(suffix.args.get("start")) == 5
            and (suffix.args.get("length") is None or _literal_value(suffix.args["length"]) == 3)
            and prefix.this == suffix.this
            and _time_grain(analysis.origin(scope, prefix.this)[1]) == "month")


def _has_shifted_period_join(analysis, scope, left_alias, right_alias):
    # 同一预聚合数据源的自连接必须改变一个周期键，不能把同一期与自身作差。
    for _, condition in analysis.conditions(scopes={scope}):
        for term in _conjuncts(condition):
            if not isinstance(term, exp.EQ):
                continue
            left_side, right_side = (_join_side(analysis, scope, operand, left_alias)
                                     for operand in (term.left, term.right))
            if not left_side or not right_side or {left_side[0], right_side[0]} != {left_alias, right_alias}:
                continue
            if (analysis.refs(scope, term.left) == analysis.refs(scope, term.right)
                    and any((analysis.catalog.get_field(*ref) or {}).get("time_grain")
                            for ref in analysis.refs(scope, term.left))
                    and not all(_key_expression(analysis, scope, operand) for operand in (term.left, term.right))
                    and not all(isinstance(_unwrap(operand), exp.Column) for operand in (term.left, term.right))):
                text_shifts = [_previous_year_month_text(analysis, scope, node) for node in (term.left, term.right)]
                if all(value is None for value in text_shifts) or (
                    text_shifts.count(True) == 1 and text_shifts.count(None) == 1
                    and any(isinstance(_unwrap(node), exp.Column)
                            for node in (term.left, term.right))
                ):
                    return True
    return False


def _different_period_measures(analysis, left, right, year_windows):
    left_scope, left_bindings, left_dates, left_shifted, left_years = left
    right_scope, right_bindings, right_dates, right_shifted, right_years = right
    if left_shifted != right_shifted:
        return True
    if left_scope is right_scope and (left_years or right_years):
        if len(left_years) != 1 or len(right_years) != 1:
            return False
        (left_ref, left_year), = left_years
        (right_ref, right_year), = right_years
        return left_ref == right_ref and any(
            ref in {None, left_ref} and {left_year, right_year} == {year, year - 1} for ref, year in year_windows
        )
    if left_dates and right_dates and left_dates != right_dates:
        return True
    distinct_aliases = [(scope, left_alias, right_alias) for scope, left_alias in left_bindings
                        for other, right_alias in right_bindings if scope is other and left_alias != right_alias]
    return bool(distinct_aliases) and (left_scope is not right_scope or any(
        _has_shifted_period_join(analysis, scope, left_alias, right_alias) for scope, left_alias, right_alias in distinct_aliases
    ))


def _output_expressions(analysis, scope):
    for item in scope.expression.selects:
        if item.is_star:
            table = item.table if isinstance(item, exp.Column) else None
            yield from (exp.column(name, table=table) for name in analysis._star_names(scope, item))
        else:
            yield item.unalias()


def _has_period_comparison(checklist, analysis, *, month_over_month=False):
    if not any(item.get("start") and item.get("end_exclusive") for item in checklist.get("time_conditions") or ()):
        return False
    if not analysis.scopes:
        return False
    year_windows = [(_field_ref(analysis, item.get("time_event")), start.year)
                    for item in checklist.get("time_conditions") or ()
                    if (start := _day(item.get("start"))) and (end := _day(item.get("end_exclusive")))
                    and start < end and start.year == (end - timedelta(days=1)).year]
    grains = {item.get("grain") for item in checklist.get("group_by") or ()} & {"month", "quarter", "year"}
    grain = next(iter(grains)) if len(grains) == 1 else "year"
    scope = analysis.scopes[-1]
    for output in _output_expressions(analysis, scope):
        origin_scope, expression = analysis.origin(scope, output)
        for node in walk_in_scope(expression):
            if not isinstance(node, (exp.Sub, exp.Div)):
                continue
            left = list(_comparison_measures(analysis, origin_scope, node.left, grain,
                                             month_over_month=month_over_month))
            right = list(_comparison_measures(analysis, origin_scope, node.right, grain,
                                              month_over_month=month_over_month))
            if any(_different_period_measures(analysis, lhs, rhs, [] if month_over_month else year_windows)
                   for lhs in left for rhs in right):
                return True
    return False


def _previous_period_windows(analysis, scope, expression, seen=frozenset()):
    scope, expression = analysis.origin(scope, expression)
    key = (scope, id(expression))
    if key in seen:
        return
    for node in walk_in_scope(expression):
        if (isinstance(node, exp.Window) and isinstance(node.this, (exp.Lag, exp.Lead))
                and _previous_period_order(analysis, scope, node)):
            yield scope, node
        elif isinstance(node, exp.Column) and node is not expression:
            yield from _previous_period_windows(analysis, scope, node, seen | {key})


def _display_period(value, grain):
    match = _GROUP_FORMATS[grain].fullmatch(str(value).strip())
    if not match or match[1] is None:
        return None
    number = next((int(part) for part in match.groups()[1:] if part), 1)
    return date(int(match[1]), (number - 1) * 3 + 1 if grain == "quarter" else number, 1)


def _lag_where_cuts_baseline(analysis, scope, where, ref, grain, baseline):
    for term in _conjuncts(where.this):
        term = _sqlite_time_literals(analysis, scope, term)
        if isinstance(term, exp.Between):
            operand, lower_bound, *_ = term.iter_expressions()
            op, value = ">=", _literal_value(lower_bound)
        elif (spec := _predicate(term)) and spec[1] in {">", ">="}:
            operand, op, (value,) = spec
        else:
            continue
        boundary = _midnight_boundary(value) or _display_period(value, grain)
        if not boundary or analysis.refs(scope, operand) != {ref}:
            continue
        source, origin = analysis.origin(scope, operand)
        key_grain = _time_grain(_sqlite_time_literals(analysis, source, origin))
        if boundary > baseline or boundary == baseline and op == ">" and (
            key_grain == grain or _display_period(value, grain) is not None
        ):
            return True
    return False


def _lag_loses_baseline(checklist, analysis, execution, derived):
    rows = execution.get("rows") or ()
    if not rows or not analysis.scopes or not analysis.tree.find(exp.Lag, exp.Lead):
        return False
    shifts = {item.get("calc_type") for item in derived} & {"mom", "yoy"}
    if not shifts:
        return False
    output = analysis.scopes[-1]
    outputs = list(_output_expressions(analysis, output))
    refs = [analysis.refs(output, expression) for expression in outputs]
    for condition in checklist.get("time_conditions") or ():
        ref = _field_ref(analysis, condition.get("time_event"))
        start = _day(condition.get("start"))
        if not start or not ref:
            continue
        for dimension in checklist.get("group_by") or ():
            grain = dimension.get("grain")
            if grain not in _GROUP_FORMATS or _field_ref(analysis, dimension.get("field")) not in {None, ref}:
                continue
            month = {"month": start.month, "quarter": (start.month - 1) // 3 * 3 + 1, "year": 1}[grain]
            display_start = date(start.year, month, 1)
            baselines = {_shift_month(display_start, -12 if calc == "yoy" else -1) for calc in shifts}
            for index, expression in enumerate(outputs):
                if not any(index < len(row) and row[index] is None and any(
                    fields == {ref} and pos < len(row) and _display_period(row[pos], grain) == display_start
                    for pos, fields in enumerate(refs)
                ) for row in rows):
                    continue
                for scope, window in _previous_period_windows(analysis, output, expression):
                    order, where = window.args.get("order"), scope.expression.args.get("where")
                    if where is not None and order is not None and ref in analysis.refs(scope, order) and any(
                        _lag_where_cuts_baseline(analysis, scope, where, ref, grain, baseline) for baseline in baselines
                    ):
                        return True
    return False


def _projected_nodes(analysis, roots=None):
    if not analysis.scopes:
        return
    output = analysis.scopes[-1]
    pending = ([(output, item) for item in _output_expressions(analysis, output)] if roots is None else list(roots))
    visited = set()
    while pending:
        scope, expression = pending.pop()
        scope, expression = analysis.origin(scope, expression)
        if (scope, expression) in visited:
            continue
        visited.add((scope, expression))
        for node in walk_in_scope(expression):
            yield scope, node
            if isinstance(node, (exp.Column, exp.Subquery)) and node is not expression:
                pending.append((scope, node))


def _aggregate_value(analysis, scope, expression, *, scalar_cte_only=False, seen=frozenset()):
    """外层可对聚合值做算术或空值处理，原始行列不能充当聚合值。"""
    marker = (scope, expression)
    if marker in seen:
        return False
    aggregated = False
    for node in walk_in_scope(expression, prune=lambda node: isinstance(node, (exp.AggFunc, exp.Filter, exp.Subquery))):
        if isinstance(node, exp.Subquery):
            projection = analysis._scalar_projection(node)
            if (scalar_cte_only or not projection or projection[0].expression.args.get("group")
                    or not _aggregate_value(analysis, *projection, seen=seen | {marker})):
                return False
            aggregated = True
            continue
        if isinstance(node, (exp.Query, exp.Window)):
            return False
        if isinstance(node, exp.AggFunc) or isinstance(node, exp.Filter) and isinstance(node.this, exp.AggFunc):
            if node.find_ancestor(exp.Window):
                return False
            aggregated = True
        if isinstance(node, exp.Column):
            sources = analysis._sources_for(scope, node)
            if len(sources) != 1 or not isinstance(sources[0], Scope):
                return False
            if scalar_cte_only and not _scalar_aggregate_cte(sources[0]):
                return False
            projected = analysis._projected(sources[0], node.name.casefold())
            if len(projected) != 1 or not _aggregate_value(
                analysis, *projected[0], scalar_cte_only=scalar_cte_only, seen=seen | {marker},
            ):
                return False
            aggregated = True
    return aggregated


def _ratio_divisions(analysis, *, scalar_cte_only=False):
    for scope, node in _projected_nodes(analysis):
        if (isinstance(node, exp.Div) and _aggregate_value(analysis, scope, node.this)
                and _aggregate_value(analysis, scope, node.expression, scalar_cte_only=scalar_cte_only)):
            yield scope, node


def _has_result_ratio(analysis):
    if next(_ratio_divisions(analysis), None):
        return True

    def measure(scope, operand):
        return _uses_aggregate(analysis, scope, operand) or any(
            field.get("semantic_role") == "measure" for ref in analysis.refs(scope, operand)
            if (field := analysis.catalog.get_field(*ref))
        )

    for scope, node in _projected_nodes(analysis):
        if isinstance(node, exp.Div) and all(measure(scope, operand) for operand in (node.this, node.expression)):
            # 支持宽表中的现成度量，也支持分组聚合配合窗口计算全局分母。
            return True
        if isinstance(node, exp.Avg) and isinstance(indicator := _unwrap(node.this), exp.Case):
            outputs = [_literal_value(branch.args.get("true")) for branch in indicator.args.get("ifs", ())]
            outputs.append(_literal_value(indicator.args.get("default")))
            if set(outputs) == {0, 1} and analysis.refs(scope, indicator):
                return True
    return False


def _conditional_aggregate_parent(node):
    parent = node.parent
    while parent is not None:
        if parent.this is node and isinstance(parent, (exp.Paren, exp.Cast)):
            pass
        elif isinstance(parent, exp.Distinct) and parent.expressions == [node]:
            pass
        elif isinstance(parent, exp.Mul):
            other = parent.right if parent.left is node else parent.left
            if not isinstance(_unwrap(other), exp.Literal) or _literal_value(other) != 1:
                break
        else:
            break
        node, parent = parent, parent.parent
    return parent


def _projected_aggregate_filters(analysis, *, ratio_only=False):
    roots = ((scope, operand) for scope, division in _ratio_divisions(analysis)
             for operand in (division.this, division.expression)) if ratio_only else None
    for scope, node in _projected_nodes(analysis, roots):
        if isinstance(node, exp.Filter) and isinstance(node.this, exp.AggFunc) and not node.find_ancestor(exp.Window):
            yield scope, node.expression.this
        elif isinstance(node, exp.Case) and node.this is None and len(node.args.get("ifs", ())) == 1:
            parent = _conditional_aggregate_parent(node)
            if not isinstance(parent, (exp.Count, exp.Sum)) or parent.find_ancestor(exp.Window):
                continue
            branch = node.args["ifs"][0]
            matched = _unwrap(branch.args["true"])
            otherwise = _unwrap(node.args.get("default"))
            if isinstance(matched, exp.Null) or isinstance(parent, exp.Sum) and _literal_value(matched) == 0:
                continue
            if (otherwise is None or isinstance(otherwise, exp.Null)
                    or isinstance(parent, exp.Sum) and _literal_value(otherwise) == 0):
                yield scope, branch.this


def _grouped_entity(analysis, scope, entity_key):
    expressions = analysis.group_expressions(scope)
    if not expressions:
        return False
    if not entity_key:
        return True
    expected = _field_ref(analysis, entity_key)
    refs = {ref for expression in expressions for ref in analysis.refs(scope, expression)}
    if len(refs) != 1 or not all(_key_expression(analysis, scope, expression) for expression in expressions):
        return False
    if expected:
        return refs == {expected}
    table_name, column = next(iter(refs))
    if not isinstance(entity_key, str):
        return False
    if re.fullmatch(r"[A-Za-z0-9_]+", entity_key):
        return column == entity_key.casefold()

    catalog = analysis.catalog
    table = catalog.get_table(table_name) or {}
    field = table.get("fields", {}).get(column, {})
    names = [field.get("name"), field.get("business_name"), *(field.get("aliases") or ())]
    # 表名描述的是实体。用实体主键或指向它的单列外键分组时，表名才是粒度证据。
    owners = [table] if tuple(table.get("primary_key") or ()) == (column,) else []
    owners.extend(catalog.get_table(target) or {} for key, target in _foreign_key_fields(
        catalog, {table_name: table}, single_column=True,
    ) if key["column"] == column)
    for owner in owners:
        names.extend((owner.get("name"), *(owner.get("aliases") or ())))
    requested = _text(entity_key)
    terms = {requested}
    for group in catalog._data["policies"].get("synonym_groups", ()):
        synonyms = set(map(_text, group))
        if requested in synonyms:
            terms.update(synonyms)
    return any(_has_term(term, _text(name)) for name in names if name for term in terms)


def _check_aggregate_conditions(checklist, analysis, result):
    if not checklist.get("aggregate_conditions"):
        return
    conditions = [(scope, term, False) for scope in analysis.active_scopes
                  for key in ("having", "where") if (clause := scope.expression.args.get(key)) is not None
                  for term in _conjuncts(clause.this) if _uses_aggregate(analysis, scope, term)]
    conditions.extend((scope, term, True) for scope, root in _projected_aggregate_filters(analysis)
                      for term in _conjuncts(root))
    for condition in checklist.get("aggregate_conditions") or ():
        expression = condition.get("agg_expr")
        try:
            expected = sqlglot.parse_one(expression, read="sqlite") if expression else None
        except SqlglotError:
            expected = None
        specifications = [_predicate(term) for term in _conjuncts(expected)] if expected is not None else []
        actual = []
        for scope, term, projected in conditions:
            candidate = _predicate(term)
            if candidate:
                origin_scope, origin = analysis.origin(scope, candidate[0])
                if not projected or (origin_scope is not scope and _grouped_entity(
                    analysis, origin_scope, condition.get("entity_key"),
                )):
                    actual.append((candidate, origin.find(exp.AggFunc)))
        if specifications and all(spec is not None for spec in specifications):
            covered = all(any(
                candidate[1:] == spec[1:] and aggregate is not None
                and (spec[0].find(exp.AggFunc) is None or type(aggregate) is type(spec[0].find(exp.AggFunc)))
                for candidate, aggregate in actual
            ) for spec in specifications)
        else:
            covered = any(aggregate is not None for _, aggregate in actual) and not expression
        if not covered:
            requirement = f"（{condition.get('raw_text') or expression}）" if expression else ""
            result.add("V7", f"查询清单要求按聚合值筛选{requirement}，请核对 HAVING、外层筛选或条件聚合的比较运算符和阈值。")


def _check_shape(checklist, analysis, execution, result):
    if execution and execution.get("ok") is False:
        result.add("V7", "SQL 执行未成功，请根据执行错误修正查询。")
    _check_aggregate_conditions(checklist, analysis, result)
    sort = checklist.get("sort_limit")
    if sort:
        order = analysis.tree.args.get("order")
        if not order:
            result.add("V7", "查询清单要求排序，请在交付查询中添加 ORDER BY。")
        elif (direction := str(sort.get("order") or "").casefold()) in {"asc", "desc"} and (
            not order.expressions or bool(order.expressions[0].args.get("desc")) != (direction == "desc")
        ):
            result.add("V7", f"查询清单要求按{'降序' if direction == 'desc' else '升序'}排序，请修正 ORDER BY 方向。")
        expected = sort.get("limit")
        if expected is not None:
            limit = analysis.tree.args.get("limit")
            actual = limit.expression if limit is not None else None
            if not isinstance(actual, exp.Literal) or not actual.is_int or str(actual.this) != str(expected):
                result.add("V7", f"查询清单要求限制返回 {expected} 行，请在交付查询中添加匹配的 LIMIT。")
    derived = checklist.get("derived_calcs") or []
    if any(item.get("calc_type") in {"share", "ratio"} for item in derived) and not _has_result_ratio(analysis):
        result.add("V7", "查询清单要求占比或比率，请用对应的分子和分母计算并返回结果。")
    if any(item.get("calc_type") == "yoy" for item in derived) and not _has_period_comparison(checklist, analysis):
        result.add("V7", "同比查询须覆盖本期与上年同期，并返回两期的差值、比值或变化率。若使用窗口函数，请按时间顺序取正确基期。")
    if any(item.get("calc_type") == "mom" for item in derived) and not _has_period_comparison(
        checklist, analysis, month_over_month=True,
    ):
        result.add("V7", "环比查询须覆盖本期与上期，并返回两期的差值、比值或变化率。若使用窗口函数，请按时间顺序取正确基期。")
    if not execution or execution.get("ok") is False:
        return
    if _lag_loses_baseline(checklist, analysis, execution, derived):
        result.add("V7", "同一层 WHERE 过滤掉了窗口函数的基期，导致首期对比值为空。"
                   "请先在 CTE 或子查询中计算窗口值，再把展示周期的 WHERE 移到外层。")
    if any(not _soft_binding(item) for item in checklist.get("group_by") or ()) and not any(
        analysis.group_expressions(scope) for scope in analysis.active_scopes
    ):
        result.add("V7", "查询清单要求分组结果，请添加 GROUP BY 并按维度逐行返回。")
    columns = execution.get("columns") or []
    metrics = checklist.get("metrics") or []
    if len(columns) < 2 and (
        any(item.get("calc_type") in {"mom", "yoy", "share", "ratio"} for item in derived)
        or any((analysis.catalog.get_metric(item.get("metric_id")) or {}).get("answer_type") == "scalar_rate"
               for item in metrics)
    ):
        result.add("V7", "可同时返回基础值和派生计算列，便于核对环比、同比或比率。", "note")
    if len(columns) < len(metrics):
        result.add("V7", "结果列少于清单中的指标数，请核对是否需要分别展示各个指标。", "note")


def _check_direct(checklist, analysis, catalog, result, as_of):
    if analysis.untraced:
        result.add("V4", "直算 SQL 含有无法追溯到物理字段或查询作用域的列。")
        return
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


def _check_metric_tables(checklist, analysis, result):
    if checklist.get("requested_source"):
        return
    metric_ids = list(dict.fromkeys(item["metric_id"] for item in checklist.get("metrics") or ()
                                    if item.get("metric_id") and _strict_metric(item, checklist)))
    if not metric_ids:
        return
    visible_tables = set(analysis.catalog.get_scope_tables())
    metrics = analysis.catalog._data["metric_index"]
    used = {source.name.casefold() for scope in analysis.active_scopes
            for source in analysis.sources[scope].values() if isinstance(source, exp.Table)}
    for metric_id in metric_ids:
        if metric_id not in metrics:
            continue
        pending = [metric_id]
        seen = set()
        expected_tables = set()
        while pending:
            identifier = pending.pop()
            if identifier in seen or identifier not in metrics:
                continue
            seen.add(identifier)
            metric = metrics[identifier]
            expected_tables.update(_metric_tables(metric, include_source=True) & visible_tables)
            pending.extend(metric.get("depends_on") or ())
            pending.extend((metric.get("numerator_id"), metric.get("denominator_id")))
        card = metrics[metric_id]
        main = card.get("source_table") or (card.get("default_time_field") or "").rpartition(".")[0]
        required = {main} if main in visible_tables else expected_tables
        if required and required.isdisjoint(used):
            label = card["name"]
            tables_text = "、".join(sorted(expected_tables))
            result.add("V4", f"查询清单已匹配标准指标「{label}」（{metric_id}），其已登记主表为「{tables_text}」，"
                       "当前 SQL 未从该主表取数。请调用 get_metric_detail 并基于标准指标主表重写 SQL。")


def _check_measure_kind(checklist, analysis, result, question):
    """没有标准指标可对照时，至少核对输出统计的是数量还是金额。"""
    # 语句只能看出计数或金额，人数与笔数的差别由去重和关联核对负责。
    asked = {"amount" if kind == "amount" else "count": item.get("raw_text") for item in checklist.get("metrics") or ()
             if not item.get("metric_id") and (kind := measure_kind(item.get("raw_text"), question))}
    if not asked or not analysis.scopes:
        return
    output = analysis.scopes[-1]
    returned = []
    for branch in _set_branches(output) or [output]:
        for expression in _output_expressions(analysis, branch):
            kinds = set()
            for scope, node in _projected_nodes(analysis, [(branch, expression)]):
                if isinstance(node, exp.Count):
                    kinds.add("count")
                elif isinstance(node, exp.AggFunc):
                    fields = set(_measure_refs(analysis, scope, node.this))
                    kinds.update(kind and ("amount" if kind == "amount" else "count") for ref in fields
                                 for kind in [unit_kind((analysis.catalog.get_field(*ref) or {}).get("unit"))])
                    if not fields:
                        kinds.add("count")
            if kinds:
                returned.append(kinds - {None})
    # 比率、混合计算和没有登记单位的字段无法区分类别，不作判断。
    if not returned or any(len(kinds) != 1 for kinds in returned):
        return
    for kind, raw in asked.items():
        if {kind} not in returned:
            wanted, actual = ("数量", "金额") if kind == "count" else ("金额", "数量")
            result.add("V4", f"原文「{raw}」要求统计{wanted}，当前 SQL 返回的是{actual}，请按原文重新选择计量方式。")


def _fixed_signature(analysis, scope, term, as_of):
    """规范化固定谓词，展开单列投影并保留其实际表达式。"""
    def resolve(node, current, seen=frozenset()):
        node = _unwrap(node)
        if isinstance(node, exp.Column):
            origin, expression = analysis.origin(current, node)
            if (origin is not current or expression != node) and (origin, expression) not in seen:
                return resolve(expression, origin, seen | {(current, node)})
            refs = analysis.refs(current, node)
            if len(refs) == 1:
                table, column = next(iter(refs))
                return exp.column(column, table=table)
        if isinstance(node, exp.Placeholder) and node.name == "as_of":
            return exp.Literal.string(as_of)
        result = node.copy()
        for key, value in node.args.items():
            if isinstance(value, exp.Expression):
                result.set(key, resolve(value, current, seen))
            elif isinstance(value, list):
                result.set(key, [resolve(item, current, seen) if isinstance(item, exp.Expression) else item for item in value])
        if isinstance(result, exp.Date) or isinstance(result, exp.Anonymous) and result.name.casefold() == "date":
            values = list(result.iter_expressions())
            boundary = _midnight_boundary(_literal_value(values[0])) if values else None
            if boundary and len(values) in {1, 2}:
                shift = _literal_value(values[1]) if len(values) == 2 else "+0 days"
                if isinstance(shift, str) and (days := re.fullmatch(r"([+-]?\d+)\s+days?", shift, re.I)):
                    try:
                        return exp.Literal.string((boundary + timedelta(days=int(days[1]))).isoformat())
                    except OverflowError:
                        pass
            if len(values) == 1 and day_operand(values[0]):
                return values[0]
        return result

    def day_operand(node):
        if isinstance(node, (exp.Min, exp.Max)):
            return day_operand(node.this)
        if isinstance(node, exp.Column):
            field = analysis.catalog.get_field(node.table, node.name) or {}
            return (field.get("type") or "").upper() == "DATE" or field.get("time_grain") in {"day", "date"}
        return False

    def whole_number(node):
        if isinstance(node, (exp.Min, exp.Max)):
            return whole_number(node.this)
        return isinstance(node, exp.Column) and (
            (analysis.catalog.get_field(node.table, node.name) or {}).get("type") or "").upper() == "INTEGER"

    def key(node):
        def sql(expression):
            return expression.sql(dialect="sqlite", normalize=True)

        node = _without_default(_negated(node.this) if isinstance(node, exp.Not) else node)
        if isinstance(node, (exp.And, exp.Or)):
            if isinstance(node, exp.Or):
                options = [_predicate(item) for item in node.flatten()]
                if all(item and item[1] in {"=", "in"} and item[0] == options[0][0] for item in options):
                    return "in", sql(options[0][0]), frozenset(value for _, _, values in options for value in values)
            return node.key, frozenset(key(item) for item in node.flatten())
        predicate = _predicate(node)
        if predicate and predicate[1] in {"=", "in", "!=", "not_in"}:
            column, op, values = predicate
            return ("in" if op in {"=", "in"} else "not_in"), sql(column), frozenset(values)
        if type(node) in _OPERATORS:
            op, left, right = _OPERATORS[type(node)], node.left, node.right
            if (_literal_value(left) is not None and _literal_value(right) is None
                    or _literal_value(left) is None and _literal_value(right) is None and sql(left) > sql(right)):
                left, right, op = right, left, _REVERSE[op]
            boundary = _midnight_boundary(_literal_value(right))
            if boundary and day_operand(left) and op in {">", "<="} and boundary < date.max:
                return (">=" if op == ">" else "<"), sql(left), (boundary + timedelta(days=1)).isoformat()
            threshold = _literal_value(right)
            if whole_number(left) and isinstance(threshold, (int, float)) and threshold == int(threshold):
                # 整数字段上「大于等于八」与「大于七」相同，统一后再比较阈值。
                threshold = int(threshold) - (op == ">=") + (op == "<=")
                return {">=": ">", "<=": "<"}.get(op, op), sql(left), str(threshold)
            return op, sql(left), boundary.isoformat() if boundary else sql(right)
        return sql(node)

    return key(resolve(_sqlite_time_literals(analysis, scope, term), scope))


_COMPLEMENTS = {exp.EQ: exp.NEQ, exp.NEQ: exp.EQ, exp.GT: exp.LTE, exp.LTE: exp.GT, exp.LT: exp.GTE, exp.GTE: exp.LT}


def _negated(node):
    node = _unwrap(node)
    if isinstance(node, exp.Not):
        return _unwrap(node.this)
    if isinstance(node, (exp.And, exp.Or)):
        kind = exp.Or if isinstance(node, exp.And) else exp.And
        return kind(this=_negated(node.left).copy(), expression=_negated(node.right).copy())
    if opposite := _COMPLEMENTS.get(type(node)):
        return opposite(this=node.left.copy(), expression=node.right.copy())
    return exp.Not(this=node.copy())


def _without_default(node):
    """空值兜底值本身不满足比较条件时，兜底不影响命中的行。"""
    if not (predicate := _predicate(node)) or not isinstance(predicate[0], exp.Coalesce):
        return node
    operand, op, values = predicate
    default = _literal_value(operand.expressions[0]) if len(operand.expressions) == 1 else None
    if default is None or not values or type(default) is str and any(type(value) is not str for value in values):
        return node
    try:
        satisfied = default in values if op in {"=", "in"} else default not in values if op in {"!=", "not_in"} else (
            _COMPARISONS[op](default, values[0]))
    except (TypeError, KeyError):
        return node
    if satisfied:
        return node
    result = node.copy()
    for coalesce in list(result.find_all(exp.Coalesce)):
        if coalesce == operand:
            coalesce.replace(coalesce.this.copy())
    return result


def _fixed_terms(node):
    for term in _conjuncts(node):
        if isinstance(term, exp.Not) and isinstance(_unwrap(term.this), (exp.And, exp.Or, *_COMPLEMENTS)):
            yield from _fixed_terms(_negated(term.this))
        elif isinstance(term, exp.Between):
            operand, lower_bound, upper_bound, *_ = term.iter_expressions()
            yield exp.GTE(this=operand.copy(), expression=lower_bound.copy())
            yield exp.LTE(this=operand.copy(), expression=upper_bound.copy())
        else:
            yield term


def _fixed_scope_terms(analysis, scope):
    for name in ("where", "having"):
        if condition := scope.expression.args.get(name):
            yield from ((term, False) for term in _fixed_terms(condition.this))
    for join in scope.expression.args.get("joins", ()):
        if not (on := join.args.get("on")):
            continue
        outer = join.side in {"LEFT", "RIGHT", "FULL"}
        joined_source = analysis.sources[scope].get(join.this.alias_or_name.casefold())
        for term in _fixed_terms(on):
            if not outer or join.side == "LEFT" and all(
                analysis._sources_for(scope, column, outer=False) == [joined_source]
                for column in term.find_all(exp.Column)
            ):
                yield term, outer


def _fixed_exists_terms(analysis, scope, terms):
    for term in terms:
        if not isinstance(term, exp.Exists):
            yield scope, term
            continue
        inner = analysis.scopes_by_expression.get(id(term.this))
        if not inner:
            continue
        local = _source_scopes(analysis, inner)
        boundary, links = _semijoin_links(analysis, scope, inner, term, local)
        for current in local:
            for predicate, outer in _fixed_scope_terms(analysis, current):
                tables = {table for table, _ in analysis.refs(current, predicate)}
                if not outer and any(_semijoin_key_path(analysis, boundary, links, table, None) for table in tables):
                    yield current, predicate


def _gated_terms(analysis, scope, node):
    """拆出零一标记或按条件取值中的条件，并说明条件不成立时取零还是取空。不能确定时返回空。"""
    scope, node = analysis.origin(scope, node)
    while isinstance(node, exp.Cast):
        scope, node = analysis.origin(scope, node.this)
    if isinstance(node, (exp.Predicate, exp.And, exp.Or, exp.Not)):
        return [(scope, term) for term in _fixed_terms(node)], "zero"
    if isinstance(node, exp.Coalesce) and [_literal_value(item) for item in node.expressions] == [0]:
        gated = _gated_terms(analysis, scope, node.this)
        return gated and (gated[0], "zero")
    if isinstance(node, exp.Nullif) and _literal_value(node.expression) == 0:
        gated = _gated_terms(analysis, scope, node.this)
        return gated and (gated[0], "null")
    if isinstance(node, exp.Filter) and isinstance(node.this, exp.AggFunc):
        inner = _gated_terms(analysis, scope, node.this)
        return [(scope, term) for term in _fixed_terms(node.expression.this)] + (inner[0] if inner else []), "zero"
    if isinstance(node, (exp.Sum, exp.Max, exp.Count)) and node.this is not None:
        operand = node.this
        if isinstance(operand, exp.Distinct) and len(operand.expressions) == 1:
            operand = operand.expressions[0]
        gated = _gated_terms(analysis, scope, operand)
        # 零值也会被计数，只有不满足时取空的计数才受条件限制。
        return gated and (gated[0], "zero") if not isinstance(node, exp.Count) or gated and gated[1] == "null" else None
    if isinstance(node, exp.Mul):
        gates = [gate for factor in (node.left, node.right) if (gate := _gated_terms(analysis, scope, factor))]
        return ([term for terms, _ in gates for term in terms],
                "null" if any(kind == "null" for _, kind in gates) else "zero") if gates else None
    if not isinstance(node, (exp.Case, exp.If)):
        return None
    if isinstance(node, exp.If):
        branches, default = [(node.this, node.args["true"])], node.args.get("false")
    else:
        branches, default = [(exp.EQ(this=node.this.copy(), expression=branch.this.copy()) if node.this else branch.this,
                              branch.args["true"]) for branch in node.args["ifs"]], node.args.get("default")
    results = [*(value for _, value in branches), default]
    kinds = ["null" if (value := _unwrap(item)) is None or isinstance(value, exp.Null)
             else "zero" if _literal_value(value) == 0 else "value" for item in results]
    if kinds.count("value") != 1:
        return None
    active = kinds.index("value")
    # 排在前面的分支没有命中，才会走到取值分支。
    terms = [(scope, term) for condition, _ in branches[:active] for term in _fixed_terms(_negated(condition))]
    if active < len(branches):
        terms.extend((scope, term) for term in _fixed_terms(branches[active][0]))
    if inner := _gated_terms(analysis, scope, results[active]):
        terms.extend(inner[0])
    return terms, "zero" if "zero" in kinds else "null"


def _fixed_aggregate_terms(analysis, scope, aggregate):
    """返回分子分母共用的条件，以及均值写法中只作用于分子的条件。"""
    shared = []
    if isinstance(aggregate.parent, exp.Filter):
        shared.extend(_fixed_exists_terms(analysis, scope, _fixed_terms(aggregate.parent.expression.this)))
    operand = aggregate.this
    if isinstance(operand, exp.Distinct) and len(operand.expressions) == 1:
        operand = operand.expressions[0]
    gated = _gated_terms(analysis, scope, operand) if operand is not None else None
    if not gated or isinstance(aggregate, exp.Count) and gated[1] != "null":
        return shared, []
    terms = [item for origin, term in gated[0] for item in _fixed_exists_terms(analysis, origin, (term,))]
    if isinstance(aggregate, exp.Avg) and gated[1] == "zero":
        return shared, terms
    return shared + terms, []


def _fixed_measure_lanes(analysis):
    """找到输出使用的聚合与比例两侧，忽略未参与输出的投影。"""
    if not analysis.scopes:
        return
    output = analysis.scopes[-1]
    roots = [(position, branch, item) for branch in (_set_branches(output) or [output])
             for position, item in enumerate(_output_expressions(analysis, branch))]
    ratios = list(_ratio_divisions(analysis))
    roles = {}
    for scope, division in ratios:
        for role, operand in (("numerator", division.this), ("denominator", division.expression)):
            for current, node in _projected_nodes(analysis, [(scope, operand)]):
                if isinstance(node, exp.AggFunc):
                    roles.setdefault((current, id(node)), set()).add(role)
    found_aggregate = False
    for position, branch, expression in roots:
        aggregates = {(scope, id(node)): node for scope, node in _projected_nodes(analysis, [(branch, expression)])
                      if isinstance(node, exp.AggFunc)}
        nested = {(origin, id(node)) for (scope, _), aggregate in aggregates.items()
                  for origin, node in _projected_nodes(analysis, [(scope, aggregate)])
                  if isinstance(node, exp.AggFunc) and node is not aggregate}
        for (scope, identifier), aggregate in aggregates.items():
            if (scope, identifier) in nested:
                continue
            found_aggregate = True
            filters, numerator_only = _fixed_aggregate_terms(analysis, scope, aggregate)
            if numerator_only and (scope, identifier) not in roles:
                yield scope, position, "numerator", filters + numerator_only
                yield scope, position, "denominator", filters
            else:
                for role in roles.get((scope, identifier), {"overall"}):
                    yield scope, position, role, filters
    if not found_aggregate:
        yield from ((scope, position, "overall", []) for position, scope, _ in roots)


def _fixed_row_paths(analysis, scope, as_of, seen=frozenset()):
    """为每个集合分支保留独立的有效谓词，避免只核对 UNION 的一侧。"""
    if scope in seen:
        return [({}, set())]
    branches = _set_branches(scope)
    if branches:
        return [path for branch in branches for path in _fixed_row_paths(analysis, branch, as_of, seen | {scope})]
    local = {_fixed_signature(analysis, origin, predicate, as_of): outer
             for term, outer in sorted(_fixed_scope_terms(analysis, scope), key=lambda item: not item[1])
             for origin, predicate in _fixed_exists_terms(analysis, scope, (term,))}
    sources = analysis.sources[scope]
    joins = scope.expression.args.get("joins", ())
    joined = set(sources) - {join.this.alias_or_name.casefold() for join in joins}
    nullable_sources = set()
    for join in joins:
        alias = join.this.alias_or_name.casefold()
        if join.side in {"RIGHT", "FULL"}:
            nullable_sources.update(joined)
        if join.side in {"LEFT", "FULL"}:
            nullable_sources.add(alias)
        joined.add(alias)
    paths = []
    for alias, source in sources.items():
        if isinstance(source, Scope):
            paths.append([({key: nullable or alias in nullable_sources for key, nullable in terms.items()}, tables)
                          for terms, tables in _fixed_row_paths(analysis, source, as_of, seen | {scope})])
    tables = {source.name.casefold() for source in sources.values() if isinstance(source, exp.Table)}
    result = []
    for combination in product(*paths):
        terms = dict(local)
        for covered, _ in combination:
            for key, nullable in covered.items():
                terms[key] = nullable and terms.get(key, True)
        result.append((terms, tables.union(*(covered for _, covered in combination))))
    return result


def _fixed_metric_requirements(catalog, card, as_of, role="overall", seen=frozenset(), historical=False):
    identifier = card["metric_id"]
    if identifier in seen:
        return
    source = (card.get("source_table") or (card.get("default_time_field") or "").rpartition(".")[0]
              or next(iter(card.get("primary_tables") or ()), None))
    statements = []
    terms = [term for value in (card.get("base_where"), card.get("maturity_expr"))
             for term in ([value] if isinstance(value, str) else value or ())]
    if source and terms:
        statements.append("SELECT 1 FROM " + sql_identifier(source) + " WHERE " + " AND ".join(f"({term})" for term in terms))
    if card.get("custom_sql"):
        statements.append(card["custom_sql"])
    elif source and card.get("measure_expr"):
        statements.append(f'SELECT {card["aggregation"].split("_")[0]}({card["measure_expr"]}) FROM {sql_identifier(source)}')
    for sql in statements:
        template = _SQLAnalysis(sqlglot.parse_one(sql, read="sqlite"), catalog)
        component_scopes = {}
        for current, division in _ratio_divisions(template):
            numerator = _ratio_operand_scopes(template, current, division.this)
            denominator = _ratio_operand_scopes(template, current, division.expression)
            for lane_role, exclusive in (("numerator", numerator - denominator), ("denominator", denominator - numerator)):
                component_scopes.update((scope, lane_role) for scope in exclusive)
        conditional_roles = {origin: lane_role for _, _, lane_role, filters in _fixed_measure_lanes(template)
                             for origin, _ in filters if isinstance(origin.expression.parent, exp.Exists)}
        for scope in template.active_scopes:
            for term, outer in _fixed_scope_terms(template, scope):
                # 普通等值关联由关联核对负责，固定日期和状态等谓词保留在这里。
                if (isinstance(term, exp.EQ) and isinstance(term.left, exp.Column) and isinstance(term.right, exp.Column)
                        and term.left.table.casefold() != term.right.table.casefold()):
                    continue
                tables = {table for table, _ in template.refs(scope, term)}
                if tables:
                    lane_role = conditional_roles.get(scope, component_scopes.get(scope, role)) if role == "overall" else role
                    yield (_fixed_signature(template, scope, term, as_of), lane_role, outer, tables,
                           term.sql(dialect="sqlite"), card["name"], False)
        # 写在聚合里的阈值和取值限定同样属于固定口径。复杂日期推算没有单一阈值，仍由历史快照核对负责。
        for scope, _, lane_role, filters in _fixed_measure_lanes(template):
            for origin, term in filters:
                predicate = _predicate(term)
                tables = {table for table, _ in template.refs(origin, term)}
                if (predicate and predicate[2] and tables and origin not in conditional_roles
                        and isinstance(template.origin(origin, predicate[0])[1], (exp.Column, exp.Max, exp.Min, exp.Sub))):
                    yield (_fixed_signature(template, origin, term, as_of), lane_role if role == "overall" else role, False,
                           tables, term.sql(dialect="sqlite"), card["name"], True)
    # 自定义 SQL 已明确给出实际取数口径，其依赖组件仅作归因拆解血缘。
    if card.get("custom_sql"):
        return
    component_roles = {card.get("numerator_id"): "numerator", card.get("denominator_id"): "denominator"}
    dependencies = dict.fromkeys([*component_roles, *(card.get("depends_on") or ()),
                                  *re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", card.get("formula") or "")])
    for component in filter(None, dependencies):
        if child := catalog.get_metric(component):
            child_role = component_roles.get(component, role) if role == "overall" else role
            yield from _fixed_metric_requirements(catalog, child, as_of, child_role, seen | {identifier}, historical)


def _fixed_condition_covered(conditions, signature, outer, requested_dates):
    if signature in conditions and (outer or not conditions[signature]):
        return True
    if not isinstance(signature, tuple) or len(signature) != 3:
        return False
    operator, field, value = signature
    if operator not in {">", ">=", "<", "<="} or field not in requested_dates or not (boundary := _day(value)):
        return False
    # 查询清单要求的日期窗口可以比指标固定观测边界更窄，例如整段历史期间均已到期。
    for candidate, nullable in conditions.items():
        if (nullable and not outer) or not isinstance(candidate, tuple) or len(candidate) != 3:
            continue
        actual_op, actual_field, actual_value = candidate
        if actual_field != field or not (actual_day := _day(actual_value)):
            continue
        if (operator in {"<", "<="} and actual_op in {"<", "<="}
                and (actual_day < boundary or actual_day == boundary and (operator == "<=" or actual_op == "<"))):
            return True
        if (operator in {">", ">="} and actual_op in {">", ">="}
                and (actual_day > boundary or actual_day == boundary and (operator == ">=" or actual_op == ">"))):
            return True
    return False


def _threshold_key(signature):
    """按实体取最大值再比较下限，与逐行比较后取最大标记的命中范围一致。"""
    if isinstance(signature, tuple) and len(signature) == 3 and (
        extreme := re.fullmatch(r"(MAX|MIN)\((\w+\.\w+)\)", signature[1])
    ) and signature[0] == {"MAX": ">", "MIN": "<"}[extreme[1]]:
        return signature[0], extreme[2], signature[2]
    return signature


def _check_fixed_metric_conditions(checklist, analysis, result, as_of):
    items = [item for item in checklist.get("metrics") or () if isinstance(item, dict)]
    cards = [(position, card) for position, item in enumerate(items)
             if _strict_metric(item, checklist) and (card := analysis.catalog.get_metric(item.get("metric_id")))]
    if not cards:
        return
    requested = checklist.get("requested_source") or {}
    source_name = requested.get("table")
    selected_source = analysis.catalog.get_table(source_name) if isinstance(source_name, str) else None
    alternate_source = (selected_source and requested.get("match") in {"exact", "alias"}
                        and requested.get("raw_text") in selected_source.get("aliases", ())
                        and selected_source.get("usage_scope") == "explicit_only"
                        and analysis.active_tables == {source_name.casefold()})
    alternate_measures = [analysis.catalog.get_field(table, field) or {}
                          for table, field in analysis.fields if alternate_source and table == source_name.casefold()]
    lanes = None
    for index, card in cards:
        identifier = card["metric_id"]
        names = [_text(name) for name in (card["name"], items[index].get("raw_text"), *(card.get("aliases") or ())) if name]
        if alternate_source and source_name not in _metric_tables(card, include_source=True) and any(
            field.get("semantic_role") == "measure" and field.get("unit") == card.get("unit")
            and any(len(alias) > 2 and any(_has_term(alias, name) for name in names)
                    for alias in map(_text, field.get("aliases") or ()))
            for field in alternate_measures
        ):
            result.add("V4", f"本次按明确指定的来源「{selected_source['name']}」核对其独立统计口径。", "note")
            continue
        periods = [item for item in checklist.get("time_conditions") or ()
                   if items[index] in _checklist_metrics(checklist, item)]
        observed_days = {item.get("as_of") or as_of for item in periods if item.get("time_mode") == "as_of_snapshot"}
        requested_dates = {exp.column(ref[1], table=ref[0]).sql(dialect="sqlite", normalize=True)
                           for item in periods if (item.get("start") or item.get("end_exclusive"))
                           and (ref := _field_ref(analysis, item.get("time_event")))}
        try:
            requirements = [requirement for observed in sorted(observed_days or {as_of})
                            for requirement in _fixed_metric_requirements(
                                analysis.catalog, card, observed,
                                historical=bool(observed_days and observed != _current_as_of(analysis.catalog)),
                            )]
        except (SqlglotError, DirectCompilationError, ValueError):
            result.add("V4", f"无法解析标准指标「{card['name']}」的固定口径条件，请核查目录定义。")
            continue
        if not requirements:
            continue
        if lanes is None:
            lanes = []
            row_paths = {}
            for scope, position, role, filters in _fixed_measure_lanes(analysis):
                if scope not in row_paths:
                    row_paths[scope] = _fixed_row_paths(analysis, scope, as_of)
                conditional = {_fixed_signature(analysis, origin, term, as_of): False for origin, term in filters}
                lanes.extend((position, role, {**conditions, **conditional}, tables)
                             for conditions, tables in row_paths[scope])
        positions = {position for position, _, _, _ in lanes}
        matched_positions = positions
        missing = False
        for signature, role, outer, tables, label, origin, in_aggregate in dict.fromkeys(
            (*requirement[:3], frozenset(requirement[3]), *requirement[4:]) for requirement in requirements
        ):
            relevant = [(position, conditions, sources) for position, lane_role, conditions, sources in lanes
                        if role in {"overall", lane_role}]
            candidates = [lane for lane in relevant if tables <= lane[2]] or relevant
            component = f"（来自「{origin}」）" if origin != card["name"] else ""
            by_position = {}
            for position, conditions, _ in candidates:
                by_position.setdefault(position, []).append(conditions)
            if not in_aggregate:
                valid = {position for position, branches in by_position.items() if all(
                    _fixed_condition_covered(conditions, signature, outer, requested_dates) for conditions in branches
                )}
                if valid:
                    matched_positions = matched_positions & valid
                    continue
                missing = True
                result.add("V4", f"SQL 缺少标准指标「{card['name']}」的固定口径条件「{label}」{component}，"
                           "请在对应取数范围补充该条件后重试。")
                continue
            keys_by_position = {position: [{_threshold_key(key) for key, nullable in conditions.items() if not nullable}
                                          for conditions in branches] for position, branches in by_position.items()}
            expected = _threshold_key(signature)
            valid = {position for position, branches in keys_by_position.items()
                     if all(expected in keys for keys in branches)}
            if valid:
                matched_positions = matched_positions & valid
                continue
            missing = True
            written = sorted({f"{key[0]} {key[2]}" for branches in keys_by_position.values() for keys in branches for key in keys
                              if isinstance(key, tuple) and len(key) == 3 and key[1] == expected[1]
                              and isinstance(key[2], str)}) if len(expected) == 3 else []
            result.add("V4", f"SQL 没有按标准指标「{card['name']}」的固定口径条件「{label}」{component}计算"
                       + (f"，当前写成「{'、'.join(written)}」" if written else "") + "，请在对应的分子、分母或聚合中改回该条件。")
        if not missing and not matched_positions:
            result.add("V4", f"标准指标「{card['name']}」的固定口径条件分散在不同结果列，请在同一指标列中完整应用。")


def _measure_refs(analysis, scope, expression, seen=frozenset()):
    for column in _measure_columns(expression):
        marker = (scope, column.table.casefold(), column.name.casefold())
        if marker in seen:
            continue
        sources = analysis._sources_for(scope, column)
        if len(sources) == 1:
            if isinstance(sources[0], exp.Table):
                yield from analysis.refs(scope, column)
            else:
                for origin, projected in analysis._projected(sources[0], column.name.casefold()):
                    yield from _measure_refs(analysis, origin, projected, seen | {marker})


def _aggregate_projection_fields(analysis, scope, expression, fields, seen):
    scope, expression = analysis.origin(scope, expression)
    marker = (scope, expression)
    if marker in seen:
        return
    seen.add(marker)
    for node in walk_in_scope(expression):
        if isinstance(node, exp.AggFunc) and not node.find_ancestor(exp.Window):
            fields[None].update(analysis.refs(scope, node))
            if type(node) in fields:
                fields[type(node)].update(_measure_refs(analysis, scope, node.this))
        elif isinstance(node, exp.Column) and node is not expression and not node.is_star:
            _aggregate_projection_fields(analysis, scope, node, fields, seen)


def _metadata_field_matches(catalog, field, term):
    return _field_term_matches(catalog, field, term) or (
        field.get("status") == "active" and field.get("exposed", True) and not field.get("sensitive")
        and len(term) >= 2 and _has_term(term, _text(field.get("description") or ""))
    )


def _compound_field_matches(catalog, table, field, term):
    if field.get("status") != "active" or not field.get("exposed", True) or field.get("sensitive"):
        return False
    names = (table.get("table"), table.get("name"), *table.get("aliases", ()), table.get("description"))
    column_names = (field.get("column"), field.get("business_name"), field.get("name"),
                    *field.get("aliases", ()), field.get("description"))
    for index in range(1, len(term)):
        source, remainder = term[:index], term[index:].removeprefix("的")
        if any(_has_term(source, _text(name)) for name in names if name) and (
            _metadata_field_matches(catalog, field, remainder)
            or any(_has_term(remainder, _text(name)) for name in column_names if name)
        ):
            return True
    return False


def _foreign_key_fields(catalog, tables, *, single_column=False):
    for relation in catalog._data["relations"]["relations"]:
        if (not relation.get("relation_kind", "").startswith("foreign_key")
                or single_column and len(relation["join_columns"]) != 1):
            continue
        side = "to" if relation.get("cardinality") == "1:N" else "from"
        table = relation[f"{side}_table"]
        if table in tables:
            target = relation["from_table" if side == "to" else "to_table"]
            for pair in relation["join_columns"]:
                if field := tables[table].get("fields", {}).get(pair[f"{side}_column"]):
                    yield field, target


def _incomplete_terms(checklist, analysis, question, as_of):
    output = analysis.scopes[-1]
    group_fields = {ref for key in analysis.group_expressions(output)
                    if not any(isinstance(node, exp.Query) for node in key.walk())
                    for ref in analysis.refs(output, key)}
    aggregate_fields = {key: set() for key in (None, exp.Sum, exp.Avg)}
    for expression in _output_expressions(analysis, output):
        _aggregate_projection_fields(analysis, output, expression, aggregate_fields, set())
        aggregate_fields[None].update(analysis.refs(output, expression))
    divisions = list(_ratio_divisions(analysis, scalar_cte_only=True))
    for scope, division in divisions:
        numerator = [(scope, division.this)]
        for origin, node in _projected_nodes(analysis, numerator):
            if isinstance(node, exp.AggFunc):
                aggregate_fields[exp.Avg].update(_measure_refs(analysis, origin, node.this))
    conditions, value_sets = [], []
    for scope, root in analysis.conditions():
        if not isinstance(root.parent, exp.Join):
            conditions.append((scope, root))
        elif predicate := _constant_join_filter(analysis, scope, _unwrap(root), root.parent):
            value_sets.append((scope, *predicate))
    conditions.extend(_projected_aggregate_filters(analysis))
    conditions.extend((scope, having.this) for scope in analysis.active_scopes
                      if (having := scope.expression.args.get("having")) is not None)
    filter_fields, enum_values = set(), set()
    for scope, root in conditions:
        for node in walk_in_scope(root):
            if isinstance(node, (*_OPERATORS, exp.In, exp.Between, exp.Is, exp.Like)):
                filter_fields.update(analysis.refs(scope, node))
    predicates = (*_filter_predicates(analysis, conditions), *value_sets)
    filter_predicates = [(ref, op, values) for ref, op, values in _physical_filter_predicates(analysis, predicates)
                         if op in {"=", "in"}]
    for ref, _, values in filter_predicates:
        info = _enum_info(analysis.catalog, ref)
        for value in values:
            enum_values.update(_enum_filter_terms(info["enums"].get(_enum_code(value, info), {})))

    catalog = analysis.catalog
    selections = checklist.get("metrics") or ()
    sources = {name: table for name in analysis.active_tables if (table := catalog.get_table(name))}
    cards = [card for item in selections if (card := catalog.get_metric(item.get("metric_id")))
             and (item.get("match") != "inferred" or _main_table(card) in sources)]
    foreign_keys = [(field, target) for field, target in _foreign_key_fields(catalog, sources)
                    if field.get("status") == "active" and field.get("exposed", True) and not field.get("sensitive")]
    linked_sources = {target: table for _, target in foreign_keys if (table := catalog.get_table(target))}
    operations = {type(node) for _, node in _projected_nodes(analysis) if not node.find_ancestor(exp.Window)}
    has_count = exp.Count in operations
    has_mean = exp.Avg in operations or bool(divisions)
    wording = _text(question or " ".join(item.get("raw_text") or "" for item in selections))
    measure_wording = _text(" ".join(item.get("raw_text") or "" for item in selections))
    for term in dict.fromkeys([*(checklist.get("checklist_incomplete_terms") or ()),
                               *(checklist.get("unmapped_terms") or ())]):
        normalized = _text(term)
        if not normalized or _unfiltered_scope(term, catalog) or _is_query_framing(term, question):
            continue
        active_terms = catalog._data["policies"].get("validity_active_terms", ())
        if (normalized in map(_text, active_terms) and any(_validity_interval(analysis, table) for table in sources)
                and _validity_snapshot_terms(checklist, analysis, as_of)):
            continue
        pattern = re.escape(normalized)
        roles = []
        if any(normalized in _text(item.get("raw_text") or "") for item in checklist.get("group_by") or ()) or re.search(
            rf"(?:按|分|各|每个?|哪些){pattern}(?!去重|口径|计算)|{pattern}(?:分组|分布|拆分)", wording,
        ):
            roles.append((group_fields, False))
        if any(normalized in _text(item.get("raw_text") or "") for item in checklist.get("filters") or ()
               if isinstance(item, dict)) or re.search(
            rf"(?:筛选|只看|只查|限定|剔除|排除|仅看){pattern}|{pattern}(?:为|等于|不等于|不为空|为空)", wording,
        ):
            roles.append((filter_fields, True))
        # 清单有时只留下量词，仍须在原问句中找到完整的计数问法。
        count_phrase = _COUNT_QUESTION.fullmatch(normalized) or (
            _COUNT_QUESTION.fullmatch(f"多少{normalized}") and re.search(rf"(?:多少|几){pattern}", wording)
        )
        if has_count and count_phrase:
            continue
        if has_mean and _GENERIC_MEAN.fullmatch(normalized) and (not roles or not normalized.startswith("每")):
            continue
        field_term, aggregate = _measure_requirement(normalized, f"{measure_wording} {wording}")
        if (not roles or normalized.endswith("口径")) and aggregate is None and (
            _source_covers_term(catalog, term, sources.values(), cards)
            or _source_covers_term(catalog, term, linked_sources.values(), ())
            or any(_metadata_field_matches(catalog, field, normalized)
                   or _compound_field_matches(catalog, sources[field["table"]], field, normalized)
                   or _compound_field_matches(catalog, linked_sources.get(target, {}), field, normalized)
                   for field, target in foreign_keys)
        ):
            continue
        if not roles or aggregate is not None:
            roles.append((aggregate_fields[aggregate], aggregate is None))
        has_filter_value = normalized in enum_values or any(
            _equivalent_filter_predicate(catalog, None, ref, {"raw_text": term}, op, values)
            for ref, op, values in filter_predicates
        )
        if any(not (allow_enum and has_filter_value) and not any(
            _metadata_field_matches(catalog, field, field_term)
            or _compound_field_matches(catalog, sources.get(table, {}), field, field_term)
            for table, column in fields if (field := catalog.get_field(table, column))
        ) for fields, allow_enum in roles):
            yield term


def _quantity_values(match):
    number = Decimal(match["number"].replace(",", ""))
    unit = match["unit"] or match["scaled_unit"]
    if match["scale"]:
        return {number, number * (10000 if match["scale"] == "万" else 1000)}
    if unit in {"%", "‰"}:
        return {number, number / (100 if unit == "%" else 1000)}
    return {number}


def _sql_numeric_literals(tree):
    values = set()
    for literal in tree.find_all(exp.Literal):
        if literal.is_number:
            number = Decimal(literal.this)
            values.add(-number if isinstance(literal.parent, exp.Neg) else number)
        else:
            text = normalize("NFKC", literal.this).casefold()
            # 日期字面量里的月、日分量不能充当独立的数值条件。
            date_part = re.split(r"[ t]", text, maxsplit=1)[0]
            if len(date_part) > 4 and (period := _period_label_start(date_part.upper())):
                values.add(Decimal(period.year))
                continue
            for match in _QUANTITY.finditer(text):
                values.update(_quantity_values(match))
    return values


def _check_numeric_omissions(checklist, analysis, result, as_of):
    terms = checklist.get("checklist_incomplete_terms") or ()
    quantities = [(term, list(_QUANTITY.finditer(normalize("NFKC", term).casefold()))) for term in terms]
    if not any(matches for _, matches in quantities):
        return terms

    question = normalize("NFKC", checklist.get("question") or "、".join(terms))
    time_items = [*(checklist.get("time_conditions") or ()), *(
        item for condition in checklist.get("exists_conditions") or () for item in condition.get("time_conditions") or ()
    )]
    periods = {(item.get("start"), item.get("end_exclusive")) for item in time_items}
    covered_spans = [item["span"] for item in extract_time_coverage(question, as_of)["resolved"]
                     if (item.get("start"), item.get("end_exclusive")) in periods]
    for item in checklist.get("metrics") or ():
        if card := analysis.catalog.get_metric(item.get("metric_id")):
            for name in _names(card):
                covered_spans.extend(_original_spans(question, normalize("NFKC", name)))
    literals = _sql_numeric_literals(analysis.tree)
    advisories = []
    unmapped = set(checklist.get("unmapped_terms") or ())
    for term, matches in quantities:
        # 入口明确标为未映射的词仍保留提示，字面量存在时也可能用错字段。
        if not matches or term in unmapped:
            advisories.append(term)
        for match in matches:
            if _quantity_values(match) & literals:
                continue
            positions = _original_spans(question, match.group())
            if positions and all(any(start <= left and right <= end for start, end in covered_spans)
                                 for left, right in positions):
                continue
            result.add("V4", f"问句包含明确的数值条件「{term}」，但 SQL 中未体现该数值筛选，请查阅表字段后补全条件。")
    return advisories


def _add_advisories(checklist, analysis, result):
    table_names = [(analysis.catalog.get_table(table) or {}).get("name") or "" for table in analysis.active_tables]
    sql_terms = [_text(analysis.tree.sql(dialect="sqlite")), *map(_text, table_names)]
    terms = [term for term in checklist.get("checklist_incomplete_terms") or ()
             if not any(_has_term(_text(term), text) for text in sql_terms)]
    if terms:
        message = "提示：以下说法未在目录中精确对上，请核对结果是否符合预期：" + "、".join(terms) + "。"
        result.advisory_hints.append({"type": "unmapped_terms", "terms": terms, "message": message})
        result.add("V0", message, "note")
    inferred = {item.get("metric_id") for item in checklist.get("metrics") or ()
                if item.get("match") == "inferred" and not _strict_metric(item, checklist)}
    for identifier in sorted(inferred - {None}):
        card = analysis.catalog.get_metric(identifier) or {}
        if (main := _main_table(card)) and main.casefold() not in analysis.active_tables:
            name = card["name"]
            message = f"提示：本次未采用入口推测的标准指标「{name}」，已按查表结果直接计算。"
            result.advisory_hints.append({"type": "inferred_metric_not_used", "metric_id": identifier,
                                          "metric_name": name, "message": message})
            result.add("V4", message, "note")
    if result.advisory_hints and DOWNGRADE_ADVISORY_HINTS_TO_UNVERIFIED:
        result.add("V0", "查询结果需要人工核对入口提示。", "unverified")


def verify_before_delivery(
    checklist: dict, sql: str, execution_result: dict | None, catalog: CatalogStore, connector: SQLiteConnector,
    *, path_type: str = "tool_loop", as_of: str = DEFAULT_AS_OF, semantic_reviewer=None, question: str = "",
) -> dict:
    """返回交付判定、退回指引与可追溯的表字段。

    可选复核器接收 SQL、清单、未确认条件及未追溯字段。
    返回各清单分组的候选映射或确认结果，索引对应未确认条件列表，
    仍须满足 AST 核对的实际分组、子查询关联键和筛选条件。
    """
    if question:
        checklist = {**checklist, "question": question}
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
        metadata = catalog.get_table(table)
        if metadata is None:
            result.add("V2", f"SQL 使用了目录中未登记或当前范围内不可用的表「{table}」，请按目录选择数据来源。")
        elif metadata.get("status") == "deprecated":
            result.add("V2", f"SQL 使用了已废弃表「{table}」，请查阅目录选择现行数据来源。")
    for table, column in sorted(analysis.fields):
        metadata = catalog.get_field(table, column) or {}
        if metadata.get("status") == "deprecated":
            description = metadata.get("description")
            action = f"字段说明：{description}" if description else "请查阅目录选择现行字段后重试。"
            result.add("V2", f"SQL 使用了已废弃字段「{table}.{column}」，{action}")
    if violations and not result.issues:
        if analysis.untraced:
            result.add("V2", f"SQL 使用了无法找到的字段「{'、'.join(sorted(analysis.untraced))}」，请查阅目录。")
        else:
            result.add("V1", "SQL 未通过只读预编译，请检查表、字段和查询语法后重试。")
    if result.issues:
        return result.finish()
    if checklist.get("checklist_incomplete_terms") or checklist.get("unmapped_terms"):
        checklist = {**checklist, "checklist_incomplete_terms": list(
            _incomplete_terms(checklist, analysis, question or checklist.get("question") or "", as_of)
        )}
    direct = path_type == "direct_metric"
    result.checklist_notices = checklist_verification_notices(
        checklist if direct else {**checklist, "checklist_incomplete_terms": []}
    )
    for notice in result.checklist_notices:
        result.add("V0", notice, "unverified")
    if direct:
        if not has_checklist_requirements(checklist):
            return result.finish()
        if any(not _snapshot_time_condition(checklist, catalog, item, as_of)
               and not (item.get("start") or item.get("end_exclusive"))
               for item in checklist.get("time_conditions") or ()):
            result.add("V3", "查询清单中的时间条件缺少可核实的起止日期。")
        _check_direct(checklist, analysis, catalog, result, as_of)
    else:
        _check_times(checklist, analysis, result, as_of)
        if path_type == "tool_loop":
            terms = _check_numeric_omissions(checklist, analysis, result, as_of)
            checklist = {**checklist, "checklist_incomplete_terms": terms}
        _add_advisories(checklist, analysis, result)
        _check_base_period_rows(result, execution_result)
        _check_observation_bounds(result, analysis, connector, execution_result)
        required = {**checklist, "filters": [item for item in checklist.get("filters") or () if not _soft_binding(item)]}
        unresolved_groups = _check_groups(checklist, analysis, result, execution_result) if checklist.get("group_by") else []
        _check_metric_tables(checklist, analysis, result)
        _check_measure_kind(checklist, analysis, result, question or checklist.get("question") or "")
        _check_fixed_metric_conditions(checklist, analysis, result, as_of)
        _check_filters(required, sql, analysis, result, semantic_reviewer, unresolved_groups, as_of,
                       question or checklist.get("question") or "")
        _check_joins(checklist, analysis, result)
        _check_semijoin_keys(analysis, result)
        _check_cleaning(analysis, result)
        _check_shape(checklist, analysis, execution_result, result)
    if not any(issue["severity"] in {"failed", "unverified"} for issue in result.issues):
        _check_empty(checklist, analysis, execution_result, connector, result, as_of, sensitive)
    return result.finish()
