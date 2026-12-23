# -*- coding: utf-8 -*-
"""Tests for P5: self-written SubAgents, safeguards, dashboard and feedback eval."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agent.agent_factory import ModelsBundle, Runtime
from agent.config import DEFAULT_DICTIONARY_DIR, DEFAULT_SKILLS_DIR, Settings
from agent.evolution import EvolutionStore, ReflectionService
from agent.evolution.dashboard import build_dashboard
from agent.evolution.subagent_proposals import (
    EvolvedSubAgent,
    load_active_subagents,
    submit_subagent_proposal,
    validate_subagent_manifest,
)
from agent.evolution.tool_proposals import set_published_enabled
from agent.session import SessionManager
from agent.subagent.config.base import SubAgentError
from tests.fakes import FakeChatModel


def _valid_kwargs(name: str = "contract_reviewer", **overrides):
    kwargs = {
        "name": name,
        "title": "合同审阅助手",
        "description": "面向合同条款审阅与风险提示的专业子 Agent",
        "system_prompt": (
            "你是合同审阅子 Agent。先用 Skill 查看 knowledge 技能，"
            "再按需调用工具分析合同条款，输出风险点与依据。"
        ),
        "skills": ["knowledge"],
        "capabilities": ["合同条款审阅", "风险提示"],
        "model_tier": "standard",
        "max_iters": 6,
        "max_runtime_seconds": 60,
        "max_calls_per_session": 5,
        "rationale": "用户反复需要合同条款级审阅",
    }
    kwargs.update(overrides)
    return kwargs


class SubAgentProposalStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = EvolutionStore(Path(self.tmp.name) / "evolution")
        self.store.auto_disable_threshold = 3

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_validation_rules(self) -> None:
        base = {
            "name": "valid_name",
            "title": "t",
            "description": "d",
            "system_prompt": "这是一个足够长的子 Agent 系统提示词。",
            "skills": ["knowledge"],
            "capabilities": [],
            "model_tier": "standard",
            "max_iters": 6,
            "max_runtime_seconds": 90,
            "max_calls_per_session": 5,
        }
        self.assertEqual(validate_subagent_manifest(base), [])
        self.assertTrue(
            validate_subagent_manifest({**base, "name": "knowledge"}),
        )
        self.assertTrue(
            validate_subagent_manifest({**base, "skills": ["evil_skill"]}),
        )
        self.assertTrue(
            validate_subagent_manifest({**base, "mcps": [{"url": "x"}]}),
        )
        self.assertTrue(
            validate_subagent_manifest({**base, "max_iters": 99}),
        )
        self.assertTrue(
            validate_subagent_manifest({**base, "model_tier": "ultra"}),
        )

    def test_submit_approve_publish_rollback(self) -> None:
        proposal = submit_subagent_proposal(self.store, **_valid_kwargs())
        self.assertEqual(proposal["kind"], "subagent")
        self.assertEqual(proposal["status"], "gate_passed")
        self.assertEqual(proposal["gate"]["candidate"]["subagent_name"], "contract_reviewer")

        approved = self.store.approve(proposal["id"])
        self.assertEqual(approved["status"], "active")
        manifest_path = (
            self.store.root
            / "published"
            / "subagents"
            / "contract_reviewer"
            / "manifest.json"
        )
        self.assertTrue(manifest_path.is_file())
        agents = load_active_subagents(self.store)
        self.assertEqual([a.name for a in agents], ["contract_reviewer"])
        self.assertIsInstance(agents[0], EvolvedSubAgent)
        self.assertEqual(agents[0].origin, "evolved")
        self.assertEqual(agents[0].config.skills, ("knowledge",))
        self.assertEqual(agents[0].config.max_iters, 6)
        self.assertEqual(
            agents[0].config.tool_scripts,
            (("knowledge", "agent.tools.knowledge:build_knowledge_tools"),),
        )
        info = agents[0].info()
        self.assertEqual(info["origin"], "evolved")
        self.assertEqual(info["proposal_id"], proposal["id"])

        # Toggle disable/enable.
        toggled = set_published_enabled(self.store, proposal["id"], False)
        self.assertTrue(toggled["disabled"])
        self.assertEqual(load_active_subagents(self.store), [])
        set_published_enabled(self.store, proposal["id"], True)
        self.assertEqual(len(load_active_subagents(self.store)), 1)

        # Rollback.
        rolled = self.store.rollback(proposal["id"])
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual(load_active_subagents(self.store), [])

    def test_reserved_name_and_bad_skill_blocked(self) -> None:
        bad = submit_subagent_proposal(
            self.store,
            **_valid_kwargs(name="knowledge"),
        )
        self.assertEqual(bad["status"], "gate_failed")
        with self.assertRaises(ValueError):
            self.store.approve(bad["id"])

        bad_skill = submit_subagent_proposal(
            self.store,
            **_valid_kwargs(name="weird_agent", skills=["nonexistent"]),
        )
        self.assertEqual(bad_skill["status"], "gate_failed")

    def test_auto_disable_after_consecutive_failures(self) -> None:
        proposal = submit_subagent_proposal(self.store, **_valid_kwargs())
        self.store.approve(proposal["id"])
        for i in range(2):
            entry = self.store.record_published_subagent_result(
                proposal["id"], ok=False, error=f"err{i}",
            )
            self.assertEqual(entry["status"], "active")
            self.assertFalse(entry["auto_disabled"])
        entry = self.store.record_published_subagent_result(
            proposal["id"], ok=False, error="err2",
        )
        self.assertTrue(entry["auto_disabled"])
        self.assertEqual(entry["status"], "disabled")
        self.assertEqual(load_active_subagents(self.store), [])
        self.assertTrue(self.store.get_proposal(proposal["id"])["disabled"])
        events = [e["event"] for e in self.store.read_audit()]
        self.assertIn("subagent_auto_disabled", events)


class EvolvedSubAgentRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(
            Settings(
                data_dir=Path(self.tmp.name),
                dictionary_dir=DEFAULT_DICTIONARY_DIR,
                skills_dir=DEFAULT_SKILLS_DIR,
            ),
        )
        self.classifier = FakeChatModel(
            "fake-classifier",
            structured=[
                {"mode": "simple", "need_search": False, "confidence": 0.9, "reason": "普通"},
            ],
        )
        self.standard = FakeChatModel(
            "fake-standard",
            replies=["合同审阅完成，风险点如下。", "第二个会话完成。", "第三次完成。"],
        )
        self.runtime.models = ModelsBundle(
            fast=FakeChatModel("fake-fast"),
            standard=self.standard,
            strong=FakeChatModel("fake-strong"),
            classifier=self.classifier,
            prefetch=None,
        )
        proposal = submit_subagent_proposal(
            self.runtime.evolution,
            **_valid_kwargs(max_calls_per_session=1, max_runtime_seconds=5),
        )
        self.runtime.evolution.approve(proposal["id"])
        self.proposal_id = proposal["id"]
        self.runtime.refresh_evolved_subagents()

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_runtime_registration_and_execution(self) -> None:
        registry = self.runtime.subagents
        self.assertIn("contract_reviewer", registry.names())
        self.assertEqual(registry.names()[:3], ["knowledge", "drawing", "ppt"])
        agent = registry.get("contract_reviewer")
        self.assertEqual(getattr(agent, "origin", ""), "evolved")
        self.assertIn("origin", agent.info())

        result = await registry.run(
            "contract_reviewer",
            "请审阅这份合同的关键条款",
            runtime=self.runtime,
            session_id="s1",
        )
        self.assertIn("合同审阅完成", result.text)
        self.assertEqual(result.metadata.get("origin"), "evolved")
        self.assertIn("elapsed_ms", result.metadata)
        registry_data = self.runtime.evolution._load_registry()
        entry = registry_data["published_subagents"][0]
        self.assertEqual(entry["success_count"], 1)

        # Per-session call budget enforced.
        with self.assertRaises(SubAgentError) as ctx:
            await registry.run(
                "contract_reviewer",
                "再来一次",
                runtime=self.runtime,
                session_id="s1",
            )
        self.assertIn("调用上限", str(ctx.exception))
        # Another session has its own budget.
        result2 = await registry.run(
            "contract_reviewer",
            "另一个会话的任务",
            runtime=self.runtime,
            session_id="s2",
        )
        self.assertIn("第二个会话完成", result2.text)

        # Evolved agents cannot be recursively delegated by other subagents.
        with self.assertRaises(SubAgentError) as ctx2:
            await registry.run(
                "contract_reviewer",
                "递归尝试",
                runtime=self.runtime,
                session_id="s3",
                depth=1,
            )
        self.assertIn("仅允许由主 Agent 直接调用", str(ctx2.exception))

    async def test_timeout_failures_trigger_auto_disable(self) -> None:
        registry = self.runtime.subagents
        agent = registry.get("contract_reviewer")
        self.assertEqual(self.runtime.evolution.auto_disable_threshold, 3)
        self.assertEqual(agent.max_calls_per_session, 1)
        # Bypass call budget by using a fresh session each attempt.
        async def slow_run(task, context):
            await asyncio.sleep(0.3)

        agent.run = slow_run  # type: ignore[method-assign]
        agent.max_runtime_seconds = 0.05
        for i in range(3):
            with self.assertRaises(SubAgentError) as ctx:
                await registry.run(
                    "contract_reviewer",
                    "慢任务",
                    runtime=self.runtime,
                    session_id=f"slow_{i}",
                )
            self.assertIn("超时", str(ctx.exception))
        entry = self.runtime.evolution._load_registry()["published_subagents"][0]
        self.assertEqual(entry["status"], "disabled")
        self.assertEqual(entry["failure_count"], 3)
        self.runtime.refresh_evolved_subagents()
        self.assertNotIn("contract_reviewer", self.runtime.subagents.names())
        events = [e["event"] for e in self.runtime.evolution.read_audit()]
        self.assertIn("subagent_auto_disabled", events)

    async def test_subagent_call_enters_session_trajectory(self) -> None:
        # Main agent delegates to the evolved subagent; the turn trajectory
        # must contain the subagent_call record.
        from agentscope.message import TextBlock
        from tests.fakes import tool_call

        self.runtime.evolution._load_registry()  # touch
        # Relax call budget for the main-agent flow.
        agent = self.runtime.subagents.get("contract_reviewer")
        agent.max_calls_per_session = 3
        self.standard._replies = [
            [
                TextBlock(text="委派给合同审阅子 Agent。"),
                tool_call(
                    "call_delegate",
                    "subagent_run",
                    {"agent": "contract_reviewer", "task": "审阅合同关键条款"},
                ),
            ],
            "合同审阅完成，风险点如下。",
            "已委派完成，风险点已汇总。",
        ]
        self.classifier._structured = [
            {"mode": "medium", "need_search": False, "confidence": 0.9, "reason": "任务"},
        ]
        manager = SessionManager(self.runtime)
        session = manager.create_session()
        async for _ in session.run_turn("请让子 Agent 审阅合同", []):
            pass
        traces = self.runtime.trajectories.read_traces()
        self.assertTrue(traces)
        calls = traces[-1]["subagent_calls"]
        self.assertTrue(calls)
        self.assertEqual(calls[0]["agent"], "contract_reviewer")
        self.assertTrue(calls[0]["ok"])


class FeedbackEvalAndDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(
            Settings(
                data_dir=Path(self.tmp.name),
                dictionary_dir=DEFAULT_DICTIONARY_DIR,
                skills_dir=DEFAULT_SKILLS_DIR,
            ),
        )
        now = datetime(2026, 12, 23, 2, 0, tzinfo=timezone.utc).isoformat()
        self.runtime.trajectories.record_trace(
            {
                "trace_id": "t1",
                "session_id": "s1",
                "goal": "总结会议纪要",
                "route": {"mode": "simple"},
                "outcome": {"user_feedback": "corrected"},
                "cost": {"wall_ms": 100},
                "created_at": now,
            },
        )
        self.runtime.trajectories.record_feedback(
            "t1",
            "corrected",
            correction="不对，要保留行动项和负责人",
            session_id="s1",
        )
        self.runtime.trajectories.record_feedback(
            "t_other",
            "accepted",
            session_id="s1",
        )

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_failure_cases_feed_back_to_eval_set(self) -> None:
        model = FakeChatModel("fake-reflector", structured=[{"proposals": []}])

        async def evaluator(proposal):
            return {"pass_rate": 1.0, "errors": 0}, {"pass_rate": 1.0, "errors": 0}

        service = ReflectionService(
            self.runtime,
            model=model,
            evaluator=evaluator,
        )
        summary = await service.run_once()
        self.assertIn("fb_t1", summary["feedback_cases_added"])
        eval_path = Path(self.tmp.name) / "evals" / "feedback_cases.jsonl"
        self.assertTrue(eval_path.is_file())
        lines = eval_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        case = json.loads(lines[0])
        self.assertEqual(case["id"], "fb_t1")
        self.assertEqual(case["input"], "总结会议纪要")
        self.assertIn("行动项和负责人", case["rubric"])

        # Re-running does not duplicate the same failure case.
        summary2 = await service.run_once(force=True)
        self.assertEqual(summary2["feedback_cases_added"], [])
        self.assertEqual(
            len(eval_path.read_text(encoding="utf-8").splitlines()),
            1,
        )

    async def test_dashboard_metrics(self) -> None:
        store = self.runtime.evolution
        proposal = submit_subagent_proposal(store, **_valid_kwargs())
        store.approve(proposal["id"])
        store.rollback(proposal["id"], reason="test")
        tool = store.submit_proposal(
            kind="rule", title="规则", content="先给结论。",
        )
        store.record_gate(
            tool["id"],
            baseline={"pass_rate": 1.0, "errors": 0},
            candidate={"pass_rate": 1.0, "errors": 0},
            passed=True,
            checks={},
        )
        store.approve(tool["id"])
        dash = build_dashboard(store, self.runtime.trajectories)
        self.assertEqual(dash["proposals"]["total"], 2)
        self.assertEqual(dash["proposals"]["gate_passed"], 2)
        self.assertEqual(dash["proposals"]["gate_pass_rate"], 1.0)
        self.assertEqual(dash["active"]["rules_and_prompts"], 1)
        self.assertEqual(dash["rollbacks"]["total"], 1)
        self.assertEqual(dash["online"]["total_traces"], 1)
        self.assertEqual(dash["online"]["feedback_counts"]["corrected"], 1)
        self.assertEqual(dash["online"]["feedback_counts"]["accepted"], 1)
        self.assertEqual(dash["online"]["correction_rate"], 0.5)
        self.assertEqual(len(dash["online"]["entries"]), 1)


if __name__ == "__main__":
    unittest.main()
