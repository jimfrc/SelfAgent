# -*- coding: utf-8 -*-
"""Daily 18:00 reflection scheduler running in a background daemon thread.

The WebUI server starts one ``ReflectionScheduler`` during its lifespan.
It runs an independent task once per local day at ``reflect_at`` (default
18:00) and catches up on startup if the day's run was missed.  Reflection
never activates changes on its own — proposals wait for human approval.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

LOG = logging.getLogger(__name__)


def parse_reflect_at(value: str, default_hour: int = 18, default_minute: int = 0) -> tuple[int, int]:
    text = (value or "").strip()
    if not text:
        return default_hour, default_minute
    try:
        hour_s, minute_s = text.split(":", 1)
        hour = int(hour_s)
        minute = int(minute_s)
    except (ValueError, AttributeError):
        return default_hour, default_minute
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return default_hour, default_minute
    return hour, minute


class ReflectionScheduler:
    """Background daemon thread triggering ``reflection.run_once`` daily."""

    def __init__(
        self,
        reflection: Any | None,
        *,
        reflect_at: str = "18:00",
        enabled: bool = True,
        timezone_label: str = "Asia/Shanghai",
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.reflection = reflection
        self.hour, self.minute = parse_reflect_at(reflect_at)
        self.enabled = bool(enabled and reflection is not None)
        self.timezone_label = timezone_label
        self._now_fn = now_fn
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _tz(self):
        try:
            return ZoneInfo(self.timezone_label)
        except Exception:
            return timezone.utc

    def _now(self) -> datetime:
        if self._now_fn is not None:
            value = self._now_fn()
        else:
            value = datetime.now(self._tz())
        if value.tzinfo is None:
            value = value.replace(tzinfo=self._tz())
        return value.astimezone(self._tz())

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ------------------------------------------------------------------
    # Pure scheduling helpers (unit-testable)
    # ------------------------------------------------------------------
    def target_for_day(self, day: datetime) -> datetime:
        local = day.astimezone(self._tz())
        return local.replace(
            hour=self.hour,
            minute=self.minute,
            second=0,
            microsecond=0,
        )

    def next_run_at(self, now: datetime | None = None) -> datetime:
        current = (now or self._now()).astimezone(self._tz())
        today_target = self.target_for_day(current)
        if current < today_target:
            return today_target
        return today_target + timedelta(days=1)

    def should_catch_up(self, last_run_iso: str, now: datetime | None = None) -> bool:
        """True if today's run time has passed and no run happened today."""
        current = (now or self._now()).astimezone(self._tz())
        today_target = self.target_for_day(current)
        if current < today_target:
            return False
        if not last_run_iso:
            return True
        try:
            last = datetime.fromisoformat(last_run_iso.replace("Z", "+00:00"))
        except ValueError:
            return True
        if last.tzinfo is None:
            last = last.replace(tzinfo=self._tz())
        return last.astimezone(self._tz()).date() < current.date()

    def _last_run_iso(self) -> str:
        if self.reflection is None:
            return ""
        try:
            state = self.reflection.runtime.evolution.load_state()
            return str(state.get("last_reflected_at") or "")
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # Thread control
    # ------------------------------------------------------------------
    def start(self) -> None:
        if not self.enabled or self.is_running():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="reflection-scheduler",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._thread = None

    def _run_reflection(self) -> None:
        if self.reflection is None:
            return
        try:
            result = asyncio.run(self.reflection.run_once())
            LOG.info("reflection task finished: %s", result)
        except Exception:
            LOG.exception("reflection task failed")

    def _loop(self) -> None:
        try:
            if self.should_catch_up(self._last_run_iso()):
                LOG.info("reflection scheduler catching up today's missed run")
                self._run_reflection()
            while not self._stop.is_set():
                now = self._now()
                target = self.next_run_at(now)
                timeout = max(0.1, (target - now).total_seconds())
                if self._stop.wait(timeout):
                    break
                self._run_reflection()
        except Exception:
            LOG.exception("reflection scheduler loop crashed")
