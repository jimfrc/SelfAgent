# -*- coding: utf-8 -*-
"""Registry of specialist sub-agents (knowledge / drawing / PPT / ...)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from .base import (
    SubAgent,
    SubAgentContext,
    SubAgentError,
    SubAgentResult,
)

MAX_SUBAGENT_DEPTH = 3

# Friendly aliases the calling model or user may use instead of canonical names.
ALIASES: dict[str, str] = {
    "kb": "knowledge",
    "knowledge_base": "knowledge",
    "knowledge_assistant": "knowledge",
    "知识助手": "knowledge",
    "知识库": "knowledge",
    "draw": "drawing",
    "chart": "drawing",
    "charts": "drawing",
    "绘图": "drawing",
    "chart_agent": "drawing",
    "slides": "ppt",
    "pptx": "ppt",
    "presentation": "ppt",
    "ppt_agent": "ppt",
    "幻灯片": "ppt",
}


class SubAgentRegistry:
    """Holds all registered sub-agents and dispatches tasks to them."""

    def __init__(self) -> None:
        self._agents: dict[str, SubAgent] = {}

    # ------------------------------------------------------------------
    # Registration / lookup
    # ------------------------------------------------------------------
    def register(self, agent: SubAgent) -> None:
        name = (getattr(agent, "name", "") or "").strip().lower()
        if not name:
            raise ValueError("子 Agent 必须声明非空 name。")
        if name in self._agents:
            raise ValueError(f"子 Agent '{name}' 已注册。")
        self._agents[name] = agent

    def canonical(self, name: str | None) -> str | None:
        key = (name or "").strip().lower()
        if key in self._agents:
            return key
        alias = ALIASES.get(key) or ALIASES.get((name or "").strip())
        if alias and alias in self._agents:
            return alias
        return None

    def get(self, name: str) -> SubAgent | None:
        key = self.canonical(name)
        return self._agents.get(key) if key else None

    def names(self) -> list[str]:
        return list(self._agents)

    def list_info(self) -> list[dict[str, Any]]:
        return [agent.info() for agent in self._agents.values()]

    def describe(self) -> str:
        lines = []
        for agent in self._agents.values():
            caps = "、".join(agent.capabilities)
            lines.append(
                f"- {agent.name}（{agent.title}）：{agent.description}"
                + (f" 能力：{caps}" if caps else ""),
            )
        return "\n".join(lines) or "（暂无已注册的子 Agent）"

    def visible(self, exclude: Iterable[str] = ()) -> list[SubAgent]:
        excluded = {
            self.canonical(name) or str(name).strip().lower()
            for name in exclude
        }
        return [
            agent for name, agent in self._agents.items() if name not in excluded
        ]

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------
    async def run(
        self,
        name: str,
        task: str,
        *,
        runtime: Any,
        session_id: str | None = None,
        depth: int = 0,
    ) -> SubAgentResult:
        agent = self.get(name)
        if agent is None:
            available = "、".join(self._agents) or "无"
            raise SubAgentError(
                f"未知子 Agent '{name}'。可用子 Agent: {available}",
            )
        if depth > MAX_SUBAGENT_DEPTH:
            raise SubAgentError("子 Agent 委派层级过深，已中止。")
        output_dir = Path(runtime.settings.data_dir) / "outputs"
        context = SubAgentContext(
            runtime=runtime,
            output_dir=output_dir,
            session_id=session_id,
            depth=depth,
        )
        return await agent.run(task, context)


def build_subagent_registry(runtime: Any) -> SubAgentRegistry:
    """Create the default registry with the built-in sub-agents."""
    from ..drawing import DrawingSubAgent
    from ..knowledge import KnowledgeSubAgent
    from ..ppt import PptSubAgent

    registry = SubAgentRegistry()
    registry.register(KnowledgeSubAgent())
    registry.register(DrawingSubAgent())
    registry.register(PptSubAgent())
    return registry
