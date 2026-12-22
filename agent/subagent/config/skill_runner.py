# -*- coding: utf-8 -*-
"""Lazy loader and dispatcher for skill tool scripts.

Sub-agents do not register business tools directly in their Toolkit.  Instead
each sub-agent's ``agent.py`` declares explicit ``tool_scripts`` references::

    tool_scripts=(
        ("drawing", "agent.tools.drawing:build_drawing_tools"),
    )

Each target is ``python.module.path:function`` returning ``list[ToolBase]``
for the given ``(runtime, bundle, context)``.  The module is imported lazily on
the first ``skill_call`` for that skill, so neither tool implementations nor
their JSON schemas occupy the prompt until actually used.  A skill may list
multiple targets; their tools are merged.

The model first calls the built-in ``Skill`` tool to read ``SKILL.md`` (tool
names and parameter docs), then executes tools via the small generic
``skill_call(skill, tool, arguments)`` dispatcher.
"""
from __future__ import annotations

import importlib
import json
from typing import Any

import jsonschema
from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolBase, ToolChunk

ALLOW = PermissionDecision(
    behavior=PermissionBehavior.ALLOW,
    message="技能脚本调度工具，自动允许。",
)


class SkillToolError(RuntimeError):
    """Raised when a skill script or tool cannot be resolved/executed."""


def _chunk(
    text: str,
    state: ToolResultState = ToolResultState.SUCCESS,
) -> ToolChunk:
    return ToolChunk(content=[TextBlock(text=text)], state=state)


class SkillToolRunner:
    """Resolve ``tool_scripts`` targets and dispatch tool calls lazily."""

    def __init__(
        self,
        runtime: Any,
        bundle: Any,
        context: Any,
        skills: tuple[str, ...],
        *,
        tool_scripts: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.runtime = runtime
        self.bundle = bundle
        self.context = context
        self.skills = tuple(skills or ())
        # skill -> ["module.path:function", ...] declared in agent.py
        self._targets: dict[str, list[str]] = {}
        for skill, target in tool_scripts or ():
            self._targets.setdefault(str(skill), []).append(str(target))
        self._builders: dict[str, list[Any]] = {}
        self._tools: dict[str, dict[str, ToolBase]] = {}

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------
    def script_skills(self) -> list[str]:
        """Configured skills that provide at least one tool script target."""
        return [skill for skill in self.skills if self._targets.get(skill)]

    def tool_script_references(self) -> list[dict[str, str]]:
        return [
            {"skill": skill, "target": target}
            for skill in self.skills
            for target in self._targets.get(skill, [])
        ]

    # ------------------------------------------------------------------
    # Lazy loading
    # ------------------------------------------------------------------
    def _resolve_builders(self, skill: str) -> list[Any]:
        if skill in self._builders:
            return self._builders[skill]
        targets = self._targets.get(skill, [])
        if not targets:
            raise SkillToolError(
                f"技能 '{skill}' 未在子 Agent 的 agent.py 中配置 tool_scripts。"
                f"可执行脚本的技能: {', '.join(self.script_skills()) or '无'}",
            )
        builders: list[Any] = []
        for target in targets:
            module_name, func_name = target.split(":", 1)
            try:
                module = importlib.import_module(module_name)
            except Exception as exc:
                raise SkillToolError(
                    f"加载技能 '{skill}' 的工具脚本 '{module_name}' 失败："
                    f"{type(exc).__name__}: {exc}",
                ) from exc
            builder = getattr(module, func_name, None)
            if not callable(builder):
                raise SkillToolError(
                    f"工具脚本 '{target}' 中找不到可调用函数。",
                )
            builders.append(builder)
        self._builders[skill] = builders
        return builders

    def _tools_for(self, skill: str) -> dict[str, ToolBase]:
        if skill in self._tools:
            return self._tools[skill]
        builders = self._resolve_builders(skill)
        mapping: dict[str, ToolBase] = {}
        for builder in builders:
            try:
                built = builder(self.runtime, self.bundle, self.context) or []
            except Exception as exc:
                raise SkillToolError(
                    f"构建技能 '{skill}' 的工具失败：{type(exc).__name__}: {exc}",
                ) from exc
            for tool in built:
                name = str(getattr(tool, "name", "") or "")
                if not name:
                    continue
                if name in mapping:
                    raise SkillToolError(
                        f"技能 '{skill}' 的工具名重复: '{name}'",
                    )
                mapping[name] = tool
        if not mapping:
            raise SkillToolError(f"技能 '{skill}' 的工具脚本没有构建出任何工具。")
        self._tools[skill] = mapping
        return mapping

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------
    async def call(
        self,
        skill: str,
        tool: str,
        arguments: Any = None,
    ) -> ToolChunk:
        skill_key = (skill or "").strip()
        tool_name = (tool or "").strip()
        if skill_key not in self.skills:
            raise SkillToolError(
                f"技能 '{skill_key}' 未在子 Agent 配置中启用。"
                f"已启用技能: {', '.join(self.skills) or '无'}",
            )
        args = arguments
        if args is None:
            args = {}
        elif isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except json.JSONDecodeError as exc:
                raise SkillToolError(f"arguments 不是合法 JSON：{exc}") from exc
        if not isinstance(args, dict):
            raise SkillToolError("arguments 必须是 JSON 对象。")

        tools = self._tools_for(skill_key)
        if not tool_name:
            raise SkillToolError(
                f"缺少 tool 名。技能 '{skill_key}' 可用工具: "
                f"{', '.join(sorted(tools))}",
            )
        tool_obj = tools.get(tool_name)
        if tool_obj is None:
            raise SkillToolError(
                f"技能 '{skill_key}' 未定义工具 '{tool_name}'。"
                f"可用工具: {', '.join(sorted(tools))}",
            )
        schema = getattr(tool_obj, "input_schema", None) or {}
        try:
            jsonschema.validate(instance=args, schema=schema)
        except jsonschema.ValidationError as exc:
            raise SkillToolError(
                f"工具 '{skill_key}/{tool_name}' 参数校验失败：{exc.message}",
            ) from exc

        try:
            result = tool_obj(**args)
            if hasattr(result, "__await__"):
                result = await result
        except Exception as exc:
            return _chunk(
                f"工具 '{skill_key}/{tool_name}' 执行失败："
                f"{type(exc).__name__}: {exc}",
                ToolResultState.ERROR,
            )
        if isinstance(result, ToolChunk):
            return ToolChunk(
                content=list(result.content),
                state=result.state,
                metadata=dict(result.metadata or {}),
            )
        if isinstance(result, str):
            return _chunk(result)
        content = getattr(result, "content", None)
        if content is not None:
            return ToolChunk(
                content=list(content),
                state=getattr(result, "state", ToolResultState.SUCCESS),
            )
        return _chunk(str(result))


def build_skill_call_tool(runner: SkillToolRunner) -> ToolBase:
    """Create the small generic ``skill_call`` dispatcher tool."""

    async def skill_call(
        skill: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
    ) -> ToolChunk:
        """按需执行技能 scripts 中定义的子工具。"""
        try:
            return await runner.call(skill, tool, arguments)
        except SkillToolError as exc:
            return _chunk(str(exc), ToolResultState.ERROR)

    available = "、".join(runner.script_skills()) or "无"
    return FunctionTool(
        skill_call,
        name="skill_call",
        description=(
            "按需调用技能工具脚本中的子工具。所有业务工具（attachment_*、dictionary_*、"
            "reference_read、drawing_chart、drawing_create_svg、ppt_create 等）都通过本工具执行。"
            "请先用 Skill 工具阅读对应技能说明，确认 tool 名称与 arguments 字段后再调用；"
            f"当前提供可执行脚本的技能: {available}。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "skill": {
                    "type": "string",
                    "description": "技能名，如 knowledge / drawing / ppt",
                },
                "tool": {
                    "type": "string",
                    "description": "技能工具脚本中的工具名，见对应 SKILL.md",
                },
                "arguments": {
                    "type": "object",
                    "description": "传给子工具的参数对象（JSON 对象），字段见对应 SKILL.md；无参数可省略",
                },
            },
            "required": ["skill", "tool"],
        },
        is_concurrency_safe=False,
        is_read_only=False,
        permission=ALLOW,
    )
