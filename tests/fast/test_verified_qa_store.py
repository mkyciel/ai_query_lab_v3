from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from verified_qa_store import VerifiedQAStore, review_reference_signature


class SampleCatalog:
    def __init__(self):
        self.revision = 12
        self.tables = {
            "sample_events": {"table": "sample_events", "fields": {
                "display_value": {"status": "active"}, "category": {"status": "active"},
                "event_key": {"status": "active"},
            }},
            "sample_labels": {"table": "sample_labels", "fields": {
                "event_key": {"status": "active"}, "label": {"status": "active"},
            }},
        }
        self.metrics = {"sample_total": {"metric_id": "sample_total"}}

    def get_table(self, name):
        return self.tables.get(name)

    def list_tables(self):
        return list(self.tables.values())

    def get_field(self, table, column):
        return self.tables.get(table, {}).get("fields", {}).get(column)

    def get_metric(self, metric_id):
        return self.metrics.get(metric_id)


class VerifiedQAStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "runtime" / "verified_qa.db"
        self.store = VerifiedQAStore(self.path)
        self.catalog = SampleCatalog()
        self.trace = {
            "question": "查看每月展览数量", "status": "answered", "verification_badge": "已核实",
            "sql": "SELECT SUM(display_value) FROM sample_events",
            "checklist": {"metrics": [{"metric_id": "sample_total"}]},
            "used_tables": ["caller_supplied_table"], "used_fields": ["caller_supplied.field"],
        }

    def approve(self, trace_id="trace-1", **overrides):
        return self.store.review_trace(trace_id, {**self.trace, **overrides}, "approved", self.catalog)

    def test_feedback_is_saved_and_can_be_filtered_by_vote_or_trace(self):
        up = self.store.record_feedback("trace-1", "up", comment="结果正确", question="查看本月")
        down = self.store.record_feedback("trace-2", "down", comment="需要说明口径")
        self.assertEqual(self.store.list_feedback(), [down, up])
        self.assertEqual(self.store.list_feedback(vote="up"), [up])
        self.assertEqual(self.store.list_feedback(vote="down", trace_id="trace-2"), [down])
        self.assertEqual(self.store.list_feedback(vote="down", trace_id="trace-1"), [])
        with self.assertRaises(ValueError):
            self.store.record_feedback("trace-3", "unknown")

    def test_approval_records_current_revision_and_ast_references(self):
        entry = self.approve(sql="""
            WITH snapshot AS (
                SELECT a.display_value, b.label FROM sample_events AS a
                JOIN sample_labels AS b ON a.event_key = b.event_key
                WHERE a.category = '甲'
            )
            SELECT SUM(display_value) AS total FROM snapshot WHERE label IS NOT NULL
        """, catalog_revision=12)
        self.assertEqual(entry["catalog_revision"], 12)
        self.assertEqual(entry["used_tables"], ["sample_events", "sample_labels"])
        self.assertEqual(entry["used_fields"], ["sample_events.category", "sample_events.display_value",
                                                "sample_events.event_key", "sample_labels.event_key",
                                                "sample_labels.label"])
        self.assertEqual(entry["metric_ids"], ["sample_total"])
        self.assertEqual(entry["checklist"], self.trace["checklist"])
        self.assertEqual(self.store.list_verified_qa(review_status="approved"), [entry])
        rejected = self.store.review_trace("trace-1", self.trace, "rejected", self.catalog)
        self.assertEqual(rejected["qa_id"], entry["qa_id"])
        self.assertEqual(self.store.list_verified_qa(review_status="approved"), [])
        self.assertEqual(self.store.list_verified_qa(review_status="rejected"), [rejected])
        self.assertEqual(self.store.retrieve_similar_examples(self.trace["question"], self.catalog), [])
        self.assertTrue(self.store.delete_verified_qa(entry["qa_id"]))
        self.assertFalse(self.store.delete_verified_qa(entry["qa_id"]))

    def test_approval_rejects_unverified_blocked_blind_and_invalid_sql(self):
        for invalid in (
            {"verification_badge": "答案未核实"}, {"status": "unverified_fallback"}, {"status": "rejected"},
            {"status": "clarify"}, {"status": "clarified"}, {"status": "error"}, {"is_blind_or_eval": True},
            {"verified_qa_cache_disabled": True}, {"sql": "   "}, {"sql": "SELECT ("},
            {"sql": "SELECT 1; SELECT 2"}, {"sql": "UPDATE sample_events SET display_value=1"},
            {"sql": "SELECT nonexistent FROM sample_events"}, {"sql": "SELECT * FROM missing_table"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.approve(**invalid)
        with self.assertRaises(ValueError):
            self.store.review_trace("blind", self.trace, "approved", self.catalog, is_blind_or_eval=True)
        self.assertFalse(self.path.parent.exists())

    def test_approval_needs_a_revision(self):
        self.catalog.revision = None
        with self.assertRaisesRegex(ValueError, "目录版本"):
            self.approve()

    def test_compatibility_filters_before_refresh_and_marks_pending_afterwards(self):
        changes = (
            lambda catalog: catalog.tables.pop("sample_events"),
            lambda catalog: catalog.tables["sample_events"]["fields"].pop("display_value"),
            lambda catalog: catalog.get_field("sample_events", "display_value").update(status="deprecated"),
            lambda catalog: catalog.get_field("sample_events", "display_value").update(sensitive=True),
            lambda catalog: catalog.metrics.pop("sample_total"),
        )
        for index, change in enumerate(changes):
            with self.subTest(case=index):
                self.catalog = SampleCatalog()
                entry = self.approve(f"trace-{index}")
                change(self.catalog)
                self.assertEqual(self.store.retrieve_similar_examples(self.trace["question"], self.catalog), [])
                self.assertEqual(self.store.refresh_compatibility(self.catalog), 1)
                self.assertIn(entry["qa_id"], [item["qa_id"] for item in
                                               self.store.list_verified_qa(review_status="needs_recheck")])
                self.assertEqual(self.store.refresh_compatibility(self.catalog), 0)
        self.assertEqual(len(self.store.list_verified_qa(review_status="needs_recheck")), len(changes))

    def test_old_trace_cannot_reactivate_a_question_after_metric_change(self):
        entry = self.approve(catalog_revision=12)
        self.catalog.revision += 1
        renewed = self.approve(catalog_revision=12)
        self.assertEqual(renewed["qa_id"], entry["qa_id"])
        self.assertEqual(renewed["catalog_revision"], 13)

        self.catalog.metrics["sample_total"]["formula"] = "COUNT(*)"
        self.catalog.revision += 1
        message = "目录口径已变更，请用当前目录重新执行并核实后再入库"
        with self.assertRaisesRegex(ValueError, message):
            self.approve(catalog_revision=12)
        self.assertEqual(self.store.refresh_compatibility(self.catalog), 1)
        with self.assertRaisesRegex(ValueError, message):
            self.approve(catalog_revision=12)
        self.assertEqual(self.store.retrieve_similar_examples(self.trace["question"], self.catalog), [])
        self.assertEqual(self.store.list_verified_qa()[0]["review_status"], "needs_recheck")
        fresh = self.approve("trace-new", catalog_revision=14)
        self.assertEqual(fresh["review_status"], "approved")

    def test_first_review_of_old_trace_checks_execution_reference_signature(self):
        signature = review_reference_signature(self.trace["sql"], self.trace["checklist"], self.catalog)
        self.assertTrue(signature)
        self.catalog.revision = 13
        allowed = self.approve("unrelated-change", catalog_revision=12, reference_signature=signature)
        self.assertEqual(allowed["catalog_revision"], 13)
        self.catalog.metrics["sample_total"]["formula"] = "COUNT(*)"
        with self.assertRaisesRegex(ValueError, "目录口径已变更"):
            self.approve("relevant-change", catalog_revision=12, reference_signature=signature)
        with self.assertRaisesRegex(ValueError, "目录口径已变更"):
            self.approve("legacy-trace", catalog_revision=12)
        self.assertEqual(self.store.list_verified_qa(), [allowed])

    def test_wildcard_tracks_all_references_and_new_fields_require_review(self):
        entry = self.approve(sql="SELECT e.* FROM sample_events e")
        self.assertEqual(entry["used_fields"], [
            "sample_events.category", "sample_events.display_value", "sample_events.event_key",
        ])
        self.catalog.tables["sample_events"]["fields"]["new_field"] = {"status": "active", "sensitive": True}
        self.assertEqual(self.store.retrieve_similar_examples(self.trace["question"], self.catalog), [])
        self.assertEqual(self.store.refresh_compatibility(self.catalog), 1)
        with self.assertRaises(ValueError):
            self.approve("trace-new", sql="SELECT * FROM sample_events")

    def test_retrieval_ranks_normalized_exact_then_chinese_ngrams(self):
        self.approve("exact")
        self.approve("similar", question="查看每月展览次数")
        self.approve("weaker", question="展览地址")
        self.approve("unrelated", question="图书分类")
        rows = self.store.retrieve_similar_examples("查看 每月展览数量？", self.catalog)
        self.assertEqual([row["trace_id"] for row in rows], ["exact", "similar"])
        self.assertEqual(rows[0]["score"], 1)
        self.assertGreaterEqual(rows[1]["score"], 0.25)
        wider = self.store.retrieve_similar_examples("查看 每月展览数量？", self.catalog, top_k=10)
        self.assertEqual(wider, rows)
        self.assertEqual(len(self.store.retrieve_similar_examples(self.trace["question"], self.catalog, top_k=1)), 1)

    def test_r6_exact_match_still_skips_database_entirely(self):
        self.approve()
        question = self.trace["question"]
        self.assertEqual(self.store.retrieve_similar_examples(question, self.catalog)[0]["question"], question)
        with patch("verified_qa_store.sqlite3.connect", side_effect=AssertionError("评测不得连接问答库")) as connect:
            self.assertEqual(self.store.retrieve_similar_examples(question, self.catalog, eval_mode=True), [])
            self.assertIsNone(self.store.record_feedback("评测", "up", question=question, eval_mode=True))
            self.assertEqual(self.store.list_verified_qa(eval_mode=True), [])
            self.assertEqual(self.store.list_feedback(eval_mode=True), [])
            self.assertFalse(self.store.delete_verified_qa("任意编号", eval_mode=True))
            self.assertEqual(self.store.refresh_compatibility(self.catalog, eval_mode=True), 0)
            with self.assertRaises(ValueError):
                self.store.review_trace("评测", self.trace, "approved", self.catalog, eval_mode=True)
            connect.assert_not_called()

    def test_damaged_database_logs_chinese_warning_and_degrades(self):
        self.path.parent.mkdir()
        self.path.write_bytes(b"damaged sqlite file")
        with self.assertLogs("verified_qa_store", level="WARNING") as logged:
            self.assertEqual(self.store.retrieve_similar_examples(self.trace["question"], self.catalog), [])
        self.assertIn("本次查询不使用参考示例", logged.output[0])

    def test_missing_database_is_not_created_during_retrieval(self):
        self.assertEqual(self.store.retrieve_similar_examples(self.trace["question"], self.catalog), [])
        self.assertFalse(self.path.parent.exists())
