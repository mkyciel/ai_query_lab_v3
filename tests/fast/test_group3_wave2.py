"""验收组 3 第二波的查询展示、会话承接和公开评分契约。"""

import json
import sqlite3
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from catalog.store import CatalogStore
from chart_recommender import build_caliber_card
from db_connector import SQLiteConnector
from eval_scoring import evaluate_sql_value, score_v3_item
from pipeline import run_query_v3
from presenter import build_query_conditions_summary, present_result
from project_paths import EVAL_RUNS_DIR, WEB_DIR
from session_store import SessionStore, _turn_context, rewrite_followup_question, update_session_snapshot
from tools import run_phase1_eval
from verifier import verify_before_delivery

from tests.fast.test_pipeline import _response, _tool


_AS_OF = "2026-10-15"
_JSC = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")
_HINTS = [
    {"type": "unmapped_terms", "terms": ["自定义范围"], "message": "以下说法未在目录中精确对上：自定义范围。"},
    {"type": "inferred_metric_not_used", "metric_id": "loan_suc_amt", "message": "本次未采用入口推测的标准指标。"},
]


class Group3Wave2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = CatalogStore()

    def test_conditions_read_sql_range_enum_null_and_outer_group(self):
        checklist = {
            "time_conditions": [{"start": "2024-01-01", "end_exclusive": "2024-02-01"}],
            "filters": [{"field": "dwd_user_info.gender", "operator": "=", "value": "male"}],
            "group_by": [{"raw_text": "入口分组"}],
            "metrics": [{"metric_id": "user_reg_cnt", "user_confirmed": True}],
        }
        sql = """
            SELECT SUBSTR(u.register_time, 1, 7) AS period, COUNT(*)
            FROM dwd_user_info u JOIN dwd_credit_application c ON u.user_id = c.user_id
            WHERE u.register_time >= '2026-03-01' AND '2026-05-01' > u.register_time
              AND u.gender IN ('female', 'male') AND u.gender IS NOT NULL
              AND u.user_id = c.user_id AND (u.gender = 'other' OR c.user_id IS NULL)
            GROUP BY period
        """
        summary = build_query_conditions_summary(checklist, self.catalog, sql=sql, as_of=_AS_OF)
        for fragment in ("2026-03-01（含）至 2026-05-01（不含）（正式注册时间）", "登记性别属于女、男",
                         "登记性别不为空", "分组 正式注册时间（按月份）", f"观测日 {_AS_OF}", "已确认口径 注册用户数"):
            self.assertIn(fragment, summary)
        for fragment in ("2024-01-01", "入口分组", "登记性别=男", "other", "user_id"):
            self.assertNotIn(fragment, summary)

    def test_conditions_follow_single_source_and_skip_ambiguous_shapes(self):
        base = "SELECT register_time AS moment, gender FROM dwd_user_info"
        sql = (f"WITH events AS ({base} WHERE register_time BETWEEN '2026-01-01' AND '2026-02-15') "
               "SELECT strftime('%Y', moment) AS period, COUNT(*) FROM events WHERE gender IS NULL GROUP BY 1")
        summary = build_query_conditions_summary({}, self.catalog, sql=sql)
        for fragment in ("2026-01-01 至 2026-02-15（含两端）", "登记性别为空", "正式注册时间（按年份）"):
            self.assertIn(fragment, summary)
        quarter = ("SELECT printf('%s-Q%d', substr(register_time, 1, 4), "
                   "(CAST(substr(register_time, 6, 2) AS INTEGER) - 1) / 3 + 1) AS period, COUNT(*) "
                   "FROM dwd_user_info GROUP BY 1")
        self.assertIn("正式注册时间（按季度）", build_query_conditions_summary({}, self.catalog, sql=quarter))

        checklist = {"time_conditions": [{"time_mode": "as_of_snapshot", "as_of": _AS_OF}],
                     "filters": [{"raw_text": "入口草稿筛选"}]}
        self.assertIn(f"截至观测日（{_AS_OF}）", build_query_conditions_summary(checklist, self.catalog, sql=base))
        complex_sql = base + " WHERE register_time > date('now', '-7 days') OR gender = 'male'"
        for statement in (complex_sql, "SELECT FROM", base + "; SELECT 1"):
            summary = build_query_conditions_summary(checklist, self.catalog, sql=statement) or ""
            for fragment in ("截至观测日", "入口草稿筛选", "登记性别=男", "now"):
                self.assertNotIn(fragment, summary)

    def test_conditions_unwrap_cleaning_functions_and_display_exists(self):
        sql = """
            WITH loans AS (SELECT user_id FROM dwd_loan_application)
            SELECT COUNT(*) FROM dwd_user_info u
            WHERE LOWER(TRIM(u.gender)) IN ('female')
              AND CAST(COALESCE(NULLIF(RTRIM(u.gender), ''), 'male') AS TEXT) = 'female'
              AND EXISTS (SELECT 1 FROM loans l WHERE l.user_id = u.user_id)
              AND NOT (EXISTS (SELECT 1 FROM dwd_credit_application c WHERE c.user_id = u.user_id))
        """
        summary = build_query_conditions_summary({}, self.catalog, sql=sql)
        for fragment in ("登记性别属于女", "登记性别=女",
                         f"存在关联记录：{self.catalog.get_table('dwd_loan_application')['name']}",
                         f"不存在关联记录：{self.catalog.get_table('dwd_credit_application')['name']}"):
            self.assertIn(fragment, summary)
        self.assertNotIn("另有条件未列出", summary)

    def test_exists_conditions_and_result_grain_are_not_silently_dropped(self):
        name = self.catalog.get_table("dwd_repay_schedule")["name"]
        summary = build_query_conditions_summary({}, self.catalog, sql="""
            SELECT COUNT(*) FROM dwd_loan_application a WHERE EXISTS (
                SELECT 1 FROM dwd_repay_schedule r WHERE r.loan_apply_id = a.loan_apply_id AND r.overdue_days > 0)
        """)
        self.assertIn(f"存在关联记录：{name}（逾期天数>0）", summary)
        summary = build_query_conditions_summary({}, self.catalog, sql="""
            SELECT AVG(n) FROM (SELECT user_id, COUNT(*) AS n FROM dwd_loan_application GROUP BY user_id) t
        """)
        self.assertIn("分组 无", summary)

    def test_conditions_follow_cte_chain_and_display_month_bounds(self):
        sql = """
            WITH unused AS (SELECT * FROM dwd_user_info WHERE gender = 'other'),
            periods AS (
                SELECT SUBSTR(register_time, 1, 7) AS period, COUNT(*) AS n FROM dwd_user_info
                WHERE register_time >= '2026-01-01' AND register_time < '2027-01-01'
                  AND gender = 'female' GROUP BY 1
            ), changes AS (SELECT period, n, LAG(n) OVER (ORDER BY period) AS prev FROM periods)
            SELECT period, n, prev FROM changes WHERE {}
        """
        for condition, label in (
            ("period >= '2026-02' AND period < '2026-07'", "2026-02（含）至 2026-07（不含）"),
            ("period > '2026-02' AND period <= '2026-06'", "2026-02（不含）至 2026-06（含）"),
            ("period BETWEEN '2026-02' AND '2026-06'", "2026-02 至 2026-06（含两端）"),
            ("period = '2026-02'", "等于 2026-02"),
        ):
            with self.subTest(condition=condition):
                summary = build_query_conditions_summary({}, self.catalog, sql=sql.format(condition), as_of=_AS_OF)
                for fragment in (f"{label}（正式注册时间按月份）", "2026-01-01（含）至 2027-01-01（不含）",
                                 "筛选 登记性别=女", "分组 正式注册时间（按月份）", f"观测日 {_AS_OF}"):
                    self.assertIn(fragment, summary)
                self.assertNotIn("另有条件未列出", summary)
                self.assertNotIn("其他", summary)

    def test_conditions_warn_about_unsupported_where_and_having(self):
        statements = (
            "WITH q AS (SELECT * FROM dwd_user_info WHERE gender LIKE 'f%') SELECT COUNT(*) FROM q",
            "WITH q AS (SELECT COUNT(*) AS n FROM dwd_user_info HAVING COUNT(*) > 1) SELECT n FROM q",
            "SELECT COUNT(*) FROM dwd_user_info WHERE gender = 'female' OR gender IS NULL",
            "SELECT gender, COUNT(*) FROM dwd_user_info GROUP BY gender HAVING COUNT(*) > 1",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                summary = build_query_conditions_summary({}, self.catalog, sql=statement)
                self.assertTrue(summary.endswith("另有条件未列出，请查看 SQL"), summary)
                self.assertEqual(summary.count("另有条件未列出"), 1)

    def test_identifier_names_use_one_batched_lookup_and_preserve_raw_result(self):
        sql = """
            WITH counts AS (
                SELECT c.campaign_id AS activity, p.product_id AS product, COUNT(*) AS n
                FROM dwd_credit_application c JOIN dim_loan_product p ON p.product_id = c.product_id
                WHERE c.campaign_id IS NOT NULL GROUP BY 1, 2 LIMIT 3
            ) SELECT activity, product, n FROM counts
        """
        connector = self.catalog.db_connector
        execution = connector.execute_readonly(sql)
        rows = execution["rows"]
        self.assertTrue(rows)
        raw = [row[:] for row in rows]
        verification = {"passed": True, "level": "passed", "checklist_notices": []}
        self.catalog.get_table_max_dates()
        with patch.object(connector, "execute_readonly", wraps=connector.execute_readonly) as execute:
            result = present_result({"status": "answered", "sql": sql, "verification": verification,
                                     "execution_result": execution}, self.catalog)
        execute.assert_called_once()
        lookup_sql, parameters = execute.call_args.args
        self.assertEqual(set(parameters), {value for row in rows for value in row[:2]})
        self.assertEqual(lookup_sql.count("?"), len(parameters))
        self.assertEqual(result["sql"], sql)
        self.assertEqual(result["verification_badge"], "已核实")
        self.assertEqual(verification, {"passed": True, "level": "passed", "checklist_notices": []})
        self.assertIs(result["rows"], rows)
        self.assertEqual(rows, raw)
        for row, formatted in zip(rows, result["formatted_rows"]):
            for value, display in zip(row[:2], formatted[:2]):
                self.assertTrue(display.startswith(f"{value}（") and display.endswith("）"), display)

    def test_identifier_names_leave_selected_names_missing_matches_and_large_batches_alone(self):
        sql = "SELECT campaign_id, COUNT(*) AS n FROM dim_mkt_campaign GROUP BY 1"
        state = {"status": "answered", "sql": sql, "execution_result": {
            "columns": ["campaign_id", "n"], "rows": [["假设不存在的编号", 1]],
        }}
        result = present_result(state, self.catalog)
        self.assertEqual(result["formatted_rows"], [["假设不存在的编号", "1"]])
        named_sql = "SELECT campaign_id, campaign_name FROM dim_mkt_campaign LIMIT 1"
        named_result = self.catalog.db_connector.execute_readonly(named_sql)
        state["execution_result"]["rows"] = [[str(index), 1] for index in range(501)]
        with patch.object(self.catalog.db_connector, "execute_readonly", wraps=self.catalog.db_connector.execute_readonly) as execute:
            named = present_result({**state, "sql": named_sql, "execution_result": named_result}, self.catalog)
            large = present_result(state, self.catalog)
        execute.assert_not_called()
        self.assertEqual(named["formatted_rows"], named["rows"])
        self.assertEqual(large["formatted_rows"][0], ["0", "1"])

    def test_presenter_keeps_hints_separate_and_removes_stale_metric(self):
        result = present_result({
            "status": "answered", "sql": "SELECT COUNT(*) FROM dwd_user_info WHERE gender = 'female'",
            "answer_text": "42", "checklist": {"metrics": [{"metric_id": "loan_suc_amt", "match": "inferred"}]},
            "verification": {"passed": True, "advisory_hints": [*_HINTS, dict(_HINTS[0])]},
            "execution_result": {"columns": ["val"], "rows": [[42]]},
        }, self.catalog, as_of=_AS_OF)
        self.assertEqual(result["answer_text"], "42")
        self.assertEqual(result["advisory_hints"], _HINTS)
        self.assertIn("登记性别=女", result["query_conditions_summary"])
        self.assertEqual(result["caliber_card"]["metrics"], [])
        self.assertEqual(result["metric_summary"], [])
        self.assertEqual(result["caliber_card"]["sources"][0]["table"], "dwd_user_info")

    def test_display_and_chart_only_use_metrics_adopted_by_the_sql(self):
        metric_id = "loan_suc_amt"
        card = self.catalog.get_metric(metric_id)
        metric = {"metric_id": metric_id, "match": "inferred"}
        unrelated = "SELECT COUNT(*) AS val FROM dwd_user_info"
        same_table_count = ("WITH counts AS (SELECT COUNT(disbursed_amount) AS n FROM dwd_loan_application) "
                            "SELECT n AS val FROM counts")
        adopted = "SELECT SUM(disbursed_amount) AS val FROM dwd_loan_application"
        for sql, hints, stale, expected in ((unrelated, [], [], False), (same_table_count, _HINTS, [], False),
                                            (same_table_count, [], [metric_id], False), (adopted, [], [], True)):
            with self.subTest(sql=sql, hints=hints, stale=stale):
                result = present_result({
                    "status": "answered", "sql": sql,
                    "checklist": {"metrics": [metric]},
                    "verification": {"passed": True, "advisory_hints": hints, "unused_inferred_metrics": stale},
                    "execution_result": {"columns": ["val"], "rows": [[42]]},
                }, self.catalog, as_of=_AS_OF)
                self.assertEqual(result["display_columns"] == [card["name"]], expected)
                self.assertEqual(result["chart_spec"]["unit"] == card["unit"], expected)
                self.assertEqual(result["formatted_rows"], [["42.00" if expected else "42"]])
                self.assertEqual(bool(result["caliber_card"]["metrics"]), expected)

    def test_nonfinite_formal_submission_serializes_through_public_response(self):
        connector = SQLiteConnector()
        sql = "SELECT 1e999 AS val"
        caller = Mock(side_effect=[_response('{"intent":"data_query","metrics":[{"raw_text":"数值"}]}'),
                                   _response(calls=[_tool("submit_answer", sql)])])
        result = run_query_v3("计算数值", catalog=self.catalog, connector=connector, eval_mode=True, llm_caller=caller)
        self.assertTrue(result["first_submit_passed"])
        self.assertFalse(result["retry_passed"])
        self.assertEqual(result["rows"], [[None]])
        self.assertEqual(result["formatted_rows"], [["非有限数值"]])
        self.assertNotIn("formal_submissions", result)
        json.dumps(result, ensure_ascii=False, allow_nan=False)

    @unittest.skipUnless(_JSC.is_file(), "当前环境没有 JavaScriptCore 命令行")
    def test_answer_card_renders_both_advisories_after_the_answer(self):
        source = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        render = source[source.index("  function renderAnswer"):source.index("  function syncSessionControls")]
        script = """
          const el = (tag, props, ...children) => ({tag, props, children: children.flat(Infinity)});
          const trace = {routes: {}, outcome: () => null};
          const clarificationView = () => null, resultView = () => ({tag: "table"});
          const caliberView = () => null, answerFeedback = () => null;
        """ + render + f"\nconst hints = {json.dumps(_HINTS, ensure_ascii=False)};\n" + """
          const data = {answer_text: "42", advisory_hints: hints};
          const children = renderAnswer(data, 0).children;
          const answer = children.findIndex(node => node?.props?.class === "answer-text");
          const block = children[answer + 1];
          if (children[answer].children[0] !== "42" || block.props.class !== "notice warn" ||
              block.children[0].children.map(item => item.children[0]).join() !== hints.map(hint => hint.message).join() ||
              children.findIndex(node => node?.tag === "table") <= answer + 1) {
            throw new Error("页面提示应完整显示在答案下方、结果表上方");
          }
          if (renderAnswer({...data, advisory_hints: []}, 0).children.some(node => node?.props?.class === "notice warn")) {
            throw new Error("没有页面提示时应隐藏提示块");
          }
        """
        result = subprocess.run([str(_JSC), "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_card_checks_actual_sources_composite_coverage_and_unused_flags(self):
        catalog = Mock()
        catalog.get_table.return_value = {}
        catalog.get_table_max_dates.return_value = {}
        catalog.get_metric.side_effect = {
            "a": {"source_table": "source_a"},
            "b": {"primary_tables": ["source_b"]},
            "main_only": {"main_table": "source_b"},
            "combined": {"primary_tables": ["source_a", "source_b"], "depends_on": ["a", "b"]},
            "direct_combined": {"source_table": "source_a", "primary_tables": ["source_a", "source_b"],
                                "depends_on": ["a", "b"]},
        }.get
        checklist = {"metrics": [{"metric_id": key} for key in ("a", "b", "main_only", "combined", "direct_combined")]}

        def included(card):
            return [metric["metric_id"] for metric in card["metrics"]]

        sql = "WITH unused AS (SELECT * FROM source_b) SELECT COUNT(*) FROM source_a"
        card = build_caliber_card(checklist, ["source_b"], catalog, as_of=_AS_OF, sql=sql)
        self.assertEqual(included(card), ["a", "direct_combined"])
        self.assertEqual([source["table"] for source in card["sources"]], ["source_a"])
        sql = "SELECT COUNT(*) FROM source_a UNION ALL SELECT COUNT(*) FROM source_b"
        card = build_caliber_card({**checklist, "unused_inferred_metrics": ["a"]}, [], catalog, as_of=_AS_OF, sql=sql,
                                  advisory_hints=[{"type": "inferred_metric_not_used", "metric_id": "b"}])
        self.assertEqual(included(card), ["main_only", "combined", "direct_combined"])
        self.assertEqual(included(build_caliber_card(checklist, [], catalog, as_of=_AS_OF)),
                         ["a", "b", "main_only", "combined", "direct_combined"])

    def test_followup_context_carries_only_verified_sql_and_user_choices(self):
        turn = {"status": "answered", "verification_badge": "已核实", "sql": "SELECT COUNT(*) FROM sample_events",
                "checklist": {"metrics": [{"user_confirmed": True, "confirmed_label": "点选口径"}]}}
        for status in ("unverified_fallback", "error", "rejected", "clarified", "no_data"):
            self.assertNotIn("sql", _turn_context({**turn, "status": status}))
        self.assertNotIn("sql", _turn_context({**turn, "verification_badge": "答案未核实"}))
        self.assertNotIn("sql", _turn_context({**turn, "sql": ""}))

        caller = Mock(return_value={"content": {"is_followup": True, "standalone_question": "继续使用点选口径"}})
        secret = "placeholder-test-credential"
        history = [turn, {**turn, "status": "unverified_fallback"}, {**turn, "sql": f"SELECT '{secret}'"}]
        result = rewrite_followup_question("再看一次", {"turns": history}, llm_caller=caller, config={"api_key": secret})
        self.assertTrue(result["is_followup"])
        messages = caller.call_args.args[2]
        payload = json.loads(messages[1]["content"])["history"]
        self.assertEqual(payload[0]["sql"], turn["sql"])
        self.assertTrue(payload[0]["checklist"]["metrics"][0]["user_confirmed"])
        self.assertTrue(all("sql" not in item for item in payload[1:]))
        self.assertIn("沿用实际 SQL", messages[0]["content"])
        self.assertNotIn(secret, messages[1]["content"])

    def test_followup_retries_without_sql_after_detecting_a_catalog_identifier(self):
        sql = "SELECT gender FROM dwd_user_info"
        session = {"turns": [{"question": "查看登记性别", "status": "answered", "sql": sql}]}
        question = "改按月"
        clean = {"is_followup": True, "standalone_question": "按月查看登记性别"}
        for leaked in ("按月查看 DWD_USER_INFO", "按月查看 `Gender`", "按月查看u.gender"):
            with self.subTest(leaked=leaked):
                dirty = {"is_followup": True, "standalone_question": leaked}
                caller = Mock(side_effect=[{"content": dirty}, {"content": clean}])
                result = rewrite_followup_question(question, session, llm_caller=caller, config={}, catalog=self.catalog)
                self.assertEqual(result, clean)
                self.assertEqual(caller.call_count, 2)
                first, retry = [call.args[2] for call in caller.call_args_list]
                self.assertEqual(json.loads(first[1]["content"])["history"][0]["sql"], sql)
                self.assertNotIn("sql", json.loads(retry[1]["content"])["history"][0])
                self.assertIn("只能使用自然业务说法", retry[0]["content"])

        caller = Mock(return_value={"content": {"is_followup": True, "standalone_question": "查看dwd_user_info2"}})
        result = rewrite_followup_question(question, session, llm_caller=caller, config={}, catalog=self.catalog)
        self.assertEqual(result["standalone_question"], "查看dwd_user_info2")
        caller.assert_called_once()

        caller = Mock(return_value={"content": {"is_followup": True, "standalone_question": "查看dwd_user_info"}})
        result = rewrite_followup_question(question, session, llm_caller=caller, config={}, catalog=self.catalog)
        self.assertEqual(result["standalone_question"], question)
        self.assertIn("fallback_notice", result)
        self.assertEqual(caller.call_count, 2)

    def test_followup_keeps_context_when_the_user_said_the_field_name(self):
        history = "2026年3月放款批次在 MOB 2 的剩余本金是多少？"
        rewritten = "2026年4月放款批次在 MOB 2 的剩余本金是多少？"
        result = rewrite_followup_question(
            "4月的呢？", {"turns": [{"question": history, "rewritten_question": history}]},
            llm_caller=lambda *args, **kwargs: {"is_followup": True, "standalone_question": rewritten},
            config={}, catalog=self.catalog,
        )
        self.assertEqual(result, {"is_followup": True, "standalone_question": rewritten})

    def test_session_storage_compacts_and_redacts_sql_before_persisting(self):
        turn = {"status": "answered", "verification_badge": "已核实", "advisory_hints": _HINTS}
        long_sql = "SELECT " + ", ".join(str(value) for value in range(1000))
        transient = update_session_snapshot(None, {**turn, "sql": long_sql})
        self.assertEqual(len(transient["turns"][0]["sql"]), 1200)
        self.assertEqual(_turn_context(transient["turns"][0])["sql"], transient["turns"][0]["sql"])
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "sessions.db"
            store = SessionStore(path)
            saved = store.create_or_append_turn(turn={**turn, "sql": "SELECT 1 -- 私有备注"})
            session_id = saved["session_id"]
            store.create_or_append_turn(session_id, {**turn, "sql": "SELECT 'sk-fakekey0123456789'"})
            self.assertEqual(store.get_session(session_id)["turns"][0]["sql"], "SELECT 1")
            with closing(sqlite3.connect(path)) as conn:
                raw_turns = conn.execute("SELECT turns_json FROM sessions").fetchone()[0]
            self.assertNotIn("私有备注", raw_turns)
            self.assertNotIn("fakekey", raw_turns)
            self.assertEqual(json.loads(raw_turns)[0]["advisory_hints"], _HINTS)

    def test_pipeline_session_carries_delivered_sql_and_deduplicated_hints(self):
        intake = {
            "intent": "data_query", "result_shape": "单值",
            "metrics": [{"id": "m1", "raw_text": "注册用户数", "metric_id": "user_reg_cnt", "match": "exact"}],
            "time_conditions": [{"raw_text": "2026年第二季度", "start": "2026-04-01", "end_exclusive": "2026-07-01"}],
        }

        def with_hints(*args, **kwargs):
            verified = verify_before_delivery(*args, **kwargs)
            return {**verified, "advisory_hints": [*_HINTS, *_HINTS]}

        with patch("pipeline.verifier.verify_before_delivery", side_effect=with_hints):
            result = run_query_v3("2026年第二季度注册了多少用户？", catalog=self.catalog, as_of=_AS_OF, eval_mode=True,
                                  llm_caller=Mock(return_value={"content": json.dumps(intake, ensure_ascii=False)}))
        self.assertEqual(result["verification_badge"], "已核实")
        turn = result["session"]["turns"][0]
        self.assertEqual(_turn_context(turn)["sql"], result["sql"])
        self.assertEqual(turn["advisory_hints"], _HINTS)

    def test_d46_reference_and_recorded_model_sql_use_the_current_year_count(self):
        benchmark = json.loads(run_phase1_eval.PUBLIC_BENCHMARK.read_text(encoding="utf-8"))
        item = next(item for item in benchmark["questions"] if item["id"] == "D46")
        connector = SQLiteConnector()
        reference = connector.execute_readonly(item["ground_truth_sql"])
        self.assertEqual(reference["columns"], ["ym", "cnt_2026", "cnt_2025", "yoy_rate"])
        self.assertEqual(item["expected_value"], [
            dict(zip(reference["columns"], (month, current, prior, round(rate, 4))))
            for month, current, prior, rate in reference["rows"]
        ])
        self.assertEqual(item["expected_value"][0], {"ym": "2026-01", "cnt_2026": 633, "cnt_2025": 642, "yoy_rate": -0.014})
        self.assertEqual(item["value_units"], {"cnt_2026": "number", "cnt_2025": "number", "yoy_rate": "rate"})

        report = json.loads((EVAL_RUNS_DIR / "phase3_group3_round7_public48_20261230.json").read_text(encoding="utf-8"))
        attempt = next(row for row in report["records"] if row["question_id"] == "D46")
        actual = connector.execute_readonly(attempt["sql"])
        month, current, rate = actual["rows"][0]
        self.assertEqual((month, current, round(rate, 4)), ("2026-01", 633, -0.014))
        score = score_v3_item(item, {**attempt, **actual}, connector=connector)
        self.assertTrue(score["numeric_passed"], score)
        self.assertTrue(score["process_compliant"], score)
        self.assertTrue(score["numeric_signature"])
        for wrong_row in ((month, 642, rate), (month, current, -rate)):
            rows = [wrong_row, *actual["rows"][1:]]
            self.assertEqual(evaluate_sql_value(item, rows, empty_result=False), (False, "wrong_value"))

    def test_public_report_splits_passes_and_counts_hint_attempts_with_wrong_values(self):
        base = {"expected_answer_type": "scalar_number", "expected_value": 2, "ground_truth_sql": "SELECT 2"}
        questions = [{**base, "id": str(index), "question": f"样题{index}"} for index in range(1, 5)]
        questions.append({"id": "5", "question": "样题5", "expected_behavior": "doc_rag"})
        passed = {"status": "answered", "route": "tool_loop", "sql": "SELECT 2", "rows": [[2]],
                  "verification": {"status": "passed", "passed": True}}
        results = {
            "样题1": {**passed, "route": "direct_metric", "first_submit_passed": False},
            "样题2": {**passed, "first_submit_passed": True},
            "样题3": {**passed, "retry_passed": True, "sql": "SELECT 3", "rows": [[3]], "advisory_hints": _HINTS},
            "样题4": {**passed, "status": "unverified_fallback", "first_submit_passed": True,
                    "verification": {"status": "failed", "advisory_hints": _HINTS}},
            "样题5": {"status": "answered", "advisory_hints": _HINTS},
        }
        with patch.object(run_phase1_eval, "select_questions", return_value=questions):
            report = run_phase1_eval.run_phase1_eval(runs=1, query_runner=lambda question, **_: results[question])
        expected = {"first_submit_passed_count": 2, "first_submit_passed_rate": 0.5, "retry_passed_count": 1,
                    "retry_passed_rate": 0.25, "advisory_hints_count": 2, "advisory_hints_wrong_count": 1}
        for metrics in (report, report["sql_metrics"]):
            self.assertEqual({key: metrics[key] for key in expected}, expected)
        markdown = run_phase1_eval.render_markdown(report)
        for line in ("| 首次即通过 | 2 次（50.00%） |", "| 退回后通过 | 1 次（25.00%） |",
                     "| 触发页面提示 | 2 次 |", "| 触发页面提示且数值错误 | 1 次 |"):
            self.assertIn(line, markdown)


if __name__ == "__main__":
    unittest.main()
