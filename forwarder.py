"""
Forwards parsed match data to the Rust/Axum backend. Kept separate from
the Sofascore source module deliberately: a failure to reach your own
backend (Render cold start, deploy in progress, etc.) is a completely
different failure mode than a Sofascore 403, and should never trip the
Sofascore circuit breaker or be confused with it in logs.
"""
from __future__ import annotations

import logging
from typing import Any

import requests as plain_requests  # backend is yours, no impersonation needed

import config

logger = logging.getLogger("worldcup_poller.forwarder")

REQUEST_TIMEOUT_SECONDS = 10


class ForwardError(Exception):
    pass


def _post(path: str, payload: dict[str, Any]) -> None:
    url = f"{config.FANCLASH_API}{path}"
    try:
        resp = plain_requests.post(url, json=payload, timeout=REQUEST_TIMEOUT_SECONDS)
        if resp.status_code >= 400:
            raise ForwardError(f"POST {url} -> {resp.status_code}: {resp.text[:200]}")
    except plain_requests.RequestException as exc:
        # Render free tier: stale deploys / cold starts are expected
        # occasionally. Log and swallow so one backend hiccup doesn't crash
        # the whole poller process — the next tick will retry naturally.
        logger.warning("Forward to %s failed (backend may be cold-starting): %s", url, exc)


def forward_live_update(match_id: str, live_score_payload: dict) -> None:
    _post(config.ENDPOINT_LIVE_UPDATE, {"match_id": match_id, "data": live_score_payload})


def forward_commentary(match_id: str, comments: list[dict]) -> None:
    _post(config.ENDPOINT_COMMENTARY, {"match_id": match_id, "comments": comments})


def forward_lineups(match_id: str, lineups_payload: dict) -> None:
    _post(config.ENDPOINT_LINEUPS, {"match_id": match_id, "data": lineups_payload})


def forward_statistics(match_id: str, stats_payload: dict) -> None:
    _post(config.ENDPOINT_STATISTICS, {"match_id": match_id, "data": stats_payload})
