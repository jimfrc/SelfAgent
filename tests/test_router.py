# -*- coding: utf-8 -*-
"""Tests for ThinkingRouterMiddleware."""
from __future__ import annotations

import asyncio
import unittest

from agentscope.agent import Agent, ReActConfig
from agentscope.event import (
    ModelCallStartEvent,
    ReplyEndEvent,
    ReplyStartEvent,
    UserConfirmResultEvent,
)
from agentscope.message import (
    AssistantMsg,
    SystemMsg,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultBlock,
    UserMsg,
)
from agentscope.state import AgentState

from agent.middleware.router import (
    ThinkingRouterMiddleware,
    read_decision,
)
from tests.fakes import FakeChatModel

REPLY_ID = "r_test"


def make_classifier(*outputs):
    return FakeChatModel("fake-classifier", structured=list(outputs))


def make_agent(router, *, session_id="sess_1", context=None, reply_id="r_prev"):
    agent = Agent(
        name="test_agent",
        system_prompt="test",
        model=router.models["medium"],
        middlewares=[router],
        state=AgentState(session_id=session_id),
        react_config=ReActConfig(max_iters=8),
    )
    if context:
        agent.state.context.extend(context)
    agent.state.reply_id = reply_id
    return agent


class RouterTestBase(unittest.IsolatedAsyncioTestCase):
    def build(self, classifier, **kwargs):
        fast = FakeChatModel("fast-model")
        standard = FakeChatModel("standard-model")
        strong = FakeChatModel("strong-model")
        router = ThinkingRouterMiddleware(
            classifier=classifier,
            models={"simple": fast, "medium": standard, "complex": strong},
            **kwargs,
        )
        return router, fast, standard, strong

    async def run_reply(
        self,
        router,
        agent,
        inputs,
        *,
        reply_id=REPLY_ID,
        emit_start=True,
    ):
        events = []
        observed = {}

        async def next_handler(**kwargs):
            if emit_start:
                yield ReplyStartEvent(
                    session_id=agent.state.session_id,
                    reply_id=reply_id,
                    name=agent.name,
                )
            yield ReplyEndEvent(
                session_id=agent.state.session_id,
                reply_id=reply_id,
            )

        async for evt in router.on_reply(agent, {"inputs": inputs}, next_handler):
            if isinstance(evt, ReplyStartEvent):
                # By the time the event reaches the caller the router has
                # already switched the model and max_iters.
                observed["model_at_start"] = agent.model
                observed["max_iters_at_start"] = agent.react_config.max_iters
            events.append(evt)
        return events, observed


class RouterClassificationTests(RouterTestBase):
    async def test_six_combinations(self) -> None:
        cases = [
            ("simple", False, "把这句话改得正式些", "fast-model", 3),
            ("simple", True, "现在人民币兑美元汇率多少", "fast-model", 3),
            ("medium", False, "总结这份 8 页讲义", "standard-model", 8),
            ("medium", True, "今年新能源车购置税政策有什么变化", "standard-model", 8),
            ("complex", False, "对比这三份合同的核心风险", "strong-model", 24),
            ("complex", True, "调研一下某行业最新格局并给出进入建议", "strong-model", 24),
        ]
        for mode, need_search, question, expected_model, expected_iters in cases:
            with self.subTest(mode=mode, need_search=need_search):
                classifier = make_classifier(
                    {
                        "mode": mode,
                        "need_search": need_search,
                        "confidence": 0.9,
                        "reason": "test",
                    },
                )
                router, fast, standard, strong = self.build(classifier)
                agent = make_agent(router)
                original = agent.model
                events, observed = await self.run_reply(
                    router,
                    agent,
                    UserMsg(name="user", content=question),
                )
                start = [e for e in events if isinstance(e, ReplyStartEvent)][0]
                route = start.metadata["route"]
                self.assertEqual(route["mode"], mode)
                self.assertEqual(route["need_search"], need_search)
                self.assertEqual(route["model"], expected_model)
                self.assertFalse(route["degraded"])
                self.assertNotIn("reason", route)
                # During the reply the switched model / max_iters were active.
                expected_model_obj = {
                    "fast-model": fast,
                    "standard-model": standard,
                    "strong-model": strong,
                }[expected_model]
                self.assertIs(observed["model_at_start"], expected_model_obj)
                self.assertEqual(observed["max_iters_at_start"], expected_iters)
                # After the reply the original model and max_iters are restored.
                self.assertIs(agent.model, original)
                self.assertEqual(agent.react_config.max_iters, 8)
                # Decision persisted in middle_context keyed by reply_id.
                decision = read_decision(agent, "ThinkingRouterMiddleware", REPLY_ID)
                self.assertEqual(decision["mode"], mode)
                self.assertEqual(decision["need_search"], need_search)
                self.assertEqual(classifier.structured_calls[0]["schema"]["required"], ["mode", "need_search", "confidence", "reason"])

    async def test_prompt_uses_clean_history_and_current_input(self) -> None:
        classifier = make_classifier(
            {"mode": "medium", "need_search": False, "confidence": 0.8, "reason": "ok"},
        )
        router, *_ = self.build(classifier, history_budget=None)
        context = [
            UserMsg(name="user", content="上一轮问题"),
            AssistantMsg(
                name="test_agent",
                content=[
                    ThinkingBlock(thinking="SECRET_THINKING"),
                    TextBlock(text="我先读取附件……"),
                    ToolCallBlock(id="t1", name="attachment_read", input="{}"),
                    ToolResultBlock(id="t1", name="attachment_read", output="SECRET_TOOL_OUTPUT"),
                    TextBlock(text="上一轮最终回复"),
                ],
            ),
        ]
        agent = make_agent(router, context=context)
        await self.run_reply(router, agent, UserMsg(name="user", content="当前问题XYZ"))
        messages = classifier.structured_calls[0]["messages"]
        self.assertEqual(messages[0].role, "system")
        self.assertIn("need_search", messages[0].get_text_content())
        user_content = messages[1].get_text_content()
        self.assertIn("<clean_history>", user_content)
        self.assertIn("[U1] 上一轮问题", user_content)
        self.assertIn("[A1] 上一轮最终回复", user_content)
        self.assertIn("<current_input>", user_content)
        self.assertIn("当前问题XYZ", user_content)
        self.assertNotIn("SECRET_THINKING", user_content)
        self.assertNotIn("SECRET_TOOL_OUTPUT", user_content)
        self.assertNotIn("我先读取附件", user_content)
        # System prompt is static (no date inside) for prefix caching.
        self.assertNotIn("当前日期时间", messages[0].get_text_content())

    async def test_omit_trigger_adds_anchor_inheritance_note(self) -> None:
        classifier = make_classifier(
            {"mode": "complex", "need_search": False, "confidence": 0.9, "reason": "继承"},
        )
        router, *_ = self.build(classifier)
        agent = make_agent(router)
        await self.run_reply(router, agent, UserMsg(name="user", content="重新生成"))
        user_content = classifier.structured_calls[0]["messages"][1].get_text_content()
        self.assertIn("<omission_detected>", user_content)


class RouterOverrideAndFallbackTests(RouterTestBase):
    async def test_explicit_no_search_and_search_phrases_override(self) -> None:
        classifier = make_classifier(
            {"mode": "medium", "need_search": True, "confidence": 0.9, "reason": "x"},
            {"mode": "medium", "need_search": False, "confidence": 0.9, "reason": "x"},
        )
        router, *_ = self.build(classifier)
        agent = make_agent(router)
        events, _ = await self.run_reply(
            router, agent, UserMsg(name="user", content="只根据这份文件总结，不用联网"),
        )
        start = [e for e in events if isinstance(e, ReplyStartEvent)][0]
        self.assertFalse(start.metadata["route"]["need_search"])

        events, _ = await self.run_reply(
            router,
            agent,
            UserMsg(name="user", content="帮我联网核实一下这个概念"),
            reply_id="r_2",
        )
        start = [e for e in events if isinstance(e, ReplyStartEvent)][0]
        self.assertTrue(start.metadata["route"]["need_search"])

    async def test_low_confidence_simple_upgraded(self) -> None:
        classifier = make_classifier(
            {"mode": "simple", "need_search": False, "confidence": 0.2, "reason": "unsure"},
        )
        router, *_ = self.build(classifier)
        agent = make_agent(router)
        events, _ = await self.run_reply(router, agent, UserMsg(name="user", content="那个东西是什么"))
        start = [e for e in events if isinstance(e, ReplyStartEvent)][0]
        route = start.metadata["route"]
        self.assertEqual(route["mode"], "medium")
        self.assertTrue(route["low_confidence"])

    async def test_long_attachment_floors_and_analysis_upgrade(self) -> None:
        classifier = make_classifier(
            {"mode": "simple", "need_search": False, "confidence": 0.9, "reason": "x"},
            {"mode": "simple", "need_search": False, "confidence": 0.9, "reason": "x"},
            {"mode": "simple", "need_search": False, "confidence": 0.9, "reason": "x"},
        )
        router, *_ = self.build(classifier)
        agent = make_agent(router)
        long_att = [
            {
                "doc_id": "d_1",
                "filename": "prospectus.pdf",
                "kind": "PDF",
                "pages": 40,
                "est_tokens": 60000,
                "long": True,
            },
        ]
        msg1 = UserMsg(
            name="user",
            content="请分析这份招股书的风险\n\n[附件: prospectus.pdf, PDF, 约 40 页]",
            metadata={"attachments": long_att},
        )
        events, _ = await self.run_reply(router, agent, msg1, reply_id="r_a")
        start = [e for e in events if isinstance(e, ReplyStartEvent)][0]
        self.assertEqual(start.metadata["route"]["mode"], "complex")

        msg2 = UserMsg(
            name="user",
            content="总结一下\n\n[附件: prospectus.pdf, PDF, 约 40 页]",
            metadata={"attachments": long_att},
        )
        events, _ = await self.run_reply(router, agent, msg2, reply_id="r_b")
        start = [e for e in events if isinstance(e, ReplyStartEvent)][0]
        self.assertEqual(start.metadata["route"]["mode"], "medium")

        short_att = [
            {"doc_id": "d_2", "filename": "note.md", "kind": "Markdown", "pages": 1, "est_tokens": 200, "long": False},
        ]
        msg3 = UserMsg(
            name="user",
            content="你好\n\n[附件: note.md, Markdown, 约 1 页]",
            metadata={"attachments": short_att},
        )
        events, _ = await self.run_reply(router, agent, msg3, reply_id="r_c")
        start = [e for e in events if isinstance(e, ReplyStartEvent)][0]
        self.assertEqual(start.metadata["route"]["mode"], "simple")

    async def test_exception_falls_back_to_heuristic(self) -> None:
        classifier = make_classifier(RuntimeError("boom"))
        router, fast, standard, strong = self.build(classifier)
        agent = make_agent(router)
        events, observed = await self.run_reply(
            router,
            agent,
            UserMsg(name="user", content="现在金价多少"),
        )
        start = [e for e in events if isinstance(e, ReplyStartEvent)][0]
        route = start.metadata["route"]
        self.assertTrue(route["degraded"])
        self.assertEqual(route["mode"], "medium")
        self.assertTrue(route["need_search"])
        self.assertIs(observed["model_at_start"], standard)
        # Restored to the original agent model (standard, as set by make_agent).
        self.assertIs(agent.model, standard)

    async def test_timeout_falls_back(self) -> None:
        classifier = FakeChatModel(
            "slow-classifier",
            structured=[{"mode": "complex", "need_search": True, "confidence": 0.9, "reason": "x"}],
            delay=0.5,
        )
        router, fast, standard, strong = self.build(classifier, timeout=0.02)
        agent = make_agent(router)
        events, observed = await self.run_reply(
            router,
            agent,
            UserMsg(name="user", content="解释一下什么是复利"),
        )
        start = [e for e in events if isinstance(e, ReplyStartEvent)][0]
        route = start.metadata["route"]
        self.assertTrue(route["degraded"])
        self.assertEqual(route["mode"], "medium")
        self.assertFalse(route["need_search"])
        self.assertIs(observed["model_at_start"], standard)

    async def test_invalid_mode_falls_back(self) -> None:
        classifier = make_classifier(
            {"mode": "turbo", "need_search": "maybe", "confidence": "x", "reason": ""},
        )
        router, *_ = self.build(classifier)
        agent = make_agent(router)
        events, _ = await self.run_reply(
            router, agent, UserMsg(name="user", content="帮我写一份周报"),
        )
        start = [e for e in events if isinstance(e, ReplyStartEvent)][0]
        self.assertTrue(start.metadata["route"]["degraded"])
        self.assertEqual(start.metadata["route"]["mode"], "medium")

    async def test_fallback_long_attachment_and_analysis(self) -> None:
        classifier = make_classifier(RuntimeError("down"))
        router, *_ = self.build(classifier)
        agent = make_agent(router)
        att = [
            {"doc_id": "d_1", "filename": "a.pdf", "kind": "PDF", "pages": 40, "est_tokens": 50000, "long": True},
        ]
        msg = UserMsg(
            name="user",
            content="审阅这份合同的风险条款\n\n[附件: a.pdf, PDF, 约 40 页]",
            metadata={"attachments": att},
        )
        events, _ = await self.run_reply(router, agent, msg)
        route = [e for e in events if isinstance(e, ReplyStartEvent)][0].metadata["route"]
        self.assertTrue(route["degraded"])
        self.assertEqual(route["mode"], "complex")

    async def test_fallback_omission_inherits_previous_decision(self) -> None:
        classifier = make_classifier(RuntimeError("down"))
        router, *_ = self.build(classifier)
        agent = make_agent(router)
        agent.state.middle_context["ThinkingRouterMiddleware"] = {
            "r_prev": {"mode": "complex", "need_search": True, "confidence": 0.9, "reason": "prev"},
        }
        history = [
            UserMsg(name="user", content="调研一下今年新能源车购置税最新政策"),
            AssistantMsg(name="test_agent", content="政策解读……"),
        ]
        agent.state.context.extend(history)
        events, observed = await self.run_reply(
            router,
            agent,
            UserMsg(name="user", content="重新生成"),
            reply_id="r_new",
        )
        route = [e for e in events if isinstance(e, ReplyStartEvent)][0].metadata["route"]
        self.assertTrue(route["degraded"])
        self.assertEqual(route["mode"], "complex")
        self.assertTrue(route["need_search"])

    async def test_empty_input_uses_default(self) -> None:
        classifier = make_classifier()
        router, *_ = self.build(classifier)
        agent = make_agent(router)
        events, _ = await self.run_reply(router, agent, None)
        route = [e for e in events if isinstance(e, ReplyStartEvent)][0].metadata["route"]
        self.assertEqual(route["mode"], "medium")
        self.assertFalse(route["need_search"])
        self.assertEqual(len(classifier.structured_calls), 0)


class RouterResumeAndStateTests(RouterTestBase):
    async def test_resume_reuses_decision_without_reclassifying(self) -> None:
        classifier = make_classifier(
            {"mode": "complex", "need_search": True, "confidence": 0.9, "reason": "x"},
        )
        router, fast, standard, strong = self.build(classifier)
        agent = make_agent(router, reply_id=REPLY_ID)
        events, _ = await self.run_reply(
            router, agent, UserMsg(name="user", content="调研并对比三份合同风险"),
        )
        self.assertEqual(len(classifier.structured_calls), 1)
        self.assertIs(agent.model, standard)  # restored

        # Resume with a HITL event: same reply_id, no ReplyStartEvent.
        resume = UserConfirmResultEvent(reply_id=REPLY_ID, confirm_results=[])
        seen = {}

        async def next_handler(**kwargs):
            seen["model"] = agent.model
            seen["max_iters"] = agent.react_config.max_iters
            if False:
                yield None

        async for _ in router.on_reply(agent, {"inputs": resume}, next_handler):
            pass
        self.assertIs(seen["model"], strong)
        self.assertEqual(seen["max_iters"], 24)
        self.assertEqual(len(classifier.structured_calls), 1)
        self.assertIs(agent.model, standard)

    async def test_model_restored_on_error(self) -> None:
        classifier = make_classifier(
            {"mode": "complex", "need_search": False, "confidence": 0.9, "reason": "x"},
        )
        router, fast, standard, strong = self.build(classifier)
        agent = make_agent(router)

        async def failing_handler(**kwargs):
            yield ReplyStartEvent(session_id="sess_1", reply_id=REPLY_ID, name="test_agent")
            raise RuntimeError("handler failed")

        with self.assertRaises(RuntimeError):
            async for _ in router.on_reply(
                agent,
                {"inputs": UserMsg(name="user", content="深入分析这份长合同的风险")},
                failing_handler,
            ):
                pass
        self.assertIs(agent.model, standard)
        self.assertEqual(agent.react_config.max_iters, 8)

    async def test_decisions_trimmed(self) -> None:
        classifier = make_classifier(
            *[
                {"mode": "simple", "need_search": False, "confidence": 0.9, "reason": "x"}
                for _ in range(5)
            ],
        )
        router, *_ = self.build(classifier, max_decisions_retained=2)
        agent = make_agent(router)
        for i in range(5):
            await self.run_reply(
                router,
                agent,
                UserMsg(name="user", content="你好"),
                reply_id=f"r_{i}",
            )
        table = agent.state.middle_context["ThinkingRouterMiddleware"]
        self.assertEqual(list(table.keys()), ["r_3", "r_4"])
        self.assertIsNone(read_decision(agent, "WrongKey", "r_4"))


if __name__ == "__main__":
    unittest.main()
