"""审阅第 3 轮已收尾 4 个独立小项的回归测试。"""

from __future__ import annotations

import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from catalog import CatalogStore
from eval_scoring import aggregate_eval_report, score_v3_item
from intake_router import analyze_and_route
from time_resolver import extract_time_coverage
from tools.bootstrap_catalog import bootstrap_catalog


class ReviewRound3SmallFixesTests(unittest.TestCase):
    def test_yoy_does_not_inherit_following_year(self):
        cov = extract_time_coverage("3月与2025年3月同比放款本金变化多少？", as_of="2026-12-28")
        starts = [item["start"] for item in cov["resolved"]]
        self.assertEqual(starts, ["2026-03-01", "2025-03-01"])

        cov2 = extract_time_coverage("跟上半年比，2025年下半年多入催了几件案子？", as_of="2027-01-15")
        starts2 = [item["start"] for item in cov2["resolved"]]
        self.assertEqual(starts2, ["2025-01-01", "2025-07-01"])

    def test_multiturn_scoring_priority_status_only_and_dict_column_alignment(self):
        # 1) expected_sql + expected_answer_type（无 expected_value）优先按 expected_sql 评分
        question = {
            "id": "T_SQL_PRIORITY",
            "expected_behavior": "answer",
            "expected_status": "answered",
            "expected_answer_type": "scalar_number",
            "expected_sql": "SELECT 42 AS val",
        }
        result = {
            "status": "answered",
            "sql": "SELECT 42 AS val",
            "columns": ["val"],
            "rows": [[42]],
            "verification": {"status": "passed"},
        }
        scored = score_v3_item(question, result)
        self.assertTrue(scored["numeric_passed"])
        self.assertTrue(scored["process_compliant"])
        self.assertIsNone(scored["failure_code"])

        # 2) status_only 轮次不计入数值正确率分母，独立计入过程合规率
        status_q = {
            "id": "T_STATUS_ONLY",
            "expected_behavior": "status_only",
            "expected_status": "answered",
        }
        status_scored = score_v3_item(status_q, {"status": "answered", "answer_text": "已回复"})
        self.assertIsNone(status_scored["numeric_passed"])
        self.assertTrue(status_scored["process_compliant"])
        self.assertFalse(status_scored["is_wrong_number"])

        wrong_num = score_v3_item(
            {**question, "id": "T_WRONG"},
            {**result, "rows": [[99]]},
        )
        report = aggregate_eval_report([scored, wrong_num, status_scored], runs=1)
        self.assertEqual(report["total_attempts"], 3)
        self.assertEqual(report["numeric_passed"], 1)
        self.assertAlmostEqual(report["numeric_accuracy"], 0.5)
        self.assertAlmostEqual(report["process_compliance_rate"], 2 / 3)

        # 3) 字典形式 expected_rows 按实际列名对齐，不受 JSON 键顺序影响
        dict_q = {
            "id": "T_DICT_ROWS",
            "expected_behavior": "answer",
            "expected_status": "answered",
            "expected_rows": [{"amt": 100.0, "channel": "app"}],
        }
        dict_res = {
            "status": "answered",
            "sql": "SELECT 'app' AS channel, 100.0 AS amt",
            "columns": ["channel", "amt"],
            "rows": [["app", 100.0]],
            "verification": {"status": "passed"},
        }
        dict_scored = score_v3_item(dict_q, dict_res)
        self.assertTrue(dict_scored["numeric_passed"])

    def test_bootstrap_does_not_promote_slash_dates_to_default_time_field(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "slash.db"
            out_dir = root / "catalog"
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("CREATE TABLE orders (order_id INTEGER PRIMARY KEY, paid_on TEXT, amount REAL)")
                conn.executemany(
                    "INSERT INTO orders VALUES (?, ?, ?)",
                    [(i, f"2026/01/{i:02d}", 100.0 + i) for i in range(1, 16)],
                )
            summary = bootstrap_catalog(db_path, out_dir)
            entities = json.loads((out_dir / "entities.json").read_text(encoding="utf-8"))
            table = entities["tables"]["orders"]
            self.assertIsNone(table["default_time_field"])
            self.assertNotEqual(table["fields"]["paid_on"]["semantic_role"], "time")
            self.assertEqual(table["fields"]["paid_on"]["review_priority"], 95)
            self.assertTrue(any("非 ISO" in item["notice"] for item in summary["samples"]))

    def test_duplicate_metric_conflict_group_is_deduplicated(self):
        catalog = CatalogStore(scope="all")
        payload = {
            "intent": "data_query",
            "metrics": [
                {"id": "m1", "metric_id": None, "match": "none", "raw_text": "催回率"},
                {"id": "m2", "metric_id": None, "match": "none", "raw_text": "催回率"},
            ],
            "time_conditions": [{"raw_text": "2025 年", "time_event": "dwd_coll_case.entry_date"}],
            "filters": [],
            "group_by": [],
        }
        routed = analyze_and_route(
            "2025 年入催的案件，催回率怎么样？",
            catalog,
            llm_caller=Mock(return_value={"content": json.dumps(payload, ensure_ascii=False)}),
        )
        ambiguities = routed["checklist"]["ambiguities"]
        self.assertEqual(len(ambiguities), 1)
        metric_ids = [c.get("metric_id") for c in ambiguities[0]["candidates"]]
        self.assertEqual(len(metric_ids), len(set(metric_ids)))


if __name__ == "__main__":
    unittest.main()
