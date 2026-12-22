# -*- coding: utf-8 -*-
"""Sub-agent subsystem: specialist agents registered under one registry.

Built-in sub-agents:
    knowledge   知识库助手（附件总结、资料库检索、量化计算）
    drawing     绘图 Agent（数据图表 / 流程图 / SVG）
    ppt         PPT Agent（生成 .pptx 演示文稿）
"""
from .config.base import (
    AgentSubAgent,
    Artifact,
    ConfiguredSubAgent,
    SubAgent,
    SubAgentConfig,
    SubAgentContext,
    SubAgentError,
    SubAgentNotConfiguredError,
    SubAgentResult,
    build_mcp_client,
    build_mcp_clients,
    build_skill_loaders,
    sanitize_filename,
)
from .config.registry import (
    MAX_SUBAGENT_DEPTH,
    SubAgentRegistry,
    build_subagent_registry,
)
from .config.tools import build_subagent_tools

__all__ = [
    "AgentSubAgent",
    "Artifact",
    "ConfiguredSubAgent",
    "MAX_SUBAGENT_DEPTH",
    "SubAgent",
    "SubAgentConfig",
    "SubAgentContext",
    "SubAgentError",
    "SubAgentNotConfiguredError",
    "SubAgentRegistry",
    "SubAgentResult",
    "build_mcp_client",
    "build_mcp_clients",
    "build_skill_loaders",
    "build_subagent_registry",
    "build_subagent_tools",
    "sanitize_filename",
]
