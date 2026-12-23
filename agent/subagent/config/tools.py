# -*- coding: utf-8 -*-
"""Tools that let the calling agent discover and delegate to sub-agents."""
from __future__ import annotations

from typing import Any, Iterable

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolBase, ToolChunk

from .base import SubAgentError
from .registry import SubAgentRegistry

ALLOW = PermissionDecision(
    behavior=PermissionBehavior.ALLOW,
    message="子 Agent 委派工具，自动允许。",
)


def _chunk(text: str, state: ToolResultState = ToolResultState.SUCCESS) -> ToolChunk:
    return ToolChunk(content=[TextBlock(text=text)], state=state)


def _error_chunk(text: str) -> ToolChunk:
    return _chunk(text, ToolResultState.ERROR)


def build_subagent_tools(
    registry: SubAgentRegistry,
    runtime: Any,
    *,
    exclude: Iterable[str] = (),
    session_id: str = "",
) -> list[ToolBase]:
    """Create ``subagent_list`` and ``subagent_run`` tools.

    ``exclude`` hides sub-agents that must not be invoked from the current
    agent (typically itself), preventing recursive delegation loops.
    """
    excluded = {
        registry.canonical(name) or str(name).strip().lower()
        for name in exclude
    }

    def _visible_agents() -> list[Any]:
        return [
            agent
            for agent in registry.visible(excluded)
        ]

    async def subagent_list() -> ToolChunk:
        """列出当前可委派的子 Agent 及其能力说明。"""
        agents = _visible_agents()
        if not agents:
            return _chunk("当前没有可委派的子 Agent。")
        lines = ["可委派的子 Agent："]
        for agent in agents:
            caps = "、".join(agent.capabilities)
            lines.append(f"- {agent.name}（{agent.title}）：{agent.description}")
            if caps:
                lines.append(f"  能力：{caps}")
        return _chunk("\n".join(lines))

    async def subagent_run(agent: str, task: str) -> ToolChunk:
        """把自包含的任务委派给指定子 Agent，返回结果与生成的产物路径。"""
        target = (agent or "").strip()
        text = (task or "").strip()
        if not target:
            return _error_chunk("参数 agent 不能为空，请先调用 subagent_list 查看可用子 Agent。")
        if not text:
            return _error_chunk("参数 task 不能为空，请写清要委派的自包含任务说明。")
        canonical = registry.canonical(target)
        if canonical is None:
            available = "、".join(a.name for a in _visible_agents()) or "无"
            return _error_chunk(
                f"未知子 Agent '{target}'。可用子 Agent: {available}",
            )
        if canonical in excluded:
            return _error_chunk(
                f"子 Agent '{canonical}' 不能委派给自身，请直接处理或选择其他子 Agent。",
            )
        try:
            result = await registry.run(
                canonical,
                text,
                runtime=runtime,
                session_id=session_id or None,
            )
        except SubAgentError as exc:
            return _error_chunk(f"子 Agent '{canonical}' 执行失败：{exc}")
        except Exception as exc:  # model / network / tool failure
            return _error_chunk(
                f"子 Agent '{canonical}' 执行失败：{type(exc).__name__}: {exc}",
            )
        return _chunk(result.render())

    return [
        FunctionTool(
            subagent_list,
            name="subagent_list",
            description=(
                "列出当前可委派的专业子 Agent（如知识库助手、绘图 Agent、PPT Agent）"
                "及其名称与能力说明。"
            ),
            input_schema={
                "type": "object",
                "properties": {},
                "required": [],
            },
            is_concurrency_safe=True,
            is_read_only=True,
            permission=ALLOW,
        ),
        FunctionTool(
            subagent_run,
            name="subagent_run",
            description=(
                "把任务委派给专业子 Agent 执行。可用 agent 名称请先用 subagent_list 查询，"
                "常见有 drawing（图表/流程图/SVG 绘图）、ppt（生成 .pptx 演示文稿）。"
                "task 必须自包含：写清主题、数据或要点、风格/受众、文件名等，"
                "因为子 Agent 看不到当前对话上下文。返回子 Agent 的总结与产物文件路径。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "agent": {
                        "type": "string",
                        "description": "子 Agent 名称，例如 drawing、ppt",
                    },
                    "task": {
                        "type": "string",
                        "description": "自包含的任务说明，包含所有必要数据、要求和期望产物",
                    },
                },
                "required": ["agent", "task"],
            },
            is_concurrency_safe=False,
            is_read_only=False,
            permission=ALLOW,
        ),
    ]
