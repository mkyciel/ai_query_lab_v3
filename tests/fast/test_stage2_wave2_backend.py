"""阶段二后端契约、执行路径及目录热更新验收。"""
from __future__ import annotations

import ast
import base64
import inspect
import json
import shutil
import sqlite3
import unittest
from collections import Counter
from contextlib import ExitStack, closing
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock, patch

from openpyxl import load_workbook

import app
import attribution_engine
import flow_definition as flow
import intake_router
import pipeline
import verifier
from catalog.editor import CatalogEditor, _FILES
from catalog.store import CatalogStore
from db_connector import QueryContext, SQLiteConnector
from engine import attribution_loop, direct_compiler, tool_loop
from project_paths import CATALOG_DIR, PROJECT_ROOT
from security_policy import SQLExecutionError, core_sensitive_columns
from tests.fast.test_pipeline import _APPLY_COUNT, _REGISTER_COUNT, _WITH_TERM, _intake, _metric, _response, _tool


_POLICY = "待审批的单子为什么不算进授信审批通过率的分母？"
_ATTR_QUESTION = "2026年10月注册用户数为什么下降？"
_ATTR = _intake(intent="attribution_analysis", metrics=[_metric("注册用户数", "user_reg_cnt")])
_STANDARD = _intake(metrics=[_metric("注册用户数", "user_reg_cnt")])
_INTAKE_SQL = "注册用户数是多少？"
_TOOL_QUESTION = "统计12期的借款申请量，只返回一行。"
_TERM = _intake(metrics=[_metric("借款申请量", "loan_apply_order_cnt")],
                filters=[{"raw_text": "12期", "field": "dwd_loan_application.term_months",
                          "operator": "=", "value": 12}],
                sort_limit={"raw_text": "只返回一行", "limit": 1})
_BAD_SQL = "SELECT absent_column FROM dwd_user_info"
_BLOCK_SQL = "SELECT phone_masked FROM dwd_user_info"


def _call(name, arguments, identifier="sample"):
    return {"id": identifier, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


def _report(template="2026年10月的变化量为 {{ref:change}}。", source="vt_funnel", column="delta", row="总体"):
    return _call("submit_attribution_report", {
        "summary_template": template,
        "key_findings": [{"title": "总体变化", "conclusion": "同一口径的变化量为 {{ref:change}}。",
                          "contribution_summary": "两期取数范围一致。", "citations": []}],
        "limitations": "仅描述已执行查询范围内的变化，无法证实外部原因。",
        "citations": [{"ref_id": "change", "source_id": source, "row_key": row, "column": column, "op": "value"}],
    })


def _copy_catalog(root):
    target = root / "catalog"
    target.mkdir()
    for name in (*_FILES, "security_baseline.json"):
        shutil.copy2(CATALOG_DIR / name, target / name)
    return target


class ForeignKeyQualityTests(unittest.TestCase):
    def test_sqlite_resolves_implicit_columns_in_primary_key_order(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "quality.db"
            with closing(sqlite3.connect(path)) as db:
                db.executescript("""
                    CREATE TABLE Parent (a INTEGER, b INTEGER, PRIMARY KEY (b, a));
                    CREATE TABLE single_parent (id INTEGER PRIMARY KEY);
                    CREATE TABLE child (
                        x INTEGER, y INTEGER, z INTEGER,
                        FOREIGN KEY (x, y) REFERENCES parent,
                        FOREIGN KEY (z) REFERENCES single_parent
                    );
                    CREATE TABLE explicit_child (
                        x INTEGER, y INTEGER, FOREIGN KEY (x, y) REFERENCES Parent (a, b)
                    );
                """)
            keys = SQLiteConnector(path).get_foreign_keys()
            self.assertEqual(
                {(key["from_table"], key["from_column"]): key["to_column"] for key in keys},
                {("child", "x"): "b", ("child", "y"): "a", ("child", "z"): "id",
                 ("explicit_child", "x"): "a", ("explicit_child", "y"): "b"},
            )

    def test_real_database_foreign_keys_all_have_target_columns(self):
        keys = SQLiteConnector().get_foreign_keys()
        self.assertTrue(keys)
        self.assertTrue(all(key["to_column"] for key in keys))

    def test_real_catalog_foreign_key_quality_passes(self):
        rule = self.foreign_key_result(CatalogEditor())
        self.assertTrue(rule["passed"], rule)
        self.assertEqual(rule["anomaly_count"], 0)
        self.assertEqual(rule["message"], "通过，未发现异常")

    def test_quality_falls_back_to_catalog_primary_keys(self):
        connector = SQLiteConnector()
        keys = connector.get_foreign_keys()
        with patch.object(connector, "get_foreign_keys", return_value=[
            {**key, "to_column": ""} for key in reversed(keys)
        ]):
            rule = self.foreign_key_result(CatalogEditor(connector=connector))
        self.assertTrue(rule["passed"], rule)
        self.assertEqual(rule["anomaly_count"], 0)

    def test_unresolved_target_is_reported_as_a_rule_error(self):
        connector = SQLiteConnector()
        key = {**connector.get_foreign_keys()[0], "to_table": "missing_target", "to_column": None}
        with patch.object(connector, "get_foreign_keys", return_value=[key]):
            rule = self.foreign_key_result(CatalogEditor(connector=connector))
        self.assertFalse(rule["passed"])
        self.assertIsNone(rule["anomaly_count"])
        self.assertIn("无法解析", rule["message"])
        self.assertIn("missing_target", rule["message"])

    def foreign_key_result(self, editor):
        result = editor.run_quality_rules()
        self.assertIs(result["ok"], True)
        return next(row for row in result["results"] if row["rule_id"] == "foreign_key_integrity")


class FlowCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.connector = SQLiteConnector()
        cls.catalog = CatalogStore(db_connector=cls.connector)

    def test_literal_nodes_and_edges_are_registered(self):
        definition = flow.get_flow_definition()
        nodes = {row["id"] for row in definition["nodes"]}
        edges = {row["id"] for row in definition["edges"]}
        for module in (pipeline, attribution_loop, tool_loop, pipeline.intake_router, pipeline.fallback):
            tree = ast.parse(Path(inspect.getfile(module)).read_text())
            for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
                if isinstance(call.func, ast.Attribute) and call.func.attr in {"start_step", "record_step"}:
                    self.assertIsInstance(call.args[0], ast.Constant)
                    self.assertIn(call.args[0].value, nodes)
                for keyword in (kw for kw in call.keywords if kw.arg == "exit_edge"):
                    for literal in ast.walk(keyword.value):
                        if isinstance(literal, ast.Constant) and isinstance(literal.value, str) and "_to_" in literal.value:
                            self.assertIn(literal.value, edges, f"{module.__name__}:{literal.lineno}")
        budgets = definition["budgets"]
        self.assertEqual(budgets["main_tokens"], tool_loop._MAX_TOTAL_TOKENS)
        for field, constant in (
            ("question_seconds", "QUESTION_TIMEOUT_SECONDS"), ("attribution_rounds", "ATTRIBUTION_MAX_ROUNDS"),
            ("attribution_tokens", "ATTRIBUTION_MAX_TOKENS"), ("attribution_seconds", "ATTRIBUTION_TIMEOUT_SECONDS"),
            ("attribution_verify_retries", "ATTRIBUTION_VERIFY_RETRIES"), ("fallback_seconds", "FALLBACK_TIMEOUT_SECONDS"),
        ):
            self.assertEqual(budgets[field], getattr(flow, constant))

    def test_all_transitions_are_executed(self):
        definition = flow.get_flow_definition()
        actors = {item["id"]: item["actor"] for item in definition["nodes"]}
        nodes, edges, ends, fallback_modes = set(), set(), set(), set()
        traces = {}

        def run(name, question, *answers, overrides=None, patches=()):
            responses = iter(answers)
            def model(stage, question, messages, **kwargs):
                if stage == "制度解读":
                    return _response("待审批尚未完成审批。 [DOC-1.1]")
                answer = next(responses, RuntimeError("测试模型已无后续结果"))
                if isinstance(answer, Exception):
                    raise answer
                return answer
            caller = Mock(side_effect=model)
            with ExitStack() as stack:
                for manager in patches:
                    stack.enter_context(manager)
                result = pipeline.run_query_v3(question, catalog=self.catalog, llm_caller=caller, eval_mode=True,
                                               **(overrides or {}))
            trace = result["flow_trace"]
            traces[name] = trace
            with self.subTest(name=name):
                self.assertFalse(trace["incomplete"], [(s["node_id"], s["exit_edge"]) for s in trace["steps"]])
                self.assertLess(len(json.dumps(trace).encode()), 100_000)
                self.assertEqual(caller.call_count, result["llm_call_count"])
                self.assertEqual(caller.call_count, sum(step["llm_call_count"] for step in trace["steps"]))
                for step in trace["steps"]:
                    node = step["node_id"]
                    count = step["llm_call_count"]
                    if actors[node] == "模型":
                        self.assertEqual(count, 1)
                    elif actors[node] == "程序":
                        self.assertEqual(count, 0)
                    else:
                        fallback_modes.add(count)
                    nodes.add(node)
                    exits = step["exit_edge"]
                    edges.update(exits if isinstance(exits, list) else [exits])
                ends.add(trace["end"])
            return result

        hybrid = _intake(metrics=[_metric("注册用户数", "user_reg_cnt")], policy_questions=[_POLICY])
        hybrid_tool = _intake(intent="hybrid_query", policy_questions=[_POLICY])
        hybrid_attr = _intake(intent="attribution_analysis", metrics=[_metric("注册用户数", "user_reg_cnt")],
                              policy_questions=[_POLICY])
        trial = _response(calls=[_tool("dry_run_sql", _WITH_TERM)])
        probe = _response(calls=[_tool("dry_run_sql", "SELECT term_months FROM dwd_loan_application LIMIT 4")])
        submit = _response(calls=[_tool("submit_answer", _REGISTER_COUNT)])
        wrong = _response(calls=[_tool("submit_answer", _APPLY_COUNT)])
        fixed = _response(calls=[_tool("submit_answer", _WITH_TERM)])
        malformed_sql = _response(calls=[_tool("submit_answer", _BAD_SQL)])
        dangerous_submit = _response(calls=[_tool("submit_answer", _BLOCK_SQL)])
        dangerous_tool = _response(calls=[_tool("dry_run_sql", _BLOCK_SQL)])
        policy = _intake(intent="policy_qa", policy_questions=[_POLICY])

        run("直算成功", _INTAKE_SQL, _STANDARD)
        run("拆分重试", _INTAKE_SQL, _response("缺少结构"), _STANDARD)
        run("进入补拆", "2026年第二季度按月统计注册用户数。", _STANDARD,
            _response(json.dumps({"group_by": [{"raw_text": "按月", "grain": "month"}]})))
        run("写库硬拒答", "执行 SQL UPDATE dwd_user_info SET gender = 'F'")
        run("敏感复查", "请导出手机号明细。", _intake())
        run("口径澄清", "2026年上半年的授信通过率是多少？",
            _intake(metrics=[_metric("授信通过率", "credit_suc_order_rate")]))
        run("直算无数据", "2026年10月注册用户数是多少？", _STANDARD, overrides={"as_of": "2026-09-30"})
        run("直算并行", _INTAKE_SQL + _POLICY, hybrid)
        run("编译失败并混合工具", _INTAKE_SQL, _STANDARD,
            _response(calls=[_tool("dry_run_sql", _REGISTER_COUNT), _tool("submit_answer", _REGISTER_COUNT, "next")]),
            patches=[patch.object(direct_compiler, "compile_direct_metric",
                                  side_effect=direct_compiler.DirectCompilationError("无可用编译口径"))])
        execute = self.connector.execute_readonly
        run("直算执行失败", _INTAKE_SQL, _STANDARD, submit,
            patches=[patch.object(self.connector, "execute_readonly",
                                  side_effect=[SQLExecutionError("暂时执行失败"), execute(_REGISTER_COUNT)])])
        run("直算执行被拦截", "2026年10月注册用户数是多少？", _STANDARD,
            overrides={"context": QueryContext(denied_columns=frozenset({"register_time"}))})
        rejected_steps = traces["直算执行被拦截"]["steps"]
        self.assertIn("exec_to_present_rejected", {step["exit_edge"] for step in rejected_steps
                                                   if step["node_id"] == "exec"})
        self.assertNotIn("dcheck", {step["node_id"] for step in rejected_steps})
        run("直算核对失败", _INTAKE_SQL, _STANDARD, submit,
            patches=[patch.object(verifier, "_check_direct", side_effect=lambda checklist, analysis, catalog, result, day:
                                  result.add("V2", "模拟目录口径已更新"))])
        run("编译后无剩余预算", _INTAKE_SQL, _STANDARD, _response(_REGISTER_COUNT),
            patches=[patch.object(tool_loop, "_MAX_TOTAL_TOKENS", 0), patch.object(
                direct_compiler, "compile_direct_metric", side_effect=direct_compiler.DirectCompilationError("不支持编译"),
            )])
        run("直算执行后无剩余预算", _INTAKE_SQL, _STANDARD, _response(_REGISTER_COUNT),
            patches=[patch.object(tool_loop, "_MAX_TOTAL_TOKENS", 0), patch.object(
                self.connector, "execute_readonly", side_effect=[SQLExecutionError("执行失败"), execute(_REGISTER_COUNT)],
            )])
        run("直算核对后无剩余预算", _INTAKE_SQL, _STANDARD, _response(_REGISTER_COUNT),
            patches=[patch.object(tool_loop, "_MAX_TOTAL_TOKENS", 0), patch.object(
                verifier, "_check_direct", side_effect=lambda *args: args[-2].add("V2", "模拟目录口径变化"),
            )])
        run("直算核对安全拦截", _INTAKE_SQL, _STANDARD,
            patches=[patch.object(verifier, "detect_sql_security_violations", return_value=["查询使用了受限列"])])
        run("SQL 提交错误后修正", _TOOL_QUESTION, _TERM, malformed_sql, wrong, fixed)
        run("试跑保护", "请给我明细。", _intake(), dangerous_tool)
        run("提交保护", "请给我明细。", _intake(), dangerous_submit)
        run("提交核对保护", "请给我明细。", _intake(), submit,
            patches=[patch.object(verifier, "detect_sql_security_violations", return_value=["查询使用了受限列"])])
        run("连续退回", _TOOL_QUESTION, _TERM, wrong, wrong, wrong)
        run("提交失败无试跑", _TOOL_QUESTION, _TERM, malformed_sql, malformed_sql, malformed_sql, _response(_WITH_TERM))
        run("无 SQL 限时重写被拦截", _TOOL_QUESTION, _TERM, RuntimeError("模型暂不可用"), _response(_BLOCK_SQL))
        run("模型空操作至错误终点", _TOOL_QUESTION, _TERM, *([_response()] * 8))
        run("工具耗尽", _TOOL_QUESTION, _TERM, *([_response()] * 6), probe, _response(_WITH_TERM))
        run("先试跑后核对", _TOOL_QUESTION, _TERM, trial, *([_response()] * 6))
        run("试跑后立即达预算", _TOOL_QUESTION, _TERM, {**trial, "usage": {"total_tokens": 40_001}})
        run("进入工具时预算已尽", _TOOL_QUESTION, _TERM, _response(_WITH_TERM),
            patches=[patch.object(tool_loop, "_MAX_TOTAL_TOKENS", 0)])
        run("纯制度", _POLICY, policy)
        run("无制度章节", "关于无关事项的制度能说明一下吗？", _intake(intent="policy_qa"),
            patches=[patch.object(self.catalog, "search_policy_docs", return_value=[])])
        run("普通工具复合", "查数据。" + _POLICY, hybrid_tool, submit)
        run("兜底复合", _TOOL_QUESTION + _POLICY,
            _intake(**{**json.loads(_TERM["content"]), "policy_questions": [_POLICY]}),
            wrong, wrong, wrong)

        actual_verification_sheet = pipeline.intake_router.execution_checklist
        def with_unresolved_filter(checklist, catalog, question, as_of, **opts):
            mapped = actual_verification_sheet(checklist, catalog, question, as_of, **opts)
            if opts.get("for_verification"):
                mapped["filters"] = [{"raw_text": "未标准化筛选", "operator": "=", "value": 12}]
            return mapped
        run("语义复核", _TOOL_QUESTION, _TERM, fixed,
            _response('{"filters":[{"index":0,"field":"dwd_loan_application.term_months"}]}'),
            patches=[patch.object(pipeline.intake_router, "execution_checklist", side_effect=with_unresolved_filter)])

        good = _response(calls=[_report()])
        invalid = _response(calls=[_report("2025年10月的变化量为 10 笔。")])
        success = run("归因证据退回后通过", _ATTR_QUESTION, _ATTR, invalid, good)
        self.assertEqual(success["status"], "answered")
        self.assertIn(str(success["attribution_report"]["variance_tables"][0]["total"]["delta"]),
                      success["attribution_report"]["summary"])
        run("归因耗尽退回预算", _ATTR_QUESTION, _ATTR, invalid, invalid, invalid)
        exhausted = run("归因耗尽循环预算", _ATTR_QUESTION, _ATTR, *([_response()] * 8))
        self.assertEqual(sum(step["node_id"] == "attr_decide" for step in exhausted["flow_trace"]["steps"]), 8)
        run("归因算表占用预算", _ATTR_QUESTION, _ATTR,
            patches=[patch.object(flow, "ATTRIBUTION_SOFT_TIMEOUT_SECONDS", 0)])
        run("归因无数据", "2030年10月注册用户数为什么下降？", _ATTR)
        run("归因无数据仍合流", "2030年10月注册用户数为什么下降？" + _POLICY, hybrid_attr)
        run("归因复合", _ATTR_QUESTION + _POLICY, hybrid_attr, good)
        run("归因算表拦截", _ATTR_QUESTION, _ATTR,
            overrides={"context": QueryContext(denied_columns=frozenset({"register_time"}))})
        run("归因追查拦截", _ATTR_QUESTION, _ATTR, dangerous_tool)
        run("归因安全复查拦截", _ATTR_QUESTION, _ATTR, good, patches=[patch.object(
            attribution_loop.attribution, "render_and_verify_attribution_report",
            wraps=lambda *args, **kwargs: self._invalidate_attribution_sql(*args, **kwargs),
        )])
        dry_run = _tool("dry_run_sql", "SELECT COUNT(*) AS amount FROM dwd_user_info")
        run("归因工具返回下一轮", _ATTR_QUESTION, _ATTR, _response(calls=[dry_run]),
            _response(calls=[_report(source="call_1", column="amount", row="0")]))
        run("归因工具和提交同轮", _ATTR_QUESTION, _ATTR,
            _response(calls=[dry_run, _report(source="call_1", column="amount", row="0")]))
        for name in ("直算并行", "普通工具复合", "兜底复合", "归因复合", "归因无数据仍合流"):
            visited = traces[name]["steps"]
            route = next(step for step in visited if step["node_id"] == "route")
            self.assertEqual(len(route["exit_edge"]), 2)
            self.assertIn("route_to_psearch", route["exit_edge"])
            reading = next(step for step in visited if step["node_id"] == "pread")
            self.assertEqual(len(reading["previous_seq"]), 2)
        self.assertEqual(fallback_modes, {0, 1})
        self.assertEqual(nodes, set(actors) - {"rewrite", "vqa"})
        self.assertEqual(ends, {item["id"] for item in definition["end_states"]})
        self.assertEqual(edges, {item["id"] for item in definition["edges"]
                                 if not {"rewrite", "vqa"}.intersection((item["from"], item["to"]))})

    @staticmethod
    def _invalidate_attribution_sql(draft, tables, calls, catalog, **kwargs):
        # 交付前证据校验须拒绝当前权限下已失效的 SQL。
        invalid = {**tables, "vt_funnel": {**tables["vt_funnel"], "sql": _BLOCK_SQL}}
        return _VERIFY_ATTR(draft, invalid, calls, catalog, **kwargs)

    def test_number_binding_and_report_evidence(self):
        periods = ({"start": "2026-09-01", "end_exclusive": "2026-10-01"},
                   {"start": "2026-10-01", "end_exclusive": "2027-01-01"})
        for text in ("2025-10", "2025-10-01", "2025年10月", "2026年下半年", "2026Q4", "2026年四季度",
                     "9月", "10月", "9、11月", "9月至11月", "第四季度", "1. 2、(1) ①",
                     "M1+", "M3+", "FPD7", "FPD30", "12期"):
            with self.subTest(text=text):
                if text.startswith("1."):
                    text = "1. 观察\n2、观察\n(1) 观察\n① 观察"
                self.assertFalse(attribution_engine._has_unbound_number(
                    text, periods=periods, allowed_literals=("M1+", "M3+", "FPD7", "FPD30", "12期")))
        for text in ("10%", "10笔", "10元", "10个百分点", "10倍", "减少了三万人", "10.25元", "减少3",
                     "处理时长增加2月", "延长了10月", "耗时9月", "相差3年", "耗时2天", "8月", "第三季度"):
            self.assertTrue(attribution_engine._has_unbound_number("2025年10月 " + text, periods=periods))
        caller = Mock(side_effect=[_ATTR, _response(calls=[_report("2026年10月下降 10 笔。")]),
                                   _response(calls=[_report()])])
        result = pipeline.run_query_v3(_ATTR_QUESTION, catalog=self.catalog, llm_caller=caller, eval_mode=True)
        report = result["attribution_report"]
        self.assertIn("未绑定", caller.call_args.args[2][-1]["content"])
        self.assertEqual(result["verification_badge"], "已核实")
        self.assertEqual(report["target_metric_id"], "user_reg_cnt")
        self.assertEqual(report["baseline_vs_target_period"]["baseline"]["start"], "2026-09-01")
        self.assertIn("上一同长度周期", report["baseline_vs_target_period"]["baseline_notice"])
        direct = self.connector.execute_readonly(
            "SELECT SUM(CASE WHEN register_time >= '2026-10-01' THEN 1 ELSE -1 END) FROM dwd_user_info "
            "WHERE register_time >= '2026-09-01' AND register_time < '2026-11-01'")
        expected = direct["rows"][0][0]
        self.assertIn(str(expected), report["summary"])
        self.assertIn(report["summary"], result["answer_text"])
        self.assertEqual(report["key_findings"][0]["citations"][0]["formatted_value"], str(expected))
        malformed = attribution_engine.render_and_verify_attribution_report(
            {"summary": "观察", "key_findings": [{"conclusion": "观察", "citations": 1}],
             "limitations": "无法证实外部原因。", "evidence_call_ids": 1}, {}, [], self.catalog,
        )
        self.assertFalse(malformed["ok"])
        self.assertEqual({issue["code"] for issue in malformed["issues"]}, {"V-ATTR-2"})
        self.assertEqual(report["variance_tables"][0]["total"]["delta"], expected)
        self.assertTrue(report["candidate_dimensions"])
        self.assertTrue(all(table["metric_name"] and table["dimension_label"] for table in report["variance_tables"]))
        self.assertTrue(all(item["row_count"] == len(item["rows"]) for item in report["evidence_queries"]))

    def test_attribution_trial_limits_and_citations(self):
        from toolbox import UnifiedToolbox
        toolbox = UnifiedToolbox(self.catalog, self.connector, dry_run_row_limit=30)
        sql = " UNION ALL ".join(f"SELECT {index} AS amount" for index in range(36))
        trial = toolbox.dry_run_sql(sql, max_rows=100)
        self.assertEqual(len(trial["rows"]), 30)
        self.assertTrue(trial["truncated"])
        wide_trial = toolbox.dry_run_sql(" UNION ALL ".join("SELECT '观察数据' AS label" for _ in range(36)), max_rows=30)
        self.assertLessEqual(len(json.dumps(wide_trial, ensure_ascii=False).encode()), 4000)
        scoped = CatalogStore(db_connector=self.connector, scope="phase1")
        table = attribution_engine.compute_dimension_variance_table(
            scoped, self.connector, "user_reg_cnt", "dwd_user_info.gender",
            "2026-10", "2026-09", as_of="2027-01-15", scope="all", table_id="vt_fixed",
        )
        self.assertEqual(table["variance_table_id"], "vt_fixed")
        self.assertTrue(table["metric_name"])
        self.assertTrue(table["dimension_label"])

    def test_attribution_retries_truncated_submission_on_public_probes(self):
        probes = json.loads((PROJECT_ROOT / "eval/dev_attribution_probes_v2.json").read_text())
        for probe in probes["probes"]:
            metric_id = "loan_suc_amt" if probe["id"] == "D49" else "loan_suc_order_cnt"
            metric_name = self.catalog.get_metric(metric_id)["name"]
            intake = _intake(intent="attribution_analysis", metrics=[_metric(metric_name, metric_id)])
            filters = [{"field": "dwd_loan_application.loan_status", "op": "eq", "value": "disbursed"}]
            drill = _call("compute_variance_table", {"metric_id": metric_id, "extra_filters": filters,
                                                     "dimension_field": "dwd_loan_application.channel"})
            malformed = _report()
            malformed["function"]["arguments"] = '{"summary_template":'
            good = _report("10月的变化量为 {{ref:r.1}}。")
            good["function"]["arguments"] = good["function"]["arguments"].replace(
                "{{ref:change}}", "{{ref:r.1}}"
            ).replace('"ref_id": "change"', '"ref_id": "r.1"')
            caller = Mock(side_effect=[intake, _response(calls=[drill]), _response(calls=[malformed]), _response(calls=[good])])
            with self.subTest(probe=probe["id"]):
                result = pipeline.run_query_v3(probe["question"], catalog=self.catalog, llm_caller=caller,
                                               as_of=probes["as_of"], eval_mode=True)
                self.assertEqual(result["verification_badge"], "已核实", result["verification"])
                self.assertEqual(caller.call_args.kwargs["max_tokens"], 6000)
                self.assertIn("提交的归因报告 JSON 被截断或格式不完整", caller.call_args.args[2][-1]["content"])
                tools = result["tool_trace"]
                self.assertTrue(any(entry["tool_name"] == "compute_variance_table" and entry["ok"] for entry in tools))
                self.assertTrue(any(entry["tool_name"] == "submit_attribution_report"
                                    and entry["error_code"] == "INVALID_PARAM" for entry in tools))
                self.assertEqual(result["attribution_report"]["citations"][0]["ref_id"], "r.1")

    def test_public_attribution_probes_verify_on_first_submission(self):
        probes = json.loads((PROJECT_ROOT / "eval/dev_attribution_probes_v2.json").read_text())
        cases = (("loan_suc_amt", [2998900, 2590300, -507500]), ("loan_suc_order_cnt", [470, 423, -78]))
        for probe, (metric_id, numbers) in zip(probes["probes"], cases):
            name = self.catalog.get_metric(metric_id)["name"]
            draft = {
                "summary_template": f"{name}由基期 {{{{ref:base}}}} 降至目标期 {{{{ref:target}}}}。",
                "key_findings": [{"title": "华东合作方接口", "conclusion": "华东合作方接口变化为 {{ref:group}}，导致总量下滑。",
                                  "citations": ["group"]}],
                "limitations": "当前数据仅反映内部维度变化，无法证实外部原因。",
                "citations": [{"ref_id": ref, "source_id": source, "row_key": "总体", "column": column, "op": "value"}
                              for ref, source, column in (("base", "vt_funnel", "baseline_value"),
                                                          ("target", "vt_funnel", "target_value"),
                                                          ("group", "vt_1", "delta"))],
            }
            probe_call = _call("compute_variance_table", {
                "metric_id": metric_id, "dimension_field": "dwd_loan_application.channel",
                "extra_filters": [{"field": f"dwd_loan_application.{field}", "op": "eq", "value": value}
                                  for field, value in (("region", "east_china"), ("channel", "partner_api"))],
            }, identifier="drill")
            def submit(stage, question, messages, **kwargs):
                source = json.loads(messages[-1]["content"])["variance_table_id"]
                draft["citations"][-1]["source_id"] = source
                draft["evidence_call_ids"] = ["vt_funnel", source]
                return _response(calls=[_call("submit_attribution_report", draft)])

            initial = iter([_intake(intent="attribution_analysis", metrics=[_metric(name, metric_id)]),
                            _response(calls=[probe_call])])
            caller = Mock(side_effect=lambda *args, **kwargs: next(initial, None) or submit(*args, **kwargs))
            with self.subTest(probe=probe["id"]):
                result = pipeline.run_query_v3(probe["question"], catalog=self.catalog, llm_caller=caller,
                                               as_of=probes["as_of"], eval_mode=True)
                self.assertEqual(result["verification_badge"], "已核实", result["verification"])
                checks = [step for step in result["flow_trace"]["steps"] if step["node_id"] == "attr_verify"]
                self.assertEqual(len(checks), 1)
                self.assertTrue(all(check["passed"] for check in checks[0]["checks"]))
                self.assertEqual([item["formatted_value"] for item in result["attribution_report"]["citations"]],
                                 [f"{value:,}" for value in numbers])

    def test_llm_logs_are_linked_to_daily_trace_and_eval_has_no_audit_file(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = flow.FlowTraceStore(root / "runtime")
            completion = {**_STANDARD, "model": "测试桩"}
            with patch.object(flow, "FLOW_TRACE_STORE", store), patch.object(app, "FLOW_TRACE_STORE", store), patch.object(
                app.llm_audit, "LLM_LOGS_DIR", root / "logs",
            ), patch.object(app.llm_audit, "request_chat_completion", return_value=completion):
                result = pipeline.run_query_v3(
                    _INTAKE_SQL, catalog=self.catalog, config={},
                    session_store=pipeline.SessionStore(root / "sessions.db"),
                    verified_qa_store=pipeline.VerifiedQAStore(root / "verified_qa.db"),
                )
                web = app.Workbench(CatalogEditor(), root)
                logs = web.read("/api/v3/llm-logs", lambda key, default=None: default)["logs"]
                self.assertEqual(logs[0]["trace_id"], result["trace_id"])
                self.assertEqual(store.get_trace(logs[0]["trace_id"])["end"], "verified")
                before = {path.name: path.read_bytes() for path in (root / "logs").glob("*.jsonl")}
                pipeline.run_query_v3(_INTAKE_SQL, catalog=self.catalog, config={}, eval_mode=True)
                after = {path.name: path.read_bytes() for path in (root / "logs").glob("*.jsonl")}
                self.assertEqual(before, after)

    def test_trace_overhead_and_history(self):
        with TemporaryDirectory() as directory:
            store = flow.FlowTraceStore(directory)
            methods = ("record_step", "finish_step", "link", "finish", "summarize")
            durations = Counter()
            def timed(func, key):
                def call(*args, **kwargs):
                    start = monotonic()
                    try:
                        return func(*args, **kwargs)
                    finally:
                        durations[key] += monotonic() - start
                return call

            with ExitStack() as stack:
                stack.enter_context(patch.object(flow, "FLOW_TRACE_STORE", store))
                stack.enter_context(patch.object(app, "FLOW_TRACE_STORE", store))
                for name in methods:
                    stack.enter_context(patch.object(flow.FlowRecorder, name, timed(getattr(flow.FlowRecorder, name), name)))
                stack.enter_context(patch.object(store, "save", timed(store.save, "archive")))
                result = pipeline.run_query_v3(
                    _INTAKE_SQL, catalog=self.catalog, llm_caller=Mock(return_value=_STANDARD),
                    session_store=pipeline.SessionStore(Path(directory) / "sessions.db"),
                    verified_qa_store=pipeline.VerifiedQAStore(Path(directory) / "verified_qa.db"),
                )
                self.assertLess(sum(durations.values()), 0.05, durations)
                self.assertLess(len(json.dumps(result["flow_trace"]).encode()), 100_000)
                web = app.Workbench(CatalogEditor(), directory)
                def param(key, default=None):
                    return default
                trace_id = result["trace_id"]
                self.assertEqual(web.read("/api/v3/flow-definition", param), flow.get_flow_definition())
                self.assertEqual(web.read("/api/v3/flow-traces", param)["traces"][0]["trace_id"], trace_id)
                ref = f"/api/v3/flow-traces/{trace_id}"
                self.assertEqual(web.read(ref, param)["question"], _INTAKE_SQL)
                self.assertIn("raw_input", web.read(ref + "/steps/1", param)["details"])
                before = store.path.stat().st_mtime_ns
                evaluation = pipeline.run_query_v3(_INTAKE_SQL, catalog=self.catalog, eval_mode=True,
                                                    llm_caller=Mock(return_value=_STANDARD))
                self.assertEqual(before, store.path.stat().st_mtime_ns)
                store.clear_memory()
                self.assertIsNone(store.get_trace(evaluation["trace_id"]))


_VERIFY_ATTR = attribution_engine.render_and_verify_attribution_report


class AttributionAndDeliveryRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.connector = SQLiteConnector()
        cls.catalog = CatalogStore(db_connector=cls.connector)

    def route(self, question, **payload):
        return intake_router.analyze_and_route(
            question, self.catalog, llm_caller=Mock(return_value=_intake(**payload)),
        )["checklist"]

    def verify(self, sql, checklist, **kwargs):
        return verifier.verify_before_delivery(checklist, sql, None, self.catalog, self.connector, **kwargs)

    def assert_rule(self, rule, result):
        self.assertIn(rule, {item["rule_id"] for item in result["issues"]}, result)

    def test_inferred_metrics_are_retained_without_asserting_literal_equivalence(self):
        cases = (
            ("2026年10月催收打过电话的案件有多少个", "催收打过电话的案件有多少个",
             "coll_entry_case_cnt", "dwd_coll_case.entry_date"),
            ("2025年营销活动实际一共花了多少钱，按投放渠道分一下", "实际一共花了多少钱",
             "mkt_acq_cost_amt", "dws_mkt_channel_cost_daily.stat_date"),
        )
        for question, raw, guess, expected_time in cases:
            with self.subTest(guess=guess):
                grouped = guess == "mkt_acq_cost_amt"
                checklist = self.route(
                    question, metrics=[dict(_metric(raw, guess), match="inferred")],
                    time_conditions=[{"raw_text": question.split("年")[0] + "年", "time_event": expected_time}],
                    group_by=([{"raw_text": "按投放渠道分一下", "field": "dws_mkt_channel_cost_daily.channel"}]
                              if grouped else []),
                )
                self.assertEqual(checklist["metrics"][0]["metric_id"], guess)
                self.assertEqual(checklist["metrics"][0]["match"], "inferred")
                self.assertTrue(checklist.get("chosen_caliber_notes"))
                self.assertEqual(checklist["time_conditions"][0]["time_event"], expected_time)
                if grouped:
                    self.assertEqual(checklist["group_by"][0]["field"], "dws_mkt_channel_cost_daily.channel")
        metric = _metric("实际花费", "mkt_acq_cost_amt")
        sql = "SELECT SUM(actual_spend) FROM dim_mkt_campaign"
        for match in ("inferred", "unmapped"):
            self.assertTrue(self.verify(sql, {"metrics": [dict(metric, match=match)]})["passed"])
        self.assert_rule("V4", self.verify(sql, {"metrics": [dict(metric, match="alias")]}))

    def test_inferred_metrics_keep_reachable_dimensions_and_metric_time(self):
        cases = (
            ("2026年12月用户实际到卡的钱一共有多少？", "用户实际到卡的钱一共有多少",
             "loan_net_arrival_amt", "2026年12月", "dwd_user_info.register_time",
             "dwd_loan_application.fund_arrival_time", []),
            ("2026年哪些营销活动带来的放款客户最多？列前5个。", "营销活动带来的放款客户最多",
             "mkt_campaign_loan_suc_user_cnt", "2026年", "dim_mkt_campaign.start_date",
             "dwd_loan_application.disbursement_time",
             [{"raw_text": "哪些营销活动", "field": "dwd_mkt_coupon_grant.campaign_id"}]),
        )
        for question, raw, metric, date_text, wrong, expected, groups in cases:
            with self.subTest(metric=metric):
                checklist = self.route(
                    question, metrics=[dict(_metric(raw, metric), match="inferred")],
                    time_conditions=[{"raw_text": date_text, "time_event": wrong}], group_by=groups,
                    sort_limit={"raw_text": "列前5个", "by": "m1", "order": "desc", "limit": 5} if groups else None,
                )
                self.assertEqual((checklist["metrics"][0]["metric_id"], checklist["metrics"][0]["match"]),
                                 (metric, "inferred"))
                self.assertEqual({item["time_event"] for item in checklist["time_conditions"]}, {expected})
                if groups:
                    self.assertEqual(checklist["group_by"][0]["field"], "dwd_loan_application.campaign_id")
                benchmark = app._public_benchmark()
                item = next(item for item in benchmark["questions"] if item["question"] == question)
                sql = item["ground_truth_sql"]
                execution = self.connector.execute_readonly(sql)
                if groups:
                    self.assertEqual([dict(zip(execution["columns"], row)) for row in execution["rows"]],
                                     item["expected_value"])
                else:
                    self.assertAlmostEqual(execution["rows"][0][0], item["expected_value"], places=2)
                checked = verifier.verify_before_delivery(checklist, sql, execution, self.catalog, self.connector,
                                                          question=question, as_of=benchmark["as_of"])
                self.assertTrue(checked["passed"], checked["issues"])

    def test_attribution_respects_direction_and_safe_explicit_time_field(self):
        questions = [f"2026年6月{operator}7月为什么下降"
                     for operator in ("较", "比", "相比", "相对", "对比", "相较于", "相比于", "相对于", "较之")]
        questions.extend(f"以2026年7月为{role}，6月为什么下降" for role in ("基准", "对比期"))
        for question in questions:
            periods = attribution_loop._periods(question, {}, "2027-01-15")
            self.assertEqual(periods["target_period"]["start"], "2026-06-01")
            self.assertEqual(periods["baseline_period"]["start"], "2026-07-01")
        self.assertEqual(attribution_loop._periods("2026年6月和7月有什么变化", {}, "2027-01-15")
                         ["target_period"]["start"], "2026-07-01")
        question = "2026年6月较7月按资金到账时间统计放款金额，为什么下降？"
        caller = Mock(side_effect=[
            _intake(intent="attribution_analysis", metrics=[_metric("放款金额", "loan_suc_amt")],
                    time_conditions=[{"raw_text": period, "time_event": "dwd_loan_application.fund_arrival_time",
                                      "evidence_text": "资金到账时间"} for period in ("2026年6月", "7月")]),
            _response(calls=[_report("6月的变化量为 {{ref:change}}。")]),
        ])
        result = pipeline.run_query_v3(question, catalog=self.catalog, llm_caller=caller, eval_mode=True)
        self.assertEqual(result["verification_badge"], "已核实")
        main = result["attribution_report"]["variance_tables"][0]
        self.assertIn('"fund_arrival_time"', main["sql"])
        self.assertEqual(main["params"]["target_start"], "2026-06-01")
        related = attribution_engine.compute_dimension_variance_table(
            self.catalog, self.connector, "loan_suc_amt", None, "2026-06", "2026-07", as_of="2027-01-15",
            time_field="dwd_user_info.register_time", extra_filters={"field": "channel", "operator": "eq", "value": "app"},
        )
        self.assertIn('LEFT JOIN "dwd_user_info"', related["sql"])
        self.assertIn('"dwd_user_info"."register_time"', related["sql"])

        unreachable = "dwd_repay_schedule.original_due_date"
        question = "2026年6月按调整前应还日统计放款金额，为什么下降？"
        for intent in ("attribution_analysis", "data_query"):
            caller = Mock(return_value=_intake(
                intent=intent, metrics=[_metric("放款金额", "loan_suc_amt")],
                time_conditions=[{"raw_text": "2026年6月", "time_event": unreachable, "evidence_text": "调整前应还日"}],
            ))
            result = pipeline.run_query_v3(question, catalog=self.catalog, llm_caller=caller, eval_mode=True)
            self.assertEqual(result["status"], "clarified")
            self.assertIsNone(result["checklist"]["time_conditions"][0]["time_event"])
            self.assertNotIn(unreachable, {option["field"] for option in result["clarification"]["options"]})
            self.assertTrue(all(call.args[0] == "入口判定" for call in caller.call_args_list))
        with self.assertRaisesRegex(ValueError, unreachable):
            attribution_loop._time_field({"metrics": [_metric("放款金额", "loan_suc_amt")],
                                          "time_conditions": [{"time_event": unreachable, "time_event_explicit": True}]},
                                         self.catalog, self.catalog.get_metric("loan_suc_amt"), ["dwd_loan_application"])

    def test_each_attribution_finding_requires_bound_reference_in_conclusion_or_contribution(self):
        source = attribution_engine.compute_dimension_variance_table(
            self.catalog, self.connector, "user_reg_cnt", None, "2026-10", "2026-09", as_of="2027-01-15",
        )
        draft = json.loads(_report()["function"]["arguments"])
        for invalid in ([], [{"title": "变化 {{ref:change}}", "conclusion": "主要拖累来自某个分组。"}],
                        [{"conclusion": "变化 {{ref:missing}}"}], [{"conclusion": "处理时长增加10月 {{ref:change}}"}]):
            checked = attribution_engine.render_and_verify_attribution_report(
                {**draft, "key_findings": invalid}, {"vt_funnel": source}, [], self.catalog,
            )
            self.assertFalse(checked["ok"])
            self.assertIn("V-ATTR-2", {item["code"] for item in checked["issues"]})
        draft["key_findings"] = [{"conclusion": "观察到变化。", "contribution_summary": "变化为 {{ref:change}}。"}]
        self.assertTrue(attribution_engine.render_and_verify_attribution_report(
            draft, {"vt_funnel": source}, [], self.catalog,
        )["ok"])

    def test_attribution_report_formats_ratio_references_and_checks_calendar_dates(self):
        source = attribution_engine.compute_dimension_variance_table(
            self.catalog, self.connector, "loan_audit_suc_order_rate", None,
            "2026-02", "2026-01", as_of="2027-01-15",
        )
        source["total"]["baseline_value"] = 0.874
        draft = json.loads(_report("2026年2月28日的分析，基期为 {{ref:change}}％。",
                                  column="baseline_value")["function"]["arguments"])
        draft["key_findings"] = [{"conclusion": "该分组的指标值为 {{ref:change}}。",
                                  "citations": ["change"]}]
        draft["evidence_call_ids"] = ["vt_funnel"]

        def verify(**updates):
            return _VERIFY_ATTR({**draft, **updates}, {"vt_funnel": source}, [], self.catalog)

        for unit in ("%", "％", "百分比", "小数比例", "比例"):
            with self.subTest(unit=unit):
                source["unit"] = unit
                result = verify()
                self.assertTrue(result["ok"], result["issues"])
                self.assertTrue(result["report"]["summary"].endswith("87.4%。"))
        for text in ("2026年2月31日", "2026-02-31", "少2月", "多1月", "不足一季度"):
            with self.subTest(text=text):
                result = verify(summary_template=f"{text}，基期为 {{{{ref:change}}}}。")
                self.assertEqual({issue["code"] for issue in result["issues"]}, {"V-ATTR-2"})
        for updates in ({"evidence_call_ids": ["vt_missing"]},
                        {"key_findings": [{"conclusion": "指标值为 {{ref:change}}。", "citations": ["undefined"]}]}):
            self.assertEqual({issue["code"] for issue in verify(**updates)["issues"]}, {"V-ATTR-2"})
        self.assertTrue(verify(summary_template="政策可能导致波动，基期为 {{ref:change}}。")["ok"])
        self.assertEqual({issue["code"] for issue in verify(
            summary_template="监管政策导致波动，基期为 {{ref:change}}。")["issues"]}, {"V-ATTR-3"})

    def test_enum_case_map_complete_literal_sets(self):
        sql = "SELECT COUNT(*) FROM dwd_coll_action WHERE contact_channel = 'sms' AND {}"
        checklist = {"metrics": [{"raw_text": "触达记录数"}]}
        for predicate in ("LOWER(TRIM(action_type)) IN ('sms', '短信')",
                          "TRIM(LOWER(action_type)) IN ('sms', '短信')",
                          "action_type IN ('sms', '短信')"):
            self.assertTrue(self.verify(sql.format(predicate), checklist)["passed"], predicate)
        for predicate in ("LOWER(TRIM(action_type)) = 'sms'", "TRIM(LOWER(action_type)) IN ('SMS', '短信')",
                          "LOWER(TRIM(action_type)) = 'PHONE'",
                          "action_type IN ('sms', '短信', 'phone')",
                          "action_type = 'phone'"):
            self.assert_rule("V7", self.verify(sql.format(predicate), checklist))
        self.assertTrue(self.verify(sql.format("action_type IN ('phone', 'PHONE')"), checklist)["passed"])

    def test_exists_uses_actual_registered_filters_after_checking_keys_and_order(self):
        child = {"target_table": "dwd_loan_application", "join_hint": "credit_apply_id",
                 "raw_text": "后来成功借过钱", "temporal_relation": "after_main", "temporal_evidence": "后来"}
        time = {"time_event": "dwd_credit_application.apply_time", "start": "2026-01-01",
                "end_exclusive": "2027-01-01", "time_mode": "range"}
        sql = """SELECT SUM(c.approved_amount) FROM dwd_credit_application c
            WHERE c.apply_time >= '2026-01-01' AND c.apply_time < '2027-01-01'
              AND c.credit_status = 'approved'
              AND EXISTS (SELECT 1 FROM dwd_loan_application l WHERE l.credit_apply_id = c.credit_apply_id
              AND l.disbursement_time >= c.decision_time AND l.loan_status = 'disbursed')"""
        guessed_filters = (
            {"field": "dwd_loan_application.loan_status", "value": "success", "match": "unmapped"},
            {"field": "dwd_loan_application.decision_status", "value": "approved", "match": "inferred"},
            {"field": "dwd_loan_application.loan_status", "value": "success", "match": "alias"},
        )
        for guess in guessed_filters:
            with self.subTest(guess=guess):
                checklist = {"metrics": [_metric("获批授信金额", "credit_suc_amt")],
                             "time_conditions": [time], "exists_conditions": [
                    dict(child, filters=[dict(guess, operator="=", raw_text="成功借过钱")]),
                ]}
                self.assertTrue(self.verify(sql, checklist)["passed"])
                reviewer = Mock(return_value={"exists_conditions": [{"index": 0, "covered": True}]})
                for invalid in (sql.replace("l.credit_apply_id = c.credit_apply_id", "1 = 1"),
                                sql.replace(">= c.decision_time", "< c.decision_time"),
                                sql.replace(" AND l.loan_status = 'disbursed'", "")):
                    self.assert_rule("V4", self.verify(invalid, checklist, semantic_reviewer=reviewer))
                reviewer.assert_not_called()
        exact = dict(guessed_filters[1], match="exact", operator="=")
        checklist = {"metrics": [_metric("获批授信金额", "credit_suc_amt")],
                     "time_conditions": [time], "exists_conditions": [dict(child, filters=[exact])]}
        self.assert_rule("V4", self.verify(sql, checklist))
        checklist["exists_conditions"][0]["filters"] = [
            {"field": "dwd_loan_application.loan_status", "value": "success", "match": "unmapped",
             "raw_text": "特殊限定", "operator": "="},
        ]
        custom = sql.replace("l.loan_status = 'disbursed'", "l.loan_amount > 1000")
        self.assert_rule("V4", self.verify(custom, checklist))
        reviewer = Mock(return_value={"exists_conditions": [{"index": 0, "covered": True}]})
        self.assertTrue(self.verify(custom, checklist, semantic_reviewer=reviewer)["passed"])
        reviewer.assert_called_once()

    def test_free_aggregation_alias_is_covered_by_checklist_and_sql(self):
        item = {"raw_text": "申请金额合计", "expression_hint": "SUM(申请金额)", "metric_id": None}
        checklist = self.route("2025年8月借款申请的申请金额合计", metrics=[item], unmapped_terms=["申请金额"])
        self.assertEqual(checklist["unmapped_terms"], [])
        self.assertFalse(checklist.get("checklist_incomplete_terms"))
        checklist = {"metrics": [dict(item, expression_hint=None)], "checklist_incomplete_terms": ["申请金额"]}
        sql = "SELECT SUM(loan_amount) FROM dwd_loan_application"
        verified = self.verify(sql, checklist)
        self.assertTrue(verified["passed"])
        from presenter import present_result
        result = present_result({"checklist": checklist, "sql": sql, "status": "answered",
                                 "verification": verified}, self.catalog)
        self.assertEqual(result["verification_badge"], "已核实")
        self.assert_rule("V0", self.verify("SELECT COUNT(*) FROM dwd_loan_application", checklist))
        for projection in ("COUNT(loan_amount)", "AVG(loan_amount)",
                           "SUM(CASE WHEN loan_amount > 0 THEN 1 ELSE 0 END)",
                           "SUM(CAST(loan_amount > 0 AS INTEGER))"):
            self.assert_rule("V0", self.verify(f"SELECT {projection} FROM dwd_loan_application", checklist))
        projected = ("WITH inputs AS (SELECT CASE WHEN loan_amount > 0 THEN 1 ELSE 0 END AS flag "
                     "FROM dwd_loan_application) SELECT SUM(flag) FROM inputs")
        self.assert_rule("V0", self.verify(projected, checklist))
        valid = ("WITH inputs AS (SELECT loan_amount AS amount FROM dwd_loan_application) "
                 "SELECT SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END) FROM inputs")
        self.assertTrue(self.verify(valid, checklist)["passed"])
        average = {"metrics": [dict(item, raw_text="申请金额均值", expression_hint=None)],
                   "unmapped_terms": ["申请金额均值"]}
        self.assert_rule("V0", self.verify(sql, average))
        self.assertTrue(self.verify(sql.replace("SUM", "AVG"), average)["passed"])

    def test_v0_covers_catalog_sources_and_department_on_public_questions(self):
        public = {item["id"]: item for item in app._public_benchmark()["questions"]}
        for identifier, term in (("D22", "营销活动"), ("D34", "资金财务口径"), ("D43", "分期明细表")):
            question = public[identifier]
            selection = (_metric("催回率", "coll_recovery_amt_rate") if identifier == "D34"
                         else {"raw_text": question["question"]})
            for key in ("unmapped_terms", "checklist_incomplete_terms"):
                with self.subTest(question=identifier, key=key):
                    checklist = {"metrics": [selection], key: [term]}
                    result = self.verify(question["ground_truth_sql"], checklist, question=question["question"])
                    self.assertNotIn("V0", {item["rule_id"] for item in result["issues"]})
                    if identifier != "D34":
                        absent = self.verify("SELECT COUNT(*) FROM dwd_user_info", checklist,
                                             question=question["question"])
                        self.assert_rule("V0", absent)

    def test_omitted_channel_group_cannot_be_verified_by_count_argument(self):
        question = "2026年按渠道看放款笔数"
        checklist = self.route(question, metrics=[_metric("放款笔数", "loan_suc_order_cnt")])
        self.assertFalse(checklist["group_by"])
        self.assertIn("渠道", checklist["checklist_incomplete_terms"])
        checklist["question"] = question
        source = ("FROM dwd_loan_application WHERE disbursement_time >= '2026-01-01' "
                  "AND disbursement_time < '2027-01-01'")
        sql = f"SELECT COUNT(channel) {source}"
        result = self.verify(sql, checklist)
        self.assertIn(("V0", "note"), {(item["rule_id"], item["severity"]) for item in result["issues"]})
        self.assertEqual(result["advisory_hints"][0]["terms"], ["渠道"])
        verified = self.verify(f"SELECT channel, COUNT(*) {source} GROUP BY channel", checklist)
        self.assertNotIn("V0", {item["rule_id"] for item in verified["issues"]})

    def test_aggregate_period_join_preserves_grouping_keys_through_wrappers(self):
        sql = """WITH monthly AS (
            SELECT SUBSTR(apply_time, 1, 7) AS ym, COUNT(*) AS n FROM dwd_credit_application GROUP BY ym
        ), cur AS (SELECT ym, n FROM monthly WHERE n > 0),
           base AS (SELECT ym, n FROM monthly WHERE n > 0)
        SELECT c.ym, c.n - b.n FROM cur c JOIN base b ON b.ym = STRFTIME('%Y-%m', c.ym || '-01', '-1 year')"""
        checklist = {"metrics": [_metric("授信申请量", "credit_apply_order_cnt")]}
        self.assertTrue(self.verify(sql, checklist)["passed"])
        lossy = sql.replace("SELECT ym, n FROM monthly", "SELECT SUBSTR(ym, 1, 4) || '-01' AS ym, n FROM monthly")
        lossy = lossy.replace("b.ym = STRFTIME('%Y-%m', c.ym || '-01', '-1 year')",
                             "SUBSTR(b.ym, 6, 2) = SUBSTR(c.ym, 6, 2)")
        joined = self.connector.execute_readonly(lossy.replace("SELECT c.ym, c.n - b.n", "SELECT COUNT(*)"))["rows"][0][0]
        monthly = self.connector.execute_readonly(sql.split("), cur AS")[0] + ") SELECT COUNT(*) FROM monthly")["rows"][0][0]
        self.assertGreater(joined, monthly)
        one_complete = sql.replace("b.ym = STRFTIME('%Y-%m', c.ym || '-01', '-1 year')",
                                   "b.ym = PRINTF('%s-01', SUBSTR(c.ym, 1, 4))")
        self.assert_rule("V6", self.verify(one_complete, checklist))
        right_total = one_complete.replace("c.ym, c.n - b.n", "SUM(b.n)")
        self.assert_rule("V6", self.verify(right_total, checklist))
        for aggregate in ("COUNT(b.n)", "AVG(b.n)"):
            self.assert_rule("V6", self.verify(right_total.replace("SUM(b.n)", aggregate), checklist))
        self.assertTrue(self.verify(right_total.replace("SUM(b.n)", "SUM(c.n)"), checklist)["passed"])
        for invalid in (
            sql.replace("GROUP BY ym", "GROUP BY ym, user_id"),
            lossy,
            sql.replace("b.ym = STRFTIME('%Y-%m', c.ym || '-01', '-1 year')",
                        "SUBSTR(b.ym, 6, 2) = SUBSTR(c.ym, 6, 2)"),
            "SELECT COUNT(*) FROM dwd_credit_application c JOIN dwd_credit_application b "
            "ON c.credit_apply_id = b.credit_apply_id",
        ):
            self.assert_rule("V6", self.verify(invalid, checklist))

    def test_aggregate_join_uses_local_grouping_expression_not_only_physical_lineage(self):
        sql = """WITH periods AS (
            SELECT SUBSTR(apply_time, 1, 7) AS ym, SUBSTR(apply_time, 1, 4) || '-01' AS year_key
            FROM dwd_credit_application
        ), monthly AS (
            SELECT ym, SUBSTR(year_key, 6, 2) AS k, COUNT(*) AS n
            FROM periods GROUP BY SUBSTR(ym, 6, 2)
        )
        SELECT a.ym, a.n, b.n FROM monthly a JOIN monthly b ON a.k = b.k"""
        self.assert_rule("V6", self.verify(sql, {"metrics": [_metric("授信申请量", "credit_apply_order_cnt")]}))

    def test_current_only_attribution_counts_and_cohort_ratio(self):
        metrics = attribution_engine._metric_index(self.catalog)
        variant = "loan_apply_order_cnt"
        card = {**metrics[variant], "as_of_mode": "current_only", "default_time_field": None}
        ratio = "loan_suc_order_rate"
        with patch.object(attribution_engine, "_metric_index", return_value={**metrics, variant: card}):
            for identifier in (variant, ratio):
                table = attribution_engine.compute_dimension_variance_table(
                    self.catalog, self.connector, identifier, None, "2026-10", "2026-09", as_of="2027-01-15",
                )
                comparator = self.connector.execute_readonly(
                    "SELECT " + ("COUNT(*)" if identifier == variant else
                                 "AVG(CASE WHEN loan_status = 'disbursed' THEN 1.0 ELSE 0.0 END)")
                    + " FROM dwd_loan_application WHERE apply_time >= '2026-10-01' AND apply_time < '2026-11-01'",
                )
                self.assertAlmostEqual(table["total"]["target_value"], comparator["rows"][0][0])
        with patch.object(attribution_engine, "_metric_index", return_value={
            **metrics, variant: {**card, "compose_mode": "custom_sql", "custom_sql": "SELECT COUNT(*) FROM dwd_loan_application WHERE apply_time <= :as_of"},
        }):
            for identifier in (variant, ratio):
                with self.assertRaisesRegex(ValueError, "历史期间|历史口径"):
                    attribution_engine.compute_dimension_variance_table(
                        self.catalog, self.connector, identifier, None, "2026-10", "2026-09", as_of="2027-01-15",
                    )

    def test_attribution_uses_core_phenomenon_funnel_and_one_closeout_notice(self):
        question = "2026年10月的放款为何下滑？看看借款申请量和借款用户放款通过率。"
        hypotheses = [
            {"id": "m1", "raw_text": "放款", "metric_id": None, "match": "unmapped"},
            {"id": "m2", "raw_text": "申请规模", "metric_id": "loan_apply_order_cnt", "match": "inferred"},
            {"id": "m3", "raw_text": "借款用户放款通过率", "metric_id": "loan_suc_user_rate", "match": "inferred"},
        ]
        prompts = []

        def caller(stage, _question, messages, **kwargs):
            if stage == "入口判定":
                return _intake(intent="attribution_analysis", metrics=hypotheses)
            prompts.append(messages)
            if len(prompts) < 3:
                return _response(calls=[_call("compute_variance_table", {
                    "metric_id": "loan_suc_order_cnt", "dimension_field": "dwd_loan_application.channel",
                }, identifier=f"drill_{len(prompts)}")])
            return _response(calls=[_report()])

        with patch.object(flow, "ATTRIBUTION_MAX_ROUNDS", 3):
            result = pipeline.run_query_v3(question, catalog=self.catalog, llm_caller=caller, eval_mode=True)
        self.assertEqual(result["status"], "answered", result.get("unverified_reason"))
        report = result["attribution_report"]
        self.assertEqual(report["target_metric_id"], "loan_suc_order_cnt")
        totals = {item["metric_id"] for item in report["variance_tables"] if not item["dimension_field"]}
        self.assertTrue({"loan_apply_order_cnt", "loan_suc_user_rate"} <= totals)
        prompt = json.loads(prompts[0][1]["content"])
        self.assertLessEqual(len(prompt["decomposition_tree"]["funnel_candidates"]), 8)
        self.assertTrue(all(set(item) == {"field", "label", "hop"} for item in prompt["candidate_dimensions"]))
        self.assertTrue(all(len(item["rows"]) <= 6 for item in prompt["变化表"]))
        self.assertLess(len(prompts[0][1]["content"]), 5500)
        reminder = "剩余轮次或预算即将耗尽"
        self.assertFalse(any(reminder in item["content"] for item in prompts[0]))
        for messages in prompts[1:]:
            self.assertEqual(sum(reminder in item["content"] for item in messages), 1)


class GovernanceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.catalog = _copy_catalog(self.directory)
        self.editor = CatalogEditor(self.catalog)
        self.store = CatalogStore(self.catalog, self.editor.connector)
        self.runs = self.directory / "runs"
        self.runs.mkdir()
        self.original = {name: (self.catalog / name).read_bytes() for name in _FILES}
        self.initial = self.editor.get_governance_snapshot("all")
        self.table = next(iter(self.initial["entities"]["tables"]))
        self.column, self.other = list(self.initial["entities"]["tables"][self.table]["fields"])[:2]
        self.server = self._server()
        self.addCleanup(self.server.server_close)

    def _server(self):
        # 套接字对覆盖 HTTP 请求解析、状态码和响应体，在沙箱中无需监听 TCP。
        with patch.object(app.ThreadingHTTPServer, "server_bind"), patch.object(app.ThreadingHTTPServer, "server_activate"):
            return app.create_server(port=8765, editor=self.editor, runs_dir=self.runs)

    def api(self, operation, payload=None, *, method=None, status=200, binary=False):
        import socket
        from http.client import HTTPResponse

        client, server = socket.socketpair()
        self.server.process_request(server, ("127.0.0.1", 0))
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        method = method or ("GET" if payload is None else "POST")
        request = (f"{method} /api/v3/{operation} HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
                   f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode()
        with client:
            client.settimeout(25)
            client.sendall(request + body)
            with HTTPResponse(client) as response:
                response.begin()
                content = response.read()
                self.assertEqual(response.status, status, content[:400])
                if binary:
                    self.assertIn("spreadsheetml", response.headers["Content-Type"])
                    return content
                return json.loads(content)

    def metadata(self, operation, *args, **kwargs):
        return self.api(f"metadata/{operation}", *args, **kwargs)

    def rollback(self):
        head = self.metadata("revisions")[0]
        result = self.metadata("revisions/rollback", {"revision_id": self.initial["revision_id"]})
        self.assertEqual(result["revision"], head["revision"] + 1)
        self.assertTrue(self.store.reload_if_changed())
        for name, content in self.original.items():
            self.assertEqual((self.catalog / name).read_bytes(), content, name)

    def test_all_fourteen_classes_save_reload_and_rollback(self):
        table, column = self.table, self.column
        field = {"table": table, "column": column}
        key = f"{table}.{column}"
        data = self.initial
        self.store.reload_if_changed()
        self.assertEqual(self.metadata("snapshot")["scope"], "all")
        self.assertEqual(len(self.metadata("snapshot?scope=phase1")["tables"]), 7)
        self.assertEqual(len(self.metadata("snapshot")["tables"]), 20)
        security = deepcopy(data["security_rules"])
        security["rules"][0]["answer_text"] = "治理验证拒答话术"
        example = deepcopy(data["intent_examples"]["examples"])
        example["attribution_analysis"].append("治理波动示例")
        domains = deepcopy(data["domains_and_period"])
        domains["domains"].append({"id": "governance_validation", "name": "治理验证域"})
        domains.update(default_as_of="2027-01-14", confirmed_period_change=True)
        existing_sections = deepcopy(data["handbook_sections"])
        existing_sections.append({"doc_id": "DOC-T.1", "title": "治理验证章", "content": "治理验证正文"})
        glossary = [*data["synonyms"], ["治理专用术语", "验证专用同义词"]]
        operations = [
            ("fields/update", {**field, "patch": {"business_name": "治理验证字段"}, "mark_reviewed": True},
             lambda: self.store.get_field(table, column)["business_name"] == "治理验证字段"),
            ("enums/upsert", {**field, "enum_map": {"TST": {"label": "治理验证取值"}}},
             lambda: self.store.get_enum_and_cleaning(table, column)["enums"]["TST"]["label"] == "治理验证取值"),
            ("cleaning/upsert", {"rule": {"rule_id": "governance_clean", "mode": "lower_trim", "table": table, "field": column}},
             lambda: any(row["rule_id"] == "governance_clean" for row in self.store._data["values"]["cleaning_rules"])),
            ("metrics/upsert", {"metric_payload": {"metric_id": "governance_count", "name": "治理测试计数",
                                                  "source_table": table, "primary_tables": [table],
                                                  "aggregation": "COUNT", "measure_expr": "*"}},
             lambda: self.store.get_metric("governance_count")["name"] == "治理测试计数"),
            ("relations/upsert", {"relation_payload": {"relation_id": "governance_relation", "source": "custom",
                                                        "from_table": table, "to_table": table, "cardinality": "1:1",
                                                        "join_columns": [{"from_column": column, "to_column": self.other}],
                                                        "label": "治理测试关联"}},
             lambda: any(row["relation_id"] == "governance_relation" for row in self.store._data["relations"]["relations"])),
            (f"tables/{table}", {"patch": {"name": "治理验证表", "description": "治理测试表说明",
                                           "notes": ["治理验证备注"], "usage_scope": "explicit_only",
                                           "source_aliases": ["治理测试来源"], "search_aliases": ["治理测试检索"],
                                           "field_relationships": [{"fields": [column], "description": "验证说明"}]}},
             lambda: self.store.get_table(table)["name"] == "治理验证表" and
             self.metadata(f"tables/{table}")["notes"] == ["治理验证备注"]),
            ("quality-rules", {"system_rules": {"physical_schema_drift": False, "primary_key_uniqueness": False,
                                               "foreign_key_integrity": False},
                               "custom_rules": [{"rule_id": "check_sample", "name": "治理体检",
                                                 "sql": "SELECT 1 AS anomaly", "severity": "warning", "description": "体检验证"}]},
             lambda: self.metadata("quality-rules/run", {})["results"][0]["anomaly_count"] == 1),
            ("handbook", {"sections": existing_sections},
             lambda: self.store.search_policy_docs("治理验证章")[0]["doc_id"] == "DOC-T.1"),
            ("synonyms", {"synonym_groups": glossary},
             lambda: self.store._data["policies"]["synonym_groups"][-1] == glossary[-1]),
            ("security-rules", security,
             lambda: self.store._data["policies"]["guardrail_rules"]["security_rules"][0]["answer_text"]
             == "治理验证拒答话术"),
            ("intent-examples", {"examples": example},
             lambda: "治理波动示例" in json.loads(intake_router._intake_messages(
                 "治理波动示例", "2027-01-15", self.store, "all", {},
             )[1]["content"])["意图例句"]["attribution_analysis"]),
            ("attribution-guidance", {"attribution_guidance": ["按已登记口径核对变化。"]},
             lambda: self.store._data["policies"]["attribution_guidance"] == ["按已登记口径核对变化。"]),
            ("domains-and-period", domains,
             lambda: self.store._data["policies"]["default_as_of"] == "2027-01-14"
             and self.store._data["policies"]["domains"][-1]["id"] == "governance_validation"),
        ]
        for route, payload, active in operations:
            with self.subTest(route=route):
                method = "PUT" if route in app.STRATEGIES or route.startswith("tables/") else "POST"
                before = self.metadata("revisions")[0]["revision"]
                self.assertEqual(self.metadata(route, payload, method=method)["revision"], before + 1)
                self.assertTrue(self.store.reload_if_changed())
                self.assertTrue(active(), key)
                self.rollback()
        self._excel_cycle()

    def _excel_cycle(self):
        exported = self.metadata("export.xlsx?scope=all", binary=True)
        book = load_workbook(BytesIO(exported))
        self.assertEqual(book.sheetnames, ["字段目录", "字段取值", "同义词组"])
        sheet = book["字段目录"]
        fields = [(row[0].value, row[1].value, row[3]) for row in sheet.iter_rows(min_row=2)
                  if row[0].value == self.table and row[1].value in {self.column, self.other}]
        for index, (_, _, cell) in enumerate(fields):
            cell.value = json.dumps([f"治理批量字段名{index}"], ensure_ascii=False)
        book["同义词组"].append([book["同义词组"].max_row, '["治理导入词", "治理导入别名"]'])
        sheet.append(["不存在的数据表", "不存在字段", "错误行", "[]", "active", None, "{}"])
        def payload():
            memory = BytesIO()
            book.save(memory)
            return {"filename": "目录.xlsx", "content_base64": base64.b64encode(memory.getvalue()).decode()}
        before = self.metadata("revisions")[0]["revision"]
        upload = payload()
        preview = self.metadata("import/preview", upload)
        self.assertFalse(preview["can_apply"])
        self.assertEqual(preview["counts"]["errors"], 1)
        self.assertEqual(preview["errors"][0]["row"], sheet.max_row)
        def confirmation(upload, preview):
            return {**upload, "expected_revision": preview["expected_revision"],
                    "workbook_sha256": preview["workbook_sha256"]}

        self.metadata("import/apply", confirmation(upload, preview), status=400)
        self.assertEqual(self.metadata("revisions")[0]["revision"], before)
        sheet.delete_rows(sheet.max_row)
        upload = payload()
        clean = self.metadata("import/preview", upload)
        self.assertTrue(clean["can_apply"], clean["errors"])
        self.assertEqual((clean["counts"]["modified"], clean["counts"]["added"]), (2, 1))
        for missing in (None, "", " ", 123):
            rejected = self.metadata("import/apply", {**confirmation(upload, clean), "expected_revision": missing},
                                     status=400)
            self.assertIn("缺少预览目录版本号", rejected["error"])
        self.metadata("import/apply", {**confirmation(upload, clean), "workbook_sha256": "0" * 64}, status=400)
        self.assertEqual(self.metadata("revisions")[0]["revision"], before)
        self.editor.update_field(self.table, self.column, {"description": "预览后的并发修改"})
        stale = self.metadata("import/apply", confirmation(upload, clean), status=400)
        self.assertIn("目录在预览后已发生变更", stale["error"])
        self.assertEqual(self.metadata("revisions")[0]["revision"], before + 1)
        clean = self.metadata("import/preview", upload)
        applied = self.metadata("import/apply", confirmation(upload, clean))
        self.assertEqual(applied["revision"], before + 2)
        self.assertTrue(self.store.reload_if_changed())
        for index, (table, column, _) in enumerate(fields):
            self.assertEqual(self.store.get_field(table, column)["short_aliases"], [f"治理批量字段名{index}"])
        self.assertEqual(self.store._data["policies"]["synonym_groups"][-1], ["治理导入词", "治理导入别名"])
        self.rollback()
        book.close()

    def test_invalid_updates_preserve_catalog_and_protect_hard_rules(self):
        snapshot = self.metadata("security-rules")
        self.assertEqual(len(snapshot["core_sensitive_columns"]), 5)
        self.assertTrue(all(row["locked"] for row in snapshot["core_sensitive_columns"]))
        for attack in (
            {**snapshot, "core_sensitive_columns": snapshot["core_sensitive_columns"][1:]},
            {**snapshot, "rules": [rule for rule in snapshot["rules"] if rule["id"] != "sensitive_column"]},
            {**snapshot, "rules": [{**rule, "hard_patterns": []} if rule["id"] == "write_operation" else rule
                                  for rule in snapshot["rules"]]},
            {**snapshot, "rules": [{**rule, "enabled": False} if rule["id"] == "write_operation" else rule
                                  for rule in snapshot["rules"]]},
        ):
            self.metadata("security-rules", attack, status=400)
        self.metadata("quality-rules", {"custom_rules": [{"rule_id": "unsafe", "name": "写入规则", "sql": "DROP TABLE x",
                                                         "severity": "warning", "description": "应拒绝"}]}, status=400)
        self.metadata("attribution-guidance", {"guidance": [f"查询 {next(iter(core_sensitive_columns()))}"]}, status=400)
        self.metadata("domains-and-period", {"default_as_of": "2027-02-01"}, status=400)
        used_domain = self.initial["entities"]["tables"][self.table]["domain_id"]
        impact = self.metadata("impact", {"target_type": "domain", "target_id": used_domain})
        self.assertTrue(any(row["table"] == self.table for row in impact["tables"]))
        domains = [row for row in self.initial["domains_and_period"]["domains"] if row["id"] != used_domain]
        self.assertIn(self.table, self.metadata("domains-and-period", {"domains": domains}, status=400)["error"])
        self.assertEqual(self.metadata("revisions")[0]["revision"], self.initial["revision"])
        for name, content in self.original.items():
            self.assertEqual((self.catalog / name).read_bytes(), content)

    def test_quick_regression_progress_baseline_cancel_and_no_disk_writes(self):
        benchmark = app._public_benchmark()
        from quick_regression import sample_questions
        sample = sample_questions(benchmark["questions"])
        self.assertEqual(len(sample), 12)
        self.assertEqual({row["category"] for row in sample}, {row["category"] for row in benchmark["questions"]})
        baseline = self.runs / "phase1_dev_report.json"
        baseline.write_text(json.dumps({"benchmark_path": app.PUBLIC_SOURCE, "records": [
            {"question_id": str(item["id"]), "numeric_passed": True} for item in sample[:9]
        ]}))
        original = {path.name: path.read_bytes() for path in self.runs.iterdir()}
        started, release = Event(), Event()
        def runner(question, **kwargs):
            self.assertTrue(kwargs["eval_mode"])
            started.set()
            release.wait(5)
            return {"status": "error"}
        with patch.object(pipeline, "run_query_v3", side_effect=runner):
            job = self.metadata("quick-regression/start", {"mode": "sample12", "scope": "all", "concurrency": 4})
            self.assertEqual(job["total_attempts"], 12)
            self.assertTrue(started.wait(5))
            self.assertEqual(self.metadata("quick-regression/status")["completed_attempts"], 0)
            release.set()
            deadline = monotonic() + 10
            while (current := self.metadata("quick-regression/status"))["status"] == "running" and monotonic() < deadline:
                sleep(0.02)
            self.assertEqual(current["status"], "finished", current)
            self.assertEqual(current["completed_attempts"], 12)
            self.assertEqual(current["summary"]["baseline_accuracy"], 1)
            self.assertEqual(current["summary"]["matched_count"], 9)
            self.assertEqual(current["summary"]["matched_current_accuracy"], 0)
            self.assertEqual(current["summary"]["current_accuracy"], 0)
            self.assertEqual(current["summary"]["delta_pp"], -100)
            self.assertEqual(current["summary"]["baseline_report_id"], baseline.name)
            self.assertEqual(len(current["summary"]["changed_questions"]), 9)
            release.clear()
            started.clear()
            full = self.metadata("quick-regression/start", {"mode": "full48", "scope": "all", "concurrency": 1})
            self.assertEqual(full["total_attempts"], 48)
            self.assertTrue(started.wait(5))
            try:
                canceled = self.metadata("quick-regression/cancel", {"job_id": full["job_id"]})
                self.assertEqual(canceled["status"], "cancelled")
                self.assertEqual(canceled["completed_attempts"], 0)
            finally:
                release.set()
        self.assertEqual(original, {path.name: path.read_bytes() for path in self.runs.iterdir()})
