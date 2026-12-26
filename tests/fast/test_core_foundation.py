from __future__ import annotations

import io
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event, Thread
from urllib.error import HTTPError
from unittest.mock import patch

import llm_audit
import model_config
import security_policy
from db_connector import QueryContext, QueryTimeoutError, SQLiteConnector, guarded_readonly_db
from project_paths import DEFAULT_AS_OF, SECURITY_BASELINE_PATH
from security_policy import SQLExecutionError, SecurityViolationError
from time_resolver import normalize_period_bounds, resolve_time_expression


class TestSQLiteFoundation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.db_path = self.directory / "示例 #1?.db"
        self.connector = SQLiteConnector(self.db_path, sensitive={("samples", "private_note")})
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executescript("""
                CREATE TABLE samples (
                    id INTEGER PRIMARY KEY,
                    observed_at TEXT,
                    phone_masked TEXT,
                    private_note TEXT,
                    CHECK (length(private_note) > 0)
                );
                CREATE TABLE labels (
                    id INTEGER PRIMARY KEY,
                    label TEXT,
                    FOREIGN KEY (id) REFERENCES samples(id)
                );
                CREATE TABLE blank (observed_at TEXT);
                CREATE VIEW sample_view AS SELECT id, phone_masked FROM samples;
                INSERT INTO samples VALUES
                    (1, '2026-12-31T09:30:00', '示例一', '内部一'),
                    (2, '2027-01-15 23:59:59', '示例二', '内部二'),
                    (3, '2027-01-16', '示例三', '内部三'),
                    (4, NULL, '示例四', '内部四');
                INSERT INTO labels VALUES (1, '甲'), (2, '乙');
                INSERT INTO blank VALUES (NULL), ('2027-01-16');
            """)

    def test_baseline_and_catalog_precedence(self):
        baseline = security_policy.load_security_baseline()
        self.assertEqual(baseline, json.loads(SECURITY_BASELINE_PATH.read_text(encoding="utf-8")))
        self.assertEqual(security_policy.core_sensitive_columns(), frozenset({
            "phone_masked", "id_card_masked", "bank_card_masked", "email_masked", "contact_phone_masked",
        }))
        baseline["immutable_sensitive_columns"].clear()
        self.assertIn("phone_masked", security_policy.core_sensitive_columns())

        legacy = self.directory / "ontology" / "obda_mappings_v2.json"
        legacy.parent.mkdir()
        legacy.write_text(json.dumps({"classes": {
            "Example": {"table": "SAMPLES", "fields": {
                "different_key": {"column": "PRIVATE_NOTE", "sensitive": True},
            }},
        }}), encoding="utf-8")
        entities = self.directory / "entities.json"
        with patch.object(security_policy, "LEGACY_V2_PLATFORM_DIR", self.directory):
            initial = security_policy.effective_sensitive_columns(entities_path=entities)
            self.assertIn(("samples", "private_note"), initial)
            self.assertIn(("*", "phone_masked"), initial)
            entities.write_text(json.dumps({"tables": {
                "SAMPLES": {"fields": {
                    "observed_at": {"status": "sensitive", "sensitive": False},
                    "phone_masked": {"status": "active", "sensitive": False},
                }},
            }}), encoding="utf-8")
            overridden = security_policy.effective_sensitive_columns(entities_path=entities)
            self.assertIn(("samples", "observed_at"), overridden)
            self.assertNotIn(("samples", "private_note"), overridden)
            self.assertTrue(security_policy.is_sensitive_column("samples", "PHONE_MASKED", sensitive=overridden))
            entities.write_text("{}", encoding="utf-8")
            with self.assertRaises(SecurityViolationError):
                security_policy.effective_sensitive_columns(entities_path=entities)
        security_policy.clear_sensitive_cache()

    def test_sql_detection_and_execution_block_the_same_violations(self):
        prohibited = {
            "写入": "INSERT INTO samples(id) VALUES (10)",
            "删除": "DELETE FROM samples",
            "更新": "UPDATE samples SET observed_at = NULL",
            "带公共表表达式的写入": "WITH x AS (SELECT 1) DELETE FROM samples",
            "结构变更": "CREATE TABLE extra (x TEXT)",
            "删除表": "DROP TABLE samples",
            "管理指令": "PRAGMA table_info(samples)",
            "挂接": "ATTACH DATABASE ':memory:' AS extra",
            "多条语句": "SELECT 1; /* 分隔 */ SELECT 2",
            "多个分号": "SELECT 1;;",
            "自然连接": "SELECT a.id FROM samples a NATURAL JOIN labels",
            "修饰的自然连接": "SELECT a.id FROM samples a LEFT NATURAL JOIN labels",
            "隐式连接条件": "SELECT a.id FROM samples a JOIN labels USING (id)",
            "扩展": "SELECT load_extension('example')",
            "核心敏感列": "SELECT \"PhOnE_MaSkEd\" FROM samples",
            "目录附加列": "SELECT id FROM samples WHERE [private_note] = ?",
            "星号": "SELECT * FROM samples",
            "限定星号": "SELECT a.* FROM samples a",
            "嵌套星号": "WITH v AS (SELECT * FROM samples) SELECT id FROM v",
            "视图敏感列": "SELECT * FROM sample_view",
            "结构目录": "SELECT sql FROM sqlite_master",
        }
        for kind, sql in prohibited.items():
            with self.subTest(kind=kind):
                violations = security_policy.detect_sql_security_violations(
                    sql, db_path=self.db_path, sensitive={("samples", "private_note")},
                )
                self.assertTrue(violations)
                with self.assertRaises(SecurityViolationError):
                    self.connector.execute_readonly(sql)
        self.assertEqual(self.connector.execute_readonly("SELECT count(*) FROM samples")["rows"], [[4]])

    def test_allowed_queries_and_bound_parameters(self):
        queries = {
            "SELECT 'a;b' AS marker; -- 末尾注释": [["a;b"]],
            "SELECT a.id FROM samples AS a JOIN labels AS b ON a.id = b.id ORDER BY a.id": [[1], [2]],
            "WITH v AS (SELECT id FROM samples) SELECT max(id) FROM v": [[4]],
            "SELECT * FROM labels ORDER BY id": [[1, "甲"], [2, "乙"]],
            "SELECT id FROM samples UNION ALL SELECT id FROM labels LIMIT 2": [[1], [2]],
        }
        for sql, rows in queries.items():
            with self.subTest(sql=sql):
                self.assertEqual(security_policy.detect_sql_security_violations(sql, db_path=self.db_path), [])
                self.assertEqual(self.connector.execute_readonly(sql)["rows"], rows)

        sql = "SELECT id AS key FROM samples WHERE id = ?1"
        self.assertEqual(security_policy.detect_sql_security_violations(sql, db_path=self.db_path), [])
        result = self.connector.execute_readonly(sql, (2,))
        self.assertEqual(result["columns"], ["key"])
        self.assertEqual(result["rows"], [[2]])
        self.assertIs(type(result["elapsed_ms"]), int)
        with self.assertRaises(SQLExecutionError):
            self.connector.execute_readonly("SELECT id FROM missing")
        with self.assertRaises(SQLExecutionError):
            self.connector.execute_readonly("SELECT FROM")

    def test_context_and_guarded_connection(self):
        context = QueryContext(denied_columns=frozenset({"SAMPLES.OBSERVED_AT"}))
        with self.assertRaises(SecurityViolationError):
            self.connector.execute_readonly("SELECT observed_at FROM samples", context=context)
        self.assertEqual(self.connector.execute_readonly("SELECT id FROM samples WHERE id = 1", context=context)["rows"], [[1]])
        with self.assertRaises(SecurityViolationError):
            self.connector.execute_readonly("SELECT 1", context=QueryContext(row_filters={"t": "x"}))
        with guarded_readonly_db(self.db_path, context=context) as db:
            with self.assertRaises(SecurityViolationError):
                db.execute("SELECT observed_at FROM samples")
            with self.assertRaises(SecurityViolationError):
                db.cursor().execute("SELECT a.id FROM samples a JOIN labels USING (id)")
            with self.assertRaises(SecurityViolationError):
                db.executescript("SELECT 1; SELECT 2;")
            self.assertEqual(db.execute("SELECT max(id) FROM samples").fetchone(), (4,))

    def test_row_limit_and_progress_timeout(self):
        sql = "SELECT id FROM samples ORDER BY id"
        self.assertEqual(self.connector.execute_readonly(sql, max_rows=0)["rows"], [])
        result = self.connector.execute_readonly(sql, max_rows=2)
        self.assertTrue(result["ok"])
        self.assertEqual(result["row_count"], 2)
        self.assertTrue(result["truncated"])
        self.assertFalse(self.connector.execute_readonly(sql, max_rows=4)["truncated"])
        recursive = (
            "WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < 6000) "
            "SELECT n FROM seq"
        )
        result = self.connector.execute_readonly(recursive, max_rows=6000)
        self.assertEqual(result["row_count"], 5000)
        self.assertTrue(result["truncated"])
        heavy = (
            "WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < 100000000) "
            "SELECT sum(n) FROM seq"
        )
        with self.assertRaisesRegex(QueryTimeoutError, "超时"):
            self.connector.execute_readonly(heavy, timeout_seconds=0.04)

    def test_physical_schema_foreign_keys_ddl_and_latest_dates(self):
        schema = self.connector.get_physical_schema()
        self.assertEqual(set(schema), {"samples", "labels", "blank"})
        self.assertIn("observed_at", {field["name"] for field in schema["samples"]})
        self.assertEqual(self.connector.get_foreign_keys(), [{
            "from_table": "labels", "from_column": "id", "to_table": "samples", "to_column": "id",
            "id": 0, "seq": 0,
        }])
        ddl = self.connector.get_database_ddl()
        self.assertIn("observed_at", ddl)
        self.assertNotIn("phone_masked", ddl)
        self.assertNotIn("private_note", ddl)
        self.assertIn("private_note", self.connector.get_database_ddl(filter_sensitive=False))
        with closing(sqlite3.connect(":memory:")) as rebuilt:
            rebuilt.executescript(ddl)
        time_columns = {"samples": "observed_at", "blank": "observed_at"}
        self.assertEqual(self.connector.get_table_max_dates(time_columns), {"samples": "2027-01-15", "blank": None})
        self.assertEqual(self.connector.get_table_max_dates(time_columns, "2027-01-16"), {
            "samples": "2027-01-16", "blank": "2027-01-16",
        })
        self.assertEqual(self.connector.get_table_max_dates({"samples": "observed_at"}, "2026-12-31"), {
            "samples": "2026-12-31",
        })
        with self.assertRaises(SQLExecutionError):
            self.connector.get_table_max_dates({"samples": "missing"})
        self.assertEqual(security_policy.sql_identifier('a"b'), '"a""b"')

    def test_ddl_removes_sensitive_foreign_reference_and_preserves_local_column(self):
        ddl = security_policy.filter_sensitive_ddl("""
            CREATE TABLE target (id INTEGER, restricted TEXT);
            CREATE TABLE source (local_key TEXT REFERENCES target(restricted), note TEXT);
        """, sensitive={("target", "restricted")})
        self.assertNotIn("restricted", ddl)
        self.assertIn("local_key", ddl)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(ddl)


class TestModelConfiguration(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dotenv = Path(temporary.name) / ".env"
        self.config_path = Path(temporary.name) / "model_provider.json"
        patches = [
            patch.object(model_config, "DOTENV_PATH", self.dotenv),
            patch.object(model_config, "MODEL_CONFIG_PATH", self.config_path),
            patch.dict(os.environ, {}, clear=True),
        ]
        for fixture in patches:
            fixture.start()
            self.addCleanup(fixture.stop)

    def test_defaults_save_and_mask_secrets(self):
        config = model_config.load_config()
        self.assertEqual(config["model"], "deepseek-flash")
        self.assertEqual(config["thinking_mode"], "disabled")
        self.assertEqual(set(model_config.MODEL_PROVIDER_PRESETS), {
            "deepseek", "dashscope", "zhipu", "moonshot", "openai", "custom",
        })
        self.dotenv.write_text("# 保留备注\nOTHER='原有配置'\n", encoding="utf-8")
        key, embedding_key = "test-secret-1234", "embedding-secret-9876"
        result = model_config.save_model_config({
            "provider": "custom", "base_url": "https://models.example/v1/", "model": "test-model",
            "api_key_env": "TEST_MODEL_TOKEN", "api_key": key,
            "timeout_seconds": 3.5, "thinking_mode": "enabled",
            "embedding_model": "embedding-test", "embedding_base_url": "https://embedding.example/v1",
            "embedding_api_key_env": "TEST_EMBEDDING_TOKEN", "embedding_api_key": embedding_key,
        })
        self.assertTrue(result["configured"])
        self.assertEqual(result["api_key_masked"], model_config.mask_api_key(key))
        self.assertTrue(result["embedding_api_key_present"])
        for secret in (key, embedding_key):
            self.assertNotIn(secret, repr(result))
            self.assertNotIn(secret, self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(model_config.read_api_key_env("TEST_MODEL_TOKEN"), key)
        self.assertEqual(model_config.read_api_key_env("TEST_EMBEDDING_TOKEN"), embedding_key)
        self.assertEqual(model_config.read_api_key_env("OTHER"), "原有配置")
        self.assertEqual(model_config.load_config()["base_url"], "https://models.example/v1")
        self.assertEqual(stat.S_IMODE(self.dotenv.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode), 0o600)
        model_config.save_model_config({"api_key": result["api_key_masked"], "thinking_mode": "disabled"})
        self.assertEqual(model_config.read_api_key_env("TEST_MODEL_TOKEN"), key)

    def test_invalid_configuration_and_connection_mock(self):
        for payload in (
            {"provider": "invalid"}, {"base_url": "https://key:secret@models.example"},
            {"thinking_mode": "invalid"}, {"timeout_seconds": float("inf")}, {"api_key": "x\ny"},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                model_config.save_model_config(payload)
        with patch.object(llm_audit, "request_chat_completion", return_value={"content": "连接成功"}) as request:
            result = model_config.test_model_connection({"api_key": "temporary-connection-key"})
        self.assertTrue(result["ok"])
        self.assertNotIn("temporary-connection-key", repr(result))
        self.assertEqual(request.call_args.kwargs["config"]["api_key"], "temporary-connection-key")
        self.assertFalse(self.config_path.exists())
        self.assertFalse(self.dotenv.exists())

    def test_failed_config_write_restores_dotenv(self):
        original = "AI_QUERY_LAB_API_KEY=existing-mock-key\n"
        self.dotenv.write_text(original, encoding="utf-8")
        real_write = model_config._atomic_write

        def fail_config_write(path, text):
            if path == self.config_path:
                raise OSError("模拟配置写入失败")
            real_write(path, text)

        with patch.object(model_config, "_atomic_write", side_effect=fail_config_write):
            with self.assertRaisesRegex(ValueError, "无法保存模型配置"):
                model_config.save_model_config({"api_key": "new-mock-key-1234"})
        self.assertEqual(self.dotenv.read_text(encoding="utf-8"), original)
        self.assertFalse(self.config_path.exists())

    def test_json_extraction_and_repair(self):
        valid = '{"说明":"标点 ,} 和 \\"引号\\"", "flag": true}'
        parsed, meta = model_config.parse_json_with_meta(valid)
        self.assertEqual(parsed, {"说明": '标点 ,} 和 "引号"', "flag": True})
        self.assertFalse(meta["repaired"])
        repaired, meta = model_config.parse_json_with_meta(
            '```json\n{“说明”: “今天”, "items": [1, 2,],}\n```',
        )
        self.assertEqual(repaired, {"说明": "今天", "items": [1, 2]})
        self.assertTrue(meta["repaired"])
        self.assertEqual(model_config.parse_json('说明：{"说明":"他说"好"。",}\n结束。'), {"说明": '他说"好"。'})
        self.assertEqual(model_config.parse_json('{"说明":"首行\n次行"}'), {"说明": "首行\n次行"})
        with self.assertRaisesRegex(ValueError, "JSON"):
            model_config.parse_json("没有有效结果")
        with self.assertRaisesRegex(ValueError, "JSON"):
            model_config.parse_json('{"incomplete": {"value": 1}')


class TestLLMAudit(unittest.TestCase):
    KEY = "mock-completion-key-1234"
    MESSAGES = [{"role": "user", "content": "请调用示例工具"}]
    TOOL = {"type": "function", "function": {"name": "read_sample", "parameters": {"type": "object"}}}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.logs = Path(temporary.name) / "llm_calls"
        paths = patch.object(llm_audit, "LLM_LOGS_DIR", self.logs)
        paths.start()
        self.addCleanup(paths.stop)
        self.config = {
            "provider": "custom", "base_url": "https://models.example/v1",
            "model": "sample-model", "timeout_seconds": 2,
            "api_key_env": "MOCK_MODEL_KEY", "api_key": self.KEY,
        }

    def response(self):
        return io.BytesIO(json.dumps({
            "model": "sample-model",
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {
                    "content": None,
                    "reasoning_content": "需要调用工具",
                    "tool_calls": [{
                        "id": "call_1", "type": "function",
                        "function": {"name": "read_sample", "arguments": '{"id": 7}'},
                    }],
                },
            }],
            "usage": {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9,
                      "completion_tokens_details": {"reasoning_tokens": 2}},
        }).encode("utf-8"))

    def http_error(self, status, message):
        return HTTPError(self.config["base_url"], status, "模拟错误", {}, io.BytesIO(message.encode("utf-8")))

    def test_mock_tool_call_and_audit_redaction(self):
        with patch.object(llm_audit, "urlopen", return_value=self.response()) as urlopen:
            with llm_audit.capture_llm_calls() as calls, llm_audit.capture_prompt_sections(
                "工具描述", {"prompt": "凭据 " + self.KEY},
            ):
                result = llm_audit.call_llm_audited(
                    "示例：" + self.KEY, "问题 " + self.KEY, self.MESSAGES, config=self.config,
                    tools=[self.TOOL], tool_choice="auto", response_format={"type": "json_object"},
                    max_tokens=100, temperature=0.2,
                )

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://models.example/v1/chat/completions")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + self.KEY)
        body = json.loads(request.data)
        self.assertEqual(body["tools"], [self.TOOL])
        self.assertEqual(body["tool_choice"], "auto")
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertEqual(body["max_tokens"], 100)
        self.assertEqual(body["temperature"], 0.2)
        self.assertEqual(result["content"], "")
        self.assertEqual(result["reasoning_content"], "需要调用工具")
        self.assertEqual(result["finish_reason"], "tool_calls")
        self.assertEqual(result["tool_calls"][0]["function"]["arguments"], '{"id": 7}')
        self.assertEqual(result["raw_message"]["tool_calls"], result["tool_calls"])
        self.assertEqual(calls[0]["prompt_sections"][0]["sections"]["prompt"], "凭据 ********")
        self.assertNotIn(self.KEY, repr(calls))
        records = llm_audit.read_recent_llm_logs(stage="示例：********", status="success")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["reasoning_tokens"], 2)
        self.assertEqual(records[0]["tool_calls"][0]["name"], "read_sample")
        self.assertIs(type(records[0]["elapsed_ms"]), int)
        self.assertNotIn("prompt_sections", records[0])
        self.assertNotIn(self.KEY, next(self.logs.glob("*.jsonl")).read_text(encoding="utf-8"))

    def test_thinking_fallback_and_transient_retry_cap(self):
        failures = [
            self.http_error(400, '{"error":{"message":"Unknown field thinking"}}'),
            self.http_error(429, "请求太多"), self.http_error(503, "暂时不可用"),
        ]
        config = {**self.config, "base_url": "https://models.example/chat/completions/"}
        with patch.object(llm_audit, "urlopen", side_effect=[*failures, self.response()]) as urlopen, \
                patch.object(llm_audit, "sleep") as sleep:
            llm_audit.request_chat_completion(self.MESSAGES, config=config, thinking_mode="enabled")
        requests = [call.args[0] for call in urlopen.call_args_list]
        self.assertTrue(all(request.full_url == "https://models.example/chat/completions" for request in requests))
        self.assertEqual(json.loads(requests[0].data)["thinking"], {"type": "enabled"})
        self.assertTrue(all("thinking" not in json.loads(request.data) for request in requests[1:]))
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.25, 0.5])

        too_many = [self.http_error(429, self.KEY) for _ in range(3)]
        with patch.object(llm_audit, "urlopen", side_effect=too_many) as urlopen, patch.object(llm_audit, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "HTTP 429") as failure:
                llm_audit.call_llm_audited("重试", "示例", self.MESSAGES, config=self.config)
        self.assertNotIn(self.KEY, str(failure.exception))
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual(llm_audit.read_recent_llm_logs(status="error")[0]["stage"], "重试")

    def test_blind_simulation_does_not_create_logs(self):
        marker = "合成隔离题目文本"
        with patch.object(llm_audit, "urlopen", return_value=self.response()):
            with llm_audit.suppress_audit_disk_logging(), llm_audit.capture_llm_calls() as calls:
                llm_audit.call_llm_audited(
                    "隔离演练", marker, [{"role": "user", "content": marker}], config=self.config,
                )
        self.assertEqual(calls[0]["question"], marker)
        self.assertFalse(self.logs.exists())
        self.assertEqual(llm_audit.read_recent_llm_logs(), [])

    def test_cancellation_before_request_and_during_wait(self):
        cancelled = Event()
        cancelled.set()
        with patch.object(llm_audit, "urlopen") as urlopen:
            with llm_audit.cancel_chat_requests_on(cancelled):
                with self.assertRaisesRegex(llm_audit.ChatCompletionCancelled, "已取消"):
                    llm_audit.call_llm_audited("预先取消", "", self.MESSAGES, config=self.config)
            urlopen.assert_not_called()
        self.assertEqual(llm_audit.read_recent_llm_logs(status="cancelled")[0]["stage"], "预先取消")

        started, released, finished = Event(), Event(), Event()
        cancelled.clear()

        def block_request(*args, **kwargs):
            started.set()
            released.wait(2)
            finished.set()
            return self.response()

        def cancel_after_request_starts():
            if started.wait(2):
                cancelled.set()

        thread = Thread(target=cancel_after_request_starts)
        thread.start()
        try:
            with patch.object(llm_audit, "urlopen", side_effect=block_request):
                with self.assertRaises(llm_audit.ChatCompletionCancelled):
                    llm_audit.request_chat_completion(self.MESSAGES, config=self.config, cancel_event=cancelled)
                self.assertTrue(started.is_set())
                self.assertFalse(finished.is_set())
        finally:
            released.set()
            thread.join(timeout=2)
            self.assertTrue(finished.wait(2))


class TestTimeResolver(unittest.TestCase):
    def assert_period(self, expression, start, end, *, as_of=DEFAULT_AS_OF, future=False, crosses=False, mode="range"):
        result = normalize_period_bounds(expression, as_of)
        self.assertIsNotNone(result, expression)
        self.assertEqual(result["raw_text"], expression)
        self.assertEqual(result["start"], start)
        self.assertEqual(result["end_exclusive"], end)
        self.assertEqual(result["time_mode"], mode)
        self.assertEqual(result["as_of"], as_of)
        self.assertEqual(result["is_future"], future)
        self.assertEqual(result["crosses_as_of"], crosses)
        self.assertTrue(result["description"])

    def test_absolute_year_half_quarter_and_month(self):
        periods = {
            "2025年": ("2025-01-01", "2026-01-01"),
            "2026年全年": ("2026-01-01", "2027-01-01"),
            "2026年上半年": ("2026-01-01", "2026-07-01"),
            "2025年下半年": ("2025-07-01", "2026-01-01"),
            "2026年Q2": ("2026-04-01", "2026-07-01"),
            "2026年q2": ("2026-04-01", "2026-07-01"),
            "2026年第二季度": ("2026-04-01", "2026-07-01"),
            "2026年二季度": ("2026-04-01", "2026-07-01"),
            "2026年2季度": ("2026-04-01", "2026-07-01"),
            "2026年四季度": ("2026-10-01", "2027-01-01"),
            "2026年11月": ("2026-11-01", "2026-12-01"),
            "2026-11": ("2026-11-01", "2026-12-01"),
            "2024年2月": ("2024-02-01", "2024-03-01"),
        }
        for expression, bounds in periods.items():
            with self.subTest(expression=expression):
                self.assert_period(expression, *bounds)
        for expression in ("第二季度", "二季度", "2季度", "Q2"):
            with self.subTest(expression=expression):
                self.assert_period(expression, "2027-04-01", "2027-07-01", future=True)
        self.assert_period("四季度", "2027-10-01", "2028-01-01", future=True)
        self.assert_period("2027年2月", "2027-02-01", "2027-03-01", future=True)

    def test_relative_ranges_and_snapshot(self):
        periods = {
            "去年": ("2026-01-01", "2027-01-01", False),
            "今年": ("2027-01-01", "2028-01-01", True),
            "上个月": ("2026-12-01", "2027-01-01", False),
            "上月": ("2026-12-01", "2027-01-01", False),
            "本月": ("2027-01-01", "2027-02-01", True),
            "这个月": ("2027-01-01", "2027-02-01", True),
            "上季度": ("2026-10-01", "2027-01-01", False),
            "上个季度": ("2026-10-01", "2027-01-01", False),
            "本季度": ("2027-01-01", "2027-04-01", True),
            "这季度": ("2027-01-01", "2027-04-01", True),
            "上周": ("2027-01-04", "2027-01-11", False),
            "最近 3 天": ("2027-01-13", "2027-01-16", False),
            "最近 一 天": ("2027-01-15", "2027-01-16", False),
            "最近 2 个月": ("2026-11-16", "2027-01-16", False),
        }
        for expression, (start, end, crosses) in periods.items():
            with self.subTest(expression=expression):
                self.assert_period(expression, start, end, crosses=crosses)
        for expression in ("截至目前", "截至观测日", "现在"):
            with self.subTest(expression=expression):
                self.assert_period(expression, "2027-01-15", "2027-01-16", mode="as_of_snapshot")
        self.assert_period("今年以来", "2027-01-01", "2027-01-16", mode="up_to_as_of")

    def test_future_starts_after_observation_and_custom_as_of(self):
        self.assert_period("接下来 3 天", "2027-01-16", "2027-01-19", future=True)
        self.assert_period("接下来2个月", "2027-01-16", "2027-03-16", future=True)
        for expression in ("接下来月份", "接下来的月份", "剩余月份", "接下来/剩余月份"):
            with self.subTest(expression=expression):
                self.assert_period(expression, "2027-01-16", "2028-01-01", future=True)
        self.assert_period("上月", "2024-02-01", "2024-03-01", as_of="2024-03-01")
        self.assert_period("最近两天", "2024-02-29", "2024-03-02", as_of="2024-03-01")
        self.assert_period("接下来一天", "2024-02-29", "2024-03-01", as_of="2024-02-28", future=True)

    def test_multiple_unrecognized_and_invalid_expressions(self):
        results = resolve_time_expression("比较去年与本月，再看接下来 2 天。")
        self.assertEqual([item["raw_text"] for item in results], ["去年", "本月", "接下来 2 天"])
        self.assertIsNone(normalize_period_bounds("去年与本月"))
        self.assertIsNone(normalize_period_bounds("没有可识别的时间"))
        self.assertIsNone(normalize_period_bounds("2026年13月"))
        self.assertIsNone(normalize_period_bounds("最近0天"))
        with self.assertRaisesRegex(ValueError, "观测日"):
            resolve_time_expression("上月", "2027-02-29")


if __name__ == "__main__":
    unittest.main()
