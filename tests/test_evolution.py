# -*- coding: utf-8 -*-
"""Tests for trajectories, feedback classification and session integration."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent.agent_factory import ModelsBundle, Runtime
from agent.config import DEFAULT_DICTIONARY_DIR, DEFAULT_SKILLS_DIR, Settings
from agent.evolution import (
    TrajectoryStore,
    build_trace,
    classify_feedback,
    make_trace_id,
)
from agent.session import SessionManager
from tests.fakes import FakeChatModel


class FeedbackTests(unittest.TestCase):
    def test_classify(self) -> None:
        self.assertEqual(classify_feedback("好的，谢谢")[0], "accepted")
        self.assertEqual(classify_feedback("ok")[0], "accepted")
        self.assertEqual(
            classify_feedback("不对，毛利率应该除以营业收入")[0],
            "corrected",
        )
        self.assertEqual(classify_feedback("重新生成一版")[0], "reasked")
        self.assertEqual(classify_feedback("再帮我总结另一份合同")[0], "none")

    def test_trajectory_store_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TrajectoryStore(Path(tmp))
            trace = build_trace(
                trace_id=make_trace_id(),
                session_id="s1",
                goal="总结附件",
                route={"mode": "complex", "need_search": False},
                subagent_calls=[{"agent": "knowledge", "ok": True}],
                cost={"tokens_in": 10, "tokens_out": 20, "wall_ms": 5},
            )
            store.record_trace(trace)
            store.record_feedback(
                trace["trace_id"],
                "corrected",
                correction="不对",
                session_id="s1",
            )
            traces = store.read_traces()
            self.assertEqual(len(traces), 1)
            self.assertEqual(traces[0]["route"]["mode"], "complex")
            self.assertEqual(traces[0]["subagent_calls"][0]["agent"], "knowledge")
            feedback = store.read_feedback()
            self.assertEqual(feedback[0]["feedback"], "corrected")
            self.assertEqual(feedback[0]["trace_id"], trace["trace_id"])


class SessionTrajectoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        settings = Settings(
            data_dir=Path(self.tmp.name),
            dictionary_dir=DEFAULT_DICTIONARY_DIR,
            skills_dir=DEFAULT_SKILLS_DIR,
        )
        self.runtime = Runtime(settings)
        self.classifier = FakeChatModel(
            "fake-classifier",
            structured=[
                {"mode": "simple", "need_search": False, "confidence": 0.9, "reason": "普通"},
                {"mode": "simple", "need_search": False, "confidence": 0.9, "reason": "普通"},
            ],
        )
        self.standard = FakeChatModel("fake-standard", replies=["好的，已记住。", "明白了。"])
        self.runtime.models = ModelsBundle(
            fast=FakeChatModel("fake-fast"),
            standard=self.standard,
            strong=FakeChatModel("fake-strong"),
            classifier=self.classifier,
            prefetch=None,
        )
        self.manager = SessionManager(self.runtime)
        self.session = self.manager.create_session()

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_turn_records_trace_feedback_and_memory(self) -> None:
        events = []
        async for event in self.session.run_turn(
            "请记住，以后默认用中文回答，并总结会议纪要时用标准模板",
        ):
            events.append(event)
        traces = self.runtime.trajectories.read_traces()
        self.assertEqual(len(traces), 1)
        trace = traces[0]
        self.assertEqual(trace["session_id"], self.session.id)
        self.assertIn("默认用中文", trace["goal"])
        self.assertEqual(trace["route"]["mode"], "simple")
        self.assertIn("wall_ms", trace["cost"])

        memories = self.runtime.memory.list_memories(status="active")
        self.assertTrue(
            any("标准模板" in m["content"] or "中文回答" in m["content"] for m in memories),
        )

        # Second turn expresses a correction → feedback recorded for trace #1.
        async for _ in self.session.run_turn("不对，你理解错了，应该用精简模板"):
            pass
        traces = self.runtime.trajectories.read_traces()
        self.assertEqual(len(traces), 2)
        feedback = self.runtime.trajectories.read_feedback()
        self.assertEqual(feedback[0]["trace_id"], trace["trace_id"])
        self.assertEqual(feedback[0]["feedback"], "corrected")
        # Correction gets captured to memory.
        corrections = [
            m for m in self.runtime.memory.list_memories()
            if m["type"] == "correction"
        ]
        self.assertTrue(corrections)

        # Persisted state.json still reloads.
        reloaded = SessionManager(self.runtime).get_session(self.session.id)
        self.assertIsNotNone(reloaded)
        self.assertEqual(len(reloaded.transcript), 4)


if __name__ == "__main__":
    unittest.main()
