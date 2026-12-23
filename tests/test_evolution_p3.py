# -*- coding: utf-8 -*-
"""Tests for P3: proposals, gate, reflection, scheduler and prompt patches."""
from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent.agent_factory import ModelsBundle, Runtime
from agent.config import DEFAULT_DICTIONARY_DIR, DEFAULT_SKILLS_DIR, Settings
from agent.evolution import (
    EvolutionStore,
    ReflectionScheduler,
    ReflectionService,
    gate_decision,
    parse_reflect_at,
)
from tests.fakes import FakeChatModel


def _baseline(pass_rate=1.0, errors=0, judge=None):
    return {"pass_rate": pass_rate, "errors": errors, "judge_pass_rate": judge}


class EvolutionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = EvolutionStore(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_gate_required_for_approval(self) -> None:
        proposal = self.store.submit_proposal(
            kind="rule",
            title="回答先给结论",
            content="回答时先给出一句话结论，再展开要点。",
            rationale="用户多次要求简洁",
        )
        self.assertEqual(proposal["status"], "proposed")
        with self.assertRaises(ValueError):
            self.store.approve(proposal["id"])

        failed = self.store.record_gate(
            proposal["id"],
            baseline=_baseline(1.0),
            candidate=_baseline(0.6),
            passed=False,
            checks={"pass_rate_not_lower": False},
        )
        self.assertEqual(failed["status"], "gate_failed")
        with self.assertRaises(ValueError):
            self.store.approve(proposal["id"])

        passed = self.store.record_gate(
            proposal["id"],
            baseline=_baseline(1.0),
            candidate=_baseline(1.0),
            passed=True,
            checks={"pass_rate_not_lower": True, "no_new_errors": True},
        )
        self.assertEqual(passed["status"], "gate_passed")
        approved = self.store.approve(proposal["id"], canary_percent=10)
        self.assertEqual(approved["status"], "active")
        self.assertEqual(len(self.store.active_entries()), 1)
        # Persisted proposal JSON and markdown.
        self.assertTrue(
            (Path(self.tmp.name) / "proposals" / f"{proposal['id']}.md").is_file(),
        )

        rolled = self.store.rollback(proposal["id"], reason="manual")
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual(self.store.active_entries(), [])
        audit_events = [e["event"] for e in self.store.read_audit()]
        self.assertIn("proposal_created", audit_events)
        self.assertIn("gate_evaluated", audit_events)
        self.assertIn("proposal_approved", audit_events)
        self.assertIn("proposal_rolled_back", audit_events)

    def test_reject(self) -> None:
        proposal = self.store.submit_proposal(
            kind="prompt",
            title="补充提示",
            content="遇到不确定事实时明确说明不确定性。",
        )
        rejected = self.store.reject(proposal["id"], reason="证据不足")
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["reject_reason"], "证据不足")

    def test_render_prompt_additions_and_canary(self) -> None:
        rule = self.store.submit_proposal(
            kind="rule", title="规则", content="先给结论再展开。",
        )
        prompt = self.store.submit_proposal(
            kind="prompt", title="补丁", content="回答保持简洁。",
        )
        self.store.record_gate(
            rule["id"], baseline=_baseline(), candidate=_baseline(),
            passed=True, checks={},
        )
        self.store.record_gate(
            prompt["id"], baseline=_baseline(), candidate=_baseline(),
            passed=True, checks={},
        )
        self.store.approve(rule["id"], canary_percent=100)
        self.store.approve(prompt["id"], canary_percent=10)

        full = self.store.render_prompt_additions(session_id="any")
        self.assertIn("先给结论再展开", full)
        # 10% canary: find a session included and one excluded deterministically.
        included = any(
            "回答保持简洁" in self.store.render_prompt_additions(
                session_id=f"s_{i}",
            )
            for i in range(200)
        )
        excluded = any(
            "回答保持简洁" not in self.store.render_prompt_additions(
                session_id=f"s_{i}",
            )
            for i in range(200)
        )
        self.assertTrue(included)
        self.assertTrue(excluded)
        # Overlay candidate is always included regardless of canary.
        overlay = self.store.render_prompt_additions(
            session_id="s_x",
            extra=[{"id": "candidate", "kind": "rule", "content": "候选 OVERLAY"}],
        )
        self.assertIn("候选 OVERLAY", overlay)

    def test_auto_rollback_degraded(self) -> None:
        proposal = self.store.submit_proposal(
            kind="rule", title="规则", content="规则内容",
        )
        self.store.record_gate(
            proposal["id"], baseline=_baseline(), candidate=_baseline(),
            passed=True, checks={},
        )
        self.store.approve(proposal["id"])
        activated = self.store.get_proposal(proposal["id"])["approved_at"]
        traces = [
            {"trace_id": f"t{i}", "created_at": activated} for i in range(5)
        ]
        feedback = [
            {"trace_id": "t0", "feedback": "corrected"},
            {"trace_id": "t1", "feedback": "reasked"},
            {"trace_id": "t2", "feedback": "corrected"},
            {"trace_id": "t3", "feedback": "accepted"},
            {"trace_id": "t4", "feedback": "corrected"},
        ]
        rolled = self.store.auto_rollback_degraded(
            feedback, traces, min_samples=5, max_bad_ratio=0.5,
        )
        self.assertEqual(rolled, [proposal["id"]])
        self.assertEqual(
            self.store.get_proposal(proposal["id"])["status"], "rolled_back",
        )
        # Healthy feedback does not roll back.
        proposal2 = self.store.submit_proposal(
            kind="rule", title="规则2", content="规则内容2",
        )
        self.store.record_gate(
            proposal2["id"], baseline=_baseline(), candidate=_baseline(),
            passed=True, checks={},
        )
        self.store.approve(proposal2["id"])
        activated2 = self.store.get_proposal(proposal2["id"])["approved_at"]
        traces2 = [
            {"trace_id": f"h{i}", "created_at": activated2} for i in range(5)
        ]
        healthy = [
            {"trace_id": f"h{i}", "feedback": "accepted"} for i in range(5)
        ]
        self.assertEqual(self.store.auto_rollback_degraded(healthy, traces2), [])
        self.assertEqual(len(self.store.active_entries()), 1)


class GateTests(unittest.TestCase):
    def test_gate_decision(self) -> None:
        passed, checks = gate_decision(_baseline(0.8), _baseline(0.9))
        self.assertTrue(passed)
        self.assertTrue(checks["pass_rate_not_lower"])
        passed, checks = gate_decision(_baseline(0.9), _baseline(0.8))
        self.assertFalse(passed)
        self.assertFalse(checks["pass_rate_not_lower"])
        passed, checks = gate_decision(_baseline(1.0, 0), _baseline(1.0, 1))
        self.assertFalse(passed)
        self.assertFalse(checks["no_new_errors"])
        passed, checks = gate_decision(
            _baseline(1.0, 0, judge=0.9),
            _baseline(1.0, 0, judge=0.8),
        )
        self.assertFalse(passed)
        self.assertFalse(checks["judge_pass_rate_not_lower"])


class ReflectionServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(
            Settings(
                data_dir=Path(self.tmp.name),
                dictionary_dir=DEFAULT_DICTIONARY_DIR,
                skills_dir=DEFAULT_SKILLS_DIR,
            ),
        )
        self.runtime.trajectories.record_trace(
            {
                "trace_id": "t1",
                "session_id": "s1",
                "goal": "总结会议纪要",
                "route": {"mode": "simple"},
                "outcome": {"user_feedback": "corrected", "errors": []},
                "cost": {"wall_ms": 100},
                "created_at": "2026-12-23T01:00:00+00:00",
            },
        )
        self.runtime.trajectories.record_feedback(
            "t1", "corrected", correction="不对，要保留行动项",
        )

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_reflection_creates_proposal_with_gate(self) -> None:
        model = FakeChatModel(
            "fake-reflector",
            structured=[
                {
                    "proposals": [
                        {
                            "kind": "rule",
                            "title": "会议纪要保留行动项",
                            "rationale": "用户纠正过一次",
                            "content": "总结会议纪要时保留行动项及其负责人。",
                        },
                    ],
                },
            ],
        )
        calls = []

        async def evaluator(proposal):
            calls.append(proposal["id"])
            return _baseline(1.0), _baseline(1.0)

        service = ReflectionService(
            self.runtime,
            model=model,
            evaluator=evaluator,
            now_fn=lambda: datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc),
        )
        summary = await service.run_once()
        self.assertEqual(summary["new_traces"], 1)
        self.assertEqual(len(summary["created"]), 1)
        self.assertTrue(summary["created"][0]["gate_passed"])
        self.assertEqual(calls, ["p_0001"])
        proposal = self.runtime.evolution.get_proposal("p_0001")
        self.assertEqual(proposal["status"], "gate_passed")
        self.assertIn("行动项", proposal["content"])
        self.assertEqual(len(model.structured_calls), 1)

        # Nothing active until a human approves.
        self.assertEqual(self.runtime.evolution.active_entries(), [])
        self.runtime.evolution.approve("p_0001")
        self.assertIn(
            "行动项",
            self.runtime.evolution.render_prompt_additions(session_id="s1"),
        )

        # Second run without new trajectories is skipped.
        summary2 = await service.run_once()
        self.assertEqual(summary2["skipped_reason"], "no_new_trajectories")
        self.assertEqual(len(model.structured_calls), 1)

    async def test_failed_gate_blocks_approval_and_duplicates_skipped(self) -> None:
        model = FakeChatModel(
            "fake-reflector",
            structured=[
                {
                    "proposals": [
                        {
                            "kind": "rule",
                            "title": "退化改动",
                            "rationale": "测试",
                            "content": "这是一条会降低评测通过率的规则。",
                        },
                    ],
                },
            ],
        )

        async def evaluator(proposal):
            return _baseline(1.0, 0), _baseline(0.5, 1)

        service = ReflectionService(
            self.runtime,
            model=model,
            evaluator=evaluator,
        )
        summary = await service.run_once()
        self.assertFalse(summary["created"][0]["gate_passed"])
        proposal = self.runtime.evolution.get_proposal("p_0001")
        self.assertEqual(proposal["status"], "gate_failed")
        with self.assertRaises(ValueError):
            self.runtime.evolution.approve("p_0001")

    async def test_default_evaluator_restores_overlay(self) -> None:
        from agent.evolution.reflection import default_evaluate

        overlay_seen = []

        async def fake_replay_suite(runtime, **kwargs):
            overlay_seen.append(runtime.evolution_overlay)
            return {"metrics": {"pass_rate": 1.0, "errors": 0}}

        with mock.patch(
            "agent.evals.runner.replay_suite",
            new=fake_replay_suite,
        ):
            baseline, candidate = await default_evaluate(
                self.runtime,
                {"id": "p_x", "kind": "rule", "content": "c"},
                limit=1,
            )
        self.assertEqual(overlay_seen[0], None)
        self.assertEqual(overlay_seen[1][0]["id"], "p_x")
        self.assertIsNone(self.runtime.evolution_overlay)
        self.assertEqual(baseline["pass_rate"], 1.0)
        self.assertEqual(candidate["pass_rate"], 1.0)


class SchedulerTests(unittest.TestCase):
    def test_parse_and_next_run(self) -> None:
        self.assertEqual(parse_reflect_at("18:30"), (18, 30))
        self.assertEqual(parse_reflect_at("bad"), (18, 0))
        scheduler = ReflectionScheduler(
            None,
            reflect_at="18:00",
            enabled=False,
            timezone_label="Asia/Shanghai",
        )
        tz = scheduler._tz()
        morning = datetime(2026, 12, 23, 9, 0, tzinfo=tz)
        evening = datetime(2026, 12, 23, 19, 0, tzinfo=tz)
        self.assertEqual(
            scheduler.next_run_at(morning),
            datetime(2026, 12, 23, 18, 0, tzinfo=tz),
        )
        self.assertEqual(
            scheduler.next_run_at(evening),
            datetime(2026, 12, 24, 18, 0, tzinfo=tz),
        )

    def test_should_catch_up(self) -> None:
        scheduler = ReflectionScheduler(
            None,
            reflect_at="18:00",
            enabled=False,
            timezone_label="Asia/Shanghai",
        )
        tz = scheduler._tz()
        now = datetime(2026, 12, 23, 18, 30, tzinfo=tz)
        self.assertTrue(scheduler.should_catch_up("", now))
        self.assertTrue(
            scheduler.should_catch_up("2026-12-22T18:01:00+08:00", now),
        )
        self.assertFalse(
            scheduler.should_catch_up("2026-12-23T18:01:00+08:00", now),
        )
        before = datetime(2026, 12, 23, 17, 0, tzinfo=tz)
        self.assertFalse(scheduler.should_catch_up("", before))

    def test_thread_runs_catch_up_task(self) -> None:
        fired = threading.Event()
        tz = ReflectionScheduler(None)._tz()

        class FakeReflection:
            def __init__(self) -> None:
                self.calls = 0
                self.runtime = SimpleNamespace(
                    evolution=SimpleNamespace(
                        load_state=lambda: {},
                    ),
                )

            async def run_once(self, *, force: bool = False):
                self.calls += 1
                fired.set()
                return {"ok": True}

        reflection = FakeReflection()
        scheduler = ReflectionScheduler(
            reflection,
            reflect_at="18:00",
            enabled=True,
            timezone_label="Asia/Shanghai",
            now_fn=lambda: datetime(2026, 12, 23, 18, 30, tzinfo=tz),
        )
        scheduler.start()
        try:
            self.assertTrue(fired.wait(timeout=3.0))
            self.assertGreaterEqual(reflection.calls, 1)
        finally:
            scheduler.stop()
        self.assertFalse(scheduler.is_running())


class PromptPatchIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(
            Settings(
                data_dir=Path(self.tmp.name),
                dictionary_dir=DEFAULT_DICTIONARY_DIR,
                skills_dir=DEFAULT_SKILLS_DIR,
            ),
        )
        self.runtime.models = ModelsBundle(
            fast=FakeChatModel("fake-fast"),
            standard=FakeChatModel("fake-standard"),
            strong=FakeChatModel("fake-strong"),
            classifier=FakeChatModel("fake-classifier"),
            prefetch=None,
        )

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_active_rule_is_injected_into_system_prompt(self) -> None:
        proposal = self.runtime.evolution.submit_proposal(
            kind="rule",
            title="先结论",
            content="EVO_RULE_MARKER：回答先给一句话结论。",
        )
        self.runtime.evolution.record_gate(
            proposal["id"],
            baseline=_baseline(),
            candidate=_baseline(),
            passed=True,
            checks={},
        )
        self.runtime.evolution.approve(proposal["id"])
        from agentscope.state import AgentState

        agent = self.runtime.build_agent(
            state=AgentState(session_id="s_prompt"),
        )
        prompt = str(getattr(agent, "_system_prompt", ""))
        self.assertIn("EVO_RULE_MARKER", prompt)
        # Candidate overlay appears only while set.
        self.runtime.evolution_overlay = [
            {"id": "overlay", "kind": "prompt", "content": "OVERLAY_MARKER"},
        ]
        agent2 = self.runtime.build_agent(
            state=AgentState(session_id="s_prompt"),
        )
        self.assertIn("OVERLAY_MARKER", str(getattr(agent2, "_system_prompt", "")))
        self.runtime.evolution_overlay = None


if __name__ == "__main__":
    unittest.main()
