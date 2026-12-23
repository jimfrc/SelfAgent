# -*- coding: utf-8 -*-
"""Proactive trigger service: due-task dispatch, failure notices, mutes.

A single-user assistant with one shared outbox: messages are queued in
``proactive_messages`` (one row per message) and consumed by the WebUI
(or, later, a desktop-pet channel).  Daily interruption budget, mutes and
task-state transitions all live here so the middleware stays thin.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .store import TaskStore


class ProactiveService:
    """Decide when to emit proactive messages and keep task states in sync."""

    def __init__(
        self,
        store: TaskStore,
        *,
        memory_store: Any | None = None,
        daily_max: int = 3,
        enabled: bool = True,
        timezone_label: str = "Asia/Shanghai",
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.memory_store = memory_store
        self.daily_max = max(0, int(daily_max))
        self.enabled = bool(enabled)
        self.timezone_label = timezone_label
        self._now_fn = now_fn

    # ------------------------------------------------------------------
    def _now(self, now: datetime | None = None) -> datetime:
        if now is not None:
            return now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        if self._now_fn is not None:
            value = self._now_fn()
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc)

    def _local_tz(self):
        try:
            return ZoneInfo(self.timezone_label)
        except Exception:
            return timezone.utc

    def _today_bounds_utc(self, now: datetime) -> tuple[str, str]:
        local = now.astimezone(self._local_tz())
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        return (
            start.astimezone(timezone.utc).isoformat(timespec="seconds"),
            end.astimezone(timezone.utc).isoformat(timespec="seconds"),
        )

    def remaining_budget(self, now: datetime | None = None) -> int:
        current = self._now(now)
        start, end = self._today_bounds_utc(current)
        used = self.store.count_proactive_between(start, end)
        return max(0, self.daily_max - used)

    def is_muted(self, task: dict[str, Any] | None = None) -> bool:
        if task is None:
            return self.store.is_muted()
        return self.store.is_muted(
            task_id=str(task.get("id") or ""),
            topic=str(task.get("title") or ""),
        )

    # ------------------------------------------------------------------
    # Due-task dispatch
    # ------------------------------------------------------------------
    def process_due(
        self,
        *,
        session_id: str | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Queue proactive messages for due tasks within daily budget."""
        if not self.enabled:
            return []
        current = self._now(now)
        now_iso = current.astimezone(timezone.utc).isoformat(timespec="seconds")
        enqueued: list[dict[str, Any]] = []
        due = self.store.due_tasks(now_iso, session_id=session_id)
        for task in due:
            if self.store.is_muted():
                break
            if self.is_muted(task):
                self.store.update_task(task["id"], clear_next_action=True)
                continue
            if self.remaining_budget(current) <= 0:
                break
            message = self._enqueue_for_task(task)
            if message is not None:
                enqueued.append(message)
        return enqueued

    def _enqueue_for_task(self, task: dict[str, Any]) -> dict[str, Any] | None:
        kind = str(task.get("next_action_kind") or "remind")
        title = str(task.get("title") or "")
        goal = str(task.get("goal") or "")
        session_id = str(task.get("session_id") or "")
        if kind == "confirm":
            content = f"待确认：任务「{title}」—— {goal}。确认后我再继续执行。"
            new_status = "waiting_confirm"
            message_kind = "confirm"
        elif kind == "retry":
            content = f"任务「{title}」之前执行失败。需要的话我可以重试：{goal}"
            new_status = "waiting_user"
            message_kind = "retry"
        else:
            content = f"⏰ 提醒：{title}（{goal}）"
            new_status = "waiting_user"
            message_kind = "reminder"
        message = self.store.enqueue_proactive(
            session_id=session_id,
            content=content,
            kind=message_kind,
            task_id=task["id"],
        )
        self.store.update_task(
            task["id"],
            status=new_status,
            clear_next_action=True,
            bump_remind=True,
            notified_now=True,
        )
        return message

    # ------------------------------------------------------------------
    # Session helpers
    # ------------------------------------------------------------------
    def resume_tasks(self, session_id: str) -> list[dict[str, Any]]:
        """Tasks relevant to a session (used to seed proactive context)."""
        return self.store.active_tasks(session_id=session_id or None)

    def notify_failure(
        self,
        session_id: str,
        error: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Queue a failure notice and mark the session's latest active task blocked."""
        if not self.enabled or not session_id:
            return None
        if self.store.is_muted():
            return None
        active = [
            t for t in self.store.active_tasks(session_id=session_id)
            if t.get("status") == "active"
        ]
        if not active:
            return None
        task = active[0]
        if self.is_muted(task):
            return None
        if self.remaining_budget(now) <= 0:
            return None
        content = (
            f"任务「{task['title']}」执行失败：{(error or '未知错误')[:120]}。"
            "可以让我重试或调整要求。"
        )
        message = self.store.enqueue_proactive(
            session_id=session_id,
            content=content,
            kind="retry",
            task_id=task["id"],
        )
        self.store.update_task(
            task["id"],
            status="blocked",
            clear_next_action=True,
            notified_now=True,
        )
        return message

    # ------------------------------------------------------------------
    # Confirmation / mutes
    # ------------------------------------------------------------------
    def confirm_task(self, task_id: str) -> dict[str, Any] | None:
        task = self.store.get_task(task_id)
        if task is None:
            return None
        if task["status"] not in ("waiting_confirm", "active"):
            return None
        updated = self.store.update_task(task_id, status="active")
        if self.memory_store is not None:
            try:
                self.memory_store.add_memory(
                    content=f"用户确认继续执行任务「{task['title']}」：{task['goal']}"[:200],
                    type="decision",
                    confidence=0.9,
                    importance=0.5,
                    source="user_stated",
                    status="active",
                )
            except Exception:
                pass
        return updated

    def decline_task(self, task_id: str) -> dict[str, Any] | None:
        return self.store.update_task(
            task_id,
            status="cancelled",
            clear_next_action=True,
        )

    def mute(self, kind: str, key: str = "") -> None:
        self.store.add_mute(kind, key)
        if self.memory_store is not None:
            try:
                if kind == "global":
                    content = "用户要求不再接收任何主动提醒"
                elif kind == "task":
                    task = self.store.get_task(key)
                    title = task["title"] if task else key
                    content = f"用户不再希望收到任务「{title}」的主动提醒"
                else:
                    content = f"用户不再希望收到关于「{key}」的主动提醒"
                self.memory_store.add_memory(
                    content=content[:200],
                    type="preference",
                    confidence=0.9,
                    importance=0.7,
                    source="user_stated",
                    status="active",
                )
            except Exception:
                pass
