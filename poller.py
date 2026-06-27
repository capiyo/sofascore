"""
Core poller: runs independent async polling loops per (fixture, endpoint)
pair, each on its own cadence, each protected by its own circuit breaker
entry, with a global request-spacing floor and a viewer gate in front of
the most expensive endpoint (commentary).

This replaces a single shared queue/interval with per-endpoint scheduling,
which is the structural fix for the original problem: commentary's high
volume was sharing a budget with everything else and tripping Sofascore's
detection on its own.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

import config
from breaker import CircuitBreaker
from forwarder import (
    forward_commentary,
    forward_lineups,
    forward_live_update,
    forward_statistics,
)
from identity import Identity, IdentityProvider, SingleIdentityProvider, warm_up
from mongo_store import FixtureStore
from sources import sofascore
from viewer_gate import ViewerGate

logger = logging.getLogger("worldcup_poller.poller")


class GlobalRateLimiter:
    """Floor under everything: no two outbound Sofascore requests, for ANY
    fixture or endpoint, happen closer together than this. This is the
    safety net that protects against per-endpoint cadences accidentally
    summing to something too aggressive when many fixtures are live at once.
    """

    def __init__(self, min_spacing_seconds: float):
        self._min_spacing = min_spacing_seconds
        self._lock = asyncio.Lock()
        self._last_request_at: float = 0.0

    async def wait_turn(self) -> None:
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_request_at
            if elapsed < self._min_spacing:
                await asyncio.sleep(self._min_spacing - elapsed)
            self._last_request_at = time.monotonic()


class WorldCupPoller:
    def __init__(
        self,
        store: FixtureStore,
        identity_provider: Optional[IdentityProvider] = None,
        viewer_gate: Optional[ViewerGate] = None,
        cfg: config.PollerConfig = config.DEFAULT_CONFIG,
    ):
        self._store = store
        self._identity_provider = identity_provider or SingleIdentityProvider()
        self._viewer_gate = viewer_gate or ViewerGate()  # stub default: always active
        self._cfg = cfg
        self._breaker = CircuitBreaker(cfg.breaker)
        self._limiter = GlobalRateLimiter(cfg.global_min_request_spacing_seconds)
        self._commentary_semaphore = asyncio.Semaphore(cfg.max_concurrent_commentary_fixtures)
        self._tasks: list[asyncio.Task] = []
        self._running = False

    # -- identity / warm-up -------------------------------------------------

    async def _ensure_warmed_up(self, identity: Identity) -> bool:
        if identity.warmed_up:
            return True
        # warm_up does a blocking request via curl_cffi; run off the event loop
        return await asyncio.to_thread(warm_up, identity)

    # -- per-endpoint poll loops ---------------------------------------------

    async def _poll_commentary_loop(self, match_id: str, event_id: str) -> None:
        endpoint = "commentary"
        cadence = self._cfg.cadence.commentary
        while self._running:
            self._viewer_gate.refresh()
            if not self._viewer_gate.is_active(match_id):
                # Nobody's watching — skip this tick entirely, don't even
                # spend the request. Re-check next tick at normal cadence.
                await asyncio.sleep(cadence.sleep_duration())
                continue

            if not self._breaker.can_poll(match_id, endpoint):
                await asyncio.sleep(cadence.sleep_duration())
                continue

            async with self._commentary_semaphore:
                identity = self._identity_provider.get_identity()
                if not await self._ensure_warmed_up(identity):
                    self._breaker.record_failure(match_id, endpoint, status_code=None)
                    await asyncio.sleep(cadence.sleep_duration())
                    continue

                await self._limiter.wait_turn()
                try:
                    comments = await asyncio.to_thread(
                        sofascore.fetch_commentary, identity, event_id
                    )
                    self._breaker.record_success(match_id, endpoint)
                    self._identity_provider.report_success(identity)
                    if comments:
                        forward_commentary(match_id, comments)
                        self._store.record_last_comment_id(
                            match_id, comments[0].get("id")
                        )
                except sofascore.SofascoreError as exc:
                    logger.warning("Commentary fetch failed for %s: %s", match_id, exc)
                    self._breaker.record_failure(match_id, endpoint, exc.status_code)
                    self._identity_provider.report_failure(identity, exc.status_code)

            await asyncio.sleep(cadence.sleep_duration())

    async def _poll_live_score_loop(self, match_id: str, event_id: str) -> None:
        endpoint = "live_score"
        cadence = self._cfg.cadence.live_score
        while self._running:
            if not self._breaker.can_poll(match_id, endpoint):
                await asyncio.sleep(cadence.sleep_duration())
                continue

            identity = self._identity_provider.get_identity()
            if not await self._ensure_warmed_up(identity):
                self._breaker.record_failure(match_id, endpoint, status_code=None)
                await asyncio.sleep(cadence.sleep_duration())
                continue

            await self._limiter.wait_turn()
            try:
                event_data = await asyncio.to_thread(
                    sofascore.fetch_live_score, identity, event_id
                )
                self._breaker.record_success(match_id, endpoint)
                self._identity_provider.report_success(identity)
                if event_data:
                    forward_live_update(match_id, event_data)
            except sofascore.SofascoreError as exc:
                logger.warning("Live score fetch failed for %s: %s", match_id, exc)
                self._breaker.record_failure(match_id, endpoint, exc.status_code)
                self._identity_provider.report_failure(identity, exc.status_code)

            await asyncio.sleep(cadence.sleep_duration())

    async def _poll_lineups_loop(self, match_id: str, event_id: str) -> None:
        endpoint = "lineups"
        cadence = self._cfg.cadence.lineups
        while self._running:
            if not self._breaker.can_poll(match_id, endpoint):
                await asyncio.sleep(cadence.sleep_duration())
                continue

            identity = self._identity_provider.get_identity()
            if not await self._ensure_warmed_up(identity):
                self._breaker.record_failure(match_id, endpoint, status_code=None)
                await asyncio.sleep(cadence.sleep_duration())
                continue

            await self._limiter.wait_turn()
            try:
                lineups = await asyncio.to_thread(
                    sofascore.fetch_lineups, identity, event_id
                )
                self._breaker.record_success(match_id, endpoint)
                self._identity_provider.report_success(identity)
                if lineups:
                    forward_lineups(match_id, lineups)
            except sofascore.SofascoreError as exc:
                logger.warning("Lineups fetch failed for %s: %s", match_id, exc)
                self._breaker.record_failure(match_id, endpoint, exc.status_code)
                self._identity_provider.report_failure(identity, exc.status_code)

            await asyncio.sleep(cadence.sleep_duration())

    async def _poll_statistics_loop(self, match_id: str, event_id: str) -> None:
        endpoint = "statistics"
        cadence = self._cfg.cadence.statistics
        while self._running:
            if not self._breaker.can_poll(match_id, endpoint):
                await asyncio.sleep(cadence.sleep_duration())
                continue

            identity = self._identity_provider.get_identity()
            if not await self._ensure_warmed_up(identity):
                self._breaker.record_failure(match_id, endpoint, status_code=None)
                await asyncio.sleep(cadence.sleep_duration())
                continue

            await self._limiter.wait_turn()
            try:
                stats = await asyncio.to_thread(
                    sofascore.fetch_statistics, identity, event_id
                )
                self._breaker.record_success(match_id, endpoint)
                self._identity_provider.report_success(identity)
                if stats:
                    forward_statistics(match_id, stats)
            except sofascore.SofascoreError as exc:
                logger.warning("Statistics fetch failed for %s: %s", match_id, exc)
                self._breaker.record_failure(match_id, endpoint, exc.status_code)
                self._identity_provider.report_failure(identity, exc.status_code)

            await asyncio.sleep(cadence.sleep_duration())

    # -- fixture lifecycle ----------------------------------------------------

    def _start_fixture_tasks(self, match_id: str, event_id: str) -> None:
        self._tasks.append(asyncio.create_task(self._poll_commentary_loop(match_id, event_id)))
        self._tasks.append(asyncio.create_task(self._poll_live_score_loop(match_id, event_id)))
        self._tasks.append(asyncio.create_task(self._poll_lineups_loop(match_id, event_id)))
        self._tasks.append(asyncio.create_task(self._poll_statistics_loop(match_id, event_id)))
        logger.info("Started polling tasks for %s (sofascore event_id=%s)", match_id, event_id)

    async def _discover_and_start_fixtures(self) -> None:
        """Scans Mongo for in-progress fixtures lacking an active poll loop
        and starts them. Run periodically from run_forever().
        """
        started_match_ids = {
            t.get_name() for t in self._tasks if not t.done()
        }
        for fixture in self._store.get_in_progress_fixtures():
            match_id = fixture.get("match_id")
            if not match_id or match_id in started_match_ids:
                continue
            event_id = fixture.get("sofascore_event_id") or self._store.get_sofascore_event_id(match_id)
            if not event_id:
                logger.warning(
                    "Fixture %s has no sofascore_event_id yet; skipping until resolved", match_id
                )
                continue
            self._start_fixture_tasks(match_id, event_id)

    async def run_forever(self, discovery_interval_seconds: float = 60.0) -> None:
        self._running = True
        logger.info("WorldCupPoller starting")
        try:
            while self._running:
                await self._discover_and_start_fixtures()
                await asyncio.sleep(discovery_interval_seconds)
        finally:
            self._running = False
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def stop(self) -> None:
        self._running = False

    def health_snapshot(self) -> dict:
        return {
            "active_tasks": len([t for t in self._tasks if not t.done()]),
            "breaker_status": self._breaker.status_snapshot(),
        }
