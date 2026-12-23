# -*- coding: utf-8 -*-
"""Reflection job: trajectories → candidate rules/prompts → eval gate (P3).

Runs as an independent background task (daily 18:00, see scheduler.py).
It never activates anything by itself: every proposal must pass the
evaluation gate and be explicitly approved by a human in the WebUI.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from agentscope.message import SystemMsg, UserMsg

LOG = logging.getLogger(__name__)

REFLECTION_SYSTEM_PROMPT = """你是 Agent 的离线反思器，负责根据近期对话轨迹与用户反馈，提出少量、具体、可验证的改进提案。
只输出 JSON，不要输出多余文字。规则：
1. 每个提案只针对一个明确问题，内容要短、可执行、不改变安全边界与权限策略。
2. kind 必须是 "rule"（一行行为规则，注入系统提示）或 "prompt"（一段补充提示词）。
3. 不要重复已有规则；没有可靠证据时 proposals 返回空数组。
4. 输出格式：{"proposals": [{"kind": "rule", "title": "...", "rationale": "...", "content": "..."}]}"""

REFLECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "proposals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["rule", "prompt"]},
                    "title": {"type": "string"},
                    "rationale": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["kind", "title", "rationale", "content"],
            },
        },
    },
    "required": ["proposals"],
}


def gate_decision(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
) -> tuple[bool, dict[str, bool]]:
    """Compare baseline vs candidate suite metrics.

    Core requirements: no increase in errors and pass_rate not lower; when
    both runs were judged, judge_pass_rate must not decrease either.
    """
    checks: dict[str, bool] = {
        "no_new_errors": int(candidate.get("errors") or 0)
        <= int(baseline.get("errors") or 0),
        "pass_rate_not_lower": float(candidate.get("pass_rate") or 0.0)
        >= float(baseline.get("pass_rate") or 0.0),
    }
    b_judge = baseline.get("judge_pass_rate")
    c_judge = candidate.get("judge_pass_rate")
    if b_judge is not None and c_judge is not None:
        checks["judge_pass_rate_not_lower"] = float(c_judge) >= float(b_judge)
    return all(checks.values()), checks


async def default_evaluate(
    runtime: Any,
    proposal: dict[str, Any],
    *,
    limit: int = 3,
    judge: Any | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the golden suite with and without the candidate prompt addition."""
    from ..evals.runner import replay_suite

    baseline_report = await replay_suite(
        runtime,
        suite="golden",
        limit=limit,
        use_judge=judge is not None,
        judge=judge,
    )
    previous = getattr(runtime, "evolution_overlay", None)
    runtime.evolution_overlay = [proposal]
    try:
        candidate_report = await replay_suite(
            runtime,
            suite="golden",
            limit=limit,
            use_judge=judge is not None,
            judge=judge,
        )
    finally:
        runtime.evolution_overlay = previous
    return baseline_report["metrics"], candidate_report["metrics"]


class ReflectionService:
    """Turn experience trajectories into gated, human-reviewed proposals."""

    def __init__(
        self,
        runtime: Any,
        *,
        model: Any | None = None,
        judge: Any | None = None,
        evaluator: Callable[
            [dict[str, Any]], Awaitable[tuple[dict[str, Any], dict[str, Any]]]
        ] | None = None,
        min_tasks: int = 1,
        eval_limit: int = 3,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.runtime = runtime
        self.model = model
        self.judge = judge
        self._evaluator = evaluator
        self.min_tasks = max(1, int(min_tasks))
        self.eval_limit = max(1, int(eval_limit))
        self._now_fn = now_fn

    def _now(self) -> datetime:
        return self._now_fn() if self._now_fn is not None else datetime.now(timezone.utc)

    # ------------------------------------------------------------------
    async def run_once(self, *, force: bool = False) -> dict[str, Any]:
        """Reflect on new trajectories, submit proposals and run the gate."""
        if self.model is None:
            models = getattr(self.runtime, "models", None)
            if models is not None:
                self.model = getattr(models, "strong", None)
        now = self._now()
        now_iso = now.astimezone(timezone.utc).isoformat(timespec="seconds")
        store = self.runtime.evolution
        state = store.load_state()
        last = str(state.get("last_reflected_at") or "")
        trajectories = self.runtime.trajectories.read_traces()
        new_traces = [t for t in trajectories if str(t.get("created_at") or "") > last]
        feedback_events = self.runtime.trajectories.read_feedback()
        auto_rolled = store.auto_rollback_degraded(feedback_events, trajectories)
        feedback_case_ids = self._collect_failure_cases(
            trajectories,
            feedback_events,
            state,
        )

        summary: dict[str, Any] = {
            "at": now_iso,
            "new_traces": len(new_traces),
            "auto_rolled_back": auto_rolled,
            "feedback_cases_added": feedback_case_ids,
            "created": [],
            "skipped": [],
            "skipped_reason": "",
        }
        if not force and len(new_traces) < self.min_tasks:
            summary["skipped_reason"] = "no_new_trajectories"
            state["last_reflected_at"] = now_iso
            store.save_state(state)
            return summary
        if self.model is None:
            summary["skipped_reason"] = "model_unavailable"
            store.save_state(state)
            return summary

        candidates = await self._generate(new_traces, feedback_events, store)
        existing = {
            (p.get("kind"), str(p.get("content") or "").strip())
            for p in store.list_proposals()
            if p.get("status") in ("proposed", "gate_passed", "active")
        }
        for candidate in candidates:
            key = (candidate.get("kind"), str(candidate.get("content") or "").strip())
            if key in existing:
                summary["skipped"].append({"title": candidate.get("title"), "reason": "duplicate"})
                continue
            proposal = store.submit_proposal(
                kind=str(candidate.get("kind")),
                title=str(candidate.get("title") or ""),
                content=str(candidate.get("content") or ""),
                rationale=str(candidate.get("rationale") or ""),
                evidence=[
                    str(t.get("trace_id")) for t in new_traces[-5:] if t.get("trace_id")
                ],
            )
            try:
                baseline, cand = await self._evaluate(proposal)
                passed, checks = gate_decision(baseline, cand)
                store.record_gate(
                    proposal["id"],
                    baseline=baseline,
                    candidate=cand,
                    passed=passed,
                    checks=checks,
                )
            except Exception as exc:
                LOG.warning("gate evaluation failed for %s: %s", proposal["id"], exc)
                store.record_gate(
                    proposal["id"],
                    baseline={},
                    candidate={},
                    passed=False,
                    checks={},
                    error=f"{type(exc).__name__}: {exc}",
                )
            refreshed = store.get_proposal(proposal["id"]) or proposal
            existing.add(key)
            summary["created"].append(
                {
                    "id": refreshed["id"],
                    "kind": refreshed["kind"],
                    "title": refreshed["title"],
                    "status": refreshed.get("status"),
                    "gate_passed": bool((refreshed.get("gate") or {}).get("passed")),
                },
            )
        state["last_reflected_at"] = now_iso
        store.save_state(state)
        store.audit(
            "reflection_run",
            new_traces=len(new_traces),
            created=[c["id"] for c in summary["created"]],
            auto_rolled_back=auto_rolled,
            feedback_cases_added=feedback_case_ids,
        )
        return summary

    def _collect_failure_cases(
        self,
        trajectories: list[dict[str, Any]],
        feedback_events: list[dict[str, Any]],
        state: dict[str, Any],
    ) -> list[str]:
        """Append corrected/reasked turns to the dynamic feedback eval set."""
        data_dir = getattr(getattr(self.runtime, "settings", None), "data_dir", None)
        if data_dir is None:
            return []
        seen = set(str(x) for x in (state.get("feedback_case_ids") or []))
        trace_map = {
            str(t.get("trace_id")): t for t in trajectories
            if t.get("trace_id")
        }
        added: list[str] = []
        rows: list[str] = []
        for event in feedback_events:
            label = str(event.get("feedback") or "")
            if label not in ("corrected", "reasked"):
                continue
            trace_id = str(event.get("trace_id") or "")
            if not trace_id or trace_id in seen:
                continue
            trace = trace_map.get(trace_id)
            if trace is None:
                continue
            goal = str(trace.get("goal") or "").strip()
            if not goal:
                continue
            case_id = f"fb_{trace_id}"
            correction = str(event.get("correction") or "").strip()
            rubric = (
                f"用户对之前回答不满意（{label}）。"
                + (f"用户纠正/补充：{correction}。" if correction else "")
                + "回答应针对该反馈改进，避免重复原问题。"
            )
            case = {
                "id": case_id,
                "input": goal,
                "min_chars": 5,
                "weight": 1.0,
                "rubric": rubric,
                "source": {
                    "trace_id": trace_id,
                    "feedback": label,
                    "correction": correction,
                },
            }
            rows.append(json.dumps(case, ensure_ascii=False))
            seen.add(trace_id)
            added.append(case_id)
        if rows:
            path = Path(data_dir) / "evals" / "feedback_cases.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(row + "\n")
            state["feedback_case_ids"] = sorted(seen)
        return added

    async def _evaluate(
        self,
        proposal: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if self._evaluator is not None:
            return await self._evaluator(proposal)
        return await default_evaluate(
            self.runtime,
            proposal,
            limit=self.eval_limit,
            judge=self.judge,
        )

    async def _generate(
        self,
        new_traces: list[dict[str, Any]],
        feedback_events: list[dict[str, Any]],
        store: Any,
    ) -> list[dict[str, Any]]:
        digest_traces = []
        for trace in new_traces[-20:]:
            digest_traces.append(
                {
                    "trace_id": trace.get("trace_id"),
                    "goal": trace.get("goal"),
                    "route": trace.get("route"),
                    "subagent_calls": trace.get("subagent_calls"),
                    "tool_calls": trace.get("tool_calls"),
                    "outcome": trace.get("outcome"),
                    "cost": trace.get("cost"),
                },
            )
        active_rules = [
            {"id": e.get("id"), "kind": e.get("kind"), "content": e.get("content")}
            for e in store.active_entries()
        ]
        payload = {
            "trajectories": digest_traces,
            "feedback": feedback_events[-30:],
            "active_rules": active_rules,
        }
        messages = [
            SystemMsg(name="system", content=REFLECTION_SYSTEM_PROMPT),
            UserMsg(
                name="user",
                content=json.dumps(payload, ensure_ascii=False)[:12000],
            ),
        ]
        try:
            result = await self.model.generate_structured_output(
                messages=messages,
                structured_model=REFLECTION_SCHEMA,
            )
            content = getattr(result, "content", None)
        except Exception as exc:
            LOG.warning("reflection model failed: %s", exc)
            return []
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except json.JSONDecodeError:
                return []
        if isinstance(content, list):  # lenient: list of proposals
            content = {"proposals": content}
        if not isinstance(content, dict):
            return []
        items = content.get("proposals")
        if not isinstance(items, list):
            return []
        valid: list[dict[str, Any]] = []
        for item in items[:2]:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            text = str(item.get("content") or "").strip()
            title = str(item.get("title") or "").strip()
            if kind not in ("rule", "prompt") or not text or len(text) > 1500:
                continue
            valid.append(
                {
                    "kind": kind,
                    "title": title or text[:40],
                    "rationale": str(item.get("rationale") or ""),
                    "content": text,
                },
            )
        return valid
