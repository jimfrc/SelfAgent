# -*- coding: utf-8 -*-
"""ThinkingRouterMiddleware: one joint classification per new reply.

On ``ReplyStartEvent`` the middleware classifies the request into
``mode ∈ {simple, medium, complex}`` and ``need_search ∈ {true, false}``,
stores the decision in ``agent.state.middle_context[key][reply_id]`` and
switches ``agent.model`` / ``react_config.max_iters`` for the reply.
Failures degrade to a deterministic heuristic; the original model and
max_iters are always restored in ``finally``.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any, AsyncGenerator, Callable
from zoneinfo import ZoneInfo

from agentscope import logger
from agentscope.agent import Agent
from agentscope.event import (
    ExternalExecutionResultEvent,
    ReplyStartEvent,
    UserConfirmResultEvent,
    UserInterruptEvent,
)
from agentscope.middleware import MiddlewareBase
from agentscope.message import Msg, SystemMsg, UserMsg
from agentscope.model import ChatModelBase

from ..history import (
    DEFAULT_BUDGET,
    HistoryBudget,
    attachment_hint,
    attachment_stats,
    clean_history,
    current_user_text,
)
from .prompts import ROUTER_SYSTEM_PROMPT, build_router_user_content

MODES = ("simple", "medium", "complex")
MODE_RANK = {mode: i for i, mode in enumerate(MODES)}
_TIER_ALIASES = {
    "simple": ("simple", "fast"),
    "medium": ("medium", "standard"),
    "complex": ("complex", "strong"),
}

ROUTER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "mode": {
            "type": "string",
            "enum": list(MODES),
            "description": "任务复杂度档位",
        },
        "need_search": {
            "type": "boolean",
            "description": "是否需要获取最新外部信息（触发时效性预取）",
        },
        "confidence": {
            "type": "number",
            "minimum": 0,
            "maximum": 1,
            "description": "分类置信度 0-1",
        },
        "reason": {
            "type": "string",
            "description": "简短判断依据（仅供日志）",
        },
    },
    "required": ["mode", "need_search", "confidence", "reason"],
}

RESUME_EVENTS = (
    UserConfirmResultEvent,
    UserInterruptEvent,
    ExternalExecutionResultEvent,
)

DEFAULT_MAX_ITERS = {"simple": 3, "medium": 8, "complex": 24}
LOW_CONFIDENCE_THRESHOLD = 0.4


def is_resume_input(inputs: Any) -> bool:
    """True when ``inputs`` is a HITL continuation rather than a new reply."""
    return isinstance(inputs, RESUME_EVENTS)


def read_decision(
    agent: Agent,
    router_key: str,
    reply_id: str,
) -> dict | None:
    """Read the routing decision written by the router for ``reply_id``."""
    table = agent.state.middle_context.get(router_key)
    if not isinstance(table, dict):
        return None
    decision = table.get(reply_id)
    return dict(decision) if isinstance(decision, dict) else None


class ThinkingRouterMiddleware(MiddlewareBase):
    """Route each new reply to a model tier and decide on prefetch."""

    def __init__(
        self,
        classifier: ChatModelBase,
        models: dict[str, ChatModelBase],
        *,
        default_mode: str = "medium",
        timeout: float = 2.5,
        max_iters: dict[str, int] | None = None,
        lexicons: dict[str, list[str]] | None = None,
        history_budget: HistoryBudget | None = None,
        max_decisions_retained: int = 50,
        now_fn: Callable[[], datetime] | None = None,
        timezone_label: str = "Asia/Shanghai",
    ) -> None:
        self.classifier = classifier
        resolved_models: dict[str, ChatModelBase] = {}
        for mode, aliases in _TIER_ALIASES.items():
            for alias in aliases:
                if alias in models and models[alias] is not None:
                    resolved_models[mode] = models[alias]
                    break
        self.models = resolved_models
        self.default_mode = default_mode if default_mode in MODES else "medium"
        self.timeout = timeout
        self.max_iters = {**DEFAULT_MAX_ITERS, **(max_iters or {})}
        if lexicons is None:
            # Default to the shipped dictionary lexicons so the middleware is
            # usable standalone (tests, scripts) and always sees the same
            # word lists as the runtime.
            from ..config import DEFAULT_DICTIONARY_DIR
            from ..dictionary import Dictionary

            lexicons = Dictionary(DEFAULT_DICTIONARY_DIR).lexicons
        self.lexicons = {k: list(v) for k, v in (lexicons or {}).items()}
        self.history_budget = history_budget or DEFAULT_BUDGET
        self.max_decisions_retained = max(1, int(max_decisions_retained))
        self._now_fn = now_fn
        self.timezone_label = timezone_label

    # ------------------------------------------------------------------
    # Middleware hook
    # ------------------------------------------------------------------
    async def on_reply(
        self,
        agent: Agent,
        input_kwargs: dict,
        next_handler: Callable[..., AsyncGenerator],
    ) -> AsyncGenerator:
        inputs = input_kwargs.get("inputs")
        is_resume = is_resume_input(inputs)

        # Snapshot the clean history BEFORE next_handler mutates context.
        history = (
            ""
            if is_resume
            else clean_history(agent.state.context, self.history_budget)
        )
        question = "" if is_resume else current_user_text(inputs)
        attachment_line = "" if is_resume else attachment_hint(inputs)

        key = await self.get_middleware_key()
        original_model = agent.model
        original_max_iters = getattr(agent.react_config, "max_iters", None)

        if is_resume:
            decision = read_decision(agent, key, agent.state.reply_id)
            if decision is not None:
                self._apply_mode(
                    agent,
                    str(decision.get("mode", self.default_mode)),
                    original_model,
                    original_max_iters,
                )

        try:
            async for event in next_handler(**input_kwargs):
                if isinstance(event, ReplyStartEvent) and not is_resume:
                    decision = await self._classify(
                        agent=agent,
                        history=history,
                        question=question,
                        attachment_line=attachment_line,
                        inputs=inputs,
                        router_key=key,
                    )
                    self._save_decision(agent, key, event.reply_id, decision)
                    self._apply_mode(
                        agent,
                        decision["mode"],
                        original_model,
                        original_max_iters,
                    )
                    public = self._public_route(decision)
                    event.metadata["route"] = public
                    self._record_metrics(agent, key, event.reply_id, decision)
                    logger.info(
                        "router reply_id=%s mode=%s need_search=%s confidence=%.2f "
                        "latency_ms=%d degraded=%s classifier=%s",
                        event.reply_id,
                        decision["mode"],
                        decision["need_search"],
                        decision["confidence"],
                        decision["latency_ms"],
                        decision["degraded"],
                        getattr(self.classifier, "model", "?"),
                    )
                yield event
        finally:
            agent.model = original_model
            if original_max_iters is not None:
                agent.react_config.max_iters = original_max_iters

    # ------------------------------------------------------------------
    # Classification
    # ------------------------------------------------------------------
    async def _classify(
        self,
        *,
        agent: Agent,
        history: str,
        question: str,
        attachment_line: str,
        inputs: Any,
        router_key: str,
    ) -> dict:
        started = time.monotonic()
        now = self._now()

        def elapsed_ms() -> int:
            return int((time.monotonic() - started) * 1000)

        stats = attachment_stats(inputs)
        omission = self._has_any(question, self.lexicons.get("omission_triggers"))
        if not question.strip() and not stats["has_attachment"]:
            decision = self._fallback(
                question="",
                history=history,
                inputs=inputs,
                omission=False,
                agent=agent,
                router_key=router_key,
            )
            decision.update(
                {
                    "degraded": True,
                    "reason": "empty_input",
                    "latency_ms": elapsed_ms(),
                },
            )
            return self._finalize_decision(decision, question, stats)

        messages = [
            SystemMsg(name="system", content=ROUTER_SYSTEM_PROMPT),
            UserMsg(
                name="user",
                content=build_router_user_content(
                    history,
                    question,
                    attachment_line,
                    now,
                    self.timezone_label,
                    omission_detected=omission,
                ),
            ),
        ]
        try:
            async with asyncio.timeout(self.timeout):
                res = await self.classifier.generate_structured_output(
                    messages=messages,
                    structured_model=ROUTER_SCHEMA,
                )
            decision = self._validate(getattr(res, "content", None))
            decision.update(
                {
                    "degraded": False,
                    "latency_ms": elapsed_ms(),
                    "classifier": getattr(self.classifier, "model", ""),
                },
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # timeout / network / invalid output
            logger.warning(
                "router classification failed (%s: %s); using heuristic fallback",
                type(exc).__name__,
                str(exc)[:200],
            )
            decision = self._fallback(
                question=question,
                history=history,
                inputs=inputs,
                omission=omission,
                agent=agent,
                router_key=router_key,
            )
            decision.update(
                {
                    "degraded": True,
                    "latency_ms": elapsed_ms(),
                    "classifier": getattr(self.classifier, "model", ""),
                },
            )

        decision["degraded_reason"] = (
            decision.get("reason", "") if decision.get("degraded") else ""
        )
        return self._finalize_decision(decision, question, stats)

    def _validate(self, content: Any) -> dict:
        if not isinstance(content, dict):
            raise ValueError("classifier output is not an object")
        mode = str(content.get("mode", "")).strip().lower()
        if mode not in MODES:
            raise ValueError(f"unknown mode: {mode!r}")
        raw_need = content.get("need_search")
        if isinstance(raw_need, bool):
            need_search = raw_need
        elif isinstance(raw_need, str):
            lowered = raw_need.strip().lower()
            if lowered in ("true", "yes", "1"):
                need_search = True
            elif lowered in ("false", "no", "0"):
                need_search = False
            else:
                raise ValueError(f"invalid need_search: {raw_need!r}")
        else:
            raise ValueError(f"invalid need_search: {raw_need!r}")
        try:
            confidence = float(content.get("confidence", 0.5))
        except (TypeError, ValueError):
            confidence = 0.5
        confidence = max(0.0, min(1.0, confidence))
        reason = str(content.get("reason", "") or "").strip()[:200]
        return {
            "mode": mode,
            "need_search": need_search,
            "confidence": confidence,
            "reason": reason,
        }

    def _finalize_decision(
        self,
        decision: dict,
        question: str,
        stats: dict,
    ) -> dict:
        """Apply deterministic overrides: explicit no-search / search phrases,
        low-confidence conservatism and attachment floors."""
        mode = decision["mode"]
        need_search = bool(decision["need_search"])
        confidence = float(decision.get("confidence", 0.5))
        low_confidence = False

        if self._has_any(question, self.lexicons.get("no_search_phrases")):
            need_search = False
        elif self._has_any(question, self.lexicons.get("explicit_search_requests")):
            need_search = True

        # Low confidence → conservative rule: never fall to the weakest tier.
        if confidence < LOW_CONFIDENCE_THRESHOLD and mode == "simple":
            low_confidence = True
            mode = "medium"

        # Attachment floors.
        if stats["has_attachment"]:
            long_att = bool(stats["has_long_attachment"])
            analysis = self._has_any(
                question,
                self.lexicons.get("analysis_intent_keywords"),
            )
            if long_att:
                if analysis:
                    mode = "complex"
                elif MODE_RANK[mode] < MODE_RANK["medium"]:
                    mode = "medium"
            elif stats["count"] > 0 and question.strip():
                # Any attachment with a real question is at least medium.
                if MODE_RANK[mode] < MODE_RANK["medium"] and analysis:
                    mode = "medium"

        decision = dict(decision)
        decision["mode"] = mode
        decision["need_search"] = need_search
        decision["confidence"] = round(confidence, 3)
        decision["low_confidence"] = low_confidence
        return decision

    def _fallback(
        self,
        *,
        question: str,
        history: str,
        inputs: Any,
        omission: bool,
        agent: Agent,
        router_key: str,
    ) -> dict:
        """Heuristic fallback when classification times out or fails."""
        stats = attachment_stats(inputs)
        lower_q = question.strip()
        analysis = self._has_any(
            lower_q,
            self.lexicons.get("analysis_intent_keywords"),
        )

        # mode
        if stats["has_long_attachment"]:
            mode = "complex" if analysis else "medium"
        elif stats["has_attachment"] and lower_q:
            mode = "complex" if analysis and len(lower_q) > 60 else "medium"
        elif not lower_q:
            mode = self.default_mode
        elif omission:
            previous = self._latest_previous_decision(agent, router_key)
            mode = (
                str(previous.get("mode", self.default_mode))
                if previous and previous.get("mode") in MODES
                else "medium"
            )
        else:
            simple_hint = self._has_any(
                lower_q,
                self.lexicons.get("simple_task_hints"),
            )
            if simple_hint and len(lower_q) <= 30 and not analysis:
                mode = "simple"
            elif analysis and len(lower_q) > 80:
                mode = "complex"
            else:
                mode = self.default_mode

        # need_search
        if self._has_any(lower_q, self.lexicons.get("no_search_phrases")):
            need_search = False
        elif self._has_any(lower_q, self.lexicons.get("explicit_search_requests")):
            need_search = True
        elif self._has_any(lower_q, self.lexicons.get("freshness_keywords")):
            need_search = True
        elif omission:
            previous = self._latest_previous_decision(agent, router_key)
            need_search = bool(previous.get("need_search")) if previous else False
            if need_search and history and not previous:
                need_search = self._has_any(
                    history,
                    self.lexicons.get("freshness_keywords"),
                )
        else:
            need_search = False

        return {
            "mode": mode,
            "need_search": need_search,
            "confidence": 0.3,
            "reason": "heuristic_fallback",
            "degraded": True,
            "low_confidence": False,
        }

    # ------------------------------------------------------------------
    # State helpers
    # ------------------------------------------------------------------
    def _save_decision(
        self,
        agent: Agent,
        key: str,
        reply_id: str,
        decision: dict,
    ) -> None:
        table = agent.state.middle_context.get(key)
        if not isinstance(table, dict):
            table = {}
        table[reply_id] = {
            "mode": decision["mode"],
            "need_search": bool(decision["need_search"]),
            "confidence": float(decision["confidence"]),
            "reason": str(decision.get("reason", ""))[:200],
            "degraded": bool(decision.get("degraded", False)),
            "low_confidence": bool(decision.get("low_confidence", False)),
            "latency_ms": int(decision.get("latency_ms", 0)),
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        # Keep only the most recent N decisions.
        while len(table) > self.max_decisions_retained:
            oldest = next(iter(table))
            table.pop(oldest, None)
        agent.state.middle_context[key] = table

    def _record_metrics(
        self,
        agent: Agent,
        key: str,
        reply_id: str,
        decision: dict,
    ) -> None:
        metrics_key = f"{key}:metrics"
        table = agent.state.middle_context.get(metrics_key)
        if not isinstance(table, dict):
            table = {}
        table[reply_id] = {
            "mode": decision["mode"],
            "need_search": bool(decision["need_search"]),
            "confidence": float(decision["confidence"]),
            "latency_ms": int(decision.get("latency_ms", 0)),
            "degraded": bool(decision.get("degraded", False)),
            "low_confidence": bool(decision.get("low_confidence", False)),
            "classifier": decision.get("classifier", ""),
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        while len(table) > self.max_decisions_retained:
            oldest = next(iter(table))
            table.pop(oldest, None)
        agent.state.middle_context[metrics_key] = table

    def _latest_previous_decision(
        self,
        agent: Agent,
        router_key: str,
    ) -> dict | None:
        table = agent.state.middle_context.get(router_key)
        if not isinstance(table, dict) or not table:
            return None
        last_key = list(table.keys())[-1]
        value = table[last_key]
        return dict(value) if isinstance(value, dict) else None

    def _apply_mode(
        self,
        agent: Agent,
        mode: str,
        original_model: ChatModelBase,
        original_max_iters: int | None,
    ) -> None:
        model = self.models.get(mode, original_model)
        agent.model = model
        iters = self.max_iters.get(mode)
        if iters is not None and original_max_iters is not None:
            agent.react_config.max_iters = int(iters)

    def _public_route(self, decision: dict) -> dict:
        tier_map = {"simple": "fast", "medium": "standard", "complex": "strong"}
        return {
            "mode": decision["mode"],
            "need_search": bool(decision["need_search"]),
            "confidence": round(float(decision["confidence"]), 2),
            "tier": tier_map.get(decision["mode"], "standard"),
            "degraded": bool(decision.get("degraded", False)),
            "low_confidence": bool(decision.get("low_confidence", False)),
            "latency_ms": int(decision.get("latency_ms", 0)),
            "model": getattr(self.models.get(decision["mode"]), "model", ""),
        }

    # ------------------------------------------------------------------
    # Misc
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        if self._now_fn is not None:
            return self._now_fn()
        try:
            return datetime.now(ZoneInfo(self.timezone_label))
        except Exception:
            return datetime.now().astimezone()

    @staticmethod
    def _has_any(text: str, words: list[str] | tuple[str, ...] | None) -> bool:
        if not text or not words:
            return False
        lowered = text.lower()
        return any(word and word.lower() in lowered for word in words)
