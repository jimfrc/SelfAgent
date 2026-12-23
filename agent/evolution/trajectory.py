# -*- coding: utf-8 -*-
"""Structured experience trajectories (append-only JSONL).

RSI (recursive self-improvement) needs replayable records of what happened:
goal, routing decision, memory recalled, delegated sub-agents, tool calls,
outcome and cost.  Traces are written to
``data/evolution/trajectories.jsonl``; user feedback on the previous turn is
recorded separately (append-only) in ``feedback.jsonl`` keyed by ``trace_id``
so the trajectory log itself never needs rewriting.
"""
from __future__ import annotations

import json
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def make_trace_id() -> str:
    return "t_" + uuid.uuid4().hex[:12]


def build_trace(
    *,
    trace_id: str,
    session_id: str,
    goal: str,
    route: dict | None = None,
    memory: dict | None = None,
    subagent_calls: list[dict] | None = None,
    tool_calls: list[dict] | None = None,
    outcome: dict | None = None,
    cost: dict | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Build a normalized trajectory record."""
    return {
        "trace_id": trace_id,
        "session_id": session_id,
        "turn_id": trace_id,
        "goal": (goal or "").strip()[:500],
        "route": route or {},
        "memory_recalled": list((memory or {}).get("recalled") or []),
        "subagent_calls": list(subagent_calls or []),
        "tool_calls": list(tool_calls or []),
        "outcome": {
            "user_feedback": None,
            "correction": "",
            "errors": [],
            **(outcome or {}),
        },
        "cost": {
            "tokens_in": 0,
            "tokens_out": 0,
            "wall_ms": 0,
            **(cost or {}),
        },
        "created_at": created_at or _now_iso(),
    }


_ACCEPT_TOKEN = (
    r"(好的?|好滴|可以|谢谢|多谢|没问题|不错|对的?|嗯嗯?|ok|okay|thanks|thank you|yes)"
)
_ACCEPT_RE = re.compile(
    rf"^({_ACCEPT_TOKEN}[，,、。.!！~～\s]*)+$",
    re.IGNORECASE,
)
_CORRECTION_RE = re.compile(
    r"(不对|错了|不是这样|不是这个|你搞错|你理解错|理解错了|应该是|应该用|改成|改为|"
    r"纠正|其实|不用这样|别用|不要用|不许用|不是让你|说的是)",
)
_REASK_RE = re.compile(
    r"(重新(生成|做|写|总结|分析)|重做|再(说|讲|生成|来)一?遍|没看懂|没明白|上面说的)",
)


def classify_feedback(
    new_text: str,
    *,
    prev_goal: str = "",
    prev_reply: str = "",
) -> tuple[str, str]:
    """Classify the user's next message as feedback on the previous turn.

    Returns ``(feedback, correction)`` where ``feedback`` is one of
    ``accepted | corrected | reasked | none``.
    """
    text = " ".join((new_text or "").split()).strip()
    if not text:
        return "none", ""
    if _ACCEPT_RE.match(text):
        return "accepted", ""
    match = _CORRECTION_RE.search(text)
    if match:
        return "corrected", text[:200]
    if _REASK_RE.search(text):
        return "reasked", text[:200]
    return "none", ""


class TrajectoryStore:
    """Append-only JSONL store for traces and feedback events."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._lock = threading.Lock()

    @property
    def traces_path(self) -> Path:
        return self.root / "trajectories.jsonl"

    @property
    def feedback_path(self) -> Path:
        return self.root / "feedback.jsonl"

    def _append(self, path: Path, record: dict[str, Any]) -> None:
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def record_trace(self, trace: dict[str, Any]) -> None:
        self._append(self.traces_path, trace)

    def record_feedback(
        self,
        trace_id: str,
        feedback: str,
        *,
        correction: str = "",
        session_id: str = "",
    ) -> None:
        self._append(
            self.feedback_path,
            {
                "trace_id": trace_id,
                "session_id": session_id,
                "feedback": feedback,
                "correction": correction,
                "created_at": _now_iso(),
            },
        )

    # ------------------------------------------------------------------
    # Read helpers (used by reflection / tests)
    # ------------------------------------------------------------------
    @staticmethod
    def _read_jsonl(path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                rows.append(item)
        return rows

    def read_traces(self, limit: int = 0) -> list[dict[str, Any]]:
        rows = self._read_jsonl(self.traces_path)
        return rows[-limit:] if limit > 0 else rows

    def read_feedback(self, limit: int = 0) -> list[dict[str, Any]]:
        rows = self._read_jsonl(self.feedback_path)
        return rows[-limit:] if limit > 0 else rows

    def traces_since(self, since_iso: str) -> list[dict[str, Any]]:
        """Traces whose ``created_at`` (ISO string) is >= ``since_iso``."""
        return [
            row for row in self.read_traces()
            if str(row.get("created_at") or "") >= since_iso
        ]
