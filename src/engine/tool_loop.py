"""有预算约束的模型工具循环与交付核对。"""
from __future__ import annotations

import json
import re
from copy import deepcopy
from contextvars import copy_context
from queue import Empty, Queue
from threading import Event, Thread
from time import monotonic

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

if __package__ == "src.engine":
    from ..catalog.store import CatalogStore
    from ..db_connector import QueryContext, QueryTimeoutError, SQLiteConnector
    from ..intake_router import checklist_verification_notices, dump_json, security_rejection
    from ..llm_audit import call_llm_audited, cancel_chat_requests_on
    from ..model_config import load_config, parse_json
    from ..project_paths import DEFAULT_AS_OF
    from ..security_policy import SQLExecutionError, SecurityViolationError, _validate_readonly_sql
    from ..time_resolver import resolve_time_expression
    from ..toolbox import UnifiedToolbox, _matches_type, _reject_constant, _strict_json_object
    from ..verifier import VerificationResult, verify_before_delivery
else:
    from catalog.store import CatalogStore
    from db_connector import QueryContext, QueryTimeoutError, SQLiteConnector
    from intake_router import checklist_verification_notices, dump_json, security_rejection
    from llm_audit import call_llm_audited, cancel_chat_requests_on
    from model_config import load_config, parse_json
    from project_paths import DEFAULT_AS_OF
    from security_policy import SQLExecutionError, SecurityViolationError, _validate_readonly_sql
    from time_resolver import resolve_time_expression
    from toolbox import UnifiedToolbox, _matches_type, _reject_constant, _strict_json_object
    from verifier import VerificationResult, verify_before_delivery


_FENCED_SQL = re.compile(r"```sql\s*(.*?)```", re.I | re.S)
_QUERY_START = re.compile(
    r"^(?:SELECT|WITH|VALUES|INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|REPLACE|ATTACH|DETACH|PRAGMA)\b", re.I,
)

SQL_GUIDANCE = (
    "所有日期区间使用含开始、不含结束的边界，按观测日区分实际事件与已登记计划。"
    "若查询清单指定了明确的时间字段与日期区间，直接基于该时间字段过滤，不要在用户未要求时擅自用其他日期列改写或替换该时间字段。"
    "同环比在 SQL 中输出对比列，向前扩充基期，最终只展示所问周期。"
    "按月分组的首列用 YYYY-MM，按实体分组的首列保留主键或标准码。"
    "遵循已登记的标准指标、关联键、关联有效区间及取值清洗规则，关联汇总时处理一对多扇出。"
    "明确指定的数据来源须用于取数。只输出只读 SQL。"
)


def extract_sql(content):
    source = (content or "").strip()
    fenced = _FENCED_SQL.search(source)
    if fenced:
        return fenced[1].strip()
    return source if _QUERY_START.match(source) else None


def token_usage(usage):
    def get(key):
        value = usage.get(key)
        return max(0, value) if type(value) is int else 0

    details = usage.get("completion_tokens_details")
    included = isinstance(details, dict) and "reasoning_tokens" in details
    reasoning = details["reasoning_tokens"] if included else get("reasoning_tokens")
    reasoning = max(0, reasoning) if type(reasoning) is int else 0
    prompt, completion = get("prompt_tokens"), get("completion_tokens")
    total = get("total_tokens") or prompt + (max(completion, reasoning) if included else completion + reasoning)
    return {"prompt_tokens": prompt, "completion_tokens": completion, "reasoning_tokens": reasoning,
            "total_tokens": total}


def call_before(deadline, caller, stage, question, messages, *, config=None, **kwargs):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("模型调用已达到时间上限")
    settings = dict(load_config() if config is None and caller is call_llm_audited else config or {})
    settings["timeout_seconds"] = min(remaining, float(settings.get("timeout_seconds", remaining)))
    cancel = Event()
    outcomes = Queue(maxsize=1)

    def request():
        try:
            with cancel_chat_requests_on(cancel):
                response = caller(stage, question, messages, config=settings, **kwargs)
        except Exception as error:
            outcomes.put((None, error))
        else:
            outcomes.put((response, None))

    active_context = copy_context()
    Thread(target=active_context.run, args=(request,), daemon=True, name="query-model").start()
    try:
        response, error = outcomes.get(timeout=max(0, deadline - monotonic()))
    except Empty:
        cancel.set()
        raise TimeoutError("模型调用已达到时间上限") from None
    if error:
        raise error
    return response


class ReadonlyExecution:
    """让试跑和交付共享只读执行及作用域检查。"""

    def __init__(self, connector, catalog, *, deadline=None):
        self.connector = connector
        self.allowed_tables = {name.casefold() for name in catalog.get_scope_tables()}
        self.deadline = deadline

    def __getattr__(self, name):
        return getattr(self.connector, name)

    def check_scope(self, sql):
        _validate_readonly_sql(sql)
        try:
            tree = sqlglot.parse_one(sql, read="sqlite")
            tables = {source.name.casefold() for scope in traverse_scope(tree)
                      for _, source in scope.selected_sources.values() if isinstance(source, exp.Table)}
        except SqlglotError:
            raise SQLExecutionError("SQL 无法识别数据来源，请检查查询语句") from None
        if tables - self.allowed_tables:
            raise SecurityViolationError("查询试图访问当前范围外的数据来源。请在可访问的目录范围内重新查询。")
        return tables

    def execute_readonly(self, sql, params=None, *, timeout_seconds=12, **kwargs):
        self.check_scope(sql)
        if self.deadline is not None:
            timeout_seconds = min(timeout_seconds, self.deadline - monotonic())
            if timeout_seconds <= 0:
                raise QueryTimeoutError("只读查询已达到时间上限")
        return self.connector.execute_readonly(sql, params, timeout_seconds=timeout_seconds, **kwargs)


def execution_verification(error):
    verification = VerificationResult()
    if isinstance(error, SecurityViolationError):
        verification.add("V1", str(error), "security_blocked")
    else:
        verification.add("V1", "SQL 未通过只读执行，请根据试跑错误修正查询。")
    return verification.finish()


def rejected_result(catalog, as_of, verification):
    issue = next((issue for issue in verification.get("issues", ()) if issue["severity"] == "security_blocked"), {})
    message = issue.get("message_for_user")
    # SQL 授权器提供通用安全说明，用户话术由目录中相应规则提供。
    reason = "sensitive_column" if message and ("受限列" in message or "敏感" in message) else (
        "write_operation" if message and ("只读" in message or "写入" in message) else None
    )
    rejection = security_rejection(catalog, as_of, reason, message=message)
    return {"status": "rejected", "verification": verification, "rejection": rejection,
            "answer_text": rejection["answer_text"], "needs_fallback": False}


def _calls(response):
    raw_calls = (response.get("raw_message") or {}).get("tool_calls")
    supplied = raw_calls if isinstance(raw_calls, list) else response.get("tool_calls")
    supplied = supplied if isinstance(supplied, list) else []
    result = []
    seen = set()
    for index, call in enumerate(supplied):
        if not isinstance(call, dict):
            continue
        function = call.get("function")
        if (call.get("type", "function") != "function" or not isinstance(function, dict)
                or not isinstance(function.get("name"), str)):
            continue
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id or call_id in seen:
            call_id = f"call_{index}_{len(seen)}"
            while call_id in seen:
                call_id += "_"
        seen.add(call_id)
        arguments = function.get("arguments")
        result.append({"id": call_id, "type": "function", "function": {
            "name": function["name"], "arguments": arguments if isinstance(arguments, str) else dump_json(arguments),
        }})
    return result, len(supplied)


def _unexecuted_call_is_valid(function, schemas):
    """循环提前结束时，继续统计已发出的调用格式，无需实际执行工具。"""
    schema = schemas.get(function["name"])
    if not schema:
        return False
    try:
        arguments = json.loads(function["arguments"], object_pairs_hook=_strict_json_object,
                               parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return False
    properties = schema["properties"]
    return (isinstance(arguments, dict) and set(schema["required"]) <= arguments.keys()
            and all(key in properties and _matches_type(value, properties[key]) for key, value in arguments.items()))


_MAX_TOTAL_TOKENS = 40000


class _LoopBudget:
    def __init__(self, caller, question, config, timeout, tokens):
        self.caller = caller
        self.question = question
        self.config = config
        self.deadline = monotonic() + max(0, min(timeout, 25))
        self.max_tokens = max(0, min(tokens, _MAX_TOTAL_TOKENS))
        self.call_count = 0
        self.tokens = 0

    def available(self):
        return self.call_count < 8 and self.tokens < self.max_tokens and monotonic() < self.deadline

    def call(self, stage, messages, *, max_tokens=2200, **kwargs):
        # 使用消息体大小估算入参开销，返回后用服务端实际用量记账。
        prompt_estimate = max(1, (len(dump_json((messages, kwargs.get("tools"))).encode("utf-8")) + 2) // 3)
        remaining = self.max_tokens - self.tokens - prompt_estimate
        if not self.available() or remaining <= 0:
            raise TimeoutError("工具循环已达到模型调用预算")
        self.call_count += 1
        response = call_before(self.deadline, self.caller, stage, self.question, deepcopy(messages),
                               config=self.config, max_tokens=min(max_tokens, remaining), **kwargs)
        usage = token_usage(response.get("usage") or {})
        self.tokens += usage["total_tokens"] or (
            prompt_estimate + (len(dump_json(response).encode("utf-8")) + 2) // 3
        )
        return response


def _initial_messages(question, checklist, as_of):
    return [
        {"role": "system", "content": (
            "你负责按查询清单完成取数。先查目录，再根据范围内的真实表和字段生成 SQLite SQL。"
            + SQL_GUIDANCE
            + "相互独立的工具调用可在同一轮并行发起，例如同时为两张表分别调用 get_table_detail，并调用 find_join_paths。"
            "快照条件（截至观测日/现在）表示取观测日当前全量存量状态，不需要对业务日期列加日期范围过滤。"
            "历史快照必须遵循指标卡配置，仍需保留清单中另行提出的日期区间。"
            "SQL 直接使用目录中查到的真实枚举码值，禁止猜测英文状态码。"
            "表详情没有给出所需枚举取值时，先调用 lookup_field_values 核实。"
            "拿齐表结构、关联与枚举后，直接编写满足查询要求的完整 SQL，"
            "不要先执行无分组的探测性 COUNT(*)。调用 dry_run_sql 验证，成功后立即调用 submit_answer 提交。"
            "所有面向用户的文字用简体中文。"
        )},
        {"role": "user", "content": dump_json({
            "问句": question, "观测日": as_of, "查询清单": checklist,
            "确定性时间区间": checklist.get("time_conditions") or resolve_time_expression(question, as_of),
        })},
    ]


def run_tool_loop(
    question: str, checklist: dict, catalog: CatalogStore, connector: SQLiteConnector, *,
    as_of: str = DEFAULT_AS_OF, scope: str | None = None, config: dict | None = None,
    thinking_mode: str | None = None, context: QueryContext | None = None, llm_caller=None,
    max_main_steps: int = 7, max_verify_retries: int = 2, max_total_tokens: int = _MAX_TOTAL_TOKENS,
    soft_timeout_sec: float = 25.0,
) -> dict:
    budget = _LoopBudget(llm_caller or call_llm_audited, question, config, soft_timeout_sec, max_total_tokens)
    toolbox = UnifiedToolbox(catalog, connector, as_of=as_of, context=context, scope=scope)
    catalog = toolbox.catalog
    execution_db = ReadonlyExecution(connector, catalog, deadline=budget.deadline)
    toolbox.connector = execution_db
    messages = _initial_messages(question, checklist, as_of)
    schemas = toolbox.openai_tool_schemas([
        "search_catalog", "get_table_detail", "get_metric_detail", "lookup_field_values", "find_join_paths",
        "resolve_time_expr", "search_policy_docs", "dry_run_sql", "submit_answer",
    ])
    parameter_schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in schemas}
    last_sql = last_verification = None
    executed_sql = executed_result = executed_verification = None
    main_steps = retries = 0
    tool_calls_total = tool_calls_valid = 0
    reviewing = semantic_review_used = False

    def review(**evidence):
        nonlocal semantic_review_used, tool_calls_total
        if semantic_review_used or not budget.available():
            return {}
        semantic_review_used = True
        response = budget.call("轻量语义复核", [
            {"role": "system", "content": (
                "按未确认条件的零起始顺序返回 JSON 对象。filters 每项含 index 和实际筛选的 field（表.字段）。"
                "group_by 每项含 index 和满足要求的候选 field。exists_conditions 每项含 index 和 covered，"
                "仅当已关联的子查询确实按自然语言要求筛选时填写 covered 为 true。"
                "对 inferred 筛选，使用实际子表谓词核对原文含义。关联键等式本身不能证明筛选已满足。无法追溯或确认的项省略。"
            )},
            {"role": "user", "content": dump_json(evidence)},
        ], max_tokens=450, thinking_mode="disabled", response_format={"type": "json_object"})
        _, supplied = _calls(response)
        tool_calls_total += supplied
        return parse_json(response.get("content"))

    submission = None

    def verify(sql, execution, verifier_db, semantic_reviewer=None):
        verification = verify_before_delivery(
            checklist, sql, execution, catalog, verifier_db, path_type="tool_loop",
            as_of=as_of, semantic_reviewer=semantic_reviewer,
        )
        source = (checklist.get("requested_source") or {}).get("table")
        if verification["level"] in {"passed", "passed_with_notes", "unverified"} and source and source not in verification.get("used_tables", ()):
            required = VerificationResult(used_tables=verification.get("used_tables", []),
                                          used_fields=verification.get("used_fields", []))
            required.add("V2", f"SQL 未使用指定的数据来源「{source}」，请按该来源重写查询。")
            verification = required.finish()
        return verification

    def finish_submission(sql, execution, verification, explanation="", policy_citations=()):
        nonlocal submission, last_verification
        last_verification = verification
        if verification["level"] == "security_blocked":
            submission = rejected_result(catalog, as_of, verification)
        elif verification["passed"] or verification["level"] == "unverified":
            unverified = verification["level"] == "unverified"
            doc_ids = {item["doc_id"] for item in catalog._data["chunks"]}
            submission = {"status": ("unverified_fallback" if unverified else
                                     "no_data" if verification.get("is_empty_no_data") else "answered"),
                          "sql": sql, "execution_result": execution, "verification": verification,
                          "answer_text": explanation if not unverified else "",
                          "unverified_reason": " ".join(checklist_verification_notices(checklist)) or None,
                          "policy_citations": [item for item in policy_citations if item in doc_ids],
                          "needs_fallback": False}

    def submit(*, sql, explanation="", policy_citations=()):
        nonlocal executed_sql, executed_result, executed_verification
        execution = None
        try:
            execution = execution_db.execute_readonly(sql, context=toolbox._query_context())
        except SQLExecutionError as error:
            verification = execution_verification(error)
        else:
            reviewer = review if not semantic_review_used and budget.available() else None
            verification = verify(sql, execution, execution_db, reviewer)
            if verification["level"] != "security_blocked":
                executed_sql, executed_result, executed_verification = sql, execution, verification
        finish_submission(sql, execution, verification, explanation, policy_citations)
        return {"ok": submission is not None and submission["status"] != "rejected",
                "level": verification["level"], "retry_prompt": verification["retry_prompt"]}

    toolbox.verifier_callback = submit
    main_limit, retry_limit = max(0, min(7, max_main_steps)), max(0, min(2, max_verify_retries))
    stop_reason = "工具循环已达到轮次、时间或 Token 上限。"
    while budget.available() and (retries < retry_limit if reviewing else main_steps < main_limit):
        if reviewing:
            retries += 1
        else:
            main_steps += 1
        try:
            response = budget.call("工具循环", messages, tools=schemas, thinking_mode=thinking_mode)
        except TimeoutError:
            break
        except (RuntimeError, OSError, ValueError):
            stop_reason = "模型调用中断，未能完成交付前核对。"
            break

        content = response.get("content") or ""
        calls, supplied = _calls(response)
        tool_calls_total += supplied
        assistant = {"role": "assistant", "content": content}
        if calls:
            assistant["tool_calls"] = calls
        reasoning = response.get("reasoning_content") or (response.get("raw_message") or {}).get("reasoning_content")
        if reasoning:
            assistant["reasoning_content"] = reasoning
        messages.append(assistant)
        submitted_this_turn = False
        for index, call in enumerate(calls, 1):
            function = call["function"]
            name = function["name"]
            previous_verification = last_verification
            # 一轮最多核对一份最终提交，但仍检查后续 SQL 工具调用的安全拦截。
            if name == "submit_answer" and submitted_this_turn:
                toolbox.verifier_callback = None
            tool_result, valid = toolbox.execute_tool_call(name, function["arguments"])
            tool_calls_valid += int(valid)
            toolbox.verifier_callback = submit
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": dump_json(tool_result)})
            if tool_result.get("error_code") == "SECURITY_BLOCKED":
                submission = rejected_result(catalog, as_of, execution_verification(
                    SecurityViolationError(tool_result.get("message") or tool_result.get("error") or "SQL 未通过访问校验")
                ))
            if submission and submission["status"] == "rejected":
                break
            if name == "submit_answer" and valid and last_verification is not previous_verification:
                submitted_this_turn = True
            if name == "dry_run_sql" and tool_result["ok"]:
                last_sql = toolbox.tool_trace[-1]["arguments"]["sql"]
            if monotonic() >= budget.deadline:
                break
        else:
            index = len(calls)
        tool_calls_valid += sum(_unexecuted_call_is_valid(call["function"], parameter_schemas)
                                for call in calls[index:])
        if not calls and (sql := extract_sql(content)):
            submit(sql=sql)
            submitted_this_turn = True
        if submission is not None:
            break
        if submitted_this_turn:
            reviewing = True
            retry = last_verification.get("retry_prompt")
            if retry:
                messages.append({"role": "user", "content": retry})
        elif not calls and not reviewing:
            messages.append({"role": "user", "content": "请使用目录工具并提交一条试跑成功的只读 SQL。"})

    runnable_sql = (submission or {}).get("sql") or last_sql or executed_sql
    runnable_result = executed_result if runnable_sql == executed_sql else None
    if submission is None and runnable_sql:
        verification = executed_verification
        if runnable_result is None:
            # 收口查询仍受数据库行数、超时和访问范围限制。
            final_db = ReadonlyExecution(connector, catalog)
            try:
                runnable_result = final_db.execute_readonly(runnable_sql, context=toolbox._query_context())
            except SQLExecutionError as error:
                verification = execution_verification(error)
                if not verification["is_security_block"] and executed_sql:
                    runnable_sql, runnable_result, verification = executed_sql, executed_result, executed_verification
            else:
                verification = verify(runnable_sql, runnable_result, final_db)
        finish_submission(runnable_sql, runnable_result, verification)

    return {
        **(submission or {"status": "error", "needs_fallback": True, "stop_reason": stop_reason}),
        "last_runnable_sql": runnable_sql,
        "last_runnable_result": runnable_result,
        "last_verification": last_verification, "tool_trace": toolbox.tool_trace,
        "llm_calls": budget.call_count, "total_tokens": budget.tokens, "verify_retries": retries,
        "tool_calls_total": tool_calls_total, "tool_calls_valid": tool_calls_valid,
    }
