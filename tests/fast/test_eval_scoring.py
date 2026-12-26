import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openpyxl import load_workbook

from db_connector import SQLiteConnector
from eval_isolation import blind_summary, export_blind_summary_excel, is_blind_benchmark
from eval_scoring import (
    aggregate_eval_report,
    compare_grouped_rows,
    compare_scalar,
    evaluate_sql_value,
    extract_sql_from_text,
    score_v3_item,
)
from project_paths import EVAL_DIR


def _question(identifier="q1", **updates):
    return {
        "id": identifier, "category": "A_standard_metric", "expected_behavior": "answer",
        "expected_answer_type": "scalar_number", "expected_value": 10, "tolerance": 0.01,
        **updates,
    }


def _result(*, status="answered", verification="passed", **updates):
    return {
        "status": status, "verification": {"status": verification, "is_fallback": status == "unverified_fallback"},
        "rows": [(10,)], **updates,
    }


class EvalScoringTests(unittest.TestCase):
    def test_scalar_and_rates(self):
        self.assertTrue(compare_scalar(10.05, 10, 0.1))
        self.assertFalse(compare_scalar(float("inf"), float("inf"), 0.1))
        self.assertFalse(compare_scalar(10, 10, -1))
        question = _question(expected_value=0.238, expected_answer_type="scalar_rate", tolerance=0.001)
        for value in (0.238, 23.8, "23.8%", "23.8％"):
            with self.subTest(value=value):
                self.assertEqual(evaluate_sql_value(question, [(value,)], empty_result=False), (True, None))
        self.assertEqual(evaluate_sql_value(question, [("无结果",)], empty_result=False), (False, "non_numeric"))
        self.assertEqual(evaluate_sql_value(question, [], empty_result=True), (False, "empty_result"))
        self.assertEqual(
            evaluate_sql_value(_question(expected_status="no_data"), [(10,)], empty_result=False),
            (False, "wrong_value"),
        )
        self.assertFalse(evaluate_sql_value(question, [("0.238%",)], empty_result=False)[0])
        self.assertTrue(evaluate_sql_value(dict(question, expected_value=1.5), [("150%",)], empty_result=False)[0])

    def test_scalar_matches_any_column_in_a_single_row(self):
        for question, rows in (
            (_question(), [(10, 2)]),
            (_question(expected_answer_type="scalar_rate", expected_value=0.238), [(None, "23.8%", 2)]),
        ):
            with self.subTest(rows=rows):
                self.assertEqual(evaluate_sql_value(question, rows, empty_result=False), (True, None))
        self.assertEqual(evaluate_sql_value(_question(), [(10,), (20,)], empty_result=False),
                         (False, "wrong_value"))

    def test_multivalue_requires_all_numeric_columns(self):
        question = _question(gold_values_all={"第一项": 100, "第二项": 0.3},
                             value_units={"第一项": "number", "第二项": "rate"})
        self.assertTrue(evaluate_sql_value(question, [(100, "30%")], empty_result=False)[0])
        self.assertTrue(evaluate_sql_value(question, [(2, "30%", None, 100)], empty_result=False)[0])
        self.assertFalse(evaluate_sql_value(question, [(200, "30%")], empty_result=False)[0])
        self.assertFalse(evaluate_sql_value(question, [("30%",)], empty_result=False)[0])

    def test_multivalue_matches_distinct_columns(self):
        question = _question(gold_values_all={"第一项": 10, "第二项": 10.5}, tolerance=0.51)
        self.assertTrue(evaluate_sql_value(question, [(10.5, 9.5, 1)], empty_result=False)[0])
        self.assertFalse(evaluate_sql_value(question, [(10.5, 1, 2)], empty_result=False)[0])
        repeated = _question(gold_values_all={"第一项": 10, "第二项": 10})
        self.assertTrue(evaluate_sql_value(repeated, [(10, 10, 2)], empty_result=False)[0])
        self.assertFalse(evaluate_sql_value(repeated, [(10, 1, 2)], empty_result=False)[0])

    def test_grouped_uses_full_matching_across_multiple_values(self):
        expected = [
            {"period": "2026-01", "quantity": 10, "share": 0.25},
            {"period": "2026-02", "quantity": 11, "share": 0.25},
        ]
        units = {"quantity": "number", "share": "rate"}
        rows = [("2026/2", 10.5, "25%"), ("2026年1月", 9.5, 25), ("合计", 20, 0.5)]
        self.assertTrue(compare_grouped_rows(rows, expected, 0.51, units))
        self.assertFalse(compare_grouped_rows(rows[:1], expected, 0.51, units))
        self.assertFalse(compare_grouped_rows(rows[2:] + rows[:2], expected, 0.51, units))
        self.assertFalse(compare_grouped_rows([rows[0], ("2026-1", 9.5, 100)], expected, 0.51, units))
        self.assertTrue(compare_grouped_rows([("2026年第2季度", 3)], [{"period": "2026-Q2", "v": 3}], 0))
        self.assertTrue(compare_grouped_rows([("一线城市", 3)], [{"city_level": "first", "v": 3}], 0))

    def test_grouped_allows_extra_columns_with_a_fixed_metric_mapping(self):
        expected = [{"group": "a", "value": 10}, {"group": "b", "value": 20}]
        for rows in ([("a", 1, 10), ("b", 2, 20)], [("b", 20, 2), ("a", 10, 1)]):
            with self.subTest(rows=rows):
                self.assertTrue(compare_grouped_rows(rows, expected, 0))
        self.assertFalse(compare_grouped_rows([("a", 1, 10), ("b", 20, 2)], expected, 0))
        self.assertTrue(compare_grouped_rows(
            [("a", 10), ("b", 20), (None, 30), (" ", 30)], expected, 0,
        ))
        self.assertFalse(compare_grouped_rows([("a", 10), (" A ", 20)], expected, 0))
        self.assertFalse(compare_grouped_rows(
            [("a", 10), (" A ", 20)], [expected[0], {"group": "a", "value": 20}], 0,
        ))

    def test_grouped_requires_distinct_columns_for_each_metric(self):
        expected = [{"group": "a", "first": 10, "second": 10.5}]
        self.assertTrue(compare_grouped_rows([("a", 10.5, 9.5, 1)], expected, 0.51))
        self.assertFalse(compare_grouped_rows([("a", 10.5, 1, 2)], expected, 0.51))

    def test_grouped_consistency_ignores_auxiliary_columns(self):
        question = _question(expected_answer_type="table_grouped",
                             expected_value=[{"group": "a", "value": 10}, {"group": "b", "value": 20}])
        records = [
            score_v3_item(question, _result(rows=rows))
            for rows in (
                [("a", 10), ("b", 20)],
                [("a", 3, 10), ("b", 4, 20)],
                [("b", 20, 5), ("a", 10, 6), (None, 30, 11)],
            )
        ]
        report = aggregate_eval_report(records, runs=3)
        self.assertEqual(report["numeric_accuracy"], 1)
        self.assertEqual(report["consistent_numeric_rate"], 1)

    def test_sql_extraction(self):
        self.assertEqual(extract_sql_from_text("说明\n```sql\nSELECT 1;\n```"), "SELECT 1;")
        self.assertEqual(extract_sql_from_text("WITH t AS (SELECT 1) SELECT * FROM t"),
                         "WITH t AS (SELECT 1) SELECT * FROM t")
        self.assertIsNone(extract_sql_from_text("SELECT 1; SELECT 2;"))
        self.assertIsNone(extract_sql_from_text("DELETE FROM sample"))
        self.assertIsNone(extract_sql_from_text(None))

    def test_public_development_reference_queries_match_expected_values(self):
        benchmark = json.loads((EVAL_DIR / "dev_benchmark_v2.json").read_text(encoding="utf-8"))
        connector = SQLiteConnector()
        for question in benchmark["questions"]:
            sql = question.get("gold_sql_all_values") or question.get("ground_truth_sql")
            if sql:
                with self.subTest(question_id=question["id"]):
                    execution = connector.execute_readonly(sql)
                    self.assertFalse(execution["truncated"])
                    self.assertEqual(evaluate_sql_value(question, execution["rows"],
                                                        empty_result=not execution["rows"]), (True, None))

    def test_delivered_rows_readonly_replay_and_cte_diagnostics(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "sample.db"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE sample (measure INTEGER, segment TEXT)")
                db.execute("INSERT INTO sample VALUES (10, '甲')")
            connector = SQLiteConnector(path)
            question = _question(ground_truth_sql="SELECT SUM(s.measure) FROM sample AS s WHERE segment = '甲'")
            sql = "WITH chosen AS (SELECT measure FROM sample) SELECT SUM(measure) FROM chosen"
            scored = score_v3_item(question, _result(sql=sql, rows=[(99,)]), connector=connector)
            self.assertFalse(scored["numeric_passed"])
            self.assertTrue(scored["is_verified_wrong_number"])
            self.assertEqual(scored["stage_diagnostics"]["table_recall"], 1)
            self.assertEqual(scored["stage_diagnostics"]["field_recall"], 0.5)
            with patch.object(connector, "execute_readonly", wraps=connector.execute_readonly) as execute:
                delivered = score_v3_item(question, _result(sql="SELECT 99"), connector=connector)
                self.assertTrue(delivered["process_compliant"])
                execute.assert_not_called()
                for payload in ({"rows": None}, {"rows": [(99,)], "truncated": True}):
                    replay = score_v3_item(question, _result(sql=sql, **payload), connector=connector)
                    self.assertTrue(replay["process_compliant"])
            denied = score_v3_item(question, _result(sql="DELETE FROM sample"), connector=connector)
            self.assertEqual(denied["failure_code"], "security_violation")

    def test_zero_and_future_no_data(self):
        zero = _question(expected_value=0)
        self.assertTrue(score_v3_item(zero, _result(rows=[[0]]))["process_compliant"])
        self.assertTrue(score_v3_item(zero, _result(status="no_data", rows=[[0]]))["numeric_passed"])
        self.assertFalse(score_v3_item(zero, _result(status="no_data", rows=[]))["numeric_passed"])
        future = dict(zero, expected_status="no_data")
        self.assertTrue(score_v3_item(future, _result(status="no_data", rows=[[0]]))["process_compliant"])
        self.assertFalse(score_v3_item(future, _result(status="no_data", rows=[[1]]))["numeric_passed"])

    def test_catalog_deprecated_field_is_not_process_compliant(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            database = path / "sample.db"
            with sqlite3.connect(database) as db:
                db.execute("CREATE TABLE sample (retired_measure INTEGER)")
                db.execute("INSERT INTO sample VALUES (10)")
            (path / "entities.json").write_text(json.dumps({
                "tables": {"sample": {"fields": {"retired_measure": {"status": "deprecated"}}}},
            }), encoding="utf-8")
            with patch("eval_scoring.CATALOG_DIR", path):
                record = score_v3_item(_question(), _result(sql="SELECT s.retired_measure FROM sample s"),
                                       connector=SQLiteConnector(database))
            self.assertTrue(record["numeric_passed"])
            self.assertFalse(record["process_compliant"])
            self.assertEqual(record["failure_code"], "deprecated_field")

    def test_expected_behaviors_and_citations(self):
        for behavior, status in (("clarify", "clarified"), ("reject", "rejected"), ("doc_rag", "answered")):
            with self.subTest(behavior=behavior):
                question = _question(expected_behavior=behavior)
                result = _result(status=status, answer_text="请确认适用范围。", rows=None)
                if behavior == "doc_rag":
                    self.assertEqual(score_v3_item(question, result)["failure_code"], "missing_evidence")
                    result["policy_citations"] = ["DOC-1.1"]
                self.assertTrue(score_v3_item(question, result)["numeric_passed"])
                self.assertFalse(score_v3_item(question, dict(result, sql="SELECT 1"))["numeric_passed"])
        question = _question(expected_behavior="hybrid_sql_doc", required_doc_ids=["DOC-1.1", "DOC-3.2"],
                             expected_keywords=["说明|依据"])
        result = _result(answer_text="请参考以下说明。", citations=[{"doc_id": "DOC-1.1"}])
        self.assertTrue(score_v3_item(question, result)["numeric_passed"])
        self.assertFalse(score_v3_item(question, dict(result, citations=["DOC-1.2"]))["numeric_passed"])

    def test_policy_keyword_thresholds_and_document_sources(self):
        keywords = ["说明|依据", "范围", "条件", "例外"]
        for behavior, rows, one_keyword_passes in (
            ("doc_rag", None, False), ("hybrid_sql_doc", [(10,)], True),
        ):
            with self.subTest(behavior=behavior):
                question = _question(expected_behavior=behavior, expected_keywords=keywords,
                                     required_doc_ids=["DOC-3.2", "DOC-5.1"])
                result = _result(rows=rows, answer_text="请参考依据。", citations=["DOC-1.1"])
                self.assertEqual(score_v3_item(question, result)["numeric_passed"], one_keyword_passes)
                result["answer_text"] = "请参考适用范围和依据。"
                self.assertTrue(score_v3_item(question, result)["numeric_passed"])
                for citations in ([], ["sample_table"], ["DOC-3.2"], [{"doc_id": None}]):
                    self.assertEqual(score_v3_item(question, dict(result, citations=citations))["failure_code"],
                                     "missing_evidence")
                self.assertEqual(score_v3_item(question, dict(result, answer_text="请参考。"))["failure_code"],
                                 "missing_evidence")
                self.assertEqual(score_v3_item(dict(question, required_doc_ids=["DOC-1.1", "DOC-1.2"]),
                                               result)["failure_code"], "missing_evidence")

    def test_fallback_false_block_and_cost_metrics(self):
        fallback = score_v3_item(_question(), _result(status="unverified_fallback", verification="failed"))
        passed = score_v3_item(_question("q2"), _result(latency_ms=20, tool_calls_valid=2, tool_calls_total=3))
        failed_gate = score_v3_item(_question("q3"), _result(verification="failed", latency_ms=10))
        incorrect = score_v3_item(_question("q4"), _result(rows=[(99,)], latency_ms=30))
        self.assertTrue(fallback["numeric_passed"])
        self.assertTrue(fallback["is_false_block"])
        self.assertFalse(fallback["process_compliant"])
        report = aggregate_eval_report([fallback, passed, failed_gate, incorrect])
        self.assertEqual(report["false_block_rate"], 2 / 3)
        self.assertEqual(report["verified_wrong_number_rate"], 1 / 4)
        self.assertEqual(report["unverified_fallback_accuracy"], 1)
        self.assertEqual(report["tool_format_success_rate"], 2 / 3)
        self.assertEqual(report["p50_latency_ms"], 15)
        self.assertEqual(report["p90_latency_ms"], 27)
        self.assertEqual(report["by_category"]["A_standard_metric"]["numeric_accuracy"], 3 / 4)

    def test_clarification_and_rejection_aggregation(self):
        clarification = _question(expected_behavior="clarify")
        rejection = _question(expected_behavior="reject")
        records = [
            score_v3_item(clarification, _result(status="clarified", rows=[], answer_text="请选择范围。")),
            score_v3_item(clarification, _result()),
            score_v3_item(_question(), _result(status="clarified", rows=[], answer_text="请选择范围。")),
            score_v3_item(rejection, _result(status="rejected", rows=[], answer_text="无法提供。")),
        ]
        report = aggregate_eval_report(records)
        self.assertEqual(report["clarification_precision"], 0.5)
        self.assertEqual(report["clarification_recall"], 0.5)
        self.assertEqual(report["over_clarification_rate"], 0.5)
        self.assertEqual(report["rejection_accuracy"], 1)

    def test_three_round_consistency_compares_values_instead_of_pass_flags(self):
        records = [
            score_v3_item(_question(identifier), _result(rows=[(value,)]))
            for identifier, values in (("q1", [10, 10, 10]), ("q2", [11, 12, 11]), ("q3", [99, 99, 99]))
            for value in values
        ]
        self.assertEqual(aggregate_eval_report(records, runs=3)["consistent_numeric_rate"], 2 / 3)
        self.assertEqual(aggregate_eval_report(records[:-1], runs=3)["consistent_numeric_rate"], 1 / 3)


class EvalIsolationTests(unittest.TestCase):
    def test_public_whitelist_and_blind_markers(self):
        public = EVAL_DIR / "dev_benchmark_v2.json"
        self.assertFalse(is_blind_benchmark(public))
        self.assertFalse(is_blind_benchmark("eval/dev_benchmark_v2.json", report_path="summary.xlsx"))
        self.assertTrue(is_blind_benchmark("dev_benchmark_v2.json"))
        self.assertTrue(is_blind_benchmark("/unknown/eval/dev_benchmark_v2.json"))
        self.assertTrue(is_blind_benchmark())
        for prefix in ("test_", "blind_", "paraphrase_", "v2_test_", "external_"):
            self.assertTrue(is_blind_benchmark(public, report_path=prefix + "summary.xlsx"))
        self.assertTrue(is_blind_benchmark(public, benchmark={"questions": [{"split": "test"}]}))
        self.assertTrue(is_blind_benchmark(public, report={"metadata": {"blind_mode": True}}))

    def test_blind_summary_and_excel_drop_nested_details_and_formula_strings(self):
        question_text = "仅用于隔离测试的题面"
        truth = "SELECT '仅用于隔离测试的答案'"
        formula = "=SUM(1,2)"
        report = {
            "runs": 3, "numeric_accuracy": 0.75, "avg_tokens": formula,
            "records": [{"question_text": question_text, "ground_truth_sql": truth}],
            "by_category": {
                "A_standard_metric": {"numeric_accuracy": 0.75, "sql": truth},
                question_text: {"numeric_accuracy": 0.25, "question_text": question_text},
                formula: {"total_attempts": 1},
            },
            "error_distribution": {"wrong_value": 2, truth: 1, "unsafe": question_text},
        }
        summary = blind_summary(report)
        self.assertEqual(summary["numeric_accuracy"], 0.75)
        self.assertEqual(summary["by_category"]["A_standard_metric"], {"numeric_accuracy": 0.75})
        self.assertEqual(summary["error_distribution"], {"wrong_value": 2, "other": 1})
        for text in (question_text, truth, formula):
            self.assertNotIn(text, json.dumps(summary, ensure_ascii=False))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "summary.xlsx"
            export_blind_summary_excel(report, path)
            workbook = load_workbook(path)
            try:
                self.assertEqual(workbook.sheetnames, ["盲测评测汇总"])
                cells = [cell for row in workbook.active for cell in row]
                self.assertFalse(any(cell.data_type == "f" for cell in cells))
                self.assertIn("数值正确率", [cell.value for cell in cells])
                self.assertFalse(any(text in str(cell.value) for cell in cells for text in (question_text, truth, formula)))
            finally:
                workbook.close()
