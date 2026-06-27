"""
Sofascore data source.

Pure responsibility: given an identity (session) and a Sofascore event_id,
fetch one type of data and return parsed JSON or raise. No scheduling, no
backoff, no breaker logic lives here — that's the poller's job. This
module should be swappable/testable in isolation.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from identity import Identity

logger = logging.getLogger("worldcup_poller.sofascore")

BASE_URL = "https://www.sofascore.com"
API_BASE = "https://api.sofascore.com/api/v1"

REQUEST_TIMEOUT_SECONDS = 12


class SofascoreError(Exception):
    """Raised for any non-200 or malformed response. Carries status_code
    so callers (the poller) can decide breaker/backoff behavior.
    """
    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


def _common_headers(event_id: str) -> dict:
    """Headers that matter beyond impersonation: a believable Referer
    pointing at the actual match page is often the difference between a
    200 and a 403 on data endpoints, separate from volume-based bans.
    """
    return {
        "Referer": f"{BASE_URL}/football/match/x/{event_id}",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": BASE_URL,
    }


def _get_json(identity: Identity, url: str, event_id: str) -> Any:
    resp = identity.session.get(
        url, headers=_common_headers(event_id), timeout=REQUEST_TIMEOUT_SECONDS
    )
    if resp.status_code != 200:
        raise SofascoreError(
            f"GET {url} returned {resp.status_code}", status_code=resp.status_code
        )
    try:
        return resp.json()
    except Exception as exc:
        raise SofascoreError(f"GET {url} returned non-JSON body: {exc}") from exc


def fetch_commentary(identity: Identity, event_id: str) -> list[dict]:
    """Returns a list of commentary entries, newest typically first."""
    data = _get_json(identity, f"{API_BASE}/event/{event_id}/comments", event_id)
    return data.get("comments", [])


def fetch_live_score(identity: Identity, event_id: str) -> dict:
    data = _get_json(identity, f"{API_BASE}/event/{event_id}", event_id)
    return data.get("event", {})


def fetch_lineups(identity: Identity, event_id: str) -> dict:
    return _get_json(identity, f"{API_BASE}/event/{event_id}/lineups", event_id)


def fetch_statistics(identity: Identity, event_id: str) -> dict:
    return _get_json(identity, f"{API_BASE}/event/{event_id}/statistics", event_id)


def fetch_scheduled_events(identity: Identity, date_str: str) -> list[dict]:
    """date_str must be 'YYYY-MM-DD'. Returns Sofascore's raw event objects
    for that date across ALL tournaments — caller filters down to the
    World Cup tournament/category. Each event already contains its own
    Sofascore id, so fixture discovery and event_id resolution happen in
    a single call rather than two separate steps.
    """
    data = _get_json(
        identity,
        f"{API_BASE}/sport/football/scheduled-events/{date_str}",
        event_id="schedule",
    )
    return data.get("events", [])


def resolve_event_id(identity: Identity, home_team: str, away_team: str) -> Optional[str]:
    """Resolve a Sofascore event_id from team names via search. Used once
    per fixture (cached in Mongo afterward as preferred_commentary_source
    metadata) rather than on every poll.
    """
    query = f"{home_team} {away_team}"
    data = _get_json(
        identity,
        f"{API_BASE}/search/all?q={query}",
        event_id="search",
    )
    results = data.get("results", [])
    for result in results:
        entity = result.get("entity", {})
        if result.get("type") == "event":
            return str(entity.get("id"))
    logger.warning("No Sofascore event_id resolved for %s vs %s", home_team, away_team)
    return None
