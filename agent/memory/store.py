# -*- coding: utf-8 -*-
"""SQLite-backed long-term memory store.

Tables
------
``memories``       normalized memory entries with confidence / importance /
                   source / version / usage counters.
``memory_events``  append-only usage and feedback events per memory.
``memories_fts``   FTS5 index over entry content (jieba-tokenized so CJK
                   queries match).

Retrieval is intentionally small-scale (single-user, a few hundred entries):
FTS5 narrows candidates, relevance is then computed from token overlap and
combined with recency decay, importance and helpfulness.  Frequency alone is
never rewarded — only ``helpful`` events raise the helpfulness ratio.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from agent.skills.knowledge.scripts.kb.tokenizer import (
    index_text,
    match_query,
    tokenize,
)

VALID_SCOPES = ("user:default", "global")
VALID_TYPES = ("preference", "fact", "decision", "correction", "rule")
STATUSES = ("candidate", "active", "cold", "superseded", "deleted")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


class MemoryStore:
    """Persistent long-term memory with gated writes, ranking and forgetting."""

    def __init__(
        self,
        db_path: Path,
        *,
        max_user_memories: int = 50,
        max_global_memories: int = 200,
        candidate_ttl_days: int = 14,
        active_ttl_days: int = 90,
        recency_half_life_days: float = 60.0,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_per_scope = {
            "user:default": max(1, int(max_user_memories)),
            "global": max(1, int(max_global_memories)),
        }
        self.candidate_ttl_days = max(1, int(candidate_ttl_days))
        self.active_ttl_days = max(1, int(active_ttl_days))
        self.recency_half_life_days = max(0.0, float(recency_half_life_days))
        self._now_fn = now_fn
        self._lock = threading.RLock()
        self._ensure_schema()

    # ------------------------------------------------------------------
    # Connection / schema
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        return self._now_fn() if self._now_fn is not None else _now_utc()

    def _now_iso(self) -> str:
        return self._now().isoformat(timespec="seconds")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def _conn(self):
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id            TEXT PRIMARY KEY,
                    scope         TEXT NOT NULL,
                    type          TEXT NOT NULL,
                    content       TEXT NOT NULL,
                    structured    TEXT,
                    confidence    REAL NOT NULL,
                    importance    REAL NOT NULL,
                    source        TEXT NOT NULL,
                    status        TEXT NOT NULL,
                    version       INTEGER NOT NULL DEFAULT 1,
                    created_at    TEXT NOT NULL,
                    updated_at    TEXT NOT NULL,
                    last_used_at  TEXT,
                    use_count     INTEGER NOT NULL DEFAULT 0,
                    helpful_count INTEGER NOT NULL DEFAULT 0,
                    supersedes    TEXT
                )
                """,
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_events (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    memory_id   TEXT NOT NULL,
                    session_id  TEXT,
                    turn_id     TEXT,
                    event       TEXT NOT NULL,
                    detail      TEXT,
                    created_at  TEXT NOT NULL
                )
                """,
            )
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    memory_id UNINDEXED,
                    content
                )
                """,
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_status "
                "ON memories(scope, status)",
            )

    def _row(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        raw = item.get("structured")
        if raw:
            try:
                item["structured"] = json.loads(raw)
            except json.JSONDecodeError:
                item["structured"] = None
        return item

    def _sync_fts(
        self,
        conn: sqlite3.Connection,
        memory_id: str,
        content: str,
    ) -> None:
        conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
        conn.execute(
            "INSERT INTO memories_fts(memory_id, content) VALUES (?, ?)",
            (memory_id, index_text(content)),
        )

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------
    @staticmethod
    def _token_overlap(a: str, b: str) -> float:
        ta = set(tokenize(a))
        tb = set(tokenize(b))
        if not ta or not tb:
            return 0.0
        return len(ta & tb) / max(1, len(ta | tb))

    def add_memory(
        self,
        *,
        content: str,
        type: str = "fact",
        scope: str = "user:default",
        structured: dict | None = None,
        confidence: float = 0.6,
        importance: float = 0.5,
        source: str = "agent_inferred",
        status: str | None = None,
        supersedes: str | None = None,
    ) -> dict[str, Any]:
        """Insert a memory, merging near-duplicates and honoring supersede."""
        if scope not in VALID_SCOPES:
            raise ValueError(f"不支持的 scope: {scope}")
        if type not in VALID_TYPES:
            raise ValueError(f"不支持的记忆类型: {type}")
        content = _normalize(content)
        if not content:
            raise ValueError("记忆内容不能为空")
        confidence = max(0.0, min(1.0, float(confidence)))
        importance = max(0.0, min(1.0, float(importance)))
        if status is None:
            status = "active" if confidence >= 0.8 else "candidate"
        if status not in STATUSES:
            raise ValueError(f"不支持的状态: {status}")
        structured_text = (
            json.dumps(structured, ensure_ascii=False) if structured else None
        )
        now = self._now_iso()
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM memories WHERE scope = ? AND type = ? "
                "AND status IN ('candidate', 'active', 'cold')",
                (scope, type),
            ).fetchall()
            merged_row = None
            for row in rows:
                existing = self._row(row)
                if existing["content"] == content or self._token_overlap(
                    existing["content"],
                    content,
                ) >= 0.85:
                    merged_row = existing
                    break
            if merged_row is not None:
                new_confidence = max(merged_row["confidence"], confidence)
                new_importance = max(merged_row["importance"], importance)
                new_status = merged_row["status"]
                if status == "active" and new_status != "active":
                    new_status = "active"
                conn.execute(
                    """
                    UPDATE memories
                    SET content = ?, structured = COALESCE(?, structured),
                        confidence = ?, importance = ?, status = ?,
                        version = version + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        content,
                        structured_text,
                        new_confidence,
                        new_importance,
                        new_status,
                        now,
                        merged_row["id"],
                    ),
                )
                self._sync_fts(conn, merged_row["id"], content)
                if supersedes and supersedes != merged_row["id"]:
                    self._mark_superseded(conn, supersedes, merged_row["id"])
                row = conn.execute(
                    "SELECT * FROM memories WHERE id = ?",
                    (merged_row["id"],),
                ).fetchone()
                return self._row(row)

            memory_id = self._next_id(conn)
            conn.execute(
                """
                INSERT INTO memories(
                    id, scope, type, content, structured, confidence,
                    importance, source, status, version, created_at,
                    updated_at, supersedes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    memory_id,
                    scope,
                    type,
                    content,
                    structured_text,
                    confidence,
                    importance,
                    source,
                    status,
                    now,
                    now,
                    supersedes,
                ),
            )
            self._sync_fts(conn, memory_id, content)
            if supersedes:
                self._mark_superseded(conn, supersedes, memory_id)
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
            return self._row(row)

    @staticmethod
    def _next_id(conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()
        count = int(row["n"]) if row is not None else 0
        candidate = f"m_{count + 1:04d}"
        while conn.execute(
            "SELECT 1 FROM memories WHERE id = ?",
            (candidate,),
        ).fetchone():
            count += 1
            candidate = f"m_{count + 1:04d}"
        return candidate

    def _mark_superseded(
        self,
        conn: sqlite3.Connection,
        old_id: str,
        new_id: str,
    ) -> None:
        conn.execute(
            "UPDATE memories SET status = 'superseded', updated_at = ? "
            "WHERE id = ? AND status != 'deleted'",
            (self._now_iso(), old_id),
        )
        conn.execute(
            "INSERT INTO memory_events(memory_id, event, detail, created_at) "
            "VALUES (?, 'superseded', ?, ?)",
            (old_id, f"by {new_id}", self._now_iso()),
        )

    def get(self, memory_id: str) -> dict[str, Any] | None:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
            return self._row(row) if row is not None else None

    def list_memories(
        self,
        *,
        scope: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM memories {where} ORDER BY updated_at DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row(row) for row in rows]

    def confirm(self, memory_id: str) -> dict[str, Any] | None:
        """Promote a candidate memory to active."""
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
            if row is None:
                return None
            if row["status"] in ("deleted", "superseded"):
                return None
            conn.execute(
                "UPDATE memories SET status = 'active', confidence = MAX(confidence, 0.8), "
                "version = version + 1, updated_at = ? WHERE id = ?",
                (self._now_iso(), memory_id),
            )
            self._event(conn, memory_id, "confirmed")
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
            return self._row(row)

    def forget(self, memory_id: str) -> bool:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT id, status FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
            if row is None or row["status"] == "deleted":
                return False
            conn.execute(
                "UPDATE memories SET status = 'deleted', updated_at = ? WHERE id = ?",
                (self._now_iso(), memory_id),
            )
            conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
            self._event(conn, memory_id, "deleted")
            return True

    # ------------------------------------------------------------------
    # Events and usage
    # ------------------------------------------------------------------
    def _event(
        self,
        conn: sqlite3.Connection,
        memory_id: str,
        event: str,
        *,
        session_id: str = "",
        turn_id: str = "",
        detail: str = "",
    ) -> None:
        conn.execute(
            "INSERT INTO memory_events(memory_id, session_id, turn_id, event, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (memory_id, session_id, turn_id, event, detail, self._now_iso()),
        )

    def record_event(
        self,
        memory_id: str,
        event: str,
        *,
        session_id: str = "",
        turn_id: str = "",
        detail: str = "",
    ) -> None:
        now = self._now_iso()
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
            if row is None:
                return
            self._event(
                conn,
                memory_id,
                event,
                session_id=session_id,
                turn_id=turn_id,
                detail=detail,
            )
            if event == "injected":
                conn.execute(
                    "UPDATE memories SET use_count = use_count + 1, last_used_at = ? "
                    "WHERE id = ?",
                    (now, memory_id),
                )
            elif event == "helpful":
                conn.execute(
                    "UPDATE memories SET helpful_count = helpful_count + 1 "
                    "WHERE id = ?",
                    (memory_id,),
                )
            elif event == "corrected":
                conn.execute(
                    "UPDATE memories SET confidence = MAX(0.1, confidence * 0.7), "
                    "updated_at = ? WHERE id = ?",
                    (now, memory_id),
                )

    def events(self, memory_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock, self._conn() as conn:
            if memory_id:
                rows = conn.execute(
                    "SELECT * FROM memory_events WHERE memory_id = ? ORDER BY id",
                    (memory_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memory_events ORDER BY id",
                ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Retrieval
    # ------------------------------------------------------------------
    def _relevance(self, query: str, content: str, structured: dict | None) -> float:
        q = _normalize(query).lower()
        c = content.lower()
        if not q or not c:
            return 0.0
        q_terms = [t for t in tokenize(q) if t]
        c_terms = set(tokenize(c))
        rel = 0.0
        if q_terms and c_terms:
            rel = len(set(q_terms) & c_terms) / max(1, len(set(q_terms)))
        if q in c or (len(c) >= 4 and c in q):
            rel = max(rel, 0.85)
        if structured:
            blob = json.dumps(structured, ensure_ascii=False).lower()
            if any(t in blob for t in set(q_terms)):
                rel = min(1.0, rel + 0.15)
        return min(1.0, rel)

    def search(
        self,
        query: str,
        *,
        scope: str = "user:default",
        top_k: int = 5,
        include_candidate: bool = False,
        include_cold: bool = False,
    ) -> list[dict[str, Any]]:
        """Recall memories ranked by relevance × recency × importance × helpfulness."""
        query = (query or "").strip()
        if not query:
            return []
        allowed = ["active"]
        if include_candidate:
            allowed.append("candidate")
        if include_cold:
            allowed.append("cold")
        placeholders = ",".join("?" for _ in allowed)
        now = self._now()
        with self._lock, self._conn() as conn:
            # FTS narrows candidates; fallback scans all (small single-user store).
            candidate_ids: list[str] = []
            q_match = match_query(query)
            if q_match:
                try:
                    rows = conn.execute(
                        f"SELECT m.id FROM memories_fts JOIN memories m "
                        f"ON m.id = memories_fts.memory_id WHERE memories_fts MATCH ? "
                        f"AND m.scope = ? AND m.status IN ({placeholders}) "
                        f"LIMIT 100",
                        [q_match, scope, *allowed],
                    ).fetchall()
                    candidate_ids = [row["id"] for row in rows]
                except sqlite3.OperationalError:
                    candidate_ids = []
            rows = conn.execute(
                f"SELECT * FROM memories WHERE scope = ? AND status IN ({placeholders})",
                [scope, *allowed],
            ).fetchall()
            by_id = {row["id"]: self._row(row) for row in rows}
            ordered_ids = candidate_ids + [
                mid for mid in by_id if mid not in candidate_ids
            ]

        scored: list[dict[str, Any]] = []
        for memory_id in ordered_ids:
            item = by_id.get(memory_id)
            if item is None:
                continue
            rel = self._relevance(query, item["content"], item.get("structured"))
            if rel <= 0:
                continue
            updated = _parse_iso(item.get("updated_at")) or now
            days = max(0.0, (now - updated).total_seconds() / 86400.0)
            if self.recency_half_life_days > 0:
                decay = 0.5 ** (days / self.recency_half_life_days)
            else:
                decay = 1.0
            helpful_ratio = min(
                1.0,
                item["helpful_count"] / (item["use_count"] + 1),
            ) if item["use_count"] or item["helpful_count"] else 0.5
            score = (
                rel
                * (0.5 + 0.5 * decay)
                * (0.6 + 0.4 * float(item["importance"]))
                * (0.7 + 0.3 * helpful_ratio)
            )
            if item["type"] == "correction":
                score *= 1.1
            result = dict(item)
            result["score"] = round(score, 4)
            result["relevance"] = round(rel, 4)
            scored.append(result)
        scored.sort(key=lambda x: (x["score"], x["updated_at"]), reverse=True)
        return scored[: max(1, int(top_k))]

    # ------------------------------------------------------------------
    # Forgetting / pruning
    # ------------------------------------------------------------------
    def prune(self) -> dict[str, int]:
        """Expire stale candidates/cold memories and enforce per-scope caps."""
        now = self._now()
        now_iso = now.isoformat(timespec="seconds")
        cand_cutoff = (
            now - timedelta(days=self.candidate_ttl_days)
        ).isoformat(timespec="seconds")
        active_cutoff = (
            now - timedelta(days=self.active_ttl_days)
        ).isoformat(timespec="seconds")
        stats = {"expired_candidates": 0, "cold": 0, "evicted": 0}
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "UPDATE memories SET status = 'deleted', updated_at = ? "
                "WHERE status = 'candidate' AND updated_at < ? "
                "AND NOT (importance >= 0.8)",
                (now_iso, cand_cutoff),
            )
            stats["expired_candidates"] = cur.rowcount
            cur = conn.execute(
                "UPDATE memories SET status = 'cold', updated_at = ? "
                "WHERE status = 'active' AND updated_at < ? "
                "AND importance < 0.8 "
                "AND (last_used_at IS NULL OR last_used_at < ?)",
                (now_iso, active_cutoff, active_cutoff),
            )
            stats["cold"] = cur.rowcount
            for scope, cap in self.max_per_scope.items():
                rows = conn.execute(
                    "SELECT * FROM memories WHERE scope = ? "
                    "AND status IN ('active', 'cold', 'candidate')",
                    (scope,),
                ).fetchall()
                items = [self._row(row) for row in rows]
                if len(items) <= cap:
                    continue
                # Lowest value first: pinned (importance >= 0.8) are never evicted.
                def _evict_score(m: dict[str, Any]) -> float:
                    if m["importance"] >= 0.8:
                        return float("inf")
                    rec = _parse_iso(m.get("updated_at")) or now
                    days = max(0.0, (now - rec).total_seconds() / 86400.0)
                    decay = (
                        0.5 ** (days / self.recency_half_life_days)
                        if self.recency_half_life_days > 0
                        else 1.0
                    )
                    helpful = min(
                        1.0,
                        m["helpful_count"] / (m["use_count"] + 1),
                    ) if m["use_count"] or m["helpful_count"] else 0.5
                    return (
                        float(m["importance"])
                        * decay
                        * (0.7 + 0.3 * helpful)
                    )

                items.sort(key=_evict_score)
                to_remove = len(items) - cap
                for item in items:
                    if to_remove <= 0:
                        break
                    if item["importance"] >= 0.8:
                        continue
                    conn.execute(
                        "UPDATE memories SET status = 'deleted', updated_at = ? "
                        "WHERE id = ?",
                        (now_iso, item["id"]),
                    )
                    conn.execute(
                        "DELETE FROM memories_fts WHERE memory_id = ?",
                        (item["id"],),
                    )
                    stats["evicted"] += 1
                    to_remove -= 1
        return stats

    def stats(self) -> dict[str, int]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM memories GROUP BY status",
            ).fetchall()
            return {row["status"]: int(row["n"]) for row in rows}
