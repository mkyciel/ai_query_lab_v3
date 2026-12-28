"""由目录与只读查询提供波动归因计算及证据核对。"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from unicodedata import normalize
from uuid import uuid4

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

if __package__ == "src":
    from .catalog.editor import _sql_references
    from .catalog.store import _metric_tables, _reverse_relation
    from .db_connector import QueryContext
    from .engine.direct_compiler import _cleaned_column, _filter_sql
    from .intake_router import _FILTER_OPERATORS
    from .security_policy import SQLExecutionError, SecurityViolationError, _validate_readonly_sql, sql_identifier
    from .time_resolver import normalize_period_bounds
else:
    from catalog.editor import _sql_references
    from catalog.store import _metric_tables, _reverse_relation
    from db_connector import QueryContext
    from engine.direct_compiler import _cleaned_column, _filter_sql
    from intake_router import _FILTER_OPERATORS
    from security_policy import SQLExecutionError, SecurityViolationError, _validate_readonly_sql, sql_identifier
    from time_resolver import normalize_period_bounds


_FORMULA_REF = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_NON_ADDITIVE_NOTICE = "去重计数指标中同一实体可能跨多个分组出现，各分组变化量相加不等于总体变化量，故不展示贡献占比。"
_GROUP_LIMIT = 20
_KEEP_GROUPS = 10
_REF = re.compile(r"\{\{ref:([A-Za-z0-9_.:-]+)\}\}")
_REF_WITH_PERCENT = re.compile(_REF.pattern + r"([ \t]*[%％]+)?")
_HAN_NUMBER = re.compile(
    r"[零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟]+"
    r"(?:点[零〇一二两三四五六七八九]+)?"
)
_NUMBER_UNIT = re.compile(r"(?:个百分点|百分比|季度|倍|成|件|次|户|人|笔|元|项|条|份|个|组|例|分|%|％|岁|天|日|月|年)")
_PROSE_REFERENCE = re.compile(
    r"(?:唯一|单一|同一|逐一|任一|其中一|另外一|其余[一二两三四五六七八九]|[这那某][一二两三四五])[项个类条种]?"
    r"|(?<![A-Za-z0-9_])[A-Za-z0-9_]+\s*一项"
    r"|[一二两三四五][个项条类种处]?(?:维度|大区|渠道|产品|环节|方向|方面|分组|类别|客群|阶段|层级|指标|因素|部分|结构线索|线索|切面|比率|原因|结论|路径|特征)"
)
_STATISTICAL_UNIT = re.compile(r"笔|元|人|户|件|次|%|％|百分点|倍|成|万|千|百|亿")
_QUANTITY_CONTEXT = re.compile(
    r"(?:百分之|千分之|万分之|约|超过|不及|达到|为|增至|升至|降至|减少|增加|下降|增长|"
    r"上升|上涨|降低|下跌|增幅|降幅|占|共|合计|相差|变化)(?:了)?\s*$"
)
_EXTERNAL = re.compile(r"外部|政策|竞品|系统宕机|系统故障|监管|天气|舆情|宏观|节假日|第三方|"
                       r"policy change|competitor|outage|external", re.I)
_DIRECTION = r"变化|变动|减少|增加|下降|增长|降低|上升|提升|提高|回升|回落|缩小|扩大|下滑|上涨|下跌|缩减|收窄"
_CAUSE_NOUN = "原因|主因|根因"
_INCIDENT = re.compile(
    r"(?:规则|策略|制度|标准|系统|接口|流程|模型|人员|服务|合作方|市场|环境|活动|预算)[^，。；、\s]{0,4}"
    r"(?:变更|调整|切换|升级|改版|异常|故障|中断|收紧|放宽|放松|变差|恶化|停[投用止运办]|下线|不足|维护)"
    r"|故障|宕机|停机|(?<!环节)(?<!阶段)收紧"
)
_MEASURED_CHANGE = re.compile(
    rf"(?:[量率数额]|本金|占比|转化|规模|环节|阶段|贡献)[^，。；]{{0,8}}(?:{_DIRECTION}|走[弱低高]|收缩|萎缩|塌陷|变差|偏[低高])"
)
_CAUSE_LINK = re.compile(
    rf"(?P<after>由于|因为|系因|源于|归因(?:于|为)|归咎于|(?:{_CAUSE_NOUN})(?:是|为|在于|来自)|受|due\s+to|caused\s+by|because)"
    rf"|导致|造成|引起|引发|带来|所致|驱动|使得|致使|是[^，。；]{{0,8}}(?:{_CAUSE_NOUN})|(?:的)?影响", re.I)
_PENDING = re.compile(
    r"是否|(?:未经|尚未|并未|未能|无法|不能|难以|不作|未作|不做|未做|不对|未对|没有)[^，。；]{0,24}"
    r"(?:证实|验证|判断|确认|归因|推断|认定|核实|支持|覆盖|说明|取证|区分)"
    r"|(?<![无不])(?:需|待|须)[^，。；]{0,12}(?:核实|确认|验证|取证|排查)|不在[^，。；]{0,10}范围"
)
_CAUSE = re.compile(r"由于|因为|系因|源于|原因|导致|造成|引起|归因|驱动|所致|带来|证实|主因|根因|影响|排除|推断|"
                    r"due\s+to|caused\s+by|because", re.I)
_UNCERTAIN_CAUSE = re.compile(r"(?:可能|或许|疑似|尚不能)(?:是|会|由)?\s*(?:" + _CAUSE.pattern + r")"
                              r"|(?:尚待|仍需|有待|需要另行)(?:核实|确认|验证)", re.I)
_QUALIFIER = re.compile(
    r"^(?:(?:现有|当前|这些|本次|所用|仅凭现有|仅凭当前)(?:的)?数据|本报告|本分析|目前|据此|因此|仍|尚|暂|仅|"
    r"本次分析|数据范围|相关性|以及|也|只能|分析范围|该结果|现阶段|基于当前数据|在当前数据范围内|现有证据|现阶段证据|\s)*"
    r"(?:无法|不能|不足以|未能|未证实|未发现|未验证|不代表|不等于|不证明|不支持|尚无|并无|没有证据|"
    r"不涉及|不含|未覆盖|仅限|可能|有待|需核实|尚待|需要另行核实)"
)
_LIMITATION = re.compile(r"仅限|仅反映|仅能|只能|无法|不能|未覆盖|尚未|不足以|不代表|"
                         r"数据范围|观测范围|数据边界|需要另行核实")
_OPS = frozenset({"value", "delta", "pct_change", "contribution_share", "rate_effect", "mix_effect", "transition"})
_RATIO_UNITS = {"%", "％", "百分比", "小数比例", "比例"}
_RATIO_VALUE_COLUMNS = {"baseline_value", "target_value", "value"}
_DELTA_PREFIX = re.compile(
    rf"(?:(?:{_DIRECTION})(?:[量率值额])?|净[增减]|[降增跌涨]幅|差[额距值]|相差|"
    r"(?:(?<!占)比|较)[^，。；\n]{2,12}[少多高低]|[少多](?=[了出])|高出)"
    r"(?:了|出|为|是|约|达到|达|近|将近|大约|至今|共|合计|整整)*[\s：:“‘「（(]*$"
)
_DELTA_SUFFIX = re.compile(rf"^[ \t]*(?:元|笔|人|次|件|张|期|%|％)?\s*的(?:{_DIRECTION}|[降增跌涨]幅|差[额距值])")
_MAIN_DRAG = re.compile(
    r"(?:最大|首要|主要|核心|最主要)(?:的)?(?:拖累(?:环节|阶段|因素)?|负向贡献)|拖累(?:程度)?(?:最大|最明显)"
)
_STAGE_MARK = "〔{}〕"
PARTIAL_EVIDENCE_BADGE = "部分证据未核实"
FUNNEL_TABLE_ID = "funnel_conversion_table"


def _metric_index(catalog, scope=None):
    allowed = set(catalog.get_scope_tables(scope))
    return {metric["metric_id"]: metric for metric in catalog.list_metrics(scope)
            if _metric_tables(metric, include_source=True) <= allowed}


def _require_metric(metrics, metric_id):
    if metric_id not in metrics:
        raise ValueError(f"当前目录范围内未登记指标「{metric_id}」")
    return metrics[metric_id]


def _dependencies(metric):
    ordered = [(metric.get("numerator_id"), "numerator"), (metric.get("denominator_id"), "denominator")]
    seen = {identifier for identifier, _ in ordered if identifier}
    for identifier in [*(metric.get("depends_on") or ()), *_FORMULA_REF.findall(metric.get("formula") or "")]:
        if identifier not in seen:
            ordered.append((identifier, "component"))
            seen.add(identifier)
    return [(identifier, role) for identifier, role in ordered if identifier]


def _metric_sources(metric, metrics, path=()):
    if metric.get("source_table"):
        return [metric["source_table"]]
    declared = metric.get("primary_tables") or metric.get("sql_tables") or ()
    if declared:
        return list(dict.fromkeys(declared))
    identifier = metric["metric_id"]
    if identifier in path:
        return []
    return list(dict.fromkeys(table for dependency, _ in _dependencies(metric) if dependency in metrics
                              for table in _metric_sources(metrics[dependency], metrics, (*path, identifier))))


def _usable(field):
    return bool(field and field.get("status") == "active" and field.get("exposed") is True
                and field.get("sensitive") is False)


def _eligible_joins(catalog, tables):
    for entry in catalog._data["relations"]["relations"]:
        if entry["from_table"] == entry["to_table"]:
            continue
        for edge in (entry, _reverse_relation(entry)):
            source, target = edge["from_table"], edge["to_table"]
            if source not in tables or target not in tables or not edge["join_columns"]:
                continue
            if edge.get("cardinality") not in {"N:1", "1:1"} or edge.get("fanout_risk") is not False:
                continue
            if edge.get("valid_interval") or edge.get("time_field"):
                continue
            if all(_usable(tables[source]["fields"].get(pair["from_column"]))
                   and _usable(tables[target]["fields"].get(pair["to_column"])) for pair in edge["join_columns"]):
                yield edge


def _dimension_joins(catalog, tables, sources, max_hops):
    if max_hops == 0:
        return {}
    by_target = {}
    for edge in _eligible_joins(catalog, tables):
        source, target = edge["from_table"], edge["to_table"]
        if source not in sources or target in sources:
            continue
        options = by_target.setdefault(target, {})
        key = (source, tuple(sorted((pair["from_column"], pair["to_column"]) for pair in edge["join_columns"])))
        options.setdefault(key, edge)
    # 多条含义不同的关联需要显式选路，不能任取一条当作默认口径。
    return {target: next(iter(options.values())) for target, options in by_target.items() if len(options) == 1}


def _is_attribution_time_field(field):
    return _usable(field) and field.get("time_role") != "technical" and bool(
        field.get("time_grain") or field.get("semantic_role") == "time" or field.get("time_role")
    )


def has_attribution_time_field(catalog, sources, reference):
    if not sources or not isinstance(reference, str):
        return False
    source = sources[0]
    table, column = reference.rsplit(".", 1) if "." in reference else (source, reference)
    if not _is_attribution_time_field(catalog.get_field(table, column)):
        return False
    if table == source:
        return True
    tables = {entry["table"]: entry for entry in catalog.list_tables()}
    return table in _dimension_joins(catalog, tables, [source], 1)


def build_decomposition_tree(catalog, metric_id, *, scope=None) -> dict:
    """展开分子、分母和公式分项，并标出可能的上游指标。"""
    metrics = _metric_index(catalog, scope)
    root = _require_metric(metrics, metric_id)

    def visit(identifier, relation, role, path):
        metric = _require_metric(metrics, identifier)
        if identifier in path:
            raise ValueError(f"指标拆解存在循环依赖（{' → '.join((*path, identifier))}）")
        return {
            "metric_id": identifier, "label": metric.get("name") or identifier,
            "relation": relation, "component_role": role, "formula": metric.get("formula"),
            "children": [visit(ref, "ratio" if kind in {"numerator", "denominator"} else "component",
                               kind, (*path, identifier)) for ref, kind in _dependencies(metric)],
        }

    tree = visit(metric_id, "ratio" if root.get("numerator_id") and root.get("denominator_id") else "component", None, ())
    sources = set(_metric_sources(root, metrics))
    neighbors = {table for name in sources for table in catalog.get_scope_tables(scope) if table != name
                 and catalog.find_join_paths([name, table], max_hops=1, scope=scope)}
    dependencies = {metric_id}

    def collect(node):
        dependencies.add(node["metric_id"])
        for child in node["children"]:
            collect(child)

    collect(tree)
    candidates = []
    for identifier, metric in metrics.items():
        other_sources = set(_metric_sources(metric, metrics))
        if identifier in dependencies or metric.get("status") in {"deprecated", "inactive"}:
            continue
        same_domain = bool(root.get("domain") and metric.get("domain") == root["domain"])
        shared = sources & other_sources
        related = neighbors & other_sources
        if same_domain or shared or related:
            candidates.append({
                "metric_id": identifier, "label": metric.get("name") or identifier, "relation": "funnel",
                "children": [], "candidate_basis": (
                    "共享主表" if shared else "一跳关联" if related else "同指标域"
                ),
            })
    tree["funnel_candidates"] = candidates
    return tree


def _same_table_edges(metrics, source):
    """目录已登记且两端都取自同一主表的分母到分子关系。"""
    for metric in metrics.values():
        start, end = metrics.get(metric.get("denominator_id")), metrics.get(metric.get("numerator_id"))
        if (start and end and start is not end and start.get("source_table") == end.get("source_table") == source
                and start.get("metric_type") == end.get("metric_type") == "atomic"
                and start.get("unit") and start["unit"] == end.get("unit") and start["unit"] not in _RATIO_UNITS):
            yield metric["metric_id"], start["metric_id"], end["metric_id"]


def conversion_metric_ids(catalog, metric_id):
    """与目标指标同主表的入口量和转化率，供模型判断变化来自规模还是转化。"""
    metrics = _metric_index(catalog)
    sources = _metric_sources(metrics[metric_id], metrics)
    edges = list(_same_table_edges(metrics, sources[0])) if len(sources) == 1 else []
    unit = metrics[metric_id].get("unit")
    edges.sort(key=lambda edge: metrics[edge[1]]["unit"] != unit)
    ends = {end for _, _, end in edges}
    entries = [start for _, start, _ in edges if start not in ends]
    return [item for item in dict.fromkeys([*entries, *(identifier for identifier, _, _ in edges)]) if item != metric_id]


def funnel_stage_ids(catalog, tree):
    """沿同一主表的分母到分子关系，取通向目标指标的唯一转化链路。目标之后的环节不能解释目标变化。"""
    metrics = _metric_index(catalog)
    root = metrics[tree["metric_id"]]
    sources = _metric_sources(root, metrics)
    edges = {}
    for _, start, end in _same_table_edges(metrics, sources[0]) if len(sources) == 1 else ():
        edges.setdefault(start, set()).add(end)
    beginning, goal = root.get("denominator_id"), root.get("numerator_id")
    if not (beginning and goal):
        beginning, goal = None, root["metric_id"]
    elif goal not in edges.get(beginning, ()):
        return ()

    def paths(start, path=()):
        if start in path:
            return
        path = (*path, start)
        if start == goal:
            yield path
            return
        for following in sorted(edges.get(start, ())):
            yield from paths(following, path)

    # 只有存在唯一的最长有序路径时才报告整体漏斗，避免混用并列的统计口径。
    longest = []
    for path in (path for start in ([beginning] if beginning else edges) for path in paths(start)):
        if not longest or len(path) > len(longest[0]):
            longest = [path]
        elif len(path) == len(longest[0]):
            longest.append(path)
    return longest[0] if len(longest) == 1 and len(longest[0]) > 1 else ()


def compute_funnel_conversion_table(stage_ids, tables, target=None):
    """沿两期转化率的直线路径分摊整体变化，各环节影响之和等于整体变化。"""
    if target:
        # 各环节须与目标指标使用同一时间字段和两期窗口，否则转化率没有共同的统计范围。
        tables = {source: table for source, table in tables.items() if all(
            table.get(key) == target.get(key) for key in ("time_field", "target_period", "baseline_period"))}
    by_metric = {table["metric_id"]: (source, table) for source, table in tables.items()
                 if not table.get("dimension_field") and table.get("ok") is True}
    if len(stage_ids) < 2 or any(stage not in by_metric for stage in stage_ids):
        return None
    stages = [by_metric[stage] for stage in stage_ids]
    try:
        values_by_period = [[table["total"].get(column) for _, table in stages]
                            for column in ("baseline_value", "target_value")]
        if any(value is None for values in values_by_period for value in values):
            return None
        counts = [tuple(_fraction(value) for value in values) for values in values_by_period]
        goals = [_fraction(target["total"][column]) for column in ("baseline_value", "target_value")] if target else None
    except (ValueError, TypeError):
        return None
    if any(not (previous > 0 and 0 <= following <= previous) for values in counts
           for previous, following in zip(values, values[1:])):
        return None
    overall = [values[-1] / values[0] for values in counts]
    baseline, target_rates = [tuple(following / previous for previous, following in zip(values, values[1:]))
                              for values in counts]
    deltas = [after - before for before, after in zip(baseline, target_rates)]
    # 链路终点须能还原目标指标的两期数值。各环节都没有变化时，漏斗不提供任何解释。
    if not any(deltas) or goals and not any(
        all(abs(goal - scale * value) <= abs(goal) * Fraction(1, 10 ** 9) for goal, value in zip(goals, reached))
        for reached, scale in ((overall, 1), (overall, 100), ([values[-1] for values in counts], 1))
    ):
        return None
    overall_delta = overall[1] - overall[0]
    rows = []
    for index, (before, after, delta) in enumerate(zip(baseline, target_rates, deltas)):
        # 积分其余环节转化率的乘积，按相同方式分配各环节之间的交互影响。
        coefficients = [Fraction(1)]
        for other, (rate, change) in enumerate(zip(baseline, deltas)):
            if other == index:
                continue
            expanded = [Fraction(0)] * (len(coefficients) + 1)
            for degree, coefficient in enumerate(coefficients):
                expanded[degree] += coefficient * rate
                expanded[degree + 1] += coefficient * change
            coefficients = expanded
        effect = delta * sum(coefficient / (degree + 1) for degree, coefficient in enumerate(coefficients))
        (source, upstream), (following_source, downstream) = stages[index], stages[index + 1]
        rows.append({
            # 用字母编号，正文引用环节标识时不会被当成手写的统计数字。
            "row_key": f"stage_{chr(ord('a') + index)}", "stage_label": f"{upstream['metric_name']} → {downstream['metric_name']}",
            "from_metric_id": stage_ids[index], "to_metric_id": stage_ids[index + 1],
            "from_label": upstream["metric_name"], "to_label": downstream["metric_name"],
            "source_ids": [source, following_source],
            "from_values": [_number(values[index]) for values in counts],
            "to_values": [_number(values[index + 1]) for values in counts],
            "baseline_value": _number(before), "target_value": _number(after), "delta": _number(delta),
            "delta_pp": _number(delta * 100), "rate_effect": _number(effect),
            "contribution_share": _number(effect / overall_delta) if overall_delta else None,
        })
    ranked = sorted(rows, key=lambda row: row["rate_effect"])
    drags = [row for row in ranked if row["rate_effect"] < 0]
    entry, reached = [values[0] for values in counts], [values[-1] for values in counts]
    return {"table_id": FUNNEL_TABLE_ID, "unit": "小数比例", "kind": "ratio_or_composite", "rows": ranked,
            "source_ids": [source for source, _ in stages], "overall_delta_pp": _number(overall_delta * 100),
            "stage_unit": stages[0][1].get("unit"), "time_label": stages[0][1].get("time_label"),
            # 终点数量的变化拆成入口规模与整体转化两部分，两者之和等于终点变化。
            "volume_effect": {
                "entry_label": stages[0][1]["metric_name"], "end_label": stages[-1][1]["metric_name"],
                "end_delta": _number(reached[1] - reached[0]),
                "entry_effect": _number((entry[1] - entry[0]) * (overall[0] + overall[1]) / 2),
                "conversion_effect": _number(overall_delta * (entry[0] + entry[1]) / 2),
            },
            "top_drag_stage": drags[0] if drags else None, "secondary_drag_stage": drags[1] if len(drags) > 1 else None,
            "notice": "各环节取自目录口径下的两期汇总，转化率按相邻环节汇总值相除。"
                      + (f"所有环节统一按「{stages[0][1]['time_label']}」统计。" if stages[0][1].get("time_label") else "")}


def infer_drilldown_dimensions(catalog, metric_id, *, max_hops=1, scope=None) -> list[dict]:
    """从目录入口表及唯一的一跳无扇出关系提取可下钻维度。"""
    if type(max_hops) is not int or max_hops < 0:
        raise ValueError("下钻跳数必须为非负整数")
    tables = {entry["table"]: entry for entry in catalog.list_tables(scope)}
    metrics = _metric_index(catalog, scope)
    sources = _metric_sources(_require_metric(metrics, metric_id), metrics)
    joins = _dimension_joins(catalog, tables, sources, max_hops)
    result = []
    for table in [*sources, *joins]:
        if table not in tables:
            continue
        for column, field in tables[table]["fields"].items():
            if not _usable(field) or field.get("semantic_role") != "dimension":
                continue
            # get_enum_and_cleaning 遵循目录实例默认作用域，显式 scope 可包含其它已登记表。
            values = catalog._data["values"]["enums"].get(f"{table}.{column}", {})
            result.append({
                "field": f"{table}.{column}", "label": field.get("business_name") or column,
                "hop": 0 if table in sources else 1, "relation_id": joins[table]["relation_id"] if table in joins else None,
                "enum_summary": [{"value": code, "label": info.get("label", code)} for code, info in list(values.items())[:10]],
                "cardinality_hint": field.get("cardinality_hint") or field.get("cardinality") or (len(values) if values else None),
            })
    return result


def _month_shift(day, offset):
    year, month = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return date(year, month + 1, 1)


def _period(value, as_of):
    if not isinstance(value, Mapping):
        value = {"label": value}
    start = value.get("start") or value.get("start_date")
    end = value.get("end_exclusive")
    try:
        if end is None and value.get("end_date"):
            end = (date.fromisoformat(value["end_date"]) + timedelta(days=1)).isoformat()
        if not start and not end:
            label = value.get("label") or value.get("period")
            if not label and isinstance(value.get("month"), str):
                label = value["month"]
            if not label and value.get("year") and value.get("quarter"):
                label = f"{value['year']}-Q{value['quarter']}"
            if not label and type(value.get("year")) is int and type(value.get("month")) is int:
                label = f"{value['year']:04}-{value['month']:02}"
            if not label and value.get("year"):
                label = str(value["year"])
            if not isinstance(label, str):
                raise ValueError
            if re.fullmatch(r"\d{4}-\d{2}", label):
                month = date.fromisoformat(label + "-01")
                start, end = month.isoformat(), _month_shift(month, 1).isoformat()
            elif re.fullmatch(r"\d{4}-[Qq][1-4]", label):
                quarter = date(int(label[:4]), (int(label[-1]) - 1) * 3 + 1, 1)
                start, end = quarter.isoformat(), _month_shift(quarter, 3).isoformat()
            elif re.fullmatch(r"\d{4}", label):
                start, end = f"{label}-01-01", f"{int(label) + 1:04}-01-01"
            else:
                resolved = normalize_period_bounds(label, as_of) or {}
                start, end = resolved.get("start"), resolved.get("end_exclusive")
        lower, upper = date.fromisoformat(start), date.fromisoformat(end)
        if lower >= upper:
            raise ValueError
        return lower, upper
    except (TypeError, ValueError, OverflowError):
        raise ValueError("归因期间须提供有效的起止日期，且开始日期早于结束日期") from None


def resolve_attribution_periods(target_period: dict, reference_period: dict | None = None, *, as_of: str) -> dict:
    """完整日历周期按月向前平移，其余期间按实际天数向前平移。"""
    try:
        observation = date.fromisoformat(as_of)
        cutoff = observation + timedelta(days=1)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("观测日必须是有效日期") from None
    target_start, target_end = _period(target_period, observation.isoformat())
    if reference_period is None:
        months = (target_end.year - target_start.year) * 12 + target_end.month - target_start.month
        try:
            baseline_start = (_month_shift(target_start, -months) if target_start.day == target_end.day == 1
                              else target_start - (target_end - target_start))
        except (ValueError, OverflowError):
            raise ValueError("无法从目标期推导有效的上一周期") from None
        baseline_end = target_start
        note = "未指定对比期，默认采用紧邻目标期的上一同长度周期"
    else:
        baseline_start, baseline_end = _period(reference_period, observation.isoformat())
        note = "采用指定对比期"
    if max(target_end, baseline_end) > cutoff:
        raise ValueError("归因期间不能包含观测日之后的日期，请缩短查询期间")

    def bounds(start, end):
        return {"start": start.isoformat(), "end_exclusive": end.isoformat()}

    return {
        "target_period": bounds(target_start, target_end), "baseline_period": bounds(baseline_start, baseline_end),
        "baseline_notice": f"{note}（{baseline_start.isoformat()} 至 {(baseline_end - timedelta(days=1)).isoformat()}，含首尾）。",
    }


def _parse_expression(text):
    try:
        statements = sqlglot.parse(text, read="sqlite")
        if (len(statements) != 1 or statements[0] is None
                or any(isinstance(node, (exp.Query, exp.Command, exp.Placeholder, exp.Parameter))
                       for node in statements[0].walk())):
            raise ValueError("指标口径必须使用单个可核对的 SQL 表达式")
        return statements[0]
    except SqlglotError:
        raise ValueError("目录中的指标表达式无法解析") from None


def _metric_expressions(metric):
    for key in ("expression", "measure_expr", "formula", "aggregation"):
        text = metric.get(key)
        if isinstance(text, str) and text.strip() and (key != "aggregation" or "(" in text):
            yield _parse_expression(_FORMULA_REF.sub(lambda match: match[1], text))
    if metric.get("custom_sql"):
        try:
            tree = sqlglot.parse_one(metric["custom_sql"], read="sqlite")
        except SqlglotError:
            raise ValueError("目录中的自定义指标 SQL 无法解析") from None
        if isinstance(tree, exp.Select):
            yield from (projection.unalias() for projection in tree.expressions)


def _kind(metric):
    aggregation = str(metric.get("aggregation") or "").upper().replace(" ", "_")
    if metric.get("metric_type") == "composite" or aggregation == "AVG":
        return "ratio_or_composite"
    expressions = list(_metric_expressions(metric))
    if any(node.find(exp.Div, exp.Avg) for node in expressions):
        return "ratio_or_composite"
    if aggregation in {"COUNT_DISTINCT", "DISTINCT_COUNT"} or any(
        isinstance(count.this, exp.Distinct) for node in expressions for count in node.find_all(exp.Count)
    ):
        return "distinct_count"
    if aggregation in {"SUM", "COUNT"} or any(isinstance(node, (exp.Sum, exp.Count)) for node in expressions):
        return "additive"
    raise ValueError("目录中的指标缺少支持的可归因聚合口径")


def classify_metric_decomposition_kind(catalog, metric_id, *, scope: str | None = None) -> str:
    return _kind(_require_metric(_metric_index(catalog, scope), metric_id))


class AttributionAccessError(SecurityViolationError, ValueError):
    """归因证据使用了无法授权的字段。"""


def _catalog_sql(catalog, sql, *, scope=None, denied_columns=()):
    """沿 SQL 作用域解析原始列（包括星号展开），按目录和权限阻止越界。"""
    _validate_readonly_sql(sql)
    catalog.reload_if_changed()
    legal = set(catalog.get_scope_tables(scope))
    tables = {name: table for name, table in catalog._data["entities"]["tables"].items() if name in legal}
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
        if any(isinstance(node, exp.Table) and any(
            part.casefold().startswith(("sqlite_", "pragma_")) for part in (node.name, node.db)
        ) for node in tree.walk()):
            raise ValueError("禁止查询数据库内部目录")
        sources, fields = _sql_references(sql, {"entities": {"tables": tables}}, "归因 SQL")
    except (ValueError, SqlglotError) as error:
        raise ValueError(f"归因 SQL 访问了未登记、范围外或无法核对的数据来源（{error}）") from None
    visible = {table["table"]: table["fields"] for table in catalog.list_tables(scope)}
    denied = {str(column).casefold() for column in denied_columns}
    for table, column in fields:
        if (column not in visible.get(table, {}) or column.casefold() in denied
                or f"{table}.{column}".casefold() in denied or f"*.{column}".casefold() in denied):
            raise AttributionAccessError("归因 SQL 使用了敏感或受限字段，请显式选择可访问字段")
        if visible[table][column].get("status") != "active":
            raise ValueError(f"归因 SQL 使用了已废弃或非现行字段「{table}.{column}」，请改用现行字段")
    return sources


def _query_field(catalog, tables, reference, source):
    table, column = (reference.rsplit(".", 1) if "." in reference else (source, reference))
    field = tables.get(table, {}).get("fields", {}).get(column)
    if not _usable(field):
        raise ValueError("归因字段未登记、已废弃或不可访问，请选择可访问的现行字段")
    column_sql = f"{sql_identifier(table)}.{sql_identifier(column)}"
    values = catalog._data["values"]
    info = {"enums": values["enums"].get(f"{table}.{column}", {}),
            "cleaning_rules": [rule for rule in values["cleaning_rules"]
                               if rule["table"] == table and rule["field"] == column]}
    return table, column, field, _cleaned_column(column_sql, info), info


def _terms(value):
    return [value] if isinstance(value, str) else list(value or ())


def _qualify_expression(node, source):
    if not source:
        return node.copy()
    return node.transform(
        lambda item: exp.column(item.name, table=source, quoted=True)
        if isinstance(item, exp.Column) and not item.table and not item.is_star else item
    )


def _atomic_aggregate(metric, source):
    aggregation = str(metric.get("aggregation") or "").upper().replace(" ", "_")
    expression = metric.get("expression") or metric.get("measure_expr")
    if not expression and "(" in aggregation:
        expression, aggregation = metric["aggregation"], ""
    if not expression and aggregation == "COUNT":
        expression = "*"
    if not expression:
        raise ValueError("目录未配置指标度量表达式")
    node = _parse_expression(expression)
    if not node.find(exp.AggFunc):
        if aggregation in {"COUNT_DISTINCT", "DISTINCT_COUNT"}:
            node = exp.Count(this=exp.Distinct(expressions=[node]))
        elif aggregation in {"COUNT", "SUM", "AVG"}:
            node = {"COUNT": exp.Count, "SUM": exp.Sum, "AVG": exp.Avg}[aggregation](this=node)
    if not node.find(exp.AggFunc):
        raise ValueError("目录未配置可安全分组的聚合表达式")
    return _qualify_expression(node, source)


def _and(terms):
    return " AND ".join(f"({term})" for term in terms)


def _sql(node):
    return node.sql(dialect="sqlite")


def _fixed_terms(metric, source):
    return [_sql(_qualify_expression(_parse_expression(term), source)) for term in _terms(metric.get("base_where"))]


def _unwrap(node):
    while isinstance(node, (exp.Paren, exp.Round, exp.Cast)):
        node = node.this
    return node


def _ratio_parts(node):
    node = _unwrap(node)
    if isinstance(node, exp.Avg):
        return exp.Sum(this=node.this.copy()), exp.Count(this=node.this.copy())
    if isinstance(node, exp.Div):
        denominator = _unwrap(node.expression)
        if isinstance(denominator, exp.Nullif) and _sql(denominator.expression) == "0":
            denominator = denominator.this
        return node.this, denominator
    raise ValueError("该复合指标未提供可用于双效应分解的分子与分母")


def _has_as_of_param(metric):
    return metric.get("compose_mode") == "custom_sql" and ":as_of" in (metric.get("custom_sql") or "")


def _metric_query_parts(metric, metrics, kind, source_time):
    sources = _metric_sources(metric, metrics)
    if _has_as_of_param(metric) or not (metric.get("default_time_field") or source_time):
        raise ValueError("当前快照口径不足以还原两个历史期间，请在目录登记可比较的期间口径")
    if len(sources) != 1:
        raise ValueError("指标缺少可安全分组的唯一数据来源，请在目录登记共同的归因粒度")
    source, = sources
    fixed = _fixed_terms(metric, source)
    if kind != "ratio_or_composite":
        return source, fixed, [_sql(_atomic_aggregate(metric, source))]

    numerator, denominator = metric.get("numerator_id"), metric.get("denominator_id")
    if numerator and denominator:
        formula = f"{{{numerator}}} / {{{denominator}}}"
    else:
        formula = metric.get("formula")
    if not formula and metric.get("custom_sql") and metric.get("compose_mode") == "custom_sql":
        original = metric["custom_sql"]
        _validate_readonly_sql(original)
        query = sqlglot.parse_one(original, read="sqlite")
        from_clause = query.args.get("from_") or query.args.get("from")
        if (not isinstance(query, exp.Select) or len(query.expressions) != 1 or not from_clause
                or not isinstance(from_clause.this, exp.Table) or from_clause.this.name != source or from_clause.this.alias
                or from_clause.this.db or from_clause.this.catalog
                or any(query.args.get(key) for key in ("with", "with_", "joins", "group", "having", "limit",
                                                      "offset", "window", "windows", "order", "distinct"))):
            raise ValueError("该自定义口径须先在目录登记可按组计算的分子和分母")
        node = _qualify_expression(_parse_expression(_sql(query.expressions[0].unalias())), source)
        if query.args.get("where"):
            where = _parse_expression(_sql(query.args["where"].this))
            fixed.append(_sql(_qualify_expression(where, source)))
    elif formula:
        def insert(ref):
            component = _require_metric(metrics, ref[1])
            if _metric_sources(component, metrics) != [source] or component.get("metric_type") == "composite":
                raise ValueError("复合分项须为相同数据来源上的可直接聚合指标")
            time_field = component.get("default_time_field") or source_time
            if _has_as_of_param(component) or not time_field:
                raise ValueError("复合分项缺少可比较的历史期间口径")
            # 复合指标登记的时间字段定义共同观察队列，与直算一致。
            if not metric.get("default_time_field"):
                component_ref = time_field if "." in time_field else f"{source}.{time_field}"
                table_ref = source_time if "." in source_time else f"{source}.{source_time}"
                if component_ref != table_ref:
                    raise ValueError("复合分项使用不同的统计时间字段，请在目录登记复合指标的共同期间")
            aggregate = _sql(_atomic_aggregate(component, source))
            predicates = _and(_fixed_terms(component, source))
            if predicates:
                aggregate = f"{aggregate} FILTER (WHERE {predicates})"
            return f"COALESCE(({aggregate}), 0)"

        node = _qualify_expression(_parse_expression(_FORMULA_REF.sub(insert, formula)), source)
    else:
        node = _atomic_aggregate(metric, source)
    numerator, denominator = _ratio_parts(node)
    if any(not part.find(exp.AggFunc) for part in (numerator, denominator)):
        raise ValueError("比率分解的分子和分母须为可按维度聚合的量")
    return source, fixed, [_sql(numerator), _sql(denominator)]


def _fraction(value):
    if value is None:
        return Fraction(0)
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, Fraction)):
        raise ValueError("归因查询返回了非数值聚合结果")
    if isinstance(value, float) and not math.isfinite(value) or isinstance(value, Decimal) and not value.is_finite():
        raise ValueError("归因查询返回了非有限数值")
    return Fraction(str(value))


def _number(value):
    if value is None:
        return None
    return value.numerator if value.denominator == 1 else float(value)


def _same_total(group_total, overall):
    # SQLite 对 REAL 分组与总体的累加顺序不同。这里只处理二进制求和舍入，
    # 引用核对从不使用误差匹配，去重重复或不可加口径也不会被校正。
    if group_total == overall:
        return True
    return (group_total.denominator != 1 or overall.denominator != 1) and abs(group_total - overall) <= Fraction(
        4 * math.ulp(float(max(abs(group_total), abs(overall))))
    )


def _row_amount(base, target):
    return {"baseline_value": base, "target_value": target, "delta": target - base
            if base is not None and target is not None else None}


def _assert_partition(groups, totals, keys):
    for index in keys:
        for period in ("baseline", "target"):
            subtotal = sum(parts[period][index] for parts in groups.values())
            if not _same_total(subtotal, totals[period][index]):
                raise ValueError("分组分子、分母或指标值无法加总到总体，请检查去重、人口范围与关联口径")
            if subtotal != totals[period][index]:
                totals[period][index] = subtotal


def _raw_aggregates(result, ratio):
    groups = {}
    totals = {"baseline": [Fraction(0)] * (2 if ratio else 1), "target": [Fraction(0)] * (2 if ratio else 1)}
    tail_totals, tail_keys, seen_totals = {}, set(), set()
    for period, is_total, dimension, *values in result["rows"]:
        converted = [_fraction(value) for value in values]
        if period not in totals or len(converted) != len(totals[period]):
            raise ValueError("归因查询返回了无法识别的期间或聚合结构")
        if is_total == 2:
            tail_totals[period] = converted[0]
        elif is_total == 1:
            if period in seen_totals:
                raise ValueError("归因查询返回了重复的期间总体")
            totals[period] = converted
            seen_totals.add(period)
        else:
            group = groups.setdefault(dimension, {})
            if period in group:
                raise ValueError("归因查询返回了重复的期间分组")
            group[period] = converted
            if is_total == 3:
                tail_keys.add(_group_key(dimension))
    if set(totals) != seen_totals:
        raise ValueError("归因查询没有返回两个期间的总体")
    for entry in groups.values():
        for period in totals:
            entry.setdefault(period, [Fraction(0)] * len(totals[period]))
    return groups, totals, tail_totals, tail_keys


def _group_key(value):
    if value is None:
        return "group:null"
    if isinstance(value, str) and value not in {"其他", "总体"} and not value.startswith("group:"):
        return value
    if isinstance(value, bytes):
        return f"group:blob:{value.hex()}"
    return "group:" + json.dumps(value, ensure_ascii=False, allow_nan=False)


def _dimension_rows(kind, groups, totals):
    ratio = kind == "ratio_or_composite"
    if kind != "distinct_count":
        _assert_partition(groups, totals, range(2 if ratio else 1))
    if ratio:
        denominators = [totals[period][1] for period in ("baseline", "target")]
        has_effects = all(value > 0 for value in denominators)
        if any(den < 0 or den == 0 and num != 0 for entry in [totals, *groups.values()]
               for num, den in entry.values()):
            raise ValueError("Kitagawa 分解要求分母非负，分母为零的分组不能有非零分子")

    def make_row(parts):
        base, target = (parts[period] for period in ("baseline", "target"))
        if not ratio:
            return {**_row_amount(base[0], target[0]), "contribution_share": None}
        b_num, b_den = base
        t_num, t_den = target
        b_rate, t_rate = b_num / b_den if b_den else None, t_num / t_den if t_den else None
        return {**_row_amount(b_rate, t_rate), "baseline_num": b_num, "baseline_den": b_den,
                "target_num": t_num, "target_den": t_den, "rate_effect": None, "mix_effect": None,
                "total_effect": None}

    total = make_row(totals)
    rows = []
    for group, parts in groups.items():
        row = make_row(parts)
        row.update(row_key=_group_key(group), dimension_value=group.hex() if isinstance(group, bytes) else group,
                   row_type="group")
        if kind == "additive" and total["delta"]:
            row["contribution_share"] = row["delta"] / total["delta"]
        if ratio and has_effects:
            base_weight = row["baseline_den"] / denominators[0]
            target_weight = row["target_den"] / denominators[1]
            # 分母为零的单个分组按零组率参与分解，实际组率仍保持空值。
            base_rate, target_rate = row["baseline_value"] or Fraction(0), row["target_value"] or Fraction(0)
            rate_effect = (base_weight + target_weight) * (target_rate - base_rate) / 2
            mix_effect = (base_rate + target_rate) * (target_weight - base_weight) / 2
            row.update(rate_effect=rate_effect, mix_effect=mix_effect, total_effect=rate_effect + mix_effect)
        rows.append(row)
    if ratio and has_effects and sum(row["total_effect"] for row in rows) != total["delta"]:
        raise ValueError("双效应合计无法还原总体比率变化，请检查分组聚合口径")

    effect = "total_effect" if ratio else "delta"
    rows.sort(key=lambda row: (-abs(row[effect] or Fraction(0)), row["row_key"]))
    return rows, total


def _other_row(portion, kind, tail_totals, total):
    if kind == "ratio_or_composite":
        values = {key: sum(row[key] for row in portion)
                  for key in ("baseline_num", "baseline_den", "target_num", "target_den")}
        rates = [values[f"{period}_num"] / values[f"{period}_den"] if values[f"{period}_den"] else None
                 for period in ("baseline", "target")]
        for effect in ("rate_effect", "mix_effect", "total_effect"):
            values[effect] = sum(row[effect] for row in portion) if portion[0][effect] is not None else None
        return {**_row_amount(*rates), **values}
    if kind == "additive":
        return {**{key: sum(row[key] for row in portion) for key in ("baseline_value", "target_value", "delta")},
                "contribution_share": sum(row["contribution_share"] for row in portion) if total["delta"] else None}
    if set(tail_totals) != {"baseline", "target"}:
        raise ValueError("去重查询没有返回完整的尾部分组并集")
    return {**_row_amount(tail_totals["baseline"], tail_totals["target"]), "contribution_share": None}


def _json_row(row):
    return {key: _number(value) if isinstance(value, Fraction) else value for key, value in row.items()}


def _json_variance(rows, total, kind):
    records = [_json_row(row) for row in rows]
    overall = _json_row(total)
    keys = ("rate_effect", "mix_effect") if kind == "ratio_or_composite" else ("contribution_share",)
    values = [row[key] for row in rows for key in keys if row.get(key) is not None]
    if not values:
        return records, overall
    magnitude = float(sum(map(abs, values)))
    if not math.isfinite(magnitude):
        raise ValueError("归因贡献值超出可展示的数值范围")
    # 统一到二进制刻度并保留约 15 位有效数。累计舍入平摊末位误差，
    # 逐行相加时仍可精确还原序列化后的总变化。
    exponent = max(-1074, math.frexp(magnitude)[1] - 52) if magnitude else -52
    if keys == ("contribution_share",) and exponent > 0:
        raise ValueError("分组变化相互抵消过大，贡献占比超出可精确展示的数值范围")
    quantum = Fraction(2) ** exponent
    cumulative = Fraction(0)
    units = 0
    for raw, record in zip(rows, records):
        for key in keys:
            cumulative += raw[key]
            rounded = round(cumulative / quantum)
            record[key] = _number((rounded - units) * quantum)
            units = rounded
        if kind == "ratio_or_composite":
            record["total_effect"] = record["rate_effect"] + record["mix_effect"]
    if kind == "ratio_or_composite":
        for key in keys:
            overall[key] = sum(record[key] for record in records)
        overall["delta"] = overall["total_effect"] = _number(units * quantum)
    return records, overall


def _distinct_sql(statement, dimension, projection, from_sql, period_filters):
    # SQL 先计算各组变化并确定尾部，再在同一读事务中对尾部并集去重。
    tail_queries = []
    for period, where in period_filters.items():
        condition = f"EXISTS (SELECT 1 FROM tail WHERE tail.group_value IS ({dimension}))"
        tail_queries.append(
            f"SELECT '{period}', 2, NULL, {projection} FROM {from_sql} WHERE {where} AND {condition} "
            "HAVING EXISTS (SELECT 1 FROM tail)"
        )
    return (
        f"WITH variance AS ({statement}), effects AS ("
        "SELECT group_value, ABS(SUM(CASE WHEN period = 'target' THEN num ELSE -num END)) AS magnitude "
        "FROM variance WHERE is_total = 0 GROUP BY group_value), "
        f"tail AS (SELECT group_value FROM effects WHERE (SELECT COUNT(*) FROM effects) > {_GROUP_LIMIT} "
        f"ORDER BY magnitude DESC, group_value COLLATE BINARY LIMIT -1 OFFSET {_KEEP_GROUPS}) "
        "SELECT period, CASE WHEN is_total = 0 AND EXISTS "
        "(SELECT 1 FROM tail WHERE tail.group_value IS variance.group_value) THEN 3 ELSE is_total END, "
        "group_value, num FROM variance UNION ALL " + " UNION ALL ".join(tail_queries)
    )


def compute_dimension_variance_table(catalog, connector, metric_id, dimension_field, target_period,
                                     baseline_period, *, as_of, context=None, extra_filters=None,
                                     scope: str | None = None, table_id: str | None = None,
                                     time_field: str | None = None) -> dict:
    """执行同一条只读查询，按两期总体和分组证据计算变化贡献。"""
    resolved = resolve_attribution_periods(target_period, baseline_period, as_of=as_of)
    metrics = _metric_index(catalog, scope)
    metric = _require_metric(metrics, metric_id)
    kind = _kind(metric)
    ratio = kind == "ratio_or_composite"
    tables = {entry["table"]: entry for entry in catalog.list_tables(scope)}
    sources = _metric_sources(metric, metrics)
    dimension_label = "总体"
    if dimension_field is not None:
        available = {item["field"]: item["label"]
                     for item in infer_drilldown_dimensions(catalog, metric_id, scope=scope)}
        if not isinstance(dimension_field, str):
            raise ValueError("归因维度须使用字段名")
        if "." not in dimension_field and len(sources) == 1:
            dimension_field = f"{sources[0]}.{dimension_field}"
        if dimension_field not in available:
            raise ValueError("该字段不是当前指标可安全下钻的现行维度")
        dimension_label = available[dimension_field]
    if not sources:
        raise ValueError("指标缺少已登记的数据来源")
    source = sources[0]
    source_time = tables[source].get("default_time_field")
    source, fixed, measures = _metric_query_parts(metric, metrics, kind, source_time)
    time_ref = time_field if time_field is not None else metric.get("default_time_field") or source_time
    if not isinstance(time_ref, str) or not time_ref:
        raise ValueError("归因查询缺少可核对的时间字段")
    joins = _dimension_joins(catalog, tables, [source], 1)
    dim_table, _, _, dimension, _ = (_query_field(catalog, tables, dimension_field, source)
                                     if dimension_field else (source, None, None, None, None))
    time_table, _, time_metadata, time_sql, _ = _query_field(catalog, tables, time_ref, source)
    if time_field is not None and not _is_attribution_time_field(time_metadata):
        raise ValueError("归因时间字段须为可访问的现行时间列")

    related = {table for table in (dim_table, time_table) if table != source}
    filters = [extra_filters] if isinstance(extra_filters, Mapping) else extra_filters or ()
    for condition in filters:
        if not isinstance(condition, Mapping):
            raise ValueError("归因筛选须为结构化字段条件")
        field_ref = condition.get("field")
        if not isinstance(field_ref, str):
            raise ValueError("归因筛选须明确指定目录字段")
        table, _, _, expression, info = _query_field(catalog, tables, field_ref, source)
        if table != source:
            related.add(table)
        operator = condition.get("operator", condition.get("op"))
        if not isinstance(operator, str):
            raise ValueError("归因筛选须指定有效运算符")
        operator = operator.strip().casefold()
        fixed.append(_filter_sql(expression, {**condition, "operator": _FILTER_OPERATORS.get(operator, operator)}, info))

    from_sql = sql_identifier(source)
    for target in sorted(related):
        if target not in joins:
            raise ValueError("归因查询缺少唯一的一跳无扇出关联")
        predicates = []
        for pair in joins[target]["join_columns"]:
            # 依照关联登记的原始键连接。清洗后键可能碰撞，造成原本不存在的扇出。
            left = f"{sql_identifier(source)}.{sql_identifier(pair['from_column'])}"
            right = f"{sql_identifier(target)}.{sql_identifier(pair['to_column'])}"
            predicates.append(f"{left} = {right}")
        from_sql += f" LEFT JOIN {sql_identifier(target)} ON {_and(predicates)}"

    grain = time_metadata.get("time_grain")
    if grain == "month":
        time_sql = f"({time_sql} || '-01')"
    elif grain == "year":
        time_sql = f"({time_sql} || '-01-01')"
    else:
        time_sql = f"substr({time_sql}, 1, 10)"
    params = {}
    projection = ", ".join(f"{measure} AS {name}" for measure, name in zip(measures, ("num", "den")))
    branches = []
    period_filters = {}
    for period in ("baseline", "target"):
        bounds = resolved[f"{period}_period"]
        params[f"{period}_start"], params[f"{period}_end"] = bounds["start"], bounds["end_exclusive"]
        where = _and([*fixed, f"{time_sql} >= :{period}_start", f"{time_sql} < :{period}_end"])
        period_filters[period] = where
        if dimension:
            branches.append(f"SELECT '{period}' AS period, 0 AS is_total, {dimension} AS group_value, {projection} "
                            f"FROM {from_sql} WHERE {where} GROUP BY 3")
        branches.append(f"SELECT '{period}' AS period, 1 AS is_total, NULL AS group_value, {projection}, "
                        f"COUNT(*) AS matched_rows FROM {from_sql} WHERE {where}" if not dimension else
                        f"SELECT '{period}' AS period, 1 AS is_total, NULL AS group_value, {projection} "
                        f"FROM {from_sql} WHERE {where}")
    sql = " UNION ALL ".join(branches)
    if kind == "distinct_count" and dimension:
        sql = _distinct_sql(sql, dimension, projection, from_sql, period_filters)
    context = context if context is not None else QueryContext(as_of=as_of)

    _catalog_sql(catalog, sql, scope=scope, denied_columns=context.denied_columns or ())
    result = connector.execute_readonly(sql, params, context=context)
    if result.get("ok") is not True or result.get("truncated"):
        raise ValueError("归因查询未取得完整结果，请缩小范围或选择基数更低的维度")
    matched_rows = None
    if not dimension:
        matched_rows = sum(row[-1] for row in result["rows"])
        result = {**result, "rows": [row[:-1] for row in result["rows"]]}
    groups, totals, tail_totals, tail_keys = _raw_aggregates(result, ratio)
    rows, total = _dimension_rows(kind, groups or ({None: totals} if not dimension else {}), totals)
    if not dimension:
        rows = []
    distinct_other_notice = None
    if len(rows) > _GROUP_LIMIT:
        if kind == "distinct_count":
            distinct_other_notice = "“其他”为尾部分组所覆盖实体的并集，按指标口径重新去重。"
            portion = [row for row in rows if row["row_key"] in tail_keys]
            kept_rows = [row for row in rows if row["row_key"] not in tail_keys]
            if len(kept_rows) != _KEEP_GROUPS:
                raise ValueError("去重查询没有返回完整的尾部分组标记")
        else:
            portion, kept_rows = rows[_KEEP_GROUPS:], rows[:_KEEP_GROUPS]
        other = _other_row(portion, kind, tail_totals, total)
        rows = [*kept_rows, {**other, "row_key": "其他", "dimension_value": "其他", "row_type": "other"}]
    if kind == "additive" and total["delta"]:
        total["contribution_share"] = Fraction(1)
    table_id = table_id or "variance_" + uuid4().hex
    serialized, overall = _json_variance(rows, {**total, "row_key": "总体", "row_type": "total"}, kind)
    return {
        "variance_table_id": table_id, "table_id": table_id, "ok": True, "metric_id": metric_id,
        "unit": metric.get("unit"), "metric_name": metric.get("name") or metric_id,
        "time_field": f"{time_table}.{time_metadata['column']}",
        "time_label": time_metadata.get("business_name") or time_metadata["column"],
        "dimension_field": dimension_field, "dimension_label": dimension_label, "matched_rows": matched_rows, "kind": kind, **resolved, "rows": serialized,
        "total": overall,
        "group_count": len(groups), "sql": sql, "params": params,
        **({"non_additive_notice": _NON_ADDITIVE_NOTICE} if kind == "distinct_count" else {}),
        **({"aggregation_notice": distinct_other_notice} if distinct_other_notice else {}),
        **({"decomposition_notice": "某期总体分母为零，无法计算双效应。"} if ratio and total["delta"] is None else {}),
        **({"zero_weight_notice": "单个分组分母为零时，该组率不可用，双效应计算中采用零组率约定。"}
           if ratio and total["delta"] is not None and any(not (row["baseline_den"] and row["target_den"]) for row in rows) else {}),
    }


def _indexed_calls(calls):
    if isinstance(calls, Mapping):
        return calls.items()
    return ((call.get("tool_call_id") or call.get("call_id") or call.get("id"), call) for call in calls)


def _call_result(call):
    result = call.get("result") or call.get("response") or call.get("execution") or call
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            result = {}
    return result if isinstance(result, Mapping) else {}


def _call_sql(call, result):
    function = call.get("function") or {}
    args = call.get("arguments") or function.get("arguments") or call.get("params") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    tool = call.get("tool_name") or call.get("name") or call.get("tool") or function.get("name")
    sql = call.get("sql") or result.get("sql") or (args.get("sql") if isinstance(args, Mapping) else None)
    return tool, sql


def _source_row(source, key, *, dry_run):
    if not isinstance(key, (str, int)) or isinstance(key, bool):
        raise ValueError("行定位须使用执行结果提供的 row_key")
    rows = source.get("rows")
    if not isinstance(rows, (list, tuple, Mapping)):
        raise ValueError("来源未提供可读取的结果行")
    if dry_run and not re.fullmatch(r"0|[1-9][0-9]*", str(key)):
        candidates = rows.values() if isinstance(rows, Mapping) else rows
        matches = [row for row in candidates if row and (
            (isinstance(row, Mapping) and next(iter(row.values())) == key)
            or (isinstance(row, (list, tuple)) and row[0] == key)
        )]
        if len(matches) != 1:
            raise ValueError("引用的试跑行不存在或定位不唯一，请使用试跑结果的行号或唯一首列值")
        row = matches[0]
    elif isinstance(rows, Mapping):
        row = rows.get(key, rows.get(str(key)))
        if isinstance(row, Mapping):
            return row
        raise ValueError("引用的结果行不存在")
    elif dry_run:
        index = int(key)
        if index >= len(rows):
            raise ValueError("引用的试跑行超出返回范围")
        row = rows[index]
    else:
        possible = [row for row in rows if isinstance(row, Mapping) and row.get("row_key") == key]
        totals = source.get("total")
        if isinstance(totals, Mapping) and key in {"总体", "total", totals.get("row_key")}:
            possible.append(totals)
        if len(possible) == 1:
            return possible[0]
        if len(possible) > 1:
            raise ValueError("引用的结果行定位不唯一")
        raise ValueError("引用的结果行不存在")
    if isinstance(row, Mapping):
        return row
    columns = source.get("columns")
    if (not isinstance(row, (list, tuple)) or not isinstance(columns, (list, tuple)) or len(row) != len(columns)
            or len(set(columns)) != len(columns)):
        raise ValueError("试跑返回的列没有唯一名称，请为各列指定不同的别名")
    return dict(zip(columns, row))


def _citation_value(row, column, op, *, dry_run):
    if not isinstance(column, str) or column not in row:
        raise ValueError("引用的结果列不存在")
    if op == "value":
        if row[column] is None:
            raise ValueError("引用的统计数值为空")
        return _fraction(row[column])
    if op not in {"delta", "pct_change"}:
        if dry_run or column != op or row[column] is None:
            raise ValueError("该算法需要引用程序算表中的同名数值列")
        return _fraction(row[column])
    if op == "delta" and not dry_run and column == "delta":
        if row[column] is None:
            raise ValueError("引用的变化量为空")
        return _fraction(row[column])
    if column not in {"baseline_value", "target_value", "delta", "pct_change", "value"}:
        raise ValueError("变化算法必须绑定到同一行的两期数值或变化列")
    if row.get("baseline_value") is None or row.get("target_value") is None:
        raise ValueError("变化算法必须引用含 baseline_value 和 target_value 的同一结果行")
    baseline, target = _fraction(row["baseline_value"]), _fraction(row["target_value"])
    if op == "delta":
        return target - baseline
    if not baseline:
        raise ValueError("基准值为零，无法计算变化率")
    return (target - baseline) / baseline


def _render_number(value, operation, source, column):
    with localcontext() as context:
        context.prec = 25
        number = Decimal(value.numerator) / Decimal(value.denominator)
        unit = str(source.get("unit") or "").strip()
        suffix = ""
        if operation in {"pct_change", "contribution_share"}:
            number *= 100
            suffix = "%"
        elif unit in _RATIO_UNITS and operation == "value" and column in _RATIO_VALUE_COLUMNS:
            if source.get("kind") == "ratio_or_composite" or unit == "小数比例" or abs(number) <= 1:
                number *= 100
            suffix = "%"
        elif operation in {"rate_effect", "mix_effect"} and unit in _RATIO_UNITS:
            number *= 100
            suffix = " 个百分点"
        if number == number.to_integral():
            return format(number, ",.0f") + suffix
        magnitude = number.adjusted()
        if -8 <= magnitude <= 15:
            return format(number, f",.{max(4, 2 - magnitude)}f").rstrip("0").rstrip(".") + suffix
        return f"{number:.8g}" + suffix


def _render_transition(source, row, *, dry_run):
    before = _citation_value(row, "baseline_value", "value", dry_run=dry_run)
    after = _citation_value(row, "target_value", "value", dry_run=dry_run)
    label = row.get("stage_label") or source.get("metric_name")
    if row.get("row_type") != "total" and source.get("dimension_field"):
        label = f"{label} · {source['dimension_label']}「{row['row_key']}」"
    start = _render_number(before, "value", source, "baseline_value")
    end = _render_number(after, "value", source, "target_value")
    change = _render_number(after - before, "rate_effect", source, "delta")
    rate = _render_number((after - before) / before, "pct_change", source, "delta") if before else None
    return (f"{label + ' ' if label else ''}基期 {start} → 期末 {end}"
            f"（变化 {change}{f'，变化率 {rate}' if rate else ''}）")


def _named_stages(text, stages, catalog):
    """按出现位置列出文本提到的漏斗环节。环节标识和起止名称优先，其次才按下游指标名称识别。"""
    found = {}
    for stage in stages:
        left, right = re.escape(stage["from_label"]), re.escape(stage["to_label"])
        for match in re.finditer(left + r"\s*(?:→|到|至|转|->)\s*" + right + "|" + re.escape(stage["row_key"]), text):
            found.setdefault(match.start(), stage["row_key"])
    if not found:
        names = []
        for stage in stages:
            card = catalog.get_metric(stage["to_metric_id"]) or {}
            names.extend((len(label), text.index(label), stage["row_key"])
                         for label in (stage["to_label"], *(card.get("aliases") or ())) if label and label in text)
        longest = max(names, default=(0,))[0]
        found = {position: key for length, position, key in names if length == longest}
    return [found[position] for position in sorted(found)]


def _conflicting_funnel_claim(text, table, catalog):
    """判断文本是否把其他环节说成最大拖累。判断语没有带环节名称时，取其后最先提到的环节，没有再向前找。"""
    stages = table["rows"]
    top = table["top_drag_stage"]
    clauses = re.split(r"[\n。；;!?！？、，,]", text)
    for index, clause in enumerate(clauses):
        marker = _MAIN_DRAG.search(clause)
        if not marker or re.search(r"(?:并非|不是|不构成|未发现|没有|无明显)(?:是|为|各环节的)?\s*$", clause[:marker.start()]):
            continue
        named = _named_stages(clause, stages, catalog)
        subject = re.sub(r"[\s*#：:「」“”（）()]|本次|整体|漏斗|程序|确认|定位|环节|阶段|[是为的在]", "",
                         clause[:marker.start()] + clause[marker.end():])
        if not named and not subject:
            named = (_named_stages("，".join(clauses[index + 1:]), stages, catalog)
                     or _named_stages("，".join(clauses[:index]), stages, catalog))[:1]
        if named and (top is None or set(named) != {top["row_key"]}):
            return True
    return False


_CALENDAR = re.compile(
    r"(?<![A-Za-z0-9.-])(?P<iso_year>\d{4})[-/](?P<iso_month>\d{1,2})"
    r"(?:[-/](?P<iso_day>\d{1,2}))?(?![\d./%-])"
    r"|(?<![A-Za-z0-9])(?P<quarter_year>\d{4})-?[Qq][1-4](?![\d.%])"
    r"|(?<![\d.,])(?P<year>\d{4})年(?:[上下]半年|(?:第?[一二三四1-4])季度|"
    r"(?P<month>\d{1,2})月(?:(?P<day>\d{1,2})[日号])?)?"
)
_SHORT_CALENDAR = re.compile(
    r"(?<![\d.,%])(?P<months>(?:1[0-2]|0?[1-9])(?:(?:月?[、至到])(?:1[0-2]|0?[1-9]))*)月"
    r"(?![\d日号])|第?(?P<quarter>[一二三四1-4])季度"
)
_DURATION_CONTEXT = re.compile(
    r"(?:增加|减少|延长|缩短|耗时|时长|长达|超过|相差|不足|增长|下降|上升|降低|少|多)"
    r"(?:了|约|近|将近|多达|超过|为)*[\s：:]*$"
)
_LIST_MARKER = re.compile(r"(?m)^\s*(?:\(\d+\)|\d+[、.](?!\s*\d)|[①-⑳])\s*")


def _calendar_periods(periods):
    for period in periods:
        if isinstance(period, Mapping):
            try:
                yield date.fromisoformat(period["start"]), date.fromisoformat(period["end_exclusive"])
            except (TypeError, ValueError, KeyError):
                continue


def _has_unbound_number(text, *, allowed_literals=(), periods=()):
    normalized = normalize("NFKC", _LIST_MARKER.sub("", _REF.sub("", text)))
    bounds = tuple(_calendar_periods(periods))

    def calendar_date(match):
        if _DURATION_CONTEXT.search(normalized[:match.start()]):
            return match[0]
        try:
            date(int(match["iso_year"] or match["quarter_year"] or match["year"]),
                 int(match["iso_month"] or match["month"] or 1), int(match["iso_day"] or match["day"] or 1))
        except ValueError:
            return match[0]
        return ""

    def calendar_alias(match):
        if _DURATION_CONTEXT.search(normalized[:match.start()]):
            return match[0]
        if quarter := match["quarter"]:
            month = ("一二三四".index(quarter) if quarter in "一二三四" else int(quarter) - 1) * 3 + 1
            return "" if any(start.month == month and start.day == 1 and end == _month_shift(start, 3)
                             for start, end in bounds) else match[0]
        numbers = [int(value) for value in re.findall(r"\d+", match["months"])]
        if len(numbers) == 2 and re.search(r"[至到]", match["months"]):
            start_month, end_month = numbers
            numbers = (range(start_month, end_month + 1) if start_month <= end_month
                       else [*range(start_month, 13), *range(1, end_month + 1)])
        months = {_month_shift(start, offset).month for start, end in bounds for offset in range(12)
                  if _month_shift(start, offset) < end}
        return "" if set(numbers) <= months else match[0]

    normalized = _CALENDAR.sub(calendar_date, normalized)
    normalized = _SHORT_CALENDAR.sub(calendar_alias, normalized)
    if _SHORT_CALENDAR.search(normalized):
        return True

    def mask_prose_reference(match):
        phrase = match[0]
        number = _HAN_NUMBER.search(phrase)
        start, end = match.start() + number.start(), match.start() + number.end()
        if (_QUANTITY_CONTEXT.search(normalized[:start]) or _STATISTICAL_UNIT.match(normalized, end)
                or _STATISTICAL_UNIT.match(normalized, match.end())
                or _HAN_NUMBER.match(normalized, end)):
            return phrase
        return phrase[:number.start()] + " " + phrase[number.end():]

    normalized = _PROSE_REFERENCE.sub(mask_prose_reference, normalized)
    literals = set()
    for literal in allowed_literals:
        if not isinstance(literal, str) or not literal.strip():
            continue
        literal = normalize("NFKC", literal).strip()
        if literal.isnumeric() or re.fullmatch(
            r"[+-]?[\d.,]+\s*(?:[万亿千百]\s*)?(?:个百分点|百分比|[%倍次户人笔元件条份个组天日月年])?", literal
        ) or _SHORT_CALENDAR.fullmatch(literal) or _CALENDAR.fullmatch(literal):
            continue
        literals.add(literal)
    for literal in sorted(literals, key=len, reverse=True):
        left = r"(?<![A-Za-z0-9])" if literal[0].isascii() and literal[0].isalnum() else ""
        right = r"(?![A-Za-z0-9])" if literal[-1].isascii() else ""
        normalized = re.sub(left + re.escape(literal) + right, "", normalized)
    normalized = re.sub(r"百分比|百分数|十分(?=明显|有限|困难|重要)", "", normalized)
    for phrase in ("单一", "唯一", "统一", "一致", "一起", "一并", "一般", "一直", "进一步",
                   "两项", "三项", "两者", "三者", "两期"):
        normalized = normalized.replace(phrase, "")
    if any(character.isnumeric() for character in normalized if not _HAN_NUMBER.fullmatch(character)):
        return True
    for match in _HAN_NUMBER.finditer(normalized):
        before, after = normalized[:match.start()], normalized[match.end():]
        if (_QUANTITY_CONTEXT.search(before) or _NUMBER_UNIT.match(after)
                or len(match[0]) > 1 and ("点" in match[0] or not after or after[0] in "，。；、,.!?！？）)")):
            return True
    return False


def _has_unqualified_causality(text, literals=()):
    """只拦把数据以外的事件写成成因的说法。指标、分组和环节自身的变化属于数据内部观察。"""
    normalized = normalize("NFKC", _REF.sub("若干", text))
    for literal in sorted((item for item in literals if isinstance(item, str) and len(item) > 2), key=len, reverse=True):
        if literal in normalized and (_EXTERNAL.search(literal) or _INCIDENT.search(literal)):
            normalized = normalized.replace(literal, "该分组")
    # 括号常用来列举待核实的例子，是否成立由括号外的整句决定。
    outside = re.sub(r"\([^()]*\)", "", normalized)
    inside = "\n".join(part for part in re.findall(r"\(([^()]*)\)", normalized) if _CAUSE.search(part))
    previous = ""
    for clause in re.split(r"[\n。；;!?！？，,]|(?:但是|然而|但|不过|因此|所以|由此可见)", outside + "\n" + inside):
        clause = clause.strip(" \t-*#")
        context, previous = previous, clause
        if _QUALIFIER.match(clause) or _UNCERTAIN_CAUSE.search(clause) or _PENDING.search(clause) or re.search(
            r"\bnot\s+(?:established|proven)\b", clause, re.I
        ):
            previous = ""
            continue
        outside_event = [match for pattern in (_EXTERNAL, _INCIDENT) for match in pattern.finditer(clause)]
        if any(_QUALIFIER.match(clause[match.end():]) for match in outside_event):
            continue
        if not _CAUSE.search(clause):
            continue
        causes = []
        last = 0
        for marker in _CAUSE_LINK.finditer(clause):
            if marker["after"]:
                following = _CAUSE_LINK.search(clause, marker.end())
                causes.append(clause[marker.end():following.start() if following else len(clause)])
            else:
                causes.append(clause[last:marker.start()] or context)
            last = marker.end()
        for cause in causes or [clause]:
            if (_EXTERNAL.search(cause) or _INCIDENT.search(cause)) and not _MEASURED_CHANGE.search(cause):
                return True
    return False


def render_and_verify_attribution_report(report_draft, executed_tables_by_id, executed_sql_calls, catalog, *,
                                         scope: str | None = None, allowed_literals=(), periods=(),
                                         funnel_conversion_table=None) -> dict:
    """核对执行证据和报告模板，并区分程序算表与仅通过安全检查的试跑。"""
    issues = []

    def issue(code, guidance):
        pair = {"code": code, "message": guidance}
        if pair not in issues:
            issues.append(pair)

    if not isinstance(report_draft, Mapping):
        issue("V-ATTR-2", "请提交含有结论模板与结构化引用的归因报告。")
        return {"ok": False, "issues": issues, "instructions": [item["message"] for item in issues], "report": None}
    verified_sources = {}
    executed_ids = set()
    source_conflicts = set()

    def check_sql(sql):
        try:
            if not _catalog_sql(catalog, sql, scope=scope):
                raise ValueError("归因证据须读取已登记的数据来源")
        except (ValueError, SQLExecutionError, SqlglotError) as error:
            issue("V-ATTR-1", f"执行证据未通过安全检查。请使用目录登记的现行可访问字段重跑查询。{error}")
            return False
        return True

    for identifier, table in (executed_tables_by_id or {}).items():
        if not isinstance(table, Mapping):
            continue
        sql = table.get("sql")
        safe = check_sql(sql) if sql is not None else False
        for evidence in table.get("evidence_queries") or ():
            sub_safe = check_sql(evidence.get("sql"))
            safe = safe and sub_safe
        if sql is None and table.get("ok", True) is True:
            issue("V-ATTR-1", "归因算表缺少可核对的执行 SQL，请重新生成归因算表。")
        if identifier:
            executed_ids.add(identifier)
        if identifier and safe and table.get("ok", True) is True:
            verified_sources[identifier] = (table, False)

    for identifier, call in _indexed_calls(executed_sql_calls or ()):
        result = _call_result(call)
        tool, sql = _call_sql(call, result)
        safe = check_sql(sql) if sql is not None else False
        if not sql and result.get("ok") is True and tool == "dry_run_sql":
            issue("V-ATTR-1", "试跑证据缺少实际执行 SQL，请使用带 SQL 的试跑记录。")
        if identifier:
            if identifier in verified_sources or identifier in executed_ids:
                source_conflicts.add(identifier)
            executed_ids.add(identifier)
            if tool == "dry_run_sql" and result.get("ok") is True and safe:
                verified_sources[identifier] = (result, True)

    funnel = funnel_conversion_table
    if funnel and all(identifier in verified_sources and not verified_sources[identifier][1]
                      for identifier in funnel["source_ids"]):
        verified_sources[FUNNEL_TABLE_ID] = (funnel, False)
    else:
        funnel = None

    catalog.reload_if_changed()
    literals = set(allowed_literals)
    literals.update(metric.get("name") for metric in _metric_index(catalog, scope).values())
    for table in catalog.list_tables(scope):
        for name, field in table["fields"].items():
            literals.update((name, field.get("business_name")))
            literals.update(entry.get("label") for entry in
                            catalog._data["values"]["enums"].get(f"{table['table']}.{name}", {}).values())
    for source, dry_run in verified_sources.values():
        if not dry_run:
            literals.update(row.get("row_key") for row in source.get("rows", ()) if isinstance(row, Mapping))
    if not periods:
        periods = next(((source.get("target_period"), source.get("baseline_period"))
                        for source, dry_run in verified_sources.values() if not dry_run
                        and source.get("target_period") and source.get("baseline_period")), ())
    report = deepcopy(dict(report_draft))
    if funnel:
        top = funnel["top_drag_stage"]
        top_key = top["row_key"] if top else None
        drag_message = (f"程序算表的最大拖累环节为「{top['stage_label']}」，请按该环节重写归因结论。"
                        if top else "程序算表中没有拖累环节，请移除主要拖累的判断。")
        if report.get("top_drag_stage") not in {None, top_key, top and top["stage_label"]}:
            issue("V-ATTR-2", drag_message)
    if "summary_template" in report:
        report["summary"] = report.pop("summary_template")
    limitations = report.get("limitations") or report.get("data_boundary")
    if (not isinstance(limitations, str) or not limitations.strip() or not _LIMITATION.search(limitations)):
        issue("V-ATTR-3", "请补充明确的数据边界说明，交代当前数据能够支持的结论及无法证实的外部原因。")
    evidence_ids = report.get("evidence_call_ids")
    if evidence_ids is not None and (
        not isinstance(evidence_ids, list) or any(
            not isinstance(identifier, str) or identifier in source_conflicts or identifier not in verified_sources
            for identifier in evidence_ids
        )
    ):
        issue("V-ATTR-2", "证据列表含不存在、冲突或执行失败的记录，请使用本次核实的算表或试跑编号。")

    global_refs = report.get("citations") or []
    findings = report.get("key_findings")
    if report.get("key_findings") and report.get("findings"):
        issue("V-ATTR-2", "请仅提交一份归因发现列表，避免两份结论分别引用不同证据。")
    if not isinstance(findings, list) or not findings:
        issue("V-ATTR-2", "请在 key_findings 中至少提交一条使用有效引用令牌的发现。")
        findings = []
    rendered_citations = {}
    seen_refs = set()

    def read_refs(specifications, inherited=None):
        refs = dict(inherited or {})
        if not isinstance(specifications, list):
            issue("V-ATTR-2", "请使用列表提交结构化引用。")
            return refs
        for citation in specifications:
            if isinstance(citation, str) and inherited is not None:
                if citation not in inherited:
                    issue("V-ATTR-2", f"引用「{citation}」未在顶层定义或核对失败，请补齐顶层引用。")
                continue
            if not isinstance(citation, Mapping):
                issue("V-ATTR-2", "每条引用均须填写引用编号、来源、行、列及算法。")
                continue
            reference = citation.get("ref_id")
            if (not isinstance(reference, str) or not _REF.fullmatch("{{ref:" + reference + "}}")
                    or reference in seen_refs):
                issue("V-ATTR-2", "引用编号缺失、格式错误或重复，请为每个引用分配唯一编号。")
                continue
            seen_refs.add(reference)
            source_id, operation = citation.get("source_id"), citation.get("op")
            try:
                if not isinstance(source_id, str) or source_id in source_conflicts or source_id not in verified_sources:
                    raise ValueError("来源不存在、重复、执行失败或未通过安全核查")
                if not isinstance(operation, str) or operation not in _OPS:
                    raise ValueError("算法未登记")
                source, dry_run = verified_sources[source_id]
                row = _source_row(source, citation.get("row_key"), dry_run=dry_run)
                column = citation.get("column")
                if operation == "transition":
                    if column not in {"baseline_value", "target_value", "delta"}:
                        raise ValueError("结构化变化引用须使用两期数值列或变化列")
                    refs[reference] = _render_transition(source, row, dry_run=dry_run)
                else:
                    value = _citation_value(row, column, operation, dry_run=dry_run)
                    refs[reference] = _render_number(value, operation, source, column)
                rendered_citations[reference] = {
                    key: citation[key] for key in ("ref_id", "source_id", "row_key", "column", "op")
                }
                rendered_citations[reference]["formatted_value"] = refs[reference]
            except (ValueError, TypeError, OverflowError) as error:
                issue("V-ATTR-2", f"引用「{reference}」无效（{error}），请按本次执行证据更正行、列和算法。")
        return refs

    global_values = read_refs(global_refs)
    used_refs = set()

    def replace_token(match, refs):
        reference = match[1]
        if reference not in refs:
            issue("V-ATTR-2", f"令牌「{reference}」没有有效引用，请补齐 citations 中的来源、行、列和算法。")
            return match[0]
        used_refs.add(reference)
        value = refs[reference]
        citation = rendered_citations[reference]
        operation, column = citation["op"], citation["column"]
        if operation == "value" and column in {"baseline_value", "target_value"} and (
            _DELTA_PREFIX.search(match.string[:match.start()]) or _DELTA_SUFFIX.search(match.string[match.end():])
        ):
            issue("V-ATTR-2", f"基期值或期末值不能作为变化量或变化率（引用「{reference}」），请改用 transition、delta 或 pct_change 引用。")
        if operation == "transition":
            return value
        return value if value.endswith(("%", "个百分点")) else value + (match[2] or "")

    def name_stages(text):
        """环节标识只供引用定位，正文统一显示环节名称。"""
        for stage in funnel["rows"] if funnel and isinstance(text, str) else ():
            key, label = re.escape(stage["row_key"]), re.escape(stage["stage_label"])
            text = re.sub(rf"(?<![A-Za-z0-9_])(?:{key}\s*[（(:：]?\s*{label}[)）]?|{label}\s*[（(]\s*{key}\s*[)）]|{key})"
                          r"(?![A-Za-z0-9_])", lambda _: stage["stage_label"], text)
        return text

    def mark_stages(text):
        """引用漏斗算表时附上所引环节，核对拖累结论时按真实证据判断。"""
        def mark(match):
            citation = rendered_citations.get(match[1], {})
            return _STAGE_MARK.format(citation["row_key"]) if citation.get("source_id") == FUNNEL_TABLE_ID else match[0]

        return _REF.sub(mark, text)

    def render_text(text, refs):
        if not isinstance(text, str):
            issue("V-ATTR-2", "结论须使用文本模板，统计数字须以引用令牌表达。")
            return text
        text = name_stages(text)

        def quoted(problem):
            """指出具体句子，重写时不必猜是哪一处。"""
            sentence = next((part for part in re.split(r"(?<=[。；！？\n])", text) if problem(part)), text).strip()
            return f"「{sentence if len(sentence) <= 60 else sentence[:60] + '…'}」"

        def unbound(part):
            return _has_unbound_number(part, allowed_literals=literals, periods=periods) or "{{ref:" in _REF.sub("", part)

        def outside_cause(part):
            return _has_unqualified_causality(part, literals)

        if unbound(text):
            issue("V-ATTR-2", f"结论含未绑定的数字或无效令牌，见{quoted(unbound)}。请将统计数字改为 {{{{ref:引用编号}}}} 并提交证据。")
        if outside_cause(text):
            issue("V-ATTR-3", f"结论把未经数据证实的外部原因当作事实，见{quoted(outside_cause)}。请明确标注待核实。")
        rendered = _REF_WITH_PERCENT.sub(lambda match: replace_token(match, refs), text)
        if funnel and _conflicting_funnel_claim(mark_stages(text), funnel, catalog):
            issue("V-ATTR-2", drag_message)
        return rendered

    for key in ("title", "label", "answer_text", "summary_markdown", "summary", "conclusion",
                "contribution_summary", "limitations", "data_boundary"):
        if key in report:
            report[key] = render_text(report[key], global_values)
    for index, finding in enumerate(findings):
        if not isinstance(finding, dict) or not (finding.get("conclusion") or finding.get("contribution_summary")):
            issue("V-ATTR-2", "每条发现须提供结论或贡献说明的文本模板。")
            continue
        if finding.get("metrics_cited"):
            issue("V-ATTR-2", "请以 citations 和令牌提交数字引用，移除手填的指标数值。")
        local_values = read_refs(finding.get("citations") or [], global_values)
        if not any(reference in local_values for key in ("conclusion", "contribution_summary")
                   if isinstance(finding.get(key), str) for reference in _REF.findall(finding[key])):
            issue("V-ATTR-2", f"第 {index + 1} 条发现的结论或贡献说明至少须使用一个本次证据的有效引用令牌。")
        finding_refs = {}
        # 标题和正文分开书写时仍是同一条结论，须合在一起判断它把哪个环节说成最大拖累。
        merged = "\n".join(mark_stages(name_stages(finding[key])) for key in (
            "title", "label", "conclusion", "contribution_summary") if isinstance(finding.get(key), str))
        for key in ("title", "label", "conclusion", "contribution_summary", "limitations"):
            if key in finding:
                if isinstance(finding[key], str):
                    finding_refs.update(dict.fromkeys(_REF.findall(finding[key])))
                finding[key] = render_text(finding[key], local_values)
        if funnel and _conflicting_funnel_claim(merged, funnel, catalog):
            issue("V-ATTR-2", drag_message)
        finding["citations"] = [rendered_citations[ref] for ref in finding_refs if ref in rendered_citations]
        if any(reference not in used_refs for reference in local_values.keys() - global_values.keys()):
            issue("V-ATTR-2", f"第 {index + 1} 条发现含未用于结论的引用，请补齐令牌或移除该引用。")
    if any(reference not in used_refs for reference in global_values):
        issue("V-ATTR-2", "报告含未用于结论的引用，请补齐令牌或移除该引用。")
    if not findings and not any(report.get(key) for key in ("answer_text", "conclusion", "summary_markdown", "summary")):
        issue("V-ATTR-2", "归因报告缺少结论模板。")
    report["citations"] = [rendered_citations[ref] for ref in global_values]
    evidence = {citation["source_id"] for citation in rendered_citations.values()}
    if isinstance(evidence_ids, list):
        evidence.update(identifier for identifier in evidence_ids if isinstance(identifier, str))
    report["unverified_evidence_ids"] = sorted(identifier for identifier in evidence
                                               if identifier in verified_sources and verified_sources[identifier][1])
    report["verification_badge"] = PARTIAL_EVIDENCE_BADGE if report["unverified_evidence_ids"] else "已核实"
    return {
        "ok": not issues, "issues": issues, "instructions": [item["message"] for item in issues],
        "report": None if issues else report, "rendered_citations": {} if issues else rendered_citations,
    }
