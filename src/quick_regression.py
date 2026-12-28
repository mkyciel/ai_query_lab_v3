"""公开开发集快速回归，进度和得分仅保留在内存。"""
from __future__ import annotations

from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from threading import Event, Lock, Thread
from uuid import uuid4

if __package__:
    from .blind_eval_runner import _run_scored_attempt
else:
    from blind_eval_runner import _run_scored_attempt


def sample_questions(questions, size=12):
    groups = defaultdict(deque)
    for question in questions:
        groups[question["category"]].append(question)
    selected = []
    while groups and len(selected) < size:
        for category in list(groups):
            selected.append(groups[category].popleft())
            if not groups[category]:
                del groups[category]
            if len(selected) == size:
                break
    return selected


class QuickRegression:
    def __init__(self):
        self._lock = Lock()
        self._cancel = Event()
        self._job = {"status": "idle", "status_label": "尚未运行"}

    def start(self, mode, questions, baseline_reports, runner, *, scope, as_of, concurrency):
        if mode not in ("sample12", "full48"):
            raise ValueError("请选择抽样十二题或全量四十八题")
        if not questions:
            raise ValueError("当前范围没有可回归的公开题目")
        questions = sample_questions(questions) if mode == "sample12" else questions
        baseline = next((report for report in baseline_reports if report["format"] == "json" and report["records"]), None)
        scores = defaultdict(list)
        for row in baseline["records"] if baseline else ():
            if isinstance(row.get("numeric_passed"), bool):
                scores[str(row["question_id"])].append(row["numeric_passed"])
        with self._lock:
            if self._job["status"] == "running":
                raise ValueError("已有快速回归任务正在运行")
            cancel = self._cancel = Event()
            job = self._job = {
                "job_id": uuid4().hex, "status": "running", "status_label": "运行中", "mode": mode,
                "completed_attempts": 0, "total_attempts": len(questions), "summary": None,
            }
        Thread(target=self._run, args=(job, cancel, questions, scores, baseline, runner, scope, as_of, concurrency),
               daemon=True, name="quick-regression").start()
        return self.status(job["job_id"])

    def _run(self, job, cancel, questions, scores, baseline, runner, scope, as_of, concurrency):
        results = {}
        try:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = {pool.submit(_run_scored_attempt, item, runner, run=1, cancel_event=cancel,
                                       scope=scope, as_of=as_of): str(item["id"]) for item in questions}
                for future in as_completed(futures):
                    if cancel.is_set():
                        for pending in futures:
                            pending.cancel()
                        break
                    attempt = future.result()
                    if attempt:
                        results[futures[future]] = attempt
                    with self._lock:
                        if self._job is job and not cancel.is_set():
                            job["completed_attempts"] = len(results)
            summary = self._summarize(questions, results, scores, baseline)
        except Exception:
            with self._lock:
                if self._job is job and not cancel.is_set():
                    job.update(status="failed", status_label="快速回归运行失败")
            return
        with self._lock:
            if self._job is job and not cancel.is_set():
                job.update(status="finished", status_label="已完成", summary=summary)

    @staticmethod
    def _summarize(questions, results, scores, baseline):
        changed = []
        passed_count = 0
        matched_current, matched_baseline = [], []
        for question in questions:
            key = str(question["id"])
            if key not in results:
                continue
            attempt = results[key]
            passed = attempt["score"]["numeric_passed"]
            passed_count += passed
            if key in scores:
                prior = sum(scores[key]) / len(scores[key])
                matched_current.append(passed)
                matched_baseline.append(prior)
                if (prior >= 0.5) != passed:
                    result = attempt["result"]
                    changed.append({"question_id": key, "category": question["category"], "question": question["question"],
                                    "baseline_passed": prior >= 0.5, "current_passed": passed,
                                    "status": result.get("status"), "verification_badge": result.get("verification_badge")})
        accuracy = passed_count / len(results) if results else None
        matched = len(matched_baseline)
        baseline_accuracy = sum(matched_baseline) / matched if matched else None
        matched_current_accuracy = sum(matched_current) / matched if matched else None
        return {"current_accuracy": accuracy, "baseline_accuracy": baseline_accuracy,
                "matched_current_accuracy": matched_current_accuracy, "matched_count": matched,
                "delta_pp": round(100 * (matched_current_accuracy - baseline_accuracy), 4) if matched else None,
                "baseline_report_id": baseline["id"] if baseline else None,
                "passed_count": passed_count, "total_count": len(results), "changed_questions": changed}

    def status(self, job_id=None):
        with self._lock:
            if job_id is not None and job_id != self._job.get("job_id"):
                raise ValueError("未找到该快速回归任务")
            return deepcopy(self._job)

    def cancel(self, job_id=None):
        with self._lock:
            if job_id is not None and job_id != self._job.get("job_id"):
                raise ValueError("未找到该快速回归任务")
            if self._job["status"] == "running":
                self._cancel.set()
                self._job.update(status="cancelled", status_label="已取消")
            return deepcopy(self._job)
