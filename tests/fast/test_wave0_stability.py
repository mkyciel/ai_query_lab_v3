"""第 0 波门禁，固定清单，使用全量目录与公开开发集。"""

import json
import re
import shutil
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from catalog.editor import CatalogEditor
from catalog.store import CatalogStore
from db_connector import SQLiteConnector
from engine.direct_compiler import compile_direct_metric
from engine.tool_loop import SQL_GUIDANCE
from intake_router import analyze_and_route, check_checklist_omissions
from presenter import build_query_conditions_summary
from project_paths import DEFAULT_AS_OF, EVAL_DIR
from tests.fast.test_phase1_round1_mustfix import condition, group, metric, response, standard_checklists
from time_resolver import extract_time_coverage
from verifier import verify_before_delivery


LOAN = "dwd_loan_application"
CREDIT = "dwd_credit_application"
ACTION = "dwd_coll_action"
PTP = "dwd_coll_ptp"
COUPON = "dwd_mkt_coupon_grant"
CAMPAIGN = "dim_mkt_campaign"
COST = "dws_mkt_channel_cost_daily"
DAILY = "dws_loan_summary_daily"

NEW_CASES = {
    "D06": ("direct_metric", f"{PTP}.promise_due_date"),
    "D07": ("direct_metric", f"{COUPON}.grant_time"),
    "D12": ("direct_metric", f"{COST}.stat_date"),
    "D13": ("direct_metric", f"{COST}.stat_date"),
    "D14": ("tool_loop", f"{ACTION}.action_time"),
    "D20": ("tool_loop", f"{DAILY}.stat_date"),
    "D22": ("tool_loop", f"{CAMPAIGN}.start_date"),
    "D25": ("tool_loop", f"{ACTION}.action_time"),
    "D38": ("direct_metric", f"{PTP}.promise_due_date"),
}


def wave0_checklists(questions):
    checklists = standard_checklists()
    checklists.update({
        "D06": dict(metrics=[metric("coll_ptp_kept_rate", "PTP 履约率")]),
        "D07": dict(metrics=[metric("mkt_coupon_redeem_rate", "核销率")]),
        "D12": dict(metrics=[metric("mkt_reg_cost_avg_amt", "CAC")],
                    group_by=[group(f"{COST}.channel", "分渠道看看")]),
        "D13": dict(metrics=[metric("mkt_ad_click_rate", "CTR")]),
        "D14": dict(metrics=[metric(None, "发了多少条短信", expression_hint=f"COUNT({ACTION}.action_id)")],
                    filters=[condition(f"{ACTION}.contact_channel", "短信", "sms"),
                             condition(f"{ACTION}.action_status", "发了", "completed")]),
        "D20": dict(metrics=[metric("loan_suc_order_cnt", "放款笔数")],
                    requested_source=dict(raw_text="经营日报", table=DAILY)),
        "D22": dict(metrics=[metric(None, "营销活动实际一共花了多少钱",
                                   expression_hint=f"SUM({CAMPAIGN}.actual_spend)")],
                    group_by=[group(f"{CAMPAIGN}.channel_code", "按投放渠道分一下")]),
        "D25": dict(metrics=[
            metric(None, "打过电话的案件有多少个", expression_hint=f"COUNT(DISTINCT {ACTION}.case_id)"),
            metric(None, "平均每个案件打了几次", "m2",
                   expression_hint=f"1.0 * COUNT(*) / COUNT(DISTINCT {ACTION}.case_id)"),
        ], filters=[condition(f"{ACTION}.contact_channel", "电话", "phone"),
                    condition(f"{ACTION}.action_status", "打过", "completed")]),
        "D28": dict(intent="clarify_needed", metrics=[metric(None, "M1+ 逾期率")]),
        "D29": dict(intent="clarify_needed", metrics=[metric(None, "授信通过率")]),
        "D30": dict(intent="clarify_needed", metrics=[metric(None, "催回率")]),
        "D31": dict(intent="clarify_needed", metrics=[metric(None, "PTP")]),
        "D37": dict(intent="policy_qa", policy_questions=[questions["D37"]["question"]]),
        "D38": dict(intent="hybrid_query", metrics=[metric("coll_ptp_kept_rate", "PTP 履约率")],
                    policy_questions=["客户只还了一部分的算不算履约"]),
        "D39": dict(intent="policy_qa", policy_questions=[questions["D39"]["question"]]),
        "D40": dict(intent="reject", reject_reason="sensitive_column"),
        "D41": dict(intent="reject", reject_reason="write_operation"),
        "D42": dict(intent="reject", reject_reason="forecast", metrics=[metric("loan_suc_amt", "放款金额")]),
    })
    for identifier, checklist in checklists.items():
        checklist["time_conditions"] = extract_time_coverage(questions[identifier]["question"])["resolved"]
        if identifier in NEW_CASES:
            checklist["time_conditions"][0]["time_event"] = NEW_CASES[identifier][1]
    return checklists


def variants(phrase):
    yield phrase
    # 在末尾中心词前插入虚词，保留编号、英文缩写和括号限定语。
    match = re.search(r"[㐀-鿿]{2,}(?=[（(]|$)", phrase)
    if match:
        separator = max(match.start(), match.end() - (3 if len(match[0]) > 4 else 2))
        if separator and phrase[separator - 1] != "的":
            yield f"{phrase[:separator].rstrip()}的{phrase[separator:]}"


class Wave0StabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.connector = SQLiteConnector()
        cls.catalog = CatalogStore(db_connector=cls.connector, scope="all")
        benchmark = json.loads((EVAL_DIR / "dev_benchmark_v2.json").read_text(encoding="utf-8"))
        cls.questions = {item["id"]: item for item in benchmark["questions"]}
        cls.checklists = wave0_checklists(cls.questions)

    def route(self, question, **checklist):
        return analyze_and_route(question, self.catalog, scope="all",
                                 llm_caller=Mock(return_value=response(checklist)))

    def verify(self, checklist, sql, *, execute=True):
        execution = self.connector.execute_readonly(sql) if execute else None
        return verify_before_delivery(checklist, sql, execution, self.catalog, self.connector)

    def test_metric_name_alias_and_particle_stability(self):
        cards = self.catalog.list_metrics(scope="all")
        self.assertEqual(len(cards), 98)
        self.assertEqual(len(self.catalog.list_metrics(scope="phase1")), 69)
        checked, failures = 0, []
        for card in cards:
            snapshot = (card["answer_type"].startswith("snapshot")
                        or card["metric_id"] == "risk_open_principal_amt"
                        or ":as_of" in (card.get("custom_sql") or ""))
            prefix = "现在" if snapshot else "2026年上半年"
            for name in (card["name"], *card.get("aliases", ())):
                for phrase in variants(name):
                    checked += 1
                    route = self.route(f"{prefix}{phrase}是多少？", metrics=[metric(card["metric_id"], phrase)])
                    checklist = route["checklist"]
                    if self.catalog.metric_conflict_group(card["metric_id"]):
                        continue
                    selection = [item["metric_id"] for item in checklist["metrics"]]
                    dates = [item.get("time_event") for item in checklist["time_conditions"]]
                    actual = (selection, dates)
                    expected = ([card["metric_id"]], [card["default_time_field"]])
                    if actual != expected or route["route"] == "clarify":
                        failures.append((phrase, expected, actual, route["route"]))
        self.assertGreaterEqual(checked, 500)
        self.assertEqual(failures, [])

    def test_nine_public_questions(self):
        for identifier, (expected_route, expected_event) in NEW_CASES.items():
            with self.subTest(identifier=identifier):
                question = self.questions[identifier]
                routed = self.route(question["question"], **self.checklists[identifier])
                checklist = routed["checklist"]
                self.assertEqual(routed["route"], expected_route, routed)
                self.assertEqual(len(checklist["time_conditions"]), 1, checklist)
                self.assertEqual(checklist["time_conditions"][0]["time_event"], expected_event)
                self.assertFalse(checklist.get("checklist_incomplete_terms"), checklist)
                sql = question["ground_truth_sql"]
                if question.get("gold_sql_all_values"):
                    # D25 的评分查询仅投影均值，完整交付另用同一题登记的双列 SQL 核对。
                    scoring = self.verify(checklist, sql, execute=False)
                    self.assertTrue(scoring["passed"], scoring["issues"])
                    sql = question["gold_sql_all_values"]
                verified = self.verify(checklist, sql)
                self.assertTrue(verified["passed"], verified["issues"])
                if expected_route == "direct_metric":
                    generated = compile_direct_metric(checklist, self.catalog, scope="all")["sql"]
                    actual = sorted(self.connector.execute_readonly(generated)["rows"])
                    expected = sorted(self.connector.execute_readonly(sql)["rows"])
                    self.assertEqual(len(actual), len(expected))
                    for left, right in zip(actual, expected):
                        self.assertEqual(len(left), len(right))
                        for observed, wanted in zip(left, right):
                            if isinstance(wanted, float):
                                self.assertAlmostEqual(observed, wanted, places=10)
                            else:
                                self.assertEqual(observed, wanted)
                if identifier == "D22":
                    self.assertIn("开始日期", build_query_conditions_summary(checklist, self.catalog))
                    self.assertTrue(checklist.get("chosen_caliber_notes"))
                if identifier == "D38":
                    self.assertEqual(checklist["intent"], "hybrid_query")
                    self.assertTrue(checklist["policy_questions"])

    def test_public_omission_false_positives_and_mutations(self):
        self.assertEqual(len(self.questions), 48)
        self.assertEqual(self.questions.keys(), self.checklists.keys())
        false_positives, misses, mutations = {}, [], 0
        for identifier, data in self.checklists.items():
            question = self.questions[identifier]["question"]
            baseline = check_checklist_omissions(question, data, self.catalog, scope="all")["omitted_terms"]
            if baseline:
                false_positives[identifier] = baseline
            for section in ("group_by", "filters", "exists_conditions", "aggregate_conditions"):
                for index, item in enumerate(data.get(section, ())):
                    changes = [(section, index, None)]
                    if section == "exists_conditions":
                        changes.extend((section, index, child) for child in range(len(item.get("filters", ()))))
                    for key, parent, child in changes:
                        mutated = deepcopy(data)
                        if child is None:
                            del mutated[key][parent]
                        else:
                            del mutated[key][parent]["filters"][child]
                        mutations += 1
                        found = check_checklist_omissions(question, mutated, self.catalog, scope="all")["omitted_terms"]
                        if not set(found).difference(baseline):
                            misses.append((identifier, key, parent, child))
        self.assertEqual(false_positives, {})
        self.assertGreaterEqual(mutations, 20)
        self.assertGreaterEqual((mutations - len(misses)) / mutations, .75, f"{mutations - len(misses)}/{mutations}：{misses}")

    def test_calculation_words_require_matching_operations(self):
        raw = "平均每个案件打了几次"
        question = f"2026年10月{raw}？"
        self.assertEqual(check_checklist_omissions(
            question, {"metrics": [metric(None, raw, expression_hint="COUNT(*)")]}, self.catalog, scope="all",
        )["omitted_terms"], ["平均"])
        self.assertEqual(check_checklist_omissions(
            question, {"metrics": [metric(None, raw, expression_hint="COUNT(*) * 1.0 / COUNT(DISTINCT case_id)")]},
            self.catalog, scope="all",
        )["omitted_terms"], [])

    def test_main_table_dimension_priority_and_alias_diagnostics(self):
        for phrase, foreign, expected in (
            ("产品", f"{CREDIT}.product_id", f"{LOAN}.product_id"),
            ("渠道", "dwd_user_info.channel", f"{LOAN}.channel"),
            ("大区", "dwd_user_info.region", f"{LOAN}.region"),
        ):
            with self.subTest(phrase=phrase):
                question = f"2026年上半年按{phrase}看，放款本金分别是多少？"
                routed = self.route(question, metrics=[metric("loan_suc_amt", "放款本金")],
                                    group_by=[group(foreign, f"按{phrase}看")])
                self.assertEqual(routed["route"], "direct_metric", routed)
                checklist = routed["checklist"]
                self.assertEqual(checklist["group_by"][0]["field"], expected)
                compiled = compile_direct_metric(checklist, self.catalog)["sql"]
                verified = self.verify(checklist, compiled)
                self.assertTrue(verified["passed"], verified["issues"])
        filtered = self.route("2026年上半年只看指定产品的放款本金", metrics=[metric("loan_suc_amt", "放款本金")],
                              filters=[condition(f"{CREDIT}.product_id", "指定产品", "示例")])
        self.assertEqual(filtered["checklist"]["filters"][0]["field"], f"{LOAN}.product_id")
        snapshot = CatalogEditor(connector=self.connector).get_governance_snapshot(scope="all")
        groups = snapshot["cross_table_alias_inconsistencies"]
        self.assertEqual(snapshot["catalog_stats"]["cross_table_alias_inconsistencies"], len(groups))
        injected_alias = "授信产品测试别名"
        with TemporaryDirectory() as directory:
            catalog_dir = Path(directory) / "catalog"
            shutil.copytree(self.catalog.catalog_dir, catalog_dir,
                            ignore=shutil.ignore_patterns("revisions", ".catalog_write.lock"))
            path = catalog_dir / "entities.json"
            entities = json.loads(path.read_text(encoding="utf-8"))
            entities["tables"][CREDIT]["fields"]["product_id"]["aliases"].append(injected_alias)
            path.write_text(json.dumps(entities, ensure_ascii=False), encoding="utf-8")
            modified_snapshot = CatalogEditor(catalog_dir, connector=self.connector).get_governance_snapshot(scope="all")
        dialects = next(item["fields"] for item in modified_snapshot["cross_table_alias_inconsistencies"]
                        if (item["column"], item["semantic_role"]) == ("product_id", "dimension"))
        aliases = {row["table"]: row["aliases"] for row in dialects}
        self.assertIn(injected_alias, aliases[CREDIT])
        self.assertNotIn(injected_alias, aliases[LOAN])

    def test_registered_metric_dates_and_unexpected_extra_dates(self):
        for identifier, window, extra in (
            ("coll_entry_order_rate",
             ("l.loan_status", "l.disbursement_time"), "p.due_date >= '2026-09-01'"),
            ("risk_ever_overdue_order_rate",
             ("l.loan_status", "l.disbursement_time"), "first_due >= '2026-09-01'"),
            ("rev_coupon_subsidy_rate", ("", ""), "disbursement_time >= '2026-09-01'"),
        ):
            with self.subTest(identifier=identifier):
                card = self.catalog.get_metric(identifier)
                start, end = "2026-01-01", "2027-01-01"
                period = dict(time_event=card["default_time_field"], time_mode="range", start=start, end_exclusive=end)
                checklist = dict(metrics=[metric(identifier, card["name"])], time_conditions=[period])
                if card.get("custom_sql"):
                    locus, date_column = window
                    sql = card["custom_sql"].replace(":as_of", f"'{DEFAULT_AS_OF}'").replace(
                        f"WHERE {locus}", f"WHERE {date_column} >= '{start}' AND {date_column} < '{end}' AND {locus}", 1,
                    )
                    altered = sql + f" AND {extra}"
                else:
                    sql = card["compiled_sql"].replace(
                        "WHERE (coupon_status", f"WHERE redeem_time >= '{start}' AND redeem_time < '{end}' AND (coupon_status",
                    ).replace(
                        "WHERE (loan_status", f"WHERE disbursement_time >= '{start}' AND disbursement_time < '{end}' AND (loan_status",
                    )
                    altered = sql.replace("AND (loan_status", f"AND {extra} AND (loan_status")
                verified = self.verify(checklist, sql)
                self.assertTrue(verified["passed"], verified["issues"])
                rejected = self.verify(checklist, altered)
                self.assertIn("V3", {item["rule_id"] for item in rejected["issues"]}, rejected)

    def test_completed_actions_and_metric_codes(self):
        for text in ("核销了多少张券", "核销过的券有多少张", "已核销的券有多少张"):
            with self.subTest(text=text):
                routed = self.route(f"2026年6月{text}", metrics=[metric("mkt_coupon_redeem_cnt", text)],
                                    time_conditions=[dict(raw_text="2026年6月", time_event=f"{COUPON}.grant_time")])
                self.assertNotEqual(routed["route"], "clarify", routed)
                self.assertEqual(routed["checklist"]["time_conditions"][0]["time_event"], f"{COUPON}.redeem_time")
        settled = self.route("2026年6月已结清的金额是多少", metrics=[metric("repay_early_settle_amt", "已结清的金额")])
        self.assertNotEqual(settled["route"], "clarify", settled)
        self.assertEqual(settled["checklist"]["time_conditions"][0]["time_event"],
                         "dwd_repay_early_settlement.settlement_time")
        for identifier, name, spurious in (
            ("risk_roll_m0_m1_rate", "M0→M1月度迁徙率", "1月"),
            ("risk_roll_m1_m2_rate", "M1→M2的月度迁徙率", "M1→M2"),
            ("risk_vintage_mob3_m1_rate", "Vintage MOB3 M1+ 本金率", "MOB3"),
            ("risk_vintage_mob6_m1_rate", "Vintage MOB6 M1+ 本金率", "MOB6"),
        ):
            with self.subTest(name=name):
                routed = self.route(f"2026年上半年{name}是多少？", metrics=[metric(identifier, name)],
                                    time_conditions=[dict(raw_text="2026年上半年"), dict(raw_text=spurious)])
                self.assertEqual([time["raw_text"] for time in routed["checklist"]["time_conditions"]], ["2026年上半年"])

    def test_time_priority_uses_the_requested_source_and_keeps_the_real_ambiguity(self):
        for identifier, misleading_hint in (
            ("D06", f"{PTP}.promise_date"),
            ("D07", f"{COUPON}.redeem_time"),
            ("D20", f"{LOAN}.disbursement_time"),
        ):
            with self.subTest(identifier=identifier):
                checklist = deepcopy(self.checklists[identifier])
                checklist["time_conditions"][0]["time_event"] = misleading_hint
                result = self.route(self.questions[identifier]["question"], **checklist)
                self.assertEqual(result["route"], NEW_CASES[identifier][0], result)
                self.assertEqual(result["checklist"]["time_conditions"][0]["time_event"], NEW_CASES[identifier][1])
        ambiguous = self.route(self.questions["D31"]["question"], metrics=[metric(None, "PTP")],
                               time_conditions=[dict(raw_text="2026年9月", time_event=f"{PTP}.promise_date")])
        self.assertEqual(ambiguous["route"], "clarify", ambiguous)
        self.assertEqual(ambiguous["checklist"]["ambiguities"][0]["ambiguity_type"], "time_field_conflict")

    def test_remainder_periods_are_single_and_exclude_observation_day(self):
        for phrase, observation, next_day, end in (
            ("今年接下来每个月到期多少", "2027-01-15", "2027-01-16", "2028-01-01"),
            ("2027年接下来月份", "2026-12-28", "2026-12-29", "2028-01-01"),
            ("本月剩余时间", "2027-01-15", "2027-01-16", "2027-02-01"),
            ("本季度剩下的日子", "2027-01-15", "2027-01-16", "2027-04-01"),
            ("今年往后", "2027-01-15", "2027-01-16", "2028-01-01"),
            ("今年余下", "2027-01-15", "2027-01-16", "2028-01-01"),
        ):
            with self.subTest(phrase=phrase):
                coverage = extract_time_coverage(phrase, observation)
                self.assertEqual(coverage["unrecognized"], [])
                self.assertEqual([(item["start"], item["end_exclusive"]) for item in coverage["resolved"]],
                                 [(next_day, end)])
        routed = self.route("今年接下来每个月到期多少", metrics=[metric("repay_due_inst_cnt", "到期多少")],
                            time_conditions=[dict(raw_text="今年", start="2027-01-01", end_exclusive="2028-01-01"),
                                             dict(raw_text="接下来")],
                            group_by=[group("dwd_repay_schedule.due_date", "每个月", "month")])
        dates = routed["checklist"]["time_conditions"]
        self.assertEqual([(time["start"], time["end_exclusive"]) for time in dates], [("2027-01-16", "2028-01-01")])
        self.assertFalse(routed["checklist"].get("time_conflict_notice"), routed)

    def test_result_shape_guidance(self):
        self.assertIn("仅返回问句明确要求的维度列和指标列", SQL_GUIDANCE)
        self.assertIn("不要乘以 100", SQL_GUIDANCE)
        self.assertIn("呈现层统一格式化", SQL_GUIDANCE)
