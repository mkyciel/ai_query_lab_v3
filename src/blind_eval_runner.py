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
    from .eval_isolation import blind_summary, export_blind_summary_excel
    from .eval_scoring import aggregate_eval_report, score_v3_item
    from .llm_audit import cancel_chat_requests_on, suppress_audit_disk_logging
    from .project_paths import DEFAULT_AS_OF, EVAL_RUNS_DIR
else:
    from catalog.editor import CatalogEditor
    from eval_isolation import blind_summary, export_blind_summary_excel
    from eval_scoring import aggregate_eval_report, score_v3_item
    from llm_audit import cancel_chat_requests_on, suppress_audit_disk_logging
    from project_paths import DEFAULT_AS_OF, EVAL_RUNS_DIR


MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_ARCHIVE_FORMAT = "blind_eval_summary_v1"
_STATUS_LABELS = {
    "idle": "暂无任务", "running": "评测中", "cancelling": "正在取消",
    "cancelled": "已取消", "finished": "已完成", "failed": "评测失败", "imported": "已导入",
}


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
    with suppress_audit_disk_logging(), cancellation:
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
        score = score_v3_item(question, result)
        return {"run": run, "question": question, "result": result, "score": score}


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
        items = benchmark_payload.get("questions") if isinstance(benchmark_payload, dict) else benchmark_payload
        if not isinstance(items, list) or not items:
            raise ValueError("盲测题集须包含非空的 questions 列表")
        questions = []
        identifiers = set()
        for index, item in enumerate(items, 1):
            if not isinstance(item, dict) or not isinstance(item.get("question"), str) or not item["question"].strip():
                raise ValueError(f"第 {index} 题缺少有效题面")
            identifier = item.get("id", item.get("question_id", index))
            if type(identifier) not in (int, str) or identifier in identifiers:
                raise ValueError(f"第 {index} 题的题目标识无效或重复")
            identifiers.add(identifier)
            questions.append({**deepcopy(item), "id": identifier})
        as_of = benchmark_payload.get("as_of", DEFAULT_AS_OF) if isinstance(benchmark_payload, dict) else DEFAULT_AS_OF

        with self._lock:
            self._require_inactive()
            job_id = uuid4().hex
            self._job = {
                "job_id": job_id, "status": "running", "scope": scope, "runs": runs,
                "total_questions": len(questions), "total_attempts": runs * len(questions),
                "completed_attempts": 0, "catalog_revision": _current_catalog_revision(),
                "summary": None, "summary_path": None,
            }
            self._details = []
            self._cancel = Event()
            worker = Thread(
                target=self._run, args=(questions, query_runner),
                kwargs={"concurrency": concurrency, "as_of": as_of, "save_summary": save_summary},
                daemon=True,
            )
            try:
                worker.start()
            except RuntimeError:
                self._job.update(status="failed", error="无法启动盲测任务")
                raise RuntimeError("无法启动盲测任务") from None
            return job_id

    def _run(self, questions, runner, *, concurrency, as_of, save_summary):
        job = self._job
        cancel = self._cancel
        try:
            if runner is None and not cancel.is_set():
                runner = _load_query_runner()
            with ThreadPoolExecutor(max_workers=min(concurrency, len(questions))) as executor:
                for run in range(1, job["runs"] + 1):
                    if cancel.is_set():
                        break
                    futures = [
                        executor.submit(_run_scored_attempt, item, runner, run=run, cancel_event=cancel,
                                        scope=job["scope"], as_of=as_of)
                        for item in questions
                    ]
                    for future in as_completed(futures):
                        detail = future.result()
                        if detail is not None:
                            with self._lock:
                                if not cancel.is_set():
                                    self._details.append(detail)
                                    job["completed_attempts"] += 1
            with self._lock:
                report = aggregate_eval_report([row["score"] for row in self._details], runs=job["runs"])
                report["total_questions"] = job["total_questions"]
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
            return deepcopy(self._details)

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
        payload = json.dumps({"format": _ARCHIVE_FORMAT, "summary": self._exportable_summary()},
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
                "total_questions": summary["total_questions"],
                "total_attempts": summary["total_questions"] * summary["runs"],
                "completed_attempts": summary["total_attempts"],
                "catalog_revision": summary.get("catalog_revision"),
                "summary": summary, "summary_path": None,
            }
            return self._status(None)
