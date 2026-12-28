"""将目录中的标准指标与查询清单编译为 SQLite 查询。"""

from __future__ import annotations

import math
import re
from datetime import date, timedelta

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope, walk_in_scope

if __package__ == "src.engine":
    from ..catalog.store import CatalogStore, _FORMULA_REF
    from ..project_paths import DEFAULT_AS_OF
    from ..security_policy import SQLExecutionError, _validate_readonly_sql, sql_identifier
    from ..time_resolver import extract_time_coverage, normalize_period_bounds
else:
    from catalog.store import CatalogStore, _FORMULA_REF
    from project_paths import DEFAULT_AS_OF
    from security_policy import SQLExecutionError, _validate_readonly_sql, sql_identifier
    from time_resolver import extract_time_coverage, normalize_period_bounds


class DirectCompilationError(ValueError):
    """清单或指标口径超出确定性直算的支持范围。"""


_COMPARISONS = {"=", "!=", ">", ">=", "<", "<="}
_AGGREGATIONS = {"COUNT", "COUNT_DISTINCT", "SUM", "AVG"}


def _parse(sql):
    return sqlglot.parse_one(sql, read="sqlite")


def _literal(value):
    if isinstance(value, str) and "\x00" not in value:
        return exp.Literal.string(value).sql(dialect="sqlite")
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, int) or isinstance(value, float) and math.isfinite(value):
        return str(value)
    raise DirectCompilationError("筛选取值必须是有效的文本、数字或布尔值")


def _date(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise DirectCompilationError("日期必须使用 YYYY-MM-DD 格式")
    return parsed


def _terms(value):
    return [value] if isinstance(value, str) else list(value or ())


def _conjunction(terms):
    return " AND ".join(f"({term})" for term in terms)


def _enum_code(value, info):
    if not isinstance(value, str):
        return value
    target = value.strip().lower()
    matches = [
        code for code, entry in info["enums"].items()
        if target in {str(term).strip().lower() for term in (code, entry.get("label"), *entry.get("aliases", ()))
                      if term is not None}
    ]
    if target in info["enums"]:
        return target
    return matches[0] if len(matches) == 1 else value


def _cleaning_rules(info):
    return [rule for rule in info["cleaning_rules"] if rule.get("mode") != "guidance"]


def _raw_enum_aliases(entry, rule):
    query_only = {alias.strip().casefold() for alias in rule.get("query_only_aliases", ())}
    return [alias for alias in entry.get("aliases", ()) if alias.strip().casefold() not in query_only]


def _cleaned_column(column, info):
    for rule in _cleaning_rules(info):
        mode = rule.get("mode")
        if mode == "enum_case_map":
            normalized = f"lower(trim({column}))"
            branches = []
            for code, entry in info["enums"].items():
                terms = sorted({str(term).strip().lower() for term in
                                (code, entry.get("label"), *_raw_enum_aliases(entry, rule)) if term is not None})
                values = ", ".join(map(_literal, terms))
                branches.append(f"WHEN {normalized} IN ({values}) THEN {_literal(code)}")
            if not branches:
                raise DirectCompilationError("枚举清洗规则未配置规范值")
            fallback = rule.get("fallback")
            fallback = normalized if fallback is None else _literal(fallback)
            column = f"CASE WHEN {column} IS NULL THEN NULL {' '.join(branches)} ELSE {fallback} END"
        elif mode == "lower_trim":
            column = f"lower(trim({column}))"
        elif mode == "expression":
            field = rule["field"].casefold()
            template = _parse(rule["rule"])
            column = template.transform(
                lambda node: _parse(column) if isinstance(node, exp.Column) and node.name.casefold() == field else node
            ).sql(dialect="sqlite")
        else:
            raise DirectCompilationError("目录配置了当前直算不支持的清洗规则")
    return column


def _filter_sql(column, condition, info):
    operator, value = condition.get("operator"), condition.get("value")

    def normalized(item):
        item = _enum_code(item, info)
        if isinstance(item, str) and any(rule.get("mode") in {"lower_trim", "expression"}
                                         for rule in _cleaning_rules(info)):
            item = item.strip().lower()
        return _literal(item)

    if operator in _COMPARISONS:
        return f"{column} {operator} {normalized(value)}"
    if operator in {"in", "not_in"}:
        if not isinstance(value, (list, tuple)) or not value:
            raise DirectCompilationError("集合筛选必须提供至少一个取值")
        keyword = "IN" if operator == "in" else "NOT IN"
        return f"{column} {keyword} ({', '.join(map(normalized, value))})"
    if operator in {"is_null", "is_not_null"}:
        keyword = "IS NULL" if operator == "is_null" else "IS NOT NULL"
        return f"{column} {keyword}"
    raise DirectCompilationError("筛选运算符未登记为直算支持的类型")


def _covered_filter(catalog, metric_id, condition):
    operator, value = condition.get("operator"), condition.get("value")
    if operator == "in" and isinstance(value, (list, tuple)) and len(value) == 1:
        value = value[0]
    elif operator != "=":
        return None
    if value is None or isinstance(value, (list, tuple, dict)):
        return None
    result = catalog.check_term_in_metric_definition(
        metric_id, condition.get("raw_text") or "", condition.get("field"), value,
    )
    if result.get("covered"):
        label = condition.get("raw_text") or condition.get("field") or "该筛选条件"
        return f"「{label}」已包含在所选指标的固定口径中。{result.get('evidence') or ''}"
    return None


def _aggregate(metric):
    aggregation = metric.get("aggregation")
    measure = metric.get("measure_expr")
    if aggregation not in _AGGREGATIONS or not measure:
        raise DirectCompilationError("目录中的指标聚合方式或度量表达式不受直算支持")
    if aggregation == "COUNT_DISTINCT":
        return f"COUNT(DISTINCT {measure})"
    return f"{aggregation}({measure})"


def _group_sql(column, grain):
    if grain == "raw":
        return column
    if grain == "month":
        return f"substr({column}, 1, 7)"
    if grain == "year":
        return f"substr({column}, 1, 4)"
    if grain == "quarter":
        return (f"printf('%s-Q%d', substr({column}, 1, 4), "
                f"(CAST(substr({column}, 6, 2) AS INTEGER) - 1) / 3 + 1)")
    raise DirectCompilationError("分组时间粒度不受直算支持")


def _composite_formula(metric):
    if metric.get("compose_mode") == "ratio":
        numerator, denominator = metric["numerator_id"], metric["denominator_id"]
        return f"1.0 * {{{numerator}}} / NULLIF({{{denominator}}}, 0)"
    return metric["formula"]


def _period_bounds(condition, as_of):
    mode = condition.get("time_mode") or "range"
    start, end = condition.get("start"), condition.get("end_exclusive")
    if mode not in {"range", "up_to_as_of"}:
        raise DirectCompilationError("时间条件类型不受直算支持")
    if not (start or end) and condition.get("raw_text"):
        bounds = normalize_period_bounds(condition["raw_text"], condition.get("as_of") or as_of) or {}
        start, end = bounds.get("start"), bounds.get("end_exclusive")
    if mode == "up_to_as_of" and end is None:
        end = (_date(condition.get("as_of") or as_of) + timedelta(days=1)).isoformat()
    if not end or mode == "range" and not start:
        raise DirectCompilationError("时间范围缺少可核实的起止日期")
    end_date = _date(end)
    if start and _date(start) >= end_date:
        raise DirectCompilationError("时间范围的开始日期必须早于结束日期")
    return start, end


def _time_predicates(column, start, end):
    terms = [f"{column} >= {_literal(start)}"] if start else []
    return [*terms, f"{column} < {_literal(end)}"]


def _safe_join_path(catalog, source, target):
    paths = catalog.find_join_paths([source, target], max_hops=2, safe_only=True)
    if len(paths) != 1:
        raise DirectCompilationError(f"「{source}」与「{target}」之间缺少唯一安全关联路径")
    if any((catalog.get_field(table, column) or {}).get("status") != "active"
           for edge in paths[0]["steps"] for pair in edge["join_columns"]
           for table, column in ((edge["from_table"], pair["from_column"]),
                                 (edge["to_table"], pair["to_column"]))):
        raise DirectCompilationError("关联路径包含不可用字段")
    return paths[0]["steps"]


def _join_clause(edge, left_alias, right_alias):
    table = sql_identifier(edge["to_table"])
    left, right = sql_identifier(left_alias), sql_identifier(right_alias)
    predicates = [f'{left}.{sql_identifier(pair["from_column"])} = {right}.{sql_identifier(pair["to_column"])}'
                  for pair in edge["join_columns"]]
    return f" LEFT JOIN {table}" + (f" AS {right}" if right != table else "") + " ON " + _conjunction(predicates)


def _qualify_columns(expression, bindings):
    tree = _parse(expression)
    for node in walk_in_scope(tree):
        if isinstance(node, exp.Column) and not node.table and node.name.casefold() in bindings:
            node.set("table", exp.to_identifier(bindings[node.name.casefold()], quoted=True))
    return tree.sql(dialect="sqlite")


def _bind(tree, bindings):
    return tree.transform(
        lambda node: exp.Literal.string(bindings[node.name])
        if isinstance(node, exp.Placeholder) and node.name in bindings else node
    )


def _current_as_of(catalog):
    return catalog._data["policies"].get("default_as_of") or DEFAULT_AS_OF


_STOCK_MODES = {"current_only", "point_in_time"}
_CUTOFF_TEXT = re.compile(
    r"(?:截至|截止到?|截止至)\s*(?:当前观测日|观测日|目前|现在|(?P<date>\d{4}-\d{2}-\d{2}))"
)


def _current_stock_snapshot(condition, metric_cards, current_as_of, as_of):
    if (condition.get("start") or condition.get("end_exclusive") or not metric_cards
            or any(card.get("as_of_mode") not in _STOCK_MODES for card in metric_cards)):
        return False
    raw = (condition.get("raw_text") or "").strip()
    cutoff = _CUTOFF_TEXT.fullmatch(raw)
    explicit = condition.get("as_of")
    if cutoff:
        return (cutoff["date"] or as_of) == current_as_of and explicit in (None, "", current_as_of)
    if condition.get("time_mode") != "up_to_as_of" or explicit != current_as_of:
        return False
    coverage = extract_time_coverage(raw, as_of)
    return not coverage["unrecognized"] and all(
        bound["time_mode"] == "as_of_snapshot" for bound in coverage["resolved"]
    )


def _historical_stock_day(condition, current_day, as_of):
    mode = condition.get("time_mode")
    if mode == "as_of_snapshot":
        return _date(condition.get("as_of") or as_of)
    reference = _date(condition.get("as_of") or as_of) if mode == "up_to_as_of" else current_day
    if condition.get("start"):
        return reference if mode == "up_to_as_of" and condition.get("as_of") else None
    if end := condition.get("end_exclusive"):
        return min(reference, _date(end) - timedelta(days=1))
    if mode != "up_to_as_of":
        return None
    raw = (condition.get("raw_text") or "").strip()
    if raw:
        cutoff = _CUTOFF_TEXT.fullmatch(raw)
        if cutoff and cutoff["date"]:
            return _date(cutoff["date"])
        bounds = normalize_period_bounds(raw, condition.get("as_of") or as_of)
        if bounds and not bounds.get("start") and bounds.get("end_exclusive"):
            return _date(bounds["end_exclusive"]) - timedelta(days=1)
    return reference


def _scalar_custom(metric, catalog, conditions, observed):
    if observed != _current_as_of(catalog) and metric.get("as_of_mode") == "current_only":
        raise DirectCompilationError("该指标的自定义口径仅支持当前观测日")
    _validate_readonly_sql(metric["custom_sql"])
    tree = _parse(metric["custom_sql"])
    if not isinstance(tree, exp.Select) or len(tree.expressions) != 1 or tree.expressions[0].is_star:
        raise DirectCompilationError("自定义指标必须返回一列")
    default = metric.get("default_time_field")
    ranged = [item for item in conditions if item.get("time_mode") != "as_of_snapshot"]
    if len(ranged) > 1 or any(item.get("time_event") not in (None, "", default) for item in conditions):
        raise DirectCompilationError("自定义指标需要一个登记时间口径")
    period = catalog._data["policies"].get("business_period") or catalog._data["metrics"]["business_period"]
    bindings = {"as_of": observed, "period_start": period["start_date"], "period_end": period["end_date"]}
    placeholders = {node.name for node in tree.find_all(exp.Placeholder)}
    if ranged:
        start, end = _period_bounds(ranged[0], observed)
        if placeholders & {"period_start", "period_end"}:
            if not start:
                raise DirectCompilationError("多阶段指标需要明确的周期起点")
            bindings.update(period_start=start, period_end=(_date(end) - timedelta(days=1)).isoformat())
        else:
            table, column = default.split(".", 1)
            scans = [(scope.expression, alias) for scope in traverse_scope(tree)
                     if isinstance(scope.expression, exp.Select)
                     for alias, (_, source) in scope.selected_sources.items()
                     if isinstance(source, exp.Table) and source.name.casefold() == table.casefold()]
            if len(scans) != 1:
                raise DirectCompilationError("无法唯一定位该指标时间字段的物理扫描")
            select, alias = scans[0]
            operand = exp.column(column, table=alias, quoted=True).sql(dialect="sqlite")
            if (catalog.get_field(table, column) or {}).get("time_grain") == "month":
                operand = f"({operand} || '-01')"
            select.where(_conjunction(_time_predicates(operand, start, end)), append=True, copy=False, dialect="sqlite")
    tree.set("expressions", [exp.alias_(tree.expressions[0].unalias(), "val")])
    return _bind(tree, bindings).sql(dialect="sqlite")


def _cross_table_scalar(metric, catalog, conditions, observed):
    formula = _composite_formula(metric)
    components = {ref: catalog.get_metric(ref) for ref in _FORMULA_REF.findall(formula)}
    if not components or any(not component or component.get("metric_type") != "atomic"
                             for component in components.values()):
        raise DirectCompilationError("复合指标引用了无法直接聚合的分项")
    if len({component.get("source_table") for component in components.values()}) == 1:
        return None
    if metric.get("base_where") or any(item.get("time_event") not in (None, "", metric.get("default_time_field"))
                                       for item in conditions):
        raise DirectCompilationError("跨表指标无法共享额外筛选或非标准时间口径")
    aggregates = {}
    for ref, component in components.items():
        query = _MetricQuery(catalog, component, observed)
        measure = query.build_measure()
        for condition in conditions:
            query.time_bounds(dict(condition, time_event=None), component.get("default_time_field"))
        where = " WHERE " + _conjunction(query.extra_where) if query.extra_where else ""
        aggregates[ref] = f"(SELECT COALESCE({measure}, 0) FROM {query.from_sql}{where})"
    return "SELECT " + _FORMULA_REF.sub(lambda match: aggregates[match[1]], formula) + " AS val"


class _MetricQuery:
    def __init__(self, catalog, metric, as_of):
        self.catalog = catalog
        self.metric = metric
        self.as_of = as_of
        self.current_as_of = _current_as_of(catalog)
        self.sources = {}
        self.extra_where = []
        self.population = None
        self.default_table = metric.get("source_table")
        self.linked = metric.get("linked_dimensions") or {}
        self.snapshot = metric.get("snapshot_config") or {}

    def build_measure(self):
        metric = self.metric
        if self.snapshot:
            config = self.snapshot
            self.from_sql = config["from_sql"]
            where = [*_terms(config.get("base_where")), config["maturity_expr"]]
            measure = config["measure_expr"]
            if self.as_of != self.current_as_of:
                replacement = config.get("historical_replacements") or {}
                due = config.get("historical_due_expr")
                if not replacement or not due:
                    raise DirectCompilationError("指标快照缺少历史观测日口径")
                def replace(node):
                    if isinstance(node, exp.Column):
                        key = ".".join(part.name for part in node.parts)
                        if key in replacement:
                            return _parse(replacement[key].replace("{due}", due))
                    return node

                measure = _parse(measure).transform(replace).sql(dialect="sqlite")
                where = [_parse(term).transform(replace).sql(dialect="sqlite") for term in where]
            self.extra_where.extend(where)
        elif metric["metric_type"] == "atomic":
            self.from_sql = sql_identifier(self.default_table)
            self.extra_where.extend(_terms(metric.get("base_where")))
            measure = _aggregate(metric)
        elif metric.get("compose_mode") == "custom_sql":
            measure = self._custom_measure()
        else:
            measure = self._composite()
            self.from_sql = sql_identifier(self.default_table)
        self._load_sources()
        return measure

    def _custom_measure(self):
        if self.as_of != self.current_as_of and self.metric.get("as_of_mode") == "current_only":
            raise DirectCompilationError("该指标的自定义口径仅支持当前观测日")
        tree = _parse(self.metric["custom_sql"])
        if not isinstance(tree, exp.Select) or len(tree.expressions) != 1 or any(
            tree.args.get(key) for key in ("with", "with_", "distinct", "group", "having", "limit", "offset",
                                           "order", "into", "qualify", "windows")
        ):
            raise DirectCompilationError("多阶段自定义指标需要转交工具循环")
        source = tree.args.get("from_") or tree.args.get("from")
        measure = tree.expressions[0].unalias()
        if source is None or not isinstance(source.this, exp.Table) or not next(measure.find_all(exp.AggFunc), None):
            raise DirectCompilationError("自定义指标没有可直接编译的聚合和物理来源")
        joins = tree.args.get("joins", ())
        if any(not isinstance(join.this, exp.Table) for join in joins):
            raise DirectCompilationError("自定义指标包含需要分阶段计算的数据来源")
        self.default_table = source.this.name
        self.from_sql = " ".join(part.sql(dialect="sqlite") for part in (source.this, *joins))
        where = tree.args.get("where")
        if where is not None:
            self.extra_where.append(where.this.sql(dialect="sqlite"))
        return measure.sql(dialect="sqlite")

    def _composite(self):
        metric = self.metric
        mode = metric.get("compose_mode")
        formula = _composite_formula(metric)
        aggregates = {}
        populations = {}
        for ref in dict.fromkeys(_FORMULA_REF.findall(formula)):
            component = self.catalog.get_metric(ref)
            if not component or component.get("metric_type") != "atomic":
                raise DirectCompilationError("复合指标引用了无法直接聚合的分项")
            table = component["source_table"]
            if self.default_table and self.default_table != table:
                raise DirectCompilationError("复合指标的分项来自不同数据表")
            self.default_table = table
            fixed = _conjunction(_terms(component.get("base_where")))
            aggregate = _aggregate(component)
            aggregates[ref] = f"{aggregate} FILTER (WHERE {fixed})" if fixed else aggregate
            populations[ref] = fixed or "1 = 1"
        if not aggregates:
            raise DirectCompilationError("复合指标公式没有可聚合的分项")
        self.extra_where.extend(_terms(metric.get("base_where")))
        self.population = metric.get("group_population") or (
            populations[metric["denominator_id"]] if mode == "ratio" else
            " OR ".join(f"({term})" for term in dict.fromkeys(populations.values()))
        )
        if isinstance(self.population, list):
            self.population = _conjunction(self.population)
        return _FORMULA_REF.sub(lambda match: f"({aggregates[match[1]]})", formula)

    def _load_sources(self):
        tree = _parse(f"SELECT 1 FROM {self.from_sql}")
        self.sources = {}
        source = tree.args.get("from_") or tree.args.get("from")
        tables = [source.this, *(join.this for join in tree.args.get("joins", ()))] if source else []
        for table in tables:
            if not isinstance(table, exp.Table):
                raise DirectCompilationError("直算数据来源必须是目录中的物理表")
            self.sources.setdefault(table.name, []).append(table.alias_or_name)

    def link_dimensions(self, fields, measure, snapshot_requested):
        original_sources = self.sources
        historical = self.linked.get("historical_snapshot") if self.as_of != self.current_as_of and snapshot_requested else None
        targets = dict.fromkeys(field.split(".", 1)[0] for field in fields if field and "." in field)
        if historical:
            targets[self.linked["join_table"]] = None
        for target in targets:
            if target in self.sources:
                continue
            explicit_only = (self.catalog.get_table(target) or {}).get("usage_scope") == "explicit_only"
            if explicit_only:
                raise DirectCompilationError("关联维度来源仅允许在显式指定时使用")
            for edge in _safe_join_path(self.catalog, self.default_table, target):
                if edge["to_table"] in self.sources:
                    continue
                left, = self.sources[edge["from_table"]]
                alias = self.linked.get("join_alias") if historical and edge["to_table"] == target else None
                self.from_sql += _join_clause(edge, left, alias or edge["to_table"])
                self._load_sources()
        if historical:
            if (historical.get("expected_measure_expr", self.metric.get("measure_expr")) != self.metric.get("measure_expr")
                    or historical.get("require_empty_base_where") and self.extra_where):
                raise DirectCompilationError("指标当前口径与历史快照配置不一致")
            self.extra_where.extend(_terms(historical.get("extra_where")))
            measure = historical["measure_expr"]

        # 新增维表可能有与原聚合列同名的键。保留原 SQL 的归属，避免改变列绑定或导致歧义。
        added = self.sources.keys() - original_sources.keys()
        if added:
            candidates = {name.casefold() for table in added for name in self.catalog.get_table(table)["fields"]}
            bindings = {}
            for table, aliases in original_sources.items():
                for name in self.catalog.get_table(table)["fields"]:
                    key = name.casefold()
                    if key in candidates:
                        bindings[key] = aliases[0] if len(aliases) == 1 and key not in bindings else None
            bindings = {key: alias for key, alias in bindings.items() if alias is not None}
            if bindings:
                measure = _qualify_columns(measure, bindings)
                self.extra_where = [_qualify_columns(term, bindings) for term in self.extra_where]
                if self.population:
                    self.population = _qualify_columns(self.population, bindings)
        return measure

    def field(self, field):
        table, separator, name = (field or "").rpartition(".")
        if not separator:
            table = self.default_table
            name = field
        aliases = self.sources.get(table, ())
        metadata = self.catalog.get_field(table, name) if len(aliases) == 1 and name else None
        if metadata is None:
            raise DirectCompilationError(f"字段「{field or '未映射字段'}」无法匹配指标来源")
        if metadata.get("status") == "deprecated":
            raise DirectCompilationError(f"字段「{field}」已废弃，请使用目录中的替代字段")
        return f"{sql_identifier(aliases[0])}.{sql_identifier(name)}", table, name

    def time_bounds(self, condition, default_time):
        mode = condition.get("time_mode") or "range"
        time_field = condition.get("time_event") or default_time
        if mode == "as_of_snapshot":
            if time_field:
                self.field(time_field)
                if default_time and time_field != default_time:
                    raise DirectCompilationError("快照观测日与指标登记的时间字段不匹配")
            if self.as_of > self.current_as_of:
                raise DirectCompilationError("快照观测日晚于当前观测日")
            if self.as_of < self.current_as_of and not (self.snapshot or self.linked.get("historical_snapshot")):
                raise DirectCompilationError("该指标没有可用于历史观测日的快照配置")
            return time_field
        start, end = _period_bounds(condition, self.as_of)
        column, table, name = self.field(time_field)
        if self.catalog.get_field(table, name).get("time_grain") == "month":
            column = f"({column} || '-01')"
        self.extra_where.extend(_time_predicates(column, start, end))
        return f"{table}.{name}"


def _order_and_limit(sort, metric, groups):
    if not sort:
        return " ORDER BY " + ", ".join(str(index + 1) for index in range(len(groups))) if groups else ""
    by = sort.get("by")
    order = (sort.get("order") or "asc").upper()
    limit = sort.get("limit")
    if by in {metric.get("id"), metric.get("metric_id")} and by:
        position = len(groups) + 1
    elif by in groups:
        position = groups.index(by) + 1
    else:
        raise DirectCompilationError("排序字段与指标或分组维度不匹配")
    if order not in {"ASC", "DESC"} or limit is not None and (type(limit) is not int or limit <= 0):
        raise DirectCompilationError("排序方向或返回条数无效")
    tie_breaks = "".join(f", {index}" for index in range(1, len(groups) + 1) if index != position)
    return f" ORDER BY {position} {order}{tie_breaks}" + (f" LIMIT {limit}" if limit is not None else "")


def compile_direct_metric(
    checklist: dict, catalog: CatalogStore, *, as_of: str | None = None, scope: str | None = None,
) -> dict:
    """生成 SQL 与实际消费的字段、筛选和指标口径说明。"""
    try:
        return _compile(checklist, catalog, as_of, scope)
    except DirectCompilationError:
        raise
    except (SqlglotError, SQLExecutionError, KeyError, ValueError, TypeError, AttributeError, OverflowError) as error:
        raise DirectCompilationError("查询清单或指标配置无效，无法生成确定性 SQL") from error


def _compile(checklist, catalog, as_of, scope):
    if __package__ == "src.engine":
        from ..verifier import _SQLAnalysis
    else:
        from verifier import _SQLAnalysis

    metrics = checklist.get("metrics") or []
    if len(metrics) != 1 or any(checklist.get(section) for section in (
        "exists_conditions", "aggregate_conditions", "derived_calcs", "ambiguities", "unmapped_terms",
        "checklist_incomplete_terms", "time_conflict_notice", "time_from_model", "intake_failed",
    )):
        raise DirectCompilationError("清单中的指标或条件组合需要转交工具循环")
    if checklist.get("intent") in {"reject", "clarify_needed", "policy_qa"}:
        raise DirectCompilationError("当前查询意图无法执行标准指标直算")
    item = metrics[0]
    metric = catalog.get_metric(item.get("metric_id"))
    if not metric:
        raise DirectCompilationError("所选指标未登记或不在当前作用域内")

    filters, dimensions = checklist.get("filters") or [], checklist.get("group_by") or []
    conditions = checklist.get("time_conditions") or []
    for condition in [*filters, *conditions, *dimensions]:
        applies = condition.get("applies_to_metrics")
        if applies and not set(applies) <= ({item.get("id"), item["metric_id"]} - {None}):
            raise DirectCompilationError("清单条件未明确适用于当前指标")
    current_as_of = _current_as_of(catalog)
    as_of = current_as_of if as_of is None else as_of
    if metric.get("as_of_mode") in _STOCK_MODES:
        request_day, current_day = _date(as_of), _date(current_as_of)
        tomorrow = (request_day + timedelta(days=1)).isoformat()
        # 执行清单会给完全超出观测日的区间追加上界，使查询按原路径返回空结果。
        observation_caps = [
            dict(item, time_mode="up_to_as_of", start=None, end_exclusive=tomorrow)
            for item in conditions if item.get("start") and item.get("end_exclusive")
            and tomorrow <= item["start"] < item["end_exclusive"]
        ]
        historical_days = set()
        normalized = []
        for condition in conditions:
            if _current_stock_snapshot(condition, [metric], current_as_of, as_of):
                condition = dict(condition, time_mode="as_of_snapshot", as_of=current_as_of)
            day = None if condition in observation_caps else _historical_stock_day(condition, current_day, as_of)
            if day is not None and day < current_day:
                if condition.get("start"):
                    raise DirectCompilationError("历史时点需要转交工具循环，不能直接与日期区间合并")
                historical_days.add(day)
                condition = dict(condition, time_mode="as_of_snapshot", as_of=day.isoformat(),
                                 start=None, end_exclusive=None)
            normalized.append(condition)
        if metric.get("as_of_mode") == "point_in_time" and request_day < current_day and not normalized:
            historical_days.add(request_day)
            normalized.append({"time_mode": "as_of_snapshot", "as_of": as_of})
        if historical_days and not (
            metric.get("snapshot_config") or (metric.get("linked_dimensions") or {}).get("historical_snapshot")
        ):
            raise DirectCompilationError("该指标没有可用的历史快照配置，历史时点需要转交工具循环")
        if historical_days and any(item.get("time_mode") != "as_of_snapshot" for item in normalized):
            raise DirectCompilationError("历史快照与日期区间并用时需要转交工具循环")
        conditions = normalized
    snapshot_conditions = [condition for condition in conditions if condition.get("time_mode") == "as_of_snapshot"]
    if len({condition["as_of"] for condition in snapshot_conditions if condition.get("as_of")}) > 1:
        raise DirectCompilationError("直算无法在同一查询中合并多个快照观测日")
    observed = next((condition["as_of"] for condition in snapshot_conditions if condition.get("as_of")), as_of)
    observed_day = _date(observed)
    if metric.get("as_of_mode") == "current_only":
        request_day, current_day = _date(as_of), _date(current_as_of)
        if request_day < current_day or observed_day < request_day or any(
            (condition.get("as_of") and _date(condition["as_of"]) < current_day)
            or (condition.get("start") is None and condition.get("end_exclusive")
                and _date(condition["end_exclusive"]) <= current_day)
            for condition in conditions
        ):
            raise DirectCompilationError("该指标仅支持当前观测日，历史时点需要转交工具循环")
    time_field = metric.get("default_time_field")
    main = metric.get("source_table") or (time_field or "").rpartition(".")[0]
    requested = checklist.get("requested_source")
    if requested and requested.get("table") != main:
        raise DirectCompilationError("指定数据来源与指标的默认来源不一致")
    sql = None
    applied, notes, groups = [], [], []
    linked_snapshot = (metric.get("linked_dimensions") or {}).get("historical_snapshot")
    if not filters and not dimensions and not metric.get("snapshot_config") and not (
        linked_snapshot and snapshot_conditions and observed != current_as_of
    ):
        mode = metric.get("compose_mode")
        if mode == "custom_sql":
            sql = _scalar_custom(metric, catalog, conditions, observed)
        elif mode in {"ratio", "formula"}:
            if observed < current_as_of and snapshot_conditions:
                raise DirectCompilationError("该指标没有可用于历史观测日的快照配置")
            sql = _cross_table_scalar(metric, catalog, conditions, observed)
    if sql is None:
        sql, time_field, applied, notes, groups = _compile_groupable(
            checklist, catalog, metric, item, observed, conditions, snapshot_conditions, filters, dimensions,
        )
    else:
        sql += _order_and_limit(checklist.get("sort_limit"), item, groups)
    _validate_readonly_sql(sql)
    sql = _bind(_parse(sql), {"as_of": observed}).sql(dialect="sqlite")
    tree = _parse(sql)
    if not isinstance(tree, exp.Select) or tree.find(exp.Into, exp.Placeholder, exp.Parameter):
        raise DirectCompilationError("直算 SQL 必须是已绑定全部参数的只读查询")
    analysis = _SQLAnalysis(tree, catalog)
    allowed = set(catalog.get_scope_tables(scope))
    if not analysis.tables or analysis.tables - allowed or analysis.untraced or any(
        not (field := catalog.get_field(table, column)) or field.get("status") == "deprecated"
        for table, column in analysis.fields
    ):
        raise DirectCompilationError("生成的 SQL 含有无法使用目录核实的表或字段")
    return {
        "sql": sql,
        "metric": metric,
        "time_field": time_field or "",
        "applied_filters": applied,
        "covered_by_metric_notes": notes,
        "group_by_columns": groups,
        "used_tables": sorted(analysis.tables),
        "used_fields": sorted(f"{table}.{column}" for table, column in analysis.fields),
    }


def _compile_groupable(checklist, catalog, metric, item, observed, conditions, snapshot_conditions, filters, dimensions):
    query = _MetricQuery(catalog, metric, observed)
    measure = query.build_measure()
    measure = query.link_dimensions(
        [condition.get("field") for condition in [*filters, *dimensions]],
        measure, bool(snapshot_conditions),
    )
    time_field = metric.get("default_time_field")
    for condition in conditions:
        time_field = query.time_bounds(condition, metric.get("default_time_field"))
    applied, notes = [], []
    for condition in filters:
        note = _covered_filter(catalog, metric["metric_id"], condition)
        if note:
            notes.append(note)
            continue
        column, table, name = query.field(condition.get("field"))
        info = catalog.get_enum_and_cleaning(table, name)
        query.extra_where.append(_filter_sql(_cleaned_column(column, info), condition, info))
        applied.append(condition.copy())

    grouped, groups = [], []
    for dimension in dimensions:
        if dimension.get("point_in_time"):
            raise DirectCompilationError("历史时点关联分组需要转交工具循环")
        field = dimension.get("field")
        grain = dimension.get("grain") or "raw"
        column, table, name = query.field(field or (time_field if grain != "raw" else None))
        info = catalog.get_enum_and_cleaning(table, name)
        grouped.append(_group_sql(_cleaned_column(column, info), grain))
        groups.append(f"{table}.{name}")

    projection = [f"{column} AS {sql_identifier(f'dimension_{index}')}"
                  for index, column in enumerate(grouped, 1)]
    sql = f"SELECT {', '.join([*projection, f'{measure} AS val'])} FROM {query.from_sql}"
    if query.extra_where:
        sql += " WHERE " + _conjunction(query.extra_where)
    if groups:
        sql += " GROUP BY " + ", ".join(str(index + 1) for index in range(len(groups)))
        if query.population:
            sql += f" HAVING COUNT(*) FILTER (WHERE {query.population}) > 0"
    sql += _order_and_limit(checklist.get("sort_limit"), item, groups)
    return sql, time_field, applied, notes, groups
