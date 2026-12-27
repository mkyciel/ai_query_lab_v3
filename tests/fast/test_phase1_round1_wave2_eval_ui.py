"""阶段 1 第二批整改的评测、目录与工作台验收。"""

import errno
import hashlib
import io
import json
import os
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

import app
import distractor_eval
import model_config
from catalog.editor import CatalogEditor
from db_connector import SQLiteConnector
from project_paths import CATALOG_DIR, DB_PATH, DEFAULT_AS_OF, WEB_DIR
from tools import clean_short_aliases, run_phase1_eval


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
        result = {
            "status": "unverified_fallback", "route": "tool_loop", "route_reason": "需要补充核对",
            "sql": q["ground_truth_sql"], "rows": [[1]], "checklist": {"metrics": []},
            "unverified_reason": "核对未通过", "query_conditions_summary": "本次查询条件：时间不限",
            "chosen_caliber_notice": "已采用指定口径。",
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
        for label in ("66.67%", "核对退回规则分布", "| V3 | 2 |", "未通过题目", q["id"], "工具循环", "未核实"):
            self.assertIn(label, markdown)
        report["tool_calls_total"] = 0
        self.assertIn("无工具调用", run_phase1_eval.render_markdown(report))
        self.assertEqual(run_phase1_eval._tool_counts({
            **result, "tool_calls_total": 4, "tool_calls_valid": 1,
        }), {"tool_calls_total": 4, "tool_calls_valid": 1})
        with patch.object(run_phase1_eval, "PUBLIC_BENCHMARK", Path("external_example.json")):
            with self.assertRaisesRegex(ValueError, "仅接受"):
                run_phase1_eval.run_phase1_eval()

    def test_cli_accepts_numeric_and_both_json_baseline_shapes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            nested, flat, invalid, restricted = (root / name for name in (
                "nested.json", "flat.json", "invalid.json", "external_fixture.json",
            ))
            _write(nested, {"sql_metrics": {"numeric_accuracy": 0.875}, "numeric_accuracy": 1})
            _write(flat, {"numeric_accuracy": 0.9})
            _write(invalid, {"numeric_accuracy": True})
            for value, accuracy, source in (("0.9667", 0.9667, "手动输入"),
                                             (str(nested), 0.875, str(nested)),
                                             (str(flat), 0.9, str(flat))):
                out = root / "report.json"
                with self.subTest(value=value), patch.object(
                    run_phase1_eval, "select_questions", return_value=[_question()],
                ), patch.object(run_phase1_eval, "_current_catalog_revision", return_value="rev_0000_init"), patch.object(
                    run_phase1_eval, "_load_query_runner", return_value=lambda *args, **kw: {"status": "error"},
                ), redirect_stdout(io.StringIO()):
                    run_phase1_eval.main(["--runs", "1", "--v2-baseline", value, "--out", str(out)])
                metadata = json.loads(out.read_text(encoding="utf-8"))["metadata"]
                self.assertEqual(metadata["same_day_v2_baseline"], accuracy)
                self.assertEqual(metadata["v2_baseline_source"], source)
            for value in (str(invalid), str(restricted), "1.5", "nan"):
                with self.assertRaises(ValueError):
                    run_phase1_eval._load_v2_baseline(value)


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

    def test_top1_diagnosis_tracks_table_channel_even_with_recall(self):
        result = distractor_eval.evaluate_table_retrieval_robustness(
            [_question()], distractor_tables=_decoys(), catalog_dir=self.catalog,
        )
        self.assertEqual(result["distractor_table_recall"], 1)
        self.assertEqual(result["table_only_top1_distractor_count"], 1)
        self.assertEqual(result["table_only_top1_distractor_rate"], 1)
        self.assertEqual(set(result["by_search_channel"]), {"table", "field", "metric"})

    def test_end_to_end_empty_tables_execution_scoring_and_cleanup(self):
        fields = {
            "probe": {"type": "DECIMAL(18,2)"}, "label": {"type": "DATE"},
            "unsafe_type": {"type": "TEXT); DROP TABLE qa_source; --"},
            "units": {"type": "INTEGER"}, "ratio": {"type": "REAL"}, "contents": {"type": "BLOB"},
        }
        distractors = _decoys(fields)
        self.assertEqual(distractor_eval._validate_tables(distractors)["qa_decoy"]["fields"], fields)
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
                "sql_metrics": {"numeric_accuracy": accuracy}, "acceptance": {}, "sql_questions": 1,
                "records": [{"question_id": benchmark["questions"][0]["id"], **fields}],
            })
            os.utime(path, (stamp, stamp))

        def runner(question, *, connector, **kwargs):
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
            distractor_eval, "_load_query_runner", return_value=runner,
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

    def test_frontend_contracts(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        styles = (WEB_DIR / "app.css").read_text(encoding="utf-8")
        inspector = (WEB_DIR / "trace_inspector.js").read_text(encoding="utf-8")
        editor = (WEB_DIR / "metadata_editor.js").read_text(encoding="utf-8")
        for label in ("快速测算选表召回", "运行端到端干扰测试（临时库建空表）", "同步重跑基准"):
            self.assertIn(label, html)
        for key in ("table_only_top1_distractor_rate", "accuracy_drop_pp", "verified_distractor_used_count",
                    "per_question_summary", "query_conditions_summary", "chosen_caliber_notice"):
            self.assertIn(key, js)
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
