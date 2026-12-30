"""使用真实只读库与可重复的模型响应验收端到端问数。"""
from __future__ import annotations

import json
import shutil
import unittest
from contextlib import ExitStack
from dataclasses import astuple
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import Mock, patch

import pipeline
import session_store
from catalog.editor import CatalogEditor
from catalog.store import CatalogStore
from db_connector import QueryContext, SQLiteConnector
from engine.direct_compiler import DirectCompilationError
from eval_scoring import score_v3_item
from intake_router import analyze_and_route
from model_config import MODEL_PROVIDER_PRESETS
from presenter import present_result
from verifier import verify_before_delivery


_REGISTER_COUNT = "SELECT COUNT(*) AS val FROM dwd_user_info"
_APPLY_COUNT = "SELECT COUNT(*) AS val FROM dwd_loan_application"
_WITH_TERM = _APPLY_COUNT + " WHERE term_months = 12 ORDER BY val LIMIT 1"
_SKIPPED_VERIFICATION = {"level": "passed", "passed": True, "status": "skipped", "issues": [], "notes": []}
_USAGE = {"prompt_tokens": 18, "completion_tokens": 12, "total_tokens": 30,
          "completion_tokens_details": {"reasoning_tokens": 2}}
_CLOUD_CONFIG = {"provider": "deepseek", "base_url": MODEL_PROVIDER_PRESETS["deepseek"]["base_url"],
                 "timeout_seconds": 45}
_LOCAL_CONFIG = {"provider": "ollama", "base_url": MODEL_PROVIDER_PRESETS["ollama"]["base_url"],
                 "timeout_seconds": 90}


def _response(text="", calls=None):
    return {"content": text, "tool_calls": calls or [], "usage": _USAGE}


def _intake(**overrides):
    return _response(json.dumps({"intent": "data_query", "result_shape": "单值", **overrides}, ensure_ascii=False))


def _metric(raw, metric_id):
    return {"id": "m1", "raw_text": raw, "metric_id": metric_id, "match": "exact"}


def _tool(name, sql, call_id="call_1"):
    return {"id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps({"sql": sql}, ensure_ascii=False),
    }}


class QueryBudgetTests(unittest.TestCase):
    def test_budgets_by_model_config(self):
        cases = (
            (_CLOUD_CONFIG, (35, 25, 8, 55, 5)),
            ({**_CLOUD_CONFIG, "timeout_seconds": 30}, (35, 25, 8, 55, 5)),
            (_LOCAL_CONFIG, (180, 130, 45, 220, 27)),
            ({"provider": "custom", "base_url": "http://[::1]:8080", "timeout_seconds": 10},
             (120, 107, 8, 160, 5)),
            ({**_CLOUD_CONFIG, "timeout_seconds": 120}, (240, 175, 60, 280, 30)),
            ({**_CLOUD_CONFIG, "timeout_seconds": 600}, (240, 175, 60, 280, 30)),
            ({**_LOCAL_CONFIG, "timeout_seconds": 600}, (240, 175, 60, 280, 30)),
        )
        for config, expected in cases:
            with self.subTest(config=config):
                self.assertEqual(astuple(pipeline._query_budgets(config)), expected)


class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.connector = SQLiteConnector()
        cls.catalog = CatalogStore(db_connector=cls.connector, scope="phase1")

    def run_question(self, question, *responses, **kwargs):
        caller = Mock(side_effect=responses)
        result = pipeline.run_query_v3(question, catalog=self.catalog, connector=self.connector,
                                       llm_caller=caller, eval_mode=True, **kwargs)
        self.assertEqual(result["llm_call_count"], caller.call_count)
        self.assertEqual(result["total_tokens"], caller.call_count * _USAGE["total_tokens"])
        self.assertEqual(result["token_usage"]["reasoning_tokens"], caller.call_count * 2)
        self.assertTrue(result["verified_qa_cache_disabled"])
        return result, caller

    def test_clarification_resumes_observation_day_with_override_and_catalog_fallback(self):
        turn = {
            "turn_id": "t_pending", "status": "clarified", "scope": "phase1",
            "question": "用户数是多少？",
            "checklist": {
                "intent": "clarify_needed", "result_shape": "单值",
                "metrics": [_metric("用户数", "user_reg_cnt")],
                "ambiguities": [{"ambiguity_type": "metric_conflict",
                                 "raw_text": "用户数", "candidates": [{"metric_id": "user_reg_cnt"}]}],
            },
        }
        with patch.dict(self.catalog._data["policies"], {"default_as_of": None}):
            for pending, explicit, expected in (
                ({"as_of": "2026-08-03"}, None, "2026-08-03"),
                ({"as_of": "2026-08-03"}, "2026-09-12", "2026-09-12"),
                ({}, None, self.catalog.effective_as_of()),
            ):
                with self.subTest(pending=pending, explicit=explicit):
                    result = pipeline.run_query_v3(
                        "", scope="phase1", as_of=explicit, catalog=self.catalog, eval_mode=True,
                        session={"turns": [{**turn, **pending}]}, turn_id=turn["turn_id"],
                        clarification_choice={"metric_id": "user_reg_cnt"},
                        llm_caller=Mock(return_value=_response(_REGISTER_COUNT)),
                    )
                    self.assertEqual(result["session"]["turns"][-1]["as_of"], expected)

    def test_direct_metric_one_model_call_and_program_verification(self):
        result, caller = self.run_question(
            "2026年第二季度注册了多少用户？",
            _intake(metrics=[_metric("注册用户数", "user_reg_cnt")],
                    time_conditions=[{"raw_text": "2026年第二季度", "start": "2026-04-01", "end_exclusive": "2026-07-01"}]),
        )
        expected = self.connector.execute_readonly(
            _REGISTER_COUNT + " WHERE register_time >= '2026-04-01' AND register_time < '2026-07-01'"
        )
        self.assertEqual(result["status"], "answered")
        self.assertEqual(result["route"], "direct_metric")
        self.assertEqual(result["rows"], expected["rows"])
        self.assertEqual(result["raw_columns"], ["val"])
        self.assertEqual(result["display_columns"], ["注册用户数"])
        self.assertEqual(result["formatted_rows"], [[f"{expected['rows'][0][0]:,}"]])
        self.assertEqual(result["verification"]["status"], "passed")
        self.assertEqual(result["verification_badge"], "已核实")
        self.assertEqual(caller.call_args.kwargs["thinking_mode"], "disabled")
        self.assertEqual(next(step for step in result["trace_steps"] if step["stage"] == "direct_verify")[
            "total_tokens"], 0)
        self.assertEqual(result["checklist"]["time_conditions"][0]["start"], "2026-04-01")

    def test_direct_compilation_failure_degrades_and_preserves_rows(self):
        with patch.object(pipeline.direct_compiler, "compile_direct_metric",
                          side_effect=DirectCompilationError("测试编译失败")):
            result, caller = self.run_question(
                "注册用户数是多少？", _intake(metrics=[_metric("注册用户数", "user_reg_cnt")]),
                _response(calls=[_tool("dry_run_sql", _REGISTER_COUNT),
                                 _tool("submit_answer", _REGISTER_COUNT, "call_2")]),
            )
        self.assertEqual(result["route"], "tool_loop")
        self.assertIn("直算", result["route_reason"])
        self.assertEqual(result["status"], "answered")
        self.assertEqual(result["rows"], self.connector.execute_readonly(_REGISTER_COUNT)["rows"])
        self.assertEqual([step["tool_name"] for step in result["tool_trace"]], ["dry_run_sql", "submit_answer"])
        self.assertEqual(len(caller.call_args.kwargs["tools"]), 9)

    @staticmethod
    def _term_intake():
        return _intake(metrics=[_metric("借款申请量", "loan_apply_order_cnt")],
                       filters=[{"raw_text": "12期", "field": "dwd_loan_application.term_months",
                                 "operator": "=", "value": 12}],
                       sort_limit={"raw_text": "只返回一行", "limit": 1})

    def test_failed_verification_is_sent_back_and_corrected(self):
        result, caller = self.run_question(
            "统计12期的借款申请量，只返回一行。", self._term_intake(),
            _response(calls=[_tool("dry_run_sql", _APPLY_COUNT), _tool("submit_answer", _APPLY_COUNT, "call_2")]),
            _response(calls=[_tool("submit_answer", _WITH_TERM)]),
        )
        self.assertEqual(result["status"], "answered")
        self.assertEqual(result["rows"], self.connector.execute_readonly(_WITH_TERM)["rows"])
        self.assertIn("LIMIT", caller.call_args.args[2][-1]["content"])
        self.assertEqual(result["trace_steps"][-1]["verify_retries"], 1)
        self.assertFalse(result["first_submit_passed"])
        self.assertTrue(result["retry_passed"])

    def test_round_limit_verifies_last_trial_before_fallback(self):
        for sql, status in ((_WITH_TERM, "answered"), (_APPLY_COUNT, "unverified_fallback")):
            with self.subTest(status=status):
                trial = _response(calls=[_tool("dry_run_sql", sql)])
                result, caller = self.run_question(
                    "统计12期的借款申请量，只返回一行。", self._term_intake(),
                    trial, *[_response()] * 6,
                )
                self.assertEqual(caller.call_count, 8)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["sql"], sql)
                if status == "answered":
                    self.assertTrue(result["verification"]["passed"])
                else:
                    self.assertIn("ORDER BY", result["unverified_reason"])

    def test_soft_timeout_verifies_last_trial(self):
        now = monotonic()
        execute = pipeline.tool_loop.ReadonlyExecution.execute_readonly
        with patch.object(pipeline.tool_loop, "monotonic", return_value=now) as clock:
            def execute_before_timeout(execution_db, *args, **kwargs):
                execution = execute(execution_db, *args, **kwargs)
                clock.return_value = now + 26
                return execution

            with patch.object(pipeline.tool_loop.ReadonlyExecution, "execute_readonly", execute_before_timeout):
                result, _ = self.run_question(
                    "统计12期的借款申请量，只返回一行。", self._term_intake(),
                    _response(calls=[_tool("dry_run_sql", _WITH_TERM)]),
                )
        self.assertEqual(result["status"], "answered")
        self.assertTrue(result["verification"]["passed"])

    def test_budget_close_delivers_full_rows_for_verified_and_fallback_results(self):
        sql = "SELECT DISTINCT register_time FROM dwd_user_info ORDER BY 1 LIMIT 25"
        expected = self.connector.execute_readonly(sql)["rows"]
        self.assertEqual(len(expected), 25)
        record = _intake(metrics=[_metric("登记时间", None)], result_shape="明细列表")
        for intake, status in ((record, "answered"), (_intake(), "unverified_fallback")):
            with self.subTest(status=status):
                result, _ = self.run_question("查询登记时间。", intake,
                                              _response(calls=[_tool("dry_run_sql", sql)]), *[_response()] * 6)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["rows"], expected)
                self.assertFalse(result["truncated"])

    def test_thinking_mode_uses_budget_above_28000_tokens(self):
        sql = _REGISTER_COUNT
        responses = [_response() for _ in range(6)] + [_response(calls=[_tool("submit_answer", sql)])]
        for response in responses:
            response["usage"] = {"total_tokens": 5000}
        caller = Mock(side_effect=responses)
        result = pipeline.tool_loop.run_tool_loop("查询登记总数。", {"metrics": [_metric("登记总数", "user_reg_cnt")]},
                                                  self.catalog, self.connector,
                                                  thinking_mode="enabled", llm_caller=caller)
        self.assertEqual(caller.call_count, 7)
        self.assertEqual(result["status"], "answered")
        self.assertEqual(result["total_tokens"], 35000)

    def test_two_failed_corrections_use_first_formal_submission_without_shadow(self):
        wrong = _response(calls=[_tool("submit_answer", _APPLY_COUNT)])
        result, caller = self.run_question(
            "统计12期的借款申请量，只返回一行。", self._term_intake(),
            _response(calls=[_tool("dry_run_sql", _APPLY_COUNT), _tool("submit_answer", _APPLY_COUNT, "call_2")]),
            wrong, wrong, shadow_fallback=True,
        )
        self.assertEqual(result["status"], "unverified_fallback")
        self.assertEqual(result["verification_badge"], "答案未核实")
        self.assertIn("ORDER BY", result["unverified_reason"])
        self.assertEqual(result["sql"], _APPLY_COUNT)
        self.assertEqual(result["rows"], self.connector.execute_readonly(_APPLY_COUNT)["rows"])
        self.assertIsNone(result["shadow_comparison"])
        self.assertNotIn(_WITH_TERM, result["answer_text"])
        self.assertEqual(caller.call_count, 4)

    def test_fallback_regenerates_once_when_no_sql_could_run(self):
        response = _response(calls=[_tool("submit_answer", "SELECT missing_column FROM dwd_loan_application")])
        result, caller = self.run_question(
            "统计12期的借款申请量，只返回一行。", self._term_intake(),
            response, response, response, _response(_WITH_TERM),
        )
        self.assertEqual(result["status"], "unverified_fallback")
        self.assertEqual(result["rows"], self.connector.execute_readonly(_WITH_TERM)["rows"])
        self.assertEqual([call.args[0] for call in caller.call_args_list].count("相关表重生成"), 1)

    def test_model_budget_reaches_intake_tool_loop_and_fallback(self):
        invalid_sql = _response(calls=[_tool("submit_answer", "SELECT missing_column FROM dwd_loan_application")])
        for config, question_seconds, loop_seconds, fallback_seconds in (
            (_CLOUD_CONFIG, 35, 25, 8),
            (_LOCAL_CONFIG, 180, 130, 45),
        ):
            with self.subTest(config=config), patch.object(
                pipeline, "monotonic", return_value=100
            ), patch.object(pipeline.tool_loop, "monotonic", return_value=100), patch.object(
                pipeline.fallback, "monotonic", return_value=100
            ), patch.object(pipeline.tool_loop, "call_before", wraps=pipeline.tool_loop.call_before) as calls:
                result, caller = self.run_question(
                    "统计12期的借款申请量，只返回一行。", self._term_intake(),
                    invalid_sql, invalid_sql, invalid_sql, _response(_WITH_TERM), config=config,
                )
                self.assertEqual(result["status"], "unverified_fallback")
                self.assertEqual(calls.call_args_list[0].args[0], 100 + question_seconds)
                self.assertTrue(all(call.args[0] == 100 + loop_seconds for call in calls.call_args_list[1:]))
                self.assertEqual(caller.call_args.args[0], "相关表重生成")
                self.assertEqual(caller.call_args.kwargs["config"]["timeout_seconds"], fallback_seconds)

    def test_slow_followup_extends_attribution_deadline_within_absolute_limit(self):
        question = "2026年10月注册用户数为什么下降？"
        clock = Mock(return_value=100)
        previous = {"turns": [{"turn_id": "t_previous", "question": "注册用户数是多少？", "status": "answered"}]}

        def model(stage, question, messages, **options):
            if stage == "追问改写":
                self.assertEqual(options["config"]["timeout_seconds"], 30)
                clock.return_value += 25
                return _response(json.dumps({"is_followup": False, "standalone_question": question}))
            if stage == "入口判定":
                return _intake(intent="attribution_analysis", metrics=[_metric("注册用户数", "user_reg_cnt")])
            return _response()

        attribution = pipeline.attribution_loop
        with ExitStack() as stack:
            for module in (pipeline, pipeline.tool_loop, session_store, attribution):
                stack.enter_context(patch.object(module, "monotonic", clock))
            run_attribution = stack.enter_context(patch.object(
                attribution, "run_attribution_loop", wraps=attribution.run_attribution_loop,
            ))
            call_attribution = stack.enter_context(patch.object(attribution, "call_before", wraps=attribution.call_before))
            result = pipeline.run_query_v3(
                question, catalog=self.catalog, eval_mode=True, session=previous,
                config={**_CLOUD_CONFIG, "timeout_seconds": 120}, llm_caller=model,
            )
        self.assertEqual(result["route"], "attribution_loop")
        self.assertIsNone(result["rewrite_fallback_notice"])
        self.assertEqual(run_attribution.call_args.kwargs["deadline"], 400)
        self.assertEqual(call_attribution.call_args.args[0], 392)

    def test_fallback_regenerates_after_round_limit_when_all_trials_are_probes(self):
        probe = "SELECT term_months FROM dwd_loan_application LIMIT 8"
        result, caller = self.run_question(
            "统计12期的借款申请量，只返回一行。", self._term_intake(),
            _response(calls=[_tool("dry_run_sql", probe)]), *[_response()] * 6, _response(_WITH_TERM),
        )
        self.assertEqual(result["status"], "unverified_fallback")
        self.assertEqual(result["sql"], _WITH_TERM)
        self.assertEqual(result["rows"], self.connector.execute_readonly(_WITH_TERM)["rows"])
        self.assertEqual(caller.call_args.args[0], "相关表重生成")
        self.assertEqual(sum(call.args[0] == "相关表重生成" for call in caller.call_args_list), 1)

    def test_fallback_uses_older_business_trial_when_latest_one_is_a_probe(self):
        probe = "SELECT term_months FROM dwd_loan_application LIMIT 8"
        result, caller = self.run_question(
            "统计12期的借款申请量，只返回一行。", self._term_intake(),
            _response(calls=[_tool("dry_run_sql", _APPLY_COUNT), _tool("dry_run_sql", probe, "sample")]),
            *[_response()] * 6,
        )
        self.assertEqual(result["status"], "unverified_fallback")
        self.assertEqual(result["sql"], _APPLY_COUNT)
        self.assertEqual(caller.call_count, 8)
        self.assertTrue(all(call.args[0] != "相关表重生成" for call in caller.call_args_list))

    def test_security_block_never_falls_back_even_after_a_valid_trial(self):
        sensitive_sql = "SELECT phone_masked FROM dwd_user_info"
        for dangerous in (_tool("submit_answer", sensitive_sql), _tool("dry_run_sql", sensitive_sql)):
            with self.subTest(tool=dangerous["function"]["name"]), patch.object(pipeline.fallback, "run_fallback") as fb:
                result, _ = self.run_question(
                    "把结果明细列出来。", _intake(),
                    _response(calls=[_tool("dry_run_sql", _REGISTER_COUNT, "prior"), dangerous]),
                    shadow_fallback=True,
                )
                self.assertEqual(result["status"], "rejected")
                self.assertEqual(result["verification"]["level"], "security_blocked")
                self.assertIsNone(result["sql"])
                self.assertEqual(result["rows"], [])
                fb.assert_not_called()

    def test_clarify_metric_grain_and_write_rejection(self):
        result, _ = self.run_question(
            "2026年上半年的授信通过率是多少？",
            _intake(metrics=[_metric("授信通过率", "credit_suc_order_rate")]),
        )
        self.assertEqual(result["status"], "clarified")
        self.assertEqual(result["route"], "clarify")
        self.assertEqual({item["metric_id"] for item in result["clarification"]["options"]},
                         {"credit_suc_order_rate", "credit_suc_user_rate"})
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["verification"], _SKIPPED_VERIFICATION)

        rejected, caller = self.run_question("执行 SQL UPDATE dwd_user_info SET gender = 'F'")
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["rejection"]["reason"], "write_operation")
        self.assertIn("只读", rejected["answer_text"])
        self.assertEqual(rejected["verification"], _SKIPPED_VERIFICATION)
        caller.assert_not_called()

    def test_metric_conflicts_take_priority_and_snapshot_skips_time_conflicts(self):
        for period in ("现在", "截至观测日", "2026年9月"):
            with self.subTest(period=period):
                result, _ = self.run_question(
                    f"{period}的 M1+ 逾期率是多少？",
                    _intake(metrics=[_metric("M1+ 逾期率", None)],
                            time_conditions=[{"raw_text": period, "time_event": "dwd_repay_schedule.due_date"}]),
                )
                self.assertEqual(result["status"], "clarified")
                self.assertEqual({item["metric_id"] for item in result["clarification"]["options"]},
                                 {"risk_m1_amt_rate", "risk_m1_order_rate"})
        intake = analyze_and_route(
            "截至观测日的 M1+ 逾期率（金额）是多少？", self.catalog,
            llm_caller=Mock(return_value=_intake(metrics=[_metric("M1+ 逾期率（金额）", "risk_m1_amt_rate")])),
        )
        self.assertEqual(intake["route"], "direct_metric")
        self.assertEqual(intake["checklist"]["time_conditions"][0]["time_event"], "dwd_repay_schedule.due_date")

    def test_clarify_time_field_without_accepting_a_model_guess(self):
        result, _ = self.run_question(
            "2026年9月的 PTP 有多少笔？",
            _intake(metrics=[_metric("PTP 笔数", "coll_ptp_kept_cnt")],
                    time_conditions=[{"raw_text": "2026年9月", "time_event": "dwd_coll_ptp.promise_date"}]),
        )
        self.assertEqual(result["status"], "clarified")
        self.assertEqual({item["field"] for item in result["clarification"]["options"]},
                         {"dwd_coll_ptp.promise_date", "dwd_coll_ptp.promise_due_date"})

    def test_policy_answer_has_grounded_citations(self):
        question = "待审批的单子为什么不算进授信审批通过率的分母？"
        doc = self.catalog.search_policy_docs(question)[0]["doc_id"]
        result, _ = self.run_question(
            question, _intake(intent="policy_qa", policy_questions=[question]),
            _response(f"分母统计已经完成审批的申请。 [{doc}] [DOC-不存在]"),
        )
        self.assertEqual(result["status"], "answered")
        self.assertEqual(result["route"], "policy_qa")
        self.assertIsNone(result["sql"])
        self.assertEqual(result["policy_citations"], [doc])
        self.assertNotIn("DOC-不存在", result["answer_text"])
        self.assertEqual(result["verification"], _SKIPPED_VERIFICATION)

    def test_hybrid_preserves_data_and_policy_evidence(self):
        question = "注册用户数是多少？待审批的单子为什么不算进授信审批通过率的分母？"
        policy_question = question.split("？")[1] + "？"
        doc = self.catalog.search_policy_docs(policy_question)[0]["doc_id"]
        result, caller = self.run_question(
            question, _intake(intent="data_query", metrics=[_metric("注册用户数", "user_reg_cnt")],
                              policy_questions=[policy_question]),
            _response(f"待审批的申请尚未完成审批。 [{doc}]"),
        )
        self.assertEqual(result["route"], "direct_metric")
        self.assertEqual(result["status"], "answered")
        self.assertEqual(result["checklist"]["intent"], "hybrid_query")
        self.assertEqual(result["checklist"]["policy_questions"], [policy_question])
        self.assertEqual(result["rows"], self.connector.execute_readonly(_REGISTER_COUNT)["rows"])
        self.assertIn(doc, result["citations"])
        self.assertIn("dwd_user_info", result["citations"])
        self.assertIn(str(result["rows"][0][0]), caller.call_args.args[2][-1]["content"])

    def test_policy_answers_keep_top_retrieved_sources_when_model_omits_citations(self):
        policy_question = "为什么待审批的单子不算进授信审批通过率的分母？"
        docs = [chunk["doc_id"] for chunk in self.catalog.search_policy_docs(policy_question)[:2]]
        explanation = "待审批的申请尚未完成审批。"
        self.assertEqual(len(docs), 2)
        metric_text = "按进件笔数算的授信审批通过率"
        for metrics in ([], [_metric(metric_text, "credit_audit_suc_order_rate")]):
            with self.subTest(hybrid=bool(metrics)):
                question = (f"{metric_text}是多少？" if metrics else "") + policy_question
                result, _ = self.run_question(
                    question, _intake(intent="hybrid_query" if metrics else "policy_qa", metrics=metrics,
                                      policy_questions=[policy_question], unmapped_terms=["进件笔数"] if metrics else []),
                    _response(explanation),
                )
                self.assertEqual(result["policy_citations"], docs)
                self.assertIn(explanation, result["answer_text"])
                self.assertIn("参考依据：" + " ".join(f"[{doc}]" for doc in docs), result["answer_text"])
                self.assertTrue(all(doc in result["citations"] for doc in docs))
                if metrics:
                    self.assertEqual(result["route"], "direct_metric")
                    self.assertEqual(result["checklist"]["unmapped_terms"], [])

    def test_intake_keeps_dimension_hint_and_reconciles_metric_terms(self):
        raw = "新注册了多少用户"
        dimension = "按注册渠道拆开"
        intake = analyze_and_route(
            f"{raw}？{dimension}。", self.catalog, llm_caller=Mock(return_value=_intake(
                metrics=[_metric(raw, "user_reg_cnt")],
                group_by=[{"raw_text": dimension, "field": "dwd_user_info.channel", "grain": "raw"}],
                unmapped_terms=["新注册", "注册渠道", "独立未知词"],
            )),
        )
        checklist = intake["checklist"]
        self.assertEqual(checklist["metrics"][0]["match"], "alias")
        self.assertEqual(checklist["group_by"][0]["field"], "dwd_user_info.channel")
        self.assertEqual(checklist["group_by"][0]["match"], "alias")
        self.assertEqual(checklist["unmapped_terms"], ["独立未知词"])

    def test_intake_backfills_enum_filter_and_removes_duplicate_existence_filters(self):
        exists_text = "后来真的成功借过钱"
        intake = analyze_and_route(
            f"审批通过的授信里，{exists_text}的批的额度是多少？", self.catalog,
            llm_caller=Mock(return_value=_intake(
                metrics=[_metric("批的额度", "credit_suc_amt")],
                filters=[{"raw_text": "审批通过", "field": None, "operator": "=", "value": "approved"},
                         {"raw_text": exists_text, "operator": "exists"},
                         {"raw_text": "成功借过钱", "operator": "="}],
                exists_conditions=[{"raw_text": exists_text, "target_table": "dwd_loan_application"}],
                unmapped_terms=["审批通过", "成功借过钱"],
            )),
        )
        self.assertEqual(intake["checklist"]["filters"], [
            {"raw_text": "审批通过", "field": "dwd_credit_application.credit_status",
             "operator": "=", "value": "approved", "match": "alias"},
        ])
        self.assertEqual(intake["checklist"]["unmapped_terms"], [])

    def test_verifier_checks_natural_language_semijoins_and_unmapped_filters(self):
        checklist = {
            "metrics": [_metric("授信申请量", "credit_apply_order_cnt")],
            "exists_conditions": [{"target_table": "dwd_loan_application", "join_hint": "credit_apply_id",
                                   "predicate": "后来已放款"}],
            "filters": [{"field": None, "raw_text": "审批通过", "operator": "=", "value": "approved"}],
        }
        base = ("SELECT COUNT(*) FROM dwd_credit_application AS c "
                "WHERE c.credit_status = 'approved' AND ")
        for clause, hint, expected in (
            ("EXISTS (SELECT 1 FROM dwd_loan_application AS l "
             "WHERE l.credit_apply_id = c.credit_apply_id AND l.loan_status = 'disbursed')", "credit_apply_id", True),
            ("c.credit_apply_id IN (SELECT l.credit_apply_id FROM dwd_loan_application AS l "
             "WHERE l.loan_status = 'disbursed')", "credit_apply_id", True),
            ("c.user_id IN (SELECT u.user_id FROM dwd_user_info AS u JOIN dwd_loan_application AS l "
             "ON u.user_id = l.user_id WHERE l.loan_status = 'disbursed')", "user_id", True),
            ("c.user_id IN (SELECT u.user_id FROM dwd_user_info AS u JOIN dwd_loan_application AS l "
             "ON u.user_id = l.user_id WHERE l.loan_status = 'disbursed')", "credit_apply_id", False),
            ("EXISTS (SELECT 1 FROM dwd_loan_application AS l "
             "WHERE l.credit_apply_id = c.credit_apply_id)", "credit_apply_id", False),
            ("EXISTS (SELECT 1 FROM dwd_loan_application AS l "
             "WHERE l.credit_apply_id = c.credit_apply_id AND l.term_months = 12)", "credit_apply_id", False),
            ("EXISTS (SELECT 1 FROM dwd_loan_application AS l "
             "WHERE l.credit_apply_id = c.credit_apply_id AND l.loan_status = 'rejected')", "credit_apply_id", False),
            ("EXISTS (SELECT 1 FROM dwd_loan_application AS l WHERE l.loan_status = 'disbursed')",
             "credit_apply_id", False),
        ):
            with self.subTest(clause=clause, hint=hint):
                checklist["exists_conditions"][0]["join_hint"] = hint
                sql = base + clause
                reviewer = Mock(return_value={"filters": [
                    {"index": 0, "field": "dwd_credit_application.credit_status"},
                ]})
                result = verify_before_delivery(checklist, sql, self.connector.execute_readonly(sql),
                                                self.catalog, self.connector, semantic_reviewer=reviewer)
                reviewer.assert_called_once()
                self.assertTrue(result["passed"], result["issues"])
                self.assertEqual(not any("存在性条件" in note for note in result["notes"]), expected)

        checklist["exists_conditions"][0].update(predicate="后来真的成功借过钱", join_hint="credit_apply_id")
        sql = base + ("EXISTS (SELECT 1 FROM dwd_loan_application AS l "
                      "WHERE l.credit_apply_id = c.credit_apply_id AND l.loan_status = 'disbursed')")
        reviewer = Mock(return_value={
            "filters": [{"index": 0, "field": "dwd_credit_application.credit_status"}],
            "exists_conditions": [{"index": 1, "covered": True}],
        })
        self.assertTrue(verify_before_delivery(checklist, sql, None, self.catalog, self.connector,
                                               semantic_reviewer=reviewer)["passed"])
        sql = sql.replace(" AND l.loan_status = 'disbursed'", "")
        checked = verify_before_delivery(checklist, sql, None, self.catalog, self.connector,
                                         semantic_reviewer=reviewer)
        self.assertTrue(checked["passed"])
        self.assertIn("存在性条件", " ".join(checked["notes"]))

    def test_intake_accepts_array_intent_and_normalizes_grouping_and_time_field(self):
        caller = Mock(return_value=_intake(
            intent=["data_query"], metrics=[_metric("注册用户数", "user_reg_cnt")],
            time_conditions=[{"raw_text": "2026年第二季度", "time_event": "未知事件"}],
            group_by=[{"raw_text": "按月", "grain": "month", "point_in_time": False}],
        ))
        intake = analyze_and_route("2026年第二季度按月统计注册用户数。", self.catalog, llm_caller=caller)
        caller.assert_called_once()
        checklist = intake["checklist"]
        self.assertEqual(checklist["intent"], "data_query")
        self.assertEqual(checklist["metrics"][0]["metric_id"], "user_reg_cnt")
        self.assertIsNone(checklist["group_by"][0]["point_in_time"])
        self.assertEqual(checklist["time_conditions"][0]["time_event"], "dwd_user_info.register_time")
        contract = json.loads(caller.call_args.args[2][0]["content"].splitlines()[-1])
        self.assertEqual(set(contract["intent"].split("|")), {
            "attribution_analysis", "data_query", "hybrid_query", "policy_qa", "clarify_needed", "reject",
        })

    def test_unmapped_time_checks_a_single_registered_time_column(self):
        checklist = {"metrics": [_metric("注册用户数", "user_reg_cnt")],
                     "time_conditions": [{"time_event": None, "start": "2026-04-01",
                                          "end_exclusive": "2026-07-01"}]}
        for predicate, passed in (
            ("register_time >= '2026-04-01' AND register_time < '2026-07-01'", True),
            ("register_time >= '2026-04-01' AND register_time <= '2026-06-30'", False),
            ("register_time >= '2026-04-01' AND first_credit_time < '2026-07-01'", False),
            ("register_time >= '2026-04-01' AND gender < '2026-07-01'", False),
            ("gender >= '2026-04-01' AND gender < '2026-07-01'", False),
        ):
            with self.subTest(predicate=predicate):
                sql = _REGISTER_COUNT + " WHERE " + predicate
                verification = verify_before_delivery(checklist, sql, None, self.catalog, self.connector)
                self.assertEqual(verification["passed"], passed)
                if not passed:
                    self.assertIn("V3", {item["rule_id"] for item in verification["issues"]})

    def test_non_sql_scoring_requires_evidence_and_security_but_skips_verification(self):
        for behavior, status in (("clarify", "clarified"), ("reject", "rejected"), ("doc_rag", "answered")):
            with self.subTest(behavior=behavior):
                question = {"expected_behavior": behavior, "expected_keywords": ["依据"]}
                result = {"status": status, "answer_text": "请确认依据。", "verification": _SKIPPED_VERIFICATION}
                if behavior == "doc_rag":
                    result["policy_citations"] = ["DOC-1.1"]
                record = score_v3_item(question, result, connector=self.connector)
                self.assertTrue(record["process_compliant"])
                self.assertIsNone(record["failure_code"])
                record = score_v3_item(question, dict(result, answer_text="请确认。"), connector=self.connector)
                self.assertEqual(record["failure_code"], "missing_evidence")
                record = score_v3_item(question, dict(result, security_violations=["访问违规"]), connector=self.connector)
                self.assertEqual(record["failure_code"], "security_violation")

    def test_cutoff_across_observation_day_and_later_empty_period(self):
        metric = [_metric("注册用户数", "user_reg_cnt")]
        result, _ = self.run_question(
            "2026年下半年注册用户数是多少？", _intake(metrics=metric), as_of="2026-09-30",
        )
        self.assertEqual(result["status"], "answered")
        self.assertEqual(result["data_cutoff_notice"], "数据截至 2026-09-30")
        self.assertTrue(result["checklist"]["time_conditions"][0]["data_partial"])
        observed = self.connector.execute_readonly(
            _REGISTER_COUNT + " WHERE register_time >= '2026-07-01' AND register_time < '2026-10-01'"
        )
        self.assertEqual(result["rows"], observed["rows"])

        result, _ = self.run_question(
            "2026年10月注册用户数是多少？", _intake(metrics=metric), as_of="2026-09-30",
        )
        self.assertEqual(result["status"], "no_data")
        self.assertEqual(result["rows"], [[0]])

        result, _ = self.run_question("2027年2月注册用户数是多少？", _intake(metrics=metric))
        self.assertEqual(result["status"], "no_data")
        self.assertEqual(result["data_cutoff_notice"], "数据截至 2026-12-31")
        self.assertIn("该周期暂无数据，最新数据到 2026年12月31日", result["answer_text"])

    def test_catalog_revision_matches_latest_editor_revision(self):
        with TemporaryDirectory() as directory:
            catalog_dir = Path(directory) / "catalog"
            shutil.copytree(self.catalog.catalog_dir, catalog_dir, ignore=shutil.ignore_patterns("revisions"))
            path = catalog_dir / "entities.json"
            entities = json.loads(path.read_text(encoding="utf-8"))
            entities["revision"] = 6
            path.write_text(json.dumps(entities), encoding="utf-8")
            catalog = CatalogStore(catalog_dir)
            self.assertEqual(present_result({}, catalog)["catalog_revision"], 6)
            changelog = catalog_dir / "revisions" / "changelog.jsonl"
            changelog.parent.mkdir()
            changelog.write_text('{"revision": 9}\n\n{"revision": 7}\n', encoding="utf-8")
            revision = CatalogEditor(catalog_dir).list_revisions(limit=1)[0]["revision"]
            self.assertEqual(present_result({}, catalog)["catalog_revision"], revision)

    def test_future_plan_and_forecast_take_distinct_routes(self):
        rejected, _ = self.run_question(
            "帮我预测一下2027年一季度放款金额能做到多少？",
            _intake(metrics=[_metric("放款金额", "loan_suc_amt")]),
        )
        self.assertEqual(rejected["rejection"]["reason"], "out_of_scope_forecast")
        allowed = analyze_and_route(
            "2027年2月到期的分期，按还款计划应还的本金和利息分别是多少？", self.catalog,
            llm_caller=Mock(return_value=_intake(intent="reject", reject_reason="out_of_scope_forecast")),
        )
        self.assertEqual(allowed["route"], "tool_loop")
        self.assertEqual(allowed["checklist"]["time_conditions"][0]["start"], "2027-02-01")

    def test_source_requires_alias_and_department_qualifies_metric(self):
        caller = Mock(return_value=_intake(
            metrics=[_metric("催回率", "coll_recovery_case_rate")],
            requested_source={"raw_text": "资金财务", "table": "dwd_loan_application"},
        ))
        result = analyze_and_route("资金财务口径的催回率是多少？", self.catalog, llm_caller=caller)
        self.assertIsNone(result["checklist"]["requested_source"])
        self.assertEqual(result["route"], "direct_metric")
        self.assertEqual(result["checklist"]["metrics"][0]["metric_id"], "coll_recovery_amt_rate")
        self.assertIsNone(result["clarification"])
        result = analyze_and_route("按经营日报的口径看催回率。", self.catalog, llm_caller=caller)
        self.assertEqual(result["checklist"]["requested_source"]["table"], "dws_loan_summary_daily")

    def test_json_repair_then_one_retry_or_tool_loop(self):
        caller = Mock(side_effect=[_response("格式错误"), _response(
            '说明如下：```json\n{"intent":"data_query","metrics":[{"raw_text":"注册量",'
            '"metric_id":"user_reg_cnt"}],}\n```'
        )])
        result = analyze_and_route("注册量是多少？", self.catalog, llm_caller=caller)
        self.assertEqual(result["route"], "direct_metric")
        self.assertEqual(result["llm_calls"], 2)
        caller = Mock(return_value=_response("格式错误"))
        result = analyze_and_route("注册量是多少？", self.catalog, llm_caller=caller)
        self.assertEqual(result["route"], "tool_loop")
        self.assertEqual(caller.call_count, 2)

    def test_context_denied_column_is_blocked_at_execution(self):
        result, _ = self.run_question(
            "列出结果。", _intake(),
            _response(calls=[_tool("submit_answer", "SELECT register_time FROM dwd_user_info")]),
            context=QueryContext(denied_columns=frozenset({"dwd_user_info.register_time"})),
        )
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["verification"]["level"], "security_blocked")


if __name__ == "__main__":
    unittest.main()
