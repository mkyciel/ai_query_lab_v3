"""验证阶段二至三第一批归因与交付核对契约。"""

import json
import unittest
from datetime import date, timedelta
from time import monotonic
from unittest.mock import Mock

from attribution_engine import (
    FUNNEL_TABLE_ID,
    PARTIAL_EVIDENCE_BADGE,
    build_decomposition_tree,
    compute_funnel_conversion_table,
    funnel_stage_ids,
    render_and_verify_attribution_report,
)
from catalog.store import CatalogStore
from db_connector import SQLiteConnector
from engine.attribution_loop import run_attribution_loop
from engine.direct_compiler import compile_direct_metric
from presenter import present_result
from project_paths import DEFAULT_AS_OF
from verified_qa_store import VerifiedQAStore
from verifier import verify_before_delivery


def _report(source="total", column="target_value", op="value", text="{{ref:change}}。"):
    return {
        "summary_template": text,
        "key_findings": [{"title": "两期比较", "conclusion": text}],
        "limitations": "仅描述当前数据，无法证实外部原因。",
        "citations": [{"ref_id": "change", "source_id": source,
                       "row_key": "总体", "column": column, "op": op}],
    }


def _model_call(name, arguments, identifier):
    return {"tool_calls": [{
        "id": identifier, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }], "usage": {"prompt_tokens": 500, "completion_tokens": 50, "total_tokens": 550}}


class AttributionAndVerifierBatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.connector = SQLiteConnector()
        cls.catalog = CatalogStore(db_connector=cls.connector)

    def _verify(self, metric, sql, **checklist):
        return verify_before_delivery({"metrics": [{"id": "m1", "metric_id": metric, "match": "exact"}], **checklist},
                                      sql, None, self.catalog, self.connector)

    def _assert_passed(self, metric, sql, **checklist):
        result = self._verify(metric, sql, **checklist)
        self.assertTrue(result["passed"], result["issues"])

    def _assert_fixed_condition_missing(self, metric, sql, condition):
        result = self._verify(metric, sql)
        self.assertFalse(result["passed"], result)
        self.assertTrue(any(issue["rule_id"] == "V4" and "固定口径条件" in issue["message_for_user"]
                            and condition in issue["message_for_user"] for issue in result["issues"]), result)

    def _metric_sql(self, metric):
        return self.catalog.get_metric(metric)["compiled_sql"].replace(":as_of", f"'{DEFAULT_AS_OF}'")

    def _table(self, metric, baseline, target):
        card = self.catalog.get_metric(metric)
        return {
            "ok": True, "metric_id": metric, "metric_name": card["name"], "unit": card["unit"],
            "sql": card["compiled_sql"], "rows": [],
            "total": {"row_key": "总体", "row_type": "total", "baseline_value": baseline,
                      "target_value": target, "delta": target - baseline},
        }

    def test_transition_supplies_labels_and_rejects_period_value_as_change(self):
        tables = {"total": self._table("user_reg_cnt", 120, 96)}
        checked = render_and_verify_attribution_report(_report(op="transition"), tables, {}, self.catalog)
        self.assertTrue(checked["ok"], checked["issues"])
        self.assertEqual(checked["report"]["summary"], "注册用户数 基期 120 → 期末 96（变化 -24，变化率 -20%）。")
        for column in ("target_value", "baseline_value"):
            for prefix in ("变化量为：", "减少了约 ", "增加 ", "降幅约 "):
                with self.subTest(column=column, prefix=prefix):
                    checked = render_and_verify_attribution_report(
                        _report(column=column, text=prefix + "{{ref:change}}。"), tables, {}, self.catalog,
                    )
                    self.assertFalse(checked["ok"])
                    self.assertIn("不能作为变化量", checked["instructions"][0])
        checked = render_and_verify_attribution_report(
            _report(text="由基期水平降至 {{ref:change}}。"), tables, {}, self.catalog,
        )
        self.assertTrue(checked["ok"], checked["issues"])

    def test_funnel_rates_effect_order_and_report_consistency(self):
        tree = build_decomposition_tree(self.catalog, "credit_suc_order_rate")
        stages = funnel_stage_ids(self.catalog, tree)
        self.assertEqual(stages, ("credit_apply_order_cnt", "credit_audit_order_cnt", "credit_suc_order_cnt"))
        tables = {stage: self._table(stage, before, after)
                  for stage, before, after in zip(stages, (100, 80, 60), (100, 75, 30))}
        table = compute_funnel_conversion_table(stages, tables)
        top, secondary = table["top_drag_stage"], table["secondary_drag_stage"]
        self.assertEqual(top["to_metric_id"], "credit_suc_order_cnt")
        self.assertEqual(secondary["to_metric_id"], "credit_audit_order_cnt")
        self.assertAlmostEqual(top["baseline_value"], 0.75)
        self.assertAlmostEqual(top["target_value"], 0.4)
        self.assertAlmostEqual(top["delta_pp"], -35)
        self.assertAlmostEqual(sum(row["rate_effect"] for row in table["rows"]) * 100, table["overall_delta_pp"])
        self.assertAlmostEqual(sum(row["contribution_share"] for row in table["rows"]), 1)
        draft = _report(FUNNEL_TABLE_ID, "target_value", "transition", "最大拖累环节为 {{ref:change}}。")
        draft["citations"][0]["row_key"] = top["row_key"]
        draft["top_drag_stage"] = top["row_key"]
        checked = render_and_verify_attribution_report(draft, tables, {}, self.catalog, funnel_conversion_table=table)
        self.assertTrue(checked["ok"], checked["issues"])
        self.assertIn("35 个百分点", checked["report"]["summary"])
        for wrong in (
            {**draft, "top_drag_stage": secondary["row_key"]},
            {**draft, "summary_template": f"主要拖累来自{secondary['stage_label']}，{{{{ref:change}}}}。"},
            {**draft, "citations": [{**draft["citations"][0], "row_key": secondary["row_key"]}]},
        ):
            checked = render_and_verify_attribution_report(wrong, tables, {}, self.catalog, funnel_conversion_table=table)
            self.assertFalse(checked["ok"])
            self.assertIn(top["stage_label"], checked["instructions"][0])

    def test_dry_run_evidence_downgrades_both_reference_paths(self):
        sql = "SELECT COUNT(*) AS seen FROM dwd_user_info"
        calls = {"dry": {"tool_name": "dry_run_sql", "sql": sql,
                         "result": {"ok": True, "columns": ["seen"], "rows": [[1]]}}}
        tables = {"total": self._table("user_reg_cnt", 120, 96)}
        trial_ref = _report("dry", "seen")
        trial_ref["citations"][0]["row_key"] = "0"
        for draft in (trial_ref, {**_report(), "evidence_call_ids": ["dry"]}):
            checked = render_and_verify_attribution_report(draft, tables, calls, self.catalog)
            self.assertTrue(checked["ok"], checked["issues"])
            self.assertEqual(checked["report"]["unverified_evidence_ids"], ["dry"])
            self.assertEqual(checked["report"]["verification_badge"], PARTIAL_EVIDENCE_BADGE)
        checked = render_and_verify_attribution_report(_report(), tables, calls, self.catalog)
        self.assertEqual(checked["report"]["verification_badge"], "已核实")

    def test_attribution_loop_presents_dry_run_as_answered_and_disables_archive(self):
        checklist = {"metrics": [{"id": "m1", "metric_id": "user_reg_cnt", "match": "exact"}]}
        draft = {**_report("vt_funnel", op="transition"), "evidence_call_ids": ["call_1"]}
        caller = Mock(side_effect=[
            _model_call("dry_run_sql", {"sql": "SELECT COUNT(*) AS seen FROM dwd_user_info"}, "trial"),
            _model_call("submit_attribution_report", draft, "report"),
        ])
        state = run_attribution_loop("2026年10月注册用户数为什么下降？", checklist, self.catalog, self.connector,
                                     as_of=DEFAULT_AS_OF, context=None, config=None, caller=caller,
                                     thinking_mode="disabled", deadline=monotonic() + 40, recorder=Mock())
        result = present_result({**state, "checklist": checklist, "route": "attribution_loop"}, self.catalog)
        self.assertEqual(result["status"], "answered", result)
        self.assertEqual(result["verification_badge"], PARTIAL_EVIDENCE_BADGE)
        self.assertEqual(result["verification"]["status"], "partial_evidence")
        self.assertIn(PARTIAL_EVIDENCE_BADGE, result["answer_text"])
        self.assertTrue(result["verified_qa_cache_disabled"])
        review_data = {**result, "verified_qa_cache_disabled": False}
        with self.assertRaisesRegex(ValueError, "仅已核实"):
            VerifiedQAStore().review_trace("trial-report", review_data, "approved", self.catalog)

    def test_filter_operator_variants_and_invalid_nested_values(self):
        metric = "loan_apply_order_cnt"
        conditions = (
            ("IN", [6, 12], "term_months IN (6, 12)"),
            ("=", [12, 6], "term_months IN (6, 12)"),
            (" NOT IN ", [6, 12], "term_months NOT IN (6, 12)"),
            ("!=", (12, 6), "term_months NOT IN (6, 12)"),
            ("<>", 6, "term_months != 6"),
            ("BETWEEN", [6, 12], "term_months BETWEEN 6 AND 12"),
            ("IS NULL", None, "term_months IS NULL"),
            ("IS NOT NULL", None, "term_months IS NOT NULL"),
        )
        for operator, value, predicate in conditions:
            with self.subTest(operator=operator, value=value):
                self._assert_passed(metric, f"SELECT COUNT(*) FROM dwd_loan_application WHERE {predicate}",
                                    filters=[{"field": "dwd_loan_application.term_months", "operator": operator,
                                              "value": value}])
        for operator, value in (("IN", [[6], 12]), ("=", [6, {"value": 12}]), ("=", {"value": 6}),
                                ("!=", (6, [12])), ("IN", "6,12")):
            with self.subTest(operator=operator, value=value):
                result = self._verify(metric, "SELECT COUNT(*) FROM dwd_loan_application WHERE term_months IN (6, 12)",
                                      filters=[{"field": "dwd_loan_application.term_months", "operator": operator,
                                                "value": value}])
                self.assertFalse(result["passed"])
                self.assertIn("取值格式有误", result["retry_prompt"])

    def test_catalog_rules_reject_three_review_counterexamples(self):
        for metric, deletion, predicate in (
            ("coll_entry_order_rate", f" AND p.due_date < date('{DEFAULT_AS_OF}', '-30 days')", "p.due_date < DATE"),
            ("risk_ever_overdue_order_rate", f" WHERE first_due < '{DEFAULT_AS_OF}'", "first_due < "),
            ("rev_coupon_subsidy_rate", " WHERE (coupon_status = 'redeemed')", "coupon_status = 'redeemed'"),
        ):
            with self.subTest(metric=metric):
                sql = self._metric_sql(metric)
                self._assert_passed(metric, sql)
                self.assertIn(deletion, sql)
                self._assert_fixed_condition_missing(metric, sql.replace(deletion, ""), predicate)

    def test_catalog_date_boundaries_and_row_scope(self):
        metric = "coll_entry_order_rate"
        sql = self._metric_sql(metric)
        boundary = date.fromisoformat(DEFAULT_AS_OF) - timedelta(days=31)
        equivalent = sql.replace(f" AND p.due_date < date('{DEFAULT_AS_OF}', '-30 days')", "").replace(
            "p.loan_apply_id\nLEFT JOIN", f"p.loan_apply_id AND DATE(p.due_date) <= '{boundary}'\nLEFT JOIN",
        )
        self._assert_passed(metric, equivalent)
        self.assertEqual(self.connector.execute_readonly(sql)["rows"], self.connector.execute_readonly(equivalent)["rows"])
        wrong = sql.replace(f" AND p.due_date < date('{DEFAULT_AS_OF}', '-30 days')", "").replace(
            "e.loan_apply_id\nWHERE", f"e.loan_apply_id AND p.due_date <= '{boundary}'\nWHERE",
        )
        self._assert_fixed_condition_missing(metric, wrong, "p.due_date")
        historical = self._metric_sql("risk_ever_overdue_order_rate")
        equivalent = historical.replace(f" WHERE first_due < '{DEFAULT_AS_OF}'", "").replace(
            "GROUP BY l.loan_apply_id", f"GROUP BY l.loan_apply_id HAVING MIN(p.due_date) < '{DEFAULT_AS_OF}'",
        )
        self._assert_passed("risk_ever_overdue_order_rate", equivalent)

    def test_catalog_ratio_checks_numerator_and_denominator_condition_scopes(self):
        metric = "rev_coupon_subsidy_rate"
        sql = self._metric_sql(metric)
        numerator = "SUM(actual_subsidy_amt)"
        fixed = " WHERE (coupon_status = 'redeemed')"
        for measure in (
            "SUM(actual_subsidy_amt) FILTER (WHERE coupon_status IN ('redeemed'))",
            "SUM(CASE WHEN coupon_status = 'redeemed' THEN actual_subsidy_amt ELSE 0 END)",
        ):
            with self.subTest(measure=measure):
                rewritten = sql.replace(numerator, measure).replace(fixed, "")
                self._assert_passed(metric, rewritten)
                self.assertEqual(self.connector.execute_readonly(sql)["rows"],
                                 self.connector.execute_readonly(rewritten)["rows"])
        self._assert_fixed_condition_missing(metric, sql.replace(" WHERE (loan_status = 'disbursed')", ""), "loan_status")
        decoy = sql.replace(fixed, "").replace(
            "SELECT 1.0 *", "SELECT (SELECT SUM(actual_subsidy_amt) FROM dwd_mkt_coupon_grant "
            "WHERE coupon_status = 'redeemed') AS extra, 1.0 *",
        )
        self._assert_fixed_condition_missing(metric, decoy, "coupon_status")

    def test_snapshot_enforces_registered_maturity(self):
        metric = "risk_fpd7_order_rate"
        sql = self._metric_sql(metric)
        self._assert_passed(metric, sql)
        self._assert_fixed_condition_missing(
            metric, sql.replace(f" AND p.due_date < date('{DEFAULT_AS_OF}', '-7 days')", ""), "p.due_date",
        )
        historical = {"time_conditions": [{"time_mode": "as_of_snapshot", "as_of": "2026-10-15"}]}
        compiled = compile_direct_metric({"metrics": [{"metric_id": metric}], **historical},
                                         self.catalog, as_of=DEFAULT_AS_OF)["sql"]
        self._assert_passed(metric, compiled, **historical)

    def test_catalog_custom_conditions_in_correlated_numerator(self):
        metric = "credit_to_loan_order_rate"
        sql = self._metric_sql(metric)
        self._assert_passed(metric, sql)
        self._assert_fixed_condition_missing(metric, sql.replace(" AND l.loan_status = 'disbursed'", ""), "loan_status")
        self._assert_fixed_condition_missing(metric, sql.replace("l.credit_apply_id = c.credit_apply_id", "1 = 1"),
                                             "loan_status")

    def test_catalog_scope_checks_each_union_branch(self):
        metric = "loan_suc_amt"
        rows = "SELECT disbursed_amount FROM dwd_loan_application"
        qualified = rows + " WHERE loan_status IN ('disbursed')"
        query = "SELECT SUM(disbursed_amount) FROM ({} UNION ALL {})"
        self._assert_passed(metric, query.format(qualified, qualified))
        self._assert_fixed_condition_missing(metric, query.format(qualified, rows), "loan_status")


if __name__ == "__main__":
    unittest.main()
