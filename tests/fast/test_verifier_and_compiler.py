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
from project_paths import DEFAULT_AS_OF, EVAL_DIR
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
        historical = [
            checklist["time_conditions"],
            [{"time_mode": "up_to_as_of", "as_of": "2026-10-15"}],
            [{"time_mode": "range", "end_exclusive": "2026-10-16"}],
        ]
        for periods in historical:
            with self.subTest(periods=periods):
                compiled = compile_direct_metric({**checklist, "time_conditions": periods}, self.catalog)
                self.assert_rows(self.connector.execute_readonly(compiled["sql"])["rows"],
                                 self.connector.execute_readonly(sql)["rows"])
                self.assertIn("dwd_repay_schedule.original_due_date", compiled["used_fields"])

    def test_current_only_snapshot_defers_all_historical_cutoffs(self):
        metric_id = "risk_fpd7_order_rate"
        card = dict(self.catalog.get_metric(metric_id), as_of_mode="current_only")
        default = "2027-01-15"
        from time_resolver import resolve_time_expression

        cutoff, = resolve_time_expression("截至 2025 年末", default)
        self.assertEqual((cutoff["start"], cutoff["end_exclusive"]), (None, "2026-01-01"))
        with patch.dict(self.catalog._data["metric_index"], {metric_id: card}):
            for as_of, periods in (
                (default, [{**cutoff, "as_of": None}]),
                (default, [cutoff]),
                (default, [{"time_mode": "range", "as_of": "2025-12-31"}]),
                ("2026-12-31", []),
            ):
                with self.subTest(as_of=as_of, periods=periods):
                    with self.assertRaisesRegex(DirectCompilationError, "历史时点需要转交工具循环"):
                        compile_direct_metric(_checklist(metric_id, time_conditions=periods), self.catalog, as_of=as_of)
            self.assertIn("SELECT", compile_direct_metric(_checklist(metric_id), self.catalog, as_of=default)["sql"])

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
        template = """WITH q(amount_value) AS (SELECT l.{} FROM dwd_loan_application l WHERE l.loan_status = 'disbursed')
                      SELECT SUM(amount_value) FROM q"""
        checklist = _checklist("loan_suc_amt")
        passed = self.verify(template.format("loan_amount"), checklist)
        self.assert_passed(passed)
        self.assertEqual(passed["used_tables"], ["dwd_loan_application"])
        self.assertEqual(passed["used_fields"], ["dwd_loan_application.loan_amount", "dwd_loan_application.loan_status"])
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
        checklist["metrics"][0]["match"] = "exact"
        self.assert_rule_failed("V4", self.verify(sql, checklist), "缺少标准指标")
        sql += " WHERE loan_status = 'disbursed'"
        self.assert_passed(self.verify(sql, checklist))
        checklist["filters"].append(_filter("dwd_loan_application.term_months", 12))
        self.assert_rule_failed("V4", self.verify(sql, checklist), "未包含在所选指标固定口径中")
        self.assert_passed(self.verify(sql + " AND term_months = 12", checklist))
        self.assert_rule_failed("V4", self.verify(sql + " AND term_months != 12", checklist))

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
        self.assert_rule_failed("V4", self.verify(sql, checklist))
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
        for changed in (self.gold["D23"].replace(" = 'disbursed'", " != 'disbursed'"),
                        self.gold["D23"].replace("l.credit_apply_id = c.credit_apply_id", "1 = 1")):
            checked = self.verify(changed, checklist)
            self.assert_passed(checked)
            self.assertIn("存在性条件", " ".join(checked["notes"]))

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
        sql = """WITH q AS (SELECT product_id AS detail, product_type AS category
                 FROM dwd_loan_application WHERE loan_status = 'disbursed')
                 SELECT {} AS dimension, COUNT(*) FROM q GROUP BY {}"""
        self.assert_passed(self.verify(sql.format("detail", "dimension"), checklist))
        self.assert_passed(self.verify(sql.format("detail", "1"), checklist))
        self.assert_rule_failed("V5", self.verify(sql.format("category", "1"), checklist), "product_type")
        self.assert_rule_failed("V5", self.verify("""WITH q AS (
            SELECT product_id, COUNT(*) AS total FROM dwd_loan_application WHERE loan_status = 'disbursed' GROUP BY 1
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
        self.assert_rule_failed("V7", result, "脏码值")
        self.assertIn("派生计算列", " ".join(result["notes"]))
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


def _synthetic_catalog(root):
    path = root / "synthetic.db"
    with closing(sqlite3.connect(path)) as database, database:
        database.executescript("""
            CREATE TABLE observations (id INTEGER, axis TEXT, opened_on TEXT, closed_on TEXT, score REAL);
            CREATE TABLE readings (id INTEGER, axis TEXT, taken_on TEXT, posted_on TEXT, score REAL);
            INSERT INTO observations VALUES (1, 'A', '2025-01-02', '2025-02-02', 4);
            INSERT INTO readings VALUES (1, 'B', '2025-01-03', '2025-02-03', 6);
        """)
    tables = {
        "observations": {
            "name": "观测记录",
            "description": "保留原始记录，用于追踪实验过程。",
            "aliases": ["观测档案"],
            "fields": {
                "id": {},
                "axis": {"business_name": "方向", "semantic_role": "dimension"},
                "opened_on": {"name": "开启日", "business_name": "开启日期", "description": "登记开启的日期",
                              "time_grain": "day", "semantic_role": "time", "clarify_on_ambiguity": True},
                "closed_on": {"business_name": "结束日期", "time_grain": "day",
                              "semantic_role": "time", "clarify_on_ambiguity": True},
                "score": {"business_name": "测量值", "semantic_role": "measure"},
            },
        },
        "readings": {
            "name": "采样记录", "default_time_field": "taken_on",
            "fields": {
                "id": {},
                "axis": {"business_name": "观测方向", "semantic_role": "dimension"},
                "taken_on": {"business_name": "采集日期", "time_grain": "day", "semantic_role": "time"},
                "posted_on": {"business_name": "发布日期", "time_grain": "day", "semantic_role": "time"},
                "score": {"business_name": "采样值", "semantic_role": "measure"},
            },
        },
    }
    metrics = [
        {"metric_id": "observation_total", "name": "观测总数", "aliases": ["观测项的数量"],
         "ambiguous_triggers": ["记录事件的规模"], "conflict_group": "observation_grain",
         "source_table": "observations", "primary_tables": ["observations"], "default_time_field": "observations.opened_on",
         "metric_type": "atomic", "aggregation": "COUNT", "measure_expr": "*"},
        {"metric_id": "axis_total", "name": "方向去重数", "aliases": ["方向去重的数量"],
         "conflict_group": "observation_grain",
         "source_table": "observations", "primary_tables": ["observations"], "default_time_field": "observations.closed_on",
         "metric_type": "atomic", "aggregation": "COUNT_DISTINCT", "measure_expr": "axis"},
        {"metric_id": "reading_total", "name": "采样总数", "aliases": [], "source_table": "readings",
         "primary_tables": ["readings"], "default_time_field": "readings.posted_on",
         "metric_type": "atomic", "aggregation": "COUNT", "measure_expr": "*"},
    ]
    documents = {
        "entities": {"scopes": {"all": list(tables)}, "tables": tables},
        "relations": {"relations": [
            {"relation_id": "reading_lineage", "from_table": "observations", "to_table": "readings",
             "cardinality": "DWS", "relation_kind": "dws_aggregation", "join_columns": []},
        ]},
        "metrics": {"metrics": metrics, "conflict_groups": {"observation_grain": {"triggers": ["观测规模"]}}},
        "enums_and_cleaning": {"enums": {}, "cleaning_rules": []},
        "policies_and_rules": {"default_as_of": DEFAULT_AS_OF, "guardrail_rules": {"security_rules": [
            {"id": "future_request", "kind": "forecast", "semantic_action": "future_request"},
        ]}},
    }
    for name, data in documents.items():
        (root / (name + ".json")).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (root / "handbook.md").write_text("", encoding="utf-8")
    catalog = CatalogStore(root)
    catalog.db_connector = SQLiteConnector(path)
    return catalog


class Stage3VerifierTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.catalog = _synthetic_catalog(Path(temporary.name))

    def verify(self, sql, checklist, **options):
        return verify_before_delivery(checklist, sql, None, self.catalog, self.catalog.db_connector, **options)

    def test_v7_accepts_large_enum_maps_and_requires_the_full_cleaning_chain(self):
        field = "observations.axis"
        target = {"table": "observations", "field": "axis"}
        mapping = {"mode": "enum_case_map", "targets": [target],
                   "value_map": {f"variant {index}": "A" for index in range(12)}, "fallback": "B"}
        expression = {"mode": "expression", "targets": [target], "expression": "TRIM(col)"}
        checklist = _checklist("observation_total", filters=[_filter(field, "A")], group_by=[_group(field)])
        index = self.catalog._data["cleaning_index"]
        with patch.dict(index, {("observations", "axis"): [mapping]}):
            mapped_sql = compile_direct_metric(checklist, self.catalog)["sql"]
            result = self.verify(mapped_sql, checklist)
            self.assertTrue(result["passed"], result["issues"])
        with patch.dict(index, {("observations", "axis"): [expression]}):
            trimmed_sql = compile_direct_metric(checklist, self.catalog)["sql"]
        with patch.dict(index, {("observations", "axis"): [expression, mapping]}):
            sql = compile_direct_metric(checklist, self.catalog)["sql"]
            self.assertEqual(self.catalog.db_connector.execute_readonly(sql)["rows"], [["A", 1]])
            result = self.verify(sql, checklist)
            self.assertTrue(result["passed"], result["issues"])
            for incomplete in (mapped_sql, trimmed_sql):
                with self.subTest(sql=incomplete[:80]):
                    result = self.verify(incomplete, checklist)
                    issues = [issue["message_for_model"] for issue in result["issues"] if issue["rule_id"] == "V7"]
                    self.assertTrue(any("再筛选" in issue for issue in issues), issues)
                    self.assertTrue(any("再分组" in issue for issue in issues), issues)

    def test_v7_large_canonical_enum_map_bypasses_sampling_for_single_and_chained_rules(self):
        ref = ("observations", "axis")
        field = ".".join(ref)
        target = {"table": ref[0], "field": ref[1]}
        mapping = {"mode": "enum_case_map", "targets": [target],
                   "value_map": {f"variant {index}": "A" for index in range(128)}, "fallback": "B"}
        expression = {"mode": "expression", "targets": [target], "expression": "TRIM(col)"}
        checklist = _checklist("observation_total", filters=[_filter(field, "A")], group_by=[_group(field)])
        for rules in ([mapping], [expression, mapping]):
            with self.subTest(rule_count=len(rules)), patch.dict(self.catalog._data["cleaning_index"], {ref: rules}):
                sql = compile_direct_metric(checklist, self.catalog)["sql"]
                with patch("verifier._equivalent_cleaning", side_effect=AssertionError("规范表达式无需采样")):
                    result = self.verify(sql, checklist)
                self.assertTrue(result["passed"], result["issues"])

    def test_projected_aggregate_matches_natural_entity_from_group_key_metadata(self):
        data = self.catalog._data
        observations, readings = (data["tables"][table] for table in ("observations", "readings"))
        relation = {
            "from_table": "readings", "to_table": "observations", "relation_kind": "foreign_key_1n",
            "cardinality": "N:1", "join_columns": [{"from_column": "id", "to_column": "id"}],
        }
        query = ("WITH sizes AS (SELECT id, COUNT(*) AS n FROM readings GROUP BY {key}) "
                 "SELECT COUNT(*) FILTER (WHERE n >= 2) FROM sizes")
        with patch.dict(data["relations"], {"relations": [relation]}), patch.dict(
            data["policies"], {"synonym_groups": [["索引对象", "观测档案"]]},
        ), patch.dict(observations, {"primary_key": ["id"]}), patch.dict(
            readings["fields"]["id"], {"business_name": "追踪编号", "aliases": ["登记主键"]},
        ):
            for entity in ("readings.id", "id", "追踪编号", "登记主键", "观测记录", "观测档案", "索引对象"):
                with self.subTest(entity=entity):
                    checklist = {"metrics": [{"raw_text": "记录数"}], "aggregate_conditions": [
                        {"entity_key": entity, "agg_expr": "COUNT(*) >= 2"},
                    ]}
                    result = self.verify(query.format(key="id"), checklist)
                    self.assertTrue(result["passed"], result["issues"])
            for entity, key in (("观测档案", "axis"), ("观测档案", "ABS(id)"),
                                ("未知对象", "id"), ("observations.id", "id")):
                with self.subTest(entity=entity, key=key):
                    checklist["aggregate_conditions"][0]["entity_key"] = entity
                    result = self.verify(query.format(key=key), checklist)
                    self.assertIn("V7", {issue["rule_id"] for issue in result["issues"]}, result)

    def test_current_stock_snapshot_without_calendar_bounds(self):
        metric = "observation_total"
        card = dict(self.catalog.get_metric(metric), as_of_mode="point_in_time")
        sql = "SELECT COUNT(*) FROM observations"
        current = {"time_mode": "up_to_as_of", "as_of": DEFAULT_AS_OF}
        raw = {"time_mode": "range", "raw_text": f"截至 {DEFAULT_AS_OF}"}
        with patch.dict(self.catalog._data["metric_index"], {metric: card}):
            for condition in (current, raw, {"raw_text": "截至当前观测日"}, {"time_mode": "as_of_snapshot"}):
                with self.subTest(condition=condition):
                    result = self.verify(sql, _checklist(metric, time_conditions=[condition]))
                    self.assertTrue(result["passed"], result["issues"])
            for condition in ({**current, "as_of": "2025-01-01"},
                              {**current, "raw_text": "2025年初截至目前"},
                              {**raw, "raw_text": "最近一个月截至目前"},
                              {**raw, "raw_text": "2025年初截至目前"}):
                result = self.verify(sql, _checklist(metric, time_conditions=[condition]))
                self.assertIn("V3", {issue["rule_id"] for issue in result["issues"]})
        for condition in (current, raw):
            result = self.verify(sql, _checklist(metric, time_conditions=[condition]))
            self.assertIn("V3", {issue["rule_id"] for issue in result["issues"]})

    def test_point_in_time_without_snapshot_defers_historical_cutoffs(self):
        metric = "observation_total"
        card = dict(self.catalog.get_metric(metric), as_of_mode="point_in_time")
        with patch.dict(self.catalog._data["metric_index"], {metric: card}):
            for condition in (
                {"time_mode": "as_of_snapshot", "as_of": "2025-12-31"},
                {"time_mode": "up_to_as_of", "as_of": "2025-12-31"},
                {"time_mode": "up_to_as_of", "as_of": "2025-12-31", "start": "2025-01-01"},
                {"time_mode": "up_to_as_of", "as_of": "2025-12-31", "end_exclusive": "2027-01-16"},
                {"time_mode": "up_to_as_of", "end_exclusive": "2026-01-01"},
                {"time_mode": "range", "end_exclusive": DEFAULT_AS_OF},
                {"time_mode": "up_to_as_of", "raw_text": "截至 2025 年末"},
            ):
                with self.subTest(condition=condition), self.assertRaisesRegex(
                    DirectCompilationError, "历史时点需要转交工具循环",
                ):
                    compile_direct_metric(_checklist(metric, time_conditions=[condition]), self.catalog)
            current = {"time_mode": "up_to_as_of", "as_of": DEFAULT_AS_OF}
            compiled = compile_direct_metric(_checklist(metric, time_conditions=[current]), self.catalog)
            self.assertNotIn("WHERE", compiled["sql"])
            checklist = _checklist(metric, time_conditions=[current])
            result = self.verify(compiled["sql"], checklist, path_type="direct_metric")
            self.assertTrue(result["passed"], result["issues"])

    def test_ratio_only_counts_predicates_from_its_numerator(self):
        checklist = _checklist("observation_total", filters=[_filter("observations.axis", "A")])
        numerator = "SELECT COUNT(*) FROM observations WHERE axis = 'A'"
        denominator = "SELECT COUNT(*) FROM observations"
        cte = ("WITH n AS (SELECT COUNT(*) AS val FROM observations WHERE axis = 'A'), "
               "d AS (SELECT COUNT(*) AS val FROM observations) SELECT n.val * 1.0 / d.val FROM n CROSS JOIN d")
        for sql in (f"SELECT 1.0 * ({numerator}) / NULLIF(({denominator}), 0)", cte):
            result = self.verify(sql, checklist)
            self.assertTrue(result["passed"], result["issues"])
            wrong = self.verify(sql.replace("'A'", "'B'"), checklist)
            self.assertIn("V4", {issue["rule_id"] for issue in wrong["issues"]})
        for sql in (f"SELECT 1.0 * ({denominator}) / ({numerator})", cte.replace("n.val * 1.0 / d.val",
                                                                                "d.val * 1.0 / n.val"),
                    f"SELECT 1.0 * ({denominator}) / ({denominator}), ({numerator})",
                    f"SELECT 1.0 * ({numerator}) / ({denominator} WHERE axis = 'B')"):
            result = self.verify(sql, checklist)
            self.assertIn("V4", {issue["rule_id"] for issue in result["issues"]}, result)

    def test_ratio_tracks_cast_of_qualified_cte_numerator(self):
        enums = {"observations.score": {"1": {"label": "是"}, "0": {"label": "否"}}}
        registered = patch.dict(self.catalog._data["values"]["enums"], enums)
        registered.start()
        self.addCleanup(registered.stop)
        checklist = _checklist("observation_total", filters=[_filter("observations.score", "是")])
        template = ("WITH base AS (SELECT COUNT(*) AS d, SUM(CASE WHEN score = 1 THEN 1 ELSE 0 END) AS n "
                    "FROM observations), filtered AS (SELECT COUNT(*) AS n FROM observations {where}) "
                    "SELECT {operand} / b.d FROM base b {join}")
        for operand in ("CAST(f.n AS REAL)", "(CAST(f.n AS REAL) * 1.0)", "1.0 * CAST((f.n) AS REAL)"):
            for join in ("CROSS JOIN filtered f", "INNER JOIN filtered f ON 1 = 1"):
                with self.subTest(operand=operand, join=join):
                    result = self.verify(template.format(operand=operand, join=join, where="WHERE score = 1"),
                                         checklist)
                    self.assertNotIn("V4", {issue["rule_id"] for issue in result["issues"]}, result)
                    if join.startswith("CROSS"):
                        self.assertTrue(result["passed"], result["issues"])
                    for where in ("", "WHERE score = 0"):
                        result = self.verify(template.format(operand=operand, join=join, where=where), checklist)
                        self.assertIn("V4", {issue["rule_id"] for issue in result["issues"]}, result)
        sql = template.format(operand="CAST(f.n AS REAL)", join="CROSS JOIN filtered f", where="WHERE score = 1")
        for value in ("1", 1, 1.0, True):
            numeric = _checklist("observation_total", filters=[_filter("observations.score", value)])
            result = self.verify(sql, numeric)
            self.assertTrue(result["passed"], result["issues"])

    def test_constant_cte_inner_join_enforces_the_exact_value_set(self):
        checklist = _checklist("observation_total", filters=[_filter("observations.axis", ["A", "B"], "in")])
        sql = ("WITH options AS (SELECT 'A' AS k UNION ALL SELECT 'B') "
               "SELECT COUNT(*) FROM observations o JOIN options c ON o.axis = c.k")
        for valid in (sql, sql.replace("o.axis = c.k", "c.k = o.axis"),
                      sql.replace("options AS (SELECT 'A' AS k UNION ALL SELECT 'B')",
                                  "options(k) AS (SELECT 'A' UNION SELECT 'B')")):
            result = self.verify(valid, checklist)
            self.assertTrue(result["passed"], result["issues"])
        for invalid in (sql.replace("'B'", "'C'"), sql.replace("JOIN", "LEFT JOIN"),
                        sql.replace("SELECT 'B'", "SELECT 'B' WHERE 0"),
                        sql.replace("o.axis = c.k", "o.axis = c.k OR o.id = 1"),
                        sql.replace("SELECT 'B'", "SELECT 'B' UNION ALL SELECT 'A'")):
            result = self.verify(invalid, checklist)
            self.assertIn("V4", {issue["rule_id"] for issue in result["issues"]}, result)
        enums = {"observations.axis": {"A": {"label": "纵向"}, "B": {"label": "横向"}}}
        with patch.dict(self.catalog._data["values"]["enums"], enums):
            result = self.verify(sql, {**checklist, "unmapped_terms": ["纵向", "横向"]})
            self.assertTrue(result["passed"], result["issues"])

    def test_correlated_exists_checks_registered_interval_and_child_filter(self):
        relation = {
            "relation_id": "reading_at_observation", "from_table": "observations", "to_table": "readings",
            "relation_kind": "temporal_scd2", "cardinality": "N:1",
            "fanout_note": "每个观测时点最多匹配一个版本",
            "from_column": "id", "to_column": "id",
            "join_columns": [{"from_column": "id", "to_column": "id"}], "time_field": "opened_on",
            "valid_interval": {"valid_from": "taken_on", "valid_to": "posted_on",
                               "from_inclusive": True, "to_inclusive": False},
        }
        child = {**_filter("readings.axis", ["A", "B"], "in"), "match": "exact"}
        exists = {"target_table": "readings", "raw_text": "当时的观测方向", "join_hint": "id",
                  "temporal_relation": "during_main", "filters": [child]}
        checklist = _checklist("observation_total", exists_conditions=[exists])
        start, end, selection = ("h.taken_on <= substr(o.opened_on, 1, 10)",
                                 "substr(o.opened_on, 1, 10) < h.posted_on", "h.axis IN ('A', 'B')")
        sql = ("SELECT COUNT(*) FROM observations o WHERE EXISTS "
               f"(SELECT 1 FROM readings h WHERE h.id = o.id AND {start} AND {end} AND {selection})")
        with patch.dict(self.catalog._data["relations"], {"relations": [relation]}):
            result = self.verify(sql, checklist)
            self.assertTrue(result["passed"], result["issues"])
            joined = ("SELECT COUNT(*) FROM observations o JOIN readings h ON h.id = o.id "
                      "AND h.taken_on <= date(o.opened_on) "
                      "AND (h.posted_on IS NULL OR h.posted_on > date(o.opened_on)) "
                      f"WHERE {selection}")
            joined_end = " AND (h.posted_on IS NULL OR h.posted_on > date(o.opened_on))"
            for valid in (joined, joined.replace(joined_end, " AND h.posted_on > date(o.opened_on)")):
                for spec in (exists, {**exists, "temporal_relation": None}):
                    result = self.verify(valid, _checklist("observation_total", exists_conditions=[spec]))
                    self.assertTrue(result["passed"], result["issues"])
            for invalid in (joined.replace(joined_end, ""),
                            joined.replace(" AND h.taken_on <= date(o.opened_on)", ""),
                            joined.replace("h.id = o.id", "h.id = h.id"),
                            joined.replace(f" WHERE {selection}", ""), joined.replace("'B'", "'C'"),
                            joined.replace("o.opened_on", "o.closed_on"),
                            joined.replace("JOIN readings", "LEFT JOIN readings")):
                for spec in (exists, {**exists, "temporal_relation": None}):
                    result = self.verify(invalid, _checklist("observation_total", exists_conditions=[spec]))
                    self.assertIn("V4", {issue["rule_id"] for issue in result["issues"]}, result)
            for point in ("开启日当天", "当天"):
                child_time = {"time_event": "readings.taken_on", "raw_text": point}
                matched = {**exists, "temporal_relation": None, "time_conditions": [child_time]}
                result = self.verify(sql, _checklist("observation_total", exists_conditions=[matched]))
                self.assertTrue(result["passed"], result["issues"])
            for child_time in ({"time_event": "readings.taken_on", "raw_text": "结束日期当天"},
                               {"time_event": "readings.taken_on", "raw_text": "2025年开启日当天"},
                               _time("readings.taken_on", "2025-01-01", "2025-02-01")):
                unmatched = {**exists, "time_conditions": [child_time]}
                result = self.verify(sql, _checklist("observation_total", exists_conditions=[unmatched]))
                self.assertIn("V4", {issue["rule_id"] for issue in result["issues"]})
            for invalid in (sql.replace(f" AND {start}", ""), sql.replace(f" AND {end}", ""),
                            sql.replace("h.id = o.id", "h.id = h.id"), sql.replace(f" AND {selection}", ""),
                            sql.replace("'B'", "'C'"), sql.replace(" < h.posted_on", " <= h.posted_on"),
                            sql.replace("o.opened_on", "o.closed_on"), "SELECT COUNT(*) FROM observations"):
                result = self.verify(invalid, checklist)
                self.assertIn("V4", {issue["rule_id"] for issue in result["issues"]}, result)

    def test_v0_and_v4_check_predicates_in_projected_conditional_aggregates(self):
        enums = {"observations.axis": {"a": {"label": "纵向", "aliases": ["竖直方向"]},
                                       "b": {"label": "横向"}}}
        condition = {"raw_text": "竖直方向", "field": "observations.axis", "operator": "=", "value": "纵向"}
        checklist = _checklist(None, filters=[condition], unmapped_terms=["竖直方向"])
        checklist["metrics"] = [{"raw_text": "观测占比"}]
        with patch.dict(self.catalog._data["values"]["enums"], enums):
            for aggregate in ("SUM(CASE WHEN axis = 'A' THEN 1 ELSE 0 END)",
                              "SUM(CASE WHEN axis = 'A' THEN 1 ELSE NULL END)",
                              "COUNT(CASE WHEN axis = 'A' THEN 1 END)",
                              "COUNT(*) FILTER (WHERE axis = 'A')"):
                with self.subTest(aggregate=aggregate):
                    sql = f"WITH counts AS (SELECT {aggregate} AS n, COUNT(*) AS d FROM observations)"
                    valid = self.verify(f"{sql} SELECT n * 1.0 / d FROM counts", checklist)
                    self.assertTrue(valid["passed"], valid["issues"])
                    wrong_value = sql.replace("'A'", "'B'")
                    for invalid in (f"{sql} SELECT d FROM counts", f"{wrong_value} SELECT n * 1.0 / d FROM counts"):
                        result = self.verify(invalid, checklist)
                        self.assertEqual({issue["rule_id"] for issue in result["issues"]}, {"V0", "V4"})
                    plain = self.verify(f"{sql} SELECT n FROM counts", checklist)
                    self.assertIn("V4", {issue["rule_id"] for issue in plain["issues"]})
            case = "CASE WHEN axis = 'A' THEN 1 ELSE 0 END"
            for numerator in (f"CAST(SUM({case}) AS REAL)", f"ROUND(SUM({case}), 2)",
                              f"COALESCE(SUM({case}), 0) * 1.0",
                              f"SUM(CAST(({case}) * 1.0 AS REAL))"):
                with self.subTest(numerator=numerator):
                    result = self.verify(f"SELECT {numerator} / COUNT(*) FROM observations", checklist)
                    self.assertTrue(result["passed"], result["issues"])
            for aggregate in ("SUM(CASE WHEN axis = 'A' THEN 1 ELSE 1 END)",
                              "SUM(CASE WHEN axis = 'A' THEN 0 ELSE 0 END)",
                              "COUNT(CASE WHEN axis = 'A' THEN 1 ELSE 0 END)",
                              "SUM(CASE WHEN axis = 'A' THEN 1 ELSE 0 END + 1)"):
                sql = f"SELECT {aggregate} * 1.0 / COUNT(*) FROM observations"
                result = self.verify(sql, checklist)
                self.assertEqual({issue["rule_id"] for issue in result["issues"]}, {"V0", "V4"})
            denominator = ("SELECT SUM(score) * 1.0 / COUNT(CASE WHEN axis = 'A' THEN 1 END) "
                           "FROM observations")
            result = self.verify(denominator, checklist)
            self.assertTrue(result["passed"], result["issues"])

    def test_v4_matches_equivalent_filters_on_the_actual_source(self):
        enums = {"observations.axis": {"a": {"label": "纵向", "aliases": ["竖直方向"]},
                                       "b": {"label": "横向"}},
                 "readings.axis": {"v": {"label": "纵向"}, "h": {"label": "横向"}}}
        with patch.dict(self.catalog._data["values"]["enums"], enums):
            for field, value, raw, predicate in (
                ("readings.axis", "v", "竖直方向", "axis = 'A'"),
                ("readings.axis", ["v", "h"], "纵向或横向", "axis IN ('A', 'B')"),
                (None, "纵向", "竖直方向", "axis = 'A'"),
                (None, 4, "测量值 4", "score = 4"),
                (None, None, "测量值 4", "score = 4"),
                (None, "A", "方向 A", "axis = 'A'"),
            ):
                with self.subTest(raw=raw, field=field, value=value):
                    op = "in" if isinstance(value, list) else "="
                    checklist = _checklist(None, filters=[{"raw_text": raw, "field": field, "operator": op, "value": value}])
                    checklist["metrics"] = [{"raw_text": "观测总数"}]
                    for sql in (f"SELECT COUNT(*) FROM observations WHERE {predicate}",
                                f"SELECT COUNT(*) FILTER (WHERE {predicate}) * 1.0 / COUNT(*) FROM observations"):
                        result = self.verify(sql, checklist)
                        self.assertTrue(result["passed"], result["issues"])
            for field, value, raw, question, predicate in (
                ("readings.axis", "v", "采样记录的纵向", "", "axis = 'A'"),
                ("readings.axis", "v", "纵向", "只看采样记录的纵向。", "axis = 'A'"),
                ("readings.axis", "v", "纵向", "", "axis = 'B'"),
                ("readings.axis", ["v", "h"], "纵向或横向", "", "axis = 'A'"),
                (None, 4, "测量值 4", "", "id = 4"),
                (None, 4, "测量值 4", "", "score = 6"),
                (None, 4, "测量值 4", "", "score >= 4"),
                (None, 4, "测量值 4", "", "score * 10 = 4"),
            ):
                with self.subTest(raw=raw, question=question, predicate=predicate):
                    op = "in" if isinstance(value, list) else "="
                    checklist = _checklist(None, filters=[{"raw_text": raw, "field": field, "operator": op, "value": value}])
                    checklist["metrics"] = [{"raw_text": "观测总数"}]
                    result = self.verify(f"SELECT COUNT(*) FROM observations WHERE {predicate}", checklist, question=question)
                    self.assertEqual({issue["rule_id"] for issue in result["issues"]}, {"V4"})

    def test_v4_recovers_classifications_mapped_to_identifier_columns(self):
        tables = self.catalog._data["tables"]
        enums = {"observations.axis": {"a": {"label": "纵向", "aliases": ["有效方向"]},
                                       "b": {"label": "横向", "aliases": ["有效方向"]},
                                       "c": {"label": "未知方向"}}}
        edge = {"relation_kind": "foreign_key", "from_table": "observations", "to_table": "readings",
                "join_columns": [{"from_column": "id", "to_column": "id"}]}
        relations = self.catalog._data["relations"]
        with patch.dict(self.catalog._data["values"]["enums"], enums):
            for metadata, changes in ((tables["observations"], {"primary_key": ["id"]}),
                                      (relations, {"relations": [*relations["relations"], edge]})):
                with patch.dict(metadata, changes):
                    for source in ("observations.id", "readings.score"):
                        checklist = _checklist(None, metrics=[{"raw_text": "观测统计"}],
                                               filters=[{"field": source, "raw_text": "有效方向",
                                                               "operator": "=", "value": "有效方向"}])
                        for sql in ("SELECT COUNT(*) FROM observations WHERE axis IN ('A', 'B')",
                                    "SELECT COUNT(CASE WHEN axis IN ('A', 'B') THEN 1 END) * 1.0 / COUNT(*) "
                                    "FROM observations"):
                            result = self.verify(sql, checklist)
                            self.assertTrue(result["passed"], result["issues"])
                            for wrong in (sql.replace("'A', 'B'", "'A'"), sql.replace("'B'", "'C'")):
                                result = self.verify(wrong, checklist)
                                self.assertIn("V4", {issue["rule_id"] for issue in result["issues"]})
                        explicit = self.verify("SELECT COUNT(*) FROM observations WHERE axis IN ('A', 'B')",
                                               checklist, question="只看采样记录的有效方向。")
                        self.assertIn("V4", {issue["rule_id"] for issue in explicit["issues"]})
            checklist = _checklist(None, metrics=[{"raw_text": "观测统计"}],
                                   filters=[{"field": "readings.score", "raw_text": "有效方向",
                                                   "operator": "=", "value": 7}])
            result = self.verify("SELECT COUNT(*) FROM observations WHERE axis IN ('A', 'B')", checklist)
            self.assertIn("V4", {issue["rule_id"] for issue in result["issues"]})

    def test_v0_and_v4_require_the_actual_literal_for_a_short_quantity_filter(self):
        field = self.catalog._data["tables"]["observations"]["fields"]["score"]
        checklist = _checklist(None, filters=[{"raw_text": "4 格", "field": None, "operator": "=", "value": "4"}],
                               unmapped_terms=["4 格"])
        checklist["metrics"] = [{"raw_text": "观测占比"}]
        with patch.dict(field, {"business_name": "格数", "unit": "格"}):
            for column, value, rules in (("score", 4, set()), ("score", 14, {"V0", "V4"}),
                                         ("id", 4, {"V0", "V4"})):
                sql = f"SELECT SUM(CASE WHEN {column} = {value} THEN 1 ELSE 0 END) * 1.0 / COUNT(*) FROM observations"
                result = self.verify(sql, checklist)
                self.assertEqual({issue["rule_id"] for issue in result["issues"]}, rules)

    def test_v6_only_allows_keyless_joins_between_scalar_aggregate_ctes(self):
        checklist = _checklist(None)
        checklist["metrics"] = [{"raw_text": "观测占比"}]
        for join in ("CROSS JOIN", ","):
            for aggregate in ("SUM(score)", "COUNT(*) FILTER (WHERE score > 0)"):
                sql = (f"WITH a AS (SELECT {aggregate} AS n FROM observations), "
                       "b AS (SELECT COUNT(*) AS d FROM readings) "
                       f"SELECT a.n * 1.0 / b.d FROM a {join} b")
                with self.subTest(join=join, aggregate=aggregate):
                    result = self.verify(sql, checklist)
                    self.assertTrue(result["passed"], result["issues"])
                    for unsafe in (sql.replace("FROM readings)", "FROM readings GROUP BY axis)"),
                                   sql.replace("COUNT(*) AS d", "COUNT(*) OVER () AS d"),
                                   sql.replace("COUNT(*) AS d", "(SELECT COUNT(*) FROM readings) AS d"),
                                   sql.replace("FROM readings)", "FROM readings UNION ALL SELECT 1)")):
                        result = self.verify(unsafe, checklist)
                        self.assertIn("V6", {issue["rule_id"] for issue in result["issues"]})

    def test_v0_uses_compound_group_names_and_foreign_key_entity_terms(self):
        table = self.catalog._data["tables"]["observations"]
        relation = {"relation_kind": "foreign_key", "from_table": "observations",
                    "join_columns": [{"from_column": "id", "to_column": "id"}], "to_table": "readings"}
        checklist = _checklist(None, checklist_incomplete_terms=["观测记录方向", "仪器档案", "实验过程"],
                               unmapped_terms=["汇报", "报告里", "看一下", "只做查询"])
        checklist["metrics"] = [{"raw_text": "观测总数"}]
        question = "汇报里先看一下仪器档案的实验过程，按观测记录方向拆开。"
        relations = self.catalog._data["relations"]
        with patch.dict(table["fields"]["id"], {"description": "关联仪器档案的标识"}), patch.dict(
            relations, {"relations": [*relations["relations"], relation]},
        ):
            grouped = self.verify("SELECT axis, COUNT(*) FROM observations GROUP BY axis", checklist, question=question)
            self.assertTrue(grouped["passed"], grouped["issues"])
            ungrouped = self.verify("SELECT COUNT(*) FROM observations WHERE axis = 'A'", checklist, question=question)
            self.assertTrue(ungrouped["passed"])
            self.assertEqual(ungrouped["advisory_hints"][0]["terms"], ["观测记录方向"])

    def test_v0_compounds_cover_table_and_column_fragments_and_linked_table_terms(self):
        tables = self.catalog._data["tables"]
        relation = {"relation_kind": "foreign_key", "from_table": "observations",
                    "join_columns": [{"from_column": "id", "to_column": "id"}], "to_table": "readings"}
        relations = self.catalog._data["relations"]
        checklist = _checklist(None, metrics=[{"raw_text": "观测总数"}],
                               unmapped_terms=["测向", "参照样本", "校准对象"])
        with patch.dict(relations, {"relations": [*relations["relations"], relation]}), patch.dict(
            tables["readings"], {"name": "参照样本", "description": "用于标记校准对象"},
        ):
            sql = "SELECT axis, COUNT(*) FROM observations GROUP BY axis"
            result = self.verify(sql, checklist, question="按测向统计参照样本中的校准对象。")
            self.assertTrue(result["passed"], result["issues"])
            result = self.verify("SELECT COUNT(*) FROM observations", checklist, question="按测向统计。")
            self.assertTrue(result["passed"])
            self.assertEqual(result["advisory_hints"][0]["terms"], ["测向"])

    def test_v0_recognizes_scope_aggregates_and_actual_table_terms(self):
        checklist = _checklist(None, checklist_incomplete_terms=["全库", "全国", "整体", "总体", "全部",
                                                               "观测记录", "观测档案", "实验过程"],
                               unmapped_terms=["多少笔", "多少人", "多少次", "多少条", "有多少",
                                               "平均", "人均", "每件", "每平方米"])
        checklist["metrics"] = [{"raw_text": "统计结果"}]
        for mean in ("AVG(score)", "SUM(score) / COUNT(*)"):
            with self.subTest(mean=mean):
                result = self.verify(f"SELECT COUNT(*), {mean} FROM observations", checklist)
                self.assertTrue(result["passed"], result["issues"])
        result = self.verify("SELECT SUM(score) FROM observations", checklist)
        self.assertTrue(result["passed"])
        self.assertEqual(result["advisory_hints"][0]["terms"],
                         ["多少笔", "多少人", "多少次", "多少条", "有多少", "平均", "人均", "每件", "每平方米"])
        result = self.verify("SELECT COUNT(*), AVG(score) FROM readings", checklist)
        self.assertIn("观测档案", result["advisory_hints"][0]["terms"])
        self.assertIn("实验过程", result["advisory_hints"][0]["terms"])
        quantifier = {**checklist, "checklist_incomplete_terms": [], "unmapped_terms": ["笔"]}
        count_sql = "SELECT COUNT(*) FROM observations"
        self.assertTrue(self.verify(count_sql, quantifier, question="观测有多少笔？")["passed"])
        self.assertEqual(self.verify(count_sql, quantifier, question="按笔分组。")["advisory_hints"][0]["terms"], ["笔"])

    def test_v0_mean_requires_a_projected_average_or_aggregate_divisor(self):
        checklist = _checklist(None, metrics=[{"raw_text": "测量值"}], unmapped_terms=["平均", "人均", "每件"])
        ctes = ("WITH totals AS (SELECT SUM(score) AS s FROM observations), "
                "counts AS (SELECT COUNT(*) AS n FROM readings) ")
        for sql in ("SELECT AVG(score) FROM observations",
                    "SELECT SUM(score) / NULLIF(COUNT(*), 0) FROM observations",
                    ctes + "SELECT s * 1.0 / n FROM totals CROSS JOIN counts"):
            result = self.verify(sql, checklist)
            self.assertTrue(result["passed"], result["issues"])
        for sql in ("SELECT SUM(score) / 2 FROM observations",
                    "SELECT SUM(score) / id FROM observations",
                    "WITH counts AS (SELECT COUNT(*) AS n FROM readings GROUP BY axis) "
                    "SELECT SUM(o.score) / c.n FROM observations o CROSS JOIN counts c",
                    "WITH totals AS (SELECT AVG(score) AS a, SUM(score) AS s FROM observations) "
                    "SELECT s / 2 FROM totals"):
            result = self.verify(sql, checklist)
            self.assertIn("V0", {issue["rule_id"] for issue in result["issues"]})

    def test_current_only_compiler_rejects_a_snapshot_earlier_than_the_request_observation_day(self):
        card = dict(self.catalog.get_metric("observation_total"), as_of_mode="current_only")
        condition = {"time_mode": "as_of_snapshot", "as_of": "2027-01-15"}
        checklist = _checklist("observation_total", time_conditions=[condition])
        with patch.dict(self.catalog._data["metric_index"], {"observation_total": card}):
            with self.assertRaisesRegex(DirectCompilationError, "历史时点需要转交工具循环"):
                compile_direct_metric(checklist, self.catalog, as_of="2027-01-16")
            self.assertIn("SELECT", compile_direct_metric(checklist, self.catalog, as_of="2027-01-15")["sql"])

    def test_v3_excludes_uncorrelated_exists_from_outer_time_evidence(self):
        start, end = "2025-01-01", "2025-02-01"
        checklist = _checklist("observation_total", time_conditions=[_time("observations.opened_on", start, end)])
        window = f"opened_on >= '{start}' AND opened_on < '{end}'"
        outer = "SELECT COUNT(*) FROM observations o WHERE "
        for exists in (
            f"EXISTS (SELECT 1 FROM observations i WHERE {window})",
            f"EXISTS (SELECT 1 FROM observations o WHERE {window} AND o.id = o.id)",
            "EXISTS (SELECT 1 FROM dated)",
        ):
            sql = f"WITH dated AS (SELECT id FROM observations WHERE {window}) " + outer + exists
            result = self.verify(sql, checklist)
            self.assertIn("V3", {issue["rule_id"] for issue in result["issues"]}, result)
        correlated = outer + f"EXISTS (SELECT 1 FROM observations i WHERE i.id = o.id AND {window})"
        result = self.verify(correlated, checklist)
        self.assertNotIn("V3", {issue["rule_id"] for issue in result["issues"]}, result)

    def test_v3_allows_aligned_windows_only_for_independent_ratio_ctes_or_declared_events(self):
        main = patch.dict(self.catalog._data["tables"]["observations"], {"default_time_field": "opened_on"})
        main.start()
        self.addCleanup(main.stop)
        start, end = "2025-01-01", "2025-02-01"
        checklist = _checklist(None, time_conditions=[_time("observations.opened_on", start, end)])
        checklist["metrics"] = [{"raw_text": "观测占比"}]
        primary = f"opened_on >= '{start}' AND opened_on < '{end}'"
        secondary = f"taken_on >= '{start}' AND taken_on < '{end}'"
        sql = (f"WITH a AS (SELECT COUNT(*) AS n FROM observations WHERE {primary}), "
               "b AS (SELECT COUNT(*) AS d FROM readings WHERE {window}) "
               "SELECT n * 1.0 / d FROM a CROSS JOIN b")
        result = self.verify(sql.format(window=secondary), checklist)
        self.assertTrue(result["passed"], result["issues"])
        for window in (
            secondary.replace("taken_on", "posted_on"),
            f"taken_on >= '{start}' AND taken_on <= '{end}'",
            f"taken_on >= '{start}' AND taken_on < '2025-03-01'",
            f"taken_on >= '{start}' OR taken_on < '{end}'",
            f"taken_on >= '{start}' AND taken_on < '{end}' AND taken_on > '2025-01-15'",
            f"taken_on >= '{start}'",
        ):
            with self.subTest(window=window):
                result = self.verify(sql.format(window=window), checklist)
                self.assertTrue(any(issue["rule_id"] == "V3" for issue in result["issues"]), result)
        same_table = sql.replace("FROM readings", "FROM observations")
        result = self.verify(same_table.format(window=f"closed_on >= '{start}' AND closed_on < '{end}'"), checklist)
        self.assertTrue(any(issue["rule_id"] == "V3" for issue in result["issues"]), result)
        join = (f"SELECT COUNT(*) FROM observations o JOIN readings r ON o.id = r.id "
                f"WHERE {primary} AND {secondary}")
        relation = {"relation_kind": "foreign_key", "from_table": "observations", "to_table": "readings",
                    "cardinality": "N:1", "fanout_note": "反向关联可能放大记录",
                    "from_column": "id", "to_column": "id",
                    "join_columns": [{"from_column": "id", "to_column": "id"}]}
        relations = self.catalog._data["relations"]
        with patch.dict(relations, {"relations": [*relations["relations"], relation]}):
            for invalid in (join, sql.format(window=secondary)):
                result = self.verify(invalid, checklist)
                self.assertIn("V3", {issue["rule_id"] for issue in result["issues"]})
            declared = {**checklist, "time_conditions": [*checklist["time_conditions"],
                                                         _time("readings.taken_on", start, end)]}
            result = self.verify(join, declared)
            self.assertNotIn("V3", {issue["rule_id"] for issue in result["issues"]})
            card = dict(self.catalog.get_metric("observation_total"), default_time_field="readings.taken_on")
            with patch.dict(self.catalog._data["metric_index"], {"observation_total": card}):
                result = self.verify(join, {**checklist, "metrics": [{"metric_id": "observation_total"}]})
                self.assertNotIn("V3", {issue["rule_id"] for issue in result["issues"]})


if __name__ == "__main__":
    unittest.main()
