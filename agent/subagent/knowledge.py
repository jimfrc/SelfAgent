# -*- coding: utf-8 -*-
"""Knowledge assistant sub-agent configuration (declarative only).

Work instructions and tool parameter docs live in ``agent/skills/knowledge/SKILL.md``;
tool implementations are shared builders in ``agent/tools/`` and are referenced
explicitly below (lazy-loaded on the first ``skill_call``).
``agent/skills/attachment-summary/`` holds summary templates & reference docs.
"""
from __future__ import annotations

from .config.base import ConfiguredSubAgent, SubAgentConfig

CONFIG = SubAgentConfig(
    name="knowledge",
    title="知识库助手",
    description=(
        "面向附件结构化总结（纪要/研报/合同/财报/学习材料）、资料库术语查询、"
        "指标量化计算与时效性问答的知识助手；处理需要附件或资料库依据的深度任务。"
    ),
    capabilities=(
        "长文档与附件结构化总结",
        "合同审阅与财报解读",
        "资料库术语/场景检索与指标量化计算",
        "时效性信息问答",
    ),
    # ---- skill / tool / mcp / ReAct configuration ----
    skills=("knowledge", "attachment-summary"),
    # 显式引用共享工具 builder（首次 skill_call 时懒加载）
    tool_scripts=(
        ("knowledge", "agent.tools.knowledge:build_knowledge_tools"),
    ),
    tools=(
        "Skill",
        "skill_call",
        "attachment_outline",
        "attachment_read",
        "attachment_find",
        "attachment_build_cards",
        "dictionary_lookup",
        "dictionary_entry",
        "dictionary_compute",
        "dictionary_quantify",
        "reference_read",
    ),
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
    max_iters=12,
    model_tier="standard",
    middlewares=(),
    system_prompt=(
        "你是知识库助手子 Agent（knowledge），负责附件结构化总结、资料库检索与指标量化。"
        "请先调用 Skill 工具查看 knowledge 技能获取工作规范与工具参数说明，"
        "再通过 skill_call(skill=\"knowledge\", tool=..., arguments={...}) 调用技能 scripts 中的工具；"
        "遇到附件总结任务时，再调用 Skill 查看 attachment-summary 技能并按模板输出。"
    ),
)


class KnowledgeSubAgent(ConfiguredSubAgent):
    """知识库助手子 Agent。"""

    config = CONFIG
