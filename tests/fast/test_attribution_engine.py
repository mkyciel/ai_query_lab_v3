"""在通用合成数据上核对归因数学、目录隔离与数字证据。"""
import json
import sqlite3
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from attribution_engine import (
    build_decomposition_tree,
    classify_metric_decomposition_kind,
    compute_dimension_variance_table,
    infer_drilldown_dimensions,
    render_and_verify_attribution_report,
    resolve_attribution_periods,
)
from catalog.store import CatalogStore
from db_connector import QueryContext, SQLiteConnector
from security_policy import SecurityViolationError


class CountingConnector(SQLiteConnector):
    def __init__(self, path):
        super().__init__(path)
        self.calls = []

    def execute_readonly(self, sql, params=None, **kwargs):
        self.calls.append((sql, params, kwargs))
        return super().execute_readonly(sql, params, **kwargs)


def _update(path, action):
    data = json.loads(path.read_text())
    action(data)
    path.write_text(json.dumps(data, ensure_ascii=False))


def _seed_catalog(path, connector):
    path.mkdir()
    tables = {}
    for name, columns in connector.get_physical_schema().items():
        fields = {}
        for column in columns:
            fields[column["name"]] = {
                "type": column["type"], "nullable": not column["notnull"],
                "primary_key": column["pk"],
                "semantic_role": "measure" if column["name"].endswith("_count") else "dimension",
                "time_grain": "date" if column["type"] == "DATE" else None,
            }
        tables[name] = {
            "fields": fields, "primary_key": [key for key in fields if fields[key]["primary_key"]],
            "default_time_field": "event_date" if name == "observations" else None,
        }
    relations = []
    for index, key in enumerate(connector.get_foreign_keys()):
        relations.append({
            "from_table": key["to_table"], "to_table": key["from_table"],
            "relation_id": f"fk_{index}", "cardinality": "1:N", "relation_kind": "foreign_key_1n",
            "note": "一条主记录可能匹配多条明细",
            "join_columns": [{"from_column": key["to_column"], "to_column": key["from_column"]}],
        })
    cleaning = [{"rule_id": "normalize_text", "targets": [
        {"table": "segments", "field": "category"}, {"table": "observations", "field": "cohort_code"},
    ], "mode": "expression", "expression": "lower(trim(col))"}]
    for filename, data in {
        "entities.json": {"tables": tables, "scopes": {"all": list(tables)}},
        "relations.json": {"relations": relations},
        "enums_and_cleaning.json": {"enums": {}, "cleaning_rules": cleaning},
        "metrics.json": {"metrics": []},
        "policies_and_rules.json": {},
    }.items():
        (path / filename).write_text(json.dumps(data))
    (path / "handbook.md").write_text("# 合成目录\n")


def _atomic(identifier, aggregation, measure, *, domain="试验", conditions=()):
    return {"metric_id": identifier, "name": identifier, "metric_type": "atomic", "domain": domain,
            "aggregation": aggregation, "measure_expr": measure, "base_where": list(conditions),
            "source_table": "observations", "primary_tables": ["observations"],
            "default_time_field": "observations.event_date"}


class AttributionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.db_path = root / "lab.db"
        self.path = root / "catalog"
        with sqlite3.connect(self.db_path) as db:
            db.executescript("""
                CREATE TABLE segments (segment_id INTEGER PRIMARY KEY, category TEXT, obsolete_label TEXT,
                    private_label TEXT, concealed_label TEXT);
                CREATE TABLE observations (record_id INTEGER PRIMARY KEY, event_date DATE, cohort_code TEXT,
                    subject_id INTEGER, segment_id INTEGER REFERENCES segments(segment_id), success_count INTEGER,
                    weight_count INTEGER, quantity_count INTEGER);
                CREATE TABLE annotations (annotation_id INTEGER PRIMARY KEY,
                    record_id INTEGER REFERENCES observations(record_id), annotation_label TEXT);
                CREATE TABLE versions (version_id INTEGER PRIMARY KEY, record_id INTEGER, version_label TEXT,
                    valid_from DATE, valid_to DATE);
                INSERT INTO segments VALUES (1, ' ALPHA ', '过时', '受限', '不展示'),
                    (2, 'alpha', '过时', '受限', '不展示'), (3, 'Beta', '过时', '受限', '不展示');
                INSERT INTO observations VALUES
                    (1, '2025-01-01', 'GRP A', 10, 1, 2, 10, 10),
                    (2, '2025-01-08', ' grp a ', 11, 2, 3, 15, 20),
                    (3, '2025-01-15', 'GRP B', 10, 3, 9, 15, 30),
                    (4, '2025-02-01', 'grp a', 10, 1, 6, 10, 18),
                    (5, '2025-02-10', 'grp B', 10, 3, 4, 10, 26),
                    (6, '2025-02-13', 'grp B', 12, 3, 9, 20, 36),
                    (7, '2025-03-01', 'grp a', 14, 1, 90, 100, 1000);
            """)
        self.connector = CountingConnector(self.db_path)
        _seed_catalog(self.path, self.connector)

        def entities(data):
            fields = data["tables"]["segments"]["fields"]
            fields["obsolete_label"]["status"] = "deprecated"
            fields["private_label"]["status"] = "sensitive"
            fields["concealed_label"]["status"] = "hidden"
            data["tables"]["versions"]["validity_interval"] = {
                "valid_from": "valid_from", "valid_to": "valid_to", "from_inclusive": True,
                "to_inclusive": False, "open_end_null": False,
            }
            data["scopes"]["facts"] = ["observations"]

        def relations(data):
            data["relations"].append({
                "relation_id": "versions_by_subject", "from_table": "observations", "to_table": "versions",
                "cardinality": "N:1", "relation_kind": "temporal_scd2",
                "join_columns": [{"from_column": "record_id", "to_column": "record_id"}],
                "time_field": "event_date",
            })

        def metrics(data):
            data["metrics"] = [
                _atomic("quantity_total", "SUM", "quantity_count"),
                _atomic("observation_total", "COUNT", "*"),
                _atomic("unique_subjects", "COUNT_DISTINCT", "subject_id"),
                _atomic("unique_expression", "COUNT", "COUNT(DISTINCT subject_id)"),
                _atomic("success_total", "SUM", "success_count"),
                _atomic("weight_total", "SUM", "weight_count"),
                _atomic("filtered_total", "COUNT", "*", conditions=("success_count > 4",)),
                _atomic("average_quantity", "AVG", "quantity_count"),
                {"metric_id": "success_ratio", "metric_type": "composite", "name": "成功比率",
                 "numerator_id": "success_total", "denominator_id": "weight_total", "domain": "试验",
                 "primary_tables": ["observations"], "depends_on": ["success_total", "weight_total"]},
                {"metric_id": "rounded_ratio", "metric_type": "composite", "primary_tables": ["observations"],
                 "formula": "ROUND(1.0 * {success_total} / NULLIF({weight_total}, 0), 3)",
                 "depends_on": ["success_total", "weight_total"]},
                {"metric_id": "nested", "metric_type": "composite", "primary_tables": ["observations"],
                 "depends_on": ["rounded_ratio"], "formula": "{rounded_ratio} + {quantity_total}"},
                {"metric_id": "segments_total", "metric_type": "atomic", "aggregation": "COUNT", "measure_expr": "*",
                 "source_table": "segments", "primary_tables": ["segments"]},
            ]

        _update(self.path / "entities.json", entities)
        _update(self.path / "relations.json", relations)
        _update(self.path / "metrics.json", metrics)
        self.catalog = CatalogStore(self.path, db_connector=self.connector)
        self.target = {"start": "2025-02-01", "end_exclusive": "2025-03-01"}
        self.baseline = {"start": "2025-01-01", "end_exclusive": "2025-02-01"}

    def _compute(self, metric, field="observations.cohort_code", **kwargs):
        return compute_dimension_variance_table(self.catalog, self.connector, metric, field,
                                                self.target, self.baseline, as_of="2025-03-01", **kwargs)

    def test_periods_use_calendar_month_quarter_or_same_days(self):
        monthly = resolve_attribution_periods(self.target, as_of="2025-03-01")
        self.assertEqual(monthly["baseline_period"], self.baseline)
        self.assertIn("默认", monthly["baseline_notice"])
        quarter = resolve_attribution_periods({"period": "2025-Q2"}, as_of="2025-07-01")
        self.assertEqual(quarter["baseline_period"], {"start": "2025-01-01", "end_exclusive": "2025-04-01"})
        custom = resolve_attribution_periods({"start_date": "2025-01-07", "end_date": "2025-01-09"},
                                             as_of="2025-01-09")
        self.assertEqual(custom["baseline_period"], {"start": "2025-01-04", "end_exclusive": "2025-01-07"})
        self.assertIn("指定", resolve_attribution_periods(self.target, self.baseline, as_of="2025-03-01")["baseline_notice"])
        with self.assertRaisesRegex(ValueError, "观测日"):
            resolve_attribution_periods(self.target, as_of="2025-02-20")

    def test_tree_and_safe_dimensions_respect_scope(self):
        tree = build_decomposition_tree(self.catalog, "success_ratio")
        self.assertEqual([(node["metric_id"], node["component_role"]) for node in tree["children"]],
                         [("success_total", "numerator"), ("weight_total", "denominator")])
        self.assertIn("segments_total", {item["metric_id"] for item in tree["funnel_candidates"]})
        nested = build_decomposition_tree(self.catalog, "nested")
        self.assertEqual(nested["children"][0]["children"][0]["metric_id"], "success_total")
        candidates = {entry["field"]: entry for entry in infer_drilldown_dimensions(self.catalog, "success_ratio")}
        self.assertEqual(candidates["segments.category"]["hop"], 1)
        self.assertEqual(candidates["observations.cohort_code"]["hop"], 0)
        for field in ("segments.obsolete_label", "segments.private_label", "segments.concealed_label",
                      "annotations.annotation_label", "versions.version_label"):
            self.assertNotIn(field, candidates)
            with self.assertRaisesRegex(ValueError, "安全下钻"):
                self._compute("quantity_total", field)
        self.assertNotIn("segments.category", {item["field"] for item in infer_drilldown_dimensions(
            self.catalog, "success_ratio", scope="facts")})

    def test_additive_cleaning_total_filters_and_query_context(self):
        self.assertEqual(classify_metric_decomposition_kind(self.catalog, "quantity_total"), "additive")
        query_context = QueryContext(as_of="2025-03-01")
        table = self._compute("quantity_total", "segments.category", context=query_context)
        self.assertEqual(len(self.connector.calls), 1)
        self.assertIs(self.connector.calls[0][2]["context"], query_context)
        self.assertEqual(table["total"]["baseline_value"], 60)
        self.assertEqual(table["total"]["target_value"], 80)
        self.assertEqual(sum(row["contribution_share"] for row in table["rows"]), 1.0)
        self.assertEqual({row["row_key"]: row["delta"] for row in table["rows"]}, {"alpha": -12, "beta": 32})
        filtered = self._compute("quantity_total", extra_filters=[
            {"field": "segments.category", "operator": "=", "value": " ALPHA "},
        ])
        self.assertEqual(filtered["total"]["target_value"], 18)
        self.assertEqual(filtered["total"]["baseline_value"], 30)
        self.assertEqual(self._compute("filtered_total")["total"]["target_value"], 2)
        with self.assertRaisesRegex(ValueError, "受限"):
            self._compute("quantity_total", context=QueryContext(denied_columns=frozenset({"observations.quantity_count"})))
        with self.assertRaises(SecurityViolationError):
            self._compute("quantity_total", context=QueryContext(row_filters={"observations": {"segment_id": 1}}))

    def test_distinct_count_uses_true_overall_count_and_no_shares(self):
        for identifier in ("unique_subjects", "unique_expression"):
            with self.subTest(identifier=identifier):
                self.assertEqual(classify_metric_decomposition_kind(self.catalog, identifier), "distinct_count")
                table = self._compute(identifier)
                self.assertEqual(table["total"]["baseline_value"], 2)
                self.assertEqual(table["total"]["target_value"], 2)
                self.assertTrue(all(row["contribution_share"] is None for row in table["rows"]))
                self.assertIn("故不展示贡献占比", table["non_additive_notice"])
                self.assertNotEqual(sum(row["target_value"] for row in table["rows"]), table["total"]["target_value"])

    def test_ratio_and_average_have_exact_conservation_and_distinct_effects(self):
        table = self._compute("success_ratio")
        self.assertEqual(classify_metric_decomposition_kind(self.catalog, "success_ratio"), "ratio_or_composite")
        self.assertEqual(len(self.connector.calls), 1)
        self.assertEqual(table["total"]["baseline_num"], 14)
        self.assertEqual(table["total"]["target_den"], 40)
        self.assertAlmostEqual(table["total"]["delta"], 19 / 40 - 14 / 40)
        row = next(row for row in table["rows"] if row["row_key"] == "grp a")
        self.assertAlmostEqual(row["rate_effect"], 0.5 * (25 / 40 + 10 / 40) * (6 / 10 - 5 / 25))
        self.assertAlmostEqual(row["mix_effect"], 0.5 * (5 / 25 + 6 / 10) * (10 / 40 - 25 / 40))
        self.assertEqual(sum(row["total_effect"] for row in table["rows"]), table["total"]["delta"])
        for row in table["rows"]:
            self.assertAlmostEqual(row["rate_effect"] + row["mix_effect"], row["total_effect"])
        self.assertEqual(self._compute("rounded_ratio")["total"]["delta"], table["total"]["delta"])
        avg = self._compute("average_quantity")
        self.assertAlmostEqual(avg["total"]["baseline_value"], 20)
        self.assertAlmostEqual(avg["total"]["target_value"], 80 / 3)

    def test_top_ten_plus_other_preserves_additive_and_ratio_totals(self):
        with sqlite3.connect(self.db_path) as db:
            db.executemany("INSERT INTO observations VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                           ((1000 + index * 2 + period, f"2025-0{period}-12", f"group {index:02d}", 100,
                             index + period, 30 + index + period, index * period)
                            for index in range(1, 25) for period in (1, 2)))
        for metric in ("quantity_total", "success_ratio", "unique_subjects"):
            with self.subTest(metric=metric):
                self.connector.calls.clear()
                table = self._compute(metric)
                self.assertEqual(len(self.connector.calls), 1)
                self.assertEqual(table["group_count"], 26)
                self.assertEqual(len(table["rows"]), 11)
                other = table["rows"][-1]
                self.assertEqual(other["row_key"], "其他")
                if metric == "quantity_total":
                    self.assertEqual(sum(row["delta"] for row in table["rows"]), table["total"]["delta"])
                    self.assertEqual(sum(row["contribution_share"] for row in table["rows"]), 1.0)
                elif metric == "success_ratio":
                    self.assertEqual(sum(row["total_effect"] for row in table["rows"]), table["total"]["delta"])
                    self.assertEqual(sum(row["rate_effect"] + row["mix_effect"] for row in table["rows"]),
                                     table["total"]["delta"])
                    self.assertEqual(sum(row["target_den"] for row in table["rows"]), table["total"]["target_den"])
                else:
                    self.assertLessEqual(other["target_value"], 3)
                    self.assertIn("并集", table["aggregation_notice"])

    def test_report_fills_exact_references_and_rejects_v_attr_violations(self):
        table = self._compute("quantity_total")
        table_id = table["table_id"]
        calls = {"dry": {"name": "dry_run_sql", "sql": "SELECT COUNT(*) FROM observations",
                         "result": {"ok": True, "columns": ["observations_seen"], "rows": [[7]]}}}
        draft = {"limitations": "仅限当前数据，无法证实外部原因。",
                 "evidence_call_ids": ["dry"],
                 "key_findings": [{"conclusion": "净增 {{ref:change}}，试跑读取 {{ref:count}} 条记录。"}],
                 "citations": [
                     {"ref_id": "change", "source_id": table_id, "row_key": "总体", "column": "target_value", "op": "delta"},
                     {"ref_id": "count", "source_id": "dry", "row_key": "0", "column": "observations_seen", "op": "value"},
                 ]}
        rendered = render_and_verify_attribution_report(draft, {table_id: table}, calls, self.catalog)
        self.assertTrue(rendered["ok"], rendered["issues"])
        self.assertEqual(rendered["report"]["key_findings"][0]["conclusion"], "净增 20，试跑读取 7 条记录。")
        self.assertIn("{{ref:change}}", draft["key_findings"][0]["conclusion"])
        labeled = deepcopy(draft)
        labeled["citations"][1]["row_key"] = "baseline"
        labeled["key_findings"][0]["conclusion"] = "partner_api 一项变化 {{ref:count}}，其余三个大区涉及两个环节，净增 {{ref:change}}。"
        labeled_calls = {"dry": {**calls["dry"], "sql": "SELECT 'baseline' AS period, COUNT(*) FROM observations",
                                 "result": {"ok": True, "columns": ["period", "observations_seen"],
                                            "rows": [["baseline", 7]]}}}
        self.assertTrue(render_and_verify_attribution_report(labeled, {table_id: table}, labeled_calls, self.catalog)["ok"])

        def rejection(change, code, *, changed_calls=None):
            altered = deepcopy(draft)
            change(altered)
            outcome = render_and_verify_attribution_report(altered, {table_id: table},
                                                           changed_calls if changed_calls is not None else calls, self.catalog)
            self.assertFalse(outcome["ok"])
            self.assertIn(code, {issue["code"] for issue in outcome["issues"]})
            self.assertIsNone(outcome["report"])

        rejection(lambda report: report["key_findings"][0].update(conclusion="增加 20.0 且占两成。"), "V-ATTR-2")
        rejection(lambda report: report["key_findings"][0].update(conclusion="占两成。"), "V-ATTR-2")
        rejection(lambda report: report["citations"][0].update(source_id="fake"), "V-ATTR-2")
        rejection(lambda report: report["citations"][0].update(row_key="missing"), "V-ATTR-2")
        rejection(lambda report: report["citations"][0].update(column="missing"), "V-ATTR-2")
        rejection(lambda report: report.pop("limitations"), "V-ATTR-3")
        rejection(lambda report: report["key_findings"][0].update(
            conclusion="政策变化导致净增 {{ref:change}}，试跑读取 {{ref:count}} 条记录。"), "V-ATTR-3")
        rejection(lambda report: report["key_findings"][0].update(
            conclusion="无法证实先前猜测，政策变化导致净增 {{ref:change}}。"), "V-ATTR-3")
        rejection(lambda report: None, "V-ATTR-2", changed_calls={"dry": {**calls["dry"], "result": {"ok": False}}})
        for sql in ("SELECT private_label FROM segments", "SELECT obsolete_label FROM segments",
                    'WITH hidden AS (SELECT * FROM "segments") SELECT category FROM hidden',
                    "SELECT * FROM unregistered", "SELECT missing_column FROM observations"):
            with self.subTest(sql=sql):
                rejection(lambda report: None, "V-ATTR-1", changed_calls={**calls, "unused": {
                    "name": "dry_run_sql", "sql": sql, "ok": False,
                }})
