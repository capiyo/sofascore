"""
MongoDB access for the poller. Matches your existing data model:
database `clashdb`, collection `fixtures`, match_id format `wc26_{af_fixture_id}`.

Kept thin deliberately — this module's only job is reading which fixtures
need polling and persisting per-fixture poller state (like which Sofascore
event_id maps to which fixture, and the preferred_commentary_source).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from pymongo import MongoClient
from pymongo.collection import Collection

import config

logger = logging.getLogger("worldcup_poller.mongo")


class FixtureStore:
    def __init__(self, mongo_uri: str):
        self._client = MongoClient(mongo_uri)
        self._collection: Collection = self._client[config.MONGO_DB][config.MONGO_COLLECTION]

    def get_in_progress_fixtures(self) -> list[dict[str, Any]]:
        """Fixtures currently live, needing commentary/score polling.
        Adjust the status field/values to match however your scraper
        currently marks an in-progress fixture in `clashdb.fixtures`.
        """
        return list(self._collection.find({"status": "in_progress"}))

    def upsert_fixture(
        self,
        match_id: str,
        sofascore_event_id: str,
        home_team: str,
        away_team: str,
        kickoff_utc: datetime,
        status: str,
        tournament_id: int,
    ) -> None:
        """Used by scraper.py during fixture discovery. Upserts on match_id
        so re-running the scraper (e.g. via cron every few minutes) is safe
        and idempotent — it won't duplicate fixtures or clobber poller-owned
        fields like last_comment_id.
        """
        self._collection.update_one(
            {"match_id": match_id},
            {
                "$set": {
                    "match_id": match_id,
                    "sofascore_event_id": sofascore_event_id,
                    "home_team": home_team,
                    "away_team": away_team,
                    "kickoff_utc": kickoff_utc,
                    "status": status,
                    "tournament_id": tournament_id,
                    "preferred_commentary_source": "sofascore",
                    "last_scraped_at": datetime.now(timezone.utc),
                },
                "$setOnInsert": {"created_at": datetime.now(timezone.utc)},
            },
            upsert=True,
        )

    def get_sofascore_event_id(self, match_id: str) -> Optional[str]:
        doc = self._collection.find_one(
            {"match_id": match_id}, {"sofascore_event_id": 1}
        )
        return doc.get("sofascore_event_id") if doc else None

    def set_sofascore_event_id(self, match_id: str, event_id: str) -> None:
        self._collection.update_one(
            {"match_id": match_id},
            {"$set": {"sofascore_event_id": event_id, "preferred_commentary_source": "sofascore"}},
            upsert=False,
        )

    def record_last_comment_id(self, match_id: str, comment_id: Any) -> None:
        """Track the newest comment ID seen, so future enhancements can do
        delta-only forwarding instead of re-sending the full comment list
        every poll (reduces payload size to your own backend, separate
        concern from Sofascore request volume).
        """
        self._collection.update_one(
            {"match_id": match_id},
            {"$set": {
                "last_comment_id": comment_id,
                "last_polled_at": datetime.now(timezone.utc),
            }},
        )

    def close(self) -> None:
        self._client.close()
