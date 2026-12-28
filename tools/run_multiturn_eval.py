"""逐轮运行仓库公开多轮开发集，生成 JSON 和中文 Markdown 报告。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from catalog.store import CatalogStore
from eval_isolation import is_blind_benchmark
from eval_scoring import score_v3_item
from model_config import load_config
from pipeline import run_query_v3
from project_paths import DEFAULT_AS_OF, EVAL_DIR, EVAL_RUNS_DIR, PROJECT_ROOT

PUBLIC_BENCHMARK = EVAL_DIR / "multi_turn_dev_v3.json"
_STATUS = {
    "answered": "已回答", "clarified": "待澄清", "rejected": "已拒答", "no_data": "暂无数据",
    "unverified_fallback": "答案未核实", "error": "查询失败",
}
_EXPECTED_STATUS = {"answer": "answered", "doc_rag": "answered", "clarify": "clarified", "reject": "rejected"}
_PASS_RATE = 0.90


def run_multiturn_eval(*, limit=None, group=None, query_runner=None):
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("评测组数须为正整数")
    if is_blind_benchmark(PUBLIC_BENCHMARK):
        raise ValueError("多轮脚本仅接受仓库登记的公开开发集")
    groups = json.loads(PUBLIC_BENCHMARK.read_text(encoding="utf-8"))
    if is_blind_benchmark(PUBLIC_BENCHMARK, benchmark=groups):
        raise ValueError("多轮脚本仅接受仓库登记的公开开发集")
    groups = [item for item in groups if group in (None, item["group_id"], item["category"])][:limit]
    if not groups:
        raise ValueError("未找到匹配的多轮评测组")

    catalog = CatalogStore()
    settings = load_config() if query_runner is None else {}
    runner = query_runner or run_query_v3
    reports = []
    for item in groups:
        session = {"turns": []}
        turns = []
        for turn in item["turns"]:
            expected = _EXPECTED_STATUS[turn["expected_behavior"]]
            case = {**turn, "expected_status": expected, "category": item["category"],
                    "id": f"{item['group_id']}-{turn['turn_index']}"}
            error_message = None
            try:
                result = runner(turn["question"], catalog=catalog, as_of=DEFAULT_AS_OF, config=settings,
                                eval_mode=True, session=session, clarification_choice=turn.get("clarification_choice"))
            except (ValueError, RuntimeError, OSError, TimeoutError) as error:
                result = {"status": "error"}
                error_message = f"本轮执行失败（{type(error).__name__}）"
            if result.get("session") is not None:
                session = result["session"]
            score = score_v3_item(case, result, connector=catalog.db_connector)
            turns.append({
                **score, "turn_index": turn["turn_index"], "question": turn["question"], "expected_status": expected,
                "clarification_choice": turn.get("clarification_choice"), "error_message": error_message,
                **{key: result.get(key) for key in (
                    "rewritten_question", "is_followup", "rewrite_fallback_notice", "previous_unverified_notice",
                    "turn_id", "route", "verification_badge", "sql", "answer_text", "llm_call_count",
                    "latency_ms", "catalog_revision",
                )},
            })
        reports.append({"group_id": item["group_id"], "category": item["category"], "description": item["description"],
                        "passed": all(turn["process_compliant"] for turn in turns), "turns": turns})

    all_turns = [turn for item in reports for turn in item["turns"]]
    turn_passes = sum(turn["process_compliant"] for turn in all_turns)
    rate = turn_passes / len(all_turns)
    return {
        "benchmark_path": str(PUBLIC_BENCHMARK.relative_to(PROJECT_ROOT)), "as_of": DEFAULT_AS_OF,
        "model": settings.get("model"), "group_count": len(reports),
        "groups_passed": sum(item["passed"] for item in reports), "turn_count": len(all_turns),
        "turns_passed": turn_passes, "turn_accuracy": rate,
        "unverified_fallback_count": sum(turn["is_unverified_fallback"] for turn in all_turns),
        "target": _PASS_RATE, "passed": rate >= _PASS_RATE, "groups": reports,
    }


def render_markdown(report):
    def cell(value):
        return str(value or "").replace("|", r"\|").replace("\n", " ")

    lines = [
        "# 阶段 3 多轮开发集评测", "",
        f"- 观测日为 {report['as_of']}。",
        f"- {report['groups_passed']} / {report['group_count']} 组全部轮次通过。",
        f"- {report['turns_passed']} / {report['turn_count']} 轮通过，正确率为 {report['turn_accuracy']:.1%}，"
        f"目标为 {report['target']:.0%}。",
        f"- 未核实兜底共 {report['unverified_fallback_count']} 轮。评测全程使用内存会话并停用已验证问答库。",
    ]
    for item in report["groups"]:
        lines.extend(["", f"## {item['group_id']} · {item['description']}", "",
                      "| 轮次 | 问句 | 期望状态 | 实际状态 | 结果 |",
                      "| --- | --- | --- | --- | --- |"])
        for turn in item["turns"]:
            outcome = ("通过" if turn["process_compliant"] else
                       turn["error_message"] or turn["business_failure_reason"] or "未通过")
            cells = [turn["turn_index"], turn["question"], _STATUS[turn["expected_status"]],
                     _STATUS.get(turn["status"], "未知状态"), outcome]
            lines.append("| " + " | ".join(map(cell, cells)) + " |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="运行阶段 3 公开多轮开发集评测", add_help=False)
    parser._optionals.title = "选项"
    parser.add_argument("-h", "--help", action="help", help="显示帮助并退出")
    parser.add_argument("--limit", type=int, help="最多运行的会话组数")
    parser.add_argument("--group", help="组编号或场景类别")
    parser.add_argument("--out", type=Path, help="JSON 报告路径，中文 Markdown 使用同名文件")
    parser.add_argument("--force", action="store_true", help="允许覆盖已有报告")
    args = parser.parse_args(argv)
    out = args.out or EVAL_RUNS_DIR / f"multiturn_eval_{datetime.now():%Y%m%dT%H%M%S%f}.json"
    if out.suffix != ".json":
        parser.error("报告输出路径必须以 .json 结尾")
    md_out = out.with_suffix(".md")
    paths = (out, md_out)
    if out.resolve() == md_out.resolve() or any(
        path.resolve() == PUBLIC_BENCHMARK.resolve()
        or is_blind_benchmark(PUBLIC_BENCHMARK, report_path=path.resolve()) for path in paths
    ):
        parser.error("请指定有效的公开 JSON 报告路径，并保留同名 Markdown 报告的位置")
    for path in paths:
        if path.is_symlink() or path.exists() and not path.is_file():
            parser.error(f"报告输出路径必须指向普通文件（{path}）")
        if path.exists() and not args.force:
            parser.error(f"报告已存在（{path}），如需覆盖请显式指定 --force")
    try:
        report = run_multiturn_eval(limit=args.limit, group=args.group)
        for path, content in zip(paths, (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                                         render_markdown(report))):
            path.parent.mkdir(parents=True, exist_ok=True)
            if args.force:
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
                    pending = Path(temporary.name)
                    try:
                        temporary.write(content)
                        temporary.close()
                        os.replace(pending, path)
                    finally:
                        pending.unlink(missing_ok=True)
            else:
                with path.open("x", encoding="utf-8") as destination:
                    destination.write(content)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(2, f"评测失败（{error}）\n")
    print(f"已生成 JSON 报告 {out} 与 Markdown 报告 {md_out}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
