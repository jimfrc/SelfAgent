# -*- coding: utf-8 -*-
"""Tests for the Bailian decision-model scorer and KB reranking hook."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent.config import Settings
from agent.dictionary import Dictionary
from agent.skills.knowledge.scripts.kb.decision_scorer import (
    BailianDecisionScorer,
    DecisionModelError,
    build_decision_scorer,
)


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self.data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self) -> bytes:
        return self.data


class DecisionScorerTests(unittest.TestCase):
    def test_endpoint_and_payload(self) -> None:
        scorer = BailianDecisionScorer(
            "sk-test",
            workspace_id="ws-123",
            region="cn-beijing",
        )
        self.assertEqual(
            scorer.endpoint,
            "https://ws-123.cn-beijing.maas.aliyuncs.com"
            "/compatible-mode/v1/systemone",
        )
        seen = {}

        def fake_urlopen(request, timeout=None):
            seen["url"] = request.full_url
            seen["auth"] = request.get_header("Authorization")
            seen["payload"] = json.loads(request.data.decode("utf-8"))
            seen["timeout"] = timeout
            answers = {
                key: {"type": "noul", "noul": 0.75 if key == "candidate_0" else 0.25}
                for key in seen["payload"]["questions"]
            }
            return FakeResponse({"answers": answers})

        candidates = [
            {"path": "a.md", "heading": "标题A", "content": "片段A", "relevance": 1.0},
            {"path": "b.md", "heading": "", "content": "片段B", "relevance": 0.5},
        ]
        with mock.patch("agent.skills.knowledge.scripts.kb.decision_scorer.urlopen", side_effect=fake_urlopen):
            scores = scorer.score_evidence("差旅标准是什么", candidates)
        self.assertEqual(scores, [0.75, 0.25])
        self.assertTrue(seen["url"].endswith("/compatible-mode/v1/systemone"))
        self.assertEqual(seen["auth"], "Bearer sk-test")
        self.assertEqual(seen["timeout"], 8.0)
        payload = seen["payload"]
        self.assertEqual(payload["model"], "decision-model")
        self.assertEqual(payload["state"], {"original_question": "差旅标准是什么"})
        self.assertEqual(set(payload["questions"]), {"candidate_0", "candidate_1"})
        question = payload["questions"]["candidate_0"]
        self.assertEqual(question["type"], "noul")
        self.assertEqual(question["instructions"]["candidate_passage"], "片段A")
        self.assertEqual(question["instructions"]["candidate_heading"], "标题A")
        self.assertNotIn("candidate_heading", payload["questions"]["candidate_1"]["instructions"])

    def test_batches_over_sixteen_questions(self) -> None:
        scorer = BailianDecisionScorer("sk-test", endpoint="https://example.test/systemone")
        calls = []

        def fake_urlopen(request, timeout=None):
            payload = json.loads(request.data.decode("utf-8"))
            calls.append(list(payload["questions"]))
            return FakeResponse(
                {
                    "answers": {
                        key: {"type": "noul", "noul": 0.5}
                        for key in payload["questions"]
                    },
                },
            )

        candidates = [
            {"path": "x.md", "heading": "", "content": f"片段{i}"}
            for i in range(17)
        ]
        with mock.patch("agent.skills.knowledge.scripts.kb.decision_scorer.urlopen", side_effect=fake_urlopen):
            scores = scorer.score_evidence("query", candidates)
        self.assertEqual(len(scores), 17)
        self.assertEqual([len(call) for call in calls], [16, 1])

    def test_invalid_answer_raises(self) -> None:
        scorer = BailianDecisionScorer("sk-test", endpoint="https://example.test/systemone")
        with mock.patch(
            "agent.skills.knowledge.scripts.kb.decision_scorer.urlopen",
            return_value=FakeResponse({"answers": {"candidate_0": {"type": "noul", "noul": 2}}}),
        ):
            with self.assertRaises(DecisionModelError):
                scorer.score_evidence(
                    "q",
                    [{"path": "a.md", "heading": "", "content": "x"}],
                )

    def test_build_from_settings(self) -> None:
        disabled = Settings(decision_enabled=False, dashscope_api_key="sk")
        self.assertIsNone(build_decision_scorer(disabled))
        no_key = Settings(dashscope_workspace_id="ws")
        self.assertIsNone(build_decision_scorer(no_key))
        no_workspace = Settings(dashscope_api_key="sk")
        self.assertIsNone(build_decision_scorer(no_workspace))
        configured = Settings(
            dashscope_api_key="sk",
            dashscope_workspace_id="ws",
            decision_region="ap-southeast-1",
        )
        scorer = build_decision_scorer(configured)
        self.assertIsNotNone(scorer)
        self.assertIn("ws.ap-southeast-1.maas.aliyuncs.com", scorer.endpoint)


class FakeScorer:
    def __init__(self, scores_by_marker: dict[str, float], fail: bool = False) -> None:
        self.scores_by_marker = scores_by_marker
        self.fail = fail
        self.calls = []

    def score_evidence(self, query, candidates):
        self.calls.append((query, [c["path"] for c in candidates]))
        if self.fail:
            raise DecisionModelError("boom")
        return [
            self.scores_by_marker.get(candidate["path"], 0.1)
            for candidate in candidates
        ]


class MaterialRerankTests(unittest.TestCase):
    def _build(self, scorer):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name) / "dictionary"
        materials = root / "materials"
        materials.mkdir(parents=True)
        (materials / "a.md").write_text(
            "# 差旅标准\n\n差旅报销住宿每晚六百元。\n",
            encoding="utf-8",
        )
        (materials / "b.md").write_text(
            "# 差旅流程\n\n差旅报销需要先提交审批单，审批通过后财务打款。\n",
            encoding="utf-8",
        )
        return Dictionary(root, decision_scorer=scorer)

    def tearDown(self) -> None:
        tmp = getattr(self, "tmp", None)
        if tmp is not None:
            tmp.cleanup()

    def test_decision_scores_rerank_materials(self) -> None:
        scorer = FakeScorer({"b.md": 0.95, "a.md": 0.15})
        d = self._build(scorer)
        hits = d.lookup("差旅报销流程", category="material", top_k=2)
        self.assertEqual([hit["filename"] for hit in hits], ["b.md", "a.md"])
        self.assertTrue(scorer.calls)
        self.assertEqual(hits[0]["decision_score"], 0.95)
        self.assertGreater(hits[0]["score"], hits[1]["score"])

    def test_decision_failure_falls_back_to_bm25(self) -> None:
        scorer = FakeScorer({}, fail=True)
        d = self._build(scorer)
        hits = d.lookup("差旅报销", category="material", top_k=2)
        self.assertTrue(hits)
        self.assertEqual({hit["filename"] for hit in hits}, {"a.md", "b.md"})
        self.assertNotIn("decision_score", hits[0])


class DecisionSettingsTests(unittest.TestCase):
    def test_from_env_reads_decision_settings(self) -> None:
        env = {
            "DASHSCOPE_API_KEY": "sk-test",
            "DASHSCOPE_WORKSPACE_ID": "ws-test",
            "DASHSCOPE_DECISION_REGION": "cn-hongkong",
            "DASHSCOPE_DECISION_MODEL": "decision-model",
            "AGENT_DECISION_TIMEOUT": "3.5",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            settings = Settings.from_env(env_file=Path("no_such_file.env"))
        self.assertEqual(settings.dashscope_workspace_id, "ws-test")
        self.assertEqual(settings.decision_region, "cn-hongkong")
        self.assertTrue(settings.decision_enabled)
        self.assertEqual(settings.decision_timeout, 3.5)
        summary = settings.public_summary()
        self.assertTrue(summary["decision_model"]["enabled"])
        self.assertNotIn("sk-test", str(summary))


if __name__ == "__main__":
    unittest.main()
