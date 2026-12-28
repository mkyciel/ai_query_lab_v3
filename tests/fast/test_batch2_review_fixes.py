"""用公开问句与真实 SQLite 数据核对第二批改造。"""

import json
import shutil
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from catalog.editor import CatalogEditor
from catalog.store import CatalogStore
from db_connector import SQLiteConnector
from intake_router import analyze_and_route, execution_checklist
from presenter import present_result
from project_paths import CATALOG_DIR, DEFAULT_AS_OF
from session_store import apply_clarification_choice
from time_resolver import resolve_time_expression
from verifier import verify_before_delivery


def _route(question, catalog, **payload):
    def caller(_stage, _question, messages, **_options):
        reply = {} if '"supplement"' in messages[-1]["content"] else {"intent": "data_query", **payload}
        return {"content": json.dumps(reply, ensure_ascii=False)}

    return analyze_and_route(question, catalog, llm_caller=caller)


def _metric(raw, *, identifier="m1", key=None, expression=None):
    return {"id": identifier, "raw_text": raw, "metric_id": key, "expression_hint": expression}


class Batch2ReviewFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.connector = SQLiteConnector()
        cls.catalog = CatalogStore(db_connector=cls.connector)

    def route(self, question, **payload):
        routed = _route(question, self.catalog, **payload)
        self.assertIn(routed["route"], {"tool_loop", "direct_metric"}, routed)
        return routed

    def verify(self, routed, question, sql, expected=None):
        execution = self.connector.execute_readonly(sql)
        self.assertTrue(execution["ok"], execution)
        if expected is not None:
            self.assertEqual(execution["rows"], [[expected]])
        checklist = execution_checklist(
            routed["checklist"], self.catalog, question, DEFAULT_AS_OF, for_verification=True,
        )
        checked = verify_before_delivery(checklist, sql, execution, self.catalog, self.connector, question=question)
        self.assertTrue(checked["passed"], (routed["checklist"], checked["issues"]))
        presented = present_result({**routed, "sql": sql, "execution_result": execution,
                                    "verification": checked, "status": "answered"}, self.catalog)
        self.assertEqual(presented["verification_badge"], "已核实")

    def assert_rule(self, routed, question, sql, rule):
        checked = verify_before_delivery(routed["checklist"], sql, None, self.catalog, self.connector, question=question)
        self.assertIn(rule, {issue["rule_id"] for issue in checked["issues"]}, checked)

    def test_rolling_window_in_filter_field(self):
        question = "最近30天活跃超过10天的用户有多少人？"
        routed = self.route(question, metrics=[_metric("用户有多少人", expression="COUNT(dwd_user_tag.user_id)")],
                            filters=[{"raw_text": "活跃超过10天", "field": "dwd_user_tag.app_active_days_30d",
                                      "operator": ">", "value": 10}],
                            time_conditions=[{"raw_text": "最近30天", "time_event": "dwd_user_info.register_time"}])
        self.assertEqual(routed["checklist"]["time_conditions"], [])
        sql = "SELECT COUNT(*) FROM dwd_user_tag WHERE app_active_days_30d > 10"
        self.verify(routed, question, sql, 1281)
        self.assert_rule(routed, question, sql + " AND snapshot_date >= '2026-12-17'", "V3")

    def test_rolling_measure_and_independent_window_are_distinguished(self):
        question = "最近30天活跃天数合计是多少？"
        routed = self.route(question, metrics=[
            _metric("活跃天数合计", expression="SUM(dwd_user_tag.app_active_days_30d)"),
        ])
        self.assertEqual(routed["checklist"]["time_conditions"], [])
        self.verify(routed, question, "SELECT SUM(app_active_days_30d) FROM dwd_user_tag", 26875)

        question = "最近30天注册的用户里，最近30天活跃超过10天的用户有多少人？"
        routed = self.route(question, metrics=[_metric("用户有多少人", expression="COUNT(dwd_user_info.user_id)")],
                            filters=[{"raw_text": "活跃超过10天", "field": "dwd_user_tag.app_active_days_30d",
                                      "operator": ">", "value": 10}],
                            time_conditions=[{"raw_text": "最近30天", "time_event": "dwd_user_info.register_time"}])
        time, = routed["checklist"]["time_conditions"]
        self.assertEqual(time["time_event"], "dwd_user_info.register_time")
        self.assertEqual(time["span"], [0, len("最近30天")])
        sql = ("SELECT COUNT(DISTINCT u.user_id) FROM dwd_user_info u JOIN dwd_user_tag t ON u.user_id = t.user_id "
               "WHERE t.app_active_days_30d > 10")
        self.verify(routed, question, sql + " AND u.register_time >= '2026-12-17' AND u.register_time < '2027-01-16'", 32)
        self.assert_rule(routed, question, sql, "V3")

    def test_validity_snapshot_uses_paired_boundaries(self):
        question = "现在有效的定价配置一共有多少条？"
        routed = self.route(question, metrics=[_metric("定价配置一共有多少条",
                                                      expression="COUNT(dim_loan_pricing_tier.pricing_id)")])
        self.assertEqual(routed["checklist"]["time_conditions"][0]["time_mode"], "as_of_snapshot")
        sql = (f"SELECT COUNT(*) FROM dim_loan_pricing_tier WHERE effective_from <= '{DEFAULT_AS_OF}' "
               f"AND (effective_to IS NULL OR effective_to > '{DEFAULT_AS_OF}')")
        self.verify(routed, question, sql, 24)
        self.assert_rule(routed, question, sql.replace("effective_to >", "effective_to >="), "V3")
        self.assert_rule(routed, question, sql.replace("effective_to >", "approval_date >"), "V3")
        self.assert_rule(routed, question, sql.replace(
            f"effective_to > '{DEFAULT_AS_OF}'", "effective_to > '2026-01-01'"), "V3")
        historical_question = "2026年12月1日有效的定价配置一共有多少条？"
        historical = self.route(historical_question, metrics=[
            _metric("定价配置一共有多少条", expression="COUNT(dim_loan_pricing_tier.pricing_id)"),
        ], time_conditions=[{"raw_text": "2026年12月1日", "time_mode": "as_of_snapshot", "as_of": "2026-12-01"}])
        self.verify(historical, historical_question, sql.replace(DEFAULT_AS_OF, "2026-12-01"))

    def test_reconciliation_uses_each_sources_time_field(self):
        question = "2026年8月的放款笔数，经营日报比业务明细多几笔？"
        routed = self.route(question, metrics=[
            _metric("经营日报", identifier="daily", expression="SUM(dws_loan_summary_daily.disbursed_cnt)"),
            _metric("放款笔数", identifier="detail", key="loan_suc_order_cnt"),
        ], derived_calcs=[{"raw_text": "经营日报比业务明细多几笔", "calc_type": "difference",
                           "base_metric": "daily", "compare_metric": "detail"}])
        times = routed["checklist"]["time_conditions"]
        self.assertEqual({item["time_event"] for item in times},
                         {"dws_loan_summary_daily.stat_date", "dwd_loan_application.disbursement_time"})
        self.assertEqual({(item["start"], item["end_exclusive"]) for item in times}, {("2026-08-01", "2026-09-01")})
        daily = ("SELECT SUM(disbursed_cnt) AS n FROM dws_loan_summary_daily "
                 "WHERE stat_date >= '2026-08-01' AND stat_date < '2026-09-01'")
        detail = ("SELECT COUNT(*) AS n FROM dwd_loan_application WHERE loan_status = 'disbursed' "
                  "AND disbursement_time >= '2026-08-01' AND disbursement_time < '2026-09-01'")
        for sql in (f"WITH a AS ({daily}), b AS ({detail}) SELECT a.n - b.n FROM a CROSS JOIN b",
                    f"SELECT ({daily}) - ({detail})",
                    f"SELECT a.n - b.n FROM ({daily}) a CROSS JOIN ({detail}) b"):
            with self.subTest(SQL=sql):
                self.verify(routed, question, sql, -1)
                self.assert_rule(routed, question, sql.replace("stat_date < '2026-09-01'", "stat_date < '2026-09-02'"), "V3")
        for item in times:
            with self.subTest(已有时间字段=item["time_event"]):
                legacy = {**routed, "checklist": {**routed["checklist"], "time_conditions": [item]}}
                self.verify(legacy, question, f"SELECT ({daily}) - ({detail})", -1)

    def test_relative_existence_window_with_correlated_and_joined_forms(self):
        question = "2025年3月放款的借款里，放款后90天内进过催收的有多少笔？"
        routed = self.route(question, metrics=[_metric("放款的借款", key="loan_suc_order_cnt")],
                            exists_conditions=[{"raw_text": "放款后90天内进过催收", "target_table": "dwd_coll_case",
                                                "time_conditions": [{"raw_text": "放款后90天内"}]}])
        window = "c.entry_date >= date(l.disbursement_time) AND c.entry_date <= date(l.disbursement_time, '+90 days')"
        dated = ("l.loan_status = 'disbursed' AND l.disbursement_time >= '2025-03-01' "
                 "AND l.disbursement_time < '2025-04-01'")
        base = f"SELECT COUNT(*) FROM dwd_loan_application l WHERE {dated}"
        subquery = "FROM dwd_coll_case c WHERE c.loan_apply_id = l.loan_apply_id"
        sql = f"{base} AND EXISTS (SELECT 1 {subquery} AND {window})"
        variants = (
            sql,
            sql.replace(window, "julianday(c.entry_date) - julianday(date(l.disbursement_time)) BETWEEN 0 AND 90"),
            f"{base} AND l.loan_apply_id IN (SELECT c.loan_apply_id FROM dwd_coll_case c WHERE {window})",
            f"SELECT COUNT(DISTINCT l.loan_apply_id) FROM dwd_loan_application l JOIN dwd_coll_case c "
            f"ON c.loan_apply_id = l.loan_apply_id AND {window} WHERE {dated}",
        )
        for variant in variants:
            with self.subTest(SQL=variant):
                self.verify(routed, question, variant, 10)
        for invalid in (sql.replace("+90 days", "+91 days"), sql.replace(" >= date(", " < date("),
                        sql.replace(f" AND {window}", "")):
            self.assert_rule(routed, question, invalid, "V4")
        monthly_question = question.replace("90天", "三个月")
        monthly = self.route(monthly_question, metrics=routed["checklist"]["metrics"], exists_conditions=[
            {"raw_text": "放款后三个月内进过催收", "target_table": "dwd_coll_case"},
        ])
        self.verify(monthly, monthly_question, sql.replace("+90 days", "+3 months"))

    def test_earlier_yearless_period_uses_same_sentence_year(self):
        question = "跟上半年比，2025年下半年多入催了几件案子？"
        routed = self.route(question, metrics=[_metric("入催了几件案子", key="coll_entry_case_cnt")],
                            derived_calcs=[{"raw_text": question, "calc_type": "difference", "base_metric": "m1"}])
        self.assertEqual([(item["start"], item["end_exclusive"]) for item in routed["checklist"]["time_conditions"]],
                         [("2025-01-01", "2025-07-01"), ("2025-07-01", "2026-01-01")])
        self.verify(routed, question,
                    "SELECT COUNT(CASE WHEN entry_date >= '2025-07-01' AND entry_date < '2026-01-01' THEN 1 END) "
                    "- COUNT(CASE WHEN entry_date >= '2025-01-01' AND entry_date < '2025-07-01' THEN 1 END) "
                    "FROM dwd_coll_case", 1055)
        for text, expected in (
            ("一季度与2025年二季度比较", ["2025-01-01", "2025-04-01"]),
            ("3月与2025年5月比较", ["2025-03-01", "2025-05-01"]),
            ("上半年。2025年下半年", ["2027-01-01", "2025-07-01"]),
            ("上半年.2025年下半年", ["2027-01-01", "2025-07-01"]),
            ("上半年；2025年下半年", ["2027-01-01", "2025-07-01"]),
            ("上半年？2025年下半年", ["2027-01-01", "2025-07-01"]),
            ("今年上半年与2025年下半年", ["2027-01-01", "2025-07-01"]),
            ("2024年上半年与2025年下半年", ["2024-01-01", "2025-07-01"]),
        ):
            with self.subTest(问句=text):
                self.assertEqual([row["start"] for row in resolve_time_expression(text)], expected)

    def test_catalog_history_intervals_at_three_event_dates(self):
        for label, table, event, key, measure, fixed in (
            ("展期生效", "dwd_repay_loan_extension", "effective_time", "repay_extension_amt", "extended_principal",
             "e.extension_status = 'effective'"),
            ("提前结清完成", "dwd_repay_early_settlement", "settlement_time", "repay_early_settle_amt",
             "total_settled_amt", "e.settlement_status = 'completed'"),
            ("入催", "dwd_coll_case", "entry_date", "coll_entry_case_cnt", None, "1 = 1"),
        ):
            for dimension, history, field in (
                ("风险等级", "dwd_user_risk_level_hist", "risk_level"),
                ("城市等级", "dwd_user_city_level_hist", "city_level"),
            ):
                with self.subTest(事件=label, 维度=dimension):
                    name = self.catalog.get_metric(key)["name"]
                    question = f"按{label}当天的{dimension}统计{name}。"
                    routed = self.route(question, metrics=[_metric(name, key=key)], group_by=[
                        {"raw_text": dimension, "field": f"{history}.{field}", "grain": "raw",
                         "point_in_time": f"{table}.{event}"},
                    ])
                    sql = (f"SELECT h.{field}, " + (f"SUM(e.{measure})" if measure else "COUNT(*)")
                           + f" FROM {table} e JOIN {history} h ON e.user_id = h.user_id "
                           f"AND date(e.{event}) >= h.valid_from AND date(e.{event}) < h.valid_to "
                           f"WHERE {fixed} GROUP BY h.{field}")
                    self.verify(routed, question, sql)
                    self.assert_rule(routed, question, sql.replace(f"AND date(e.{event}) < h.valid_to", ""), "V5")

    def test_wrong_field_choice_is_dropped_and_wrong_grouping_is_rejected(self):
        question = "2026年按产品类别统计放款本金。"
        table = "dwd_loan_application"
        wrong = self.route(question, metrics=[_metric("放款本金", key="loan_suc_amt")],
                           time_conditions=[{"raw_text": "2026年", "time_event": f"{table}.disbursement_time"}],
                           group_by=[{"raw_text": "按产品类别", "field": f"{table}.term_months", "grain": "raw"}])
        group, = wrong["checklist"]["group_by"]
        self.assertEqual((wrong["route"], group["field"], group["match"]), ("tool_loop", None, "unmapped"))
        self.assertIn("不一致", group["selection_conflict"])
        sql = (f"SELECT {{0}}, SUM(disbursed_amount) FROM {table} WHERE loan_status = 'disbursed' "
               "AND disbursement_time >= '2026-01-01' AND disbursement_time < '2027-01-01' GROUP BY {0}")
        self.verify(wrong, question, sql.format("product_type"))
        self.assert_rule(wrong, question, sql.format("term_months"), "V5")
        right = self.route(question, metrics=[_metric("放款本金", key="loan_suc_amt")],
                           group_by=[{"raw_text": "按产品类别", "field": f"{table}.product_type", "grain": "raw"}])
        self.assertEqual(right["route"], "direct_metric")

    def test_wrong_measure_kind_is_dropped_and_amount_sql_is_rejected(self):
        question = "2026年放款笔数是多少？"
        routed = self.route(question, metrics=[_metric("放款笔数", key="loan_suc_amt")],
                            time_conditions=[{"raw_text": "2026年", "time_event": "dwd_loan_application.disbursement_time"}])
        metric, = routed["checklist"]["metrics"]
        self.assertEqual((metric["metric_id"], metric["match"]), (None, "unmapped"))
        self.assertNotIn("chosen_caliber_notes", routed["checklist"])
        sql = ("SELECT {} FROM dwd_loan_application WHERE loan_status = 'disbursed' "
               "AND disbursement_time >= '2026-01-01' AND disbursement_time < '2027-01-01'")
        self.verify(routed, question, sql.format("COUNT(*)"))
        self.assert_rule(routed, question, sql.format("SUM(disbursed_amount)"), "V4")
        for raw, key, accepted in (("放款笔数", "loan_suc_order_cnt", True), ("放款人数", "loan_suc_order_cnt", False),
                                   ("放款人数", "loan_suc_user_cnt", True), ("用户实际到手多少钱", "loan_net_arrival_amt", True),
                                   ("借出去多少笔", "loan_suc_order_cnt", True)):
            with self.subTest(原文=raw, 指标=key):
                kept = self.route(f"2026年{raw}是多少？", metrics=[_metric(raw, key=key)])
                self.assertEqual(kept["checklist"]["metrics"][0]["metric_id"], key if accepted else None)

    def test_rate_metric_does_not_answer_amount_or_count(self):
        for raw, expression in (("PTP 的承诺金额合计", "SUM(dwd_coll_ptp.promised_amount)"),
                                ("PTP 答应还多少钱", "SUM(dwd_coll_ptp.promised_amount)")):
            for key in (None, "coll_ptp_kept_rate"):
                with self.subTest(原文=raw, 指标=key):
                    routed = _route(f"2026 年 5 月{raw}？", self.catalog, metrics=[_metric(raw, key=key, expression=expression)])
                    self.assertNotEqual(routed["route"], "direct_metric", routed)
                    self.assertIsNone(routed["checklist"]["metrics"][0]["metric_id"])
        for raw, key in (("PTP 履约率", "coll_ptp_kept_rate"), ("按金额算的 M1+ 逾期率", "risk_m1_amt_rate"),
                         ("催回率（金额）", "coll_recovery_amt_rate")):
            with self.subTest(原文=raw):
                routed = self.route(f"2026 年上半年{raw}是多少？", metrics=[_metric(raw)])
                self.assertEqual(routed["checklist"]["metrics"][0]["metric_id"], key)

    def test_literal_rival_metric_is_confirmed_by_the_user(self):
        question = "2026年放款本金是多少？"
        routed = _route(question, self.catalog, metrics=[_metric("放款本金", key="loan_net_arrival_amt")])
        self.assertEqual(routed["route"], "clarify", routed)
        ambiguity, = routed["checklist"]["ambiguities"]
        self.assertEqual({item["metric_id"] for item in ambiguity["candidates"]}, {"loan_suc_amt", "loan_net_arrival_amt"})
        resumed = apply_clarification_choice({"checklist": routed["checklist"]}, {"metric_id": "loan_suc_amt"})
        self.assertEqual(resumed["checklist"]["metrics"][0]["metric_id"], "loan_suc_amt")
        self.assertFalse(resumed["checklist"]["ambiguities"])

    def test_narrower_metric_does_not_skip_time_clarification(self):
        question = "2026 年 9 月一共有多少笔 PTP？"
        for key in ("coll_ptp_mature_cnt", None):
            with self.subTest(指标=key):
                routed = _route(question, self.catalog, metrics=[
                    _metric("多少笔 PTP", key=key, expression=None if key else "COUNT(dwd_coll_ptp.ptp_id)")])
                self.assertEqual(routed["route"], "clarify", routed)
                ambiguity, = routed["checklist"]["ambiguities"]
                self.assertEqual({item["field"] for item in ambiguity["candidates"]},
                                 {"dwd_coll_ptp.promise_date", "dwd_coll_ptp.promise_due_date"})
        explicit = self.route("2026 年 9 月到期已定果的 PTP 一共有多少笔？",
                              metrics=[_metric("到期已定果的 PTP", key="coll_ptp_mature_cnt")])
        self.assertEqual(explicit["checklist"]["metrics"][0]["metric_id"], "coll_ptp_mature_cnt")

    def test_history_grouping_binds_the_named_event(self):
        table, history = "dwd_repay_loan_extension", "dwd_user_risk_level_hist"
        sql = (f"SELECT h.risk_level, SUM(e.extended_principal) FROM {table} e JOIN {history} h ON e.user_id = h.user_id "
               "AND date(e.{0}) >= h.valid_from AND date(e.{0}) < h.valid_to "
               "WHERE e.extension_status = 'effective' GROUP BY h.risk_level")
        results = {event: self.connector.execute_readonly(sql.format(event))["rows"]
                   for event in ("request_time", "effective_time")}
        self.assertNotEqual(sorted(results["request_time"]), sorted(results["effective_time"]))
        for phrase, event, other in (("展期申请当天", "request_time", "effective_time"),
                                     ("展期生效当天", "effective_time", "request_time")):
            for point in (f"{table}.{event}", "当时", None):
                with self.subTest(事件=phrase, 模型时点=point):
                    question = f"按{phrase}的风险等级统计展期金额。"
                    routed = self.route(question, metrics=[_metric("展期金额", key="repay_extension_amt")], group_by=[
                        {"raw_text": f"{phrase}的风险等级", "field": f"{history}.risk_level", "grain": "raw",
                         "point_in_time": point}])
                    self.assertEqual(routed["checklist"]["group_by"][0]["point_in_time"], f"{table}.{event}")
                    self.verify(routed, question, sql.format(event))
                    self.assert_rule(routed, question, sql.format(other), "V5")

    def test_validity_boundary_operators_follow_the_catalog(self):
        question = "2026年1月1日有效的定价配置一共有多少条？"
        routed = self.route(question, metrics=[
            _metric("定价配置一共有多少条", expression="COUNT(dim_loan_pricing_tier.pricing_id)"),
        ], time_conditions=[{"raw_text": "2026年1月1日", "time_mode": "as_of_snapshot", "as_of": "2026-01-01"}])
        sql = ("SELECT COUNT(*) FROM dim_loan_pricing_tier WHERE effective_from {} '2026-01-01' "
               "AND effective_to {} '2026-01-01'")
        self.verify(routed, question, sql.format("<=", ">"), 24)
        self.assertEqual(self.connector.execute_readonly(sql.format("<=", ">="))["rows"], [[48]])
        for operators in (("<=", ">="), ("<", ">")):
            with self.subTest(比较符=operators):
                checked = verify_before_delivery(routed["checklist"], sql.format(*operators), None, self.catalog,
                                                 self.connector, question=question)
                message, = [issue["message_for_model"] for issue in checked["issues"] if issue["rule_id"] == "V3"]
                self.assertIn("有效期条件与目录登记不符", message)

    def test_validity_definition_is_validated_and_editable(self):
        interval = self.catalog.get_table("dim_loan_pricing_tier")["validity_interval"]
        relations = self.catalog._data["relations"]["relations"]
        for relation in relations:
            if registered := relation.get("valid_interval"):
                table = self.catalog.get_table(relation["to_table"])["validity_interval"]
                self.assertEqual({key: table[key] for key in registered}, registered, relation["relation_id"])
        with TemporaryDirectory() as directory:
            root = Path(directory) / "catalog"
            shutil.copytree(CATALOG_DIR, root, ignore=shutil.ignore_patterns("rev_00[1-9]*", ".*"))
            editor = CatalogEditor(root)
            for broken in ({**interval, "to_inclusive": "false"}, {**interval, "valid_to": "missing"},
                           {**interval, "valid_to": interval["valid_from"]}, {"valid_from": "effective_from"}):
                with self.subTest(登记=broken), self.assertRaisesRegex(ValueError, "有效期"):
                    editor.update_table_meta("dim_loan_pricing_tier", {"validity_interval": broken})
            editor.update_table_meta("dim_loan_pricing_tier", {"validity_interval": {**interval, "to_inclusive": True}})
            self.assertIs(CatalogStore(root, self.connector).get_table("dim_loan_pricing_tier")[
                "validity_interval"]["to_inclusive"], True)

    def test_unique_child_row_is_not_reported_as_duplicate_risk(self):
        question = "放款本金一共是多少？"
        routed = self.route(question, metrics=[_metric("放款本金", key="loan_suc_amt")])
        sql = ("SELECT SUM(l.disbursed_amount) FROM dwd_loan_application l JOIN dwd_repay_schedule p "
               "ON l.loan_apply_id = p.loan_apply_id WHERE l.loan_status = 'disbursed'")
        self.assert_rule(routed, question, sql, "V6")
        self.assert_rule(routed, question, sql + " AND p.installment_no <= 2", "V6")
        self.verify(routed, question, sql + " AND p.installment_no = 1")

    def test_new_catalog_without_forecast_rules_does_not_reject(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            db_path = root / "samples.db"
            with closing(sqlite3.connect(db_path)) as database, database:
                database.execute("CREATE TABLE samples (marker TEXT)")
                database.execute("INSERT INTO samples VALUES ('ready')")
            for name, payload in {
                "entities.json": {"tables": {"samples": {"name": "样本", "fields": {"marker": {
                    "type": "TEXT", "nullable": True, "primary_key": 0, "default": None,
                }}}}, "scopes": {"all": ["samples"]}},
                "metrics.json": {"metrics": []},
                "relations.json": {"relations": []},
                "enums_and_cleaning.json": {"enums": {}, "cleaning_rules": []},
                "policies_and_rules.json": {"guardrail_rules": {"security_rules": []}},
            }.items():
                (root / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            (root / "handbook.md").write_text("", encoding="utf-8")
            connector = SQLiteConnector(db_path)
            catalog = CatalogStore(root, connector)
            for reason in (None, ""):
                with self.subTest(拒答原因=reason):
                    routed = _route("样本有多少条？", catalog, reject_reason=reason,
                                    metrics=[_metric("样本有多少条", expression="COUNT(samples.marker)")])
                    self.assertEqual(routed["route"], "tool_loop", routed)
                    sql = "SELECT COUNT(*) FROM samples"
                    execution = connector.execute_readonly(sql)
                    self.assertEqual(execution["rows"], [[1]])
                    checked = verify_before_delivery(routed["checklist"], sql, execution, catalog, connector)
                    self.assertTrue(checked["passed"], checked["issues"])


if __name__ == "__main__":
    unittest.main()
