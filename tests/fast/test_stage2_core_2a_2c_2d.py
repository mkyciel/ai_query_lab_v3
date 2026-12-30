"""阶段 2 的目录、直算、检索与工具验收。"""

from __future__ import annotations

import json
import shutil
import sqlite3
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import Mock, patch

from sqlglot import exp, parse_one

from catalog import CatalogStore
from catalog.editor import CatalogEditor
from db_connector import SQLiteConnector
from distractor_eval import _create_test_db, _DistractorCatalog, _DistractorConnector, load_distractor_catalog
from engine.direct_compiler import DirectCompilationError, compile_direct_metric
from engine.tool_loop import _initial_messages
from intake_router import analyze_and_route, execution_checklist
from pipeline import run_query_v3
from project_paths import CATALOG_DIR, DB_PATH, DEFAULT_AS_OF, EVAL_DIR
from time_resolver import normalize_period_bounds
from toolbox import UnifiedToolbox
from tools.apply_stage2_catalog import APPROVED_ALIASES, CHARGE_COMPONENTS, CUSTOM_LINEAGE
from tools.clean_short_aliases import _alias_candidates, plan_alias_changes
from verifier import verify_before_delivery


def model_checklist(card, **options):
    return {"intent": "data_query", "metrics": [{"id": "m1", "metric_id": card["metric_id"],
                                               "match": "exact", "raw_text": card["name"]}], **options}


def model_response(checklist):
    return {"content": json.dumps(checklist, ensure_ascii=False)}


def relation(identifier, source, target, left, right, **options):
    return {"relation_id": identifier, "from_table": source, "to_table": target,
            "join_columns": [{"from_column": left, "to_column": right}], "cardinality": "N:1",
            "relation_kind": "custom", "fanout_risk": False, **options}


class Stage2CoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = CatalogStore(scope="all")
        cls.connector = cls.catalog.db_connector

    def route(self, question, checklist):
        return analyze_and_route(question, self.catalog, llm_caller=Mock(return_value=model_response(checklist)))

    def run_metric(self, checklist, *, catalog=None):
        catalog = catalog or self.catalog
        query = compile_direct_metric(checklist, catalog)
        result = catalog.db_connector.execute_readonly(query["sql"])
        review = verify_before_delivery(checklist, query["sql"], result, catalog, catalog.db_connector,
                                        path_type="direct_metric")
        self.assertTrue(review["passed"], review)
        return query, result["rows"]

    def test_catalog_approval_lineage_conflicts_and_policy(self):
        snapshot = CatalogEditor().get_governance_snapshot("all")
        tables = snapshot["entities"]["tables"]
        self.assertEqual((len(tables), snapshot["catalog_stats"]["fields"]), (20, 368))
        self.assertEqual(snapshot["catalog_stats"]["pending_review_fields"], 0)
        migration = next(row for row in CatalogEditor().list_revisions(limit=1000) if row["target_id"] == "stage2")
        changes = migration["after"]["fields"]
        self.assertEqual(len(changes), 34)
        for change in changes:
            field = tables[change["table"]]["fields"][change["column"]]
            self.assertEqual(field["review_status"], "approved")
            self.assertNotEqual(field["name_source"], "manual")
            for other, entry in tables[change["table"]]["fields"].items():
                if other != change["column"]:
                    self.assertFalse(set(field["short_aliases"]) & set(entry["short_aliases"]))
        for field, aliases in APPROVED_ALIASES.items():
            table, column = field.split(".")
            self.assertEqual(tables[table]["fields"][column]["short_aliases"], aliases)
        cards = {card["metric_id"]: card for card in self.catalog.list_metrics()}
        total = cards["rev_repay_charge_amt"]
        rate = cards["rev_all_in_charge_rate"]
        self.assertNotIn("{rev_repay_charge_amt}", rate["formula"])
        for key, (_, expression) in CHARGE_COMPONENTS.items():
            self.assertIn(f"{{{key}}}", rate["formula"])
            self.assertIn(key, rate["depends_on"])
            self.assertEqual(cards[key]["measure_expr"], expression)
            self.assertEqual(cards[key]["default_time_field"], total["default_time_field"])
            self.assertEqual(cards[key]["base_where"], total["base_where"])
        for key, (depends_on, _, _) in CUSTOM_LINEAGE.items():
            self.assertEqual(cards[key]["depends_on"], depends_on)
            self.assertTrue(all(cards[component]["metric_type"] == "atomic" for component in depends_on))
        # 验证 8 个已废弃指标字段已彻底从目录清除，且共享别名自动构成完整冲突组
        removed_keys = {
            "department_owner", "conflict_group", "conflict_group_description", "is_default",
            "spans_entities", "lineage_components", "snapshot_config", "linked_dimensions",
        }
        for card in cards.values():
            self.assertFalse(removed_keys & card.keys(), card["metric_id"])
        groups = self.catalog.metric_conflict_groups()
        self.assertGreaterEqual(len(groups), 12)
        for word, base in (("还完", "结清"), ("顺延", "展期"), ("追回", "催回"), ("进催收", "入催")):
            self.assertIn(base, self.catalog._synonyms(word))
        doc, = [item for item in self.catalog._data["chunks"] if item["doc_id"] == "DOC-1.13"]
        for table in ("dim_loan_product", "dim_loan_pricing_tier"):
            self.assertIn(table, doc["content"])
        enum_codes = {code for entry in self.catalog._data["values"]["enums"].values() for code in entry}
        for table in tables.values():
            self.assertFalse(set(table.get("source_aliases", ())) & enum_codes)

    def test_alias_planner_protects_manual_fields_and_duplicate_candidates(self):
        self.assertEqual(list(_alias_candidates("是否有复借")), [])
        self.assertEqual(list(_alias_candidates("是否为高价值客群")), ["高价值客群"])
        fields = {
            "first_flag": {"business_name": "是否有资格标签", "status": "active"},
            "second_flag": {"business_name": "是否为资格标签", "status": "active"},
            "other_flag": {"business_name": "人工确认项", "short_aliases": ["状态"], "name_source": "manual"},
        }
        changes = plan_alias_changes({"entities": {"tables": {"sample": {"fields": fields}}}})
        self.assertEqual([(change["column"], change["after"]) for change in changes], [("first_flag", ["资格标签"])])
        self.assertEqual(fields["other_flag"]["short_aliases"], ["状态"])

    def test_98_metrics_execute_and_verify_and_non_conflicts_route_direct(self):
        cards = self.catalog.list_metrics()
        self.assertEqual(len(cards), 98)
        self.assertEqual(len(self.catalog.list_metrics("phase1")), 69)
        for card in cards:
            with self.subTest(metric=card["metric_id"]):
                payload = model_checklist(card)
                snapshot = (card["answer_type"].startswith("snapshot")
                            or card["metric_id"] == "risk_open_principal_amt"
                            or ":as_of" in (card.get("custom_sql") or ""))
                phrase = "现在" if snapshot else "2026年"
                question = phrase + card["name"]
                if self.catalog.metric_conflict_group(card["metric_id"]):
                    conditions = normalize_period_bounds(phrase, DEFAULT_AS_OF)
                    checklist = dict(payload, time_conditions=[dict(conditions, time_event=card["default_time_field"])])
                else:
                    routed = self.route(question, payload)
                    self.assertEqual(routed["route"], "direct_metric", routed)
                    checklist = execution_checklist(routed["checklist"], self.catalog, question, DEFAULT_AS_OF, direct=True)
                query, rows = self.run_metric(checklist)
                self.assertEqual((len(rows), len(rows[0])), (1, 1))
                self.assertEqual(parse_one(query["sql"], read="sqlite").expressions[0].alias, "val")

    def test_cross_table_scalars_and_custom_ctes(self):
        def checklist(metric, **conditions):
            return {"metrics": [{"metric_id": metric}], "time_conditions": [
                {"start": "2026-01-01", "end_exclusive": "2027-01-01", **conditions}
            ]}

        compiled, rows = self.run_metric(checklist("rev_coupon_subsidy_rate"))
        self.assertEqual(len(list(parse_one(compiled["sql"], read="sqlite").find_all(exp.Subquery))), 2)
        expected = self.connector.execute_readonly("""
            SELECT 1.0 * (SELECT COALESCE(SUM(actual_subsidy_amt), 0) FROM dwd_mkt_coupon_grant
                WHERE coupon_status = 'redeemed' AND redeem_time >= '2026-01-01' AND redeem_time < '2027-01-01')
            / NULLIF((SELECT SUM(disbursed_amount) FROM dwd_loan_application
                WHERE loan_status = 'disbursed' AND disbursement_time >= '2026-01-01'
                  AND disbursement_time < '2027-01-01'), 0)
        """)["rows"]
        self.assertEqual(rows, expected)
        complex_checklist = checklist("risk_m1_order_rate")
        cte, rows = self.run_metric(complex_checklist)
        expected = self.connector.execute_readonly("""
            SELECT AVG(1.0 * (max_dpd > 30)) FROM (
                SELECT MAX(overdue_days) AS max_dpd FROM dwd_repay_schedule
                WHERE principal_due - paid_principal > 0 AND due_date >= '2026-01-01' AND due_date < '2027-01-01'
                GROUP BY loan_apply_id
            )
        """)["rows"]
        self.assertEqual(rows, expected)
        tampered = cte["sql"].replace("2027-01-01", "2028-01-01")
        self.assertFalse(verify_before_delivery(complex_checklist, tampered, None, self.catalog, self.connector,
                                                path_type="direct_metric")["passed"])
        roll, annual = self.run_metric(checklist("risk_roll_m0_m1_rate"))
        self.assertIn("'2026-12-31'", roll["sql"])
        self.assertNotIn(":period_", roll["sql"])
        card = self.catalog.get_metric("risk_roll_m0_m1_rate")
        params = {"as_of": DEFAULT_AS_OF, "period_start": "2026-01-01", "period_end": "2026-12-31"}
        self.assertEqual(annual, self.connector.execute_readonly(card["custom_sql"], params)["rows"])
        snapshot = {"metrics": [{"metric_id": card["metric_id"]}],
                    "time_conditions": [{"time_mode": "as_of_snapshot", "as_of": DEFAULT_AS_OF}]}
        _, lifetime = self.run_metric(snapshot)
        params["period_start"] = self.catalog._data["metrics"]["business_period"]["start_date"]
        self.assertEqual(lifetime, self.connector.execute_readonly(card["custom_sql"], params)["rows"])

    def test_safe_dimension_join_and_history_gate(self):
        card = self.catalog.get_metric("risk_open_principal_amt")
        self.assertNotIn("linked_dimensions", card)
        self.assertEqual(card["as_of_mode"], "current_only")
        group = {"field": "dwd_loan_application.product_type", "raw_text": "产品类别", "grain": "raw"}
        routed = self.route(f"按产品类别看现在{card['name']}", model_checklist(card, group_by=[group]))
        self.assertEqual(routed["route"], "direct_metric", routed)
        compiled, rows = self.run_metric(routed["checklist"])
        self.assertIn("dwd_loan_application.product_type", compiled["group_by_columns"])
        expected = self.connector.execute_readonly("""
            SELECT l.product_type, SUM(r.principal_due - r.paid_principal)
            FROM dwd_repay_schedule r JOIN dwd_loan_application l ON r.loan_apply_id = l.loan_apply_id
            GROUP BY l.product_type ORDER BY l.product_type
        """)["rows"]
        self.assertEqual(rows, expected)
        borrower_count = {"metrics": [{"metric_id": "loan_suc_user_cnt"}], "group_by": [
            {"field": "dwd_credit_application.credit_status", "grain": "raw"}
        ]}
        joined, _ = self.run_metric(borrower_count)
        self.assertIn('DISTINCT "dwd_loan_application".user_id', joined["sql"])
        credit = self.catalog.get_metric("credit_apply_order_cnt")
        history = {"raw_text": "风险等级", "field": "dwd_user_risk_level_hist.risk_level",
                   "point_in_time": "dwd_credit_application.apply_time"}
        with patch.dict(self.catalog._data["policies"], temporal_point_policy={"request_pattern": "(?!)"}):
            routed = self.route(f"2026年按风险等级分组看{credit['name']}", model_checklist(credit, group_by=[history]))
        self.assertEqual(routed["route"], "tool_loop", routed)
        self.assertEqual(routed["checklist"]["group_by"][0]["field"], history["field"])

    def test_lookup_alias_tokens_fuzzy_and_large_samples(self):
        toolbox = UnifiedToolbox(self.catalog, self.connector)
        values = toolbox.lookup_field_values("dwd_user_tag", "preferred_channel", "小程序")
        self.assertEqual(values["match_mode"], "enum_alias")
        self.assertIn("小程序", values["matched_aliases"])
        self.assertEqual({item["value"] for item in values["distinct_values"]}, {"mini_program", "小程序"})
        self.assertEqual(values["cleaning_rules"][0]["mode"], "enum_case_map")
        app = toolbox.lookup_field_values("dwd_user_tag", "preferred_channel", "ＡＰＰ")
        self.assertEqual({item["value"] for item in app["distinct_values"]}, {"APP", "app"})
        with TemporaryDirectory() as directory:
            database_path = Path(directory) / "sample.db"
            with closing(sqlite3.connect(database_path)) as db, db:
                db.execute("CREATE TABLE sample(label TEXT)")
                db.executemany("INSERT INTO sample VALUES (?)", [
                    ("Ａlpha－北京_渠道",), ("Alpha－上海",), ("Beta－北京",),
                ])
            catalog = CatalogStore(distractor_tables={"sample": {"fields": {"label": {}}}})
            lookup = UnifiedToolbox(catalog, SQLiteConnector(database_path))
            exact = lookup.lookup_field_values("sample", "label", "北京，ＡＬＰＨＡ")
            self.assertEqual(exact["match_mode"], "multi_token")
            self.assertEqual([item["value"] for item in exact["distinct_values"]], ["Ａlpha－北京_渠道"])
            with patch.dict(catalog._data["policies"], synonym_groups=[["老渠道", "Alpha 上海"]]):
                synonym = lookup.lookup_field_values("sample", "label", "老渠道")
            self.assertEqual(synonym["match_mode"], "synonym_alias")
            self.assertIn("老渠道", synonym["matched_aliases"])
            self.assertEqual([item["value"] for item in synonym["distinct_values"]], ["Alpha－上海"])
            fuzzy = lookup.lookup_field_values("sample", "label", "Alhpa 北京 渠道")
            self.assertEqual(fuzzy["match_mode"], "fuzzy_candidates")
            self.assertEqual(fuzzy["distinct_values"][0]["value"], "Ａlpha－北京_渠道")
        sampled = toolbox.lookup_field_values("dwd_user_info", "user_id", "找不到的值")
        self.assertEqual(sampled["match_mode"], "frequency_sample")
        self.assertGreater(sampled["total_distinct"], 500)
        self.assertEqual(len(sampled["distinct_values"]), 20)
        self.assertIn("缩小关键词", sampled["notice"])

    def test_source_priority_honest_summary_and_selection_trace(self):
        fact, daily = "dwd_loan_application", "dws_loan_summary_daily"
        searched = self.catalog.search("放款笔数", ("table",), top_k=20)["tables"]
        self.assertEqual(searched[0]["table"], fact)
        self.assertEqual(self.catalog.search("经营日报口径", ("table",))["tables"][0]["table"], daily)
        toolbox = UnifiedToolbox(self.catalog, self.connector)
        summary, = toolbox.search_catalog("经营日报口径", ["table"], 1)["tables"]
        self.assertEqual(set(summary), {"table", "name", "description", "default_time_field",
                                        "latest_data_date", "usage_scope", "notes", "score"})
        self.assertEqual(summary["usage_scope"], "explicit_only")
        self.assertTrue(summary["latest_data_date"])

        public = json.loads((EVAL_DIR / "dev_benchmark_v2.json").read_text(encoding="utf-8"))["questions"]
        item = next(row for row in public if row["id"] == "D20")
        card = self.catalog.get_metric("loan_suc_order_cnt")
        checklist = model_checklist(card)
        reason = "用户明确采用经营日报口径，日报按日汇总所需笔数。"
        submission = {"type": "function", "id": "submit_1", "function": {
            "name": "submit_answer",
            "arguments": json.dumps({"sql": item["ground_truth_sql"], "table_choice_reason": reason}, ensure_ascii=False),
        }}
        caller = Mock(side_effect=[model_response(checklist), {"content": "", "tool_calls": [submission]}])
        result = run_query_v3(item["question"], llm_caller=caller, eval_mode=True)
        self.assertEqual(result["status"], "answered", result)
        self.assertEqual(result["checklist"]["requested_source"]["table"], daily)
        self.assertEqual(result["tool_trace"][-1]["arguments"]["table_choice_reason"], reason)
        trace = next(step for step in result["trace_steps"] if step["stage"] == "tool_loop")
        self.assertEqual(trace["table_choice_reason"], reason)
        card = self.catalog.get_metric("risk_m1_order_rate")
        fallback = json.loads(_initial_messages("按地区分析", model_checklist(card), DEFAULT_AS_OF, self.catalog)[-1]["content"])
        self.assertEqual(fallback["指标参考SQL"], [
            {"metric_id": card["metric_id"], "match": "exact", "sql": card["custom_sql"]},
        ])

    def test_default_all_and_explicit_phase1(self):
        card = self.catalog.get_metric("mkt_coupon_grant_cnt")
        question = "2026年" + card["name"]
        caller = Mock(return_value=model_response(model_checklist(card)))
        result = run_query_v3(question, llm_caller=caller, eval_mode=True)
        self.assertEqual(result["route"], "direct_metric", result)
        self.assertEqual(result["status"], "answered")
        self.assertIsNone(CatalogStore(scope="phase1").get_metric(card["metric_id"]))
        phase1 = run_query_v3(question, scope="phase1", llm_caller=caller, eval_mode=True)
        self.assertNotEqual(phase1["route"], "direct_metric")
        self.assertFalse(any(item.get("metric_id") == card["metric_id"]
                             for item in phase1["checklist"]["metrics"]))

    def test_distractor_metadata_limits_and_safe_path_ambiguity(self):
        candidate = {"name": "样本维度", "description": "用于核对关系和指标", "fields": {"loan_key": {}, "label": {}}}
        tables = {"sample_axis": candidate, "sample_other": candidate}
        main = "dwd_loan_application"
        edges = [relation("axis_join", main, "sample_axis", "loan_apply_id", "loan_key"),
                 relation("other_join", "sample_axis", "sample_other", "loan_key", "loan_key")]
        card = {"metric_id": "sample_count", "name": "样本计数", "metric_type": "atomic", "aggregation": "COUNT",
                "measure_expr": "loan_key", "source_table": "sample_axis", "primary_tables": ["sample_axis"]}
        with TemporaryDirectory() as directory:
            file = Path(directory) / "catalog.json"
            payload = {"tables": tables, "relations": edges, "metrics": [card]}
            file.write_text(json.dumps(payload), encoding="utf-8")
            data = load_distractor_catalog(file)
            catalog = CatalogStore(distractor_tables=data["tables"], distractor_relations=data["relations"],
                                   distractor_metrics=data["metrics"])
            self.assertEqual(catalog.get_metric("sample_count")["source_table"], "sample_axis")
            path, = catalog.find_join_paths([main, "sample_other"], max_hops=2, safe_only=True)
            self.assertEqual([edge["relation_id"] for edge in path["steps"]], ["axis_join", "other_join"])
            self.assertEqual(catalog.search("样本计数")["metrics"][0]["metric_id"], "sample_count")
            self.assertIsNone(self.catalog.get_metric("sample_count"))
            self.assertFalse(self.catalog.find_join_paths([main, "sample_axis"]))
            bad = dict(card, measure_expr="missing_field")
            for body, error in (
                (dict(payload, metrics=[bad]), "无效字段"),
                (dict(payload, relations=[relation("bad", main, "sample_axis", "missing_field", "loan_key")]), "未登记的列"),
                ({"tables": {f"test_{n}": candidate for n in range(301)}}, "300 张"),
                ({"tables": {"too_wide": {**candidate, "fields": {f"col_{n}": {} for n in range(201)}}}}, "200 个字段"),
            ):
                with self.subTest(error=error):
                    file.write_text(json.dumps(body), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, error):
                        load_distractor_catalog(file)
        ambiguous = [*edges, relation("another_join", main, "sample_other", "loan_apply_id", "loan_key")]
        options = {"metrics": [{"metric_id": "loan_suc_order_cnt"}], "group_by": [{"field": "sample_other.label"}]}
        for relations in (ambiguous, [dict(edge, fanout_risk=True) for edge in edges]):
            catalog = CatalogStore(distractor_tables=tables, distractor_relations=relations)
            with self.assertRaisesRegex(DirectCompilationError, "唯一安全关联路径"):
                compile_direct_metric(options, catalog)

    def test_search_cache_invalidated_by_catalog_change(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(CATALOG_DIR, root / "catalog", ignore=shutil.ignore_patterns("revisions", ".catalog_write.lock"))
            copied = root / "catalog"
            catalog = CatalogStore(copied)
            original = catalog._data["search_rows"]
            table = "dwd_loan_application"
            self.assertEqual(catalog.search("放款明细表", ("table",))["tables"][0]["table"], table)
            self.assertIs(catalog._data["search_rows"], original)
            editor = CatalogEditor(copied)
            editor.update_table_meta(table, {"name": "更新后的唯一记录名称"})
            found = catalog.search("更新后的唯一记录名称", ("table",))["tables"]
            self.assertIsNot(catalog._data["search_rows"], original)
            self.assertEqual(found[0]["table"], table)

    def test_220_table_search_under_30ms_and_direct_population_unchanged(self):
        main = self.catalog.get_table("dwd_loan_application")
        fields = {key: {name: deepcopy(field[name]) for name in ("type", "business_name", "short_aliases", "description")}
                  for key, field in main["fields"].items()}
        tables = {f"sample_summary_{index}": {
            "name": f"贷款信息汇总样本 {index}", "description": "按月核对贷款汇总金额、状态、发生日期和产品",
            "fields": fields,
        } for index in range(200)}
        with TemporaryDirectory() as directory:
            database_path = Path(directory) / "catalog.db"
            _create_test_db(DB_PATH, database_path, tables)
            with closing(sqlite3.connect(database_path)) as db, db:
                for index, name in enumerate(tables):
                    db.executemany(f'INSERT INTO "{name}" VALUES ({", ".join("?" for _ in fields)})',
                                   [tuple(f"样本{index}-{row}-{column}" if field["type"] == "TEXT" else index + row
                                          for column, field in enumerate(fields.values())) for row in range(12)])
            connector = _DistractorConnector(database_path, set(tables))
            catalog = _DistractorCatalog(db_connector=connector, distractor_tables=tables)
            self.assertEqual(len(catalog.get_scope_tables()), 220)
            self.assertEqual(catalog.get_field("sample_summary_1", next(iter(fields)))["table"], "sample_summary_1")
            elapsed = []
            for query in ("2026年贷款平均放款金额", "经营日报口径放款笔数", "放款金额", "优惠券"):
                started = perf_counter()
                candidates = catalog.search(query, top_k=10)
                elapsed.append((perf_counter() - started) * 1000)
                self.assertTrue(candidates["tables"], query)
            print(f"220 表检索实测最大耗时 {max(elapsed):.2f} 毫秒")
            self.assertLessEqual(max(elapsed), 30, elapsed)
            checklist = {"metrics": [{"metric_id": "loan_suc_amt"}]}
            self.assertEqual(self.run_metric(checklist, catalog=catalog)[1], self.run_metric(checklist)[1])
