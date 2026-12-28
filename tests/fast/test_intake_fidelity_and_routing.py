"""入口保真、归因判路和筛选运算符的公开回归。"""

import json
import unittest
from unittest.mock import Mock, patch

from catalog.store import CatalogStore
from engine.direct_compiler import compile_direct_metric
from intake_router import _checklist, analyze_and_route, execution_checklist
from project_paths import EVAL_DIR
from tests.fast.test_phase1_round1_mustfix import group, metric, response, standard_checklists


LOAN = "dwd_loan_application"
COUPON = "dwd_mkt_coupon_grant"
COST = "dws_mkt_channel_cost_daily"
USER = "dwd_user_info"


class IntakeFidelityAndRoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = CatalogStore()
        cls.public = {item["id"]: item["question"] for item in
                      json.loads((EVAL_DIR / "dev_benchmark_v2.json").read_text())["questions"]}
        distractors = {}
        for index in range(180):
            name = f"mock_calendar_{index:03d}"
            distractors[name] = {
                "name": f"外部月度维度{index}",
                "search_aliases": ["优惠券", "用户", "营销活动", "产品类别"],
                "fields": {
                    "month": {"business_name": "按月", "semantic_role": "time", "time_grain": "month",
                              "short_aliases": ["按月", "每个月", "按入催月份"]},
                    "product_id": {"business_name": "产品", "semantic_role": "dimension"},
                },
            }
        cls.noisy_catalog = CatalogStore(distractor_tables=distractors)

    def route(self, question, *, catalog=None, **payload):
        return analyze_and_route(question, catalog or self.catalog, llm_caller=Mock(return_value=response(payload)))

    def test_public_field_selections_survive_with_and_without_distractors(self):
        checklists = standard_checklists()
        cases = (
            ("D05", checklists["D05"], "group_by", "field", f"{LOAN}.product_type"),
            ("D07", {"metrics": [metric("mkt_coupon_redeem_rate", "核销率")],
                     "time_conditions": [{"raw_text": "2025年下半年", "time_event": f"{COUPON}.grant_time",
                                          "evidence_text": "发出去"}]}, "time_conditions", "time_event", f"{COUPON}.grant_time"),
            ("D08", checklists["D08"], "group_by", "field", f"{LOAN}.product_type"),
            ("D16", dict(checklists["D16"], time_conditions=[{
                "raw_text": "2026年12月", "time_event": f"{LOAN}.fund_arrival_time", "evidence_text": "实际到卡",
            }]), "time_conditions", "time_event", f"{LOAN}.fund_arrival_time"),
            ("D18", checklists["D18"], "group_by", "field", "dwd_user_risk_level_hist.risk_level"),
            ("D34", checklists["D34"], "group_by", "field", "dwd_coll_case.entry_date"),
        )
        for catalog in (self.catalog, self.noisy_catalog):
            for identifier, payload, section, key, expected in cases:
                with self.subTest(identifier=identifier, tables=len(catalog.get_scope_tables())):
                    result = self.route(self.public[identifier], catalog=catalog, **payload)
                    self.assertNotEqual(result["route"], "clarify", result)
                    self.assertEqual([item[key] for item in result["checklist"][section]], [expected], result)
                    if identifier == "D18":
                        self.assertTrue(result["checklist"][section][0]["point_in_time"])

    def test_public_metrics_survive_with_and_without_distractors(self):
        turns = json.loads((EVAL_DIR / "multi_turn_dev_v3.json").read_text())
        mt15 = next(item for item in turns if item["group_id"] == "MT15")["turns"][0]["question"]
        cases = (
            (mt15, "每拉来一个新注册用户，平均花多少钱", "mkt_reg_cost_avg_amt", "小程序渠道"),
            (self.public["D22"], "实际一共花了多少钱", "mkt_acq_cost_amt", "按投放渠道分一下"),
        )
        for catalog in (self.catalog, self.noisy_catalog):
            for question, raw, expected, dimension in cases:
                with self.subTest(metric=expected, tables=len(catalog.get_scope_tables())):
                    payload = {"metrics": [dict(metric(expected, raw), match="inferred")]}
                    if expected == "mkt_reg_cost_avg_amt":
                        payload["filters"] = [{"field": f"{COST}.channel", "raw_text": dimension, "operator": "=",
                                               "value": "mini_program"}]
                    else:
                        payload["group_by"] = [group(f"{COST}.channel", dimension)]
                    result = self.route(question, catalog=catalog, **payload)
                    self.assertNotEqual(result["route"], "clarify", result)
                    checklist = result["checklist"]
                    self.assertEqual([item["metric_id"] for item in checklist["metrics"]], [expected])
                    self.assertEqual([item["field"] for item in checklist["filters"] + checklist["group_by"]],
                                     [f"{COST}.channel"])
                    self.assertEqual([item["time_event"] for item in checklist["time_conditions"]],
                                     [f"{COST}.stat_date"])
                    self.assertIn(catalog.get_metric(expected)["name"], " ".join(checklist["chosen_caliber_notes"]))

    def test_model_group_and_filter_keep_the_main_table_field(self):
        field = f"{LOAN}.product_type"
        result = self.route(
            "2026年按产品统计放款本金，只看产品类别为现金贷。", catalog=self.noisy_catalog,
            metrics=[metric("loan_suc_amt", "放款本金")], group_by=[group(field, "按产品")],
            filters=[{"raw_text": "产品类别为现金贷", "field": field, "operator": "=", "value": "cash_loan"}],
        )
        checklist = result["checklist"]
        self.assertEqual([item["field"] for item in checklist["group_by"] + checklist["filters"]], [field, field])
        result = self.route(
            "2026年按月统计放款本金。", catalog=self.noisy_catalog, metrics=[metric("loan_suc_amt", "放款本金")],
            group_by=[group(None, "按月", "month")],
        )
        self.assertEqual(result["checklist"]["group_by"][0]["field"], f"{LOAN}.disbursement_time")

    def test_time_event_requires_original_event_words_and_checks_same_table_conflict(self):
        question = "2026年5月，领到手的优惠券有多少张？"
        for evidence in ("领到手", "优惠券", "2026年5月", "有多少张", "登记时间"):
            with self.subTest(evidence=evidence):
                result = self.route(
                    question, metrics=[metric("mkt_coupon_grant_cnt", "优惠券")],
                    time_conditions=[{"raw_text": "2026年5月", "time_event": f"{COUPON}.claim_time",
                                      "evidence_text": evidence}],
                )
                actual = result["checklist"]["time_conditions"][0]["time_event"]
                self.assertEqual(actual == f"{COUPON}.claim_time", evidence == "领到手", result)
        result = self.route(
            "2026年5月核销的优惠券有多少张？", metrics=[metric("mkt_coupon_grant_cnt", "优惠券")],
            time_conditions=[{"raw_text": "2026年5月", "time_event": f"{COUPON}.claim_time",
                              "evidence_text": "核销"}],
        )
        self.assertEqual(result["checklist"]["time_conditions"][0]["time_event"], f"{COUPON}.redeem_time")

    def test_time_event_uses_safe_join_or_free_measure_source(self):
        event = f"{USER}.register_time"
        question = "2026年5月正式登记为新用户的借款，放款本金是多少？"
        time = {"raw_text": "2026年5月", "time_event": event, "evidence_text": "正式登记为新用户"}
        result = self.route(question, metrics=[metric("loan_suc_amt", "放款本金")], time_conditions=[time])
        self.assertTrue(self.catalog.find_join_paths([LOAN, USER], safe_only=True))
        self.assertEqual(result["checklist"]["time_conditions"][0]["time_event"], event)
        for invalid in ("mock_calendar_000.month", f"{LOAN}.booking_load_time", f"{LOAN}.product_type"):
            with self.subTest(field=invalid):
                result = self.route(question, catalog=self.noisy_catalog, metrics=[metric("loan_suc_amt", "放款本金")],
                                    time_conditions=[dict(time, time_event=invalid)])
                self.assertNotEqual(result["checklist"]["time_conditions"][0]["time_event"], invalid)
        result = self.route(
            "2026年5月的优惠券面额合计多少？", catalog=self.noisy_catalog,
            metrics=[metric(None, "面额合计", expression_hint=f"SUM({COUPON}.face_value)")],
            time_conditions=[{"raw_text": "2026年5月", "time_event": f"{COUPON}.claim_time"}],
        )
        self.assertEqual(result["checklist"]["time_conditions"][0]["time_event"], f"{COUPON}.claim_time")

    def test_review_time_event_examples(self):
        vintage = "dws_risk_vintage_monthly"
        cases = (
            ("Q3", "2026年5月发的券里还没领取的有多少张？", "2026年5月", f"{COUPON}.grant_time", "发的券",
             [metric(None, "有多少张")], {"raw_text": "还没领取", "field": f"{COUPON}.claim_time", "operator": "is_null"}),
            ("Q4", "2026年5月因城市分级调整换过城市等级的用户有多少？", "2026年5月",
             "dwd_user_city_level_hist.valid_from", "因城市分级调整换过城市等级",
             [metric(None, "用户有多少")], None),
            ("Q5", "放款月在2025年第二季度、账龄满3个月的批次，一共包含多少笔借款？",
             "2025年第二季度", f"{vintage}.cohort_month", "放款月在2025年第二季度",
             [metric(None, "一共包含多少笔借款")],
             {"raw_text": "账龄满3个月", "field": f"{vintage}.mob", "operator": "=", "value": "3"}),
            ("Q6", "2026年3月小程序渠道的投放总花费和带来的注册人数各是多少？",
             "2026年3月", f"{COST}.stat_date", "投放总花费",
             [dict(metric("mkt_acq_cost_amt", "投放总花费"), match="inferred"), metric(None, "带来的注册人数", "m2")],
             {"raw_text": "小程序渠道", "field": f"{COST}.channel", "operator": "=", "value": "mini_program"}),
        )
        for catalog in (self.catalog, self.noisy_catalog):
            for case, question, raw, event, evidence, metrics, condition in cases:
                with self.subTest(case=case, tables=len(catalog.get_scope_tables())):
                    result = self.route(
                        question, catalog=catalog, metrics=metrics, filters=[condition] if condition else [],
                        time_conditions=[{"raw_text": raw, "time_event": event, "evidence_text": evidence}],
                    )
                    self.assertNotEqual(result["route"], "clarify", result)
                    checklist = result["checklist"]
                    self.assertEqual([item["time_event"] for item in checklist["time_conditions"]], [event], result)
                    if condition:
                        self.assertEqual(
                            [(item["field"], item["operator"], item.get("value")) for item in checklist["filters"]],
                            [(condition["field"], condition["operator"], condition.get("value"))],
                        )
                    if case == "Q6":
                        self.assertEqual([item["metric_id"] for item in checklist["metrics"]], ["mkt_acq_cost_amt", None])

    def test_unreachable_time_does_not_offer_a_single_choice_or_default_to_direct(self):
        result = self.route(
            "2026年5月按领到手的时间看注册用户数。", metrics=[metric("user_reg_cnt", "注册用户数")],
            time_conditions=[{"raw_text": "2026年5月", "time_event": f"{COUPON}.claim_time", "evidence_text": "领到手"}],
        )
        self.assertEqual(result["route"], "tool_loop", result)
        self.assertFalse(result["checklist"]["ambiguities"])
        self.assertIsNone(result["checklist"]["time_conditions"][0]["time_event"])

    def test_other_metric_alias_keeps_model_selection_or_surfaces_real_conflict(self):
        result = self.route(
            "2025年广告与渠道总花费是多少？", metrics=[metric("mkt_acq_cost_amt", "注册成本")],
        )
        self.assertEqual(result["checklist"]["metrics"][0]["metric_id"], "mkt_acq_cost_amt")
        self.assertIn("广告与渠道总花费", " ".join(result["checklist"]["chosen_caliber_notes"]))
        result = self.route(
            "2026年按进件统计的授信通过率（进件）是多少？",
            metrics=[metric("credit_suc_user_rate", "授信通过率（进件）")],
        )
        self.assertEqual(result["route"], "clarify")
        self.assertEqual({option["metric_id"] for option in result["clarification"]["options"]},
                         {"credit_suc_user_rate", "credit_suc_order_rate"})

    def test_hidden_metric_is_not_a_valid_model_selection(self):
        card = self.catalog._data["metric_index"]["mkt_reg_cost_avg_amt"]
        with patch.dict(card, exposed=False):
            result = self.route("2025年广告与渠道总花费是多少？",
                                metrics=[metric("mkt_reg_cost_avg_amt", "广告与渠道总花费")])
        self.assertEqual(result["checklist"]["metrics"][0]["metric_id"], "mkt_acq_cost_amt")

    def test_plain_rankings_go_direct(self):
        cases = (
            ("R1", "2026年哪个渠道贡献的放款金额最多？", "哪个渠道", "channel", "最多", "2026"),
            ("R2", "2025年哪个大区的放款金额贡献最大？", "哪个大区", "region", "最大", "2025"),
        )
        for catalog in (self.catalog, self.noisy_catalog):
            for case, question, dimension, column, sort_text, year in cases:
                with self.subTest(case=case, tables=len(catalog.get_scope_tables())):
                    result = self.route(
                        question, catalog=catalog, metrics=[metric("loan_suc_amt", "放款金额")],
                        group_by=[group(f"{LOAN}.{column}", dimension)],
                        sort_limit={"raw_text": sort_text, "by": "m1", "order": "desc", "limit": 1},
                    )
                    self.assertEqual(result["route"], "direct_metric", result)
                    checklist = result["checklist"]
                    self.assertEqual(checklist["intent"], "data_query")
                    self.assertEqual(checklist["group_by"][0]["field"], f"{LOAN}.{column}")
                    as_of = checklist["time_conditions"][0]["as_of"]
                    executable = execution_checklist(checklist, catalog, question, as_of, direct=True)
                    compiled = compile_direct_metric(executable, catalog, as_of=as_of)
                    actual = catalog.db_connector.execute_readonly(compiled["sql"])["rows"]
                    expected = catalog.db_connector.execute_readonly(
                        f"SELECT {column}, SUM(disbursed_amount) FROM {LOAN} "
                        f"WHERE loan_status = 'disbursed' AND disbursement_time >= '{year}-01-01' "
                        f"AND disbursement_time < '{int(year) + 1}-01-01' GROUP BY {column} ORDER BY 2 DESC, 1 LIMIT 1",
                    )["rows"]
                    self.assertEqual(actual, expected)

    def test_filter_operator_normalization_at_both_levels(self):
        for raw, value, expected in (
            ("IN", ["app", "h5"], "in"), ("NOT IN", ["app"], "not_in"),
            ("=", ["app"], "in"), ("NEQ", ["h5"], "not_in"), ("<>", "app", "!="),
            ("EQ", "app", "="), ("GT", 1, ">"), ("GTE", 1, ">="), ("LT", 2, "<"), ("LTE", 2, "<="),
            (" IS  NULL ", None, "is_null"), ("is NOT null", None, "is_not_null"),
            ("BETWEEN", ["app", "h5"], "between"),
        ):
            with self.subTest(operator=raw, value=value):
                item = {"raw_text": "按渠道", "field": f"{LOAN}.channel", "operator": raw, "value": value}
                result = self.route("2026年按渠道筛选放款本金。", metrics=[metric("loan_suc_amt", "放款本金")],
                                    filters=[item], exists_conditions=[{
                                        "target_table": LOAN, "raw_text": "放款本金", "filters": [item],
                                    }])
                checklist = result["checklist"]
                self.assertEqual(checklist["filters"][0]["operator"], expected)
                self.assertEqual(checklist["exists_conditions"][0]["filters"][0]["operator"], expected)
        self.assertEqual(_checklist({"filters": [{"operator": "!=", "value": ("app", "h5")}]})["filters"],
                         [{"operator": "not_in", "value": ["app", "h5"]}])


if __name__ == "__main__":
    unittest.main()
