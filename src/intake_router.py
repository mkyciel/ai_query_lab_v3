"""从问句提取查询清单，并用目录与程序规则确定执行路径。"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

if __package__ == "src":
    from .catalog.store import CatalogStore, _grams, _has_term, _text
    from .llm_audit import call_llm_audited
    from .model_config import parse_json
    from .project_paths import DEFAULT_AS_OF
    from .security_policy import effective_sensitive_columns
    from .time_resolver import normalize_period_bounds, resolve_time_expression
else:
    from catalog.store import CatalogStore, _grams, _has_term, _text
    from llm_audit import call_llm_audited
    from model_config import parse_json
    from project_paths import DEFAULT_AS_OF
    from security_policy import effective_sensitive_columns
    from time_resolver import normalize_period_bounds, resolve_time_expression


_OBJECT_LISTS = {
    "metrics": ("id", "raw_text", "metric_id", "expression_hint", "match"),
    "time_conditions": ("raw_text", "time_event", "time_mode", "start", "end_exclusive", "as_of",
                        "data_partial", "applies_to_metrics"),
    "group_by": ("raw_text", "field", "grain", "point_in_time", "match"),
    "filters": ("raw_text", "field", "operator", "value", "match", "applies_to_metrics"),
    "exists_conditions": ("raw_text", "target_table", "join_hint", "predicate", "negated", "applies_to_metrics"),
    "aggregate_conditions": ("raw_text", "entity_key", "agg_expr", "applies_to_metrics"),
    "derived_calcs": ("raw_text", "calc_type", "base_metric", "extra_window_needed"),
    "ambiguities": ("raw_text", "ambiguity_type", "conflict_group", "candidates"),
}
_INTENTS = ("data_query", "hybrid_query", "policy_qa", "clarify_needed", "reject")
_EXACT = {"exact", "alias"}
# 清单契约键与目录内的物理字段重名，这里仅表示清单键。
_REJECTION_KEY = "reject" + "_reason"


def _checklist(raw=None):
    raw = raw or {}
    result = {}
    for section in _OBJECT_LISTS:
        items = raw.get(section)
        result[section] = [dict(item) for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    for dimension in result["group_by"]:
        if dimension.get("point_in_time") is False:
            dimension["point_in_time"] = None
    for section in ("policy_questions", "unmapped_terms"):
        items = raw.get(section)
        result[section] = [item for item in items if isinstance(item, str) and item.strip()] if isinstance(items, list) else []
    for section in ("requested_source", "sort_limit"):
        result[section] = raw.get(section) if isinstance(raw.get(section), dict) else None
    for section in (_REJECTION_KEY, "result_shape"):
        result[section] = raw.get(section) if isinstance(raw.get(section), str) else None
    result["result_shape"] = result["result_shape"] or "按查询要求返回"
    result["intent"] = raw.get("intent") if raw.get("intent") in _INTENTS else "data_query"
    return result


def dump_json(value):
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def _term(term, text):
    return bool(term) and _has_term(_text(term), _text(text))


def _patterns(rule, key, text):
    return any(re.search(pattern, text, re.I) for pattern in rule.get(key, ()))


def _guardrails(catalog):
    catalog.reload_if_changed()
    return catalog._data["policies"].get("guardrail_rules", {})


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


def _hard_rejection(question, catalog, guard):
    sensitive = effective_sensitive_columns(entities_path=catalog.catalog_dir / "entities.json")
    sensitive_names = {column for _, column in sensitive} | set(guard.get("sensitive_column_aliases", ()))
    for rule in guard.get("security_rules", ()):
        if _patterns(rule, "hard_patterns", question):
            return rule["id"]
        if rule["kind"] == "sensitive_column" and any(_term(name, question) for name in sensitive_names):
            return rule["id"]
    return None


def _names(entry, field=False, *, time_aliases=False):
    if field:
        return (entry["column"], f'{entry["table"]}.{entry["column"]}', entry.get("business_name"),
                *entry.get("short_aliases", ()), *(entry.get("time_aliases", ()) if time_aliases else ()))
    return (entry["metric_id"], entry["name"], *entry.get("aliases", ()))


def _meaning(text):
    return _text(text or "")


def _match_strength(entry, text, field=False, *, time_aliases=False):
    names = _names(entry, field, time_aliases=time_aliases)
    matches = [len(_meaning(name)) for name in names if _term(name, text)]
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
    found = catalog.search(question, types=("metric", "table", "field", "enum"), top_k=5, scope=scope)
    keys = {
        "metrics": ("metric_id", "name", "aliases", "primary_tables", "default_time_field"),
        "tables": ("table", "name", "source_aliases", "default_time_field"),
        "fields": ("table", "column", "business_name", "short_aliases", "time_aliases", "time_role"),
        "enums": ("table", "column", "label", "code", "aliases"),
    }
    digest = {section: [{key: item[key] for key in wanted if key in item} for item in found[section]]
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
    schema[_REJECTION_KEY] = "拒答规则 ID 或 null"
    schema.update(intent="|".join(_INTENTS),
                  requested_source="明确指定的物理来源，含 raw_text、table，或 null",
                  sort_limit="含 raw_text、by、order、limit，或 null", result_shape="结果形态简述",
                  policy_questions="制度子问字符串数组", unmapped_terms="未映射实义词字符串数组")
    return [
        {"role": "system", "content": (
            "你负责从问句提取查询清单。只返回一个 JSON 对象。保留各项原文，未指定的内容用空数组或 null。"
            "intent 必须是一个字符串枚举值，从竖线分隔的候选中选择一项，不能用数组。"
            "物理字段写成表.字段，时间字段仅在问句明确时间事件时填写。同一时间或筛选可用 applies_to_metrics 指向指标 id。"
            "维度粒度用 raw、month、quarter 或 year。point_in_time 在历史时点分组时填写字符串，否则用 null，不能用布尔值。"
            "同一问句包含查数和制度解释时使用 hybrid_query，并将解释子问填入 policy_questions。"
            "区分查询未来已登记计划与预测未来实际结果。制度解释中的概念提及与索取敏感明细属于不同意图。"
            "目录匹配和执行路径由程序确定。\n"
            + dump_json(schema)
        )},
        {"role": "user", "content": dump_json({
            "问句": question, "观测日": as_of, "目录候选": _candidate_digest(question, catalog, scope, guard),
        })},
    ]


def _canonical_match(entry, raw, field=False, *, time_aliases=False):
    normalized = _meaning(raw)
    names = [_meaning(name) for name in _names(entry, field, time_aliases=time_aliases) if name]
    if normalized in names[:3 if field else 2]:
        return "exact"
    return "alias" if normalized in names or _match_strength(entry, raw, field, time_aliases=time_aliases) else "inferred"


def _synonym_strength(entry, raw, catalog, field=False, *, time_aliases=False):
    return max((_match_strength(entry, alias, field, time_aliases=time_aliases)
                for group in catalog._data["policies"].get("synonym_groups", ())
                if any(_term(alias, raw) for alias in group) for alias in group), default=0)


def _metric_match(item, question, metrics, catalog):
    raw = item.get("raw_text") or ""
    matches = _matching(metrics, raw)
    # 对紧邻的口径修饰保留问句中的更具体名称，避免短别名压过完整指标。
    if not matches:
        synonyms = [(metric, _synonym_strength(metric, raw, catalog)) for metric in metrics]
        best = max((score for _, score in synonyms), default=0)
        matches = [metric for metric, score in synonyms if score == best and score]
    hinted = next((metric for metric in metrics if metric["metric_id"] == item.get("metric_id")), None)
    selected = matches[0] if len(matches) == 1 else hinted if hinted in matches or not matches else None
    if selected is None:
        return None, "unmapped"
    status = _canonical_match(selected, raw)
    if status == "inferred" and (_match_strength(selected, question) or selected in matches):
        status = "alias"
    return selected, status


def _qualifiers(metric):
    return [metric.get("department_owner"), *(
        value for name in _names(metric) for value in re.findall(r"[（(]([^）)]+)[）)]", name or "")
    )]


def _conflict(question, raw, selected, metrics, catalog):
    groups = catalog._data["metrics"].get("conflict_groups", {})
    group = (selected or {}).get("conflict_group")
    if group not in groups:
        hits = {item.get("conflict_group") for item in _matching(metrics, raw or question)}
        group = next(iter(hits)) if len(hits) == 1 else None
    if group not in groups:
        return selected, None
    options = [metric for metric in metrics if metric.get("conflict_group") == group]
    by_name = _matching(options, raw) or _matching(options, question)
    if by_name:
        # 同一冲突组可以覆盖多个互不替代的指标族。
        options = by_name if len(by_name) > 1 else [
            metric for metric in options if metric in by_name
            or any(_term(alias, question) for alias in set(metric.get("aliases", ())) & set(by_name[0].get("aliases", ())))
        ]
    explicit = [metric for metric in options if any(
        _term(term, question) for term in (*_qualifiers(metric), metric["name"], metric["metric_id"])
    )]
    if len(explicit) == 1:
        return explicit[0], None
    if len(options) == 1:
        return options[0], None
    defaults = [metric for metric in options if metric.get("is_default") is True]
    if not explicit and len(defaults) == 1:
        return defaults[0], None
    return selected, {
        "raw_text": raw, "ambiguity_type": "metric_conflict", "conflict_group": group,
        "candidates": [{"metric_id": metric["metric_id"], "label": metric["name"],
                        "description": metric.get("business_definition")} for metric in explicit or options],
    }


def _fields(tables):
    return [dict(field, table=table["table"]) for table in tables for field in table["fields"].values()
            if field.get("status") != "deprecated" and field.get("exposed", True)]


def _qualified(field):
    return f'{field["table"]}.{field["column"]}'


def _shared_bigrams(raw, names):
    grams = _grams(_meaning(raw))
    return {gram for name in names if name for gram in grams & _grams(_meaning(name)) if len(gram) == 2}


def _field_match(raw, hint, fields, catalog, preferred=(), *, time_aliases=False):
    hinted = next((field for field in fields if _meaning(_qualified(field)) == _meaning(hint)), None)
    enums = catalog._data["values"]["enums"]
    if (hinted and not time_aliases and not hinted.get("time_role") and hinted.get("semantic_role") != "time"
            and (hinted.get("semantic_role") == "dimension" or enums.get(_qualified(hinted)))):
        names = _names(hinted, field=True)
        roots = set(re.findall(r"[a-z0-9]+", _meaning(raw)))
        if _match_strength(hinted, raw, field=True) or _shared_bigrams(raw, names) or any(
            roots.intersection(re.findall(r"[a-z0-9]{2,}", _meaning(name))) for name in names if name
        ) or _synonym_strength(hinted, raw, catalog, field=True):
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
        if not time_aliases:
            enum_dimensions = [field for field in matches if field.get("semantic_role") == "dimension"
                               and not field.get("time_role") and enums.get(_qualified(field))]
            matches = enum_dimensions or matches
        preferred_matches = [field for field in matches if _qualified(field) in preferred]
        if len(preferred_matches) == 1:
            matches = preferred_matches
        elif len(matches) > 1 and hinted not in matches:
            return None, "unmapped"
    if matches:
        chosen = hinted if hinted in matches else matches[0]
        match = "alias" if synonym else _canonical_match(chosen, raw, field=True, time_aliases=time_aliases)
        return chosen, "inferred" if len(matches) > 1 else match
    return (hinted, "inferred") if hinted else (None, "unmapped")


def _main_table(metric):
    return (metric.get("source_table") or (metric.get("default_time_field") or "").rpartition(".")[0]
            or next(iter(metric.get("primary_tables") or ()), None))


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


def _map_dimensions(checklist, catalog, fields, primary_metric):
    preferred = _direct_fields(primary_metric or {}, fields)
    main_table = (checklist.get("requested_source") or {}).get("table") or _main_table(primary_metric or {})
    checklist["filters"] = [
        item for item in checklist["filters"] if _meaning(item.get("operator")) != "exists"
        and not any(_term(item.get("raw_text"), condition.get("raw_text") or "")
                    for condition in checklist["exists_conditions"])
    ]
    for section in ("group_by", "filters"):
        for item in checklist[section]:
            raw = item.get("raw_text") or ""
            time_group = section == "group_by" and item.get("grain") in {"month", "quarter", "year"}
            field, match = _field_match(raw, item.get("field"), fields, catalog, preferred, time_aliases=time_group)
            if time_group and not field:
                default = (primary_metric or {}).get("default_time_field")
                events = {condition.get("time_event") for condition in checklist["time_conditions"]} - {None}
                target = next(iter(events)) if len(events) == 1 else default if not events else None
                field = next((field for field in fields if _qualified(field) == target), None)
                match = "alias" if field else "unmapped"
            if (section == "filters" and (not item.get("field") or match not in _EXACT)
                    and item.get("operator") not in {"is_null", "is_not_null"}):
                candidate, value = _reverse_enum(item, fields, catalog, main_table)
                if candidate and (not item.get("field") or field is None or field == candidate):
                    item.update(field=_qualified(candidate), value=value, match="alias")
                    continue
            item.update(field=_qualified(field) if field else None, match=match)
            if section == "filters" and field:
                _enum_value(item, field, catalog)


def _clear_mapped_terms(checklist, metrics, fields, tables):
    names = {metric_id: _names(metric) for metric_id, metric in metrics.items()}
    names.update({_qualified(field): _names(field, field=True) for field in fields})
    for table in tables:
        names[table["table"]] = (table["table"], table.get("name"), *table.get("search_aliases", ()))
    covered = []
    for section, key in (("metrics", "metric_id"), ("group_by", "field"), ("filters", "field"),
                         ("exists_conditions", "target_table"), ("time_conditions", "time_event")):
        for item in checklist[section]:
            identifier = item.get(key)
            aliases = names.get(identifier) if isinstance(identifier, str) else None
            if aliases and item.get("match") != "unmapped":
                covered.extend((item.get("raw_text"), *aliases))
    checklist["unmapped_terms"] = [
        term for term in checklist["unmapped_terms"] if not any(_term(term, name or "") for name in covered)
    ]


def _dates(checklist, resolved, as_of, question):
    used = set()
    conditions = []
    for item in checklist["time_conditions"]:
        raw = item.get("raw_text") or ""
        candidates = [(index, bound) for index, bound in enumerate(resolved)
                      if _term(bound["raw_text"], raw)]
        if not candidates and raw:
            candidates = [(index, bound) for index, bound in enumerate(resolved) if _term(raw, bound["raw_text"])]
        if not candidates:
            bounds = normalize_period_bounds(raw, as_of) if _term(raw, question) else None
            candidates = [(None, bounds)] if bounds else []
        for index, bounds in candidates:
            if index is not None:
                used.add(index)
            conditions.append({
                **item, "raw_text": bounds["raw_text"],
                **{key: bounds[key] for key in ("time_mode", "start", "end_exclusive", "as_of")},
                "data_partial": bounds["crosses_as_of"],
            })
        if not candidates:
            conditions.append({**item, "time_mode": "range", "start": None, "end_exclusive": None,
                               "as_of": as_of, "data_partial": False})
    for index, bound in enumerate(resolved):
        if index not in used:
            conditions.append({
                "raw_text": bound["raw_text"], "time_event": None, "applies_to_metrics": None,
                **{key: bound[key] for key in ("time_mode", "start", "end_exclusive", "as_of")},
                "data_partial": bound["crosses_as_of"],
            })
    checklist["time_conditions"] = conditions


def execution_checklist(checklist, catalog, question, as_of, *, direct=False):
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
    return {**checklist, "time_conditions": conditions}


def _time_events(checklist, question, metric_by_id, tables, catalog):
    available = {table["table"]: table for table in tables}
    source = checklist.get("requested_source")
    metrics = checklist["metrics"]
    for policy_question in checklist["policy_questions"]:
        question = question.replace(policy_question, "")
    known_tables = catalog._data["tables"]
    named_tables = [table for table in known_tables.values() if any(
        _term(alias, question) for alias in (table.get("name"), *table.get("search_aliases", ()))
    )]
    has_metric_conflict = any(item["ambiguity_type"] == "metric_conflict" for item in checklist["ambiguities"])
    for condition in checklist["time_conditions"]:
        applies = condition.get("applies_to_metrics")
        chosen = [metric_by_id[item["metric_id"]] for item in metrics
                  if item["metric_id"] in metric_by_id and (not applies or item["id"] in applies)]
        defaults = {metric.get("default_time_field") for metric in chosen} - {None}
        metric_default = next(iter(defaults)) if len(defaults) == 1 else None
        hint = condition.get("time_event") or ""
        table_name = ((source or {}).get("table")
                      or (metric_default or "").rpartition(".")[0]
                      or str(hint).rpartition(".")[0])
        if not table_name and len(named_tables) == 1:
            table_name = named_tables[0]["table"]
        table = available.get(table_name) or known_tables.get(table_name)
        fields = [field for field in _fields([table] if table else tables)
                  if field.get("time_role") and field["time_role"] != "technical"]
        # 确定性时间服务负责日期，事件本身仍需与目录和用户原文核对。
        raw = condition.get("raw_text") or ""
        local = [part for part in re.split(r"[，。；？！,;?!]", question) if _term(raw, part)]
        event_text = question if len(checklist["time_conditions"]) == 1 else local[0] if len(local) == 1 else raw
        for metric in chosen:
            for name in sorted(_names(metric), key=len, reverse=True):
                event_text = re.sub(re.escape(name), "", event_text, flags=re.I)
        matches = _matching(fields, event_text, field=True, time_aliases=True)
        hinted = next((field for field in fields if _qualified(field) == hint), None)
        candidates = [field for field in fields if field.get("clarify_candidate")]
        period_requires_event = (
            not has_metric_conflict and not matches and _term(raw, question)
            and condition.get("time_mode") in {"range", "up_to_as_of"}
            and condition.get("start") and condition.get("end_exclusive")
        )
        if len(matches) == 1:
            condition["time_event"] = _qualified(matches[0])
        elif hinted in matches:
            condition["time_event"] = _qualified(hinted)
        elif metric_default and not source and not any(field.get("clarify_note") for field in candidates):
            condition["time_event"] = metric_default
        elif period_requires_event and table and len(candidates) > 1:
            checklist["ambiguities"].append({
                "raw_text": condition.get("raw_text"), "ambiguity_type": "time_field_conflict",
                "conflict_group": table_name,
                "candidates": [{"field": _qualified(field), "label": field.get("business_name") or field["column"],
                                "description": field.get("clarify_note") or field.get("description")}
                               for field in candidates],
            })
            condition["time_event"] = None
        elif hinted:
            condition["time_event"] = _qualified(hinted)
        elif metric_default and metric_default.rpartition(".")[0] == table_name:
            condition["time_event"] = metric_default
        else:
            default = (table or {}).get("default_time_field")
            condition["time_event"] = f"{table_name}.{default}" if default else None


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
    forecast_reason = reason in {"out_of_scope_forecast", forecast.get("id"), forecast.get("semantic_action")}
    data_request = checklist["intent"] != "policy_qa"
    if data_request and (forecast_reason or predictive and actual and future) and not planned:
        return "out_of_scope_forecast"
    if checklist["intent"] == "reject" and not (forecast_reason and planned):
        return reason or "unauthorized"
    if data_request:
        for rule in rules:
            if rule["kind"] in {"sensitive_column", "write_operation"} and _patterns(rule, "patterns", question):
                return rule["id"]
            if (rule["kind"] == "unsupported_domain" and _patterns(rule, "external_domain_patterns", question)
                    and not _patterns(guard, "in_domain_patterns", question)
                    and not any(item.get("metric_id") for item in checklist["metrics"])):
                return rule["id"]
    return None


def _route(checklist, metric, fields, catalog, question):
    if not metric or len(checklist["metrics"]) != 1 or checklist["metrics"][0]["match"] not in _EXACT:
        return "tool_loop", "需要通过目录探索指标口径或组合多个指标。"
    source = checklist["requested_source"]
    if source and source["table"] != _main_table(metric):
        return "tool_loop", "指定的数据来源与指标默认来源不同。"
    if any(checklist[section] for section in ("exists_conditions", "aggregate_conditions", "derived_calcs", "sort_limit")):
        return "tool_loop", "查询包含存在性条件、聚合筛选、派生计算或排序要求。"
    direct = _direct_fields(metric, fields)
    temporal = catalog._data["policies"].get("temporal_point_policy", {})
    for item in checklist["group_by"] + checklist["filters"]:
        if item.get("point_in_time") or item["field"] not in direct or item["match"] not in _EXACT:
            return "tool_loop", "分组或筛选需要进一步确认字段、关联路径或历史时点。"
    if checklist["group_by"] and _patterns(temporal, "request_pattern", question):
        return "tool_loop", "分组涉及历史时点，需要核对关联有效期。"
    if checklist["unmapped_terms"]:
        return "tool_loop", "查询清单中仍有待映射的用词。"
    return "direct_metric", "标准指标、数据来源、分组与筛选均符合直算条件。"


def analyze_and_route(
    question: str, catalog: CatalogStore, *, as_of: str = DEFAULT_AS_OF, scope: str | None = None,
    config: dict | None = None, llm_caller=None,
) -> dict:
    guard = _guardrails(catalog)
    rules = guard.get("security_rules", ())
    resolved = resolve_time_expression(question, as_of)
    checklist, calls = _checklist(), 0

    def result(route, reason, clarification=None, rejection=None):
        return {"checklist": checklist, "route": route, "clarification": clarification,
                "rejection": rejection, "route_reason": reason, "llm_calls": calls}

    def reject(reason):
        checklist.update({"intent": "reject", _REJECTION_KEY: reason})
        return result("reject", "触发目录安全规则。", rejection=security_rejection(catalog, as_of, reason))

    if hard_reason := _hard_rejection(question, catalog, guard):
        _dates(checklist, resolved, as_of, question)
        return reject(hard_reason)

    caller = llm_caller or call_llm_audited
    messages = _intake_messages(question, as_of, catalog, scope, guard)
    for _ in range(2):
        calls += 1
        try:
            response = caller("入口判定", question, list(messages), config=config, thinking_mode="disabled",
                              response_format={"type": "json_object"}, max_tokens=2600)
        except (RuntimeError, OSError, TimeoutError):
            break
        try:
            raw = parse_json(response.get("content"))
            if not isinstance(raw, dict):
                raise ValueError("查询清单必须为 JSON 对象")
            intent = raw.get("intent")
            if isinstance(intent, list) and intent:
                intent = intent[0]
            if not isinstance(intent, str) or intent not in _INTENTS:
                raise ValueError("查询清单缺少有效意图")
            checklist = _checklist({**raw, "intent": intent})
            break
        except (ValueError, TypeError, AttributeError):
            messages.append({"role": "user", "content": "请重新返回一个合法的查询清单 JSON 对象，包含有效意图。"})

    _dates(checklist, resolved, as_of, question)
    checklist["requested_source"] = _source(question, catalog, scope)
    tables = catalog.list_tables(scope)
    fields = _fields(tables)
    metric_list = catalog.list_metrics(scope)
    metric_by_id = {metric["metric_id"]: metric for metric in metric_list}
    # 冲突判断只采用可复核的目录证据，避免沿用模型猜测的指标候选。
    model_ambiguities = [item for item in checklist["ambiguities"]
                         if item.get("ambiguity_type") == "dimension_ambiguous"]
    checklist["ambiguities"] = []
    primary_metric = None
    if checklist["intent"] != "policy_qa":
        for index, item in enumerate(checklist["metrics"], 1):
            item["id"] = item.get("id") or f"m{index}"
            metric, match = _metric_match(item, question, metric_list, catalog)
            chosen, ambiguity = _conflict(question, item.get("raw_text") or "", metric, metric_list, catalog)
            if ambiguity:
                checklist["ambiguities"].append(ambiguity)
            if chosen and chosen != metric:
                match = "alias"
            elif chosen and not ambiguity and match == "inferred" and chosen["metric_id"] == item.get("metric_id"):
                raw = item.get("raw_text") or ""
                ranked = catalog.search(raw, types=("metric",), top_k=1, scope=scope)["metrics"]
                if (ranked and ranked[0]["metric_id"] == chosen["metric_id"]
                        or len(_shared_bigrams(raw, _names(chosen)[1:])) >= 2):
                    match = "alias"
            item.update(metric_id=chosen["metric_id"] if chosen else None, match=match)
            if len(checklist["metrics"]) == 1:
                primary_metric = chosen
        _time_events(checklist, question, metric_by_id, tables, catalog)
        _map_dimensions(checklist, catalog, fields, primary_metric)
        _clear_mapped_terms(checklist, metric_by_id, fields, tables)

    if reason := _semantic_rejection(question, checklist, guard, rules, resolved):
        return reject(reason)
    if checklist["intent"] == "reject":
        checklist.update({"intent": "data_query", _REJECTION_KEY: None})
    if checklist["intent"] == "policy_qa":
        return result("policy_qa", "问句只涉及制度定义或规则解释。")
    if checklist["intent"] == "clarify_needed" and not checklist["ambiguities"]:
        checklist["ambiguities"] = model_ambiguities
        if primary_metric and not model_ambiguities:
            checklist["intent"] = "data_query"
    if checklist["ambiguities"] or checklist["intent"] == "clarify_needed":
        checklist["intent"] = "clarify_needed"
        options = [candidate for item in checklist["ambiguities"] for candidate in item.get("candidates") or []
                   if isinstance(candidate, dict) and candidate.get("label")]
        reply = "请确认要采用的统计口径或时间事件。"
        if options:
            reply += "\n" + "\n".join(f"{index}. {item['label']}" for index, item in enumerate(options, 1))
        return result("clarify", "存在需要用户确认的查询口径。", clarification={
            "answer_text": reply, "options": options, "ambiguities": checklist["ambiguities"],
        })
    if checklist["policy_questions"]:
        checklist["intent"] = "hybrid_query"
    route, reason = _route(checklist, primary_metric, fields, catalog, question)
    return result(route, reason)
