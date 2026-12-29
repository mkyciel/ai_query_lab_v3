"""组 3 第一波的入口、交付核对和兜底契约。"""

import json
import unittest
from unittest.mock import Mock, patch

from catalog.store import CatalogStore
from db_connector import SQLiteConnector
from engine.tool_loop import run_tool_loop
from intake_router import _candidate_digest, _intake_messages, _time_events, analyze_and_route, dump_json
from pipeline import run_query_v3
from verifier import verify_before_delivery

from tests.fast.test_pipeline import _response, _tool


class Group3Wave1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.connector = SQLiteConnector()
        cls.catalog = CatalogStore(db_connector=cls.connector)

    def route(self, question, **payload):
        caller = Mock(return_value={"content": json.dumps({"intent": "data_query", **payload})})
        return analyze_and_route(question, self.catalog, llm_caller=caller)

    def verify(self, sql, **checklist):
        checklist.setdefault("metrics", [{"raw_text": "汇总记录"}])
        execution = self.connector.execute_readonly(sql)
        return verify_before_delivery(checklist, sql, execution, self.catalog, self.connector)

    def test_department_aliases_resolve_each_side_and_bare_alias_still_asks(self):
        groups = (
            ("M1+逾期率", "资金财务", "risk_m1_amt_rate", "资产风控", "risk_m1_order_rate"),
            ("M3+逾期率", "资金财务", "risk_m3_amt_rate", "资产风控", "risk_m3_order_rate"),
            ("首逾率", "资金财务", "risk_fpd30_amt_rate", "资产风控", "risk_fpd7_order_rate"),
            ("放款通过率", "信贷经营", "loan_suc_order_rate", "资产风控", "loan_suc_user_rate"),
            ("借款通过率", "信贷经营", "loan_suc_order_rate", "资产风控", "loan_suc_user_rate"),
            ("授信到放款转化率", "授信风控", "credit_to_loan_order_rate", "增长运营", "credit_to_loan_user_rate"),
            ("授信进件高风险占比", "授信风控", "credit_high_risk_apply_rate", "客户运营", "credit_high_risk_curr_rate"),
        )
        for name, left, left_id, right, right_id in groups:
            for department, identifier in ((left, left_id), (right, right_id)):
                for suffix in ("", "口径"):
                    alias = department + suffix + name
                    with self.subTest(alias=alias):
                        result = self.route(alias + "是多少？", metrics=[{"raw_text": alias}])
                        self.assertIsNone(result["clarification"])
                        self.assertEqual(result["checklist"]["metrics"][0]["metric_id"], identifier)
                        rival = right_id if identifier == left_id else left_id
                        hinted = self.route(alias + "是多少？", metrics=[{"raw_text": name, "metric_id": rival}])
                        self.assertIsNone(hinted["clarification"])
                        self.assertEqual(hinted["checklist"]["metrics"][0]["metric_id"], identifier)
            shared = self.route(name + "是多少？", metrics=[{"raw_text": name, "metric_id": left_id}])
            self.assertEqual(shared["route"], "clarify")
            self.assertEqual({option["metric_id"] for option in shared["clarification"]["options"]}, {left_id, right_id})

    def test_intake_uses_bounded_candidates_and_explicit_null_guidance(self):
        catalog = Mock()
        catalog.implicit_source_penalties.return_value = set()
        catalog.search.return_value = {
            "metrics": [{"metric_id": f"m{i}", "unit": "个", "business_definition": "说明" * 80}
                        for i in range(8)],
            "tables": [{"table": f"t{i}", "score": 1, "fields": {"secret": "明细"}}
                       for i in range(7)],
            "fields": [{"table": f"t{i}", "column": "a", "score": 1, "business_name": "字段" * 140}
                       for i in range(7)],
            "enums": [{"table": f"t{i}", "column": "a", "label": "示例"} for i in range(7)],
        }
        digest = _candidate_digest("统计", catalog, "all", {})
        self.assertEqual(catalog.search.call_args.kwargs["top_k"], 5)
        self.assertEqual(len(digest["metrics"]), 5)
        self.assertTrue(all(len(metric["business_definition"]) == 65 and metric["unit"] == "个"
                            for metric in digest["metrics"]))
        for section, limit in (("metrics", 1750), ("tables", 1150), ("fields", 1150), ("enums", 1150)):
            self.assertLessEqual(len(digest[section]), 5)
            self.assertLessEqual(len(dump_json(digest[section])), limit)
        self.assertNotIn("secret", dump_json(digest))
        prompt = _intake_messages("统计", "2026-12-31", self.catalog, "all", {})[0]["content"]
        for phrase in ("metric_id 必须填 null", "expression_hint", "time_event 必须填 null", "没把握的字段一律留空"):
            self.assertIn(phrase, prompt)

    def test_program_date_overrides_model_and_unrecognized_date_is_flagged(self):
        response = {
            "metrics": [{"raw_text": "注册用户数", "metric_id": "user_reg_cnt"}],
            "time_conditions": [{"raw_text": "2026年5月", "start": "2026-05-02", "end_exclusive": "2026-05-30"}],
        }
        result = self.route("2026年5月注册用户数是多少？", **response)
        checklist = result["checklist"]
        self.assertEqual(result["route"], "direct_metric")
        self.assertFalse(checklist.get("time_conflict_notice"))
        period, = checklist["time_conditions"]
        self.assertEqual((period["start"], period["end_exclusive"]), ("2026-05-01", "2026-06-01"))
        response["time_conditions"][0]["raw_text"] = "2026年4月"
        corrected = self.route("2026年5月注册用户数是多少？", **response)
        self.assertEqual(corrected["checklist"]["time_conditions"][0]["start"], "2026-05-01")
        self.assertFalse(corrected["checklist"].get("time_conflict_notice"))
        response["time_conditions"][0]["raw_text"] = "瑞雪季期间"
        unresolved = self.route("瑞雪季期间的注册用户数是多少？", **response)
        self.assertEqual(unresolved["route"], "tool_loop")
        self.assertIn("瑞雪季期间", unresolved["checklist"]["time_conflict_notice"])

    def test_inferred_metric_without_original_trigger_and_empty_clarification_use_tools(self):
        result = self.route("外部记录统计是多少？", metrics=[
            {"raw_text": "外部记录统计", "metric_id": "risk_m1_amt_rate"},
        ])
        self.assertEqual(result["route"], "tool_loop")
        self.assertEqual(result["checklist"]["metrics"][0]["match"], "inferred")
        self.assertIsNone(result["clarification"])
        empty = self.route("请查询数据", intent="clarify_needed",
                           ambiguities=[{"ambiguity_type": "dimension_ambiguous", "candidates": []}])
        self.assertEqual(empty["route"], "tool_loop")
        self.assertIsNone(empty["clarification"])

    def test_validity_only_table_is_excluded_from_time_options(self):
        table = self.catalog.get_table("dwd_user_risk_level_hist")
        table["fields"]["valid_from"].update(time_role="business", time_grain="day", clarify_candidate=True)
        table["fields"]["valid_to"].update(time_role="business", time_grain="day", clarify_candidate=True)
        for interval in (None, table["validity_interval"]):
            with self.subTest(has_interval=bool(interval)):
                checklist = {"intent": "data_query", "metrics": [], "requested_source": None, "exists_conditions": [],
                             "ambiguities": [], "derived_calcs": [], "time_conditions": [
                                 {"raw_text": "2026年5月", "time_mode": "range",
                                  "start": "2026-05-01", "end_exclusive": "2026-06-01"},
                             ]}
                _time_events(checklist, "统计2026年5月数量", {}, [dict(table, validity_interval=interval)],
                             self.catalog, free_table=table["table"])
                self.assertEqual(bool(checklist["ambiguities"]), not interval)

    def test_catalog_primary_key_supplements_physical_keys_except_validity_tables(self):
        with patch.object(self.catalog, "_unique_keys", {
            "dwd_credit_application": [frozenset({"bureau_snapshot_id"})],
            "dwd_user_risk_level_hist": [],
        }):
            self.assertEqual(self.catalog.get_unique_keys("dwd_credit_application"),
                             [frozenset({"bureau_snapshot_id"}), frozenset({"credit_apply_id"})])
            self.assertEqual(self.catalog.get_unique_keys("dwd_user_risk_level_hist"), [])

    def test_soft_time_keeps_date_bounds_and_explicit_time_stays_strict(self):
        sql = ("SELECT COUNT(*) FROM dwd_credit_application WHERE decision_time >= '2026-05-01' "
               "AND decision_time < '2026-06-01' AND apply_time >= '2026-01-01'")
        period = {"time_event": "dwd_credit_application.apply_time", "time_event_explicit": False,
                  "start": "2026-05-01", "end_exclusive": "2026-06-01"}
        self.assertTrue(self.verify(sql, time_conditions=[period])["passed"])
        self.assertFalse(self.verify(sql.replace("2026-06-01", "2026-05-31"), time_conditions=[period])["passed"])
        self.assertFalse(self.verify(sql, time_conditions=[dict(period, time_event_explicit=True)])["passed"])
        self.assertFalse(self.verify(sql, time_conditions=[period],
                                     metrics=[{"metric_id": "credit_apply_order_cnt", "match": "alias"}])["passed"])

    def test_parsed_child_range_and_historical_snapshot_are_still_required(self):
        query = ("SELECT COUNT(*) FROM dwd_credit_application c WHERE EXISTS "
                 "(SELECT 1 FROM dwd_loan_application l WHERE l.credit_apply_id = c.credit_apply_id "
                 "AND l.disbursement_time >= '2026-05-01' AND l.disbursement_time < '2026-06-01')")
        nested = {"target_table": "dwd_loan_application", "time_conditions": [
            {"start": "2026-05-01", "end_exclusive": "2026-06-01", "span": [0, 7], "time_event_explicit": False},
        ]}
        self.assertTrue(self.verify(query, exists_conditions=[nested])["passed"])
        bad = self.verify(query.replace("2026-06-01", "2026-05-30"), exists_conditions=[nested])
        self.assertIn("V3", {issue["rule_id"] for issue in bad["issues"] if issue["severity"] == "failed"})
        snapshot = {"time_mode": "as_of_snapshot", "as_of": "2026-05-31", "time_event_explicit": False}
        sql = "SELECT COUNT(*) FROM dwd_user_info"
        self.assertTrue(self.verify(sql + " WHERE register_time < '2026-06-01'", time_conditions=[snapshot])["passed"])
        self.assertFalse(self.verify(sql, time_conditions=[snapshot])["passed"])

    def test_soft_fields_and_exists_yield_to_sql_but_exact_fields_and_keys_are_checked(self):
        sql = "SELECT COUNT(*) FROM dwd_credit_application c"
        dimension = {"field": "dwd_credit_application.credit_status", "grain": "raw"}
        filtr = {"field": "dwd_credit_application.credit_status", "operator": "=", "value": "approved"}
        exists = {"target_table": "dwd_loan_application"}
        for match in ("alias", "inferred"):
            result = self.verify(sql, filters=[dict(filtr, match=match)],
                                 group_by=[dict(dimension, match=match)], exists_conditions=[exists])
            self.assertTrue(result["passed"], result["issues"])
        for name, item in (("filters", filtr), ("group_by", dimension)):
            self.assertFalse(self.verify(sql, **{name: [dict(item, match="exact")]})["passed"])
        good = sql + " WHERE EXISTS (SELECT 1 FROM dwd_loan_application l WHERE l.credit_apply_id = c.credit_apply_id)"
        bad = good.replace("l.credit_apply_id", "l.user_id")
        self.assertTrue(self.verify(good)["passed"])
        self.assertFalse(self.verify(bad)["passed"])
        fanout = sql + " JOIN dwd_loan_application l ON l.credit_apply_id = c.credit_apply_id"
        guessed_child = [{"metric_id": "loan_suc_amt", "match": "inferred"}]
        self.assertIn("一对多", self.verify(fanout, metrics=guessed_child)["retry_prompt"])
        guessed_parent = [{"metric_id": "credit_suc_amt", "match": "inferred"}]
        self.assertFalse(self.verify(sql, metrics=guessed_parent, filters=[dict(filtr, match="exact")])["passed"])
        siblings = ("SELECT COUNT(*) FROM dwd_mkt_coupon_grant g JOIN dwd_repay_schedule p "
                    "ON p.loan_apply_id = g.loan_apply_id")
        result = self.verify(siblings)
        self.assertIn("未在目录中登记", result["retry_prompt"])

    def test_two_advisories_are_structured_and_feature_flag_can_downgrade(self):
        sql = "SELECT COUNT(*) FROM dwd_user_info"
        checklist = {"metrics": [{"metric_id": "loan_suc_amt", "match": "inferred"}],
                     "checklist_incomplete_terms": ["特殊统计范围"]}
        result = self.verify(sql, **checklist)
        self.assertTrue(result["passed"])
        self.assertEqual([hint["type"] for hint in result["advisory_hints"]],
                         ["unmapped_terms", "inferred_metric_not_used"])
        self.assertTrue(all(issue["severity"] == "note" for issue in result["issues"]))
        with patch("verifier.DOWNGRADE_ADVISORY_HINTS_TO_UNVERIFIED", True):
            self.assertEqual(self.verify(sql, **checklist)["level"], "unverified")
        present = self.verify("SELECT COUNT(*) AS 特殊统计范围 FROM dwd_loan_application", **checklist)
        self.assertTrue(present["passed"])
        self.assertEqual(present["advisory_hints"], [])
        for confirmed in ({"match": "exact"}, {"match": "alias"}, {"user_confirmed": True}):
            query = "SELECT SUM(disbursed_amount) FROM dwd_loan_application"
            metrics = [{"metric_id": "loan_suc_amt", **confirmed}]
            fixed = self.verify(query, metrics=metrics)
            self.assertFalse(fixed["passed"])
            self.assertTrue(self.verify(query + " WHERE loan_status = 'disbursed'", metrics=metrics)["passed"])

    def test_literal_equivalent_cleaning_accepts_case_and_rejects_raw_or_partial(self):
        case = ("CASE action_type WHEN '短信' THEN 'sms' WHEN 'PHONE' THEN 'phone' "
                "WHEN 'IN_APP' THEN 'in_app' ELSE action_type END")
        for expression in (case, "CASE WHEN action_type IN ('短信', 'sms') THEN 'sms' ELSE lower(action_type) END"):
            result = self.verify(f"SELECT COUNT(*) FROM dwd_coll_action WHERE ({expression}) = 'sms'")
            self.assertTrue(result["passed"], result["issues"])
        result = self.verify(f"SELECT {case}, COUNT(*) FROM dwd_coll_action GROUP BY 1")
        self.assertTrue(result["passed"], result["issues"])
        for expression in ("action_type", case.replace("WHEN '短信' THEN 'sms'", "WHEN '短信' THEN 'phone'"),
                           "coalesce(action_type, (SELECT 'sms'))"):
            result = self.verify(f"SELECT COUNT(*) FROM dwd_coll_action WHERE ({expression}) = 'sms'")
            self.assertFalse(result["passed"], result["issues"])
            self.assertIn("脏码值", result["retry_prompt"])

    def test_fixed_conditions_can_use_one_output_and_must_coexist_in_that_output(self):
        card = self.catalog.get_metric("loan_suc_amt")
        card["base_where"] = ["loan_status = 'disbursed'", "term_months = 12"]
        metrics = [{"metric_id": card["metric_id"], "match": "exact"},
                   {"metric_id": "loan_apply_order_cnt", "match": "exact"}]
        template = "SELECT {}, COUNT(*), SUM(loan_amount) FROM dwd_loan_application"
        valid = "SUM(CASE WHEN loan_status = 'disbursed' AND term_months = 12 THEN disbursed_amount END)"
        split = ("SUM(CASE WHEN loan_status = 'disbursed' THEN disbursed_amount END), "
                 "SUM(CASE WHEN term_months = 12 THEN disbursed_amount END)")
        with patch.dict(self.catalog._data["metric_index"], {card["metric_id"]: card}):
            self.assertTrue(self.verify(template.format(valid), metrics=metrics)["passed"])
            self.assertFalse(self.verify(template.format(split), metrics=metrics)["passed"])

    def test_shape_notes_do_not_replace_comparison_or_execution_checks(self):
        sql = "SELECT COUNT(*) FROM dwd_user_info"
        result = self.verify(sql, metrics=[{"raw_text": "汇总一"}, {"raw_text": "汇总二"}],
                             derived_calcs=[{"calc_type": "share"}])
        self.assertTrue(result["passed"])
        self.assertEqual(len([issue for issue in result["issues"] if issue["severity"] == "note"]), 2)
        self.assertFalse(self.verify(sql, derived_calcs=[{"calc_type": "yoy"}])["passed"])
        self.assertFalse(self.verify(sql, derived_calcs=[{"calc_type": "mom"}])["passed"])
        period = {"start": "2026-02-01", "end_exclusive": "2026-04-01", "time_event_explicit": False}
        window = ("WITH m AS (SELECT substr(register_time,1,7) ym, COUNT(*) n FROM dwd_user_info "
                  "WHERE register_time >= '2026-01-01' AND register_time < '2026-04-01' GROUP BY 1), "
                  "q AS (SELECT ym, n - LAG(n) OVER (ORDER BY ym) AS change FROM m) "
                  "SELECT ym, change FROM q WHERE ym >= '2026-02'")
        calc = {"calc_type": "mom", "extra_window_needed": "prev_1_month"}
        self.assertTrue(self.verify(window, time_conditions=[period], derived_calcs=[calc])["passed"])
        wrong = self.verify(window.replace("LAG(n)", "LAG(n, 2)"), time_conditions=[period], derived_calcs=[calc])
        self.assertIn("V7", {issue["rule_id"] for issue in wrong["issues"] if issue["severity"] == "failed"})
        result = verify_before_delivery({"metrics": [{"raw_text": "汇总记录"}]}, sql, {"ok": False},
                                        self.catalog, self.connector)
        self.assertFalse(result["passed"])

    def test_first_executable_formal_sql_beats_trials_and_later_submissions(self):
        sql = "SELECT register_time FROM dwd_user_info LIMIT 1"
        later = "SELECT COUNT(*) FROM dwd_user_info"
        dry = "SELECT COUNT(*) FROM dwd_credit_application"
        intake = _response('{"intent":"data_query","metrics":[{"raw_text":"登记记录"}],'
                           '"sort_limit":{"raw_text":"只展示前两项","limit":2}}')
        caller = Mock(side_effect=[intake, _response(calls=[
            _tool("dry_run_sql", dry, "dry"), _tool("submit_answer", sql, "first"),
        ]), _response(calls=[_tool("submit_answer", later)]), _response(calls=[_tool("submit_answer", later)])])
        result = run_query_v3("登记记录只展示前两项。", catalog=self.catalog, connector=self.connector,
                              llm_caller=caller, eval_mode=True, shadow_fallback=True)
        self.assertEqual(result["status"], "unverified_fallback")
        self.assertEqual(result["sql"], sql)
        self.assertEqual([item[0] for item in result["formal_submissions"]], [sql, later, later])
        self.assertFalse(result["first_submit_passed"])
        self.assertFalse(result["retry_passed"])
        self.assertEqual(caller.call_count, 4)
        self.assertIsNone(result["shadow_comparison"])

    def test_first_and_retry_success_flags_exclude_dry_runs_and_execution_errors(self):
        valid = "SELECT COUNT(*) FROM dwd_user_info"
        checklist = {"metrics": [{"raw_text": "汇总记录"}]}
        cases = (
            ([_response(calls=[_tool("submit_answer", valid)])], True, False),
            ([_response(calls=[_tool("dry_run_sql", valid)])], False, False),
            ([_response(calls=[_tool("submit_answer", "SELECT missing_column FROM dwd_user_info")]),
              _response(calls=[_tool("submit_answer", valid)])], False, True),
        )
        for responses, first, retry in cases:
            with self.subTest(first=first, retry=retry):
                result = run_tool_loop("汇总记录", checklist, self.catalog, self.connector,
                                       llm_caller=Mock(side_effect=responses), max_main_steps=1)
                self.assertEqual(result["first_submit_passed"], first)
                self.assertEqual(result["retry_passed"], retry)
                self.assertEqual([item[0] for item in result["formal_submissions"]], [valid] if first or retry else [])
