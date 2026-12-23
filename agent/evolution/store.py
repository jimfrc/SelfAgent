# -*- coding: utf-8 -*-
"""Proposal store, active rules/prompt patches, audit log and rollback (P3).

Layout (under ``data/evolution/``)::

    proposals/<pid>.json/.md   candidate improvements with gate + review state
    registry.json              active rules/prompt patches + history
    audit.jsonl                append-only audit trail
    state.json                 reflection watermark

All L1 rules and L2 prompt patches require explicit human approval in the
WebUI; nothing activates automatically.
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

VALID_KINDS = ("rule", "prompt", "tool", "skill", "subagent")
ACTIVE_STATUSES = ("active",)


def _now_iso(now: datetime | None = None) -> str:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


class EvolutionStore:
    """Persist proposals, active evolutionary rules/prompts, and audit events."""

    def __init__(
        self,
        root: Path,
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.root = Path(root)
        self.proposals_dir = self.root / "proposals"
        self.proposals_dir.mkdir(parents=True, exist_ok=True)
        self.auto_disable_threshold = 3
        self.registry_path = self.root / "registry.json"
        self.audit_path = self.root / "audit.jsonl"
        self.state_path = self.root / "state.json"
        self._now_fn = now_fn
        self._lock = threading.RLock()
        if not self.registry_path.is_file():
            self._save_registry(
                {
                    "version": 1,
                    "active": [],
                    "history": [],
                    "published_tools": [],
                    "published_skills": [],
                    "published_subagents": [],
                },
            )

    def _now(self) -> datetime:
        return self._now_fn() if self._now_fn is not None else datetime.now(timezone.utc)

    # ------------------------------------------------------------------
    # Registry / audit primitives
    # ------------------------------------------------------------------
    def _load_registry(self) -> dict[str, Any]:
        if not self.registry_path.is_file():
            return {
                "version": 1,
                "active": [],
                "history": [],
                "published_tools": [],
                "published_skills": [],
            }
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        data.setdefault("version", 1)
        data.setdefault("active", [])
        data.setdefault("history", [])
        data.setdefault("published_tools", [])
        data.setdefault("published_skills", [])
        data.setdefault("published_subagents", [])
        return data

    def _save_registry(self, data: dict[str, Any]) -> None:
        _atomic_write(
            self.registry_path,
            json.dumps(data, ensure_ascii=False, indent=2),
        )

    def audit(self, event: str, **payload: Any) -> None:
        record = {"event": event, "created_at": _now_iso(self._now()), **payload}
        with self._lock:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def read_audit(self, limit: int = 0) -> list[dict[str, Any]]:
        if not self.audit_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.audit_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                rows.append(item)
        return rows[-limit:] if limit > 0 else rows

    # ------------------------------------------------------------------
    # Reflection state
    # ------------------------------------------------------------------
    def load_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def save_state(self, state: dict[str, Any]) -> None:
        _atomic_write(
            self.state_path,
            json.dumps(state, ensure_ascii=False, indent=2),
        )

    # ------------------------------------------------------------------
    # Proposals
    # ------------------------------------------------------------------
    def _next_pid(self) -> str:
        count = len(list(self.proposals_dir.glob("p_*.json")))
        candidate = f"p_{count + 1:04d}"
        while (self.proposals_dir / f"{candidate}.json").exists():
            count += 1
            candidate = f"p_{count + 1:04d}"
        return candidate

    def _render_markdown(self, proposal: dict[str, Any]) -> str:
        lines = [
            f"# {proposal['title']}",
            "",
            f"- id: `{proposal['id']}`",
            f"- kind: `{proposal['kind']}`",
            f"- status: `{proposal['status']}`",
            f"- created_at: {proposal['created_at']}",
        ]
        if proposal.get("gate"):
            gate = proposal["gate"]
            lines.append(f"- gate: {'passed' if gate.get('passed') else 'failed'}")
            lines.append("")
            lines.append("## 评测门禁")
            lines.append("```json")
            lines.append(json.dumps(gate, ensure_ascii=False, indent=2))
            lines.append("```")
        lines.extend(["", "## 动机", "", str(proposal.get("rationale") or ""), ""])
        if proposal.get("evidence"):
            lines.extend(["## 证据", ""])
            for item in proposal["evidence"]:
                lines.append(f"- {item}")
            lines.append("")
        lines.extend(["## 内容", "", "```text", str(proposal.get("content") or ""), "```", ""])
        return "\n".join(lines)

    def submit_proposal(
        self,
        *,
        kind: str,
        title: str,
        content: str,
        rationale: str = "",
        evidence: list[str] | None = None,
        target: str = "",
        artifact: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        kind = (kind or "").strip().lower()
        if kind not in VALID_KINDS:
            raise ValueError(f"提案 kind 必须是 {', '.join(VALID_KINDS)}")
        content = (content or "").strip()
        if not content:
            raise ValueError("提案内容不能为空")
        title = (title or content[:40]).strip()[:120]
        with self._lock:
            pid = self._next_pid()
            now = _now_iso(self._now())
            proposal = {
                "id": pid,
                "kind": kind,
                "title": title,
                "content": content,
                "rationale": (rationale or "").strip()[:1000],
                "evidence": list(evidence or []),
                "target": target or "",
                "status": "proposed",
                "created_at": now,
                "updated_at": now,
                "gate": None,
                "canary_percent": 100,
                "approved_at": "",
                "rolled_back_at": "",
                "reject_reason": "",
                "artifact": artifact,
                "disabled": False,
            }
            self._write_proposal(proposal)
        self.audit("proposal_created", proposal_id=pid, kind=kind, title=title)
        return proposal

    def _write_proposal(self, proposal: dict[str, Any]) -> None:
        pid = proposal["id"]
        _atomic_write(
            self.proposals_dir / f"{pid}.json",
            json.dumps(proposal, ensure_ascii=False, indent=2),
        )
        _atomic_write(
            self.proposals_dir / f"{pid}.md",
            self._render_markdown(proposal),
        )

    def get_proposal(self, pid: str) -> dict[str, Any] | None:
        path = self.proposals_dir / f"{pid}.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def list_proposals(self, status: str | None = None) -> list[dict[str, Any]]:
        proposals: list[dict[str, Any]] = []
        for path in sorted(self.proposals_dir.glob("p_*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            if status and status != "all" and data.get("status") != status:
                continue
            proposals.append(data)
        proposals.sort(key=lambda p: str(p.get("created_at") or ""), reverse=True)
        return proposals

    def record_gate(
        self,
        pid: str,
        *,
        baseline: dict[str, Any],
        candidate: dict[str, Any],
        passed: bool,
        checks: dict[str, bool],
        error: str = "",
    ) -> dict[str, Any] | None:
        with self._lock:
            proposal = self.get_proposal(pid)
            if proposal is None:
                return None
            proposal["gate"] = {
                "passed": bool(passed),
                "checks": checks,
                "baseline": baseline,
                "candidate": candidate,
                "error": error,
                "evaluated_at": _now_iso(self._now()),
            }
            proposal["status"] = "gate_passed" if passed else "gate_failed"
            proposal["updated_at"] = _now_iso(self._now())
            self._write_proposal(proposal)
        self.audit("gate_evaluated", proposal_id=pid, passed=bool(passed))
        return proposal

    def update_proposal(self, pid: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            proposal = self.get_proposal(pid)
            if proposal is None:
                return None
            proposal.update(fields)
            proposal["updated_at"] = _now_iso(self._now())
            self._write_proposal(proposal)
            return proposal

    # ------------------------------------------------------------------
    # Review transitions
    # ------------------------------------------------------------------
    def approve(self, pid: str, *, canary_percent: int = 100, actor: str = "human") -> dict[str, Any]:
        with self._lock:
            proposal = self.get_proposal(pid)
            if proposal is None:
                raise ValueError(f"提案 {pid} 不存在")
            if proposal.get("status") == "active":
                return proposal
            gate = proposal.get("gate") or {}
            if not gate.get("passed"):
                raise ValueError("提案未通过评测门禁，不能批准生效")
            percent = max(0, min(100, int(canary_percent)))
            now = _now_iso(self._now())
            registry = self._load_registry()
            if proposal["kind"] in ("tool", "skill", "subagent"):
                from .tool_proposals import publish_proposal_artifact

                registry = publish_proposal_artifact(
                    self,
                    proposal,
                    registry,
                    now=now,
                )
            proposal["status"] = "active"
            proposal["disabled"] = False
            proposal["canary_percent"] = percent
            proposal["approved_at"] = now
            proposal["rolled_back_at"] = ""
            self._write_proposal(proposal)
            if proposal["kind"] in ("rule", "prompt"):
                registry["active"] = [
                    item for item in registry["active"] if item.get("id") != pid
                ]
                registry["active"].append(
                    {
                        "id": pid,
                        "kind": proposal["kind"],
                        "title": proposal["title"],
                        "content": proposal["content"],
                        "canary_percent": percent,
                        "activated_at": now,
                    },
                )
            registry["history"].append(
                {"event": "approved", "id": pid, "at": now, "actor": actor}
            )
            self._save_registry(registry)
        self.audit(
            "proposal_approved",
            proposal_id=pid,
            actor=actor,
            canary_percent=percent,
        )
        return proposal

    def reject(self, pid: str, *, reason: str = "", actor: str = "human") -> dict[str, Any]:
        with self._lock:
            proposal = self.get_proposal(pid)
            if proposal is None:
                raise ValueError(f"提案 {pid} 不存在")
            if proposal.get("status") == "active":
                raise ValueError("已生效的提案请使用回滚")
            proposal["status"] = "rejected"
            proposal["reject_reason"] = reason[:500]
            proposal["updated_at"] = _now_iso(self._now())
            self._write_proposal(proposal)
        self.audit("proposal_rejected", proposal_id=pid, actor=actor, reason=reason)
        return proposal

    def rollback(self, pid: str, *, reason: str = "", actor: str = "human") -> dict[str, Any]:
        with self._lock:
            proposal = self.get_proposal(pid)
            if proposal is None:
                raise ValueError(f"提案 {pid} 不存在")
            if proposal.get("status") != "active":
                return proposal
            now = _now_iso(self._now())
            proposal["status"] = "rolled_back"
            proposal["disabled"] = False
            proposal["rolled_back_at"] = now
            proposal["updated_at"] = now
            self._write_proposal(proposal)
            registry = self._load_registry()
            registry["active"] = [
                item for item in registry["active"] if item.get("id") != pid
            ]
            for key in ("published_tools", "published_skills", "published_subagents"):
                for item in registry.get(key) or []:
                    if item.get("proposal_id") == pid:
                        item["status"] = "rolled_back"
            registry["history"].append(
                {"event": "rolled_back", "id": pid, "at": now, "reason": reason, "actor": actor}
            )
            self._save_registry(registry)
        self.audit(
            "proposal_rolled_back",
            proposal_id=pid,
            actor=actor,
            reason=reason,
        )
        return proposal

    # ------------------------------------------------------------------
    # Published sub-agent telemetry / auto disable
    # ------------------------------------------------------------------
    def record_published_subagent_result(
        self,
        proposal_id: str,
        *,
        ok: bool,
        error: str = "",
        elapsed_ms: int = 0,
    ) -> dict[str, Any] | None:
        """Record one evolved sub-agent call; auto-disable after repeated failures."""
        if not proposal_id:
            return None
        now = _now_iso(self._now())
        with self._lock:
            registry = self._load_registry()
            target = None
            for entry in registry.get("published_subagents") or []:
                if entry.get("proposal_id") == proposal_id:
                    target = entry
                    break
            if target is None:
                return None
            target["last_used_at"] = now
            target["last_elapsed_ms"] = int(elapsed_ms or 0)
            auto_disabled = False
            if ok:
                target["success_count"] = int(target.get("success_count") or 0) + 1
                target["consecutive_failures"] = 0
            else:
                target["failure_count"] = int(target.get("failure_count") or 0) + 1
                target["consecutive_failures"] = int(
                    target.get("consecutive_failures") or 0,
                ) + 1
                target["last_error"] = (error or "")[:300]
                if (
                    target.get("consecutive_failures", 0)
                    >= int(self.auto_disable_threshold or 3)
                    and target.get("status") == "active"
                ):
                    target["status"] = "disabled"
                    target["auto_disabled_at"] = now
                    auto_disabled = True
            self._save_registry(registry)
            if auto_disabled:
                proposal = self.get_proposal(proposal_id)
                if proposal is not None:
                    proposal["disabled"] = True
                    proposal["updated_at"] = now
                    self._write_proposal(proposal)
                self.audit(
                    "subagent_auto_disabled",
                    proposal_id=proposal_id,
                    consecutive_failures=target.get("consecutive_failures"),
                    last_error=target.get("last_error"),
                )
            target["auto_disabled"] = auto_disabled
            return dict(target)

    # ------------------------------------------------------------------
    # Online monitoring / auto rollback
    # ------------------------------------------------------------------
    def auto_rollback_degraded(
        self,
        feedback_events: list[dict[str, Any]],
        traces: list[dict[str, Any]],
        *,
        min_samples: int = 5,
        max_bad_ratio: float = 0.5,
    ) -> list[str]:
        """Rollback active proposals when post-activation feedback degrades."""
        trace_time = {
            str(t.get("trace_id")): str(t.get("created_at") or "")
            for t in traces
        }
        rolled: list[str] = []
        registry = self._load_registry()
        for entry in list(registry.get("active") or []):
            pid = str(entry.get("id") or "")
            activated = str(entry.get("activated_at") or "")
            relevant = [
                ev for ev in feedback_events
                if trace_time.get(str(ev.get("trace_id")), "") >= activated
                and ev.get("feedback") in ("accepted", "corrected", "reasked")
            ]
            if len(relevant) < min_samples:
                continue
            bad = sum(
                1 for ev in relevant
                if ev.get("feedback") in ("corrected", "reasked")
            )
            ratio = bad / len(relevant)
            if ratio >= max_bad_ratio:
                try:
                    self.rollback(
                        pid,
                        reason=(
                            f"auto: 反馈回落异常（{bad}/{len(relevant)} 纠正或重问）"
                        ),
                        actor="auto_monitor",
                    )
                    rolled.append(pid)
                except ValueError:
                    continue
        return rolled

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    def active_entries(self) -> list[dict[str, Any]]:
        return list(self._load_registry().get("active") or [])

    def _canary_allows(self, entry: dict[str, Any], session_id: str) -> bool:
        percent = int(entry.get("canary_percent", 100))
        if percent >= 100 or not session_id:
            return True
        if percent <= 0:
            return False
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        bucket = int(digest[:8], 16) % 100
        return bucket < percent

    def render_prompt_additions(
        self,
        *,
        session_id: str = "",
        extra: list[dict[str, Any]] | None = None,
    ) -> str:
        """Render active rules / prompt patches (plus evaluation overlay)."""
        entries = [
            entry for entry in self.active_entries()
            if self._canary_allows(entry, session_id)
        ]
        for item in extra or []:
            if isinstance(item, dict) and item.get("content"):
                entries.append(item)
        rules = [e for e in entries if e.get("kind") == "rule"]
        prompts = [e for e in entries if e.get("kind") == "prompt"]
        blocks: list[str] = []
        if rules:
            lines = ["## 已生效的进化规则（经人工确认）"]
            for entry in rules:
                lines.append(f"- [{entry.get('id', 'rule')}] {entry.get('content')}")
            blocks.append("\n".join(lines))
        if prompts:
            lines = ["## 已生效的提示词补丁（经人工确认）"]
            for entry in prompts:
                lines.append(f"### 补丁 {entry.get('id', '')}")
                lines.append(str(entry.get("content") or ""))
            blocks.append("\n".join(lines))
        registry = self._load_registry()
        tool_entries = [
            e for e in registry.get("published_tools") or []
            if e.get("status") == "active"
        ]
        skill_entries = [
            e for e in registry.get("published_skills") or []
            if e.get("status") == "active"
        ]
        if tool_entries:
            lines = ["## 可用自进化工具（经人工确认，通过 evolved_tool_call 调用）"]
            for entry in tool_entries:
                lines.append(
                    f"- {entry.get('name')}：{entry.get('description', '')}",
                )
            blocks.append("\n".join(lines))
        if skill_entries:
            lines = ["## 可用自进化技能（经人工确认，通过 evolved_skill_read 查看）"]
            for entry in skill_entries:
                lines.append(
                    f"- {entry.get('name')}：{entry.get('description', '')}",
                )
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)
