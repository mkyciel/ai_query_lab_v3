"""阶段一问数入口，统一路由、执行、核对与呈现。"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import nullcontext
from dataclasses import dataclass, field
from time import monotonic

if __package__ == "src":
    from . import intake_router, presenter, verifier
    from .catalog.store import CatalogStore
    from .db_connector import QueryContext, SQLiteConnector
    from .engine import direct_compiler, fallback, tool_loop
    from .llm_audit import call_llm_audited, capture_llm_calls, suppress_audit_disk_logging
    from .model_config import load_config
    from .project_paths import DEFAULT_AS_OF
    from .security_policy import SQLExecutionError
    from .toolbox import UnifiedToolbox
else:
    import intake_router
    import presenter
    import verifier
    from catalog.store import CatalogStore
    from db_connector import QueryContext, SQLiteConnector
    from engine import direct_compiler, fallback, tool_loop
    from llm_audit import call_llm_audited, capture_llm_calls, suppress_audit_disk_logging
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


def _answer_policy(question, checklist, chunks, data, deadline, caller, config):
    if not chunks:
        return "制度手册中未找到与该问题相关的依据。", []
    documents = {chunk["doc_id"]: chunk for chunk in chunks}
    selection = {key: data.get(key) for key in ("status", "unverified_reason")} if data else None
    if data and (execution := data.get("execution_result")):
        selection.update(columns=execution["columns"], rows=execution["rows"][:12])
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


def _run_data(state, catalog, connector, context, as_of, config, thinking_mode, shadow_fallback, caller, deadline):
    if state.route == "direct_metric":
        checklist = intake_router.execution_checklist(state.checklist, catalog, state.question, as_of, direct=True)
        direct_sql = None
        try:
            compiled = direct_compiler.compile_direct_metric(checklist, catalog, as_of=as_of)
            direct_sql = compiled["sql"]
            state.trace("direct_compile", "标准指标编译")
            toolbox = UnifiedToolbox(catalog, connector, as_of=as_of, context=context)
            execution_db = tool_loop.ReadonlyExecution(connector, catalog, deadline=deadline)
            result = execution_db.execute_readonly(direct_sql, context=toolbox._query_context())
            state.trace("direct_execute", "只读执行", elapsed_ms=result.get("elapsed_ms"))
            verification = verifier.verify_before_delivery(
                checklist, direct_sql, result, catalog, execution_db, path_type="direct_metric", as_of=as_of,
            )
        except direct_compiler.DirectCompilationError as error:
            state.trace("direct_compile", "标准指标编译", "转工具循环", reason=str(error))
            verification = None
        except SQLExecutionError as error:
            state.trace("direct_execute", "只读执行", "执行失败")
            verification = tool_loop.execution_verification(error)
        if verification:
            label = "通过" if verification["passed"] else "安全拦截" if verification["level"] == "security_blocked" else "待修改"
            state.trace("direct_verify", "直算程序核对", label, llm_calls=0, total_tokens=0,
                        issues=verification.get("issues", []))
            if verification["level"] == "security_blocked":
                return tool_loop.rejected_result(catalog, as_of, verification)
            if verification["passed"]:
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
        timeout_sec=min(8, max(0, deadline - monotonic())), llm_caller=caller,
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
    question: str, *, scope: str = "all", as_of: str = DEFAULT_AS_OF,
    context: QueryContext | None = None, config: dict | None = None, thinking_mode: str | None = None,
    eval_mode: bool = False, shadow_fallback: bool = False, catalog: CatalogStore | None = None,
    connector: SQLiteConnector | None = None, llm_caller=None,
) -> dict:
    started = monotonic()
    deadline = started + 35
    connector = connector or (catalog.db_connector if catalog is not None else SQLiteConnector())
    catalog = _scope_catalog(catalog, connector, scope)
    settings = load_config() if config is None and llm_caller is None else config
    actual_caller = llm_caller or call_llm_audited
    state = QueryState(question)
    attempts = 0
    data_limit = 9
    with capture_llm_calls() as captured, suppress_audit_disk_logging() if eval_mode else nullcontext():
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
            question, catalog, as_of=as_of, config=settings, llm_caller=caller,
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
        elif state.route == "policy_qa":
            chunks = _policy_chunks(question, state.checklist, catalog)
            answer, citations = _answer_policy(question, state.checklist, chunks, None, deadline, caller, settings)
            state.trace("policy", "制度检索与解读", documents=len(citations))
            state.result = {"status": "answered", "answer_text": answer, "policy_citations": citations}
        else:
            if state.route == "direct_metric":
                data_limit = 8
            hybrid = state.checklist["intent"] == "hybrid_query"
            pool = ThreadPoolExecutor(max_workers=1) if hybrid else None
            try:
                future = pool.submit(_policy_chunks, question, state.checklist, catalog) if pool else None
                state.result = _run_data(state, catalog, connector, context, as_of, settings, thinking_mode,
                                         shadow_fallback, caller, deadline)
                if future and state.result["status"] != "rejected":
                    try:
                        chunks = future.result(timeout=max(0, deadline - monotonic()))
                    except (FutureTimeoutError, OSError, ValueError):
                        chunks = []
                    answer, citations = _answer_policy(question, state.checklist, chunks, state.result,
                                                       deadline, caller, settings)
                    state.result["policy_answer"] = answer
                    state.result["answer_text"] = "\n\n".join(
                        text for text in (state.result.get("answer_text"), answer) if text
                    )
                    state.result["policy_citations"] = citations
                    state.trace("hybrid_policy", "并行制度检索与组合解读", documents=len(citations))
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
    return presenter.present_result(state.response_state(), catalog, as_of=as_of)
