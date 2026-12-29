from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from catalog import CatalogStore
from project_paths import CATALOG_DIR, DEFAULT_AS_OF
from time_resolver import extract_time_coverage, normalize_period_bounds, resolve_time_expression


class TestTimeCoverage(unittest.TestCase):
    def assert_periods(self, cases, *, as_of=DEFAULT_AS_OF, mode="range", future=False):
        for phrase, (start, end) in cases.items():
            with self.subTest(phrase=phrase, as_of=as_of):
                coverage = extract_time_coverage(phrase, as_of)
                self.assertEqual(coverage["unrecognized"], [])
                self.assertEqual(coverage["covered_spans"], [[0, len(phrase)]])
                result, = coverage["resolved"]
                self.assertEqual((result["start"], result["end_exclusive"]), (start, end))
                self.assertEqual(result["time_mode"], mode)
                self.assertEqual(result["raw_text"], phrase)
                self.assertEqual(result["span"], [0, len(phrase)])
                self.assertEqual(result["as_of"], as_of)
                self.assertEqual(result["is_future"], future)
                self.assertEqual(resolve_time_expression(phrase, as_of), [result])
                self.assertEqual(normalize_period_bounds(phrase, as_of), result)

    def test_calendar_days_and_ten_day_periods(self):
        self.assert_periods({
            "2026年3月15日": ("2026-03-15", "2026-03-16"),
            "2026年3月15号": ("2026-03-15", "2026-03-16"),
            "2026-03-15": ("2026-03-15", "2026-03-16"),
            "2026/3/15": ("2026-03-15", "2026-03-16"),
            "2026年3月上旬": ("2026-03-01", "2026-03-11"),
            "2026年3月中旬": ("2026-03-11", "2026-03-21"),
            "2026年3月下旬": ("2026-03-21", "2026-04-01"),
            "2024年2月下旬": ("2024-02-21", "2024-03-01"),
        })

    def test_iso_and_relative_weeks(self):
        self.assert_periods({
            "本周": ("2027-01-11", "2027-01-18"),
            "这周": ("2027-01-11", "2027-01-18"),
            "上周": ("2027-01-04", "2027-01-11"),
            "上个星期": ("2027-01-04", "2027-01-11"),
            "上上周": ("2026-12-28", "2027-01-04"),
            "2026年第10周": ("2026-03-02", "2026-03-09"),
            "2026年第1周": ("2025-12-29", "2026-01-05"),
            "2026年第53周": ("2026-12-28", "2027-01-04"),
        })

    def test_relative_days_and_months(self):
        self.assert_periods({
            "今天": ("2024-03-01", "2024-03-02"),
            "当日": ("2024-03-01", "2024-03-02"),
            "昨天": ("2024-02-29", "2024-03-01"),
            "昨日": ("2024-02-29", "2024-03-01"),
            "前天": ("2024-02-28", "2024-02-29"),
            "近3天": ("2024-02-28", "2024-03-02"),
            "最近三天": ("2024-02-28", "2024-03-02"),
        }, as_of="2024-03-01")
        self.assert_periods({
            "上上个月": ("2026-11-01", "2026-12-01"),
            "上上月": ("2026-11-01", "2026-12-01"),
            "前2个月": ("2026-11-16", "2027-01-16"),
            "近两个月": ("2026-11-16", "2027-01-16"),
            "最近2个月": ("2026-11-16", "2027-01-16"),
            "前年": ("2025-01-01", "2026-01-01"),
            "大前年": ("2024-01-01", "2025-01-01"),
            "本年": ("2027-01-01", "2028-01-01"),
        })

    def test_half_year_one_year_and_year_to_date(self):
        self.assert_periods({
            phrase: ("2023-08-29", "2024-03-01")
            for phrase in ("最近半年", "近半年", "过去半年")
        }, as_of="2024-02-29")
        self.assert_periods({
            phrase: ("2023-02-28", "2024-03-01")
            for phrase in ("最近一年", "近一年", "过去一年")
        }, as_of="2024-02-29")
        self.assert_periods({
            phrase: ("2024-01-01", "2024-03-01")
            for phrase in ("年初至今", "今年以来", "今年至今")
        }, as_of="2024-02-29", mode="up_to_as_of")

    def test_yearless_months_and_context_reset(self):
        self.assert_periods({
            "3月": ("2026-03-01", "2026-04-01"),
            "5月份": ("2026-05-01", "2026-06-01"),
            "12月": ("2025-12-01", "2026-01-01"),
        }, as_of="2026-05-08")
        rows = resolve_time_expression("先看2025年汇总，再看3月。然后看5月份和12月", "2026-05-08")
        self.assertEqual([row["start"] for row in rows], ["2025-01-01", "2025-03-01", "2026-05-01", "2025-12-01"])

    def test_same_period_last_year_with_and_without_reference(self):
        self.assert_periods({"去年同期": ("2026-01-01", "2026-02-01")})
        examples = {
            "比较2026年3月和去年同期": ("2025-03-01", "2025-04-01"),
            "比较2026年和去年同期": ("2025-01-01", "2026-01-01"),
            "2026年Q2相比去年同期": ("2025-04-01", "2025-07-01"),
            "2024年2月28日与去年同期": ("2023-02-28", "2023-03-01"),
        }
        for phrase, expected in examples.items():
            with self.subTest(phrase=phrase):
                _, comparison = resolve_time_expression(phrase)
                self.assertEqual((comparison["start"], comparison["end_exclusive"]), expected)

    def test_joined_periods_include_the_entire_right_endpoint(self):
        self.assert_periods({
            "2026年1-3月": ("2026-01-01", "2026-04-01"),
            "2026年1月至3月": ("2026-01-01", "2026-04-01"),
            "2026年1月到3月": ("2026-01-01", "2026-04-01"),
            "2026年3月1日到3月15日": ("2026-03-01", "2026-03-16"),
            "2026年3月1日到15日": ("2026-03-01", "2026-03-16"),
            "2026年3月1-15号": ("2026-03-01", "2026-03-16"),
            "2026-03-01~2026-03-15": ("2026-03-01", "2026-03-16"),
            "2026-03-01 - 2026-03-15": ("2026-03-01", "2026-03-16"),
            "2025年Q3至2026年Q1": ("2025-07-01", "2026-04-01"),
            "2025年至2026年": ("2025-01-01", "2027-01-01"),
            "2026年1月到1月": ("2026-01-01", "2026-02-01"),
        })

    def test_quarter_order_and_year_spellings(self):
        self.assert_periods({
            phrase: ("2026-04-01", "2026-07-01")
            for phrase in ("2026年Q2", "2026Q2", "Q2 2026", "2026年第二季度", "2026二季度",
                           "第二季度 2026", "26年Q2")
        })

    def test_snapshots_have_an_observation_date_and_empty_bounds(self):
        self.assert_periods({
            phrase: (None, None)
            for phrase in ("现在", "目前", "截至目前", "截至观测日", "截止到目前", "到现在")
        }, mode="as_of_snapshot")
        self.assertFalse(normalize_period_bounds("截止到目前")["crosses_as_of"])

    def test_calendar_cutoffs_accept_optional_whitespace(self):
        self.assert_periods({
            "截至2025年末": (None, "2026-01-01"),
            "截至 2025 年末": (None, "2026-01-01"),
            "截止到 2025\t年底": (None, "2026-01-01"),
            "截至 2025 年初": (None, "2025-01-02"),
            "截至 2024 年 2 月底": (None, "2024-03-01"),
            "截至2024年2月末": (None, "2024-03-01"),
        }, mode="up_to_as_of")
        self.assert_periods({
            "2025 年末": ("2025-12-31", "2026-01-01"),
            "2025年初": ("2025-01-01", "2025-01-02"),
            "2024 年 2 月末": ("2024-02-29", "2024-03-01"),
        })

    def test_future_periods_start_tomorrow(self):
        self.assert_periods({
            "接下来3天": ("2027-01-16", "2027-01-19"),
            "接下来两个月": ("2027-01-16", "2027-03-16"),
            "剩余月份": ("2027-01-16", "2028-01-01"),
        }, future=True)
        self.assert_periods({
            "接下来1个月": ("2024-01-31", "2024-02-29"),
        }, as_of="2024-01-30", future=True)

    def test_year_followed_by_a_non_calendar_quantity(self):
        for quantity in ("12期", "12 笔", "123条", "12人", "12元", "12万", "12.5%", "12％"):
            with self.subTest(quantity=quantity):
                coverage = extract_time_coverage(f"2026 年 {quantity}合计多少？", "2027-01-15")
                self.assertEqual(coverage["unrecognized"], [])
                item, = coverage["resolved"]
                self.assertEqual((item["raw_text"], item["start"], item["end_exclusive"]),
                                 ("2026 年", "2026-01-01", "2027-01-01"))
        self.assert_periods({
            "2026 年 12 月": ("2026-12-01", "2027-01-01"),
            "2026-12": ("2026-12-01", "2027-01-01"),
            "2026 年 12 月 5 日": ("2026-12-05", "2026-12-06"),
        })
        self.assertTrue(extract_time_coverage("2026 年 12")["unrecognized"])

    def test_open_ended_period_stops_before_the_named_period(self):
        for fragment, end in (("2026年3月之前", "2026-03-01"), ("2026年3月以前", "2026-03-01"),
                              ("2026年3月5日以前", "2026-03-05"), ("去年之前", "2026-01-01")):
            with self.subTest(fragment=fragment):
                item, = resolve_time_expression(fragment, "2027-01-15")
                self.assertEqual((item["raw_text"], item["time_mode"], item["start"], item["end_exclusive"]),
                                 (fragment, "up_to_as_of", None, end))

    def test_incomplete_or_invalid_periods_cover_the_whole_fragment(self):
        for fragment in (
            "2026年3月中旬前三天", "2026年3月中旬的前三天",
            "2026年3月以后", "2026年3月至今", "2026年3月上上旬",
            "2026年3月15", "2026年3月到", "2026年3月到明年3月", "昨天到下周三",
            "2026年1月至3月后", "2026年3月-2月", "2026年1月-2月-3月",
            "2025年第53周", "2026-02-29", "最近0天", "上上上个月", "第3月", "近2026年3月",
            "12~昨天", "上周三",
        ):
            with self.subTest(fragment=fragment):
                prefix = "请核对 "
                text = prefix + fragment + "，再跟昨天比较。"
                coverage = extract_time_coverage(text)
                rejected, = coverage["unrecognized"]
                self.assertEqual(rejected["raw_text"], fragment)
                self.assertEqual(rejected["span"], [len(prefix), len(prefix) + len(fragment)])
                self.assertTrue(rejected["reason"])
                offset = text.rindex("昨天")
                self.assertEqual(coverage["covered_spans"], [[offset, offset + 2]])
                self.assertEqual([row["raw_text"] for row in coverage["resolved"]], ["昨天"])
                self.assertEqual(resolve_time_expression(fragment), [])
                self.assertIsNone(normalize_period_bounds(text))

    def test_span_offsets_exclude_surrounding_text_and_spaces(self):
        text = " 比较 2026年1-3月 与 2026年3月中旬前三天，再看 现在一共有多少？"
        coverage = extract_time_coverage(text)
        self.assertEqual([item["raw_text"] for item in coverage["resolved"]], ["2026年1-3月", "现在"])
        self.assertEqual([item["raw_text"] for item in coverage["unrecognized"]], ["2026年3月中旬前三天"])
        for item in coverage["resolved"] + coverage["unrecognized"]:
            start, end = item["span"]
            self.assertEqual(text[start:end], item["raw_text"])
        self.assertEqual(coverage["covered_spans"], [item["span"] for item in coverage["resolved"]])
        for text, phrase in (
            ("帮我预测一下2027年一季度的访客数", "2027年一季度"),
            ("2027年2月到期的证件有多少", "2027年2月"),
            ("2026年3月至少有几次记录", "2026年3月"),
        ):
            with self.subTest(text=text):
                coverage = extract_time_coverage(text)
                self.assertEqual([item["raw_text"] for item in coverage["resolved"]], [phrase])
                self.assertEqual(coverage["unrecognized"], [])


class TestCatalogCoverage(unittest.TestCase):
    def test_latest_dates_exclude_effective_tables_and_keep_other_fallbacks(self):
        store = CatalogStore()
        tables = store.list_tables()
        excluded = {
            table["table"] for table in tables if not table["default_time_field"]
            and any(field["time_role"] == "effective" for field in table["fields"].values())
        }
        self.assertEqual(excluded, {
            "dim_loan_pricing_tier", "dim_loan_product", "dwd_user_city_level_hist", "dwd_user_risk_level_hist",
        })
        with patch.object(store.db_connector, "get_table_max_dates", wraps=store.db_connector.get_table_max_dates) as query:
            latest = store.get_table_max_dates()
            for name in excluded:
                self.assertIsNone(latest[name])
                self.assertNotIn(name, query.call_args.args[0])
            self.assertEqual(latest["dwd_coll_ptp"], "2027-01-15")
            self.assertEqual(latest["dwd_user_tag"], "2027-01-15")
            self.assertEqual(latest["dwd_loan_application"], "2026-12-31")
            self.assertEqual(store.get_table_max_dates(), latest)
            query.assert_called_once()
            earlier = store.get_table_max_dates("2026-12-31")
            self.assertIsNone(earlier["dwd_user_risk_level_hist"])
            self.assertEqual(earlier["dwd_repay_schedule"], "2026-12-31")
            self.assertEqual(query.call_count, 2)

    def test_coverage_vocabulary_follows_catalog_and_scope(self):
        store = CatalogStore(scope="phase1")
        scoped = store.collect_coverage_vocabulary()
        vocabulary = store.collect_coverage_vocabulary("all")
        table = store.get_table("dwd_user_info")
        terms = vocabulary["table_and_time_terms"]
        self.assertIsInstance(terms, set)
        self.assertTrue({table["name"], *table["source_aliases"], "register_time",
                         table["fields"]["register_time"]["business_name"],
                         *table["fields"]["register_time"]["time_aliases"]} <= terms)
        self.assertIn("reg_dt_legacy", terms)
        self.assertIn({"term": "消费分期", "table": "dim_loan_product",
                       "column": "product_type", "code": "installment"}, vocabulary["enum_terms"])
        self.assertIn({"term": "分期", "table": "dim_loan_product",
                       "column": "product_type", "code": "installment"}, vocabulary["enum_terms"])
        self.assertIn({"term": "已还", "table": "dwd_repay_schedule",
                       "column": "pay_status_v1", "code": "Y"}, vocabulary["enum_terms"])
        enum_labels = {row["term"].casefold() for row in vocabulary["enum_terms"]}
        self.assertTrue(all(len(term) > 1 for term in enum_labels))
        self.assertFalse({"未知", "unknown", "其他", "other"} & enum_labels)
        for key in ("enum_terms", "dimension_terms"):
            self.assertTrue({row["table"] for row in scoped[key]} <= set(store.get_scope_tables()))
        self.assertLess(len(scoped["dimension_terms"]), len(vocabulary["dimension_terms"]))
        actual_dims = {(row["table"], row["column"], row["term"]) for row in vocabulary["dimension_terms"]}
        expected_dims = {
            (entry["table"], column, term)
            for entry in store.list_tables("all")
            for column, field in entry["fields"].items()
            if field["status"] == "active" and field["semantic_role"] == "dimension" and field["exposed"]
            and field["review_status"] != "inactive"
            for term in (field["business_name"], *field["short_aliases"]) if term
        }
        self.assertEqual(actual_dims, expected_dims)
        self.assertEqual({row["semantic_role"] for row in vocabulary["dimension_terms"]}, {"dimension"})
        self.assertNotIn("phone_masked", {row["column"] for row in vocabulary["dimension_terms"]})
        policies = json.loads((CATALOG_DIR / "policies_and_rules.json").read_text(encoding="utf-8"))
        self.assertEqual(vocabulary["synonym_groups"], policies["synonym_groups"])
        vocabulary["synonym_groups"][0].clear()
        self.assertEqual(store.collect_coverage_vocabulary()["synonym_groups"], policies["synonym_groups"])
