"""
Viewer gate: decides whether commentary polling for a given fixture is
worth the request cost right now.

Defaults to "everyone is being watched" (i.e. behaves like the old poller)
so this ships safely with zero risk of silently losing commentary before
the real viewer signal exists. Once the Rust backend exposes an endpoint
like GET /games/active-viewers (or a Mongo collection tracking open
channel-fixture views), swap RUST_BACKED in as the gate's data source.

This is the highest-leverage volume reduction available, since it's very
likely most in-progress World Cup fixtures at any given moment have zero
active viewers in your app even while the match itself is live.
"""
from __future__ import annotations

import logging
import time
from typing import Callable, Optional

logger = logging.getLogger("worldcup_poller.viewer_gate")

# How long a "viewer active" signal is trusted before being treated as stale
# and re-checked. Keeps the gate from polling a backend endpoint on every
# single tick.
VIEWER_SIGNAL_TTL_SECONDS = 30.0


class ViewerGate:
    """Stub implementation: always reports every fixture as actively
    viewed. Safe default — identical behavior to "poll everything".
    """

    def is_active(self, fixture_id: str) -> bool:
        return True

    def refresh(self) -> None:
        """No-op for the stub. Real implementations should pull fresh
        viewer data here (e.g. one batched call to the Rust backend),
        called once per poller tick rather than once per fixture.
        """
        return


class CachedBackendViewerGate(ViewerGate):
    """Real implementation: periodically calls a fetch function (expected to
    hit something like GET /games/active-viewers on the Rust backend,
    returning a list/set of fixture_ids with at least one open viewer) and
    caches the result for VIEWER_SIGNAL_TTL_SECONDS.

    fetch_active_fixture_ids: Callable[[], set[str]] — your integration
    point. Wire this to whatever the Rust side ends up exposing.

    fail_open: if the fetch call errors, should every fixture be treated
    as active (safe, costs requests) or none (saves requests, risks gaps)?
    Defaults to fail-open since a missed viewer signal silently dropping
    live commentary for real users is worse than a wasted poll.
    """

    def __init__(
        self,
        fetch_active_fixture_ids: Callable[[], set],
        ttl_seconds: float = VIEWER_SIGNAL_TTL_SECONDS,
        fail_open: bool = True,
    ):
        self._fetch = fetch_active_fixture_ids
        self._ttl = ttl_seconds
        self._fail_open = fail_open
        self._cached_ids: set = set()
        self._last_refresh: float = 0.0
        self._last_fetch_failed = False

    def refresh(self) -> None:
        now = time.monotonic()
        if now - self._last_refresh < self._ttl:
            return
        try:
            self._cached_ids = set(self._fetch())
            self._last_fetch_failed = False
        except Exception as exc:
            logger.warning("Viewer signal fetch failed, fail_open=%s: %s", self._fail_open, exc)
            self._last_fetch_failed = True
        finally:
            self._last_refresh = now

    def is_active(self, fixture_id: str) -> bool:
        if self._last_fetch_failed and self._fail_open:
            return True
        if self._last_fetch_failed and not self._fail_open:
            return False
        return fixture_id in self._cached_ids
