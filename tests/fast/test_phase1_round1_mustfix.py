"""第一批整改的程序验收，仅使用仓库公开开发集和本地测试问句。"""

import json
import unittest
from copy import deepcopy
from unittest.mock import Mock

from catalog.store import CatalogStore
from db_connector import SQLiteConnector
from engine.direct_compiler import compile_direct_metric
from intake_router import analyze_and_route, check_checklist_omissions
from pipeline import run_query_v3
from project_paths import EVAL_DIR
from time_resolver import extract_time_coverage
from tools.run_phase1_eval import select_questions
from verifier import verify_before_delivery


USER = "dwd_user_info"
LOAN = "dwd_loan_application"
CREDIT = "dwd_credit_application"
CASE = "dwd_coll_case"
REPAY = "dwd_repay_schedule"
HISTORY = "dwd_user_risk_level_hist"


def metric(metric_id, raw, identifier="m1", **options):
    return dict(id=identifier, metric_id=metric_id, raw_text=raw, **options)


def group(field, raw, grain="raw", **options):
    return dict(field=field, raw_text=raw, grain=grain, **options)


def condition(field, raw, value, operator="="):
    return dict(field=field, raw_text=raw, operator=operator, value=value)


def exists(table, raw, **options):
    return dict(target_table=table, raw_text=raw, **options)


def response(data):
    return {"content": json.dumps({"intent": "data_query", **data}, ensure_ascii=False)}


def standard_checklists():
    """查询要求按公开题目原文独立标注。"""
    return {
        "D01": dict(metrics=[metric("user_reg_cnt", "新注册了多少用户")],
                    group_by=[group(f"{USER}.channel", "按注册渠道拆开看一下")]),
        "D02": dict(metrics=[metric("credit_apply_order_cnt", "授信申请量")]),
        "D03": dict(metrics=[metric("loan_suc_amt", "放款本金")],
                    group_by=[group(f"{LOAN}.region", "各大区")]),
        "D04": dict(metrics=[metric("credit_avg_amt", "授信件均")]),
        "D05": dict(metrics=[metric("rev_loan_weighted_annual_rate", "加权平均年化利率")],
                    group_by=[group(f"{LOAN}.product_type", "按产品类别分开列")]),
        "D08": dict(metrics=[metric("risk_open_principal_amt", "在贷本金余额")],
                    group_by=[group(f"{LOAN}.product_type", "按产品类别分一下")]),
        "D09": dict(metrics=[metric("coll_recovered_principal_amt", "一共催回了多少本金")],
                    group_by=[group(f"{CASE}.entry_bucket", "按入催时的账龄桶分一下")]),
        "D10": dict(metrics=[metric("loan_apply_order_cnt", "发起的借款申请")],
                    filters=[condition(f"{LOAN}.channel", "小程序端", "mini_program")]),
        "D11": dict(metrics=[metric("user_reg_cnt", "用户有多少")],
                    filters=[condition(f"{USER}.gender", "男性", "male")]),
        "D15": dict(metrics=[metric("credit_suc_amt", "批下来的额度一共多少钱")]),
        "D16": dict(metrics=[metric("loan_net_arrival_amt", "用户实际到卡的钱一共有多少")]),
        "D17": dict(metrics=[metric("loan_suc_user_cnt", "成功借到钱的有多少人")],
                    filters=[condition(f"{LOAN}.channel", "后来在 App 上", "app")],
                    exists_conditions=[exists(USER, "从 H5 注册进来的用户",
                                              filters=[condition(f"{USER}.channel", "H5", "h5")])]),
        "D18": dict(metrics=[metric("credit_apply_order_cnt", "授信进件")],
                    group_by=[group(f"{HISTORY}.risk_level", "按申请当时客户的风险等级分",
                                    point_in_time=f"{CREDIT}.apply_time")]),
        "D19": dict(metrics=[metric(None, "借款申请的申请金额合计", expression_hint="SUM(dwd_loan_application.loan_amount)")]),
        "D21": dict(metrics=[metric("loan_suc_amt", "放出去的本金")],
                    group_by=[group(f"{LOAN}.channel", "按放款渠道看，各渠道")]),
        "D23": dict(metrics=[metric("credit_suc_amt", "批的额度加起来")],
                    filters=[condition(f"{CREDIT}.credit_status", "审批通过", "approved")],
                    exists_conditions=[exists(LOAN, "后来真的成功借过钱",
                                              filters=[condition(f"{LOAN}.loan_status", "成功借过钱", "disbursed")])]),
        "D24": dict(metrics=[metric("loan_suc_order_cnt", "放款的借款")],
                    exists_conditions=[exists(CASE, "进过催收")]),
        "D26": dict(metrics=[metric("loan_suc_user_cnt", "成功借到款的客户有多少人")],
                    aggregate_conditions=[dict(raw_text="一年里借了两笔及以上", entity_key=f"{LOAN}.user_id",
                                               agg_expr="COUNT(*) >= 2")]),
        "D27": dict(metrics=[metric("loan_suc_amt", "当初放款本金加起来")],
                    exists_conditions=[exists(REPAY, "曾经出现过逾期",
                                              filters=[condition(f"{REPAY}.overdue_days", "逾期", 0, ">")])]),
        "D32": dict(metrics=[metric("credit_suc_user_rate", "授信通过率", expression_hint="按用户去重算")]),
        "D33": dict(metrics=[metric("credit_avg_amt", "平均授信额度")]),
        "D34": dict(metrics=[metric("coll_recovery_amt_rate", "资金财务口径的催回率")],
                    group_by=[group(f"{CASE}.entry_date", "按入催月份", "month")]),
        "D35": dict(metrics=[metric("credit_audit_suc_order_rate", "按进件笔数算的授信审批通过率")],
                    policy_questions=["为什么待审批的单子不算进分母"]),
        "D36": dict(metrics=[metric("risk_fpd7_order_rate", "放款的借款 FPD7")],
                    policy_questions=["最近才放的款为什么不算进去"]),
        "D43": dict(metrics=[metric(None, "应还的本金", expression_hint="SUM(dwd_repay_schedule.principal_due)"),
                             metric(None, "利息", "m2", expression_hint="SUM(dwd_repay_schedule.interest_due)")],
                    requested_source=dict(table=REPAY, raw_text="按还款计划")),
        "D44": dict(metrics=[metric("user_reg_cnt", "新增了多少用户")]),
        "D45": dict(metrics=[metric("loan_suc_amt", "放款金额")],
                    group_by=[group(f"{LOAN}.disbursement_time", "每个月", "month")],
                    derived_calcs=[dict(raw_text="环比变化", calc_type="mom", base_metric="m1")]),
        "D46": dict(metrics=[metric("credit_apply_order_cnt", "授信申请量")],
                    group_by=[group(f"{CREDIT}.apply_time", "每个月", "month")],
                    derived_calcs=[dict(raw_text="和2025年同月比，同比增长", calc_type="yoy", base_metric="m1")]),
        "D47": dict(metrics=[metric("mkt_campaign_loan_suc_user_cnt", "放款客户")],
                    group_by=[group(f"{LOAN}.campaign_id", "哪些营销活动")],
                    sort_limit=dict(raw_text="最多？列前5个", by="m1", order="desc", limit=5)),
        "D48": dict(metrics=[metric("coll_entry_case_cnt", "承接了多少")],
                    group_by=[group(f"{CASE}.agency_code", "各催收机构")],
                    derived_calcs=[dict(raw_text="占比", calc_type="share", base_metric="m1")]),
    }


class Phase1Round1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.connector = SQLiteConnector()
        cls.catalog = CatalogStore(db_connector=cls.connector, scope="phase1")
        benchmark = json.loads((EVAL_DIR / "dev_benchmark_v2.json").read_text(encoding="utf-8"))
        cls.questions = {item["id"]: item for item in select_questions(benchmark, include_non_sql=False)}
        cls.checklists = standard_checklists()
        for identifier, checklist in cls.checklists.items():
            checklist["time_conditions"] = extract_time_coverage(cls.questions[identifier]["question"])["resolved"]

    def verify(self, checklist, sql):
        execution = self.connector.execute_readonly(sql)
        return verify_before_delivery(checklist, sql, execution, self.catalog, self.connector)

    def route(self, identifier):
        question = self.questions[identifier]["question"]
        return analyze_and_route(question, self.catalog, llm_caller=Mock(return_value=response(self.checklists[identifier])))

    def test_public_sql_omissions_by_deleting_each_condition(self):
        self.assertEqual(set(self.questions), set(self.checklists))
        self.assertEqual(len(self.checklists), 30)
        false_positives, misses = {}, []
        mutations = 0
        sections = ("filters", "group_by", "exists_conditions", "aggregate_conditions", "derived_calcs", "sort_limit")
        for identifier, checklist in self.checklists.items():
            question = self.questions[identifier]["question"]
            baseline = check_checklist_omissions(question, checklist, self.catalog)["omitted_terms"]
            if baseline:
                false_positives[identifier] = baseline
            for section in sections:
                values = checklist.get(section) or []
                for index in range(1 if isinstance(values, dict) else len(values)):
                    mutated = deepcopy(checklist)
                    if isinstance(values, dict):
                        del mutated[section]
                    else:
                        del mutated[section][index]
                    mutations += 1
                    found = check_checklist_omissions(question, mutated, self.catalog)["omitted_terms"]
                    if not set(found).difference(baseline):
                        misses.append((identifier, section, index))
        self.assertGreaterEqual(mutations, 20)
        self.assertLessEqual(len(misses) / mutations, .25, f"{mutations - len(misses)}/{mutations}：{misses}")
        self.assertLessEqual(len(false_positives) / 30, .10, false_positives)

    def test_empty_checklists_never_pass_public_sql(self):
        passed = [identifier for identifier, item in self.questions.items()
                  if self.verify({}, item["ground_truth_sql"])["passed"]]
        self.assertEqual(passed, [])
        blank = {"metrics": [{"id": "m1", "metric_id": None, "raw_text": " "}], "policy_questions": [" "]}
        self.assertFalse(self.verify(blank, self.questions["D01"]["ground_truth_sql"])["passed"])
        caller = Mock(side_effect=[{"content": "错误格式"}, {"content": "错误格式"},
                                   {"content": f"SELECT COUNT(*) FROM {USER}"}])
        result = run_query_v3(self.questions["D01"]["question"], catalog=self.catalog, llm_caller=caller, eval_mode=True)
        self.assertEqual(result["status"], "unverified_fallback")
        self.assertFalse(result["verification"]["passed"])
        self.assertIn("无法核实", result["answer_text"])

    def test_supplement_runs_once_and_persists_missing_terms(self):
        question = self.questions["D11"]["question"]
        checklist = deepcopy(self.checklists["D11"])
        filters = checklist.pop("filters")
        caller = Mock(side_effect=[response(checklist), response({"filters": filters})])
        repaired = analyze_and_route(question, self.catalog, llm_caller=caller)
        self.assertEqual(repaired["route"], "direct_metric")
        self.assertEqual(repaired["llm_calls"], 2)
        self.assertIn("男性", caller.call_args.args[2][-1]["content"])
        sql = f"SELECT COUNT(*) FROM {USER} WHERE register_time >= '2026-01-01' AND register_time < '2027-01-01'"
        caller = Mock(side_effect=[response(checklist), response({}), {"content": sql}])
        result = run_query_v3(question, catalog=self.catalog, llm_caller=caller, eval_mode=True)
        self.assertEqual(result["status"], "unverified_fallback")
        self.assertEqual(result["verification_badge"], "答案未核实")
        self.assertIn("以下要求没有体现：男性", result["answer_text"])
        self.assertEqual(caller.call_count, 3)
        self.assertEqual(result["rows"], self.connector.execute_readonly(sql)["rows"])

    def test_hybrid_direct_sql_excludes_filters_from_the_policy_question(self):
        question = self.questions["D35"]["question"]
        checklist = deepcopy(self.checklists["D35"])
        checklist.update(intent="hybrid_query", filters=[condition(f"{CREDIT}.credit_status", "待审批", "pending")])
        caller = Mock(side_effect=[response(checklist), {"content": "按已完成审批的进件统计。"}])
        result = run_query_v3(question, catalog=self.catalog, llm_caller=caller, eval_mode=True)
        self.assertEqual(result["route"], "direct_metric", result["verification"])
        self.assertEqual(result["status"], "answered")
        self.assertFalse(result["checklist"]["filters"])
        expected = self.connector.execute_readonly(self.questions["D35"]["ground_truth_sql"])["rows"]
        self.assertEqual(result["rows"], expected)

    def test_group_routing_and_snapshot_verification(self):
        for identifier in ("D01", "D03", "D05", "D08", "D34", "D18"):
            with self.subTest(identifier=identifier):
                result = self.route(identifier)
                expected = "tool_loop" if identifier == "D18" else "direct_metric"
                self.assertEqual(result["route"], expected, result)
        for identifier in ("D08", "D09"):
            with self.subTest(identifier=identifier):
                checklist = self.route(identifier)["checklist"]
                sql = self.questions[identifier]["ground_truth_sql"]
                verification = self.verify(checklist, sql)
                self.assertTrue(verification["passed"], verification["issues"])
        checklist = self.route("D08")["checklist"]
        sql = self.questions["D08"]["ground_truth_sql"]
        for predicate in ("p.due_date = '2027-01-15'", "p.due_date < '2027-01-16'",
                          "DATE(p.due_date) BETWEEN '2027-01-01' AND '2027-01-15'"):
            rejected = self.verify(checklist, sql.replace("GROUP BY", f"WHERE {predicate} GROUP BY"))
            self.assertFalse(rejected["passed"])
            self.assertIn("清单未要求", rejected["retry_prompt"])

    def test_time_conflict_and_invalid_or_model_only_dates(self):
        raw = "2026年3月15日"
        question = f"{raw}注册用户数是多少？"
        checklist = dict(metrics=[metric("user_reg_cnt", "注册用户数")],
                         time_conditions=[dict(raw_text=raw, start="2026-03-01", end_exclusive="2026-04-01")])
        sql = f"SELECT COUNT(*) FROM {USER} WHERE register_time >= '2026-03-15' AND register_time < '2026-03-16'"
        result = run_query_v3(question, catalog=self.catalog, eval_mode=True,
                              llm_caller=Mock(side_effect=[response(checklist), {"content": sql}]))
        self.assertEqual(result["status"], "unverified_fallback")
        self.assertIn("时间范围存在分歧", result["answer_text"])
        self.assertEqual(result["checklist"]["time_conditions"][0]["start"], "2026-03-15")
        for phrase in ("2026年3月中旬前三天", "2026年3月的前两个工作日", "上周三"):
            with self.subTest(phrase=phrase):
                checklist["time_conditions"] = [dict(raw_text=phrase, start="2026-03-15", end_exclusive="2026-03-16")]
                result = analyze_and_route(f"{phrase}注册用户数是多少？", self.catalog,
                                           llm_caller=Mock(return_value=response(checklist)))
                self.assertEqual(result["route"], "tool_loop")
                self.assertTrue(result["checklist"]["time_from_model"], result)
                self.assertEqual(result["checklist"]["time_conditions"][0]["start"], "2026-03-15")
        checklist["time_conditions"] = [dict(raw_text="上周三", start="2026-02-30", end_exclusive="2026-03-01")]
        result = analyze_and_route("上周三注册用户数是多少？", self.catalog, llm_caller=Mock(return_value=response(checklist)))
        rejected = self.verify(result["checklist"], f"SELECT COUNT(*) FROM {USER}")
        self.assertFalse(rejected["passed"])
        self.assertIn("缺少可核实的起止日期", rejected["retry_prompt"])

    def test_time_event_tracks_the_population_clause(self):
        cases = (
            (self.questions["D17"]["question"], self.checklists["D17"], f"{USER}.register_time"),
            ("2025年注册的用户；后来授信申请量是多少？",
             dict(metrics=[metric("credit_apply_order_cnt", "授信申请量")],
                  exists_conditions=[exists(USER, "注册的用户")]), f"{USER}.register_time"),
            ("2025年完成借款审批的订单，后来放出去的本金有多少？",
             dict(metrics=[metric("loan_suc_amt", "放出去的本金")]), f"{LOAN}.decision_time"),
            ("2025年入催的案件？后来一共催回了多少本金？",
             dict(metrics=[metric("coll_recovered_principal_amt", "一共催回了多少本金")]), f"{CASE}.entry_date"),
        )
        for question, checklist, expected in cases:
            for hint in (None, expected):
                with self.subTest(question=question, hint=hint):
                    payload = dict(checklist, time_conditions=[dict(raw_text="2025年", time_event=hint)])
                    result = analyze_and_route(question, self.catalog, llm_caller=Mock(return_value=response(payload)))
                    self.assertEqual(result["checklist"]["time_conditions"][0]["time_event"], expected, result)

    def test_default_event_and_grouping_bind_to_each_metric(self):
        measures = [metric("loan_apply_order_cnt", "借款申请量"), metric("loan_suc_order_cnt", "成功放款笔数", "m2")]
        question = "2026年6月的借款申请量和成功放款笔数分别是多少"
        where = "{field} >= '2026-06-01' AND {field} < '2026-07-01'"
        first = f"(SELECT COUNT(*) FROM {LOAN} WHERE {where.format(field='apply_time')})"
        second = (f"(SELECT COUNT(*) FROM {LOAN} WHERE loan_status = 'disbursed' "
                  f"AND {where.format(field='disbursement_time')})")
        caller = Mock(side_effect=[response(dict(metrics=measures)), {"content": f"SELECT {first}, {second}"}])
        result = run_query_v3(question, catalog=self.catalog, llm_caller=caller, eval_mode=True)
        self.assertEqual(result["status"], "answered", result)
        self.assertEqual(result["rows"], [[484, 423]])
        expected = {(f"{LOAN}.apply_time", ("m1",)), (f"{LOAN}.disbursement_time", ("m2",))}
        self.assertEqual({(item["time_event"], tuple(item["applies_to_metrics"]))
                          for item in result["checklist"]["time_conditions"]}, expected)
        wrong = self.verify(result["checklist"], f"SELECT {first}, {second.replace('disbursement_time', 'apply_time')}")
        self.assertIn("disbursement_time", wrong["retry_prompt"])
        grouped = analyze_and_route(
            question + "，按月列出。", self.catalog,
            llm_caller=Mock(return_value=response(dict(metrics=measures, group_by=[group(None, "按月", "month")]))),
        )["checklist"]
        self.assertEqual({(item["field"], tuple(item["applies_to_metrics"])) for item in grouped["group_by"]}, expected)
        monthly = f"""WITH applications AS (
            SELECT substr(apply_time, 1, 7) AS bucket, COUNT(*) AS volume
            FROM {LOAN} WHERE {where.format(field='apply_time')} GROUP BY 1
        ), funded AS (
            SELECT substr(disbursement_time, 1, 7) AS bucket, COUNT(*) AS volume
            FROM {LOAN} WHERE {where.format(field='disbursement_time')} AND loan_status = 'disbursed' GROUP BY 1
        )
        SELECT a.bucket, a.volume, f.volume FROM applications AS a LEFT JOIN funded AS f ON a.bucket = f.bucket"""
        verified = self.verify(grouped, monthly)
        self.assertTrue(verified["passed"], verified["issues"])
        caller = Mock(side_effect=[
            response(dict(metrics=measures, group_by=[group(None, "按月", "month")])), {"content": monthly},
        ])
        result = run_query_v3(question + "，按月列出。", catalog=self.catalog, llm_caller=caller, eval_mode=True)
        self.assertEqual(result["rows"], [["2026-06", 484, 423]])
        self.assertEqual(result["display_columns"], ["月份", "借款申请量", "成功放款笔数"])

    def test_structured_exists_requires_local_filters_bounds_and_order(self):
        checklist = dict(metrics=[metric("credit_suc_amt", "获批额度")],
                         exists_conditions=[exists(LOAN, "后来成功放款",
                             predicate="兼容旧描述", filters=[condition(f"{LOAN}.loan_status", "成功放款", "disbursed")],
                             time_conditions=[dict(time_event=f"{LOAN}.disbursement_time",
                                                   start="2026-06-01", end_exclusive="2026-07-01")],
                             temporal_relation="after_main")])
        sql = f"""SELECT SUM(c.approved_amount) FROM {CREDIT} AS c
                  WHERE c.credit_status = 'approved'
                    AND EXISTS (SELECT 1 FROM {LOAN} AS l WHERE l.credit_apply_id = c.credit_apply_id
                    AND l.loan_status = 'disbursed' AND l.disbursement_time >= '2026-06-01'
                    AND l.disbursement_time < '2026-07-01' AND l.disbursement_time > c.decision_time)"""
        self.assertTrue(self.verify(checklist, sql)["passed"])
        for changed in (sql.replace("AND l.loan_status = 'disbursed'", ""),
                        sql.replace("AND l.disbursement_time < '2026-07-01'", ""),
                        sql.replace("> c.decision_time", "< c.decision_time")):
            self.assertIn("V4", {issue["rule_id"] for issue in self.verify(checklist, changed)["issues"]})

    def test_historical_snapshot_uses_registered_measure_and_maturity(self):
        checklist = dict(metrics=[metric("risk_fpd7_order_rate", "FPD7")],
                         time_conditions=[dict(time_mode="as_of_snapshot", as_of="2026-10-15")])
        sql = compile_direct_metric(checklist, self.catalog)["sql"]
        result = self.verify(checklist, sql)
        self.assertTrue(result["passed"], result["issues"])
        self.assertFalse(self.verify(checklist, f"SELECT COUNT(*) FROM {LOAN}")["passed"])
        d18 = self.route("D18")["checklist"]
        d18["time_conditions"].clear()
        sql = self.questions["D18"]["ground_truth_sql"]
        join, remaining = sql.split(" AND date(c.apply_time)", 1)
        intervals, tail = remaining.split(" WHERE ", 1)
        groups = tail[tail.index("GROUP BY"):]
        sql = f"{join} WHERE date(c.apply_time){intervals} {groups}"
        self.assertTrue(self.verify(d18, sql)["passed"])

    def test_program_derived_window_component_expansion_and_duration(self):
        raw = "授信审批通过率（订单）"
        card = self.catalog.get_metric("credit_audit_suc_order_rate")
        checklist = dict(metrics=[metric(card["metric_id"], raw, expand_components=True)],
                         group_by=[group(None, "按季", "quarter")],
                         derived_calcs=[dict(raw_text="环比", calc_type="mom", base_metric="m1",
                                             compare_metric="m2", extra_window_needed="prev_1_year")])
        caller = Mock(return_value=response(checklist))
        result = analyze_and_route(f"2026年按季看{raw}及各项，环比是多少？", self.catalog, llm_caller=caller)
        result = result["checklist"]
        self.assertEqual([item["metric_id"] for item in result["metrics"]],
                         [card["metric_id"], card["numerator_id"], card["denominator_id"]])
        self.assertEqual(result["derived_calcs"][0]["extra_window_needed"], "prev_1_quarter")
        self.assertEqual(result["derived_calcs"][0]["compare_metric"], "m2")
        self.assertNotIn("extra_window_needed", caller.call_args_list[0].args[2][0]["content"])
        checklist = deepcopy(self.checklists["D26"])
        checklist["time_conditions"].append(dict(raw_text="一年里"))
        caller = Mock(return_value=response(checklist))
        intake = analyze_and_route(self.questions["D26"]["question"], self.catalog, llm_caller=caller)
        self.assertEqual(len(intake["checklist"]["time_conditions"]), 1)
        self.assertIn("一年里", intake["checklist"]["aggregate_conditions"][0]["raw_text"])
