"""在公开开发库上验证标准指标直算与交付前规则。"""

import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from catalog.store import CatalogStore
from db_connector import SQLiteConnector
from engine.direct_compiler import DirectCompilationError, compile_direct_metric
from project_paths import EVAL_DIR
from time_resolver import normalize_period_bounds
from verifier import verify_before_delivery


def _time(field, start, end):
    return {"time_event": field, "time_mode": "range", "start": start, "end_exclusive": end}


def _filter(field, value, operator="="):
    return {"field": field, "operator": operator, "value": value, "raw_text": f"{field} {operator} {value}"}


def _group(field, grain="raw", point=None):
    return {"field": field, "grain": grain, "point_in_time": point}


def _checklist(metric="user_reg_cnt", **conditions):
    return {"metrics": [{"id": "m1", "metric_id": metric}] if metric else [], **conditions}


class _DatabaseTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.connector = SQLiteConnector()
        cls.catalog = CatalogStore(db_connector=cls.connector)
        benchmark = json.loads((EVAL_DIR / "dev_benchmark_v2.json").read_text(encoding="utf-8"))
        cls.gold = {question["id"]: question["ground_truth_sql"] for question in benchmark["questions"]
                    if question.get("ground_truth_sql")}

    def verify(self, sql, checklist=None, execution=None, **options):
        return verify_before_delivery(_checklist() if checklist is None else checklist, sql, execution, self.catalog, self.connector, **options)

    def assert_passed(self, result):
        self.assertTrue(result["passed"], result["issues"])
        self.assertIn(result["level"], {"passed", "passed_with_notes"})

    def assert_rule_failed(self, rule, result, fragment=None):
        self.assertFalse(result["passed"], result)
        failures = {issue["rule_id"] for issue in result["issues"] if issue["severity"] != "note"}
        self.assertIn(rule, failures, result["issues"])
        if fragment:
            self.assertIn(fragment, result["retry_prompt"])

    def assert_rows(self, actual, expected):
        self.assertEqual(len(actual), len(expected))
        for produced, reference in zip(actual, expected):
            self.assertEqual(len(produced), len(reference))
            for observed, wanted in zip(produced, reference):
                if isinstance(wanted, float):
                    self.assertAlmostEqual(observed, wanted, places=11)
                else:
                    self.assertEqual(observed, wanted)


class DirectCompilerTests(_DatabaseTestCase):
    def test_composite_coverage_requires_the_whole_population(self):
        field = "dwd_loan_application.loan_status"
        condition = _filter(field, "disbursed")
        ratio, formula = "loan_suc_order_rate", "loan_avg_amt"
        check = self.catalog.check_term_in_metric_definition
        self.assertFalse(check(ratio, "已放款", field, "disbursed")["covered"])
        self.assertFalse(check(ratio, "已放款")["covered"])
        self.assertTrue(check(formula, "已放款", field, "disbursed")["covered"])

        checklist = _checklist(ratio, filters=[condition])
        compiled = compile_direct_metric(checklist, self.catalog)
        self.assertEqual(compiled["applied_filters"], [condition])
        self.assertFalse(compiled["covered_by_metric_notes"])
        self.assertEqual(self.connector.execute_readonly(compiled["sql"])["rows"], [[1.0]])
        self.assert_passed(self.verify(compiled["sql"], checklist, path_type="direct_metric"))

        ratio_card = dict(self.catalog.get_metric(ratio), base_where=["loan_status = 'disbursed'"])
        with patch.dict(self.catalog._data["metric_index"], {ratio: ratio_card}):
            self.assertTrue(check(ratio, "已放款", field, "disbursed")["covered"])

    def test_public_benchmark_rows_match_gold(self):
        campaign = "dws_mkt_channel_cost_daily"
        loan = "dwd_loan_application"
        credit = "dwd_credit_application"
        users = "dwd_user_info"
        cases = [
            ("D01", "user_reg_cnt", f"{users}.register_time", "2026年第二季度", [_group(f"{users}.channel")], []),
            ("D02", "credit_apply_order_cnt", f"{credit}.apply_time", "2025年", [], []),
            ("D03", "loan_suc_amt", f"{loan}.disbursement_time", "2026年", [_group(f"{loan}.region")], []),
            ("D04", "credit_avg_amt", f"{credit}.decision_time", "2026年11月", [], []),
            ("D05", "rev_loan_weighted_annual_rate", f"{loan}.disbursement_time", "2026年9月",
             [_group(f"{loan}.product_type")], [_filter(f"{loan}.loan_status", "disbursed")]),
            ("D06", "coll_ptp_kept_rate", "dwd_coll_ptp.promise_due_date", "2026年上半年", [], []),
            ("D07", "mkt_coupon_redeem_rate", "dwd_mkt_coupon_grant.grant_time", "2025年下半年", [], []),
            ("D08", "risk_open_principal_amt", "dwd_repay_schedule.due_date", None,
             [_group(f"{loan}.product_type")], []),
            ("D09", "coll_recovered_principal_amt", "dwd_coll_case.entry_date", "2025年第四季度",
             [_group("dwd_coll_case.entry_bucket")], []),
            ("D10", "loan_apply_order_cnt", f"{loan}.apply_time", "上个月", [], [_filter(f"{loan}.channel", "mini_program")]),
            ("D11", "user_reg_cnt", f"{users}.register_time", "去年", [], [_filter(f"{users}.gender", "男")]),
            ("D12", "mkt_reg_cost_avg_amt", f"{campaign}.stat_date", "2025年", [_group(f"{campaign}.channel")], []),
            ("D13", "mkt_ad_click_rate", f"{campaign}.stat_date", "上季度", [], []),
            ("D15", "credit_suc_amt", f"{credit}.decision_time", "去年", [], [_filter(f"{credit}.credit_status", "approved")]),
            ("D16", "loan_net_arrival_amt", f"{loan}.fund_arrival_time", "2026年12月", [], []),
            ("D21", "loan_suc_amt", f"{loan}.disbursement_time", "2025年", [_group(f"{loan}.channel")], []),
            ("D32", "credit_suc_user_rate", f"{credit}.apply_time", "2025年", [], []),
            ("D33", "credit_avg_amt", f"{credit}.decision_time", "2025年", [], []),
            ("D34", "coll_recovery_amt_rate", "dwd_coll_case.entry_date", "2026年上半年",
             [_group("dwd_coll_case.entry_date", "month")], []),
            ("D36", "risk_fpd7_order_rate", f"{loan}.disbursement_time", "2026年第二季度", [], []),
        ]
        for question, metric, field, phrase, groups, filters in cases:
            with self.subTest(question=question):
                period = ({"time_mode": "as_of_snapshot"} if phrase is None else
                          normalize_period_bounds(phrase))
                checklist = _checklist(metric, time_conditions=[dict(period, time_event=field)],
                                       group_by=groups, filters=filters)
                compiled = compile_direct_metric(checklist, self.catalog)
                execution = self.connector.execute_readonly(compiled["sql"])
                answer = self.connector.execute_readonly(self.gold[question])
                self.assert_rows(execution["rows"], answer["rows"])
                reviewer = Mock(side_effect=AssertionError("直算不得触发模型复核"))
                self.assert_passed(self.verify(compiled["sql"], checklist, execution,
                                               path_type="direct_metric", semantic_reviewer=reviewer))
                reviewer.assert_not_called()
                self.assertEqual(compiled["time_field"], field)
                self.assertEqual(compiled["group_by_columns"], [group["field"] for group in groups])
                if question == "D15":
                    self.assertEqual(compiled["applied_filters"], [])
                    self.assertEqual(len(compiled["covered_by_metric_notes"]), 1)
                if question == "D05":
                    self.assertIn("HAVING COUNT(*) FILTER(WHERE", compiled["sql"].replace("FILTER (", "FILTER("))
                if question == "D08":
                    self.assertIn(loan, compiled["used_tables"])

    def test_historical_snapshot_uses_metadata_and_observation_date(self):
        sql = """
            SELECT AVG(1.0 * ((julianday(CASE WHEN p.paid_date <= '2026-10-15'
                           THEN p.paid_date ELSE '2026-10-15' END) -
                           julianday(CASE WHEN p.extension_date > '2026-10-15'
                           THEN p.original_due_date ELSE p.due_date END)) > 7))
            FROM dwd_loan_application l JOIN dwd_repay_schedule p ON l.loan_apply_id = p.loan_apply_id
            WHERE l.loan_status = 'disbursed' AND p.installment_no = 1
              AND (CASE WHEN p.extension_date > '2026-10-15' THEN p.original_due_date ELSE p.due_date END)
                    < date('2026-10-15', '-7 days')
        """
        checklist = _checklist("risk_fpd7_order_rate", time_conditions=[
            {"time_mode": "as_of_snapshot", "as_of": "2026-10-15"},
        ])
        compiled = compile_direct_metric(checklist, self.catalog)
        self.assert_rows(self.connector.execute_readonly(compiled["sql"])["rows"],
                         self.connector.execute_readonly(sql)["rows"])
        self.assertIn("dwd_repay_schedule.original_due_date", compiled["used_fields"])

    def test_custom_metric_and_linked_dimension_filter(self):
        custom = compile_direct_metric(_checklist("credit_to_loan_order_rate"), self.catalog)
        expected = self.connector.execute_readonly("""
            SELECT AVG(1.0 * EXISTS (
                SELECT 1 FROM dwd_loan_application l
                WHERE l.credit_apply_id = c.credit_apply_id AND l.loan_status = 'disbursed'
            ))
            FROM dwd_credit_application c WHERE c.credit_status = 'approved'
        """)
        self.assert_rows(self.connector.execute_readonly(custom["sql"])["rows"], expected["rows"])
        self.assertEqual(custom["used_tables"], ["dwd_credit_application", "dwd_loan_application"])
        linked = compile_direct_metric(_checklist("risk_open_principal_amt", filters=[
            _filter("dwd_loan_application.product_type", "cash_loan"),
        ]), self.catalog)
        expected = self.connector.execute_readonly("""
            SELECT SUM(p.principal_due - p.paid_principal)
            FROM dwd_repay_schedule p JOIN dwd_loan_application l ON p.loan_apply_id = l.loan_apply_id
            WHERE l.product_type = 'cash_loan'
        """)
        self.assert_rows(self.connector.execute_readonly(linked["sql"])["rows"], expected["rows"])

    def test_month_bounds_and_multiple_group_grains(self):
        field = "dws_risk_vintage_monthly.cohort_month"
        checklist = _checklist("risk_vintage_mob3_m1_rate",
                               time_conditions=[_time(field, "2026-01-01", "2026-10-01")],
                               group_by=[_group(field, "year"), _group(field, "quarter")])
        compiled = compile_direct_metric(checklist, self.catalog)
        expected = self.connector.execute_readonly("""
            SELECT substr(cohort_month, 1, 4),
                   printf('%s-Q%d', substr(cohort_month, 1, 4), (CAST(substr(cohort_month, 6, 2) AS INT) - 1) / 3 + 1),
                   1.0 * SUM(m1_plus_principal) / NULLIF(SUM(disbursed_amt), 0)
            FROM dws_risk_vintage_monthly
            WHERE cohort_month || '-01' >= '2026-01-01' AND cohort_month || '-01' < '2026-10-01' AND mob = 3
            GROUP BY 1, 2 ORDER BY 1, 2
        """)
        execution = self.connector.execute_readonly(compiled["sql"])
        self.assert_rows(execution["rows"], expected["rows"])
        self.assert_passed(self.verify(compiled["sql"], checklist, execution))
        self.assert_rule_failed("V3", self.verify(compiled["sql"].replace(" || '-01'", ""), checklist))

    def test_filter_operators_and_parameter_quoting(self):
        table = "dwd_loan_application"
        field = f"{table}.term_months"
        cases = [
            ("=", 12, "term_months = 12"), ("!=", 12, "term_months != 12"),
            ("in", [6, 12], "term_months IN (6, 12)"), ("not_in", [6, 12], "term_months NOT IN (6, 12)"),
            (">", 12, "term_months > 12"), (">=", 12, "term_months >= 12"),
            ("<", 12, "term_months < 12"), ("<=", 12, "term_months <= 12"),
            ("is_null", None, "term_months IS NULL"), ("is_not_null", None, "term_months IS NOT NULL"),
            ("=", "带'引号的值", "channel = '带''引号的值'"),
        ]
        for operator, value, where in cases:
            with self.subTest(operator=operator, value=value):
                target = f"{table}.channel" if isinstance(value, str) else field
                checklist = _checklist("loan_apply_order_cnt", filters=[_filter(target, value, operator)])
                compiled = compile_direct_metric(checklist, self.catalog)
                expected = self.connector.execute_readonly(f"SELECT COUNT(*) FROM {table} WHERE {where}")
                self.assert_rows(self.connector.execute_readonly(compiled["sql"])["rows"], expected["rows"])

    def test_unsupported_condition_or_wrong_sql_is_not_silently_delivered(self):
        checklist = _checklist("user_reg_cnt", filters=[_filter("dwd_loan_application.term_months", 12)])
        with self.assertRaises(DirectCompilationError):
            compile_direct_metric(checklist, self.catalog)
        checklist = _checklist("user_reg_cnt", filters=[_filter("dwd_user_info.channel", "app")])
        self.assert_rule_failed("V4", self.verify("SELECT COUNT(*) FROM dwd_user_info", checklist,
                                                  path_type="direct_metric"))


class VerifierTests(_DatabaseTestCase):
    def test_v1_security(self):
        self.assert_passed(self.verify("SELECT COUNT(*) FROM dwd_user_info"))
        for sql in ("SELECT phone_masked FROM dwd_user_info", "UPDATE dwd_user_info SET gender = NULL",
                    "SELECT name FROM sqlite_master"):
            with self.subTest(sql=sql):
                result = self.verify(sql)
                self.assert_rule_failed("V1", result)
                self.assertEqual(result["level"], "security_blocked")
                self.assertTrue(result["is_security_block"])
                self.assertEqual(result["retry_prompt"], "")

    def test_v2_physical_columns_through_cte_and_deprecated_replacement(self):
        template = """WITH q(amount_value) AS (SELECT l.{} FROM dwd_loan_application l)
                      SELECT SUM(amount_value) FROM q"""
        checklist = _checklist("loan_suc_amt")
        passed = self.verify(template.format("loan_amount"), checklist)
        self.assert_passed(passed)
        self.assertEqual(passed["used_tables"], ["dwd_loan_application"])
        self.assertEqual(passed["used_fields"], ["dwd_loan_application.loan_amount"])
        self.assert_rule_failed("V2", self.verify(template.format("loan_amt"), checklist), "loan_amount")
        self.assert_rule_failed("V2", self.verify("SELECT COUNT(*) FROM unregistered_fixture"), "未登记")

    def test_v3_timestamp_end_day_and_field(self):
        checklist = _checklist("credit_apply_order_cnt", time_conditions=[
            _time("dwd_credit_application.apply_time", "2026-01-01", "2026-07-01"),
        ])
        template = "SELECT COUNT(*) FROM dwd_credit_application WHERE apply_time >= '2026-01-01' AND {}"
        self.assert_passed(self.verify(template.format("apply_time < '2026-07-01'"), checklist))
        for end in ("apply_time <= '2026-06-30'", "decision_time < '2026-07-01'",
                    "(apply_time < '2026-07-01' OR 1 = 1)"):
            with self.subTest(end=end):
                self.assert_rule_failed("V3", self.verify(template.format(end), checklist), "结束次日")

    def test_v3_previous_month_and_year_windows(self):
        cases = [
            ("D45", "loan_suc_order_cnt", "dwd_loan_application.disbursement_time", "mom", "prev_1_month"),
            ("D46", "credit_apply_order_cnt", "dwd_credit_application.apply_time", "yoy", "prev_1_year"),
        ]
        for question, metric, field, calculation, window in cases:
            with self.subTest(question=question):
                checklist = _checklist(metric, time_conditions=[_time(field, "2026-01-01", "2027-01-01")],
                                       group_by=[_group(field, "month")],
                                       derived_calcs=[{"calc_type": calculation, "extra_window_needed": window}])
                sql = self.gold[question]
                execution = self.connector.execute_readonly(sql)
                self.assert_passed(self.verify(sql, checklist, execution))
                checklist["derived_calcs"] = []
                self.assert_rule_failed("V3", self.verify(sql, checklist))

    def test_v4_metric_coverage_and_missing_required_filter(self):
        sql = "SELECT SUM(disbursed_amount) FROM dwd_loan_application"
        checklist = _checklist("loan_suc_amt", filters=[_filter("dwd_loan_application.loan_status", "disbursed")])
        result = self.verify(sql, checklist)
        self.assert_passed(result)
        self.assertEqual(result["level"], "passed_with_notes")
        self.assertIn("固定口径", result["notes"][0])
        checklist["filters"].append(_filter("dwd_loan_application.term_months", 12))
        self.assert_rule_failed("V4", self.verify(sql, checklist), "未包含在所选指标固定口径中")
        self.assert_passed(self.verify(sql + " WHERE term_months = 12", checklist))
        self.assert_rule_failed("V4", self.verify(sql + " WHERE term_months != 12", checklist))

    def test_v4_metric_tables_reject_isolated_source_and_accept_explicit_override(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            db_path = root / "governance.db"
            visible = ["qa_primary", "qa_component", "qa_isolated"]
            tables = [*visible, "qa_hidden"]
            with closing(sqlite3.connect(db_path)) as database, database:
                for table in tables:
                    database.execute(f"CREATE TABLE {table} (marker TEXT)")
                    database.execute(f"INSERT INTO {table} VALUES ('ready')")
            for filename, payload in {
                "entities.json": {"tables": {table: {"fields": {"marker": {
                    "type": "TEXT", "nullable": True, "primary_key": 0, "default": None,
                }}} for table in tables}, "scopes": {"all": tables, "qa_scope": visible}},
                "metrics.json": {"metrics": [
                    {"metric_id": "qa_total", "name": "样本记录数", "primary_tables": ["qa_primary"],
                     "depends_on": ["qa_leaf"], "denominator_id": "qa_hidden_count"},
                    {"metric_id": "qa_leaf", "name": "样本分项", "source_table": "qa_component"},
                    {"metric_id": "qa_hidden_count", "name": "其他范围分项", "sql_tables": ["qa_hidden"]},
                ]},
                "relations.json": {"relations": []},
                "enums_and_cleaning.json": {"enums": {}, "cleaning_rules": []},
                "policies_and_rules.json": {},
            }.items():
                (root / filename).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            (root / "handbook.md").write_text("", encoding="utf-8")
            connector = SQLiteConnector(db_path)
            catalog = CatalogStore(root, connector, scope="qa_scope")

            def verify(sql, **conditions):
                execution = connector.execute_readonly(sql)
                self.assertEqual(execution["rows"], [[1]])
                checklist = _checklist("qa_total", **conditions)
                checklist["metrics"][0]["match"] = "exact"
                return verify_before_delivery(checklist, sql, execution, catalog, connector)

            sql = "WITH qa_primary AS (SELECT * FROM qa_isolated) SELECT COUNT(*) FROM qa_primary"
            rejected = verify(sql)
            self.assert_rule_failed("V4", rejected, "请调用 get_metric_detail")
            self.assertIn("qa_component、qa_primary", rejected["retry_prompt"])
            self.assertNotIn("qa_hidden", rejected["retry_prompt"])
            self.assert_passed(verify(sql, requested_source={"table": "qa_isolated"}))
            self.assert_passed(verify("SELECT COUNT(*) FROM qa_primary"))
            self.assert_passed(verify("SELECT COUNT(*) FROM qa_component"))

    def test_v4_case_exists_and_single_semantic_review(self):
        checklist = _checklist("loan_suc_amt", filters=[_filter("dwd_loan_application.term_months", 12)])
        sql = "SELECT SUM(CASE WHEN term_months = 12 THEN disbursed_amount ELSE 0 END) FROM dwd_loan_application"
        self.assert_passed(self.verify(sql, checklist))
        checklist["filters"] += [_filter("dwd_loan_application.channel", "app"), _filter("dwd_loan_application.region", "east_china")]
        reviewer = Mock(return_value={"passed": True})
        result = self.verify(sql, checklist, semantic_reviewer=reviewer)
        self.assertTrue(result["semantic_review_triggered"])
        reviewer.assert_called_once()
        self.assert_rule_failed("V4", result)

        checklist = _checklist("credit_suc_amt", time_conditions=[
            _time("dwd_credit_application.decision_time", "2026-01-01", "2027-01-01"),
        ], exists_conditions=[{
            "target_table": "dwd_loan_application", "join_hint": "credit_apply_id",
            "predicate": "loan_status = 'disbursed'", "negated": False,
        }])
        self.assert_passed(self.verify(self.gold["D23"], checklist))
        self.assert_rule_failed("V4", self.verify(self.gold["D23"].replace(" = 'disbursed'", " != 'disbursed'"), checklist))
        self.assert_rule_failed("V4", self.verify(self.gold["D23"].replace("l.credit_apply_id = c.credit_apply_id", "1 = 1"),
                                                  checklist))

    def test_v3_duration_modifier_without_calendar_bounds(self):
        sql = "SELECT COUNT(*) FROM dwd_user_info"
        condition = dict(_time("dwd_user_info.register_time", None, None), raw_text="一年里")
        self.assert_rule_failed("V3", self.verify(sql, _checklist(time_conditions=[condition])), "起止日期")

    def test_v5_unmapped_group_uses_catalog_or_reviewed_actual_group(self):
        sql = "SELECT channel, COUNT(*) FROM dwd_user_info GROUP BY 1"
        dimension = dict(_group(None), raw_text="按归因入口细分")
        checklist = _checklist(group_by=[dimension])
        self.assert_passed(self.verify(sql, checklist))
        dimension["raw_text"] = "按来源细分"
        self.assert_rule_failed("V5", self.verify(sql, checklist))
        reviewer = Mock(return_value={"group_by": [{"index": 0, "field": "dwd_user_info.channel"}]})
        self.assert_passed(self.verify(sql, checklist, semantic_reviewer=reviewer))
        reviewer.assert_called_once()
        self.assert_rule_failed("V5", self.verify(sql.replace(" GROUP BY 1", ""), checklist,
                                                  semantic_reviewer=reviewer))

    def test_aggregate_filter_and_sort_limit_structure(self):
        query = "SELECT channel, COUNT(*) AS total FROM dwd_user_info GROUP BY 1"
        checklist = _checklist(aggregate_conditions=[{"agg_expr": "COUNT(*) > 2"}],
                               sort_limit={"by": "total", "order": "desc", "limit": 3})
        order = " ORDER BY total DESC LIMIT 3"
        self.assert_passed(self.verify(query + " HAVING total > 2" + order, checklist))
        self.assert_passed(self.verify(
            f"WITH counts AS ({query}) SELECT channel, total FROM counts WHERE total > 2" + order, checklist))
        self.assert_rule_failed("V7", self.verify(query + order, checklist), "HAVING")
        self.assert_rule_failed("V7", self.verify(
            f"SELECT channel, total FROM ({query}) WHERE channel IS NOT NULL" + order, checklist), "HAVING")
        self.assert_rule_failed("V7", self.verify(query + " HAVING total > 2 LIMIT 3", checklist), "ORDER BY")
        self.assert_rule_failed("V7", self.verify(query + " HAVING total > 2" + order[:-1] + "2", checklist), "LIMIT")

    def test_v5_group_alias_position_rollup_and_temporal_interval(self):
        checklist = _checklist("loan_suc_order_cnt", group_by=[_group("dwd_loan_application.product_id")])
        sql = """WITH q AS (SELECT product_id AS detail, product_type AS category FROM dwd_loan_application)
                 SELECT {} AS dimension, COUNT(*) FROM q GROUP BY {}"""
        self.assert_passed(self.verify(sql.format("detail", "dimension"), checklist))
        self.assert_passed(self.verify(sql.format("detail", "1"), checklist))
        self.assert_rule_failed("V5", self.verify(sql.format("category", "1"), checklist), "product_type")
        self.assert_rule_failed("V5", self.verify("""WITH q AS (
            SELECT product_id, COUNT(*) AS total FROM dwd_loan_application GROUP BY 1
        ) SELECT SUM(total) FROM q""", checklist))
        checklist = _checklist("credit_apply_order_cnt", time_conditions=[
            _time("dwd_credit_application.apply_time", "2026-01-01", "2026-07-01"),
        ], group_by=[_group("dwd_user_risk_level_hist.risk_level", point="dwd_credit_application.apply_time")])
        sql = self.gold["D18"]
        self.assert_passed(self.verify(sql, checklist))
        self.assert_rule_failed("V5", self.verify(sql.replace("date(c.apply_time) >= h.valid_from", "1 = 1")
                                                 .replace("c.apply_time >= h.valid_from", "1 = 1"), checklist), "生效和失效")

    def test_v6_registered_keys_fanout_and_safe_alternatives(self):
        template = """SELECT {} FROM dwd_credit_application c JOIN {} l ON l.credit_apply_id = c.credit_apply_id"""
        loan = "dwd_loan_application"
        checklist = _checklist("credit_apply_order_cnt")
        direct = template.format("SUM(c.approved_amount)", loan)
        self.assert_rule_failed("V6", self.verify(direct, checklist), "一对多")
        staged = template.format("c.approved_amount AS amount_value", loan)
        self.assert_rule_failed("V6", self.verify(f"WITH q AS ({staged}) SELECT SUM(amount_value) FROM q", checklist),
                                "一对多")
        self.assert_passed(self.verify(self.gold["D23"], _checklist("credit_suc_amt", time_conditions=[
            _time("dwd_credit_application.decision_time", "2026-01-01", "2027-01-01"),
        ])))
        self.assert_passed(self.verify(template.format("COUNT(DISTINCT c.credit_apply_id)", loan), checklist))
        self.assert_passed(self.verify(template.format("SUM(c.approved_amount)",
                                                      f"(SELECT credit_apply_id, COUNT(*) FROM {loan} GROUP BY 1)"),
                                       checklist))
        self.assert_rule_failed("V6", self.verify(direct.replace("l.credit_apply_id", "l.user_id"), checklist),
                                "未在目录中登记")

    def test_v7_cleaning_and_result_shape(self):
        checklist = _checklist(filters=[_filter("dwd_user_info.gender", "male")])
        dated = {**checklist, "time_conditions": [_time("dwd_user_info.register_time", "2026-01-01", "2027-01-01")]}
        self.assert_passed(self.verify(self.gold["D11"], dated))
        equivalent = "SELECT COUNT(*) FROM dwd_user_info WHERE gender IN ('male', 'Male', '男')"
        self.assert_passed(self.verify(equivalent, checklist))
        dirty = "SELECT COUNT(*) FROM dwd_user_info WHERE gender = 'male'"
        self.assert_rule_failed("V7", self.verify(dirty, checklist), "脏码值")
        self.assert_rule_failed("V7", self.verify(
            "SELECT gender, COUNT(*) FROM dwd_user_info GROUP BY 1", _checklist(group_by=[_group("dwd_user_info.gender")])
        ), "再分组")
        checklist = _checklist(group_by=[_group("dwd_user_info.channel")], derived_calcs=[{"calc_type": "share"}])
        execution = self.connector.execute_readonly(dirty)
        result = self.verify(dirty, checklist, execution)
        self.assert_rule_failed("V7", result, "派生计算列")
        self.assertIn("GROUP BY", result["retry_prompt"])

    def test_v7_empty_results_three_branches(self):
        table, time = "dwd_user_info", "dwd_user_info.register_time"
        future_sql = f"""SELECT channel, COUNT(*) FROM {table}
                         WHERE register_time >= '2027-01-01' AND register_time < '2027-02-01' GROUP BY 1"""
        checklist = _checklist(time_conditions=[_time(time, "2027-01-01", "2027-02-01")])
        result = self.verify(future_sql, checklist, self.connector.execute_readonly(future_sql))
        self.assert_passed(result)
        self.assertTrue(result["is_empty_no_data"])
        self.assertEqual(result["empty_data_message"], "该周期暂无数据，最新数据到 2026年12月31日")

        template = f"""SELECT COUNT(*) FROM {table} WHERE register_time >= '2026-12-01'
                      AND register_time < '2027-01-01' AND channel = '{{}}' AND 1 = 0"""
        checklist = _checklist(time_conditions=[_time(time, "2026-12-01", "2027-01-01")])
        missing = template.format("invalid_fixture_code")
        result = self.verify(missing, checklist, self.connector.execute_readonly(missing))
        self.assert_rule_failed("V7", result, "lookup_field_values")
        self.assertFalse(result["is_empty_no_data"])

        existing = template.format("app")
        result = self.verify(existing, checklist, self.connector.execute_readonly(existing))
        self.assert_passed(result)
        self.assertFalse(result["is_empty_no_data"])
        self.assertIsNone(result["empty_data_message"])

        empty = existing + " GROUP BY channel"
        result = self.verify(empty, checklist, self.connector.execute_readonly(empty))
        self.assert_passed(result)
        self.assertFalse(result["is_empty_no_data"])
        self.assertEqual(result["empty_data_message"], "没有符合条件的记录")


if __name__ == "__main__":
    unittest.main()
