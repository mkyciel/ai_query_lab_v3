"""运行仓库公开开发集的阶段 1 评测。"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from blind_eval_runner import _current_catalog_revision, _load_query_runner, _run_scored_attempt, _validate_options
from catalog import CatalogStore
from distractor_eval import physical_tables, report_sql_question_ids
from eval_isolation import is_blind_benchmark
from eval_scoring import aggregate_eval_report
from model_config import load_config
from project_paths import DEFAULT_AS_OF, EVAL_DIR, EVAL_RUNS_DIR, PROJECT_ROOT


PUBLIC_BENCHMARK = EVAL_DIR / "dev_benchmark_v2.json"
_NON_SQL_BEHAVIORS = {"doc_rag", "clarify", "reject"}
_ROUTE_LABELS = {"direct_metric": "直算", "tool_loop": "工具循环"}
_CONDITION_RULES = {"V3", "V4", "V5"}
_VERIFICATION_RULES = tuple(f"V{number}" for number in range(1, 8))
_RESULT_DETAILS = (
    "sql", "checklist", "route_reason", "unverified_reason",
    "query_conditions_summary", "chosen_caliber_notice",
)


def _verification_details(verification):
    if not verification:
        return None
    return {
        **{key: verification.get(key) for key in ("level", "status", "passed", "is_fallback")},
        "issues": [
            {key: issue.get(key) for key in ("rule_id", "severity", "message_for_user", "message_for_model")}
            for issue in verification.get("issues") or []
        ],
        "notes": verification.get("notes") or [],
    }


def _failed_rules(record):
    return [
        issue["rule_id"] for issue in ((record.get("verification") or {}).get("issues") or [])
        if issue.get("rule_id") in _VERIFICATION_RULES and issue.get("severity") == "failed"
    ]


def _tool_counts(result):
    calls = result.get("tool_trace") or []
    return {
        "tool_calls_total": result.get("tool_calls_total", len(calls)),
        # 执行失败或安全拒绝仍可能来自格式正确的工具调用。
        "tool_calls_valid": result.get("tool_calls_valid", sum(
            call.get("error_code") != "INVALID_PARAM" for call in calls
        )),
    }


def _public_baseline_path(path):
    path = path.absolute()
    directory = EVAL_RUNS_DIR.absolute()
    if not path.is_relative_to(directory) or is_blind_benchmark(PUBLIC_BENCHMARK, report_path=path):
        raise ValueError("v2 基线文件须位于公开报告目录，且不能使用盲测文件")
    try:
        resolved = path.resolve()
        if (directory.resolve() != directory or not resolved.is_relative_to(directory)
                or any(part.is_symlink() for part in (path, *path.parents) if part.is_relative_to(directory))
                or is_blind_benchmark(PUBLIC_BENCHMARK, report_path=resolved)
                or not resolved.is_file()):
            raise ValueError("v2 基线须为公开报告目录内的普通文件，不可使用符号链接")
    except (OSError, RuntimeError):
        raise ValueError("无法校验 v2 基线文件路径") from None
    return resolved


def _check_v2_baseline(report, sql_question_ids, as_of, report_date):
    if report_sql_question_ids(report) != sql_question_ids:
        raise ValueError("v2 基线的 SQL 题号集合与本次评测不一致或缺失")
    metadata = report.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ValueError("v2 基线的报告元数据格式无效")
    observation_days = [value for value in (report.get("as_of"), metadata.get("as_of")) if value is not None]
    if not observation_days:
        raise ValueError("v2 基线缺少观测日（as_of）")
    if any(value != as_of for value in observation_days):
        raise ValueError("v2 基线的观测日与本次评测不一致")
    dates = [value for value in (report.get("date"), report.get("report_date"), metadata.get("report_date"))
             if value is not None]
    try:
        days = {datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().date().isoformat()
                for value in dates if isinstance(value, str)}
    except ValueError:
        days = set()
    if days != {report_date} or any(not isinstance(value, str) for value in dates):
        raise ValueError("v2 基线须包含当天的有效报告日期")


def _load_v2_baseline(value, *, sql_question_ids, as_of, report_date):
    if value is None:
        return None, None
    if type(value) not in (int, float, str) and not isinstance(value, Path):
        raise ValueError("同日 v2 基线须为正确率或 JSON 汇总路径")
    try:
        accuracy = float(value)
    except (TypeError, ValueError):
        path = _public_baseline_path(Path(value))
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError("无法读取 v2 基线，请提供数值或有效的 JSON 汇总文件") from None
        if not isinstance(report, dict) or is_blind_benchmark(PUBLIC_BENCHMARK, report=report):
            raise ValueError("请提供非盲测的 v2 基线汇总文件")
        _check_v2_baseline(report, sql_question_ids, as_of, report_date)
        metrics = report.get("sql_metrics")
        accuracy = metrics.get("numeric_accuracy") if isinstance(metrics, dict) else None
        if accuracy is None:
            accuracy = report.get("numeric_accuracy")
        source = str(path)
    else:
        source = "手动输入"
    if type(accuracy) not in (int, float) or not 0 <= accuracy <= 1:
        raise ValueError("同日 v2 基线正确率须介于 0 和 1 之间")
    return accuracy, source


def select_questions(benchmark, *, scope="phase1", include_non_sql=True, catalog=None):
    catalog = CatalogStore(scope=scope) if catalog is None else catalog
    allowed = {name.casefold() for name in catalog.get_scope_tables(scope)}
    selected = []
    for question in benchmark["questions"]:
        sql = question.get("ground_truth_sql")
        if sql:
            required = physical_tables(sql)
            if required and required <= allowed:
                selected.append(question)
        elif include_non_sql and question.get("expected_behavior") in _NON_SQL_BEHAVIORS:
            selected.append(question)
    return selected


def _condition_shapes(sql):
    """抽取可对比的谓词、分组表达式，忽略列限定符与大小写。"""
    tree = parse_one(sql, read="sqlite")
    if tree is None:
        return set()
    normalized = tree.transform(
        lambda node: exp.column(node.name.casefold()) if isinstance(node, exp.Column)
        and isinstance(node.this, exp.Identifier) else node
    )

    def conjuncts(node):
        if isinstance(node, exp.Paren):
            yield from conjuncts(node.this)
        elif isinstance(node, exp.And):
            for term in (node.this, node.expression):
                yield from conjuncts(term)
        else:
            yield node

    def grouping_terms(group):
        projections = []
        if isinstance(group.parent, exp.Select):
            for selected in group.parent.expressions:
                expression = selected.unalias()
                if expression.is_star:
                    # 通配列展开后的宽度未知，后续位置无法静态对应。
                    break
                projections.append(expression)
        for term in group.expressions:
            if isinstance(term, exp.Literal) and term.is_int:
                index = int(term.this) - 1
                if 0 <= index < len(projections):
                    term = projections[index]
            yield term

    shapes = {
        (clause.key, term.sql(dialect="sqlite", comments=False))
        for clause in normalized.find_all(exp.Where, exp.Having)
        for term in conjuncts(clause.this)
    }
    shapes.update(
        ("group", term.sql(dialect="sqlite", comments=False))
        for group in normalized.find_all(exp.Group) for term in grouping_terms(group)
    )
    return shapes


def _condition_diagnostic(question, result, score=None):
    """核对已交付结果，另外标记需要复核的参考 SQL 结构差异。"""
    if not question.get("ground_truth_sql") or result.get("status") not in {
        "answered", "unverified_fallback", "no_data",
    }:
        return False, False
    issues = (result.get("verification") or {}).get("issues") or []
    known = any(
        issue.get("rule_id") in _CONDITION_RULES and issue.get("severity") == "failed"
        for issue in issues
    )
    if known:
        if score and score.get("numeric_passed") and result.get("status") == "unverified_fallback":
            return False, True
        return True, False
    try:
        required = _condition_shapes(question["ground_truth_sql"])
        actual = _condition_shapes(result["sql"]) if result.get("sql") else set()
        return False, bool(required - actual)
    except SqlglotError:
        return False, True


def _gate(actual, target, *, minimum=True):
    if actual is None or target is None:
        passed = None
    else:
        passed = actual >= target if minimum else actual <= target
    return {"actual": actual, "target": target, "passed": passed}


def _failed_attempt(row):
    return (not row.get("numeric_passed") or not row.get("process_compliant")
            or row.get("condition_loss") or row.get("is_false_block"))


def summarize_report(records, *, runs, metadata, v2_baseline=None, complete_cohort=True):
    report = aggregate_eval_report(records, runs=runs, metadata=metadata)
    report["failed_rule_counts"] = dict.fromkeys(_VERIFICATION_RULES, 0)
    for row in records:
        for rule in _failed_rules(row):
            report["failed_rule_counts"][rule] += 1
    for key in ("tool_calls_total", "tool_calls_valid"):
        report[key] = sum(row.get(key, 0) for row in records)
    sql_records = [row for row in records if row["is_sql"]]
    sql_metrics = aggregate_eval_report(sql_records, runs=runs)
    report["total_questions"] = len({row["question_id"] for row in records})
    report["sql_questions"] = len({row["question_id"] for row in sql_records})
    report["sql_question_ids"] = sorted({str(row["question_id"]) for row in sql_records})
    if metadata.get("model"):
        report["model"] = metadata["model"]
    report["catalog_revision"] = metadata["catalog_revision"]
    report["sql_metrics"] = sql_metrics
    report["condition_loss_or_replacement_count"] = sum(row.get("condition_loss", False) for row in sql_records)
    report["condition_review_count"] = sum(row.get("condition_review", False) for row in sql_records)
    report["by_route"] = {}
    for route in _ROUTE_LABELS:
        attempts = [row for row in records if row.get("route") == route]
        metrics = aggregate_eval_report(attempts, runs=runs)
        report["by_route"][route] = {
            key: metrics[key] for key in (
                "total_attempts", "p50_latency_ms", "p90_latency_ms", "avg_llm_calls", "avg_tokens",
            )
        }
    direct = report["by_route"]["direct_metric"]
    confirmed = report["condition_loss_or_replacement_count"]
    unresolved = any(row.get("condition_review") and _failed_attempt(row) for row in sql_records)
    gates = {
        "complete_cohort": _gate(1 if complete_cohort and runs >= 3 and sql_records else None, 1),
        "numeric_accuracy": _gate(sql_metrics["numeric_accuracy"] if sql_records else None, v2_baseline),
        "condition_loss_or_replacement_count": _gate(
            None if not confirmed and unresolved else confirmed, 0, minimum=False,
        ),
        **{
            key: _gate(sql_metrics[key] if any(
                row["stage_diagnostics"].get(key) is not None for row in sql_records
            ) else None, 0.95)
            for key in ("table_recall", "field_recall")
        },
        "false_block_rate": _gate(
            sql_metrics["false_block_rate"] if sql_metrics["numeric_passed"] else None, 0.05, minimum=False,
        ),
        "direct_p50_latency_ms": _gate(
            direct["p50_latency_ms"] if direct["total_attempts"] else None, 5000, minimum=False,
        ),
        "direct_avg_llm_calls_min": _gate(
            direct["avg_llm_calls"] if direct["total_attempts"] else None, 1,
        ),
        "direct_avg_llm_calls_max": _gate(
            direct["avg_llm_calls"] if direct["total_attempts"] else None, 2, minimum=False,
        ),
    }
    checks = [item["passed"] for item in gates.values()]
    report["acceptance"] = gates
    report["passed"] = False if False in checks else (None if None in checks else True)
    report["records"] = records
    return report


def run_phase1_eval(*, scope="phase1", include_non_sql=True, runs=3, concurrency=4,
                    thinking=None, shadow_fallback=False, limit=None, v2_baseline=None, query_runner=None):
    _validate_options(runs, scope, concurrency)
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("调试题量必须为正整数")
    if is_blind_benchmark(benchmark_path=PUBLIC_BENCHMARK):
        raise ValueError("公开开发集脚本仅接受仓库指定的公开题集")
    benchmark = json.loads(PUBLIC_BENCHMARK.read_text(encoding="utf-8"))
    if is_blind_benchmark(PUBLIC_BENCHMARK, benchmark=benchmark):
        raise ValueError("公开开发集脚本仅接受仓库指定的公开题集")
    questions = select_questions(benchmark, scope=scope, include_non_sql=include_non_sql)
    all_count = len(questions)
    if limit is not None:
        questions = questions[:limit]
    if not questions:
        raise ValueError("当前范围没有可评测题目")
    as_of = benchmark.get("as_of", DEFAULT_AS_OF)
    report_date = datetime.now().astimezone().date().isoformat()
    v2_baseline, baseline_source = _load_v2_baseline(
        v2_baseline, sql_question_ids={str(item["id"]) for item in questions if item.get("ground_truth_sql")},
        as_of=as_of, report_date=report_date,
    )
    config = load_config() if query_runner is None else None
    metadata = {
        "scope": scope, "as_of": as_of, "catalog_revision": _current_catalog_revision(),
        "benchmark_path": str(PUBLIC_BENCHMARK.resolve().relative_to(PROJECT_ROOT)),
        "benchmark_version": benchmark.get("version"),
        "thinking_mode": thinking,
        "shadow_fallback": shadow_fallback, "report_date": report_date,
        "model": config.get("model") if config else None,
        "same_day_v2_baseline": v2_baseline,
        "v2_baseline_source": baseline_source,
    }
    records = []
    runner = query_runner if query_runner is not None else _load_query_runner()
    with ThreadPoolExecutor(max_workers=min(len(questions), concurrency)) as executor:
        for run in range(1, runs + 1):
            def attempt(question):
                return _run_scored_attempt(
                    question, runner=runner, run=run, scope=scope, as_of=as_of,
                    thinking_mode=thinking, shadow_fallback=shadow_fallback,
                    **({"config": config} if config is not None else {}),
                )

            for detail in executor.map(attempt, questions):
                result = detail["result"]
                result.pop("flow_step_details", None)
                question = detail["question"]
                loss, review = _condition_diagnostic(question, result, detail["score"])
                trace = result.get("flow_trace") or {}
                steps = trace.get("steps") or []
                flow_summary = {
                    "end": trace.get("end"),
                    "nodes": list(dict.fromkeys(step["node_id"] for step in steps)),
                    "edges": list(dict.fromkeys(edge for step in steps for edge in (
                        step["exit_edge"] if isinstance(step.get("exit_edge"), list) else [step.get("exit_edge")]
                    ) if edge)),
                }
                records.append({
                    **detail["score"], "run": run, "flow_summary": flow_summary, "is_sql": bool(question.get("ground_truth_sql")),
                    **({"flow_trace": {**trace, "steps": [
                        {key: value for key, value in step.items() if key != "details"} for step in steps
                    ]}} if trace else {}),
                    **{key: result.get(key) for key in _RESULT_DETAILS}, **_tool_counts(result),
                    "verification": _verification_details(result.get("verification")),
                    "route": result.get("route"), "condition_loss": loss, "condition_review": review,
                    "catalog_revision": result.get("catalog_revision", metadata["catalog_revision"]),
                    **({"shadow_comparison": result.get("shadow_comparison")} if shadow_fallback else {}),
                })
    return summarize_report(records, runs=runs, metadata=metadata, v2_baseline=v2_baseline,
                            complete_cohort=len(questions) == all_count)


def _markdown_row(*cells):
    return "| " + " | ".join(str(cell).replace("|", r"\|").replace("\n", " ") for cell in cells) + " |"


def render_markdown(report):
    sql = report["sql_metrics"]
    outcome = {True: "通过", False: "未通过", None: "待判定"}[report["passed"]]
    lines = [
        "# 阶段 1 公开开发集评测", "",
        f"目录版本 `{report['catalog_revision']}` · 作用域 `{report['metadata']['scope']}` · "
        f"{report['total_questions']} 题（SQL {report['sql_questions']} 题） · {report['runs']} 轮", "",
        f"**阶段验收结果** {outcome}", "",
        "| SQL 题指标 | 结果 |",
        "| --- | ---: |",
    ]
    for key, label in (
        ("numeric_accuracy", "数值正确率"), ("process_compliance_rate", "过程合规率"),
        ("table_recall", "表召回率"), ("field_recall", "字段召回率"),
        ("false_block_rate", "核对误拦率"), ("verified_wrong_number_rate", "已核实错数率"),
        ("unverified_fallback_rate", "未核实占比"), ("unverified_fallback_accuracy", "未核实正确率"),
        ("unverified_wrong_number_rate", "未核实错数率"), ("consistent_numeric_rate", "多轮数值一致率"),
    ):
        value = "待评测" if key == "consistent_numeric_rate" and report["runs"] < 3 else f"{sql[key]:.2%}"
        if key == "unverified_fallback_accuracy" and not sql["unverified_fallback_rate"]:
            value = "无兜底样本"
        lines.append(f"| {label} | {value} |")
    total, valid = report["tool_calls_total"], report["tool_calls_valid"]
    tool_rate = f"{valid / total:.2%}（{valid}/{total}）" if total else "无工具调用"
    lines.extend([
        f"| 首次即通过 | {sql.get('first_submit_passed_count', 0)} 次（{sql.get('first_submit_passed_rate', 0):.2%}） |",
        f"| 退回后通过 | {sql.get('retry_passed_count', 0)} 次（{sql.get('retry_passed_rate', 0):.2%}） |",
        f"| 触发页面提示 | {sql.get('advisory_hints_count', 0)} 次 |",
        f"| 触发页面提示且数值错误 | {sql.get('advisory_hints_wrong_count', 0)} 次 |",
        f"| 条件或分组丢失或替换 | {report['condition_loss_or_replacement_count']} 次 |",
        f"| 条件或分组结构待复核 | {report['condition_review_count']} 次 |", "",
        "通过率按 SQL 题作答次数计算。同一作答出现多条页面提示时计一次。", "",
        f"工具调用格式正确率 {tool_rate}", "",
        "SQL 结构差异可能来自等价改写。数值与流程均通过的结构差异单独列示。", "",
        "## 阶段验收检查", "",
        "| 检查项 | 结果 |",
        "| --- | --- |",
    ])
    for key, label in (
        ("complete_cohort", "完整题集与至少三轮"),
        ("numeric_accuracy", "数值正确率不低于同日 v2 基线"),
        ("condition_loss_or_replacement_count", "条件或分组悄悄丢失或替换为零"),
        ("table_recall", "表召回率至少 95%"), ("field_recall", "字段召回率至少 95%"),
        ("false_block_rate", "核对误拦率至多 5%"),
        ("direct_p50_latency_ms", "直算中位耗时至多 5 秒"),
        ("direct_avg_llm_calls_min", "直算平均调用至少 1 次"),
        ("direct_avg_llm_calls_max", "直算平均调用至多 2 次"),
    ):
        state = {True: "通过", False: "未通过", None: "待判定"}[report["acceptance"][key]["passed"]]
        lines.append(f"| {label} | {state} |")
    baseline = report["metadata"].get("same_day_v2_baseline")
    if baseline is not None:
        lines.extend(["", f"同日 v2 基线正确率 {baseline:.2%}。"])
    lines.extend([
        "", "## 执行路径", "",
        "| 路径 | 次数 | P50（毫秒） | P90（毫秒） | 平均模型调用 | 平均词元数 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    route_metrics = [(label, report["by_route"][route]) for route, label in _ROUTE_LABELS.items()]
    for label, metrics in [*route_metrics, ("全部路径", report)]:
        count = metrics["total_attempts"]
        values = [f"{metrics[key]:.2f}" if count else "—" for key in (
            "p50_latency_ms", "p90_latency_ms", "avg_llm_calls", "avg_tokens",
        )]
        lines.append(f"| {label} | {count} | " + " | ".join(values) + " |")
    lines.extend(["", "## 核对退回规则分布", "", "| 规则 | 触发次数 |", "| --- | ---: |"])
    lines.extend(f"| {rule} | {count} |" for rule, count in report["failed_rule_counts"].items())
    lines.extend(["", "## 未通过或未核实题目", ""])
    failed = [row for row in report["records"] if _failed_attempt(row)]
    if failed:
        lines.extend(["| 题号 | 轮次 | 路径 | 失败原因 | 触发核对规则 |", "| --- | --- | --- | --- | --- |"])
        routes = {**_ROUTE_LABELS, "policy_qa": "制度问答", "clarify": "澄清", "reject": "拒答"}
        for row in failed:
            route = row.get("route")
            reason = (row.get("business_failure_reason") or row.get("numeric_failure_reason")
                      or row.get("failure_reason") or row.get("unverified_reason"))
            if not reason:
                reason = ("条件或分组丢失或替换" if row.get("condition_loss") else
                          "核对误拦" if row.get("is_false_block") else "未通过评分")
            lines.append(_markdown_row(
                row["question_id"], row["run"], routes.get(route, route) or "—",
                reason, "、".join(dict.fromkeys(_failed_rules(row))) or "—",
            ))
    else:
        lines.append("无")
    lines.extend(["", "## 数值与流程均通过，仅 SQL 结构与参考有差异（待复核）", ""])
    review_counts = Counter(
        row["question_id"] for row in report["records"] if row.get("condition_review") and not _failed_attempt(row)
    )
    if review_counts:
        lines.extend(["| 题号 | 待复核轮数 |", "| --- | ---: |"])
        lines.extend(_markdown_row(question_id, count) for question_id, count in review_counts.items())
    else:
        lines.append("无")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="运行阶段 1 公开开发集评测", add_help=False)
    parser._optionals.title = "选项"
    parser.add_argument("-h", "--help", action="help", help="显示帮助并退出")
    parser.add_argument("--scope", choices=("phase1", "all"), default="phase1", help="目录作用域")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--include-non-sql", dest="include_non_sql", action="store_true",
                           help="包含纯制度、澄清与拒答题（默认）")
    selection.add_argument("--sql-only", dest="include_non_sql", action="store_false", help="仅运行 SQL 题")
    parser.set_defaults(include_non_sql=True)
    parser.add_argument("--runs", type=int, default=3, help="评测轮数")
    parser.add_argument("--concurrency", type=int, default=4, help="每轮并发数")
    parser.add_argument("--thinking", choices=("disabled", "enabled"), help="覆盖思考模式")
    parser.add_argument("--shadow-fallback", action="store_true", help="记录影子兜底对照")
    parser.add_argument("--limit", type=int, help="仅运行前若干题，用于调试")
    parser.add_argument("--v2-baseline", help="同日同题 SQL 题 v2 数值正确率（0 至 1）或 JSON 汇总路径")
    parser.add_argument("--out", type=Path, help="JSON 报告路径")
    parser.add_argument("--md-out", type=Path, help="Markdown 报告路径")
    args = parser.parse_args(argv)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
    out = args.out or EVAL_RUNS_DIR / f"phase1_eval_{stamp}.json"
    md_out = args.md_out or out.with_suffix(".md")
    if out.resolve() == md_out.resolve() or any(
        is_blind_benchmark(PUBLIC_BENCHMARK, report_path=path) for path in (out, md_out)
    ):
        parser.error("请为公开 JSON 与 Markdown 报告指定两个不同且非盲测命名的路径")
    try:
        report = run_phase1_eval(
            scope=args.scope, include_non_sql=args.include_non_sql, runs=args.runs, concurrency=args.concurrency,
            thinking=args.thinking, shadow_fallback=args.shadow_fallback, limit=args.limit,
            v2_baseline=args.v2_baseline,
        )
        for path, content in (
            (out, json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"),
            (md_out, render_markdown(report)),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(2, f"评测失败（{error}）\n")
    print(f"已生成 JSON 报告 {out} 与 Markdown 报告 {md_out}")
    return {True: 0, False: 1, None: 3}[report["passed"]]


if __name__ == "__main__":
    sys.exit(main())
