"""AgentScope part of the HSL knowledge assistant.

Modules:
    config           环境变量 / .env 配置
    history          干净历史构建器（Router 与 Prefetch 共用）
    dictionary       资料库加载、检索、量化计算
    workspace        附件解析、归一化块存储
    tools            暴露给 Agent 的工具（attachment_* / dictionary_* / reference_read）
    prefetch         隔离检索摘要客户端与提示词
    middleware       ThinkingRouterMiddleware / FreshnessPrefetchMiddleware
    agent_factory    Runtime / 模型装配 / 子 Agent 注册表
    subagent         子 Agent 体系（knowledge / drawing / ppt）
    session          会话状态、持久化与对话事件流转
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
