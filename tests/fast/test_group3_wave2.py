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
from pipeline import run_query_v3
from presenter import build_query_conditions_summary, present_result
from project_paths import WEB_DIR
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
