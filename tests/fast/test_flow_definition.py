"""执行链路定义、实时记录与历史隔离测试。"""
import inspect
import json
import sqlite3
import unittest
from collections import deque
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import flow_definition as flow
from engine import tool_loop


class FlowDefinitionTests(unittest.TestCase):
    def test_definition_covers_required_nodes_and_live_budgets(self):
        definition = flow.get_flow_definition()
        nodes = {node["id"]: node for node in definition["nodes"]}
        self.assertEqual(set(nodes), set(
            "ask time guard split map recheck omit supp ambig route compile exec dcheck decide tool submit verify "
            "review fallback psearch pread present attr_ctx attr_decide attr_verify rewrite vqa chart".split()
        ))
        self.assertEqual(definition["version"], "3.0")
        self.assertEqual({item["id"] for item in definition["end_states"]},
                         {"verified", "no_data", "unverified", "clarify", "rejected", "error"})
        self.assertEqual(nodes["attr_ctx"]["actor"], "程序")
        self.assertEqual(nodes["attr_decide"]["actor"], "模型")
        self.assertEqual(nodes["attr_verify"]["actor"], "程序")
        self.assertTrue(all(node["rule"] and node["purpose"] and node["input"] and node["output"]
                            for node in nodes.values()))
        lane_ids = {lane["id"] for lane in definition["swimlanes"]}
        self.assertTrue(all(node["swimlane"] in lane_ids for node in nodes.values()))
        self.assertEqual(len({(node["x"], node["y"]) for node in nodes.values()}), len(nodes))
        budgets = definition["budgets"]
        params = inspect.signature(tool_loop.run_tool_loop).parameters
        self.assertEqual(budgets["main_rounds"], params["max_main_steps"].default)
        self.assertEqual(budgets["verify_retries"], params["max_verify_retries"].default)
        self.assertEqual(budgets["main_soft_seconds"], params["soft_timeout_sec"].default)
        self.assertEqual(budgets["main_tokens"], tool_loop._MAX_TOTAL_TOKENS)
        with patch.object(flow, "QUESTION_TIMEOUT_SECONDS", 36), patch.object(flow, "ATTRIBUTION_MAX_ROUNDS", 9):
            updated = flow.get_flow_definition()
            self.assertEqual(updated["budgets"]["question_seconds"], 36)
            self.assertEqual(updated["budgets"]["attribution_rounds"], 9)
            self.assertIn("36 秒", next(node["rule"] for node in updated["nodes"] if node["id"] == "ask"))
        self.assertEqual(len({edge["id"] for edge in flow.EDGES}), len(flow.EDGES))
        self.assertEqual({edge["from"] for edge in flow.EDGES if edge["style"] == "reject"},
                         {"guard", "recheck", "exec", "dcheck", "tool", "submit", "verify", "fallback",
                          "attr_ctx", "attr_verify"})
        definition["edges"][0]["condition"] = "修改副本"
        self.assertNotEqual(definition["edges"][0], flow.get_flow_definition()["edges"][0])

    def test_every_registered_transition_can_be_recorded(self):
        paths = {"ask": []}
        queue = deque(["ask"])
        while queue:
            node = queue.popleft()
            for edge in flow.EDGES:
                if edge["from"] == node and edge["to"] not in paths and edge["style"] != "reject":
                    paths[edge["to"]] = [*paths[node], edge]
                    queue.append(edge["to"])
        ends = {item["id"] for item in flow.get_flow_definition()["end_states"]}
        for edge in flow.EDGES:
            with self.subTest(edge=edge["id"]):
                recorder = flow.FlowRecorder(config={})
                for part in [*paths[edge["from"]], edge]:
                    recorder.record_step(part["from"], exit_edge=part["id"])
                if edge["to"] in ends:
                    recorder.finish(edge["to"])
                else:
                    recorder.record_step(edge["to"])
                self.assertFalse(recorder.flow_trace["incomplete"])

    def test_real_time_visits_and_unregistered_transitions(self):
        recorder = flow.FlowRecorder(config={})
        seq = recorder.start_step("ask", input_summary=["收到查询"], raw_input={"query": "原始输入"})
        recorder.finish_step(seq, exit_edge="ask_to_time", elapsed_ms=7, output_summary=["已接收"])
        recorder.record_step("time", checks=[{"rule": "时间可识别", "passed": True, "actual": "已找到区间"}])
        recorder.record_step("verify", exit_edge="verify_to_decide")
        recorder.record_step("decide", exit_edge="decide_to_submit")
        recorder.record_step("submit", exit_edge="submit_to_verify")
        recorder.record_step("verify", exit_edge="verify_to_present")
        recorder.record_step("present", exit_edge="present_to_verified")
        trace = recorder.finish("verified")
        self.assertEqual(trace["end"], "verified")
        self.assertTrue(trace["incomplete"])
        self.assertEqual(trace["incomplete_reason"], "链路记录不完整")
        self.assertEqual([step["seq"] for step in trace["steps"]], list(range(1, 8)))
        self.assertEqual([step["visit"] for step in trace["steps"] if step["node_id"] == "verify"], [1, 2])
        self.assertIsNone(trace["steps"][1]["exit_edge"])
        self.assertEqual(trace["steps"][0]["elapsed_ms"], 7)
        self.assertEqual(trace["steps"][0]["detail_ref"], "1")
        self.assertEqual(recorder.step_details["1"]["raw_input"]["query"], "原始输入")

    def test_parallel_fork_and_join_validate_actual_predecessors(self):
        for wrong in (False, True):
            with self.subTest(wrong=wrong):
                recorder = flow.FlowRecorder(config={})
                prefix = "ask time guard split map recheck omit ambig route".split()
                for left, right in zip(prefix, prefix[1:]):
                    recorder.record_step(left, exit_edge=f"{left}_to_{right}")
                route = recorder.record_step("route", exit_edge=["route_to_compile", "route_to_psearch"])
                compile_seq = recorder.start_step("compile", branch="数据", previous_seq=route)
                search_seq = recorder.start_step("psearch", branch="制度", previous_seq=compile_seq if wrong else route)
                recorder.finish_step(compile_seq, exit_edge="compile_to_exec")
                recorder.record_step("exec", branch="数据", exit_edge="exec_to_dcheck")
                data_end = recorder.record_step("dcheck", branch="数据", exit_edge="dcheck_to_pread")
                recorder.finish_step(search_seq, exit_edge="psearch_to_pread")
                recorder.record_step("pread", branch="制度", previous_seq=[search_seq, data_end], exit_edge="pread_to_present")
                recorder.record_step("present", branch="制度", exit_edge="present_to_verified")
                trace = recorder.finish("verified")
                self.assertEqual(trace["incomplete"], wrong)
                self.assertEqual(trace["steps"][-2]["previous_seq"], [search_seq, data_end])

    def test_truncation_and_redaction_apply_to_summary_and_details(self):
        recorder = flow.FlowRecorder(config={}, sensitive_terms=["private_label"], secrets=["configuredKey77"])
        raw_text = "原" * 2_500
        recorder.record_step("ask", input_summary=raw_text, output_summary=[raw_text], raw_output={"text": raw_text})
        recorder.record_step("time", input_summary="private_label=restrictedValue",
                             raw_input={"private_label": "restrictedValue", "password": "plainValue",
                                        "query": "api_key=inlineValue", "authorization": "Bearer dangerous-token"},
                             raw_output={"columns": ["Private_Label"], "rows": [["positionalSecret"]]},
                             prompt="sk-Abc123456789", model_reply="收到 configuredKey77。")
        step = recorder.flow_trace["steps"][0]
        self.assertLessEqual(len(step["input_summary"].encode()), 4_000)
        self.assertLessEqual(len(json.dumps(step["output_summary"], ensure_ascii=False).encode()), 4_000)
        self.assertIn("已截断", step["input_summary"])
        self.assertEqual(recorder.step_details["1"]["raw_output"]["text"], raw_text)
        serialized = json.dumps([recorder.flow_trace, recorder.step_details], ensure_ascii=False)
        for secret in ("private_label", "restrictedValue", "plainValue", "inlineValue", "dangerous-token",
                       "positionalSecret", "Abc123456789", "configuredKey77"):
            self.assertNotIn(secret, serialized)
        self.assertIn("已脱敏", serialized)
        for index in range(80):
            recorder.record_step("time", input_summary=raw_text, output_summary=raw_text, raw_input=index)
        result = recorder.flow_trace
        self.assertTrue(result["truncated"])
        self.assertLess(len(json.dumps(result, ensure_ascii=False).encode()), 100_000)
        self.assertLess(len(json.dumps(result).encode()), 100_000)
        self.assertEqual(recorder.step_details["82"]["raw_input"], 79)

    def test_store_caps_history_and_eval_mode_never_touches_disk(self):
        with TemporaryDirectory() as directory:
            runtime = Path(directory) / "runtime"
            store = flow.FlowTraceStore(runtime)
            evaluation = flow.FlowRecorder(eval_mode=True, config={})
            evaluation.record_step("ask", raw_input={"query": "仅内存"})
            store.save(evaluation)
            self.assertFalse(runtime.exists())
            self.assertEqual(store.get_step_details(evaluation.trace_id, 1)["raw_input"]["query"], "仅内存")
            isolated = flow.FlowRecorder(config={})
            isolated.summarize(is_blind_or_eval=True)
            store.save(isolated)
            self.assertIs(store.get_record(isolated.trace_id)["is_blind_or_eval"], True)
            self.assertFalse(runtime.exists())
            store.clear_eval()
            self.assertIsNone(store.get_trace(evaluation.trace_id))

            for index in range(201):
                recorder = flow.FlowRecorder(trace_id=f"request-{index:03}", config={})
                recorder.record_step("ask", raw_input=index, exit_edge="ask_to_time")
                recorder.record_step("time", exit_edge="time_to_guard")
                recorder.record_step("guard", exit_edge="guard_to_present_rejected")
                recorder.record_step("present", exit_edge="present_to_rejected")
                recorder.finish("rejected")
                store.save(recorder)
            with closing(sqlite3.connect(store.path)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM traces").fetchone()[0], 200)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM details").fetchone()[0], 200)
            self.assertIsNone(store.get_trace("request-000"))
            self.assertEqual(store.get_trace("request-001")["end"], "rejected")
            reopened = flow.FlowTraceStore(runtime)
            self.assertEqual(reopened.get_step_details("request-200", 1)["raw_input"], 200)
            self.assertEqual(reopened.get_definition("request-200")["version"], flow.FLOW_DEFINITION_VERSION)
            with patch.object(flow, "FLOW_DEFINITION_VERSION", "999"):
                self.assertEqual(reopened.get_trace("request-200")["definition_notice"], "程序已更新")
            prior = {path: path.stat().st_mtime_ns for path in runtime.rglob("*")}
            store.save(evaluation, eval_mode=True)
            self.assertEqual(prior, {path: path.stat().st_mtime_ns for path in runtime.rglob("*")})
            self.assertIsNone(store.get_trace("../private"))

    def test_twenty_steps_finish_well_within_recording_budget(self):
        start = perf_counter()
        recorder = flow.FlowRecorder(config={})
        for node in ("ask time guard split map recheck omit supp map recheck omit ambig route decide "
                     "tool decide submit verify review verify").split():
            recorder.record_step(node, input_summary=["当前输入"], output_summary=["已处理"], raw_output={"value": 7})
        trace = recorder.flow_trace
        elapsed_ms = (perf_counter() - start) * 1000
        self.assertFalse(trace["incomplete"])
        self.assertEqual(len(trace["steps"]), 20)
        self.assertLess(elapsed_ms, 25, f"记录耗时 {elapsed_ms:.2f} 毫秒")
