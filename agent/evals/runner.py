# -*- coding: utf-8 -*-
"""Offline-replayable evaluation runner (P0).

Supported suites (``evals/<suite>.jsonl``):

* ``golden``  end-to-end tasks: run the main agent with a fresh state and
  score the answer structurally (``must_include`` / ``must_not_include`` /
  length) plus an optional LLM judge rubric.
* ``memory``  rule-based memory extraction: check what would be stored for a
  user message (type, required/forbidden substrings).

Reports are written to ``data/evals/reports/<timestamp>.json``.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentscope.message import TextBlock, UserMsg
from agentscope.state import AgentState

from ..memory.capture import extract_candidates

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_EVALS_DIR = PROJECT_ROOT / "evals"


class EvalNotConfigured(RuntimeError):
    """Raised when a golden suite is replayed without model credentials."""


SUITE_FILES = {
    "golden": "golden_tasks.jsonl",
    "memory": "memory_cases.jsonl",
    "feedback": "feedback_cases.jsonl",
}


def load_cases(
    suite: str,
    evals_dir: Path | None = None,
) -> list[dict[str, Any]]:
    root = Path(evals_dir) if evals_dir is not None else DEFAULT_EVALS_DIR
    if suite.endswith(".jsonl"):
        path = root / suite
    else:
        path = root / SUITE_FILES.get(suite, f"{suite}.jsonl")
    if not path.is_file():
        raise FileNotFoundError(f"评测集不存在: {path}")
    cases: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        item = json.loads(line)
        if isinstance(item, dict):
            cases.append(item)
    return cases


def structural_score(case: dict[str, Any], answer: str) -> dict[str, Any]:
    """Deterministic checks on a candidate answer."""
    text = answer or ""
    lowered = text.lower()
    checks: dict[str, bool] = {}

    for needle in case.get("must_include") or []:
        checks[f"include:{needle}"] = str(needle).lower() in lowered
    must_any = case.get("must_include_any") or []
    if must_any:
        checks["include_any"] = any(
            str(needle).lower() in lowered for needle in must_any
        )
    for needle in case.get("must_not_include") or []:
        checks[f"exclude:{needle}"] = str(needle).lower() not in lowered
    if case.get("min_chars"):
        checks["min_chars"] = len(text.strip()) >= int(case["min_chars"])
    if case.get("max_chars"):
        checks["max_chars"] = len(text.strip()) <= int(case["max_chars"])

    return {
        "passed": all(checks.values()) if checks else bool(text.strip()),
        "checks": checks,
    }


def _extract_reply_text(msg: Any) -> str:
    parts = []
    for block in getattr(msg, "content", None) or []:
        if isinstance(block, TextBlock) and block.text:
            parts.append(block.text)
    return "\n".join(parts).strip()


async def generate_answer(runtime: Any, case: dict[str, Any]) -> str:
    if not runtime.configured:
        raise EvalNotConfigured(runtime.model_error or "模型未配置")
    agent = runtime.build_agent(
        state=AgentState(session_id=f"eval_{case.get('id', 'case')}"),
    )
    msg = await agent.reply(
        UserMsg(name="user", content=str(case.get("input") or "")),
    )
    return _extract_reply_text(msg)


async def run_golden_case(
    runtime: Any,
    case: dict[str, Any],
    *,
    judge: Any | None = None,
    use_judge: bool = True,
    answer: str | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    result: dict[str, Any] = {
        "id": case.get("id"),
        "weight": float(case.get("weight", 1.0) or 1.0),
        "passed": False,
        "error": None,
        "structural": None,
        "judge": None,
    }
    try:
        text = answer if answer is not None else await generate_answer(runtime, case)
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return result

    structural = structural_score(case, text)
    result["structural"] = structural
    judge_result: dict[str, Any] | None = None
    if use_judge and case.get("rubric") and judge is not None:
        try:
            judge_result = judge.score_answer(
                rubric=str(case["rubric"]),
                user_input=str(case.get("input") or ""),
                answer=text,
            )
            result["judge"] = judge_result
        except Exception as exc:
            result["judge"] = {"error": f"{type(exc).__name__}: {exc}"}
    result["answer_preview"] = text[:1500]
    result["answer_chars"] = len(text)
    passed = structural["passed"]
    if result.get("judge") and "passed" in (result["judge"] or {}):
        passed = passed and bool(result["judge"]["passed"])
    result["passed"] = passed
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return result


def _write_report(report: dict[str, Any], report_dir: Path) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = report_dir / f"{report['suite']}_{stamp}.json"
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    report["report_path"] = str(path)
    return path


def replay_memory_suite(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Replay memory-extraction cases (offline, no model calls)."""
    results = []
    for case in cases:
        candidates = extract_candidates(
            str(case.get("input") or ""),
            feedback=str(case.get("feedback") or "none"),
            correction=str(case.get("correction") or ""),
        )
        texts = [c.content for c in candidates]
        types = [c.type for c in candidates]
        checks: dict[str, bool] = {}
        expect_types = case.get("expect_types") or []
        if expect_types:
            checks["types"] = any(t in types for t in expect_types)
        for needle in case.get("expect_contains") or []:
            checks["contains:" + needle] = any(
                str(needle) in text for text in texts
            )
        for needle in case.get("expect_not_contains") or []:
            checks["not_contains:" + needle] = all(
                str(needle) not in text for text in texts
            )
        if case.get("expect_empty"):
            checks["empty"] = not candidates
        passed = all(checks.values()) if checks else True
        results.append(
            {
                "id": case.get("id"),
                "weight": float(case.get("weight", 1.0) or 1.0),
                "passed": passed,
                "checks": checks,
                "candidates": [
                    {"type": c.type, "content": c.content, "confidence": c.confidence}
                    for c in candidates
                ],
            },
        )
    total = len(results)
    passed_count = sum(1 for r in results if r["passed"])
    return {
        "suite": "memory",
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "metrics": {
            "total": total,
            "passed": passed_count,
            "pass_rate": round(passed_count / total, 4) if total else 0.0,
            "errors": 0,
        },
        "results": results,
    }


async def replay_suite(
    runtime: Any,
    *,
    suite: str = "golden",
    evals_dir: Path | None = None,
    report_dir: Path | None = None,
    limit: int = 0,
    use_judge: bool = True,
    judge: Any | None = None,
) -> dict[str, Any]:
    """Replay one evaluation suite and persist a report."""
    if suite == "feedback" and evals_dir is None:
        evals_dir = runtime.settings.data_dir / "evals"
    cases = load_cases(suite, evals_dir)
    if limit and limit > 0:
        cases = cases[:limit]
    started = time.monotonic()

    if suite == "memory":
        report = replay_memory_suite(cases)
    else:
        results = []
        for case in cases:
            results.append(
                await run_golden_case(
                    runtime,
                    case,
                    judge=judge,
                    use_judge=use_judge,
                ),
            )
        total = len(results)
        passed_count = sum(1 for r in results if r["passed"])
        errors = sum(1 for r in results if r.get("error"))
        judged = [r for r in results if r.get("judge") and "passed" in r["judge"]]
        report = {
            "suite": suite,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "metrics": {
                "total": total,
                "passed": passed_count,
                "pass_rate": round(passed_count / total, 4) if total else 0.0,
                "errors": errors,
                "judged": len(judged),
                "judge_pass_rate": (
                    round(
                        sum(1 for r in judged if r["judge"]["passed"]) / len(judged),
                        4,
                    )
                    if judged
                    else None
                ),
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "avg_answer_chars": (
                    round(
                        sum(int(r.get("answer_chars") or 0) for r in results) / total,
                        1,
                    )
                    if total
                    else 0
                ),
            },
            "results": results,
        }
    report["runtime"] = {
        "judge_model": getattr(judge, "model", None),
        "judge_used": judge is not None and use_judge,
    }
    out_dir = (
        Path(report_dir)
        if report_dir is not None
        else runtime.settings.data_dir / "evals" / "reports"
    )
    _write_report(report, out_dir)
    return report
