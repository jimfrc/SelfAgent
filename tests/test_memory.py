# -*- coding: utf-8 -*-
"""Tests for long-term memory store, capture rules and recall middleware."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agentscope.event import ReplyEndEvent, ReplyStartEvent
from agentscope.message import UserMsg

from agent.memory import (
    MemoryRecallMiddleware,
    MemoryStore,
    capture_turn,
    extract_candidates,
    format_memory_block,
)


class _Clock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now = self.now + timedelta(**kwargs)


class MemoryStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = _Clock()
        self.store = MemoryStore(
            Path(self.tmp.name) / "memory.sqlite",
            max_user_memories=3,
            candidate_ttl_days=14,
            active_ttl_days=90,
            recency_half_life_days=60,
            now_fn=self.clock,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_confidence_controls_initial_status(self) -> None:
        inferred = self.store.add_memory(
            content="用户可能喜欢简洁回答",
            confidence=0.6,
            source="agent_inferred",
        )
        self.assertEqual(inferred["status"], "candidate")
        stated = self.store.add_memory(
            content="用户要求以后默认用中文回答",
            type="preference",
            confidence=0.9,
            source="user_stated",
        )
        self.assertEqual(stated["status"], "active")
        # Candidates are not recalled until confirmed.
        hits = self.store.search("中文回答")
        self.assertTrue(any(h["id"] == stated["id"] for h in hits))
        self.assertFalse(any(h["id"] == inferred["id"] for h in hits))
        confirmed = self.store.confirm(inferred["id"])
        self.assertEqual(confirmed["status"], "active")

    def test_dedup_merge_and_supersede(self) -> None:
        first = self.store.add_memory(
            content="用户偏好用中文回答",
            type="preference",
            confidence=0.9,
            source="user_stated",
        )
        merged = self.store.add_memory(
            content="用户偏好用中文回答",
            type="preference",
            confidence=0.9,
            source="user_stated",
        )
        self.assertEqual(merged["id"], first["id"])
        self.assertEqual(merged["version"], 2)

        old = self.store.add_memory(
            content="项目口径按自然年统计",
            type="decision",
            confidence=0.9,
            source="user_stated",
        )
        new = self.store.add_memory(
            content="项目口径改按财年统计",
            type="decision",
            confidence=0.9,
            source="user_stated",
            supersedes=old["id"],
        )
        self.assertEqual(self.store.get(old["id"])["status"], "superseded")
        self.assertEqual(new["status"], "active")
        hits = self.store.search("项目口径")
        ids = [h["id"] for h in hits]
        self.assertNotIn(old["id"], ids)
        self.assertIn(new["id"], ids)

    def test_ranking_uses_relevance_recency_and_helpfulness(self) -> None:
        relevant = self.store.add_memory(
            content="汇报 PPT 默认使用蓝绿色主题",
            type="preference",
            confidence=0.9,
            source="user_stated",
            importance=0.6,
        )
        other = self.store.add_memory(
            content="用户喜欢喝咖啡",
            type="preference",
            confidence=0.9,
            source="user_stated",
            importance=0.6,
        )
        hits = self.store.search("做一个蓝绿色主题的 PPT")
        self.assertEqual(hits[0]["id"], relevant["id"])
        self.assertNotIn(other["id"], [h["id"] for h in hits])

        # Helpfulness raises score; frequent-but-unhelpful use does not.
        before = self.store.search("蓝绿色主题 PPT")[0]["score"]
        self.store.record_event(relevant["id"], "injected")
        self.store.record_event(relevant["id"], "injected")
        after_injected = self.store.search("蓝绿色主题 PPT")[0]["score"]
        self.assertLessEqual(after_injected, before)
        self.store.record_event(relevant["id"], "helpful")
        after_helpful = self.store.search("蓝绿色主题 PPT")[0]["score"]
        self.assertGreater(after_helpful, after_injected)

        # Recency decay lowers old memories.
        self.store.add_memory(
            content="用户偏好蓝绿色主题的图表",
            type="preference",
            confidence=0.9,
            source="user_stated",
            importance=0.6,
        )
        self.clock.advance(days=180)
        self.store.record_event(relevant["id"], "helpful")
        hits = self.store.search("蓝绿色主题 图表 偏好")
        self.assertTrue(hits)

    def test_forget_and_prune(self) -> None:
        target = self.store.add_memory(
            content="用户叫张三",
            type="fact",
            confidence=0.9,
            source="user_stated",
        )
        self.assertTrue(self.store.forget(target["id"]))
        self.assertEqual(self.store.get(target["id"])["status"], "deleted")
        self.assertEqual(self.store.search("张三"), [])

        # Stale candidates expire.
        candidate = self.store.add_memory(
            content="用户提到一个临时偏好：喜欢红色",
            type="preference",
            confidence=0.6,
            source="agent_inferred",
        )
        self.clock.advance(days=30)
        stats = self.store.prune()
        self.assertGreaterEqual(stats["expired_candidates"], 1)
        self.assertEqual(self.store.get(candidate["id"])["status"], "deleted")

    def test_capacity_eviction_protects_pinned(self) -> None:
        pinned = self.store.add_memory(
            content="用户对花生过敏",
            type="fact",
            confidence=0.9,
            source="user_stated",
            importance=0.95,
        )
        for i in range(5):
            self.store.add_memory(
                content=f"用户的临时偏好编号{i}号",
                type="preference",
                confidence=0.9,
                source="user_stated",
                importance=0.4,
            )
        self.store.prune()
        self.assertEqual(self.store.get(pinned["id"])["status"], "active")
        active = self.store.list_memories(status="active")
        self.assertLessEqual(len(active), 3)


class CaptureTests(unittest.TestCase):
    def test_explicit_preference_is_active(self) -> None:
        candidates = extract_candidates("请记住，以后总结会议纪要都用标准模板")
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].type, "preference")
        self.assertEqual(candidates[0].confidence, 0.9)
        self.assertEqual(candidates[0].source, "user_stated")

    def test_sensitive_and_questions_are_rejected(self) -> None:
        self.assertEqual(
            extract_candidates("帮我记住我的 API Key 是 sk-1234567890abcdef"),
            [],
        )
        self.assertEqual(extract_candidates("你还记得我喜欢什么风格吗？"), [])
        self.assertEqual(extract_candidates("今天天气不错，中午吃什么？"), [])

    def test_correction_is_captured(self) -> None:
        candidates = extract_candidates(
            "不对，应该按营业收入算",
            feedback="corrected",
            correction="不对，应该按营业收入算",
        )
        self.assertTrue(any(c.type == "correction" for c in candidates))

    def test_capture_turn_records_correction_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "memory.sqlite")
            mem = store.add_memory(
                content="毛利率除以净利润",
                type="fact",
                confidence=0.9,
                source="user_stated",
            )
            stored = capture_turn(
                store,
                session_id="s1",
                turn_id="t1",
                user_text="不对，毛利率应该用毛利润除以营业收入",
                feedback="corrected",
                correction="不对，毛利率应该用毛利润除以营业收入",
                recalled_ids=[mem["id"]],
            )
            self.assertTrue(any(r["type"] == "correction" for r in stored))
            refreshed = store.get(mem["id"])
            self.assertLess(refreshed["confidence"], 0.9)
            events = [e["event"] for e in store.events(mem["id"])]
            self.assertIn("corrected", events)


class _DummyState:
    def __init__(self) -> None:
        self.session_id = "s1"
        self.reply_id = "r1"


class _DummyAgent:
    def __init__(self) -> None:
        self.state = _DummyState()


class MemoryRecallMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_injects_block_and_records_usage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "memory.sqlite")
            store.add_memory(
                content="用户要求以后默认用中文回答",
                type="preference",
                confidence=0.9,
                source="user_stated",
            )
            mw = MemoryRecallMiddleware(store, top_k=5, max_chars=600)
            agent = _DummyAgent()

            async def next_handler(**kwargs):
                yield ReplyStartEvent(
                    session_id="s1",
                    reply_id="r1",
                    name="assistant",
                )
                yield ReplyEndEvent(session_id="s1", reply_id="r1")

            events = []
            prompt = "你是助手。"
            async for event in mw.on_reply(
                agent,
                {"inputs": UserMsg(name="user", content="请用中文回答我")},
                next_handler,
            ):
                if isinstance(event, ReplyStartEvent):
                    meta = event.metadata
                    self.assertEqual(meta["memory"]["count"], 1)
                    prompt = await mw.on_system_prompt(agent, prompt)
                events.append(event)
            self.assertEqual(len(events), 2)
            self.assertIn("<memory_block", prompt)
            self.assertIn("默认用中文回答", prompt)
            # Block is per-reply only.
            self.assertEqual(
                await mw.on_system_prompt(agent, "你是助手。"),
                "你是助手。",
            )
            self.assertIn("injected", [e["event"] for e in store.events()])

    def test_format_block_budget(self) -> None:
        block = format_memory_block(
            [{"id": "m1", "type": "preference", "content": "喜欢简洁"}],
        )
        self.assertIn("[M1]", block)
        self.assertIn("</memory_block>", block)


if __name__ == "__main__":
    unittest.main()
