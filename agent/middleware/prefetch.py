# -*- coding: utf-8 -*-
"""FreshnessPrefetchMiddleware: isolated, single-turn freshness injection.

Registered *outside* the router:
``middlewares=[FreshnessPrefetchMiddleware(...), ThinkingRouterMiddleware(...)]``

On ``ReplyStartEvent`` it reads the decision written by the router; when
``need_search`` is true it runs the isolated prefetcher (clean history +
current question only) and stores the resulting ``Brief`` in an in-process
per-reply table keyed by ``(session_id, reply_id)``. ``on_system_prompt``
appends the ``<fresh_info>`` block for that reply only. The brief is never
written into ``AgentState`` and disappears when the reply ends or its TTL
expires.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, AsyncGenerator, Callable
from zoneinfo import ZoneInfo

from agentscope import logger
from agentscope.agent import Agent
from agentscope.event import ReplyEndEvent, ReplyStartEvent
from agentscope.middleware import MiddlewareBase

from ..history import (
    DEFAULT_BUDGET,
    HistoryBudget,
    clean_history,
    current_user_text,
)
from ..prefetch.search_client import (
    Brief,
    FreshnessPrefetcher,
    render_fresh_info_block,
)
from .router import is_resume_input, read_decision


@dataclass
class _BriefEntry:
    brief: Brief
    created_monotonic: float
    history: str = ""
    question: str = ""


class FreshnessPrefetchMiddleware(MiddlewareBase):
    """Inject bounded, isolated freshness summaries into the system prompt."""

    def __init__(
        self,
        prefetcher: FreshnessPrefetcher | None,
        *,
        router_key: str = "ThinkingRouterMiddleware",
        ttl: float = 600.0,
        history_budget: HistoryBudget | None = None,
        now_fn: Callable[[], datetime] | None = None,
        timezone_label: str = "Asia/Shanghai",
    ) -> None:
        self.prefetcher = prefetcher
        self.router_key = router_key
        self.ttl = ttl
        self.history_budget = history_budget or DEFAULT_BUDGET
        self._now_fn = now_fn
        self.timezone_label = timezone_label
        self._briefs: dict[tuple[str, str], _BriefEntry] = {}
        self._warned_unconfigured = False

    # ------------------------------------------------------------------
    # Middleware hooks
    # ------------------------------------------------------------------
    async def on_reply(
        self,
        agent: Agent,
        input_kwargs: dict,
        next_handler: Callable[..., AsyncGenerator],
    ) -> AsyncGenerator:
        inputs = input_kwargs.get("inputs")
        is_resume = is_resume_input(inputs)
        session_id = agent.state.session_id

        # Snapshot clean history/question before next_handler mutates context.
        history = (
            ""
            if is_resume
            else clean_history(agent.state.context, self.history_budget)
        )
        question = "" if is_resume else current_user_text(inputs)

        reply_id: str | None = None
        ended = False
        try:
            if is_resume:
                reply_id = agent.state.reply_id
                await self._ensure_resume_brief(agent, session_id, reply_id)

            async for event in next_handler(**input_kwargs):
                if isinstance(event, ReplyStartEvent) and not is_resume:
                    reply_id = event.reply_id
                    await self._handle_start(
                        agent,
                        event,
                        session_id=session_id,
                        history=history,
                        question=question,
                    )
                elif isinstance(event, ReplyStartEvent) and is_resume:
                    reply_id = event.reply_id
                if isinstance(event, ReplyEndEvent):
                    ended = True
                yield event
        finally:
            if ended and reply_id:
                # Normal completion: drop the per-turn brief. HITL suspension
                # ends the generator without ReplyEndEvent, so the entry is
                # kept for resumption until its TTL expires.
                self._briefs.pop((session_id, reply_id), None)
            self._purge_expired()

    async def on_system_prompt(self, agent: Agent, current_prompt: str) -> str:
        key = (agent.state.session_id, agent.state.reply_id)
        entry = self._briefs.get(key)
        if entry is None:
            return current_prompt
        return current_prompt + "\n\n" + render_fresh_info_block(entry.brief)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    async def _handle_start(
        self,
        agent: Agent,
        event: ReplyStartEvent,
        *,
        session_id: str,
        history: str,
        question: str,
    ) -> None:
        if self.prefetcher is None:
            if not self._warned_unconfigured:
                logger.warning(
                    "FreshnessPrefetchMiddleware is disabled: no prefetch model "
                    "configured (e.g. deepseek provider has no server-side search).",
                )
                self._warned_unconfigured = True
            event.metadata["prefetch"] = {
                "status": "disabled",
                "reason": "unavailable",
            }
            return

        decision = read_decision(agent, self.router_key, event.reply_id)
        if decision is None:
            logger.error(
                "FreshnessPrefetchMiddleware: no router decision for reply %s "
                "(router_key=%r). Check middleware order: "
                "middlewares=[FreshnessPrefetchMiddleware, ThinkingRouterMiddleware]. "
                "Skipping prefetch for this reply.",
                event.reply_id,
                self.router_key,
            )
            event.metadata["prefetch"] = {
                "status": "skipped",
                "reason": "no_router_decision",
            }
            return

        if not decision.get("need_search"):
            event.metadata["prefetch"] = {"status": "disabled"}
            return

        # Each reply prefetches at most once.
        existing = self._get_entry(session_id, event.reply_id)
        if existing is None:
            now = self._now()
            brief = await self.prefetcher.fetch(history, question, now)
            self._put(session_id, event.reply_id, brief, history, question)
        else:
            brief = existing.brief
            self._refresh_timestamp(session_id, event.reply_id)

        event.metadata["prefetch"] = {
            "status": brief.status,
            "latency_ms": brief.elapsed_ms,
            "chars": brief.chars,
            "facts": len(brief.facts),
        }

    async def _ensure_resume_brief(
        self,
        agent: Agent,
        session_id: str,
        reply_id: str,
    ) -> None:
        """Reuse a parked reply's brief on HITL resume; refetch if expired."""
        if self.prefetcher is None:
            return
        decision = read_decision(agent, self.router_key, reply_id)
        if not decision or not decision.get("need_search"):
            self._briefs.pop((session_id, reply_id), None)
            return

        raw = self._briefs.get((session_id, reply_id))
        if raw is not None and not self._is_expired(raw):
            self._refresh_timestamp(session_id, reply_id)
            return
        if raw is None:
            logger.info(
                "FreshnessPrefetchMiddleware: resume for reply %s has no cached brief; skipping",
                reply_id,
            )
            return

        # Expired: refetch with the stored clean inputs of this reply.
        brief = await self.prefetcher.fetch(
            raw.history,
            raw.question,
            self._now(),
        )
        self._put(session_id, reply_id, brief, raw.history, raw.question)

    # ------------------------------------------------------------------
    # Per-turn brief table with TTL
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        if self._now_fn is not None:
            return self._now_fn()
        try:
            return datetime.now(ZoneInfo(self.timezone_label))
        except Exception:
            return datetime.now().astimezone()

    def _is_expired(self, entry: _BriefEntry) -> bool:
        if self.ttl <= 0:
            return True
        return (time.monotonic() - entry.created_monotonic) > self.ttl

    def _purge_expired(self) -> None:
        expired = [k for k, v in self._briefs.items() if self._is_expired(v)]
        for key in expired:
            self._briefs.pop(key, None)

    def _put(
        self,
        session_id: str,
        reply_id: str,
        brief: Brief,
        history: str = "",
        question: str = "",
    ) -> None:
        self._purge_expired()
        self._briefs[(session_id, reply_id)] = _BriefEntry(
            brief=brief,
            created_monotonic=time.monotonic(),
            history=history,
            question=question,
        )

    def _get_entry(self, session_id: str, reply_id: str) -> _BriefEntry | None:
        entry = self._briefs.get((session_id, reply_id))
        if entry is None:
            return None
        if self._is_expired(entry):
            self._briefs.pop((session_id, reply_id), None)
            return None
        return entry

    def _refresh_timestamp(self, session_id: str, reply_id: str) -> None:
        entry = self._briefs.get((session_id, reply_id))
        if entry is not None:
            entry.created_monotonic = time.monotonic()

    def active_brief_count(self) -> int:
        """Number of live brief entries (for tests / observability)."""
        return len(self._briefs)
