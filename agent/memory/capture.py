# -*- coding: utf-8 -*-
"""Post-turn memory capture: rules for what may enter long-term memory.

Writes are gated: only stable preferences, identity/project facts, explicit
decisions and user corrections are eligible.  External content, model
speculation and secrets are rejected.  Confidence reflects provenance:
user-stated facts become ``active``; inferred candidates stay ``candidate``
until confirmed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .store import MemoryStore

_SENSITIVE_RE = re.compile(
    r"(api[\s_-]?key|secret|password|passwd|密码|密钥|token|sk-[A-Za-z0-9]{8,}|"
    r"身份证|银行卡|信用卡|passport|护照号|手机号|住址)",
    re.IGNORECASE,
)
_EXPLICIT_RE = re.compile(
    r"(请?记住|记一下|记下来|别忘了记住|以后都|以后默认|以后请|以后不要|"
    r"每次都|统一用|统一按|默认用|默认按)",
)
_PREFERENCE_RE = re.compile(
    r"(我喜欢|我不喜欢|我习惯|我偏好|比较喜欢|我希望|我倾向于|我更喜欢|"
    r"讨厌|不要用|别用|不许用|不想看到|回复用|用中文|用英文|语气|格式)",
)
_IDENTITY_RE = re.compile(
    r"(我叫|我是|我的名字|我在.{0,20}(工作|任职|上班)|我负责|我的角色|我的职业|"
    r"我是一名|我从事)",
)
_FACT_DECISION_RE = re.compile(
    r"(我们在|我们公司|我们团队|这个项目|那个项目|这个系列|我的项目|"
    r"决定了|定了|就按|口径是|标准是|上次的结论|上季度|本季度)",
)
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")


@dataclass(frozen=True)
class MemoryCandidate:
    content: str
    type: str = "fact"
    importance: float = 0.5
    confidence: float = 0.6
    source: str = "agent_inferred"
    structured: dict | None = None


def _clean_sentence(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip(" ，,。.!！?？：:")


def _classify_type(sentence: str) -> str:
    if _PREFERENCE_RE.search(sentence) or _EXPLICIT_RE.search(sentence):
        return "preference"
    if _IDENTITY_RE.search(sentence):
        return "fact"
    if _FACT_DECISION_RE.search(sentence):
        return "decision" if "定了" in sentence or "就按" in sentence else "fact"
    return "fact"


def extract_candidates(
    user_text: str,
    *,
    feedback: str = "none",
    correction: str = "",
) -> list[MemoryCandidate]:
    """Rule-based extraction of memory candidates from one user message."""
    candidates: list[MemoryCandidate] = []

    if feedback == "corrected" and correction:
        text = _clean_sentence(correction)
        if text and not _SENSITIVE_RE.search(text):
            candidates.append(
                MemoryCandidate(
                    content=f"用户纠正：{text}"[:200],
                    type="correction",
                    importance=0.7,
                    confidence=0.9,
                    source="user_stated",
                ),
            )

    for raw in _SENTENCE_SPLIT_RE.split(user_text or ""):
        sentence = _clean_sentence(raw)
        if len(sentence) < 4 or len(sentence) > 200:
            continue
        if _SENSITIVE_RE.search(sentence):
            continue
        explicit = bool(_EXPLICIT_RE.search(sentence))
        matches = (
            explicit
            or bool(_PREFERENCE_RE.search(sentence))
            or bool(_IDENTITY_RE.search(sentence))
            or bool(_FACT_DECISION_RE.search(sentence))
        )
        if not matches:
            continue
        # Questions are not stable facts ("你还记得我喜欢什么吗？").
        if sentence.endswith(("?", "？", "吗", "呢")):
            continue
        kind = _classify_type(sentence)
        priority = kind == "preference" or explicit
        candidates.append(
            MemoryCandidate(
                content=sentence[:200],
                type=kind,
                importance=0.7 if priority else 0.5,
                confidence=0.9 if explicit or priority else 0.6,
                source="user_stated" if explicit or priority else "agent_inferred",
            ),
        )

    # Deduplicate within the turn, preserving order.
    seen: set[str] = set()
    unique: list[MemoryCandidate] = []
    for item in candidates:
        key = item.content.lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def capture_turn(
    store: MemoryStore,
    *,
    session_id: str,
    turn_id: str,
    user_text: str,
    feedback: str = "none",
    correction: str = "",
    recalled_ids: list[str] | None = None,
    scope: str = "user:default",
) -> list[dict]:
    """Extract and persist memory candidates for one completed turn."""
    if feedback == "corrected":
        for memory_id in recalled_ids or []:
            store.record_event(
                memory_id,
                "corrected",
                session_id=session_id,
                turn_id=turn_id,
            )
    stored: list[dict] = []
    for candidate in extract_candidates(
        user_text,
        feedback=feedback,
        correction=correction,
    ):
        status = (
            "active"
            if candidate.confidence >= 0.8 and candidate.source == "user_stated"
            else "candidate"
        )
        record = store.add_memory(
            content=candidate.content,
            type=candidate.type,
            scope=scope,
            structured=candidate.structured,
            confidence=candidate.confidence,
            importance=candidate.importance,
            source=candidate.source,
            status=status,
        )
        stored.append(record)
    return stored
