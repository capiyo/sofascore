"""
Standalone World Cup fixture scraper.

Run once per invocation (cron it — every 5-10 minutes is plenty).
Reads MONGO_URI and FANCLASH_API from .env in this folder.
"""
from __future__ import annotations

# Force IPv4 before any network library is imported.
# On Windows, pymongo's SRV DNS lookup leaves the resolver in a state where
# curl_cffi hangs waiting for IPv6 to time out before falling back to IPv4.
import os
os.environ.setdefault("CURL_IPRESOLVE", "1")

import logging
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

from dotenv import load_dotenv

import config
from identity import SingleIdentityProvider, warm_up
from mongo_store import FixtureStore
from sources import sofascore

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("worldcup_poller.scraper")

ASSUMED_MAX_MATCH_DURATION = timedelta(hours=3)
DATE_WINDOW_DAYS = 1


def compute_match_id(sofascore_event_id: str) -> str:
    return f"{config.MATCH_ID_PREFIX}_{sofascore_event_id}"


def compute_status(kickoff_utc: datetime, now_utc: datetime) -> str:
    if now_utc < kickoff_utc:
        return "upcoming"
    elapsed = now_utc - kickoff_utc
    if elapsed <= ASSUMED_MAX_MATCH_DURATION:
        return "in_progress"
    return "finished"


def _is_world_cup_event(event: dict) -> bool:
    tournament = event.get("tournament", {})
    unique_tournament = tournament.get("uniqueTournament", {})
    return unique_tournament.get("id") == config.WC_TOURNAMENT_ID


def _extract_team_name(event: dict, side: str) -> str:
    return event.get(side, {}).get("name", "Unknown")


def _extract_kickoff_utc(event: dict) -> Optional[datetime]:
    ts = event.get("startTimestamp")
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def scrape_world_cup_fixtures(store: FixtureStore) -> int:
    identity_provider = SingleIdentityProvider()
    identity = identity_provider.get_identity()

    if not warm_up(identity):
        logger.error("Warm-up failed; aborting this scrape run")
        raise RuntimeError("Sofascore warm-up failed")

    now_utc = datetime.now(timezone.utc)
    dates_to_check = [
        (now_utc + timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in range(-DATE_WINDOW_DAYS, DATE_WINDOW_DAYS + 1)
    ]

    all_world_cup_events: list[dict] = []
    any_succeeded = False

    for date_str in dates_to_check:
        try:
            events = sofascore.fetch_scheduled_events(identity, date_str)
            identity_provider.report_success(identity)
            any_succeeded = True
        except sofascore.SofascoreError as exc:
            logger.warning("Failed to fetch scheduled-events for %s: %s", date_str, exc)
            identity_provider.report_failure(identity, exc.status_code)
            continue

        wc_events = [e for e in events if _is_world_cup_event(e)]
        logger.info("%s: %d total events, %d World Cup", date_str, len(events), len(wc_events))
        all_world_cup_events.extend(wc_events)

    if not any_succeeded:
        raise RuntimeError("All scheduled-events fetches failed; Sofascore may be blocking this IP")

    upserted = 0
    for event in all_world_cup_events:
        sofascore_event_id = str(event.get("id", ""))
        kickoff_utc = _extract_kickoff_utc(event)
        if not sofascore_event_id or kickoff_utc is None:
            logger.warning("Skipping malformed event (missing id or startTimestamp): %s", event)
            continue

        match_id = compute_match_id(sofascore_event_id)
        status = compute_status(kickoff_utc, now_utc)
        home_team = _extract_team_name(event, "homeTeam")
        away_team = _extract_team_name(event, "awayTeam")

        store.upsert_fixture(
            match_id=match_id,
            sofascore_event_id=sofascore_event_id,
            home_team=home_team,
            away_team=away_team,
            kickoff_utc=kickoff_utc,
            status=status,
            tournament_id=config.WC_TOURNAMENT_ID,
        )
        upserted += 1
        logger.info(
            "Upserted %s: %s vs %s (status=%s, kickoff=%s)",
            match_id, home_team, away_team, status, kickoff_utc.isoformat(),
        )

    return upserted


def main() -> None:
    mongo_uri = os.environ.get("MONGO_URI")
    if not mongo_uri:
        logger.error("MONGO_URI environment variable is required")
        sys.exit(1)

    store = FixtureStore(mongo_uri)
    try:
        count = scrape_world_cup_fixtures(store)
        logger.info("Scrape complete: %d fixtures upserted", count)
    except RuntimeError as exc:
        logger.error("Scrape failed: %s", exc)
        sys.exit(1)
    finally:
        store.close()


if __name__ == "__main__":
    main()