# -*- coding: utf-8 -*-
"""Long-term memory tools for the main agent."""
from __future__ import annotations

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolBase, ToolChunk

from ..memory.store import VALID_TYPES, MemoryStore

READ_ONLY_ALLOW = PermissionDecision(
    behavior=PermissionBehavior.ALLOW,
    message="只读记忆工具，自动允许。",
)
WRITE_ALLOW = PermissionDecision(
    behavior=PermissionBehavior.ALLOW,
    message="记忆写入工具（仅在用户明确要求记住或确认时调用）。",
)


def _chunk(text: str) -> ToolChunk:
    return ToolChunk(content=[TextBlock(text=text)], state=ToolResultState.SUCCESS)


def build_memory_tools(
    store: MemoryStore,
    *,
    scope: str = "user:default",
) -> list[ToolBase]:
    """Create memory_save / memory_search / memory_list / memory_forget."""

    async def memory_save(
        content: str,
        type: str = "preference",
        importance: float = 0.6,
    ) -> ToolChunk:
        """保存一条长期记忆（用户偏好、事实、决策等）。仅在用户明确要求记住时调用。"""
        text = (content or "").strip()
        if not text:
            raise ValueError("content 不能为空")
        kind = (type or "preference").strip().lower()
        if kind not in VALID_TYPES:
            raise ValueError(f"type 必须是 {', '.join(VALID_TYPES)} 之一")
        record = store.add_memory(
            content=text,
            type=kind,
            scope=scope,
            confidence=0.9,
            importance=max(0.0, min(1.0, float(importance))),
            source="user_stated",
            status="active",
        )
        return _chunk(
            f"已记住 [{record['id']}] ({record['type']}) {record['content']}",
        )

    async def memory_search(query: str, top_k: int = 5) -> ToolChunk:
        """检索长期记忆中与查询相关的条目。"""
        query = (query or "").strip()
        if not query:
            raise ValueError("query 不能为空")
        hits = store.search(
            query,
            scope=scope,
            top_k=max(1, min(int(top_k or 5), 10)),
        )
        if not hits:
            return _chunk(f"长期记忆中没有与 '{query}' 相关的条目。")
        lines = [f"长期记忆检索 '{query}' 命中 {len(hits)} 条："]
        for hit in hits:
            lines.append(
                f"- [{hit['id']}] ({hit['type']}, 置信度 {hit['confidence']:.2f}, "
                f"得分 {hit['score']:.2f}) {hit['content']}",
            )
        return _chunk("\n".join(lines))

    async def memory_list(status: str = "active", limit: int = 20) -> ToolChunk:
        """列出长期记忆条目（可按 status 过滤：active/candidate/all）。"""
        rows = store.list_memories(
            scope=scope,
            status=(status or "active"),
            limit=max(1, min(int(limit or 20), 50)),
        )
        if not rows:
            return _chunk("长期记忆为空。")
        lines = [f"长期记忆（{len(rows)} 条，按更新时间倒序）："]
        for row in rows:
            lines.append(
                f"- [{row['id']}] ({row['type']}/{row['status']}) {row['content']}",
            )
        return _chunk("\n".join(lines))

    async def memory_forget(memory_id: str) -> ToolChunk:
        """删除一条长期记忆（用户要求忘记时调用）。"""
        key = (memory_id or "").strip()
        if not key:
            raise ValueError("memory_id 不能为空")
        if not store.forget(key):
            return _chunk(f"未找到记忆条目 '{key}'。")
        return _chunk(f"已删除记忆条目 [{key}]。")

    return [
        FunctionTool(
            memory_save,
            name="memory_save",
            description=(
                "保存一条跨会话长期记忆（用户偏好、身份、项目事实、明确决策）。"
                "只在用户明确要求记住、或用户明确陈述稳定偏好/事实时调用；"
                "不要保存一次性任务细节、敏感信息或文档原文。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "要记住的内容（简洁陈述句）"},
                    "type": {
                        "type": "string",
                        "enum": list(VALID_TYPES),
                        "default": "preference",
                    },
                    "importance": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                        "default": 0.6,
                    },
                },
                "required": ["content"],
            },
            is_concurrency_safe=False,
            is_read_only=False,
            permission=WRITE_ALLOW,
        ),
        FunctionTool(
            memory_search,
            name="memory_search",
            description="检索长期记忆中与当前任务相关的用户偏好、项目事实或历史决策。",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索词"},
                    "top_k": {"type": "integer", "default": 5},
                },
                "required": ["query"],
            },
            is_concurrency_safe=True,
            is_read_only=True,
            permission=READ_ONLY_ALLOW,
        ),
        FunctionTool(
            memory_list,
            name="memory_list",
            description="列出长期记忆条目，便于查看已记住的内容。",
            input_schema={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["active", "candidate", "all"],
                        "default": "active",
                    },
                    "limit": {"type": "integer", "default": 20},
                },
                "required": [],
            },
            is_concurrency_safe=True,
            is_read_only=True,
            permission=READ_ONLY_ALLOW,
        ),
        FunctionTool(
            memory_forget,
            name="memory_forget",
            description="删除一条长期记忆（仅当用户明确要求忘记某条信息时调用）。",
            input_schema={
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "记忆条目 id，如 m_0001"},
                },
                "required": ["memory_id"],
            },
            is_concurrency_safe=False,
            is_read_only=False,
            permission=WRITE_ALLOW,
        ),
    ]
