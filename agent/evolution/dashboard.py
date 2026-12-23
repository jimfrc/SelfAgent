# -*- coding: utf-8 -*-
"""RSI dashboard metrics: proposal pipeline, online health, rollbacks (P5)."""
from __future__ import annotations

from typing import Any


def build_dashboard(evolution_store: Any, trajectory_store: Any) -> dict[str, Any]:
    proposals = evolution_store.list_proposals(status="all")
    by_status: dict[str, int] = {}
    for proposal in proposals:
        status = str(proposal.get("status") or "unknown")
        by_status[status] = by_status.get(status, 0) + 1

    evaluated = [
        p for p in proposals
        if isinstance(p.get("gate"), dict) and p["gate"].get("baseline") is not None
        and p["gate"].get("evaluated_at")
    ]
    gate_passed = [p for p in evaluated if (p.get("gate") or {}).get("passed")]
    gate_pass_rate = (
        round(len(gate_passed) / len(evaluated), 4) if evaluated else None
    )
    by_kind: dict[str, int] = {}
    for proposal in proposals:
        kind = str(proposal.get("kind") or "unknown")
        by_kind[kind] = by_kind.get(kind, 0) + 1

    registry = evolution_store._load_registry()
    active_rules = [
        e for e in registry.get("active") or []
        if e.get("kind") in ("rule", "prompt")
    ]
    published_tools = [
        e for e in registry.get("published_tools") or []
        if e.get("status") == "active"
    ]
    published_skills = [
        e for e in registry.get("published_skills") or []
        if e.get("status") == "active"
    ]
    published_subagents = [
        e for e in registry.get("published_subagents") or []
        if e.get("status") == "active"
    ]
    disabled_published = sum(
        1
        for key in ("published_tools", "published_skills", "published_subagents")
        for e in registry.get(key) or []
        if e.get("status") == "disabled"
    )

    audit = evolution_store.read_audit()
    rollbacks = [
        {
            "proposal_id": e.get("proposal_id"),
            "at": e.get("created_at"),
            "reason": e.get("reason", ""),
            "actor": e.get("actor", ""),
        }
        for e in audit
        if e.get("event") == "proposal_rolled_back"
    ]
    auto_disabled = [
        {
            "proposal_id": e.get("proposal_id"),
            "at": e.get("created_at"),
            "consecutive_failures": e.get("consecutive_failures"),
        }
        for e in audit
        if e.get("event") == "subagent_auto_disabled"
    ]

    traces = trajectory_store.read_traces()
    feedback_events = trajectory_store.read_feedback()
    feedback_counts: dict[str, int] = {
        "accepted": 0,
        "corrected": 0,
        "reasked": 0,
        "none": 0,
    }
    for event in feedback_events:
        label = str(event.get("feedback") or "none")
        if label not in feedback_counts:
            feedback_counts[label] = 0
        feedback_counts[label] += 1
    total_feedback = sum(feedback_counts.values())
    bad_feedback = feedback_counts.get("corrected", 0) + feedback_counts.get("reasked", 0)
    correction_rate = (
        round(bad_feedback / total_feedback, 4) if total_feedback else 0.0
    )

    trace_time = {
        str(t.get("trace_id")): str(t.get("created_at") or "")
        for t in traces
    }

    def _online_stats(entries: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
        rows = []
        for entry in entries:
            pid = str(entry.get("proposal_id") or entry.get("id") or "")
            activated = str(
                entry.get("activated_at") or entry.get("published_at") or "",
            )
            relevant = [
                ev for ev in feedback_events
                if trace_time.get(str(ev.get("trace_id")), "") >= activated
                and ev.get("feedback") in ("accepted", "corrected", "reasked")
            ]
            bad = sum(
                1 for ev in relevant
                if ev.get("feedback") in ("corrected", "reasked")
            )
            rows.append(
                {
                    "proposal_id": pid,
                    "name": entry.get("name") or entry.get("title") or entry.get("id"),
                    "kind": kind,
                    "activated_at": activated,
                    "feedback_count": len(relevant),
                    "bad_ratio": round(bad / len(relevant), 4) if relevant else 0.0,
                    "success_count": int(entry.get("success_count") or 0),
                    "failure_count": int(entry.get("failure_count") or 0),
                },
            )
        return rows

    online = _online_stats(active_rules, "rule_or_prompt")
    online.extend(_online_stats(published_tools, "tool"))
    online.extend(_online_stats(published_skills, "skill"))
    online.extend(_online_stats(published_subagents, "subagent"))

    return {
        "proposals": {
            "total": len(proposals),
            "by_status": by_status,
            "by_kind": by_kind,
            "gate_evaluated": len(evaluated),
            "gate_passed": len(gate_passed),
            "gate_pass_rate": gate_pass_rate,
        },
        "active": {
            "rules_and_prompts": len(active_rules),
            "tools": len(published_tools),
            "skills": len(published_skills),
            "subagents": len(published_subagents),
            "disabled_published": disabled_published,
        },
        "online": {
            "total_traces": len(traces),
            "feedback_total": total_feedback,
            "feedback_counts": feedback_counts,
            "correction_rate": correction_rate,
            "entries": online,
        },
        "rollbacks": {
            "total": len(rollbacks),
            "recent": rollbacks[-10:],
        },
        "auto_disabled": {
            "total": len(auto_disabled),
            "recent": auto_disabled[-10:],
        },
    }
