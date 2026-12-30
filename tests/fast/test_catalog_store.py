from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from catalog import CatalogStore
from db_connector import SQLiteConnector
from project_paths import CATALOG_DIR
from tools.build_unified_catalog import write_json
from tools.migrate_catalog_v2 import FILES, migrate


class TestCatalogStore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = CatalogStore(scope="phase1")

    def copy_catalog(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name) / "catalog"
        revisions = CATALOG_DIR / "revisions"
        initial = revisions / "rev_0000_init"
        shutil.copytree(initial, directory)
        data = migrate({key: json.loads((directory / name).read_bytes()) for key, name in FILES.items()})
        for key, name in FILES.items():
            write_json(directory / name, data[key])
        shutil.copytree(initial, directory / "revisions" / initial.name)
        first = (revisions / "changelog.jsonl").read_bytes().splitlines(keepends=True)[0]
        (directory / "revisions" / "changelog.jsonl").write_bytes(first)
        shutil.copy2(CATALOG_DIR / "security_baseline.json", directory)
        return directory

    def test_catalog_structure_and_phase1_counts(self):
        entities = json.loads((CATALOG_DIR / "revisions/rev_0000_init/entities.json").read_text(encoding="utf-8"))
        self.assertEqual(entities["revision"], 1)
        self.assertEqual(len(self.store.get_scope_tables()), 7)
        self.assertEqual(len(self.store.get_scope_tables("all")), 20)
        counts = {}
        for scope, tables in entities["scopes"].items():
            fields = [field for name in tables for field in entities["tables"][name]["fields"].values()]
            counts[scope] = Counter(field["review_status"] for field in fields)
            self.assertEqual(sum(counts[scope].values()), 155 if scope == "phase1" else 368)
        self.assertEqual(counts["phase1"]["pending_review"], 51)
        self.assertEqual(counts["all"], {"auto_ok": 223, "pending_review": 115, "inactive": 30})
        self.assertEqual(len(self.store.list_metrics()), 69)
        self.assertEqual(len(self.store.list_metrics("all")), 98)

        product = self.store.get_field("dim_loan_product", "product_id")
        self.assertIn("product_type", product["description"])
        self.assertNotIn("rollup_parent", product)
        snapshot = CATALOG_DIR / "revisions/rev_0000_init"
        for name in ("entities.json", "relations.json", "metrics.json", "enums_and_cleaning.json",
                     "policies_and_rules.json", "handbook.md"):
            self.assertTrue((snapshot / name).is_file(), name)
        changelog = CATALOG_DIR / "revisions/changelog.jsonl"
        first = json.loads(changelog.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(first["snapshot"], "rev_0000_init")

    def test_manual_field_preserved_and_reloaded(self):
        directory = self.copy_catalog()
        snapshot = directory / "revisions/rev_0000_init/entities.json"
        initial = snapshot.read_bytes()
        store = CatalogStore(directory)
        path = directory / "entities.json"
        entities = json.loads(path.read_text(encoding="utf-8"))
        field = entities["tables"]["dwd_user_info"]["fields"]["user_id"]
        field.update(business_name="人工业务名", aliases=["人工别名"], review_status="approved")
        write_json(path, entities)
        self.assertTrue(store.reload_if_changed())
        self.assertEqual(store.get_field("dwd_user_info", "user_id")["business_name"], "人工业务名")
        result = CatalogStore(directory).get_field("dwd_user_info", "user_id")
        self.assertEqual(result, {**field, "sensitive": False, "exposed": True})
        self.assertEqual(snapshot.read_bytes(), initial)

    def test_invalid_catalog_reports_filename_and_recovers(self):
        directory = self.copy_catalog()
        store = CatalogStore(directory)
        path = directory / "relations.json"
        contents = path.read_text(encoding="utf-8")
        path.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "目录文件 relations.json"):
            store.list_tables()
        path.write_text(contents, encoding="utf-8")
        self.assertEqual(len(store.list_tables()), 20)

    def test_sensitive_fields_hidden_and_deprecated_fields_identified(self):
        table = self.store.get_table("dwd_user_info")
        self.assertNotIn("phone_masked", table["fields"])
        self.assertIsNone(self.store.get_field("dwd_user_info", "phone_masked"))
        self.assertTrue(any(field["column"] == "reg_dt_legacy" for field in table["deprecated_fields"]))
        enums = self.store.get_enum_and_cleaning("dwd_user_info", "gender")
        self.assertEqual(enums["enums"]["male"]["label"], "男")
        self.assertEqual(enums["cleaning_rules"][0]["fallback"], "unknown")

    def test_bfs_temporal_and_fanout(self):
        pair = ["dwd_credit_application", "dwd_user_risk_level_hist"]
        route, = self.store.find_join_paths(pair)
        edge, = route["steps"]
        self.assertEqual(edge["relation_kind"], "temporal_scd2")
        self.assertEqual(edge["join_columns"], [{"from_column": "user_id", "to_column": "user_id"}])
        self.assertEqual(edge["cardinality"], "N:1")
        self.assertTrue(edge["fanout_risk"])
        self.assertIn(edge["fanout_note"], route["fanout_warnings"])
        self.assertEqual(route["scd2_rules"][0]["valid_interval"]["valid_from"], "valid_from")
        self.assertFalse(route["scd2_rules"][0]["valid_interval"]["to_inclusive"])
        reverse, = self.store.find_join_paths(pair[::-1])
        reverse_rule, = reverse["scd2_rules"]
        self.assertEqual(reverse_rule["time_table"], pair[0])
        self.assertEqual(reverse_rule["valid_interval_table"], pair[1])
        self.assertFalse(self.store.find_join_paths(pair, max_hops=0))
        longer = ["dwd_user_risk_level_hist", "dwd_repay_schedule"]
        self.assertFalse(self.store.find_join_paths(longer, max_hops=1))
        route, = self.store.find_join_paths(longer, max_hops=2)
        self.assertEqual(len(route["steps"]), 2)

    def test_memory_only_distractors(self):
        path = CATALOG_DIR / "entities.json"
        original = path.read_bytes()
        name = "test_distractor"
        fake = {"table": name, "name": "干扰示例", "fields": {}}
        isolated = CatalogStore(scope="phase1", distractor_tables={name: fake})
        self.assertIn(name, isolated.get_scope_tables())
        fake["name"] = "外部变更"
        self.assertEqual(isolated.get_table(name)["name"], "干扰示例")
        self.assertEqual(isolated.search("干扰示例")["tables"][0]["table"], name)
        self.assertNotIn(name, self.store.get_scope_tables())
        self.assertEqual(path.read_bytes(), original)

    def test_latest_dates_and_cache(self):
        connector = SQLiteConnector()
        store = CatalogStore(db_connector=connector, scope="phase1")
        with patch.object(connector, "get_table_max_dates", wraps=connector.get_table_max_dates) as query:
            dates = store.get_table_max_dates()
            self.assertEqual(dates["dwd_loan_application"], "2026-12-31")
            self.assertEqual(dates["dwd_repay_schedule"], "2027-01-15")
            self.assertIsNone(dates["dwd_user_risk_level_hist"])
            all_dates = CatalogStore().get_table_max_dates()
            for table in ("dim_loan_product", "dim_loan_pricing_tier", "dwd_user_city_level_hist"):
                self.assertIsNone(all_dates[table], table)
            dates["dwd_repay_schedule"] = None
            self.assertEqual(store.get_table_max_dates()["dwd_repay_schedule"], "2027-01-15")
            query.assert_called_once()
            self.assertEqual(store.get_table_max_dates("2027-01-01")["dwd_repay_schedule"], "2027-01-01")
            self.assertEqual(query.call_count, 2)

    def test_metric_term_check(self):
        check = self.store.check_term_in_metric_definition
        self.assertTrue(check("loan_suc_amt", "成功放款")["covered"])
        for kw in ({}, {"field": "term_months", "value": "12"}):
            self.assertFalse(check("loan_suc_amt", "12期", **kw)["covered"])
        self.assertIn("base_where", check("loan_suc_amt", "已放款", "loan_status", "已放款")["evidence"])
        self.assertFalse(check("loan_suc_amt", "未放款", "loan_status", "拒绝")["covered"])
        outcome = check("credit_to_loan_user_rate", "已放款", "dwd_loan_application.loan_status", "已放款")
        self.assertTrue(outcome["covered"])

    def test_catalog_and_policy_search(self):
        self.assertEqual(self.store.search("dwd_loan_application")["tables"][0]["table"], "dwd_loan_application")
        self.assertIn("授信通过率", self.store.search("过件率")["metrics"][0]["aliases"])
        self.assertIn("DOC-1.4", {chunk["doc_id"] for chunk in self.store.search_policy_docs("到卡")})
        self.assertEqual(self.store.search_policy_docs("成熟观察期", 1)[0]["doc_id"], "DOC-1.9")
        self.assertEqual(self.store.search_policy_docs("  "), [])
