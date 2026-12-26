import unittest

from tools.verify_metrics_migration import verify_metrics_migration


class TestMetricsMigration(unittest.TestCase):
    def test_all_metrics_match_legacy_reference_sql(self):
        report = verify_metrics_migration()
        self.assertEqual(report["total_metrics"], 95)
        self.assertEqual(report["phase1_metrics"], 66)
        self.assertEqual(report["mismatches"], [])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["matched_count"], 95)
        self.assertTrue(report["ok"])
