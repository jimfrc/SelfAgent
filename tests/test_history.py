# -*- coding: utf-8 -*-
"""Tests for the clean history builder."""
from __future__ import annotations

import unittest

from agentscope.message import (
    AssistantMsg,
    DataBlock,
    HintBlock,
    Base64Source,
    Msg,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultBlock,
    UserMsg,
)

from agent.history import (
    HistoryBudget,
    attachment_hint,
    attachment_stats,
    clean_history,
    current_user_text,
    extract_turns,
    final_assistant_text,
    format_clean_history,
)


def _user(text: str, **metadata) -> Msg:
    return UserMsg(name="user", content=text, metadata=metadata or None)


def _assistant_blocks(blocks: list, reply_id: str = "r1") -> Msg:
    return Msg(id=reply_id, role="assistant", name="assistant", content=blocks)


class CleanHistoryTests(unittest.TestCase):
    def test_only_visible_text_of_final_replies(self) -> None:
        context = [
            _user("第一轮问题"),
            _assistant_blocks(
                [
                    ThinkingBlock(thinking="内部思考不应出现"),
                    TextBlock(text="我先查一下资料……"),
                    ToolCallBlock(id="t1", name="attachment_outline", input="{}"),
                    ToolResultBlock(id="t1", name="attachment_outline", output="结果"),
                    HintBlock(hint="<system-reminder>time</system-reminder>"),
                    DataBlock(source=Base64Source(data="AAAA", media_type="image/png")),
                    TextBlock(text="第一轮最终回复"),
                ],
                reply_id="r1",
            ),
            _user("第二轮问题"),
            _assistant_blocks([TextBlock(text="第二轮最终回复")], reply_id="r2"),
        ]
        history = clean_history(context)
        self.assertIn("[U1] 第一轮问题", history)
        self.assertIn("[A1] 第一轮最终回复", history)
        self.assertIn("[U2] 第二轮问题", history)
        self.assertIn("[A2] 第二轮最终回复", history)
        self.assertNotIn("内部思考", history)
        self.assertNotIn("我先查一下", history)
        self.assertNotIn("attachment_outline", history)
        self.assertNotIn("time", history)
        self.assertTrue(history.startswith("<clean_history>"))
        self.assertTrue(history.endswith("</clean_history>"))

    def test_ignores_system_summary_and_intermediate_messages(self) -> None:
        # Assistant message with tool calls and no text after them: skipped.
        context = [
            _user("问题"),
            _assistant_blocks(
                [
                    TextBlock(text="过程话术"),
                    ToolCallBlock(id="t1", name="skill", input="{}"),
                ],
            ),
            _assistant_blocks([TextBlock(text="另一个助手消息")], reply_id="rx"),
        ]
        turns = extract_turns(context)
        self.assertEqual(turns, [("问题", "另一个助手消息")])

    def test_only_last_three_complete_turns_and_current_not_included(self) -> None:
        context = []
        for i in range(1, 6):
            context.append(_user(f"问题{i}"))
            context.append(AssistantMsg(name="assistant", content=f"回答{i}"))
        # A dangling new user message (e.g. current input already appended)
        # must not appear as a complete turn nor leak into history.
        context.append(_user("当前问题"))
        history = clean_history(context)
        self.assertNotIn("问题1", history)
        self.assertNotIn("问题2", history)
        self.assertIn("[U1] 问题3", history)
        self.assertIn("[U3] 问题5", history)
        self.assertNotIn("当前问题", history)
        self.assertEqual(history.count("<clean_history>"), 1)

    def test_per_message_truncation_keeps_head_and_tail(self) -> None:
        long_user = "开头" + "中" * 1000 + "结尾"
        context = [_user(long_user), AssistantMsg(name="assistant", content="答" * 900)]
        history = clean_history(
            context,
            HistoryBudget(
                max_turns=3,
                per_user_chars=50,
                per_assistant_chars=40,
                total_chars=1800,
            ),
        )
        self.assertIn("开头", history)
        self.assertIn("结尾", history)
        self.assertIn("…", history)
        # Each rendered line respects its per-message budget.
        user_line = [l for l in history.splitlines() if l.startswith("[U1]")][0]
        self.assertLessEqual(len(user_line), len("[U1] ") + 50)

    def test_total_budget_drops_oldest_turns(self) -> None:
        context = []
        for i in range(1, 4):
            context.append(_user(f"问题{i}" + "甲" * 80))
            context.append(AssistantMsg(name="assistant", content=f"回答{i}" + "乙" * 80))
        history = clean_history(
            context,
            HistoryBudget(
                max_turns=3,
                per_user_chars=400,
                per_assistant_chars=500,
                total_chars=220,
            ),
        )
        self.assertNotIn("问题1", history)
        self.assertIn("问题3", history)
        self.assertLessEqual(len(history), 400)

    def test_empty_context(self) -> None:
        self.assertEqual(
            clean_history([]),
            "<clean_history>\n</clean_history>",
        )
        self.assertEqual(format_clean_history([]), "<clean_history>\n</clean_history>")

    def test_final_assistant_text_drops_process_talk(self) -> None:
        msg = _assistant_blocks(
            [
                TextBlock(text="让我先看看"),
                ToolCallBlock(id="t", name="x", input="{}"),
                ToolResultBlock(id="t", name="x", output="ok"),
                TextBlock(text="结论如下"),
            ],
        )
        self.assertEqual(final_assistant_text(msg), "结论如下")
        plain = _assistant_blocks([TextBlock(text="a"), TextBlock(text="b")])
        self.assertEqual(final_assistant_text(plain), "a\nb")

    def test_current_user_text_and_attachment_hint(self) -> None:
        msg = _user(
            "总结这份附件\n\n[附件: report.pdf, PDF, 约 12 页]",
            attachments=[
                {
                    "doc_id": "d_1",
                    "filename": "report.pdf",
                    "kind": "PDF",
                    "pages": 12,
                    "est_tokens": 30000,
                    "long": True,
                },
            ],
        )
        self.assertIn("总结这份附件", current_user_text(msg))
        hint = attachment_hint(msg)
        self.assertEqual(hint, "[附件: report.pdf, PDF, 约 12 页]")
        stats = attachment_stats(msg)
        self.assertTrue(stats["has_attachment"])
        self.assertTrue(stats["has_long_attachment"])
        self.assertEqual(stats["pages"], 12)

    def test_attachment_hint_falls_back_to_embedded_placeholder(self) -> None:
        msg = _user("总结 [附件: notes.md, Markdown, 约 1 页]")
        self.assertEqual(attachment_hint(msg), "[附件: notes.md, Markdown, 约 1 页]")
        self.assertFalse(attachment_stats(msg)["has_attachment"])


if __name__ == "__main__":
    unittest.main()
