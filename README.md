# World Cup Poller — Rewrite Notes

## Why this exists

The old `worldcup_poller.py` used one shared queue/interval across all
Sofascore endpoints. Commentary polling (the highest-volume endpoint) was
sharing a request budget with lineups/stats/score, which meant:

1. Commentary's volume alone was enough to trip Sofascore's IP-ban detection.
2. Once flagged, the poller kept hammering through the flagged window
   (no breaker), turning a soft flag into a permanent ban.
3. A fresh IP hit the same pattern and got banned again just as fast.

This rewrite fixes the **pattern**, not just the symptom. Swapping IPs
without fixing cadence/backoff would just repeat the cycle — which is
exactly what was happening.

## What changed

| Old | New |
|---|---|
| One shared interval for all endpoints | Independent cadence per endpoint (`config.py`) |
| Fixed interval | Jittered (±30–40%) — no fixed-period signature |
| No backoff on failure | Per-(fixture, endpoint) circuit breaker with exponential backoff |
| Kept polling through bans | Breaker opens immediately on first 403, stops that specific poll loop |
| Polled every in-progress fixture equally | Viewer gate hook in front of commentary (stub defaults open — same as old behavior until wired) |
| IP/session hardcoded | Pluggable `IdentityProvider` — proxy rotation is a constructor swap, not a rewrite |

## File map

- `scraper.py` — **fixture discovery, run via cron** (not a long-running process). Fetches Sofascore's `scheduled-events` for today ±1 day, filters to the World Cup (`uniqueTournament.id == 16`), computes our own `status` (`upcoming`/`in_progress`/`finished`) purely from kickoff time vs. wall-clock now — does not trust Sofascore's own `status.type` — and upserts into `clashdb.fixtures`. Fixture + `sofascore_event_id` come from the same Sofascore object, so there's no separate resolution step.
- `config.py` — all tunables: cadence per endpoint, breaker thresholds, concurrency caps, World Cup tournament ID
- `identity.py` — `SingleIdentityProvider` (current default) and `RotatingProxyIdentityProvider` (future option, not wired)
- `breaker.py` — circuit breaker, keyed per `(fixture_id, endpoint)`
- `viewer_gate.py` — `ViewerGate` stub (always active) and `CachedBackendViewerGate` (real implementation, needs wiring)
- `sources/sofascore.py` — pure HTTP fetch functions, no scheduling logic
- `forwarder.py` — POSTs to your Rust backend (`/games/live-update`, `/games/commentary`, `/games/lineups`, `/games/statistics`)
- `mongo_store.py` — reads/writes `clashdb.fixtures`; `upsert_fixture` (used by scraper.py) and `get_in_progress_fixtures`/`record_last_comment_id` (used by poller.py)
- `poller.py` — the scheduler: one async loop per (fixture, endpoint), global rate limiter floor, commentary concurrency cap. Reads fixtures `scraper.py` already wrote — does not discover fixtures itself.
- `main.py` — entry point for `poller.py`, env var wiring

## How scraper.py and poller.py relate

These are two separate processes with two separate run models:

- **`scraper.py`**: run once, exit, cron it (every 5–10 min is plenty — kickoff times don't change that often). Cheap: one scan of `scheduled-events` across 3 dates, filtered down to ~dozens of World Cup matches at most.
- **`poller.py`** (via `main.py`): long-running. Every 60s it re-reads `clashdb.fixtures` for anything `scraper.py` marked `in_progress`, and starts/maintains the 4 per-endpoint polling loops (commentary/score/lineups/stats) for each.

If `scraper.py` isn't running (or its cron is broken), `poller.py` will just find nothing new — there's no fallback path, so make sure both are actually deployed and scheduled, not just `poller.py`.

## Status semantics — deliberately not Sofascore's

`scraper.py` computes `status` purely from `kickoff_utc` vs. `now`:
- `upcoming` — kickoff hasn't happened yet
- `in_progress` — kickoff has passed, within `ASSUMED_MAX_MATCH_DURATION` (3 hours, covers extra time/penalties safely)
- `finished` — more than 3 hours past kickoff

This is intentionally independent of Sofascore's own `status.type` field (which does exist in the response, e.g. `"inprogress"`/`"finished"`) — your own status drives `poller.py`'s discovery query, so a Sofascore data quirk on their status field can't silently stop your polling.

## Environment variables

Both `scraper.py` and `main.py` load a `.env` file in this folder via `python-dotenv`. Use your existing keys — no renaming needed:

```
MONGO_URI=mongodb+srv://...
FANCLASH_API=https://clash-api-m5mr.onrender.com/api
```

`FANCLASH_API` already includes `/api`. The endpoint constants in `config.py` (`ENDPOINT_LIVE_UPDATE` etc.) are `/games/...`, matching how `main.rs` nests the games router at `/api/games` — concatenating the two gives the correct full path (`/api/games/live-update`) without doubling `/api`.

## Two things YOU need to wire before this fully matches your intent

**1. Viewer gate (biggest remaining lever on volume) — endpoint doesn't exist yet.**
`ViewerGate` currently ships as a stub that reports every fixture as actively viewed (identical behavior to the old poller — safe to deploy today). To wire the real signal, you need a `GET /api/games/active-viewers` route in `routes/games.rs` plus a handler — **this does not exist in your current router** (checked against the `games::routes()` you shared: no `active-viewers` route is registered). You'd add something like:

```rust
.route("/active-viewers", get(games::get_active_viewer_fixtures))
```

returning fixture IDs with at least one open channel/WebSocket connection. Once that exists, wire it in `main.py`:

```python
from viewer_gate import CachedBackendViewerGate
import requests

def fetch_active_fixture_ids():
    resp = requests.get(f"{config.FANCLASH_API}/games/active-viewers", timeout=5)
    resp.raise_for_status()
    return set(resp.json()["match_ids"])

viewer_gate = CachedBackendViewerGate(fetch_active_fixture_ids)
poller = WorldCupPoller(store=store, viewer_gate=viewer_gate)
```

**2. Wiring scraper.py and poller.py into your deployment.**
Both need to run, on different schedules:

```bash
# scraper.py: cron every 5-10 minutes
python scraper.py

# poller.py (via main.py): long-running process
python main.py
```

(Both load MONGO_URI and FANCLASH_API from the same .env in this folder — see .env.example.)

On Render specifically: `scraper.py` fits as a Cron Job service; `main.py` fits as a Background Worker (or Web Service if you want `health_snapshot()` exposed over HTTP later) running continuously.

## Tuning cadence

All cadence values live in `config.py` as defaults (`CadenceConfig`).
Start conservative (current defaults: commentary every ~12s±40%, score
every ~20s, stats every ~45s, lineups every ~2min) and watch
`poller.health_snapshot()["breaker_status"]` during a live match — any
entries appearing there mean Sofascore is pushing back and cadence should
widen further before you add proxy rotation.

## When to actually add proxy rotation

Only after confirming, under real concurrent-fixture load, that:
1. The viewer gate is wired and reducing volume to genuinely-watched fixtures, AND
2. Breaker status snapshots still show repeated OPEN/EXHAUSTED entries

At that point, `RotatingProxyIdentityProvider` in `identity.py` is ready —
pass it a list of proxy URLs and swap it in via `WorldCupPoller(identity_provider=...)`.
Don't reach for it before that; it's the most expensive lever and the
cheap ones haven't been exhausted yet by this rewrite's design.
