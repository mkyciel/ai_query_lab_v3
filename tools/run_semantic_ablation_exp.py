"""AI 问数 v3 前置语义对照实验（完全隔离脚本，不改动主仓生产代码）。

4 组对照（每组 18 题 × 3 轮 = 54 次，共 216 次）：
- G1_baseline: 现行 v3 基线（eca33c4 + Claude 补充补丁）
- G2_intake_untie: 入口松绑（Top-5 候选指标补定义+单位；明确允许 metric_id/time_event 留空不硬凑）
- G3_model_semantic_lead: 模型前置语义主导（取消词面漏列一票否决；推测项作软参考；核对只守客观底线）
- G4_draft_plus_final_plan: 受控草稿+定稿（certain 铁锁 + presentation 防作弊 + 定向差异语义复核）
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import json
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from time import monotonic

REPO = Path(__file__).resolve().parents[1]
OUT_DIR = REPO / "eval" / "runs"
sys.path.insert(0, str(REPO / "src"))

import eval_scoring
import intake_router
import pipeline
import toolbox as toolbox_mod
import verifier as verifier_mod
from catalog.store import CatalogStore
from db_connector import SQLiteConnector
from engine import tool_loop
from llm_audit import call_llm_audited
from model_config import load_config

AS_OF = "2027-01-15"
TARGET_IDS = [
    "D17", "D22", "D25", "D43", "D46",
    "D01", "D08",
    "D11", "D14", "D19", "D21",
    "D23", "D27", "D48",
    "D28", "D30", "D33", "D44",
]
GROUPS_META = {
    "G1_baseline": "组 1：现状基线",
    "G2_intake_untie": "组 2：入口松绑版",
    "G3_model_semantic_lead": "组 3：模型前置语义主导版",
    "G4_draft_plus_final_plan": "组 4：受控「草稿 + 定稿」双阶段版",
}
BUCKETS = {
    "D17": "已知退步5题", "D22": "已知退步5题", "D25": "已知退步5题", "D43": "已知退步5题", "D46": "已知退步5题",
    "D01": "标准直算2题", "D08": "标准直算2题",
    "D11": "同义与字段4题", "D14": "同义与字段4题", "D19": "同义与字段4题", "D21": "同义与字段4题",
    "D23": "关联与复杂3题", "D27": "关联与复杂3题", "D48": "关联与复杂3题",
    "D28": "澄清与拒答4题", "D30": "澄清与拒答4题", "D33": "澄清与拒答4题", "D44": "澄清与拒答4题",
}

_TLS = threading.local()


def _tls_init(question_obj: dict):
    _TLS.question_obj = question_obj
    _TLS.submissions = []  # list of {sql, ok, passed, issues, revisions, diff_review}
    _TLS.revisions_pending = None
    _TLS.extra_tokens = 0
    _TLS.extra_calls = 0


def _eval_sql_correct(question_obj: dict, sql: str | None, db: SQLiteConnector) -> bool | None:
    if not question_obj.get("ground_truth_sql"):
        return None
    if not sql:
        return False
    try:
        res = db.execute_readonly(sql)
        rows = [tuple(r) for r in (res.get("rows") or [])]
        ok, _ = eval_scoring.evaluate_sql_value(question_obj, rows, empty_result=not rows)
        return bool(ok)
    except Exception:
        return False


def _annotate_certain_draft(checklist: dict) -> dict:
    """为 G4 给查询清单条目打上 certain / draft 分级标签（严格按对齐方案）。"""
    out = copy.deepcopy(checklist)
    has_conflict_ambig = bool(out.get("ambiguities"))
    for m in out.get("metrics") or ():
        is_certain = bool(m.get("user_confirmed")) or (
            m.get("match") in {"exact", "alias"} and bool(m.get("metric_id")) and not has_conflict_ambig
        )
        m["tier"] = "certain" if is_certain else "draft"
    for t in out.get("time_conditions") or ():
        t["date_tier"] = "certain" if (t.get("start") or t.get("end_exclusive") or t.get("as_of")) else "draft"
        t["event_tier"] = "certain" if (t.get("user_confirmed") or t.get("time_event_explicit")) else "draft"
    if out.get("requested_source"):
        out["requested_source"]["tier"] = "certain"
    for section in ("filters", "group_by", "exists_conditions", "aggregate_conditions", "derived_calcs"):
        for item in out.get(section) or ():
            item["tier"] = "draft"
    return out


def _is_meaningful_condition_term(raw_text: str, catalog: CatalogStore) -> tuple[bool, str]:
    """护栏 B：检查被标为 presentation 的原文是否命中真实字段/枚举/数字/时间。"""
    text = (raw_text or "").strip()
    if not text:
        return False, ""
    if re.search(r"\d", text):
        return True, "包含数字"
    cov = intake_router.extract_time_coverage(text, AS_OF)
    if cov.get("resolved"):
        return True, "包含具体时间范围"
    found = catalog.search(text, types=("enum", "field", "metric"), top_k=3, scope="all")
    for item in found.get("enums") or ():
        labels = [item.get("label"), item.get("code"), *(item.get("aliases") or ())]
        if any(lbl and len(str(lbl)) >= 2 and str(lbl).casefold() in text.casefold() for lbl in labels):
            return True, f"命中枚举值「{item.get('label') or item.get('code')}」"
    for item in found.get("fields") or ():
        if item.get("score", 0) >= 0.85:
            bn = item.get("business_name") or item.get("column")
            if bn and len(bn) >= 2 and bn in text:
                return True, f"命中字段「{bn}」"
    return False, ""


def _apply_revisions_and_guard(
    draft_checklist: dict, revisions: list[dict] | None, catalog: CatalogStore
) -> tuple[dict, list[str], list[dict]]:
    """对 G4 定稿修订执行护栏 A（certain 铁锁）+ 护栏 B（presentation 防作弊），生成 final_plan。"""
    plan = copy.deepcopy(draft_checklist)
    errors = []
    diffs = []
    if not revisions:
        return plan, errors, diffs
    if not isinstance(revisions, list):
        return plan, ["revisions 必须是对象数组"], diffs

    certain_metrics = {
        (m.get("raw_text") or "").strip(): m.get("metric_id")
        for m in (plan.get("metrics") or ()) if m.get("tier") == "certain"
    }
    certain_dates = [
        (t.get("raw_text") or "", t.get("start"), t.get("end_exclusive"), t.get("as_of"))
        for t in (plan.get("time_conditions") or ()) if t.get("date_tier") == "certain"
    ]
    req_source = (plan.get("requested_source") or {}).get("table")
    all_tables = {t["table"]: t for t in catalog.list_tables("all")}
    all_fields = {f"{t['table']}.{col}" for t in all_tables.values() for col in t["fields"]}
    all_metrics = {m["metric_id"] for m in catalog.list_metrics("all")}

    resolved_terms = set()
    for rev in revisions:
        if not isinstance(rev, dict):
            continue
        raw = str(rev.get("raw_text") or "").strip()
        role = str(rev.get("role") or "").strip()
        landing = str(rev.get("landing") or "").strip()
        change = str(rev.get("change") or "revised").strip()
        reason = str(rev.get("reason") or "").strip()
        if not raw:
            continue

        # 护栏 B：presentation 禁止吞掉真实条件/枚举/数字/时间
        if role == "presentation":
            bad, why = _is_meaningful_condition_term(raw, catalog)
            if bad:
                errors.append(f"原文「{raw}」{why}，不能归类为展示用语 presentation，请按真实条件落地。")
                continue
            resolved_terms.add(raw)
            if change == "revised":
                diffs.append({"raw_text": raw, "role": role, "from": "未映射/草稿", "to": f"展示用语({landing or '无条件'})", "reason": reason})
            continue

        # 护栏 A：certain 铁锁不可改
        if role == "metric" and raw in certain_metrics and change == "revised":
            if landing != certain_metrics[raw]:
                errors.append(f"指标「{raw}」为程序锁定的 certain 标准指标（{certain_metrics[raw]}），定稿禁止修改。")
                continue
        if req_source and role in {"filter", "exists"} and req_source in raw and "移除" in landing:
            errors.append(f"用户明确指定来源「{req_source}」为 certain 项，定稿禁止修改。")
            continue

        if change == "revised" and not reason:
            errors.append(f"修订项「{raw}」缺少 reason，请说明依据的表字段或业务说明。")
            continue

        resolved_terms.add(raw)

        # 应用到 final_plan
        if role == "metric":
            matched = next((m for m in (plan.get("metrics") or ()) if raw in (m.get("raw_text") or "") or (m.get("raw_text") or "") in raw), None)
            if matched and matched.get("tier") != "certain":
                old_val = matched.get("metric_id") or matched.get("expression_hint")
                if landing in all_metrics:
                    matched["metric_id"] = landing
                    matched["match"] = "alias"
                else:
                    matched["metric_id"] = None
                    matched["match"] = "unmapped"
                    matched["expression_hint"] = landing
                if change == "revised":
                    diffs.append({"raw_text": raw, "role": "metric", "from": str(old_val), "to": landing, "reason": reason})
        elif role == "time":
            matched = next((t for t in (plan.get("time_conditions") or ())
                            if raw in (t.get("raw_text") or "") or (t.get("raw_text") or "") in raw), None)
            if matched:
                if matched.get("event_tier") == "certain" and landing in all_fields and landing != matched.get("time_event"):
                    errors.append(f"时间事件「{raw}」为程序锁定的 certain 项（{matched.get('time_event')}），定稿禁止修改。")
                    continue
                old_ev = matched.get("time_event")
                # 提取 landing 中的 table.column
                col_hit = next((c for c in all_fields if c in landing), None)
                if col_hit:
                    matched["time_event"] = col_hit
                    matched["time_event_explicit"] = True
                    if change == "revised":
                        diffs.append({"raw_text": raw, "role": "time", "from": str(old_ev), "to": col_hit, "reason": reason})
                elif "合并" in landing or "基期" in landing or "同比" in landing or "移除" in landing:
                    # 允许把误拆成独立周期的同比基期改归为 derived_calcs
                    if len(plan.get("time_conditions") or ()) > 1 and any(
                        dc.get("calc_type") in {"yoy", "yoy_growth", "mom", "mom_growth"}
                        for dc in (plan.get("derived_calcs") or ())
                    ):
                        plan["time_conditions"] = [t for t in plan["time_conditions"] if t is not matched]
                        diffs.append({"raw_text": raw, "role": "time", "from": f"独立周期 {old_ev}", "to": landing, "reason": reason})
                    else:
                        errors.append(f"时间范围「{raw}」为程序锁定的 certain 起止日期，不能删除。")
        elif role == "group":
            col_hit = next((c for c in all_fields if c in landing), None)
            matched = next((g for g in (plan.get("group_by") or ())
                            if raw in (g.get("raw_text") or "") or (g.get("raw_text") or "") in raw), None)
            if matched and col_hit:
                old_f = matched.get("field")
                matched["field"] = col_hit
                if change == "revised":
                    diffs.append({"raw_text": raw, "role": "group", "from": str(old_f), "to": col_hit, "reason": reason})
        elif role == "filter":
            # 若原先被误放进 exists_conditions，可从 exists_conditions 移出或更新
            col_hit = next((c for c in all_fields if c in landing), None)
            matched_ex = next((e for e in (plan.get("exists_conditions") or ())
                               if raw in (e.get("raw_text") or "") or (e.get("raw_text") or "") in raw), None)
            if matched_ex and change == "revised":
                plan["exists_conditions"] = [e for e in plan["exists_conditions"] if e is not matched_ex]
                diffs.append({"raw_text": raw, "role": "filter", "from": f"exists:{matched_ex.get('target_table')}", "to": landing, "reason": reason})
            elif col_hit and change == "revised":
                diffs.append({"raw_text": raw, "role": "filter", "from": "draft", "to": landing, "reason": reason})
        elif role == "exists":
            matched_ex = next((e for e in (plan.get("exists_conditions") or ())
                               if raw in (e.get("raw_text") or "") or (e.get("raw_text") or "") in raw), None)
            if matched_ex and change == "revised":
                if any(k in landing for k in ("主表", "直接查", "无需EXISTS", "单表")):
                    plan["exists_conditions"] = [e for e in plan["exists_conditions"] if e is not matched_ex]
                    diffs.append({"raw_text": raw, "role": "exists", "from": f"exists:{matched_ex.get('target_table')}", "to": landing, "reason": reason})
                else:
                    diffs.append({"raw_text": raw, "role": "exists", "from": str(matched_ex.get("target_table")), "to": landing, "reason": reason})
        elif role in {"calc", "sort"} and change == "revised":
            diffs.append({"raw_text": raw, "role": role, "from": "draft", "to": landing, "reason": reason})

    # 清除已在定稿中合理解释落地的漏列词
    if resolved_terms and plan.get("checklist_incomplete_terms"):
        remaining = []
        for term in plan["checklist_incomplete_terms"]:
            if any(term in r or r in term for r in resolved_terms):
                continue
            remaining.append(term)
        plan["checklist_incomplete_terms"] = remaining
    # 验证 certain 日期范围没有在无 derived_calcs 情况下被抹掉
    if certain_dates and not plan.get("time_conditions"):
        errors.append("定稿不能清空全部程序已解析的 certain 日期区间。")
    return plan, errors, diffs


def _targeted_diff_review(question: str, diffs: list[dict], sql: str, config: dict) -> tuple[bool, str]:
    """护栏 C：仅当草稿被修订过时，执行 1 次定向差异语义复核。"""
    if not diffs:
        return True, ""
    messages = [
        {"role": "system", "content": (
            "你是严谨的 SQL 语义审校员。用户原问句先由入口产出草稿，模型查表后修订了部分条目并生成 SQL。"
            "请逐项审查「草稿→定稿修订项」是否忠实于用户原问句，严防模型为了迁就写错的 SQL 而擅自放宽条件、换错对象或删掉筛选。"
            "只返回一个 JSON 对象：{\"ok\": true/false, \"reason\": \"若不通过写明哪一项背离原问句，通过留空\"}。"
        )},
        {"role": "user", "content": json.dumps({
            "原问句": question, "草稿到定稿修订项": diffs, "提交SQL": sql
        }, ensure_ascii=False)},
    ]
    try:
        resp = call_llm_audited("定向差异复核", question, messages, config=config, thinking_mode="disabled",
                                response_format={"type": "json_object"}, max_tokens=450)
        usage = resp.get("usage") or {}
        _TLS.extra_tokens += int(usage.get("total_tokens") or 0)
        _TLS.extra_calls += 1
        parsed = json.loads(resp.get("content") or "{}")
        return bool(parsed.get("ok", True)), str(parsed.get("reason") or "")
    except Exception:
        return True, ""


@contextlib.contextmanager
def activate_group(group_id: str, config: dict, db: SQLiteConnector):
    orig_digest = intake_router._candidate_digest
    orig_intake_msgs = intake_router._intake_messages
    orig_analyze = intake_router.analyze_and_route
    orig_init_msgs = tool_loop._initial_messages
    orig_verify = verifier_mod.verify_before_delivery
    orig_tl_verify = tool_loop.verify_before_delivery
    orig_tool_specs = copy.deepcopy(toolbox_mod._TOOL_SPECS)
    orig_submit_answer = toolbox_mod.UnifiedToolbox.submit_answer
    orig_matches_type = toolbox_mod._matches_type
    orig_tl_matches_type = tool_loop._matches_type
    orig_run_tool_loop = tool_loop.run_tool_loop

    # --- 组 2/3/4 共享：入口松绑（固定 Top-5 预算，绝不灌整表！）---
    def patched_digest(question, catalog, scope, guard):
        found = catalog.search(question, types=("metric", "table", "field", "enum"), top_k=10, scope=scope)
        metric_tables = {table for metric in found["metrics"][:3]
                         for table in (*(metric.get("primary_tables") or ()), metric.get("source_table")) if table}
        penalized = catalog.implicit_source_penalties(question)
        for section in ("tables", "fields"):
            found[section].sort(key=lambda item: (item["table"] not in penalized, round(item["score"], 4),
                                                   item["table"] in metric_tables), reverse=True)
        keys = {
            "metrics": ("metric_id", "name", "aliases", "unit", "business_definition", "primary_tables", "default_time_field"),
            "tables": ("table", "name", "source_aliases", "default_time_field"),
            "fields": ("table", "column", "business_name", "short_aliases", "time_aliases", "time_role"),
            "enums": ("table", "column", "label", "code", "aliases"),
        }
        digest = {}
        for section, wanted in keys.items():
            items = []
            for item in found[section][:5]:
                row = {key: item[key] for key in wanted if key in item}
                if section == "metrics" and isinstance(row.get("business_definition"), str):
                    row["business_definition"] = row["business_definition"][:65]
                items.append(row)
            digest[section] = items
        digest["security_rules"] = [
            {key: str(rule[key])[:300] for key in ("id", "block_scope", "allow_scope") if key in rule}
            for rule in guard.get("security_rules", ())[:8]
        ]
        limits = {"metrics": 1750, "tables": 1150, "fields": 1150, "enums": 1150}
        for section in keys:
            while digest[section] and len(intake_router.dump_json(digest[section])) > limits[section]:
                digest[section].pop()
        return digest

    def patched_intake_msgs(question, as_of, catalog, scope, guard):
        msgs = orig_intake_msgs(question, as_of, catalog, scope, guard)
        sys_txt = msgs[0]["content"]
        old_tail = "按问句选择目录中的指标和字段，由程序校验口径和执行条件。"
        new_tail = (
            "没有含义完全一致的标准指标时，metric_id 必须填 null，并在 expression_hint 用白话写清要算什么，严禁硬凑相近指标"
            "（平均值、天数、占比或带额外限定动作的计数不要用含义不同的标准指标代替）。"
            "问句未明确写明时间事件或候选中无合适时间字段时，time_event 必须填 null，严禁强填指标默认时间；没把握的字段一律留空。"
            "目录匹配和执行路径由程序确定。"
        )
        msgs[0]["content"] = sys_txt.replace(old_tail, new_tail) if old_tail in sys_txt else (sys_txt + "\n" + new_tail)
        return msgs

    # --- 统一拦截 verifier 以记录首提交 SQL、核对拦截明细，并施加组 3 / 组 4 规则 ---
    def wrapped_verify(checklist, sql, execution_result, catalog, connector, **kwargs):
        path_type = kwargs.get("path_type", "tool_loop")
        q_obj = getattr(_TLS, "question_obj", None)
        question_text = kwargs.get("question") or (q_obj or {}).get("question") or ""

        if group_id == "G3_model_semantic_lead" and path_type == "tool_loop":
            # 组 3：核对只守客观底线（安全、有效表字段、脏值清洗、防扇出、程序日期区间、无歧义精确指标口径）
            obj = copy.deepcopy(checklist)
            obj["checklist_incomplete_terms"] = []
            exact_metrics = [m for m in (obj.get("metrics") or ()) if m.get("match") in {"exact", "alias"} and m.get("metric_id")]
            obj["metrics"] = exact_metrics if exact_metrics else [{"raw_text": question_text, "metric_id": None, "match": "unmapped"}]
            # 保留程序解析的日期范围，仅解除非显式推测的时间列绑定
            for t in obj.get("time_conditions") or ():
                if not t.get("time_event_explicit") and not exact_metrics:
                    t["time_event"] = None
            obj["filters"] = [f for f in (obj.get("filters") or ()) if f.get("match") in {"exact", "alias"}]
            obj["group_by"] = [g for g in (obj.get("group_by") or ()) if g.get("match") in {"exact", "alias"}]
            obj["exists_conditions"] = [e for e in (obj.get("exists_conditions") or ()) if e.get("match") in {"exact", "alias"}]
            res = orig_verify(obj, sql, execution_result, catalog, connector, **kwargs)
        elif group_id == "G4_draft_plus_final_plan" and path_type == "tool_loop":
            revs = getattr(_TLS, "revisions_pending", None)
            _TLS.revisions_pending = None
            final_plan, guard_errors, diffs = _apply_revisions_and_guard(checklist, revs, catalog)
            if guard_errors:
                vr = verifier_mod.VerificationResult()
                for err in guard_errors:
                    vr.add("V4", err)
                res = vr.finish()
            else:
                res = orig_verify(final_plan, sql, execution_result, catalog, connector, **kwargs)
                if res["passed"] and diffs:
                    rev_ok, rev_why = _targeted_diff_review(question_text, diffs, sql, config)
                    if not rev_ok:
                        vr = verifier_mod.VerificationResult(
                            used_tables=res.get("used_tables", []), used_fields=res.get("used_fields", [])
                        )
                        vr.add("V4", f"定稿修订未通过语义复核：{rev_why}。请对照原问句判断草稿与 SQL 哪个正确并修正。")
                        res = vr.finish()
                elif not res["passed"] and res.get("retry_prompt"):
                    res["retry_prompt"] += "\n提示：若经查表确认是入口草稿（draft）条目有误而非 SQL 有误，请在下次 submit_answer 的 revisions 中写明修订与理由。"
        else:
            res = orig_verify(checklist, sql, execution_result, catalog, connector, **kwargs)

        if path_type == "tool_loop" and hasattr(_TLS, "submissions"):
            non_note_issues = [i["message_for_model"] for i in (res.get("issues") or ()) if i.get("severity") != "note"]
            _TLS.submissions.append({
                "sql": sql,
                "passed": bool(res.get("passed")),
                "level": res.get("level"),
                "issues": non_note_issues,
                "numeric_ok": _eval_sql_correct(q_obj, sql, db) if q_obj else None,
            })
        return res

    # --- 组 3/4 的 analyze_and_route 和 _initial_messages 定制 ---
    def patched_analyze(*args, **kwargs):
        res = orig_analyze(*args, **kwargs)
        if group_id == "G3_model_semantic_lead":
            cl = res.get("checklist") or {}
            if cl.get("checklist_incomplete_terms"):
                cl["soft_unmapped_terms"] = list(cl["checklist_incomplete_terms"])
                cl["checklist_incomplete_terms"] = []
        elif group_id == "G4_draft_plus_final_plan":
            res["checklist"] = _annotate_certain_draft(res.get("checklist") or {})
        return res

    def patched_init_msgs(question, checklist, as_of, catalog=None, *, verified_qa_references=()):
        msgs = orig_init_msgs(question, checklist, as_of, catalog=catalog, verified_qa_references=verified_qa_references)
        if group_id == "G3_model_semantic_lead":
            msgs[0]["content"] += (
                "查询清单中标为 inferred 或 unmapped 的项，以及 soft_unmapped_terms 里的词，均仅作入口软参考；"
                "查表后请完全以用户原问句和真实表结构为准自主编写准确 SQL，不要被入口猜测误导。"
            )
        elif group_id == "G4_draft_plus_final_plan":
            msgs[0]["content"] += (
                "查询清单为分级草稿：标为 certain 的项由程序锁定不可更改；标为 draft 的推测项或漏列词若查表后发现有误，"
                "在调用 submit_answer 时请通过 revisions 数组仅列出你修订或落地的条目（含 raw_text、role、landing、change、reason），"
                "未改动的条目不要重复写。注意：包含真实数字、时间或枚举条件的原文禁止标为 presentation。"
            )
        return msgs

    def patched_submit_answer(self, sql: str, explanation: str = "", policy_citations=None,
                              table_choice_reason: str = "", revisions=None):
        _TLS.revisions_pending = revisions
        return orig_submit_answer(self, sql=sql, explanation=explanation,
                                  policy_citations=policy_citations, table_choice_reason=table_choice_reason)

    try:
        verifier_mod.verify_before_delivery = wrapped_verify
        tool_loop.verify_before_delivery = wrapped_verify
        if group_id in {"G2_intake_untie", "G3_model_semantic_lead", "G4_draft_plus_final_plan"}:
            intake_router._candidate_digest = patched_digest
            intake_router._intake_messages = patched_intake_msgs
        if group_id in {"G3_model_semantic_lead", "G4_draft_plus_final_plan"}:
            intake_router.analyze_and_route = patched_analyze
            tool_loop._initial_messages = patched_init_msgs
        if group_id == "G4_draft_plus_final_plan":
            def patched_matches_type(value, schema):
                if "anyOf" in schema:
                    return any(patched_matches_type(value, choice) for choice in schema["anyOf"])
                kind = schema["type"]
                if kind == "null":
                    return value is None
                if kind == "object":
                    return isinstance(value, dict)
                expected = {"string": str, "integer": int, "boolean": bool, "array": list}[kind]
                return type(value) is expected and ("enum" not in schema or value in schema["enum"]) and (
                    kind != "array" or all(patched_matches_type(item, schema["items"]) for item in value)
                )
            rev_item_schema = {
                "type": "object",
                "properties": {
                    "raw_text": {"type": "string"},
                    "role": {"type": "string", "enum": ["metric", "time", "group", "filter", "exists", "calc", "sort", "presentation"]},
                    "landing": {"type": "string"},
                    "change": {"type": "string", "enum": ["keep", "revised"]},
                    "reason": {"type": "string"},
                },
                "required": ["raw_text", "role", "landing", "change"],
                "additionalProperties": False,
            }
            desc, props, req = toolbox_mod._TOOL_SPECS["submit_answer"]
            new_props = copy.deepcopy(props)
            new_props["revisions"] = {"anyOf": [{"type": "array", "items": rev_item_schema}, {"type": "null"}]}
            toolbox_mod._TOOL_SPECS["submit_answer"] = (desc, new_props, req)
            toolbox_mod.UnifiedToolbox.submit_answer = patched_submit_answer
            toolbox_mod._matches_type = patched_matches_type
            tool_loop._matches_type = patched_matches_type
        yield
    finally:
        intake_router._candidate_digest = orig_digest
        intake_router._intake_messages = orig_intake_msgs
        intake_router.analyze_and_route = orig_analyze
        tool_loop._initial_messages = orig_init_msgs
        verifier_mod.verify_before_delivery = orig_verify
        tool_loop.verify_before_delivery = orig_tl_verify
        toolbox_mod._TOOL_SPECS.clear()
        toolbox_mod._TOOL_SPECS.update(orig_tool_specs)
        toolbox_mod.UnifiedToolbox.submit_answer = orig_submit_answer
        toolbox_mod._matches_type = orig_matches_type
        tool_loop._matches_type = orig_tl_matches_type
        tool_loop.run_tool_loop = orig_run_tool_loop


def run_one(group_id: str, q_obj: dict, run_idx: int, config: dict) -> dict:
    db = SQLiteConnector()
    catalog = CatalogStore(db_connector=db, scope="all")
    _tls_init(q_obj)
    t0 = monotonic()
    res = pipeline.run_query_v3(
        q_obj["question"], scope="all", as_of=AS_OF, config=config,
        eval_mode=True, catalog=catalog, connector=db,
    )
    elapsed_ms = round((monotonic() - t0) * 1000, 1)
    score = eval_scoring.score_v3_item(q_obj, res, connector=db)
    subs = list(getattr(_TLS, "submissions", []))
    first_sub = subs[0] if subs else None
    is_sql = bool(q_obj.get("ground_truth_sql"))
    first_ok = first_sub["numeric_ok"] if first_sub else (score["numeric_passed"] if res.get("route") == "direct_metric" else None)

    retry_outcome = "non_sql"
    if is_sql:
        if res.get("route") == "direct_metric":
            retry_outcome = "direct_ok" if score["numeric_passed"] else "direct_bad"
        elif first_sub is None:
            retry_outcome = "no_formal_submit"
        elif first_ok:
            if score["numeric_passed"] and score["process_compliant"]:
                retry_outcome = "first_ok_delivered"
            elif score["numeric_passed"] and not score["process_compliant"]:
                retry_outcome = "first_ok_unverified"
            else:
                retry_outcome = "first_ok_broken_on_retry"
        else:
            if score["numeric_passed"] and score["process_compliant"]:
                retry_outcome = "first_bad_fixed"
            elif score["numeric_passed"]:
                retry_outcome = "first_bad_fixed_unverified"
            else:
                retry_outcome = "first_bad_still_bad"

    total_tokens = int(res.get("total_tokens") or 0) + int(getattr(_TLS, "extra_tokens", 0))
    llm_calls = int(res.get("llm_call_count") or 0) + int(getattr(_TLS, "extra_calls", 0))

    return {
        "group_id": group_id,
        "question_id": q_obj["id"],
        "bucket": BUCKETS[q_obj["id"]],
        "category": q_obj.get("category"),
        "expected_behavior": q_obj.get("expected_behavior"),
        "is_sql": is_sql,
        "run": run_idx,
        "question": q_obj["question"],
        "route": res.get("route"),
        "status": res.get("status"),
        "verification_badge": res.get("verification_badge"),
        "numeric_passed": score["numeric_passed"],
        "process_compliant": score["process_compliant"],
        "is_verified_wrong_number": score["is_verified_wrong_number"],
        "is_unverified_fallback": score["is_unverified_fallback"],
        "is_false_block": score["is_false_block"],
        "business_failure_reason": score.get("business_failure_reason"),
        "entry_checklist": res.get("checklist"),
        "first_submit_sql": first_sub["sql"] if first_sub else None,
        "first_submit_numeric_ok": first_ok,
        "verify_reject_reasons": [s["issues"] for s in subs if not s["passed"]],
        "submit_count": len(subs),
        "retry_outcome": retry_outcome,
        "final_sql": res.get("sql"),
        "unverified_reason": res.get("unverified_reason"),
        "total_tokens": total_tokens,
        "llm_call_count": llm_calls,
        "latency_ms": elapsed_ms,
        "score_record": {**score, "run": run_idx, "route": res.get("route"), "is_sql": is_sql,
                         "total_tokens": total_tokens, "llm_call_count": llm_calls, "latency_ms": elapsed_ms},
    }


def summarize_group(group_id: str, records: list[dict], runs: int) -> dict:
    sql_recs = [r for r in records if r["is_sql"]]
    non_sql_recs = [r for r in records if not r["is_sql"]]
    n_all = len(records) or 1
    n_sql = len(sql_recs) or 1
    direct_cnt = sum(1 for r in sql_recs if r["route"] == "direct_metric")
    num_ok = sum(1 for r in sql_recs if r["numeric_passed"])
    proc_ok_all = sum(1 for r in records if r["process_compliant"])
    proc_ok_sql = sum(1 for r in sql_recs if r["process_compliant"])
    non_sql_ok = sum(1 for r in non_sql_recs if r["process_compliant"])
    false_block = sum(1 for r in sql_recs if r["is_false_block"])
    ver_wrong = sum(1 for r in sql_recs if r["is_verified_wrong_number"])
    unver_fb = sum(1 for r in sql_recs if r["is_unverified_fallback"])
    outcomes = {}
    for r in sql_recs:
        outcomes[r["retry_outcome"]] = outcomes.get(r["retry_outcome"], 0) + 1
    return {
        "group_id": group_id,
        "label": GROUPS_META[group_id],
        "total_runs": len(records),
        "sql_runs": len(sql_recs),
        "non_sql_runs": len(non_sql_recs),
        "sql_numeric_accuracy": round(num_ok / n_sql, 4),
        "sql_process_compliance": round(proc_ok_sql / n_sql, 4),
        "all_process_compliance": round(proc_ok_all / n_all, 4),
        "non_sql_compliance": round(non_sql_ok / (len(non_sql_recs) or 1), 4),
        "false_block_rate": round(false_block / (num_ok or 1), 4),
        "verified_wrong_count": ver_wrong,
        "verified_wrong_rate": round(ver_wrong / n_sql, 4),
        "unverified_fallback_rate": round(unver_fb / n_sql, 4),
        "direct_metric_rate": round(direct_cnt / n_sql, 4),
        "avg_latency_ms": round(sum(r["latency_ms"] for r in records) / n_all, 1),
        "avg_tokens": round(sum(r["total_tokens"] for r in records) / n_all, 1),
        "avg_llm_calls": round(sum(r["llm_call_count"] for r in records) / n_all, 2),
        "retry_outcomes": outcomes,
    }


def pct(v: float) -> str:
    return f"{v * 100:.1f}%"


def write_markdown(summaries: list[dict], all_records: list[dict], q_ids: list[str], runs: int, md_path: Path):
    lines = [
        "# AI 问数 v3 · 前置语义对照实验报告（4 组 × 18 题 × 3 轮）",
        "",
        f"> 运行时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  ",
        f"> 基线代码：`main`（`cc88e9a` = `eca33c4` + Claude 补充补丁 + `AGENTS.md` 第 5 条大数仓红线）  ",
        f"> 共同约束：全量目录 20 表、观测日 `{AS_OF}`、`eval_mode=True`、严格固定 Top-5 入口召回预算（不灌整表）、模型 `deepseek-flash`",
        "",
        "## 一、四组总指标横向对比",
        "",
        "| 组别 | SQL 数值正确率 | SQL 过程合规率 | 全部18题合规率 | 澄清/拒答合规 | 核对误拦率 | 未核实占比 | 已核实错数(次/率) | 直算命中率 | 平均耗时(ms) | 平均 Token |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for s in summaries:
        lines.append(
            f"| **{s['label']}** | {pct(s['sql_numeric_accuracy'])} | {pct(s['sql_process_compliance'])} | "
            f"{pct(s['all_process_compliance'])} | {pct(s['non_sql_compliance'])} | {pct(s['false_block_rate'])} | "
            f"{pct(s['unverified_fallback_rate'])} | {s['verified_wrong_count']} ({pct(s['verified_wrong_rate'])}) | "
            f"{pct(s['direct_metric_rate'])} | {s['avg_latency_ms']:.0f} | {s['avg_tokens']:.0f} |"
        )

    lines += ["", "## 二、首提交 vs 返工行为剖析（仅 SQL 题）", "",
              "| 组别 | 直算通过 | 首提交对并正常交付 | 首提交对却被标未核实 | 首提交对但返工改错 | 首提交错靠返工改对 | 首提交错仍错 | 无正式提交 |",
              "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for s in summaries:
        o = s["retry_outcomes"]
        lines.append(
            f"| **{s['label']}** | {o.get('direct_ok', 0)} | {o.get('first_ok_delivered', 0)} | "
            f"{o.get('first_ok_unverified', 0)} | {o.get('first_ok_broken_on_retry', 0)} | "
            f"{o.get('first_bad_fixed', 0)} | {o.get('first_bad_still_bad', 0)} | {o.get('no_formal_submit', 0)} |"
        )

    lines += ["", "## 三、逐题通过轮次矩阵（每格：合规轮数 / 数值正确轮数，满分 3）", "",
              "| 题号 | 分组 | 组 1 基线 | 组 2 入口松绑 | 组 3 模型主导 | 组 4 草稿+定稿 |",
              "| :--- | :--- | :---: | :---: | :---: | :---: |"]
    by_gq = {}
    for r in all_records:
        by_gq.setdefault((r["group_id"], r["question_id"]), []).append(r)
    divergent = []
    for qid in q_ids:
        cells = []
        comp_counts = []
        for gid in GROUPS_META:
            rs = by_gq.get((gid, qid), [])
            c_ok = sum(1 for x in rs if x["process_compliant"])
            n_ok = sum(1 for x in rs if x["numeric_passed"])
            vw = sum(1 for x in rs if x["is_verified_wrong_number"])
            mark = f" ⚠️错标×{vw}" if vw else ""
            if rs and rs[0]["is_sql"]:
                cells.append(f"{c_ok}/{n_ok}{mark}")
            else:
                cells.append(f"{c_ok}/{len(rs)}")
            comp_counts.append(c_ok)
        if len(set(comp_counts)) > 1 or min(comp_counts) < runs:
            divergent.append(qid)
        lines.append(f"| `{qid}` | {BUCKETS[qid]} | " + " | ".join(cells) + " |")

    lines += ["", "## 四、分歧题与退步题典型对照明细", ""]
    for qid in divergent:
        sample_q = next(r["question"] for r in all_records if r["question_id"] == qid)
        lines.append(f"### `{qid}`（{BUCKETS[qid]}）：{sample_q}")
        lines.append("")
        for gid, label in GROUPS_META.items():
            rs = by_gq.get((gid, qid), [])
            c_ok = sum(1 for x in rs if x["process_compliant"])
            n_ok = sum(1 for x in rs if x["numeric_passed"])
            routes = "/".join(r["route"] or "-" for r in rs)
            badges = "/".join(r["verification_badge"] or r["status"] or "-" for r in rs)
            outcomes = "/".join(r["retry_outcome"] for r in rs)
            reasons = [r["business_failure_reason"] or (r["verify_reject_reasons"][0][0] if r["verify_reject_reasons"] else "")
                       for r in rs if not r["process_compliant"]]
            reason_str = "；".join(dict.fromkeys(x[:80] for x in reasons if x)) or "全部通过"
            lines.append(f"- **{label}**：合规 {c_ok}/{len(rs)}、数值 {n_ok}/{len(rs)}｜路径 `{routes}`｜结果 `{badges}`｜首提交走向 `{outcomes}`｜说明：{reason_str}")
        lines.append("")

    md_path.write_text("\n".join(lines), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--questions", nargs="*", default=TARGET_IDS)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()

    ds = json.loads((REPO / "eval" / "dev_benchmark_v2.json").read_text(encoding="utf-8"))
    q_map = {q["id"]: q for q in ds["questions"]}
    q_ids = ["D25"] if args.smoke else list(args.questions)
    runs = 1 if args.smoke else args.runs
    config = load_config()
    db = SQLiteConnector()

    all_records = []
    summaries = []
    for gid, label in GROUPS_META.items():
        t_start = monotonic()
        print(f"\n>>> 开始 {label} ({gid}): {len(q_ids)} 题 × {runs} 轮 = {len(q_ids)*runs} 次", flush=True)
        group_recs = []
        with activate_group(gid, config, db):
            tasks = [(q_map[qid], r) for qid in q_ids for r in range(1, runs + 1)]
            with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                futs = {pool.submit(run_one, gid, q, r, config): (q["id"], r) for q, r in tasks}
                for fut in as_completed(futs):
                    qid, r = futs[fut]
                    rec = fut.result()
                    group_recs.append(rec)
                    print(f"  [{gid}] {qid}#R{r} route={rec['route']} status={rec['status']} num={rec['numeric_passed']} comp={rec['process_compliant']} out={rec['retry_outcome']} ms={rec['latency_ms']}", flush=True)
        group_recs.sort(key=lambda x: (q_ids.index(x["question_id"]), x["run"]))
        summary = summarize_group(gid, group_recs, runs)
        summaries.append(summary)
        all_records.extend(group_recs)
        print(f"<<< 完成 {label} 用时 {monotonic()-t_start:.1f}s | SQL数值={pct(summary['sql_numeric_accuracy'])} 合规={pct(summary['sql_process_compliance'])} 误拦={pct(summary['false_block_rate'])} 错标={summary['verified_wrong_count']}", flush=True)

    if not args.smoke:
        json_path = OUT_DIR / "2026-12-29_v3前置语义对照实验_216次明细.json"
        md_path = OUT_DIR / "2026-12-29_v3前置语义对照实验对比报告.md"
        json_path.write_text(json.dumps({"summaries": summaries, "records": all_records}, ensure_ascii=False, indent=2), encoding="utf-8")
        write_markdown(summaries, all_records, q_ids, runs, md_path)
        print(f"\n已输出报告：\n- {md_path}\n- {json_path}", flush=True)


if __name__ == "__main__":
    main()
