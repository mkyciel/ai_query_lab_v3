"""核对精简目录的落盘格式、编辑事务和运行时兼容视图。"""
import json
import sqlite3
import subprocess
import sys
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from app import RequestError, Workbench
from catalog.editor import CatalogEditor
from catalog.store import CatalogStore, infer_time_grain, is_business_time
from db_connector import SQLiteConnector
from engine.direct_compiler import _cleaned_column, _current_as_of, _filter_sql
from intake_router import analyze_and_route
from project_paths import CATALOG_DIR, DEFAULT_AS_OF
from tools.bootstrap_catalog import bootstrap_catalog
from tools.migrate_catalog_v2 import FILES, REMOVED_FIELDS, REMOVED_RELATIONS, migrate
from verifier import verify_before_delivery


def read_assets(directory):
    return {key: json.loads((directory / name).read_bytes()) for key, name in FILES.items()}


class MetadataV2Tests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "catalog"
        database = self.root / "data.db"
        with sqlite3.connect(database) as db:
            db.executescript("""
                CREATE TABLE observations (identifier INTEGER, observed_on DATE, category TEXT, etl_loaded_at TEXT);
                CREATE TABLE samples (sample_id INTEGER PRIMARY KEY, cycle TEXT, sample_category TEXT);
                INSERT INTO observations VALUES (1, '2029-01-02', ' SAMP ', '2030-02-01T12:59:00Z'),
                    (2, '2029-02-09', 'sample', '2030-02-01T12:59:00Z'),
                    (3, '2029-02-10', 'unrecognized', '2030-02-01T12:59:00Z');
                INSERT INTO samples VALUES (1, '2029-02', 'samp'), (2, '2029-03', 'sample');
            """)
        self.connector = SQLiteConnector(database)
        bootstrap_catalog(self.connector, self.path)
        self.editor = CatalogEditor(self.path, self.connector)
        self.store = CatalogStore(self.path, self.connector)

    def test_shipped_assets_are_idempotent_and_compact(self):
        data = read_assets(CATALOG_DIR)
        self.assertEqual(data, migrate(data))
        factory = read_assets(CATALOG_DIR / "revisions" / "rev_0000_init")
        migrated = migrate(factory)
        self.assertNotEqual(factory, migrated)
        self.assertEqual(migrated, migrate(migrated))
        expected = {"foreign_key_1n": 30, "temporal_scd2": 16, "dws_aggregation": 4}
        relations = data["relations"]["relations"]
        self.assertEqual(Counter(row["relation_kind"] for row in relations), expected)
        self.assertTrue(all(not REMOVED_RELATIONS & row.keys() for row in relations))
        refs = Counter()
        for entry in data["entities"]["tables"].values():
            self.assertFalse({"class_id", "source_aliases", "search_aliases", "field_relationships"} & entry.keys())
            self.assertFalse("active_terms" in (entry.get("validity_interval") or {}))
            self.assertTrue(all(isinstance(note["text"], str) for note in entry["notes"]))
            for field in entry["fields"].values():
                self.assertFalse(REMOVED_FIELDS & field.keys())
                if identifier := field.get("enum_dict_id"):
                    refs[identifier] += 1
        dictionaries = data["values"]["enum_dicts"]
        self.assertEqual((sum(refs.values()), len(dictionaries)), (101, 53))
        self.assertEqual(set(refs), dictionaries.keys())
        self.assertGreater(sum(count for count in refs.values() if count > 1), 50)
        for rule in data["values"]["cleaning_rules"]:
            self.assertFalse({"table", "field", "rule", "dirty_examples", "query_only_aliases", "pattern", "guidance"}
                             & rule.keys())
            for target in rule["targets"]:
                field = data["entities"]["tables"][target["table"]]["fields"][target["field"]]
                entries = dictionaries[field["enum_dict_id"]]["values"]
                for dirty, code in rule["value_map"].items():
                    self.assertNotIn(dirty, entries[code]["aliases"])
        self.assertFalse({"intent_examples", "attribution_guidance", "latest_date_roles"} & data["policies"].keys())
        self.assertTrue(all("color" not in domain for domain in data["policies"]["domains"]))
        script = Path(__file__).resolve().parents[2] / "tools" / "migrate_catalog_v2.py"
        original = {name: (self.path / name).read_bytes() for name in FILES.values()}
        for _ in range(2):
            subprocess.run([sys.executable, str(script), "--catalog-dir", str(self.path)], capture_output=True, check=True)
        self.assertEqual(original, {name: (self.path / name).read_bytes() for name in FILES.values()})

    def test_relation_migration_deduplicates_pairs_and_preserves_standalone_reverse_fk(self):
        forward = {"relation_id": "paired", "from_table": "samples", "to_table": "observations",
                   "relation_kind": "foreign_key_1n", "source": "custom", "cardinality": "1:N",
                   "join_columns": [{"from_column": "sample_id", "to_column": "identifier"},
                                    {"from_column": "sample_category", "to_column": "category"}]}
        reverse = {**forward, "relation_id": "paired_reverse", "from_table": "observations",
                   "to_table": "samples", "cardinality": "N:1",
                   "join_columns": [{"from_column": "category", "to_column": "sample_category"},
                                    {"from_column": "identifier", "to_column": "sample_id"}]}
        standalone = {**reverse, "relation_id": "standalone", "note": "独立登记",
                      "join_columns": [{"from_column": "observed_on", "to_column": "cycle"},
                                       {"from_column": "identifier", "to_column": "sample_id"}]}
        original = {"relations": [reverse, standalone, forward]}
        canonical = {**standalone, "from_table": "samples", "to_table": "observations", "cardinality": "1:N",
                     "join_columns": [{"from_column": "cycle", "to_column": "observed_on"},
                                      {"from_column": "sample_id", "to_column": "identifier"}]}
        expected = {"relations": [canonical, forward]}
        data = read_assets(self.path)
        self.assertEqual(migrate({**data, "relations": original})["relations"], expected)

    def test_relation_migration_preserves_source_and_merges_reverse_notes(self):
        forward = {
            "relation_id": "pair", "from_table": "samples", "to_table": "observations",
            "relation_kind": "foreign_key_1n", "source": "physical_fk", "cardinality": "1:N",
            "join_columns": [{"from_column": "sample_id", "to_column": "identifier"}],
            "note": "正向说明",
        }
        reverse = {**forward, "relation_id": "inverse", "from_table": "observations",
                   "to_table": "samples", "cardinality": "N:1", "note": "反向补充",
                   "join_columns": [{"from_column": "identifier", "to_column": "sample_id"}]}
        custom = {**reverse, "relation_id": "custom_inverse", "source": "custom", "note": "自建说明"}
        covered = {**reverse, "relation_id": "covered", "note": "正向说明"}
        data = {**read_assets(self.path), "relations": {"relations": [custom, reverse, covered, forward]}}
        migrated = migrate(data)
        rows = {row["relation_id"]: row for row in migrated["relations"]["relations"]}
        self.assertEqual(rows, {
            "pair": {**forward, "note": "正向说明。反向补充"},
            "custom_inverse": {**forward, "relation_id": "custom_inverse", "source": "custom", "note": "自建说明"},
        })
        self.assertEqual(migrate(migrated), migrated)

    def test_rollback_normalizes_relations_in_legacy_and_compact_snapshots(self):
        saved = self.editor.update_table_meta("observations", {"description": "待恢复的版本"})
        revision = saved["revision_id"]
        snapshot = self.path / "revisions" / revision
        reverse = {"relation_id": "standalone", "from_table": "observations", "to_table": "samples",
                   "relation_kind": "foreign_key_1n", "source": "custom", "cardinality": "N:1",
                   "join_columns": [{"from_column": "identifier", "to_column": "sample_id"}]}
        (snapshot / FILES["relations"]).write_text(json.dumps({"relations": [reverse]}), encoding="utf-8")
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    entities = read_assets(snapshot)["entities"]
                    for table in entities["tables"].values():
                        for field in table["fields"].values():
                            field.pop("enum_dict_id", None)
                    (snapshot / FILES["entities"]).write_text(json.dumps(entities), encoding="utf-8")
                    (snapshot / FILES["values"]).write_text('{"enums": {}, "cleaning_rules": []}', encoding="utf-8")
                self.editor.rollback_revision(revision)
                restored, = read_assets(self.path)["relations"]["relations"]
                self.assertEqual(restored, {**reverse, "from_table": "samples", "to_table": "observations",
                                            "cardinality": "1:N",
                                            "join_columns": [{"from_column": "sample_id", "to_column": "identifier"}]})

    def test_relation_source_is_immutable_on_update(self):
        created = self.editor.upsert_relation({
            "from_table": "samples", "to_table": "observations", "relation_kind": "foreign_key_1n",
            "cardinality": "1:N", "join_columns": [{"from_column": "sample_id", "to_column": "identifier"}],
        })
        identifier = created["target_id"]
        for source, replacement in (("custom", "physical_fk"), ("physical_fk", "custom")):
            with self.subTest(source=source):
                path = self.path / FILES["relations"]
                data = read_assets(self.path)["relations"]
                data["relations"][0]["source"] = source
                path.write_text(json.dumps(data), encoding="utf-8")
                before = path.read_bytes()
                with self.assertRaisesRegex(ValueError, "来源"):
                    self.editor.upsert_relation({"relation_id": identifier, "source": replacement})
                self.assertEqual(path.read_bytes(), before)
                self.editor.upsert_relation({"relation_id": identifier, "source": source, "note": "允许更新说明"})
                self.assertEqual(read_assets(self.path)["relations"]["relations"][0]["source"], source)

    def test_visible_fk_direction_and_temporal_boundaries(self):
        data = CatalogEditor().get_governance_snapshot()
        store = CatalogStore()
        official = data["relations"]["relations"]
        runtime = store._data["relations"]["relations"]
        self.assertEqual(len(runtime), 80)
        for row in official:
            if row["relation_kind"] == "foreign_key_1n":
                left, right = row["from_table"], row["to_table"]
                self.assertEqual(row["cardinality"], "1:N")
                reverse = next(edge for edge in runtime if edge["relation_id"] == row["relation_id"] + "__reverse")
                self.assertEqual((reverse["from_table"], reverse["to_table"], reverse["cardinality"]), (right, left, "N:1"))
                self.assertFalse(reverse["fanout_risk"])
                self.assertEqual(reverse["join_columns"], [
                    {"from_column": pair["to_column"], "to_column": pair["from_column"]} for pair in row["join_columns"]
                ])
            elif row["relation_kind"] == "temporal_scd2":
                interval = store.get_table(row["to_table"])["validity_interval"]
                self.assertEqual(row["target_validity_interval"], interval)
                live = next(edge for edge in runtime if edge["relation_id"] == row["relation_id"])
                self.assertEqual(live["valid_interval"], interval)
                self.assertTrue(live["fanout_risk"])

    def test_enum_crud_reference_protection_and_multitarget_cleaning(self):
        targets = [{"table": "observations", "field": "category"}, {"table": "samples", "field": "sample_category"}]
        identifier = "sample_dictionary"
        workbench = Workbench(self.editor, self.root)
        prefix = "/api/v3/metadata/"
        payload = {"dict_id": identifier, "name": "共享分类", "values": {"sample": {"label": "样本", "aliases": ["样件"]}}}
        workbench.write(prefix + "enum-dicts/upsert", payload)
        for rule in self.editor.get_governance_snapshot()["values"]["cleaning_rules"]:
            self.editor.delete_cleaning_rule(rule["rule_id"])
        for target in targets:
            self.editor.update_field(target["table"], target["field"], {"enum_dict_id": identifier})
        blocked = workbench.write(prefix + "enum-dicts/delete", {"dict_id": identifier})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["used_by"], targets)
        snapshot = self.editor.get_governance_snapshot()
        self.assertEqual(snapshot["values"]["enum_dicts"][identifier]["used_by"], targets)
        workbench.write(prefix + "enum-dicts/upsert", {**payload, "name": "更新后的共享分类"})
        created = self.editor.upsert_cleaning_rule({
            "mode": "enum_case_map", "targets": targets,
            "value_map": [{"dirty": "samp", "code": "sample"}, {"dirty": " SAMP ", "code": "sample"}],
        })
        self.assertTrue(created["target_id"].startswith("clean_"))
        for target, expected in zip(targets, (2, 2)):
            table, field = target["table"], target["field"]
            info = self.store.get_enum_and_cleaning(table, field)
            self.assertEqual(info["enums"], payload["values"])
            predicate = _filter_sql(_cleaned_column(field, info), {"operator": "=", "value": "样件"}, info)
            sql = f"SELECT COUNT(*) FROM {table} WHERE {predicate}"
            result = self.connector.execute_readonly(sql)
            self.assertEqual(result["rows"], [[expected]])
            checklist = {"metrics": [{"raw_text": "记录数"}]}
            reviewed = verify_before_delivery(checklist, sql, result, self.store, self.connector)
            self.assertTrue(reviewed["passed"], reviewed["issues"])
            raw = f"SELECT COUNT(*) FROM {table} WHERE {field} = 'sample'"
            failure = verify_before_delivery(checklist, raw, None, self.store, self.connector)
            self.assertIn("V7", {issue["rule_id"] for issue in failure["issues"]})
        rule_id = created["target_id"]
        self.editor.upsert_cleaning_rule({
            "rule_id": rule_id, "mode": "expression", "expression": "upper(trim(category))",
        })
        for table, field in (("observations", "category"), ("samples", "sample_category")):
            info = self.store.get_enum_and_cleaning(table, field)
            cleaned = _cleaned_column(field, info)
            result = self.connector.execute_readonly(f"SELECT {cleaned} FROM {table} LIMIT 1")
            self.assertEqual(result["rows"], [["SAMP"]])
        self.editor.delete_cleaning_rule(rule_id)
        for target in targets:
            self.editor.update_field(target["table"], target["field"], {"enum_dict_id": None})
        self.assertTrue(workbench.write(prefix + "enum-dicts/delete", {"dict_id": identifier})["ok"])

    def test_empty_period_and_time_sampling(self):
        for period in (None, {}):
            self.editor.update_strategy("domains_and_period", {"business_period": period})
            self.assertEqual(self.store.effective_period(), {"start_date": "2029-01-02", "end_date": "2029-03-01"})
            self.assertEqual(_current_as_of(self.store), "2029-03-01")
            info = self.editor.get_governance_snapshot()
            self.assertEqual(info["effective_period"], self.store.effective_period())
            self.assertEqual(info["domains_and_period"]["business_period"], period)
            self.assertTrue(info["readonly_enforced"])
            self.assertGreater(info["sql_timeout_seconds"], 0)
            self.assertGreater(info["max_fetch_rows"], 0)
        technical = self.store.get_field("observations", "etl_loaded_at")
        self.assertTrue(technical["is_technical_time"])
        self.assertFalse(is_business_time(technical))
        for table, field, expected in (
            ("observations", "observed_on", "date"), ("observations", "etl_loaded_at", "timestamp"),
            ("samples", "cycle", "month"), ("observations", "category", None),
        ):
            self.assertEqual(infer_time_grain(self.connector, table, field), expected)
            workbench = Workbench(self.editor, self.root)
            self.assertEqual(workbench.write("/api/v3/metadata/infer-time-grain",
                                             {"table": table, "column": field})["time_grain"], expected)
        empty = Mock(wraps=self.connector)
        empty.execute_readonly.return_value = {"rows": [[None, None]]}
        self.store.db_connector = empty
        self.editor.update_strategy("domains_and_period", {"business_period": None})
        self.assertEqual(_current_as_of(self.store), DEFAULT_AS_OF)

    def test_primary_key_and_field_state_are_single_source(self):
        self.editor.update_field("observations", "identifier", {"primary_key": True})
        self.assertEqual(self.store.get_table("observations")["primary_key"], ["identifier"])
        with self.assertRaisesRegex(ValueError, "只读"):
            self.editor.update_table_meta("observations", {"primary_key": ["category"]})
        with self.assertRaisesRegex(ValueError, "物理主键"):
            self.editor.update_field("samples", "sample_id", {"primary_key": False})
        self.editor.update_field("observations", "category", {"status": "hidden"})
        self.assertIsNone(self.store.get_field("observations", "category"))
        self.editor.update_field("observations", "category", {"status": "deprecated", "description": "请改用其他列"})
        field = self.store.get_field("observations", "category")
        self.assertTrue(field["exposed"])
        self.assertFalse(field["sensitive"])
        result = verify_before_delivery({}, "SELECT category FROM observations", None, self.store, self.connector)
        self.assertIn("请改用其他列", result["retry_prompt"])

    def test_intent_routes_do_not_require_deleted_strategy_assets(self):
        workbench = Workbench(self.editor, self.root)
        for operation in ("intent-examples", "attribution-guidance"):
            with self.assertRaises(RequestError):
                workbench.write(f"/api/v3/metadata/{operation}", {})
        for intent, route in (("policy_qa", "policy_qa"), ("attribution_analysis", "attribution_loop"),
                              ("data_query", "tool_loop")):
            with self.subTest(intent=intent):
                caller = Mock(return_value={"content": json.dumps({"intent": intent})})
                self.assertEqual(analyze_and_route("核对样本说明", self.store, llm_caller=caller)["route"], route)
