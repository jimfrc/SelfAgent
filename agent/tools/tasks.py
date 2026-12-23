# -*- coding: utf-8 -*-
"""Task state machine + proactive tools for the main agent."""
from __future__ import annotations

from typing import Any

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolBase, ToolChunk

from ..tasks.service import ProactiveService
from ..tasks.store import TASK_STATUSES, TaskStore, parse_when

ALLOW = PermissionDecision(
    behavior=PermissionBehavior.ALLOW,
    message="任务与主动提醒管理工具。",
)


def _chunk(text: str) -> ToolChunk:
    return ToolChunk(content=[TextBlock(text=text)], state=ToolResultState.SUCCESS)


def _task_line(task: dict[str, Any]) -> str:
    extra = ""
    if task.get("next_action_at"):
        extra = f"；下次触发 {task['next_action_at']}（{task.get('next_action_kind') or 'remind'}）"
    return (
        f"- [{task['id']}] ({task['status']}) {task['title']}：{task['goal']}{extra}"
    )


def build_task_tools(
    store: TaskStore,
    service: ProactiveService,
    *,
    session_id: str = "",
    timezone_label: str = "Asia/Shanghai",
) -> list[ToolBase]:
    """Create task_create / task_update / task_list / proactive_mute tools."""

    async def task_create(
        title: str,
        goal: str = "",
        next_action_at: str = "",
        next_action_kind: str = "remind",
        plan: list | None = None,
    ) -> ToolChunk:
        """创建一个跨会话任务；可设置到点提醒/确认时间。"""
        when = ""
        if (next_action_at or "").strip():
            when = parse_when(next_action_at, timezone_label)
        kind = (next_action_kind or "remind").strip().lower()
        if kind not in ("remind", "confirm", "retry"):
            raise ValueError("next_action_kind 必须是 remind/confirm/retry")
        task = store.create_task(
            title=title,
            goal=goal or title,
            session_id=session_id,
            next_action_at=when,
            next_action_kind=kind if when else "",
            plan=plan,
        )
        return _chunk("已创建任务：\n" + _task_line(task))

    async def task_update(
        task_id: str,
        status: str = "",
        title: str = "",
        goal: str = "",
        next_action_at: str = "",
        clear_next_action: bool = False,
        note: str = "",
    ) -> ToolChunk:
        """更新任务状态、标题/目标、下次触发时间或备注。"""
        key = (task_id or "").strip()
        if not key:
            raise ValueError("task_id 不能为空")
        if status and status not in TASK_STATUSES:
            raise ValueError(f"status 必须是 {', '.join(TASK_STATUSES)} 之一")
        when = None
        if (next_action_at or "").strip():
            when = parse_when(next_action_at, timezone_label)
        meta = {"note": note} if note else None
        task = store.update_task(
            key,
            status=status or None,
            title=title or None,
            goal=goal or None,
            next_action_at=when,
            clear_next_action=bool(clear_next_action),
            meta=meta,
        )
        if task is None:
            return _chunk(f"未找到任务 '{key}'。可用 task_list 查看。")
        return _chunk("已更新任务：\n" + _task_line(task))

    async def task_list(status: str = "", limit: int = 20) -> ToolChunk:
        """列出任务（默认列出全部未结束任务）。"""
        rows = store.list_tasks(
            status=status or None,
            limit=max(1, min(int(limit or 20), 50)),
        )
        if not rows:
            return _chunk("当前没有任务。")
        lines = [f"任务列表（{len(rows)} 条，按更新时间倒序）："]
        lines.extend(_task_line(row) for row in rows)
        return _chunk("\n".join(lines))

    async def proactive_mute(kind: str = "global", task_id: str = "") -> ToolChunk:
        """用户要求不再提醒时调用：全局静音或静音某个任务。"""
        mode = (kind or "global").strip().lower()
        if mode not in ("global", "task"):
            raise ValueError("kind 必须是 global 或 task")
        if mode == "task":
            key = (task_id or "").strip()
            if not key:
                raise ValueError("静音任务时必须提供 task_id")
            if store.get_task(key) is None:
                return _chunk(f"未找到任务 '{key}'。")
            service.mute("task", key)
            return _chunk(f"已停止任务 '{key}' 的主动提醒。")
        service.mute("global")
        return _chunk("已停止所有主动提醒。")

    return [
        FunctionTool(
            task_create,
            name="task_create",
            description=(
                "创建跨会话任务，用于多步任务跟踪或定时提醒/确认。"
                "next_action_at 用 ISO 时间（如 2026-12-24T09:00:00+08:00）；"
                "写操作或对外发送类动作在未获确认时，先以 next_action_kind='confirm' 创建待确认任务。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "任务标题"},
                    "goal": {"type": "string", "description": "任务目标与具体内容"},
                    "next_action_at": {"type": "string", "default": ""},
                    "next_action_kind": {
                        "type": "string",
                        "enum": ["remind", "confirm", "retry"],
                        "default": "remind",
                    },
                    "plan": {
                        "type": "array",
                        "items": {"type": "string"},
                        "default": [],
                    },
                },
                "required": ["title"],
            },
            is_concurrency_safe=False,
            is_read_only=False,
            permission=ALLOW,
        ),
        FunctionTool(
            task_update,
            name="task_update",
            description=(
                "更新任务状态（active/waiting_user/waiting_confirm/blocked/done/cancelled）、"
                "内容或下次触发时间。执行写操作前若任务尚未确认，应设为 waiting_confirm。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "status": {"type": "string", "enum": list(TASK_STATUSES), "default": ""},
                    "title": {"type": "string", "default": ""},
                    "goal": {"type": "string", "default": ""},
                    "next_action_at": {"type": "string", "default": ""},
                    "clear_next_action": {"type": "boolean", "default": False},
                    "note": {"type": "string", "default": ""},
                },
                "required": ["task_id"],
            },
            is_concurrency_safe=False,
            is_read_only=False,
            permission=ALLOW,
        ),
        FunctionTool(
            task_list,
            name="task_list",
            description="列出任务及其状态，用于跨会话续接未完成任务。",
            input_schema={
                "type": "object",
                "properties": {
                    "status": {"type": "string", "default": ""},
                    "limit": {"type": "integer", "default": 20},
                },
                "required": [],
            },
            is_concurrency_safe=True,
            is_read_only=True,
            permission=ALLOW,
        ),
        FunctionTool(
            proactive_mute,
            name="proactive_mute",
            description="用户表示不想再收到提醒时调用：停止全部提醒或停止某个任务的提醒。",
            input_schema={
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["global", "task"], "default": "global"},
                    "task_id": {"type": "string", "default": ""},
                },
                "required": [],
            },
            is_concurrency_safe=False,
            is_read_only=False,
            permission=ALLOW,
        ),
    ]
