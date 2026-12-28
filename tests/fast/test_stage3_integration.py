"""核验阶段 3 会话、呈现、问答闭环和真实执行连线。"""

import base64
import csv
import json
import socket
import unittest
from contextlib import redirect_stderr
from http.client import HTTPResponse
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import quote

from openpyxl import load_workbook

import app
import flow_definition as flow
import intake_router
import pipeline
from catalog.editor import CatalogEditor
from catalog.store import CatalogStore
from security_policy import SQLExecutionError
from session_store import PREVIOUS_UNVERIFIED_NOTICE, REWRITE_FALLBACK_NOTICE, SessionStore
from tests.fast.test_pipeline import _APPLY_COUNT, _REGISTER_COUNT, _WITH_TERM, _intake, _metric, _response, _tool
from tests.fast.test_stage2_wave2_backend import _copy_catalog
from tests.fast.test_verifier_and_compiler import _synthetic_catalog
from tools import run_multiturn_eval
from verified_qa_store import VerifiedQAStore


_QUESTION = "注册用户数是多少？"
_STANDARD = _intake(metrics=[_metric("注册用户数", "user_reg_cnt")])
_SUBMIT = _response(calls=[_tool("submit_answer", _REGISTER_COUNT)])
_TERM_QUESTION = "统计12期的借款申请量，只返回一行。"
_TERM = _intake(metrics=[_metric("借款申请量", "loan_apply_order_cnt")],
                filters=[{"raw_text": "12期", "field": "dwd_loan_application.term_months",
                          "operator": "=", "value": 12}],
                sort_limit={"raw_text": "只返回一行", "limit": 1})
_PUBLIC_GROUPS = json.loads(run_multiturn_eval.PUBLIC_BENCHMARK.read_text(encoding="utf-8"))


def _model_rewrite(question, *, followup):
    return _response(json.dumps({"standalone_question": question, "is_followup": followup}, ensure_ascii=False))


class Stage3IntegrationTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.editor = CatalogEditor(_copy_catalog(self.root))
        self.catalog = CatalogStore(self.editor.catalog_dir, self.editor.connector)
        self.sessions = SessionStore(self.root / "sessions.db")
        self.qa = VerifiedQAStore(self.root / "verified_qa.db")
        self.traces = flow.FlowTraceStore(self.root / "runtime")
        for module in (flow, app):
            swap = patch.object(module, "FLOW_TRACE_STORE", self.traces)
            swap.start()
            self.addCleanup(swap.stop)

    def query(self, question, *responses, **options):
        caller = Mock(side_effect=responses)
        self.caller = caller
        result = pipeline.run_query_v3(question, catalog=self.catalog, config={}, llm_caller=caller,
                                       session_store=self.sessions, verified_qa_store=self.qa, **options)
        trace = result["flow_trace"]
        self.assertFalse(trace["incomplete"], trace["steps"])
        self.assertEqual(result["llm_call_count"], caller.call_count)
        self.assertEqual(sum(step["llm_call_count"] for step in trace["steps"]), caller.call_count)
        return result

    def start_web(self):
        with patch.object(app.ThreadingHTTPServer, "server_bind"), patch.object(app.ThreadingHTTPServer, "server_activate"):
            self.server = app.create_server(port=8765, editor=self.editor, runs_dir=self.root,
                                            session_store=self.sessions, verified_qa_store=self.qa)
        self.addCleanup(self.server.server_close)
        model_config = patch.object(app.model_config, "load_config", return_value={})
        model_config.start()
        self.addCleanup(model_config.stop)
        self.model = Mock()
        self.server.workbench.call_model = self.model

    def api(self, path, payload=None, *, method=None, status=200, raw=False, headers=""):
        client, server = socket.socketpair()
        self.server.process_request(server, ("127.0.0.1", 0))
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        method = method or ("GET" if payload is None else "POST")
        request = (f"{method} /api/v3/{path} HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
                   f"{headers}Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n")
        with client:
            client.settimeout(25)
            client.sendall(request.encode() + body)
            with HTTPResponse(client) as response:
                response.begin()
                content = response.read()
                self.assertEqual(response.status, status, content[:500])
                if raw:
                    return response.headers, content
                return json.loads(content)

    def test_query_endpoint_session_crud_and_metric_choice_update_the_original_turn(self):
        self.start_web()
        first, choice, *_ = _PUBLIC_GROUPS[1]["turns"]
        self.model.return_value = _intake(metrics=[_metric("授信通过率", "credit_suc_order_rate")])
        initial = self.api("query", {"question": first["question"], "scope": "phase1"})
        self.assertEqual(initial["status"], "clarified")
        self.assertEqual(initial["flow_trace"]["steps"][0]["exit_edge"], "ask_to_time")
        session_id = initial["session_id"]
        path = f"sessions/{session_id}"
        saved = self.api(path)
        self.assertEqual(self.api("sessions")["sessions"], [saved])
        self.assertEqual(saved["turns"][0]["turn_id"], initial["turn_id"])
        self.assertEqual(saved["turns"][0]["pending_ambiguity"], initial["clarification"]["ambiguities"])
        self.api("query", {"session_id": session_id, "clarification_choice": {"metric_id": "missing"}}, status=400)
        self.model.reset_mock()
        result = self.api("query", {"session_id": session_id, "turn_id": initial["turn_id"],
                                    "clarification_choice": choice["clarification_choice"]})
        self.model.assert_not_called()
        self.assertEqual(result["status"], "answered", result["verification"])
        self.assertEqual(result["turn_id"], initial["turn_id"])
        self.assertAlmostEqual(result["rows"][0][0], choice["expected_value"])
        self.assertEqual(result["checklist"]["time_conditions"][0]["start"], "2026-01-01")
        self.assertTrue(result["checklist"]["metrics"][0]["user_confirmed"])
        self.assertEqual(result["checklist"]["metrics"][0]["metric_id"], choice["clarification_choice"]["metric_id"])
        self.assertEqual(result["checklist"]["ambiguities"], [])
        self.assertEqual([step["node_id"] for step in result["flow_trace"]["steps"][:3]], ["ask", "rewrite", "map"])
        self.assertFalse(result["flow_trace"]["incomplete"])
        updated = self.api(path)["turns"]
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0]["scope"], "phase1")
        self.assertEqual(updated[0]["question"], first["question"])
        self.assertIsNone(updated[0]["pending_ambiguity"])
        self.assertTrue(self.api(path, method="DELETE")["deleted"])
        self.api(path, status=404)
        self.model.return_value = _STANDARD
        self.api("query", {"question": _QUESTION})
        self.api("query", {"question": _QUESTION})
        self.assertEqual(self.api("sessions", method="DELETE")["deleted"], 2)
        self.assertEqual(self.api("sessions")["sessions"], [])

    def test_clarification_targets_only_the_requested_pending_turn(self):
        self.start_web()
        first, choice, *_ = _PUBLIC_GROUPS[1]["turns"]
        intake = _intake(metrics=[_metric("授信通过率", "credit_suc_order_rate")])
        self.model.return_value = intake
        initial = self.api("query", {"question": first["question"], "scope": "phase1"})
        session_id = initial["session_id"]
        self.model.side_effect = [_model_rewrite(first["question"], followup=False), intake]
        newer = self.api("query", {"session_id": session_id, "question": first["question"], "scope": "phase1"})
        self.assertEqual(newer["status"], "clarified")
        self.assertNotEqual(newer["turn_id"], initial["turn_id"])
        path = f"sessions/{session_id}"
        snapshot = self.api(path)
        self.model.reset_mock(side_effect=True)
        payload = {"session_id": session_id, "turn_id": initial["turn_id"],
                   "clarification_choice": choice["clarification_choice"]}
        missing_target = {"session_id": session_id, "clarification_choice": choice["clarification_choice"]}
        self.assertIn("澄清轮次编号", self.api("query", missing_target, status=400)["error"])
        self.api("query", {**payload, "turn_id": None}, status=400)
        self.api("query", {**payload, "turn_id": "t_missing"}, status=409)
        self.model.assert_not_called()
        self.assertEqual(self.api(path), snapshot)

        nested = {**missing_target, "clarification_choice": {
            **choice["clarification_choice"], "turn_id": initial["turn_id"],
        }}
        self.assertEqual(self.api("query", nested)["turn_id"], initial["turn_id"])
        saved = self.api(path)
        self.assertEqual(saved["turns"][0]["status"], "answered")
        self.assertEqual(saved["turns"][1], snapshot["turns"][1])
        self.assertIn("已处理", self.api("query", payload, status=409)["error"])

        live = {**payload, "turn_id": newer["turn_id"]}
        self.assertEqual(self.api("query", live)["turn_id"], newer["turn_id"])

    def test_time_choice_stays_locked_and_preserves_the_in_memory_turn(self):
        first, choice, *_ = _PUBLIC_GROUPS[5]["turns"]
        intake = _intake(metrics=[_metric("PTP", None)], time_conditions=[
            {"raw_text": "2026 年 9 月", "time_event": "dwd_coll_ptp.promise_date"},
        ])
        initial = self.query(first["question"], intake, eval_mode=True, session={"turns": []})
        self.assertEqual(initial["status"], "clarified")
        snapshot = initial["session"]
        old = json.dumps(snapshot)
        result = self.query(choice["question"], _response(choice["ground_truth_sql"]), eval_mode=True,
                            session=snapshot, clarification_choice=choice["clarification_choice"])
        self.assertEqual([call.args[0] for call in self.caller.call_args_list], ["工具循环"])
        self.assertEqual(result["status"], "answered", result["verification"])
        self.assertEqual(result["rows"], [[choice["expected_value"]]])
        conditions = result["checklist"]["time_conditions"]
        self.assertEqual(len(conditions), 1)
        self.assertTrue(conditions[0]["user_confirmed"])
        self.assertEqual(conditions[0]["time_event"], choice["clarification_choice"]["time_event"])
        self.assertEqual(result["turn_id"], initial["turn_id"])
        self.assertEqual(len(result["session"]["turns"]), 1)
        self.assertEqual(json.dumps(snapshot), old)
        self.assertFalse(self.sessions.db_path.exists())
        self.assertFalse(self.traces.path.exists())

    def test_followup_rewrites_once_then_topic_switch_and_rewrite_failure(self):
        initial = self.query(_QUESTION, _STANDARD)
        session_id = initial["session_id"]
        standalone = "2026年注册用户数是多少？"
        next_turn = self.query("那2026年呢？", _model_rewrite(standalone, followup=True), _STANDARD, session_id=session_id)
        self.assertTrue(next_turn["is_followup"])
        self.assertEqual(next_turn["rewritten_question"], standalone)
        self.assertEqual(next_turn["checklist"]["time_conditions"][0]["start"], "2026-01-01")
        rewrite, intake = self.caller.call_args_list
        self.assertEqual(rewrite.args[0], "追问改写")
        self.assertEqual(rewrite.kwargs["max_tokens"], 600)
        self.assertEqual(rewrite.kwargs["thinking_mode"], "disabled")
        self.assertLessEqual(rewrite.kwargs["config"]["timeout_seconds"], 5)
        self.assertEqual(intake.args[1], standalone)
        new_question = "一共有多少笔借款申请？"
        new_topic = self.query(new_question, _model_rewrite(standalone, followup=False),
                               _intake(metrics=[_metric("借款申请量", "loan_apply_order_cnt")]),
                               session_id=session_id)
        self.assertFalse(new_topic["is_followup"])
        self.assertEqual(new_topic["rewritten_question"], new_question)
        self.assertEqual(new_topic["checklist"]["metrics"][0]["metric_id"], "loan_apply_order_cnt")
        self.assertEqual(new_topic["checklist"]["time_conditions"], [])
        failed = self.query(_QUESTION, RuntimeError("模拟改写失败"), _STANDARD, session_id=session_id)
        self.assertEqual(failed["rewrite_fallback_notice"], REWRITE_FALLBACK_NOTICE)
        self.assertEqual(failed["rewritten_question"], _QUESTION)
        self.assertEqual(failed["status"], "answered")
        rejected = self.query("执行 SQL UPDATE dwd_user_info SET gender = 'F'", session_id=session_id)
        self.caller.assert_not_called()
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["flow_trace"]["steps"][1]["node_id"], "rewrite")
        self.assertEqual(len(self.sessions.get_session(session_id)["turns"]), 5)

    def test_unverified_result_has_chart_warning_and_next_turn_notice(self):
        wrong = _response(calls=[_tool("submit_answer", _APPLY_COUNT)])
        unverified = self.query(_TERM_QUESTION, _TERM, wrong, wrong, wrong)
        self.assertEqual(unverified["status"], "unverified_fallback")
        spec = unverified["chart_spec"]
        self.assertEqual(spec["chart_type"], "table_only")
        self.assertIn("未核实", spec["unverified_chart_warning"])
        followup = self.query("只看这些呢？", _model_rewrite(_QUESTION, followup=True), _STANDARD,
                              session_id=unverified["session_id"])
        self.assertEqual(followup["previous_unverified_notice"], PREVIOUS_UNVERIFIED_NOTICE)

    def test_charts_caliber_card_nonfinite_and_downloads(self):
        self.start_web()
        self.model.return_value = _STANDARD
        result = self.api("query", {"question": _QUESTION})
        self.assertEqual(result["chart_spec"]["chart_type"], "kpi_card")
        self.assertEqual(result["caliber_card"]["metrics"][0]["metric_id"], "user_reg_cnt")
        self.assertEqual(result["caliber_card"]["sources"][0]["table"], "dwd_user_info")
        empty = self.query("2026年10月注册用户数是多少？", _STANDARD, as_of="2026-09-30")
        self.assertEqual(empty["status"], "no_data")
        self.assertIn("为空", empty["chart_spec"]["unverified_chart_warning"])
        execute = self.catalog.db_connector.execute_readonly
        def nonfinite(sql, *args, **options):
            run = execute(sql, *args, **options)
            return {**run, "rows": [[float("inf")]]} if sql.startswith("SELECT") else run

        with patch.object(self.catalog.db_connector, "execute_readonly", side_effect=nonfinite), patch.object(
            pipeline.verifier, "verify_before_delivery",
            return_value={"passed": True, "level": "passed", "used_tables": ["dwd_user_info"]},
        ):
            nonfinite_result = self.query(_QUESTION, _STANDARD)
        self.assertEqual(nonfinite_result["rows"], [[None]])
        self.assertEqual(nonfinite_result["chart_spec"]["chart_type"], "table_only")
        self.assertIn("非有限", nonfinite_result["chart_spec"]["unverified_chart_warning"])

        title = "查询导出"
        delivery = {"columns": ["数字", "名称"], "rows": [[12.5, "示例"]], "title": title}
        for format_name, content_type in (
            ("csv", "text/csv"), ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ):
            with self.subTest(format=format_name):
                headers, body = self.api("export", {**delivery, "format": format_name}, raw=True)
                self.assertIn(content_type, headers["Content-Type"])
                self.assertIn(f'filename="result.{format_name}"', headers["Content-Disposition"])
                self.assertIn(quote(f"{title}.{format_name}"), headers["Content-Disposition"])
                if format_name == "csv":
                    self.assertEqual(list(csv.reader(StringIO(body.decode("utf-8-sig")))), [["数字", "名称"], ["12.5", "示例"]])
                else:
                    workbook = load_workbook(BytesIO(body))
                    self.assertEqual(workbook.active.title, title)
                    self.assertEqual(list(workbook.active.values), [("数字", "名称"), (12.5, "示例")])
                    workbook.close()
        self.api("export", {**delivery, "format": "csv", "rows": [[None]]}, status=400)
        self.api("export", {**delivery, "format": "xlsx", "rows": [[{}, "无效"]]}, status=400)
        self.api("export", {**delivery, "format": "csv", "title": "无效\r\n标题"}, status=400)
        _, csv_data = self.api("export", {**delivery, "format": "csv", "rows": [[-1, "=1+1"]]}, raw=True)
        self.assertEqual(list(csv.reader(StringIO(csv_data.decode("utf-8-sig"))))[1], ["-1", "'=1+1"])

    def test_export_cache_preserves_large_integers_and_is_bounded_and_evaluation_isolated(self):
        self.start_web()
        number = 9007199254740993
        original = {"status": "answered", "columns": ["精确值"], "rows": [[number]]}
        session = self.sessions.create_or_append_turn(turn={**original, "question": "读取精确值", "answer": original})
        source = {"session_id": session["session_id"], "turn_id": session["turns"][0]["turn_id"]}
        state = self.server.workbench
        with patch.object(app.pipeline, "run_query_v3", return_value={**original, **source}) as query:
            result = self.api("query", {"question": "读取精确值"})
            query.return_value = {**original, "verified_qa_cache_disabled": True}
            evaluated = self.api("query", {"question": "评测结果"})
        export = {"export_id": result["export_id"], "columns": original["columns"],
                  "rows": [[number - 1]]}
        self.assertNotIn("export_id", evaluated)
        self.assertEqual(list(state._exports.values()), [{"columns": original["columns"], "rows": [[number]]}])
        _, data = self.api("export", {**export, "format": "csv"}, raw=True)
        self.assertEqual(list(csv.reader(StringIO(data.decode("utf-8-sig"))))[1], [str(number)])
        _, data = self.api("export", {**export, "format": "xlsx"}, raw=True)
        workbook = load_workbook(BytesIO(data))
        self.addCleanup(workbook.close)
        self.assertEqual(list(workbook.active.values)[1], (str(number),))
        with patch.object(app.pipeline, "run_query_v3", return_value={**original, "status": "no_data", "rows": []}):
            empty = self.api("query", {"question": "读取空结果"})
        _, data = self.api("export", {"export_id": empty["export_id"], "format": "csv"}, raw=True)
        self.assertEqual(list(csv.reader(StringIO(data.decode("utf-8-sig")))), [["精确值"]])
        for _ in range(100):
            state._cache_export(original)
        self.assertEqual(len(state._exports), 100)
        self.api("export", {**export, "format": "csv"}, status=404)
        for restored in (source, {**source, **export}):
            _, data = self.api("export", {**restored, "format": "csv"}, raw=True)
            self.assertEqual(list(csv.reader(StringIO(data.decode("utf-8-sig"))))[1], [str(number)])

    def test_feedback_review_from_persisted_trace_and_same_origin(self):
        self.start_web()
        good = self.query(_QUESTION, _STANDARD)
        trace_id = good["trace_id"]
        archived_store = flow.FlowTraceStore(self.root / "runtime")
        trace = archived_store.get_record(trace_id)
        for key in ("sql", "checklist", "status", "verification_badge", "catalog_revision"):
            self.assertEqual(trace[key], good[key])
        self.assertEqual(trace["question"], _QUESTION)
        self.assertIs(trace["is_blind_or_eval"], False)
        review_path = f"audit/{trace_id}/review"
        self.api("feedback", {"trace_id": trace_id, "vote": "up"}, status=400, headers="Origin: http://elsewhere.test\r\n")
        self.api("sessions", status=400, headers="Sec-Fetch-Site: cross-site\r\n")
        self.api("sessions", method="DELETE", status=400, headers="Origin: http://elsewhere.test\r\n")
        self.api("feedback", {"trace_id": trace_id, "vote": "up", "comment": "数值准确"})
        self.api("feedback", {"trace_id": trace_id, "vote": "down", "comment": "需要补充说明"})
        self.assertEqual(self.api(f"feedback?vote=down&trace_id={trace_id}")["feedback"][0]["comment"], "需要补充说明")
        self.assertEqual(len(self.api(f"feedback?trace_id={trace_id}")["feedback"]), 2)
        self.api("feedback?vote=invalid", status=400)
        self.api("feedback", {"trace_id": "missing", "vote": "up"}, status=404)
        self.api(review_path, {"review_status": "错误选项"}, status=400)
        saved = self.api(review_path, {"review_status": "通过入库"})
        self.assertEqual(saved["review_status"], "approved")
        self.assertEqual(saved["sql"], good["sql"])
        self.assertEqual(self.api("verified-qa")["verified_qa"], [saved])
        refused = self.api(review_path, {"review_status": "不通过"})
        self.assertEqual(refused["qa_id"], saved["qa_id"])
        self.assertEqual(refused["review_status"], "rejected")
        self.assertTrue(self.api(f"verified-qa/{saved['qa_id']}", method="DELETE")["deleted"])
        self.assertEqual(self.api("verified-qa")["verified_qa"], [])

        eval_result = self.query(_QUESTION, _STANDARD, eval_mode=True)
        memory = self.traces.get_record(eval_result["trace_id"])
        self.assertIs(memory["is_blind_or_eval"], True)
        self.assertIsNone(archived_store.get_record(eval_result["trace_id"]))
        self.api(f"audit/{eval_result['trace_id']}/review", {"review_status": "不通过"}, status=400)
        self.api("feedback", {"trace_id": eval_result["trace_id"], "vote": "up"}, status=400)
        for state, badge in (("unverified_fallback", "答案未核实"), ("no_data", "已核实"),
                             ("rejected", "安全拦截"), ("clarified", "待确认")):
            with self.subTest(state=state):
                recorder = flow.FlowRecorder(catalog=self.catalog, config={})
                recorder.summarize(**{**trace, "status": state, "verification_badge": badge})
                self.traces.save(recorder)
                self.api(f"audit/{recorder.trace_id}/review", {"review_status": "通过入库"}, status=400)
        self.assertEqual(self.api("verified-qa")["verified_qa"], [])

    def test_online_reference_is_advisory_and_r6_never_touches_either_store(self):
        verified = self.query(_QUESTION, _STANDARD)
        entry = self.qa.review_trace(verified["trace_id"], self.traces.get_record(verified["trace_id"]),
                                     "approved", self.catalog)
        with patch.object(pipeline.direct_compiler, "compile_direct_metric",
                          side_effect=pipeline.direct_compiler.DirectCompilationError("测试转工具循环")):
            online = self.query(_QUESTION, _STANDARD, _SUBMIT)
            prompt = self.caller.call_args.args[2]
            self.assertIn("通过 V1–V7", prompt[0]["content"])
            self.assertEqual(json.loads(prompt[1]["content"])["历史已验证问答"][0]["qa_id"], entry["qa_id"])
            self.assertEqual(online["verified_qa_references"][0]["qa_id"], entry["qa_id"])
            self.assertEqual(online["verification"]["status"], "passed")
            self.assertIn("verify", [step["node_id"] for step in online["flow_trace"]["steps"]])

            def forbidden(*args, **kwargs):
                raise AssertionError("评测不得访问会话与已验证问答库")

            class ForbiddenStore:
                __getattribute__ = forbidden

            self.editor.update_field("dwd_user_info", "register_time", {"description": "模拟评测前目录热重载"})
            disk_before = {path: path.read_bytes() for path in self.root.glob("*.db*")}
            caller = Mock(side_effect=[_STANDARD, _SUBMIT])
            with patch.object(pipeline, "VerifiedQAStore", side_effect=forbidden), patch.object(
                pipeline, "SessionStore", side_effect=forbidden,
            ):
                offline = pipeline.run_query_v3(_QUESTION, eval_mode=True, catalog=self.catalog, config={},
                                                llm_caller=caller, session={"turns": []},
                                                verified_qa_store=ForbiddenStore(), session_store=ForbiddenStore())
            self.assertEqual(offline["status"], "answered")
            self.assertTrue(offline["verified_qa_cache_disabled"])
            self.assertEqual(offline["verified_qa_references"], [])
            self.assertNotIn("vqa", [step["node_id"] for step in offline["flow_trace"]["steps"]])
            self.assertNotIn("历史已验证问答", caller.call_args.args[2][1]["content"])
            self.assertEqual(disk_before, {path: path.read_bytes() for path in self.root.glob("*.db*")})

    def test_directory_edit_excel_import_and_rollback_invalidate_referenced_metadata(self):
        self.start_web()
        result = self.query("2026年注册用户数是多少？", _STANDARD)
        trace_id = result["trace_id"]
        review = f"audit/{trace_id}/review"

        def approve(path=review):
            return self.api(path, {"review_status": "approved"})["qa_id"]

        def rerun_and_approve():
            fresh = self.query("2026年注册用户数是多少？", _STANDARD)
            return approve(f"audit/{fresh['trace_id']}/review")

        def reject_previous_review():
            response = self.api(review, {"review_status": "approved"}, status=400)
            self.assertIn("目录口径已变更，请用当前目录重新执行并核实后再入库", response["error"])

        def statuses():
            return {item["qa_id"]: item["review_status"] for item in self.qa.list_verified_qa()}

        initial = self.api("metadata/revisions")[0]["revision_id"]
        qa_id = approve()
        independent = self.qa.review_trace("other", {
            "question": "查看另一张表", "sql": "SELECT COUNT(*) FROM dwd_credit_application",
            "checklist": {}, "status": "answered", "verification_badge": "已核实",
        }, "approved", self.catalog)["qa_id"]
        self.api("metadata/fields/update", {
            "table": "dwd_user_info", "column": "register_time", "patch": {"description": "目录测试变更说明"},
        })
        self.assertEqual(statuses(), {qa_id: "needs_recheck", independent: "approved"})
        reject_previous_review()
        updated_qa_id = rerun_and_approve()
        self.api("metadata/revisions/rollback", {"revision_id": initial})
        self.assertEqual(statuses()[updated_qa_id], "needs_recheck")
        reject_previous_review()
        rolled_back_qa_id = rerun_and_approve()
        _, data = self.api("metadata/export.xlsx", raw=True)
        book = load_workbook(BytesIO(data))
        for row in book["字段目录"].iter_rows(min_row=2):
            if row[0].value == "dwd_user_info" and row[1].value == "register_time":
                row[5].value = "工作簿导入后的字段说明"
                break
        workbook_bytes = BytesIO()
        book.save(workbook_bytes)
        book.close()
        upload = {"filename": "字段修改.xlsx", "content_base64": base64.b64encode(workbook_bytes.getvalue()).decode()}
        preview = self.api("metadata/import/preview", upload)
        self.assertTrue(preview["can_apply"], preview["errors"])
        self.assertEqual(statuses()[rolled_back_qa_id], "approved")
        self.api("metadata/import/apply", {**upload, **{key: preview[key] for key in (
            "expected_revision", "workbook_sha256",
        )}})
        self.assertEqual(statuses(), {
            qa_id: "needs_recheck", updated_qa_id: "needs_recheck",
            rolled_back_qa_id: "needs_recheck", independent: "approved",
        })
        self.assertEqual(self.qa.retrieve_similar_examples("2026年注册用户数是多少？", self.catalog), [])
        reject_previous_review()
        imported_qa_id = rerun_and_approve()
        self.catalog.reload_if_changed()
        self.editor.update_field("dwd_user_info", "register_time", {"description": "在网页外更新目录"})
        self.query(_QUESTION, _STANDARD)
        self.assertEqual(statuses()[imported_qa_id], "needs_recheck")

    def test_every_stage3_node_and_edge_is_executed_and_recorded(self):
        self.maxDiff = None
        first, choice, *_ = _PUBLIC_GROUPS[0]["turns"]
        standalone = self.query(_QUESTION, _STANDARD, eval_mode=True)
        initial = self.query(first["question"], _intake(metrics=[_metric("M1+ 逾期率", "risk_m1_order_rate")]),
                             eval_mode=True, session={"turns": []})
        resumed = self.query(choice["question"], eval_mode=True, session=initial["session"],
                             clarification_choice=choice["clarification_choice"])
        no_data = self.query("2026年10月注册用户数是多少？", _STANDARD, as_of="2026-09-30")
        wrong = _response(calls=[_tool("submit_answer", _APPLY_COUNT)])
        fallback = self.query(_TERM_QUESTION, _TERM, wrong, wrong, wrong)
        ordinary = self.query(_TERM_QUESTION, _TERM, _response(calls=[_tool("submit_answer", _WITH_TERM)]))
        all_results = [standalone, initial, resumed, no_data, fallback, ordinary]

        execute = self.catalog.db_connector.execute_readonly
        for enter, replacement in (
            ("compile", patch.object(pipeline.direct_compiler, "compile_direct_metric",
                                     side_effect=pipeline.direct_compiler.DirectCompilationError("转工具循环"))),
            ("exec", patch.object(self.catalog.db_connector, "execute_readonly",
                                  side_effect=[SQLExecutionError("转工具循环"), execute(_REGISTER_COUNT)])),
            ("dcheck", patch.object(pipeline.verifier, "_check_direct",
                                    side_effect=lambda *args: args[-2].add("V2", "转工具循环"))),
        ):
            with self.subTest(enter=enter), replacement:
                result = self.query(_QUESTION, _STANDARD, _SUBMIT)
                steps = result["flow_trace"]["steps"]
                edge = next(step for step in steps if step["exit_edge"] == f"{enter}_to_vqa")
                following = steps[edge["seq"]]
                self.assertEqual(following["node_id"], "vqa")
                self.assertEqual(following["exit_edge"], "vqa_to_decide")
                all_results.append(result)

        seen_nodes, seen_edges = set(), set()
        for result in all_results:
            for step in result["flow_trace"]["steps"]:
                seen_nodes.add(step["node_id"])
                edges = step["exit_edge"]
                seen_edges.update(edges if isinstance(edges, list) else [edges])
        added = {"rewrite", "vqa", "chart"}
        expected_edges = {item["id"] for item in flow.get_flow_definition()["edges"]
                          if added.intersection((item["from"], item["to"]))}
        self.assertEqual(seen_nodes & added, added)
        self.assertEqual(seen_edges & expected_edges, expected_edges)

    def test_public_multiturn_runner_scores_sql_after_click_and_writes_two_reports(self):
        first, second, last = _PUBLIC_GROUPS[0]["turns"]
        sessions = []
        def runner(question, **options):
            self.assertIs(options["eval_mode"], True)
            sessions.append(options["session"])
            if question == first["question"]:
                caller = Mock(return_value=_intake(metrics=[_metric("M1+ 逾期率", "risk_m1_order_rate")]))
            elif question == second["question"]:
                self.assertEqual(options["clarification_choice"], second["clarification_choice"])
                caller = Mock(side_effect=AssertionError("点选直算不应调用模型"))
            else:
                self.assertEqual(question, last["question"])
                self.assertEqual(len(sessions[-1]["turns"]), 1)
                self.assertTrue(sessions[-1]["turns"][0]["checklist"]["metrics"][0]["user_confirmed"])
                return {**options["catalog"].db_connector.execute_readonly(last["ground_truth_sql"]),
                        "status": "answered", "sql": last["ground_truth_sql"], "verification": {"status": "passed"},
                        "session": options["session"]}
            return pipeline.run_query_v3(question, llm_caller=caller, **options)

        report = run_multiturn_eval.run_multiturn_eval(group="MT01", limit=1, query_runner=runner)
        self.assertEqual(report["turns_passed"], 3, report)
        self.assertTrue(report["passed"])
        self.assertEqual(len(sessions[0]["turns"]), 0)
        self.assertEqual(len(sessions[1]["turns"]), 1)
        output = self.root / "multiturn.json"
        with patch.object(run_multiturn_eval, "run_multiturn_eval", return_value=report) as run:
            self.assertEqual(run_multiturn_eval.main(["--group", "MT01", "--limit", "1", "--out", str(output)]), 0)
            run.assert_called_once_with(group="MT01", limit=1)
        self.assertEqual(json.loads(output.read_text()), report)
        self.assertIn("100.0%", output.with_suffix(".md").read_text())

    def test_public_multiturn_cli_refuses_invalid_and_existing_outputs_without_force(self):
        database = self.root / "archive.db"
        database.write_bytes(b"database")
        output = self.root / "report.json"
        markdown = output.with_suffix(".md")
        with patch.object(run_multiturn_eval, "run_multiturn_eval") as run, redirect_stderr(StringIO()):
            for existing in (database, output, markdown):
                with self.subTest(existing=existing.name):
                    existing.write_bytes(b"original")
                    destination = database if existing == database else output
                    args = ["--out", str(destination)]
                    if existing == database:
                        args.append("--force")
                    with self.assertRaises(SystemExit) as stopped:
                        run_multiturn_eval.main(args)
                    self.assertEqual(stopped.exception.code, 2)
                    self.assertEqual(existing.read_bytes(), b"original")
                    if existing != database:
                        existing.unlink()
            output.symlink_to(database)
            with self.assertRaises(SystemExit):
                run_multiturn_eval.main(["--out", str(output), "--force"])
            self.assertEqual(database.read_bytes(), b"original")
            run.assert_not_called()
        output.unlink()
        output.write_text("旧报告", encoding="utf-8")
        markdown.write_text("旧摘要", encoding="utf-8")
        with patch.object(run_multiturn_eval, "run_multiturn_eval", return_value={"passed": True}), patch.object(
            run_multiturn_eval, "render_markdown", return_value="新摘要",
        ):
            self.assertEqual(run_multiturn_eval.main(["--out", str(output), "--force"]), 0)
        self.assertEqual(json.loads(output.read_text()), {"passed": True})
        self.assertEqual(markdown.read_text(), "新摘要")


class Stage3GenericArchitectureTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.catalog = _synthetic_catalog(Path(temporary.name))

    def query(self, question, *replies, **options):
        self.caller = Mock(side_effect=replies)
        return pipeline.run_query_v3(question, catalog=self.catalog, config={}, eval_mode=True,
                                     llm_caller=self.caller, **options)

    def route(self, question, **checklist):
        return intake_router.analyze_and_route(question, self.catalog, config={},
                                               llm_caller=Mock(return_value=_intake(**checklist)))

    def test_normalizes_structure_particle_in_metric_alias_and_conflict_triggers(self):
        for phrase in ("观测的规模", "记录事件规模"):
            with self.subTest(phrase=phrase):
                question = f"请统计{phrase}。"
                result = self.route(question, metrics=[_metric(phrase, None)])
                self.assertEqual(result["route"], "clarify", result["checklist"])
                self.assertEqual({item["metric_id"] for item in result["clarification"]["options"]},
                                 {"observation_total", "axis_total"})
        result = self.route("请统计观测项数量。", metrics=[_metric("统计观测项数量", None)])
        self.assertEqual(result["checklist"]["metrics"][0]["metric_id"], "observation_total")
        self.assertEqual(result["route"], "direct_metric")

    def test_dimensions_prefer_standard_metric_table_over_lineage_only_source(self):
        original = self.catalog.get_metric("observation_total")
        main_only = dict(original, main_table="observations", source_table=None, default_time_field=None,
                         primary_tables=[])
        for card in (original, main_only):
            with self.subTest(main_table=card.get("main_table")), patch.dict(
                self.catalog._data["metric_index"], {"observation_total": card},
            ):
                result = self.route(
                    "观测总数，按观测方向拆分，只看观测方向 A。",
                    metrics=[_metric("观测总数", "observation_total")],
                    group_by=[{"raw_text": "观测方向", "field": "readings.axis", "grain": "raw"}],
                    filters=[{"raw_text": "观测方向 A", "field": "readings.axis", "operator": "=", "value": "A"}],
                    sort_limit={"limit": 5},
                )
                self.assertEqual(result["checklist"]["group_by"][0]["field"], "observations.axis")
                self.assertEqual(result["checklist"]["filters"][0]["field"], "observations.axis")

    def test_full_scope_terms_are_removed_from_filters_and_unmapped_terms(self):
        result = self.route(
            "全国观测总数。",
            metrics=[_metric("观测总数", "observation_total")],
            filters=[{"raw_text": "全国", "field": None, "operator": "=", "value": "全国"}],
            unmapped_terms=["全国"],
        )
        self.assertEqual(result["route"], "direct_metric", result["checklist"])
        self.assertEqual(result["checklist"]["filters"], [])
        self.assertEqual(result["checklist"]["unmapped_terms"], [])

    def test_full_scope_word_registered_as_an_enum_remains_a_filter(self):
        enums = {"observations.axis": {"a": {"label": "全国"}, "b": {"label": "区域"}}}
        with patch.dict(self.catalog._data["values"]["enums"], enums):
            result = self.route("只看全国的观测总数。", metrics=[_metric("观测总数", "observation_total")],
                                filters=[{"raw_text": "全国", "field": None, "operator": "=", "value": "全国"}])
        filters = result["checklist"]["filters"]
        self.assertEqual([(item["field"], item["value"]) for item in filters], [("observations.axis", "a")])

    def test_group_prefers_main_table_description_over_more_exact_child_name(self):
        fields = self.catalog._data["tables"]["observations"]["fields"]
        relations = self.catalog._data["relations"]
        edge = {"relation_id": "observation_readings", "relation_kind": "foreign_key", "cardinality": "1:N",
                "from_table": "observations", "to_table": "readings", "is_safe": True,
                "join_columns": [{"from_column": "id", "to_column": "id"}]}
        with patch.dict(fields["axis"], {"business_name": "方位", "description": "登记观测方向"}), patch.dict(
            relations, {"relations": [edge]},
        ):
            result = self.route("观测总数按观测方向统计。", metrics=[_metric("观测总数", "observation_total")],
                                group_by=[{"raw_text": "观测方向", "field": "readings.axis", "grain": "raw"}])
        self.assertEqual(result["checklist"]["group_by"][0]["field"], "observations.axis")

    def test_group_and_filter_prefixes_preserve_preference_for_metric_table(self):
        with patch.object(intake_router, "_group_field_match", wraps=intake_router._group_field_match) as match:
            result = self.route(
                "观测总数，按开启日期以及方向拆开，只看方向 A。",
                metrics=[_metric("观测总数", "observation_total")],
                group_by=[{"raw_text": "按开启日期", "field": "observations.opened_on", "grain": "raw"},
                          {"raw_text": "以及方向", "field": "readings.axis", "grain": "raw"}],
                filters=[{"raw_text": "和方向 A", "field": "readings.axis", "operator": "=", "value": "A"}],
            )
        checklist = result["checklist"]
        self.assertEqual([call.args[0] for call in match.call_args_list], ["开启日期", "方向"])
        self.assertEqual([item["field"] for item in checklist["group_by"]],
                         ["observations.opened_on", "observations.axis"])
        self.assertEqual(checklist["filters"][0]["field"], "observations.axis")
        self.assertEqual(checklist["group_by"][1]["raw_text"], "以及方向")

    def test_scene_framing_is_filtered_before_omission_and_routing(self):
        question = "汇报里先看一下观测总数，顺便只做查询。"
        framing = ["汇报", "看一下", "顺便", "只做查询"]
        result = self.route(question, metrics=[_metric("观测总数", "observation_total")],
                            unmapped_terms=framing, filters=[{"raw_text": "汇报", "operator": "=", "value": "汇报"}])
        self.assertEqual(result["route"], "direct_metric", result["checklist"])
        for key in ("unmapped_terms", "checklist_incomplete_terms", "filters"):
            self.assertFalse(result["checklist"].get(key), result["checklist"])
        with patch.dict(self.catalog._data["policies"], {"synonym_groups": [framing]}):
            omissions = intake_router.check_checklist_omissions(question, {"metrics": []}, self.catalog)
        self.assertEqual(omissions["omitted_terms"], [])

    def test_calendar_cutoff_flows_through_intake_and_direct_verification(self):
        result = self.query("截至 2025 年末观测总数。", _intake(metrics=[_metric("观测总数", "observation_total")]))
        self.assertEqual(result["status"], "answered", result["verification"])
        condition, = result["checklist"]["time_conditions"]
        self.assertEqual((condition["time_mode"], condition["start"], condition["end_exclusive"]),
                         ("up_to_as_of", None, "2026-01-01"))
        self.assertTrue(result["verification"]["passed"], result["verification"]["issues"])

    def test_metric_choice_inherits_within_conflict_group_but_yields_to_explicit_switch(self):
        generic = "观测的规模"
        extracted = _intake(metrics=[_metric(generic, "observation_total")])
        initial = self.query(generic, extracted)
        self.assertEqual(initial["status"], "clarified")
        picked = self.query("选方向去重数", session=initial["session"],
                            clarification_choice={"metric_id": "axis_total"})
        self.assertEqual(picked["status"], "answered", picked["verification"])
        prior = self.query("采样总数。", _model_rewrite("采样总数。", followup=False),
                           _intake(metrics=[_metric("采样总数", "reading_total")]),
                           _response("SELECT COUNT(*) FROM readings"), session=picked["session"])
        earlier_metric = prior["session"]["turns"][0]["checklist"]["metrics"][0]
        self.assertEqual(earlier_metric.pop("confirmed_label"), "方向去重数")
        followup = self.query("改按方向。", _model_rewrite(generic, followup=True), extracted,
                              session=prior["session"])
        self.assertEqual(followup["status"], "answered", followup["verification"])
        self.assertEqual(followup["checklist"]["metrics"][0]["metric_id"], "axis_total")
        self.assertTrue(followup["checklist"]["metrics"][0]["user_confirmed"])
        messages = self.caller.call_args_list[0].args[2]
        history = json.loads(messages[1]["content"])["history"]
        self.assertEqual(history[-2]["checklist"]["metrics"][0]["confirmed_label"], "方向去重数")
        self.assertTrue(history[-2]["checklist"]["metrics"][0]["user_confirmed"])
        self.assertEqual(history[-1]["rewritten_question"], "采样总数。")
        self.assertIn("替换", messages[0]["content"])
        self.assertIn("叠加", messages[0]["content"])
        self.assertIn("紧邻上一轮", messages[0]["content"])
        self.assertIn("user_confirmed", messages[0]["content"])

        override = self.query("这次用观测项的数量。", _model_rewrite(generic, followup=True), extracted,
                              session=followup["session"])
        self.assertEqual(override["status"], "clarified")
        self.assertFalse(override["checklist"]["metrics"][0].get("user_confirmed", False))
        after_switch = self.query(generic, _model_rewrite(generic, followup=True), extracted,
                                  session=override["session"])
        self.assertEqual(after_switch["status"], "clarified")

        standalone = self.query(generic, _model_rewrite(generic, followup=False), extracted,
                                session=followup["session"])
        self.assertEqual(standalone["status"], "clarified")

    def test_time_choice_labels_and_inheritance_keep_the_new_window(self):
        fields = self.catalog._data["tables"]["observations"]["fields"]
        aliases = ["开启日期", "启用日", "开档日", "启用日"]
        field_patch = patch.dict(fields["opened_on"], {"time_aliases": aliases})
        field_patch.start()
        self.addCleanup(field_patch.stop)

        def intake_for(month):
            return _intake(metrics=[_metric("样本数", None)], time_conditions=[
                {"raw_text": month, "time_event": "observations.opened_on"},
            ])

        jan = "2025年1月"
        feb = "2025年2月"
        initial = self.query(f"{jan}样本数是多少？", intake_for(jan))
        self.assertEqual(initial["status"], "clarified", initial["checklist"])
        label = next(option["label"] for option in initial["clarification"]["options"]
                     if option["field"] == "observations.opened_on")
        self.assertEqual(label, "开启日（登记开启的日期；常用称呼：启用日、开档日）")
        self.assertIn(label, initial["answer_text"])

        def result_for(start, end):
            return _response(f"SELECT COUNT(*) FROM observations WHERE opened_on >= '{start}' AND opened_on < '{end}'")

        picked = self.query("选开启日", result_for("2025-01-01", "2025-02-01"), session=initial["session"],
                            clarification_choice={"time_event": "observations.opened_on"})
        self.assertEqual(picked["status"], "answered", picked["verification"])
        followup = self.query(
            "那二月呢？", _model_rewrite(f"{feb}样本数是多少？", followup=True), intake_for(feb),
            result_for("2025-02-01", "2025-03-01"), session=picked["session"],
        )
        conditions = followup["checklist"]["time_conditions"]
        self.assertEqual(len(conditions), 1, conditions)
        self.assertEqual(conditions[0]["time_event"], "observations.opened_on")
        self.assertEqual(conditions[0]["start"], "2025-02-01")
        self.assertEqual(conditions[0]["end_exclusive"], "2025-03-01")
        self.assertTrue(conditions[0]["user_confirmed"])
        history = json.loads(self.caller.call_args_list[0].args[2][1]["content"])["history"]
        previous = history[-1]["checklist"]["time_conditions"][0]
        self.assertEqual(previous["confirmed_label"], "开启日")
        self.assertTrue(previous["user_confirmed"])
        override = self.query(
            "换成按结束日期。", _model_rewrite(f"{feb}样本数是多少？", followup=True), intake_for(feb),
            session=followup["session"],
        )
        self.assertEqual(override["status"], "clarified")
        march = "2025年3月"
        after_switch = self.query(
            "那三月呢？", _model_rewrite(f"{march}样本数是多少？", followup=True), intake_for(march),
            result_for("2025-03-01", "2025-04-01"), session=override["session"],
        )
        self.assertEqual(after_switch["status"], "clarified")
        self.assertIn("用新时间范围完全替换", self.caller.call_args_list[0].args[2][0]["content"])


if __name__ == "__main__":
    unittest.main()
