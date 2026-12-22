# -*- coding: utf-8 -*-
"""Clean history builder shared by the router and the prefetch middleware.

The clean history only contains text the user can actually see:

* Only ``agent.state.context`` is inspected (never ``state.summary`` or
  ``middle_context``).
* Only ``TextBlock`` content of ``user`` / ``assistant`` messages is kept.
  ``ThinkingBlock``, ``ToolCallBlock``, ``ToolResultBlock``, ``DataBlock``
  and ``HintBlock`` are ignored.
* For an assistant message that contains tool calls/results, only the text
  produced *after* the last tool block counts as the final reply; process
  chatter such as "let me look that up" is dropped.
* Only complete turns (user message + final assistant reply) are kept, at
  most the most recent ``max_turns`` turns, each message truncated to a
  per-message budget and the whole history capped to a total budget.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from agentscope.message import (
    DataBlock,
    HintBlock,
    Msg,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultBlock,
)

ATTACHMENT_LINE_PREFIX = "[附件:"


@dataclass(frozen=True)
class HistoryBudget:
    """Character budgets for the clean history."""

    max_turns: int = 3
    per_user_chars: int = 400
    per_assistant_chars: int = 500
    total_chars: int = 1800


DEFAULT_BUDGET = HistoryBudget()


def truncate_middle(text: str, limit: int) -> str:
    """Keep the head and tail of ``text`` within ``limit`` characters."""
    if limit <= 0 or len(text) <= limit:
        return text
    if limit <= 8:
        return text[:limit]
    head = (limit - 3) // 2
    tail = limit - 3 - head
    return f"{text[:head]}…{text[-tail:]}"


def _join_text_blocks(blocks: Iterable[Any]) -> str:
    parts = []
    for block in blocks:
        if isinstance(block, TextBlock):
            text = block.text.strip()
            if text:
                parts.append(text)
    return "\n".join(parts)


def user_visible_text(msg: Msg) -> str:
    """Visible text of a user message (text blocks only)."""
    if msg.role != "user":
        return ""
    return _join_text_blocks(msg.content)


def final_assistant_text(msg: Msg) -> str:
    """Visible final-reply text of an assistant message.

    Intermediate process chatter (text produced before tool calls) is
    dropped when the message also contains tool calls / tool results: only
    text blocks after the last tool block are treated as the final reply.
    """
    if msg.role != "assistant":
        return ""
    blocks = list(msg.content)
    tool_indices = [
        i
        for i, block in enumerate(blocks)
        if isinstance(block, (ToolCallBlock, ToolResultBlock))
    ]
    if not tool_indices:
        return _join_text_blocks(blocks)
    last_tool = tool_indices[-1]
    return _join_text_blocks(blocks[last_tool + 1 :])


def extract_turns(
    context: Sequence[Msg],
) -> list[tuple[str, str]]:
    """Extract complete (user, final assistant) text turns from context."""
    turns: list[tuple[str, str]] = []
    pending_user: str | None = None

    for msg in context:
        if isinstance(msg, Msg) and msg.role == "user":
            text = user_visible_text(msg)
            # A new user message closes any dangling turn without a reply.
            pending_user = text
        elif isinstance(msg, Msg) and msg.role == "assistant":
            text = final_assistant_text(msg)
            if pending_user is not None and text:
                turns.append((pending_user, text))
                pending_user = None
    return turns


def format_clean_history(turns: Sequence[tuple[str, str]]) -> str:
    """Render turns as ``[U1] ... / [A1] ...`` lines inside tags."""
    lines: list[str] = ["<clean_history>"]
    for index, (user_text, assistant_text) in enumerate(turns, start=1):
        lines.append(f"[U{index}] {user_text}")
        lines.append(f"[A{index}] {assistant_text}")
    lines.append("</clean_history>")
    return "\n".join(lines)


def clean_history(
    context: Sequence[Msg],
    budget: HistoryBudget | None = None,
    *,
    max_turns: int | None = None,
    total_chars: int | None = None,
    per_user_chars: int | None = None,
    per_assistant_chars: int | None = None,
) -> str:
    """Build the clean history string from ``agent.state.context``."""
    base = budget or DEFAULT_BUDGET
    max_turns = base.max_turns if max_turns is None else max_turns
    total_chars = base.total_chars if total_chars is None else total_chars
    per_user_chars = (
        base.per_user_chars if per_user_chars is None else per_user_chars
    )
    per_assistant_chars = (
        base.per_assistant_chars
        if per_assistant_chars is None
        else per_assistant_chars
    )

    turns = extract_turns(context)
    if max_turns <= 0:
        return format_clean_history([])

    turns = turns[-max_turns:]

    processed: list[tuple[str, str]] = []
    for user_text, assistant_text in turns:
        user_text = " ".join(user_text.split())
        assistant_text = " ".join(assistant_text.split())
        processed.append(
            (
                truncate_middle(user_text, per_user_chars),
                truncate_middle(assistant_text, per_assistant_chars),
            ),
        )

    def _size(items: Sequence[tuple[str, str]]) -> int:
        return sum(len(u) + len(a) + 12 for u, a in items)

    # Drop the oldest turns until the total budget fits.
    while len(processed) > 1 and _size(processed) > total_chars:
        processed.pop(0)

    # Single turn still too long: squeeze the assistant reply first, then
    # the user text, while keeping the user's own words as intact as possible.
    if processed and _size(processed) > total_chars:
        user_text, assistant_text = processed[0]
        overflow = _size(processed) - total_chars
        new_assistant_len = max(40, len(assistant_text) - overflow)
        assistant_text = truncate_middle(assistant_text, new_assistant_len)
        processed[0] = (user_text, assistant_text)

    return format_clean_history(processed)


def normalize_inputs(
    inputs: Msg | Sequence[Msg] | None,
) -> list[Msg]:
    """Normalize ``inputs`` (Msg, list[Msg] or None) into a message list."""
    if inputs is None:
        return []
    if isinstance(inputs, Msg):
        return [inputs]
    if isinstance(inputs, (list, tuple)):
        return [msg for msg in inputs if isinstance(msg, Msg)]
    return []


def _latest_user_msg(
    inputs: Msg | Sequence[Msg] | None,
) -> Msg | None:
    msgs = normalize_inputs(inputs)
    for msg in reversed(msgs):
        if msg.role == "user":
            return msg
    return None


def current_user_text(
    inputs: Msg | Sequence[Msg] | None,
) -> str:
    """Text of the latest user input (attachments remain as placeholders)."""
    msg = _latest_user_msg(inputs)
    if msg is None:
        return ""
    return user_visible_text(msg).strip()


def extract_attachments(
    inputs: Msg | Sequence[Msg] | None,
) -> list[dict]:
    """Attachment metadata carried by the latest user message."""
    msg = _latest_user_msg(inputs)
    if msg is None:
        return []
    raw = msg.metadata.get("attachments") if msg.metadata else None
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def format_attachment_placeholder(att: dict) -> str:
    """``[附件: 文件名, 类型, 约 N 页]`` placeholder for one attachment."""
    filename = str(att.get("filename") or att.get("doc_id") or "未命名")
    kind = str(att.get("kind") or "文件")
    if att.get("pages"):
        detail = f"约 {att['pages']} 页"
    elif att.get("est_tokens"):
        detail = f"约 {att['est_tokens']} 估计 token"
    else:
        detail = "长度未知"
    return f"[附件: {filename}, {kind}, {detail}]"


def attachment_hint(
    inputs: Msg | Sequence[Msg] | None,
) -> str:
    """Attachment placeholder note for the current input, or ``""``."""
    attachments = extract_attachments(inputs)
    if not attachments:
        # Fall back to placeholders already embedded in the user text.
        text = current_user_text(inputs)
        found = [
            match.strip()
            for match in re.findall(r"\[附件:[^\]\n]+\]", text)
        ]
        return " ".join(found)
    return " ".join(format_attachment_placeholder(a) for a in attachments)


def attachment_stats(
    inputs: Msg | Sequence[Msg] | None,
) -> dict:
    """Aggregate attachment facts used by routing heuristics."""
    attachments = extract_attachments(inputs)
    pages = sum(int(a.get("pages") or 0) for a in attachments)
    est_tokens = sum(int(a.get("est_tokens") or 0) for a in attachments)
    return {
        "count": len(attachments),
        "pages": pages,
        "est_tokens": est_tokens,
        "has_attachment": bool(attachments),
        "has_long_attachment": any(bool(a.get("long")) for a in attachments),
    }
