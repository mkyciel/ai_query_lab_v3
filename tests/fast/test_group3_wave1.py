"""组 3 第一波的入口、交付核对和兜底契约。"""

import json
import unittest
from unittest.mock import Mock, patch

from catalog.store import CatalogStore
from db_connector import SQLiteConnector
from engine.fallback import run_fallback
from engine.tool_loop import _initial_messages, run_tool_loop
from intake_router import (
    _candidate_digest, _intake_messages, _map_metrics, _time_events, analyze_and_route, check_checklist_omissions,
    dump_json,
)
from pipeline import run_query_v3
from time_resolver import extract_time_coverage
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
        checklist = result["checklist"]
        card = self.catalog.get_metric("risk_m1_amt_rate")
        self.assertEqual(checklist["metrics"][0]["metric_id"], card["metric_id"])
        self.assertEqual(checklist["metrics"][0]["match"], "inferred")
        self.assertEqual(checklist["chosen_caliber_notes"], [f"清单推测可能对应目录指标「{card['name']}」，仅供参考。"])
        self.assertIsNone(result["clarification"])
        empty = self.route("请查询数据", intent="clarify_needed",
                           ambiguities=[{"ambiguity_type": "dimension_ambiguous", "candidates": []}])
        self.assertEqual(empty["route"], "tool_loop")
        self.assertIsNone(empty["clarification"])

    def test_selected_metric_note_keeps_existing_wording_for_exact_and_alias(self):
        card = self.catalog.get_metric("user_reg_cnt")
        other = self.catalog.get_metric("loan_suc_order_cnt")
        metrics = [card, other]
        by_id = {metric["metric_id"]: metric for metric in metrics}
        for raw, match in ((card["name"], "exact"), (card["aliases"][0], "alias")):
            with self.subTest(match=match):
                checklist = {"metrics": [{"raw_text": raw, "metric_id": card["metric_id"]}], "ambiguities": []}
                # 模拟候选检索返回其他指标，覆盖仍需记录所选指标的分支。
                with patch("intake_router._literal_metrics", return_value=[other]):
                    _map_metrics(checklist, raw + "是多少？", metrics, by_id, self.catalog)
                self.assertEqual(checklist["metrics"][0]["match"], match)
                self.assertEqual(checklist["chosen_caliber_notes"], [f"清单保留所选目录指标「{card['name']}」。"])

    def test_unstated_scope_clears_both_metric_note_wordings(self):
        card = self.catalog.get_metric("credit_suc_order_cnt")
        table = self.catalog.get_table(card["source_table"])
        checklist = {
            "intent": "data_query", "requested_source": None, "exists_conditions": [], "ambiguities": [],
            "derived_calcs": [], "metrics": [{"id": "m1", "metric_id": card["metric_id"], "match": "inferred",
                                            "unstated_scope": True}],
            "time_conditions": [{"raw_text": "2026年5月", "time_mode": "range",
                                 "start": "2026-05-01", "end_exclusive": "2026-06-01"}],
            "chosen_caliber_notes": [f"清单保留所选目录指标「{card['name']}」。",
                                     f"清单推测可能对应目录指标「{card['name']}」，仅供参考。",
                                     "其他口径备注。"],
        }
        _time_events(checklist, "统计2026年5月数量", {card["metric_id"]: card}, [table], self.catalog)
        self.assertIn("原文没有提到的限定", checklist["metrics"][0]["selection_conflict"])
        self.assertEqual(checklist["chosen_caliber_notes"], ["其他口径备注。"])

    def test_tool_loop_prompt_labels_reference_sql_and_distinguishes_time_fields(self):
        entries = [
            ("exact", self.catalog.get_metric("user_reg_cnt")),
            ("alias", self.catalog.get_metric("loan_suc_order_cnt")),
            ("inferred", self.catalog.get_metric("risk_m1_order_rate")),
        ]
        checklist = {"metrics": [{"metric_id": card["metric_id"], "match": match} for match, card in entries]}
        system, user = _initial_messages("请查询数据", checklist, "2026-12-31", self.catalog)
        self.assertEqual(json.loads(user["content"])["指标参考SQL"], [
            {"metric_id": card["metric_id"], "match": match, "sql": card.get("custom_sql") or card["compiled_sql"]}
            for match, card in entries
        ])
        self.assertIn(
            "若查询清单中存在用户指定或已确认的时间字段（time_event_explicit 为 true 或 user_confirmed 为 true）与日期区间，"
            "直接基于该时间字段过滤，不要在用户未要求时擅自用其他日期列改写或替换；"
            "对于仅由推测指标带出的默认时间字段，请核对原问句后按业务原意选择正确时间字段。",
            system["content"],
        )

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

    def test_iso_cutoffs_bind_the_named_snapshot_day_only(self):
        for raw, day in (("截至 2027-01-15", "2027-01-15"), ("截止2026-12-31", "2026-12-31"),
                         ("截至到 2026-06-30", "2026-06-30")):
            with self.subTest(raw=raw):
                coverage = extract_time_coverage(raw, "2026-12-31")
                self.assertEqual(coverage["unrecognized"], [])
                bound, = coverage["resolved"]
                self.assertEqual((bound["time_mode"], bound["as_of"], bound["span"]),
                                 ("as_of_snapshot", day, [0, len(raw)]))
                self.assertIsNone(bound["start"])
                self.assertIsNone(bound["end_exclusive"])
        self.assertEqual(extract_time_coverage("2026-06-30")["resolved"][0]["time_mode"], "range")
        self.assertFalse(extract_time_coverage("截至到 2026-02-30")["resolved"])
        result = self.route("截至 2026-06-30 登记记录有多少？", metrics=[{"raw_text": "登记记录"}],
                            time_conditions=[{"raw_text": "截至 2026-06-30"}])
        self.assertFalse(result["checklist"].get("time_conflict_notice"))
        self.assertEqual(result["checklist"]["time_conditions"][0]["as_of"], "2026-06-30")

    def test_unmapped_measure_on_named_table_clarifies_time_event(self):
        table = self.catalog.get_table("dwd_coll_ptp")
        expected = {f"{table['table']}.{name}" for name, field in table["fields"].items()
                    if field.get("clarify_candidate")}
        for name in (table["table"], table["name"], table["source_aliases"][0], table["search_aliases"][0]):
            with self.subTest(name=name):
                result = self.route(f"2026年9月一共有多少笔{name}？", metrics=[{"raw_text": f"{name}笔数"}],
                                    time_conditions=[{"raw_text": "2026年9月", "time_event": next(iter(sorted(expected))),
                                                      "evidence_text": name}])
                self.assertIsNone(result["checklist"]["metrics"][0]["metric_id"])
                self.assertEqual(result["route"], "clarify")
                self.assertEqual({item["field"] for item in result["clarification"]["options"]}, expected)
        for question in ("2026年9月一共有多少笔记录？", "2026年9月按承诺到期日统计 ptp 有多少笔？",
                         "2026年9月一共有多少笔 ptp 和授信申请？"):
            with self.subTest(question=question):
                result = self.route(question, metrics=[{"raw_text": "记录笔数"}],
                                    time_conditions=[{"raw_text": "2026年9月"}])
                self.assertIsNone(result["clarification"])

    def test_catalog_primary_key_supplements_physical_keys_except_validity_tables(self):
        with patch.object(self.catalog, "_unique_keys", {
            "dwd_credit_application": [frozenset({"bureau_snapshot_id"})],
            "dwd_user_risk_level_hist": [],
        }):
            self.assertEqual(self.catalog.get_unique_keys("dwd_credit_application"),
                             [frozenset({"bureau_snapshot_id"}), frozenset({"credit_apply_id"})])
            self.assertEqual(self.catalog.get_unique_keys("dwd_user_risk_level_hist"), [])

    def test_soft_time_keeps_date_bounds_and_named_time_stays_strict(self):
        sql = ("SELECT COUNT(*) FROM dwd_credit_application WHERE decision_time >= '2026-05-01' "
               "AND decision_time < '2026-06-01' AND apply_time >= '2026-01-01'")
        period = {"time_event": "dwd_credit_application.apply_time", "time_event_explicit": False,
                  "start": "2026-05-01", "end_exclusive": "2026-06-01"}
        extra = sql
        sql = sql.replace(" AND apply_time >= '2026-01-01'", "")
        self.assertTrue(self.verify(sql, time_conditions=[period])["passed"])
        self.assertTrue(self.verify(extra, time_conditions=[period])["passed"])
        self.assertFalse(self.verify(sql.replace("2026-06-01", "2026-05-31"), time_conditions=[period])["passed"])
        guessed = dict(period, time_event_explicit=True, evidence_text="2026年5月授信")
        self.assertTrue(self.verify(sql, time_conditions=[guessed])["passed"])
        self.assertFalse(self.verify(extra, time_conditions=[guessed])["passed"])
        named = dict(period, time_event_explicit=True, evidence_text="按申请时间算，2026年5月")
        self.assertFalse(self.verify(sql, time_conditions=[named])["passed"])
        unquoted = dict(named, evidence_text=None)
        self.assertFalse(self.verify(sql, question="按申请时间算，2026年5月授信多少笔", time_conditions=[unquoted])["passed"])
        self.assertTrue(self.verify(sql, question="2026年5月授信多少笔", time_conditions=[unquoted])["passed"])
        self.assertFalse(self.verify(sql, time_conditions=[period],
                                     metrics=[{"metric_id": "credit_apply_order_cnt", "match": "alias"}])["passed"])

    def test_comparison_may_read_an_earlier_base_period(self):
        sql = ("WITH q AS (SELECT substr(apply_time, 1, 7) AS ym, COUNT(*) AS n FROM dwd_credit_application "
               "WHERE apply_time >= '{}' AND apply_time < '{}' GROUP BY 1), "
               "w AS (SELECT ym, n, LAG(n) OVER (ORDER BY ym) AS p FROM q) SELECT ym, n, 1.0 * (n - p) / p FROM w WHERE ym >= '2026-01'")
        period = {"time_event": "dwd_credit_application.apply_time", "time_event_explicit": False,
                  "start": "2026-01-01", "end_exclusive": "2027-01-01"}
        calls = {"time_conditions": [period], "derived_calcs": [{"raw_text": "环比怎么变", "calc_type": "diff"}]}
        self.assertTrue(self.verify(sql.format("2025-10-01", "2027-01-01"), **calls)["passed"])
        self.assertFalse(self.verify(sql.format("2025-10-01", "2026-10-01"), **calls)["passed"])
        self.assertFalse(self.verify(sql.format("2025-10-01", "2027-01-01"), time_conditions=[period])["passed"])

    def test_changes_within_a_period_may_use_the_effective_date(self):
        period = {"time_event_explicit": False, "start": "2026-01-01", "end_exclusive": "2026-07-01"}
        sql = ("SELECT COUNT(DISTINCT user_id) AS n FROM dwd_user_risk_level_hist "
               "WHERE valid_from >= '2026-01-01' AND valid_from < '2026-07-01'")
        self.assertTrue(self.verify(sql, time_conditions=[period])["passed"])

    def test_base_period_rows_must_not_reach_the_result(self):
        sql = ("WITH q AS (SELECT substr(apply_time, 1, 7) AS ym, COUNT(*) AS n FROM dwd_credit_application "
               "WHERE apply_time >= '2025-12-01' AND apply_time < '2026-04-01' GROUP BY 1), "
               "w AS (SELECT ym, n, n - LAG(n) OVER (ORDER BY ym) AS d FROM q) SELECT ym, n, d FROM w {}")
        checklist = {"time_conditions": [{"time_event": "dwd_credit_application.apply_time", "time_event_explicit": True,
                                          "evidence_text": "申请时间", "start": "2026-01-01", "end_exclusive": "2026-04-01"}],
                     "derived_calcs": [{"calc_type": "diff", "raw_text": "环比"}]}
        self.assertTrue(self.verify(sql.format("WHERE ym >= '2026-01'"), **checklist)["passed"])
        self.assertFalse(self.verify(sql.format(""), **checklist)["passed"])

    def test_observation_bound_must_not_change_the_result(self):
        sql = ("SELECT COUNT(*) AS n FROM dwd_loan_application l JOIN dwd_user_info u ON u.user_id = l.user_id "
               "WHERE u.register_time >= '2026-01-01' AND u.register_time < '2026-07-01' "
               "AND l.disbursement_time <= '2027-01-15 23:59:59'{}")
        checklist = {"time_conditions": [{"time_event": "dwd_user_info.register_time", "time_event_explicit": True,
                                          "evidence_text": "注册", "start": "2026-01-01", "end_exclusive": "2026-07-01"}]}
        self.assertTrue(self.verify(sql.format(" AND l.loan_status = 'disbursed'"), **checklist)["passed"])
        self.assertFalse(self.verify(sql.format(""), **checklist)["passed"])

    def test_single_day_on_history_table_requires_the_valid_version(self):
        sql = "SELECT COUNT(DISTINCT user_id) FROM dwd_user_risk_level_hist WHERE risk_level = 'A' AND {}"
        period = {"time_event_explicit": False, "start": "2026-06-30", "end_exclusive": "2026-07-01"}
        hinted = dict(period, time_event="dwd_user_risk_level_hist.valid_from")
        for item in (period, hinted, dict(hinted, time_event_explicit=True, evidence_text="查这天版本")):
            for condition, passed in (("valid_from <= '2026-06-30' AND valid_to > '2026-06-30'", True),
                                      ("valid_from >= '2026-06-30' AND valid_from < '2026-07-01'", False), ("1 = 1", False)):
                with self.subTest(condition=condition, time_condition=item):
                    self.assertEqual(self.verify(sql.format(condition), time_conditions=[item])["passed"], passed)

    def test_observation_day_bound_is_not_an_extra_restriction(self):
        sql = ("SELECT COUNT(*) FROM dwd_loan_application l JOIN dwd_user_info u ON u.user_id = l.user_id "
               "WHERE u.register_time >= '2026-01-01' AND u.register_time < '2026-07-01' AND l.loan_status = 'disbursed'")
        period = {"time_event": "dwd_user_info.register_time", "time_event_explicit": True, "evidence_text": "2026年上半年注册",
                  "start": "2026-01-01", "end_exclusive": "2026-07-01"}
        for extra, passed in (("", True), (" AND l.disbursement_time <= '2027-01-15 23:59:59'", True),
                              (" AND l.disbursement_time <= '2027-01-15 12:00:00'", False),
                              (" AND l.disbursement_time < '2027-01-16'", True), (" AND l.disbursement_time < '2026-07-01'", False)):
            with self.subTest(extra=extra):
                self.assertEqual(self.verify(sql + extra, time_conditions=[period])["passed"], passed)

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

    def test_unmapped_filters_are_advisory_and_exact_filters_still_block(self):
        sql = "SELECT COUNT(*) FROM dwd_loan_application"
        raw = {"raw_text": "12期", "operator": "=", "value": 12}
        for condition, query in ((dict(raw, match="unmapped", field="dwd_loan_application.term_months"), sql),
                                 (dict(raw, field=None), sql + " WHERE term_months = 12"),
                                 (dict(raw, field="", value={"value": 12}), sql)):
            with self.subTest(condition=condition):
                self.assertTrue(self.verify(query, filters=[condition])["passed"])
        exact = dict(raw, match="exact", field="dwd_loan_application.term_months")
        self.assertFalse(self.verify(sql, filters=[exact])["passed"])
        self.assertTrue(self.verify(sql + " WHERE term_months = 12", filters=[exact])["passed"])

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

    def test_intake_preserves_omitted_numeric_phrases_and_skips_covered_values(self):
        question = "2026 年 12 期的放款本金总共多少？"
        payload = {"intent": "data_query", "metrics": [{"raw_text": "放款本金", "metric_id": "loan_suc_amt"}]}
        caller = Mock(return_value={"content": json.dumps(payload)})
        intake = analyze_and_route(question, self.catalog, llm_caller=caller)
        self.assertEqual(intake["checklist"]["checklist_incomplete_terms"], ["12 期"])
        supplement = json.loads(caller.call_args.args[2][-1]["content"])
        self.assertEqual(supplement["遗漏词"], ["12 期"])

        cases = (
            ("筛选 6 个月、30 天、5000 元、10%、２．５ 万元", {}, ["6 个月", "30 天", "5000 元", "10%", "２．５ 万元"]),
            (question, {**payload, "filters": [{"raw_text": "12 期", "field": "dwd_loan_application.term_months",
                                                "operator": "=", "value": 12}]}, []),
            ("排名前 5", {"sort_limit": {"order": "desc", "limit": 5}}, []),
            ("FPD30/M1+", {"metrics": [{"raw_text": "FPD30", "metric_id": "risk_fpd30_amt_rate"},
                                       {"raw_text": "M1+", "metric_id": "risk_m1_amt_rate"}]}, []),
        )
        for wording, checklist, expected in cases:
            with self.subTest(wording=wording):
                omissions = check_checklist_omissions(wording, checklist, self.catalog)
                self.assertEqual(omissions["omitted_terms"], expected)

    def test_tool_loop_retries_when_an_explicit_numeric_phrase_is_missing(self):
        question = "2026 年 12 期的放款本金总共多少？"
        checklist = {"metrics": [{"raw_text": "放款本金", "metric_id": "loan_suc_amt", "match": "exact"}],
                     "time_conditions": [{"start": "2026-01-01", "end_exclusive": "2027-01-01"}],
                     "checklist_incomplete_terms": ["2026 年", "12 期", "特殊统计范围"]}
        missing = ("SELECT SUM(disbursed_amount) FROM dwd_loan_application WHERE loan_status = 'disbursed' "
                   "AND disbursement_time >= '2026-01-01' AND disbursement_time < '2027-01-01'")
        complete = missing + " AND term_months = 12"
        caller = Mock(side_effect=[_response(calls=[_tool("submit_answer", missing)]),
                                   _response(calls=[_tool("submit_answer", complete)])])
        result = run_tool_loop(question, checklist, self.catalog, self.connector, llm_caller=caller)
        self.assertFalse(result["first_submit_passed"])
        self.assertTrue(result["retry_passed"], result)
        self.assertEqual(result["sql"], complete)
        retry = "\n".join(message.get("content") or "" for message in caller.call_args.args[2])
        self.assertIn("问句包含明确的数值条件「12 期」", retry)
        self.assertNotIn("明确的数值条件「2026 年」", retry)
        blocked = self.verify(missing, question=question, **checklist)
        self.assertIn("V4", {issue["rule_id"] for issue in blocked["issues"] if issue["severity"] == "failed"})
        passed = self.verify(complete, question=question, **checklist)
        self.assertTrue(passed["passed"], passed["issues"])
        self.assertEqual(passed["advisory_hints"][0]["terms"], ["特殊统计范围"])

    def test_numeric_terms_accept_literals_scaling_and_metric_labels(self):
        cases = (
            ("排名前 5", "SELECT register_time FROM dwd_user_info ORDER BY register_time DESC LIMIT 5"),
            ("MOB 2", "SELECT COUNT(*) FROM dws_risk_vintage_monthly WHERE mob = 2"),
            ("2026 年", "SELECT COUNT(*) FROM dwd_user_info WHERE register_time >= '2026-01-01' "
                       "AND register_time < '2027-01-01'"),
            ("12 期", "SELECT COUNT(*) FROM dwd_loan_application WHERE term_months = '12'"),
            ("2.5 万元", "SELECT COUNT(*) FROM dwd_loan_application WHERE disbursed_amount >= 25000"),
            ("5 千元", "SELECT COUNT(*) FROM dwd_loan_application WHERE disbursed_amount >= 5000"),
            ("10%", "SELECT COUNT(*) FROM dwd_loan_application WHERE disbursed_amount > 0.1"),
            ("FPD30/M1+", "SELECT COUNT(*) FROM dwd_loan_application"),
        )
        for term, sql in cases:
            with self.subTest(term=term):
                result = self.verify(sql, question=term, checklist_incomplete_terms=[term])
                self.assertTrue(result["passed"], result["issues"])
        incorrect = ("SELECT COUNT(*) FROM dwd_loan_application WHERE term_months IN (120, '112') "
                     "AND disbursement_time <= '2026-12-31 23:59:59'")
        self.assertFalse(self.verify(incorrect, checklist_incomplete_terms=["12 期"])["passed"])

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

    def test_enum_cleaning_preserves_the_registered_meaning_of_every_code(self):
        expression = ("CASE lower(trim(action_type)) WHEN '短信' THEN 'sms' "
                      "WHEN 'phone' THEN '{phone}' WHEN 'in_app' THEN '{in_app}' ELSE lower(trim(action_type)) END")
        for phone, in_app, expected in (("PHONE", "IN_APP", True), ("in_app", "phone", False)):
            cleaned = expression.format(phone=phone, in_app=in_app)
            for sql in (f"SELECT {cleaned}, COUNT(*) FROM dwd_coll_action GROUP BY 1",
                        f"SELECT COUNT(*) FROM dwd_coll_action WHERE ({cleaned}) = 'sms'"):
                with self.subTest(phone=phone, sql=sql):
                    result = self.verify(sql)
                    self.assertEqual(result["passed"], expected, result["issues"])
        labels = ("CASE WHEN lower(trim(gender)) IN ('male', '男') THEN '{}' "
                  "WHEN lower(trim(gender)) IN ('female', '女') THEN '{}' ELSE '未知' END")
        for male_label, female_label, expected in (("男", "女", True), ("女", "男", False)):
            result = self.verify(f"SELECT {labels.format(male_label, female_label)}, COUNT(*) FROM dwd_user_info GROUP BY 1")
            self.assertEqual(result["passed"], expected, result["issues"])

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
        rate = ("SELECT 1.0 * COUNT(CASE WHEN channel IS NOT NULL THEN 1 END) / COUNT(*) "
                "FROM dwd_user_info")
        for kind in ("share", "ratio"):
            with self.subTest(kind=kind):
                metrics = [{"raw_text": "汇总一"}, {"raw_text": "汇总二"}]
                derived = [{"calc_type": kind}]
                result = self.verify(rate, metrics=metrics, derived_calcs=derived)
                self.assertTrue(result["passed"], result["issues"])
                self.assertEqual(len([issue for issue in result["issues"] if issue["severity"] == "note"]), 2)
                for wrong in (sql, sql.replace("COUNT(*)", "COUNT(*) / 100.0")):
                    self.assertFalse(self.verify(wrong, derived_calcs=derived)["passed"])
        window_ratio = "SELECT COUNT(*) * 1.0 / SUM(COUNT(*)) OVER () FROM dwd_user_info GROUP BY channel"
        self.assertTrue(self.verify(window_ratio, derived_calcs=[{"calc_type": "share"}])["passed"])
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
        for function, key, expected in (("LAG", "n", False), ("LAG", "ym DESC", False),
                                        ("LEAD", "ym", False), ("LEAD", "ym DESC", True)):
            with self.subTest(function=function, key=key):
                variant = window.replace("LAG", function).replace("ORDER BY ym", f"ORDER BY {key}")
                result = self.verify(variant, time_conditions=[period], derived_calcs=[calc])
                self.assertEqual(result["passed"], expected, result["issues"])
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
        self.assertNotIn("formal_submissions", result)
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

    def test_unrequested_tiny_detail_sample_is_retried_and_excluded_from_fallback(self):
        probe = "SELECT register_time FROM dwd_user_info LIMIT 5"
        complete = "SELECT COUNT(*) FROM dwd_user_info LIMIT 1"
        checklist = {"metrics": [{"raw_text": "登记记录"}]}
        caller = Mock(side_effect=[_response(calls=[_tool("submit_answer", probe)]),
                                   _response(calls=[_tool("submit_answer", complete)])])
        result = run_tool_loop("前5个月的登记记录有多少？", checklist, self.catalog, self.connector, llm_caller=caller)
        self.assertEqual(result["sql"], complete)
        self.assertFalse(result["first_submit_passed"])
        self.assertTrue(result["retry_passed"])
        self.assertEqual([item[0] for item in result["formal_submissions"]], [complete])
        self.assertTrue(any("完整结果" in message.get("content", "") for message in caller.call_args.args[2]))
        for question in ("列出前5条记录", "最多 5 条登记记录", "取一条登记记录"):
            result = run_tool_loop(question, checklist, self.catalog, self.connector,
                                   llm_caller=Mock(return_value=_response(calls=[_tool("submit_answer", probe)])))
            self.assertEqual(result["sql"], probe)
            self.assertTrue(result["first_submit_passed"])

        execution = self.connector.execute_readonly(probe)
        result = run_fallback("登记记录有多少？", checklist, self.catalog, self.connector,
                              last_runnable_sql=probe, last_runnable_result=execution, last_verification=None,
                              formal_submissions=[(probe, execution, {})], llm_caller=Mock(return_value=_response(probe)))
        self.assertEqual(result["status"], "error")
        self.assertIn("完整结果", result["reason"])
