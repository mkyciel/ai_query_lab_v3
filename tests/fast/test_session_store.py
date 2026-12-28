from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event
from time import monotonic
from unittest.mock import Mock, patch

from session_store import (
    SessionStore, apply_clarification_choice, preserve_user_confirmed,
    previous_unverified_notice, rewrite_followup_question,
)


class SessionStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "runtime" / "sessions.db"
        self.store = SessionStore(self.path)

    def test_recently_updated_sessions_survive_eviction_and_clear(self):
        oldest = self.store.create_or_append_turn(turn={"question": "原有会话"})
        evicted = self.store.create_or_append_turn(turn={"question": "即将淘汰"})
        for index in range(198):
            self.store.create_or_append_turn(turn={"question": f"查询 {index}"})
        first_update = self.store.create_or_append_turn(oldest["session_id"], {"question": "继续旧会话"})
        newest = self.store.create_or_append_turn(turn={"question": "最新会话"})

        reopened = SessionStore(self.path)
        sessions = reopened.list_sessions()
        self.assertEqual(len(sessions), 200)
        self.assertEqual(sessions[:2], [newest, first_update])
        self.assertEqual(first_update["title"], "原有会话")
        self.assertEqual(len(first_update["turns"]), 2)
        self.assertIsNone(reopened.get_session(evicted["session_id"]))
        self.assertTrue(reopened.delete_session(newest["session_id"]))
        self.assertFalse(reopened.delete_session(newest["session_id"]))
        self.assertEqual(reopened.clear_all_sessions(), 199)
        self.assertEqual(reopened.list_sessions(), [])
        with closing(sqlite3.connect(self.path)) as database:
            self.assertEqual(database.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_eval_mode_does_not_connect_or_write(self):
        with patch("session_store.sqlite3.connect", side_effect=AssertionError("评测不应连接数据库")):
            transient = self.store.create_or_append_turn("临时", {"question": "评测问题"}, eval_mode=True)
            self.assertEqual(transient["turns"][0]["question"], "评测问题")
            self.assertEqual(self.store.list_sessions(eval_mode=True), [])
            self.assertIsNone(self.store.get_session("临时", eval_mode=True))
            self.assertFalse(self.store.delete_session("临时", eval_mode=True))
            self.assertEqual(self.store.clear_all_sessions(eval_mode=True), 0)
        self.assertFalse(self.path.parent.exists())
        saved = self.store.create_or_append_turn("会话", {"question": "线上问题"})
        transient = self.store.create_or_append_turn("会话", {"question": "评测问题"}, eval_mode=True)
        self.assertEqual(len(transient["turns"]), 1)
        self.assertEqual(self.store.get_session("会话"), saved)

    def test_concurrent_append_and_in_place_update(self):
        barrier = Barrier(12)

        def append(number):
            barrier.wait()
            return SessionStore(self.path).create_or_append_turn(
                "会话", {"question": f"追问 {number}", "turn_id": f"t{number}"},
            )

        with ThreadPoolExecutor(max_workers=12) as executor:
            list(executor.map(append, range(12)))
        saved = self.store.create_or_append_turn("会话", {"question": "请确认口径", "status": "clarified"})
        turn_id = saved["turns"][-1]["turn_id"]
        updated = self.store.create_or_append_turn("会话", {"turn_id": turn_id, "status": "answered"})
        self.assertEqual(len(updated["turns"]), 13)
        self.assertEqual(updated["turns"][-1]["question"], "请确认口径")
        self.assertEqual(updated["turns"][-1]["status"], "answered")
        self.assertEqual(len({turn["turn_id"] for turn in updated["turns"]}), 13)


class ClarificationTests(unittest.TestCase):
    def setUp(self):
        self.metric_conflict = {
            "raw_text": "展示数值", "ambiguity_type": "metric_conflict", "conflict_group": "数值口径",
            "candidates": [{"metric_id": "sample_a"}, {"metric_id": "sample_b"}],
        }
        self.time_conflict = {
            "raw_text": "某月", "ambiguity_type": "time_field_conflict", "conflict_group": "事件来源",
            "candidates": [{"field": "sample.began"}, {"field": "sample.ended"}],
        }
        self.turn = {
            "turn_id": "t1", "status": "clarified",
            "checklist": {
                "intent": "clarify_needed",
                "metrics": [
                    {"id": "m1", "raw_text": "展示数值", "metric_id": "sample_a"},
                    {"id": "m2", "raw_text": "其他数值", "metric_id": "sample_c"},
                ],
                "time_conditions": [{"raw_text": "某月", "time_event": None, "start": "2025-01-01"}],
                "ambiguities": [self.metric_conflict, self.time_conflict],
            },
        }

    def test_metric_and_time_choices_resolve_in_place_without_model(self):
        with patch("session_store.call_before", side_effect=AssertionError("澄清点选不应调用模型")):
            first = apply_clarification_choice(self.turn, {"metric_id": "sample_b"})
            final = apply_clarification_choice(first, {"field": "sample.ended"})
        self.assertEqual(first["checklist"]["ambiguities"], [self.time_conflict])
        self.assertEqual(final["checklist"]["ambiguities"], [])
        self.assertIsNone(final["pending_ambiguity"])
        self.assertEqual(final["turn_id"], "t1")
        self.assertEqual(final["checklist"]["intent"], "data_query")
        self.assertEqual(final["checklist"]["metrics"][0]["metric_id"], "sample_b")
        self.assertIs(final["checklist"]["metrics"][0]["user_confirmed"], True)
        condition = final["checklist"]["time_conditions"][0]
        self.assertEqual(condition["time_event"], "sample.ended")
        self.assertEqual(condition["start"], "2025-01-01")
        self.assertIs(condition["user_confirmed"], True)
        self.assertEqual(self.turn["checklist"]["metrics"][0]["metric_id"], "sample_a")
        self.assertEqual(len(self.turn["checklist"]["ambiguities"]), 2)

    def test_time_event_and_unknown_choice(self):
        result = apply_clarification_choice(self.turn, {"time_event": "sample.began"})
        self.assertEqual(result["checklist"]["time_conditions"][0]["time_event"], "sample.began")
        with self.assertRaises(ValueError):
            apply_clarification_choice(self.turn, {"metric_id": "not_offered"})
        with self.assertRaises(ValueError):
            apply_clarification_choice(self.turn, {"metric_id": "sample_b", "id": "m2"})

    def test_mapping_cannot_override_locks_and_pending_conflicts_stay(self):
        first = apply_clarification_choice(self.turn, {"metric_id": "sample_b"})
        final = apply_clarification_choice(first, {"time_event": "sample.ended"})
        unrelated = dict(self.metric_conflict, raw_text="其他数值", conflict_group="其他口径")
        mapped = {
            "intent": "clarify_needed",
            "metrics": [
                {"id": "m2", "raw_text": "其他数值", "metric_id": "sample_c"},
                {"id": "m1", "raw_text": "展示数值", "metric_id": "sample_a", "match": "inferred"},
            ],
            "time_conditions": [{"raw_text": "某月", "time_event": "sample.began", "end_exclusive": "2025-02-01"}],
            "ambiguities": [self.metric_conflict, self.time_conflict, unrelated],
        }
        partially_restored = preserve_user_confirmed(mapped, first["checklist"])
        self.assertEqual(partially_restored["ambiguities"], [self.time_conflict, unrelated])

        restored = preserve_user_confirmed(mapped, final["checklist"])
        self.assertEqual([item["metric_id"] for item in restored["metrics"]], ["sample_c", "sample_b"])
        self.assertEqual(restored["metrics"][1]["match"], "exact")
        self.assertEqual(restored["time_conditions"][0]["time_event"], "sample.ended")
        self.assertEqual(restored["time_conditions"][0]["end_exclusive"], "2025-02-01")
        self.assertEqual(restored["ambiguities"], [unrelated])
        self.assertEqual(mapped["metrics"][1]["metric_id"], "sample_a")

    def test_missing_mapped_target_is_restored(self):
        confirmed = apply_clarification_choice(self.turn, {"metric_id": "sample_b"})["checklist"]
        restored = preserve_user_confirmed({"metrics": []}, confirmed)
        self.assertEqual(restored["metrics"][0]["metric_id"], "sample_b")
        self.assertIs(restored["metrics"][0]["user_confirmed"], True)

    def test_previous_unverified_notice_checks_last_turn_only(self):
        notice = "提示：上一个答案未核实，本次追问基于上一轮提问条件继续，请留意核对。"
        for turn in ({"verification_badge": "答案未核实"}, {"status": "unverified_fallback"}):
            self.assertEqual(previous_unverified_notice({"turns": [turn]}), notice)
            self.assertIsNone(previous_unverified_notice({"turns": [turn, {"verification_badge": "已核实"}]}))
        self.assertIsNone(previous_unverified_notice({"turns": []}))


class FollowupRewriteTests(unittest.TestCase):
    def setUp(self):
        self.session = {"turns": [
            {
                "question": f"旧轮 {number}", "rewritten_question": f"独立问句 {number}",
                "status": "answered", "rows": ["完整表格"], "tool_trace": ["详细轨迹"],
                "result_summary": {"row_count": 90, "rows": ["隐藏的原始表格"]},
                "checklist": {
                    "metrics": [{"metric_id": "sample_total", "long_log": "隐藏的长日志"}],
                    "time_conditions": [{"start": "2025-01-01", "end_exclusive": "2026-01-01"}],
                    "group_by": [{"grain": "year"}], "filters": [{"value": "甲类"}],
                },
            } for number in range(5)
        ]}

    def test_one_compact_call_for_followup(self):
        llm = Mock(return_value={"content": '{"is_followup": true, "standalone_question": "查看 2025 年的月趋势"}'})
        result = rewrite_followup_question("改按月", self.session, llm_caller=llm, config={"timeout_seconds": 30})
        self.assertEqual(result, {"is_followup": True, "standalone_question": "查看 2025 年的月趋势"})
        llm.assert_called_once()
        stage, _, messages = llm.call_args.args
        self.assertEqual(stage, "追问改写")
        settings = llm.call_args.kwargs
        self.assertEqual(settings["thinking_mode"], "disabled")
        self.assertEqual(settings["max_tokens"], 600)
        self.assertGreater(settings["config"]["timeout_seconds"], 0)
        self.assertLessEqual(settings["config"]["timeout_seconds"], 5)
        history = json.loads(messages[1]["content"])["history"]
        self.assertEqual([item["question"] for item in history], ["旧轮 2", "旧轮 3", "旧轮 4"])
        self.assertEqual(history[-1]["checklist"]["group_by"], [{"grain": "year"}])
        self.assertEqual(history[-1]["result_summary"], {"row_count": 90})
        for phrase in ("改成按 X", "换成按 X", "改按 X 看", "不得把上一轮分组维度",
                       "再按 X 拆", "里面按 X 分", "交叉看"):
            self.assertIn(phrase, messages[0]["content"])
        for hidden in ("完整表格", "详细轨迹", "隐藏的原始表格", "隐藏的长日志"):
            self.assertNotIn(hidden, messages[1]["content"])

    def test_first_turn_and_button_skip_rewrite(self):
        llm = Mock(side_effect=AssertionError("此入口不应调用模型"))
        expected = {"is_followup": False, "standalone_question": "查看明细"}
        self.assertEqual(rewrite_followup_question("查看明细", {}, llm_caller=llm), expected)
        self.assertEqual(rewrite_followup_question(
            "查看明细", self.session, clarification_choice={"metric_id": "sample"}, llm_caller=llm,
        ), expected)
        llm.assert_not_called()

    def test_new_topic_ignores_rewrite_and_invalid_responses_fall_back(self):
        llm = Mock(return_value={"content": '{"is_followup": false, "standalone_question": "错误继承的问句"}'})
        self.assertEqual(rewrite_followup_question("新的主题", self.session, llm_caller=llm),
                         {"is_followup": False, "standalone_question": "新的主题"})
        for payload in ('损坏的响应', '{"is_followup": "true", "standalone_question": "无效"}'):
            llm = Mock(return_value={"content": payload})
            result = rewrite_followup_question("原问题", self.session, llm_caller=llm)
            self.assertEqual(result, {"is_followup": False, "standalone_question": "原问题",
                                      "fallback_notice": "未关联上文，已按当前提问独立查询"})
            llm.assert_called_once()

    def test_default_timeout_returns_without_waiting_for_model(self):
        release = Event()
        llm = Mock(side_effect=lambda *args, **kwargs: release.wait(9))
        started = monotonic()
        try:
            result = rewrite_followup_question("继续", self.session, llm_caller=llm)
            elapsed = monotonic() - started
        finally:
            release.set()
        self.assertGreaterEqual(elapsed, 4.8)
        self.assertLess(elapsed, 7)
        self.assertEqual(result, {"is_followup": False, "standalone_question": "继续",
                                  "fallback_notice": "未关联上文，已按当前提问独立查询"})
        llm.assert_called_once()
