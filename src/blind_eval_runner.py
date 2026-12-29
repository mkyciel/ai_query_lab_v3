"""本地盲测任务管理。逐题资料与执行轨迹仅保存在当前进程。"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4

if __package__:
    from .catalog.editor import CatalogEditor
    from .eval_isolation import BENCHMARK_MODE_LABELS, blind_summary, export_blind_summary_excel
    from .eval_scoring import BLIND_FAILURE_LABELS, aggregate_eval_report, score_v3_item
    from .flow_definition import keep_eval_trace_in_result
    from .llm_audit import cancel_chat_requests_on, suppress_audit_disk_logging
    from .project_paths import DEFAULT_AS_OF, EVAL_RUNS_DIR
else:
    from catalog.editor import CatalogEditor
    from eval_isolation import BENCHMARK_MODE_LABELS, blind_summary, export_blind_summary_excel
    from eval_scoring import BLIND_FAILURE_LABELS, aggregate_eval_report, score_v3_item
    from flow_definition import keep_eval_trace_in_result
    from llm_audit import cancel_chat_requests_on, suppress_audit_disk_logging
    from project_paths import DEFAULT_AS_OF, EVAL_RUNS_DIR


MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_ARCHIVE_FORMAT = "blind_eval_summary_v1"
_STATUS_LABELS = {
    "idle": "暂无任务", "running": "评测中", "cancelling": "正在取消",
    "cancelled": "已取消", "finished": "已完成", "failed": "评测失败", "imported": "已导入",
}
_EXPECTED_STATUS = {"answer": "answered", "doc_rag": "answered", "hybrid_sql_doc": "answered",
                    "clarify": "clarified", "reject": "rejected"}
_STATUS_BEHAVIOR = {"clarified": "clarify", "rejected": "reject", "answered": "answer", "no_data": "answer"}


def _load_query_runner():
    try:
        if __package__:
            from .pipeline import run_query_v3
        else:
            from pipeline import run_query_v3
    except ImportError:
        raise RuntimeError("问数入口尚不可用，请检查 pipeline 模块及其依赖") from None
    return run_query_v3


def _current_catalog_revision():
    return CatalogEditor().list_revisions(limit=1)[0]["revision_id"]


def _run_scored_attempt(question, runner, *, run, cancel_event=None, **query_options):
    """审计开关为线程上下文变量，每个评测工作线程都须自行设置。"""
    if cancel_event is not None and cancel_event.is_set():
        return None
    cancellation = cancel_chat_requests_on(cancel_event) if cancel_event is not None else nullcontext()
    trace_scope = keep_eval_trace_in_result() if cancel_event is not None else nullcontext()
    with suppress_audit_disk_logging(), cancellation, trace_scope:
        started = monotonic()
        try:
            result = dict(runner(question["question"], eval_mode=True, **query_options))
        except Exception:
            result = {"status": "error", "error_message": "查询运行失败"}
        if cancel_event is not None and cancel_event.is_set():
            return None
        result.setdefault("latency_ms", round((monotonic() - started) * 1000))
        verification = result.get("verification") or {}
        if "status" not in verification and "level" in verification:
            level = verification["level"]
            result["verification"] = {
                **verification, "status": "passed" if level == "passed_with_notes" else level,
            }
        try:
            score = score_v3_item(question, result)
        except Exception:
            score = {
                "category": question.get("category"), "process_compliant": False,
                "blind_failure_code": "runtime_error", "business_failure_reason": "评分执行失败",
            }
        return {"run": run, "question": question, "result": result, "score": score}


def _validate_question(item, position):
    if not isinstance(item, dict) or not isinstance(item.get("question"), str) or not item["question"].strip():
        raise ValueError(f"{position}缺少有效题面")


def _read_groups(items):
    if not isinstance(items, list) or not items:
        raise ValueError("多轮盲测题集须包含非空的 groups 列表")
    groups = []
    identifiers = set()
    for index, group in enumerate(items, 1):
        if not isinstance(group, dict) or not isinstance(group.get("turns"), list) or not group["turns"]:
            raise ValueError(f"第 {index} 组缺少有效轮次列表")
        identifier = group.get("id", group.get("group_id", index))
        if type(identifier) not in (int, str) or identifier in identifiers:
            raise ValueError(f"第 {index} 组的标识无效或重复")
        identifiers.add(identifier)
        category = group.get("category")
        if category is not None and not isinstance(category, str):
            raise ValueError(f"第 {index} 组的分类必须为文本")
        turns = []
        for turn_index, item in enumerate(group["turns"], 1):
            position = f"第 {index} 组第 {turn_index} 轮"
            _validate_question(item, position)
            turn = deepcopy(item)
            behavior = turn.get("expected_behavior")
            if behavior is not None and (not isinstance(behavior, str) or behavior not in _EXPECTED_STATUS):
                raise ValueError(f"{position}的预期行为无效")
            status = turn.get("expected_status") or _EXPECTED_STATUS.get(behavior, "answered")
            if not isinstance(status, str) or status not in _STATUS_BEHAVIOR:
                raise ValueError(f"{position}的预期状态无效")
            if behavior is None:
                behavior = _STATUS_BEHAVIOR[status]
                if behavior == "answer" and not any(turn.get(key) is not None for key in (
                    "expected_answer_type", "expected_rows", "expected_sql", "ground_truth_sql", "expected_value",
                )):
                    behavior = "status_only"
            if turn.get("ground_truth_sql") and turn.get("expected_value") is None:
                turn.setdefault("expected_sql", turn["ground_truth_sql"])
            if turn.get("expected_answer_type") is None and type(turn.get("expected_value")) in (int, float):
                turn["expected_answer_type"] = "scalar_number"
            required = turn.get("must_contain")
            if isinstance(required, str):
                turn["must_contain"] = [required]
            elif required is not None and (
                not isinstance(required, list) or not all(isinstance(text, str) for text in required)
            ):
                raise ValueError(f"{position}的必含内容须为文本或文本列表")
            rows = turn.get("expected_rows")
            if rows is not None and (
                not isinstance(rows, list) or not all(isinstance(row, (list, dict)) for row in rows)
            ):
                raise ValueError(f"{position}的参考结果须为行列表")
            turns.append({
                **turn, "id": (index, turn_index), "category": category,
                "expected_status": status, "expected_behavior": behavior,
            })
        groups.append((identifier, turns))
    return groups


def _validate_options(runs, scope, concurrency):
    if type(runs) is not int or runs < 1:
        raise ValueError("评测轮数必须为正整数")
    if type(concurrency) is not int or concurrency < 1:
        raise ValueError("并发数必须为正整数")
    if scope not in ("phase1", "all"):
        raise ValueError("评测作用域必须为 phase1 或 all")


def _write_summary(directory, job_id, summary):
    directory.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = directory / f"blind_summary_{timestamp}_{job_id}.json"
    payload = json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(payload + "\n")
            stream.close()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    return str(destination)


def _error_labels(summary):
    codes = {code for metrics in (summary, *summary.get("by_category", {}).values())
             for code in metrics.get("error_distribution", {})}
    return {code: label for code, label in BLIND_FAILURE_LABELS.items() if code in codes}


class BlindEvalManager:
    """管理一个浏览器评测任务，返回可直接序列化的状态和详情快照。"""

    def __init__(self, *, runs_dir=EVAL_RUNS_DIR):
        self._runs_dir = Path(runs_dir)
        self._lock = Lock()
        self._job = None
        self._details = []
        self._cancel = None

    def start_job(self, benchmark_payload, *, runs=1, scope="phase1", concurrency=4,
                  save_summary=False, query_runner=None):
        """接收浏览器解析后的题集，立即返回任务标识。"""
        _validate_options(runs, scope, concurrency)
        if query_runner is not None and not callable(query_runner):
            raise ValueError("查询运行器必须可调用")
        if type(save_summary) is not bool:
            raise ValueError("保存汇总选项必须为布尔值")
        if isinstance(benchmark_payload, dict) and benchmark_payload.get("format") == _ARCHIVE_FORMAT:
            return self.import_proctor_archive(json.dumps(benchmark_payload).encode("utf-8"))["job_id"]
        wrapped_groups = isinstance(benchmark_payload, dict) and "groups" in benchmark_payload
        group_list = isinstance(benchmark_payload, list) and bool(benchmark_payload) and all(
            isinstance(item, dict) and "turns" in item and "question" not in item for item in benchmark_payload
        )
        multi = wrapped_groups or group_list
        if multi:
            work = _read_groups(benchmark_payload["groups"] if wrapped_groups else benchmark_payload)
            total_questions = sum(len(turns) for _, turns in work)
        else:
            items = benchmark_payload.get("questions") if isinstance(benchmark_payload, dict) else benchmark_payload
            if not isinstance(items, list) or not items:
                raise ValueError("盲测题集须包含非空的 questions 列表")
            work = []
            identifiers = set()
            for index, item in enumerate(items, 1):
                _validate_question(item, f"第 {index} 题")
                identifier = item.get("id", item.get("question_id", index))
                if type(identifier) not in (int, str) or identifier in identifiers:
                    raise ValueError(f"第 {index} 题的题目标识无效或重复")
                identifiers.add(identifier)
                work.append({**deepcopy(item), "id": identifier})
            total_questions = len(work)
        as_of = benchmark_payload.get("as_of", DEFAULT_AS_OF) if isinstance(benchmark_payload, dict) else DEFAULT_AS_OF

        with self._lock:
            self._require_inactive()
            job_id = uuid4().hex
            self._job = {
                "job_id": job_id, "status": "running", "scope": scope, "runs": runs,
                "benchmark_mode": "multi_turn" if multi else "single_turn",
                "total_questions": total_questions, "total_attempts": runs * total_questions,
                "completed_attempts": 0, "catalog_revision": _current_catalog_revision(),
                "summary": None, "summary_path": None,
            }
            if multi:
                # 汇总以实际安排的评测次数为单位，同一组的每次重复独立计数。
                self._job.update(total_groups=runs * len(work), groups_passed=0, completed_groups=0,
                                 total_turns=runs * total_questions, turns_passed=0)
            self._details = []
            self._cancel = Event()
            worker = Thread(
                target=self._run, args=(work, query_runner),
                kwargs={"concurrency": concurrency, "as_of": as_of, "save_summary": save_summary},
                daemon=True,
            )
            try:
                worker.start()
            except RuntimeError:
                self._job.update(status="failed", error="无法启动盲测任务")
                raise RuntimeError("无法启动盲测任务") from None
            return job_id

    def _record_attempt(self, detail, job, cancel):
        with self._lock:
            if cancel.is_set():
                return False
            # 逐题链路摘要和详情随 result 保留，由当前任务的内存持有。
            self._details.append(detail)
            job["completed_attempts"] += 1
            if job["benchmark_mode"] == "multi_turn":
                job["turns_passed"] += int(detail["score"]["process_compliant"])
            return True

    def _run_group(self, group, runner, *, job, run, cancel, as_of):
        group_id, turns = group
        session = {"turns": []}
        passed = True
        for turn_index, item in enumerate(turns, 1):
            options = {"session": session}
            choice = item.get("clarification_choice")
            if choice is not None:
                target = item.get("turn_id")
                if isinstance(choice, dict):
                    choice = dict(choice)
                    nested_target = choice.pop("turn_id", None)
                    target = target or nested_target
                pending = next((turn for turn in reversed(session.get("turns", []))
                                if turn.get("status") == "clarified"), {})
                options.update(clarification_choice=choice, turn_id=target or pending.get("turn_id"))
            detail = _run_scored_attempt(item, runner, run=run, cancel_event=cancel, scope=job["scope"],
                                         as_of=as_of, **options)
            if detail is None:
                return
            updated_session = detail["result"].pop("session", None)
            if updated_session is not None:
                session = updated_session
            detail.update(group_id=group_id, turn_index=turn_index)
            if not self._record_attempt(detail, job, cancel):
                return
            passed &= detail["score"]["process_compliant"]
        with self._lock:
            job["completed_groups"] += 1
            job["groups_passed"] += int(passed)

    def _run(self, work, runner, *, concurrency, as_of, save_summary):
        job = self._job
        cancel = self._cancel
        try:
            if runner is None and not cancel.is_set():
                runner = _load_query_runner()
            multi = job["benchmark_mode"] == "multi_turn"
            with ThreadPoolExecutor(max_workers=min(concurrency, len(work))) as executor:
                for run in range(1, job["runs"] + 1):
                    if cancel.is_set():
                        break
                    if multi:
                        futures = [executor.submit(self._run_group, item, runner, job=job, run=run,
                                                   cancel=cancel, as_of=as_of) for item in work]
                    else:
                        futures = [executor.submit(_run_scored_attempt, item, runner, run=run, cancel_event=cancel,
                                                   scope=job["scope"], as_of=as_of) for item in work]
                    for future in as_completed(futures):
                        detail = future.result()
                        if detail is not None:
                            self._record_attempt(detail, job, cancel)
            with self._lock:
                report = aggregate_eval_report([row["score"] for row in self._details], runs=job["runs"])
                report.update(total_questions=job["total_questions"], benchmark_mode=job["benchmark_mode"])
                if multi:
                    report.update({key: job[key] for key in ("total_groups", "groups_passed", "total_turns", "turns_passed")})
                    job["group_pass_rate"] = report["group_pass_rate"] = job["groups_passed"] / job["total_groups"]
                    job["turn_accuracy"] = report["turn_accuracy"] = job["turns_passed"] / job["total_turns"]
                summary = blind_summary(report)
                summary["catalog_revision"] = job["catalog_revision"]
                job["summary"] = summary
                if save_summary and not cancel.is_set():
                    job["summary_path"] = _write_summary(self._runs_dir, job["job_id"], summary)
                job["status"] = "cancelled" if cancel.is_set() else "finished"
        except Exception:
            with self._lock:
                job.update(status="failed", error="盲测评测未完成，请检查题集格式和本地运行环境")

    def _require_inactive(self):
        if self._job and self._job["status"] in {"running", "cancelling"}:
            raise RuntimeError("当前盲测任务尚未结束")

    def _status(self, job_id):
        if job_id is not None and (self._job is None or job_id != self._job["job_id"]):
            raise ValueError("未找到指定的盲测任务")
        state = deepcopy(self._job) if self._job else {"job_id": None, "status": "idle"}
        state["status_label"] = _STATUS_LABELS[state["status"]]
        if state.get("summary") is not None:
            state["error_labels"] = _error_labels(state["summary"])
        return state

    def get_status(self, job_id=None):
        with self._lock:
            return self._status(job_id)

    def cancel_job(self, job_id=None):
        """停止尚未开始的评测，并向进行中的模型请求传递取消信号。"""
        with self._lock:
            state = self._status(job_id)
            if state["status"] == "running":
                self._cancel.set()
                self._job["status"] = "cancelling"
            return self._status(job_id)

    def clear_job(self):
        with self._lock:
            self._require_inactive()
            self._job = self._cancel = None
            self._details = []
            return self._status(None)

    def get_details(self):
        with self._lock:
            details = deepcopy(self._details)
            if self._job and self._job["benchmark_mode"] == "multi_turn":
                details.sort(key=lambda row: (row["run"], row["question"]["id"]))
            return details

    def _exportable_summary(self):
        with self._lock:
            if not self._job or self._job["summary"] is None:
                raise RuntimeError("当前没有可导出的盲测汇总")
            return deepcopy(self._job["summary"])

    def export_summary_excel(self, excel_path=None):
        """默认返回浏览器下载用字节，也支持写入调用方指定的汇总路径。"""
        summary = self._exportable_summary()
        if excel_path is not None:
            export_blind_summary_excel(summary, Path(excel_path))
            return None
        buffer = BytesIO()
        export_blind_summary_excel(summary, buffer)
        return buffer.getvalue()

    def export_proctor_archive(self):
        """返回可重新导入的脱敏汇总归档字节。"""
        summary = self._exportable_summary()
        payload = json.dumps({"format": _ARCHIVE_FORMAT, "summary": summary, "error_labels": _error_labels(summary)},
                             ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(payload) > MAX_ARCHIVE_BYTES:
            raise ValueError("盲测归档超过 64 MiB 上限")
        return payload

    def import_proctor_archive(self, archive):
        """从浏览器上传的字节恢复脱敏汇总。"""
        if not isinstance(archive, (bytes, bytearray)):
            raise ValueError("盲测归档须以字节上传")
        if len(archive) > MAX_ARCHIVE_BYTES:
            raise ValueError("盲测归档超过 64 MiB 上限")
        try:
            payload = json.loads(archive)
            report = payload.get("summary") if isinstance(payload, dict) else None
            if not isinstance(report, dict) or payload.get("format") != _ARCHIVE_FORMAT:
                raise ValueError
            summary = blind_summary(report)
            for key in ("runs", "total_questions", "total_attempts"):
                if type(summary.get(key)) is not int or summary[key] < 0:
                    raise ValueError
            if not summary["runs"] or summary["total_attempts"] > summary["total_questions"] * summary["runs"]:
                raise ValueError
            revision = report.get("catalog_revision")
            if isinstance(revision, str) and re.fullmatch(r"rev_\d{4,}_(?:init|\d{8}T\d{12}Z)", revision):
                summary["catalog_revision"] = revision
        except (ValueError, RecursionError):
            raise ValueError("盲测归档格式无效或汇总数据不完整") from None
        with self._lock:
            self._require_inactive()
            self._details = []
            self._cancel = None
            self._job = {
                "job_id": uuid4().hex, "status": "imported", "runs": summary["runs"],
                "benchmark_mode": next((code for code, label in BENCHMARK_MODE_LABELS.items()
                                        if label == summary.get("benchmark_mode")), "single_turn"),
                "total_questions": summary["total_questions"],
                "total_attempts": summary["total_questions"] * summary["runs"],
                "completed_attempts": summary["total_attempts"],
                "catalog_revision": summary.get("catalog_revision"),
                "summary": summary, "summary_path": None,
            }
            self._job.update({key: summary[key] for key in (
                "total_groups", "groups_passed", "group_pass_rate", "total_turns", "turns_passed", "turn_accuracy",
            ) if key in summary})
            return self._status(None)
