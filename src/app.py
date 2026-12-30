"""本地业务工作台的 HTTP 入口。"""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import socket
import sqlite3
from collections import OrderedDict, deque
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import chain
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, quote, urlsplit
from uuid import uuid4

if __package__:
    from . import blind_eval_runner, distractor_eval, eval_isolation, llm_audit, model_config, pipeline
    from .catalog.editor import CatalogEditor
    from .catalog.spreadsheet import export_workbook, import_workbook
    from .chart_recommender import export_result_bytes
    from .flow_definition import FLOW_TRACE_STORE, get_flow_definition
    from .quick_regression import QuickRegression
    from .catalog.store import CatalogStore
    from .project_paths import DEFAULT_AS_OF, EVAL_DIR, EVAL_RUNS_DIR, PROJECT_ROOT, WEB_DIR
    from .session_store import SessionStore
    from .verified_qa_store import VerifiedQAStore
else:
    import blind_eval_runner
    import distractor_eval
    import eval_isolation
    import llm_audit
    import model_config
    import pipeline
    from catalog.editor import CatalogEditor
    from catalog.spreadsheet import export_workbook, import_workbook
    from chart_recommender import export_result_bytes
    from flow_definition import FLOW_TRACE_STORE, get_flow_definition
    from quick_regression import QuickRegression
    from catalog.store import CatalogStore
    from project_paths import DEFAULT_AS_OF, EVAL_DIR, EVAL_RUNS_DIR, PROJECT_ROOT, WEB_DIR
    from session_store import SessionStore
    from verified_qa_store import VerifiedQAStore


PUBLIC_BENCHMARK = EVAL_DIR / "dev_benchmark_v2.json"
PUBLIC_SOURCE = str(PUBLIC_BENCHMARK.relative_to(PROJECT_ROOT))
MAX_BODY = 16 * 1024 * 1024
_LOG = logging.getLogger(__name__)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_INVALID_CELL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_VOTES = {"up", "down"}
_APPROVED = "approv" "ed"
STATIC = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    **{f"/{name}.js": (f"{name}.js", "text/javascript")
       for name in ("app", "trace_inspector", "metadata_editor", "charts")},
}
METADATA_WRITES = {
    "impact": ("preview_impact", ("target_type", "target_id")),
    "fields/update": ("update_field", ("table", "column", "patch")),
    "fields/batch": ("batch_update_fields", ("updates",)),
    "tables/update": ("update_table_meta", ("table", "patch")),
    "enum-dicts/delete": ("delete_enum_dict", ("dict_id",)),
    "cleaning/upsert": ("upsert_cleaning_rule", ("rule",)),
    "cleaning/delete": ("delete_cleaning_rule", ("rule_id",)),
    "metrics/preview": ("preview_metric_sql", ("metric_payload",)),
    "metrics/upsert": ("upsert_metric", ("metric_payload",)),
    "metrics/delete": ("delete_metric", ("metric_id",)),
    "relations/upsert": ("upsert_relation", ("relation_payload",)),
    "relations/delete": ("delete_relation", ("relation_id",)),
    "revisions/rollback": ("rollback_revision", ("revision_id",)),
}
STRATEGIES = {
    "quality-rules": "quality_rules", "handbook": "handbook_sections", "synonyms": "synonyms",
    "security-rules": "security_rules", "domains-and-period": "domains_and_period",
}
MODEL_FIELDS = {
    "profile_id", "provider", "base_url", "model", "api_key", "api_key_env", "timeout_seconds",
    "thinking_mode", "embedding_model", "embedding_base_url", "embedding_api_key", "embedding_api_key_env",
}
# 早期公开报告没有来源字段。只识别仓库登记的五份对比报告。
STAGE0_FILES = {
    "stage0_v2_baseline_20q.json": "v2_frozen_baseline",
    **{f"stage0_{model}_{mode}_20q.json": "stage0_tool_experiment"
       for model in ("flash", "v4pro") for mode in ("think", "nothink")},
}
REPORT_DETAIL = {
    "question_id", "id", "run", "category", "status", "numeric_passed", "process_compliant",
    "failure_reason", "numeric_failure_reason", "business_failure_reason", "condition_review",
    "route", "actual_route", "route_reason", "checklist", "verification", "tool_trace",
    "trace_steps", "flow_summary", "sql", "rows", "columns", "display_columns", "formatted_rows", "answer_text",
    "verification_badge", "unverified_reason", "data_cutoff_notice", "metric_summary", "citations",
    "query_conditions_summary", "chosen_caliber_notice", "tool_calls_total", "tool_calls_valid",
    "latency_ms", "llm_call_count", "total_tokens", "token_usage", "catalog_revision", "stage_diagnostics",
}


class RequestError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class CleaningPreview(CatalogEditor):
    """走编辑器的同一条校验路径，在写入边界返回试跑结果。"""

    def _save(self, original, data, section, target_type, target_id, summary, before, after):
        self._validate_for_save(data)
        return {"ok": True, "message": "规则已通过保存前检查", "rule": after}


def _scope(value):
    if value not in ("phase1", "all"):
        raise RequestError("请选择阶段 1 或全量目录")
    return value


def _observation_day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise RequestError("观测日须使用年-月-日格式")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise RequestError("请选择有效的观测日") from None


def _object(value):
    if not isinstance(value, dict):
        raise RequestError("请求内容须为 JSON 对象")
    return value


def _positive(value, label, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise RequestError(f"{label}须为 1 至 {maximum} 的整数")
    return value


def _unique_members(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RequestError("JSON 对象中存在重复的键")
        result[key] = value
    return result


def _identifier(value, label):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise RequestError(f"{label}格式无效")
    return value


def _clarification_choice(value):
    value = _object(value)
    keys = {"metric_id", "time_event", "field", "id", "raw_text", "conflict_group", "label", "description", "turn_id"}
    if value.keys() - keys or any(
        item is not None and (not isinstance(item, str) or len(item) > 2000 or _INVALID_CELL.search(item))
        for item in value.values()
    ):
        raise RequestError("澄清选项格式无效")
    if value.get("field") and value.get("time_event") not in (None, value["field"]):
        raise RequestError("只能选择一个时间字段")
    if bool(value.get("metric_id")) == bool(value.get("time_event") or value.get("field")):
        raise RequestError("请选择一个待确认的指标或时间字段")
    return value


def _result_export(payload):
    columns, rows = payload.get("columns"), payload.get("rows")
    fmt, title = payload.get("format"), payload.get("title", "查询结果")
    if fmt not in ("csv", "xlsx"):
        raise RequestError("导出格式只支持 CSV 或 Excel")
    if not isinstance(title, str) or not title.strip() or len(title) > 120 or any(
        ord(character) < 32 for character in title
    ) or _INVALID_CELL.search(title):
        raise RequestError("导出标题须为不超过 120 字的有效文本")
    if not isinstance(columns, list) or not 0 < len(columns) <= 16384 or any(
        not isinstance(column, str) or not column.strip() for column in columns
    ):
        raise RequestError("导出需要提供有效的列名列表")
    if not isinstance(rows, list) or any(not isinstance(row, list) or len(row) != len(columns) for row in rows):
        raise RequestError("导出数据的每行须与列名数量一致")
    for row in chain((columns,), rows):
        for value in row:
            if isinstance(value, str):
                if _INVALID_CELL.search(value) or (fmt == "xlsx" and len(value) > 32767):
                    raise RequestError("导出单元格含有无效字符或超出长度限制")
            elif value is not None and (
                type(value) not in (int, float, bool) or isinstance(value, float) and not math.isfinite(value)
            ):
                raise RequestError("导出单元格须为文本、有限数值、布尔值或空值")
    mime = ("text/csv; charset=utf-8" if fmt == "csv" else
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    name = re.sub(r'[\\/:*?"<>|]', "_", title.strip()).strip(".") or "查询结果"
    return export_result_bytes(columns, rows, fmt=fmt, title=title), mime, f"result.{fmt}", f"{name}.{fmt}"


def _invalid_constant(_):
    raise RequestError("JSON 中的数值必须有限")


def _public_benchmark():
    if PUBLIC_BENCHMARK.is_symlink() or PUBLIC_BENCHMARK.resolve() != PROJECT_ROOT / PUBLIC_SOURCE:
        raise RequestError("公开开发集路径无效")
    benchmark = json.loads(PUBLIC_BENCHMARK.read_text(encoding="utf-8"))
    if eval_isolation.is_blind_benchmark(PUBLIC_SOURCE, benchmark=benchmark):
        raise RequestError("当前题集未登记为公开开发集")
    return benchmark


def _public_questions(benchmark, catalog):
    allowed = {name.casefold() for name in catalog.get_scope_tables()}
    return [
        item for item in benchmark["questions"]
        if not item.get("ground_truth_sql")
        or distractor_eval.physical_tables(item["ground_truth_sql"]) <= allowed
    ]


def _report_phase(path, report, benchmark):
    if path.name in STAGE0_FILES and report.get("system") == STAGE0_FILES[path.name]:
        return 0
    meta = report.get("metadata")
    if isinstance(meta, dict) and meta.get("benchmark_version") == benchmark.get("version"):
        if isinstance(report.get("sql_metrics"), dict) and isinstance(report.get("acceptance"), dict):
            return 1
    if not eval_isolation.is_blind_benchmark(report=report, report_path=path.name):
        if path.stem.startswith("stage0"):
            return 0
        if path.stem.startswith(("stage1", "phase1")):
            return 1
    return None


def _report_file(path, directory):
    return (not path.is_symlink() and path.resolve().parent == directory
            and not eval_isolation.is_blind_benchmark(PUBLIC_SOURCE, report_path=path.name)
            and path.is_file())


def _report_categories(report, rows):
    if report.get("by_category"):
        return report["by_category"]
    groups = {}
    for row in rows:
        category = row.get("category") or "未分类"
        stats = groups.setdefault(category, {"total_attempts": 0, "numeric_passed": 0})
        stats["total_attempts"] += 1
        stats["numeric_passed"] += row.get("numeric_passed") is True
    for stats in groups.values():
        stats["numeric_accuracy"] = stats["numeric_passed"] / stats["total_attempts"]
    return groups


def _public_reports(runs_dir):
    if not runs_dir.is_dir() or runs_dir.resolve() != runs_dir.absolute():
        return []
    directory = runs_dir.resolve()
    benchmark = _public_benchmark()
    questions = {str(item["id"]): item["question"] for item in benchmark["questions"]}
    reports = []
    for path in sorted(directory.glob("*.json")):
        try:
            if not _report_file(path, directory):
                continue
            report = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(report, dict) or eval_isolation.is_blind_benchmark(
                PUBLIC_SOURCE, report=report, report_path=path.name
            ):
                continue
            phase = _report_phase(path, report, benchmark)
            records = report.get("records", [])
            if phase is None or not isinstance(records, list):
                continue
            rows = []
            for record in records:
                if not isinstance(record, dict):
                    break
                source = record.get("result", record)
                identifier = str(record.get("question_id", record.get("id", "")))
                if identifier not in questions or not isinstance(source, dict):
                    break
                if eval_isolation.is_blind_benchmark(PUBLIC_SOURCE, report=source):
                    break
                details = {key: source[key] for key in REPORT_DETAIL if key in source}
                rows.append({**details, **{key: record[key] for key in REPORT_DETAIL if key in record},
                             "question_id": identifier, "question": questions[identifier]})
            if len(rows) != len(records) or any(str(q) not in questions for q in report.get("question_ids", [])):
                continue
            meta = report.get("metadata") or {}
            sql_ids = distractor_eval.report_sql_question_ids(report)
            if sql_ids is not None and not sql_ids <= questions.keys():
                continue
            context = {}
            for key in ("model", "scope", "as_of", "catalog_revision", "benchmark_version"):
                outer, inner = report.get(key), meta.get(key)
                context[key] = inner if outer is None else outer if inner in (None, outer) else None
            reports.append({
                "id": path.name, "phase": phase, "format": "json", **context,
                "thinking_mode": report.get("thinking_mode", meta.get("thinking_mode")),
                "date": report.get("date", meta.get("report_date")), "updated_at": path.stat().st_mtime,
                "summary": {key: value for key, value in report.items() if type(value) in (bool, int, float)},
                "sql_metrics": report.get("sql_metrics"), "by_category": _report_categories(report, rows),
                "acceptance": report.get("acceptance"),
                "sql_question_ids": sorted(sql_ids) if sql_ids is not None else None,
                "records": rows,
            })
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            continue
    companions = {Path(item["id"]).stem: item["phase"] for item in reports}
    for stem, phase in companions.items():
        path = directory / f"{stem}.md"
        try:
            if _report_file(path, directory):
                markdown = path.read_text(encoding="utf-8")
                if not re.match(r"^# 阶段\s*" + str(phase) + r"\b", markdown):
                    continue
                reports.append({
                    "id": path.name, "phase": phase, "format": "markdown", "markdown": markdown,
                    "updated_at": path.stat().st_mtime, "records": [], "by_category": {}, "summary": {},
                })
        except (OSError, UnicodeError):
            continue
    return sorted(reports, key=lambda item: (item["updated_at"], item["id"]), reverse=True)


def _latest_distractor_baseline(runs_dir, *, scope, as_of, sql_question_ids, model, catalog_revision, benchmark_version):
    if not model or not catalog_revision or not benchmark_version:
        return None
    for report in _public_reports(runs_dir):
        if report["phase"] != 1 or report["format"] != "json" or report["scope"] != scope:
            continue
        if (report["as_of"] != as_of or report["model"] != model or report["catalog_revision"] != catalog_revision
                or report["benchmark_version"] != benchmark_version
                or report["sql_question_ids"] is None or set(report["sql_question_ids"]) != sql_question_ids):
            continue
        metrics = report["sql_metrics"]
        if not isinstance(metrics, dict):
            continue
        accuracy = metrics.get("numeric_accuracy")
        if type(accuracy) in (int, float) and 0 <= accuracy <= 1:
            return accuracy
    return None


class Workbench:
    def __init__(self, editor, runs_dir, *, session_store=None, verified_qa_store=None):
        self.editor = editor
        self.runs_dir = Path(runs_dir)
        self.blind = blind_eval_runner.BlindEvalManager(runs_dir=runs_dir)
        self.distractor_e2e = distractor_eval.DistractorE2EManager()
        self.quick_regression = QuickRegression()
        self.audit_details = deque(maxlen=100)
        self.audit_lock = Lock()
        self._exports = OrderedDict()
        self._export_lock = Lock()
        self.sessions = SessionStore() if session_store is None else session_store
        self.verified_qa = VerifiedQAStore() if verified_qa_store is None else verified_qa_store
        self._qa_catalog = None
        self._qa_catalog_signature = None
        self._qa_lock = Lock()

    def _cache_export(self, result):
        if (result.get("verified_qa_cache_disabled") or result.get("status") not in
                {"answered", "no_data", "unverified_fallback"} or not result.get("columns")
                or not isinstance(result.get("rows"), list)):
            return result
        export_id = uuid4().hex
        data = {"columns": list(result["columns"]), "rows": [list(row) for row in result["rows"]]}
        with self._export_lock:
            self._exports[export_id] = data
            if len(self._exports) > 100:
                self._exports.popitem(last=False)
        return {**result, "export_id": export_id}

    def export_result(self, payload):
        export_id = payload.get("export_id")
        if export_id is not None:
            _identifier(export_id, "导出编号")
            with self._export_lock:
                data = self._exports.get(export_id)
            if data is not None:
                return _result_export({**payload, **data})
        session_id, turn_id = payload.get("session_id"), payload.get("turn_id")
        if session_id is not None or turn_id is not None:
            _identifier(session_id, "会话编号")
            _identifier(turn_id, "轮次编号")
            session = self.sessions.get_session(session_id)
            for turn in (session or {}).get("turns", ()):
                if turn["turn_id"] == turn_id and turn.get("status") in {"answered", "no_data", "unverified_fallback"}:
                    answer = turn.get("answer") or {}
                    if answer.get("columns") and isinstance(answer.get("rows"), list):
                        return _result_export({**payload, "columns": answer["columns"], "rows": answer["rows"]})
            raise RequestError("未找到该轮可导出的查询结果", 404)
        if export_id is not None:
            raise RequestError("导出结果已过期，请重新查询后导出", 404)
        return _result_export(payload)

    def _catalog_for_review(self):
        with self._qa_lock:
            if self._qa_catalog is None:
                self._qa_catalog = CatalogStore(self.editor.catalog_dir, self.editor.connector)
            else:
                self._qa_catalog.reload_if_changed()
            signature = self._qa_catalog._signature
            if signature != self._qa_catalog_signature:
                try:
                    self.verified_qa.refresh_compatibility(self._qa_catalog)
                except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
                    _LOG.warning("无法刷新已验证问答的目录兼容性（%s）。", type(error).__name__)
                else:
                    self._qa_catalog_signature = signature
            return self._qa_catalog

    def _after_catalog_write(self, result):
        if result.get("revision_id"):
            self._catalog_for_review()
        return result

    @staticmethod
    def _daily_trace(trace_id):
        trace = FLOW_TRACE_STORE.get_record(trace_id)
        if trace is None:
            raise RequestError("未找到该次查询记录", 404)
        if trace.get("is_blind_or_eval"):
            raise RequestError("盲测与评测记录不可写入反馈或已验证问答库")
        return trace

    def call_model(self, stage, question, messages, **options):
        config = options.get("config")
        if config is None:
            config = options["config"] = model_config.load_config()
        secrets = llm_audit._request_secrets(config)
        response = None
        with llm_audit.capture_llm_calls() as audit:
            try:
                response = llm_audit.call_llm_audited(stage, question, messages, **options)
                return response
            finally:
                if audit and audit[-1].get("timestamp"):
                    detail = llm_audit._redact({
                        "messages": [{key: message[key] for key in (
                            "role", "content", "name", "tool_call_id", "tool_calls",
                        ) if key in message} for message in messages],
                        "reply": (response or {}).get("content"),
                        "tool_arguments": (response or {}).get("tool_calls") or [],
                    }, secrets)
                    with self.audit_lock:
                        self.audit_details.append((self.audit_key(audit[-1]), detail))

    @staticmethod
    def audit_key(row):
        return tuple(row.get(key) for key in (
            "timestamp", "stage", "model", "status", "elapsed_ms", "total_tokens", "trace_id",
        ))

    def examples(self, scope):
        benchmark = _public_benchmark()
        catalog = CatalogStore(self.editor.catalog_dir, self.editor.connector, scope=scope)
        questions = _public_questions(benchmark, catalog)
        picks = {}
        for item in questions:
            picks.setdefault(item.get("category"), item)
        representatives = list(picks.values())
        examples = (representatives + [item for item in questions if item not in representatives])[:8]
        catalog.reload_if_changed()
        as_of = catalog.effective_as_of()
        tables = catalog.list_tables()
        latest = catalog.get_table_max_dates(as_of)
        period = catalog.effective_period()
        if period:
            start = period.get("start") or period.get("start_date")
            end = period.get("end") or period.get("end_date")
            period = {**period, "start": start, "end": end, "start_date": start, "end_date": end}
        return {
            "scope": scope, "as_of": as_of,
            "business_period": period,
            "table_count": len(tables),
            "scopes": {key: len(catalog.get_scope_tables(key)) for key in ("phase1", "all")},
            "tables": [{"id": item["table"], "name": item.get("name"), "latest_date": latest.get(item["table"])}
                       for item in tables],
            "examples": [{key: item.get(key) for key in ("id", "question", "category")} for item in examples],
        }

    def read(self, path, param):
        if path == "/api/v3/sessions":
            return {"sessions": self.sessions.list_sessions(summary=param("summary") == "1")}
        if match := re.fullmatch(r"/api/v3/sessions/([^/]*)", path):
            session = self.sessions.get_session(_identifier(match[1], "会话编号"))
            if session is None:
                raise RequestError("未找到该会话", 404)
            return session
        if path == "/api/v3/feedback":
            vote, trace_id = param("vote"), param("trace_id")
            if vote is not None and vote not in _VOTES:
                raise RequestError("反馈筛选状态须为点赞或点踩")
            if trace_id is not None:
                _identifier(trace_id, "链路编号")
            return {"feedback": self.verified_qa.list_feedback(vote=vote, trace_id=trace_id)}
        if path == "/api/v3/verified-qa":
            status = param("review_status")
            if status not in (None, _APPROVED, "rejected", "needs_recheck"):
                raise RequestError("审核筛选状态无效")
            self._catalog_for_review()
            return {"verified_qa": self.verified_qa.list_verified_qa(review_status=status)}
        if path == "/api/model-status":
            return model_config.config_status()
        if path == "/api/model-ollama-models":
            return model_config.discover_ollama_models(param("base_url", "http://127.0.0.1:11434"))
        if path == "/api/model-presets":
            return model_config.MODEL_PROVIDER_PRESETS
        if path == "/api/v3/examples":
            return self.examples(_scope(param("scope", "all")))
        if path == "/api/v3/metadata/snapshot":
            data = self.editor.get_governance_snapshot(_scope(param("scope", "all")))
            return {
                **{key: data[key] for key in (
                    "scope", "revision", "revision_id", "pending_review_fields", "core_sensitive_columns",
                    "metrics", "relations", "catalog_stats", "cross_table_alias_inconsistencies", "effective_period",
                    "sql_timeout_seconds", "max_fetch_rows", "readonly_enforced",
                    *STRATEGIES.values(),
                )},
                "tables": data["entities"]["tables"], "enums_and_cleaning": data["values"],
            }
        if path == "/api/v3/flow-definition":
            return get_flow_definition()
        if path == "/api/v3/flow-traces":
            try:
                limit = int(param("limit", "50"))
            except ValueError:
                raise RequestError("链路条数须为整数") from None
            return {"traces": FLOW_TRACE_STORE.list_recent(_positive(limit, "链路条数", 200))}
        if match := re.fullmatch(r"/api/v3/flow-traces/([A-Za-z0-9_-]+)(?:/steps/([0-9]+))?", path):
            trace_id, seq = match.groups()
            record = FLOW_TRACE_STORE.get_record(trace_id)
            if record is None:
                raise RequestError("未找到该次查询链路", 404)
            if seq is None:
                return record
            details = FLOW_TRACE_STORE.get_step_details(trace_id, int(seq))
            if details is None and not any(step["seq"] == int(seq) for step in record["flow_trace"]["steps"]):
                raise RequestError("未找到该链路步骤", 404)
            return {"trace_id": trace_id, "seq": int(seq), "details": details or {}}
        operation = path.removeprefix("/api/v3/metadata/")
        if operation in STRATEGIES:
            key = STRATEGIES[operation]
            data = self.editor.get_strategy(key)
            return {{"handbook_sections": "sections", "synonyms": "synonym_groups"}[key]: data} if isinstance(data, list) else data
        if operation == "quick-regression/status":
            return self.quick_regression.status(param("job_id"))
        if match := re.fullmatch(r"/api/v3/metadata/tables/([A-Za-z0-9_]+)", path):
            entry = self.editor.get_governance_snapshot()["entities"]["tables"].get(match[1])
            if entry is None:
                raise RequestError("目录中未找到指定表", 404)
            return entry
        if path == "/api/v3/metadata/revisions":
            return self.editor.list_revisions(limit=2**63 - 1)
        if path == "/api/v3/eval-reports":
            return {"reports": _public_reports(self.runs_dir)}
        if path == "/api/v3/blind-eval/status":
            return self.blind.get_status(param("job_id"))
        if path == "/api/v3/blind-eval/details":
            return {"details": self.blind.get_details()}
        if path == "/api/v3/distractor-e2e/status":
            return self.distractor_e2e.get_status(param("job_id"))
        if path == "/api/v3/llm-logs":
            try:
                limit = int(param("limit", "100"))
            except ValueError:
                raise RequestError("日志条数须为整数") from None
            records = llm_audit.read_recent_llm_logs(
                _positive(limit, "日志条数", 1000), stage=param("stage") or None, status=param("status") or None,
            )
            with self.audit_lock:
                details = {}
                for key, detail in self.audit_details:
                    details[key] = {} if key in details else detail
            return {"logs": [{**row, **details.get(self.audit_key(row), {})} for row in records]}
        raise RequestError("接口不存在", 404)

    def write(self, path, payload):
        if path == "/api/v3/feedback":
            trace_id = _identifier(payload.get("trace_id"), "链路编号")
            vote, comment = payload.get("vote"), payload.get("comment")
            if vote not in ("up", "down"):
                raise RequestError("请选择点赞或点踩")
            if comment is not None and (
                not isinstance(comment, str) or len(comment) > 1000 or _INVALID_CELL.search(comment)
            ):
                raise RequestError("反馈备注须为不超过 1000 字的文本")
            trace = self._daily_trace(trace_id)
            return self.verified_qa.record_feedback(trace_id, vote, comment=comment, question=trace.get("question"))
        if match := re.fullmatch(r"/api/v3/audit/([^/]*)/review", path):
            trace_id = _identifier(match[1], "链路编号")
            status = payload.get("review_status")
            if status in (_APPROVED, "通过入库"):
                status = _APPROVED
            elif status in ("rejected", "不通过"):
                status = "rejected"
            else:
                raise RequestError("请选择通过入库或不通过")
            trace = self._daily_trace(trace_id)
            return self.verified_qa.review_trace(trace_id, trace, status, self._catalog_for_review())
        if path in {"/api/model-config", "/api/model-config/test"}:
            payload = {key: value for key, value in payload.items() if key in MODEL_FIELDS}
            if path.endswith("/test"):
                return model_config.test_model_connection(payload)
            return model_config.save_model_config(payload)
        if path == "/api/model-profiles":
            return model_config.save_model_profile(payload)
        if path == "/api/model-profiles/switch":
            return model_config.switch_model_profile(payload.get("profile_id"))
        if path == "/api/v3/query":
            question = payload.get("question")
            session_id = payload.get("session_id")
            if session_id is not None:
                _identifier(session_id, "会话编号")
            choice = payload.get("clarification_choice")
            turn_id = payload.get("turn_id")
            if "turn_id" in payload:
                _identifier(turn_id, "澄清轮次编号")
                if choice is None:
                    raise RequestError("指定澄清轮次时必须提供澄清选项")
            if choice is not None:
                if session_id is None:
                    raise RequestError("点选澄清选项需要提供会话编号")
                choice = dict(_clarification_choice(choice))
                if "turn_id" in choice:
                    nested_turn_id = _identifier(choice.pop("turn_id"), "澄清轮次编号")
                    if turn_id is not None and turn_id != nested_turn_id:
                        raise RequestError("请求中的两个澄清轮次编号不一致")
                    turn_id = nested_turn_id
                if turn_id is None:
                    raise RequestError("点选澄清选项需要提供澄清轮次编号")
            if choice is not None and question is None:
                question = ""
            if not isinstance(question, str) or (choice is None and not question.strip()):
                raise RequestError("请输入要查询的问题")
            if _INVALID_CELL.search(question):
                raise RequestError("问句含有无效字符，请检查输入")
            mode = payload.get("thinking_mode")
            if mode not in (None, "enabled", "disabled"):
                raise RequestError("思考模式只能设为启用或停用")
            scope = _scope(payload["scope"]) if "scope" in payload else None
            catalog = self._catalog_for_review()
            if scope is not None and scope != catalog.scope:
                catalog = CatalogStore(self.editor.catalog_dir, self.editor.connector, scope=scope)
            as_of = _observation_day(payload["as_of"]) if "as_of" in payload else None
            if as_of is None and choice is None:
                as_of = catalog.effective_as_of()
            result = pipeline.run_query_v3(
                question.strip(), scope=scope, as_of=as_of,
                thinking_mode=mode,
                config=model_config.load_config(), llm_caller=self.call_model, catalog=catalog,
                session_id=session_id, clarification_choice=choice, session_store=self.sessions,
                verified_qa_store=self.verified_qa,
                **({"turn_id": turn_id} if turn_id is not None else {}),
            )
            return self._cache_export(result)
        if path == "/api/v3/blind-eval/start":
            benchmark = payload.get("benchmark", payload.get("benchmark_payload", payload))
            if isinstance(benchmark, dict) and "as_of" in benchmark:
                _observation_day(benchmark["as_of"])
            job_id = self.blind.start_job(
                benchmark, runs=_positive(payload.get("runs", 1), "评测轮数", 20),
                scope=_scope(payload.get("scope", "phase1")),
                concurrency=_positive(payload.get("concurrency", 4), "并发数", 32),
            )
            return self.blind.get_status(job_id)
        if path == "/api/v3/blind-eval/cancel":
            return self.blind.cancel_job(payload.get("job_id"))
        if path == "/api/v3/blind-eval/clear":
            result = self.blind.clear_job()
            FLOW_TRACE_STORE.clear_memory()
            return result
        if path == "/api/v3/distractor-eval":
            scope = _scope(payload.get("scope", "phase1"))
            catalog = CatalogStore(self.editor.catalog_dir, self.editor.connector, scope=scope)
            return distractor_eval.evaluate_table_retrieval_robustness(
                _public_questions(_public_benchmark(), catalog), scope=scope,
                distractor_tables=payload.get("tables"), catalog_dir=self.editor.catalog_dir,
                distractor_relations=payload.get("relations"), distractor_metrics=payload.get("metrics"),
            )
        if path == "/api/v3/distractor-e2e/start":
            scope = _scope(payload.get("scope", "phase1"))
            concurrency = _positive(payload.get("concurrency", 4), "并发数", 32)
            rerun = payload.get("rerun_baseline", False)
            if type(rerun) is not bool:
                raise RequestError("同步重跑基准选项必须为布尔值")
            benchmark = _public_benchmark()
            as_of = _observation_day(benchmark.get("as_of", DEFAULT_AS_OF))
            catalog = CatalogStore(self.editor.catalog_dir, self.editor.connector, scope=scope)
            questions = [item for item in _public_questions(benchmark, catalog)
                         if item.get("ground_truth_sql") and distractor_eval.physical_tables(item["ground_truth_sql"])]
            settings = model_config.load_config()
            baseline = None
            if not rerun:
                baseline = _latest_distractor_baseline(
                    self.runs_dir, scope=scope, as_of=as_of, sql_question_ids={str(item["id"]) for item in questions},
                    model=settings.get("model"), catalog_revision=self.editor.list_revisions(limit=1)[0]["revision_id"],
                    benchmark_version=benchmark.get("version"),
                )

            def run_query(question, **options):
                return pipeline.run_query_v3(question, config=settings, **options)

            job_id = self.distractor_e2e.start_job(
                questions, scope=scope, distractor_tables=payload.get("tables"), concurrency=concurrency,
                distractor_relations=payload.get("relations"), distractor_metrics=payload.get("metrics"),
                db_path=self.editor.connector.db_path, catalog_dir=self.editor.catalog_dir,
                as_of=as_of, baseline_accuracy=baseline, query_runner=run_query,
            )
            return self.distractor_e2e.get_status(job_id)
        if path == "/api/v3/distractor-e2e/cancel":
            return self.distractor_e2e.cancel_job(payload.get("job_id"))
        if path == "/api/v3/distractor-e2e/clear":
            result = self.distractor_e2e.clear_job()
            FLOW_TRACE_STORE.clear_memory()
            return result
        prefix = "/api/v3/metadata/"
        if path.startswith(prefix):
            operation = path.removeprefix(prefix)
            if operation in STRATEGIES:
                return self._after_catalog_write(self.editor.update_strategy(STRATEGIES[operation], payload))
            if operation == "enum-dicts/upsert":
                return self._after_catalog_write(self.editor.upsert_enum_dict(payload.get("dict_payload", payload)))
            if operation == "infer-time-grain":
                return self.editor.infer_time_grain(payload.get("table"), payload.get("column", payload.get("field")))
            if operation == "quality-rules/run":
                return self.editor.run_quality_rules()
            if match := re.fullmatch(r"tables/([A-Za-z0-9_]+)", operation):
                if match[1] != "update":
                    return self._after_catalog_write(self.editor.update_table_meta(match[1], payload.get("patch", payload)))
            if operation in {"import/preview", "import/apply"}:
                result = import_workbook(self.editor, payload.get("filename"), payload.get("content_base64"),
                                         apply=operation == "import/apply", expected_revision=payload.get("expected_revision"),
                                         workbook_sha256=payload.get("workbook_sha256"))
                return self._after_catalog_write(result) if operation == "import/apply" and result["ok"] else result
            if operation == "quick-regression/start":
                scope = _scope(payload.get("scope", "all"))
                benchmark = _public_benchmark()
                catalog = CatalogStore(self.editor.catalog_dir, self.editor.connector, scope=scope)
                questions = _public_questions(benchmark, catalog)
                settings = model_config.load_config()
                def run_query(question, **options):
                    return pipeline.run_query_v3(question, catalog=catalog, config=settings, **options)
                return self.quick_regression.start(
                    payload.get("mode", "sample12"), questions, _public_reports(self.runs_dir), run_query,
                    scope=scope, as_of=benchmark.get("as_of", DEFAULT_AS_OF),
                    concurrency=_positive(payload.get("concurrency", 4), "并发数", 32),
                )
            if operation == "quick-regression/cancel":
                return self.quick_regression.cancel(payload.get("job_id"))
            if operation == "cleaning/preview":
                engine = CleaningPreview(self.editor.catalog_dir, self.editor.connector)
                return engine.upsert_cleaning_rule(payload.get("rule"))
            if operation in METADATA_WRITES:
                method, keys = METADATA_WRITES[operation]
                args = {key: payload[key] for key in keys if key in payload}
                if len(args) != len(keys):
                    raise RequestError("请求缺少必要字段，请检查表单")
                if operation == "fields/update" and "mark_reviewed" in payload:
                    args["mark_reviewed"] = payload["mark_reviewed"]
                return self._after_catalog_write(getattr(self.editor, method)(**args))
        raise RequestError("接口不存在", 404)

    def delete(self, path):
        if match := re.fullmatch(r"/api/model-profiles/([^/]+)", path):
            return model_config.delete_model_profile(match[1])
        if path == "/api/v3/sessions":
            return {"deleted": self.sessions.clear_all_sessions()}
        if match := re.fullmatch(r"/api/v3/sessions/([^/]*)", path):
            if not self.sessions.delete_session(_identifier(match[1], "会话编号")):
                raise RequestError("未找到该会话", 404)
            return {"deleted": True}
        if match := re.fullmatch(r"/api/v3/verified-qa/([^/]*)", path):
            if not self.verified_qa.delete_verified_qa(_identifier(match[1], "问答编号")):
                raise RequestError("未找到该条问答", 404)
            return {"deleted": True}
        raise RequestError("接口不存在", 404)


class WorkbenchHandler(BaseHTTPRequestHandler):
    server_version = "Workbench"

    def log_message(self, format, *args):
        pass

    def _send(self, body, content_type, status=200, filename=None, download_name=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if filename:
            disposition = f'attachment; filename="{filename}"'
            if download_name:
                disposition += f"; filename*=UTF-8''{quote(download_name, safe='')}"
            self.send_header("Content-Disposition", disposition)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value, status=200):
        self._send(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                   "application/json; charset=utf-8", status)

    def _payload(self):
        if self.headers.get_content_type() != "application/json":
            raise RequestError("请以 application/json 提交请求")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise RequestError("请求长度无效") from None
        if not 0 < length <= MAX_BODY:
            raise RequestError("请求内容不能为空，大小上限为 16 MiB")
        try:
            return _object(json.loads(self.rfile.read(length), object_pairs_hook=_unique_members,
                                      parse_constant=_invalid_constant))
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            raise RequestError("无法读取 JSON，请检查文件或表单格式") from None

    def _check_origin(self):
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        local = self.server.server_address
        hosts = {"localhost", "127.0.0.1", self.server.bind_host}
        bound = self.connection.getsockname()
        if isinstance(bound, tuple):
            hosts.add(bound[0])
        accepted = {f"{_url_host(value)}:{local[1]}" for value in hosts}
        if local[1] == 80:
            accepted |= {value.rsplit(":", 1)[0] for value in accepted}
        if (host.casefold() not in accepted or (origin is not None and origin != f"http://{host}")
                or self.headers.get("Sec-Fetch-Site") in {"same-site", "cross-site"}):
            raise RequestError("请从本工作台地址访问接口")

    def _handle(self, method):
        try:
            self._check_origin()
            if not self.path.startswith("/") or self.path.startswith("//"):
                raise RequestError("路径不存在", 404)
            url = urlsplit(self.path)
            params = parse_qs(url.query, keep_blank_values=True)
            def param(key, default=None):
                return params.get(key, [default])[-1]

            state = self.server.workbench
            if method == "DELETE":
                self._json(state.delete(url.path))
            elif method == "POST" and url.path == "/api/v3/export":
                body, mime, filename, download_name = state.export_result(self._payload())
                self._send(body, mime, filename=filename, download_name=download_name)
            elif method in ("POST", "PUT"):
                result = state.write(url.path, self._payload())
                status = 200
                if url.path == "/api/v3/metadata/import/apply" and not result["ok"]:
                    status = 400
                elif url.path == "/api/v3/metadata/enum-dicts/delete" and not result["ok"]:
                    status = 409
                self._json(result, status)
            elif url.path == "/api/v3/metadata/export.xlsx":
                self._send(export_workbook(state.editor, _scope(param("scope", "all"))),
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           filename="metadata.xlsx")
            elif url.path in STATIC:
                filename, content_type = STATIC[url.path]
                asset = WEB_DIR / filename
                if asset.resolve() != asset or not asset.is_file():
                    raise RequestError("静态资源不存在", 404)
                self._send(asset.read_bytes(), f"{content_type}; charset=utf-8")
            elif url.path == "/api/v3/blind-eval/export":
                format_name = param("format", "xlsx")
                if format_name == "xlsx":
                    self._send(state.blind.export_summary_excel(),
                               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                               filename="blind-summary.xlsx")
                elif format_name == "json":
                    self._send(state.blind.export_proctor_archive(), "application/json; charset=utf-8",
                               filename="blind-summary.json")
                else:
                    raise RequestError("导出格式须为 xlsx 或 json")
            else:
                self._json(state.read(url.path, param))
        except (BrokenPipeError, ConnectionResetError):
            return
        except RequestError as error:
            self._json({"ok": False, "error": str(error)}, error.status)
        except ValueError as error:
            message = str(error)
            if message.startswith(("找不到可恢复的目录版本", "未找到指定的盲测任务", "未找到该会话",
                                   "未找到指定的端到端干扰测试", "未找到指定的模型配置方案", "目录中没有登记")):
                status = 404
            elif "冲突" in message or "被复合指标" in message or "已有默认指标" in message:
                status = 409
            else:
                status = 400
            if not re.search(r"[\u3400-\u9fff]", message):
                message = "提交的内容未通过检查，请检查格式与必填项"
            self._json({"ok": False, "error": message}, status)
        except RuntimeError as error:
            message = str(error)
            if message.startswith(("当前盲测任务", "当前没有可导出的盲测汇总", "当前端到端干扰测试")):
                self._json({"ok": False, "error": message}, 409)
            else:
                self._json({"ok": False, "error": "请求执行失败，请检查本地配置与运行环境"}, 500)
        except (TypeError, KeyError, AttributeError):
            self._json({"ok": False, "error": "数据结构不符合接口要求，请检查表单"}, 400)
        except Exception:
            self._json({"ok": False, "error": "无法完成请求，请检查本地服务状态"}, 500)

    def do_GET(self):
        self._handle("GET")

    def do_PUT(self):
        self._handle("PUT")

    def do_POST(self):
        self._handle("POST")

    def do_DELETE(self):
        self._handle("DELETE")


class _IPv6HTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def _url_host(host):
    return f"[{host}]" if ":" in host else host


def create_server(host="127.0.0.1", port=8765, *, editor=None, runs_dir=EVAL_RUNS_DIR,
                  allow_remote=False, session_store=None, verified_qa_store=None):
    if host.casefold() not in {"127.0.0.1", "localhost", "::1"} and not allow_remote:
        raise ValueError("为保护盲测详情和元数据写入接口，工作台默认仅监听回环地址。"
                         "确认需要远程访问时，请显式添加 --allow-remote。")
    address = "127.0.0.1" if host.casefold() == "localhost" else host
    server_class = _IPv6HTTPServer if ":" in address else ThreadingHTTPServer
    server = server_class((address, port), WorkbenchHandler)
    server.bind_host = host.casefold()
    server.workbench = Workbench(editor if editor is not None else CatalogEditor(), runs_dir,
                                 session_store=session_store, verified_qa_store=verified_qa_store)
    return server


def main():
    parser = argparse.ArgumentParser(description="启动本地 AI 问数工作台", add_help=False)
    parser._optionals.title = "选项"
    parser.add_argument("-h", "--help", action="help", help="显示启动选项")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址")
    parser.add_argument("--port", default=8765, type=int, help="监听端口")
    parser.add_argument("--allow-remote", action="store_true", help="显式允许监听非回环地址")
    args = parser.parse_args()
    try:
        server = create_server(args.host, args.port, allow_remote=args.allow_remote)
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    except (OSError, OverflowError) as error:
        parser.exit(1, f"无法监听 {args.host}:{args.port}，请检查地址、端口和本地监听权限（{error}）\n")
    with server:
        print(f"工作台已启动： http://{_url_host(args.host)}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n工作台已停止")


if __name__ == "__main__":
    main()
