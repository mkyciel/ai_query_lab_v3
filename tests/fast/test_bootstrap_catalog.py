"""合成外部库冷启动目录测试。"""
import json
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from catalog.editor import CatalogEditor
from catalog.store import CatalogStore
from db_connector import QueryTimeoutError, SQLiteConnector
from tools.bootstrap_catalog import bootstrap_catalog


class RecordingConnector(SQLiteConnector):
    def __init__(self, path, *, timeout_table=False):
        super().__init__(path)
        self.calls = []
        self.timeout_table = timeout_table

    def execute_readonly(self, sql, params=None, **kwargs):
        self.calls.append((sql, kwargs))
        if self.timeout_table and 'FROM "publications"' in sql:
            raise QueryTimeoutError("抽样超时")
        return super().execute_readonly(sql, params, **kwargs)


class BootstrapCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "library.db"
        self.output = self.root / "catalog"
        with sqlite3.connect(self.db_path) as connection:
            connection.executescript("""
                CREATE TABLE collections (shelf_id INTEGER, location_id INTEGER,
                    display_name TEXT, PRIMARY KEY (shelf_id, location_id));
                CREATE TABLE publications (publication_id INTEGER PRIMARY KEY, shelf_id INTEGER NOT NULL,
                    location_id INTEGER NOT NULL, format_code TEXT COLLATE NOCASE, cover_type TEXT,
                    listed_date DATE NOT NULL, quantity_count INTEGER DEFAULT 1,
                    FOREIGN KEY (shelf_id, location_id) REFERENCES COLLECTIONS);
                CREATE TABLE receipts (receipt_id INTEGER PRIMARY KEY, event_at DATETIME NOT NULL);
                CREATE TABLE receipt_items (receipt_id INTEGER PRIMARY KEY REFERENCES receipts,
                    publication_id INTEGER NOT NULL REFERENCES publications(PUBLICATION_ID), item_amount REAL NOT NULL);
                INSERT INTO collections VALUES (1, 1, '北馆');
                INSERT INTO publications VALUES
                    (1, 1, 1, 'Hardback', 'Plain', '2025-01-01', 1),
                    (2, 1, 1, ' HARDBACK ', 'Plain', '2025-01-01', 1),
                    (3, 1, 1, 'hardback', 'Plain', '2025-01-01', 1),
                    (4, 1, 1, 'ebook', 'Digital', '2025-01-01', 1);
            """)
            connection.execute("UPDATE publications SET format_code = ? WHERE publication_id = 4", ("\tEBOOK\n",))
            connection.executemany(
                "INSERT INTO publications VALUES (?, 1, 1, 'ebook', ?, '2025-01-01', 1)",
                ((index, f"独立封面{index}") for index in range(5, 36)),
            )
        self.connector = RecordingConnector(self.db_path)

    def test_catalog_is_read_only_searchable_and_editor_ready(self):
        before = self.db_path.read_bytes()
        summary = bootstrap_catalog(self.connector, self.output, as_of="2025-02-01",
                                    comments={"publications.format_code": {"business_name": "出版形式"}})
        self.assertEqual(before, self.db_path.read_bytes())
        self.assertEqual(summary["table_count"], 4)
        self.assertEqual(set(summary["files"]), {path.name for path in self.output.iterdir()})
        self.assertEqual(len(summary["files"]), 8)
        catalog = CatalogStore(self.output, db_connector=self.connector)
        self.assertEqual(set(catalog.get_scope_tables()), {"collections", "publications", "receipts", "receipt_items"})
        self.assertEqual(catalog.search("出版形式", types=("field",))["fields"][0]["column"], "format_code")
        info = catalog.get_enum_and_cleaning("publications", "format_code")
        self.assertEqual(set(info["enums"]), {"hardback", "ebook"})
        self.assertIn("Hardback", info["enums"]["hardback"]["aliases"])
        self.assertIn(" HARDBACK ", info["enums"]["hardback"]["aliases"])
        self.assertEqual(info["enums"]["hardback"]["sample_count"], 3)
        self.assertEqual(info["cleaning_rules"][0]["mode"], "expression")
        self.assertFalse(catalog.get_enum_and_cleaning("publications", "cover_type")["enums"])

        publication = catalog.get_table("publications")
        self.assertEqual(publication["default_time_field"], "listed_date")
        self.assertEqual(publication["fields"]["listed_date"]["time_grain"], "date")
        self.assertEqual(publication["fields"]["quantity_count"]["default"], "1")
        self.assertEqual(publication["fields"]["quantity_count"]["semantic_role"], "measure")
        self.assertFalse(publication["fields"]["listed_date"]["nullable"])
        self.assertEqual(catalog.get_table("collections")["primary_key"], ["shelf_id", "location_id"])
        forward = catalog.find_join_paths(["publications", "collections"])[0]["steps"][0]
        reverse = catalog.find_join_paths(["collections", "publications"])[0]["steps"][0]
        self.assertEqual(forward["cardinality"], "N:1")
        self.assertEqual(len(forward["join_columns"]), 2)
        self.assertFalse(forward["fanout_risk"])
        self.assertTrue(reverse["fanout_risk"])
        unique_child = catalog.find_join_paths(["receipts", "receipt_items"])[0]["steps"][0]
        self.assertEqual(unique_child["cardinality"], "1:1")
        self.assertFalse(unique_child["fanout_risk"])

        snapshot = CatalogEditor(self.output, self.connector).get_governance_snapshot("all")
        pending = snapshot["pending_review_fields"]
        self.assertEqual(len(pending), sum(len(table["fields"]) for table in catalog.list_tables()))
        self.assertTrue(all(field["name_source"] == "auto_extracted" and field["review_status"] == "pending_review"
                            for field in pending))
        self.assertEqual([field["review_priority"] for field in pending],
                         sorted((field["review_priority"] for field in pending), reverse=True))
        self.assertEqual(pending[0]["column"], "format_code")
        self.assertFalse(snapshot["metrics"]["metrics"])
        self.assertTrue(catalog.search_policy_docs("数据访问"))
        self.assertTrue(all("LIMIT 31" in sql and opts["max_rows"] == 31 and opts["timeout_seconds"] == 5
                            for sql, opts in self.connector.calls))

    def test_timeout_skips_remaining_columns_of_table_and_marks_summary(self):
        connector = RecordingConnector(self.db_path, timeout_table=True)
        summary = bootstrap_catalog(connector, self.output)
        publication_calls = [sql for sql, _ in connector.calls if 'FROM "publications"' in sql]
        self.assertEqual(len(publication_calls), 1)
        notes = {entry["field"]: entry["notice"] for entry in summary["samples"]}
        self.assertIn("超时", notes["publications.format_code"])
        self.assertIn("已跳过", notes["publications.cover_type"])
        self.assertIn("请人工补填", (self.output / "bootstrap_summary.md").read_text())

    def test_optional_comments_naming_and_cli(self):
        calls = []

        def namer(table, fields):
            calls.append(table)
            return {"format_code": "出版类型", "cover_type": "封面类型"}

        comments = self.root / "comments.md"
        comments.write_text("| table | column | business_name |\n| --- | --- | --- |\n"
                            "| publications | format_code | 出版形式 |\n", encoding="utf-8")
        bootstrap_catalog(self.connector, self.output, comments=comments, llm_namer=namer)
        self.assertCountEqual(calls, ["collections", "publications", "receipts", "receipt_items"])
        catalog = CatalogStore(self.output, db_connector=self.connector)
        self.assertEqual(catalog.get_field("publications", "format_code")["business_name"], "出版形式")
        self.assertEqual(catalog.get_field("publications", "cover_type")["business_name"], "封面类型")
        script = Path(__file__).resolve().parents[2] / "tools" / "bootstrap_catalog.py"
        cli_output = self.root / "cli"
        run = subprocess.run([sys.executable, str(script), "--db", str(self.db_path), "--out", str(cli_output)],
                             check=True, text=True, capture_output=True)
        self.assertIn("目录初稿已生成", run.stdout)
        baseline = json.loads((cli_output / "security_baseline.json").read_text())
        self.assertTrue(baseline["readonly_enforced"])
