from __future__ import annotations

import codecs
import csv
import subprocess
import unittest
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock

from openpyxl import load_workbook

from chart_recommender import build_caliber_card, export_result_bytes, recommend_chart


class ChartRecommenderTests(unittest.TestCase):
    def test_kpi_one_row_one_or_two_numeric_columns(self):
        self.assertEqual(recommend_chart({}, ["数值"], [[2025]], None)["chart_type"], "kpi_card")
        chart = recommend_chart({}, ["金额", "数量"], [[1234.5678, 18]], None, value_units=["元", "笔"])
        self.assertEqual(chart["chart_type"], "kpi_card")
        self.assertEqual(chart["y_fields"], ["金额", "数量"])
        self.assertEqual(chart["series"][0]["values"], [1234.5678])
        self.assertEqual(chart["unit_formats"], {"金额": "#,##0.00", "数量": "#,##0"})
        self.assertEqual(recommend_chart({}, ["甲", "乙", "丙"], [[1, 2, 3]], None)["chart_type"], "table_only")

    def test_time_patterns_and_declared_grain_drive_line(self):
        for labels in [(2024, 2025), ("2025-Q1", "2025-Q2"), ("2025-01", "2025-02"),
                       ("2025-01-01", "2025-01-02")]:
            with self.subTest(labels=labels):
                chart = recommend_chart(
                    {}, ["周期", "数值", "对比"], [(labels[0], 10, None), (labels[1], 20, 0.125)], None,
                    value_units={"数值": "元", "对比": "比例"},
                )
                self.assertEqual(chart["chart_type"], "line")
                self.assertEqual(chart["x_field"], "周期")
                self.assertEqual(chart["x_labels"], list(map(str, labels)))
                self.assertEqual(chart["unit_formats"]["对比"], "0.00%")
                self.assertEqual(chart["series"][1]["values"], [None, 0.125])
        result = recommend_chart({"group_by": [{"grain": "day"}]}, ["日期", "数量"],
                                 [["第一天", 3], ["第二天", 5]], None)
        self.assertEqual(result["chart_type"], "line")
        result = recommend_chart(
            {"metrics": [{"metric_id": "sample_total"}], "derived_calcs": [{"calc_type": "yoy"}]},
            ["年份", "金额", "对比"], [[2024, 10, 0.125], [2025, 20, 0.25]], None,
            value_units={"金额": "元"},
        )
        self.assertEqual(result["unit_formats"], {"金额": "#,##0.00", "对比": "0.00%"})

    def test_pie_requires_share_semantics_and_a_complete_total(self):
        columns = ["类目", "数值", "占比"]
        chart = recommend_chart({}, columns, [["甲", 9, 0.45], ["乙", 11, 0.55]], None)
        self.assertEqual(chart["chart_type"], "pie")
        self.assertEqual(chart["y_fields"], ["占比"])
        self.assertEqual(chart["series"][0]["values"], [0.45, 0.55])
        for values, expected_format in (([0.49, 0.49], "0.00%"), ([50, 52], '0.00"%"')):
            chart = recommend_chart({}, ["类目", "数值"], list(zip(["甲", "乙"], values)), None, value_units="%")
            self.assertEqual(chart["chart_type"], "pie")
            self.assertEqual(chart["unit_formats"]["数值"], expected_format)
        for size, expected in ((6, "pie"), (7, "bar")):
            rows = [[str(index), 1 / size] for index in range(size)]
            chart = recommend_chart({}, ["类目", "数值"], rows, None, value_units={"数值": "占比"})
            self.assertEqual(chart["chart_type"], expected)
        chart = recommend_chart({}, ["类目", "占比"], [["甲", -0.5], ["乙", 1.5]], None)
        self.assertEqual(chart["chart_type"], "bar")
        for name, unit, values, expected_format in (
            ("金额", "元", [40, 60], "#,##0.00"),
            ("数量", "件", [40, 60], "#,##0"),
            ("占比", "%", [0.1, 0.2], "0.00%"),
            ("占比", "%", [10, 20], '0.00"%"'),
        ):
            with self.subTest(name=name, values=values):
                chart = recommend_chart({}, ["类目", name], list(zip(["甲", "乙"], values)),
                                        None, value_units=unit)
                self.assertEqual(chart["chart_type"], "bar")
                self.assertEqual(chart["series"][0]["values"], values)
                self.assertEqual(chart["unit_formats"][name], expected_format)

    def test_pie_legend_and_readout_keep_original_percentages(self):
        jsc = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")
        if not jsc.is_file():
            self.skipTest("当前平台未提供 JavaScriptCore 命令行")
        script = """
            function node(name, attributes, ...children) {
                return {name, attributes, children, classList: {add() {}},
                    setAttribute(key, value) { this.attributes[key] = value; },
                    addEventListener() {},
                    append(...items) { this.children.push(...items); }};
            }
            const window = {WorkbenchUI: {el: node}};
            const document = {createElementNS: (_, name) => node(name, {})};
            load("src/web/charts.js");
            for (const [format, values, labels] of [
                ["0.00%", [0.49, 0.49], ["49.00%", "49.00%"]],
                ['0.00"%"', [50, 52], ["50.00%", "52.00%"]]
            ]) {
                const chart = window.ResultCharts.render({chart_type: "pie", x_labels: ["甲", "乙"],
                    series: [{field: "占比", name: "占比", values}], unit_formats: {"占比": format}}, ["占比"]);
                const [drawing, legend] = chart.children[0].children;
                const readouts = drawing.children.slice(1).map(slice => slice.attributes["aria-label"]);
                const valuesShown = legend.children[0].map(entry => entry.children[2].children[0]);
                if (JSON.stringify(valuesShown) !== JSON.stringify(labels) ||
                    readouts[0] !== "甲 · " + labels[0] || readouts[1] !== "乙 · " + labels[1]) {
                    throw new Error("图例或读数改写了原始百分比");
                }
            }
        """
        result = subprocess.run([str(jsc), "-e", script], cwd=Path(__file__).resolve().parents[2],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_bar_horizontal_and_table_boundaries(self):
        for size, expected in ((2, "bar"), (8, "bar"), (9, "horizontal_bar"), (15, "horizontal_bar"),
                               (16, "table_only")):
            rows = [[f"分类 {index}", 5] for index in range(size)]
            self.assertEqual(recommend_chart({}, ["类目", "数值"], rows, None)["chart_type"], expected)
        for length, expected in ((8, "bar"), (9, "horizontal_bar")):
            rows = [["甲" * length, 10], ["乙" * length, 20]]
            self.assertEqual(recommend_chart({}, ["类目", "数值"], rows, None)["chart_type"], expected)
        result = recommend_chart({"group_by": [{"field": "a"}, {"field": "b"}]}, ["甲", "乙", "丙"],
                                 [[1, 2, 5], [3, 4, 9]], None)
        self.assertEqual(result["chart_type"], "table_only")

    def test_empty_nonfinite_and_unverified_are_always_table_only(self):
        for rows, badge in (([], "已核实"), ([[float("nan")]], "已核实"), ([[float("inf")]], "已核实"),
                            ([[Decimal("-Infinity")]], "已核实"), ([[12]], "答案未核实")):
            chart = recommend_chart({}, ["数值"], rows, None, verification_badge=badge)
            self.assertEqual(chart["chart_type"], "table_only")
            self.assertTrue(chart["unverified_chart_warning"])
            self.assertEqual(chart["series"], [])

    def test_caliber_card_and_catalog_units(self):
        metric = {
            "name": "标准数量", "business_definition": "按唯一记录计数", "calculation_notes": "同日去重",
            "unit": "笔",
        }
        catalog = Mock()
        catalog.get_metric.return_value = {**metric, "source_table": "sample_events"}
        catalog.get_table.return_value = {"name": "事件明细"}
        catalog.get_table_max_dates.return_value = {"sample_events": "2025-02-10"}
        checklist = {"metrics": [{"metric_id": "sample_count"}, {"metric_id": "sample_count"}]}
        card = build_caliber_card(checklist, ["sample_events", "sample_events"], catalog, as_of="2025-02-11")
        catalog.get_table_max_dates.assert_called_once_with(as_of="2025-02-11")
        self.assertEqual(card, {
            "as_of": "2025-02-11", "metrics": [{"metric_id": "sample_count", **metric}],
            "sources": [{"table": "sample_events", "business_name": "事件明细", "latest_data_date": "2025-02-10"}],
        })
        self.assertIsNone(build_caliber_card({}, [], catalog, as_of="2025-02-11"))
        chart = recommend_chart(checklist, ["数量"], [[2576]], catalog)
        self.assertEqual(chart["unit_formats"]["数量"], "#,##0")


class ExportResultTests(unittest.TestCase):
    def test_csv_bom_unicode_exact_values_and_limit(self):
        payload = export_result_bytes(
            ["名称", "数值"], (["中文，含逗号", Decimal("123.456789123456789")] for _ in range(5001)),
        )
        self.assertTrue(payload.startswith(codecs.BOM_UTF8))
        rows = list(csv.reader(StringIO(payload.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 5001)
        self.assertEqual(rows[0], ["名称", "数值"])
        self.assertEqual(rows[-1], ["中文，含逗号", "123.456789123456789"])

    def test_xlsx_numeric_cells_and_extended_precision_are_preserved(self):
        decimals = Decimal("0.123456789123456789")
        payload = export_result_bytes(
            ["名称", "数值", "精确数", "编号", "文本"], [["中文", 12345.678912345, decimals, 123456789012345678, "=1+1"]],
            fmt="xlsx", title="数据/结果",
        )
        book = load_workbook(BytesIO(payload))
        self.addCleanup(book.close)
        sheet = book.active
        self.assertEqual(sheet.title, "数据_结果")
        self.assertEqual(sheet.freeze_panes, "A2")
        self.assertEqual(sheet.auto_filter.ref, "A1:E2")
        self.assertTrue(sheet["A1"].font.bold)
        self.assertEqual(sheet["A2"].value, "中文")
        self.assertEqual(sheet["B2"].value, 12345.678912345)
        self.assertEqual(sheet["B2"].data_type, "n")
        self.assertEqual(Decimal(sheet["C2"].value), decimals)
        self.assertEqual(int(sheet["D2"].value), 123456789012345678)
        self.assertEqual(sheet["E2"].value, "=1+1")
        self.assertEqual(sheet["E2"].data_type, "s")

    def test_xlsx_row_limit_and_invalid_format(self):
        payload = export_result_bytes(["数量"], ([index] for index in range(5001)), fmt="xlsx")
        book = load_workbook(BytesIO(payload), read_only=True)
        self.addCleanup(book.close)
        self.assertEqual(book.active.max_row, 5001)
        self.assertEqual(book.active["A5001"].value, 4999)
        with self.assertRaises(ValueError):
            export_result_bytes([], [], fmt="txt")
