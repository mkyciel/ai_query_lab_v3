"""验证阶段二至三第一批归因与交付核对契约。"""

import json
import unittest
from datetime import date, timedelta
from time import monotonic
from unittest.mock import Mock

import sqlglot
from sqlglot import exp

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

    def test_period_value_after_directional_wording_is_rejected(self):
        tables = {"total": self._table("user_reg_cnt", 120, 96)}
        for text in ("比基期少了 {{ref:change}}", "较基期减少近 {{ref:change}}", "比上期多了 {{ref:change}}", "下降了 {{ref:change}}",
                     "提升了 {{ref:change}}", "缩小了 {{ref:change}}", "扩大了 {{ref:change}}", "增幅 {{ref:change}}",
                     "出现 {{ref:change}} 的降幅"):
            with self.subTest(写法=text):
                checked = render_and_verify_attribution_report(_report(text=text + "。"), tables, {}, self.catalog)
                self.assertFalse(checked["ok"])
                self.assertIn("不能作为变化量", checked["instructions"][0])
        for text in ("期末为 {{ref:change}}", "由较高水平降至 {{ref:change}}", "占比较高的分组期末为 {{ref:change}}"):
            with self.subTest(写法=text):
                checked = render_and_verify_attribution_report(_report(text=text + "。"), tables, {}, self.catalog)
                self.assertTrue(checked["ok"], checked["issues"])

    def test_split_lines_cannot_mislabel_the_largest_drag(self):
        stages = ("credit_apply_order_cnt", "credit_audit_order_cnt", "credit_suc_order_cnt")
        tables = {stage: self._table(stage, before, after)
                  for stage, before, after in zip(stages, (100, 80, 60), (100, 75, 30))}
        table = compute_funnel_conversion_table(stages, tables)
        for title, conclusion in (("最大拖累环节", "转化率由 {{ref:change}} 走低。"), ("本次最大拖累", "见下。\n{stage}，{{ref:change}}。"),
                                  ("最大拖累环节", "{stage}。期末为 {{ref:change}}。")):
            for key, accepted in (("top_drag_stage", True), ("secondary_drag_stage", False)):
                with self.subTest(标题=title, 正文=conclusion, 环节=key):
                    stage = table[key]
                    draft = _report(FUNNEL_TABLE_ID, "target_value", "value", "概况见下。")
                    draft["citations"][0]["row_key"] = stage["row_key"]
                    draft["key_findings"] = [{"title": title, "conclusion": "转化走弱。",
                                              "contribution_summary": conclusion.replace("{stage}", stage["stage_label"])}]
                    checked = render_and_verify_attribution_report(draft, tables, {}, self.catalog,
                                                                   funnel_conversion_table=table)
                    self.assertEqual(checked["ok"], accepted, checked["issues"])
                    if not accepted:
                        self.assertIn(table["top_drag_stage"]["stage_label"], checked["instructions"][0])

    def test_stage_keys_are_shown_as_names_and_never_count_as_numbers(self):
        stages = ("credit_apply_order_cnt", "credit_audit_order_cnt")
        tables = {stage: self._table(stage, before, after) for stage, before, after in zip(stages, (100, 80), (100, 75))}
        table = compute_funnel_conversion_table(stages, tables)
        row, = table["rows"]
        self.assertNotRegex(row["row_key"], r"\d")
        draft = _report(FUNNEL_TABLE_ID, "target_value", "transition", f"最大拖累环节是 {row['row_key']}，{{{{ref:change}}}}。")
        draft["citations"][0]["row_key"] = row["row_key"]
        checked = render_and_verify_attribution_report(draft, tables, {}, self.catalog, funnel_conversion_table=table)
        self.assertTrue(checked["ok"], checked["issues"])
        self.assertNotIn(row["row_key"], checked["report"]["summary"])
        self.assertIn(f"最大拖累环节是 {row['stage_label']}", checked["report"]["summary"])

    def test_causality_check_separates_internal_changes_from_outside_events(self):
        tables = {"total": self._table("user_reg_cnt", 120, 96)}
        cases = {
            True: ("并非进件量减少所致，而是审批通过后的转化走弱", "整体下降由该渠道通过率下滑带来", "该分组笔数减少是总体下降的主要原因",
                   "外部原因（政策、竞品、系统故障等）均未经证实", "是否受政策影响，当前数据无法判断",
                   "规则变更、合作方故障等外部成因需另行核实"),
            False: ("规则变更导致通过率下降", "因为合作方系统异常，转化走弱", "竞品降价造成客户流失", "系统故障，导致订单减少",
                    "由于标准收紧，通过率下降", "主因是市场环境变差"),
        }
        for accepted, sentences in cases.items():
            for sentence in sentences:
                with self.subTest(句子=sentence):
                    checked = render_and_verify_attribution_report(
                        _report(op="transition", text=f"{sentence}。{{{{ref:change}}}}。"), tables, {}, self.catalog)
                    self.assertEqual(checked["ok"], accepted, checked["issues"])
                    if not accepted:
                        self.assertEqual({issue["code"] for issue in checked["issues"]}, {"V-ATTR-3"})

    def test_funnel_stays_on_one_table_and_ends_at_the_target(self):
        for metric, expected in (
            ("loan_suc_amt", ()), ("rev_coupon_subsidy_rate", ()), ("rev_coupon_subsidy_amt", ()),
            ("credit_apply_order_cnt", ()), ("credit_audit_order_cnt", ("credit_apply_order_cnt", "credit_audit_order_cnt")),
        ):
            with self.subTest(指标=metric):
                tree = build_decomposition_tree(self.catalog, metric)
                self.assertEqual(funnel_stage_ids(self.catalog, tree), expected)
        metrics = {item["metric_id"]: item for item in self.catalog.list_metrics()}
        for metric in metrics:
            stages = funnel_stage_ids(self.catalog, build_decomposition_tree(self.catalog, metric))
            self.assertLessEqual(len({metrics[stage]["source_table"] for stage in stages}), 1, metric)

    def _loop(self, question, metric, event, *, start, end):
        checklist = {"metrics": [{"id": "m1", "metric_id": metric, "match": "exact"}], "time_conditions": [
            {"time_event": event, "time_event_explicit": True, "time_mode": "range", "start": start, "end_exclusive": end}]}
        prompts = []

        def caller(_stage, _question, messages, **_options):
            prompts.append(json.loads(messages[1]["content"]))
            return _model_call("submit_attribution_report", _report("vt_funnel", op="transition"), "report")

        state = run_attribution_loop(question, checklist, self.catalog, self.connector, as_of=DEFAULT_AS_OF, context=None,
                                     config=None, caller=caller, thinking_mode="disabled", deadline=monotonic() + 60,
                                     recorder=Mock())
        self.assertEqual(state["status"], "answered", state)
        return state["attribution_report"], prompts[0]

    def test_funnel_uses_the_target_time_field_and_reconciles(self):
        window = {"start": "2026-05-01", "end": "2026-06-01"}
        report, _ = self._loop("2026年5月优惠券核销率为什么变化？", "mkt_coupon_redeem_rate",
                               "dwd_mkt_coupon_grant.redeem_time", **window)
        # 按核销时间统计时两期核销率都是百分之百，漏斗没有可解释的变化。
        self.assertNotIn("funnel_conversion_table", report)
        report, prompt = self._loop("2026年5月放款通过率为什么变化？", "loan_suc_order_rate",
                                    "dwd_loan_application.apply_time", **window)
        funnel = report["funnel_conversion_table"]
        stages = [table for table in report["variance_tables"] if table["table_id"] in funnel["source_ids"]]
        self.assertEqual({table["time_field"] for table in stages}, {"dwd_loan_application.apply_time"})
        target = next(table for table in report["variance_tables"] if table["table_id"] == "vt_funnel")
        self.assertAlmostEqual(funnel["overall_delta_pp"], target["total"]["delta"] * 100)
        effect = funnel["volume_effect"]
        self.assertAlmostEqual(effect["entry_effect"] + effect["conversion_effect"], effect["end_delta"])
        self.assertEqual(prompt["funnel_conversion_table"]["volume_effect"], effect)

    def test_amount_target_receives_same_table_conversion_evidence(self):
        report, prompt = self._loop("2025年10月放款本金为什么下降？", "loan_suc_amt",
                                    "dwd_loan_application.disbursement_time", start="2025-10-01", end="2025-11-01")
        self.assertNotIn("funnel_conversion_table", report)
        shown = {item["metric_id"] for item in prompt["变化表"]}
        self.assertTrue({"loan_apply_order_cnt", "loan_audit_suc_order_rate", "loan_suc_order_rate"} <= shown, shown)
        self.assertNotIn("rev_coupon_subsidy_amt", shown)

    def test_aggregate_thresholds_must_match_the_catalog(self):
        metric = "risk_fpd7_order_rate"
        sql = self._metric_sql(metric)
        self.assertIn("p.overdue_days > 7", sql)
        rewritten = "SELECT {} FROM" + sql.split("FROM", 1)[1]
        for measure in ("AVG(CASE WHEN p.overdue_days >= 8 THEN 1.0 ELSE 0 END)",
                        "SUM(CASE WHEN p.overdue_days <= 7 THEN 0 ELSE 1 END) * 1.0 / COUNT(*)",
                        "COUNT(*) FILTER (WHERE p.overdue_days > 7) * 1.0 / COUNT(*)",
                        "SUM(p.overdue_days > 7) * 1.0 / COUNT(*)"):
            with self.subTest(等价写法=measure):
                self._assert_passed(metric, rewritten.format(measure))
                self.assertAlmostEqual(self.connector.execute_readonly(rewritten.format(measure))["rows"][0][0],
                                       self.connector.execute_readonly(sql)["rows"][0][0])
        for wrong in ("> 30", ">= 7", "> 0"):
            with self.subTest(改动=wrong):
                self._assert_fixed_condition_missing(metric, sql.replace("overdue_days > 7", f"overdue_days {wrong}"),
                                                     "overdue_days > 7")
        self._assert_fixed_condition_missing(metric, rewritten.format("COUNT(CASE WHEN p.overdue_days > 7 THEN 1 ELSE 0 END)"
                                                                      " * 1.0 / COUNT(*)"), "overdue_days > 7")
        amount = "SELECT SUM(CASE WHEN overdue_days > {} THEN principal_due - paid_principal ELSE 0 END) FROM dwd_repay_schedule"
        self._assert_passed("risk_m1_overdue_amt", amount.format(30))
        self._assert_fixed_condition_missing("risk_m1_overdue_amt", amount.format(60), "overdue_days > 30")

    def test_every_catalog_metric_keeps_its_own_sql_and_rejects_changed_thresholds(self):
        changed = 0
        for card in self.catalog.list_metrics():
            metric = card["metric_id"]
            sql = compile_direct_metric({"metrics": [{"metric_id": metric}]}, self.catalog, as_of=DEFAULT_AS_OF)["sql"]
            with self.subTest(指标=metric):
                issues = [issue["message_for_user"] for issue in self._verify(metric, sql)["issues"]]
                self.assertFalse([text for text in issues if "固定口径条件" in text])
                tree = sqlglot.parse_one(sql, read="sqlite")
                for index, node in enumerate(tree.find_all(exp.GT)):
                    if not isinstance(node.expression, exp.Literal) or not node.find_ancestor(exp.AggFunc):
                        continue
                    altered = tree.copy()
                    target = list(altered.find_all(exp.GT))[index].expression
                    target.replace(exp.Literal.number(int(target.name) + 23))
                    issues = [issue["message_for_user"] for issue in self._verify(metric, altered.sql("sqlite"))["issues"]]
                    self.assertTrue([text for text in issues if "固定口径条件" in text], altered.sql("sqlite"))
                    changed += 1
        self.assertGreaterEqual(changed, 9)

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
