"""使用随机本机端口与临时数据副本验证工作台接口。"""

import json
import os
import shutil
import socket
import subprocess
import unittest
from functools import partial
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from openpyxl import load_workbook

import app
from catalog.editor import CatalogEditor
from catalog.store import CatalogStore
from db_connector import SQLiteConnector
from project_paths import CATALOG_DIR, DB_PATH, DEFAULT_AS_OF, EVAL_RUNS_DIR
from security_policy import sql_identifier
from tools.migrate_catalog_v2 import FILES, migrate


class MetadataEditorUITests(unittest.TestCase):
    def run_editor_scenario(self, scenario):
        jsc = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")
        if not jsc.is_file():
            self.skipTest("当前系统未提供 JavaScriptCore 命令行")
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run([str(jsc), str(Path(__file__).with_name("metadata_editor_ui.js")),
                                 "--", str(root / "src" / "web" / "metadata_editor.js"), scenario],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "通过")

    def test_aliases_with_punctuation_survive_editor_saves(self):
        for editor in ("field", "table", "metric", "enum"):
            with self.subTest(editor=editor):
                self.run_editor_scenario(editor)

    def test_clearing_period_requires_confirmation(self):
        self.run_editor_scenario("period")

    def test_impact_lists_and_opens_the_referencing_objects(self):
        for target in ("domain-impact", "field-impact"):
            with self.subTest(target=target):
                self.run_editor_scenario(target)


class WebAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name).resolve()
        cls.db = cls.root / DB_PATH.name
        shutil.copy2(DB_PATH, cls.db)

    def setUp(self):
        temp = TemporaryDirectory(dir=self.root)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.catalog = self.directory / "catalog"
        revisions = CATALOG_DIR / "revisions"
        initial = revisions / "rev_0000_init"
        shutil.copytree(initial, self.catalog)
        data = migrate({key: json.loads((initial / name).read_bytes()) for key, name in FILES.items()})
        for key, name in FILES.items():
            (self.catalog / name).write_text(json.dumps(data[key], ensure_ascii=False, indent=2) + "\n")
        shutil.copytree(initial, self.catalog / "revisions" / initial.name)
        first = (revisions / "changelog.jsonl").read_bytes().splitlines(keepends=True)[0]
        (self.catalog / "revisions" / "changelog.jsonl").write_bytes(first)
        shutil.copy2(CATALOG_DIR / "security_baseline.json", self.catalog)
        self.editor = CatalogEditor(self.catalog, SQLiteConnector(self.db))
        self.runs = self.directory / "runs"
        self.runs.mkdir()
        self.logs = self.directory / "logs"
        self.logs.mkdir()
        self.environment = self.directory / ".env"
        self.config = self.directory / "model.json"
        for target, value in (
            ("app.model_config.DOTENV_PATH", self.environment),
            ("app.model_config.MODEL_CONFIG_PATH", self.config),
            ("app.llm_audit.LLM_LOGS_DIR", self.logs),
        ):
            self.enter_patch(patch(target, value))
        try:
            self.server = app.create_server(port=0, editor=self.editor, runs_dir=self.runs)
            self.tcp_enabled = True
        except PermissionError:
            # 受限沙箱下仍让同一个线程服务器读取并处理完整 HTTP 字节流。
            with patch.object(app.ThreadingHTTPServer, "server_bind"), patch.object(
                app.ThreadingHTTPServer, "server_activate",
            ):
                self.server = app.create_server(port=8765, editor=self.editor, runs_dir=self.runs)
            self.tcp_enabled = False
        self.addCleanup(self.server.server_close)
        if self.tcp_enabled:
            worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            worker.start()
            self.addCleanup(worker.join)
            self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def enter_patch(self, manager):
        value = manager.start()
        self.addCleanup(manager.stop)
        return value

    def request(self, path, payload=None, *, headers=None, raw=None):
        if payload is not None:
            raw = json.dumps(payload, ensure_ascii=False).encode()
        headers = {
            **({"Content-Type": "application/json"} if raw is not None else {}),
            **(headers or {}),
        }
        if not self.tcp_enabled:
            method = "GET" if raw is None else "POST"
            fields = {"Host": self.base.removeprefix("http://"), "Content-Length": str(len(raw or b"")), **headers}
            header = "\r\n".join([f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in fields.items()), "", ""])
            client, server = socket.socketpair()
            with client:
                client.settimeout(20)
                self.server.process_request(server, ("127.0.0.1", 0))
                client.sendall(header.encode("ascii") + (raw or b""))
                with HTTPResponse(client) as response:
                    response.begin()
                    return response.status, response.headers, response.read()
        request = Request(self.base + path, data=raw, headers=headers)
        try:
            response = urlopen(request, timeout=20)
        except HTTPError as error:
            response = error
        with response:
            return response.status, response.headers, response.read()

    def read(self, path, payload=None, *, status=200):
        code, headers, body = self.request(path, payload)
        self.assertEqual(code, status, body.decode("utf-8", errors="replace"))
        self.assertEqual(headers.get_content_type(), "application/json")
        result = json.loads(body)
        if status >= 400:
            self.assertFalse(result["ok"])
            self.assertRegex(result["error"], r"[\u3400-\u9fff]")
        return result

    def metadata(self, operation, payload=None, **options):
        return self.read(f"/api/v3/metadata/{operation}", payload, **options)

    def editable_field(self):
        snapshot = self.metadata("snapshot")
        return next(row for row in snapshot["pending_review_fields"] if row["status"] == "active")

    def test_tcp_entrypoint(self):
        if not self.tcp_enabled:
            self.skipTest("沙箱禁止监听本机 TCP 端口，其余用例通过套接字对验证")
        self.assertGreater(self.server.server_port, 0)
        self.assertEqual(self.request("/")[0], 200)

    def test_static_resources_and_request_guards(self):
        status, headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "text/html")
        self.assertEqual(headers["Cache-Control"], "no-store")
        page = body.decode()
        for label in ("问数", "评测看板", "元数据", "调用审计", "questions", "groups", "multi_turn_dev_v3.json"):
            self.assertIn(label, page)
        for path, kind in (("/app.css", "text/css"), ("/app.js", "text/javascript"),
                           ("/trace_inspector.js", "text/javascript"), ("/metadata_editor.js", "text/javascript")):
            with self.subTest(path=path):
                code, headers, body = self.request(path)
                self.assertEqual(code, 200)
                self.assertEqual(headers.get_content_type(), kind)
                self.assertTrue(body)
        for path in ("/.env", "/%2e%2e/.env", "/src/app.py", "/api/v3/missing"):
            self.read(path, status=404)
        self.assertEqual(self.request("/api/model-status", headers={"Host": "example.invalid"})[0], 400)
        self.assertEqual(self.request("/api/model-config", {}, headers={"Origin": "https://example.invalid"})[0], 400)
        code, _, body = self.request("/api/v3/query", raw=b'{"question": "one", "question": "two"}')
        self.assertEqual(code, 400)
        self.assertIn("重复", json.loads(body)["error"])

    def test_model_status_save_and_connection_test(self):
        self.assertIn("configured", self.read("/api/model-status"))
        self.assertIn("custom", self.read("/api/model-presets"))
        secret = "web-test-secret-value"
        config = {"provider": "custom", "base_url": "http://127.0.0.1:9999/v1",
                  "model": "local-test", "api_key": secret, "timeout_seconds": 2, "thinking_mode": "enabled"}
        with patch.object(app.llm_audit, "request_chat_completion", return_value={}) as request:
            self.assertTrue(self.read("/api/model-config/test", config)["ok"])
            self.assertEqual(request.call_args.kwargs["config"]["api_key"], secret)
        self.assertFalse(self.config.exists())
        env_key = app.model_config.MODEL_PROVIDER_PRESETS["custom"]["api_key_env"]
        with patch.dict(os.environ, {env_key: "旧密钥"}):
            saved = self.read("/api/model-config", config)
            self.assertEqual(app.model_config.read_api_key_env(env_key), secret)
        self.assertTrue(saved["configured"])
        self.assertNotIn(secret, json.dumps(saved))
        self.assertNotIn(secret, self.config.read_text())
        self.assertEqual(self.read("/api/model-status")["thinking_mode"], "enabled")
        self.read("/api/model-config", {**config, "base_url": "无效地址"}, status=400)

    def test_model_connection_binds_saved_key_to_configured_origin(self):
        self.read("/api/model-config", {"provider": "custom", "model": "local-test",
                  "base_url": "https://model.example/v1", "api_key": "test-saved-key"})
        with patch.object(app.llm_audit, "request_chat_completion", return_value={}) as request:
            for address in ("https://other.example/v1", "https://model.example:444/v1", "http://model.example/v1"):
                with self.subTest(address=address):
                    result = self.read("/api/model-config/test", {"base_url": address})
                    self.assertFalse(result["ok"])
                    self.assertIn("新 API Key", result["message"])
            request.assert_not_called()
            self.assertTrue(self.read("/api/model-config/test", {"base_url": "https://MODEL.example:443/v2"})["ok"])
            self.assertTrue(self.read("/api/model-config/test", {"base_url": "https://other.example/v1",
                            "api_key": "test-new-key"})["ok"])
            self.assertEqual(request.call_args.kwargs["config"]["api_key"], "test-new-key")

    def test_remote_binding_requires_explicit_opt_in(self):
        with patch.object(app, "ThreadingHTTPServer") as server:
            with self.assertRaisesRegex(ValueError, "--allow-remote"):
                app.create_server("0.0.0.0", port=0, editor=self.editor)
            server.assert_not_called()
            app.create_server("0.0.0.0", port=0, editor=self.editor, allow_remote=True)
            server.assert_called_once_with(("0.0.0.0", 0), app.WorkbenchHandler)

    def test_examples_and_query_contract(self):
        for scope, count in (("phase1", 7), ("all", 20)):
            examples = self.read(f"/api/v3/examples?scope={scope}")
            self.assertEqual(examples["table_count"], count)
            self.assertEqual(examples["as_of"], DEFAULT_AS_OF)
            self.assertLessEqual(6, len(examples["examples"]))
            self.assertLessEqual(len(examples["examples"]), 8)
            self.assertNotIn("ground_truth_sql", json.dumps(examples))
        output = {
            "status": "answered", "verification_badge": "已核实", "unverified_reason": None,
            "answer_text": "测试答案", "sql": "SELECT 1", "display_columns": ["结果"], "formatted_rows": [["1"]],
            "rows": [[1]], "data_cutoff_notice": None, "metric_summary": [], "citations": [], "checklist": {},
            "route": "direct_metric", "route_reason": "测试路径", "verification": {"passed": True},
            "tool_trace": [], "trace_steps": [], "llm_call_count": 1, "total_tokens": 10,
            "latency_ms": 1, "catalog_revision": 0,
        }
        with patch.object(app.pipeline, "run_query_v3", return_value=output) as run:
            payload = {"question": " 查询测试 ", "scope": "all", "as_of": "2027-01-01", "thinking_mode": "enabled"}
            self.assertEqual(self.read("/api/v3/query", payload), output)
            self.assertEqual(run.call_args.args, ("查询测试",))
            for key in ("scope", "as_of", "thinking_mode"):
                self.assertEqual(run.call_args.kwargs[key], payload[key])
            self.read("/api/v3/query", {**payload, "as_of": "2027-02-30"}, status=400)
            self.read("/api/v3/query", {**payload, "scope": "错误范围"}, status=400)
            self.read("/api/v3/query", {**payload, "question": " "}, status=400)
            self.assertEqual(run.call_count, 1)

    def test_clarification_request_validates_both_turn_id_locations(self):
        payload = {"session_id": "sess_test", "clarification_choice": {"metric_id": "sample"}}
        path = "/api/v3/query"
        with patch.object(app.pipeline, "run_query_v3", return_value={}) as run:
            self.assertIn("澄清轮次编号", self.read(path, payload, status=400)["error"])
            nested = {**payload, "clarification_choice": {**payload["clarification_choice"], "turn_id": "t_first"}}
            self.read(path, {**nested, "turn_id": "t_second"}, status=400)
            run.assert_not_called()
            self.read(path, nested)
            self.assertEqual(run.call_args.kwargs["turn_id"], "t_first")
            self.assertEqual(run.call_args.kwargs["clarification_choice"], payload["clarification_choice"])

    def test_clarification_request_only_passes_explicit_observation_day(self):
        payload = {"session_id": "sess_test", "turn_id": "t_first",
                   "clarification_choice": {"metric_id": "sample"}}
        with patch.object(app.pipeline, "run_query_v3", return_value={}) as run:
            self.read("/api/v3/query", payload)
            self.assertIsNone(run.call_args.kwargs["as_of"])
            self.read("/api/v3/query", {**payload, "as_of": "2025-04-22"})
            self.assertEqual(run.call_args.kwargs["as_of"], "2025-04-22")

    def test_partial_attribution_uses_registered_unverified_endpoint(self):
        def intake(question, catalog, *, recorder, **options):
            path = ("time", "guard", "split", "map", "recheck", "omit", "ambig", "route")
            for source, target in zip(path, (*path[1:], "attr_ctx")):
                recorder.record_step(source, exit_edge=f"{source}_to_{target}")
            return {"checklist": {"intent": "attribution"}, "route": "attribution_loop",
                    "route_reason": "测试归因", "llm_calls": 0}

        def data(*args, **options):
            recorder = args[-1]
            for source, target in (("attr_ctx", "attr_decide"), ("attr_decide", "attr_verify")):
                recorder.record_step(source, exit_edge=f"{source}_to_{target}")
            recorder.record_step("attr_verify")
            return {
                "status": "answered", "verification": {"passed": True, "level": "passed"},
                "attribution_report": {
                    "unverified_evidence_ids": ["sample"],
                    "baseline_vs_target_period": {
                        "target": {"start": "2026-01-01", "end_exclusive": "2026-02-01"},
                        "baseline_notice": "按前期对照。",
                    },
                },
            }

        catalog = CatalogStore(self.catalog, self.editor.connector)
        with patch.object(app.pipeline.intake_router, "analyze_and_route", side_effect=intake), patch.object(
            app.pipeline, "_run_data", side_effect=data
        ):
            result = app.pipeline.run_query_v3("测试归因", catalog=catalog, config={}, eval_mode=True)
        self.assertEqual(result["status"], "answered")
        self.assertEqual(result["verification_badge"], "部分证据未核实")
        flow = result["flow_trace"]
        self.assertEqual(flow["end"], "unverified")
        self.assertEqual(flow["steps"][-1]["exit_edge"], "present_to_unverified")
        self.assertFalse(flow["incomplete"])

    def test_metadata_field_batch_table_impact_and_rollback(self):
        snapshot = self.metadata("snapshot?scope=phase1")
        self.assertEqual(snapshot["revision_id"], "rev_0000_init")
        self.assertEqual(len(snapshot["pending_review_fields"]), 51)
        self.assertEqual(len(snapshot["core_sensitive_columns"]), 5)
        self.assertEqual(len(snapshot["tables"]), 7)
        self.assertIn("enum_dicts", snapshot["enums_and_cleaning"])
        self.assertTrue(all("review_priority" not in item for item in snapshot["pending_review_fields"]))
        row = next(item for item in snapshot["pending_review_fields"] if not item.get("is_core_sensitive"))
        table, column = row["table"], row["column"]
        identifier = f"{table}.{column}"
        self.assertEqual(self.metadata("impact", {"target_type": "field", "target_id": identifier})["target_id"],
                         identifier)
        failure = self.metadata("fields/update", {"table": table, "column": column,
                                "patch": {"semantic_role": "错误角色"}}, status=400)
        self.assertIn("语义角色", failure["error"])
        saved = self.metadata("fields/update", {"table": table, "column": column,
                              "patch": {"business_name": "网页测试字段名"}, "mark_reviewed": True})
        self.assertTrue(saved["ok"])
        after = self.metadata("snapshot?scope=phase1")
        self.assertEqual(len(after["pending_review_fields"]), 50)
        self.assertNotIn("name_source", after["tables"][table]["fields"][column])
        updates = [{"table": field["table"], "column": field["column"], "mark_reviewed": True}
                   for field in after["pending_review_fields"]]
        self.metadata("fields/batch", {"updates": updates})
        self.assertEqual(self.metadata("snapshot?scope=phase1")["pending_review_fields"], [])
        self.metadata("tables/update", {"table": table, "patch": {"description": "网页测试说明"}})
        revisions = self.metadata("revisions")
        self.assertEqual([row["revision"] for row in revisions], [3, 2, 1, 0])
        self.metadata("revisions/rollback", {"revision_id": "rev_9999_init"}, status=404)
        baseline = self.catalog / "revisions" / "rev_0000_init"
        restored = self.metadata("revisions/rollback", {"revision_id": "rev_0000_init"})
        self.assertEqual(restored["revision"], 4)
        self.assertEqual(len(self.metadata("snapshot?scope=phase1")["pending_review_fields"]), 51)
        data = migrate({key: json.loads((baseline / name).read_bytes()) for key, name in FILES.items()})
        for key, name in FILES.items():
            self.assertEqual(json.loads((self.catalog / name).read_bytes()), data[key])
        for name in ("metrics.json", "handbook.md"):
            self.assertEqual((self.catalog / name).read_bytes(), (baseline / name).read_bytes())

    def test_metadata_enums_cleaning_metrics_and_relations(self):
        row = self.editable_field()
        table, column = row["table"], row["column"]
        payload = {"dict_id": "web_test_dictionary", "name": "接口测试字典",
                   "values": {"A": {"label": "测试项", "aliases": ["示例"]}}}
        self.metadata("enum-dicts/upsert", payload)
        self.metadata("enum-dicts/upsert", {**payload, "values": {
            **payload["values"], "B": {"label": "测试项"},
        }}, status=409)

        rule = {"targets": [{"table": table, "field": column}], "mode": "expression",
                "expression": f"trim({sql_identifier(column)})"}
        self.assertTrue(self.metadata("cleaning/preview", {"rule": rule})["ok"])
        self.assertEqual(self.metadata("revisions")[0]["revision"], 1)
        self.metadata("cleaning/preview", {"rule": {**rule, "expression": "trim("}}, status=400)
        identifier = self.metadata("cleaning/upsert", {"rule": rule})["target_id"]
        self.metadata("cleaning/delete", {"rule_id": identifier})
        self.metadata("cleaning/delete", {"rule_id": identifier}, status=404)

        metric = {"metric_id": "web_test_metric", "name": "网页接口试算指标", "source_table": table,
                  "aggregation": "COUNT", "is_default": True, "conflict_group": "web_test_group",
                  "conflict_group_description": "网页测试分组"}
        preview = self.metadata("metrics/preview", {"metric_payload": metric})
        self.assertIn("COUNT(*)", preview["sql"])
        self.assertGreater(preview["value"], 0)
        self.assertEqual(self.metadata("revisions")[0]["revision"], 3)
        self.metadata("metrics/upsert", {"metric_payload": metric})
        self.metadata("metrics/delete", {"metric_id": metric["metric_id"]})

        relation = {"from_table": table, "to_table": table, "cardinality": "1:1",
                    "join_columns": [{"from_column": column, "to_column": column}], "note": "接口测试关系"}
        identifier = self.metadata("relations/upsert", {"relation_payload": relation})["target_id"]
        self.metadata("relations/delete", {"relation_id": identifier})
        physical = next(row for row in self.metadata("snapshot")["relations"]["relations"]
                        if row["source"] == "physical_fk")
        self.metadata("relations/delete", {"relation_id": physical["relation_id"]}, status=400)

    def test_metadata_inspection_and_optional_period(self):
        snapshot = self.metadata("snapshot")
        dictionaries = snapshot["enums_and_cleaning"]["enum_dicts"]
        self.assertEqual(snapshot["catalog_stats"]["enum_dicts"], len(dictionaries))
        identifier = next(key for key, value in dictionaries.items() if value["used_by"])
        conflict = self.metadata("enum-dicts/delete", {"dict_id": identifier}, status=409)
        self.assertEqual(conflict["used_by"], dictionaries[identifier]["used_by"])
        for relation in snapshot["relations"]["relations"]:
            if relation["relation_kind"] == "temporal_scd2":
                self.assertEqual(relation["target_validity_interval"],
                                 snapshot["tables"][relation["to_table"]]["validity_interval"])

        self.metadata("quality-rules", {"custom_rules": [{
            "rule_id": "web_test_inspection", "name": "网页巡检样例",
            "severity": "warn", "description": "验证异常数和样例行同时返回",
            "enabled": True, "sql": "SELECT 1 AS example",
        }]})
        inspection = self.metadata("quality-rules/run", {})
        result = next(row for row in inspection["results"] if row["rule_id"] == "web_test_inspection")
        self.assertFalse(result["passed"])
        self.assertEqual(result["anomaly_count"], 1)
        self.assertEqual(result["sample_rows"], [[1]])

        self.metadata("domains-and-period", {"business_period": None})
        settings = self.metadata("domains-and-period")
        self.assertIsNone(settings["business_period"])
        self.assertLessEqual(settings["effective_period"]["start_date"], settings["effective_period"]["end_date"])

    def test_public_reports_use_public_source_and_exclude_blind_and_symlinks(self):
        names = ("stage0_flash_nothink_20q.json", "stage0_experiment_report.md")
        for name in names:
            shutil.copy2(EVAL_RUNS_DIR / name, self.runs / name)
        benchmark = app._public_benchmark()
        question = benchmark["questions"][0]
        report = {"metadata": {"benchmark_version": benchmark["version"]},
                  "sql_metrics": {"numeric_accuracy": 1.0}, "summary": "示例",
                  "acceptance": {}, "records": [{"question_id": question["id"], "result": {"sql": "SELECT 1"}}]}
        (self.runs / "phase1_eval_test.json").write_text(json.dumps(report))
        (self.runs / "phase1_eval_test.md").write_text("# 阶段 1 公开开发集评测\n公开摘要")
        (self.runs / "phase1_eval_blind.json").write_text(json.dumps({**report, "split": "blind"}))
        (self.runs / "phase1_eval_blind.md").write_text("# 阶段 1 示例\n私有摘要")
        (self.runs / "blind_eval.json").write_text(json.dumps(report))
        (self.runs / "phase1_eval_unknown.json").write_text(json.dumps({**report, "metadata": {}}))
        outside = self.directory / "outside.json"
        outside.write_text(json.dumps(report))
        (self.runs / "phase1_eval_symlink.json").symlink_to(outside)
        read_text = Path.read_text

        def guarded_read(path, *args, **kwargs):
            self.assertNotIn(path.name, {names[1], "phase1_eval_blind.md"})
            return read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", guarded_read):
            data = app._public_reports(self.runs)
        self.assertEqual({item["id"] for item in data}, {names[0], "phase1_eval_test.json", "phase1_eval_test.md"})
        phase1 = next(item for item in data if item["id"] == "phase1_eval_test.json")
        self.assertEqual(phase1["records"][0]["question"], question["question"])
        self.assertEqual(phase1["records"][0]["sql"], "SELECT 1")
        self.assertNotIn("ground_truth_sql", json.dumps(data))
        self.assertIn("by_category", next(item for item in data if item["id"] == names[0]))

    def wait_for_blind(self, expected):
        end = monotonic() + 5
        while monotonic() < end:
            state = self.read("/api/v3/blind-eval/status")
            if state["status"] == expected:
                return state
            sleep(0.01)
        self.fail(f"盲测未进入状态 {expected}，当前状态 {state}")

    def test_blind_evaluation_keeps_details_in_memory_and_exports_summary(self):
        self.assertEqual(self.read("/api/v3/blind-eval/status")["status"], "idle")
        self.read("/api/v3/blind-eval/export", status=409)
        fixture = {"questions": [{"id": "隐藏题编号", "question": "仅保留在内存的测试题面",
                                   "ground_truth_sql": "SELECT 17", "expected_value": 17}]}
        question = fixture["questions"][0]["question"]
        private_detail = "仅在步骤详情内保留的测试标记"
        store = app.pipeline.flow.FlowTraceStore(self.directory / "runtime")
        catalog = CatalogStore(self.catalog, self.editor.connector)
        runner = partial(app.pipeline.run_query_v3, config={}, catalog=catalog)

        def intake(*args, recorder, **options):
            path = ("time", "guard", "split", "map", "recheck", "omit", "ambig", "route")
            for source, target in zip(path, (*path[1:], "compile")):
                recorder.record_step(source, exit_edge=f"{source}_to_{target}")
            return {"checklist": {"intent": "data_query"}, "route": "direct_metric",
                    "route_reason": "测试直算", "llm_calls": 0}

        def data(*args, **options):
            recorder = args[-1]
            recorder.record_step("compile", exit_edge="compile_to_exec", raw_output={"note": private_detail})
            recorder.record_step("exec", exit_edge="exec_to_dcheck")
            recorder.record_step("dcheck")
            return {"status": "answered", "sql": "SELECT 17", "rows": [[17]], "columns": ["value"],
                    "verification": {"passed": True, "level": "passed"}}

        with patch.object(app.blind_eval_runner, "_load_query_runner", return_value=runner), patch.object(
            app.pipeline.intake_router, "analyze_and_route", side_effect=intake
        ), patch.object(app.pipeline, "_run_data", side_effect=data), patch.object(
            app.pipeline.flow, "FLOW_TRACE_STORE", store
        ), patch.object(app, "FLOW_TRACE_STORE", store):
            start = self.read("/api/v3/blind-eval/start", {"benchmark": fixture, "concurrency": 1})
            self.assertTrue(start["job_id"])
            self.assertEqual(self.wait_for_blind("finished")["completed_attempts"], 1)
            detail, = self.read("/api/v3/blind-eval/details")["details"]
            result = detail["result"]
            self.assertEqual(detail["question"]["question"], question)
            self.assertFalse(result["flow_trace"]["incomplete"])
            steps = result["flow_trace"]["steps"]
            self.assertEqual(result["flow_step_details"]["1"]["raw_input"]["question"], question)
            compile_step = next(step for step in steps if step["node_id"] == "compile")
            seq = str(compile_step["seq"])
            self.assertEqual(result["flow_step_details"][seq]["raw_output"], {"note": private_detail})
            self.read(f"/api/v3/flow-traces/{result['trace_id']}/steps/{seq}", status=404)
            self.assertFalse(store.path.exists())
        code, headers, body = self.request("/api/v3/blind-eval/export")
        self.assertEqual(code, 200)
        self.assertIn("attachment", headers["Content-Disposition"])
        book = load_workbook(BytesIO(body), read_only=True)
        self.addCleanup(book.close)
        self.assertEqual(book.active.title, "盲测评测汇总")
        exported = self.read("/api/v3/blind-eval/export?format=json")
        for text in (json.dumps(exported, ensure_ascii=False), str(list(book.active.values))):
            for marker in ("SELECT 17", "隐藏题编号", question, private_detail, "flow_step_details", "flow_trace"):
                self.assertNotIn(marker, text)
        self.assertEqual(list(self.runs.iterdir()), [])
        self.assertEqual(list(self.logs.iterdir()), [])
        self.assertEqual(self.read("/api/v3/blind-eval/clear", {})["status"], "idle")
        self.assertEqual(self.read("/api/v3/blind-eval/details")["details"], [])

        started, release = Event(), Event()

        def run(*args, **kwargs):
            started.set()
            release.wait(5)
            return output

        with patch.object(app.blind_eval_runner, "_load_query_runner", return_value=run):
            task = self.read("/api/v3/blind-eval/start", {"benchmark": fixture})
            self.assertTrue(started.wait(5))
            try:
                self.read("/api/v3/blind-eval/start", {"benchmark": fixture}, status=409)
                self.read("/api/v3/blind-eval/clear", {}, status=409)
                self.assertEqual(self.read("/api/v3/blind-eval/cancel", {"job_id": task["job_id"]})["status"],
                                 "cancelling")
            finally:
                release.set()
            self.wait_for_blind("cancelled")

    def test_blind_multiturn_upload_and_reimport_via_http(self):
        private = "本轮题面仅保存在内存 4a3f"
        sql = "SELECT 3819 /* 本轮参考标记 */"
        fixture = {"groups": [{"id": private, "turns": [
            {"question": "请选择口径", "expected_status": "clarified"},
            {"question": private, "expected_status": "answered", "clarification_choice": {"metric_id": "sample"},
             "turn_id": "t_pending", "expected_sql": sql, "expected_rows": [[3819]]},
            {"question": "继续核对", "expected_status": "answered", "expected_rows": [[3819]]},
        ]}]}

        def runner(question, *, session, eval_mode, clarification_choice=None, turn_id=None, **options):
            self.assertTrue(eval_mode)
            if question == "请选择口径":
                return {"status": "clarified", "answer_text": "请确认",
                        "session": {"turns": [{"turn_id": "t_pending", "status": "clarified"}]}}
            if question == private:
                self.assertEqual(clarification_choice, {"metric_id": "sample"})
                self.assertEqual(turn_id, "t_pending")
                self.assertEqual(session["turns"][0]["status"], "clarified")
                return {"status": "answered", "sql": sql, "rows": [[3819]], "verification": {"status": "passed"},
                        "session": {"turns": [{"turn_id": "t_pending", "status": "answered"}]}}
            self.assertEqual(session["turns"][0]["status"], "answered")
            self.assertIsNone(turn_id)
            return {"status": "clarified", "answer_text": "再次确认"}

        path = "/api/v3/blind-eval"
        with patch.object(app.blind_eval_runner, "_load_query_runner", return_value=runner):
            self.assertEqual(self.read(f"{path}/start", {"benchmark": fixture})["benchmark_mode"], "multi_turn")
            state = self.wait_for_blind("finished")
        self.assertEqual(state["summary"]["groups_passed"], 0)
        self.assertEqual(state["summary"]["turns_passed"], 2)
        self.assertEqual(state["summary"]["turn_accuracy"], 2 / 3)
        self.assertEqual(state["error_labels"]["false_clarify"], "误反问")
        self.assertEqual(self.read(f"{path}/details")["details"][1]["question"]["question"], private)
        archive = self.read(f"{path}/export?format=json")
        self.assertEqual(archive["summary"]["error_distribution"], {"false_clarify": 1})
        status, _, body = self.request(f"{path}/export")
        self.assertEqual(status, 200)
        book = load_workbook(BytesIO(body), read_only=True)
        self.addCleanup(book.close)
        cells = list(book.active.values)
        self.assertIn(("全量", "误反问", 1), cells)
        for data in (json.dumps(archive, ensure_ascii=False), str(cells)):
            self.assertNotIn(private, data)
            self.assertNotIn(sql, data)
        restored = self.read(f"{path}/start", {"benchmark": archive})
        self.assertEqual(restored["status"], "imported")
        self.assertEqual(restored["summary"], state["summary"])
        self.assertEqual(self.read(f"{path}/details")["details"], [])
        self.assertEqual(list(self.runs.iterdir()), [])
        self.assertEqual(list(self.logs.iterdir()), [])

    def test_distractor_evaluates_only_in_memory(self):
        before = {path.name: path.read_bytes() for path in self.catalog.glob("*.json")}
        data = self.read("/api/v3/distractor-eval", {"tables": {"test_decoy": {
            "name": "占位干扰表", "description": "网页测试临时目录", "aliases": [], "fields": {},
        }}, "scope": "phase1"})
        self.assertEqual(data["distractor_count"], 1)
        self.assertIn("baseline_table_recall", data)
        self.assertTrue(data["per_question_summary"])
        self.assertEqual({path.name: path.read_bytes() for path in self.catalog.glob("*.json")}, before)
        self.assertEqual(list(self.runs.iterdir()), [])

    def test_audit_filters_and_web_detail_redaction(self):
        secret = "web-test-audit-secret"
        completion = {"model": "local-test", "usage": {"prompt_tokens": 3, "completion_tokens": 4},
                      "content": f"正文 {secret}",
                      "tool_calls": [{"type": "function", "function": {
                          "name": "test_tool", "arguments": json.dumps({"example": secret}),
                      }}]}
        config = {"model": "local-test", "api_key": secret}

        def run(question, *, llm_caller, **options):
            llm_caller("入口判定", question, [
                {"role": "user", "content": f"提示 {secret}"},
                {"role": "assistant", "content": "测试回复", "reasoning_content": "内部推理不纳入调用详情"},
            ], config=config)
            return {"status": "answered"}

        with patch.object(app.pipeline, "run_query_v3", side_effect=run), patch.object(
            app.llm_audit, "request_chat_completion", return_value=completion,
        ):
            self.read("/api/v3/query", {"question": "检查日志"})
        rows = self.read("/api/v3/llm-logs?limit=1&status=success")["logs"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["stage"], "入口判定")
        self.assertEqual(rows[0]["prompt_tokens"], 3)
        self.assertIn("********", rows[0]["messages"][0]["content"])
        self.assertIn("tool_arguments", rows[0])
        self.assertNotIn(secret, json.dumps(rows))
        self.assertNotIn("reasoning_content", json.dumps(rows))
        self.assertNotIn("messages", next(self.logs.glob("*.jsonl")).read_text())
        self.assertEqual(self.read("/api/v3/llm-logs?stage=missing")["logs"], [])
        self.read("/api/v3/llm-logs?limit=bad", status=400)


if __name__ == "__main__":
    unittest.main()
