"""目录冷启动的日期抽样与历史表候选测试。"""

import json
import sqlite3
import subprocess
import sys
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from db_connector import SQLiteConnector
from tools.bootstrap_catalog import bootstrap_catalog


class BootstrapCatalogSamplingTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "retail.db"
        self.output = self.root / "catalog"
        with sqlite3.connect(self.db) as conn:
            conn.executescript("""
                CREATE TABLE orders (
                    order_id INTEGER PRIMARY KEY, placed_on TEXT, receipt_code TEXT, order_amount INTEGER
                );
                CREATE TABLE payments (payment_id INTEGER PRIMARY KEY, paid_on);
                CREATE TABLE promotions (promotion_id INTEGER PRIMARY KEY, upper_bound TEXT, lower_bound TEXT);
                CREATE TABLE member_tier_history (
                    history_id INTEGER PRIMARY KEY, end_dt TEXT, begin_dt TEXT, tier TEXT
                );
                CREATE TABLE inventory (inventory_id INTEGER PRIMARY KEY, stock_period TEXT, invalid_period TEXT);
                CREATE TABLE returns (return_id INTEGER PRIMARY KEY, received_on TEXT, mixed TEXT, empty_value TEXT);
                INSERT INTO orders VALUES
                    (1, '2024-02-29', '20250101', 20250101),
                    (2, '2025-01-02', '20250102', 10),
                    (3, '2025-01-03', '102', 15),
                    (4, '2025-01-04', '103', 20),
                    (5, '2025-02-29', '104', 25),
                    (6, NULL, NULL, NULL);
                INSERT INTO member_tier_history VALUES
                    (1, '2025-02-01', '2025-01-01', '银卡'),
                    (2, NULL, '2025-02-01', '金卡');
                INSERT INTO inventory VALUES
                    (1, '2025-01', '2025-13'),
                    (2, '2025-02', '2025-00');
                INSERT INTO returns VALUES
                    (1, '2025/02/01', '2025-02-01', NULL),
                    (2, '2025/02/02', '2025-02-02', NULL),
                    (3, '2025/02/03', '2025-02-03', NULL),
                    (4, '2025/02/04', '2025-02-30', NULL),
                    (5, '2025/02/05', '2025-02-04T25:00:00Z', NULL);
            """)
            conn.executemany(
                "INSERT INTO payments(paid_on) VALUES (?)",
                ((f"{date.fromordinal(date(2025, 1, 1).toordinal() + index):%Y-%m-%d}{clock}",)
                 for index in range(40)
                 for clock in ("T12:30:00.1234+0800", " 12:30:00", "T12:30:00Z")),
            )
            conn.executemany(
                "INSERT INTO promotions(upper_bound, lower_bound) VALUES (?, ?)",
                ((f"2025-03-{day:02d}T02:00:00Z", f"2025-03-{day:02d}T09:00:00+08:00")
                 for day in range(1, 13)),
            )

    def read_tables(self):
        return json.loads((self.output / "entities.json").read_text(encoding="utf-8"))["tables"]

    def test_cli_detects_retail_time_columns_and_defaults(self):
        before = self.db.read_bytes()
        script = Path(__file__).resolve().parents[2] / "tools" / "bootstrap_catalog.py"
        subprocess.run([sys.executable, str(script), "--db", str(self.db), "--out", str(self.output)],
                       check=True, text=True, capture_output=True)
        self.assertEqual(self.db.read_bytes(), before)
        tables = self.read_tables()
        expected = {
            "orders": ("placed_on", {"placed_on": "date"}),
            "payments": ("paid_on", {"paid_on": "timestamp"}),
            "promotions": ("lower_bound", {"lower_bound": "timestamp", "upper_bound": "timestamp"}),
            "member_tier_history": ("begin_dt", {"begin_dt": "date", "end_dt": "date"}),
            "inventory": ("stock_period", {"stock_period": "month"}),
            "returns": (None, {}),
        }
        self.assertEqual(set(tables), set(expected))
        for table, (default, grains) in expected.items():
            with self.subTest(table=table):
                self.assertEqual(tables[table]["default_time_field"], default)
                actual = {column: field["time_grain"] for column, field in tables[table]["fields"].items()
                          if field["semantic_role"] == "time"}
                self.assertEqual(actual, grains)
        self.assertNotIn("review_priority", tables["returns"]["fields"]["received_on"])
        summary = (self.output / "bootstrap_summary.md").read_text(encoding="utf-8")
        self.assertIn("非 ISO 日期样本", summary)
        self.assertIn("历史/拉链表候选", summary)
        self.assertIn("member_tier_history 起始列 begin_dt，结束列 end_dt", summary)
        self.assertIn("temporal_scd2", summary)

    def test_interval_candidates_are_review_only_and_use_row_pairs(self):
        summary = bootstrap_catalog(self.db, self.output)
        self.assertEqual(summary["candidate_history_tables"], [
            {"table": "member_tier_history", "intervals": [
                {"start_column": "begin_dt", "end_column": "end_dt", "evidence": "列名配对"},
            ]},
            {"table": "promotions", "intervals": [
                {"start_column": "lower_bound", "end_column": "upper_bound", "evidence": "样本区间"},
            ]},
        ])
        self.assertEqual(summary["relation_count"], 0)
        with sqlite3.connect(self.db) as conn:
            # 每列仍然都是时间值，反转部分行后则不再满足有效区间比例。
            conn.execute("UPDATE promotions SET lower_bound = upper_bound, upper_bound = lower_bound "
                         "WHERE promotion_id <= 4")
        summary = bootstrap_catalog(self.db, self.output)
        self.assertEqual([entry["table"] for entry in summary["candidate_history_tables"]],
                         ["member_tier_history"])

    def test_does_not_sample_sensitive_columns_and_accepts_open_named_pairs(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("ALTER TABLE member_tier_history ADD COLUMN eff_to TIMESTAMP")
            conn.execute("ALTER TABLE member_tier_history ADD COLUMN eff_from DATE")
            conn.execute("UPDATE member_tier_history SET eff_from = begin_dt")
        connector = SQLiteConnector(self.db, sensitive={("payments", "paid_on")})
        summary = bootstrap_catalog(connector, self.output)
        payments = self.read_tables()["payments"]
        self.assertEqual(payments["fields"]["paid_on"]["status"], "sensitive")
        self.assertIsNone(payments["default_time_field"])
        self.assertIn({"field": "payments.paid_on", "notice": "敏感字段，已跳过抽样"}, summary["samples"])
        history = next(entry for entry in summary["candidate_history_tables"]
                       if entry["table"] == "member_tier_history")
        self.assertIn({"start_column": "eff_from", "end_column": "eff_to", "evidence": "列名配对"},
                      history["intervals"])
