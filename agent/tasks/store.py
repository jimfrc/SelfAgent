# -*- coding: utf-8 -*-
"""SQLite task / proactive-outbox store (``data/memory/tasks.sqlite``).

Tables
------
``tasks``               cross-session task state machine
                        (active | waiting_user | waiting_confirm | blocked |
                        done | cancelled) with optional scheduled
                        ``next_action_at``.
``proactive_messages``  queued proactive messages consumed by the WebUI
                        (or a future desktop-pet channel); tracks read state.
``proactive_mutes``     "don't remind me" mutes at global / task / topic level.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

TASK_STATUSES = (
    "active",
    "waiting_user",
    "waiting_confirm",
    "blocked",
    "done",
    "cancelled",
)
_ACTIVE_STATUSES = ("active", "waiting_user", "waiting_confirm", "blocked")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_when(value: str, timezone_label: str = "Asia/Shanghai") -> str:
    """Parse an ISO-8601 datetime/date and return a UTC ISO-8601 string.

    Naive values are interpreted in ``timezone_label`` (default Asia/Shanghai).
    Date-only values default to 09:00 local time.
    """
    text = (value or "").strip()
    if not text:
        raise ValueError("时间不能为空")
    normalized = text.replace("/", "-")
    try:
        dt = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            f"无法解析时间 '{value}'，请使用 ISO 格式，例如 2026-12-24T09:00:00+08:00",
        ) from exc
    if dt.tzinfo is None:
        try:
            tz = ZoneInfo(timezone_label)
        except Exception:
            tz = timezone.utc
        if len(normalized) <= 10:  # date-only → 09:00 local
            dt = dt.replace(hour=9, minute=0, second=0)
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


class TaskStore:
    """Persistent tasks, proactive messages and mute settings."""

    def __init__(
        self,
        db_path: Path,
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._now_fn = now_fn
        self._lock = threading.RLock()
        self._ensure_schema()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _now_iso(self) -> str:
        if self._now_fn is not None:
            return self._now_fn().astimezone(timezone.utc).isoformat(timespec="seconds")
        return utc_now_iso()

    def _ensure_schema(self) -> None:
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id                TEXT PRIMARY KEY,
                    session_id        TEXT NOT NULL DEFAULT '',
                    title             TEXT NOT NULL,
                    goal              TEXT NOT NULL,
                    status            TEXT NOT NULL DEFAULT 'active',
                    plan              TEXT,
                    current_step      INTEGER NOT NULL DEFAULT 0,
                    next_action_at    TEXT,
                    next_action_kind  TEXT,
                    created_at        TEXT NOT NULL,
                    updated_at        TEXT NOT NULL,
                    last_notified_at  TEXT,
                    remind_count      INTEGER NOT NULL DEFAULT 0,
                    meta              TEXT
                )
                """,
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS proactive_messages (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id  TEXT NOT NULL DEFAULT '',
                    task_id     TEXT,
                    kind        TEXT NOT NULL DEFAULT 'reminder',
                    content     TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    read_at     TEXT
                )
                """,
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS proactive_mutes (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind        TEXT NOT NULL,
                    key         TEXT NOT NULL DEFAULT '',
                    created_at  TEXT NOT NULL,
                    UNIQUE(kind, key)
                )
                """,
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_status_next "
                "ON tasks(status, next_action_at)",
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_proactive_session "
                "ON proactive_messages(session_id, read_at)",
            )

    @staticmethod
    def _task_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        for key in ("plan", "meta"):
            raw = item.get(key)
            if raw:
                try:
                    item[key] = json.loads(raw)
                except json.JSONDecodeError:
                    item[key] = None
            else:
                item[key] = [] if key == "plan" else {}
        return item

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------
    def _next_task_id(self, conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()
        count = int(row["n"]) if row is not None else 0
        candidate = f"task_{count + 1:04d}"
        while conn.execute(
            "SELECT 1 FROM tasks WHERE id = ?",
            (candidate,),
        ).fetchone():
            count += 1
            candidate = f"task_{count + 1:04d}"
        return candidate

    def create_task(
        self,
        *,
        title: str,
        goal: str,
        session_id: str = "",
        status: str = "active",
        plan: list | None = None,
        next_action_at: str = "",
        next_action_kind: str = "",
        meta: dict | None = None,
    ) -> dict[str, Any]:
        title = (title or "").strip()
        goal = (goal or "").strip()
        if not title:
            raise ValueError("任务标题不能为空")
        if not goal:
            goal = title
        if status not in TASK_STATUSES:
            raise ValueError(f"不支持的任务状态: {status}")
        next_at = parse_when(next_action_at) if next_action_at else None
        now = self._now_iso()
        with self._lock, self._conn() as conn:
            task_id = self._next_task_id(conn)
            conn.execute(
                """
                INSERT INTO tasks(
                    id, session_id, title, goal, status, plan, current_step,
                    next_action_at, next_action_kind, created_at, updated_at,
                    meta
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    session_id,
                    title[:200],
                    goal[:1000],
                    status,
                    json.dumps(plan or [], ensure_ascii=False),
                    next_at,
                    (next_action_kind or ("remind" if next_at else "")),
                    now,
                    now,
                    json.dumps(meta or {}, ensure_ascii=False),
                ),
            )
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            return self._task_row(row)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            return self._task_row(row) if row is not None else None

    def update_task(
        self,
        task_id: str,
        *,
        title: str | None = None,
        goal: str | None = None,
        status: str | None = None,
        plan: list | None = None,
        current_step: int | None = None,
        next_action_at: str | None = None,
        next_action_kind: str | None = None,
        meta: dict | None = None,
        clear_next_action: bool = False,
        bump_remind: bool = False,
        notified_now: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            updates: dict[str, Any] = {}
            if title is not None:
                updates["title"] = title.strip()[:200]
            if goal is not None:
                updates["goal"] = goal.strip()[:1000]
            if status is not None:
                if status not in TASK_STATUSES:
                    raise ValueError(f"不支持的任务状态: {status}")
                updates["status"] = status
            if plan is not None:
                updates["plan"] = json.dumps(plan, ensure_ascii=False)
            if current_step is not None:
                updates["current_step"] = int(current_step)
            if clear_next_action:
                updates["next_action_at"] = None
                updates["next_action_kind"] = None
            elif next_action_at is not None:
                updates["next_action_at"] = next_action_at or None
            if next_action_kind is not None:
                updates["next_action_kind"] = next_action_kind or None
            if meta is not None:
                existing = self._task_row(row).get("meta") or {}
                existing.update(meta)
                updates["meta"] = json.dumps(existing, ensure_ascii=False)
            now = self._now_iso()
            if bump_remind:
                updates["remind_count"] = int(row["remind_count"] or 0) + 1
            if notified_now:
                updates["last_notified_at"] = now
            updates["updated_at"] = now
            assignments = ", ".join(f"{key} = ?" for key in updates)
            conn.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ?",
                [*updates.values(), task_id],
            )
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            return self._task_row(row)

    def list_tasks(
        self,
        *,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tasks {where} ORDER BY updated_at DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._task_row(row) for row in rows]

    def active_tasks(self, session_id: str | None = None) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in _ACTIVE_STATUSES)
        params: list[Any] = list(_ACTIVE_STATUSES)
        sql = (
            f"SELECT * FROM tasks WHERE status IN ({placeholders}) "
        )
        if session_id:
            sql += "AND session_id = ? "
            params.append(session_id)
        sql += "ORDER BY updated_at DESC"
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._task_row(row) for row in rows]

    def due_tasks(
        self,
        now_iso: str,
        *,
        session_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in _ACTIVE_STATUSES)
        params: list[Any] = [*_ACTIVE_STATUSES, now_iso]
        sql = (
            f"SELECT * FROM tasks WHERE status IN ({placeholders}) "
            "AND next_action_at IS NOT NULL AND next_action_at != '' "
            "AND next_action_at <= ? "
        )
        if session_id:
            sql += "AND session_id = ? "
            params.append(session_id)
        sql += "ORDER BY next_action_at ASC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._task_row(row) for row in rows]

    # ------------------------------------------------------------------
    # Proactive messages (outbox)
    # ------------------------------------------------------------------
    @staticmethod
    def _message_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["read"] = bool(item.get("read_at"))
        return item

    def enqueue_proactive(
        self,
        *,
        session_id: str,
        content: str,
        kind: str = "reminder",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        content = (content or "").strip()
        if not content:
            raise ValueError("主动消息内容不能为空")
        now = self._now_iso()
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO proactive_messages(session_id, task_id, kind, content, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (session_id, task_id, kind, content, now),
            )
            row = conn.execute(
                "SELECT * FROM proactive_messages WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return self._message_row(row)

    def list_proactive(
        self,
        *,
        session_id: str | None = None,
        unread_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if unread_only:
            clauses.append("read_at IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM proactive_messages {where} "
            "ORDER BY created_at ASC, id ASC LIMIT ?"
        )
        params.append(max(1, int(limit)))
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._message_row(row) for row in rows]

    def get_proactive(self, message_id: int) -> dict[str, Any] | None:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM proactive_messages WHERE id = ?",
                (int(message_id),),
            ).fetchone()
            return self._message_row(row) if row is not None else None

    def mark_read(self, message_id: int) -> bool:
        now = self._now_iso()
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "UPDATE proactive_messages SET read_at = COALESCE(read_at, ?) WHERE id = ?",
                (now, int(message_id)),
            )
            return cur.rowcount > 0

    def mark_all_read(self, session_id: str | None = None) -> int:
        now = self._now_iso()
        with self._lock, self._conn() as conn:
            if session_id:
                cur = conn.execute(
                    "UPDATE proactive_messages SET read_at = ? "
                    "WHERE read_at IS NULL AND session_id = ?",
                    (now, session_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE proactive_messages SET read_at = ? WHERE read_at IS NULL",
                    (now,),
                )
            return int(cur.rowcount)

    def count_proactive_between(self, start_iso: str, end_iso: str) -> int:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM proactive_messages "
                "WHERE created_at >= ? AND created_at < ?",
                (start_iso, end_iso),
            ).fetchone()
            return int(row["n"]) if row is not None else 0

    # ------------------------------------------------------------------
    # Mutes
    # ------------------------------------------------------------------
    def add_mute(self, kind: str, key: str = "") -> None:
        if kind not in ("global", "task", "topic"):
            raise ValueError("mute kind 必须是 global/task/topic")
        now = self._now_iso()
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO proactive_mutes(kind, key, created_at) "
                "VALUES (?, ?, ?)",
                (kind, key or "", now),
            )

    def remove_mute(self, kind: str, key: str = "") -> None:
        with self._lock, self._conn() as conn:
            conn.execute(
                "DELETE FROM proactive_mutes WHERE kind = ? AND key = ?",
                (kind, key or ""),
            )

    def list_mutes(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM proactive_mutes ORDER BY id",
            ).fetchall()
            return [dict(row) for row in rows]

    def is_muted(self, *, task_id: str = "", topic: str = "") -> bool:
        with self._lock, self._conn() as conn:
            if conn.execute(
                "SELECT 1 FROM proactive_mutes WHERE kind = 'global'",
            ).fetchone():
                return True
            if task_id and conn.execute(
                "SELECT 1 FROM proactive_mutes WHERE kind = 'task' AND key = ?",
                (task_id,),
            ).fetchone():
                return True
            if topic and conn.execute(
                "SELECT 1 FROM proactive_mutes WHERE kind = 'topic' AND key = ?",
                (topic,),
            ).fetchone():
                return True
            return False
