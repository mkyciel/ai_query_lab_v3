"""在核对未通过时提供明确标注的只读查询结果。"""
from __future__ import annotations

import re
from time import monotonic

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import walk_in_scope

if __package__ == "src.engine":
    from ..catalog.store import CatalogStore
    from ..db_connector import QueryContext, SQLiteConnector
    from ..intake_router import dump_json
    from ..llm_audit import call_llm_audited
    from ..project_paths import DEFAULT_AS_OF
    from ..security_policy import (
        SQLExecutionError, SecurityViolationError, detect_sql_security_violations, filter_sensitive_ddl,
    )
    from ..toolbox import UnifiedToolbox
    from ..verifier import _SQLAnalysis, _set_branches, _source_scopes, _time_filter_nodes, _uses_aggregate
else:
    from catalog.store import CatalogStore
    from db_connector import QueryContext, SQLiteConnector
    from intake_router import dump_json
    from llm_audit import call_llm_audited
    from project_paths import DEFAULT_AS_OF
    from security_policy import (
        SQLExecutionError, SecurityViolationError, detect_sql_security_violations, filter_sensitive_ddl,
    )
    from toolbox import UnifiedToolbox
    from verifier import _SQLAnalysis, _set_branches, _source_scopes, _time_filter_nodes, _uses_aggregate

from .tool_loop import (
    SQL_GUIDANCE, ReadonlyExecution, call_before, execution_verification, extract_sql, rejected_result,
)


_ROW_COUNT = r"[0-9零〇一二两三四五六七八九十百千]+"
_ROW_UNIT = r"(?:[行条笔项名件张人]|个(?!\s*[年月周天日季度]))"
_ROW_LIMIT_REQUEST = re.compile(
    rf"(?:前|后|最多|至多|不超过)\s*{_ROW_COUNT}\s*(?={_ROW_UNIT}|[的，。？！,?!]|$)"
    rf"|(?:取|列出|只看|只要|保留)\s*{_ROW_COUNT}\s*{_ROW_UNIT}"
    rf"|(?:\btop|\bfirst|\blast|\blimit)\s*[- ]?\s*{_ROW_COUNT}\b", re.I,
)
DETAIL_SAMPLE_NOTICE = "SQL 仅返回少量明细样本，请移除未要求的 LIMIT 并提交完整结果。"


def _requests_row_limit(checklist, question):
    return bool(checklist.get("sort_limit") or _ROW_LIMIT_REQUEST.search(question))


def is_unrequested_detail_sample(sql, checklist, catalog, question):
    """识别交付 SQL 最外层的极小明细抽样。"""
    if _requests_row_limit(checklist, question):
        return False
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
        limit = tree.args.get("limit") if isinstance(tree, exp.Query) else None
        size = limit.expression if limit is not None else None
        if not (isinstance(size, exp.Literal) and size.is_int and 1 <= int(size.this) <= 5):
            return False
        analysis = _SQLAnalysis(tree, catalog)
    except (SqlglotError, TypeError, ValueError):
        return False
    if not analysis.scopes or not analysis.active_tables:
        return False
    output = analysis.scopes[-1]
    return (not any(analysis.group_expressions(scope) for scope in _source_scopes(analysis, output))
            and not any(_uses_aggregate(analysis, scope, expression)
                        for scope, expression in _result_expressions(analysis, output)))


def _wanted_tables(checklist, catalog, *, include_related=False):
    names = [(checklist.get("requested_source") or {}).get("table")]
    for item in checklist.get("metrics") or ():
        card = catalog.get_metric(item.get("metric_id")) or {}
        source = card.get("source_table")
        names.append(source)
        if include_related or not source:
            names.extend(card.get("primary_tables", ()))
    for item in checklist.get("time_conditions") or ():
        event = item.get("time_event") or ""
        names.append(event.rpartition(".")[0])
    return list(dict.fromkeys(name for name in names if name))


def _result_expressions(analysis, output):
    for scope in _set_branches(output) or (output,):
        for item in scope.expression.selects:
            if item.is_star:
                qualifier = item.table if isinstance(item, exp.Column) else None
                expressions = [exp.column(name, table=qualifier) for name in analysis._star_names(scope, item)]
            else:
                expressions = [item.unalias()]
            for expression in expressions:
                yield analysis.origin(scope, expression)


def _flag_dimension(analysis, scope, expression):
    scope, expression = analysis.origin(scope, expression)
    if isinstance(expression, (exp.Predicate, exp.Boolean, exp.Case)):
        return True
    refs = analysis.refs(scope, expression)
    if not isinstance(expression, exp.Column) or len(refs) != 1:
        return False
    table, column = next(iter(refs))
    field = analysis.catalog.get_field(table, column) or {}
    enums = analysis.catalog.get_enum_and_cleaning(table, column)["enums"]
    return (field.get("type", "").upper() in {"BOOL", "BOOLEAN"}
            or set(enums) == {"0", "1"}
            or column == "flag" or column.startswith(("is_", "has_")) or column.endswith("_flag"))


def _requests_time_extrema(metrics, catalog):
    for item in metrics:
        card = catalog.get_metric(item.get("metric_id")) or {}
        if str(card.get("aggregation")).upper() in {"MIN", "MAX"}:
            return True
        if re.search(r"(?:最早|最晚|起止|起讫).{0,10}(?:日期|时间|时点)|(?:最早|最晚).{0,10}(?:何时|哪天)",
                     item.get("raw_text") or ""):
            return True
        if re.search(r"\b(?:MIN|MAX)\s*\(", item.get("expression_hint") or "", re.IGNORECASE):
            return True
    return False


def is_exploratory_probe_sql(sql: str, checklist: dict, catalog: CatalogStore, *, question: str = "") -> bool:
    """仅用 SQL 结构和目录判断明显不符合交付形态的试探查询。"""
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
        analysis = _SQLAnalysis(tree, catalog)
    except (SqlglotError, TypeError):
        return True
    if not analysis.scopes:
        return True
    limit = tree.args.get("limit")
    if not _requests_row_limit(checklist, question) and limit is not None:
        size = limit.expression
        if isinstance(size, exp.Literal) and size.is_int and 0 <= int(size.this) <= 20:
            return True
    output = analysis.scopes[-1]
    result_scopes = _source_scopes(analysis, output)
    groups = [(scope, expr) for scope in result_scopes for expr in analysis.group_expressions(scope)]
    if checklist.get("group_by") and not groups:
        return True
    metrics = checklist.get("metrics") or ()
    detail = any(word in (checklist.get("result_shape") or "") for word in ("明细", "列表", "逐条"))
    projections = list(_result_expressions(analysis, output))
    if metrics and not detail and not analysis.group_expressions(output) and not any(
        _uses_aggregate(analysis, scope, expression) for scope, expression in projections
    ):
        return True
    wanted = {name.casefold() for name in _wanted_tables(checklist, catalog)}
    used = {table for scope in analysis.active_scopes for table in analysis.source_tables(scope)}
    if wanted and not wanted.intersection(used):
        return True
    aggregates = [(scope, node) for scope, expression in projections for node in walk_in_scope(expression)
                  if isinstance(node, exp.AggFunc)]
    if aggregates and all(isinstance(node, (exp.Min, exp.Max)) and len(refs := analysis.refs(scope, node.this)) == 1
                          and (catalog.get_field(*next(iter(refs))) or {}).get("time_grain")
                          for scope, node in aggregates) and not _requests_time_extrema(metrics, catalog):
        return True
    has_time_filter = any(next(_time_filter_nodes(analysis, scope, root), None)
                          for scope, root in analysis.conditions(filters=True))
    targets = {name.casefold() for item in checklist.get("exists_conditions") or () if (name := item.get("target_table"))}
    if checklist.get("time_conditions") and targets and not (has_time_filter or targets & used):
        return True
    # 布尔分布和条件计数可用于诊断，但在没有请求该维度时不能代替业务聚合。
    if metrics and not detail and not checklist.get("group_by") and groups and all(
        _flag_dimension(analysis, scope, expression) for scope, expression in groups
    ) and all(_flag_dimension(analysis, scope, expression)
              or isinstance(expression, exp.Count) and isinstance(expression.this, exp.Star)
              for scope, expression in projections):
        return not has_time_filter
    return False


def _related_ddl(question, checklist, toolbox):
    catalog = toolbox.catalog
    allowed = catalog.get_scope_tables()
    names = [name for name in [*_wanted_tables(checklist, catalog, include_related=True), *(
        item.get("target_table") for item in checklist.get("exists_conditions") or ()
    )] if name in allowed]
    matches = catalog.search(question, types=("table", "field", "metric"), top_k=4)
    ranked = [(entry["score"], entry["table"]) for key in ("tables", "fields") for entry in matches[key]]
    ranked.extend((entry["score"], table) for entry in matches["metrics"] for table in entry.get("primary_tables", ()))
    names = list(dict.fromkeys([*names, *(table for _, table in sorted(ranked, reverse=True))]))[:4]
    if not names:
        return ""
    ddl = toolbox.connector.get_database_ddl()
    denied = set(toolbox._sensitive_columns())
    for table in names:
        entry = catalog.get_table(table) or {}
        for column in entry.get("fields", {}):
            if toolbox._denied(table, column):
                denied.add((table, column))
    if toolbox.context:
        for column in toolbox.context.denied_columns or ():
            if "." in column:
                denied.add(tuple(column.rsplit(".", 1)))
            else:
                denied.add(("*", column))
    selected = []
    for statement in sqlglot.parse(ddl, read="sqlite"):
        if isinstance(statement, exp.Create) and isinstance(statement.this, exp.Schema):
            if statement.this.this.name in names:
                selected.append(statement.sql(dialect="sqlite", comments=False) + ";")
    return filter_sensitive_ddl("\n".join(selected), sensitive=denied)


def _regenerate(question, checklist, toolbox, execution_db, as_of, config, caller):
    try:
        ddl = _related_ddl(question, checklist, toolbox)
        if not ddl:
            return {"status": "error", "reason": "目录中没有找到可用于查询的相关表。"}
        response = call_before(execution_db.deadline, caller, "相关表重生成", question, [
            {"role": "system", "content": "根据相关表的建表语句生成一条 SQLite 查询，直接返回 SQL。"
             + SQL_GUIDANCE},
            {"role": "user", "content": dump_json({
                "问句": question, "观测日": as_of, "查询清单": checklist, "相关表结构": ddl,
            })},
        ], config=config, thinking_mode="disabled", max_tokens=1600)
        if not (sql := extract_sql(response.get("content"))):
            return {"status": "error", "reason": "模型未返回可执行的 SQL。"}
        tables = execution_db.check_scope(sql)
        execution = execution_db.execute_readonly(sql, context=toolbox._query_context())
        if is_unrequested_detail_sample(sql, checklist, toolbox.catalog, question):
            return {"status": "error", "reason": DETAIL_SAMPLE_NOTICE}
    except SecurityViolationError as error:
        return rejected_result(toolbox.catalog, as_of, execution_verification(error))
    except (TimeoutError, RuntimeError, ValueError, OSError):
        return {"status": "error", "reason": "相关表重生成未能在预算内完成只读查询。"}
    return {"status": "unverified_fallback", "sql": sql, "execution_result": execution,
            "used_tables": sorted(tables)}


def _unverified_reason(verification):
    for issue in (verification or {}).get("issues", ()):
        if issue.get("severity") == "failed":
            return issue.get("message_for_user") or "有一项交付前核对未通过。"
    return "工具循环在完成交付核对前达到预算或中断，当前结果只通过了只读试跑。"


def _reuse_trial(sql, result, toolbox, execution_db):
    tables = execution_db.check_scope(sql)
    context = toolbox._query_context()
    if context.row_filters or not result or not result.get("ok") or result.get("_trial_sample"):
        result = execution_db.execute_readonly(sql, context=context)
    else:
        denied = set(toolbox._sensitive_columns())
        for name in context.denied_columns:
            table, _, column = name.rpartition(".")
            denied.add((table or "*", column))
        violations = detect_sql_security_violations(sql, db_path=toolbox.connector.db_path, sensitive=denied)
        if violations:
            raise SecurityViolationError(violations[0])
    return {"status": "unverified_fallback", "sql": sql, "execution_result": result,
            "used_tables": sorted(tables)}


def run_fallback(
    question: str, checklist: dict, catalog: CatalogStore, connector: SQLiteConnector, *,
    last_runnable_sql: str | None, last_runnable_result: dict | None, last_verification: dict | None,
    as_of: str = DEFAULT_AS_OF, scope: str | None = None, config: dict | None = None,
    context: QueryContext | None = None, shadow_compare: bool = False, timeout_sec: float = 8.0,
    llm_caller=None, runnable_trials=None, formal_submissions=(), recorder=None,
) -> dict:
    if recorder:
        summary = ("整理首次可执行的正式提交" if formal_submissions else
                   "尝试复用可运行的试跑结果" if last_runnable_sql else "尝试限时重写兜底查询")
        step = recorder.start_step("fallback", input_summary=summary, raw_input={"verification": last_verification})
    model_calls = 0
    technical = {}

    def finish(result):
        if recorder:
            recorder.finish_step(step, llm_call_count=model_calls, raw_output=result,
                                 output_summary={"status": result["status"],
                                                 "说明": result.get("unverified_reason") or result.get("reason")},
                                 **technical)
            if result["status"] == "rejected":
                recorder.link(step, "present", rejected=True)
        return result

    if (last_verification or {}).get("level") == "security_blocked":
        return finish(rejected_result(catalog, as_of, last_verification))
    formal = next((item for item in formal_submissions
                   if not is_unrequested_detail_sample(item[0], checklist, catalog, question)), None)
    if formal:
        sql, execution, verification = formal
        reason = _unverified_reason(verification)
        return finish({
            "status": "unverified_fallback", "sql": sql, "execution_result": execution,
            "used_tables": verification.get("used_tables", []), "verification": verification,
            "needs_fallback": False, "unverified_reason": reason, "verification_badge": "答案未核实",
            "answer_text": "答案未核实。" + reason, "shadow_comparison": None,
        })
    toolbox = UnifiedToolbox(catalog, connector, as_of=as_of, context=context, scope=scope)
    catalog = toolbox.catalog
    actual_caller = llm_caller or call_llm_audited

    def caller(stage, request, messages, **kwargs):
        nonlocal model_calls
        model_calls += 1
        if recorder:
            technical["prompt"] = messages
        response = actual_caller(stage, request, messages, **kwargs)
        if recorder:
            technical["model_reply"] = response
        return response

    if __package__ == "src.engine":
        from ..flow_definition import FALLBACK_TIMEOUT_SECONDS
    else:
        from flow_definition import FALLBACK_TIMEOUT_SECONDS
    deadline = monotonic() + max(0, min(timeout_sec, FALLBACK_TIMEOUT_SECONDS))
    execution_db = ReadonlyExecution(connector, catalog, deadline=deadline)
    previous = None
    trials = runnable_trials if runnable_trials is not None else [(last_runnable_sql, last_runnable_result)]
    for sql, execution in reversed(trials):
        if not sql or is_exploratory_probe_sql(sql, checklist, catalog, question=question):
            continue
        try:
            previous = _reuse_trial(sql, execution, toolbox, execution_db)
            break
        except SecurityViolationError as error:
            return finish(rejected_result(catalog, as_of, execution_verification(error)))
        except SQLExecutionError:
            pass

    shadow = None
    if previous:
        result = previous
        if shadow_compare:
            shadow = _regenerate(question, checklist, toolbox, execution_db, as_of, config, caller)
    else:
        result = _regenerate(question, checklist, toolbox, execution_db, as_of, config, caller)
    if result["status"] == "rejected":
        return finish(result)
    reason = _unverified_reason(last_verification)
    return finish({
        **result, "needs_fallback": False, "verification": last_verification,
        "unverified_reason": reason, "verification_badge": "答案未核实",
        "answer_text": ("答案未核实。" + reason if result["status"] == "unverified_fallback"
                        else f"暂时无法返回查询结果。{result.get('reason', '')}"),
        "shadow_comparison": shadow,
    })
