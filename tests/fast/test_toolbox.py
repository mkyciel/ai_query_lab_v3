from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.catalog.store import CatalogStore
from src.db_connector import QueryContext, QueryTimeoutError, SQLiteConnector
from src.intake_router import dump_json
from src.toolbox import STAGE0_TOOLS, UnifiedToolbox, openai_tool_schemas
from tools import stage0_tool_experiment as experiment


class ToolboxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.connector = SQLiteConnector()
        cls.catalog = CatalogStore(db_connector=cls.connector)

    def setUp(self):
        self.toolbox = UnifiedToolbox(self.catalog, self.connector)

    def assert_budget(self, result, budget):
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False, allow_nan=False)), budget)

    def test_catalog_search_summaries_and_ranked_truncation(self):
        result = self.toolbox.search_catalog("放款本金", top_k=100)
        self.assertTrue(result["ok"])
        self.assertTrue(result["metrics"])
        self.assertTrue({"metric_id", "name", "default_time_field", "primary_tables",
                         "definition_summary"} <= result["metrics"][0].keys())
        self.assertLessEqual(len(result["tables"]), 8)
        self.assertLessEqual(len(result["fields"]), 12)
        self.assertLessEqual(len(result["metrics"]), 8)
        self.assert_budget(result, 4000)
        self.assertEqual(self.toolbox.search_catalog("本金", types=[])["metrics"], [])
        self.assertEqual(self.toolbox.search_catalog(" ")["error_code"], "INVALID_PARAM")

        entries = {
            "tables": [{"table": f"dataset_{index}", "description": "说明" * 200, "score": 100 - index}
                       for index in range(15)],
            "fields": [{"table": "dataset_0", "column": f"field_{index}", "description": "详情" * 200,
                        "score": 70 - index} for index in range(15)],
            "metrics": [{"metric_id": f"metric_{index}", "primary_tables": ["另一个数据集" * 30],
                         "business_definition": "定义" * 200, "score": 20 - index} for index in range(15)],
            "enums": [],
        }
        with patch.object(self.catalog, "search", return_value=entries):
            result = self.toolbox.search_catalog("查询", top_k=100)
        self.assertTrue(result["truncated"])
        self.assertTrue(result["tables"])
        self.assertEqual([item["table"] for item in result["tables"]],
                         [entry["table"] for entry in entries["tables"][:len(result["tables"])]])
        self.assertLessEqual(len(result["tables"]), 8)
        self.assertLess(len(result["metrics"]), 8)
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode("utf-8")), 4000)

    def test_table_detail_keeps_deprecated_and_hides_sensitive_fields(self):
        result = self.toolbox.get_table_detail("dwd_user_info")
        self.assertTrue(result["ok"])
        self.assertEqual(result["latest_data_date"], "2026-12-31")
        self.assertTrue(result["enum_mappings"])
        self.assertTrue(result["cleaning_rules"])
        self.assertTrue(result["deprecated_fields"])
        for column in ("phone_masked", "id_card_masked", "bank_card_masked", "email_masked"):
            self.assertNotIn(column, json.dumps(result, ensure_ascii=False))
        self.assert_budget(result, 5000)
        without_enums = self.toolbox.get_table_detail("dwd_user_info", False)
        self.assertNotIn("enum_mappings", without_enums)
        missing = self.toolbox.get_table_detail("dwd_user_inf")
        self.assertEqual(missing["error_code"], "TABLE_NOT_FOUND")
        self.assertIn("dwd_user_info", missing["candidates"])
        scoped = UnifiedToolbox(CatalogStore(scope="phase1"), self.connector, scope="all")
        self.assertEqual(len(scoped.catalog.get_scope_tables()), 20)

    def test_table_detail_keeps_all_active_fields_with_sparse_metadata(self):
        table_name = "dwd_repay_schedule"
        table = self.catalog.get_table(table_name)
        fields = {name: field for name, field in table["fields"].items() if field["status"] == "active"}
        result = self.toolbox.get_table_detail(table_name)
        self.assertGreater(len(fields), 20)
        self.assertFalse(result["truncated"])
        self.assertEqual([item["column"] for item in result["active_fields"]], list(fields))
        self.assertLessEqual(len(dump_json(result)), 5000)
        self.assertTrue(any(note.get("fields") for note in result["notes"]))
        for item in result["active_fields"]:
            field = fields[item["column"]]
            for key in ("is_technical_time", "time_grain", "aliases"):
                self.assertEqual(key in item, bool(field.get(key)), item["column"])
            description = field.get("description")
            self.assertEqual("description" in item, bool(description and description != field["business_name"]))

    def test_catalog_search_reserves_byte_budget_for_selection_guidance(self):
        table = "observations"
        policies = {
            "selection_notes": [f"{table}.value " + "应采用登记的统计口径。" * 20],
            "table_selection_policies": [
                {"preferred_tables": [table], "override_table": "summary", "guidance": "采用明细口径。" * 20},
            ],
        }
        entries = {
            "tables": [
                {"table": table, "score": 50, "notes": [
                    {"text": "表级提示"},
                    {"text": "字段级说明不进入检索摘要", "fields": ["value"]},
                ]},
                {"table": "summary", "score": 49, "notes": [{"text": "字段口径", "fields": ["value"]}]},
            ],
            "fields": [
                {"table": table, "column": f"value_{index}", "score": 40 - index, "description": "说明" * 60}
                for index in range(12)
            ],
            "metrics": [{"metric_id": "low_score", "primary_tables": [table], "score": 1}],
            "enums": [],
        }
        with patch.object(self.catalog, "search", return_value=entries), patch.dict(
            self.catalog._data, {"policies": policies},
        ):
            result = self.toolbox.search_catalog("观测", top_k=12)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["tables"][0]["notes"], "表级提示")
        self.assertNotIn("notes", result["tables"][1])
        self.assertEqual(result["selection_notes"], policies["selection_notes"])
        self.assertEqual(result["table_selection_policies"], policies["table_selection_policies"])
        self.assertEqual(result["metrics"], [])
        self.assertEqual(result["fields"][0]["column"], "value_0")
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode("utf-8")), 4000)

    def test_table_field_description_and_count_limits(self):
        table = {
            "table": "dataset", "fields": {
                f"f{index}": {"status": "active", "description": "长" * 180 if index == 0 else "短"}
                for index in range(52)
            },
        }
        with patch.object(self.catalog, "get_table", return_value=table), patch.object(
            self.catalog, "get_table_max_dates", return_value={},
        ):
            result = self.toolbox.get_table_detail("dataset")
        self.assertEqual(len(result["active_fields"]), 50)
        self.assertEqual(len(result["active_fields"][0]["description"]), 120)
        self.assertTrue(result["truncated"])
        self.assert_budget(result, 5000)

    def test_metric_detail_and_conflict_group(self):
        groups = self.catalog.metric_conflict_groups()
        self.assertTrue(groups)
        first_group_id, first_group = next(iter(groups.items()))
        metric = self.catalog.get_metric(first_group["metric_ids"][0])
        result = self.toolbox.get_metric_detail(metric["metric_id"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["metric"]["metric_id"], metric["metric_id"])
        self.assertEqual(result["conflict_group"]["id"], first_group_id)
        self.assertTrue(result["conflict_group"]["description"])
        self.assertTrue(result["conflict_group"]["shared_aliases"])
        self.assertIn("compiled_sql", result)
        self.assertNotIn("snapshot_config", result)
        self.assert_budget(result, 2500)
        with patch.object(self.catalog, "get_metric", return_value={**metric, "compiled_sql": "长" * 6000}):
            result = self.toolbox.get_metric_detail(metric["metric_id"])
        self.assertTrue(result["truncated"])
        self.assert_budget(result, 2500)
        self.assertEqual(self.toolbox.get_metric_detail("missing")["error_code"], "METRIC_NOT_FOUND")

    def test_lookup_values_and_sensitive_columns_without_sql(self):
        self.assertEqual(self.toolbox.lookup_field_values("dwd_user_info", "no_such_field")["error_code"],
                         "FIELD_NOT_FOUND")
        with patch.object(self.connector, "execute_readonly") as execute:
            blocked = self.toolbox.lookup_field_values("DWD_USER_INFO", "PHONE_MASKED")
            self.assertEqual(blocked["error_code"], "SENSITIVE_COLUMN_BLOCKED")
            execute.assert_not_called()
        result = self.toolbox.lookup_field_values("dwd_user_info", "gender", keyword="MALE", limit=1)
        self.assertTrue(result["ok"])
        self.assertTrue(result["enum_mappings"])
        self.assertTrue(result["cleaning_rules"])
        self.assertIn("male", result["distinct_values"][0]["value"].lower())
        self.assertGreater(result["total_distinct"], len(result["distinct_values"]))
        self.assertTrue(result["truncated"])
        sample = self.toolbox.lookup_field_values("dwd_user_info", "user_id", limit=100)
        self.assertEqual(len(sample["distinct_values"]), 20)
        self.assertGreater(sample["total_distinct"], 20)

    def test_context_restricts_sampling_metadata_and_sql(self):
        toolbox = UnifiedToolbox(self.catalog, self.connector, context=QueryContext(
            denied_columns=frozenset({"dwd_user_info.gender"}),
        ))
        result = toolbox.get_table_detail("dwd_user_info")
        self.assertNotIn("gender", {item["column"] for item in result["active_fields"]})
        self.assertNotIn("gender", result["enum_mappings"])
        self.assertEqual(toolbox.lookup_field_values("dwd_user_info", "gender")["error_code"],
                         "SENSITIVE_COLUMN_BLOCKED")
        self.assertEqual(toolbox.dry_run_sql("SELECT gender FROM dwd_user_info")["error_code"],
                         "SECURITY_BLOCKED")

    def test_join_paths_keep_cardinality_fanout_and_history_bounds(self):
        pair = ["dwd_credit_application", "dwd_user_risk_level_hist"]
        result = self.toolbox.find_join_paths(pair)
        path = result["paths"][0]
        self.assertTrue(path["steps"][0]["cardinality"])
        self.assertTrue(path["steps"][0]["join_columns"])
        self.assertTrue(path["fanout_warnings"])
        self.assertFalse(path["scd2_rules"][0]["valid_interval"]["to_inclusive"])
        self.assert_budget(result, 3000)
        self.assertEqual(self.toolbox.find_join_paths([pair[0], "missing"])["error_code"], "NO_REGISTERED_PATH")
        paths = [dict(path, steps=path["steps"] * hops) for hops in (4, 3, 2, 1)]
        with patch.object(self.catalog, "find_join_paths", return_value=paths):
            result = self.toolbox.find_join_paths(pair)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["paths"][0]["steps"]), 1)
        self.assertLessEqual(len(result["paths"]), 3)
        self.assert_budget(result, 3000)

    def test_time_and_policy(self):
        result = self.toolbox.resolve_time_expr("上个月")
        self.assertEqual((result["start"], result["end_exclusive"]), ("2026-12-01", "2027-01-01"))
        self.assertTrue(result["time_mode"])
        self.assert_budget(result, 500)
        self.assertEqual(self.toolbox.resolve_time_expr("上个月", "2024-03-01")["end_exclusive"], "2024-03-01")
        self.assertEqual(self.toolbox.resolve_time_expr("无法识别")["error_code"], "UNRECOGNIZED_TIME")
        self.assertEqual(self.toolbox.resolve_time_expr("上个月", "")["error_code"], "INVALID_PARAM")

        result = self.toolbox.search_policy_docs("授信审批")
        self.assertTrue(result["chunks"])
        self.assertTrue(result["chunks"][0]["doc_id"])
        self.assertEqual(self.toolbox.search_policy_docs(" ")["error_code"], "EMPTY_QUERY")
        chunks = [{"doc_id": str(index), "title": "说明", "score": 1, "content": "内" * 800}
                  for index in range(5)]
        with patch.object(self.catalog, "search_policy_docs", return_value=chunks):
            result = self.toolbox.search_policy_docs("规则", top_k=10)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["chunks"]), 4)
        self.assertTrue(all(len(chunk["content"]) <= 600 for chunk in result["chunks"]))
        self.assert_budget(result, 2600)

    def test_dry_run_limits_security_timeout_and_sqlite_errors(self):
        sql = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 30) SELECT x FROM n"
        result = self.toolbox.dry_run_sql(sql, max_rows=80)
        self.assertEqual(result["row_count"], 20)
        self.assertTrue(result["total_fetched_truncated"])
        self.assertEqual(result["columns"], ["x"])
        self.assertEqual(result["notice"], "仅表示 SQL 可执行，未经过交付前核对")
        result = self.toolbox.dry_run_sql("SELECT " + ", ".join(["printf('%0100d', 1)"] * 60))
        self.assertTrue(result["truncated"])
        self.assert_budget(result, 4000)
        self.assertLessEqual(len(self.toolbox.dry_run_sql("SELECT printf('%0100d', 1)")["rows"][0][0]), 80)
        for blocked in ("UPDATE dwd_user_info SET gender = 'x'", "SELECT phone_masked FROM dwd_user_info"):
            self.assertEqual(self.toolbox.dry_run_sql(blocked)["error_code"], "SECURITY_BLOCKED")
        syntax = self.toolbox.dry_run_sql("SELECT FROM")
        self.assertEqual(syntax["error_code"], "SQL_SYNTAX_ERROR")
        self.assertIn("syntax error", syntax["message"])
        execution = self.toolbox.dry_run_sql("SELECT missing_column FROM dwd_user_info")
        self.assertEqual(execution["error_code"], "SQL_EXECUTION_ERROR")
        self.assertIn("no such column", execution["message"])
        with patch.object(self.connector, "execute_readonly", side_effect=QueryTimeoutError("查询超时")):
            self.assertEqual(self.toolbox.dry_run_sql("SELECT 1")["error_code"], "SQL_TIMEOUT")

    def test_submit_answer_and_trace(self):
        sql = "SELECT 1 AS result"
        result = self.toolbox.submit_answer(sql, "计算说明", ["DOC-1"])
        self.assertEqual(result["rows"], [[1]])
        self.assertEqual(result["policy_citations"], ["DOC-1"])
        self.assertEqual(len(self.toolbox.tool_trace), 1)
        entry = self.toolbox.tool_trace[0]
        self.assertEqual(entry["tool_name"], "submit_answer")
        self.assertEqual(entry["arguments"]["sql"], sql)
        self.assertEqual(set(entry), {"tool_name", "arguments", "ok", "truncated",
                                      "elapsed_ms", "result_preview", "error_code"})
        callback = Mock(return_value={"ok": False, "message": "缺" * 3000})
        self.toolbox.verifier_callback = callback
        refused = self.toolbox.submit_answer(sql, policy_citations=["DOC-1"])
        self.assertEqual(refused["error_code"], "VERIFICATION_FAILED")
        self.assert_budget(refused, 1500)
        callback.assert_called_once_with(sql=sql, explanation="", policy_citations=["DOC-1"])
        callback.return_value = {"ok": True}
        self.assertTrue(self.toolbox.submit_answer(sql)["verification"]["ok"])

    def test_openai_schemas_and_format_validation(self):
        self.assertEqual(tuple(item["function"]["name"] for item in openai_tool_schemas()), STAGE0_TOOLS)
        schema = self.toolbox.openai_tool_schemas(["lookup_field_values"])[0]
        self.assertEqual(schema["type"], "function")
        self.assertEqual(schema["function"]["parameters"]["required"], ["table_name", "column_name"])
        cases = [
            ("dry_run_sql", '{"sql":"SELECT 1"}', True, True),
            ("resolve_time_expr", '{"expression":"上个月","as_of":null}', True, True),
            ("dry_run_sql", {"sql": "SELECT 1", "max_rows": 0}, True, False),
            ("get_table_detail", {"table_name": "unknown"}, True, False),
            ("no_such_tool", "{}", False, False),
            ("search_catalog", '{"query":', False, False),
            ("search_catalog", '{"query":"a","query":"b"}', False, False),
            ("search_catalog", {"query": "abc", "types": ["unknown"]}, False, False),
            ("search_catalog", {"query": "abc", "top_k": True}, False, False),
            ("find_join_paths", {"tables": [1, 2]}, False, False),
            ("dry_run_sql", {"sql": True}, False, False),
            ("dry_run_sql", {"other": 1}, False, False),
            ("dry_run_sql", "[]", False, False),
        ]
        for name, arguments, is_valid, works in cases:
            with self.subTest(name=name, arguments=arguments):
                result, valid = self.toolbox.execute_tool_call(name, arguments)
                self.assertEqual(valid, is_valid)
                self.assertEqual(result["ok"], works)
        self.assertEqual(len(self.toolbox.tool_trace), len(cases))


def _call(name, arguments, identifier):
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": arguments}}


class Stage0ExperimentTests(unittest.TestCase):
    question = {
        "id": "D01", "question": "上个月的示例值是多少？", "expected_status": "answered",
        "expected_answer_type": "scalar_number", "expected_value": 42, "tolerance": 0,
    }

    def test_multi_turn_native_tool_protocol_and_real_audit_capture(self):
        usage = {"prompt_tokens": 15, "completion_tokens": 10, "total_tokens": 25,
                 "completion_tokens_details": {"reasoning_tokens": 4}}
        first_call = _call("dry_run_sql", '{"sql":"SELECT 42"}', "call_1")
        invalid_call = _call("search_catalog", '{"query":', "call_2")

        def completion(messages, **kwargs):
            self.assertEqual(kwargs["thinking_mode"], "enabled")
            self.assertIn("[2026-12-01, 2027-01-01)", messages[0]["content"])
            self.assertNotIn("expected_value", json.dumps(messages))
            if len(messages) == 2:
                return {"content": "", "model": "示例模型", "reasoning_content": "工具轮次内容",
                        "tool_calls": [first_call, invalid_call], "usage": usage}
            self.assertEqual(messages[2]["reasoning_content"], "工具轮次内容")
            self.assertEqual(messages[2]["tool_calls"], [first_call, invalid_call])
            self.assertEqual([message["tool_call_id"] for message in messages[3:]], ["call_1", "call_2"])
            self.assertTrue(json.loads(messages[3]["content"])["ok"])
            self.assertFalse(json.loads(messages[4]["content"])["ok"])
            return {"content": "```sql\nSELECT 42 AS final_result\n```", "model": "示例模型",
                    "tool_calls": [], "usage": usage}

        with patch("src.llm_audit.request_chat_completion", side_effect=completion), patch(
            "src.llm_audit._write_log",
        ) as disk_log:
            result = experiment.run_stage0_question(self.question, model="deepseek-flash", thinking_mode="enabled")
            disk_log.assert_not_called()
        self.assertTrue(result["numeric_passed"])
        self.assertEqual(result["sql"], "SELECT 42 AS final_result")
        self.assertEqual(result["last_runnable_sql"], "SELECT 42")
        self.assertEqual((result["tool_calls_total"], result["tool_calls_valid"]), (2, 1))
        self.assertEqual(result["llm_call_count"], 2)
        self.assertEqual([result[key] for key in experiment._TOKEN_KEYS], [30, 20, 8, 50])
        self.assertTrue(all("elapsed_ms" in call for call in result["llm_calls"]))
        self.assertEqual([item["ok"] for item in result["tool_trace"]], [True, False])
        self.assertNotIn("工具轮次内容", json.dumps(result, ensure_ascii=False))

    def test_runnable_fallback_when_round_limit_or_final_execution_fails(self):
        first = {"tool_calls": [_call("dry_run_sql", '{"sql":"SELECT 42"}', "call_1")]}
        for max_steps, responses, code in (
            (1, [first], "step_limit"),
            (2, [first, {"content": "没有 SQL"}], "missing_sql"),
            (2, [first, {"content": "SELECT no_such_column"}], "sql_execution_error"),
        ):
            with self.subTest(code=code):
                result = experiment.run_stage0_question(
                    self.question, model="deepseek-flash", thinking_mode="disabled",
                    max_steps=max_steps, llm_caller=Mock(side_effect=responses),
                )
                self.assertTrue(result["numeric_passed"])
                self.assertTrue(result["used_runnable_fallback"])
                self.assertEqual(result["execution_failure_code"], code)
                self.assertEqual(result["sql"], "SELECT 42")

    def test_only_advertised_tools_count_as_valid(self):
        caller = Mock(side_effect=[
            {"tool_calls": [_call("submit_answer", '{"sql":"SELECT 0"}', "call_1")]},
            {"content": "SELECT 42"},
        ])
        result = experiment.run_stage0_question(
            self.question, model="deepseek-flash", thinking_mode="disabled", llm_caller=caller,
        )
        self.assertTrue(result["numeric_passed"])
        self.assertEqual((result["tool_calls_total"], result["tool_calls_valid"]), (1, 0))

    def test_run_cli_selects_public_questions_in_each_round(self):
        def run(question, toolbox, **options):
            self.assertEqual(toolbox.as_of, "2027-01-15")
            self.assertEqual(options["thinking_mode"], "disabled")
            self.assertEqual(question["split"], "dev")
            return {"question_id": question["id"], "latency_ms": 100, "numeric_passed": True}

        with tempfile.TemporaryDirectory() as directory, patch.object(experiment, "_run_question", side_effect=run):
            path = Path(directory, "run.json")
            self.assertEqual(experiment.main(["--limit", "2", "--runs", "2", "--concurrency", "2",
                                              "--out", str(path)]), 0)
            report = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(report["question_ids"], ["D01", "D03"])
        self.assertEqual([(item["run"], item["question_id"]) for item in report["records"]],
                         [(1, "D01"), (1, "D03"), (2, "D01"), (2, "D03")])

    def test_report_gate_and_compare_cli(self):
        baseline = json.loads(experiment._BASELINE_PATH.read_text(encoding="utf-8"))
        records = [
            {"question_id": identifier, "run": run, "numeric_signature": [42], "numeric_passed": True,
             "status": "answered", "expected_behavior": "answer", "latency_ms": 1000,
             "tool_calls_total": 1, "tool_calls_valid": 1, "llm_call_count": 2,
             "prompt_tokens": 50, "completion_tokens": 20, "reasoning_tokens": 3, "total_tokens": 70}
            for run in range(1, 4) for identifier in experiment.STAGE0_IDS
        ]
        report = experiment.summarize_report(records, model="deepseek-flash", date=baseline["date"])
        self.assertEqual(report["numeric_accuracy"], 1)
        self.assertEqual(report["consistent_numeric_rate"], 1)
        self.assertEqual(report["tool_format_success_rate"], 1)
        self.assertEqual(report["prompt_tokens"], 3000)
        self.assertAlmostEqual(report["estimated_cost_usd"], .00234)
        passing = experiment.build_compare_report([report], baseline)
        self.assertIn("总体判定：过关", passing)
        for changed in ({"within_30s_rate": 0.89}, {"tool_format_success_rate": 0.97},
                        {"numeric_accuracy": 0.99}, {"date": "2000-01-01"}, {"records": records[:-1]}):
            with self.subTest(changed=tuple(changed)):
                markdown = experiment.build_compare_report([{**report, **changed}], baseline)
                self.assertIn("总体判定：未过关", markdown)
        with tempfile.TemporaryDirectory() as directory:
            source, target = Path(directory, "run.json"), Path(directory, "compare.md")
            source.write_text(json.dumps(report), encoding="utf-8")
            self.assertEqual(experiment.main(["--compare-report", str(source), "--out", str(target)]), 0)
            self.assertEqual(target.read_text(encoding="utf-8"), passing)


if __name__ == "__main__":
    unittest.main()
