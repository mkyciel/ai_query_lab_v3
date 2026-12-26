"""在核对未通过时提供明确标注的只读查询结果。"""
from __future__ import annotations

from time import monotonic

import sqlglot
from sqlglot import exp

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

from .tool_loop import (
    SQL_GUIDANCE, ReadonlyExecution, call_before, execution_verification, extract_sql, rejected_result,
)


def _related_ddl(question, checklist, toolbox):
    catalog = toolbox.catalog
    wanted = (checklist.get("requested_source") or {}).get("table")
    names = [wanted] if wanted in catalog.get_scope_tables() else []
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
    if context.row_filters or not result or not result.get("ok"):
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
    llm_caller=None,
) -> dict:
    if (last_verification or {}).get("level") == "security_blocked":
        return rejected_result(catalog, as_of, last_verification)
    toolbox = UnifiedToolbox(catalog, connector, as_of=as_of, context=context, scope=scope)
    catalog = toolbox.catalog
    caller = llm_caller or call_llm_audited
    deadline = monotonic() + max(0, min(timeout_sec, 8))
    execution_db = ReadonlyExecution(connector, catalog, deadline=deadline)
    previous = None
    if last_runnable_sql:
        try:
            previous = _reuse_trial(last_runnable_sql, last_runnable_result, toolbox, execution_db)
        except SecurityViolationError as error:
            return rejected_result(catalog, as_of, execution_verification(error))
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
        return result
    reason = _unverified_reason(last_verification)
    return {
        **result, "needs_fallback": False, "verification": last_verification,
        "unverified_reason": reason, "verification_badge": "答案未核实",
        "answer_text": ("答案未核实。" + reason if result["status"] == "unverified_fallback"
                        else f"暂时无法返回查询结果。{result.get('reason', '')}"),
        "shadow_comparison": shadow,
    }
