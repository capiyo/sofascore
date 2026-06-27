"""
Central configuration for the World Cup live poller.

Everything that's a "tunable" lives here so behavior (especially polling
cadence, the main lever against bans) can be adjusted without touching
scheduler/circuit-breaker/source logic.
"""
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# MongoDB
# ---------------------------------------------------------------------------
MONGO_DB = "clashdb"
MONGO_COLLECTION = "fixtures"

# ---------------------------------------------------------------------------
# Rust backend forwarding endpoints
# ---------------------------------------------------------------------------
# FANCLASH_API already includes the /api prefix (e.g.
# "https://clash-api-m5mr.onrender.com/api"), matching how main.rs nests
# routes: .nest("/api/games", routes::games::routes()). So these endpoint
# constants are relative to /api/games, NOT /api — do not prefix with
# "/games" again or with "/api".
FANCLASH_API = "http://localhost:10000/api"  # overridden by env var of the same name
ENDPOINT_LIVE_UPDATE = "/games/live-update"
ENDPOINT_COMMENTARY = "/games/commentary"
ENDPOINT_LINEUPS = "/games/lineups"
ENDPOINT_STATISTICS = "/games/statistics"

# ---------------------------------------------------------------------------
# Tournament constants
# ---------------------------------------------------------------------------
WC_TOURNAMENT_ID = 16  # Sofascore uniqueTournament.id for FIFA World Cup (world/world-championship)
X_FSIGN_TOKEN = "SW9D1eZo"
MATCH_ID_PREFIX = "wc26"  # match_id format: wc26_{af_fixture_id}


@dataclass
class EndpointCadence:
    """Polling cadence for a single endpoint type.

    base_seconds: nominal interval between polls for one fixture.
    jitter_pct: randomize +/- this fraction of base_seconds, so the poller
        doesn't produce a fixed-period signature.
    """
    base_seconds: float
    jitter_pct: float = 0.35

    def sleep_duration(self) -> float:
        import random
        spread = self.base_seconds * self.jitter_pct
        return max(1.0, self.base_seconds + random.uniform(-spread, spread))


@dataclass
class CadenceConfig:
    """Per-endpoint cadence. Commentary is the hot path that caused bans,
    so it gets its own conservative default, independent of everything else.
    """
    commentary: EndpointCadence = field(
        default_factory=lambda: EndpointCadence(base_seconds=12.0, jitter_pct=0.4)
    )
    live_score: EndpointCadence = field(
        default_factory=lambda: EndpointCadence(base_seconds=20.0, jitter_pct=0.3)
    )
    lineups: EndpointCadence = field(
        default_factory=lambda: EndpointCadence(base_seconds=120.0, jitter_pct=0.2)
    )
    statistics: EndpointCadence = field(
        default_factory=lambda: EndpointCadence(base_seconds=45.0, jitter_pct=0.3)
    )
    # Background pacing of API-Football scheduled polls (sparse, free tier).
    api_football: EndpointCadence = field(
        default_factory=lambda: EndpointCadence(base_seconds=600.0, jitter_pct=0.1)
    )


@dataclass
class CircuitBreakerConfig:
    """Controls how aggressively a fixture+endpoint pair backs off after
    a non-200 response. This is the thing that should have existed before
    the IP got permanently banned: stop hammering the moment something
    looks wrong, instead of continuing through the flagged window.
    """
    initial_backoff_seconds: float = 30.0
    max_backoff_seconds: float = 1800.0  # 30 min ceiling
    backoff_multiplier: float = 2.5
    # After this many consecutive failures, mark the source "exhausted" for
    # this fixture+endpoint until manual reset or next process restart.
    max_consecutive_failures: int = 6


@dataclass
class PollerConfig:
    cadence: CadenceConfig = field(default_factory=CadenceConfig)
    breaker: CircuitBreakerConfig = field(default_factory=CircuitBreakerConfig)
    # Max fixtures polled concurrently for commentary at once. Even with
    # viewer-gating this is a hard ceiling so a viral day can't reintroduce
    # the same volume problem.
    max_concurrent_commentary_fixtures: int = 6
    # Queue-level minimum spacing between ANY two outbound requests to
    # Sofascore, regardless of which fixture/endpoint they're for. This is
    # the global safety net under the per-endpoint cadences above.
    global_min_request_spacing_seconds: float = 1.5


DEFAULT_CONFIG = PollerConfig()
