import unittest

from tools.verify_metrics_migration import verify_metrics_migration


class TestMetricsMigration(unittest.TestCase):
    def test_all_metrics_match_legacy_reference_sql(self):
        report = verify_metrics_migration()
        self.assertEqual(report["total_metrics"], 98)
        self.assertEqual(report["phase1_metrics"], 69)
        self.assertEqual(report["mismatches"], [])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["matched_count"], 95)
        self.assertEqual(report["legacy_metrics"], 95)
        self.assertEqual([row["period"] for row in report["component_checks"]], ["2025", "2026", "全业务周期", "全量快照"])
        self.assertTrue(all(row["matched"] for row in report["component_checks"]), report["component_checks"])
        self.assertTrue(report["ok"])
