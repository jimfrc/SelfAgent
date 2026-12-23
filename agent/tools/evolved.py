# -*- coding: utf-8 -*-
"""Runtime tools exposing approved self-written tools and skills (P4)."""
from __future__ import annotations

from typing import Any

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolBase, ToolChunk

from ..evolution.tool_proposals import (
    active_published_skills,
    active_published_tools,
    call_published_tool,
    read_published_skill,
)

ALLOW = PermissionDecision(
    behavior=PermissionBehavior.ALLOW,
    message="自进化工具/技能调用（沙箱执行、已人工审批）。",
)


def _chunk(text: str, state: ToolResultState = ToolResultState.SUCCESS) -> ToolChunk:
    return ToolChunk(content=[TextBlock(text=text)], state=state)


def build_evolved_tools(evolution_store: Any) -> list[ToolBase]:
    """Create evolved_tool_list / evolved_tool_call / evolved_skill_read."""

    async def evolved_tool_list() -> ToolChunk:
        """列出已生效的自进化工具与技能。"""
        tools = active_published_tools(evolution_store)
        skills = active_published_skills(evolution_store)
        if not tools and not skills:
            return _chunk("当前没有已生效的自进化工具或技能。")
        lines: list[str] = []
        if tools:
            lines.append("已生效的自进化工具：")
            for tool in tools:
                params = tool.get("parameters") or {}
                props = list((params.get("properties") or {}).keys())
                lines.append(
                    f"- {tool['name']}：{tool.get('description', '')}"
                    + (f"（参数: {', '.join(props)}）" if props else ""),
                )
        if skills:
            lines.append("已生效的自进化技能：")
            for skill in skills:
                lines.append(
                    f"- {skill['name']}：{skill.get('description', '')}"
                    "（用 evolved_skill_read 查看完整规范）",
                )
        return _chunk("\n".join(lines))

    async def evolved_tool_call(
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> ToolChunk:
        """调用已生效的自进化工具（在隔离沙箱中执行）。"""
        name = (tool_name or "").strip()
        if not name:
            raise ValueError("tool_name 不能为空")
        if arguments is not None and not isinstance(arguments, dict):
            raise ValueError("arguments 必须是对象")
        result = call_published_tool(evolution_store, name, arguments or {})
        if not result.get("ok"):
            return _chunk(
                f"自进化工具 '{name}' 执行失败：{result.get('error') or '未知错误'}",
                ToolResultState.ERROR,
            )
        lines = [f"[自进化工具:{name}] 执行成功", str(result.get("result") or "")]
        for path in result.get("artifact_paths") or []:
            lines.append(f"输出文件: {path}")
        return _chunk("\n".join(lines).strip())

    async def evolved_skill_read(name: str) -> ToolChunk:
        """读取已生效自进化技能的 SKILL.md 规范。"""
        key = (name or "").strip()
        if not key:
            raise ValueError("name 不能为空")
        content = read_published_skill(evolution_store, key)
        if content is None:
            return _chunk(
                f"未找到已生效的自进化技能 '{key}'，请先用 evolved_tool_list 查看。",
                ToolResultState.ERROR,
            )
        if len(content) > 12000:
            content = content[:12000] + "\n…（已截断）"
        return _chunk(content)

    return [
        FunctionTool(
            evolved_tool_list,
            name="evolved_tool_list",
            description="列出已生效的自进化工具与技能（经人工审批并发布）。",
            input_schema={"type": "object", "properties": {}, "required": []},
            is_concurrency_safe=True,
            is_read_only=True,
            permission=ALLOW,
        ),
        FunctionTool(
            evolved_tool_call,
            name="evolved_tool_call",
            description=(
                "调用一个已生效的自进化工具，arguments 为工具声明的参数对象。"
                "工具在隔离沙箱中执行，输出文件会保存到 data/outputs/evolved/<name>/。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "tool_name": {"type": "string", "description": "工具名，先用 evolved_tool_list 查询"},
                    "arguments": {
                        "type": "object",
                        "description": "工具参数对象",
                        "additionalProperties": True,
                        "default": {},
                    },
                },
                "required": ["tool_name"],
            },
            is_concurrency_safe=False,
            is_read_only=False,
            permission=ALLOW,
        ),
        FunctionTool(
            evolved_skill_read,
            name="evolved_skill_read",
            description="读取已生效自进化技能的 SKILL.md 规范（先用 evolved_tool_list 查询可用技能名）。",
            input_schema={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
            is_concurrency_safe=True,
            is_read_only=True,
            permission=ALLOW,
        ),
    ]
