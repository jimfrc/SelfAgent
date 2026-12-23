# -*- coding: utf-8 -*-
"""Offline end-to-end test: real Agent + middlewares + toolkit + session.

All chat models are scripted fakes, so no network or API key is required.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agentscope.message import TextBlock

from agent.agent_factory import ModelsBundle, Runtime
from agent.config import DEFAULT_DICTIONARY_DIR, DEFAULT_SKILLS_DIR, Settings
from agent.history import clean_history
from agent.middleware.prefetch import FreshnessPrefetchMiddleware
from agent.session import SessionManager
from tests.fakes import FakeChatModel, tool_call

SAMPLE_MD = """# 项目周会纪要

## 一、项目进度

后端接口完成 80%。

## 二、决议事项

预算追加 15 万元用于压测。
"""

GOOD_PREFETCH = json.dumps(
    {
        "has_fresh_info": True,
        "summary": "示例摘要：目前无额外时效要求。",
        "query_used": "test",
        "facts": [],
    },
    ensure_ascii=False,
)


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        settings = Settings(
            data_dir=Path(self.tmp.name),
            dictionary_dir=DEFAULT_DICTIONARY_DIR,
            skills_dir=DEFAULT_SKILLS_DIR,
        )
        self.runtime = Runtime(settings)
        self.assertIsNone(self.runtime.models)
        self.assertFalse(self.runtime.configured)

        self.fast = FakeChatModel("fake-fast", replies=["fast 档回复"])
        self.prefetch_model = FakeChatModel("fake-prefetch", replies=[GOOD_PREFETCH])
        self.classifier = FakeChatModel(
            "fake-classifier",
            structured=[
                {"mode": "medium", "need_search": True, "confidence": 0.9, "reason": "附件总结+时效"},
                {"mode": "simple", "need_search": False, "confidence": 0.95, "reason": "问候"},
            ],
        )
        self.strong = FakeChatModel("fake-strong")
        self.standard = FakeChatModel("fake-standard")
        self.runtime.models = ModelsBundle(
            fast=self.fast,
            standard=self.standard,
            strong=self.strong,
            classifier=self.classifier,
            prefetch=self.prefetch_model,
        )
        self.manager = SessionManager(self.runtime)
        self.session = self.manager.create_session()

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    def _first_turn_script(self, doc_id: str):
        summary = "## 1. 一句话结论\n会议决定追加 15 万元预算用于压测。[§二 段1]"
        return [
            # main orchestrator delegates to the knowledge sub-agent
            [
                TextBlock(text="我先委派知识库助手整理这份附件。"),
                tool_call(
                    "call_delegate",
                    "subagent_run",
                    {
                        "agent": "knowledge",
                        "task": (
                            f"请总结附件 doc_id={doc_id}（会议纪要），"
                            "并说明现在有什么最新要求。"
                        ),
                    },
                ),
            ],
            # knowledge sub-agent reads the attachment outline
            [
                TextBlock(text="我先查看附件大纲。"),
                tool_call(
                    "call_1",
                    "skill_call",
                    {
                        "skill": "knowledge",
                        "tool": "attachment_outline",
                        "arguments": {"doc_id": doc_id},
                    },
                ),
            ],
            # knowledge sub-agent final summary
            summary,
            # main orchestrator relays the result
            summary,
        ]

    async def test_full_turn_flow(self) -> None:
        doc_info = self.session.add_attachment("minutes.md", SAMPLE_MD.encode("utf-8"))
        doc_id = doc_info["doc_id"]
        self.standard._replies = self._first_turn_script(doc_id)

        events = []
        async for evt in self.session.run_turn("请总结这份会议纪要，并说明现在有什么最新要求", [doc_id]):
            events.append(evt)

        types = [e["type"] for e in events]
        self.assertIn("start", types)
        self.assertIn("tool_start", types)
        self.assertIn("tool_result_end", types)
        self.assertIn("text_delta", types)
        self.assertIn("end", types)
        self.assertEqual(types[-1], "done")

        start = [e for e in events if e["type"] == "start"][0]
        self.assertEqual(start["route"]["mode"], "medium")
        self.assertEqual(start["route"]["tier"], "standard")
        self.assertEqual(start["route"]["model"], "fake-standard")
        self.assertTrue(start["route"]["need_search"])
        self.assertFalse(start["route"]["degraded"])
        self.assertEqual(start["prefetch"]["status"], "ok")

        tool_start = [e for e in events if e["type"] == "tool_start"][0]
        self.assertEqual(tool_start["name"], "subagent_run")
        tool_end = [e for e in events if e["type"] == "tool_result_end"][0]
        self.assertEqual(tool_end["state"], "success")

        end = [e for e in events if e["type"] == "end"][0]
        self.assertEqual(end["finished_reason"], "completed")

        # ---- classifier saw the clean input with attachment placeholder ----
        self.assertEqual(len(self.classifier.structured_calls), 1)
        cls_user = self.classifier.structured_calls[0]["messages"][1].get_text_content()
        self.assertIn("请总结这份会议纪要", cls_user)
        self.assertIn("[附件: minutes.md, Markdown, 约 1 页]", cls_user)
        self.assertIn("<clean_history>\n</clean_history>", cls_user)

        # ---- prefetch model called once with enable_search and no tools ----
        self.assertEqual(len(self.prefetch_model.calls), 1)
        pcall = self.prefetch_model.calls[0]
        self.assertEqual(pcall["kwargs"].get("extra_body"), {"enable_search": True})
        self.assertIsNone(pcall["tools"])
        self.assertIn("请总结这份会议纪要", pcall["messages"][1].get_text_content())

        # ---- standard model: main(2) + knowledge sub-agent(2) = 4 calls ----
        self.assertEqual(len(self.standard.calls), 4)
        self.assertEqual(len(self.fast.calls), 0)
        self.assertEqual(len(self.strong.calls), 0)

        # Main orchestrator: prompts sub-agents + fresh_info injection, no knowledge tools.
        first_call = self.standard.calls[0]
        system_prompt = first_call["messages"][0].get_text_content()
        self.assertIn('<fresh_info', system_prompt)
        self.assertIn('status="ok"', system_prompt)
        self.assertIn("示例摘要：目前无额外时效要求。", system_prompt)
        self.assertIn("subagent_run", system_prompt)
        self.assertNotIn("<agent-skills>", system_prompt)
        tool_names = {t["function"]["name"] for t in first_call["tools"]}
        self.assertEqual(
            tool_names,
            {
                "subagent_list",
                "subagent_run",
                "memory_save",
                "memory_search",
                "memory_list",
                "memory_forget",
                "task_create",
                "task_update",
                "task_list",
                "proactive_mute",
                "evolved_tool_list",
                "evolved_tool_call",
                "evolved_skill_read",
            },
        )

        # Knowledge sub-agent: own skills + attachment/dictionary/reference tools.
        knowledge_call = self.standard.calls[1]
        knowledge_prompt = knowledge_call["messages"][0].get_text_content()
        self.assertIn("<agent-skills>", knowledge_prompt)
        self.assertIn("knowledge", knowledge_prompt)
        self.assertIn("attachment-summary", knowledge_prompt)
        self.assertIn("skill_call", knowledge_prompt)
        knowledge_tools = {t["function"]["name"] for t in knowledge_call["tools"]}
        self.assertEqual(knowledge_tools, {"Skill", "skill_call"})
        self.assertNotIn("subagent_run", knowledge_tools)

        # Knowledge sub-agent second model call includes the attachment tool result.
        second_messages = self.standard.calls[2]["messages"]
        tool_results = [
            b
            for m in second_messages
            for b in m.content
            if getattr(b, "type", "") == "tool_result"
        ]
        self.assertEqual(len(tool_results), 1)
        self.assertIn("minutes.md", str(tool_results[0].output))
        # Main orchestrator final call still has fresh_info in system prompt.
        self.assertIn('<fresh_info', self.standard.calls[3]["messages"][0].get_text_content())

        # ---- agent state, model restoration, prefetch cleanup ----
        agent = self.session._agent
        self.assertIs(agent.model, self.runtime.models.standard)
        self.assertEqual(agent.react_config.max_iters, 8)
        reply_id = start["reply_id"]
        self.assertEqual(
            agent.state.middle_context["ThinkingRouterMiddleware"][reply_id]["mode"],
            "medium",
        )
        prefetch_mw = next(
            mw for mw in agent._reply_middlewares
            if isinstance(mw, FreshnessPrefetchMiddleware)
        )
        self.assertEqual(prefetch_mw.active_brief_count(), 0)

        # ---- context keeps visible conversation only; clean history is clean ----
        history = clean_history(agent.state.context)
        self.assertIn("[U1] 请总结这份会议纪要", history)
        self.assertIn("[A1] ## 1. 一句话结论", history)
        self.assertNotIn("我先查看附件大纲", history)
        self.assertNotIn("minutes.md | doc_id", history)
        self.assertNotIn("fresh_info", history)
        self.assertEqual(len(agent.state.context), 2)
        self.assertEqual(agent.state.context[0].role, "user")
        self.assertEqual(agent.state.context[1].role, "assistant")

        # ---- transcript & persistence ----
        self.assertEqual(len(self.session.transcript), 2)
        assistant_entry = self.session.transcript[1]
        self.assertEqual(assistant_entry["role"], "assistant")
        kinds = [item["kind"] for item in assistant_entry["items"]]
        self.assertEqual(kinds, ["text", "tool", "text"])
        self.assertEqual(assistant_entry["items"][1]["state"], "success")
        self.assertEqual(assistant_entry["route"]["mode"], "medium")
        self.assertEqual(assistant_entry["prefetch"]["status"], "ok")
        self.assertEqual(assistant_entry["finished_reason"], "completed")
        self.assertTrue((self.session.dir / "state.json").is_file())
        self.assertTrue((self.session.dir / "transcript.json").is_file())

        # ---- second turn in the same session: simple tier, no prefetch ----
        self.fast._replies = ["你好！有什么可以帮你？"]
        self.standard._replies = ["（不应调用 standard）"]
        events2 = []
        async for evt in self.session.run_turn("你好", []):
            events2.append(evt)
        start2 = [e for e in events2 if e["type"] == "start"][0]
        self.assertEqual(start2["route"]["mode"], "simple")
        self.assertEqual(start2["route"]["model"], "fake-fast")
        self.assertFalse(start2["route"]["need_search"])
        self.assertEqual(start2["prefetch"]["status"], "disabled")
        self.assertEqual(len(self.fast.calls), 1)
        self.assertEqual(len(self.prefetch_model.calls), 1)  # no new prefetch
        self.assertIs(agent.model, self.runtime.models.standard)
        # Classifier's 2nd call saw the first turn in clean history.
        cls_user2 = self.classifier.structured_calls[1]["messages"][1].get_text_content()
        self.assertIn("[U1] 请总结这份会议纪要", cls_user2)
        self.assertIn("[A1] ## 1. 一句话结论", cls_user2)
        self.assertIn("<current_input>\n你好", cls_user2)
        self.assertEqual(len(self.classifier.structured_calls), 2)
        # Agent context now has 4 messages.
        self.assertEqual(len(agent.state.context), 4)

    async def test_session_reload_from_disk(self) -> None:
        self.standard._replies = ["第一次回答"]
        async for _ in self.session.run_turn("第一个问题", []):
            pass
        sid = self.session.id

        # Fresh manager (simulates server restart).
        manager2 = SessionManager(self.runtime)
        listed = manager2.list_sessions()
        self.assertTrue(any(item["id"] == sid for item in listed))
        reloaded = manager2.get_session(sid)
        self.assertIsNotNone(reloaded)
        self.assertEqual(len(reloaded.transcript), 2)
        self.assertEqual(reloaded.transcript[1]["items"][0]["text"], "第一次回答")
        self.assertEqual(len(reloaded.state.context), 2)
        self.assertEqual(reloaded.state.session_id, sid)

        reloaded._agent = None  # force agent rebuild from loaded state
        self.classifier._structured = [
            {"mode": "simple", "need_search": False, "confidence": 0.9, "reason": "x"},
        ]
        self.fast._replies = ["第二次回答"]
        async for _ in reloaded.run_turn("第二个问题", []):
            pass
        agent = reloaded._agent
        self.assertIsNotNone(agent)
        self.assertEqual(len(agent.state.context), 4)
        # History was carried over to the classifier after reload.
        cls_user = self.classifier.structured_calls[-1]["messages"][1].get_text_content()
        self.assertIn("[U1] 第一个问题", cls_user)
        self.assertIn("[A1] 第一次回答", cls_user)
        self.assertEqual(len(reloaded.transcript), 4)

    async def test_not_configured_returns_error_event(self) -> None:
        self.runtime.models = None
        manager = SessionManager(self.runtime)
        session = manager.create_session()
        events = []
        async for evt in session.run_turn("你好", []):
            events.append(evt)
        err = [e for e in events if e["type"] == "error"]
        self.assertTrue(err)
        self.assertIn("DEEPSEEK_API_KEY", err[0]["message"])
        self.assertEqual(events[-1]["type"], "done")

    async def test_upload_and_missing_attachment(self) -> None:
        events = []
        async for evt in self.session.run_turn("总结一下", ["d_not_exist"]):
            events.append(evt)
        self.assertEqual(events[0]["type"], "error")
        self.assertIn("找不到附件", events[0]["message"])

    async def test_delete_session(self) -> None:
        sid = self.session.id
        self.assertTrue(self.manager.delete_session(sid))
        self.assertIsNone(self.manager.get_session(sid))
        self.assertFalse((self.runtime.settings.sessions_dir / sid).exists())


if __name__ == "__main__":
    unittest.main()
