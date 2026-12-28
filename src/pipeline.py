"""阶段一问数入口，统一路由、执行、核对与呈现。"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import nullcontext
from threading import Event
from dataclasses import dataclass, field
from time import monotonic

if __package__ == "src":
    from . import flow_definition as flow, intake_router, presenter, verifier
    from .catalog.store import CatalogStore
    from .db_connector import QueryContext, SQLiteConnector
    from .engine import attribution_loop, direct_compiler, fallback, tool_loop
    from .llm_audit import associate_flow_trace, call_llm_audited, capture_llm_calls, suppress_audit_disk_logging
    from .model_config import load_config
    from .project_paths import DEFAULT_AS_OF
    from .security_policy import SQLExecutionError
    from .toolbox import UnifiedToolbox
else:
    import flow_definition as flow
    import intake_router
    import presenter
    import verifier
    from catalog.store import CatalogStore
    from db_connector import QueryContext, SQLiteConnector
    from engine import attribution_loop, direct_compiler, fallback, tool_loop
    from llm_audit import associate_flow_trace, call_llm_audited, capture_llm_calls, suppress_audit_disk_logging
    from model_config import load_config
    from project_paths import DEFAULT_AS_OF
    from security_policy import SQLExecutionError
    from toolbox import UnifiedToolbox


_DOC_REFERENCE = re.compile(r"\[(DOC-[^\]\n]+)\]")


@dataclass
class QueryState:
    question: str
    checklist: dict = field(default_factory=dict)
    route: str = ""
    route_reason: str = ""
    trace_steps: list[dict] = field(default_factory=list)
    result: dict = field(default_factory=dict)

    def trace(self, stage, label, status="完成", **details):
        self.trace_steps.append({"stage": stage, "label": label, "status": status, **details})

    def response_state(self):
        return {**self.result, "checklist": self.checklist, "route": self.route, "route_reason": self.route_reason,
                "trace_steps": self.trace_steps}


def _scope_catalog(catalog, connector, scope):
    if catalog is None:
        return CatalogStore(db_connector=connector, scope=scope)
    if scope == catalog.scope and connector is catalog.db_connector:
        return catalog
    return type(catalog)(catalog.catalog_dir,
                        db_connector=connector if catalog._check_physical or connector is not catalog.db_connector else None,
                        scope=scope, distractor_tables=catalog._distractors,
                        distractor_relations=catalog._distractor_relations, distractor_metrics=catalog._distractor_metrics)


def _policy_chunks(question, checklist, catalog):
    subquestions = checklist.get("policy_questions") or [question]
    chunks = {}
    for item in subquestions[:4]:
        for chunk in catalog.search_policy_docs(item, top_k=4):
            existing = chunks.get(chunk["doc_id"])
            if existing is None or chunk["score"] > existing["score"]:
                chunks[chunk["doc_id"]] = chunk
    return sorted(chunks.values(), key=lambda chunk: chunk["score"], reverse=True)[:6]


def _answer_policy(question, checklist, chunks, data, deadline, caller, config, *, technical=None):
    if not chunks:
        return "制度手册中未找到与该问题相关的依据。", []
    documents = {chunk["doc_id"]: chunk for chunk in chunks}
    selection = {key: data.get(key) for key in ("status", "unverified_reason")} if data else None
    if data and (execution := data.get("execution_result")):
        selection.update(columns=execution["columns"], rows=execution["rows"][:12])
    if data and (report := data.get("attribution_report")):
        selection.update(归因总结=report["summary"], 归因期间=report["baseline_vs_target_period"])
    messages = [
        {"role": "system", "content": (
            "用简体中文回答制度问题，在正文每条关键说明后按 [DOC-x.x] 格式标明出处，使用片段的实际编号。"
            "只引用提供的手册片段，缺少证据时明确指出。复合查询结合提供的数据结果说明口径，"
            "保留结果的核对状态，禁止推测缺失数据或修改结果数值。"
        )},
        {"role": "user", "content": intake_router.dump_json({
            "问句": question, "制度子问": checklist.get("policy_questions"),
            "手册片段": [{**chunk, "content": chunk["content"][:1100]} for chunk in chunks],
            "查询结果": selection,
        })},
    ]
    try:
        response = tool_loop.call_before(deadline, caller, "制度解读", question, messages, config=config,
                                         thinking_mode="disabled", max_tokens=1000)
    except (TimeoutError, RuntimeError, OSError, ValueError):
        response = {}
    if technical is not None:
        technical.update(prompt=messages, model_reply=response)
    text = (response.get("content") or "").strip()
    citations = list(dict.fromkeys(doc for doc in _DOC_REFERENCE.findall(text) if doc in documents))
    text = _DOC_REFERENCE.sub(lambda match: match[0] if match[1] in documents else "", text).strip()
    if citations:
        return text, citations
    citations = list(documents)[:2]
    if not text:
        summary = chunks[0]["content"][:300].strip()
        text = f"制度手册中的相关说明如下。\n\n{summary}"
    references = " ".join(f"[{doc}]" for doc in citations)
    return f"{text}\n\n参考依据：{references}", citations


def _run_data(state, catalog, connector, context, as_of, config, thinking_mode, shadow_fallback, caller, deadline,
              recorder):
    if state.route == "attribution_loop":
        return attribution_loop.run_attribution_loop(
            state.question, state.checklist, catalog, connector, as_of=as_of, context=context,
            config=config, caller=caller, thinking_mode=thinking_mode, deadline=deadline, recorder=recorder,
        )
    if state.route == "direct_metric":
        compiling = recorder.start_step("compile")
        checklist = intake_router.execution_checklist(state.checklist, catalog, state.question, as_of, direct=True)
        try:
            direct_sql = direct_compiler.compile_direct_metric(checklist, catalog, as_of=as_of)["sql"]
        except direct_compiler.DirectCompilationError as error:
            recorder.finish_step(compiling, exit_edge="compile_to_decide", output_summary="编译不支持，转工具循环",
                                 raw_output=str(error))
            state.trace("direct_compile", "标准指标编译", "转工具循环", reason=str(error))
        else:
            recorder.finish_step(compiling, exit_edge="compile_to_exec", raw_output={"sql": direct_sql},
                                 output_summary="已生成标准指标查询")
            state.trace("direct_compile", "标准指标编译")
            executing = recorder.start_step("exec", raw_input={"sql": direct_sql})
            toolbox = UnifiedToolbox(catalog, connector, as_of=as_of, context=context)
            execution_db = tool_loop.ReadonlyExecution(connector, catalog, deadline=deadline)
            try:
                result = execution_db.execute_readonly(direct_sql, context=toolbox._query_context())
            except SQLExecutionError as error:
                verification = tool_loop.execution_verification(error)
                blocked = verification["level"] == "security_blocked"
                recorder.finish_step(executing, exit_edge="exec_to_present_rejected" if blocked else "exec_to_decide",
                                     checks=verifier.flow_verification_checks(verification) if blocked else None,
                                     output_summary="查询安全拦截" if blocked else "执行失败，转工具循环",
                                     raw_output=verification)
                state.trace("direct_execute", "只读执行", "执行失败")
                if blocked:
                    return tool_loop.rejected_result(catalog, as_of, verification)
            else:
                recorder.finish_step(executing, exit_edge="exec_to_dcheck", raw_output=result,
                                     output_summary=f"查询返回 {len(result['rows'])} 行")
                state.trace("direct_execute", "只读执行", elapsed_ms=result.get("elapsed_ms"))
                verifying = recorder.start_step("dcheck")
                verification = verifier.verify_before_delivery(
                    checklist, direct_sql, result, catalog, execution_db, path_type="direct_metric", as_of=as_of,
                    question=state.question,
                )
                blocked = verification["level"] == "security_blocked"
                passed = verification["passed"]
                label = "通过" if passed else "安全拦截" if blocked else "待修改"
                recorder.finish_step(verifying, output_summary=label, checks=verifier.flow_verification_checks(verification),
                                     raw_output=verification, exit_edge=(
                                         "dcheck_to_present_rejected" if blocked else None if passed else "dcheck_to_decide"
                                     ))
                state.trace("direct_verify", "直算程序核对", label, llm_calls=0, total_tokens=0,
                            issues=verification.get("issues", []))
                if blocked:
                    return tool_loop.rejected_result(catalog, as_of, verification)
                if passed:
                    return {"status": "no_data" if verification.get("is_empty_no_data") else "answered",
                            "sql": direct_sql, "execution_result": result, "verification": verification}
        state.route = "tool_loop"
        state.route_reason = "标准指标直算未能完成编译、执行或核对，已转入工具循环。"

    checklist = intake_router.execution_checklist(state.checklist, catalog, state.question, as_of)
    verification_checklist = intake_router.execution_checklist(
        state.checklist, catalog, state.question, as_of, for_verification=True,
    )
    loop = tool_loop.run_tool_loop(
        state.question, checklist, catalog, connector, as_of=as_of, config=config,
        thinking_mode=thinking_mode, context=context, llm_caller=caller,
        soft_timeout_sec=min(25, max(0, deadline - monotonic())), verification_checklist=verification_checklist,
        recorder=recorder,
    )
    status_labels = {"rejected": "安全拦截", "unverified_fallback": "结果未核实"}
    state.trace("tool_loop", "模型工具循环", "转兜底" if loop["needs_fallback"] else
                status_labels.get(loop["status"], "通过"),
                verify_retries=loop.get("verify_retries", 0), llm_calls=loop.get("llm_calls", 0),
                total_tokens=loop.get("total_tokens", 0), verification=loop.get("last_verification"),
                **({"table_choice_reason": loop["table_choice_reason"]} if loop.get("table_choice_reason") else {}))
    if not loop["needs_fallback"]:
        return loop
    result = fallback.run_fallback(
        state.question, checklist, catalog, connector, as_of=as_of, config=config, context=context,
        last_runnable_sql=loop["last_runnable_sql"], last_runnable_result=loop["last_runnable_result"],
        runnable_trials=loop.get("runnable_trials"),
        last_verification=loop["last_verification"], shadow_compare=shadow_fallback,
        timeout_sec=min(flow.FALLBACK_TIMEOUT_SECONDS, max(0, deadline - monotonic())), llm_caller=caller, recorder=recorder,
    )
    if result["status"] == "unverified_fallback":
        notices = intake_router.checklist_verification_notices(state.checklist)
        result["unverified_reason"] = " ".join(dict.fromkeys(filter(None, [*notices, result.get("unverified_reason")])))
    state.trace("fallback", "未核实结果兜底", "安全拦截" if result["status"] == "rejected" else
                "已返回试跑结果" if result["status"] == "unverified_fallback" else "无可用结果",
                reason=result.get("unverified_reason"))
    result["tool_trace"] = loop.get("tool_trace") or []
    for key in ("tool_calls_total", "tool_calls_valid"):
        result[key] = loop.get(key, 0)
    return result


def run_query_v3(
    question: str, *, scope: str = "all", as_of: str | None = None,
    context: QueryContext | None = None, config: dict | None = None, thinking_mode: str | None = None,
    eval_mode: bool = False, shadow_fallback: bool = False, catalog: CatalogStore | None = None,
    connector: SQLiteConnector | None = None, llm_caller=None,
) -> dict:
    started = monotonic()
    deadline = started + flow.QUESTION_TIMEOUT_SECONDS
    connector = connector or (catalog.db_connector if catalog is not None else SQLiteConnector())
    catalog = _scope_catalog(catalog, connector, scope)
    if as_of is None:
        catalog.reload_if_changed()
        as_of = catalog._data["policies"].get("default_as_of", DEFAULT_AS_OF)
    settings = load_config() if config is None and llm_caller is None else config
    actual_caller = llm_caller or call_llm_audited
    state = QueryState(question)
    recorder = flow.FlowRecorder(eval_mode=eval_mode, config=settings or {}, catalog=catalog)
    recorder.record_step("ask", input_summary=question, raw_input={"question": question, "scope": scope, "as_of": as_of},
                         output_summary="已接收提问", exit_edge="ask_to_time")
    data_parent = policy_parent = None
    attempts = 0
    data_limit = 9
    with associate_flow_trace(recorder.trace_id), capture_llm_calls() as captured, (
        suppress_audit_disk_logging() if eval_mode else nullcontext()
    ):
        def caller(stage, request_question, messages, **kwargs):
            nonlocal attempts
            if stage not in {"入口判定", "制度解读", "相关表重生成"} and attempts >= data_limit:
                raise TimeoutError("已达到本次查询的模型调用上限")
            attempts += 1
            offset = len(captured)
            response = None
            try:
                if stage == "入口判定":
                    response = tool_loop.call_before(
                        deadline, actual_caller, stage, request_question, messages, **kwargs,
                    )
                else:
                    response = actual_caller(stage, request_question, messages, **kwargs)
                return response
            finally:
                if len(captured) == offset:
                    captured.append({"stage": stage, "usage": (response or {}).get("usage") or {}})

        intake = intake_router.analyze_and_route(
            question, catalog, as_of=as_of, config=settings, llm_caller=caller, recorder=recorder,
        )
        state.checklist = intake["checklist"]
        state.route = intake["route"]
        state.route_reason = intake["route_reason"]
        state.trace("intake", "入口判定与目录映射", llm_calls=intake["llm_calls"], reason=state.route_reason)
        if state.route in {"reject", "clarify"}:
            key = "rejection" if state.route == "reject" else "clarification"
            outcome = intake[key]
            state.result = {"status": "rejected" if state.route == "reject" else "clarified",
                            "answer_text": outcome["answer_text"], key: outcome}
        else:
            data_parent = policy_parent = None
            is_policy = state.route == "policy_qa"
            hybrid = state.checklist["intent"] == "hybrid_query"
            route_step = recorder.last_seq()
            chunks = []
            if state.route == "direct_metric":
                data_limit = 8
            if state.route == "attribution_loop":
                deadline = started + flow.ATTRIBUTION_TIMEOUT_SECONDS
                data_limit = flow.ATTRIBUTION_MAX_ROUNDS + intake["llm_calls"]

            policy_cancelled = Event() if hybrid else None

            def search_policy():
                try:
                    return _policy_chunks(question, state.checklist, catalog)
                except (OSError, ValueError):
                    return []

            def search_parallel():
                found = search_policy()
                if not policy_cancelled.is_set():
                    recorder.finish_step(policy_parent, output_summary=f"找到 {len(found)} 个相关章节", raw_output=found)
                return found

            pool = ThreadPoolExecutor(max_workers=1) if hybrid else None
            try:
                if hybrid:
                    policy_parent = recorder.start_step("psearch", branch="policy", previous_seq=route_step)
                future = pool.submit(search_parallel) if pool else None
                if is_policy:
                    policy_parent = recorder.start_step("psearch")
                    chunks = search_policy()
                    recorder.finish_step(policy_parent, output_summary=f"找到 {len(chunks)} 个相关章节", raw_output=chunks)
                else:
                    state.result = _run_data(state, catalog, connector, context, as_of, settings, thinking_mode,
                                             shadow_fallback, caller, deadline, recorder)
                    data_parent = recorder.last_seq()
                    if future:
                        try:
                            chunks = future.result(timeout=max(0, deadline - monotonic()))
                        except FutureTimeoutError:
                            policy_cancelled.set()
                            recorder.finish_step(policy_parent, output_summary="制度检索已达到本题时间上限")
                rejected = state.result.get("status") == "rejected"
                if policy_parent is not None:
                    if chunks and not rejected and monotonic() < deadline:
                        recorder.link(policy_parent, "pread")
                        if data_parent is not None:
                            recorder.link(data_parent, "pread")
                        parents = [seq for seq in (policy_parent, data_parent) if seq is not None]
                        reading = recorder.start_step("pread", previous_seq=parents)
                        before = attempts
                        details = {}
                        answer, citations = _answer_policy(question, state.checklist, chunks, state.result,
                                                           deadline, caller, settings, technical=details)
                        recorder.finish_step(reading, llm_call_count=attempts - before, exit_edge="pread_to_present",
                                             raw_output={"回答": answer, "引文": citations}, output_summary="制度解读完成",
                                             **details)
                        state.result["policy_citations"] = citations
                        state.result["policy_answer"] = answer
                        state.result["answer_text"] = "\n\n".join(
                            text for text in (state.result.get("answer_text"), answer) if text
                        )
                        state.result.setdefault("status", "answered")
                        state.trace("hybrid_policy" if hybrid else "policy", "制度检索与解读", documents=len(citations))
                        data_parent, policy_parent = reading, None
                    else:
                        recorder.link(policy_parent, "present")
                        if not rejected:
                            answer = ("制度手册中未找到与该问题相关的依据。" if not chunks
                                      else "已找到制度章节，解读未能在本次预算内完成。")
                            state.result.update(policy_answer=answer, policy_citations=[])
                            state.result["answer_text"] = "\n\n".join(
                                text for text in (state.result.get("answer_text"), answer) if text
                            )
                            state.result.setdefault("status", "answered")
                if data_parent is not None and not rejected:
                    recorder.link(data_parent, "present")
            finally:
                if pool:
                    pool.shutdown(wait=False, cancel_futures=True)

    usage_rows = [tool_loop.token_usage(entry.get("usage") or {}) for entry in captured]
    usage = {key: sum(item[key] for item in usage_rows) for key in tool_loop.token_usage({})}
    for key in ("tool_calls_total", "tool_calls_valid"):
        state.result.setdefault(key, 0)
    state.result.update(
        llm_call_count=attempts, total_tokens=usage["total_tokens"], token_usage=usage,
        latency_ms=round((monotonic() - started) * 1000, 2), verified_qa_cache_disabled=eval_mode,
    )
    parents = [seq for seq in (data_parent, policy_parent) if seq is not None]
    present_step = recorder.start_step("present", previous_seq=parents or None, input_summary="整理查询结果")
    response = presenter.present_result(state.response_state(), catalog, as_of=as_of)
    end = {"answered": "verified", "no_data": "no_data", "unverified_fallback": "unverified",
           "clarified": "clarify", "rejected": "rejected"}.get(response["status"], "error")
    recorder.finish_step(present_step, output_summary={"状态": flow.get_end_label(end), "核对标记": response["verification_badge"]})
    recorder.link(present_step, end)
    recorder.finish(end)
    recorder.summarize(question=question, route=state.route, status=response["status"],
                       answer_text=response["answer_text"], latency_ms=response["latency_ms"], llm_call_count=attempts)
    flow.FLOW_TRACE_STORE.save(recorder, eval_mode=eval_mode)
    return {**response, "trace_id": recorder.trace_id, "flow_trace": recorder.flow_trace}
