# -*- coding: utf-8 -*-
"""Isolated judge client for RSI evaluation (Grsai ``gpt-6.2-sol``).

The judge must never be reachable from agent tools; it is only used by
offline evaluation / reflection jobs.  The API follows the Grsai docs
(https://qmy27nhsd9.apifox.cn/452418916e) using an OpenAI-compatible
``/chat/completions`` request; the base URL can be overridden with
``GRSAI_BASE_URL``.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable

import httpx

JUDGE_SYSTEM_PROMPT = """你是一个严格的离线评测判官，只负责给候选回答打分。
只输出 JSON，不要输出任何额外文字：
{"score": 0到1之间的小数, "passed": true或false, "reason": "不超过80字的评分依据"}
判分规则：完全满足 rubric 给高分；遗漏关键点或违反禁止事项扣分；不因篇幅长而加分。"""


class JudgeError(RuntimeError):
    """Raised when the judge model cannot be called or returns garbage."""


def parse_judge_payload(text: str) -> dict[str, Any]:
    """Parse lenient JSON from the judge model, returning score/passed/reason."""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    data: Any = None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match:
            try:
                data = json.loads(match.group(0))
            except json.JSONDecodeError:
                data = None
    if not isinstance(data, dict):
        raise JudgeError(f"判官返回的不是 JSON: {raw[:200]}")
    try:
        score = float(data.get("score", 0.0))
    except (TypeError, ValueError):
        score = 0.0
    score = max(0.0, min(1.0, score))
    passed_raw = data.get("passed")
    if isinstance(passed_raw, bool):
        passed = passed_raw
    elif isinstance(passed_raw, str):
        passed = passed_raw.strip().lower() in {"true", "yes", "1", "pass"}
    else:
        passed = score >= 0.6
    return {
        "score": round(score, 4),
        "passed": passed,
        "reason": str(data.get("reason") or "")[:200],
    }


class JudgeClient:
    """Thin synchronous client for the Grsai judge model."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.grsai.com/v1/chat/completions",
        model: str = "gpt-6.2-sol",
        timeout: float = 30.0,
        post_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.base_url = self._normalize_url(base_url)
        self.model = model
        self.timeout = timeout
        self._post_fn = post_fn

    @staticmethod
    def _normalize_url(url: str) -> str:
        value = (url or "").strip().rstrip("/")
        if not value:
            value = "https://api.grsai.com/v1"
        if value.endswith("/chat/completions"):
            return value
        return value + "/chat/completions"

    @classmethod
    def from_settings(cls, settings: Any) -> "JudgeClient | None":
        key = getattr(settings, "grsai_api_key", "")
        if not key:
            return None
        return cls(
            key,
            base_url=getattr(
                settings,
                "grsai_base_url",
                "https://api.grsai.com/v1/chat/completions",
            ),
            model=getattr(settings, "grsai_judge_model", "gpt-6.2-sol"),
        )

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def score_answer(
        self,
        *,
        rubric: str,
        user_input: str,
        answer: str,
    ) -> dict[str, Any]:
        if not self.available:
            raise JudgeError("未配置 GRSAI_API_KEY，无法调用判官模型")
        payload = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"【任务】\n{user_input}\n\n"
                        f"【评分标准 rubric】\n{rubric}\n\n"
                        f"【候选回答】\n{answer}"
                    ),
                },
            ],
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        try:
            if self._post_fn is not None:
                response = self._post_fn(
                    self.base_url,
                    headers=headers,
                    json=payload,
                    timeout=self.timeout,
                )
            else:
                response = httpx.post(
                    self.base_url,
                    headers=headers,
                    json=payload,
                    timeout=self.timeout,
                )
            response.raise_for_status()
            data = response.json()
        except Exception as exc:
            raise JudgeError(
                f"判官模型调用失败: {type(exc).__name__}: {str(exc)[:200]}",
            ) from exc
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise JudgeError(f"判官响应格式异常: {str(data)[:200]}") from exc
        return parse_judge_payload(str(content))
