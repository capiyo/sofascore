"""
Circuit breaker, keyed per (fixture, endpoint).

This is the single most important fix relative to the old poller: a 403
on commentary for fixture X must not affect lineups for fixture X, or
commentary for fixture Y — but it MUST immediately stop further commentary
polls for fixture X until backoff clears. Continuing to poll through a
flagged window is almost certainly what turned soft rate-limit flags into
the permanent IP ban.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from config import CircuitBreakerConfig

logger = logging.getLogger("worldcup_poller.breaker")


class BreakerState(Enum):
    CLOSED = "closed"        # normal polling
    OPEN = "open"            # backing off, not polling
    EXHAUSTED = "exhausted"  # too many consecutive failures, needs manual reset


@dataclass
class BreakerEntry:
    state: BreakerState = BreakerState.CLOSED
    consecutive_failures: int = 0
    current_backoff_seconds: float = 0.0
    opened_at: Optional[float] = None


class CircuitBreaker:
    """One breaker instance tracks every (fixture_id, endpoint_name) pair."""

    def __init__(self, config: CircuitBreakerConfig):
        self._config = config
        self._entries: dict[tuple[str, str], BreakerEntry] = {}

    def _key(self, fixture_id: str, endpoint: str) -> tuple[str, str]:
        return (fixture_id, endpoint)

    def can_poll(self, fixture_id: str, endpoint: str) -> bool:
        entry = self._entries.get(self._key(fixture_id, endpoint))
        if entry is None or entry.state == BreakerState.CLOSED:
            return True
        if entry.state == BreakerState.EXHAUSTED:
            return False
        # OPEN: check if backoff window has elapsed
        if entry.opened_at is not None and (
            time.monotonic() - entry.opened_at >= entry.current_backoff_seconds
        ):
            logger.info(
                "Breaker for %s/%s entering half-open retry after %.0fs backoff",
                fixture_id, endpoint, entry.current_backoff_seconds,
            )
            return True
        return False

    def record_success(self, fixture_id: str, endpoint: str) -> None:
        key = self._key(fixture_id, endpoint)
        entry = self._entries.get(key)
        if entry is None:
            return
        entry.state = BreakerState.CLOSED
        entry.consecutive_failures = 0
        entry.current_backoff_seconds = 0.0
        entry.opened_at = None

    def record_failure(self, fixture_id: str, endpoint: str, status_code: Optional[int]) -> None:
        key = self._key(fixture_id, endpoint)
        entry = self._entries.setdefault(key, BreakerEntry())
        entry.consecutive_failures += 1

        if entry.consecutive_failures >= self._config.max_consecutive_failures:
            entry.state = BreakerState.EXHAUSTED
            logger.error(
                "Breaker for %s/%s EXHAUSTED after %d consecutive failures "
                "(last status=%s). Will not retry until process restart or manual reset.",
                fixture_id, endpoint, entry.consecutive_failures, status_code,
            )
            return

        entry.state = BreakerState.OPEN
        if entry.current_backoff_seconds <= 0:
            entry.current_backoff_seconds = self._config.initial_backoff_seconds
        else:
            entry.current_backoff_seconds = min(
                entry.current_backoff_seconds * self._config.backoff_multiplier,
                self._config.max_backoff_seconds,
            )
        entry.opened_at = time.monotonic()
        logger.warning(
            "Breaker for %s/%s OPEN (failure #%d, status=%s). Backing off %.0fs.",
            fixture_id, endpoint, entry.consecutive_failures, status_code,
            entry.current_backoff_seconds,
        )

    def reset(self, fixture_id: str, endpoint: str) -> None:
        """Manual reset, e.g. via an admin action if you've confirmed the
        underlying ban has cleared."""
        self._entries.pop(self._key(fixture_id, endpoint), None)

    def status_snapshot(self) -> dict:
        """For health checks / debugging — what's open or exhausted right now."""
        return {
            f"{fid}:{ep}": {
                "state": entry.state.value,
                "consecutive_failures": entry.consecutive_failures,
                "backoff_seconds": round(entry.current_backoff_seconds, 1),
            }
            for (fid, ep), entry in self._entries.items()
            if entry.state != BreakerState.CLOSED
        }
