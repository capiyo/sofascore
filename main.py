"""
Entry point for the World Cup live poller.

Usage:
    python main.py
(MONGO_URI and FANCLASH_API are read from .env in this folder via
python-dotenv — see .env.example. Real values already exist in your
project's .env; this just needs to find it.)

This wires the default (safe) configuration:
  - SingleIdentityProvider (one curl_cffi session, no proxy rotation)
  - ViewerGate stub (defaults every fixture to "actively viewed" — same
    behavior as polling everything, until you wire CachedBackendViewerGate)
  - Per-endpoint cadence + circuit breaker from config.DEFAULT_CONFIG

To add proxy rotation later:
    from identity import RotatingProxyIdentityProvider
    identity_provider = RotatingProxyIdentityProvider(["http://user:pass@host:port", ...])

To wire the real viewer signal later:
    NOTE: GET /api/games/active-viewers does NOT currently exist in your
    Axum router (routes/games.rs) — you need to add this route and a
    handler before this example works. Once it exists:

    from viewer_gate import CachedBackendViewerGate
    import requests
    def fetch_active_fixture_ids():
        resp = requests.get(f"{config.FANCLASH_API}/games/active-viewers", timeout=5)
        resp.raise_for_status()
        return set(resp.json()["match_ids"])
    viewer_gate = CachedBackendViewerGate(fetch_active_fixture_ids)
"""
from __future__ import annotations

# Force IPv4 before any network library is imported.
# On Windows, pymongo's SRV DNS lookup leaves the resolver in a state where
# curl_cffi hangs waiting for IPv6 to time out before falling back to IPv4.
import os
os.environ.setdefault("CURL_IPRESOLVE", "1")

import asyncio
import logging
import signal
import sys

from dotenv import load_dotenv

import config
from mongo_store import FixtureStore
from poller import WorldCupPoller

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("worldcup_poller.main")


async def main() -> None:
    mongo_uri = os.environ.get("MONGO_URI")
    if not mongo_uri:
        logger.error("MONGO_URI environment variable is required")
        sys.exit(1)

    fanclash_api = os.environ.get("FANCLASH_API")
    if fanclash_api:
        config.FANCLASH_API = fanclash_api
    else:
        logger.warning(
            "FANCLASH_API not set; forwarder will use default %s", config.FANCLASH_API
        )

    store = FixtureStore(mongo_uri)
    poller = WorldCupPoller(store=store)

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _handle_signal() -> None:
        logger.info("Shutdown signal received")
        poller.stop()
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_signal)
        except (NotImplementedError, AttributeError):
            # Windows dev environment fallback
            pass

    poll_task = asyncio.create_task(poller.run_forever())

    try:
        await poll_task
    except asyncio.CancelledError:
        pass
    finally:
        store.close()
        logger.info("Poller stopped cleanly")


if __name__ == "__main__":
    asyncio.run(main())