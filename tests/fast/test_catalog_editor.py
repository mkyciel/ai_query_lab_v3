"""编辑测试只写临时目录中的目录副本。"""

import json
import shutil
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from catalog import editor as editor_module
from catalog.editor import CatalogEditor
from catalog.store import CatalogStore
from project_paths import CATALOG_DIR
from security_policy import core_sensitive_columns, sql_identifier


class CatalogEditorTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.catalog_dir = Path(directory.name) / "catalog"
        revisions = CATALOG_DIR / "revisions"
        initial = revisions / "rev_0000_init"
        shutil.copytree(initial, self.catalog_dir)
        shutil.copytree(initial, self.catalog_dir / "revisions" / initial.name)
        first = (revisions / "changelog.jsonl").read_bytes().splitlines(keepends=True)[0]
        (self.catalog_dir / "revisions" / "changelog.jsonl").write_bytes(first)
        shutil.copy2(CATALOG_DIR / "security_baseline.json", self.catalog_dir)
        self.editor = CatalogEditor(self.catalog_dir)
        self.entities = self.read("entities.json")
        self.table = self.entities["scopes"]["phase1"][0]
        fields = self.entities["tables"][self.table]["fields"]
        self.columns = [key for key, item in fields.items() if item["status"] == "active"]
        self.column, self.other = self.columns[:2]
        self.field_id = f"{self.table}.{self.column}"

    def read(self, name):
        return json.loads((self.catalog_dir / name).read_text(encoding="utf-8"))

    def metric(self, metric_id="editor_test_count", **patch_values):
        return {
            "metric_id": metric_id, "name": f"编辑治理测试指标 {metric_id}",
            "aliases": [], "primary_tables": [self.table], "source_table": self.table,
            "aggregation": "COUNT", "measure_expr": "*", "base_where": [],
            **patch_values,
        }

    def custom_relation(self, **patch_values):
        return {
            "relation_id": "editor_test_relation", "source": "custom",
            "from_table": self.table, "to_table": self.table,
            "join_columns": [{"from_column": self.column, "to_column": self.other}],
            "cardinality": "1:1", "label": "测试关联", **patch_values,
        }

    def test_snapshot_marks_phase1_review_and_protected_columns(self):
        snapshot = self.editor.get_governance_snapshot()
        phase1 = self.editor.get_governance_snapshot("phase1")
        self.assertEqual(snapshot["revision"], 0)
        self.assertEqual(len(snapshot["pending_review_fields"]), 115)
        self.assertEqual(len(phase1["pending_review_fields"]), 51)
        self.assertEqual(snapshot["catalog_stats"]["phase1_pending_review_fields"], 51)
        self.assertEqual(phase1["catalog_stats"]["fields"], 155)
        self.assertEqual(phase1["catalog_stats"]["metrics"], 66)
        self.assertEqual(snapshot["catalog_stats"]["metrics"], 95)
        self.assertTrue(all(row["phase1"] for row in phase1["pending_review_fields"]))
        priorities = [row["review_priority"] for row in snapshot["pending_review_fields"]]
        self.assertEqual(priorities, sorted(priorities, reverse=True))
        self.assertEqual(snapshot["core_sensitive_columns"], sorted(core_sensitive_columns()))
        self.assertTrue(any(field["is_core_sensitive"] for entry in snapshot["entities"]["tables"].values()
                            for field in entry["fields"].values()))
        with self.assertRaisesRegex(ValueError, "作用域"):
            self.editor.get_governance_snapshot("不存在")

    def test_current_snapshot_all_fields_reviewed_and_metrics_visible(self):
        editor = CatalogEditor(CATALOG_DIR)
        self.assertEqual(editor.get_governance_snapshot("phase1")["catalog_stats"]["metrics"], 69)
        snapshot = editor.get_governance_snapshot("all")
        self.assertEqual(snapshot["catalog_stats"]["metrics"], 98)
        self.assertEqual(snapshot["catalog_stats"]["pending_review_fields"], 0)

    def test_field_guards_and_live_reload(self):
        store = CatalogStore(self.catalog_dir)
        core_table, core_column = next(
            (table, column) for table, entry in self.entities["tables"].items()
            for column in entry["fields"] if column in core_sensitive_columns()
        )
        for patch_values in (
            {"status": "active"}, {"status": "deprecated"}, {"sensitive": False}, {"exposed": True},
        ):
            with self.subTest(patch=patch_values), self.assertRaisesRegex(ValueError, "核心敏感列"):
                self.editor.update_field(core_table, core_column, patch_values)
        for patch_values, message in (
            ({"nullable": False}, "只读"), ({"semantic_role": "不存在"}, "语义角色"),
            ({"status": "不存在"}, "状态"), ({"rollup_parent": "不存在"}, "没有登记字段"),
            ({"replaced_by": "不存在.字段"}, "没有登记表"),
        ):
            with self.subTest(patch=patch_values), self.assertRaisesRegex(ValueError, message):
                self.editor.update_field(self.table, self.column, patch_values)
        other_name = store.get_field(self.table, self.other)["business_name"]
        with self.assertRaisesRegex(ValueError, "重复"):
            self.editor.update_field(self.table, self.column, {"short_aliases": [other_name]})

        saved = self.editor.update_field(self.table, self.column, {
            "business_name": "治理验收专用名称", "short_aliases": ["治理验收专用短名"],
        }, mark_reviewed=True)
        self.assertEqual(saved["revision"], 1)
        self.assertTrue(store.reload_if_changed())
        field = store.get_field(self.table, self.column)
        self.assertEqual(field["business_name"], "治理验收专用名称")
        self.assertEqual(field["name_source"], "manual")
        self.assertEqual(field["review_status"], "approved")
        self.editor.update_field(self.table, self.column, {"status": "sensitive"})
        self.assertIsNone(store.get_field(self.table, self.column))

    def test_batch_atomicity_and_cross_table_reference(self):
        first = {"table": self.table, "column": self.column, "patch": {"description": "批量修改"}}
        second = {"table": self.table, "column": self.other, "mark_reviewed": True}
        with self.assertRaisesRegex(ValueError, "只读"):
            self.editor.batch_update_fields([first, {**second, "patch": {"type": "TEXT"}}])
        self.assertEqual(self.read("entities.json"), self.entities)
        other_table = next(name for name in self.entities["tables"] if name != self.table)
        target = next(iter(self.entities["tables"][other_table]["fields"]))
        qualified = f"{other_table}.{target}"
        first["patch"]["replaced_by"] = qualified
        change = self.editor.batch_update_fields([first, second])
        self.assertEqual(change["revision"], 1)
        self.assertEqual(len(self.editor.list_revisions()), 2)
        self.assertEqual(change["after"][self.field_id]["replaced_by"], qualified)
        store = CatalogStore(self.catalog_dir)
        self.assertEqual(store.get_field(self.table, self.other)["review_status"], "approved")
        self.assertEqual(store.get_field(self.table, self.column)["replaced_by_ref"], qualified)
        result = self.editor.preview_impact("field", qualified)
        self.assertTrue(any(item.get("field") == self.field_id for item in result["field_references"]))
        self.editor.update_field(self.table, self.column, {"replaced_by": None})
        self.assertNotIn("replaced_by_ref", store.get_field(self.table, self.column))

    def test_enum_and_cleaning_rule(self):
        values = {"a": {"label": "测试甲", "aliases": ["甲"]}, "b": {"label": "测试乙", "aliases": ["乙"]}}
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.editor.upsert_enum_values(self.table, self.column, {
                **values, "b": {"label": "测试乙", "aliases": ["甲"]},
            })
        with self.assertRaisesRegex(ValueError, "非空"):
            self.editor.upsert_enum_values(self.table, self.column, {"a": {"label": " "}})
        with self.assertRaisesRegex(ValueError, "没有登记字段"):
            self.editor.upsert_enum_values(self.table, "不存在", values)
        self.editor.upsert_enum_values(self.table, self.column, values)
        store = CatalogStore(self.catalog_dir)
        self.assertEqual(store.get_enum_and_cleaning(self.table, self.column)["enums"], values)
        rule = {"rule_id": "editor_test_rule", "table": self.table, "field": self.column, "mode": "expression"}
        for expression in ('trim("missing_editor_column")', "trim(", "1 FROM (SELECT 1)"):
            with self.subTest(expression=expression), self.assertRaises(ValueError):
                self.editor.upsert_cleaning_rule({**rule, "rule": expression})
        with self.assertRaisesRegex(ValueError, "模式无效"):
            self.editor.upsert_cleaning_rule({**rule, "mode": "regex", "pattern": "("})
        self.editor.upsert_cleaning_rule({**rule, "rule": f"trim({sql_identifier(self.column)})"})
        impact = self.editor.preview_impact("field", self.field_id)
        self.assertIn(rule["rule_id"], [item["rule_id"] for item in impact["cleaning_rules"]])
        self.assertEqual(self.editor.delete_cleaning_rule(rule["rule_id"])["before"]["table"], self.table)
        with self.assertRaisesRegex(ValueError, "没有登记清洗规则"):
            self.editor.delete_cleaning_rule(rule["rule_id"])

    def test_metric_preview_save_sql_and_security_failures(self):
        good = self.metric()
        preview = self.editor.preview_metric_sql(good)
        self.assertIn("COUNT(*)", preview["sql"])
        self.assertGreater(preview["value"], 0)
        self.assertEqual(len(self.editor.list_revisions()), 1)
        for overrides in (
            {"metric_id": "错误的编号"}, {"measure_expr": "missing_editor_column"},
            {"custom_sql": f'SELECT "missing_editor_column" FROM {sql_identifier(self.table)}'},
            {"custom_sql": "SELECT 1; SELECT 2"}, {"custom_sql": "SELECT 1 / 0"},
            {"custom_sql": "SELECT 1 AS a, 2 AS b"}, {"custom_sql": "DELETE FROM " + sql_identifier(self.table)},
            {"custom_sql": "SELECT no_such_editor_function()"},
            {"default_time_field": f"{self.table}.missing_editor_column"},
            {"primary_tables": ["missing_editor_table"]},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.editor.upsert_metric({**good, **overrides})
        core_table, core_column = next(
            (table, column) for table, entry in self.entities["tables"].items()
            for column in entry["fields"] if column in core_sensitive_columns()
        )
        query = f"SELECT COUNT({sql_identifier(core_column)}) FROM {sql_identifier(core_table)}"
        with self.assertRaisesRegex(ValueError, "受限列"):
            self.editor.upsert_metric({**good, "custom_sql": query})
        self.assertEqual(len(self.editor.list_revisions()), 1)
        self.editor.upsert_metric(good)
        store = CatalogStore(self.catalog_dir)
        self.assertEqual(store.get_metric(good["metric_id"])["last_preview_value"], preview["value"])

    def test_preview_preserves_existing_metric_modes(self):
        metrics = self.read("metrics.json")["metrics"]
        by_id = {row["metric_id"]: row for row in metrics}
        examples = [
            by_id["risk_open_principal_amt"],
            by_id["risk_fpd7_order_rate"],
            next(row for row in metrics if (row.get("custom_sql") or "").startswith("WITH RECURSIVE")),
            next(row for row in metrics if row.get("compose_mode") == "formula"),
        ]
        for row in examples:
            with self.subTest(metric_id=row["metric_id"]):
                result = self.editor.preview_metric_sql({"metric_id": row["metric_id"]})
                self.assertAlmostEqual(result["value"], row["last_preview_value"])
        self.assertEqual(len(self.editor.list_revisions()), 1)

    def test_metric_conflict_groups_dependencies_and_recompile(self):
        base = self.metric(aliases=["验收共享别名"])
        self.editor.upsert_metric(base)
        # 正式名称重名须拦截；不同正式名称允许共享别名（自动构成冲突组）
        with self.assertRaisesRegex(ValueError, "正式名称重复"):
            self.editor.upsert_metric(self.metric("another_editor_test", name=base["name"]))
        peer = self.metric("another_editor_test", name="验收对比指标", aliases=["验收共享别名"])
        self.editor.upsert_metric(peer)
        store = CatalogStore(self.catalog_dir)
        self.assertEqual(store.metric_conflict_group(base["metric_id"]), store.metric_conflict_group(peer["metric_id"]))
        self.assertIsNotNone(store.metric_conflict_group(base["metric_id"]))
        self.editor.delete_metric(peer["metric_id"])

        child = self.metric(
            "editor_test_ratio", metric_type="composite", compose_mode="ratio",
            numerator_id=base["metric_id"], denominator_id=base["metric_id"],
        )
        self.assertEqual(self.editor.preview_metric_sql(child)["value"], 1)
        self.editor.upsert_metric(child)
        saved_child = CatalogStore(self.catalog_dir).get_metric(child["metric_id"])
        self.assertEqual(saved_child["depends_on"], [base["metric_id"]])
        self.assertEqual(saved_child["answer_type"], "scalar_rate")
        formula = self.metric("editor_test_formula", metric_type="composite", compose_mode="formula",
                              formula="{" + child["metric_id"] + "} + 1")
        self.editor.upsert_metric(formula)
        self.assertEqual(self.editor.preview_metric_sql(formula)["value"], 2)
        with self.assertRaisesRegex(ValueError, "循环"):
            self.editor.upsert_metric({"metric_id": base["metric_id"], "depends_on": [formula["metric_id"]]})
        with self.assertRaisesRegex(ValueError, formula["metric_id"]):
            self.editor.delete_metric(base["metric_id"])
        update = self.editor.upsert_metric({"metric_id": base["metric_id"], "base_where": ["1 = 1"]})
        self.assertIn(formula["metric_id"], update["after"]["dependent_metrics"])
        self.assertIn("1 = 1", CatalogStore(self.catalog_dir).get_metric(child["metric_id"])["compiled_sql"])
        self.editor.delete_metric(formula["metric_id"])
        self.editor.delete_metric(child["metric_id"])
        self.editor.delete_metric(base["metric_id"])

    def test_relations_and_impact(self):
        physical = next(item for item in self.read("relations.json")["relations"] if item["source"] == "physical_fk")
        with self.assertRaisesRegex(ValueError, "物理外键"):
            self.editor.delete_relation(physical["relation_id"])
        with self.assertRaisesRegex(ValueError, "只读"):
            self.editor.upsert_relation({"relation_id": physical["relation_id"], "to_column": "不存在"})
        self.editor.upsert_relation({"relation_id": physical["relation_id"], "label": "已核验关联说明"})
        with self.assertRaisesRegex(ValueError, "生效区间"):
            self.editor.upsert_relation(self.custom_relation(relation_kind="temporal_scd2"))
        with self.assertRaisesRegex(ValueError, "没有登记字段"):
            self.editor.upsert_relation(self.custom_relation(join_columns=[
                {"from_column": self.column, "to_column": "不存在"},
            ]))
        relation = self.custom_relation()
        self.editor.upsert_relation(relation)
        self.editor.upsert_metric(self.metric(measure_expr=sql_identifier(self.column)))
        impact = self.editor.preview_impact("field", self.field_id)
        self.assertIn(relation["relation_id"], [item["relation_id"] for item in impact["relations"]])
        self.assertIn("editor_test_count", [item["metric_id"] for item in impact["metrics"]])
        self.editor.delete_relation(relation["relation_id"])

    def test_table_meta_and_source_alias_conflict(self):
        other = next(name for name in self.entities["tables"] if name != self.table)
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.editor.update_table_meta(self.table, {"source_aliases": [other]})
        with self.assertRaisesRegex(ValueError, "没有登记字段"):
            self.editor.update_table_meta(self.table, {"default_time_field": "不存在"})
        with self.assertRaisesRegex(ValueError, "只读"):
            self.editor.update_table_meta(self.table, {"table": other})
        self.editor.update_table_meta(self.table, {
            "name": "表说明验收", "description": "新说明", "source_aliases": ["测试目录表来源"],
            "search_aliases": ["治理检索名"], "default_time_field": self.column,
        })
        table = CatalogStore(self.catalog_dir).get_table(self.table)
        self.assertEqual(table["name"], "表说明验收")
        self.assertEqual(table["default_time_field"], self.column)

    def test_revision_history_rollback_and_hot_reload(self):
        store = CatalogStore(self.catalog_dir)
        initial_dir = self.catalog_dir / "revisions" / "rev_0000_init"
        initial = {path.name: path.read_bytes() for path in initial_dir.iterdir()}
        first = self.editor.update_field(self.table, self.column, {"description": "第一版"})
        first_dir = initial_dir.parent / first["revision_id"]
        first_contents = {path.name: path.read_bytes() for path in first_dir.iterdir()}
        self.assertEqual(first_contents.keys(), initial.keys())
        self.editor.update_field(self.table, self.column, {"description": "第二版"})
        self.assertEqual(store.get_field(self.table, self.column)["description"], "第二版")
        restored = self.editor.rollback_revision(first["revision_id"])
        self.assertEqual(restored["revision"], 3)
        self.assertEqual(store.get_field(self.table, self.column)["description"], "第一版")
        for name, content in first_contents.items():
            self.assertEqual((self.catalog_dir / name).read_bytes(), content)
        factory = self.editor.rollback_revision("rev_0000_init")
        self.assertEqual(factory["revision"], 4)
        self.assertEqual(self.editor.get_governance_snapshot()["revision"], 4)
        for name, content in initial.items():
            self.assertEqual((self.catalog_dir / name).read_bytes(), content)
            self.assertEqual((initial_dir / name).read_bytes(), content)
            self.assertEqual((initial_dir.parent / factory["revision_id"] / name).read_bytes(), content)
        history = self.editor.list_revisions()
        self.assertEqual([row["revision"] for row in history], [4, 3, 2, 1, 0])
        self.assertEqual(history[-1]["revision_id"], "rev_0000_init")
        self.assertEqual(history[0]["target_type"], "rollback")
        self.assertIn("entities", history[0]["before"])
        self.assertIn("entities", history[0]["after"])
        with self.assertRaisesRegex(ValueError, "找不到"):
            self.editor.rollback_revision("../rev_0000_init")

    def test_write_and_rollback_hold_cross_process_lock_during_validation(self):
        validate = self.editor._validate_for_save
        probe = """
import fcntl
import sys

with open(sys.argv[1], 'rb') as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)
    sys.exit(1)
"""

        def validate_while_locked(data):
            subprocess.run([sys.executable, "-c", probe, str(self.catalog_dir / ".catalog_write.lock")],
                           check=True, timeout=5)
            validate(data)

        with patch.object(self.editor, "_validate_for_save", side_effect=validate_while_locked) as check:
            self.editor.update_field(self.table, self.column, {"description": "锁内保存"})
            self.editor.rollback_revision("rev_0000_init")
        self.assertEqual(check.call_count, 2)
        self.assertEqual(self.read("entities.json"), self.entities)

    def test_rollback_staging_failure_keeps_current_revision(self):
        saved = self.editor.update_field(self.table, self.column, {"description": "当前版本"})
        current = self.read("entities.json")
        with patch.object(self.editor, "_stage_snapshot", side_effect=OSError("模拟暂存失败")):
            with self.assertRaisesRegex(ValueError, "无法恢复版本"):
                self.editor.rollback_revision("rev_0000_init")
        self.assertEqual(self.read("entities.json"), current)
        self.assertEqual(self.editor.list_revisions()[0]["revision_id"], saved["revision_id"])

    def test_publish_failure_and_concurrent_editors(self):
        log = (self.catalog_dir / "revisions" / "changelog.jsonl").resolve()
        write = editor_module._atomic_write

        def fail_on_changelog(path, content):
            if path == log:
                raise OSError("模拟日志写入失败")
            return write(path, content)

        with patch.object(editor_module, "_atomic_write", side_effect=fail_on_changelog):
            with self.assertRaisesRegex(ValueError, "已恢复"):
                self.editor.update_field(self.table, self.column, {"description": "未能保存"})
        self.assertEqual(self.read("entities.json"), self.entities)
        self.assertEqual(len(self.editor.list_revisions()), 1)
        self.assertEqual(len(list(log.parent.glob("rev_*"))), 1)

        def save(column):
            editor = CatalogEditor(self.catalog_dir)
            return editor.update_field(self.table, column, {"description": "并发保存"})["revision"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(save, (self.column, self.other))), [1, 2])
        fields = self.read("entities.json")["tables"][self.table]["fields"]
        self.assertEqual(fields[self.column]["description"], "并发保存")
        self.assertEqual(fields[self.other]["description"], "并发保存")
