"""覆盖干扰目录隔离、浏览器盲测与公开开发集评测。"""

import importlib.util
import json
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from openpyxl import load_workbook

from blind_eval_runner import BlindEvalManager
from catalog import CatalogStore
from distractor_eval import evaluate_table_retrieval_robustness, load_distractor_catalog
from llm_audit import call_llm_audited
from project_paths import PROJECT_ROOT


spec = importlib.util.spec_from_file_location("run_phase1_eval", PROJECT_ROOT / "tools/run_phase1_eval.py")
phase1_eval = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phase1_eval)


PRIVATE_QUESTION = "仅驻留内存的示例题面（标记 8db2）"
PRIVATE_SQL = "SELECT 1729 /* 内存参考标记 */"
PRIVATE_TRACE = "内存轨迹标记 a1ef"


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


class DistractorTests(unittest.TestCase):
    def test_external_catalog_validates_structure(self):
        entry = {"name": "占位表", "description": "", "search_aliases": [], "fields": {}}
        with TemporaryDirectory() as temp:
            path = Path(temp) / "fixture.json"
            _write_json(path, {"tables": {"mock_tbl_01": entry}})
            self.assertEqual(load_distractor_catalog(path), {"mock_tbl_01": entry})
            _write_json(path, {"tables": {"mock_tbl_01": {**entry, "search_aliases": "文本"}}})
            with self.assertRaisesRegex(ValueError, "文本列表"):
                load_distractor_catalog(path)

    def test_40_in_memory_distractors_and_recall(self):
        def table(name, title):
            return {"table": name, "name": title, "description": "", "search_aliases": [], "fields": {}}

        with TemporaryDirectory() as temp:
            root = Path(temp)
            sources = {
                "mock_source_a": table("mock_source_a", "测试目录"),
                "mock_source_b": table("mock_source_b", "第二目录"),
            }
            _write_json(root / "entities.json", {
                "tables": sources, "scopes": {"all": list(sources), "phase1": list(sources)},
            })
            _write_json(root / "metrics.json", {"metrics": [{
                "metric_id": "mock_metric", "name": "第二目录别名", "primary_tables": ["mock_source_b"],
            }]})
            _write_json(root / "relations.json", {"relations": []})
            _write_json(root / "enums_and_cleaning.json", {"enums": {}, "cleaning_rules": []})
            _write_json(root / "policies_and_rules.json", {})
            (root / "handbook.md").write_text("", encoding="utf-8")
            before = {path.name: path.stat().st_mtime_ns for path in root.iterdir()}

            distractors = {
                f"mock_tbl_{index:02d}": table(f"mock_tbl_{index:02d}", "测试目录查询")
                for index in range(1, 41)
            }
            questions = [
                {"id": "mock_a", "question": "测试目录查询",
                 "ground_truth_sql": "WITH mock_cte AS (SELECT * FROM mock_source_a) SELECT * FROM mock_cte"},
                {"id": "mock_b", "question": "第二目录别名",
                 "ground_truth_sql": "SELECT * FROM mock_source_b"},
                {"id": "mock_c", "question": "范围澄清"},
            ]
            result = evaluate_table_retrieval_robustness(
                questions, distractor_tables=distractors, top_k=1, catalog_dir=root,
            )
            self.assertEqual(result["baseline_table_recall"], 1.0)
            self.assertEqual(result["distractor_table_recall"], 0.5)
            self.assertEqual(result["drop_pp"], 50.0)
            self.assertFalse(result["passed"])
            self.assertEqual(result["distractor_count"], 40)
            self.assertEqual(result["per_question_summary"][0]["required_tables"], ["mock_source_a"])
            self.assertIn("mock_tbl_01", result["per_question_summary"][0]["distractor_candidates"])
            self.assertEqual({path.name: path.stat().st_mtime_ns for path in root.iterdir()}, before)
            self.assertEqual(CatalogStore(root, scope="phase1").get_scope_tables(), list(sources))


class BlindEvalTests(unittest.TestCase):
    @staticmethod
    def _payload():
        return {"questions": [{
            "id": "mock_private", "question": PRIVATE_QUESTION, "ground_truth_sql": PRIVATE_SQL,
            "expected_behavior": "answer", "expected_answer_type": "scalar_number", "expected_value": 1729,
            "tolerance": 0, "category": PRIVATE_QUESTION,
        }]}

    def _wait_for(self, manager, statuses, *, completed_attempts=0):
        deadline = monotonic() + 8
        while monotonic() < deadline:
            state = manager.get_status()
            if state["status"] in statuses and state["completed_attempts"] >= completed_attempts:
                return state
            sleep(0.01)
        self.fail(f"盲测任务未到达预期状态（{manager.get_status()['status']}）")

    def test_scoring_progress_audit_suppression_and_safe_exports(self):
        def runner(question, *, eval_mode, scope, as_of):
            self.assertEqual(question, PRIVATE_QUESTION)
            self.assertTrue(eval_mode)
            self.assertEqual(scope, "phase1")
            self.assertTrue(as_of)
            call_llm_audited("mock_stage", question, [], config={"model": "mock"})
            return {
                "status": "answered", "sql": PRIVATE_SQL, "rows": [[1729]],
                "verification": {"status": "passed"}, "trace_steps": [{"detail": PRIVATE_TRACE}],
                "flow_trace": {"steps": [{"seq": 1, "node_id": "ask", "detail_ref": "1"}]},
                "flow_step_details": {"1": {"raw_input": PRIVATE_TRACE}},
            }

        model_response = {"model": "mock", "tool_calls": [], "usage": {"total_tokens": 9}}
        with TemporaryDirectory() as temp:
            manager = BlindEvalManager(runs_dir=temp)
            with patch("llm_audit.request_chat_completion", return_value=model_response) as model, patch(
                "llm_audit._write_log"
            ) as audit:
                job = manager.start_job(self._payload(), runs=3, save_summary=True, query_runner=runner)
                state = self._wait_for(manager, {"finished", "failed"})
                self.assertEqual(state["status"], "finished")
                self.assertEqual(manager.get_status(job)["completed_attempts"], 3)
                self.assertEqual(model.call_count, 3)
                audit.assert_not_called()

            summary = state["summary"]
            self.assertEqual(summary["numeric_accuracy"], 1)
            self.assertEqual(summary["consistent_numeric_rate"], 1)
            self.assertEqual(summary["catalog_revision"], state["catalog_revision"])
            details = manager.get_details()
            self.assertEqual(details[0]["question"]["question"], PRIVATE_QUESTION)
            self.assertEqual(details[0]["result"]["trace_steps"][0]["detail"], PRIVATE_TRACE)
            self.assertEqual(details[0]["result"]["flow_step_details"]["1"]["raw_input"], PRIVATE_TRACE)
            details.clear()
            self.assertEqual(len(manager.get_details()), 3)

            saved, = Path(temp).glob("blind_summary_*.json")
            raw_json = saved.read_text(encoding="utf-8")
            self.assertEqual(json.loads(raw_json), summary)
            excel = manager.export_summary_excel()
            workbook = load_workbook(BytesIO(excel))
            cells = list(workbook.active.values)
            workbook.close()
            self.assertIn("数值正确率", [row[1] for row in cells])
            archive = manager.export_proctor_archive()
            for text in (raw_json, json.dumps(cells, ensure_ascii=False), archive.decode("utf-8")):
                for private in (PRIVATE_QUESTION, PRIVATE_SQL, PRIVATE_TRACE, "records", "mock_private",
                                "flow_trace", "flow_step_details"):
                    self.assertNotIn(private, text)

            with patch("blind_eval_runner.MAX_ARCHIVE_BYTES", len(archive) - 1):
                with self.assertRaisesRegex(ValueError, "64 MiB"):
                    manager.import_proctor_archive(archive)
                with self.assertRaisesRegex(ValueError, "64 MiB"):
                    manager.export_proctor_archive()
            restored = manager.import_proctor_archive(archive)
            self.assertEqual(restored["status"], "imported")
            self.assertEqual(restored["summary"], summary)
            self.assertEqual(manager.get_details(), [])
            self.assertEqual(manager.clear_job()["status"], "idle")

    def test_multiturn_sessions_and_archive_round_trip(self):
        questions = [f"{PRIVATE_QUESTION} 第 {index} 轮" for index in range(1, 5)]
        groups = [
            {"group_id": PRIVATE_TRACE, "category": PRIVATE_QUESTION, "turns": [
                {"question": questions[0], "expected_status": "clarified", "must_contain": "请选择"},
                {"question": questions[1], "expected_status": "answered", "expected_sql": PRIVATE_SQL,
                 "clarification_choice": {"option_id": "option_a"}, "must_contain": ["已确认"]},
                {"question": questions[2], "expected_status": "answered", "expected_rows": [[1729]],
                 "expected_sql": PRIVATE_SQL},
            ]},
            {"id": "第二组", "category": "A_standard_metric", "turns": [
                {"question": questions[3], "expected_status": "answered", "expected_rows": [[1729]]},
            ]},
        ]
        choice = groups[0]["turns"][1]["clarification_choice"]

        def runner(question, *, eval_mode, session, clarification_choice=None, turn_id=None, **options):
            self.assertTrue(eval_mode)
            call_llm_audited("测试审计", question, [], config={"model": "mock"})
            if question == questions[0]:
                self.assertEqual(session, {"turns": []})
                pending = {"turn_id": "pending", "status": "clarified"}
                return {**pending, "answer_text": "请选择", "session": {"turns": [pending]}}
            if question == questions[1]:
                self.assertEqual(clarification_choice, choice)
                self.assertEqual(turn_id, "pending")
                self.assertEqual(session["turns"][-1]["status"], "clarified")
            elif question == questions[2]:
                self.assertIsNone(turn_id)
                self.assertEqual(session["turns"][-1]["status"], "answered")
            else:
                self.assertEqual(session, {"turns": []})
            return {
                "status": "answered", "sql": PRIVATE_SQL, "rows": [[1729]], "answer_text": "已确认",
                "is_followup": question == questions[2], "verification": {"level": "passed"},
                "session": {"turns": [{"status": "answered", "turn_id": "pending"}]},
            }

        model_response = {"model": "mock", "tool_calls": [], "usage": {}}
        with TemporaryDirectory() as temp, patch(
            "llm_audit.request_chat_completion", return_value=model_response
        ) as model, patch(
            "llm_audit._write_log"
        ) as audit:
            manager = BlindEvalManager(runs_dir=temp)
            manager.start_job({"groups": groups}, runs=2, concurrency=2, save_summary=True, query_runner=runner)
            state = self._wait_for(manager, {"finished", "failed"})
            self.assertEqual(state["status"], "finished")
            self.assertEqual(state["benchmark_mode"], "multi_turn")
            summary = state["summary"]
            for key, value in {
                "benchmark_mode": "多轮", "total_groups": 4, "groups_passed": 4, "group_pass_rate": 1,
                "total_questions": 4, "total_attempts": 8, "total_turns": 8, "turns_passed": 8,
                "turn_accuracy": 1, "runs": 2,
            }.items():
                self.assertEqual(summary[key], value, key)
            self.assertEqual(model.call_count, 8)
            audit.assert_not_called()
            details = manager.get_details()
            self.assertEqual([row["question"]["question"] for row in details], questions * 2)
            self.assertTrue(details[2]["result"]["is_followup"])
            self.assertNotIn("session", details[2]["result"])
            archive = manager.export_proctor_archive()
            saved, = Path(temp).glob("blind_summary_*.json")
            with BytesIO(manager.export_summary_excel()) as excel:
                workbook = load_workbook(excel)
                cells = list(workbook.active.values)
                workbook.close()
            self.assertIn(("全量", "题集模式", "多轮"), cells)
            self.assertIn(("全量", "通过组数", 4), cells)
            for output in (archive.decode(), saved.read_text(), str(cells)):
                for private in (PRIVATE_QUESTION, PRIVATE_SQL, PRIVATE_TRACE, "clarification_choice", "turn_index"):
                    self.assertNotIn(private, output)
            restored = manager.import_proctor_archive(archive)
            self.assertEqual(restored["summary"], summary)
            self.assertEqual(restored["benchmark_mode"], "multi_turn")
            self.assertEqual(manager.get_details(), [])
            manager.start_job(groups, query_runner=runner)
            self.assertEqual(self._wait_for(manager, {"finished", "failed"})["summary"]["turns_passed"], 4)

    def test_blind_error_distribution_uses_fixed_codes_and_labels(self):
        category = "A_standard_metric"
        default = {"status": "answered", "sql": PRIVATE_SQL, "rows": [[1729]],
                   "verification": {"status": "passed"}}
        wrong = {**default, "rows": [[1]]}
        cases = [
            ("valid_sql_blocked", {}, {**default, "status": "unverified_fallback"}),
            ("valid_sql_blocked", {}, {**default, "status": "error", "verification": {"level": "failed"}}),
            ("false_clarify", {}, {"status": "clarified"}),
            ("field_or_table_mismatch", {"expected_sql": "SELECT expected_field FROM private_reference"}, wrong),
            ("wrong_value", {}, wrong),
            ("wrong_value", {}, {**wrong, "status": "error", "verification": {"level": "failed"}}),
            ("unverified_fallback", {}, {**wrong, "status": "unverified_fallback"}),
            ("false_reject", {}, {"status": "rejected"}),
            ("missing_reject", {"expected_status": "rejected"}, default),
            ("missing_clarify", {"expected_status": "clarified"}, default),
            ("missing_evidence", {"must_contain": PRIVATE_TRACE}, default),
            ("runtime_error", {}, None),
            ("runtime_error", {}, {"status": "answered", "sql": "SELECT FROM", "verification": {"status": "passed"}}),
        ]
        expected = {code: sum(item[0] == code for item in cases) for code, _, _ in cases}
        turns = [{"question": f"{PRIVATE_QUESTION} {index}", "expected_status": "answered", "expected_rows": [[1729]],
                  **overrides} for index, (_, overrides, _) in enumerate(cases)]

        def runner(question, **options):
            result = cases[int(question.rsplit(" ", 1)[1])][2]
            if result is None:
                raise RuntimeError(PRIVATE_TRACE)
            return result

        manager = BlindEvalManager()
        manager.start_job({"groups": [{"id": PRIVATE_TRACE, "category": category, "turns": turns}]}, query_runner=runner)
        state = self._wait_for(manager, {"finished", "failed"})
        summary = state["summary"]
        self.assertEqual(summary["error_distribution"], expected)
        self.assertEqual(summary["by_category"][category]["error_distribution"], expected)
        archive = json.loads(manager.export_proctor_archive())
        self.assertEqual(archive["error_labels"], state["error_labels"])
        self.assertEqual(set(archive["error_labels"]), set(expected))
        with BytesIO(manager.export_summary_excel()) as excel:
            workbook = load_workbook(excel)
            cells = list(workbook.active.values)
            workbook.close()
        for code, count in expected.items():
            self.assertIn(("全量", archive["error_labels"][code], count), cells)
            self.assertIn(("标准指标", archive["error_labels"][code], count), cells)
        for output in (json.dumps(archive, ensure_ascii=False), str(cells)):
            for private in (PRIVATE_QUESTION, PRIVATE_SQL, PRIVATE_TRACE, "expected_field", "private_reference"):
                self.assertNotIn(private, output)

    def test_cancel_stops_pending_work_and_clear_releases_details(self):
        entered, release = Event(), Event()
        calls = []

        def runner(question, **options):
            calls.append(question)
            if len(calls) > 1:
                entered.set()
                release.wait(8)
            return {"status": "answered", "answer_text": "回答", "verification": {"status": "passed"}}

        payload = [{"question": f"占位问题 {index}", "expected_behavior": "doc_rag"} for index in range(4)]
        with TemporaryDirectory() as temp:
            manager = BlindEvalManager(runs_dir=temp)
            job = manager.start_job(payload, concurrency=1, query_runner=runner)
            try:
                self.assertTrue(entered.wait(8))
                state = self._wait_for(manager, {"running"}, completed_attempts=1)
                self.assertEqual(state["status"], "running")
                self.assertEqual(state["total_attempts"], 4)
                self.assertEqual(manager.cancel_job(job)["status"], "cancelling")
                with self.assertRaises(RuntimeError):
                    manager.clear_job()
            finally:
                release.set()
            state = self._wait_for(manager, {"cancelled", "failed"})
            self.assertEqual(state["status"], "cancelled")
            self.assertEqual(state["completed_attempts"], 1)
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(manager.get_details()), 1)
            self.assertEqual(list(Path(temp).iterdir()), [])
            manager.clear_job()
            self.assertEqual(manager.get_details(), [])


class Phase1EvalTests(unittest.TestCase):
    def test_condition_failure_with_correct_fallback_counts_only_as_review(self):
        question = {"ground_truth_sql": "SELECT 2"}
        for rule in ("V3", "V4", "V5"):
            for status, numeric, expected in (("unverified_fallback", True, (False, True)),
                                              ("unverified_fallback", False, (True, False)),
                                              ("answered", True, (True, False))):
                with self.subTest(rule=rule, status=status, numeric=numeric):
                    result = {"status": status, "sql": "SELECT 2", "verification": {
                        "issues": [{"rule_id": rule, "severity": "failed"}],
                    }}
                    self.assertEqual(phase1_eval._condition_diagnostic(question, result, {"numeric_passed": numeric}),
                                     expected)
        self.assertEqual(phase1_eval._condition_diagnostic(question, result), (True, False))
        question.update(id="mock_public", question="示例问题", expected_behavior="answer",
                        expected_answer_type="scalar_number", expected_value=2, tolerance=0)
        result.update(status="unverified_fallback", rows=[[2]])
        with patch.object(phase1_eval, "select_questions", return_value=[question]):
            report = phase1_eval.run_phase1_eval(runs=1, query_runner=lambda *args, **kwargs: result)
        self.assertTrue(report["records"][0]["is_false_block"])
        self.assertTrue(report["records"][0]["is_unverified_fallback"])
        self.assertEqual(report["condition_loss_or_replacement_count"], 0)
        self.assertEqual(report["condition_review_count"], 1)

    def test_phase1_selects_exact_sql_cohort_and_non_sql(self):
        benchmark = json.loads(phase1_eval.PUBLIC_BENCHMARK.read_text(encoding="utf-8"))
        catalog = CatalogStore(scope="phase1")
        self.assertEqual(len(catalog.get_scope_tables()), 7)
        sql = phase1_eval.select_questions(benchmark, catalog=catalog, include_non_sql=False)
        full = phase1_eval.select_questions(benchmark, catalog=catalog)
        self.assertEqual(len(sql), 30)
        self.assertEqual(len(full), 39)
        self.assertEqual({item["expected_behavior"] for item in full if item not in sql},
                         {"doc_rag", "clarify", "reject"})
        self.assertEqual(len(phase1_eval.select_questions(benchmark, scope="all", include_non_sql=False)), 39)

    def test_public_report_summary_and_baseline_gate(self):
        question = {
            "id": "mock_public", "question": "示例问题", "expected_behavior": "answer",
            "expected_answer_type": "scalar_number", "expected_value": 2, "tolerance": 0,
            "ground_truth_sql": "SELECT 2 WHERE 2 = 2",
        }
        calls = []

        def runner(text, **options):
            calls.append(options)
            return {
                "status": "answered", "sql": question["ground_truth_sql"], "route": "direct_metric",
                "verification": {"status": "passed"}, "llm_call_count": 1, "latency_ms": 123,
                "total_tokens": 20, "shadow_comparison": {"status": "answered"},
            }

        with patch.object(phase1_eval, "select_questions", return_value=[question]):
            report = phase1_eval.run_phase1_eval(query_runner=runner, thinking="disabled", shadow_fallback=True)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(call["eval_mode"] and call["shadow_fallback"] for call in calls))
        self.assertEqual({call["thinking_mode"] for call in calls}, {"disabled"})
        self.assertEqual(report["sql_metrics"]["numeric_accuracy"], 1.0)
        self.assertEqual(report["sql_metrics"]["consistent_numeric_rate"], 1.0)
        self.assertEqual(report["by_route"]["direct_metric"]["p90_latency_ms"], 123)
        self.assertIsNone(report["acceptance"]["numeric_accuracy"]["passed"])
        self.assertEqual(report["records"][0]["shadow_comparison"], {"status": "answered"})

        for row in report["records"]:
            row["stage_diagnostics"].update(table_recall=1.0, field_recall=1.0)
        report["records"][0]["condition_review"] = True
        accepted = phase1_eval.summarize_report(
            report["records"], runs=3, metadata=report["metadata"], v2_baseline=1.0,
        )
        self.assertTrue(accepted["passed"])
        self.assertEqual(accepted["condition_review_count"], 1)
        self.assertEqual(accepted["acceptance"]["condition_loss_or_replacement_count"]["actual"], 0)
        for key, value in (("numeric_passed", False), ("process_compliant", False), ("is_false_block", True)):
            with self.subTest(key=key):
                records = [{**report["records"][0], key: value}, *report["records"][1:]]
                unresolved = phase1_eval.summarize_report(records, runs=3, metadata=report["metadata"])
                self.assertIsNone(unresolved["acceptance"]["condition_loss_or_replacement_count"]["passed"])
        self.assertIn("工具循环", phase1_eval.render_markdown(accepted))
        report["records"][0]["condition_loss"] = True
        failed = phase1_eval.summarize_report(report["records"], runs=3, metadata=report["metadata"], v2_baseline=1.0)
        self.assertFalse(failed["passed"])
        self.assertFalse(failed["acceptance"]["condition_loss_or_replacement_count"]["passed"])

    def test_condition_diagnostics_use_final_verifier_and_reference_ast(self):
        question = {"ground_truth_sql": "SELECT 1 WHERE 2 = 2"}
        sql = {"status": "answered", "sql": "SELECT 1"}
        self.assertEqual(phase1_eval._condition_diagnostic(question, sql), (False, True))
        issue = {"rule_id": "V4", "severity": "failed"}
        final = {**sql, "verification": {"issues": [issue]}}
        self.assertEqual(phase1_eval._condition_diagnostic(question, final), (True, False))
        self.assertEqual(phase1_eval._condition_diagnostic(question, {**final, "status": "error"}), (False, False))

    def test_group_positions_resolve_to_normalized_unaliased_select_expressions(self):
        reference = (
            "SELECT segment, SUBSTR(observed, 1, 7), COUNT(*) FROM demo "
            "GROUP BY segment, SUBSTR(observed, 1, 7)"
        )
        actual = (
            "SELECT d.SEGMENT AS combined_label, SUBSTR(d.OBSERVED, 1, 7) AS period_label, COUNT(*) "
            "FROM demo AS d GROUP BY 1, 2"
        )
        self.assertEqual(phase1_eval._condition_shapes(reference), phase1_eval._condition_shapes(actual))
        self.assertEqual(phase1_eval._condition_diagnostic(
            {"ground_truth_sql": reference}, {"status": "answered", "sql": actual},
        ), (False, False))

    def test_group_positions_use_local_select_and_preserve_non_positions(self):
        reference = "WITH stats AS (SELECT category FROM demo GROUP BY category) SELECT region FROM stats GROUP BY region"
        actual = "WITH stats AS (SELECT category AS bucket FROM demo GROUP BY 1) SELECT region FROM stats GROUP BY 1"
        self.assertEqual(phase1_eval._condition_shapes(reference), phase1_eval._condition_shapes(actual))
        self.assertEqual(
            phase1_eval._condition_shapes("SELECT category FROM demo GROUP BY 1, 0, -1, 2, 1.5, '1'"),
            {("group", item) for item in ("category", "0", "-1", "2", "1.5", "'1'")},
        )
        self.assertEqual(phase1_eval._condition_shapes("SELECT demo.*, category FROM demo GROUP BY 2"), {("group", "2")})
