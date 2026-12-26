"""在只读库上逐个核对迁移指标与旧目录参考 SQL。"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_unified_catalog import read_json, write_json
from catalog import CatalogStore
from db_connector import SQLiteConnector
from project_paths import CATALOG_DIR, DEFAULT_AS_OF, EVAL_RUNS_DIR, LEGACY_V2_PLATFORM_DIR
from security_policy import SQLExecutionError

REFERENCE_PATH = LEGACY_V2_PLATFORM_DIR / "metrics" / "metric_reference_v2.json"
REPORT_PATH = EVAL_RUNS_DIR / "metrics_migration_report.json"
EXPECTED_METRIC_COUNT = 95
EXPECTED_PHASE1_COUNT = 66


def metric_sql_parameters(business_period, as_of=DEFAULT_AS_OF):
    return {"as_of": as_of, "period_start": business_period["start_date"], "period_end": business_period["end_date"]}


def _scalar(connector, sql, params):
    result = connector.execute_readonly(sql, params, max_rows=2)
    if result["row_count"] != 1 or len(result["columns"]) != 1 or result["truncated"]:
        raise ValueError("指标 SQL 应恰好返回一行一列")
    value = result["rows"][0][0]
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("指标 SQL 未返回有限数值")
    return value


def _matches(left, right):
    if isinstance(left, int) and isinstance(right, int):
        return left == right
    return math.isclose(left, right, rel_tol=1e-13, abs_tol=1e-13)


def verify_metrics_migration(catalog_dir=CATALOG_DIR, reference_path=REFERENCE_PATH, db_connector=None):
    connector = db_connector if db_connector is not None else SQLiteConnector()
    catalog_dir = Path(catalog_dir)
    store = CatalogStore(catalog_dir, db_connector=connector)
    catalog = read_json(catalog_dir / "metrics.json")
    reference = read_json(Path(reference_path))
    params = metric_sql_parameters(catalog["business_period"])
    reference_params = metric_sql_parameters(reference["business_period"])
    reference_index = {item["metric_id"]: item for item in reference["metrics"]}
    if len(reference_index) != len(reference["metrics"]):
        raise ValueError("参考指标清单的指标 ID 重复")
    phase1 = {item["metric_id"] for item in store.list_metrics("phase1")}
    metrics = store.list_metrics("all")
    comparisons = []
    errors = []
    if len(metrics) != EXPECTED_METRIC_COUNT or len(reference_index) != EXPECTED_METRIC_COUNT:
        errors.append(f"迁移与参考目录均须包含 {EXPECTED_METRIC_COUNT} 项指标")
    if len(phase1) != EXPECTED_PHASE1_COUNT:
        errors.append(f"阶段 1 须包含 {EXPECTED_PHASE1_COUNT} 项指标")
    if params != reference_params:
        errors.append("迁移目录和参考目录的业务周期不一致")
    for metric in metrics:
        metric_id = metric["metric_id"]
        item = {"metric_id": metric_id, "name": metric["name"], "phase1": metric_id in phase1,
                "compiled_value": None, "reference_value": None, "matched": False}
        expected = reference_index.pop(metric_id, None)
        if expected is None:
            item["reason"] = "旧目录缺少对应指标"
        else:
            problems = []
            for entry, sql_key, value_key, label in (
                (metric, "compiled_sql", "compiled_value", "迁移 SQL"),
                (expected, "reference_sql", "reference_value", "参考 SQL"),
            ):
                try:
                    item[value_key] = _scalar(connector, entry[sql_key], params)
                except (SQLExecutionError, ValueError, KeyError) as error:
                    problems.append(f"{label} 执行失败（{error}）")
            if problems:
                item["reason"] = "。".join(problems)
            elif _matches(item["compiled_value"], item["reference_value"]):
                item["matched"] = True
            else:
                item["reason"] = "两套 SQL 的执行结果不一致"
        comparisons.append(item)

    missing = [{"metric_id": metric_id, "name": item["name"], "matched": False,
                "reason": "统一目录缺少参考指标"} for metric_id, item in reference_index.items()]
    differences = [item for item in comparisons if not item["matched"]] + missing
    return {"total_metrics": len(metrics), "phase1_metrics": len(phase1),
            "matched_count": sum(item["matched"] for item in comparisons),
            "mismatched_count": len(differences), "mismatches": differences,
            "errors": errors, "parameters": params, "comparisons": comparisons,
            "ok": not errors and not differences}


def main():
    parser = argparse.ArgumentParser(description="核验统一目录中的全部 95 项指标")
    parser.add_argument("--report", type=Path, default=REPORT_PATH, help="核验报告路径")
    args = parser.parse_args()
    try:
        report = verify_metrics_migration()
        args.report.parent.mkdir(parents=True, exist_ok=True)
        write_json(args.report, report)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        parser.exit(1, f"指标迁移核验失败（{error}）\n")
    print(f"指标核验完成，{report['matched_count']}/{report['total_metrics']} 项一致，"
          f"阶段 1 共 {report['phase1_metrics']} 项。报告位于 {args.report}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
