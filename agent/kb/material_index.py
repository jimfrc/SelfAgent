# -*- coding: utf-8 -*-
"""Incremental SQLite FTS5 index for dictionary/materials (no embeddings).

Files are chunked with SAG2's sentence-preserving splitter, tokenized by the
Chinese/English tokenizer and indexed into SQLite FTS5. Only added/changed
files are re-indexed; removed files are dropped from the index.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .chunking import CHUNK_POLICY, DEFAULT_CHUNK_CHARS, chunk_document
from .rank_extension import load_rank_extension
from .tokenizer import TOKENIZER_VERSION, index_text, match_query

LOG = logging.getLogger(__name__)

INDEX_SCHEMA = 1
TEXT_SUFFIXES = (".md", ".markdown", ".txt")
_H1_RE = re.compile(r"(?m)^\s{0,3}#\s+(.+?)\s*#*\s*$")


class MaterialIndex:
    """Incremental FTS5 index over ``materials/`` markdown and text files."""

    def __init__(
        self,
        materials_dir: Path,
        db_path: Path,
        *,
        chunk_chars: int = DEFAULT_CHUNK_CHARS,
        refresh_interval: float = 5.0,
        decision_scorer: Any = None,
    ) -> None:
        self.materials_dir = Path(materials_dir)
        self.db_path = Path(db_path)
        self.chunk_chars = chunk_chars
        self.refresh_interval = max(0.0, refresh_interval)
        self.decision_scorer = decision_scorer
        self._lock = threading.RLock()
        self._last_scan = 0.0
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        probe = self._raw_connect()
        try:
            probe.execute("PRAGMA journal_mode=WAL")
            probe.execute("PRAGMA synchronous=NORMAL")
            probe.execute("PRAGMA busy_timeout=5000")
            self._native = load_rank_extension(probe)
            self._ensure_schema(probe)
        finally:
            probe.close()
        self.refresh(force=True)

    # ------------------------------------------------------------------
    # Connections / schema
    # ------------------------------------------------------------------
    def _raw_connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path), check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._raw_connect()
        try:
            if self._native:
                load_rank_extension(connection)
            yield connection
        finally:
            connection.close()

    def _signature(self) -> str:
        return json.dumps(
            [
                INDEX_SCHEMA,
                CHUNK_POLICY,
                self.chunk_chars,
                TOKENIZER_VERSION,
                list(TEXT_SUFFIXES),
            ],
            separators=(",", ":"),
        )

    def _ensure_schema(self, db: sqlite3.Connection) -> None:
        signature = self._signature()
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
            )
            row = db.execute(
                "SELECT value FROM metadata WHERE key='signature'",
            ).fetchone()
            if row is not None and row[0] != signature:
                db.executescript(
                    "DROP TABLE IF EXISTS chunk_fts;"
                    "DROP TABLE IF EXISTS chunks;"
                    "DROP TABLE IF EXISTS material_files;",
                )
                row = None
            db.executescript(
                "CREATE TABLE IF NOT EXISTS material_files ("
                "  path TEXT PRIMARY KEY,"
                "  mtime_ns INTEGER NOT NULL,"
                "  size INTEGER NOT NULL,"
                "  sha256 TEXT NOT NULL"
                ");"
                "CREATE TABLE IF NOT EXISTS chunks ("
                "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "  path TEXT NOT NULL,"
                "  line INTEGER NOT NULL,"
                "  heading TEXT NOT NULL,"
                "  content TEXT NOT NULL"
                ");"
                "CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);"
                "CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts "
                "USING fts5(title, heading, body);",
            )
            if row is None:
                db.execute(
                    "INSERT OR REPLACE INTO metadata VALUES('signature', ?)",
                    (signature,),
                )

    def close(self) -> None:
        """Compatibility no-op: connections are opened per operation."""

    # ------------------------------------------------------------------
    # Indexing
    # ------------------------------------------------------------------
    def _scan(self) -> dict[str, tuple[Path, int, int]]:
        current: dict[str, tuple[Path, int, int]] = {}
        if not self.materials_dir.is_dir():
            return current
        for path in self.materials_dir.rglob("*"):
            if not path.is_file():
                continue
            relative = path.relative_to(self.materials_dir)
            if any(part.startswith(".") for part in relative.parts):
                continue
            rel = relative.as_posix()
            if rel.lower() == "readme.md":
                continue
            if path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            current[rel] = (path, stat.st_mtime_ns, stat.st_size)
        return current

    def refresh(self, *, force: bool = False) -> bool:
        """Scan materials and index changed files. Throttled unless ``force``."""
        now = time.monotonic()
        with self._lock:
            if not force and now - self._last_scan < self.refresh_interval:
                return False
            self._last_scan = now
            current = self._scan()
            with self._connection() as db:
                known = {
                    row["path"]: (row["mtime_ns"], row["size"], row["sha256"])
                    for row in db.execute(
                        "SELECT path, mtime_ns, size, sha256 FROM material_files",
                    )
                }
                changed = False
                with db:
                    for rel in sorted(set(known) - set(current)):
                        self._delete_path(db, rel)
                        changed = True
                    for rel, (path, mtime_ns, size) in current.items():
                        old = known.get(rel)
                        if old is not None and old[0] == mtime_ns and old[1] == size:
                            continue
                        try:
                            raw = path.read_bytes()
                        except OSError:
                            continue
                        digest = hashlib.sha256(raw).hexdigest()
                        if old is not None and old[2] == digest:
                            db.execute(
                                "UPDATE material_files SET mtime_ns=?, size=? WHERE path=?",
                                (mtime_ns, size, rel),
                            )
                            continue
                        self._index_file(db, rel, raw, mtime_ns, size, digest)
                        changed = True
                return changed

    @staticmethod
    def _delete_path(db: sqlite3.Connection, rel: str) -> None:
        db.execute(
            "DELETE FROM chunk_fts WHERE rowid IN (SELECT id FROM chunks WHERE path=?)",
            (rel,),
        )
        db.execute("DELETE FROM chunks WHERE path=?", (rel,))
        db.execute("DELETE FROM material_files WHERE path=?", (rel,))

    def _index_file(
        self,
        db: sqlite3.Connection,
        rel: str,
        raw: bytes,
        mtime_ns: int,
        size: int,
        digest: str,
    ) -> None:
        self._delete_path(db, rel)
        text = raw.decode("utf-8-sig", errors="replace")
        match = _H1_RE.search(text[:4000])
        title = (
            match.group(1).strip()
            if match
            else Path(rel).stem.replace("-", " ").replace("_", " ")
        )
        indexed_title = index_text(f"{title} {rel}")
        try:
            pieces = chunk_document(text, self.chunk_chars, rel)
        except Exception as exc:  # pragma: no cover - defensive
            LOG.warning("Skipping material %s: %s", rel, exc)
            pieces = []
        for piece in pieces:
            content = piece.get("content") or ""
            if not content.strip():
                continue
            spans = piece.get("spans") or []
            start = spans[0][0] if spans else 0
            line = text.count("\n", 0, start) + 1
            heading = piece.get("heading") or ""
            cursor = db.execute(
                "INSERT INTO chunks(path, line, heading, content) VALUES(?,?,?,?)",
                (rel, line, heading, content),
            )
            db.execute(
                "INSERT INTO chunk_fts(rowid, title, heading, body) VALUES(?,?,?,?)",
                (
                    cursor.lastrowid,
                    indexed_title,
                    index_text(heading),
                    index_text(content),
                ),
            )
        db.execute(
            "INSERT INTO material_files(path, mtime_ns, size, sha256) VALUES(?,?,?,?)",
            (rel, mtime_ns, size, digest),
        )

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------
    def search(self, query: str, top_k: int = 5) -> list[dict[str, Any]]:
        query = (query or "").strip()
        if not query:
            return []
        self.refresh()
        expression = match_query(query)
        if not expression:
            return []
        limit = max(1, int(top_k))
        # When a decision scorer is enabled, fetch extra BM25 candidates and
        # let it rerank them (decision-model allows up to 16 questions/request).
        candidate_limit = (
            min(16, max(limit, limit * 2)) if self.decision_scorer is not None else limit
        )
        with self._lock, self._connection() as db:
            try:
                if self._native:
                    stats_row = db.execute(
                        "SELECT sag_stats(chunk_fts) FROM chunk_fts "
                        "WHERE chunk_fts MATCH ? LIMIT 1",
                        (expression,),
                    ).fetchone()
                    stats = stats_row[0] if stats_row is not None else b""
                    rows = db.execute(
                        "SELECT c.path, c.line, c.heading, c.content,"
                        "  sag_bm25(chunk_fts, ?, 2, 2, 1) AS score"
                        " FROM chunk_fts JOIN chunks AS c ON c.id = chunk_fts.rowid"
                        " WHERE chunk_fts MATCH ?"
                        " ORDER BY score, c.id LIMIT ?",
                        (stats, expression, candidate_limit),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT c.path, c.line, c.heading, c.content,"
                        "  bm25(chunk_fts, 2.0, 2.0, 1.0) AS score"
                        " FROM chunk_fts JOIN chunks AS c ON c.id = chunk_fts.rowid"
                        " WHERE chunk_fts MATCH ?"
                        " ORDER BY score, c.id LIMIT ?",
                        (expression, candidate_limit),
                    ).fetchall()
            except sqlite3.Error as exc:
                LOG.warning("Material FTS5 search failed: %s", exc)
                return []
            results = [
                {
                    "path": row["path"],
                    "line": int(row["line"]),
                    "heading": row["heading"] or "",
                    "content": row["content"],
                    "relevance": max(0.0, -float(row["score"] or 0.0)),
                }
                for row in rows
            ]
        if self.decision_scorer is not None and results:
            try:
                scores = self.decision_scorer.score_evidence(query, results)
                if len(scores) != len(results):
                    raise ValueError(
                        f"决策模型返回 {len(scores)} 个分数，期望 {len(results)} 个",
                    )
                for hit, score in zip(results, scores):
                    hit["decision_score"] = float(score)
                results.sort(
                    key=lambda hit: (
                        -hit.get("decision_score", 0.0),
                        -hit["relevance"],
                        hit["path"],
                        hit["line"],
                    ),
                )
            except Exception as exc:  # fall back to BM25 ranking
                LOG.warning("决策模型重排失败，回退 BM25: %s", exc)
        return results[:limit]

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------
    @property
    def file_count(self) -> int:
        with self._lock, self._connection() as db:
            return int(db.execute("SELECT COUNT(*) FROM material_files").fetchone()[0])

    @property
    def chunk_count(self) -> int:
        with self._lock, self._connection() as db:
            return int(db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])

    @property
    def native_ranking(self) -> bool:
        return self._native
