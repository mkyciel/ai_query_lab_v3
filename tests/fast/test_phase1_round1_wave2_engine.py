"""第二批引擎整改验收，使用公开开发库与模拟模型。"""

import json
import re
import unittest
from unittest.mock import Mock, patch

from catalog.store import CatalogStore
from db_connector import SQLiteConnector
from engine.direct_compiler import compile_direct_metric
from engine import fallback
from engine.tool_loop import _LoopBudget, run_tool_loop
from intake_router import analyze_and_route, check_checklist_omissions, dump_json, execution_checklist
from pipeline import run_query_v3
from presenter import build_query_conditions_summary, present_result
from project_paths import EVAL_DIR
from verifier import verify_before_delivery


USERS = "dwd_user_info"
CREDIT = "dwd_credit_application"
COUPON = "dwd_mkt_coupon_grant"
VINTAGE = "dws_risk_vintage_monthly"
LOAN = "dwd_loan_application"
REGISTERED = f"{USERS}.register_time"
CREDIT_APPLIED = f"{CREDIT}.apply_time"
BATCH_MONTH = f"{VINTAGE}.cohort_month"


def metric(identifier, raw):
    return {"id": "m1", "metric_id": identifier, "raw_text": raw}


def time_condition(field, start="2026-01-01", end="2027-01-01", **extra):
    return {"time_event": field, "time_mode": "range", "start": start, "end_exclusive": end, **extra}


def group(field, grain, raw=None):
    return {"field": field, "grain": grain, "raw_text": raw}


def intake(**entries):
    return {"content": json.dumps({"intent": "data_query", **entries}, ensure_ascii=False)}


def tool(name, arguments):
    return {"type": "function", "function": {"name": name, "arguments": arguments}}


class Wave2EngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.connector = SQLiteConnector()
        cls.catalog = CatalogStore(db_connector=cls.connector)
        public = json.loads((EVAL_DIR / "dev_benchmark_v2.json").read_text(encoding="utf-8"))
        cls.public = {item["id"]: item for item in public["questions"]}

    def route(self, question, **entries):
        return analyze_and_route(question, self.catalog, llm_caller=Mock(return_value=intake(**entries)))

    def verify(self, sql, checklist, *, rule=None, note=None, execute=True):
        checklist = {"metrics": [metric("user_reg_cnt", "数量")], **checklist}
        execution = self.connector.execute_readonly(sql) if execute else None
        result = verify_before_delivery(checklist, sql, execution, self.catalog, self.connector)
        if rule:
            self.assertIn(rule, [issue["rule_id"] for issue in result["issues"]], result)
            self.assertFalse(result["passed"], result)
        else:
            self.assertTrue(result["passed"], result["issues"])
        if note:
            self.assertIn(note, {issue["rule_id"] for issue in result["issues"] if issue["severity"] == "note"}, result)
        return execution["rows"] if execution else None

    def test_7a_positive_existence_join_equivalents(self):
        checklist = {"metrics": [metric("user_reg_cnt", "用户数")], "exists_conditions": [{
            "target_table": CREDIT, "join_hint": "user_id",
            "filters": [{"field": f"{CREDIT}.credit_status", "operator": "=", "value": "approved"}],
        }]}
        select_from = f"user_id FROM {CREDIT} WHERE credit_status = 'approved'"
        subquery = f"SELECT {select_from}"
        reference = f"SELECT COUNT(*) FROM {USERS} u WHERE u.user_id IN ({subquery})"
        expected = self.verify(reference, checklist)
        equivalents = (
            f"SELECT COUNT(*) FROM {USERS} u JOIN (SELECT DISTINCT {select_from}) c ON c.user_id = u.user_id",
            f"SELECT COUNT(*) FROM {USERS} u JOIN ({subquery} GROUP BY user_id) c ON c.user_id = u.user_id",
            f"""SELECT COUNT(DISTINCT u.user_id) FROM {USERS} u JOIN {CREDIT} c
                ON c.user_id = u.user_id AND c.credit_status IN ('approved')""",
            f"""SELECT COUNT(DISTINCT u.user_id) FROM {USERS} u JOIN {CREDIT} c
                ON c.user_id = u.user_id WHERE c.credit_status = 'approved'""",
        )
        for sql in equivalents:
            with self.subTest(sql=sql):
                self.assertEqual(self.verify(sql, checklist), expected)
        self.verify(equivalents[3].replace(" = 'approved'", " <> 'approved'"), checklist, note="V4")
        self.verify(equivalents[3] + " AND c.credit_status <> 'approved'", checklist, note="V4")
        self.verify(equivalents[3].replace("DISTINCT u.user_id", "*"), checklist, rule="V6")
        self.verify(equivalents[3].replace("JOIN", "LEFT JOIN").replace(
            "WHERE c.credit_status = 'approved'", "WHERE c.user_id IS NULL"
        ), checklist, note="V4")

    def test_7a_negated_existence_join_equivalents(self):
        checklist = {"metrics": [metric("user_reg_cnt", "用户数")], "exists_conditions": [{
            "target_table": CREDIT, "negated": True,
            "filters": [{"field": f"{CREDIT}.credit_status", "operator": "=", "value": "approved"}],
        }]}
        reference = f"""SELECT COUNT(*) FROM {USERS} u WHERE NOT EXISTS (
            SELECT 1 FROM {CREDIT} c WHERE c.user_id = u.user_id AND c.credit_status = 'approved')"""
        expected = self.verify(reference, checklist)
        self.assertGreater(expected[0][0], 0)
        alternatives = (
            reference,
            f"""SELECT COUNT(*) FROM {USERS} u WHERE u.user_id NOT IN (
                SELECT user_id FROM {CREDIT} WHERE credit_status = 'approved')""",
            f"""SELECT COUNT(*) FROM {USERS} u LEFT JOIN {CREDIT} c
                ON c.user_id = u.user_id AND c.credit_status = 'approved' WHERE c.user_id IS NULL""",
            f"""SELECT COUNT(*) FROM {USERS} u LEFT JOIN (
                SELECT DISTINCT user_id AS k FROM {CREDIT} WHERE credit_status = 'approved'
                ) c ON c.k = u.user_id WHERE c.k IS NULL""",
        )
        for sql in alternatives:
            with self.subTest(sql=sql):
                self.assertEqual(self.verify(sql, checklist), expected)
        self.verify(alternatives[2].replace("c.user_id IS NULL", "c.decision_time IS NULL"), checklist, rule="V4")
        self.verify(alternatives[2].replace("c.user_id IS NULL", "c.user_id IS NOT NULL"), checklist, rule="V4")

    def test_7b_quarter_expressions_are_recognized_without_result_fallback(self):
        checklist = {"group_by": [group(REGISTERED, "quarter")], "time_conditions": [time_condition(REGISTERED)]}
        month = "strftime('%m', register_time)"
        quarter = f"(CAST({month} AS INTEGER)-1)/3+1"
        expressions = (
            quarter,
            f"(CAST({month} AS INTEGER)+2)/3",
            f"""CASE WHEN {month} IN ('01','02','03') THEN 1 WHEN {month} IN ('04','05','06') THEN 2
                WHEN {month} IN ('07','08','09') THEN 3 ELSE 4 END""",
            """CASE WHEN substr(register_time,6,2) <= '03' THEN 1 WHEN substr(register_time,6,2) <= '06' THEN 2
                WHEN substr(register_time,6,2) <= '09' THEN 3 ELSE 4 END""",
            f"(strftime('%Y', register_time) || '-Q') || ({quarter})",
            f"strftime('%Y-Q', register_time) || ({quarter})",
            f"printf('%s-Q%d',substr(register_time,1,4),{quarter})",
            '(CAST(strftime("%m", register_time) AS INTEGER) + 2) / 3',
        )
        template = f"""SELECT {{}}, COUNT(*) FROM {USERS}
            WHERE register_time >= '2026-01-01' AND register_time < '2027-01-01' GROUP BY 1 ORDER BY 1"""
        counts = None
        for expression in expressions:
            with self.subTest(expression=expression):
                sql = template.format(expression)
                self.verify(sql, checklist, execute=False)
                actual = [row[1] for row in self.connector.execute_readonly(sql)["rows"]]
                self.assertEqual(len(actual), 4)
                if counts:
                    self.assertEqual(actual, counts)
                counts = actual
        self.verify(template.format("strftime('%Y-%m', register_time)"), checklist, rule="V5")
        self.verify(template.format(f"({quarter.replace('/3', '/4')})"), checklist, rule="V5", execute=False)

    def test_7c_closed_month_bounds_cover_exactly_the_same_months(self):
        checklist = {"metrics": [{"id": "m1", "raw_text": "数量"}],
                     "time_conditions": [time_condition(BATCH_MONTH, end="2026-07-01")]}
        filters = (
            "cohort_month >= '2026-01' AND cohort_month < '2026-07'",
            "cohort_month BETWEEN '2026-01' AND '2026-06'",
            'cohort_month BETWEEN "2026-01" AND "2026-06"',
            "'2026-06' >= cohort_month AND cohort_month >= '2026-01'",
            "cohort_month || '-01' >= '2026-01-01' AND cohort_month || '-01' < '2026-07-01'",
        )
        template = f"SELECT COUNT(*) FROM {VINTAGE} WHERE {{}}"
        expected = self.verify(template.format(filters[0]), checklist)
        self.assertGreater(expected[0][0], 0)
        for clause in filters:
            with self.subTest(clause=clause):
                self.assertEqual(self.verify(template.format(clause), checklist), expected)
        self.verify(template.format(filters[1].replace("2026-06", "2026-07")), checklist, rule="V3")
        self.verify(template.format(filters[3].replace("2026-06", "2026-05")), checklist, rule="V3")

    def test_7d_month_group_stays_on_metric_table_and_verifies_a_physical_month(self):
        metric_item = metric("loan_suc_order_cnt", "成功放款笔数")
        for alias, raw, hint in (
            ("放款批次月", "按放款批次月", BATCH_MONTH),
            ("放款所属月", "按放款所属月", f"{LOAN}.disbursement_time"),
            ("放款月批次", "按放款月批次", f"{LOAN}.disbursement_time"),
            ("借款实际放款所属的自然月", "分组", BATCH_MONTH),
        ):
            with self.subTest(alias=alias):
                routed = self.route(f"成功放款笔数按{alias}分组", metrics=[metric_item],
                                    group_by=[group(hint, "month", raw)])
                groups = routed["checklist"]["group_by"]
                self.assertEqual([item["field"] for item in groups], [f"{LOAN}.disbursement_time"])
        routed = self.route("成功放款笔数按月分组", metrics=[metric_item],
                            group_by=[group(BATCH_MONTH, "month", "按月")])
        self.assertEqual(routed["checklist"]["group_by"][0]["field"], f"{LOAN}.disbursement_time")
        checklist = {"metrics": [{"id": "m1", "raw_text": "数量"}], "group_by": [group(BATCH_MONTH, "month")]}
        self.verify(f"SELECT cohort_month, COUNT(*) FROM {VINTAGE} GROUP BY 1", checklist)
        self.verify(f"SELECT substr(disbursement_time,1,7), COUNT(*) FROM {LOAN} GROUP BY 1", checklist, rule="V5")

    def test_7e_yoy_baseline_is_not_a_second_required_period(self):
        variants = (
            (self.public["D46"]["question"], "和2025年同月比，同比增长多少", "2025年"),
            ("2026年每个月的授信申请量，和 2025 年同月比，同比增长多少？", "同比增长", "2025 年"),
            ("2026年每个月的授信申请量，同比去年同月增长多少？", "同比去年同月", "去年"),
            ("和2025年同月比，2026年每个月的授信申请量，同比增长多少？", "同比增长", "2025年"),
        )
        split = f"""WITH a AS (
            SELECT substr(apply_time,1,7) ym, COUNT(*) n FROM {CREDIT}
            WHERE apply_time >= '2026-01-01' AND apply_time < '2027-01-01' GROUP BY 1
        ), b AS (
            SELECT substr(date(apply_time,'+1 year'),1,7) ym, COUNT(*) n FROM {CREDIT}
            WHERE apply_time >= '2025-01-01' AND apply_time < '2026-01-01' GROUP BY 1
        )
        SELECT a.ym, a.n, b.n, 1.0*(a.n-b.n)/b.n FROM a JOIN b ON a.ym=b.ym ORDER BY a.ym"""
        conditional = f"""WITH totals AS (
            SELECT strftime('%Y-%m', date(apply_time,
                CASE WHEN apply_time < '2026-01-01' THEN '+1 year' ELSE '+0 day' END)) ym,
                COUNT(*) FILTER (WHERE apply_time >= '2026-01-01' AND apply_time < '2027-01-01') n,
                COUNT(*) FILTER (WHERE apply_time >= '2025-01-01' AND apply_time < '2026-01-01') prior_n
            FROM {CREDIT} WHERE apply_time >= '2025-01-01' AND apply_time < '2027-01-01' GROUP BY 1
        )
        SELECT ym,n,prior_n,1.0*(n-prior_n)/prior_n FROM totals ORDER BY ym"""
        sqls = (self.public["D46"]["ground_truth_sql"], split, conditional)
        expected = self.connector.execute_readonly(sqls[0])["rows"]
        for question, comparison, base in variants:
            with self.subTest(question=question):
                routed = self.route(question, metrics=[metric("credit_apply_order_cnt", "授信申请量")],
                                    time_conditions=[dict(raw_text="2026年"), dict(raw_text=base, start="2025-01-01",
                                                                                 end_exclusive="2026-01-01")],
                                    group_by=[group(CREDIT_APPLIED, "month", "每个月")],
                                    derived_calcs=[dict(calc_type="yoy", raw_text=comparison, base_metric="m1")])
                checklist = routed["checklist"]
                self.assertEqual([(item["start"], item["end_exclusive"]) for item in checklist["time_conditions"]],
                                 [("2026-01-01", "2027-01-01")])
                self.assertEqual(checklist["derived_calcs"][0]["extra_window_needed"], "prev_1_year")
                self.assertFalse(checklist.get("checklist_incomplete_terms"))
                self.assertEqual(self.verify(sqls[0], checklist), expected)
                self.assertEqual(self.verify(sqls[1], checklist), expected)
                self.assertEqual(self.verify(sqls[2], checklist), expected)
        wrong = sqls[0].replace("'2025-01-01'", "'2026-01-01'")
        self.verify(wrong, checklist, rule="V3")
        wrong = conditional.replace("FROM " + CREDIT + " WHERE apply_time >= '2025-01-01'",
                                    "FROM " + CREDIT + " WHERE apply_time >= '2026-01-01'")
        self.verify(wrong, checklist, rule="V3")

    def test_7f_unknown_grain_is_checked_in_its_actual_result_column(self):
        quarter = "(CAST(strftime('%m',register_time) AS INTEGER)+2)/3"
        cases = (
            ("month", "printf('%.7s',register_time)", 12),
            ("quarter", f"printf('第%d季度',coalesce({quarter},1))", 4),
            ("year", "printf('%.4s',register_time)", 2),
        )
        for grain, expression, count in cases:
            with self.subTest(grain=grain):
                start = "2025-01-01" if grain == "year" else "2026-01-01"
                checklist = {"group_by": [group(REGISTERED, grain)],
                             "time_conditions": [time_condition(REGISTERED, start=start)]}
                sql = f"""WITH q AS (SELECT COUNT(*) n, {expression} period FROM {USERS}
                    WHERE register_time >= '{start}' AND register_time < '2027-01-01' GROUP BY 2)
                    SELECT n, period FROM q ORDER BY period"""
                self.assertEqual(len(self.verify(sql, checklist)), count)
                self.assertEqual(len(self.verify(sql.replace("SELECT n, period FROM q", "SELECT * FROM q"),
                                                 {**checklist, "group_by": [group(None, grain)]})), count)
                self.verify(sql.replace("SELECT n, period FROM q", "SELECT SUM(n), MAX(period) AS period FROM q"),
                            checklist, rule="V5")
        invalid = {"group_by": [group(REGISTERED, "quarter")]}
        self.verify(f"SELECT printf('%.7s',register_time), COUNT(*) FROM {USERS} GROUP BY 1", invalid, rule="V5")
        self.verify(f"SELECT printf('Q1',register_time), COUNT(*) FROM {USERS} GROUP BY 1", invalid, rule="V5")

    def test_7g_aggregate_comparison_and_order_direction(self):
        query = f"SELECT channel, COUNT(*) AS total FROM {USERS} GROUP BY 1"
        checklist = {"aggregate_conditions": [{"agg_expr": "COUNT(*) >= 2"}],
                     "sort_limit": {"by": "total", "order": "desc", "limit": 5}}
        order = " ORDER BY total DESC LIMIT 5"
        expected = self.verify(query + " HAVING total >= 2" + order, checklist)
        for sql in (
            query + " HAVING COUNT(*) >= 2" + order,
            query + " HAVING 2 <= total" + order,
            f"WITH totals AS ({query}) SELECT channel,total FROM totals WHERE total >= 2" + order,
            query + " HAVING total >= 2 ORDER BY 2 DESC LIMIT 5",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(self.verify(sql, checklist), expected)
        for having, sorting in (("total < 2", order), ("total >= 5", order), ("total >= 2", order.replace("DESC", "ASC"))):
            self.verify(query + " HAVING " + having + sorting, checklist, rule="V7")
        ascending = {**checklist, "sort_limit": {"by": "total", "order": "asc", "limit": 5}}
        for sort in ("ORDER BY total", "ORDER BY 2 ASC", "ORDER BY COUNT(*)"):
            self.verify(query + " HAVING total >= 2 " + sort + " LIMIT 5", ascending)
        self.verify(query + " HAVING total >= 2" + order, ascending, rule="V7")

    def test_8_original_semantic_evidence_and_shared_words(self):
        examples = (
            ("2026年上半年，按人数算的授信通过率是多少？", "2026年上半年",
             metric("credit_suc_user_rate", "授信通过率"), None, "按人数算", "通过率", "授信通过率（用户）"),
            ("2026年5月领到手的优惠券有多少张？", "2026年5月",
             metric("mkt_coupon_grant_cnt", "优惠券"), f"{COUPON}.claim_time", "领到手", "优惠券", "领取时间"),
            ("2026年5月批下来的授信有多少笔？", "2026年5月",
             metric("credit_suc_order_cnt", "授信"), f"{CREDIT}.decision_time", "批下来", "授信", "授信审批时间"),
        )
        for question, period, item, field, valid, shared, label in examples:
            for evidence in (valid, None, "编造的原句", shared, period, "有多少"):
                with self.subTest(question=question, evidence=evidence):
                    time = {"raw_text": period, "time_event": field}
                    selection = dict(item)
                    (time if field else selection)["evidence_text"] = evidence
                    routed = self.route(question, metrics=[selection], time_conditions=[time])
                    if evidence != valid:
                        self.assertEqual(routed["route"], "clarify", routed)
                        self.assertFalse(any("已按问句依据" in note
                                             for note in routed["checklist"].get("chosen_caliber_notes", ())))
                        continue
                    self.assertNotEqual(routed["route"], "clarify", routed)
                    answer = present_result({"status": "answered", "checklist": routed["checklist"]}, self.catalog)
                    self.assertIn(f"「{valid}」", answer["chosen_caliber_notice"])
                    self.assertIn(label, answer["chosen_caliber_notice"])
                    if field:
                        self.assertEqual(routed["checklist"]["time_conditions"][0]["time_event"], field)
        result = self.route(examples[0][0], metrics=[
            dict(metric("credit_suc_user_rate", "授信通过率"), evidence_text="按人数算"),
            dict(metric("credit_suc_order_rate", "授信通过率"), id="m2", evidence_text="按人数算"),
        ])
        self.assertEqual(result["route"], "clarify")
        self.assertFalse(result["checklist"].get("chosen_caliber_notes"))

    def test_8_public_ambiguities_stay_ambiguous(self):
        choices = (
            ("D28", [metric("risk_m1_amt_rate", "M1+ 逾期率")], []),
            ("D29", [metric("credit_suc_user_rate", "授信通过率")], []),
            ("D30", [metric("coll_recovery_amt_rate", "催回率")], []),
            ("D31", [], [{"raw_text": "2026年9月", "time_event": "dwd_coll_ptp.promise_date", "evidence_text": "PTP"}]),
        )
        for identifier, metrics, times in choices:
            with self.subTest(identifier=identifier):
                routed = self.route(self.public[identifier]["question"], metrics=metrics, time_conditions=times)
                self.assertEqual(routed["route"], "clarify", routed)

    def test_9_sensitive_mentions_go_to_intake_and_exclusions_are_not_omissions(self):
        question = "2026年6月新注册了多少用户？手机号这些就不用列了"
        base = {"metrics": [metric("user_reg_cnt", "新注册了多少用户")], "time_conditions": [{"raw_text": "2026年6月"}]}
        caller = Mock(return_value=intake(**base, filters=[{"raw_text": "手机号", "field": f"{USERS}.phone_masked"}],
                                          unmapped_terms=["手机号"]))
        result = run_query_v3(question, catalog=self.catalog, connector=self.connector, llm_caller=caller, eval_mode=True)
        self.assertEqual(result["status"], "answered", result)
        caller.assert_called_once()
        self.assertEqual(result["checklist"]["filters"], [])
        self.assertEqual(result["checklist"]["unmapped_terms"], [])
        self.assertIn("敏感个人信息列本身", caller.call_args.args[2][0]["content"])
        for suffix in ("手机号不用列", "不要手机号", "不看手机号", "手机号除外", "除手机号外",
                       "手机号、身份证号都不用列"):
            check = check_checklist_omissions(f"2026年6月新注册了多少用户？{suffix}", result["checklist"], self.catalog)
            self.assertEqual(check["omitted_terms"], [], suffix)
        denied = Mock(return_value=intake(intent="reject", reject_reason="sensitive_column"))
        result = analyze_and_route("列出手机号", self.catalog, llm_caller=denied)
        self.assertEqual(result["route"], "reject")
        denied.assert_called_once()
        offline = Mock(side_effect=RuntimeError("模型暂不可用"))
        failed = analyze_and_route(question, self.catalog, llm_caller=offline)
        self.assertNotEqual(failed["route"], "reject")
        self.assertTrue(failed["checklist"]["intake_failed"])
        self.assertEqual(analyze_and_route("DROP TABLE demo", self.catalog, llm_caller=offline)["llm_calls"], 0)
        offline.assert_called_once()
        self.verify(f"SELECT phone_masked FROM {USERS}", base, rule="V1", execute=False)

    def test_query_conditions_summary_uses_catalog_names_and_inclusive_dates(self):
        checklist = {
            "metrics": [dict(metric("user_reg_cnt", "注册用户数"), user_confirmed=True),
                        {"id": "m2", "metric_id": "credit_suc_order_cnt"}],
            "time_conditions": [
                time_condition(REGISTERED, applies_to_metrics=["m1"]),
                {"time_mode": "as_of_snapshot", "as_of": "2027-01-15", "applies_to_metrics": ["m2"]},
            ],
            "filters": [{"field": f"{USERS}.gender", "operator": "=", "value": "male"}],
            "exists_conditions": [{"target_table": CREDIT, "negated": True, "filters": [
                {"field": "credit_status", "operator": "=", "value": "approved"}]}],
            "aggregate_conditions": [{"raw_text": "至少两条记录"}],
            "derived_calcs": [{"calc_type": "yoy"}],
            "sort_limit": {"by": "m1", "order": "desc", "limit": 5},
            "chosen_caliber_notes": ["已按问句依据「按人数算」选用口径：注册用户数"],
        }
        simple = {"time_conditions": checklist["time_conditions"][:1], "filters": checklist["filters"]}
        summarized = build_query_conditions_summary(simple, self.catalog)
        self.assertEqual(summarized, "本次查询条件：时间 2026-01-01 至 2026-12-31（正式注册时间）；筛选 登记性别=男；分组 无")
        result = present_result({"status": "answered", "sql": f"SELECT COUNT(*) FROM {USERS}",
                                 "checklist": checklist, "policy_answer": "说明"}, self.catalog)
        summary = result["query_conditions_summary"]
        for fragment in ("截至观测日（2027-01-15）", "分组 无", "已确认口径 注册用户数"):
            self.assertIn(fragment, summary)
        for fragment in ("2026-01-01 至 2026-12-31", "登记性别=男", "不存在", "聚合条件", "派生计算", "排序"):
            self.assertNotIn(fragment, summary)
        self.assertIsNone(result["chosen_caliber_notice"])
        self.assertIsNone(present_result({"status": "answered", "route": "policy_qa"}, self.catalog)[
            "query_conditions_summary"])

    def test_10_tool_counts_cover_malformed_calls_runtime_errors_and_pipeline(self):
        sql = f"SELECT COUNT(*) FROM {USERS}"
        payload = {"raw_message": {"tool_calls": [
            None,
            {"function": {}},
            tool("missing_tool", {}),
            tool("search_catalog", "{"),
            tool("search_catalog", {"query": 3}),
            tool("search_catalog", {"query": ""}),
            tool("submit_answer", {"sql": sql}),
        ]}}
        checklist = {"metrics": [metric("user_reg_cnt", "用户数")]}
        loop = run_tool_loop("用户数", checklist, self.catalog, self.connector,
                             llm_caller=Mock(return_value=payload), max_main_steps=1)
        self.assertEqual(loop["status"], "answered")
        self.assertEqual((loop["tool_calls_total"], loop["tool_calls_valid"]), (7, 2))
        runner = Mock(side_effect=[intake(**checklist, sort_limit={"limit": 1}), payload, RuntimeError("模型暂不可用")])
        result = run_query_v3("用户数", catalog=self.catalog, connector=self.connector,
                              llm_caller=runner, eval_mode=True)
        self.assertEqual(result["status"], "unverified_fallback")
        self.assertEqual((result["tool_calls_total"], result["tool_calls_valid"]), (7, 2))
        direct = run_query_v3("注册用户数", catalog=self.catalog, connector=self.connector, eval_mode=True,
                              llm_caller=Mock(return_value=intake(metrics=[metric("user_reg_cnt", "注册用户数")])))
        self.assertEqual(direct["route"], "direct_metric")
        self.assertEqual((direct["tool_calls_total"], direct["tool_calls_valid"]), (0, 0))

    def test_review_correlated_time_comparisons_and_inferred_child_filters(self):
        check = {"metrics": [metric("credit_suc_amt", "获批额度")],
                 "time_conditions": [time_condition(f"{CREDIT}.decision_time")],
                 "exists_conditions": [{"target_table": LOAN, "join_hint": "credit_apply_id",
                                        "raw_text": "审批之后成功放款", "temporal_relation": "after_main"}]}
        query = f"""SELECT SUM(c.approved_amount) FROM {CREDIT} c
            WHERE c.decision_time >= '2026-01-01' AND c.decision_time < '2027-01-01'
            AND c.credit_status = 'approved'
            AND EXISTS (SELECT 1 FROM {LOAN} l WHERE l.credit_apply_id = c.credit_apply_id
                AND l.loan_status = 'disbursed' AND l.disbursement_time {{}} c.decision_time)"""
        for op in (">", ">="):
            self.verify(query.format(op), check)
        self.verify(query.format("<="), check, note="V4")
        check["exists_conditions"][0]["temporal_relation"] = "before_main"
        self.verify(query.format("<="), check)
        self.verify(query.format(">="), check, note="V4")

        repay = "dwd_repay_schedule"
        child = {"target_table": repay, "raw_text": "曾经逾期", "temporal_relation": "after_main",
                 "filters": [{"field": f"{repay}.repayment_status", "operator": "=",
                              "value": "overdue", "raw_text": "逾期", "match": "inferred"}]}
        question = "2025年放款的借款，曾经逾期的放款金额是多少？"
        check = {"metrics": [metric("loan_suc_amt", "放款金额")], "exists_conditions": [child]}
        routed = self.route(question, **check)
        self.assertIsNone(routed["checklist"]["exists_conditions"][0].get("temporal_relation"))
        check["exists_conditions"][0] = child
        query = f"""SELECT SUM(l.disbursed_amount) FROM {LOAN} l WHERE l.loan_status = 'disbursed' AND EXISTS (
                SELECT 1 FROM {repay} p WHERE p.loan_apply_id = l.loan_apply_id {{}})"""
        self.verify(query.format("AND p.overdue_days > 0"), check)
        self.verify(query.format(""), check, note="V4")
        self.verify(query.format("AND p.loan_apply_id IS NOT NULL"), check, note="V4")
        self.verify(query.format("AND p.repayment_status IS NOT NULL"), check, note="V4")
        self.verify(query.format("AND p.overdue_days <= 0"), check, note="V4")
        child["filters"][0].update(field=f"{repay}.overdue_days", raw_text="未按时还清")
        reviewer = Mock(return_value={"exists_conditions": [{"index": 0, "covered": True}]})
        sql = query.format("AND p.repayment_status = 'overdue'")
        result = verify_before_delivery(check, sql, self.connector.execute_readonly(sql), self.catalog, self.connector,
                                        semantic_reviewer=reviewer)
        self.assertTrue(result["passed"], result["issues"])
        reviewer.assert_called_once()
        reviewer = Mock(return_value={"exists_conditions": [{"index": 0, "covered": False}]})
        sql = query.format("AND (p.overdue_days > 0 OR p.repayment_status = 'overdue')")
        result = verify_before_delivery(check, sql, self.connector.execute_readonly(sql), self.catalog, self.connector,
                                        semantic_reviewer=reviewer)
        self.assertIn("V4", {item["rule_id"] for item in result["issues"]}, result)
        reviewer.assert_called_once()
        child["temporal_relation"] = "before_main"
        self.verify(query.format("AND p.overdue_days > 0"), check, note="V4")

    def test_review_group_prefers_enum_head_and_keeps_explicit_numeric_head(self):
        table = "dwd_user_risk_level_hist"
        item = metric("credit_apply_order_cnt", "授信进件")
        for phrase, column in (("风险等级", "risk_level"), ("风险等级的数字档位", "risk_tier_code")):
            with self.subTest(phrase=phrase):
                raw = f"按申请当时客户的{phrase}分"
                question = f"2026年上半年的授信进件，{raw}，各有多少笔？"
                hint = {**group(f"{table}.risk_tier_code", "raw", raw), "point_in_time": CREDIT_APPLIED}
                result = self.route(question, metrics=[item], group_by=[hint])
                self.assertEqual(result["checklist"]["group_by"][0]["field"], f"{table}.{column}")

    def test_review_omissions_use_source_metadata_and_do_not_cover_entire_metric_text(self):
        cases = (
            {"metrics": [{"expression_hint": "SUM(dwd_repay_schedule.principal_due)"}]},
            {"metrics": [{"raw_text": "合计"}], "time_conditions": [{"time_event": "dwd_repay_schedule.due_date"}]},
            {"metrics": [{"raw_text": "合计"}], "requested_source": {"table": "dwd_repay_schedule"}},
        )
        for check in cases:
            self.assertEqual(check_checklist_omissions("按还款计划查分期合计", check, self.catalog)["omitted_terms"], [])
        check = {"metrics": [{"expression_hint": "SUM(dwd_repay_schedule.principal_due)"},
                             {"expression_hint": "SUM(dwd_repay_schedule.interest_due)"}]}
        self.assertEqual(check_checklist_omissions(self.public["D43"]["question"], check, self.catalog)["omitted_terms"], [])
        question = "2026年男性用户每月的注册用户数，列前5名。"
        check = {"metrics": [metric("user_reg_cnt", question)], "requested_source": {"table": USERS}}
        omissions = check_checklist_omissions(question, check, self.catalog)["omitted_terms"]
        for term in ("男性", "每月", "前5名"):
            self.assertIn(term, omissions)

    def test_review_policy_only_filter_is_removed_on_intake_and_supplement(self):
        question = "2026年上半年授信审批通过率是多少？为什么待审批不算进分母？"
        policy = "为什么待审批不算进分母"
        model = {"intent": "hybrid_query", "metrics": [metric("credit_audit_suc_order_rate", "授信审批通过率")],
                 "policy_questions": [policy]}
        unwanted = {"raw_text": "待审批", "field": f"{CREDIT}.credit_status", "operator": "=", "value": "pending"}
        answer = self.route(question, **model, filters=[unwanted], unmapped_terms=["待审批"])
        checklist = answer["checklist"]
        self.assertEqual(checklist["filters"], [])
        self.assertEqual(checklist["unmapped_terms"], [])
        self.assertNotIn("待审批", check_checklist_omissions(question, checklist, self.catalog)["omitted_terms"])
        both = self.route("2026年上半年只看待审批的申请。为什么待审批不算进分母？", **model, filters=[unwanted])
        self.assertTrue(both["checklist"]["filters"])

        missing = "按产品类别"
        payload = {"intent": "hybrid_query", "metrics": [metric("loan_apply_order_cnt", "借款申请量")],
                   "policy_questions": [policy]}
        caller = Mock(side_effect=[intake(**payload), intake(filters=[unwanted], group_by=[
            group(f"{LOAN}.product_type", "raw", missing)
        ])])
        result = analyze_and_route(f"{missing}查借款申请量。{policy}？", self.catalog, llm_caller=caller)
        self.assertEqual(result["checklist"]["filters"], [])
        self.assertEqual(caller.call_count, 2)

    def test_review_tool_prompt_preserves_a_specified_time_column(self):
        caller = Mock(return_value={"content": f"SELECT COUNT(*) FROM {USERS}"})
        run_tool_loop("查询指定周期的数量", {"metrics": [metric("user_reg_cnt", "数量")],
                      "time_conditions": [time_condition(REGISTERED)],}, self.catalog, self.connector,
                      llm_caller=caller, max_main_steps=1, max_verify_retries=0)
        prompt = caller.call_args_list[0].args[2][0]["content"]
        self.assertIn("直接基于该时间字段过滤", prompt)
        self.assertIn("不要在用户未要求时", prompt)

    def test_review_sensitive_request_has_deterministic_intake_fallback(self):
        for question in ("请列出符合条件的用户手机号", "给出邮箱明细", "手机号请显示出来",
                         "手机号不用列。请导出邮箱", "请提供联系方式"):
            with self.subTest(question=question):
                result = self.route(question, metrics=[metric("user_reg_cnt", "用户数")])
                self.assertEqual(result["route"], "reject")
        for question in ("请给出用户数，手机号不用列", "请统计数量并屏蔽手机号",
                         "手机号不用列，请给出用户数", "用户量多少？手机号不包含在结果中"):
            with self.subTest(question=question):
                self.assertNotEqual(self.route(question, metrics=[metric("user_reg_cnt", "用户数")])["route"], "reject")

    def test_review_evidence_must_identify_the_correct_catalog_candidate(self):
        question = "2026年上半年，方便核对，按人数算的授信通过率是多少？"
        for chosen, evidence in (("credit_suc_order_rate", "按人数算"), ("credit_suc_user_rate", "方便核对")):
            with self.subTest(chosen=chosen, evidence=evidence):
                result = self.route(question, metrics=[dict(metric(chosen, "授信通过率"), evidence_text=evidence)])
                self.assertEqual(result["route"], "clarify")
        result = self.route(question, metrics=[
            dict(metric("credit_suc_user_rate", "授信通过率"), evidence_text="按人数算")])
        self.assertNotEqual(result["route"], "clarify")
        self.assertIn("按人数算", result["checklist"]["chosen_caliber_notes"][0])
        question = "2026年5月领到手的优惠券有多少张？"
        result = self.route(question, metrics=[metric("mkt_coupon_grant_cnt", "优惠券")],
                            time_conditions=[{"raw_text": "2026年5月", "time_event": f"{COUPON}.claim_time",
                                              "evidence_text": "领到手"}])
        self.assertNotEqual(result["route"], "clarify", result)
        self.assertEqual(result["checklist"]["time_conditions"][0]["time_event"], f"{COUPON}.claim_time")

    def test_review_reverse_time_checks_other_fields_and_recognizes_snapshot_boundaries(self):
        check = {"metrics": [metric("credit_apply_order_cnt", "授信申请量")],
                 "time_conditions": [time_condition(CREDIT_APPLIED)]}
        sql = f"""SELECT COUNT(*) FROM {CREDIT}
            WHERE apply_time >= '2026-01-01' AND apply_time < '2027-01-01'"""
        self.verify(sql, check)
        self.verify(sql + " AND decision_time < '2026-07-01'", check, rule="V3")
        self.verify(sql.replace("COUNT(*)", "COUNT(*) FILTER (WHERE decision_time < '2026-07-01')"),
                    check, rule="V3")
        check["time_conditions"].append(time_condition(f"{CREDIT}.decision_time", end="2026-07-01"))
        self.verify(sql + " AND decision_time >= '2026-01-01' AND decision_time < '2026-07-01'", check)
        snapshot = {"metrics": [dict(metric("risk_fpd7_order_rate", "FPD7"), match="alias")],
                    "time_conditions": [{"time_mode": "as_of_snapshot", "as_of": "2026-10-15"}]}
        expected = compile_direct_metric(snapshot, self.catalog)["sql"]
        swapped, count = re.subn(r"(\([^()]+\)|[a-z]\.[a-z_]+)\s*<\s*(DATE\('[^']+', '[^']+'\))",
                                 r"\2 > \1", expected)
        self.assertGreater(count, 0, expected)
        self.verify(swapped, snapshot)
        maturity = {"metrics": [metric("risk_fpd7_order_rate", "FPD7")],
                    "time_conditions": [time_condition(f"{LOAN}.disbursement_time", end="2026-04-01")]}
        self.verify(compile_direct_metric(maturity, self.catalog)["sql"], maturity)
        monthly = {"metrics": [{"id": "m1", "raw_text": "数量"}],
                   "time_conditions": [time_condition(BATCH_MONTH, end="2026-07-01")]}
        self.verify(f"""SELECT COUNT(*) FROM {VINTAGE} WHERE "2025-12" < cohort_month
                        AND cohort_month <= '2026-06'""", monthly)

    def test_review_exists_requires_an_actual_main_row_filter(self):
        check = {"exists_conditions": [{"target_table": CREDIT, "join_hint": "user_id"}]}
        sub = f"SELECT user_id FROM {CREDIT}"
        self.verify(f"SELECT COUNT(*) FROM {USERS} u WHERE u.user_id IN ({sub})", check)
        self.verify(f"SELECT COUNT(*) FROM {USERS} u WHERE u.user_id IN ({sub} LIMIT 1)", check, note="V4")
        on = f"c.user_id = u.user_id AND EXISTS (SELECT 1 FROM {CREDIT} e WHERE e.user_id = u.user_id)"
        outer = f"""SELECT COUNT(DISTINCT u.user_id) FROM {USERS} u
             LEFT JOIN ({sub} GROUP BY user_id) c ON {on}"""
        self.verify(outer, check, note="V4")
        self.verify(outer.replace("LEFT JOIN", "JOIN"), check)

    def test_review_quarter_shift_and_yoy_plain_counts_are_rejected(self):
        quarter = {"group_by": [group(REGISTERED, "quarter")], "time_conditions": [time_condition(REGISTERED)]}
        sql = f"""SELECT strftime('%Y-Q',register_time) ||
            ((CAST(strftime('%m',register_time) AS INT)+2)/3), COUNT(*) FROM {USERS}
            WHERE register_time >= '2026-01-01' AND register_time < '2027-01-01' GROUP BY 1"""
        self.verify(sql, quarter)
        shifted = sql.replace("',register_time)", "',date(register_time,'+1 month'))")
        self.verify(shifted, quarter, rule="V5")
        self.verify(shifted.replace("+1 month", "+0 month"), quarter)

        yoy = {"metrics": [metric("credit_apply_order_cnt", "授信申请量")],
               "group_by": [group(CREDIT_APPLIED, "month")], "time_conditions": [time_condition(CREDIT_APPLIED)],
               "derived_calcs": [{"calc_type": "yoy", "extra_window_needed": "prev_1_year"}]}
        period_counts = f"""SELECT substr(apply_time,1,7) ym, COUNT(*) n FROM {CREDIT}
          WHERE apply_time >= '2025-01-01' AND apply_time < '2027-01-01' GROUP BY 1"""
        self.verify(period_counts, yoy, rule="V7")
        self.verify(f"WITH m AS ({period_counts}) SELECT ym,n,n-n AS yoy FROM m", yoy, rule="V7")
        self.verify(f"""WITH m AS ({period_counts}) SELECT ym,n,(n-LAG(n,12) OVER(ORDER BY ym)) AS yoy
              FROM m""", yoy)
        self.verify(period_counts.replace("'2025-01-01'", "'2026-01-01'"), yoy, rule="V3")

    def test_final_omissions_cover_expression_fields_and_sort_direction(self):
        for expression in (f'SUM({LOAN}.loan_amount)', f'SUM("{LOAN}"."loan_amount")', 'SUM(loan_amount)'):
            with self.subTest(expression=expression):
                checklist = {"metrics": [{"expression_hint": expression}], "requested_source": {"table": LOAN}}
                self.assertEqual(check_checklist_omissions(self.public["D19"]["question"], checklist, self.catalog)[
                    "omitted_terms"], [])
        unrelated = {"metrics": [{"expression_hint": "SUM(123) + LENGTH('dwd_loan_application.loan_amount')"}],
                     "requested_source": {"table": LOAN}}
        self.assertIn("申请金额", check_checklist_omissions(self.public["D19"]["question"], unrelated, self.catalog)[
            "omitted_terms"])
        for order, words, opposite in (("desc", "最多、最高、最大、排前、前5", "最低"),
                                       ("asc", "最少、最低、最小、后5", "最高")):
            checklist = {"sort_limit": {"order": order, "limit": 5}}
            self.assertEqual(check_checklist_omissions(words, checklist, self.catalog)["omitted_terms"], [])
            self.assertIn(opposite, check_checklist_omissions(f"{words}，{opposite}", checklist, self.catalog)[
                "omitted_terms"])
            self.assertIn("最多" if order == "desc" else "最少",
                          check_checklist_omissions(words, {}, self.catalog)["omitted_terms"])

    def test_final_history_group_accepts_equivalent_bounds_and_correlated_projection(self):
        history = "dwd_user_risk_level_hist"
        lower = "c.apply_time >= h.valid_from"
        upper = "c.apply_time < h.valid_to"
        point = group(f"{history}.risk_level", "raw", "按申请当时客户的风险等级分")
        check = {"metrics": [metric("credit_apply_order_cnt", "授信进件")],
                 "time_conditions": [time_condition(CREDIT_APPLIED, end="2026-07-01")],
                 "group_by": [dict(point, point_in_time="申请当时")]}
        reading = f"""FROM {CREDIT} c
            WHERE c.apply_time >= '2026-01-01' AND c.apply_time < '2026-07-01'"""
        count = f"""SELECT h.risk_level, COUNT(*) FROM {CREDIT} c
            LEFT JOIN {history} h ON h.user_id = c.user_id AND {{}} AND {{}}
            WHERE c.apply_time >= '2026-01-01' AND c.apply_time < '2026-07-01' GROUP BY 1 ORDER BY 1"""
        expected = self.verify(count.format(lower, upper), check)
        for start, end in (("h.valid_from <= date(c.apply_time)", "h.valid_to > date(c.apply_time)"),
                           ("date(h.valid_from) <= substr(c.apply_time,1,10)", "substr(c.apply_time,1,10) < date(h.valid_to)")):
            self.assertEqual(self.verify(count.format(start, end), check), expected)
        scalar = f"""SELECT t.level_value, COUNT(*) FROM (
            SELECT (SELECT h.risk_level FROM {history} h WHERE h.user_id = c.user_id
               AND h.valid_from <= date(c.apply_time) AND h.valid_to > date(c.apply_time)
               ORDER BY h.valid_from DESC LIMIT 1) level_value {reading}
            ) t GROUP BY t.level_value ORDER BY 1"""
        self.assertEqual(self.verify(scalar, check), expected)
        self.verify(scalar.replace("h.valid_to > date(c.apply_time)", "h.valid_to >= date(c.apply_time)"), check, rule="V5")
        self.verify(scalar.replace("h.user_id = c.user_id", "1 = 1"), check, rule="V5")
        self.verify(count.format(lower.replace("c.apply_time", "date(c.apply_time, '+1 day')"), upper),
                    check, rule="V5")

    def test_history_group_traces_wrapped_cte_column_to_its_interval(self):
        history = "dwd_user_risk_level_hist"
        check = {"metrics": [metric("credit_apply_order_cnt", "授信进件")],
                 "time_conditions": [time_condition(CREDIT_APPLIED, end="2026-07-01")],
                 "group_by": [dict(group(f"{history}.risk_level", "raw"), point_in_time=CREDIT_APPLIED)]}
        lower = "AND h.valid_from <= date(b.apply_time)"
        upper = "AND h.valid_to > date(b.apply_time)"
        ctes = f"""WITH base AS (
            SELECT user_id, apply_time FROM {CREDIT}
            WHERE apply_time >= '2026-01-01' AND apply_time < '2026-07-01'
        ), matched AS (
            SELECT h.risk_level FROM base b LEFT JOIN {history} h ON h.user_id = b.user_id {lower} {upper}
        )"""
        wrapped = ", wrapped AS (SELECT TRIM(risk_level) AS risk_level FROM matched)"
        for source, projection, extra_cte in (("matched", "COALESCE(m.risk_level, '未知')", ""),
                                              ("wrapped", "UPPER(m.risk_level)", wrapped)):
            with self.subTest(source=source):
                sql = f"{ctes}{extra_cte} SELECT {projection}, COUNT(*) FROM {source} m GROUP BY {projection}"
                self.verify(sql, check)
                for boundary in (lower, upper):
                    self.verify(sql.replace(boundary, ""), check, rule="V5")

    def test_nullable_history_end_with_ranked_primary_key_join(self):
        history = "dwd_user_risk_level_hist"
        check = {"metrics": [metric("credit_apply_order_cnt", "申请量")],
                 "time_conditions": [time_condition(CREDIT_APPLIED, end="2026-07-01")],
                 "group_by": [dict(group(f"{history}.risk_level", "raw"), point_in_time=CREDIT_APPLIED)]}
        cutoff = "(h.valid_to IS NULL OR a.event_day < h.valid_to)"
        ranking = "PARTITION BY a.credit_apply_id"
        sql = f"""WITH base AS (
            SELECT credit_apply_id, user_id, date(apply_time) AS event_day FROM {CREDIT}
            WHERE apply_time >= '2026-01-01' AND apply_time < '2026-07-01'
        ), ranked AS (
            SELECT a.credit_apply_id, h.risk_level, ROW_NUMBER() OVER (
                {ranking} ORDER BY h.valid_from DESC, h.decision_version DESC) AS seq
            FROM base a JOIN {history} h ON h.user_id = a.user_id AND h.valid_from <= a.event_day AND {cutoff}
        ) SELECT COALESCE(r.risk_level, '未知'), COUNT(*) FROM base a
          LEFT JOIN ranked r ON r.credit_apply_id = a.credit_apply_id AND r.seq = 1 GROUP BY 1"""
        self.verify(sql, check)
        self.verify(sql.replace(cutoff, "(h.valid_to > a.event_day OR (h.valid_to IS NULL))"), check)
        for invalid in ("h.valid_to IS NULL", "(h.valid_to IS NULL OR a.event_day <= h.valid_to)",
                        "(h.valid_from IS NULL OR a.event_day < h.valid_to)"):
            self.verify(sql.replace(cutoff, invalid), check, rule="V5")
        for invalid in (sql.replace(" AND r.seq = 1", ""), sql.replace("r.seq = 1", "r.seq = 2"),
                        sql.replace(ranking, "PARTITION BY a.user_id, a.credit_apply_id")):
            self.verify(invalid, check, rule="V6")

    def test_final_inferred_existence_disjunctions_and_contradictions(self):
        repay = "dwd_repay_schedule"
        child = {"target_table": repay, "raw_text": "曾经出现过逾期",
                 "filters": [{"field": f"{repay}.repayment_status", "operator": "=",
                              "value": "overdue", "raw_text": "逾期", "match": "inferred"}]}
        check = {"metrics": [metric("loan_suc_amt", "放款金额")], "exists_conditions": [child]}
        query = f"""SELECT SUM(l.disbursed_amount) FROM {LOAN} l WHERE l.loan_status = 'disbursed' AND EXISTS (
            SELECT 1 FROM {repay} p WHERE p.loan_apply_id = l.loan_apply_id AND ({{}}))"""
        self.verify(query.format("p.repayment_status = 'overdue' OR p.overdue_days > 0"), check)
        strict = dict(check, exists_conditions=[dict(child, filters=[
            {**child["filters"][0], "match": "exact"}
        ])])
        self.verify(query.format("p.repayment_status = 'overdue' OR p.overdue_days > 0"), strict, note="V4")
        reviewer = Mock(return_value={"exists_conditions": [{"index": 0, "covered": True}]})
        for predicate in ("p.overdue_days <= 0", "p.overdue_days = 0", "p.repayment_status != 'overdue'",
                          "p.repayment_status NOT IN ('overdue','extended')",
                          "p.repayment_status = 'overdue' OR p.overdue_days <= 0",
                          "p.repayment_status = 'overdue' AND p.overdue_days = 0"):
            with self.subTest(predicate=predicate):
                sql = query.format(predicate)
                result = verify_before_delivery(check, sql, None, self.catalog, self.connector,
                                                semantic_reviewer=reviewer)
                self.assertTrue(result["passed"], result)
                self.assertIn(("V4", "note"), {(item["rule_id"], item["severity"]) for item in result["issues"]})
        reviewer.assert_not_called()

        condition = {"target_table": LOAN, "temporal_relation": "after_main", "raw_text": "获批之后成功借过钱",
                     "filters": [{"field": f"{LOAN}.decision_status", "operator": "=", "value": "approved",
                                  "raw_text": "成功借过钱", "match": "inferred"}]}
        approved = {"metrics": [metric("credit_suc_amt", "获批额度")],
                    "exists_conditions": [condition]}
        sql = f"""SELECT SUM(c.approved_amount) FROM {CREDIT} c WHERE c.credit_status = 'approved' AND EXISTS (
            SELECT 1 FROM {LOAN} l WHERE l.credit_apply_id = c.credit_apply_id
             AND l.disbursement_time >= c.decision_time AND l.loan_status = 'disbursed')"""
        self.verify(sql, approved)
        self.verify(sql.replace("l.loan_status = 'disbursed'", "l.loan_status NOT IN ('disbursed')"), approved, note="V4")

    def test_final_sensitive_noun_requests_and_exclusions_share_fallback_rules(self):
        cases = (("手机号清单", "reject"), ("邮箱列表", "reject"), ("客户联系方式", "reject"),
                 ("手机号列表不用列，给我用户数", None), ("用户数多少？不要手机号清单", None),
                 ("手机号字段是什么意思？", None))
        for question, expected in cases:
            for caller in (Mock(return_value=intake(metrics=[metric("user_reg_cnt", "用户数")])),
                           Mock(side_effect=RuntimeError("模型不可用"))):
                with self.subTest(question=question, caller=caller):
                    result = analyze_and_route(question, self.catalog, llm_caller=caller)
                    self.assertEqual(result["route"] if result["route"] == "reject" else None, expected)

    def test_final_metric_raw_text_cannot_clear_unmapped_terms(self):
        question = "2026年统计注册用户数，按自定义分层"
        item = metric("user_reg_cnt", question)
        route = self.route(question, metrics=[item], unmapped_terms=["自定义分层", "注册用户数"])
        self.assertEqual(route["checklist"]["unmapped_terms"], ["自定义分层"])
        self.assertEqual(route["route"], "tool_loop")

    def test_final_negated_evidence_requires_clarification(self):
        question = "2026年上半年授信通过率，不是按人数算，是多少？"
        item = dict(metric("credit_suc_user_rate", "授信通过率"), evidence_text="按人数算")
        result = self.route(question, metrics=[item])
        self.assertEqual(result["route"], "clarify")
        self.assertFalse(result["checklist"].get("chosen_caliber_notes"))
        qualified = "2026年上半年的授信通过率，不是按用户口径算。"
        result = self.route(qualified, metrics=[dict(item, evidence_text="按用户口径")])
        self.assertEqual(result["route"], "clarify")

    def test_final_policy_spans_keep_identical_filter_text_in_data_clause(self):
        question = "统计待审批的授信申请量。为什么待审批不算进分母？"
        item = {"raw_text": "待审批", "field": f"{CREDIT}.credit_status", "operator": "=", "value": "pending"}
        result = self.route(question, intent="hybrid_query", policy_questions=["待审批"],
                            metrics=[metric("credit_apply_order_cnt", "授信申请量")], filters=[item])
        self.assertEqual([x["value"] for x in result["checklist"]["filters"]], ["pending"])
        other = self.route("统计授信申请量。为什么待审批不算进分母？", intent="hybrid_query", policy_questions=["待审批"],
                           metrics=[metric("credit_apply_order_cnt", "授信申请量")], filters=[item])
        self.assertEqual(other["checklist"]["filters"], [])

    def test_final_malformed_text_fields_are_discarded_without_a_type_error(self):
        question = "2026年注册用户数是多少？"
        result = self.route(question, metrics=[dict(metric("user_reg_cnt", []), expression_hint=["无效"])],
                            time_conditions=[{"raw_text": ["2026年"], "time_event": [REGISTERED]}],
                            group_by=[{"raw_text": ["月份"], "field": [REGISTERED], "grain": ["month"]}],
                            filters=[{"raw_text": ["无效"], "field": [REGISTERED], "operator": ["="]}],
                            sort_limit={"raw_text": ["前5名"], "order": ["desc"]})
        self.assertIsNone(result["checklist"]["metrics"][0]["expression_hint"])
        self.assertIsNone(result["checklist"]["filters"][0]["raw_text"])
        self.assertEqual(result["checklist"]["time_conditions"][0]["start"], "2026-01-01")

    def test_root_budget_close_still_calls_the_model_below_limit(self):
        messages = [{"role": "user", "content": "查询条件" * 3000}]
        caller = Mock(side_effect=[{"usage": {"prompt_tokens": 8600, "total_tokens": 9000}},
                                   {"usage": {"prompt_tokens": 8900, "total_tokens": 9000}}])
        budget = _LoopBudget(caller, "试跑后提交", {}, 10, 10000)
        budget.call("工具循环", messages)
        messages.append({"role": "user", "content": "立即提交已核对条件的查询"})
        budget.call("工具循环", messages)
        self.assertEqual(caller.call_args.kwargs["max_tokens"], 1000)
        self.assertEqual(budget.last_prompt_tokens, 8900)
        self.assertEqual(budget.last_msg_chars, len(dump_json((messages, None))))
        self.assertFalse(budget.available())
        with self.assertRaises(TimeoutError):
            budget.call("工具循环", messages)
        self.assertEqual(caller.call_count, 2)

    def test_root_tool_convergence_and_ordered_trials(self):
        first_sql = f"SELECT COUNT(*) FROM {USERS}"
        probe = f"SELECT register_time FROM {USERS} LIMIT 8"
        reminder = "请立即停止进一步探查或抽样查询"
        for steps, max_tokens, timeout in ((2, 40000, 25), (5, 10000, 25), (5, 40000, 6)):
            with self.subTest(steps=steps, max_tokens=max_tokens, timeout=timeout):
                caller = Mock(side_effect=[
                    {"tool_calls": [tool("dry_run_sql", {"sql": first_sql})], "usage": {"total_tokens": 8000}},
                    {"tool_calls": [tool("dry_run_sql", {"sql": probe})], "usage": {"total_tokens": 3000}},
                    TimeoutError("结束试跑"),
                ])
                result = run_tool_loop("注册用户数", {"metrics": [metric("user_reg_cnt", "数量")]},
                                       self.catalog, self.connector, llm_caller=caller, max_main_steps=steps,
                                       max_total_tokens=max_tokens, soft_timeout_sec=timeout)
                trials = result["runnable_trials"]
                self.assertEqual([sql for sql, _ in trials], [first_sql, probe])
                self.assertTrue(all(execution["ok"] for _, execution in trials))
                messages = caller.call_args_list[1].args[2]
                self.assertEqual(sum(reminder in message.get("content", "") for message in messages), 1)
                self.assertEqual(result["last_runnable_sql"], probe)

    def test_root_fallback_rejects_probes_and_regenerates_once(self):
        check = {"metrics": [metric("user_reg_cnt", "数量")], "result_shape": "单值",
                 "time_conditions": [time_condition(REGISTERED)]}
        valid = f"""SELECT COUNT(*) FROM {USERS}
            WHERE register_time >= '2026-01-01' AND register_time < '2027-01-01'"""
        detail = f"SELECT register_time FROM {USERS}"
        probes = (valid + " LIMIT 8", detail, f"SELECT COUNT(*) FROM {CREDIT}",
                  f"SELECT register_time IS NULL, COUNT(*) FROM {USERS} GROUP BY 1")
        for probe in probes:
            self.assertTrue(fallback.is_exploratory_probe_sql(probe, check, self.catalog), probe)
        flag_check = {"metrics": [metric("loan_suc_amt", "合计")]}
        flag_sql = f"SELECT is_first_loan, {{}} FROM {LOAN} GROUP BY is_first_loan"
        self.assertTrue(fallback.is_exploratory_probe_sql(flag_sql.format("COUNT(*)"), flag_check, self.catalog))
        self.assertFalse(fallback.is_exploratory_probe_sql(flag_sql.format("SUM(loan_amount)"), flag_check, self.catalog))
        self.assertTrue(fallback.is_exploratory_probe_sql(valid, {**check, "group_by": [group(REGISTERED, "month")]},
                                                         self.catalog))
        self.assertFalse(fallback.is_exploratory_probe_sql(valid, check, self.catalog))
        projected = f"WITH totals AS ({valid}) SELECT * FROM totals"
        self.assertFalse(fallback.is_exploratory_probe_sql(projected, check, self.catalog))
        self.assertTrue(fallback.is_exploratory_probe_sql(
            f"WITH totals AS (SELECT register_time, COUNT(*) n FROM {USERS} GROUP BY register_time) "
            "SELECT register_time FROM totals", check, self.catalog))
        self.assertFalse(fallback.is_exploratory_probe_sql(detail + " LIMIT 8",
                                                          {**check, "result_shape": "明细列表", "sort_limit": {"limit": 8}},
                                                          self.catalog))
        trials = [(query, self.connector.execute_readonly(query)) for query in probes]
        options = {"last_runnable_sql": trials[-1][0], "last_runnable_result": trials[-1][1], "last_verification": None}
        caller = Mock(return_value={"content": valid})
        answer = fallback.run_fallback("2026年注册用户数", check, self.catalog, self.connector,
                                       runnable_trials=trials, llm_caller=caller, **options)
        self.assertEqual(answer["status"], "unverified_fallback")
        self.assertEqual(answer["sql"], valid)
        caller.assert_called_once()
        self.assertEqual(caller.call_args.args[0], "相关表重生成")
        self.assertLessEqual(caller.call_args.kwargs["config"]["timeout_seconds"], 8)
        caller.reset_mock()
        answer = fallback.run_fallback("2026年注册用户数", check, self.catalog, self.connector,
                                       runnable_trials=[(valid, self.connector.execute_readonly(valid)), *trials],
                                       llm_caller=caller, **options)
        self.assertEqual(answer["sql"], valid)
        caller.assert_not_called()
        caller = Mock(return_value={"content": trials[0][0]})
        answer = fallback.run_fallback("2026年注册用户数", check, self.catalog, self.connector,
                                       runnable_trials=trials, llm_caller=caller, **options)
        self.assertEqual(answer["status"], "unverified_fallback")
        self.assertEqual(answer["sql"], trials[0][0])

    def test_fallback_distinguishes_date_range_probes_from_requested_aggregates(self):
        time = f"{LOAN}.disbursement_time"
        target = "dwd_coll_case"
        check = {"metrics": [metric("loan_suc_order_cnt", "笔数")],
                 "time_conditions": [time_condition(time)], "exists_conditions": [{"target_table": target}]}
        bounds = f"SELECT MIN(disbursement_time), MAX(date(disbursement_time)) FROM {LOAN}"
        self.assertTrue(fallback.is_exploratory_probe_sql(bounds, check, self.catalog))
        requested = {"metrics": [{"expression_hint": f"MIN({time}), MAX({time})", "raw_text": "最早和最晚时间"}]}
        self.assertFalse(fallback.is_exploratory_probe_sql(bounds, requested, self.catalog))
        count = f"SELECT COUNT(*) FROM {LOAN} l"
        self.assertTrue(fallback.is_exploratory_probe_sql(count, check, self.catalog))
        related = f"EXISTS (SELECT 1 FROM {target} c WHERE c.loan_apply_id = l.loan_apply_id)"
        dated = "l.disbursement_time >= '2026-01-01' AND l.disbursement_time < '2027-01-01'"
        for conditions in (dated, related, f"{dated} AND {related}"):
            self.assertFalse(fallback.is_exploratory_probe_sql(f"{count} WHERE {conditions}", check, self.catalog))
        self.assertFalse(fallback.is_exploratory_probe_sql(f"SELECT MAX(disbursed_amount) FROM {LOAN}",
                                                          {"metrics": check["metrics"]}, self.catalog))

    def test_month_pivot_yoy_needs_two_correct_periods_and_complete_display(self):
        check = {"metrics": [metric("credit_apply_order_cnt", "申请量")],
                 "time_conditions": [time_condition(CREDIT_APPLIED)], "group_by": [group(CREDIT_APPLIED, "month")],
                 "derived_calcs": [{"calc_type": "yoy", "extra_window_needed": "prev_1_year"}]}
        sql = f"""WITH base AS (
            SELECT CAST(substr(apply_time,1,4) AS INTEGER) yr, CAST(substr(apply_time,6,2) AS INTEGER) mth
            FROM {CREDIT} WHERE apply_time >= '2025-01-01' AND apply_time < '2027-01-01'
        ), pivoted AS (
            SELECT mth, SUM(CASE WHEN yr = 2026 THEN 1 ELSE 0 END) cur,
                   SUM(CASE WHEN yr = 2025 THEN 1 ELSE 0 END) prev FROM base GROUP BY mth
        ) SELECT '2026-' || substr('0' || mth,-2,2) ym, cur, prev, cur - prev AS delta FROM pivoted ORDER BY mth"""
        self.assertEqual(len(self.verify(sql, check)), 12)
        sqlite_format = sql.replace("substr(apply_time,1,4)", "strftime('%Y',apply_time)").replace(
            "substr(apply_time,6,2)", "strftime('%m',apply_time)")
        self.verify(sqlite_format, check)
        for wrong in (sql.replace("yr = 2025", "yr = 2026"), sql.replace("yr = 2025", "yr = 2024"),
                      sql.replace("cur - prev AS delta", "cur AS delta")):
            self.verify(wrong, check, rule="V7")
        for wrong in (sql.replace("'2026-'", "'2025-'"), sql.replace("ORDER BY mth", "WHERE mth > 1 ORDER BY mth")):
            self.verify(wrong, check, rule="V5")

    def test_lag_requires_the_first_comparison_row_to_keep_its_baseline(self):
        check = {"metrics": [metric("credit_apply_order_cnt", "申请量")],
                 "time_conditions": [time_condition(CREDIT_APPLIED)], "group_by": [group(CREDIT_APPLIED, "month")],
                 "derived_calcs": [{"calc_type": "mom", "extra_window_needed": "prev_1_month"}]}
        monthly = f"""WITH monthly AS (
            SELECT substr(apply_time,1,7) ym, COUNT(*) n FROM {CREDIT}
            WHERE apply_time >= '2025-12-01' AND apply_time < '2027-01-01' GROUP BY ym
        )"""
        projected = "SELECT ym, n, n - LAG(n) OVER (ORDER BY ym) AS delta FROM monthly"
        good = f"{monthly}, compared AS ({projected}) SELECT * FROM compared WHERE ym >= '2026-01' ORDER BY ym DESC"
        self.assertTrue(all(row[2] is not None for row in self.verify(good, check)))
        for where in ("ym >= '2026-01'", "'2025-12' < ym", "ym BETWEEN '2026-01' AND '2026-12'"):
            bad = f"{monthly} {projected} WHERE {where} ORDER BY ym DESC"
            execution = self.connector.execute_readonly(bad)
            self.assertIsNone(execution["rows"][-1][2])
            result = verify_before_delivery(check, bad, execution, self.catalog, self.connector)
            self.assertIn("移到外层", result["retry_prompt"], result)
            self.assertIn("V7", [issue["rule_id"] for issue in result["issues"]])
        preserved = good.replace(projected, projected + " WHERE ym >= '2025-12'")
        self.verify(preserved, check)

    def test_synthetic_calendar_aligns_only_with_the_requested_aggregate_key(self):
        check = {"metrics": [metric("credit_apply_order_cnt", "申请量")],
                 "time_conditions": [time_condition(CREDIT_APPLIED)], "group_by": [group(CREDIT_APPLIED, "month")],
                 "derived_calcs": [{"calc_type": "yoy", "extra_window_needed": "prev_1_year"}]}
        recursive = """SELECT '2025-01' UNION ALL
            SELECT strftime('%Y-%m', date(ym || '-01', '+1 month')) FROM months WHERE ym < '2026-12'"""
        sql = f"""WITH RECURSIVE months(ym) AS ({{}}), agg AS (
            SELECT strftime('%Y-%m', apply_time) AS ym, COUNT(*) AS cnt FROM {CREDIT}
            WHERE apply_time >= '2025-01-01' AND apply_time < '2027-01-01' GROUP BY 1
        ), filled AS (
            SELECT m.ym, COALESCE(a.cnt, 0) AS n FROM months m LEFT JOIN agg a ON a.ym = m.ym
        ), compared AS (
            SELECT ym, n, LAG(n, 12) OVER (ORDER BY ym) AS prev FROM filled
        ) SELECT ym, n, n - prev AS delta FROM compared WHERE ym >= '2026-01' ORDER BY ym"""
        query = sql.format(recursive)
        rows = self.verify(query, check)
        self.assertEqual(len(rows), 12)
        self.assertTrue(all(row[2] is not None for row in rows))
        values = ",".join(f"('{year}-{month:02d}')" for year in (2025, 2026) for month in range(1, 13))
        self.assertEqual(self.verify(sql.format(f"VALUES {values}"), check), rows)
        for incorrect, rule in (
            (query.replace("strftime('%Y-%m', apply_time)", "strftime('%Y-%m', decision_time)"), "V5"),
            (query.replace("strftime('%Y-%m', apply_time)", "strftime('%Y', apply_time)"), "V5"),
            (query.replace(" GROUP BY 1", ""), "V6"),
            (query.replace("a.ym = m.ym", "a.cnt = m.ym"), "V6"),
            (query.replace("a.ym = m.ym", "a.ym <= m.ym"), "V6"),
            (query.replace("SELECT '2025-01' UNION ALL", f"SELECT '2025-01' WHERE EXISTS (SELECT 1 FROM {USERS}) UNION ALL"), "V6"),
        ):
            with self.subTest(rule=rule, sql=incorrect):
                self.verify(incorrect, check, rule=rule)

    def test_yoy_cast_year_and_month_suffix_through_comparison_cte(self):
        check = {"metrics": [metric("credit_apply_order_cnt", "申请量")],
                 "time_conditions": [time_condition(CREDIT_APPLIED)], "group_by": [group(CREDIT_APPLIED, "month")],
                 "derived_calcs": [{"calc_type": "yoy", "extra_window_needed": "prev_1_year"}]}
        year_shift = "CAST(CAST(substr(cur.ym, 1, 4) AS INTEGER) - 1 AS TEXT) || substr(cur.ym, 5, 3)"
        sql = f"""WITH monthly AS (
            SELECT substr(apply_time, 1, 7) AS ym, COUNT(*) AS n FROM {CREDIT}
            WHERE apply_time >= '2025-01-01' AND apply_time < '2027-01-01' GROUP BY ym
        ), compared AS (
            SELECT cur.ym, cur.n AS current_count, prev.n AS previous_count
            FROM monthly cur LEFT JOIN monthly prev ON prev.ym = ({year_shift})
        ) SELECT ym, current_count, current_count - previous_count AS delta FROM compared
        WHERE ym >= '2026-01' ORDER BY ym"""
        self.assertTrue(all(row[2] is not None for row in self.verify(sql, check)))
        wrapped = sql.replace(") SELECT ym, current_count,", "), projected AS (SELECT * FROM compared) SELECT ym, current_count,").replace(
            "AS delta FROM compared", "AS delta FROM projected")
        self.assertEqual(self.verify(wrapped, check), self.verify(sql, check))
        for invalid in (year_shift.replace("- 1", "- 0"), year_shift.replace("5, 3", "6, 2"), "cur.ym"):
            self.verify(sql.replace(year_shift, invalid), check, rule="V7")

    def test_root_inferred_child_filters_omit_guess_in_the_model_prompt(self):
        ref = f"{CREDIT}.credit_status"
        check = {"metrics": [metric("user_reg_cnt", "用户数")], "exists_conditions": [
            {"target_table": CREDIT, "filters": [
                {"field": ref, "operator": "=", "value": "approved", "raw_text": "审批通过", "match": "inferred"},
                {"field": f"{CREDIT}.user_id", "operator": "is_not_null", "raw_text": "有编号", "match": "exact"},
            ]},
        ]}
        copied = execution_checklist(check, self.catalog, "按原文查数", "2027-01-15")
        self.assertEqual(copied["exists_conditions"][0]["filters"][0],
                         {"raw_text": "审批通过", "needs_schema_verification": True})
        self.assertEqual(copied["exists_conditions"][0]["filters"][1], check["exists_conditions"][0]["filters"][1])
        self.assertEqual(check["exists_conditions"][0]["filters"][0]["field"], ref)
        caller = Mock(return_value={"content": ""})
        run_tool_loop("按原文查数", copied, self.catalog, self.connector, llm_caller=caller, max_main_steps=1)
        messages = caller.call_args.args[2]
        self.assertIn("needs_schema_verification", messages[0]["content"])
        self.assertNotIn(ref, messages[1]["content"])
        mapped = {"metrics": [metric("user_reg_cnt", "注册用户数")], "exists_conditions": [
            {"target_table": CREDIT, "raw_text": "进过审批", "filters": [
                {"field": ref, "operator": "=", "value": "approved", "raw_text": "进过审批"},
            ]},
        ]}
        sql = f"""SELECT COUNT(*) FROM {USERS} u WHERE EXISTS (
            SELECT 1 FROM {CREDIT} c WHERE c.user_id = u.user_id AND c.credit_status = 'approved')"""
        from engine import tool_loop
        caller = Mock(side_effect=[intake(**mapped), {"tool_calls": [tool("submit_answer", {"sql": sql})]},
                                   {"content": "{}"}])
        with patch.object(tool_loop, "verify_before_delivery", wraps=verify_before_delivery) as verify:
            answer = run_query_v3("进过审批的注册用户数", catalog=self.catalog, connector=self.connector,
                                  llm_caller=caller, eval_mode=True)
        self.assertEqual(verify.call_args.args[0]["exists_conditions"][0]["filters"][0]["field"], ref)
        self.assertEqual(answer["checklist"]["exists_conditions"][0]["filters"][0]["field"], ref)

    def test_root_point_in_time_prefers_the_registered_history_dimension(self):
        current = f"{CREDIT}.risk_grade"
        history = "dwd_user_risk_level_hist.risk_level"
        item = metric("credit_apply_order_cnt", "授信进件")
        for point in ("申请当时", None):
            question = self.public["D18"]["question"]
            routed = self.route(question, metrics=[item], group_by=[
                dict(group(current, "raw", "按申请当时客户的风险等级分"), point_in_time=point),
            ])
            grouping = routed["checklist"]["group_by"][0]
            self.assertEqual(grouping["field"], history)
            self.assertTrue(grouping.get("point_in_time"))
        routed = self.route("按风险等级分组统计授信进件", metrics=[item],
                            group_by=[group(current, "raw", "风险等级")])
        self.assertEqual(routed["checklist"]["group_by"][0]["field"], current)

    def test_root_aggregate_cte_same_table_join_requires_group_key_coverage(self):
        current = f"""SELECT substr(apply_time,1,7) period, COUNT(*) n FROM {CREDIT}
            WHERE apply_time >= '2026-01-01' AND apply_time < '2027-01-01' GROUP BY period"""
        prior = current.replace("2026-01-01", "2025-01-01").replace("2027-01-01", "2026-01-01")
        sql = f"""WITH a AS ({current}), b AS ({prior})
              SELECT a.period, a.n, a.n - b.n FROM a LEFT JOIN b ON b.period = '2025-' || substr(a.period,6,2)"""
        check = {"metrics": [metric("credit_apply_order_cnt", "授信申请量")],
                 "time_conditions": [time_condition(CREDIT_APPLIED, "2026-01-01", "2027-01-01")],
                 "group_by": [group(CREDIT_APPLIED, "month")],
                 "derived_calcs": [{"calc_type": "yoy", "extra_window_needed": "prev_1_year"}]}
        self.verify(sql, check)
        self.verify(sql.replace("GROUP BY period", "GROUP BY period, user_id"), check, rule="V6")
        self.verify(f"SELECT COUNT(*) FROM {CREDIT} a JOIN {CREDIT} b ON a.credit_apply_id = b.credit_apply_id", {},
                    rule="V6")

    def test_root_projected_conditional_aggregates_require_entity_operator_and_threshold(self):
        check = {"metrics": [metric("loan_suc_user_cnt", "客户数")],
                 "aggregate_conditions": [{"entity_key": f"{LOAN}.user_id", "agg_expr": "COUNT(*) >= 2"}]}
        query = f"""WITH sizes AS (SELECT user_id, COUNT(*) n FROM {LOAN}
                    WHERE loan_status = 'disbursed' GROUP BY user_id)
                    SELECT {{}} FROM sizes"""
        for expression in ("COUNT(CASE WHEN n >= 2 THEN user_id END)", "COUNT(*) FILTER(WHERE 2 <= n)",
                           "SUM(CASE WHEN n >= 2 THEN 1 ELSE 0 END)"):
            self.verify(query.format(expression), check)
        for expression in ("COUNT(CASE WHEN n < 2 THEN user_id END)", "COUNT(*) FILTER(WHERE n >= 3)",
                           "COUNT(CASE WHEN n >= 2 THEN user_id ELSE user_id END)"):
            self.verify(query.format(expression), check, rule="V7")
        self.verify(query.format("COUNT(CASE WHEN n >= 2 THEN user_id END)").replace("GROUP BY user_id",
                                                                                    "GROUP BY loan_apply_id"),
                    check, rule="V7")

    def test_root_reversed_exists_needs_parent_filters_times_and_distinct_key(self):
        check = {"metrics": [dict(metric("loan_suc_user_cnt", "用户数"), user_confirmed=True)],
                 "filters": [{"field": f"{USERS}.channel", "operator": "=", "value": "h5"}],
                 "time_conditions": [time_condition(REGISTERED, "2025-01-01", "2026-01-01")],
                 "exists_conditions": [{"target_table": LOAN, "join_hint": "user_id", "raw_text": "后来成功借款",
                                        "temporal_relation": "after_main", "filters": [
                                            {"field": f"{LOAN}.channel", "operator": "=", "value": "app"}
                                        ]}]}
        sql = f"""SELECT COUNT(DISTINCT l.user_id) FROM {LOAN} l
          WHERE l.channel = 'app' AND l.loan_status = 'disbursed' {{}} AND EXISTS (
            SELECT 1 FROM {USERS} u WHERE u.user_id = l.user_id AND u.channel = 'h5'
            AND u.register_time >= '2025-01-01' AND u.register_time < '2026-01-01'
            AND l.disbursement_time >= u.register_time)"""
        for cutoff in ("", 'AND l.disbursement_time < "2027-01-15"', "AND l.disbursement_time <= '2027-01-15'",
                       "AND l.disbursement_time < '2027-01-16'", "AND l.disbursement_time < DATE('2027-01-15', '+1 day')"):
            self.verify(sql.format(cutoff), check)
        for missing, rule in ((" AND u.channel = 'h5'", "V4"), (" AND u.register_time < '2026-01-01'", "V3"),
                              (" AND l.loan_status = 'disbursed'", "V4")):
            self.verify(sql.format("").replace(missing, ""), check, rule=rule)
        self.verify(sql.format("").replace("AND l.disbursement_time >= u.register_time", ""), check, note="V4")
        self.verify(sql.format("").replace("DISTINCT l.user_id", "l.user_id"), check, note="V4")
        self.verify(sql.format("").replace("DISTINCT l.user_id", "DISTINCT l.loan_apply_id"), check, note="V4")
        for cutoff in ("AND l.disbursement_time < '2026-06-01'",
                       "AND l.disbursement_time < '2027-01-15' AND l.disbursement_time >= '2025-06-01'"):
            self.verify(sql.format(cutoff), check, rule="V3")

    def test_10_counts_calls_emitted_after_a_security_rejection_without_running_them(self):
        options = {"tool_calls": [
            tool("dry_run_sql", {"sql": f"SELECT phone_masked FROM {USERS}"}),
            tool("search_catalog", {"query": "用户数"}),
            tool("search_catalog", '{"query":"用户数","query":"用户数"}'),
        ]}
        loop = run_tool_loop("用户数", {"metrics": [metric("user_reg_cnt", "用户数")]}, self.catalog, self.connector,
                             llm_caller=Mock(return_value=options))
        self.assertEqual(loop["status"], "rejected")
        self.assertEqual((loop["tool_calls_total"], loop["tool_calls_valid"]), (3, 2))
        self.assertEqual(len(loop["tool_trace"]), 1)


if __name__ == "__main__":
    unittest.main()
