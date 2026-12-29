"""按结果形状推荐图表，生成口径卡片并导出原始结果。"""
from __future__ import annotations

import csv
import re
from collections.abc import Mapping
from decimal import Decimal
from io import BytesIO, StringIO
from itertools import islice
from math import fsum, isfinite
from statistics import mean

import sqlglot
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope

if __package__:
    from .verifier import _set_branches
else:
    from verifier import _set_branches


_EXPORT_LIMIT = 5000
_TIME_GRAINS = {"year", "quarter", "month", "day"}
_TIME_LABEL = re.compile(r"[0-9]{4}(?:-Q[1-4]|-(?:0[1-9]|1[0-2])(?:-(?:0[1-9]|[12][0-9]|3[01]))?)?")
_PERCENT = "0.00%"
_PERCENT_POINTS = '0.00"%"'
_NUMERIC_TYPES = (int, float, Decimal)


def _numeric(value):
    return type(value) in _NUMERIC_TYPES


def _nonfinite(value):
    return ((isinstance(value, float) and not isfinite(value))
            or (isinstance(value, Decimal) and not value.is_finite()))


def _share_label(value):
    text = str(value or "").casefold()
    return any(term in text for term in ("占比", "份额", "比重", "比例", "比率", "%", "％")) or bool(
        re.search(r"(?<![a-z0-9])(?:share|proportion)(?![a-z0-9])", text)
    )


def _format_for(unit, name):
    unit = str(unit or "").casefold()
    if "百分数" in unit or "百分点" in unit:
        return _PERCENT_POINTS
    if _share_label(unit) or _share_label(name):
        return _PERCENT
    if "元" in unit or "人民币" in unit or unit in {"usd", "eur"}:
        return "#,##0.00"
    if unit in {"笔", "人", "件", "张", "期", "次", "条", "个", "count"}:
        return "#,##0"
    return None


def _column_units(checklist, columns, indices, catalog, value_units):
    metrics = (checklist or {}).get("metrics") or ()
    calculations = (checklist or {}).get("derived_calcs") or ()
    result = {}
    for offset, index in enumerate(indices):
        name = columns[index]
        if isinstance(value_units, Mapping):
            unit = value_units.get(name)
        elif isinstance(value_units, str):
            unit = value_units
        elif value_units is None:
            unit = None
        else:
            unit_index = offset if len(value_units) == len(indices) else index
            unit = value_units[unit_index] if unit_index < len(value_units) else None
        if unit is None and catalog is not None and offset < len(metrics):
            identifier = metrics[offset].get("metric_id")
            metric = catalog.get_metric(identifier) if identifier else None
            unit = (metric or {}).get("unit")
        if unit is None and len(metrics) <= offset < len(metrics) + len(calculations):
            if calculations[offset - len(metrics)].get("calc_type") in {"mom", "yoy", "share", "ratio"}:
                unit = "%"
        result[name] = unit
    return result


def _draw(spec, chart_type, columns, values, indices, units, *, categorical=False):
    y_fields = [columns[index] for index in indices]
    spec.update(
        chart_type=chart_type, x_field=columns[0] if categorical else None, y_fields=y_fields,
        unit=units[y_fields[0]] if y_fields and all(units[name] == units[y_fields[0]] for name in y_fields) else None,
        x_labels=[str(value) for value in values[0]] if categorical else [],
        series=[{"field": columns[index], "name": columns[index], "values": values[index]} for index in indices],
        unit_formats={name: _format_for(units[name], name) for name in y_fields},
    )
    return spec


def _share_index(columns, values, indices, units):
    for index in indices:
        column = values[index]
        if any(value is None or value < 0 for value in column) or not any(value > 0 for value in column):
            continue
        name = columns[index]
        if _share_label(name) or _share_label(units[name]):
            # 只需检查总和附近的小范围，避免将很大的整数或 Decimal 强转为浮点数。
            if all(value <= 102 for value in column):
                total = fsum(column)
                if 0.98 <= total <= 1.02 or 98 <= total <= 102:
                    return index
    return None


def _percentage_points(column):
    return all(value <= 102 for value in column) and 98 <= fsum(column) <= 102


def recommend_chart(checklist, columns, rows, catalog, *, verification_badge="已核实", value_units=None) -> dict:
    """返回可直接放入 chart_spec 的声明式对象。"""
    spec = {"chart_type": "table_only", "x_field": None, "y_fields": [],
            "unit": None, "series": [], "x_labels": [], "unit_formats": {}}
    if verification_badge != "已核实":
        spec["unverified_chart_warning"] = "答案未核实，结果仅以表格展示。"
        return spec
    if not rows or not columns:
        spec["unverified_chart_warning"] = "结果为空，无法生成图表。"
        return spec
    if any(_nonfinite(value) for row in rows for value in row):
        spec["unverified_chart_warning"] = "结果含非有限数值，结果仅以表格展示。"
        return spec
    if any(len(row) != len(columns) for row in rows) or len(set(columns)) != len(columns):
        return spec

    values = [list(column) for column in zip(*rows)]
    numeric = [index for index, column in enumerate(values)
               if any(_numeric(value) for value in column)
               and all(value is None or _numeric(value) for value in column)]
    groups = (checklist or {}).get("group_by") or ()
    if len(groups) > 1 or len(rows) > 15:
        return spec
    labels = values[0]
    time_axis = bool(groups and groups[0].get("grain") in _TIME_GRAINS) or len(rows) > 1 and all(
        _TIME_LABEL.fullmatch(str(label)) for label in labels
    )
    dimensions = 1 if time_axis or groups or 0 not in numeric else 0
    measures = [index for index in numeric if index >= dimensions]
    if len(rows) == 1 and 1 <= len(measures) <= 2 and len(columns) == dimensions + len(measures):
        units = _column_units(checklist, columns, measures, catalog, value_units)
        return _draw(spec, "kpi_card", columns, values, measures, units, categorical=bool(dimensions))
    if len(rows) < 2 or not dimensions or not measures or len(columns) != 1 + len(measures):
        return spec
    if any(label is None or not isinstance(label, (str, *_NUMERIC_TYPES)) for label in labels):
        return spec
    units = _column_units(checklist, columns, measures, catalog, value_units)
    if time_axis:
        return _draw(spec, "line", columns, values, measures, units, categorical=True)
    share = _share_index(columns, values, measures, units) if len(rows) <= 6 else None
    if share is not None:
        _draw(spec, "pie", columns, values, [share], units, categorical=True)
        name = columns[share]
        spec["unit_formats"][name] = (
            _PERCENT_POINTS if _percentage_points(values[share])
            else _PERCENT
        )
        return spec
    horizontal = len(rows) > 8 or mean(len(str(label)) for label in labels) > 8
    _draw(spec, "horizontal_bar" if horizontal else "bar", columns, values, measures, units, categorical=True)
    for index in measures:
        name = columns[index]
        if (spec["unit_formats"][name] == _PERCENT and _share_label(name)
                and any(value is not None and value > 1 for value in values[index])):
            spec["unit_formats"][name] = _PERCENT_POINTS
    return spec


def _parse_delivered_sql(sql):
    if not isinstance(sql, str) or not sql.strip():
        return None
    try:
        statements = [item for item in sqlglot.parse(sql, read="sqlite")
                      if item is not None and not isinstance(item, exp.Semicolon)]
    except (SqlglotError, RecursionError):
        return None
    if len(statements) == 1 and isinstance(statements[0], exp.Query):
        return statements[0]
    return None


def _queried_tables(statement):
    pending = [build_scope(statement)]
    seen = set()
    tables = {}
    while pending:
        scope = pending.pop()
        if scope is None or scope in seen:
            continue
        seen.add(scope)
        pending.extend((*_set_branches(scope), *scope.subquery_scopes))
        for _, source in scope.selected_sources.values():
            if isinstance(source, Scope):
                pending.append(source)
            elif isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
                tables.setdefault(source.name.casefold(), source.name)
    return tables


def build_caliber_card(checklist, used_tables, catalog, *, as_of, sql=None, advisory_hints=None) -> dict | None:
    """收集标准指标口径和实际引用表的数据日期。"""
    checklist = checklist or {}
    metric_ids = dict.fromkeys(item.get("metric_id") for item in checklist.get("metrics") or ())
    unused = {item.get("metric_id") if isinstance(item, dict) else item
              for item in checklist.get("unused_inferred_metrics") or ()}
    unused.update(hint.get("metric_id") for hint in advisory_hints or ()
                  if isinstance(hint, dict) and hint.get("type") == "inferred_metric_not_used")
    statement = _parse_delivered_sql(sql)
    reported_names = {name.casefold(): name for name in used_tables or ()}
    if statement is not None:
        try:
            queried = _queried_tables(statement)
        except (SqlglotError, RecursionError):
            queried = reported_names
        names = [reported_names.get(key, key) for key in queried]
    else:
        names = list(reported_names.values())
    actual = {name.casefold() for name in names}
    metrics = []
    for metric_id in filter(None, metric_ids):
        if metric_id in unused:
            continue
        metric = catalog.get_metric(metric_id)
        if metric:
            sources = {name.casefold() for key in ("source_table", "main_table") if (name := metric.get(key))}
            primary = {table.casefold() for table in metric.get("primary_tables") or ()}
            composite = metric.get("depends_on") or metric.get("compose_mode")
            matches_primary = bool(primary) and (primary <= actual if composite else not sources and bool(primary & actual))
            if (actual or statement is not None) and not (sources & actual or matches_primary):
                continue
            metrics.append({
                "metric_id": metric_id,
                "name": metric.get("name"),
                **({"domain": metric["domain"]} if metric.get("domain") else {}),
                "business_definition": metric.get("business_definition"),
                "calculation_notes": metric.get("calculation_notes"),
                "unit": metric.get("unit"),
            })
    dates = catalog.get_table_max_dates(as_of=as_of) if names else {}
    sources = []
    for name in names:
        table = catalog.get_table(name) or {}
        latest = dates.get(name, table.get("latest_data_date"))
        sources.append({
            "table": name, "business_name": table.get("name") or table.get("business_name") or name,
            "latest_data_date": latest if isinstance(latest, str) else None,
        })
    return {"metrics": metrics, "sources": sources, "as_of": as_of} if metrics or sources else None


def _workbook_value(value):
    # Excel 数字只有 15 位有效数字。超出精度或可表示范围时使用文本保留原值。
    if isinstance(value, Decimal):
        if not value.is_finite() or Decimal(format(value, ".15g")) != value:
            return str(value)
        numeric = float(value)
        return numeric if isfinite(numeric) and (numeric or not value) else str(value)
    if type(value) is int and abs(value) >= 10 ** 15:
        return str(value)
    if type(value) is float and (not isfinite(value) or float(format(value, ".15g")) != value):
        return str(value)
    return value


def _csv_value(value):
    # 保留原始数值，避免表格程序把文本单元格解释为公式。
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def export_result_bytes(columns, rows, *, fmt="csv", title="查询结果") -> bytes:
    """导出最多 5,000 行原始结果。高精度 Excel 单元格以文本保真。"""
    if fmt not in {"csv", "xlsx"}:
        raise ValueError("导出格式只支持 CSV 或 Excel")
    limited = islice(rows, _EXPORT_LIMIT)
    if fmt == "csv":
        with StringIO(newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(map(_csv_value, columns))
            writer.writerows(map(_csv_value, row) for row in limited)
            return stream.getvalue().encode("utf-8-sig")

    workbook = Workbook()
    try:
        sheet = workbook.active
        sheet.title = re.sub(r"[\\/*?:\[\]]", "_", title).strip("'")[:31] or "查询结果"
        sheet.freeze_panes = "A2"
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill("solid", fgColor="284B63")
        widths = [12] * len(columns)

        for column_index, value in enumerate(columns, 1):
            cell = sheet.cell(1, column_index, value)
            if isinstance(value, str):
                cell.data_type = "s"
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(wrap_text=True)
            widths[column_index - 1] = max(widths[column_index - 1], min(48, 2 + len(str(value)) * 2))

        for row_index, row in enumerate(limited, 2):
            for column_index, value in enumerate(row, 1):
                value = _workbook_value(value)
                cell = sheet.cell(row_index, column_index, value)
                if isinstance(value, str):
                    cell.data_type = "s"
                if value is not None and column_index <= len(widths):
                    widths[column_index - 1] = max(widths[column_index - 1], min(48, 2 + len(str(value))))
        if columns:
            sheet.auto_filter.ref = sheet.dimensions
            for cell, width in zip(sheet[1], widths):
                sheet.column_dimensions[cell.column_letter].width = width
        with BytesIO() as stream:
            workbook.save(stream)
            return stream.getvalue()
    finally:
        workbook.close()
