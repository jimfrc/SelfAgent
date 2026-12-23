# -*- coding: utf-8 -*-
"""Tests for the evaluation runner and judge client."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from agent.evals import (
    JudgeClient,
    JudgeError,
    load_cases,
    parse_judge_payload,
    replay_memory_suite,
    replay_suite,
    run_golden_case,
    structural_score,
)


class StructuralScoreTests(unittest.TestCase):
    def test_pass_and_fail(self) -> None:
        case = {
            "must_include": ["25"],
            "must_not_include": ["错误"],
            "min_chars": 2,
        }
        self.assertTrue(structural_score(case, "答案是 25")["passed"])
        self.assertFalse(structural_score(case, "答案是 24")["passed"])
        self.assertFalse(structural_score(case, "错误 25")["passed"])
        any_case = {"must_include_any": ["毛利", "利润"]}
        self.assertTrue(structural_score(any_case, "毛利率是比例")["passed"])
        self.assertFalse(structural_score(any_case, "无法回答")["passed"])


class JudgeTests(unittest.TestCase):
    def test_parse_judge_payload(self) -> None:
        parsed = parse_judge_payload(
            '```json\n{"score": 0.9, "passed": true, "reason": "完整"}\n```',
        )
        self.assertEqual(parsed["score"], 0.9)
        self.assertTrue(parsed["passed"])
        with self.assertRaises(JudgeError):
            parse_judge_payload("完全不是 JSON")

    def test_client_posts_and_parses(self) -> None:
        captured = {}

        def fake_post(url, headers, json, timeout):
            captured.update({"url": url, "headers": headers, "payload": json})
            request = httpx.Request("POST", url)
            return httpx.Response(
                200,
                request=request,
                json={
                    "choices": [
                        {"message": {"content": '{"score": 1, "passed": true, "reason": "好"}'}},
                    ],
                },
            )

        client = JudgeClient(
            "test-key",
            base_url="https://example.invalid/v1",
            model="gpt-6.2-sol",
            post_fn=fake_post,
        )
        result = client.score_answer(rubric="完整", user_input="问题", answer="回答")
        self.assertTrue(result["passed"])
        self.assertEqual(captured["url"], "https://example.invalid/v1/chat/completions")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(captured["payload"]["model"], "gpt-6.2-sol")

    def test_unavailable_without_key(self) -> None:
        client = JudgeClient("")
        self.assertFalse(client.available)
        with self.assertRaises(JudgeError):
            client.score_answer(rubric="r", user_input="q", answer="a")


class ReplayTests(unittest.IsolatedAsyncioTestCase):
    def test_memory_suite_cases_pass(self) -> None:
        cases = load_cases("memory")
        report = replay_memory_suite(cases)
        self.assertGreaterEqual(report["metrics"]["total"], 10)
        failed = [r["id"] for r in report["results"] if not r["passed"]]
        self.assertEqual(failed, [], f"failed memory cases: {failed}")

    async def test_golden_case_with_injected_answer(self) -> None:
        case = {"id": "x1", "input": "3 的平方加 4 的平方", "must_include": ["25"]}
        result = await run_golden_case(
            runtime=SimpleNamespace(configured=False),
            case=case,
            answer="答案等于 25",
            use_judge=False,
        )
        self.assertTrue(result["passed"])
        result = await run_golden_case(
            runtime=SimpleNamespace(configured=False),
            case=case,
            answer="答案等于 24",
            use_judge=False,
        )
        self.assertFalse(result["passed"])

    async def test_replay_suite_writes_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = SimpleNamespace(
                settings=SimpleNamespace(data_dir=Path(tmp)),
            )
            report = await replay_suite(
                runtime,
                suite="memory",
                use_judge=False,
            )
            self.assertTrue(Path(report["report_path"]).is_file())
            self.assertEqual(report["metrics"]["pass_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
