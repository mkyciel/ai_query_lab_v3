"""核验阶段 3 多轮开发集的结构、行为参考及只读 SQL 标准值。"""

import json
import math
import unittest
from collections import Counter

from db_connector import QueryContext, SQLiteConnector
from eval_scoring import score_v3_item
from project_paths import CATALOG_DIR, DEFAULT_AS_OF, EVAL_DIR


CATEGORY_COUNTS = {
    "clarify_resume": 6,
    "dimension_switch": 6,
    "time_switch": 6,
    "drilldown_filter": 5,
    "topic_switch": 4,
    "reject_recovery": 3,
}
TEXT_EXPECTATIONS = {
    "clarify": ("clarification", "clarified"),
    "reject": ("refusal", "rejected"),
    "doc_rag": ("policy_text", "answered"),
}


class MultiturnBenchmarkSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = EVAL_DIR / "multi_turn_dev_v3.json"
        cls.groups = json.loads(path.read_text(encoding="utf-8"))
        cls.connector = SQLiteConnector()

    def test_group_and_turn_schema(self):
        self.assertIsInstance(self.groups, list)
        self.assertEqual(len(self.groups), 30)
        self.assertCountEqual(
            (group["group_id"] for group in self.groups),
            (f"MT{index:02d}" for index in range(1, 31)),
        )
        self.assertEqual(Counter(group["category"] for group in self.groups), CATEGORY_COUNTS)
        self.assertIn(sum(len(group["turns"]) for group in self.groups), range(65, 76))
        metric_catalog = json.loads((CATALOG_DIR / "metrics.json").read_text(encoding="utf-8"))
        choice_values = {
            "metric_id": {model["metric_id"] for model in metric_catalog["metrics"]},
            "time_event": {
                f"{table}.{column['name']}"
                for table, columns in self.connector.get_physical_schema().items()
                for column in columns
            },
        }
        choice_kinds = set()
        covered_behaviors = set()

        for group in self.groups:
            with self.subTest(group_id=group["group_id"]):
                self.assertTrue(group["description"].strip())
                turns = group["turns"]
                self.assertIn(len(turns), (2, 3))
                behaviors = [turn["expected_behavior"] for turn in turns]
                covered_behaviors.update(behaviors)
                if group["category"] == "clarify_resume":
                    self.assertEqual(behaviors, ["clarify"] + ["answer"] * (len(turns) - 1))
                if group["category"] == "reject_recovery":
                    self.assertEqual(behaviors.count("reject"), 1)
                    self.assertEqual(behaviors[behaviors.index("reject") + 1:], ["answer"])
                for index, turn in enumerate(turns, start=1):
                    with self.subTest(turn_index=index):
                        self.assertEqual(turn["turn_index"], index)
                        self.assertTrue(turn["question"].strip())
                        self.assertEqual(turn["tolerance"], 0.01)
                        self.assertIsInstance(turn["expected_keywords"], list)
                        self.assertTrue(all(word.strip() for word in turn["expected_keywords"]))

                        choice = turn["clarification_choice"]
                        if group["category"] == "clarify_resume" and index == 2:
                            self.assertIsInstance(choice, dict)
                            self.assertEqual(len(choice), 1)
                            key, value = next(iter(choice.items()))
                            self.assertIn(key, choice_values)
                            self.assertIn(value, choice_values[key])
                            choice_kinds.add(key)
                        else:
                            self.assertIsNone(choice)
        self.assertEqual(choice_kinds, set(choice_values))
        self.assertEqual(covered_behaviors, {"answer", *TEXT_EXPECTATIONS})

    def test_sql_answers_match_business_database_and_scorer(self):
        self.assertEqual(DEFAULT_AS_OF, "2027-01-15")
        context = QueryContext(as_of=DEFAULT_AS_OF)
        for group in self.groups:
            for turn in group["turns"]:
                if turn["expected_behavior"] != "answer":
                    continue
                with self.subTest(group_id=group["group_id"], turn_index=turn["turn_index"]):
                    sql = turn["ground_truth_sql"]
                    self.assertIsInstance(sql, str)
                    self.assertTrue(sql.strip())
                    result = self.connector.execute_readonly(sql, context=context)
                    self.assertTrue(result["ok"])
                    self.assertFalse(result["truncated"])
                    self.assertTrue(result["rows"])
                    expected = turn["expected_value"]
                    kind = turn["expected_answer_type"]
                    if kind == "table_grouped":
                        self.assertIsInstance(expected, list)
                        self.assertEqual(len(expected), result["row_count"])
                        for row in expected:
                            self.assertIsInstance(row, dict)
                            self.assertEqual(list(row), result["columns"])
                    else:
                        self.assertIn(kind, {"scalar_number", "scalar_rate"})
                        self.assertIn(type(expected), (int, float))
                        self.assertTrue(math.isfinite(expected))
                        self.assertEqual(len(result["columns"]), 1)
                        self.assertEqual(result["row_count"], 1)
                    score = score_v3_item(
                        turn,
                        {**result, "status": "answered", "sql": sql, "verification": {"status": "passed"}},
                        connector=self.connector,
                    )
                    self.assertEqual(score["stage_diagnostics"]["value_hit_rate"], 1.0, score)
                    self.assertTrue(score["process_compliant"], score)

    def test_reference_text_matches_non_sql_expectations(self):
        handbook = (CATALOG_DIR / "handbook.md").read_text(encoding="utf-8")
        for group in self.groups:
            for turn in group["turns"]:
                behavior = turn["expected_behavior"]
                if behavior == "answer":
                    continue
                with self.subTest(group_id=group["group_id"], turn_index=turn["turn_index"]):
                    kind, status = TEXT_EXPECTATIONS[behavior]
                    self.assertEqual(turn["expected_answer_type"], kind)
                    self.assertIsNone(turn["ground_truth_sql"])
                    self.assertIsNone(turn["expected_value"])
                    self.assertTrue(turn["expected_keywords"])
                    citations = turn.get("required_doc_ids", [])
                    if behavior == "doc_rag":
                        self.assertTrue(citations)
                        for doc_id in citations:
                            self.assertIn(f"\n## [{doc_id}] ", handbook)
                    score = score_v3_item(
                        turn,
                        {"status": status, "answer_text": turn["reference_answer"], "citations": citations},
                        connector=self.connector,
                    )
                    self.assertTrue(score["process_compliant"], score)


if __name__ == "__main__":
    unittest.main()
