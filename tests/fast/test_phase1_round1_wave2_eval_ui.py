"""阶段 1 第二批整改的评测、目录与工作台验收。"""

import errno
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import unittest
from contextlib import closing, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

import app
import distractor_eval
import model_config
from catalog.editor import CatalogEditor
from catalog.store import CatalogStore
from db_connector import SQLiteConnector
from intake_router import _candidate_digest, _field_match, _fields, _group_field_match, _map_dimensions
from project_paths import CATALOG_DIR, DB_PATH, DEFAULT_AS_OF, WEB_DIR
from tools import clean_short_aliases, run_phase1_eval


_JSC = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _digest(path):
    return hashlib.sha256(path.read_bytes()).digest()


def _question(identifier="样题一", text="质量检测明细", expected=1):
    return {
        "id": identifier, "question": text, "ground_truth_sql": "SELECT COUNT(*) FROM qa_source",
        "expected_answer_type": "scalar_number", "expected_value": expected, "tolerance": 0,
    }


def _decoys(fields=None):
    return {"qa_decoy": {
        "name": "质量检测明细", "description": "", "search_aliases": [],
        "fields": {"probe": {"type": "TEXT"}} if fields is None else fields,
    }}


class PublicReportTests(unittest.TestCase):
    def test_public_attempt_details_markdown_and_blind_gate(self):
        q = _question()
        step = {"seq": 1, "node_id": "ask", "input_summary": "示例提问", "detail_ref": "1"}
        result = {
            "status": "unverified_fallback", "route": "tool_loop", "route_reason": "需要补充核对",
            "sql": q["ground_truth_sql"], "rows": [[1]], "checklist": {"metrics": []},
            "unverified_reason": "核对未通过", "query_conditions_summary": "本次查询条件：时间不限",
            "chosen_caliber_notice": "已采用指定口径。",
            "flow_trace": {"trace_id": "public-trace", "steps": [{**step, "details": {"raw_input": object()}}]},
            "flow_step_details": {"1": {"raw_input": object()}},
            "verification": {
                "level": "failed", "passed": False, "is_fallback": True, "notes": ["附带说明"],
                "extra": object(), "issues": [
                    {"rule_id": "V3", "severity": "failed", "message_for_user": "时间不符",
                     "message_for_model": "请核对时间", "extra": object()},
                    {"rule_id": "V3", "severity": "failed"}, {"rule_id": "V6", "severity": "note"},
                ],
            },
            "tool_trace": [
                {"ok": True, "error_code": None}, {"ok": False, "error_code": "INVALID_PARAM"},
                {"ok": False, "error_code": "SQL_EXECUTION_ERROR"},
            ],
        }
        with patch.object(run_phase1_eval, "select_questions", return_value=[q]), patch.object(
            run_phase1_eval, "_current_catalog_revision", return_value="rev_0000_init",
        ):
            report = run_phase1_eval.run_phase1_eval(runs=1, query_runner=lambda *args, **kw: result)
        row = json.loads(json.dumps(report, ensure_ascii=False))["records"][0]
        self.assertEqual(row["flow_trace"], {"trace_id": "public-trace", "steps": [step]})
        self.assertNotIn("flow_step_details", row)
        for key in ("sql", "checklist", "route_reason", "unverified_reason",
                    "query_conditions_summary", "chosen_caliber_notice"):
            self.assertEqual(row[key], result[key])
        self.assertEqual(row["verification"]["status"], "failed")
        self.assertEqual(row["verification"]["notes"], ["附带说明"])
        self.assertEqual(row["verification"]["issues"][0]["message_for_model"], "请核对时间")
        self.assertNotIn("extra", row["verification"])
        self.assertEqual(report["failed_rule_counts"], dict.fromkeys(
            ("V1", "V2", "V3", "V4", "V5", "V6", "V7"), 0,
        ) | {"V3": 2})
        self.assertEqual((report["tool_calls_total"], report["tool_calls_valid"]), (3, 2))
        markdown = run_phase1_eval.render_markdown(report)
        for label in ("66.67%", "核对退回规则分布", "| V3 | 2 |", "未通过或未核实题目", q["id"], "工具循环", "未核实"):
            self.assertIn(label, markdown)
        report["tool_calls_total"] = 0
        self.assertIn("无工具调用", run_phase1_eval.render_markdown(report))
        self.assertEqual(run_phase1_eval._tool_counts({
            **result, "tool_calls_total": 4, "tool_calls_valid": 1,
        }), {"tool_calls_total": 4, "tool_calls_valid": 1})
        with patch.object(run_phase1_eval, "PUBLIC_BENCHMARK", Path("external_example.json")):
            with self.assertRaisesRegex(ValueError, "仅接受"):
                run_phase1_eval.run_phase1_eval()

    def test_markdown_separates_failed_attempts_from_successful_structure_review(self):
        passed = {
            "question_id": "结构差异题", "run": 1, "is_sql": True, "numeric_passed": True,
            "process_compliant": True, "condition_review": True, "stage_diagnostics": {},
        }
        failures = {
            "数值失败题": {"numeric_passed": False},
            "流程未核实题": {"process_compliant": False},
            "条件丢失题": {"condition_loss": True},
            "核对误拦题": {"is_false_block": True},
        }
        metadata = {"catalog_revision": "rev_0000_init", "scope": "phase1"}
        failing_rows = [{**passed, "question_id": identifier, **fields} for identifier, fields in failures.items()]
        report = run_phase1_eval.summarize_report(
            [passed, {**passed, "run": 2}, *failing_rows], runs=2, metadata=metadata,
        )
        markdown = run_phase1_eval.render_markdown(report)
        heading = "## 数值与流程均通过，仅 SQL 结构与参考有差异（待复核）"
        failed_section, review_section = markdown.split("## 未通过或未核实题目\n", 1)[1].split(heading, 1)
        for identifier in failures:
            self.assertIn(f"| {identifier} |", failed_section)
            self.assertNotIn(identifier, review_section)
        self.assertNotIn(passed["question_id"], failed_section)
        self.assertEqual(review_section.count("| 结构差异题 |"), 1)
        self.assertIn("| 结构差异题 | 2 |", review_section)
        self.assertEqual(report["condition_review_count"], 6)

        clean_report = run_phase1_eval.summarize_report(
            [{**passed, "condition_review": False}], runs=1, metadata=metadata,
        )
        for empty_section in ("## 未通过或未核实题目", heading):
            self.assertIn(f"{empty_section}\n\n无\n", run_phase1_eval.render_markdown(clean_report))

    def test_cli_accepts_numeric_and_both_json_baseline_shapes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            nested, flat = root / "nested.json", root / "flat.json"
            qid = _question()["id"]
            today = date.today().isoformat()
            _write(nested, {"sql_metrics": {"numeric_accuracy": 0.875}, "numeric_accuracy": 1,
                            "date": today + " 13:38:15", "as_of": DEFAULT_AS_OF, "sql_question_ids": [qid]})
            _write(flat, {"numeric_accuracy": 0.9, "metadata": {"report_date": today, "as_of": DEFAULT_AS_OF},
                          "records": [{"is_sql": True, "id": qid}, {"is_sql": False, "id": "澄清题"}]})
            for value, accuracy, source in (("0.9667", 0.9667, "手动输入"),
                                             (str(nested), 0.875, str(nested)),
                                             (str(flat), 0.9, str(flat))):
                out = root / "report.json"
                with self.subTest(value=value), patch.object(
                    run_phase1_eval, "select_questions", return_value=[_question()],
                ), patch.object(run_phase1_eval, "EVAL_RUNS_DIR", root), patch.object(
                    run_phase1_eval, "load_config", return_value={"model": "示例模型"},
                ), patch.object(run_phase1_eval, "_current_catalog_revision", return_value="rev_0000_init"), patch.object(
                    run_phase1_eval, "_load_query_runner", return_value=lambda *args, **kw: {"status": "error"},
                ), redirect_stdout(io.StringIO()):
                    run_phase1_eval.main(["--runs", "1", "--v2-baseline", value, "--out", str(out)])
                report = json.loads(out.read_text(encoding="utf-8"))
                metadata = report["metadata"]
                self.assertEqual(metadata["same_day_v2_baseline"], accuracy)
                self.assertEqual(metadata["v2_baseline_source"], source)
                self.assertEqual(report["sql_question_ids"], [qid])
                self.assertEqual(report["model"], "示例模型")

    def test_baseline_rejects_unapproved_paths_before_reading(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            runs = root / "runs"
            runs.mkdir()
            outside = root / "outside.json"
            allowed = runs / "allowed.json"
            restricted = runs / "external_fixture.json"
            for path in (outside, allowed, restricted):
                _write(path, {})
            link = runs / "linked.json"
            link.symlink_to(allowed)
            directory_link = runs / "linked_dir"
            directory_link.symlink_to(root, target_is_directory=True)
            with patch.object(run_phase1_eval, "EVAL_RUNS_DIR", runs), patch.object(Path, "read_text") as read:
                for path in (outside, runs / ".." / outside.name, link, directory_link / outside.name, restricted):
                    with self.subTest(path=path), self.assertRaises(ValueError):
                        run_phase1_eval._load_v2_baseline(
                            path, sql_question_ids={"样题一"}, as_of=DEFAULT_AS_OF,
                            report_date=date.today().isoformat(),
                        )
                read.assert_not_called()

    def test_v2_baseline_requires_exact_cohort_observation_day_and_current_date(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / "baseline.json"
            today = date.today()
            valid = {
                "numeric_accuracy": 0.9, "sql_question_ids": ["样题一"], "date": today.isoformat(),
                "metadata": {"as_of": DEFAULT_AS_OF},
            }
            cases = (
                ({"sql_question_ids": ["另一道 SQL 题"]}, "SQL 题号"),
                ({"sql_question_ids": None}, "SQL 题号"),
                ({"records": [{"is_sql": True, "question_id": "不同题"}]}, "SQL 题号"),
                ({"metadata": {}}, "缺少观测日"),
                ({"metadata": {"as_of": None}}, "缺少观测日"),
                ({"metadata": {"as_of": "2000-01-01"}}, "观测日"),
                ({"as_of": "2000-01-01"}, "观测日"),
                ({"date": (today - timedelta(days=1)).isoformat()}, "报告日期"),
                ({"date": None}, "报告日期"),
                ({"date": "无效日期"}, "报告日期"),
                ({"numeric_accuracy": True}, "正确率"),
            )
            with patch.object(run_phase1_eval, "EVAL_RUNS_DIR", root):
                for changes, message in cases:
                    _write(path, {**valid, **changes})
                    with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                        run_phase1_eval._load_v2_baseline(
                            path, sql_question_ids={"样题一"}, as_of=DEFAULT_AS_OF, report_date=today.isoformat(),
                        )
                _write(path, {**valid, "sql_question_ids": ["样题一", "样题二"]})
                with patch.object(run_phase1_eval, "select_questions", return_value=[
                    _question(), _question("样题二"),
                ]), patch.object(run_phase1_eval, "_load_query_runner") as runner:
                    with self.assertRaisesRegex(ValueError, "SQL 题号"):
                        run_phase1_eval.run_phase1_eval(limit=1, v2_baseline=path)
                    runner.assert_not_called()

    def test_saved_v2_baseline_declares_actual_public_benchmark_parameters(self):
        benchmark = json.loads(run_phase1_eval.PUBLIC_BENCHMARK.read_text(encoding="utf-8"))
        path = run_phase1_eval.EVAL_RUNS_DIR / "phase1_v2_baseline_39q.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(report["as_of"], benchmark["as_of"])
        self.assertEqual(report["benchmark_version"], benchmark["version"])


class TemporaryCatalogTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.catalog = self.root / "catalog"
        self.catalog.mkdir()
        self.db = self.root / "original.db"
        names = {
            "probe": ("当前设备的运行状态记录", ["状态", "日期"], "auto_extracted"),
            "protected_alias": ("固定展示名称", ["时间"], "manual"),
            "owner_alias": ("对照字段说明", ["设备运行状态"], "manual"),
            "long_alias": ("截至观测日的设备编号", ["截至观测日的设备编号"], "auto_direct"),
        }
        fields = {column: {
            "type": "TEXT", "nullable": True, "primary_key": 0, "default": None,
            "table": "qa_source", "column": column,
            "business_name": label, "short_aliases": aliases, "name_source": source,
            "semantic_role": "dimension", "review_status": "approved", "status": "active",
        } for column, (label, aliases, source) in names.items()}
        entities = {"tables": {"qa_source": {
            "table": "qa_source", "name": "质量检测", "description": "", "fields": fields,
        }}, "scopes": {"all": ["qa_source"], "phase1": ["qa_source"]}}
        _write(self.catalog / "entities.json", entities)
        _write(self.catalog / "metrics.json", {"metrics": []})
        _write(self.catalog / "relations.json", {"relations": []})
        _write(self.catalog / "enums_and_cleaning.json", {"enums": {}, "cleaning_rules": []})
        _write(self.catalog / "policies_and_rules.json", {})
        (self.catalog / "handbook.md").write_text("", encoding="utf-8")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE qa_source (probe TEXT, protected_alias TEXT, owner_alias TEXT, long_alias TEXT)")
            db.execute("INSERT INTO qa_source (probe) VALUES ('示例')")
        self.editor = CatalogEditor(self.catalog, SQLiteConnector(self.db))

    def _governance_catalog(self):
        peers = [f"qa_peer_{index}" for index in range(6)]
        names = ["qa_isolated", *peers, "qa_primary"]
        aliases = {"qa_isolated": ["特别观察标记", "独立探针"], peers[2]: ["远端观察标记"],
                   peers[3]: ["远端观察标记明细"]}
        tables = {
            name: {"name": "质量记录", "search_aliases": ["独立质量记录"] if name == "qa_isolated" else [],
                   "fields": {"marker": {
                       "type": "TEXT", "nullable": True, "primary_key": 0, "default": None,
                       "business_name": "样本的观察标记" if name == peers[0] else "设备的观察标记",
                       "short_aliases": ["观察标记", *aliases.get(name, ())], "semantic_role": "dimension",
                   }}}
            for name in names
        }
        _write(self.catalog / "entities.json", {"tables": tables, "scopes": {"all": names}})
        links = zip(peers, ["qa_primary", peers[0], peers[1], peers[2], peers[0], peers[0]])
        _write(self.catalog / "relations.json", {"relations": [
            {"relation_id": child, "from_table": child, "to_table": parent,
             "join_columns": [{"from_column": "marker", "to_column": "marker"}]}
            for child, parent in links
        ]})
        _write(self.catalog / "metrics.json", {"metrics": [
            {"metric_id": "qa_count", "name": "质检计数", "primary_tables": ["qa_primary"]},
        ]})
        _write(self.catalog / "enums_and_cleaning.json", {"enums": {
            f"{name}.marker": {"ready": {"label": "就绪", "aliases": []}} for name in names
        }, "cleaning_rules": []})
        db_path = self.root / "governance.db"
        with closing(sqlite3.connect(db_path)) as db, db:
            for name in names:
                db.execute(f"CREATE TABLE {name} (marker TEXT)")
                db.execute(f"INSERT INTO {name} VALUES ('ready')")
        return CatalogStore(self.catalog, db_connector=SQLiteConnector(db_path))

    def test_dimension_ties_prefer_metric_table_and_keep_explicit_qualification(self):
        catalog = self._governance_catalog()
        fields = _fields(catalog.list_tables())
        primary, hint = "qa_primary.marker", "qa_peer_0.marker"
        candidates = [field for field in fields if field["table"] in {"qa_primary", "qa_peer_0"}]
        for match in (_group_field_match, _field_match):
            with self.subTest(matcher=match.__name__):
                for raw, expected in (("观察标记", "qa_primary"), ("样本的观察标记", "qa_peer_0")):
                    field, _ = match(raw, hint, candidates, catalog, {primary})
                    self.assertEqual(field["table"], expected)

    def test_dimensions_prefer_three_hop_metric_domain(self):
        catalog = self._governance_catalog()
        fields = _fields(catalog.list_tables())
        metric = catalog.get_metric("qa_count")
        for raw, expected in (("特别观察标记", "qa_primary.marker"), ("远端观察标记明细", "qa_peer_2.marker")):
            with self.subTest(raw=raw):
                checklist = {
                    "metrics": [{"metric_id": "qa_count"}], "exists_conditions": [],
                    "group_by": [{"raw_text": raw, "field": "qa_isolated.marker"}],
                    "filters": [{"raw_text": raw, "field": "qa_isolated.marker", "operator": "is_not_null"}],
                }
                _map_dimensions(checklist, catalog, fields, metric, raw)
                self.assertEqual(checklist["group_by"][0]["field"], expected)
                self.assertEqual(checklist["filters"][0]["field"], expected)

    def test_dimensions_do_not_bind_isolated_exact_alias_for_a_standard_metric(self):
        catalog = self._governance_catalog()
        fields = _fields(catalog.list_tables())
        metric = catalog.get_metric("qa_count")
        alias, hint = "独立探针", "qa_isolated.marker"

        def match_dimensions(metric, metrics):
            checklist = {
                "metrics": metrics, "exists_conditions": [],
                "group_by": [{"raw_text": alias, "field": hint}],
                "filters": [{"raw_text": alias, "field": hint, "operator": "is_not_null"}],
            }
            _map_dimensions(checklist, catalog, fields, metric, alias)
            return [checklist[section][0] for section in ("group_by", "filters")]

        metrics = [{"metric_id": "qa_count"}]
        for item in match_dimensions(metric, metrics):
            self.assertIsNone(item["field"])
            self.assertEqual(item["match"], "unmapped")
        for item in match_dimensions(None, []):
            self.assertEqual(item["field"], hint)
        _write(self.catalog / "relations.json", {"relations": []})
        catalog.reload_if_changed()
        for item in match_dimensions(metric, metrics):
            self.assertEqual(item["field"], hint)

    def test_digest_keeps_metric_table_and_field_at_equal_lexical_scores(self):
        catalog = self._governance_catalog()
        question = "质检计数，按观察标记分组，查看质量记录"
        found = catalog.search(question, top_k=10)
        digest = _candidate_digest(question, catalog, None, {})
        for section in ("tables", "fields"):
            with self.subTest(section=section):
                self.assertNotIn("qa_primary", [row["table"] for row in found[section][:5]])
                self.assertIn("qa_primary", [row["table"] for row in digest[section]])
                self.assertLessEqual(len(digest[section]), 5)

    def test_search_governance_breaks_ties_without_changing_lexical_priority(self):
        catalog = self._governance_catalog()
        for kind, tie, stronger in (("table", "质量记录", "独立质量记录"),
                                    ("field", "观察标记", "特别观察标记")):
            with self.subTest(kind=kind):
                rows = catalog.search(tie, types=(kind,), top_k=10)[kind + "s"]
                self.assertEqual(rows[-1]["table"], "qa_isolated")
                self.assertEqual(rows[0]["score"], rows[-1]["score"])
                self.assertIn("qa_primary", {row["table"] for row in rows[:-1]})
                rows = catalog.search(stronger, types=(kind,), top_k=10)[kind + "s"]
                self.assertEqual(rows[0]["table"], "qa_isolated")
                self.assertGreater(rows[0]["score"], rows[1]["score"])

    def test_top1_diagnosis_tracks_table_channel_even_with_recall(self):
        result = distractor_eval.evaluate_table_retrieval_robustness(
            [_question()], distractor_tables=_decoys(), catalog_dir=self.catalog,
        )
        self.assertEqual(result["distractor_table_recall"], 1)
        self.assertEqual(result["table_only_top1_distractor_count"], 1)
        self.assertEqual(result["table_only_top1_distractor_rate"], 1)
        self.assertEqual(set(result["by_search_channel"]), {"table", "field", "metric"})

    def test_minimal_distractor_runs_real_direct_and_tool_loop(self):
        metric = "质量记录数"
        _write(self.catalog / "policies_and_rules.json", {"guardrail_rules": {"security_rules": [
            {"id": "qa_forecast", "kind": "forecast", "semantic_action": "out_of_scope_forecast"},
        ]}})
        _write(self.catalog / "metrics.json", {"metrics": [{
            "metric_id": "qa_record_count", "name": metric, "metric_type": "atomic",
            "source_table": "qa_source", "primary_tables": ["qa_source"], "aggregation": "COUNT",
            "measure_expr": "*",
        }]})
        direct = _question("直算", f"{metric}是多少？")
        loop = _question("工具循环", f"{metric}，只返回一行。")
        sql = loop["ground_truth_sql"] + " ORDER BY COUNT(*) LIMIT 1"
        tool_runs = []

        def call(name, **arguments):
            return {"id": name, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments, ensure_ascii=False),
            }}

        def llm_caller(stage, question, messages, **options):
            if stage == "入口判定":
                checklist = {"intent": "data_query", "metrics": [
                    {"id": "m1", "raw_text": metric, "metric_id": "qa_record_count", "match": "exact"},
                ]}
                if question == loop["question"]:
                    checklist["sort_limit"] = {"raw_text": "只返回一行", "limit": 1}
                return {"content": json.dumps(checklist, ensure_ascii=False)}
            self.assertEqual((stage, question), ("工具循环", loop["question"]))
            results = {item["tool_call_id"]: json.loads(item["content"])
                       for item in messages if item["role"] == "tool"}
            if not results:
                return {"tool_calls": [call("search_catalog", query="qa_decoy", types=["table", "field"])]}
            found = any(row["table"] == "qa_decoy" for row in results["search_catalog"]["tables"])
            if found and "get_table_detail" not in results:
                return {"tool_calls": [
                    call("get_table_detail", table_name="qa_decoy"),
                    call("lookup_field_values", table_name="qa_decoy", column_name="probe"),
                    call("find_join_paths", tables=["qa_source", "qa_decoy"]),
                ]}
            if "dry_run_sql" not in results:
                return {"tool_calls": [call("dry_run_sql", sql=sql)]}
            tool_runs.append(results)
            return {"tool_calls": [call("submit_answer", sql=sql)]}

        distractors = _decoys()
        distractors.update({f"qa_extra_{index:02d}": distractors["qa_decoy"] for index in range(39)})
        with patch.object(app.pipeline, "call_llm_audited", llm_caller):
            result = distractor_eval.evaluate_distractor_end_to_end(
                [direct, loop], db_path=self.db, catalog_dir=self.catalog, distractor_tables=distractors,
                concurrency=1,
            )
        self.assertEqual(result["baseline_accuracy"], 1.0, result)
        self.assertEqual(result["distractor_accuracy"], 1.0, result)
        self.assertEqual(result["error_count"], 0)
        self.assertEqual(result["verified_distractor_used_count"], 0)
        self.assertIs(result["passed"], True)
        self.assertTrue(all(row["verification_badge"] == "已核实" for row in result["per_question_summary"]))
        baseline_tools, decoy_tools = tool_runs
        self.assertTrue(baseline_tools["dry_run_sql"]["ok"])
        self.assertTrue(decoy_tools["dry_run_sql"]["ok"])
        self.assertTrue(any(row["table"] == "qa_decoy" and row["column"] == "probe"
                            for row in decoy_tools["search_catalog"]["fields"]))
        self.assertEqual(decoy_tools["get_table_detail"]["active_fields"][0]["column"], "probe")
        self.assertEqual(decoy_tools["lookup_field_values"]["distinct_values"], [])
        self.assertEqual(decoy_tools["find_join_paths"]["error_code"], "NO_REGISTERED_PATH")

    def test_distractor_metadata_defaults_and_optional_properties(self):
        expected_field = {
            "column": "probe", "table": "qa_decoy", "status": "active", "exposed": True, "sensitive": False,
            "business_name": "probe", "description": "", "short_aliases": [], "time_aliases": [],
        }
        raw = {"qa_decoy": {"name": "示例目录", "description": "", "fields": {"probe": {}}}}
        direct_catalog = CatalogStore(self.catalog, scope="phase1", distractor_tables=raw)
        for table in (distractor_eval._validate_tables(raw)["qa_decoy"], direct_catalog.get_table("qa_decoy")):
            self.assertEqual(table["table"], "qa_decoy")
            self.assertEqual(table["primary_key"], [])
            self.assertIsNone(table["default_time_field"])
            self.assertEqual(table["source_aliases"], [])
            self.assertEqual(table["search_aliases"], [])
            self.assertEqual(table["fields"]["probe"], expected_field)
        self.assertEqual(raw["qa_decoy"]["fields"]["probe"], {})
        self.assertEqual(direct_catalog.get_field("qa_decoy", "probe"), expected_field)

        optional = {"column": "probe", "table": "qa_decoy", "semantic_role": "time",
                    "time_role": "business", "time_grain": "date", "type": "DATE"}
        uploaded = _decoys({"probe": optional})
        uploaded["qa_decoy"].update(primary_key=["probe"], default_time_field="probe")
        validated = distractor_eval._validate_tables(uploaded)["qa_decoy"]
        self.assertEqual(validated["fields"]["probe"], {**expected_field, **optional})
        self.assertEqual(validated["primary_key"], ["probe"])
        self.assertEqual(validated["default_time_field"], "probe")
        with self.assertRaisesRegex(ValueError, "与目录标识不一致"):
            distractor_eval._validate_tables(_decoys({"probe": {**optional, "column": "wrong_name"}}))

    def test_distractor_accepts_legacy_metadata_and_normalizes_references(self):
        for primary, default_time, expected_primary, expected_time in (
            (None, "", [], None),
            ("probe", "probe", ["probe"], "probe"),
            ("missing_column", "missing_column", [], None),
            (["missing_column", "probe"], None, ["probe"], None),
        ):
            with self.subTest(primary=primary, default_time=default_time):
                uploaded = _decoys({"probe": dict.fromkeys(("column", "table", "exposed", "sensitive", "nullable"))})
                uploaded["qa_decoy"].update(table=None, primary_key=primary, default_time_field=default_time)
                normalized = distractor_eval._validate_tables(uploaded)["qa_decoy"]
                field = normalized["fields"]["probe"]
                self.assertEqual(normalized["primary_key"], expected_primary)
                self.assertEqual(normalized["default_time_field"], expected_time)
                self.assertEqual((normalized["table"], field["table"], field["column"]), ("qa_decoy", "qa_decoy", "probe"))
                self.assertIs(field["exposed"], True)
                self.assertIs(field["sensitive"], False)
                self.assertNotIn("nullable", field)
        for key, value in (("primary_key", 1), ("primary_key", ["probe", None]), ("default_time_field", 1)):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                uploaded = _decoys()
                uploaded["qa_decoy"][key] = value
                distractor_eval._validate_tables(uploaded)
        for key in ("exposed", "sensitive", "nullable"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "必须为布尔值"):
                distractor_eval._validate_tables(_decoys({"probe": {key: 1}}))

    def test_catalog_replaces_null_defaults_and_preserves_explicit_false(self):
        field = dict.fromkeys((
            "column", "table", "status", "business_name", "description",
            "exposed", "sensitive", "short_aliases", "time_aliases",
        ))
        raw = _decoys({"probe": field, "other": {"exposed": False, "business_name": ""}})
        raw["qa_decoy"].update(table=None, primary_key=None, source_aliases=None, search_aliases=None)
        expected_field = {
            "column": "probe", "table": "qa_decoy", "status": "active", "business_name": "probe",
            "description": "", "exposed": True, "sensitive": False, "short_aliases": [], "time_aliases": [],
        }
        direct_catalog = CatalogStore(self.catalog, scope="phase1", distractor_tables=raw)
        for table in (direct_catalog.get_table("qa_decoy"), distractor_eval._validate_tables(raw)["qa_decoy"]):
            self.assertEqual(table["fields"]["probe"], expected_field)
            self.assertEqual(table["table"], "qa_decoy")
            for key in ("primary_key", "source_aliases", "search_aliases"):
                self.assertEqual(table[key], [])
            self.assertIs(table["fields"]["other"]["exposed"], False)
            self.assertEqual(table["fields"]["other"]["business_name"], "")

    def test_distractor_runtime_error_is_counted_without_exposing_exception_text(self):
        failed = _question("失败", "模拟异常")
        passed = _question("通过")

        def runner(text, **options):
            if text == failed["question"]:
                raise KeyError("受保护的异常参数")
            return {"status": "answered", "sql": passed["ground_truth_sql"]}

        result = distractor_eval.evaluate_distractor_end_to_end(
            [failed, passed], db_path=self.db, catalog_dir=self.catalog, distractor_tables=_decoys(),
            query_runner=runner, baseline_accuracy=0.55,
        )
        self.assertEqual(result["error_count"], 1)
        self.assertEqual(result["accuracy_drop_pp"], 5.0)
        self.assertEqual(result["verified_distractor_used_count"], 0)
        self.assertIs(result["passed"], False)
        error_row, normal_row = result["per_question_summary"]
        self.assertEqual(error_row["status"], "error")
        self.assertEqual(error_row["error_message"], "查询执行异常（KeyError）")
        self.assertIsNone(normal_row["error_message"])
        self.assertNotIn("受保护的异常参数", json.dumps(result, ensure_ascii=False))

    def test_end_to_end_empty_tables_execution_scoring_and_cleanup(self):
        fields = {
            "probe": {"type": "DECIMAL(18,2)"}, "label": {"type": "DATE"},
            "unsafe_type": {"type": "TEXT); DROP TABLE qa_source; --"},
            "units": {"type": "INTEGER"}, "ratio": {"type": "REAL"}, "contents": {"type": "BLOB"},
        }
        distractors = _decoys(fields)
        validated = distractor_eval._validate_tables(distractors)["qa_decoy"]["fields"]
        self.assertEqual({column: {"type": field["type"]} for column, field in validated.items()}, fields)
        input_files = (self.db, self.catalog / "entities.json", DB_PATH, CATALOG_DIR / "entities.json")
        original = [_digest(path) for path in input_files]
        temporary_paths = []
        progress = []

        def runner(question, *, catalog, connector, eval_mode, **kwargs):
            self.assertTrue(eval_mode)
            self.assertIs(catalog.db_connector, connector)
            sql = "SELECT COUNT(*) FROM qa_source"
            fallback = False
            if Path(connector.db_path) != self.db:
                temporary_paths.append(Path(connector.db_path))
                self.assertIsNotNone(catalog.get_table("qa_decoy"))
                self.assertEqual(connector.execute_readonly("SELECT COUNT(*) FROM qa_decoy")["rows"], [[0]])
                schema = {item["name"]: item["type"] for item in connector.get_physical_schema()["qa_decoy"]}
                self.assertEqual(schema, {
                    "probe": "NUMERIC", "label": "TEXT", "unsafe_type": "TEXT", "units": "INTEGER",
                    "ratio": "REAL", "contents": "BLOB",
                })
                if question != "排除同名公共表表达式":
                    sql = "SELECT COUNT(*) FROM QA_DECOY"
                    fallback = question == "未核实答案"
                else:
                    sql = "WITH qa_decoy AS (SELECT * FROM qa_source) SELECT COUNT(*) FROM qa_decoy"
            return {"status": "unverified_fallback" if fallback else "answered",
                    "verification_badge": "答案未核实" if fallback else "已核实", "sql": sql}

        questions = [_question(), _question("样题二", "未核实答案"), _question("样题三", "排除同名公共表表达式")]
        result = distractor_eval.evaluate_distractor_end_to_end(
            questions, db_path=self.db, catalog_dir=self.catalog, distractor_tables=distractors,
            query_runner=runner, concurrency=2, progress_callback=lambda done, total: progress.append((done, total)),
        )
        self.assertEqual(result["baseline_accuracy"], 1)
        self.assertAlmostEqual(result["distractor_accuracy"], 1 / 3)
        self.assertAlmostEqual(result["accuracy_drop_pp"], 200 / 3)
        self.assertEqual(result["verified_distractor_used_count"], 1)
        self.assertEqual(result["any_distractor_used_count"], 2)
        self.assertFalse(result["passed"])
        self.assertEqual([row["used_distractor_tables"] for row in result["per_question_summary"]],
                         [["qa_decoy"], ["qa_decoy"], []])
        self.assertEqual(progress, [(i, 6) for i in range(7)])
        self.assertEqual(len(temporary_paths), 3)
        self.assertTrue(all(not path.parent.exists() for path in temporary_paths))
        self.assertEqual([_digest(path) for path in input_files], original)

    def test_verified_empty_results_referencing_distractor_fail_gate(self):
        responses = {
            "程序核实空结果": ("no_data", "passed", None),
            "徽章核实空结果": ("no_data", None, "已核实"),
            "未核实空结果": ("no_data", "failed", None),
            "程序核实回答": ("answered", "passed", None),
            "未核实兜底": ("unverified_fallback", "passed", "答案未核实"),
        }

        def runner(text, **options):
            status, verification, badge = responses[text]
            return {"status": status, "verification": {"status": verification}, "verification_badge": badge,
                    "sql": "SELECT COUNT(*) FROM qa_decoy"}

        questions = [_question(text, text, expected=0) for text in responses]
        result = distractor_eval.evaluate_distractor_end_to_end(
            questions, db_path=self.db, catalog_dir=self.catalog, distractor_tables=_decoys(),
            query_runner=runner, baseline_accuracy=1,
        )
        self.assertEqual(result["accuracy_drop_pp"], 0)
        self.assertEqual(result["verified_distractor_used_count"], 3)
        self.assertEqual(result["any_distractor_used_count"], 5)
        self.assertFalse(result["passed"])

    def test_rejects_unsafe_identifiers_before_creating_copy(self):
        for tables in (
            {'qa_decoy"; DROP TABLE qa_source; --': _decoys()["qa_decoy"]},
            _decoys({'probe"; DROP TABLE qa_source; --': {"type": "TEXT"}}),
            _decoys({"probe": {}, "PROBE": {}}),
        ):
            with self.subTest(tables=tables), patch.object(distractor_eval, "_create_test_db") as create:
                with self.assertRaises(ValueError):
                    distractor_eval.evaluate_distractor_end_to_end(
                        [_question()], distractor_tables=tables, catalog_dir=self.catalog, db_path=self.db,
                    )
                create.assert_not_called()

    def test_async_api_reuses_latest_matching_baseline_and_can_cancel_rerun(self):
        benchmark = {"version": "本地示例", "as_of": DEFAULT_AS_OF, "questions": [_question()]}
        app_state = app.Workbench(self.editor, self.root)
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        fields = dict.fromkeys(("query_conditions_summary", "chosen_caliber_notice", "unverified_reason"), "定位说明")
        fields.update(tool_calls_total=3, tool_calls_valid=2)
        for filename, scope, accuracy, stamp in (
            ("phase1_previous.json", "phase1", 0.25, 1), ("phase1_current.json", "phase1", 0.75, 2),
            ("phase1_all.json", "all", 1, 3),
        ):
            path = self.root / filename
            _write(path, {
                "metadata": {"benchmark_path": app.PUBLIC_SOURCE, "scope": scope, "as_of": DEFAULT_AS_OF,
                             "benchmark_version": benchmark["version"]},
                "model": "本地模型", "catalog_revision": "rev_0000_init",
                "sql_metrics": {"numeric_accuracy": accuracy}, "acceptance": {}, "sql_questions": 1,
                "records": [{"question_id": benchmark["questions"][0]["id"], "is_sql": True, **fields}],
            })
            os.utime(path, (stamp, stamp))

        def runner(question, *, connector, **kwargs):
            self.assertEqual(kwargs["config"]["model"], "本地模型")
            entered.set()
            release.wait(5)
            return {"status": "answered", "verification_badge": "已核实", "sql": "SELECT COUNT(*) FROM qa_source"}

        def read(suffix, job_id=None):
            return app_state.read("/api/v3/distractor-e2e/" + suffix, lambda key: job_id)

        def await_state(job, target):
            deadline = monotonic() + 5
            state = read("status", job)
            while state["status"] in {"running", "cancelling"} and monotonic() < deadline:
                sleep(0.01)
                state = read("status", job)
            self.assertEqual(state["status"], target, state)
            return state

        prefix = "/api/v3/distractor-e2e/"
        payload = {"tables": _decoys(), "concurrency": 1}
        with patch.object(app, "_public_benchmark", return_value=benchmark), patch.object(
            app.pipeline, "run_query_v3", runner,
        ), patch.object(
            app.model_config, "load_config", return_value={"model": "本地模型"},
        ):
            reports = app_state.read("/api/v3/eval-reports", lambda key: None)["reports"]
            self.assertEqual({key: reports[0]["records"][0][key] for key in fields}, fields)
            state = app_state.write(prefix + "start", payload)
            self.assertEqual(state["status"], "running")
            self.assertFalse(state["baseline_rerun"])
            self.assertEqual(state["total_attempts"], 1)
            self.assertTrue(entered.wait(5))
            with self.assertRaises(RuntimeError):
                app_state.write(prefix + "clear", {})
            release.set()
            done = await_state(state["job_id"], "finished")
            self.assertEqual(done["summary"]["baseline_accuracy"], 0.75)
            self.assertEqual(done["completed_attempts"], 1)
            self.assertTrue(done["summary"]["passed"])
            self.assertEqual(app_state.write(prefix + "clear", {})["status"], "idle")
            entered.clear()
            release.clear()
            state = app_state.write(prefix + "start", {**payload, "rerun_baseline": True})
            self.assertTrue(state["baseline_rerun"])
            self.assertEqual(state["total_attempts"], 2)
            self.assertTrue(entered.wait(5))
            self.assertEqual(app_state.write(prefix + "cancel", {"job_id": state["job_id"]})["status"], "cancelling")
            release.set()
            self.assertIsNone(await_state(state["job_id"], "cancelled")["summary"])

    def test_distractor_start_reruns_incomplete_or_mismatched_report(self):
        q, other = _question(), {"id": "样题二", "question": "另一个公开问题"}
        benchmark = {"version": "本地示例", "as_of": DEFAULT_AS_OF, "questions": [q, other]}
        meta = {"benchmark_path": app.PUBLIC_SOURCE, "scope": "phase1", "as_of": DEFAULT_AS_OF,
                "benchmark_version": benchmark["version"]}
        report = {"metadata": meta, "model": "本地模型", "catalog_revision": "rev_0000_init",
                  "sql_metrics": {"numeric_accuracy": 0.8}, "acceptance": {}, "sql_question_ids": [q["id"]]}
        cases = (
            ({"metadata": {**meta, "scope": "all"}}, None),
            ({"metadata": {**meta, "scope": None}}, None),
            ({"metadata": {**meta, "as_of": "2000-01-01"}}, None),
            ({"metadata": {**meta, "as_of": None}}, None),
            ({"as_of": "2000-01-01"}, None),
            ({"metadata": {key: value for key, value in meta.items() if key != "benchmark_version"}}, None),
            ({"metadata": {**meta, "benchmark_version": "旧版"}}, None),
            ({"benchmark_version": "旧版"}, None),
            ({"model": "另一模型"}, None), ({"model": None}, None),
            ({"catalog_revision": "rev_1234_init"}, None), ({"catalog_revision": None}, None),
            ({"sql_question_ids": [other["id"]]}, None), ({"sql_question_ids": None}, None),
            ({"records": [{"question_id": other["id"], "is_sql": True}]}, None),
            ({}, 0.8),
        )
        app_state = app.Workbench(self.editor, self.root)
        with patch.object(app, "_public_benchmark", return_value=benchmark), patch.object(
            app.model_config, "load_config", return_value={"model": "本地模型"},
        ), patch.object(app_state.distractor_e2e, "start_job") as start, patch.object(
            app_state.distractor_e2e, "get_status",
        ):
            for changes, accuracy in cases:
                with self.subTest(changes=changes):
                    _write(self.root / "phase1_current.json", {**report, **changes})
                    app_state.write("/api/v3/distractor-e2e/start", {"tables": _decoys()})
                    self.assertEqual(start.call_args.kwargs["baseline_accuracy"], accuracy)

    def test_revision_history_flags_missing_local_snapshot(self):
        saved = self.editor.update_field("qa_source", "probe", {"short_aliases": ["设备巡检结果"]})
        latest = self.editor.revisions_dir / saved["revision_id"]
        latest.rename(self.root / "moved_snapshot")
        history = app.Workbench(self.editor, self.root).read("/api/v3/metadata/revisions", lambda key: None)
        self.assertEqual([(row["revision_id"], row["restorable"]) for row in history],
                         [(saved["revision_id"], False), ("rev_0000_init", True)])

    def test_alias_preview_and_atomic_apply_preserve_manual_fields(self):
        live_path = CATALOG_DIR / "entities.json"
        before_live = _digest(live_path)
        path = self.catalog / "entities.json"
        before = path.read_bytes()
        args = ["--scope", "phase1", "--catalog-dir", str(self.catalog), "--db-path", str(self.db)]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(clean_short_aliases.main(args), 0)
        self.assertIn("本次仅预览", output.getvalue())
        self.assertEqual(path.read_bytes(), before)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(clean_short_aliases.main([*args, "--apply"]), 0)
        snapshot = self.editor.get_governance_snapshot("phase1")
        fields = snapshot["entities"]["tables"]["qa_source"]["fields"]
        stored = json.loads(path.read_bytes())["tables"]["qa_source"]["fields"]
        original = json.loads(before)["tables"]["qa_source"]["fields"]
        self.assertEqual(stored["protected_alias"], original["protected_alias"])
        self.assertEqual(stored["owner_alias"], original["owner_alias"])
        self.assertTrue(fields["probe"]["short_aliases"])
        self.assertFalse(set(fields["probe"]["short_aliases"]) & {"状态", "日期", "设备运行状态"})
        self.assertEqual(fields["long_alias"]["short_aliases"], ["设备编号"])
        for name in ("probe", "long_alias"):
            self.assertEqual(fields[name]["name_source"], "auto_extracted")
            self.assertEqual(fields[name]["review_status"], "pending_review")
        self.assertEqual({row["column"] for row in snapshot["pending_review_fields"]}, {"probe", "long_alias"})
        self.assertEqual(snapshot["revision"], 1)
        self.assertFalse(clean_short_aliases.plan_alias_changes(snapshot))
        self.assertEqual(_digest(live_path), before_live)

    def test_alias_cleanup_without_suggestions_for_identifier_and_technical_fields(self):
        default_field = {
            "status": "active", "name_source": "auto_extracted", "semantic_role": "dimension",
            "business_name": "当前的设备巡检日期", "short_aliases": sorted(clean_short_aliases._BROAD_TERMS),
        }
        fields = {
            "serial": {**default_field, "semantic_role": "primary_key"},
            "DEVICE_ID": dict(default_field),
            "ingested": {**default_field, "time_role": "technical"},
            "primary_redundant": {**default_field, "semantic_role": "primary_key",
                                  "short_aliases": [default_field["business_name"]]},
            "observed": {**default_field, "time_role": "business"},
            "retired": {**default_field, "status": "deprecated", "short_aliases": ["类别", "历史巡检"]},
            "edited": {**default_field, "name_source": "manual"},
        }
        snapshot = {"entities": {"tables": {"qa_source": {"fields": fields}}}}
        changes = {row["column"]: row["after"] for row in clean_short_aliases.plan_alias_changes(snapshot)}
        self.assertEqual(changes, {
            "serial": [], "DEVICE_ID": [], "ingested": [], "observed": ["设备巡检日期"], "retired": ["历史巡检"],
        })

    def test_alias_candidates_keep_type_suffixes_and_filter_incomplete_endings(self):
        self.assertEqual(list(clean_short_aliases._alias_candidates("当前的设备业务时间")), ["设备业务时间"])
        self.assertEqual(list(clean_short_aliases._alias_candidates("当前的设备生效日期")), ["设备生效日期"])
        for suffix in ("唯一", "业务", "配置", "记录", "生效", "所属", "发生"):
            with self.subTest(suffix=suffix):
                candidates = list(clean_short_aliases._alias_candidates("当前的设备" + suffix))
                self.assertFalse(any(candidate.endswith(suffix) for candidate in candidates))

    def test_catalog_reads_fall_back_to_thread_lock_without_enabling_writes(self):
        original_open = Path.open

        def open_path(path, *args, **kwargs):
            if path.name == ".catalog_write.lock":
                raise OSError(errno.EROFS, "目录只读")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", open_path):
            self.assertEqual(self.editor.get_governance_snapshot("phase1")["revision"], 0)
            self.assertEqual(self.editor.list_revisions()[0]["revision"], 0)
            self.assertEqual(self.editor.preview_impact("field", "qa_source.probe")["target_id"], "qa_source.probe")
            with self.assertRaises(OSError):
                self.editor.update_field("qa_source", "probe", {"short_aliases": ["质量检测"]})


class SafetyAndFrontendTests(unittest.TestCase):
    def test_model_save_rejects_stored_secret_reuse_on_new_origin(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            root = Path(directory)
            with patch.object(model_config, "MODEL_CONFIG_PATH", root / "model.json"), patch.object(
                model_config, "DOTENV_PATH", root / ".env",
            ):
                model_config.save_model_config({
                    "provider": "custom", "base_url": "https://local.example/v1", "model": "demo",
                    "api_key": "旧密钥示例",
                })
                model_config.save_model_config({"base_url": "https://LOCAL.example:443/v2"})
                with self.assertRaisesRegex(ValueError, "专用"):
                    model_config.save_model_config({"base_url": "https://other.example", "api_key": "********"})
                current = model_config.load_config()
                self.assertEqual(current["base_url"], "https://LOCAL.example:443/v2")
                model_config.save_model_config({"base_url": "https://other.example", "api_key": "新密钥示例"})
                self.assertEqual(model_config.read_api_key_env(current["api_key_env"]), "新密钥示例")
                saved = model_config.save_model_config({"provider": "deepseek"})
                self.assertEqual(saved["base_url"], model_config.MODEL_PROVIDER_PRESETS["deepseek"]["base_url"])

    @unittest.skipUnless(_JSC.is_file(), "当前环境没有 JavaScriptCore 命令行")
    def test_distractor_ui_resyncs_after_lost_start_response(self):
        source = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        code = source[source.index("  const distractorEndpoint"):source.index('  $("distractor-e2e-start").addEventListener')]
        script = """
          const nodes = new Map(), calls = [];
          const $ = id => {
            if (!nodes.has(id)) nodes.set(id, {replaceChildren() {}});
            return nodes.get(id);
          };
          const feedback = (node, message) => { node.textContent = message; };
          const clearTimeout = () => {};
          const setTimeout = () => 1;
          const api = async path => {
            calls.push(path);
            if (path.endsWith("/start")) throw new Error("启动响应中断");
            return {job_id: "mock", status: "running", status_label: "测试中",
                    completed_attempts: 1, total_attempts: 2};
          };
        """ + code + """
          distractorAction("start", async () => ({})).then(async () => {
            if (calls.join() !== "/api/v3/distractor-e2e/start,/api/v3/distractor-e2e/status") {
              throw new Error("启动失败后未拉取状态");
            }
            await pollDistractor();
            if (!$("distractor-e2e-start").disabled || $("distractor-e2e-cancel").disabled ||
                $("distractor-e2e-count").textContent !== "1 / 2" ||
                $("distractor-e2e-message").textContent !== "启动响应中断") {
              throw new Error("任务状态或错误提示未恢复");
            }
            print("通过");
          }).catch(error => { print(error.message); quit(1); });
        """
        result = subprocess.run([str(_JSC), "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "通过"), result.stderr)

    @unittest.skipUnless(_JSC.is_file(), "当前环境没有 JavaScriptCore 命令行")
    def test_revision_ui_disables_restore_only_for_missing_snapshot(self):
        source = (WEB_DIR / "metadata_editor.js").read_text(encoding="utf-8")
        code = source[source.index("    function revisionActions"):source.index("    function revisionsView")]
        script = """
          const action = (label, onclick) => ({label, onclick});
          const el = (tag, props, ...children) => ({tag, children});
        """ + code + """
          const [disabled, hint] = revisionActions({restorable: false}).children;
          const [enabled, noHint] = revisionActions({restorable: true}).children;
          if (disabled.label !== "恢复到此版本" || disabled.disabled !== true || hint.children[0] !== "本地无快照" ||
              enabled.disabled !== false || noHint !== null) {
            throw new Error("历史版本的恢复按钮状态有误");
          }
          print("通过");
        """
        result = subprocess.run([str(_JSC), "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "通过"), result.stderr)

    def test_frontend_contracts(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        styles = (WEB_DIR / "app.css").read_text(encoding="utf-8")
        inspector = (WEB_DIR / "trace_inspector.js").read_text(encoding="utf-8")
        editor = (WEB_DIR / "metadata_editor.js").read_text(encoding="utf-8")
        for label in ("快速测算选表召回", "运行端到端干扰测试（临时库建空表）", "同步重跑基准"):
            self.assertIn(label, html)
        for key in ("table_only_top1_distractor_rate", "accuracy_drop_pp", "verified_distractor_used_count",
                    "per_question_summary", "error_count", "error_message", "query_conditions_summary",
                    "chosen_caliber_notice"):
            self.assertIn(key, js)
        self.assertIn("状态/异常", js)
        self.assertIn("请先排查异常而非判定模型答错", js)
        self.assertRegex(js, r'badges\),[\s\S]+?\bconditions,\s+answer \?')
        self.assertIn(".query-conditions", styles)
        self.assertIn(".metadata-table td:last-child .actions", styles)
        for key in ("expand_components", "predicate", "filters", "time_conditions", "temporal_relation",
                    "compare_metric", "extra_window_needed"):
            self.assertIn(f"item.{key}", inspector)
        self.assertIn('action("影响范围"', editor)
        self.assertIn('setAttribute("aria-label", "查看影响范围")', editor)
        self.assertIn("恢复到此版本", editor)
        self.assertNotIn("恢复出厂初始快照", html + js + editor)


if __name__ == "__main__":
    unittest.main()
