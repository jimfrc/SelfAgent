# -*- coding: utf-8 -*-
"""Registry of specialist sub-agents (knowledge / drawing / PPT / ...)."""
from __future__ import annotations

import asyncio
import time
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

    def set_evolved(self, agents: Iterable[SubAgent]) -> None:
        """Replace all ``origin == 'evolved'`` agents with a fresh list."""
        for name in [
            name for name, agent in self._agents.items()
            if getattr(agent, "origin", "") == "evolved"
        ]:
            self._agents.pop(name, None)
        for agent in agents:
            name = (getattr(agent, "name", "") or "").strip().lower()
            if not name or name in self._agents:
                continue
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
        evolved = getattr(agent, "origin", "") == "evolved"
        if evolved and depth > 0:
            raise SubAgentError(
                "自进化子 Agent 仅允许由主 Agent 直接调用，禁止子 Agent 之间递归委派。",
            )
        if evolved:
            max_calls = int(getattr(agent, "max_calls_per_session", 5) or 5)
            usage = getattr(runtime, "_evolved_subagent_usage", None)
            if not isinstance(usage, dict):
                usage = {}
                try:
                    setattr(runtime, "_evolved_subagent_usage", usage)
                except Exception:
                    pass
            usage_key = (str(session_id or "_default"), agent.name)
            used = int(usage.get(usage_key, 0))
            if used >= max_calls:
                raise SubAgentError(
                    f"自进化子 Agent '{agent.name}' 已达到本会话调用上限（{max_calls} 次）。",
                )
            usage[usage_key] = used + 1
        output_dir = Path(runtime.settings.data_dir) / "outputs"
        context = SubAgentContext(
            runtime=runtime,
            output_dir=output_dir,
            session_id=session_id,
            depth=depth,
        )
        if not evolved:
            return await agent.run(task, context)
        proposal_id = str(getattr(agent, "proposal_id", "") or "")
        timeout = float(getattr(agent, "max_runtime_seconds", 90) or 90)
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(agent.run(task, context), timeout=timeout)
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            try:
                runtime.evolution.record_published_subagent_result(
                    proposal_id,
                    ok=False,
                    error=f"{type(exc).__name__}: {exc}",
                    elapsed_ms=elapsed_ms,
                )
            except Exception:
                pass
            if isinstance(exc, asyncio.TimeoutError):
                raise SubAgentError(
                    f"自进化子 Agent '{agent.name}' 执行超时（>{timeout}s），已中止。",
                ) from exc
            raise
        elapsed_ms = int((time.monotonic() - started) * 1000)
        try:
            runtime.evolution.record_published_subagent_result(
                proposal_id,
                ok=True,
                elapsed_ms=elapsed_ms,
            )
        except Exception:
            pass
        result.metadata.setdefault("elapsed_ms", elapsed_ms)
        result.metadata.setdefault("origin", "evolved")
        return result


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
