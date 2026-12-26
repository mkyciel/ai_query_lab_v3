#!/usr/bin/env python3
"""运行阶段 0 公开开发集工具调用试验，或比较已有报告。"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from math import ceil
from pathlib import Path
from time import monotonic

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.catalog.store import CatalogStore
from src.db_connector import QueryTimeoutError, SQLiteConnector
from src.eval_isolation import is_blind_benchmark
from src.eval_scoring import FAILURE_LABELS, aggregate_eval_report, extract_sql_from_text, score_v3_item
from src.llm_audit import call_llm_audited, capture_llm_calls, suppress_audit_disk_logging
from src.model_config import load_config
from src.project_paths import DEFAULT_AS_OF, EVAL_DIR, EVAL_RUNS_DIR, PROJECT_ROOT
from src.security_policy import SQLExecutionError, SecurityViolationError
from src.time_resolver import resolve_time_expression
from src.toolbox import STAGE0_TOOLS, UnifiedToolbox, openai_tool_schemas


STAGE0_IDS = ["D01", "D03", "D10", "D15", "D11", "D16", "D19", "D22", "D08", "D17",
              "D18", "D20", "D23", "D24", "D26", "D27", "D43", "D45", "D46", "D47"]
_BASELINE_PATH = EVAL_RUNS_DIR / "stage0_v2_baseline_20q.json"
_PUBLIC_BENCHMARK = EVAL_DIR / "dev_benchmark_v2.json"
_LEGACY_PUBLIC_REPORTS = {
    _BASELINE_PATH: "v2_frozen_baseline",
    **{EVAL_RUNS_DIR / f"stage0_{model}_{mode}_20q.json": "stage0_tool_experiment"
       for model in ("flash", "v4pro") for mode in ("nothink", "think")},
}
_PUBLISHED_PRICING = "https://api-docs.deepseek.com/quick_start/pricing/"
# 美元／百万 token，按高峰且缓存未命中估算，输出已含思考 token。
_PEAK_RATES = {"deepseek-flash": (0.30, 1.20), "deepseek-v4-pro": (1.32, 3.96)}
_TOKEN_KEYS = ("prompt_tokens", "completion_tokens", "reasoning_tokens", "total_tokens")
_SUMMARY_METRICS = (
    "total_attempts", "numeric_passed", "numeric_accuracy", "tool_format_success_rate",
    "consistent_numeric_rate", "avg_tokens", "avg_latency_ms", "p50_latency_ms",
)
_FAILURES = {
    **FAILURE_LABELS, "model_request_failed": "模型请求失败", "missing_sql": "未得到 SQL",
    "step_limit": "达到模型调用轮次上限", "sql_timeout": "SQL 执行超时",
}
_SYSTEM_PROMPT = """你是数据分析师。高效调用工具，仅查找回答问题所需的表结构、指标口径、清洗规则和可用数据日期，避免探查无关表。
避开已废弃字段，使用目录登记的关联键。一对多关联要防止重复计数或金额放大，按需要先聚合、去重或判断是否存在。
关联历史版本时，按业务时点匹配有效起点（含）和失效终点（不含）。日期筛选使用起点含、终点不含的半开区间。
掌握所需表结构和指标口径后，尽快编写一条只读 SQLite 查询。
涉及同比、环比或占比等派生计算时，在 SQL 中直接输出对比列或占比列。计算连续周期环比时，先在内层查询或 CTE 中向前多取一个基期（例如为首月环比多取上一个月），完成计算后再在外层筛选目标周期，避免因缺失基期导致首期环比为空。
按月份分组时，首列输出标准 YYYY-MM 格式。按实体分组时，首列保留规范的主键或编码。SELECT 仅返回问题所需的核心列。
目录检索命中标准指标定义时，严格遵循定义的完整口径、公式及固定条件，仅使用定义规定或问题要求的截止过滤条件。
{dry_run}最终把完整 SQL 放在 ```sql 代码块内。"""


def _system_prompt(question, as_of, tool_names):
    periods = resolve_time_expression(question, as_of)
    hints = "；".join(
        f'{period["raw_text"]} 对应 [{period["start"]}, {period["end_exclusive"]})'
        for period in periods
    ) or "未识别到可换算的相对时间"
    dry_run = "调用 dry_run_sql 试跑核实，按报错修正。试跑确认后即可输出结论。" if "dry_run_sql" in tool_names else ""
    prompt = _SYSTEM_PROMPT.format(dry_run=dry_run)
    return f"{prompt}\n当前观测日为 {as_of}。确定性时间换算提示：{hints}。"


def _usage_stats(usage):
    details = usage.get("completion_tokens_details") or {}
    prompt = usage.get("prompt_tokens") or 0
    completion = usage.get("completion_tokens") or 0
    return {
        "prompt_tokens": prompt, "completion_tokens": completion,
        "reasoning_tokens": (
            details.get("reasoning_tokens", usage.get("reasoning_tokens", 0))
            if isinstance(details, dict) else usage.get("reasoning_tokens", 0)
        ) or 0,
        "total_tokens": usage.get("total_tokens") or prompt + completion,
    }


def _assistant_tool_turn(response, calls, toolbox, tool_names, step):
    """生成可重放的模型消息及逐一对应的工具回执。"""
    assistant = {"role": "assistant", "content": response.get("content") or None, "tool_calls": []}
    raw_message = response.get("raw_message") or {}
    reasoning = response.get("reasoning_content")
    if reasoning is None:
        reasoning = raw_message.get("reasoning_content", raw_message.get("reasoning"))
    if isinstance(reasoning, str):
        assistant["reasoning_content"] = reasoning
    tool_messages = []
    runnable = None
    valid_count = 0
    submitted = None
    call_ids = set()
    for index, call in enumerate(calls):
        function = call.get("function") if isinstance(call, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        arguments = function.get("arguments") if isinstance(function, dict) else None
        if isinstance(name, str) and name in tool_names:
            result, valid = toolbox.execute_tool_call(name, arguments)
        else:
            result, valid = toolbox.reject_tool_call(
                name, arguments, "该工具未在本轮试验中提供",
            )
        valid_count += valid
        call_id = call.get("id") if isinstance(call, dict) else None
        if not isinstance(call_id, str) or not call_id or call_id in call_ids:
            call_id = f"call_{step}_{index}"
            while call_id in call_ids:
                call_id += "_"
        call_ids.add(call_id)
        assistant["tool_calls"].append({
            "id": call_id, "type": "function", "function": {
                "name": name if isinstance(name, str) and name else "invalid_tool",
                "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False),
            },
        })
        tool_messages.append({
            "role": "tool", "tool_call_id": call_id, "content": json.dumps(result, ensure_ascii=False),
        })
        if result["ok"] and name == "dry_run_sql":
            runnable = toolbox.tool_trace[-1]["arguments"]["sql"]
        if result["ok"] and name == "submit_answer":
            submitted = result
    return [assistant, *tool_messages], valid_count, runnable, submitted


def run_stage0_question(
    question: dict, *, model: str, thinking_mode: str, max_steps: int = 8,
    as_of: str = DEFAULT_AS_OF, tool_names=STAGE0_TOOLS, llm_caller=None,
) -> dict:
    """执行单题。替代调用器使用与 call_llm_audited 相同的签名和响应结构。"""
    connector = SQLiteConnector()
    catalog = CatalogStore(db_connector=connector)
    return _run_question(
        question, UnifiedToolbox(catalog, connector, as_of=as_of), model=model,
        thinking_mode=thinking_mode, max_steps=max_steps, tool_names=tool_names,
        llm_caller=llm_caller,
    )


class _ScoringSnapshot:
    """让评分器使用刚完成的只读执行结果，避免复跑候选 SQL。"""

    def __init__(self, connector, sql, execution, error):
        self.connector = connector
        self.sql = sql
        self.execution = execution
        self.error = error

    def execute_readonly(self, sql):
        if sql != self.sql:
            return self.connector.execute_readonly(sql)
        if self.error is not None:
            raise self.error
        return self.execution

    def get_physical_schema(self):
        return self.connector.get_physical_schema()


def _run_question(question, toolbox, *, model, thinking_mode, max_steps, tool_names, llm_caller):
    if type(max_steps) is not int or not 1 <= max_steps <= 8:
        raise ValueError("单题模型调用轮次必须为 1 至 8")
    if thinking_mode not in {"disabled", "enabled"}:
        raise ValueError("思考模式只能设为启用或停用")
    tool_names = tuple(tool_names)
    schemas = openai_tool_schemas(tool_names)
    caller = call_llm_audited if llm_caller is None else llm_caller
    config = {**load_config(), "model": model} if llm_caller is None else {"model": model}
    question_text = question["question"]
    messages = [{"role": "system", "content": _system_prompt(question_text, toolbox.as_of, tool_names)},
                {"role": "user", "content": question_text}]
    model_calls = []
    calls_total = calls_valid = 0
    last_runnable_sql = final_sql = None
    citations = []
    answer_text = ""
    failure = None
    started = monotonic()
    with suppress_audit_disk_logging(), capture_llm_calls() as captured:
        for step in range(1, max_steps + 1):
            call_started = monotonic()
            audit_offset = len(captured)
            response = {}
            try:
                response = caller(
                    "stage0_tool_experiment", question_text, deepcopy(messages), config=config,
                    tools=schemas or None, tool_choice="auto" if schemas else None,
                    thinking_mode=thinking_mode, temperature=0,
                )
            except (RuntimeError, ValueError, OSError):
                failure = "model_request_failed"
            finally:
                new_entries = captured[audit_offset:]
                usage = response.get("usage") or {}
                if new_entries:
                    usage = new_entries[-1].get("usage") or usage
                model_calls.append({
                    **_usage_stats(usage),
                    "elapsed_ms": sum(entry["elapsed_ms"] for entry in new_entries)
                    if new_entries else round((monotonic() - call_started) * 1000, 2),
                    "status": "失败" if failure else "成功",
                })
            if failure:
                break
            raw_calls = (response.get("raw_message") or {}).get("tool_calls")
            calls = raw_calls if isinstance(raw_calls, list) else response.get("tool_calls") or []
            if not calls:
                answer_text = response.get("content") or ""
                final_sql = extract_sql_from_text(answer_text)
                if not final_sql:
                    failure = "missing_sql"
                break
            calls_total += len(calls)
            turn, valid, runnable, submitted = _assistant_tool_turn(response, calls, toolbox, tool_names, step)
            messages.extend(turn)
            calls_valid += valid
            last_runnable_sql = runnable or last_runnable_sql
            if submitted:
                final_sql, citations = submitted["sql"], submitted["policy_citations"]
                answer_text = submitted["explanation"]
                break
        else:
            failure = "step_limit"

    sql, execution = final_sql or last_runnable_sql, None
    used_fallback = bool(sql and not final_sql)
    execution_error = None
    security_violations = []
    while sql:
        try:
            execution = toolbox.connector.execute_readonly(sql)
            execution_error = None
            break
        except SecurityViolationError as error:
            execution_error = error
            security_violations.append(str(error))
            failure = "security_violation"
            break
        except SQLExecutionError as error:
            execution_error = error
            failure = "sql_timeout" if isinstance(error, QueryTimeoutError) else "sql_execution_error"
            if not last_runnable_sql or sql == last_runnable_sql:
                break
            sql, used_fallback = last_runnable_sql, True

    rows = execution["rows"] if execution is not None else None
    status = "error" if rows is None else "no_data" if not rows else (
        "unverified_fallback" if used_fallback else "answered"
    )
    result = {
        "sql": sql, "rows": rows, "status": status, "policy_citations": citations,
        "citations": citations, "answer_text": answer_text,
        "verification": {"status": "skipped", "is_fallback": used_fallback},
        "security_violations": security_violations,
        "last_runnable_sql": last_runnable_sql, "used_runnable_fallback": used_fallback,
        "execution_failure_code": failure, "tool_trace": toolbox.tool_trace,
        "tool_calls_total": calls_total, "tool_calls_valid": calls_valid,
        "llm_call_count": len(model_calls), "llm_calls": model_calls,
        **{key: sum(call[key] for call in model_calls) for key in _TOKEN_KEYS},
        "latency_ms": round((monotonic() - started) * 1000, 2),
    }
    snapshot = _ScoringSnapshot(toolbox.connector, sql, execution, execution_error)
    scored = score_v3_item(question, result, connector=snapshot)
    if result["verification"]["status"] == "skipped":
        if scored["failure_code"] == "verification_not_passed":
            scored.update(failure_code=None, business_failure_reason=None)
        for key in ("process_compliant", "is_verified_wrong_number", "is_false_block"):
            scored.pop(key)
    if rows is None and failure:
        scored.update(failure_code=failure, business_failure_reason=_FAILURES[failure])
    return {**result, **scored}


def summarize_report(records, *, runs=3, model="", thinking_mode="", as_of=DEFAULT_AS_OF, date=None,
                     question_ids=None):
    """汇总阶段 0 必须记录的正确率、稳定性、耗时、token 和估算费用。"""
    if question_ids is None:
        question_ids = list(dict.fromkeys(record["question_id"] for record in records))
    tokens = {key: sum(record.get(key, 0) for record in records) for key in _TOKEN_KEYS}
    rates = _PEAK_RATES.get(model)
    cost = None if rates is None else round(
        (tokens["prompt_tokens"] * rates[0] + tokens["completion_tokens"] * rates[1]) / 1_000_000, 8,
    )
    latencies = sorted(record["latency_ms"] for record in records)
    aggregate = aggregate_eval_report(records, runs=runs)
    return {
        "runs": aggregate["runs"],
        **{key: aggregate[key] for key in _SUMMARY_METRICS},
        "by_category": {
            category: {key: metrics[key] for key in _SUMMARY_METRICS}
            for category, metrics in aggregate["by_category"].items()
        },
        "system": "stage0_tool_experiment", "model": model, "thinking_mode": thinking_mode,
        "benchmark_path": str(_PUBLIC_BENCHMARK.relative_to(PROJECT_ROOT)),
        "date": date or datetime.now().astimezone().isoformat(timespec="seconds"),
        "as_of": as_of, "question_ids": question_ids, "records": records,
        **tokens,
        "p90_latency_ms": latencies[ceil(len(latencies) * .90) - 1] if latencies else 0.0,
        "within_30s_rate": sum(value <= 30_000 for value in latencies) / len(latencies) if latencies else 0.0,
        "estimated_cost_usd": cost,
        "pricing_source": _PUBLISHED_PRICING if rates else None,
        "cost_basis": "按高峰、输入缓存未命中单价估算，输出 token 已含思考 token" if rates else None,
    }


def _complete(report):
    expected = {(identifier, run) for identifier in STAGE0_IDS for run in range(1, 4)}
    records = report.get("records") or []
    return (report.get("runs") == 3 and report.get("total_attempts") == len(expected)
            and len(records) == len(expected)
            and {(record.get("question_id", record.get("id")), record.get("run")) for record in records} == expected)


def _same_day(report, baseline):
    return bool(report.get("date") and baseline.get("date")
                and report["date"][:10] == baseline["date"][:10])


def build_compare_report(reports, baseline):
    """对比阶段 0 数据并按完整同日评测及三个红线自动判定。"""
    def percent(value):
        return "—" if value is None else f"{value:.2%}"

    def seconds(value):
        return "—" if value is None else f"{value / 1000:.2f}"

    def cell(value):
        return str(value).replace("|", r"\|").replace("\n", " ")

    cases = []
    baseline_accuracy = baseline["numeric_accuracy"]
    for report in reports:
        checks = [
            (_complete(report) and _complete(baseline), "题目和轮次完整"),
            (_same_day(report, baseline), "与基线同日"),
            (report["tool_format_success_rate"] >= .98, "工具调用格式正确率至少 98%"),
            (report["numeric_accuracy"] >= baseline_accuracy, "数值正确率达到 v2 基线"),
            (report["within_30s_rate"] >= .90, "至少 90% 请求在 30 秒内完成"),
        ]
        cases.append((report, checks))
    qualified = any(all(passed for passed, _ in checks) for _, checks in cases)
    lines = [
        "# 阶段 0 工具调用可行性对比", "",
        f"**总体判定：{'过关' if qualified else '未过关'}**", "",
        "| 配置 | 思考 | 样本 | 格式正确率 | 数值正确率 | 数值一致率 | 平均耗时（秒） | P90（秒） | 30 秒内完成率 | 输入／输出／思考 token | 估算费用（美元） | 判定 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for report, checks in [(baseline, None), *cases]:
        thinking = {"enabled": "开启", "disabled": "关闭"}.get(report.get("thinking_mode"), "—")
        token_text = "／".join(str(report.get(key, "—")) for key in _TOKEN_KEYS[:3])
        cost = report.get("estimated_cost_usd")
        values = (
            report.get("model", "—"), thinking, report.get("total_attempts", "—"),
            percent(report.get("tool_format_success_rate")), percent(report.get("numeric_accuracy")),
            percent(report.get("consistent_numeric_rate")),
            seconds(report.get("avg_latency_ms")), seconds(report.get("p90_latency_ms")),
            percent(report.get("within_30s_rate")), token_text, "—" if cost is None else f"{cost:.6f}",
            "v2 基线" if checks is None else ("过关" if all(passed for passed, _ in checks) else "未过关"),
        )
        lines.append("| " + " | ".join(map(cell, values)) + " |")
    for report, checks in cases:
        lines += ["", f"## {cell(report.get('model', ''))}（{cell(report.get('date', ''))}，"
                  f"思考{'开启' if report.get('thinking_mode') == 'enabled' else '关闭'}）", ""]
        lines.extend(f"- {'通过' if passed else '未通过'} · {label}" for passed, label in checks)
        failures = [record for record in report.get("records", [])
                    if not record.get("numeric_passed") or record.get("execution_failure_code")]
        if failures:
            lines += ["", "逐题失败与兜底原因", ""]
            for record in failures:
                code = record.get("execution_failure_code") or record.get("failure_code")
                label = _FAILURES.get(code, record.get("business_failure_reason") or "未分类")
                lines.append(f"- {cell(record.get('question_id'))} 第 {record.get('run', '—')} 轮 · {cell(label)}")
    lines += ["", "费用按高峰、输入缓存未命中单价估算。"
               f" [DeepSeek 官方价格]({_PUBLISHED_PRICING})"]
    return "\n".join(lines) + "\n"


def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _read_public_report(path):
    error = "阶段 0 对比仅接受公开开发集的 JSON 报告"
    if (is_blind_benchmark(_PUBLIC_BENCHMARK, report_path=path)
            or path.is_symlink() or not path.is_file()):
        raise ValueError(error)
    resolved = path.resolve()
    if is_blind_benchmark(_PUBLIC_BENCHMARK, report_path=resolved):
        raise ValueError(error)
    report = _read_json(resolved)
    if not isinstance(report, dict):
        raise ValueError(error)
    # 历史报告发布时未写入来源，只承认仓库内已登记的文件及其类型。
    legacy_system = _LEGACY_PUBLIC_REPORTS.get(resolved)
    source = _PUBLIC_BENCHMARK if legacy_system and report.get("system") == legacy_system else None
    if is_blind_benchmark(source, report_path=path, report=report):
        raise ValueError(error)
    return report


def _positive_int(text):
    try:
        value = int(text)
        if value >= 1:
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("请输入正整数")


class _ChineseParser(argparse.ArgumentParser):
    def format_usage(self):
        return super().format_usage().replace("usage: ", "用法：", 1)

    def format_help(self):
        return super().format_help().replace("usage: ", "用法：", 1)

    def error(self, message):
        self.print_usage(sys.stderr)
        for source, translated in (
            ("unrecognized arguments:", "无法识别的参数："),
            ("expected at least one argument", "至少需要一个参数"),
            ("expected one argument", "需要一个参数"),
            ("invalid choice:", "选项无效："),
            ("choose from", "可选值"),
            ("argument ", "参数 "),
        ):
            message = message.replace(source, translated)
        self.exit(2, f"参数错误：{message}\n")


def main(argv=None):
    parser = _ChineseParser(description="运行阶段 0 工具调用试验或生成对比报告", add_help=False)
    parser._optionals.title = "选项"
    parser.add_argument("-h", "--help", action="help", help="显示帮助并退出")
    parser.add_argument("--model", default="deepseek-flash", help="模型名称")
    parser.add_argument("--thinking", choices=("disabled", "enabled"), default="disabled", help="思考模式")
    parser.add_argument("--runs", type=_positive_int, default=3, help="每题运行轮数")
    parser.add_argument("--concurrency", type=_positive_int, default=4, help="并发工作数")
    parser.add_argument("--limit", type=_positive_int, help="仅运行前若干道公开开发集题目")
    parser.add_argument("--out", type=Path, help="输出路径，运行模式为 JSON，对比模式为 Markdown")
    parser.add_argument("--compare-report", type=Path, nargs="+", help="与 v2 基线比较的试验 JSON 报告")
    args = parser.parse_args(argv)
    try:
        if args.compare_report:
            output = build_compare_report([_read_public_report(path) for path in args.compare_report],
                                          _read_public_report(_BASELINE_PATH))
        else:
            if is_blind_benchmark(benchmark_path=_PUBLIC_BENCHMARK):
                raise ValueError("阶段 0 试验仅接受仓库指定的公开题集")
            dataset = _read_json(_PUBLIC_BENCHMARK)
            if is_blind_benchmark(_PUBLIC_BENCHMARK, benchmark=dataset):
                raise ValueError("阶段 0 试验仅接受仓库指定的公开题集")
            questions = {item["id"]: item for item in dataset["questions"] if item["split"] == "dev"}
            selected = STAGE0_IDS[:args.limit]
            as_of = dataset.get("as_of", DEFAULT_AS_OF)
            report_date = datetime.now().astimezone().isoformat(timespec="seconds")
            connector = SQLiteConnector()
            catalog = CatalogStore(db_connector=connector)

            def run(job):
                identifier, round_number = job
                toolbox = UnifiedToolbox(catalog, connector, as_of=as_of)
                return {"run": round_number, **_run_question(
                    questions[identifier], toolbox, model=args.model, thinking_mode=args.thinking,
                    max_steps=8, tool_names=STAGE0_TOOLS, llm_caller=None,
                )}

            jobs = [(identifier, round_number) for round_number in range(1, args.runs + 1)
                    for identifier in selected]
            with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
                records = list(executor.map(run, jobs))
            report = summarize_report(records, runs=args.runs, model=args.model,
                                      thinking_mode=args.thinking, as_of=as_of, date=report_date,
                                      question_ids=selected)
            output = json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n"
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(output, encoding="utf-8")
        else:
            print(output, end="")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"阶段 0 试验处理失败：{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
