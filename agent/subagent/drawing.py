# -*- coding: utf-8 -*-
"""Drawing sub-agent configuration (declarative only).

Work instructions and tool parameter docs live in ``agent/skills/drawing/SKILL.md``;
the tool builder lives in ``agent/tools/drawing.py`` and is referenced
explicitly below (lazy-loaded on the first ``skill_call``).
SVG rendering/validation scripts stay in ``agent/skills/drawing/scripts/charts.py``.
"""
from __future__ import annotations

from .config.base import ConfiguredSubAgent, SubAgentConfig

CONFIG = SubAgentConfig(
    name="drawing",
    title="绘图 Agent",
    description=(
        "根据数据或描述生成 SVG 图表与图形：柱状图/折线图/饼图/环形图、"
        "流程图、架构图、思维导图、示意图和插画，并保存为可查看的 .svg 文件。"
    ),
    capabilities=(
        "数据统计图表（柱状/折线/饼图/环形）",
        "流程图与架构图",
        "示意图与 SVG 插画",
    ),
    # ---- skill / tool / mcp / ReAct configuration ----
    skills=("drawing",),
    # 显式引用通用工具目录中的 builder（首次 skill_call 时懒加载）
    tool_scripts=(
        ("drawing", "agent.tools.drawing:build_drawing_tools"),
    ),
    tools=("Skill", "skill_call", "drawing_chart", "drawing_create_svg"),
    # MCP servers (optional), e.g.:
    # mcps=(
    #     {
    #         "name": "filesystem",
    #         "type": "stdio",          # "stdio" or "http"
    #         "command": "npx",
    #         "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
    #         "env": {},                # optional
    #         "cwd": None,              # optional
    #         "stateful": True,         # default True for stdio, False for http
    #         "enabled": False,         # set True to enable
    #     },
    # ),
    mcps=(),
    max_iters=10,
    model_tier="standard",
    middlewares=(),
    system_prompt=(
        "你是绘图子 Agent（drawing）。请先调用 Skill 工具查看 drawing 技能获取工作规范与工具参数说明，"
        "再通过 skill_call(skill=\"drawing\", tool=..., arguments={...}) 执行绘图工具；"
        "回复时说明生成的产物文件与路径。"
    ),
)


class DrawingSubAgent(ConfiguredSubAgent):
    """绘图子 Agent。"""

    config = CONFIG
