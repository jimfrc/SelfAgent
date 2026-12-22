# -*- coding: utf-8 -*-
"""Offline fakes for AgentScope chat models used by the test-suite."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from agentscope.formatter import DashScopeChatFormatter
from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatModelBase, ChatResponse


class FakeChatModel(ChatModelBase):
    """Scripted chat model that never touches the network.

    ``replies`` items may be:
      * ``str`` -> a complete text response
      * ``list[block]`` -> a complete response with the given content blocks
      * ``Exception`` -> raised on call
      * callable(messages, tools) -> returns one of the above
    ``structured`` items are dicts (or exceptions) returned as
    ``generate_structured_output(...).content``.
    """

    def __init__(
        self,
        name: str = "fake",
        *,
        replies: list[Any] | None = None,
        structured: list[Any] | None = None,
        delay: float = 0.0,
    ) -> None:
        # Intentionally bypass ChatModelBase.__init__ (no credentials needed).
        self.model = name
        self.stream = False
        self.formatter = DashScopeChatFormatter()
        self.max_continuations = 0
        self.max_retries = 0
        self.retry_delay = 0.0
        self.context_size = 131072
        self.credential = None
        self.raise_on_refusal = False
        self.raise_on_content_filter = False
        self.calls: list[dict] = []
        self.structured_calls: list[dict] = []
        self._replies = list(replies or [])
        self._structured = list(structured or [])
        self.delay = delay

    async def __call__(
        self,
        messages: list,
        tools: list | None = None,
        tool_choice: Any = None,
        **kwargs: Any,
    ) -> ChatResponse:
        snapshot = list(messages)
        self.calls.append(
            {
                "messages": snapshot,
                "tools": tools,
                "tool_choice": tool_choice,
                "kwargs": kwargs,
            },
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        if not self._replies:
            return ChatResponse(
                content=[TextBlock(text="（fake）默认回复")],
                is_last=True,
            )
        item = self._replies.pop(0)
        if callable(item):
            item = item(snapshot, tools)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, str):
            return ChatResponse(content=[TextBlock(text=item)], is_last=True)
        return ChatResponse(content=list(item), is_last=True)

    async def generate_structured_output(
        self,
        messages: list,
        structured_model: Any,
        **kwargs: Any,
    ) -> SimpleNamespace:
        self.structured_calls.append(
            {
                "messages": list(messages),
                "schema": structured_model,
                "kwargs": kwargs,
            },
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        if not self._structured:
            raise RuntimeError("FakeChatModel: no scripted structured output")
        item = self._structured.pop(0)
        if callable(item):
            item = item(messages)
        if isinstance(item, BaseException):
            raise item
        return SimpleNamespace(content=item)


def tool_call(call_id: str, name: str, arguments: dict) -> ToolCallBlock:
    import json

    return ToolCallBlock(
        id=call_id,
        name=name,
        input=json.dumps(arguments, ensure_ascii=False),
    )
