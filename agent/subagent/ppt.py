# -*- coding: utf-8 -*-
"""PPT sub-agent configuration (declarative only).

Work instructions and tool parameter docs live in ``agent/skills/ppt/SKILL.md``;
the tool builder lives in ``agent/tools/ppt.py`` and is referenced explicitly
below (lazy-loaded on the first ``skill_call``).
PPTX generation stays in ``agent/skills/ppt/scripts/pptx_writer.py``.
"""
from __future__ import annotations

from .config.base import ConfiguredSubAgent, SubAgentConfig

CONFIG = SubAgentConfig(
    name="ppt",
    title="PPT Agent",
    description=(
        "把主题、要点或汇报材料整理成结构化的 .pptx 演示文稿（16:9），"
        "支持封面/正文/章节/双栏/引语/结束页、6 套主题配色与演讲者备注。"
    ),
    capabilities=(
        "演示文稿大纲规划",
        "生成 .pptx（多版式、主题配色）",
        "演讲者备注",
    ),
    # ---- skill / tool / mcp / ReAct configuration ----
    skills=("ppt",),
    # 显式引用通用工具目录中的 builder（首次 skill_call 时懒加载）
    tool_scripts=(
        ("ppt", "agent.tools.ppt:build_ppt_tools"),
    ),
    tools=("Skill", "skill_call", "ppt_create"),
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
        "你是 PPT 子 Agent（ppt）。请先调用 Skill 工具查看 ppt 技能获取工作规范与工具参数说明，"
        "再通过 skill_call(skill=\"ppt\", tool=..., arguments={...}) 调用 ppt_create 生成 .pptx 文件，"
        "并回复生成结果与文件路径。"
    ),
)


class PptSubAgent(ConfiguredSubAgent):
    """PPT 子 Agent。"""

    config = CONFIG
