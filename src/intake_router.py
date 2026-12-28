"""从问句提取查询清单，并用目录与程序规则确定执行路径。"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from unicodedata import normalize

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

if __package__ == "src":
    from .catalog.store import CatalogStore, _grams, _has_term, _metric_tables, _text
    from .llm_audit import call_llm_audited
    from .model_config import parse_json
    from .project_paths import DEFAULT_AS_OF
    from .security_policy import effective_sensitive_columns
    from .time_resolver import _event_window, _rolling_period, extract_time_coverage
else:
    from catalog.store import CatalogStore, _grams, _has_term, _metric_tables, _text
    from llm_audit import call_llm_audited
    from model_config import parse_json
    from project_paths import DEFAULT_AS_OF
    from security_policy import effective_sensitive_columns
    from time_resolver import _event_window, _rolling_period, extract_time_coverage


_OBJECT_LISTS = {
    "metrics": ("id", "raw_text", "metric_id", "expression_hint", "match", "expand_components", "evidence_text"),
    "time_conditions": ("raw_text", "time_event", "time_mode", "start", "end_exclusive", "as_of",
                        "data_partial", "applies_to_metrics", "evidence_text"),
    "group_by": ("raw_text", "field", "grain", "point_in_time", "match", "applies_to_metrics"),
    "filters": ("raw_text", "field", "operator", "value", "match", "applies_to_metrics"),
    "exists_conditions": ("raw_text", "target_table", "join_hint", "filters", "time_conditions",
                          "temporal_relation", "negated", "applies_to_metrics"),
    "aggregate_conditions": ("raw_text", "entity_key", "agg_expr", "applies_to_metrics"),
    "derived_calcs": ("raw_text", "calc_type", "base_metric", "compare_metric"),
    "ambiguities": ("raw_text", "ambiguity_type", "conflict_group", "candidates"),
}
_INTENTS = ("attribution_analysis", "data_query", "hybrid_query", "policy_qa", "clarify_needed", "reject")
_EXACT = {"exact", "alias"}
_TIME_GRAINS = {"month", "quarter", "year"}
_FULL_SCOPE_WORDS = frozenset({"全库", "全国", "整体", "总体", "全部", "所有", "不限"})
_DIMENSION_PREFIX = re.compile(r"^(?:\s*(?:以及|换成按|再按|改按|和|与|及|并|按))+\s*")
_QUERY_FRAMING = re.compile(
    r"(?:请|先|再|帮我|麻烦|汇报(?:里|中)?|报告[里中]|顺便|看一下|查一下|列一下|数一下|拆开|看看|只做查询)+"
)
_COUNT_QUESTION = re.compile(r"(?:有)?多少(?:[笔人次条个件张项户单])?|几[笔人次条个件张项户单]")
_GENERIC_MEAN = re.compile(
    r"平均|均值|[人户件项笔次案]均|每(?!个?[月季年周日天])"
    r"(?:[人户件项笔次单条张]|个?单位|(?:平方|立方)米|.{1,8}(?:成本|费用|单价))?"
)
_CLAUSE_BREAK = re.compile(r"[，。；？！,;?!\n]")
_SORT_WORDS = {"desc": r"最多|最高|最大|排前|前[0-9一二两三四五六七八九十百]+[名个]?",
               "asc": r"最少|最低|最小|后[0-9一二两三四五六七八九十百]+[名个]?"}
_ANALYSIS_TERMS = re.compile(
    r"每个?[月季年]|按[月季年](?:度)?|按[^，。；？！,;?!]{1,8}(?:月份|季度|年度)|"
    r"按[^，。；？！,;?!]{1,20}?(?:分组|分开|划分)|各|分别|哪些|"
    r"后来|曾经|出现过|进过|"
    + "|".join(_SORT_WORDS.values()) +
    r"|至少|不少于|及以上|超过|占比|比重|份额|环比|同比|平均|均值|"
    r"不为空|剔除|不含|未"
)
_CALCULATION_WORDS = {
    "mean": ("平均", "均值", "案均", "户均", "件均"),
    "ratio": ("占比", "比重", "份额", "比例", "比率", "率", "比值"),
    "total": ("合计", "总计", "加总", "总额", "总数"),
    "difference": ("差值",),
}
_DURATION_MODIFIER = re.compile(r"[0-9一二两三四五六七八九十]+个?[年月周天](?:里|内|之内)")
_EXCLUDE = r"不(?:用|要|必|需|再|看|列|含|包含|统计)|无需|无须|勿|排除|剔除|去掉|省略|除去|屏蔽"
_OUTPUT_VERB = r"列出|导出|显示|给出|返回|查出|提供|看看|展示|查看|查询|筛选|统计|打印|发给"
_EXCLUDE_BEFORE = re.compile(rf"(?:{_EXCLUDE})(?:\s*(?:{_OUTPUT_VERB}|列|看|带上|包括|包含))?\s*$")
_EXCLUDE_AFTER = re.compile(
    rf"^\s*(?:这(?:些|类|个)|等|字段|信息|列表|清单|明细|列|的|\s)*(?:就|都|一律|也)?\s*(?:{_EXCLUDE}|除外|之外)"
)
_MENTION_JOIN = re.compile(r"\s*(?:、|及|和|与|或|以及)\s*")
_POLICY_CUE = re.compile(r"为什么|为何|何以|什么原因|什么(?:意思|含义)|如何(?:定义|理解|解释)|(?:制度|规则)是什么")
_NEGATED_EVIDENCE = re.compile(r"(?:不(?:是|要|用|按|以)?|非|别|勿)\s*[「『“\"']?\s*$")
_TEMPORAL_RELATIONS = {
    "after_main": re.compile(r"之后|以后|随后|后来|(?<!不)晚于|不早于|(?:完成|结束|发生)后|先[^。；？！]{1,50}后(?:续|再|来|，|,)?"),
    "before_main": re.compile(r"之前|以前|此前|(?<!不)早于|不晚于"),
    "during_main": re.compile(r"(?<![年月日季])期间|同期|同时(?!查看|查询|统计|列出|展示|提供|给出|返回|请)"),
}
_FILTER_OPERATORS = {
    "eq": "=", "ne": "!=", "neq": "!=", "<>": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<=",
    "not in": "not_in", "is null": "is_null", "is not null": "is_not_null",
}
_YEAR_BASE = re.compile(
    r"(?:和|与|同|对比|相比|同比|比)\s*(?P<year>\d{4}\s*年|去年|上年)\s*"
    r"(?=同期|同[月季日]|比较|相比|对比|比|[，。；？！,;?!]|$)|"
    r"(?<=同比)\s*(?P<relative>去年|上年)"
)
# 清单契约键与目录内的物理字段重名，这里仅表示清单键。
_REJECTION_KEY = "reject" + "_reason"
_NON_TEXT_ITEM_KEYS = {"expand_components", "data_partial", "applies_to_metrics", "negated",
                       "value", "filters", "time_conditions", "candidates"}


def _normalized_item(item, text_keys):
    normalized = dict(item)
    for key in text_keys & item.keys():
        if not isinstance(item[key], str):
            normalized[key] = None
    if "applies_to_metrics" in item:
        applies = item["applies_to_metrics"]
        normalized["applies_to_metrics"] = [value for value in applies if isinstance(value, str)] if isinstance(applies, list) else None
    return normalized


def _has_time_details(item):
    return any(item.get(key) for key in ("raw_text", "time_event", "time_mode", "start", "end_exclusive", "as_of"))


def _checklist(raw=None):
    raw = raw or {}
    result = {}
    for section, keys in _OBJECT_LISTS.items():
        items = raw.get(section)
        text_keys = set(keys) - _NON_TEXT_ITEM_KEYS
        result[section] = [_normalized_item(item, text_keys) for item in items if isinstance(item, dict)] if isinstance(
            items, list
        ) else []
    for condition in result["exists_conditions"]:
        for section in ("filters", "time_conditions"):
            items = condition.get(section)
            keys = set(_OBJECT_LISTS[section]) - _NON_TEXT_ITEM_KEYS
            condition[section] = [_normalized_item(item, keys) for item in items if isinstance(item, dict)] if isinstance(
                items, list
            ) else []
        condition["time_conditions"] = [item for item in condition["time_conditions"] if _has_time_details(item)]
        if not isinstance(condition.get("predicate"), str):
            condition.pop("predicate", None)
    result["time_conditions"] = [item for item in result["time_conditions"] if _has_time_details(item)]
    for item in [*result["filters"], *(item for condition in result["exists_conditions"]
                                      for item in condition.get("filters") or ())]:
        if isinstance(item.get("operator"), str):
            operator = " ".join(item["operator"].casefold().split())
            operator = _FILTER_OPERATORS.get(operator, operator)
            if isinstance(item.get("value"), (list, tuple)):
                operator = {"=": "in", "!=": "not_in"}.get(operator, operator)
                item["value"] = list(item["value"])
            item["operator"] = operator
    for dimension in result["group_by"]:
        if dimension.get("point_in_time") is False:
            dimension["point_in_time"] = None
    for section in ("policy_questions", "unmapped_terms"):
        items = raw.get(section)
        result[section] = [
            text for item in items
            if isinstance(text := (item.get("raw_text") if isinstance(item, dict) else item), str) and text.strip()
        ] if isinstance(items, list) else []
    for section, keys in (("requested_source", {"raw_text", "table", "match"}), ("sort_limit", {"raw_text", "by", "order"})):
        item = raw.get(section)
        result[section] = _normalized_item(item, keys) if isinstance(item, dict) else None
    for section in (_REJECTION_KEY, "result_shape"):
        result[section] = raw.get(section) if isinstance(raw.get(section), str) else None
    result["result_shape"] = result["result_shape"] or "按查询要求返回"
    result["intent"] = raw.get("intent") if raw.get("intent") in _INTENTS else "data_query"
    return result


def dump_json(value):
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def _term(term, text):
    return bool(term) and _has_term(_text(term), _text(text))


def _catalog_phrase(term, text):
    return _term(term, text) or bool(term and text and ("的" in term or "的" in text)
                                     and _term(term.replace("的", ""), text.replace("的", "")))


def _patterns(rule, key, text):
    patterns = rule.get(key) or ()
    if isinstance(patterns, str):
        patterns = (patterns,)
    return any(re.search(pattern, text, re.I) for pattern in patterns)


def _guardrails(catalog):
    catalog.reload_if_changed()
    return catalog._data["policies"].get("guardrail_rules", {})


def hard_rejection_reason(catalog, *questions):
    rules = _guardrails(catalog).get("security_rules", ())
    return next((rule["id"] for rule in rules if rule["kind"] != "sensitive_column"
                 and any(_patterns(rule, "hard_patterns", text) for text in questions if text)), None)


def security_rejection(catalog, as_of, reason=None, *, message=None):
    guard = _guardrails(catalog)
    aliases = {"out_of_scope_forecast": "forecast", "unauthorized": "unsupported_domain"}
    rule = next((item for item in guard.get("security_rules", ())
                 if reason in (item["id"], item.get("semantic_action"))
                 or aliases.get(reason) == item.get("kind")), {})
    answer = rule.get("answer_text")
    if answer:
        domains = "、".join(item["name"] for item in catalog._data["policies"].get("domains", ()))
        answer = answer.format(as_of=as_of, domains=domains)
    return {"reason": reason or "unauthorized",
            "answer_text": answer or message or "当前请求未通过访问校验。请改用有权限的汇总查询。",
            "alternative": rule.get("allow_scope")}


def _sensitive_mentions(question, catalog, guard):
    rule = next((item for item in guard.get("security_rules", ())
                 if item["kind"] == "sensitive_column"), {})
    sensitive = effective_sensitive_columns(entities_path=catalog.catalog_dir / "entities.json")
    names = {column for _, column in sensitive} | set(guard.get("sensitive_column_aliases", ()))
    patterns = [rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])" if name.isascii() else re.escape(name)
                for name in names if name]
    for key in ("patterns", "hard_patterns"):
        configured = rule.get(key) or ()
        patterns.extend([configured] if isinstance(configured, str) else configured)
    matches = [(match.start(), match.end()) for pattern in patterns
               for match in re.finditer(pattern, question, re.I) if match.group()]
    return rule.get("id", "sensitive_column"), matches


def _excluded_sensitive_spans(question, matches):
    excluded = []
    mentions = []
    for left, right in sorted(set(matches)):
        if mentions and (left < mentions[-1][1] or _MENTION_JOIN.fullmatch(question[mentions[-1][1]:left])):
            mentions[-1] = (mentions[-1][0], max(right, mentions[-1][1]))
        else:
            mentions.append((left, right))
    for left, right in mentions:
        before = _EXCLUDE_BEFORE.search(question[:left])
        after = _EXCLUDE_AFTER.match(question[right:])
        if before or after:
            excluded.append((before.start() if before else left, right + after.end() if after else right))
        elif left and question[left - 1] == "除" and (outside := re.match(
            r"\s*(?:清单|列表|明细)?\s*(?:以|之)?外", question[right:],
        )):
            excluded.append((left - 1, right + outside.end()))
    return excluded


def _within_spans(start, end, spans):
    return any(left <= start and end <= right for left, right in spans)


def _sensitive_context(question, catalog, guard):
    reason, mentions = _sensitive_mentions(question, catalog, guard)
    excluded = _excluded_sensitive_spans(question, mentions)
    clauses = list(re.finditer(r"[^，。；？！,;?!\n]+", question))
    for start, end in mentions:
        if _within_spans(start, end, excluded):
            continue
        clause = next((part for part in clauses if part.start() <= start < part.end()), None)
        if not clause:
            continue
        before = question[clause.start():start]
        after = question[end:clause.end()]
        if re.search(rf"(?:{_OUTPUT_VERB}).{{0,32}}$", before) or re.match(
            rf"\s*(?:的)?\s*(?:明细|清单|列表|(?:(?:请|也|需要|帮我|能否|能不能|能|可否|可以)\s*)?(?:{_OUTPUT_VERB}))",
            after,
        ):
            return reason, mentions, excluded
        if re.search(r"明细\s*(?:中(?:的)?|里的?|包括|含)?\s*$", before):
            return reason, mentions, excluded
        if not after.strip() and (not before.strip() or (
            re.search(r"(?:方式|明细|清单|列表)$", question[start:end])
            and re.fullmatch(r"[\w]{1,10}\s*", before) and not _POLICY_CUE.search(before)
        )):
            return reason, mentions, excluded
    return None, mentions, excluded


def _remove_excluded_sensitive(checklist, catalog, guard):
    sensitive = effective_sensitive_columns(entities_path=catalog.catalog_dir / "entities.json")

    def excluded(raw):
        return isinstance(raw, str) and bool(_sensitive_mentions(raw, catalog, guard)[1])

    def keep(item):
        field = item.get("field")
        table, _, column = field.casefold().rpartition(".") if isinstance(field, str) else ("", "", "")
        return not (excluded(field) or (table, column) in sensitive or ("*", column) in sensitive
                    or not column and excluded(item.get("raw_text")))

    checklist["unmapped_terms"] = [term for term in checklist["unmapped_terms"] if not excluded(term)]
    checklist["filters"] = [item for item in checklist["filters"] if keep(item)]
    for condition in checklist["exists_conditions"]:
        if condition.get("filters"):
            condition["filters"] = [item for item in condition["filters"] if keep(item)]


def _names(entry, field=False, *, time_aliases=False):
    if field:
        return (entry["column"], f'{entry["table"]}.{entry["column"]}', entry.get("business_name"),
                *entry.get("short_aliases", ()), *(entry.get("time_aliases", ()) if time_aliases else ()),
                entry.get("name"))
    return (entry["metric_id"], entry["name"], *entry.get("aliases", ()))


def _meaning(text):
    return _text(text or "")


def _unfiltered_scope(text, catalog):
    term = _meaning(text)
    return term in _FULL_SCOPE_WORDS and not any(
        term == _meaning(label)
        for enums in catalog._data["values"]["enums"].values()
        for code, entry in enums.items()
        for label in (code, entry.get("label"), *entry.get("aliases", ()))
    )


def _is_query_framing(text, question=""):
    phrase = _meaning(text)
    return bool(_QUERY_FRAMING.fullmatch(phrase)) and not re.search(
        rf"(?:按|分|筛选|只看|只查|限定|排除|剔除){re.escape(phrase)}|{re.escape(phrase)}(?:为|等于)",
        _meaning(question),
    )


def _dimension_text(raw):
    return _DIMENSION_PREFIX.sub("", raw) or raw


def _match_strength(entry, text, field=False, *, time_aliases=False):
    names = _names(entry, field, time_aliases=time_aliases)
    matcher = _term if field else _catalog_phrase
    matches = [len(_meaning(name)) for name in names if matcher(name, text)]
    return max(matches, default=0)


def _matching(entries, text, field=False, *, time_aliases=False):
    ranked = [(_match_strength(entry, text, field, time_aliases=time_aliases), entry) for entry in entries]
    best = max((score for score, _ in ranked), default=0)
    return [entry for score, entry in ranked if score == best and score]


def _source(question, catalog, scope):
    # 范围外的显式来源也应记录，避免悄悄改查其他表。
    catalog.get_scope_tables(scope)
    matches = [(alias, name) for name, entry in catalog._data["tables"].items()
               for alias in entry.get("source_aliases", ()) if _term(alias, question)]
    if not matches:
        return None
    alias, name = max(matches, key=lambda match: len(_meaning(match[0])))
    return {"raw_text": alias, "table": name, "match": "exact" if _meaning(alias) == _meaning(name) else "alias"}


def _candidate_digest(question, catalog, scope, guard):
    found = catalog.search(question, types=("metric", "table", "field", "enum"), top_k=10, scope=scope)
    metric_tables = {table for metric in found["metrics"][:3]
                     for table in (*(metric.get("primary_tables") or ()), metric.get("source_table")) if table}
    penalized = catalog.implicit_source_penalties(question)
    for section in ("tables", "fields"):
        found[section].sort(key=lambda item: (item["table"] not in penalized, round(item["score"], 4),
                                               item["table"] in metric_tables), reverse=True)
    keys = {
        "metrics": ("metric_id", "name", "aliases", "primary_tables", "default_time_field"),
        "tables": ("table", "name", "source_aliases", "default_time_field"),
        "fields": ("table", "column", "business_name", "short_aliases", "time_aliases", "time_role"),
        "enums": ("table", "column", "label", "code", "aliases"),
    }
    digest = {section: [{key: item[key] for key in wanted if key in item} for item in found[section][:5]]
              for section, wanted in keys.items()}
    digest["security_rules"] = [
        {key: str(rule[key])[:300] for key in ("id", "block_scope", "allow_scope") if key in rule}
        for rule in guard.get("security_rules", ())[:8]
    ]
    for section in keys:
        while digest[section] and len(dump_json(digest[section])) > 1150:
            digest[section].pop()
    return digest


def _intake_messages(question, as_of, catalog, scope, guard):
    schema = {name: f"对象数组，每项字段为 {', '.join(keys)}" for name, keys in _OBJECT_LISTS.items()}
    for section in ("metrics", "time_conditions"):
        schema[section] += "，其中 evidence_text 为可选字符串或 null"
    schema[_REJECTION_KEY] = "拒答规则 ID 或 null"
    schema.update(intent="|".join(_INTENTS),
                  requested_source="明确指定的物理来源，含 raw_text、table，或 null",
                  sort_limit="含 raw_text、by、order、limit，或 null", result_shape="结果形态简述",
                  policy_questions="制度子问字符串数组", unmapped_terms="未映射实义词字符串数组")
    return [
        {"role": "system", "content": (
            "你负责从问句提取查询清单。只返回一个 JSON 对象。每项 raw_text 仅填写对应要求在问句中的连续原文，未指定的内容用空数组或 null。"
            "intent 必须是一个字符串枚举值，从竖线分隔的候选中选择一项，不能用数组。"
            "物理字段写成表.字段。时间字段仅在问句明确时间事件时填写，日期用 YYYY-MM-DD，结束日不含当日。"
            "同一时间、分组或筛选可用 applies_to_metrics 指向清单内的指标 id。"
            "条件落在指标主表上填 filters，落在其他表上填 exists_conditions。"
            "filters.operator 仅可填写 =, !=, >, >=, <, <=, in, not_in, is_null, is_not_null, between。"
            "存在性条件用 filters 和 time_conditions 对象数组描述子表筛选与时间，"
            "只在问句明确指定两个事件的先后或期间，且关联表有独立事件时间时填写 temporal_relation。"
            "取 after_main、before_main、during_main 或 null。单纯询问曾经发生或记录是否存在时留空。"
            "两个指标之间计算时用 base_metric 和 compare_metric 指向清单指标 id，除法用 ratio，减法用 diff。"
            "要求分别返回复合指标的分项时将 expand_components 设为 true。"
            "agg_expr 写成包含比较运算符和数值阈值的 SQL 聚合表达式，sort_limit 的 order 用 asc 或 desc。"
            "维度粒度用 raw、month、quarter 或 year。point_in_time 在历史时点分组时填写字符串，否则用 null，不能用布尔值。"
            "同一问句包含普通查数和制度解释时使用 hybrid_query，并将解释子问的连续原文填入 policy_questions。"
            "参考目录意图例句。解释指标波动的原因、拆解相对基期的变化来源时选 attribution_analysis。"
            "仅在指定期间汇总、按指标值或份额排名、列出贡献最大的分组时选 data_query。"
            "归因问题若同时包含制度解释，保留 policy_questions。只有数据子问中的要求能进入 SQL 筛选条件。"
            "选用的时间字段不是指标默认时间时，必须在 time_conditions 的 evidence_text 中摘录描述该时间事件的连续原文，"
            "不可只填日期或对象名。选择有冲突的指标时，在 evidence_text 中摘录能区分候选的连续原文。"
            "同比里的基期时间写在 derived_calcs 的 raw_text 中，time_conditions 只列主查询周期。"
            "区分查询未来已登记计划与预测未来实际结果。"
            "只有索取、展示、筛选、导出或统计敏感个人信息列本身时，才将意图标为 reject，拒答规则填 sensitive_column。"
            "仅提及敏感列或明确排除该列时仍按实际查数意图拆解，被排除的列不要放进 filters 或 unmapped_terms。"
            "按问句选择目录中的指标和字段，由程序校验口径和执行条件。\n"
            + dump_json(schema)
        )},
        {"role": "user", "content": dump_json({
            "问句": question, "观测日": as_of, "目录候选": _candidate_digest(question, catalog, scope, guard),
            "意图例句": _intent_examples(catalog),
        })},
    ]


def _canonical_match(entry, raw, field=False, *, time_aliases=False):
    normalized = _meaning(raw)
    names = [_meaning(name) for name in _names(entry, field, time_aliases=time_aliases) if name]
    if normalized in names[:3 if field else 2]:
        return "exact"
    if not field and normalized.replace("的", "") in {name.replace("的", "") for name in names}:
        return "alias"
    return "alias" if normalized in names or _match_strength(entry, raw, field, time_aliases=time_aliases) else "inferred"


def _synonym_strength(entry, raw, catalog, field=False, *, time_aliases=False):
    return max((_match_strength(entry, alias, field, time_aliases=time_aliases)
                for group in catalog._data["policies"].get("synonym_groups", ())
                if any(_term(alias, raw) for alias in group) for alias in group), default=0)


def _literal_metrics(raw, metrics, catalog):
    variant = _meaning(raw).replace("的", "")
    matches = [metric for metric in metrics if variant and any(
        _meaning(name).replace("的", "") == variant for name in _names(metric)
    )] or _matching(metrics, raw)
    # 对紧邻的口径修饰保留问句中的更具体名称，避免短别名压过完整指标。
    if not matches:
        synonyms = [(metric, _synonym_strength(metric, raw, catalog)) for metric in metrics]
        best = max((score for _, score in synonyms), default=0)
        matches = [metric for metric, score in synonyms if score == best and score]
    return matches


def _metric_match(raw, question, hinted, matches, catalog):
    selected = hinted or (matches[0] if len(matches) == 1 else None)
    if selected is None:
        return None, "unmapped"
    if not hinted and selected.get("answer_type") == "scalar_rate":
        clause = _local_text(raw, question)
        if not _term(raw, question) and len(_CLAUSE_BREAK.split(question.rstrip("。？！?!"))) == 1:
            clause = question
        remainder = _mask_spans(clause, _metric_name_spans(clause, [selected]))
        if re.search(r"(?:多少|几)\s*[个笔人户条张件次期]", remainder):
            return None, "unmapped"
    status = _canonical_match(selected, raw)
    if status == "inferred" and any(_meaning(raw) in group and any(
        _meaning(name) in group for name in _names(selected)
    ) for group in (set(map(_meaning, group)) for group in catalog._data["policies"].get("synonym_groups", ()))):
        status = "alias"
    return selected, status


def _qualifiers(metric):
    return [metric.get("department_owner"), *(
        value for name in _names(metric) for value in re.findall(r"[（(]([^）)]+)[）)]", name or "")
    )]


def explicit_caliber_change(question, offered, confirmed, catalog, *, time_field=False):
    names = {}
    for candidate in offered - {None}:
        if time_field:
            table, _, column = candidate.rpartition(".")
            if field := catalog.get_field(table, column):
                names[candidate] = _names(dict(field, table=table, column=column), True, time_aliases=True)
        elif metric := catalog.get_metric(candidate):
            names[candidate] = (*_names(metric), *_qualifiers(metric))
    return any(
        _catalog_phrase(term, question) and not _negated_evidence_spans(question, term)
        and not any(_catalog_phrase(term, other_name) for other, options in names.items() if other != candidate
                    for other_name in options)
        for candidate, options in names.items() if candidate != confirmed
        for term in options if term
    )


def _negated_evidence_spans(question, evidence):
    return [(start, end) for start, end in _original_spans(question, evidence)
            if _NEGATED_EVIDENCE.search(question[:start])]


def _caliber_evidence(question, evidence, selected, options, tables, catalog):
    if not isinstance(evidence, str) or not evidence.strip() or evidence not in question:
        return False
    if _negated_evidence_spans(question, evidence):
        return False
    term = _meaning(evidence)
    if len(term) < 2 or not re.search(r"[a-z\u3400-\u9fff]", term):
        return False
    generic = (
        r"请问|请帮我|帮我|查一下|统计一下|多少|有多少|是什么|是多少|有哪些|分别|合计|总共|数据|"
        r"统计|计算|口径|时间|日期|月份|季度|年份|本期|上期|同期|同比|环比|"
        r"(?:\d+|[〇零一二两三四五六七八九十]+)[年月日号季](?:[上下]半年)?|今年|去年|上年|本月|上月|目前|现在"
    )
    option_names = [[_meaning(name) for name in _names(option) if name]
                    for option in options]
    table_names = [_meaning(name) for table in tables if table for name in (
        table["table"], table.get("name"), *table.get("search_aliases", ()), *table.get("source_aliases", ()),
    ) if name]
    # 删除连续原文中共用的部分，防止用整句或礼貌用语包装共用词来代替区分依据。
    residue = []
    index = 0
    max_name = max(map(len, [*table_names, *(name for names in option_names for name in names)]), default=0)
    while index < len(term):
        shared = next((end for end in range(min(len(term), index + max_name), index + 1, -1) if
                       any(term[index:end] in name for name in table_names) or
                       all(any(term[index:end] in name for name in names) for names in option_names)), None)
        if shared is None:
            residue.append(term[index])
            index += 1
        else:
            index = shared
    significant = re.sub(rf"(?:{generic}|[\d\W]|[的了呢吗啊是有给我])+", "", "".join(residue))
    significant = significant.removeprefix("按").removeprefix("以").removesuffix("为准").removesuffix("算")
    if len(significant) < 2:
        return False
    evidence_terms = {significant, *catalog._synonyms(term)}
    evidence_terms.update(catalog._synonyms(significant))

    def vocabulary(option):
        values = list(_names(option))
        values.extend(option.get(key) for key in ("business_definition", "calculation_notes", "unit", "grain"))
        for identifier in option.get("depends_on") or ():
            if component := catalog.get_metric(identifier):
                values.extend(_names(component))
                values.extend(component.get(key) for key in ("unit", "business_definition"))
        return {_meaning(value) for value in values if isinstance(value, str) and value}

    lexicons = [vocabulary(option) for option in options]
    matches = []
    for option, words in zip(options, lexicons):
        # 只采纳完整词或可在目录中定位的连续实义片段。单字重合无法证明口径。
        if any(len(phrase) >= 2 and any(_term(phrase, word) for word in words) for phrase in evidence_terms):
            matches.append(option)
    return matches == [selected]


def _note_caliber(checklist, evidence, kind, label):
    checklist.setdefault("chosen_caliber_notes", []).append(f"已按问句依据「{evidence}」选用{kind}：{label}")


def _unique_evidence_binding(items, evidence, key, candidates):
    choices = {candidates[value] for item in items if item.get("evidence_text") == evidence
               and isinstance(value := item.get(key), str) and value in candidates}
    return len(choices) == 1


def _conflict(question, raw, selected, metrics, catalog):
    groups = catalog._data["metrics"].get("conflict_groups", {})
    group = (selected or {}).get("conflict_group")
    if group not in groups:
        text = raw or question
        hits = {item.get("conflict_group") for item in _matching(metrics, text) if item.get("conflict_group") in groups}
        if not hits:
            def triggered(terms):
                if isinstance(terms, str):
                    terms = (terms,)
                return any(_catalog_phrase(term, text) for term in terms or ())

            hits = {key for key, entry in groups.items() if isinstance(entry, dict)
                    and any(triggered(entry.get(field)) for field in ("triggers", "ambiguous_triggers"))}
            hits.update(item["conflict_group"] for item in metrics if item.get("conflict_group") in groups
                        and triggered(item.get("ambiguous_triggers")))
        group = next(iter(hits)) if len(hits) == 1 else None
    if group not in groups:
        return selected, None
    options = [metric for metric in metrics if metric.get("conflict_group") == group]
    by_name = _matching(options, raw) or _matching(options, question)
    if by_name:
        # 同一冲突组可以覆盖多个互不替代的指标族。
        options = by_name if len(by_name) > 1 else [
            metric for metric in options if metric in by_name
            or any(_catalog_phrase(alias, question)
                   for alias in set(metric.get("aliases", ())) & set(by_name[0].get("aliases", ())))
        ]
    explicit = [metric for metric in options if any(
        _catalog_phrase(term, question) for term in (*_qualifiers(metric), metric["name"], metric["metric_id"])
    )]
    if len(explicit) == 1:
        return explicit[0], None
    unique_alias = _matching(options, question)
    if len(unique_alias) == 1:
        return unique_alias[0], None
    if len(options) == 1:
        return options[0], None
    defaults = [metric for metric in options if metric.get("is_default") is True]
    if not explicit and len(defaults) == 1:
        return defaults[0], None
    return selected, _metric_ambiguity(raw, group, explicit or options)


def _metric_ambiguity(raw, group, options):
    return {
        "raw_text": raw, "ambiguity_type": "metric_conflict", "conflict_group": group,
        "candidates": [{"metric_id": metric["metric_id"], "label": metric["name"],
                        "description": metric.get("business_definition")} for metric in options],
    }


def _fields(tables):
    return [dict(field, table=table["table"]) for table in tables for field in table["fields"].values()
            if field.get("status") not in {"deprecated", "hidden"} and field.get("exposed", True)]


def _qualified(field):
    return f'{field["table"]}.{field["column"]}'


def _shared_bigrams(raw, names):
    grams = _grams(_meaning(raw))
    return {gram for name in names if name for gram in grams & _grams(_meaning(name)) if len(gram) == 2}


def _metric_phrase_match(raw, metric, catalog):
    spans = extract_time_coverage(raw, DEFAULT_AS_OF)["covered_spans"]
    phrase = _mask_spans(raw, spans)
    tables = _metric_tables(metric, include_source=True)
    aliases = {alias for ref, entries in catalog._data["values"]["enums"].items()
               if ref.partition(".")[0] in tables for item in entries.values()
               for alias in (item.get("label"), *item.get("aliases", ()))
               if alias and len(alias) > 1}
    phrase = _mask_spans(phrase, (span for alias in aliases for span in _original_spans(phrase, alias)))

    def noun_phrase(text):
        text = re.sub(r"(?:总共有|一共有|有|了)?(?:多少|几[个笔人户条张件次期])[个笔人户条张件次期]?",
                      "", _meaning(text))
        return re.sub(r"^(?:请|帮我|查询|统计)+|[数]$", "", text.strip("？?。")).replace("的", "")

    phrase = noun_phrase(phrase)
    return len(phrase) >= 3 and any(
        min(len(phrase), len(name)) >= 0.8 * max(len(phrase), len(name))
        and (phrase in name or name in phrase)
        for name in (noun_phrase(alias) for alias in _names(metric) if alias)
    )


def _qualified_metric_phrase(raw, question, metric):
    core = _meaning(raw)
    if len(core) < 3:
        return False
    return any(name.endswith(core) and len(name) >= len(core) + 2 and _term(name[:-len(core)], question)
               for name in map(_meaning, _names(metric)[1:]))


def _field_priorities(raw, scored, fields, catalog, preferred, main_table):
    if not main_table:
        preferred_tables = {reference.rpartition(".")[0] for reference in preferred}
        if len(preferred_tables) == 1:
            main_table = next(iter(preferred_tables))
    if not main_table:
        return {}
    main_fields = [field for field in fields if field["table"] == main_table and _qualified(field) in preferred]
    priorities = {}
    for score, field in scored:
        if not score or field["table"] == main_table:
            continue
        name = _meaning(field.get("business_name"))
        same_role = [item for item in main_fields if item.get("semantic_role") == field.get("semantic_role")]
        counterparts = [item for item in same_role if item["column"] == field["column"]]
        if not counterparts:
            counterparts = [
                item for item in same_role
                if any(_meaning(alias).endswith(name[-2:]) for alias in _names(item, field=True))
                and len(name) >= 2 and _term(name[-2:], raw)
            ]
        if not counterparts:
            continue
        table = catalog._data["tables"].get(field["table"], {})
        counterpart_names = [_meaning(alias) for item in counterparts for alias in _names(item, field=True)]
        distinguishing = (field["table"], table.get("name"), *table.get("source_aliases", ()),
                          name if name not in counterpart_names else None)
        specific_alias = any(len(_meaning(alias)) >= 3 and _term(alias, raw) and _meaning(alias) not in name and not any(
            _term(alias, label) for label in counterpart_names
        ) for alias in field.get("short_aliases", ()))
        modifier, _, head = name.rpartition("的")
        if not modifier:
            # 取两个名称共用的词尾，保留前面的来源或动作修饰。
            other_names = [_meaning(item.get("business_name")) for item in counterparts]
            width = max((size for other in other_names for size in range(2, len(name) + 1)
                         if other.endswith(name[-size:])), default=0)
            modifier, head = (name[:-width], name[-width:]) if width else ("", "")
        if specific_alias or (len(modifier) >= 2 and _term(modifier, raw) and (_term(head, raw) or score >= 2)) or any(
            len(_meaning(label)) >= 2 and _term(label, raw) for label in distinguishing if label
        ):
            priorities[_qualified(field)] = (2, score)
        else:
            for item in counterparts:
                ref = _qualified(item)
                priorities[ref] = max(priorities.get(ref, (0, 0)), (1, score))
    return priorities


def _field_match(raw, hint, fields, catalog, preferred=(), *, time_aliases=False, main_table=None):
    hinted = next((field for field in fields if _meaning(_qualified(field)) == _meaning(hint)), None)
    enums = catalog._data["values"]["enums"]
    if preferred and not time_aliases:
        scores = [(max(_match_strength(field, raw, field=True), _synonym_strength(field, raw, catalog, field=True)),
                   field) for field in fields if field.get("semantic_role") != "time"]
        priorities = _field_priorities(raw, scores, fields, catalog, preferred, main_table)
        if priorities:
            def rank(score, field):
                priority, inherited = priorities.get(_qualified(field), (0, 0))
                return priority, max(score, inherited), field == hinted

            best = max(rank(score, field) for score, field in scores)
            matches = [field for score, field in scores if rank(score, field) == best]
            if len(matches) == 1:
                return matches[0], "alias"
    if (hinted and not time_aliases and not hinted.get("time_role") and hinted.get("semantic_role") != "time"
            and (hinted.get("semantic_role") == "dimension" or enums.get(_qualified(hinted)))):
        def strength(field):
            return max(_match_strength(field, raw, field=True), _synonym_strength(field, raw, catalog, field=True))

        hinted_strength = strength(hinted)
        preferred_competes = _qualified(hinted) not in preferred and any(
            strength(field) >= max(1, hinted_strength) for field in fields if _qualified(field) in preferred
        )
        names = _names(hinted, field=True)
        roots = set(re.findall(r"[a-z0-9]+", _meaning(raw)))
        if not preferred_competes and (hinted_strength or _shared_bigrams(raw, names) or any(
            roots.intersection(re.findall(r"[a-z0-9]{2,}", _meaning(name))) for name in names if name
        )):
            match = _canonical_match(hinted, raw, field=True)
            return hinted, "alias" if match == "inferred" else match
    pools = [fields] if time_aliases else [
        [field for field in fields if field.get("semantic_role") != "time"],
        [field for field in fields if field.get("semantic_role") == "time"],
    ]
    matches, synonym = [], False
    for pool in pools:
        matches = _matching(pool, raw, field=True, time_aliases=time_aliases)
        if matches:
            break
        scores = [(_synonym_strength(field, raw, catalog, field=True, time_aliases=time_aliases), field)
                  for field in pool]
        best = max((score for score, _ in scores), default=0)
        matches = [field for score, field in scores if score == best and score]
        if matches:
            synonym = True
            break
    if len(matches) > 1:
        preferred_matches = [field for field in matches if _qualified(field) in preferred]
        matches = preferred_matches or matches
        if not time_aliases:
            enum_dimensions = [field for field in matches if field.get("semantic_role") == "dimension"
                               and not field.get("time_role") and enums.get(_qualified(field))]
            matches = enum_dimensions or matches
        if len(matches) > 1 and hinted not in matches:
            return None, "unmapped"
    if matches:
        chosen = hinted if hinted in matches else matches[0]
        match = "alias" if synonym else _canonical_match(chosen, raw, field=True, time_aliases=time_aliases)
        return chosen, "inferred" if len(matches) > 1 else match
    return (hinted, "inferred") if hinted else (None, "unmapped")


def _group_field_match(raw, hint, fields, catalog, preferred, *, main_table=None):
    enums = catalog._data["values"]["enums"]
    words = catalog._synonyms(_meaning(raw))
    hinted = next((field for field in fields if _qualified(field) == hint), {})
    phrase = _meaning(raw)
    anchors = set()
    ranked = []
    for field in fields:
        ref = _qualified(field)
        name = field.get("business_name") or ""
        modifier, separator, head = name.rpartition("的")
        aliases = [*field.get("short_aliases", ()), head]
        enum = bool(enums.get(ref))
        if enum and isinstance(field.get("unit_or_enum"), str):
            aliases.append(field["unit_or_enum"])
        direct = _match_strength(field, raw, field=True)
        head_score = max((len(_meaning(alias)) for alias in aliases if len(_meaning(alias)) >= 2
                          and _term(alias, raw) and (not separator or alias not in modifier)), default=0)
        if separator and not head_score:
            direct = min(direct, 1)
        head_context = _shared_bigrams(raw, [head]) if separator else set()
        modifier_context = _shared_bigrams(raw, [modifier]) if separator else set()
        qualified_score = 2 * (len(head_context) + len(modifier_context)) if head_context and modifier_context else 0
        expanded = max((len(word) for word in words if len(word) >= 2 and any(
            _term(word, alias or "") or _term(alias, word) for alias in aliases if alias
        )), default=0)
        score = max(direct, head_score, expanded, qualified_score)
        if field["table"] == main_table and phrase:
            described = len(phrase) >= 2 and _term(phrase, field.get("description") or "")
            if described or _field_term_matches(catalog, field, phrase) or phrase == _meaning(field.get("name")):
                anchors.add(ref)
                score = max(score, len(phrase), 2)
        ranked.append((score, field))
    priorities = _field_priorities(raw, ranked, fields, catalog, preferred, main_table)
    ranked = [
        ((ref in anchors, priority, max(score, inherited), ref in preferred, bool(enums.get(ref)),
          field["table"] == hinted.get("table"), hint == ref), field)
        for score, field in ranked for ref in [_qualified(field)]
        for priority, inherited in [priorities.get(ref, (0, 0))]
        if score or inherited
    ]
    if ranked:
        best = max(score for score, _ in ranked)
        candidates = [field for score, field in ranked if score == best]
        if len(candidates) == 1 and best[2] > 1:
            chosen = candidates[0]
            match = _canonical_match(chosen, raw, field=True)
            return chosen, "alias" if match == "inferred" else match
    return _field_match(raw, hint, fields, catalog, preferred, main_table=main_table)


def _main_table(metric):
    return (metric.get("main_table") or metric.get("source_table")
            or (metric.get("default_time_field") or "").rpartition(".")[0]
            or next(iter(metric.get("primary_tables") or ()), None))


def _linked_entity_group(raw, main, fields, catalog):
    name = re.sub(r"^(?:分别按|哪些|哪个|每个|按|各)", "", _meaning(raw))
    tables = [item["table"] for item in catalog.list_tables() if any(
        name == _meaning(term) for term in (item.get("name"), *item.get("search_aliases", ()),
                                            *item.get("source_aliases", ())) if term
    )]
    if len(tables) != 1 or tables[0] == main:
        return None
    table, = tables
    keys = {path["steps"][0]["join_columns"][0]["from_column"]
            for path in catalog.find_join_paths([main, table], max_hops=1, safe_only=True)
            if len(path["steps"][0]["join_columns"]) == 1}
    if len(keys) == 1:
        return next((field for field in fields if field["table"] == main and field["column"] in keys
                     and field.get("semantic_role") == "dimension"), None)
    return None


def _direct_fields(metric, fields):
    linked = metric.get("linked_dimensions") or {}
    allowed_linked = {item if "." in item else f'{linked.get("join_table")}.{item}'
                      for item in linked.get("dimensions", ())}
    return {_qualified(field) for field in fields if field["table"] == _main_table(metric)} | allowed_linked


def _enum_value(item, field, catalog):
    enums = catalog.get_enum_and_cleaning(field["table"], field["column"])["enums"]
    if not enums or item.get("operator") in {"is_null", "is_not_null"}:
        return
    values = item.get("value")
    is_list = isinstance(values, list)
    if not is_list:
        raw = item.get("raw_text") or ""
        matches = [(key, max((len(_meaning(alias)) for alias in (key, rule.get("label"), *rule.get("aliases", ()))
                             if _term(alias, raw)), default=0)) for key, rule in enums.items()]
        best = max((strength for _, strength in matches), default=0)
        codes = [key for key, strength in matches if strength == best and strength]
        if len(codes) == 1:
            item["value"] = codes[0]
            return
    mapped = []
    for value in values if is_list else [values]:
        codes = [key for key, rule in enums.items() if any(
            _meaning(alias) and _meaning(alias) == _meaning(value)
            for alias in (key, rule.get("label"), *rule.get("aliases", ()))
        )]
        mapped.append(codes[0] if len(codes) == 1 else value)
        if len(codes) != 1:
            item["match"] = "unmapped"
    item["value"] = mapped if is_list else mapped[0]


def _reverse_enum(item, fields, catalog, main_table):
    matches = []
    raw = item.get("raw_text") or ""
    for field in fields:
        enums = catalog._data["values"]["enums"].get(_qualified(field))
        if not enums:
            continue
        candidate = dict(item, match="alias")
        _enum_value(candidate, field, catalog)
        if candidate.get("value") is None or candidate["match"] != "alias":
            continue
        values = candidate["value"] if isinstance(candidate["value"], list) else [candidate["value"]]
        if not values:
            continue
        strength = max((len(_meaning(alias)) for code in values for alias in
                        (code, enums[code].get("label"), *enums[code].get("aliases", ()))
                        if _term(alias, raw)), default=0)
        matches.append(((field["table"] == main_table, strength), field, candidate["value"]))
    best = max((score for score, _, _ in matches), default=None)
    winners = [(field, value) for score, field, value in matches if score == best]
    return winners[0] if len(winners) == 1 else (None, None)


def _reachable_metric_tables(metrics, catalog, visible):
    cards = [catalog._data["metric_index"].get(item.get("metric_id"), {}) for item in metrics
             if item.get("match") is None or item.get("match") in _EXACT]
    frontier = {table for card in cards for table in (*_metric_tables(card, include_source=True), _main_table(card))}
    frontier &= visible
    if not frontier:
        return set()
    reachable = set(frontier)
    graph = {table: set() for table in visible}
    tables = catalog._data["tables"]
    for edge in catalog._data["relations"]["relations"]:
        left, right = edge["from_table"], edge["to_table"]
        if left in graph and right in graph and edge.get("join_columns") and all(
            pair["from_column"] in tables[left]["fields"] and pair["to_column"] in tables[right]["fields"]
            for pair in edge["join_columns"]
        ):
            graph[left].add(right)
            graph[right].add(left)
    for _ in range(3):
        if not frontier:
            break
        frontier = {neighbor for table in frontier for neighbor in graph[table]} - reachable
        reachable.update(frontier)
    return reachable


def _free_query_table(checklist, question, fields, catalog):
    source = (checklist["requested_source"] or {}).get("table")
    if source:
        return source
    visible = {_qualified(field): field for field in fields}
    events = (field["table"] for item in checklist["time_conditions"]
              if (field := visible.get(item.get("time_event"))) and _is_time_field(field)
              and _time_event_evidence(question, item.get("evidence_text"), catalog._data["tables"][field["table"]],
                                       field, item.get("as_of") or DEFAULT_AS_OF))
    for sources in (
        (field["table"] for field in _free_aggregation_fields(checklist, fields, catalog)),
        events,
        (visible[ref]["table"] for item in checklist["filters"] + checklist["group_by"]
         if (ref := item.get("field")) in visible),
    ):
        names = set(sources)
        if names:
            return next(iter(names)) if len(names) == 1 else None
    return None


def _map_dimensions(checklist, catalog, fields, primary_metric, question, *, free_table=None, inferred=False):
    source = checklist.get("requested_source")
    main_table = (source or {}).get("table") or _main_table(primary_metric or {}) or free_table
    preferred = (_direct_fields(primary_metric, fields) if primary_metric and not source else {
        _qualified(field) for field in fields if field["table"] == main_table
    })
    reachable = (_reachable_metric_tables(checklist["metrics"], catalog, {field["table"] for field in fields})
                 if not source else set())
    if inferred and main_table and not source:
        reachable = {main_table, *(table for table in catalog.get_scope_tables() if table != main_table
                                  and catalog.find_join_paths([main_table, table], max_hops=2, safe_only=True))}
    penalized = catalog.implicit_source_penalties(question) - {main_table}
    fields = [field for field in fields if field["table"] not in penalized]
    by_ref = {_qualified(field): field for field in fields}
    reachable_fields = [field for field in fields if field["table"] in reachable] if reachable else fields
    allow_unreachable_fallback = not catalog._data["relations"]["relations"]
    checklist["filters"] = [
        item for item in checklist["filters"] if _meaning(item.get("operator")) != "exists"
        and not _unfiltered_scope(item.get("raw_text"), catalog)
        and not _is_query_framing(item.get("raw_text"), question)
        and not any(_term(item.get("raw_text"), condition.get("raw_text") or "")
                    for condition in checklist["exists_conditions"])
    ]
    temporal = catalog._data["policies"].get("temporal_point_policy", {})
    for section in ("group_by", "filters"):
        for item in checklist[section]:
            raw = _dimension_text(item.get("raw_text") or "")
            time_group = section == "group_by" and item.get("grain") in _TIME_GRAINS
            historical_group = section == "group_by" and (
                item.get("point_in_time") or item.get("point_in_time") in (None, "")
                and _patterns(temporal, "request_pattern", question)
            )
            item_mains = {(source or {}).get("table")} if source else {
                _main_table(catalog._data["metric_index"].get(metric.get("metric_id"), {}))
                for metric in checklist["metrics"] if _applies(metric, item)
            } - {None}
            item_mains = item_mains or ({main_table} if main_table else set())
            item_main = next(iter(item_mains)) if len(item_mains) == 1 else main_table
            field_pool = fields if historical_group else reachable_fields
            hint = by_ref.get(item.get("field"))
            if hint and hint["table"] in item_mains and not historical_group and (
                not time_group or hint.get("semantic_role") == "time" or hint.get("time_grain")
            ):
                match = _canonical_match(hint, raw, field=True)
                item.update(field=_qualified(hint), match="alias" if match == "inferred" else match)
                if section == "filters":
                    _enum_value(item, hint, catalog)
                continue
            field, match = None, "unmapped"
            if historical_group:
                relations = [edge for edge in catalog._data["relations"]["relations"]
                             if edge["from_table"] in item_mains and edge.get("relation_kind") == "temporal_scd2"
                             and edge.get("time_field") and edge.get("valid_interval")]
                history = {edge["to_table"] for edge in relations}
                field, match = _group_field_match(raw, item.get("field"), [
                    candidate for candidate in fields if candidate["table"] in history
                    and candidate.get("semantic_role") == "history_attr"
                ], catalog, preferred)
                if field:
                    events = {f'{edge["from_table"]}.{edge["time_field"]}' for edge in relations
                              if edge["to_table"] == field["table"]}
                    item["point_in_time"] = next(iter(events)) if len(events) == 1 else "当时"
            if not field and inferred and not (time_group or historical_group or source) and section == "group_by":
                field = _linked_entity_group(raw, item_main, field_pool, catalog)
                if field:
                    match = "alias"
            if not field:
                matcher = _group_field_match if section == "group_by" and not time_group else _field_match
                options = {"main_table": item_main}
                if time_group:
                    field_pool = [field for field in field_pool if field["table"] in item_mains
                                  and (field.get("semantic_role") == "time" or field.get("time_grain"))]
                    options["time_aliases"] = True
                field, match = matcher(raw, item.get("field"), field_pool, catalog, preferred, **options)
                if not time_group and allow_unreachable_fallback and match == "unmapped" and field_pool is not fields:
                    field_pool = fields
                    field, match = matcher(raw, item.get("field"), field_pool, catalog, preferred, **options)
            if (section == "filters" and (not item.get("field") or match not in _EXACT)
                    and item.get("operator") not in {"is_null", "is_not_null"}):
                candidate, value = _reverse_enum({**item, "raw_text": raw}, field_pool, catalog, main_table)
                if candidate and (not item.get("field") or field is None or field == candidate):
                    item.update(field=_qualified(candidate), value=value, match="alias")
                    continue
            item.update(field=_qualified(field) if field else None, match=match)
            if section == "filters" and field:
                _enum_value(item, field, catalog)


def _metric_covers_term(catalog, card, term):
    if catalog.check_term_in_metric_definition(card["metric_id"], term)["covered"]:
        return True
    if any(_term(term, name) for name in _names(card)):
        return True
    # 统计对象与单位须各自有目录依据，才能覆盖二者合成的口径短语。
    components = [card, *(part for identifier in card.get("depends_on") or ()
                          if (part := catalog.get_metric(identifier)))]
    names = [_meaning(name) for name in _names(card) if name]
    if (term.startswith("新") and (card.get("aggregation") or "").startswith("COUNT")
            and any("新增" in name for name in names) and any(_term(term[1:], name) for name in names)):
        return True
    for part in components:
        unit = part.get("unit")
        if not unit or len(unit) != 1 or not (part.get("aggregation") or "").startswith("COUNT"):
            continue
        suffix = f"{unit}数"
        if not term.endswith(suffix):
            continue
        subject = term[:-len(suffix)]
        for name in part.get("primary_tables") or ():
            table = catalog.get_table(name) or {}
            if subject and any(_meaning(alias) == _meaning(subject) for alias in (
                table.get("name"), *table.get("search_aliases", ()), *table.get("source_aliases", ()),
            ) if alias):
                return True
    return False


def _field_term_matches(catalog, field, term):
    if field.get("status") != "active" or not field.get("exposed", True) or field.get("sensitive"):
        return False
    names = {_meaning(field["column"]), _meaning(field.get("business_name")),
             *map(_meaning, field.get("short_aliases", ()))}
    normalized = _meaning(term)
    if not normalized:
        return False
    return normalized in names or any(
        normalized in group and not names.isdisjoint(group)
        for group in (set(map(_meaning, group)) for group in catalog._data["policies"].get("synonym_groups", ()))
    )


def _measure_requirement(term, wording):
    operators = ((exp.Sum, "合计|总计|总额|加总|求和"), (exp.Avg, "平均|均值"))
    for operator, cues in operators:
        if match := re.fullmatch(rf"(.+?)(?:的)?(?:{cues})|(?:{cues})(?:的)?(.+)", term):
            return match[1] or match[2], operator
    for operator, cues in operators:
        if re.search(rf"(?:{cues})(?:的)?{re.escape(term)}|{re.escape(term)}(?:的)?(?:{cues})", wording):
            return term, operator
    return term, None


def _measure_columns(expression):
    if isinstance(expression, exp.Column):
        if not expression.is_star:
            yield expression
        return
    if expression is None or isinstance(expression, (exp.Query, exp.AggFunc, exp.Predicate, exp.Connector, exp.Not)):
        return
    if isinstance(expression, exp.Case):
        values = (*expression.args.get("ifs", ()), expression.args.get("default"))
    elif isinstance(expression, exp.If):
        values = (expression.args.get("true"), expression.args.get("false"))
    elif isinstance(expression, (exp.Nullif, exp.Filter)):
        values = (expression.this,)
    else:
        values = expression.iter_expressions()
    for value in values:
        yield from _measure_columns(value)


def _free_aggregation_fields(checklist, fields, catalog, *, operator=None):
    free = {"metrics": [item for item in checklist.get("metrics", ()) if not item.get("metric_id")]}
    source = (checklist.get("requested_source") or {}).get("table")
    used = {source} if source else {
        (item.get("time_event") or "").rpartition(".")[0] for item in checklist.get("time_conditions", ())
    } - {""}
    if operator is None:
        columns = _expression_columns(free)
    else:
        columns = (column for expression in _metric_expressions(free)
                   for aggregate in expression.find_all(operator) for column in _measure_columns(aggregate.this))
    for column in columns:
        pool = [field for field in fields if (not column.table or field["table"] == column.table.casefold())
                and _field_term_matches(catalog, field, column.name)]
        preferred = [field for field in pool if field["table"] in used] if not column.table else []
        if len(preferred or pool) == 1:
            yield (preferred or pool)[0]


_SOURCE_SUFFIX = re.compile(r"(?:口径|数据|记录|明细|表)+$")


def _source_covers_term(catalog, term, tables, cards):
    text = _meaning(term)
    core = _SOURCE_SUFFIX.sub("", text)
    if not core:
        return False
    if any(core == _SOURCE_SUFFIX.sub("", _meaning(card.get("department_owner"))) for card in cards):
        return True
    for table in tables:
        names = (table.get("table"), table.get("name"), *(table.get("source_aliases") or ()))
        if any(core == _SOURCE_SUFFIX.sub("", _meaning(name)) for name in names if name):
            return True
        description_head = re.split(r"[。！？；;\n]", table.get("description") or "", maxsplit=1)[0]
        description_head = re.sub(r"^(?:(?:本|该)(?:数据)?表|主要|用于|记录|保存|存储)+", "", description_head)
        entities = (table.get("name"), *(table.get("source_aliases") or ()), description_head)
        if re.fullmatch(r"[\u3400-\u9fff]{2,}", core) and any(
            _meaning(name).startswith(core) for name in entities if name
        ):
            return True
        if (any(core == _SOURCE_SUFFIX.sub("", _meaning(alias)) for alias in table.get("search_aliases") or ())
                or len(core) >= 2 and _term(core, table.get("description") or "")):
            # 表的搜索词也可能来自字段及枚举。这类要求仍须由实际分组、筛选或度量证明。
            enums = catalog._data["values"]["enums"]
            if not any(
                _field_term_matches(catalog, field, core)
                or any(core == _meaning(alias) for entry in enums.get(f"{table['table']}.{column}", {}).values()
                       for alias in (entry.get("label"), *entry.get("aliases", ())) if alias)
                for column, field in table["fields"].items()
            ):
                return True
    return False


def _clear_mapped_terms(checklist, metrics, fields, tables, catalog, question):
    if not any(checklist.get(key) for key in ("unmapped_terms", "checklist_incomplete_terms")):
        return
    names = {}
    names.update({_qualified(field): _names(field, field=True) for field in fields})
    for table in tables:
        names[table["table"]] = (table["table"], table.get("name"), *table.get("search_aliases", ()))
    covered = []
    for section, key in (("group_by", "field"), ("filters", "field"),
                         ("exists_conditions", "target_table"), ("time_conditions", "time_event")):
        for item in checklist[section]:
            identifier = item.get(key)
            aliases = names.get(identifier) if isinstance(identifier, str) else None
            if aliases and item.get("match") != "unmapped":
                covered.extend((item.get("raw_text"), *aliases))
    cards = [metrics[item["metric_id"]] for item in checklist["metrics"] if item["metric_id"] in metrics]
    selected = {_main_table(card) for card in cards}
    selected.add((checklist.get("requested_source") or {}).get("table"))
    selected.update((item.get("time_event") or "").rpartition(".")[0] for item in checklist["time_conditions"])
    sources = [table for table in tables if table["table"] in selected]
    wording = _meaning(question)
    free_fields = {operator: list(_free_aggregation_fields(checklist, fields, catalog, operator=operator))
                   for operator in (None, exp.Sum, exp.Avg)}

    def covered_term(term):
        if _unfiltered_scope(term, catalog) or _is_query_framing(term, question):
            return True
        field_term, operator = _measure_requirement(_meaning(term), wording)
        if operator is None and (any(_term(term, name or "") for name in covered)
                                 or _source_covers_term(catalog, term, sources, cards)):
            return True
        return (any(_metric_covers_term(catalog, card, term) for card in cards)
                or any(_field_term_matches(catalog, field, field_term) for field in free_fields[operator]))

    for key in ("unmapped_terms", "checklist_incomplete_terms"):
        if key in checklist:
            checklist[key] = [term for term in checklist[key] if not covered_term(term)]


def _coverage_items(checklist):
    sections = ("metrics", "time_conditions", "group_by", "filters", "exists_conditions",
                "aggregate_conditions", "derived_calcs", "sort_limit", "requested_source", "policy_questions")
    for section in sections:
        items = checklist.get(section) or []
        if isinstance(items, dict):
            items = [items]
        for item in items:
            yield item
            if section == "exists_conditions" and isinstance(item, dict):
                yield from item.get("filters") or ()
                yield from item.get("time_conditions") or ()


def _coverage_aliases(items, catalog):
    aliases = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        ref = item.get("field") or item.get("time_event") or item.get("entity_key")
        if not isinstance(ref, str) or "." not in ref:
            continue
        table, column = ref.split(".", 1)
        field = catalog.get_field(table, column)
        if not field:
            continue
        aliases.update(_names(dict(field, table=table), True, time_aliases=True))
        if item.get("field") and "value" in item:
            enums = catalog.get_enum_and_cleaning(table, column)["enums"]
            values = item["value"] if isinstance(item["value"], list) else [item["value"]]
            for value in values:
                aliases.add(str(value))
                entry = enums.get(str(value), {})
                aliases.update((entry.get("label"), *entry.get("aliases", ())))
    return {_meaning(alias) for alias in aliases if alias}


def _residual_fragments(question, spans):
    end = 0
    for left, right in sorted(spans):
        if end < left:
            yield end, question[end:left]
        end = max(end, right)
    if end < len(question):
        yield end, question[end:]


def _policy_spans(question, checklist):
    clauses = [match.span() for match in re.finditer(r"[^，。；？！,;?!\n]+", question)
               if _POLICY_CUE.search(match.group())]
    spans = []
    for item in checklist.get("policy_questions") or ():
        matches = _original_spans(question, item)
        located = [(left, right) for left, right in matches
                   if any(left < end and start < right for start, end in clauses)]
        spans.extend(located or (matches if len(matches) == 1 and not clauses else []))
    return spans


def _original_spans(question, raw):
    return [match.span() for match in re.finditer(re.escape(raw.strip()), question, re.I)] if isinstance(
        raw, str
    ) and raw.strip() else []


def _without_policy_questions(question, checklist, *, spans=None):
    return _mask_spans(question, _policy_spans(question, checklist) if spans is None else spans)


def _mask_spans(question, spans):
    characters = list(question)
    for left, right in spans:
        characters[left:right] = " " * (right - left)
    return "".join(characters)


def _remove_policy_filters(checklist, question, spans):
    if not spans:
        return

    def keep(raw):
        matches = _original_spans(question, raw)
        return not matches or not all(_within_spans(left, right, spans) for left, right in matches)

    checklist["filters"] = [item for item in checklist["filters"] if keep(item.get("raw_text"))]
    checklist["unmapped_terms"] = [term for term in checklist["unmapped_terms"] if keep(term)]
    for condition in checklist["exists_conditions"]:
        condition["filters"] = [item for item in condition["filters"] if keep(item.get("raw_text"))]


def check_checklist_omissions(
    question: str, checklist: dict, catalog: CatalogStore, *, scope: str | None = None,
    as_of: str = DEFAULT_AS_OF,
) -> dict:
    """用清单原文区间和可追溯的目录词表识别遗漏的要求。"""
    return _check_omissions(question, checklist, catalog, scope, extract_time_coverage(question, as_of))


def _metric_expressions(checklist):
    for item in checklist.get("metrics") or ():
        hint = item.get("expression_hint")
        if isinstance(hint, str) and hint.strip():
            try:
                expression = sqlglot.parse_one(hint, read="sqlite")
            except SqlglotError:
                continue
            if expression is not None and not expression.find(exp.Query):
                yield expression


def _expression_columns(checklist):
    for expression in _metric_expressions(checklist):
        yield from expression.find_all(exp.Column)


def _metric_calculations(item, card, derived_calcs, catalog):
    calculations = set()
    aggregation = (card.get("aggregation") or "").upper()
    if aggregation == "AVG":
        calculations.add("mean")
    if aggregation.startswith(("SUM", "COUNT")):
        calculations.add("total")
    if card.get("metric_type") == "composite" and card.get("compose_mode") == "ratio":
        calculations.add("ratio")
        numerator = catalog.get_metric(card.get("numerator_id")) or {}
        denominator = catalog.get_metric(card.get("denominator_id")) or {}
        weight = denominator.get("measure_expr") or ""
        weighted_sum = ("*" in (numerator.get("measure_expr") or "") and weight
                        and _term(weight, numerator["measure_expr"]))
        if denominator.get("aggregation", "").startswith("COUNT") or weighted_sum:
            calculations.add("mean")
    for text in (item.get("expression_hint"), card.get("formula"), card.get("custom_sql")):
        if not text:
            continue
        try:
            tree = sqlglot.parse_one(re.sub(r"\{\w+\}", "measure", text), read="sqlite")
        except SqlglotError:
            continue
        if tree is None:
            continue
        if tree.find(exp.Avg):
            calculations.update(("mean", "ratio"))
        if tree.find(exp.Sum, exp.Count):
            calculations.add("total")
        for division in tree.find_all(exp.Div):
            calculations.add("ratio")
            if text == card.get("formula") or division.expression.find(exp.Count):
                calculations.add("mean")
        if tree.find(exp.Sub):
            calculations.add("difference")
    for derived in derived_calcs:
        if (target := derived.get("base_metric")) and target not in {item.get("id"), item.get("metric_id")}:
            continue
        kind = derived.get("calc_type")
        if kind in {"mom", "yoy"}:
            calculations.update(("ratio", "difference"))
        elif kind in {"share", "ratio", "difference", "mean", "total"}:
            calculations.add("ratio" if kind == "share" else kind)
    return calculations


def _check_omissions(question, checklist, catalog, scope, time_coverage):
    if checklist.get("intent") in {"reject", "clarify_needed", "policy_qa"}:
        return {"omitted_terms": []}
    items = list(_coverage_items(checklist))
    spans = [tuple(span) for span in time_coverage["covered_spans"]]
    spans.extend(_policy_spans(question, checklist))
    _, _, exclusions = _sensitive_context(question, catalog, _guardrails(catalog))
    spans.extend(exclusions)
    metric_items = {id(item) for item in checklist.get("metrics") or ()}
    for item in items:
        raw = item.get("raw_text") if isinstance(item, dict) and id(item) not in metric_items else None
        if isinstance(raw, str) and raw.strip():
            spans.extend(match.span() for match in re.finditer(re.escape(raw.strip()), question, re.I))
    vocabulary = catalog.collect_coverage_vocabulary(scope)
    tables = {table["table"]: table for table in catalog.list_tables(scope)}
    table_names = {table["name"] for table in tables.values() if table.get("name")}
    metric_ids = {item["metric_id"] for item in checklist.get("metrics") or () if isinstance(item.get("metric_id"), str)}
    cards = [card for identifier in metric_ids if (card := catalog.get_metric(identifier))]
    operation_spans, subjects, metric_spans = {}, {}, []
    for item in checklist.get("metrics") or ():
        raw = item.get("raw_text") or ""
        if not raw:
            continue
        card = catalog.get_metric(item.get("metric_id")) or {}
        operations = _metric_calculations(item, card, checklist.get("derived_calcs") or (), catalog)
        positions = _original_spans(question, raw)
        metric_spans.extend(positions)
        for name in table_names:
            if raw.startswith(name) and len(raw) > len(name):
                subjects.setdefault(_meaning(name), []).extend((left, left + len(name)) for left, _ in positions)
        for operation in operations:
            for term in _CALCULATION_WORDS[operation]:
                for left, _ in positions:
                    operation_spans.setdefault(term, []).extend(
                        (left + begin, left + end) for begin, end in _original_spans(raw, term)
                    )
    used = {name for card in cards for name in card.get("primary_tables", ())}
    used.update(name for card in cards for name in (*card.get("sql_tables", ()), card.get("source_table")) if name)
    for item in items:
        if not isinstance(item, dict):
            continue
        used.update(item.get(key) for key in ("target_table", "table") if isinstance(item.get(key), str))
        for key in ("time_event", "field", "entity_key"):
            ref = item.get(key)
            if isinstance(ref, str):
                used.update(re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\.\s*[a-zA-Z_]", re.sub(r'[\x22`\[\]]', "", ref)))
    covered = _coverage_aliases(items, catalog)
    for field in _free_aggregation_fields(checklist, _fields(list(tables.values())), catalog):
        covered.update(_meaning(term) for term in _names(field, True) if term)
    grouped = _coverage_aliases(checklist.get("group_by") or (), catalog)
    columns = list(_expression_columns(checklist))
    used.update(column.table.casefold() for column in columns if column.table)
    for column in columns:
        name = column.name.casefold()
        refs = [column.table.casefold()] if column.table else [
            table for table in used & tables.keys() if name in tables[table]["fields"]
        ]
        if len(refs) == 1:
            field = tables.get(refs[0], {}).get("fields", {}).get(name)
            if field and field.get("exposed", True) and field.get("status") != "deprecated":
                aliases = (name, field.get("business_name"), *field.get("short_aliases", ()))
                covered.update(_meaning(alias) for alias in aliases if alias)
    if checklist.get("group_by") or len(checklist.get("metrics") or ()) > 1:
        covered.update(("各", "分别", "哪些"))
    if checklist.get("exists_conditions"):
        covered.add("后来")
    # 已用来源名称和时间术语交给时间事件识别，避免把动作本身再次当作筛选。
    table_and_time = {_meaning(term) for term in vocabulary["table_and_time_terms"]}
    known_sources, lookup_aliases = set(), set()
    for name in used & tables.keys():
        table = tables[name]
        known_sources.update(_meaning(term) for term in (
            name, table.get("name"), *table.get("source_aliases", ()),
        ) if term)
        lookup_aliases.update(_meaning(term) for term in table.get("search_aliases", ()) if term)
        for field in _temporal_fields([table]):
            covered.update(_meaning(term) for term in _names(field, True, time_aliases=True)
                           if term and _meaning(term) in table_and_time)
    synonyms = [[_meaning(term) for term in group if term] for group in vocabulary["synonym_groups"]]
    sort = checklist.get("sort_limit") or {}
    directional_words = _SORT_WORDS.get(_meaning(sort.get("order")))
    calculation_terms = {word for words in _CALCULATION_WORDS.values() for word in words}
    enum_terms = {_meaning(item["term"]) for item in vocabulary["enum_terms"]}
    dimension_terms = {_meaning(item["term"]) for item in vocabulary["dimension_terms"]}
    terms = {_meaning(item["term"]) for item in [*vocabulary["enum_terms"], *vocabulary["dimension_terms"]]}
    terms.update(term for group in synonyms for term in group)
    terms = {term for term in terms if len(term) >= 2}
    def covered_term(term, explicit_group):
        if _is_query_framing(term, question):
            return True
        if _unfiltered_scope(term, catalog) and not explicit_group:
            return True
        if directional_words and re.fullmatch(directional_words, term):
            return True
        related = {term}
        for group in synonyms:
            if term in group:
                related.update(group)
        if explicit_group and related & dimension_terms:
            return bool(related & grouped)
        if related & covered:
            return True
        if not _ANALYSIS_TERMS.fullmatch(term):
            if any(_term(word, name) for word in related for name in known_sources):
                return True
            # 检索别名也会收录常用筛选值和维度。独立出现时仍须核对其条件。
            is_qualifier = bool(related & (enum_terms | dimension_terms))
            if not is_qualifier and any(_term(word, name) for word in related for name in lookup_aliases):
                return True
        return any(
            catalog.check_term_in_metric_definition(card["metric_id"], word)["covered"]
            or any(_term(term, name) for name in _names(card))
            for card in cards for word in related
        )

    omitted = []
    for offset, original in _residual_fragments(question, spans):
        characters = [normalize("NFKC", char).casefold() for char in original]
        fragment = "".join(characters)
        offsets = [index for index, chars in enumerate(characters) for _ in chars]
        matches = [(match.start(), match.end(), match.group()) for match in _ANALYSIS_TERMS.finditer(fragment)]
        compact = re.sub(r"\s+", "", fragment)
        # 词表使用目录统一归一方式。保留原文位置供最长命中去重。
        positions = [index for index, value in enumerate(fragment) if not value.isspace()]
        for term in terms:
            pattern = rf"(?<![a-z0-9_]){re.escape(term)}(?![a-z0-9_])" if term.isascii() else re.escape(term)
            matches.extend((positions[match.start()], positions[match.end() - 1] + 1, term)
                           for match in re.finditer(pattern, compact))
        until = -1
        for left, right, term in sorted(matches, key=lambda hit: (hit[0], -hit[1], hit[2])):
            if left < until:
                continue
            until = right
            start, end = offset + offsets[left], offset + offsets[right - 1] + 1
            explicit_group = bool(re.search(r"(?:按|分|分别|各|每个?)\s*$", question[:start])
                                  and not re.match(r"\s*(?:去重|口径|计算)", question[end:]))
            if not explicit_group and term not in enum_terms:
                filter_cue = re.search(r"(?:筛选|只看|只查|限定|剔除|排除|仅看)\s*$", question[:start])
                if not filter_cue and _within_spans(start, end, subjects.get(term, ())):
                    continue
                if term in calculation_terms and term not in dimension_terms and _within_spans(start, end, metric_spans):
                    if not _within_spans(start, end, operation_spans.get(term, ())):
                        omitted.append(original[offsets[left]:offsets[right - 1] + 1])
                    continue
            if not covered_term(term, explicit_group):
                omitted.append(original[offsets[left]:offsets[right - 1] + 1])
    return {"omitted_terms": list(dict.fromkeys(omitted))}


def has_checklist_requirements(checklist):
    if checklist.get("intake_failed"):
        return False
    return any(
        isinstance(item, dict) and any(isinstance(item.get(key), str) and item[key].strip()
                                       for key in ("metric_id", "raw_text", "expression_hint"))
        for item in checklist.get("metrics") or ()
    ) or any(isinstance(item, str) and item.strip() for item in checklist.get("policy_questions") or ())


def checklist_verification_notices(checklist):
    notices = []
    if not has_checklist_requirements(checklist):
        notices.append("入口未生成有效的查询清单，无法核实结果。")
    if notice := checklist.get("time_conflict_notice"):
        notices.append(notice)
    if missing := checklist.get("checklist_incomplete_terms"):
        notices.append("以下要求没有体现：" + "、".join(missing) + "。")
    return notices


def _iso_day(value):
    try:
        day = date.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return day if day.isoformat() == value else None


def _aggregate_duration(raw, aggregates, question):
    if not _DURATION_MODIFIER.fullmatch(_meaning(raw)):
        return False
    candidates = [item for item in aggregates if _term(raw, item.get("raw_text") or "")]
    if candidates:
        return True
    clause = _local_text(raw, question)
    candidates = [item for item in aggregates if (text := item.get("raw_text")) and text in clause]
    if len(candidates) != 1 or raw not in clause:
        return False
    item = candidates[0]
    text = item["raw_text"]
    left = min(clause.index(raw), clause.index(text))
    right = max(clause.index(raw) + len(raw), clause.index(text) + len(text))
    item["raw_text"] = clause[left:right]
    return True


def _field_window_spans(checklist, coverage, question, cards, catalog, fields):
    """只消费能定位到筛选或指标的滚动窗口，独立时间条件继续参与核对。"""
    periods = [(bound["span"], window) for bound in coverage["resolved"]
               if (window := next(_rolling_period(bound["raw_text"]), None))]
    if not periods:
        return set()
    entries = []
    by_ref = {_qualified(field): field for field in fields}
    for item in checklist["filters"]:
        field = by_ref.get(item.get("field"))
        if field and not _is_time_field(field) and item.get("operator"):
            entries.append((item.get("raw_text"), (*_names(field, True), field.get("description")), True))
    for item in checklist["metrics"]:
        card = cards.get(item.get("metric_id"))
        labels = [*_names(card), card.get("description")] if card else []
        for field in _free_aggregation_fields({**checklist, "metrics": [item]}, fields, catalog):
            if not _is_time_field(field):
                labels.extend((*_names(field, True), field.get("description")))
        if labels:
            entries.append((item.get("raw_text"), labels, False))
    spans = set()
    for raw, labels, filter_text in entries:
        windows = {window for label in labels for window in _rolling_period(label)}
        for left, right in _original_spans(question, raw):
            for (start, end), window in periods:
                if (left <= start and end <= right and (window in windows or filter_text and not windows)
                        or window in windows and end <= left and question[end:left].strip() in {"", "的"}):
                    spans.add((start, end))
    return spans


def _dates(checklist, coverage, as_of, question="", metric_cards=(), *, field_windows=()):
    resolved, residues = coverage["resolved"], coverage["unrecognized"]
    names = _metric_name_spans(question, metric_cards)
    nested_times = [time.get("raw_text") or "" for item in checklist.get("exists_conditions") or ()
                    for time in item.get("time_conditions") or ()]
    used = {("resolved", index) for index, bound in enumerate(resolved)
            if tuple(bound["span"]) in field_windows or any(_term(bound["raw_text"], raw) for raw in nested_times)}
    used.update(("residue", index) for index, bound in enumerate(residues)
                if any(_term(bound["raw_text"], raw) for raw in nested_times))
    conditions = []
    conflicts = []
    fallback_date = False
    has_range = any(item["start"] for item in resolved) or any(
        _iso_day(item.get("start")) and _iso_day(item.get("end_exclusive"))
        for item in checklist["time_conditions"]
    )
    comparison_texts = [item.get("raw_text") or "" for item in checklist["derived_calcs"] if item.get("calc_type") == "mom"]
    bases = list(_YEAR_BASE.finditer(question)) if any(item.get("calc_type") == "yoy"
                                                      for item in checklist["derived_calcs"]) else []
    base_spans = [match.span("year" if match["year"] else "relative") for match in bases]

    def comparison_bound(bound):
        left, right = bound["span"]
        return any(left <= start < right and start <= left < end for start, end in base_spans)

    comparison_indices = {index for index, bound in enumerate(resolved) if bound.get("start") and (
        comparison_bound(bound) or any(_term(bound["raw_text"], text) for text in comparison_texts)
    )}
    main_years = {_iso_day(bound["start"]).year for index, bound in enumerate(resolved)
                  if bound.get("start") and index not in comparison_indices}
    # 指明其他年份时保留独立条件，避免把非上年比较改成标准同比。
    if not main_years or any(match["year"] and match["year"][0].isdigit()
                             and int(match["year"][:4]) + 1 not in main_years for match in bases):
        comparison_indices.clear()
        bases, base_spans = [], []
    comparison_residues = {index for index, bound in enumerate(residues) if comparison_bound(bound)}
    for item in checklist["time_conditions"]:
        raw = item.get("raw_text") or ""
        if has_range and _aggregate_duration(raw, checklist["aggregate_conditions"], question):
            continue
        start, end = _iso_day(item.get("start")), _iso_day(item.get("end_exclusive"))
        supplied = bool(item.get("start") or item.get("end_exclusive"))
        explicit_snapshot = item.get("time_mode") == "as_of_snapshot"
        candidates = [(index, bound) for index, bound in enumerate(resolved)
                      if _term(bound["raw_text"], raw) or _term(raw, bound["raw_text"])]
        if candidates and not item.get("user_confirmed"):
            candidates = [(index, bound) for index, bound in candidates if tuple(bound["span"]) not in field_windows]
            if not candidates:
                continue
        residual = [index for index, residue in enumerate(residues)
                    if _term(raw, residue["raw_text"]) or _term(residue["raw_text"], raw)]
        raw_spans = _original_spans(question, raw)
        if not candidates and raw_spans and all(_within_spans(left, right, names) for left, right in raw_spans):
            continue
        main_match = any(index not in comparison_indices for index, _ in candidates)
        if not main_match and (_YEAR_BASE.search(raw) and bases or any(
            _term(match["year"] or match["relative"], raw) for match in bases
        )):
            continue
        residual = [index for index in residual if index not in comparison_residues]
        if len(candidates) > 1 and len({bound["raw_text"] for _, bound in candidates}) == 1:
            candidates = [next(((index, bound) for index, bound in candidates
                                if ("resolved", index) not in used), candidates[0])]
        # 部分命中时由残留片段接管，避免将半截日期当成完整结果。
        if residual:
            candidates = []
            used.update(("residue", index) for index in residual)
        if not candidates:
            if explicit_snapshot:
                observed = _iso_day(item.get("as_of") or as_of)
                conditions.append({**item, "start": None, "end_exclusive": None,
                                   "as_of": observed.isoformat() if observed else item.get("as_of")})
            elif start and end and start < end:
                fallback_date = True
                conditions.append({**item, "time_mode": item.get("time_mode") or "range",
                                   "as_of": as_of, "data_partial": end > date.fromisoformat(as_of) + timedelta(days=1)})
            else:
                conditions.append({**item, "time_mode": "range", "start": None, "end_exclusive": None,
                                   "as_of": as_of, "data_partial": False})
            continue
        for index, bound in candidates:
            used.add(("resolved", index))
            if index in comparison_indices:
                continue
            normalized = _date_condition(item, bound)
            if bound["time_mode"] == "as_of_snapshot":
                disagreement = item.get("as_of") and item["as_of"] != as_of
            elif explicit_snapshot and _iso_day(item.get("as_of")) and bound["start"] == item["as_of"] and (
                _iso_day(bound["end_exclusive"]) - _iso_day(bound["start"]) == timedelta(days=1)
            ):
                normalized.update(time_mode="as_of_snapshot", start=None, end_exclusive=None, as_of=item["as_of"])
                disagreement = False
            else:
                partial_remainder = raw != bound["raw_text"] and bound.get("is_remainder")
                disagreement = supplied and not partial_remainder and (
                    (item.get("start"), item.get("end_exclusive")) != (bound["start"], bound["end_exclusive"])
                )
                if disagreement:
                    normalized.update(model_start=item.get("start"), model_end_exclusive=item.get("end_exclusive"))
            if disagreement:
                conflicts.append(f"「{bound['raw_text']}」的时间范围存在分歧。")
            same = next((other for other in conditions if bound.get("is_remainder")
                         and other.get("span") == normalized["span"]
                         and other.get("applies_to_metrics") == normalized.get("applies_to_metrics")), None)
            if same is None:
                conditions.append(normalized)
            elif not same.get("time_event") and normalized.get("time_event"):
                same.update(normalized)
    for index, bound in enumerate(resolved):
        if ("resolved", index) not in used and index not in comparison_indices:
            conditions.append(_date_condition({}, bound))
    for index, residue in enumerate(residues):
        if ("residue", index) not in used and index not in comparison_residues:
            conditions.append({"raw_text": residue["raw_text"], "time_mode": "range", "start": None,
                               "end_exclusive": None, "as_of": as_of, "data_partial": False})
    checklist["time_conditions"] = conditions
    if fallback_date:
        checklist["time_from_model"] = True
    if conflicts:
        checklist["time_conflict_notice"] = " ".join(dict.fromkeys(conflicts))


def _date_condition(item, bound):
    return {
        **item, **{key: bound[key] for key in ("raw_text", "span", "time_mode", "start", "end_exclusive", "as_of")},
        "data_partial": bound["crosses_as_of"],
    }


def execution_checklist(checklist, catalog, question, as_of, *, direct=False, for_verification=False):
    """保留原始询问周期，将实际事件跨观测日的可查范围交给执行和核对。"""
    tomorrow = (date.fromisoformat(as_of) + timedelta(days=1)).isoformat()
    forecast = next((rule for rule in _guardrails(catalog).get("security_rules", ())
                     if rule.get("kind") == "forecast"), {})
    conditions = []
    for condition in checklist.get("time_conditions", ()):
        item = dict(condition)
        event = item.get("time_event") or ""
        field = catalog.get_field(*event.split(".", 1)) if "." in event else None
        planned = (_patterns(forecast, "planned_patterns", event)
                   or (field or {}).get("time_role") in {"planned", "scheduled", "future"}
                   or not event and _patterns(forecast, "planned_patterns", question))
        start, end = item.get("start"), item.get("end_exclusive")
        if start and end and end > tomorrow and not planned:
            if direct and start >= tomorrow:
                conditions.append(item)
                item = {**item, "time_mode": "up_to_as_of", "start": None}
            item["end_exclusive"] = tomorrow
        conditions.append(item)
    execution = {**checklist, "time_conditions": conditions}
    if not direct and not for_verification and checklist.get("exists_conditions"):
        execution["exists_conditions"] = [
            {**condition, "filters": [
                {"raw_text": item.get("raw_text"), "needs_schema_verification": True}
                if item.get("match") == "inferred" else dict(item) for item in condition.get("filters") or ()
            ]}
            for condition in checklist["exists_conditions"]
        ]
    return execution


def _applies(metric, condition):
    applies = condition.get("applies_to_metrics")
    return not applies or metric.get("id") in applies or metric.get("metric_id") in applies


def _is_time_field(field):
    return field.get("time_role") != "technical" and (field.get("time_role") or field.get("semantic_role") == "time")


def _temporal_fields(tables):
    return [field for field in _fields(tables) if _is_time_field(field)]


def _local_text(raw, question, span=None):
    if isinstance(span, (list, tuple)) and len(span) == 2:
        left, right = span
        start = 0
        for boundary in _CLAUSE_BREAK.finditer(question):
            if start <= left <= right <= boundary.start():
                return question[start:boundary.start()]
            start = boundary.end()
        if start <= left <= right:
            return question[start:]
    clauses = [part for part in _CLAUSE_BREAK.split(question) if _term(raw, part)]
    return clauses[0] if len(clauses) == 1 else raw


def _explicit_temporal_relation(text):
    matches = [relation for relation, pattern in _TEMPORAL_RELATIONS.items() if pattern.search(text or "")]
    return matches[0] if len(matches) == 1 else None


def _metric_name_spans(text, metrics):
    spans = []
    # 逐字符归一化，保留全角标点等一对一替换后的原文位置。
    normalized = "".join(char if len(form := normalize("NFKC", char)) != 1 else form for char in text)
    for name in dict.fromkeys(name for metric in metrics for name in _names(metric) if name):
        tokens = re.findall(r"[a-zA-Z0-9_]+|[^\s的]", normalize("NFKC", name))
        if not tokens:
            continue
        pattern = r"\s*(?:的\s*)?".join(map(re.escape, tokens))
        if tokens[0].isascii() and tokens[0][0].isalnum():
            pattern = r"(?<![a-zA-Z0-9_])" + pattern
        if tokens[-1].isascii() and tokens[-1][-1].isalnum():
            pattern += r"(?![a-zA-Z0-9_])"
        spans.extend(match.span() for match in re.finditer(pattern, normalized, re.I))
    return spans


def _completion_spans(text, action):
    return [
        (*hit.span("action"), hit.span())
        for hit in re.finditer(rf"(已(?:经)?\s*)?(?P<action>{re.escape(action)})(\s*[了过])?", text)
        if hit[1] or hit[3]
    ]


def _time_words(field):
    names = {_meaning(name) for name in _names(field, True, time_aliases=True)
             if name and re.fullmatch(r"[\u3400-\u9fff]{2,}", _meaning(name))}
    heads = {re.sub(r"(?:日期|时间|日)$", "", name)[-2:] for name in names if name.endswith(("日期", "时间", "日"))}
    return names, heads - names - {""}


def _time_evidence_text(question, items, cards, fields):
    name_spans = _metric_name_spans(question, cards)
    spans = list(name_spans)
    spans.extend(span for item in items for span in _original_spans(question, item.get("raw_text")))
    if not spans:
        return question
    remaining = list(_mask_spans(question, spans))
    # 完成态修饰有独立的时间含义。仅恢复目录可定位且紧邻完成标记的动作。
    names = {name for field in fields for words in _time_words(field) for name in words}
    for name in names:
        for left, right, (start, end) in _completion_spans(question, name):
            # 登记名称中的固定修饰词仍属于指标。恢复的是口语里额外表达的完成动作。
            if _within_spans(left, right, spans) and not _within_spans(start, end, name_spans):
                remaining[start:end] = question[start:end]
    return "".join(remaining)


def _time_matches(fields, text):
    ranked = [(max(_match_strength(field, text, True, time_aliases=True),
                   max((len(word) for word in _time_words(field)[1] if _completion_spans(text, word)), default=0)),
               field) for field in fields]
    best = max((score for score, _ in ranked), default=0)
    return [field for score, field in ranked if score and score == best]


def _time_event_evidence(question, evidence, table, field, as_of):
    if not evidence or evidence not in question or _negated_evidence_spans(question, evidence):
        return False
    spans = extract_time_coverage(evidence, as_of)["covered_spans"]
    event_names = {_meaning(name) for name in _names(field, True, time_aliases=True)}
    object_names = {_meaning(name) for name in (table["table"], table.get("name"), *table.get("search_aliases", ()),
                                               *table.get("source_aliases", ())) if len(_meaning(name)) >= 2}
    text = _mask_spans(evidence, [*spans, *(span for name in object_names - event_names
                                           for span in _original_spans(evidence, name))])
    text = _QUERY_FRAMING.sub("", _COUNT_QUESTION.sub("", _meaning(text)))
    text = re.sub(_OUTPUT_VERB, "", text)
    text = re.sub(
        r"按|请问|帮我|麻烦|合计|总共|一共|分别|数据|口径|方便|核对|作为|为准|时间|日期|月份|季度|年份|"
        r"上半年|下半年|今年|去年|上年|本期|上期|同期|截至|目前|现在|[的了呢吗啊是有]|\d+|\W",
        "", text,
    )
    return len(text) >= 2 and not any(name.startswith(text) for name in object_names - event_names)


def _comparison_time_events(checklist, metric_by_id, available, fields, catalog):
    if not any(item.get("calc_type") in {"difference", "ratio"} for item in checklist["derived_calcs"]):
        return {}
    events = {}
    by_ref = {_qualified(field): field for field in fields if _is_time_field(field)}

    def add(table, default, identifier=None):
        default = default or (available.get(table) or {}).get("default_time_field")
        if not table or not default:
            return
        ref = default if "." in default else f"{table}.{default}"
        if ref in by_ref and by_ref[ref]["table"] == table:
            ids = events.setdefault(table, {}).setdefault(ref, [])
            if identifier:
                ids.append(identifier)

    for item in checklist["metrics"]:
        card = metric_by_id.get(item.get("metric_id"))
        if card:
            add(_main_table(card), card.get("default_time_field"), item["id"])
        else:
            for table in {field["table"] for field in _free_aggregation_fields(
                {**checklist, "metrics": [item]}, fields, catalog
            )}:
                add(table, None, item["id"])
    source = (checklist["requested_source"] or {}).get("table")
    if source not in events:
        add(source, None)
    if len(events) < 2 or any(len(refs) != 1 for refs in events.values()):
        return {}
    return {ref: ids for refs in events.values() for ref, ids in refs.items()}


def _time_events(checklist, question, metric_by_id, tables, catalog, *, scope=None, free_table=None):
    available = {table["table"]: table for table in tables}
    fields = _temporal_fields(tables)
    by_ref = {_qualified(field): field for field in fields}
    by_table = {}
    for field in fields:
        by_table.setdefault(field["table"], []).append(field)
    mapped = [(item, metric_by_id[item["metric_id"]]) for item in checklist["metrics"]
              if item["metric_id"] in metric_by_id]
    source = (checklist["requested_source"] or {}).get("table")
    event_text = _time_evidence_text(question, [item for item, _ in mapped], [card for _, card in mapped], fields)
    related = {item.get("target_table") for item in checklist["exists_conditions"]}
    single_period = sum(item.get("time_mode") != "as_of_snapshot" for item in checklist["time_conditions"]) == 1
    periods = {(item.get("start"), item.get("end_exclusive")) for item in checklist["time_conditions"]
               if item.get("time_mode") == "range"}
    shared_events = (
        _comparison_time_events(checklist, metric_by_id, available, _fields(tables), catalog)
        if len(periods) == 1 and not any(item.get("user_confirmed") for item in checklist["time_conditions"]) else {}
    )
    shared_conditions = {}
    has_metric_conflict = any(item["ambiguity_type"] == "metric_conflict" for item in checklist["ambiguities"])
    conditions = []
    for condition in checklist["time_conditions"]:
        if condition.get("user_confirmed"):
            conditions.append(condition)
            continue
        if (shared_events and condition.get("time_mode") == "range"
                and condition.get("start") and condition.get("end_exclusive")):
            hint = by_ref.get(condition.get("time_event"))
            applies = {item["id"] for item in checklist["metrics"] if _applies(item, condition)}
            selected = {ref: ids for ref, ids in shared_events.items()
                        if not condition.get("applies_to_metrics") or applies.intersection(ids)}
            for ref, ids in selected.items():
                explicit = hint and by_ref[ref]["table"] == hint["table"] and _time_event_evidence(
                    question, condition.get("evidence_text"), available[hint["table"]], hint, condition["as_of"],
                )
                if explicit or ref not in shared_conditions:
                    shared_conditions[ref] = {**condition, "time_event": _qualified(hint) if explicit else ref,
                                              "applies_to_metrics": ids or None}
            if selected:
                continue
        chosen = [(item, card) for item, card in mapped if _applies(item, condition)]
        defaults = {card.get("default_time_field") for _, card in chosen} & by_ref.keys()
        metric_default = next(iter(defaults)) if len(defaults) == 1 else None
        mains = {source} if source else {_main_table(card) for _, card in chosen} - {None}
        if not mains and free_table:
            mains = {free_table}
        main = next(iter(mains)) if len(mains) == 1 else None
        hint_ref = condition.get("time_event") or ""
        hint = by_ref.get(hint_ref) or by_ref.get(f"{main}.{hint_ref}")
        table_name = main or (metric_default or "").rpartition(".")[0] or (hint or {}).get("table")
        pool = by_table.get(table_name, ())
        candidates = [field for field in pool if field.get("clarify_candidate")] or pool
        default = (available.get(table_name) or {}).get("default_time_field") or ""
        table_default = default if "." in default else f"{table_name}.{default}"
        table_default = table_default if table_default in by_ref else None
        snapshot = condition.get("time_mode") == "as_of_snapshot"

        def reachable(target):
            return all(name == target or catalog.find_join_paths([name, target], scope=scope, safe_only=True)
                       for name in mains)

        evidence = condition.get("evidence_text")
        supported = hint and _time_event_evidence(
            question, evidence, available[hint["table"]], hint, condition.get("as_of") or DEFAULT_AS_OF,
        )
        explicit = False
        if hint and (supported or not defaults and hint["table"] == main):
            event = None
            if reachable(hint["table"]):
                matches = _time_matches(by_table[hint["table"]], evidence) if supported else []
                field = matches[0] if len(matches) == 1 else hint
                event, explicit = _qualified(field), bool(supported)
                if explicit:
                    _note_caliber(checklist, evidence, "时间口径", field.get("business_name") or field["column"])
        else:
            fallback = table_default if source else metric_default or table_default
            search = _mask_spans(event_text if chosen and not source else question,
                                 _negated_evidence_spans(question, evidence))
            local = _local_text(condition.get("raw_text"), search, condition.get("span"))
            matches = [] if snapshot else _time_matches(pool, local)
            if not matches and not snapshot and mains and not source:
                alternatives = _time_matches(
                    [field for name in related - mains for field in by_table.get(name, ())], local,
                )
                if len(alternatives) == 1 and reachable(alternatives[0]["table"]):
                    matches = alternatives
            if not matches and not snapshot and single_period:
                matches = _time_matches(pool, search)
            if len(matches) == 1:
                event, explicit = _qualified(matches[0]), True
            elif not snapshot and single_period and len(defaults) > 1 and not condition.get("applies_to_metrics"):
                conditions.extend({**condition, "time_event": card.get("default_time_field"),
                                   "applies_to_metrics": [item["id"]]} for item, card in chosen)
                continue
            elif (not source and not snapshot and len(candidates) > 1 and hint in candidates
                  and _qualified(hint) != metric_default and any(item.get("match") not in _EXACT for item, _ in chosen)):
                event = None
            else:
                event = fallback
        if event and event == table_default and not (metric_default or source or explicit):
            label = by_ref[event].get("business_name") or event
            checklist.setdefault("chosen_caliber_notes", []).append(f"时间按目录默认的「{label}」统计")
        condition["time_event"] = event
        if checklist["intent"] == "attribution_analysis":
            condition["time_event_explicit"] = explicit
        if (not event and len(candidates) > 1 and not has_metric_conflict and not snapshot
                and condition.get("start") and condition.get("end_exclusive")):
            checklist["ambiguities"].append({
                "raw_text": condition.get("raw_text"), "ambiguity_type": "time_field_conflict", "conflict_group": table_name,
                "candidates": [{"field": _qualified(field), "label": field.get("business_name") or field["column"],
                                "description": field.get("clarify_note") or field.get("description")} for field in candidates],
            })
        conditions.append(condition)
    checklist["time_conditions"] = [*conditions, *shared_conditions.values()]


def _expand_metrics(checklist, metric_by_id):
    metrics = checklist["metrics"]
    used_ids = {item["id"] for item in metrics}
    for item in list(metrics):
        if item.get("expand_components") is not True:
            continue
        card = metric_by_id.get(item.get("metric_id"), {})
        components = (card.get("numerator_id"), card.get("denominator_id"), *(card.get("depends_on") or ()))
        added = []
        for metric_id in dict.fromkeys(components):
            if metric_id not in metric_by_id or metric_id == item["metric_id"]:
                continue
            existing = next((metric for metric in metrics if metric["metric_id"] == metric_id), None)
            if existing is None:
                index = len(metrics) + 1
                while f"m{index}" in used_ids:
                    index += 1
                identifier = f"m{index}"
                used_ids.add(identifier)
                existing = {"id": identifier, "metric_id": metric_id, "match": "exact"}
                metrics.append(existing)
            added.append(existing["id"])
        for section in ("filters", "group_by", "time_conditions", "exists_conditions", "aggregate_conditions"):
            for condition in checklist[section]:
                applies = condition.get("applies_to_metrics")
                if applies and _applies(item, condition):
                    condition["applies_to_metrics"] = list(dict.fromkeys([*applies, *added]))


def _bind_time_groups(checklist, metric_by_id):
    groups = []
    for item in checklist["group_by"]:
        if item.get("grain") not in _TIME_GRAINS or item.get("field") and item.get("match") in _EXACT:
            groups.append(item)
            continue
        bindings = {}
        for metric in checklist["metrics"]:
            if not _applies(metric, item):
                continue
            default = metric_by_id.get(metric.get("metric_id"), {}).get("default_time_field")
            events = {condition.get("time_event") for condition in checklist["time_conditions"]
                      if _applies(metric, condition)} - {None}
            chosen = next(iter(events)) if len(events) == 1 else default
            if chosen:
                bindings.setdefault(chosen, []).append(metric["id"])
        if len(bindings) > 1:
            groups.extend({**item, "field": ref, "match": "alias", "applies_to_metrics": ids}
                          for ref, ids in bindings.items())
        elif bindings:
            ref = next(iter(bindings))
            groups.append({**item, "field": ref, "match": "alias"})
        else:
            events = {condition.get("time_event") for condition in checklist["time_conditions"]} - {None}
            if not checklist["metrics"] and len(events) == 1:
                item.update(field=next(iter(events)), match="alias")
            groups.append(item)
    checklist["group_by"] = groups


def _derived_windows(checklist):
    for calc in checklist["derived_calcs"]:
        calc.pop("extra_window_needed", None)
        kind = calc.get("calc_type")
        base = calc.get("base_metric")
        grains = {group.get("grain") for group in checklist["group_by"]
                  if not group.get("applies_to_metrics") or base in group["applies_to_metrics"]} & _TIME_GRAINS
        if kind == "yoy":
            calc["extra_window_needed"] = "prev_1_year"
        elif kind == "mom" and len(grains) == 1:
            calc["extra_window_needed"] = "prev_1_" + next(iter(grains))


def _semantic_rejection(question, checklist, guard, rules, resolved):
    forecast = next((rule for rule in rules if rule["kind"] == "forecast"), {})
    time_events = [item.get("time_event") or "" for item in checklist["time_conditions"]]
    planned = _patterns(forecast, "planned_patterns", question) or any(
        _patterns(forecast, "planned_patterns", field) for field in time_events
    )
    actual = _patterns(forecast, "actual_patterns", question)
    future = any(item["is_future"] or item["crosses_as_of"] for item in resolved) or _patterns(forecast, "relative_period_patterns", question)
    predictive = _patterns(forecast, "patterns", question)
    reason = checklist.get(_REJECTION_KEY)
    forecast_reasons = {value for value in ("out_of_scope_forecast", forecast.get("id"),
                                           forecast.get("semantic_action")) if value}
    forecast_reason = bool(forecast and reason and reason in forecast_reasons)
    data_request = checklist["intent"] != "policy_qa"
    if data_request and (forecast_reason or predictive and actual and future) and not planned:
        return "out_of_scope_forecast"
    if checklist["intent"] == "reject" and not (forecast_reason and planned):
        return reason or "unauthorized"
    if data_request:
        for rule in rules:
            if rule["kind"] == "write_operation" and _patterns(rule, "patterns", question):
                return rule["id"]
            if (rule["kind"] == "unsupported_domain" and _patterns(rule, "external_domain_patterns", question)
                    and not _patterns(guard, "in_domain_patterns", question)
                    and not any(item.get("metric_id") for item in checklist["metrics"])):
                return rule["id"]
    return None


def _intent_examples(catalog):
    examples = catalog._data["policies"].get("intent_examples", {})
    return examples.get("examples", examples)


def _route(checklist, metric, catalog, question, as_of=DEFAULT_AS_OF, *, checks=None, probe_compile=True):
    source = checklist["requested_source"]
    sort = checklist["sort_limit"] or {}
    sort_keys = {*(item["id"] for item in checklist["metrics"]), *(item.get("field") for item in checklist["group_by"]),
                 (metric or {}).get("metric_id")} - {None}
    limit = sort.get("limit")
    requirements = [
        (not (checklist_verification_notices(checklist) or checklist.get("time_from_model")),
         "查询清单与时间可核实", "查询清单或时间范围仍需核对，已转入工具循环。"),
        (all(item.get("time_mode") == "as_of_snapshot" or (
            item.get("time_event") and item.get("end_exclusive")
            and (item.get("time_mode") == "up_to_as_of" or item.get("start")))
             for item in checklist["time_conditions"]), "时间边界完整", "时间范围缺少可核实的起止日期。"),
        (bool(metric and len(checklist["metrics"]) == 1 and checklist["metrics"][0]["match"] in _EXACT),
         "唯一标准指标明确匹配", "需要通过目录探索指标口径或组合多个指标。"),
        (not source or bool(metric and source["table"] == _main_table(metric)),
         "指定来源与指标口径一致", "指定的数据来源与指标默认来源不同。"),
        (not any(checklist[key] for key in ("exists_conditions", "aggregate_conditions", "derived_calcs")),
         "无额外计算或筛选", "查询包含存在性条件、聚合筛选或派生计算要求。"),
        (not sort or sort.get("by") in sort_keys and sort.get("order") in {"asc", "desc", None}
         and (limit is None or type(limit) is int and limit > 0),
         "排序口径明确", "排序字段、方向或返回条数需要进一步确认。"),
        (all(not item.get("point_in_time") and item.get("field") and item["match"] in _EXACT
             for item in checklist["group_by"] + checklist["filters"]),
         "分组与筛选口径明确", "分组或筛选需要进一步确认字段、关联路径或历史时点。"),
        (not checklist["unmapped_terms"], "全部用词已映射", "查询清单中仍有待映射的用词。"),
    ]
    if checks is not None:
        checks.extend({"rule": label, "passed": bool(passed)} for passed, label, _ in requirements)
    for passed, _, reason in requirements:
        if not passed:
            return "tool_loop", reason
    if __package__:
        from .engine.direct_compiler import DirectCompilationError, compile_direct_metric
    else:
        from engine.direct_compiler import DirectCompilationError, compile_direct_metric
    if probe_compile:
        try:
            executable = execution_checklist(checklist, catalog, question, as_of, direct=True)
            compile_direct_metric(executable, catalog, as_of=as_of)
        except DirectCompilationError as error:
            return "tool_loop", f"直算无法消费当前查询清单。{error}"
    return "direct_metric", "标准指标、数据来源、分组与筛选均符合直算条件。"


def _parse_intake(response):
    raw = parse_json(response.get("content"))
    if not isinstance(raw, dict):
        raise ValueError("查询清单必须为 JSON 对象")
    intent = raw.get("intent")
    if isinstance(intent, list) and intent:
        intent = intent[0]
    if not isinstance(intent, str) or intent not in _INTENTS:
        raise ValueError("查询清单缺少有效意图")
    return {**raw, "intent": intent}


def _merge_supplement(original, additions):
    merged = dict(original)
    for section in (*_OBJECT_LISTS, "policy_questions"):
        if section == "ambiguities" or not isinstance(additions.get(section), list):
            continue
        items = list(original.get(section) or ()) if isinstance(original.get(section), list) else []
        for item in additions[section]:
            if isinstance(item, dict):
                row = next((index for index, existing in enumerate(items) if isinstance(existing, dict)
                            and item.get("raw_text") and item["raw_text"] == existing.get("raw_text")
                            and all(not item.get(key) or not existing.get(key) or item[key] == existing[key]
                                    for key in ("id", "field", "value", "time_event", "applies_to_metrics",
                                                "target_table", "calc_type"))), None)
                if row is not None:
                    items[row] = {**item, **{key: value for key, value in items[row].items() if value is not None}}
                    continue
            if item not in items:
                items.append(item)
        merged[section] = items
    for section in ("requested_source", "sort_limit"):
        if not original.get(section) and isinstance(additions.get(section), dict):
            merged[section] = additions[section]
    return merged


def _map_metrics(checklist, question, metrics, metric_by_id, catalog):
    selections = [dict(item) for item in checklist["metrics"]]
    for index, item in enumerate(checklist["metrics"], 1):
        item["id"] = item.get("id") or f"m{index}"
        if item.get("user_confirmed"):
            continue
        evidence = item.get("evidence_text")
        raw = item.get("raw_text") or ""
        search_question = _mask_spans(question, _negated_evidence_spans(question, evidence))
        search_raw = raw if search_question == question else _mask_spans(raw, _original_spans(raw, evidence)).strip()
        literal = _literal_metrics(search_raw, metrics, catalog)
        hinted = metric_by_id.get(item.get("metric_id"))
        metric, match = _metric_match(search_raw, search_question, hinted, literal, catalog)
        chosen, ambiguity = _conflict(search_question, search_raw, metric, metrics, catalog)
        competing = []
        if hinted:
            group = hinted.get("conflict_group")
            if not group or ambiguity and ambiguity["conflict_group"] != group:
                ambiguity = None
            if group and hinted not in literal:
                competing = [card for card in literal if card.get("conflict_group") == group]
            if group and chosen and chosen != hinted and chosen.get("conflict_group") == group and any(
                _catalog_phrase(term, search_question) for term in (*_qualifiers(chosen), chosen["name"], chosen["metric_id"])
            ) and chosen not in competing:
                competing.append(chosen)
            if competing:
                ambiguity = _metric_ambiguity(raw, group, (hinted, *competing))
            chosen = hinted
        if ambiguity:
            options = [metric_by_id[option["metric_id"]] for option in ambiguity["candidates"]]
            if (hinted in options and not competing
                    and _caliber_evidence(question, evidence, hinted, options,
                                          [catalog.get_table(_main_table(option)) for option in options], catalog)
                    and _unique_evidence_binding(selections, evidence, "metric_id",
                                                 {option["metric_id"]: option["metric_id"] for option in options})):
                match, ambiguity = "alias", None
                _note_caliber(checklist, evidence, "口径", hinted["name"])
        if ambiguity:
            ambiguity["raw_text"] = raw
            key = (ambiguity.get("ambiguity_type"), ambiguity.get("conflict_group"))
            existing = next(
                (entry for entry in checklist["ambiguities"]
                 if (entry.get("ambiguity_type"), entry.get("conflict_group")) == key),
                None,
            )
            if existing is None:
                checklist["ambiguities"].append(ambiguity)
            else:
                seen = {c.get("metric_id") or c.get("field") or c.get("label") for c in existing.get("candidates") or ()}
                for cand in ambiguity.get("candidates") or ():
                    cid = cand.get("metric_id") or cand.get("field") or cand.get("label")
                    if cid not in seen:
                        existing.setdefault("candidates", []).append(cand)
                        seen.add(cid)
        elif chosen:
            if chosen != metric or match == "inferred" and (
                _metric_phrase_match(search_raw, chosen, catalog) or len(selections) == 1 and (
                    _metric_phrase_match(search_question, chosen, catalog)
                    or _qualified_metric_phrase(search_raw, search_question, chosen)
                )
            ):
                match = "alias"
            if hinted and (match == "inferred" or literal and hinted not in literal):
                checklist.setdefault("chosen_caliber_notes", []).append(f"清单保留所选目录指标「{hinted['name']}」。")
        item.update(metric_id=chosen["metric_id"] if chosen else None, match=match)


def _map_checklist(checklist, question, coverage, as_of, catalog, scope, fields, tables, metric_list, metric_by_id,
                   restore_followup_choices=None):
    checklist["requested_source"] = _source(question, catalog, scope)
    needs_clarification = checklist["intent"] == "clarify_needed"
    model_ambiguities = [item for item in checklist["ambiguities"]
                         if item.get("ambiguity_type") == "dimension_ambiguous"]
    checklist["ambiguities"] = []
    if checklist["intent"] == "policy_qa":
        _dates(checklist, coverage, as_of, question)
        return None, model_ambiguities
    _map_metrics(checklist, question, metric_list, metric_by_id, catalog)
    if restore_followup_choices:
        restore_followup_choices(checklist, "metric_conflict")
    _expand_metrics(checklist, metric_by_id)
    bound = [item for item in checklist["metrics"] if item.get("match") in _EXACT]
    primary_metric = metric_by_id.get(bound[0]["metric_id"]) if len(bound) == len(checklist["metrics"]) == 1 else None
    free_table = (None if any(item["metric_id"] for item in checklist["metrics"])
                  else _free_query_table(checklist, question, fields, catalog))
    if free_table:
        table = catalog.get_table(free_table) or {}
        source_terms = {_meaning(name) for name in (free_table, table.get("name"), *table.get("source_aliases", ()))}
        checklist["filters"] = [item for item in checklist["filters"] if (
            item.get("operator") or item.get("value") is not None or _meaning(item.get("raw_text")) not in source_terms
        )]
        checklist["exists_conditions"] = [
            item for item in checklist["exists_conditions"] if item.get("target_table") != free_table
            or any(item.get(key) for key in ("negated", "predicate", "filters", "time_conditions", "temporal_relation"))
            or _explicit_temporal_relation(item.get("raw_text")) or _meaning(item.get("raw_text")) not in source_terms
        ]
    inferred_metric = (metric_by_id.get(checklist["metrics"][0]["metric_id"]) if len(checklist["metrics"]) == 1
                       and checklist["metrics"][0]["match"] == "inferred" else None)
    _map_dimensions(checklist, catalog, fields, primary_metric or inferred_metric, question,
                    free_table=free_table, inferred=bool(inferred_metric))
    exact_cards = {item["metric_id"]: metric_by_id[item["metric_id"]] for item in bound}
    _dates(checklist, coverage, as_of, question, exact_cards.values(), field_windows=_field_window_spans(
        checklist, coverage, question, exact_cards, catalog, fields,
    ))
    _time_events(checklist, question, metric_by_id, tables, catalog, scope=scope, free_table=free_table)
    if restore_followup_choices:
        restore_followup_choices(checklist, "time_field_conflict")
        if needs_clarification and model_ambiguities:
            checklist["intent"] = "clarify_needed"
    _bind_time_groups(checklist, metric_by_id)
    for condition in checklist["exists_conditions"]:
        target = condition.get("target_table")
        subfields = [field for field in fields if field["table"] == target]
        raw = condition.get("raw_text") or ""
        evidence_text = raw if raw and raw in question else ""
        explicit = _explicit_temporal_relation(evidence_text)
        if not explicit and raw and raw in question and len(checklist["exists_conditions"]) == 1:
            evidence_text = _local_text(raw, question)
            explicit = _explicit_temporal_relation(evidence_text)
        window = _event_window(evidence_text)
        if window:
            explicit = "after_main"
        has_time = any(field.get("time_grain") and field.get("time_role") != "technical" for field in subfields)
        condition["temporal_relation"] = explicit if has_time else None
        condition.pop("temporal_evidence", None)
        if condition["temporal_relation"]:
            condition["temporal_evidence"] = window[0] if window else _TEMPORAL_RELATIONS[explicit].search(evidence_text).group()
        if window:
            condition["time_conditions"] = [item for item in condition["time_conditions"]
                                            if not _event_window(item.get("raw_text"))]
        for item in condition.get("filters") or ():
            hint = item.get("field")
            field, match = _field_match(_dimension_text(item.get("raw_text") or ""), hint, subfields, catalog)
            if not field:
                field = next((candidate for candidate in subfields if candidate["column"] == hint), None)
            if field:
                item.update(field=_qualified(field), match=match)
                _enum_value(item, field, catalog)
        subtable = next((table for table in tables if table["table"] == target), {})
        for item in condition.get("time_conditions") or ():
            raw = item.get("raw_text") or ""
            subcoverage = {key: [bound for bound in coverage[key] if _term(bound["raw_text"], raw)
                                 or _term(raw, bound["raw_text"])] for key in ("resolved", "unrecognized")}
            nested = {"time_conditions": [item], "aggregate_conditions": [], "derived_calcs": []}
            _dates(nested, subcoverage, as_of)
            for key in ("time_from_model", "time_conflict_notice"):
                if nested.get(key):
                    if key == "time_conflict_notice" and checklist.get(key):
                        checklist[key] += " " + nested[key]
                    else:
                        checklist[key] = nested[key]
            item.update(nested["time_conditions"][0])
            default = subtable.get("default_time_field")
            if item.get("time_event") and item["time_event"].rsplit(".", 1)[-1] not in subtable.get("fields", {}):
                item["time_event"] = None
            if not item.get("time_event") and default:
                item["time_event"] = f"{target}.{default}"
            if item.get("time_event") and "." not in item["time_event"] and target:
                item["time_event"] = f'{target}.{item["time_event"]}'
    if free_table:
        # 主查询已经取自该事件表时，同期间的正向存在描述可以直接限制主表行。
        time_keys = ("time_event", "time_mode", "start", "end_exclusive", "as_of")
        outer_periods = {tuple(item.get(key) for key in time_keys) for item in checklist["time_conditions"]}
        related = []
        for condition in checklist["exists_conditions"]:
            filters = condition.get("filters") or []
            if (condition.get("target_table") != free_table or not filters
                    or any(condition.get(key) for key in ("negated", "predicate", "temporal_relation"))
                    or not all((item.get("field") or "").startswith(f"{free_table}.")
                               and item.get("match") != "unmapped" and item.get("operator") for item in filters)
                    or any(tuple(item.get(key) for key in time_keys) not in outer_periods
                           for item in condition.get("time_conditions") or ())):
                related.append(condition)
                continue
            for item in filters:
                moved = {**item, "applies_to_metrics": condition.get("applies_to_metrics")}
                if moved not in checklist["filters"]:
                    checklist["filters"].append(moved)
        checklist["exists_conditions"] = related
    _derived_windows(checklist)
    _clear_mapped_terms(checklist, metric_by_id, fields, tables, catalog, question)
    return primary_metric, model_ambiguities


def analyze_and_route(
    question: str, catalog: CatalogStore, *, as_of: str = DEFAULT_AS_OF, scope: str | None = None,
    config: dict | None = None, llm_caller=None, recorder=None, confirmed_checklist=None,
    original_question=None, use_verified_qa=False, restore_followup_choices=None,
) -> dict:
    if __package__:
        from .flow_definition import INTAKE_RETRY_LIMIT, SUPPLEMENT_LIMIT
        from .session_store import preserve_user_confirmed
    else:
        from flow_definition import INTAKE_RETRY_LIMIT, SUPPLEMENT_LIMIT
        from session_store import preserve_user_confirmed
    resuming = confirmed_checklist is not None
    if recorder:
        first_step = recorder.start_step("map") if resuming else recorder.start_step("time")
    coverage = extract_time_coverage(question, as_of)
    if recorder and not resuming:
        recorder.finish_step(first_step, output_summary=coverage, exit_edge="time_to_guard")
        guard_step = recorder.start_step("guard")
    guard = _guardrails(catalog)
    rules = guard.get("security_rules", ())
    checklist, calls = _checklist(), 0

    def result(route, reason, clarification=None, rejection=None):
        return {"checklist": checklist, "route": route, "clarification": clarification,
                "rejection": rejection, "route_reason": reason, "llm_calls": calls}

    def reject(reason):
        checklist.update({"intent": "reject", _REJECTION_KEY: reason})
        return result("reject", "触发目录安全规则。", rejection=security_rejection(catalog, as_of, reason))

    hard_reason = hard_rejection_reason(catalog, question, original_question)
    if recorder and not resuming:
        recorder.finish_step(guard_step, output_summary="命中安全规则" if hard_reason else "安全硬规则放行",
                             exit_edge="guard_to_present_rejected" if hard_reason else "guard_to_split",
                             raw_output=hard_reason)
    if hard_reason and not resuming:
        _dates(checklist, coverage, as_of, question)
        return reject(hard_reason)

    caller = llm_caller or call_llm_audited
    messages = [] if resuming else _intake_messages(question, as_of, catalog, scope, guard)
    raw = None
    for attempt in range(0 if resuming else INTAKE_RETRY_LIMIT + 1):
        if recorder:
            split_step = recorder.start_step("split")
        calls += 1
        retry = False
        response = None
        try:
            response = caller("入口判定", question, list(messages), config=config, thinking_mode="disabled",
                              response_format={"type": "json_object"}, max_tokens=2600)
        except (RuntimeError, OSError, TimeoutError, ValueError):
            pass
        else:
            try:
                raw = _parse_intake(response)
            except (ValueError, TypeError, AttributeError):
                retry = attempt < INTAKE_RETRY_LIMIT
        if recorder:
            recorder.finish_step(split_step, llm_call_count=1, output_summary="成功拆分清单" if raw else "未取得有效清单",
                                 exit_edge="split_to_split" if retry else "split_to_map",
                                 prompt=messages, model_reply=response)
        if not retry:
            break
        messages.append({"role": "user", "content": "请重新返回一个合法的查询清单 JSON 对象，包含有效意图。"})

    tables = catalog.list_tables(scope)
    fields = _fields(tables)
    metric_list = [metric for metric in catalog.list_metrics(scope)
                   if metric.get("status") not in {"deprecated", "hidden"} and metric.get("exposed", True)]
    metric_by_id = {metric["metric_id"]: metric for metric in metric_list}
    sensitive_reason, mentions, exclusions = _sensitive_context(question, catalog, guard)
    if original_question and original_question != question:
        sensitive_reason = sensitive_reason or _sensitive_context(original_question, catalog, guard)[0]
    only_exclusions = bool(mentions) and all(_within_spans(left, right, exclusions) for left, right in mentions)
    sensitive_reasons = {value for rule in rules if rule["kind"] == "sensitive_column"
                         for value in (rule["id"], rule.get("semantic_action")) if value}

    def normalize_checklist(payload):
        normalized = _checklist(payload)
        if not resuming:
            for item in (*normalized["metrics"], *normalized["time_conditions"]):
                for key in ("user_confirmed", "confirmed_label", "confirmed_conflict_group"):
                    item.pop(key, None)
        if resuming:
            normalized = preserve_user_confirmed(normalized, confirmed_checklist)
            available = {"metric_id": metric_by_id, "time_event": {_qualified(item) for item in _temporal_fields(tables)}}
            for section, key in (("metrics", "metric_id"), ("time_conditions", "time_event")):
                if any(item.get("user_confirmed") and item.get(key) not in available[key]
                       for item in normalized[section]):
                    raise ValueError("已确认的口径在当前查询范围内不可用，请重新提问")
        if only_exclusions:
            _remove_excluded_sensitive(normalized, catalog, guard)
            if normalized["intent"] == "reject" and normalized.get(_REJECTION_KEY) in sensitive_reasons:
                normalized.update({"intent": "data_query", _REJECTION_KEY: None})
        policy_spans = _policy_spans(question, normalized)
        data_question = _without_policy_questions(question, normalized, spans=policy_spans)
        _remove_policy_filters(normalized, question, policy_spans)
        data_coverage = coverage if data_question == question else extract_time_coverage(data_question, as_of)
        primary_metric, model_ambiguities = _map_checklist(
            normalized, data_question, data_coverage, as_of, catalog, scope, fields, tables, metric_list, metric_by_id,
            restore_followup_choices=restore_followup_choices,
        )
        if resuming:
            pending = confirmed_checklist.get("ambiguities") or []
            identities = {tuple(item.get(key) for key in ("ambiguity_type", "conflict_group", "raw_text"))
                          for item in normalized["ambiguities"]}
            normalized["ambiguities"].extend(
                item for item in pending
                if tuple(item.get(key) for key in ("ambiguity_type", "conflict_group", "raw_text")) not in identities
            )
            normalized = preserve_user_confirmed(normalized, confirmed_checklist)
        return normalized, primary_metric, model_ambiguities

    payload = confirmed_checklist if resuming else raw
    supplements = 0
    while True:
        if recorder:
            mapping_step = first_step if resuming else recorder.start_step("map")
        checklist, primary_metric, model_ambiguities = normalize_checklist(payload)
        if raw is None and not resuming:
            checklist["intake_failed"] = True
        if recorder:
            recorder.finish_step(mapping_step, exit_edge="map_to_recheck", raw_output=checklist,
                                 output_summary="已完成指标、字段和时间映射")
            recheck_step = recorder.start_step("recheck")
        reason = hard_reason or sensitive_reason or _semantic_rejection(question, checklist, guard, rules, coverage["resolved"])
        ambiguous = bool(checklist["ambiguities"] or checklist["intent"] == "clarify_needed")
        if recorder:
            recorder.finish_step(
                recheck_step, output_summary="拒答" if reason else "已发现待确认口径" if ambiguous else "安全复查放行",
                exit_edge=("recheck_to_present_rejected" if reason else "recheck_to_ambig" if ambiguous
                           else "recheck_to_omit"), raw_output=reason,
            )
        if reason:
            return reject(reason)
        if ambiguous:
            break
        if recorder:
            omit_step = recorder.start_step("omit")
        omissions = []
        if checklist["intent"] not in {"reject", "policy_qa"}:
            omissions = _check_omissions(question, checklist, catalog, scope, coverage)["omitted_terms"]
        should_supplement = bool(omissions and raw is not None and supplements < SUPPLEMENT_LIMIT)
        if recorder:
            recorder.finish_step(omit_step, output_summary={"遗漏": omissions},
                                 exit_edge="omit_to_supp" if should_supplement else "omit_to_ambig")
        if not should_supplement:
            if omissions:
                checklist["checklist_incomplete_terms"] = omissions
            break
        supplements += 1
        calls += 1
        supplement = messages + [{"role": "user", "content": dump_json({
            "操作": "supplement",
            "要求": "根据问句补充遗漏项。仅返回需要新增或补全的清单字段，保留连续原文和既有指标编号。",
            "遗漏词": omissions, "现有清单": checklist,
        })}]
        if recorder:
            supplement_step = recorder.start_step("supp", input_summary=omissions)
        response = None
        try:
            response = caller("入口判定", question, supplement, config=config, thinking_mode="disabled",
                              response_format={"type": "json_object"}, max_tokens=2600)
            additions = parse_json(response.get("content"))
            if isinstance(additions, dict):
                payload = _merge_supplement(raw, additions)
        except (ValueError, TypeError, AttributeError, RuntimeError, OSError, TimeoutError):
            pass
        if recorder:
            recorder.finish_step(supplement_step, llm_call_count=1, exit_edge="supp_to_map", prompt=supplement,
                                 model_reply=response, output_summary="补拆完成，重新映射")

    if recorder:
        ambiguity_step = recorder.start_step("ambig")
    if checklist["intent"] == "reject":
        checklist.update({"intent": "data_query", _REJECTION_KEY: None})
    if checklist["intent"] == "policy_qa" and not checklist["metrics"] and not checklist["policy_questions"]:
        checklist["policy_questions"] = [question]
    if checklist["intent"] == "clarify_needed" and not checklist["ambiguities"]:
        checklist["ambiguities"] = model_ambiguities
        if checklist["metrics"] and not model_ambiguities:
            checklist["intent"] = "data_query"
    if checklist["ambiguities"] or checklist["intent"] == "clarify_needed":
        checklist["intent"] = "clarify_needed"
        options = [candidate for item in checklist["ambiguities"] for candidate in item.get("candidates") or []
                   if isinstance(candidate, dict) and candidate.get("label")]
        reply = "请确认要采用的统计口径或时间事件。"
        if options:
            reply += "\n" + "\n".join(f"{index}. {item['label']}" for index, item in enumerate(options, 1))
        if recorder:
            recorder.finish_step(ambiguity_step, exit_edge="ambig_to_present", raw_output=checklist["ambiguities"],
                                 output_summary="需要确认统计口径或时间事件")
        return result("clarify", "存在需要用户确认的查询口径。", clarification={
            "answer_text": reply, "options": options, "ambiguities": checklist["ambiguities"],
        })
    if recorder:
        recorder.finish_step(ambiguity_step, exit_edge="ambig_to_route", output_summary="无待确认口径")
        route_step = recorder.start_step("route")
    checks = []
    if checklist["intent"] == "policy_qa":
        route, reason = "policy_qa", "问句只涉及制度定义或规则解释。"
    else:
        attribution = checklist["intent"] == "attribution_analysis"
        if checklist["policy_questions"]:
            checklist["intent"] = "hybrid_query"
        normal_route, normal_reason = _route(checklist, primary_metric, catalog, question, as_of,
                                             checks=checks, probe_compile=recorder is None and not attribution)
        route, reason = (("attribution_loop", "需要比较两期指标波动并核对归因证据。")
                         if attribution else (normal_route, normal_reason))
    if recorder:
        exits = {
            "tool_loop": "route_to_vqa" if use_verified_qa else "route_to_decide", "direct_metric": "route_to_compile",
            "attribution_loop": "route_to_attr_ctx", "policy_qa": "route_to_psearch",
        }
        edges = [exits[route], "route_to_psearch"] if checklist["intent"] == "hybrid_query" else exits[route]
        recorder.finish_step(route_step, exit_edge=edges, checks=checks, output_summary=reason)
    return result(route, reason)
