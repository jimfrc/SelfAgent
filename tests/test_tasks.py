# -*- coding: utf-8 -*-
"""Tests for P2: task state machine, proactive service, middleware, tools."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agentscope.event import ReplyEndEvent, ReplyStartEvent
from agentscope.types._reply import ErrorInfo

from agent.memory import MemoryStore
from agent.tasks import (
    ProactiveMiddleware,
    ProactiveService,
    TaskStore,
    format_proactive_context,
    parse_when,
)
from agent.tools.tasks import build_task_tools


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 10, 2, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now = self.now + timedelta(**kwargs)


class _DummyState:
    def __init__(self) -> None:
        self.session_id = "s1"
        self.reply_id = "r1"


class _DummyAgent:
    def __init__(self) -> None:
        self.state = _DummyState()


class TaskStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = _Clock()
        self.store = TaskStore(
            Path(self.tmp.name) / "tasks.sqlite",
            now_fn=self.clock,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_when(self) -> None:
        self.assertEqual(
            parse_when("2026-12-24", "Asia/Shanghai"),
            "2026-12-24T01:00:00+00:00",
        )
        self.assertEqual(
            parse_when("2026-12-24T09:00:00+08:00"),
            "2026-12-24T01:00:00+00:00",
        )
        with self.assertRaises(ValueError):
            parse_when("not a date")

    def test_task_crud_and_due(self) -> None:
        task = self.store.create_task(
            title="写周报",
            goal="根据附件生成周报",
            session_id="s1",
            next_action_at="2026-01-10T03:00:00+00:00",
        )
        self.assertEqual(task["id"], "task_0001")
        self.assertEqual(task["status"], "active")
        self.assertEqual(task["next_action_kind"], "remind")
        self.assertEqual(self.store.due_tasks("2026-01-10T02:30:00+00:00"), [])
        due = self.store.due_tasks("2026-01-10T03:00:00+00:00")
        self.assertEqual([t["id"] for t in due], [task["id"]])

        updated = self.store.update_task(
            task["id"],
            status="waiting_user",
            clear_next_action=True,
        )
        self.assertEqual(updated["status"], "waiting_user")
        self.assertIsNone(updated["next_action_at"])
        self.assertEqual(self.store.list_tasks(session_id="s1")[0]["id"], task["id"])

    def test_proactive_messages_and_mutes(self) -> None:
        msg = self.store.enqueue_proactive(
            session_id="s1",
            content="⏰ 提醒",
            kind="reminder",
            task_id="task_0001",
        )
        self.assertFalse(msg["read"])
        self.assertEqual(len(self.store.list_proactive(unread_only=True)), 1)
        self.assertTrue(self.store.mark_read(msg["id"]))
        self.assertEqual(self.store.list_proactive(unread_only=True), [])
        self.assertEqual(self.store.get_proactive(msg["id"])["read"], True)

        self.store.add_mute("global")
        self.assertTrue(self.store.is_muted())
        self.store.remove_mute("global")
        self.assertFalse(self.store.is_muted())
        self.store.add_mute("task", "task_0001")
        self.assertTrue(self.store.is_muted(task_id="task_0001"))
        self.assertTrue(self.store.is_muted(topic="写周报") is False)


class ProactiveServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = _Clock()
        self.store = TaskStore(
            Path(self.tmp.name) / "tasks.sqlite",
            now_fn=self.clock,
        )
        self.memory = MemoryStore(Path(self.tmp.name) / "memory.sqlite")
        self.service = ProactiveService(
            self.store,
            memory_store=self.memory,
            daily_max=2,
            now_fn=self.clock,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_reminder_due_flow(self) -> None:
        task = self.store.create_task(
            title="周五提醒总结报告",
            goal="总结 Q4 报告",
            session_id="s1",
            next_action_at="2026-01-10T03:00:00+00:00",
        )
        self.assertEqual(self.service.process_due(), [])
        self.clock.advance(hours=2)
        enqueued = self.service.process_due()
        self.assertEqual(len(enqueued), 1)
        self.assertIn("提醒", enqueued[0]["content"])
        refreshed = self.store.get_task(task["id"])
        self.assertEqual(refreshed["status"], "waiting_user")
        self.assertIsNone(refreshed["next_action_at"])
        self.assertEqual(refreshed["remind_count"], 1)
        # No duplicate dispatch.
        self.assertEqual(self.service.process_due(), [])

    def test_daily_budget(self) -> None:
        for i in range(4):
            self.store.create_task(
                title=f"任务{i}",
                goal="目标",
                session_id="s1",
                next_action_at="2026-01-10T01:00:00+00:00",
            )
        enqueued = self.service.process_due()
        self.assertEqual(len(enqueued), 2)
        self.assertEqual(self.service.remaining_budget(), 0)
        # Budget resets next local day (Asia/Shanghai UTC+8).
        self.clock.now = datetime(2026, 1, 10, 16, 30, 0, tzinfo=timezone.utc)
        self.assertEqual(self.service.remaining_budget(), 2)
        self.assertEqual(len(self.service.process_due()), 2)

    def test_mute_blocks_reminders_and_writes_memory(self) -> None:
        self.service.mute("global")
        self.store.create_task(
            title="任务",
            goal="目标",
            session_id="s1",
            next_action_at="2026-01-10T01:00:00+00:00",
        )
        self.assertEqual(self.service.process_due(), [])
        self.assertEqual(self.store.list_proactive(), [])
        prefs = self.memory.list_memories(status="active")
        self.assertTrue(any("不再接收任何主动提醒" in p["content"] for p in prefs))

    def test_confirm_and_decline(self) -> None:
        task = self.store.create_task(
            title="生成季度 PPT",
            goal="根据财报生成 PPT 并发送",
            session_id="s1",
            next_action_at="2026-01-10T01:00:00+00:00",
            next_action_kind="confirm",
        )
        enqueued = self.service.process_due()
        self.assertEqual(enqueued[0]["kind"], "confirm")
        self.assertEqual(self.store.get_task(task["id"])["status"], "waiting_confirm")
        confirmed = self.service.confirm_task(task["id"])
        self.assertEqual(confirmed["status"], "active")
        decisions = self.memory.list_memories(status="active")
        self.assertTrue(any("用户确认继续执行任务" in d["content"] for d in decisions))

        self.store.update_task(task["id"], status="waiting_confirm")
        declined = self.service.decline_task(task["id"])
        self.assertEqual(declined["status"], "cancelled")

    def test_failure_notice_and_block(self) -> None:
        task = self.store.create_task(
            title="分析附件",
            goal="总结合同风险",
            session_id="s1",
        )
        message = self.service.notify_failure("s1", "model timeout")
        self.assertIsNotNone(message)
        self.assertEqual(message["kind"], "retry")
        self.assertEqual(self.store.get_task(task["id"])["status"], "blocked")
        # Budget allows one more, but no active task remains.
        self.assertIsNone(self.service.notify_failure("s1", "again"))


class ProactiveMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_context_injection_and_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = _Clock()
            store = TaskStore(Path(tmp) / "tasks.sqlite", now_fn=clock)
            service = ProactiveService(store, daily_max=3, now_fn=clock)
            task = store.create_task(
                title="续写报告",
                goal="完成第三章",
                session_id="s1",
            )
            store.enqueue_proactive(
                session_id="s1",
                content="⏰ 提醒：续写报告",
                kind="reminder",
                task_id=task["id"],
            )
            mw = ProactiveMiddleware(service)
            agent = _DummyAgent()
            prompt = "你是助手。"

            async def next_handler(**kwargs):
                yield ReplyStartEvent(
                    session_id="s1",
                    reply_id="r1",
                    name="assistant",
                )
                yield ReplyEndEvent(session_id="s1", reply_id="r1")

            async for event in mw.on_reply(
                agent,
                {"inputs": None},
                next_handler,
            ):
                if isinstance(event, ReplyStartEvent):
                    meta = event.metadata["proactive"]
                    self.assertEqual(len(meta["messages"]), 1)
                    self.assertEqual(meta["tasks"][0]["id"], task["id"])
                    prompt = await mw.on_system_prompt(agent, prompt)
            self.assertIn("<proactive_context", prompt)
            self.assertIn("续写报告", prompt)
            self.assertIn("未读主动消息", prompt)
            self.assertEqual(await mw.on_system_prompt(agent, prompt), prompt)

            # Block is per-reply.
            self.assertEqual(
                await mw.on_system_prompt(agent, "你是助手。"),
                "你是助手。",
            )

    async def test_failure_enqueues_notice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.sqlite")
            service = ProactiveService(store, daily_max=3)
            task = store.create_task(title="分析", goal="分析合同", session_id="s1")
            mw = ProactiveMiddleware(service)
            agent = _DummyAgent()

            async def next_handler(**kwargs):
                yield ReplyStartEvent(
                    session_id="s1",
                    reply_id="r1",
                    name="assistant",
                )
                yield ReplyEndEvent(
                    session_id="s1",
                    reply_id="r1",
                    error=ErrorInfo(message="model timeout"),
                )

            async for _ in mw.on_reply(agent, {"inputs": None}, next_handler):
                pass
            messages = store.list_proactive(session_id="s1")
            self.assertTrue(any(m["kind"] == "retry" for m in messages))
            self.assertEqual(store.get_task(task["id"])["status"], "blocked")

    def test_format_context_budget(self) -> None:
        block = format_proactive_context(
            [{"id": 1, "kind": "reminder", "content": "提醒内容"}],
            [{"id": "task_0001", "status": "active", "title": "标题", "goal": "目标"}],
        )
        self.assertIn("task_0001", block)
        self.assertIn("提醒内容", block)
        self.assertTrue(block.endswith("</proactive_context>"))


class TaskToolsTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_surface(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.sqlite")
            memory = MemoryStore(Path(tmp) / "memory.sqlite")
            service = ProactiveService(store, memory_store=memory)
            tools = build_task_tools(
                store,
                service,
                session_id="s1",
                timezone_label="Asia/Shanghai",
            )
            by_name = {tool.name: tool for tool in tools}
            self.assertEqual(
                set(by_name),
                {"task_create", "task_update", "task_list", "proactive_mute"},
            )
            created = await by_name["task_create"].call(
                title="写周报",
                goal="总结本周进展",
                next_action_at="2026-12-24T09:00:00+08:00",
                next_action_kind="remind",
            )
            self.assertIn("task_0001", created.content[0].text)
            task = store.get_task("task_0001")
            self.assertEqual(task["session_id"], "s1")
            self.assertEqual(task["next_action_at"], "2026-12-24T01:00:00+00:00")

            listed = await by_name["task_list"].call()
            self.assertIn("写周报", listed.content[0].text)

            updated = await by_name["task_update"].call(
                task_id="task_0001",
                status="waiting_user",
            )
            self.assertIn("waiting_user", updated.content[0].text)

            muted = await by_name["proactive_mute"].call(
                kind="task",
                task_id="task_0001",
            )
            self.assertIn("停止", muted.content[0].text)
            self.assertTrue(store.is_muted(task_id="task_0001"))


if __name__ == "__main__":
    unittest.main()
