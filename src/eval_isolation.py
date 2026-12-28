"""判断评测数据的公开范围，盲测报告仅允许导出统计值。"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

if __package__:
    from .eval_scoring import BLIND_FAILURE_LABELS
    from .project_paths import PROJECT_ROOT
else:
    from eval_scoring import BLIND_FAILURE_LABELS
    from project_paths import PROJECT_ROOT


BLIND_NAME_PREFIXES = ("test_", "blind_", "paraphrase_", "v2_test_", "external_")
_PUBLIC_PATHS = (Path("eval/dev_benchmark_v2.json"), Path("eval/multi_turn_dev_v3.json"))
_BLIND_SPLITS = {"test", "blind", "external", "paraphrase"}
BENCHMARK_MODE_LABELS = {"single_turn": "单轮", "multi_turn": "多轮"}

_METRIC_LABELS = {
    "runs": "重复评测次数",
    "total_questions": "题目总数",
    "total_attempts": "评测总次数",
    "total_groups": "会话组总次数",
    "groups_passed": "通过组数",
    "group_pass_rate": "组通过率",
    "total_turns": "会话轮次总数",
    "turns_passed": "通过轮次",
    "turn_accuracy": "轮次通过率",
    "numeric_passed": "数值通过次数",
    "numeric_accuracy": "数值正确率",
    "process_compliance_rate": "过程合规率",
    "verified_wrong_number_rate": "已核实错数率",
    "unverified_fallback_rate": "未核实兜底占比",
    "unverified_fallback_accuracy": "未核实兜底正确率",
    "unverified_wrong_number_rate": "未核实兜底错数率",
    "false_block_rate": "核对误拦率",
    "clarification_precision": "澄清精确率",
    "clarification_recall": "澄清召回率",
    "over_clarification_rate": "过度澄清率",
    "rejection_accuracy": "拒答准确率",
    "table_recall": "表召回率",
    "field_recall": "字段召回率",
    "value_hit_rate": "数值命中率",
    "consistent_numeric_rate": "多轮数值一致率",
    "avg_llm_calls": "平均模型调用次数",
    "avg_tokens": "平均词元数",
    "avg_latency_ms": "平均耗时（毫秒）",
    "p50_latency_ms": "耗时中位数（毫秒）",
    "p90_latency_ms": "耗时第九十分位数（毫秒）",
    "tool_format_success_rate": "工具调用格式成功率",
}
_CATEGORY_LABELS = {
    "A_standard_metric": "标准指标",
    "B_synonym_colloquial": "同义表达",
    "C_field_selection_trap": "字段选择",
    "D_join_fanout_dedup": "关联与去重",
    "E1_should_clarify": "应澄清",
    "E2_should_not_clarify": "无需澄清",
    "F_data_and_policy": "数值与制度",
    "G1_should_refuse": "应拒答",
    "G2_should_not_refuse": "可回答",
    "H_analysis_probe": "分析探针",
    "未分类": "未分类",
}


def _has_blind_name(path):
    if isinstance(path, (str, Path)):
        return any(part.casefold().startswith(BLIND_NAME_PREFIXES)
                   for part in str(path).replace("\\", "/").split("/"))
    return False


def _is_public_path(path):
    if not isinstance(path, (str, Path)):
        return False
    path = Path(path)
    for relative in _PUBLIC_PATHS:
        public = PROJECT_ROOT / relative
        if path in (relative, public):
            return public.resolve() == public
    return False


def is_blind_benchmark(benchmark_path=None, *, benchmark=None, report=None, report_path=None) -> bool:
    """只有项目内指定的公开开发集可以按公开模式处理。"""
    sources = [benchmark_path] if benchmark_path is not None else []
    if isinstance(benchmark, (str, Path)):
        sources.append(benchmark)
    if _has_blind_name(report_path):
        return True

    pending = [benchmark, report]
    seen = set()
    while pending:
        item = pending.pop()
        if not isinstance(item, (Mapping, list, tuple)) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, (list, tuple)):
            pending.extend(item)
            continue
        if item.get("blind_mode") or str(item.get("split", "")).strip().casefold() in _BLIND_SPLITS:
            return True
        for key in ("benchmark_path", "benchmark_file", "benchmark_name", "source_path"):
            path = item.get(key)
            if path is not None:
                if _has_blind_name(path):
                    return True
                if key in {"benchmark_path", "benchmark_file", "source_path"}:
                    sources.append(path)
        if _has_blind_name(item.get("name")):
            return True
        for key in ("metadata", "benchmark", "questions", "records", "groups", "turns"):
            nested = item.get(key)
            if key == "benchmark" and isinstance(nested, (str, Path)):
                sources.append(nested)
            else:
                pending.append(nested)
    if not sources and report_path is not None:
        sources.append(report_path)
    return not sources or not all(_is_public_path(path) for path in sources)


def _numeric_summary(data):
    return {
        key: value for key, value in data.items()
        if key in _METRIC_LABELS and (type(value) is int or (type(value) is float and math.isfinite(value)))
    }


def _error_summary(data):
    if not isinstance(data, Mapping):
        return {}
    summary = {}
    for code, count in data.items():
        if type(count) is int and count >= 0:
            safe_code = code if code in BLIND_FAILURE_LABELS else "other"
            summary[safe_code] = summary.get(safe_code, 0) + count
    return summary


def blind_summary(report: dict) -> dict:
    """保留固定指标及数值，将未知分类与错误名称匿名化。"""
    summary = _numeric_summary(report)
    mode = report.get("benchmark_mode")
    if isinstance(mode, str):
        label = BENCHMARK_MODE_LABELS.get(mode, mode)
        if label in BENCHMARK_MODE_LABELS.values():
            summary["benchmark_mode"] = label
    if isinstance(report.get("error_distribution"), Mapping):
        summary["error_distribution"] = _error_summary(report["error_distribution"])
    if isinstance(report.get("by_category"), Mapping):
        categories = {}
        anonymous = 0
        for category, metrics in report["by_category"].items():
            if not isinstance(metrics, Mapping):
                continue
            safe_metrics = _numeric_summary(metrics)
            if isinstance(metrics.get("error_distribution"), Mapping):
                safe_metrics["error_distribution"] = _error_summary(metrics["error_distribution"])
            if not safe_metrics:
                continue
            if category not in _CATEGORY_LABELS:
                anonymous += 1
                category = f"其他分类 {anonymous}"
            categories[category] = safe_metrics
        summary["by_category"] = categories
        if "error_distribution" not in summary:
            counts = Counter()
            for metrics in categories.values():
                counts.update(metrics.get("error_distribution", {}))
            if counts:
                summary["error_distribution"] = dict(counts)
    return summary


def export_blind_summary_excel(report: dict, excel_path: Path) -> None:
    from openpyxl import Workbook

    summary = blind_summary(report)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "盲测评测汇总"

    def append(*values):
        sheet.append(values)
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, str):
                # 显式按文本保存，避免首字符被电子表格软件解释为公式。
                cell.data_type = "s"

    append("分类", "指标", "数值")
    if summary.get("benchmark_mode"):
        append("全量", "题集模式", summary["benchmark_mode"])
    for scope, metrics in [("全量", summary), *summary.get("by_category", {}).items()]:
        label = _CATEGORY_LABELS.get(scope, scope)
        for key, title in _METRIC_LABELS.items():
            if key in metrics:
                append(label, title, metrics[key])
        for code, count in metrics.get("error_distribution", {}).items():
            append(label, BLIND_FAILURE_LABELS[code], count)
    workbook.save(excel_path)
