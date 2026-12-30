"""在同一查询预算内准备归因证据、执行追查并核对报告。"""
from __future__ import annotations

import json
import re
from time import monotonic

from .tool_loop import _calls, call_before, execution_verification, rejected_result, ReadonlyExecution, token_usage

if __package__ == "src.engine":
    from .. import attribution_engine as attribution, flow_definition as flow
    from ..intake_router import _applies, _canonical_match, dump_json, extract_time_coverage
    from ..security_policy import SQLExecutionError, SecurityViolationError
    from ..toolbox import UnifiedToolbox, _clip, _strict_json_object
else:
    import attribution_engine as attribution
    import flow_definition as flow
    from intake_router import _applies, _canonical_match, dump_json, extract_time_coverage
    from security_policy import SQLExecutionError, SecurityViolationError
    from toolbox import UnifiedToolbox, _clip, _strict_json_object


def _tool(name, purpose, properties, required):
    return {"type": "function", "function": {"name": name, "description": purpose, "parameters": {
        "type": "object", "properties": {
            key: schema if isinstance(schema, dict) else {"type": schema} for key, schema in properties.items()
        },
        "required": required, "additionalProperties": False,
    }}}


_COMPUTE = _tool("compute_variance_table", "按已登记指标和维度计算两期变化，可附加筛选", {
    "metric_id": "string", "dimension_field": "string", "target_period": ["object", "string", "null"],
    "baseline_period": ["object", "string", "null"],
    "extra_filters": {"type": ["array", "null"], "items": {
        "type": "object", "required": ["field", "operator", "value"], "additionalProperties": False,
        "properties": {
            "field": {"type": "string", "description": "目录中的完整字段名"},
            "operator": {"type": "string", "description": "筛选运算符，如 =、eq 或 in"},
            "value": {"type": ["string", "number", "boolean", "array", "null"]},
        },
    }},
}, ["metric_id", "dimension_field"])
_SUBMIT = _tool("submit_attribution_report", "提交待程序核对的归因报告", {
    "summary_template": "string", "key_findings": "array", "limitations": "string",
    "citations": "array", "evidence_call_ids": ["array", "null"],
    "top_drag_stage": {"type": ["string", "null"], "description": "程序算表中最大拖累环节的 row_key"},
}, ["summary_template", "key_findings", "limitations", "citations"])


def _metric(question, checklist, catalog):
    active = {item["metric_id"]: item for item in attribution._metric_index(catalog).values()
              if item.get("status", "active") not in {"deprecated", "inactive"}}
    head_item = next(iter(checklist["metrics"]), {})
    primary = active.get(head_item.get("metric_id"))
    if primary and head_item.get("match") in {"exact", "alias"}:
        return primary
    raw = head_item.get("raw_text") or question
    matches = catalog.search(raw, types=("metric", "table"))
    table = (checklist.get("requested_source") or {}).get("table")
    if not table and matches["tables"]:
        table = matches["tables"][0]["table"]
    ranked = [active[item["metric_id"]] for item in matches["metrics"] if item["metric_id"] in active]
    return max(ranked, key=lambda card: (
        {"exact": 2, "alias": 1}.get(_canonical_match(card, raw), 0),
        table in attribution._metric_sources(card, active),
    ), default=primary)


def _periods(question, checklist, as_of):
    dates = extract_time_coverage(question, as_of)["resolved"]
    bounds = []
    for item in checklist.get("time_conditions", []) + dates:
        interval = (item.get("start"), item.get("end_exclusive"))
        if all(interval) and interval not in bounds:
            bounds.append(interval)
    if not bounds:
        raise ValueError("请提供归因目标期及可选的对比期")
    if len(bounds) > 2:
        raise ValueError("请明确本次归因的目标期与基准期")
    if len(bounds) == 2:
        # 有明确角色时保留提问方向，其余比较以较晚一期为目标。
        roles = {}
        compare_baselines = []
        for item in dates:
            interval = (item.get("start"), item.get("end_exclusive"))
            start, end = item["span"]
            prefix, suffix = question[:start], question[end:].lstrip()
            if label := (re.search(r"(目标期|基准期?|对比期)[为是：:\s]*$", prefix)
                         or re.match(r"^(?:[（(]|作为|当作|为|作|是)\s*(目标期|基准期?|对比期)", suffix)):
                roles["基准期" if label[1] == "基准" else label[1]] = interval
            elif re.search(r"(?:相较于?|相比于?|相对于?|对比|较之?|比起|(?<![占环同])比)\s*$", prefix) or (
                re.search(r"(?:与|跟|和|同)\s*$", prefix) and re.match(r"(?:相较|相比|比较|对比)", suffix)
            ):
                compare_baselines.append(interval)
        bounds.sort(reverse=True)
        target_hint = roles.get("目标期")
        baseline_hint = roles.get("基准期") or roles.get("对比期")
        if not baseline_hint and len(set(compare_baselines)) == 1:
            baseline_hint = compare_baselines[0]
        if target_hint == bounds[1] or not target_hint and baseline_hint == bounds[0]:
            bounds.reverse()
    target, *baseline = [dict(zip(("start", "end_exclusive"), period)) for period in bounds]
    if not baseline and re.search(r"同比|去年同期", question):
        start, end = attribution._period(target, as_of)
        def annual(day):
            try:
                return day.replace(year=day.year - 1).isoformat()
            except ValueError:
                return day.replace(year=day.year - 1, day=28).isoformat()
        baseline = [{"start": annual(start), "end_exclusive": annual(end)}]
    return attribution.resolve_attribution_periods(target, baseline[0] if baseline else None, as_of=as_of)


def _time_field(checklist, catalog, metric, sources):
    metric_id = metric["metric_id"]
    selections = [item for item in checklist["metrics"] if item.get("metric_id") in {None, metric_id}]
    source = sources[0] if sources else None

    def qualified(field):
        return f"{source}.{field}" if source and "." not in field else field

    defaults = {qualified(field) for field in (
        metric.get("default_time_field"),
        (catalog.get_table(source) or {}).get("default_time_field") if source else None,
    ) if field}
    explicit, reachable = set(), set()
    for item in checklist.get("time_conditions") or ():
        if not (event := item.get("time_event")):
            continue
        if selections and not any(_applies(s, item) for s in selections):
            continue
        event = qualified(event)
        is_explicit = item.get("time_event_explicit", event not in defaults)
        if attribution.has_attribution_time_field(catalog, sources, event):
            (explicit if is_explicit else reachable).add(event)
        elif is_explicit:
            raise ValueError(f"无法按时间字段「{event}」归因。该字段不在指标源表或唯一的一跳无扇出关联表中，"
                             "或不是可访问的现行时间字段。")
    events = explicit or reachable
    if len(events) > 1:
        raise ValueError("请为两期归因指定同一个时间字段")
    return next(iter(events), None)


_BASE_COLUMNS = ("row_key", "baseline_value", "target_value", "delta")
_ROW_COLUMNS = {
    "additive": (*_BASE_COLUMNS, "contribution_share"),
    "distinct_count": _BASE_COLUMNS,
    "ratio_or_composite": (*_BASE_COLUMNS, "rate_effect", "mix_effect", "total_effect"),
}


def _table_summary(table, *, compact=False, max_rows=6, time_field=None, show_total=True):
    rows = sorted(table["rows"], key=lambda row: abs(
        row["total_effect"] if row.get("total_effect") is not None else row.get("delta") or 0
    ), reverse=True)[:max_rows]
    columns = _ROW_COLUMNS[table["kind"]]
    total = {key: table["total"][key] for key in columns if table["total"].get(key) is not None}
    if compact:
        # 总体自身的贡献占比恒为一，提示里不重复。
        total.pop("contribution_share", None)

    def preview(value):
        return float(format(value, ".8g")) if isinstance(value, float) else value

    return {
        "variance_table_id": table["variance_table_id"], "metric_id": table["metric_id"], "metric_name": table["metric_name"],
        "dimension_label": table["dimension_label"], "kind": table["kind"],
        **({} if time_field == table["time_field"] else {"time_label": table["time_label"]}),
        **({"total": {key: preview(value) for key, value in total.items()} if compact else table["total"]}
           if not compact or show_total else {}),
        "rows": [[preview(row.get(key)) for key in columns] for row in rows] if compact else rows,
        **{key: table[key] for key in ("non_additive_notice", "decomposition_notice") if key in table and (rows or not compact)},
    }


def _evidence(tables, calls):
    evidence = []
    for source, table in tables.items():
        rows = [table["total"], *table["rows"]]
        columns = list(dict.fromkeys(column for row in rows for column in row))
        evidence.append({"source_id": source,
                         "label": f"{table['metric_name']} · {table['dimension_label']}（按{table['time_label']}）",
                         "sql": table["sql"], "params": table["params"], "columns": columns,
                         "rows": [[row.get(column) for column in columns] for row in rows], "row_count": len(rows)})
    for source, call in calls.items():
        result = call["result"]
        evidence.append({"source_id": source, "label": "归因试跑", "sql": call["sql"],
                         "columns": result["columns"], "rows": result["rows"], "row_count": len(result["rows"])})
    return evidence


def _fallback(tables):
    main = tables["vt_funnel"]
    total = main["total"]
    summary = f"「{main['metric_name']}」基准期为 {total['baseline_value']}，目标期为 {total['target_value']}，变化量为 {total['delta']}。"
    findings = []
    for identifier, table in tables.items():
        if table["rows"] and table["rows"][0].get("delta") is not None:
            row = table["rows"][0]
            findings.append({"title": table["dimension_label"],
                             "conclusion": f"分组「{row['row_key']}」的变化量为 {row['delta']}。",
                             "contribution_summary": table.get("non_additive_notice", ""),
                             "citations": [{"source_id": identifier, "row_key": row["row_key"],
                                            "column": "delta", "op": "value"}]})
    return {"summary": summary, "key_findings": findings, "limitations": "仅描述已执行查询范围内的变化，无法证实外部原因。"}


def run_attribution_loop(question, checklist, catalog, connector, *, as_of, context, config, caller,
                         thinking_mode, deadline, recorder, soft_timeout_sec=None):
    ctx_step = recorder.start_step("attr_ctx", input_summary=f"归因提问：{question}（观测日 {as_of}）")
    execution = ReadonlyExecution(connector, catalog, deadline=deadline - flow.FALLBACK_TIMEOUT_SECONDS)
    toolbox = UnifiedToolbox(catalog, execution, as_of=as_of, context=context, dry_run_row_limit=30)
    query_context = toolbox._query_context()
    tables, calls = {}, {}
    tool_total = tool_valid = 0
    filters = [item for item in checklist.get("filters", []) if item.get("field")
               and item.get("match") in {"exact", "alias", "synonym"} and item.get("value") is not None]
    if len(filters) != len(checklist.get("filters", [])) or checklist.get("exists_conditions") or checklist.get(
        "aggregate_conditions"
    ):
        recorder.finish_step(ctx_step, output_summary="部分筛选无法安全绑定到归因查询")
        return {"status": "no_data", "answer_text": "当前口径包含无法安全绑定的归因筛选，暂时无法给出归因结论。"}

    def add_table(metric_id, dimension_field, target_period=None, baseline_period=None, extra_filters=None, *,
                  identifier=None, shared_time=False):
        identifier = identifier or f"vt_{1 + sum(key.startswith('vt_') and key[3:].isdigit() for key in tables)}"
        if extra_filters is not None and not isinstance(extra_filters, list):
            raise ValueError("额外筛选须为结构化条件列表")
        table = attribution.compute_dimension_variance_table(
            catalog, execution, metric_id, dimension_field,
            resolved["target_period"] if target_period is None else target_period,
            resolved["baseline_period"] if baseline_period is None else baseline_period,
            as_of=as_of, context=query_context, extra_filters=[*filters, *(extra_filters or ())], table_id=identifier,
            time_field=time_field if metric_id == target_metric_id or shared_time else None,
        )
        tables[identifier] = table
        return table

    try:
        metric = _metric(question, checklist, catalog)
        if not metric:
            raise ValueError("目录中未找到本次波动归因的现行指标")
        target_metric_id = metric_id = metric["metric_id"]
        resolved = _periods(question, checklist, as_of)
        tree = attribution.build_decomposition_tree(catalog, metric_id)
        dimensions = attribution.infer_drilldown_dimensions(catalog, metric_id, max_hops=1)
        requested = (checklist.get("requested_source") or {}).get("table")
        sources = attribution._metric_sources(metric, attribution._metric_index(catalog))
        if requested and requested not in sources:
            raise ValueError("目标指标无法按指定来源比较两个期间")
        time_field = _time_field(checklist, catalog, metric, sources)
        main = add_table(metric_id, None, identifier="vt_funnel")
        if not main["matched_rows"] or main["total"]["delta"] is None:
            raise ValueError("两个期间无可比较的指标数据")
        time_field = main["time_field"]
        def component_ids(node):
            for child in node["children"]:
                yield child["metric_id"]
                yield from component_ids(child)

        active = attribution._metric_index(catalog)
        requested_metrics = [identifier for item in checklist["metrics"] if (
            (identifier := item.get("metric_id")) in active and identifier != metric_id
            and active[identifier].get("status", "active") not in {"deprecated", "inactive"}
        )]
        components = list(component_ids(tree))
        candidates = sorted(tree["funnel_candidates"], key=lambda item: (
            item["metric_id"] not in requested_metrics, item["candidate_basis"] != "共享主表",
        ))
        stage_ids = attribution.funnel_stage_ids(catalog, tree)
        funnel_ids = dict.fromkeys([
            *requested_metrics, *components,
            *(item for item in attribution.conversion_metric_ids(catalog, metric_id) if item in active),
            *(item["metric_id"] for item in candidates if item["candidate_basis"] == "共享主表"),
        ])
        def dimension_order(item):
            hint = item.get("cardinality_hint")
            preferred = type(hint) is int and 2 <= hint <= 20
            return (not preferred, item["hop"], hint if type(hint) is int else 50, item["field"])

        dimensions_to_compute = [(metric_id, item["field"])
                                 for item in sorted(dimensions, key=dimension_order)[:6]]
        def fill(requests):
            for identifier, dimension, options in requests:
                try:
                    add_table(identifier, dimension, **options)
                except SecurityViolationError:
                    raise
                except (SQLExecutionError, ValueError):
                    if monotonic() >= deadline:
                        return

        # 漏斗各环节沿用主指标本次实际使用的时间字段，不回到各自的默认时间。
        stages = {f"vt_stage_{chr(ord('a') + index)}": identifier
                  for index, identifier in enumerate(stage_ids) if identifier != metric_id}
        fill((identifier, None, {"identifier": key, "shared_time": True}) for key, identifier in stages.items())
        funnel = attribution.compute_funnel_conversion_table(stage_ids, tables, main)
        if not funnel:
            # 环节换用目标的时间后可能失去原有含义，不能组成漏斗时不保留这些取数。
            for key in stages:
                tables.pop(key, None)
        fill([*((identifier, None, {}) for identifier in list(funnel_ids)[:max(8, len(requested_metrics))]),
              *((identifier, dimension, {}) for identifier, dimension in dimensions_to_compute)])
    except SecurityViolationError as error:
        recorder.finish_step(ctx_step, exit_edge="attr_ctx_to_present_rejected", output_summary="归因取数触发安全拦截")
        return rejected_result(catalog, as_of, execution_verification(error))
    except (SQLExecutionError, ValueError) as error:
        recorder.finish_step(ctx_step, output_summary="无法形成归因证据", raw_output=str(error))
        return {"status": "no_data", "answer_text": f"当前无法完成波动归因。{error}"}

    periods = {"target": resolved["target_period"], "baseline": resolved["baseline_period"],
               "baseline_notice": resolved["baseline_notice"]}
    base = {"target_metric_id": metric_id, "target_metric_name": metric.get("name") or metric_id,
            "decomposition_kind": main["kind"], "baseline_vs_target_period": periods,
            "decomposition_tree": tree, "candidate_dimensions": dimensions}
    if funnel:
        base.update(funnel_conversion_table=funnel, top_drag_stage=funnel["top_drag_stage"],
                    secondary_drag_stage=funnel["secondary_drag_stage"])
    shown = [table for key, table in tables.items() if key not in stages and (
        table["dimension_field"] or table["total"].get("delta") or table["metric_id"] in {metric_id, *requested_metrics})]
    summaries = [_table_summary(table, compact=True, max_rows=3 if funnel else 5, time_field=main["time_field"],
                                show_total=table is main or table["metric_id"] != metric_id) for table in shown]
    recorder.finish_step(ctx_step,
                         output_summary=f"已计算 {len(summaries)} 张变化表",
                         raw_output={**base, "分组行字段顺序": _ROW_COLUMNS, "变化表": summaries})
    node_keys = ("metric_id", "label", "component_role")
    prompt_tree = {key: tree[key] for key in node_keys}
    prompt_tree["children"] = [{key: item[key] for key in node_keys} for item in tree["children"]]
    prompt_tree["funnel_candidates"] = [
        {key: item[key] for key in ("metric_id", "label", "candidate_basis")} for item in candidates[:(6 if funnel else 8)]
    ]
    prompt_dimensions = [{key: item[key] for key in ("field", "label", "hop")}
                         for item in sorted(dimensions, key=dimension_order)[:(6 if funnel else 8)]]
    prompt_base = {**base, "decomposition_tree": prompt_tree, "candidate_dimensions": prompt_dimensions}
    if funnel:
        for key in ("top_drag_stage", "secondary_drag_stage"):
            prompt_base[key] = funnel[key]["row_key"] if funnel[key] else None
        prompt_base["funnel_conversion_table"] = {
            "table_id": funnel["table_id"], "overall_delta_pp": funnel["overall_delta_pp"],
            "time_label": funnel["time_label"], "volume_effect": funnel["volume_effect"],
            "rows": [{key: row[key] for key in ("row_key", "stage_label", "baseline_value", "target_value",
                                               "delta_pp", "rate_effect", "contribution_share")}
                     for row in funnel["rows"]],
        }
    messages = [
        {"role": "system", "content": (
            "你负责研判两期波动。只依据已执行结果，区分数据观察与未经证实的外部原因。"
            "提交时所有统计数字用 {{ref:编号}} 令牌，引用项含 ref_id、source_id、row_key、column、op。"
            "两期变化优先用 op=transition，column=target_value，程序会带上指标或分组名称、基期、期末和变化标签。"
            "单独引用基期值或期末值时只能描述该期间的水平，变化量和变化率必须使用对应算法。"
            "summary_template、发现的 title、conclusion、contribution_summary 和 limitations 均禁止手写统计数字，"
            "百分比令牌之后也不要重复写 %。"
            "例如直接写「{{ref:r1}}。」并把 r1 绑定到同一行的结构化变化。"
            "op 可用 transition、value、delta、pct_change、contribution_share、rate_effect 或 mix_effect。"
            "总体的 row_key 为「总体」，试跑结果的行号从字符串「0」起，column 须与该试跑返回的 columns 完全一致。"
            "勿手写中文概数或含数字的指代词，所有统计结果统一用 {{ref:编号}} 引用。"
            "聚焦 3～5 条最核心发现，使用 r1 至 r16 这样的简短引用编号。"
            "每条发现的 conclusion 或 contribution_summary 必须含至少一个本次证据的引用令牌。"
            "每条发现包括 title、conclusion、contribution_summary、citations。报告必须明确说明数据边界。"
            "发现的 citations 可直接列出顶层 citations 中定义的 ref_id，"
            "evidence_call_ids 可列出本次有效的程序算表和试跑编号。"
            "初始上下文提供各单维拆解和候选指标的两期变化。若有 funnel_conversion_table，"
            "整体漏斗的最大拖累环节以程序给出的 top_drag_stage 为准，提交时直接填写该 row_key。"
            "漏斗算表可使用其 table_id 和 row_key 作证据，次要拖累见 secondary_drag_stage。"
            "正文写环节的 stage_label，不要写 row_key，也不要在正文或局限说明中写 vt_1、call_1 等内部编号。volume_effect 把终点数量的变化拆成入口规模与整体转化两部分，"
            "判断是来的人少了还是转化变差时以它为准。没有 funnel_conversion_table 时，用同主表的入口量和转化率变化表判断。"
            "变化表带有 time_label 时，表示它按另一个时间统计，不能与目标指标直接相减或相除，引用时说明统计时间。"
            "分组行按指标类型使用对应的字段顺序，预览数值仅用于定位，提交时引用原始结果。"
            "最多再用一至两轮追查：用 compute_variance_table 的 extra_filters 做交叉下钻，"
            "或用 dry_run_sql 试跑交叉客群的漏斗环节和两期表现，随后立即调用 submit_attribution_report。"
            "试跑证据只验证可执行性，引用后报告会标为部分证据未核实。"
        )},
        {"role": "user", "content": dump_json({"问句": question, **prompt_base, "变化表": summaries, "分组行字段顺序": _ROW_COLUMNS,
                                             "取数指导": catalog._data["policies"].get("attribution_guidance", [])})},
    ]
    schemas = toolbox.openai_tool_schemas([
        "search_catalog", "get_table_detail", "get_metric_detail", "lookup_field_values", "find_join_paths",
        "resolve_time_expr", "search_policy_docs", "dry_run_sql",
    ]) + [_COMPUTE, _SUBMIT]
    if soft_timeout_sec is None:
        soft_timeout_sec = flow.ATTRIBUTION_SOFT_TIMEOUT_SECONDS
    soft_deadline = min(execution.deadline, monotonic() + soft_timeout_sec)
    tokens = retries = probe_rounds = 0
    reason = "部分分析已达预算上限，以下结论基于已执行查询整理"
    reminded = False
    last_prompt_tokens = previous_chars = 0

    def output(payload, status, verification, reason=None):
        report = {key: payload.get(key) for key in ("summary", "key_findings", "limitations", "citations",
                                                    "evidence_call_ids", "unverified_evidence_ids", "verification_badge")}
        report["key_findings"] = [
            {key: item.get(key) or ([] if key == "citations" else "") for key in (
                "title", "conclusion", "contribution_summary", "citations",
            )} for item in (report["key_findings"] or [])
        ]
        return {"status": status, "verification": verification, "unverified_reason": reason,
                "attribution_report": {**base, **report, "variance_tables": list(tables.values()),
                                       "evidence_queries": _evidence(tables, calls)},
                "tool_calls_total": tool_total, "tool_calls_valid": tool_valid, "tool_trace": toolbox.tool_trace}

    for round_number in range(1, flow.ATTRIBUTION_MAX_ROUNDS + 1):
        submit_only = probe_rounds >= 2
        if not reminded and (submit_only or round_number >= flow.ATTRIBUTION_MAX_ROUNDS - 1
                             or tokens >= flow.ATTRIBUTION_MAX_TOKENS * 0.65
                             or soft_deadline - monotonic() < 12):
            messages.append({"role": "user", "content":
                             "剩余轮次或预算即将耗尽，请立即停止探查并调用 submit_attribution_report 提交归因报告。"})
            reminded = True
        active_schemas = [_SUBMIT] if submit_only else schemas
        prompt_chars = len(dump_json([messages, active_schemas]))
        prompt_estimate = (max(1, prompt_chars // 2) if last_prompt_tokens == 0 else
                           last_prompt_tokens + max(0, prompt_chars - previous_chars) // 2)
        remaining = flow.ATTRIBUTION_MAX_TOKENS - tokens - prompt_estimate
        if monotonic() >= soft_deadline or remaining <= 0:
            break
        recorder.link(recorder.last_seq(), "attr_decide")
        decide = recorder.start_step("attr_decide", input_summary=f"第 {round_number} 轮归因研判（已有 {len(tables)} 张变化表、{len(calls)} 次试跑）")
        response = None
        request_messages = list(messages)
        try:
            response = call_before(soft_deadline, caller, "波动归因", question, request_messages, config=config, tools=active_schemas,
                                   thinking_mode=thinking_mode, max_tokens=min(6000, remaining))
        except (TimeoutError, RuntimeError, OSError, ValueError):
            recorder.finish_step(decide, llm_call_count=1, prompt=request_messages, output_summary="未取得归因决策")
            break
        usage = token_usage(response.get("usage") or {})
        tokens += usage["total_tokens"] or prompt_estimate + len(dump_json(response)) // 2
        last_prompt_tokens, previous_chars = usage["prompt_tokens"] or prompt_estimate, prompt_chars
        model_calls, supplied = _calls(response)
        tool_total += supplied
        submissions = [item for item in model_calls if item["function"]["name"] == "submit_attribution_report"]
        probes = [item for item in model_calls if item["function"]["name"] != "submit_attribution_report"]
        if model_calls:
            messages.append({"role": "assistant", "content": response.get("content") or "", "tool_calls": model_calls})
        recorder.finish_step(
            decide, llm_call_count=1, exit_edge=("attr_decide_to_tool" if probes else
                                                "attr_decide_to_attr_verify" if submissions else None),
            checks=[{"rule": "归因轮次上限", "actual": round_number, "expected": flow.ATTRIBUTION_MAX_ROUNDS},
                    {"rule": "归因 Token 上限", "actual": tokens, "expected": flow.ATTRIBUTION_MAX_TOKENS}],
            output_summary="归因模型已返回决策", prompt=request_messages, model_reply=response,
        )
        if probes:
            probe_rounds += 1
            probe_names = "、".join(dict.fromkeys(call["function"]["name"] for call in probes))
            tool_step = recorder.start_step("tool", input_summary=f"执行归因探查工具：{probe_names}")
            offset = len(toolbox.tool_trace)
            for call in probes:
                if monotonic() >= soft_deadline:
                    break
                function = call["function"]
                name = function["name"]
                started = monotonic()
                try:
                    if name == "compute_variance_table":
                        args = json.loads(function["arguments"], object_pairs_hook=_strict_json_object)
                        if not isinstance(args, dict) or args.keys() - _COMPUTE["function"]["parameters"]["properties"].keys():
                            raise ValueError("归因计算参数无效")
                        result = {"ok": True, **_table_summary(add_table(**args))}
                        toolbox._record(name, args, result, started)
                        valid = True
                    elif name == "dry_run_sql":
                        args = json.loads(function["arguments"], object_pairs_hook=_strict_json_object)
                        if isinstance(args, dict) and isinstance(args.get("sql"), str):
                            if not attribution._catalog_sql(catalog, args["sql"],
                                                            denied_columns=query_context.denied_columns or ()):
                                raise ValueError("归因证据须读取已登记的数据来源")
                            args.setdefault("max_rows", 30)
                        result, valid = toolbox.execute_tool_call(name, args)
                        if result["ok"]:
                            identifier = f"call_{len(calls) + 1}"
                            result = {**result, "tool_call_id": identifier}
                            calls[identifier] = {"tool_name": name, "sql": args["sql"], "result": result}
                            result = _clip(result, 4000, drop=("rows",))
                    elif name in {item["function"]["name"] for item in schemas[:-2]}:
                        result, valid = toolbox.execute_tool_call(name, function["arguments"])
                    else:
                        result, valid = toolbox.reject_tool_call(name, function["arguments"], "工具未向归因模式开放")
                except SecurityViolationError as error:
                    result, valid = {"ok": False, "error_code": "SECURITY_BLOCKED", "message": str(error)}, True
                    toolbox._record(name, function["arguments"], result, started)
                except (TypeError, AttributeError, ValueError, SQLExecutionError) as error:
                    result, valid = {"ok": False, "message": f"归因工具无法执行，请检查参数。{error}"}, False
                    toolbox._record(name, function["arguments"], result, started)
                tool_valid += valid
                if result.get("error_code") == "SECURITY_BLOCKED":
                    recorder.finish_step(tool_step, exit_edge="tool_to_present_rejected", output_summary="归因工具触发安全拦截",
                                         raw_output=toolbox.tool_trace[offset:])
                    return rejected_result(catalog, as_of, execution_verification(SecurityViolationError(result["message"])))
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": dump_json(result)})
            recorder.finish_step(tool_step, exit_edge="tool_to_attr_verify" if submissions else None,
                                 output_summary="归因工具执行完毕", raw_output=toolbox.tool_trace[offset:])
        if submissions:
            checking = recorder.start_step("attr_verify", input_summary=f"核对模型提交的归因报告草稿（第 {retries + 1} 次校验）")
            draft = None
            format_error = "提交的归因报告 JSON 被截断或格式不完整，请精简发现条数至 3～5 条后重新提交"
            try:
                draft = json.loads(submissions[0]["function"]["arguments"], object_pairs_hook=_strict_json_object)
            except (ValueError, RecursionError):
                toolbox.reject_tool_call("submit_attribution_report", submissions[0]["function"]["arguments"],
                                         format_error)
            checked = attribution.render_and_verify_attribution_report(
                draft, tables, calls, catalog, periods=(resolved["target_period"], resolved["baseline_period"]),
                funnel_conversion_table=funnel,
            )
            if draft is None:
                checked["instructions"] = [format_error]
            tool_valid += isinstance(draft, dict)
            unsafe = any(item["code"] == "V-ATTR-1" for item in checked["issues"])
            recorder.finish_step(checking, output_summary=checked["report"]["verification_badge"]
                                 if checked["ok"] else "归因证据核对未通过",
                                 checks=[{"rule": f"V-ATTR-{index}", "passed": not any(
                                     item["code"] == f"V-ATTR-{index}" for item in checked["issues"]
                                 )} for index in range(1, 4)], raw_input=draft, raw_output=checked)
            if unsafe:
                recorder.link(checking, "present", rejected=True)
                return rejected_result(catalog, as_of, execution_verification(
                    SecurityViolationError("归因报告中存在未通过安全校验的执行证据")))
            if checked["ok"]:
                report = checked["report"]
                level = "partial_evidence" if report["unverified_evidence_ids"] else "passed"
                return output(report, "answered", {"passed": True, "level": level, "issues": []})
            if retries >= flow.ATTRIBUTION_VERIFY_RETRIES:
                reason = "归因报告没有通过证据核对，以下仅列出已执行查询的结果"
                break
            retries += 1
            for submission in submissions:
                messages.append({"role": "tool", "tool_call_id": submission["id"], "content": dump_json(checked["instructions"])})
        elif not model_calls:
            messages.append({"role": "user", "content": "请调用归因工具或提交带结构化证据的报告。"})

    recorder.link(recorder.last_seq(), "fallback")
    fallback = recorder.start_step("fallback", input_summary=f"按已计算的 {len(tables)} 张变化表整理兜底摘要")
    result = output(_fallback(tables), "unverified_fallback", {"passed": False, "level": "unverified"}, reason)
    recorder.finish_step(fallback, output_summary=reason)
    return result
