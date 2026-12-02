"""
Authoritative provider capability registry and field-level routing.

Every entry below records only capabilities that the repository already
integrates and therefore can call. A provider is never advertised as
live-capable or final-result-capable merely because a historical endpoint
exists: the ``capabilities`` mapping is authoritative and unverified
capabilities are excluded from routing.

Routing is field-level. For a requested field the registry returns the
eligible providers ordered by lifecycle stage, verification state, health,
freshness limit and competition coverage. Conflicting observations are never
averaged; callers record every observation with its provenance.
"""

from __future__ import annotations

import datetime as _dt
import os
from typing import Any, Dict, Iterable, List, Optional

import config as _config

FOOTBALL_COMPETITIONS = [39, 140, 135, 78, 61, 2, 3, 5, 1, 4, 88, 94]
BASKETBALL_COMPETITIONS = [12]

# API-Football and API-Basketball are retired from active acquisition. Their
# adapters still exist for explicitly opted-in historical and manual runs, but
# they are not registered here, so no lifecycle route can select them.

LIFECYCLE_CONTEXTS = ("discovery", "prematch", "live", "final_result")

# Capability states. Only VERIFIED entries may be routed to.
VERIFIED = "verified"
UNVERIFIED = "unverified"
UNAVAILABLE = "unavailable"
HISTORICAL_ONLY = "historical_only"

# A permanent authentication/access failure blocks a provider outright: it is
# not a transient outage to demote behind a healthy fallback, because retrying
# an access-controlled endpoint on every cycle is pointless and abusive.
PERMANENT_ACCESS_FAILURES = frozenset(
    {"http_401", "http_403", "expired_credentials", "access_denied"}
)

# Maximum age (minutes) of an observation for a field, by lifecycle context.
# A live score/status must be much fresher than pre-match statistics.
FRESHNESS_LIMITS_MINUTES = {
    ("live", "status"): 15,
    ("live", "score"): 15,
    ("live", "clock"): 15,
    ("live", "statistics"): 20,
    ("final_result", "status"): 72 * 60,
    ("final_result", "score"): 72 * 60,
    ("final_result", "statistics"): 72 * 60,
    ("prematch", "statistics"): 24 * 60,
    ("prematch", "form"): 24 * 60,
    ("prematch", "h2h"): 48 * 60,
    ("prematch", "standings"): 24 * 60,
    ("discovery", "fixtures"): 24 * 60,
}

_FOOTBALL_FIELDS = [
    "fixtures",
    "status",
    "score",
    "clock",
    "statistics",
    "form",
    "h2h",
    "standings",
]


def _entry(
    name: str,
    sport: str,
    competitions: Iterable[int],
    base_url: str,
    endpoints: Dict[str, str],
    capabilities: Dict[str, str],
    fields: Iterable[str],
    auth_env: Optional[str],
    rate_limit: Optional[str],
    id_namespace: str,
    parser_version: str,
    provenance: str,
    freshness_minutes: int,
    limitations: Iterable[str] = (),
) -> Dict[str, Any]:
    return {
        "provider": name,
        "sport": sport,
        "competitions": sorted(competitions),
        "base_url": base_url,
        "endpoints": dict(endpoints),
        "capabilities": dict(capabilities),
        "fields": sorted(fields),
        "auth_env": auth_env,
        "rate_limit": rate_limit,
        "provider_id_namespace": id_namespace,
        "parser_version": parser_version,
        "provenance": provenance,
        "freshness_minutes": freshness_minutes,
        "known_limitations": list(limitations),
        "health": "unknown",
        "last_success_at": None,
        "last_failure_at": None,
        "last_failure_category": None,
    }


PROVIDERS: Dict[str, Dict[str, Any]] = {
    # ---------------------------------------------------------------- football
    "espn_soccer": _entry(
        name="espn_soccer",
        sport="football",
        competitions=FOOTBALL_COMPETITIONS,
        base_url="https://site.api.espn.com/apis/site/v2/sports/soccer/",
        endpoints={
            "scoreboard": "/scoreboard?dates={YYYYMMDD}",
            "match_summary": "/summary?event={event_id}",
        },
        capabilities={
            "discovery": VERIFIED,
            "prematch": VERIFIED,
            "live": VERIFIED,
            # live_providers.espn_soccer_fixture() reads period, elapsed minute,
            # status and score from the scoreboard, in the same event namespace
            # as discovery. Verified against a real in-play scoreboard payload.
            "final_result": VERIFIED,
        },
        fields=["fixtures", "status", "score", "statistics"],
        auth_env=None,
        rate_limit="politeness limited; cached",
        id_namespace="espn",
        parser_version="espn_soccer.v1",
        provenance="espn_soccer",
        freshness_minutes=30,
        limitations=[
            "Existing parser extracts possession, shots, shots on target, corners and cards.",
            "xG is not established by the existing parser.",
            "Live observations come from the scoreboard only: period, elapsed minute,",
            "status and score. There is no in-play event timeline or live statistics feed.",
        ],
    ),
    "fotmob": _entry(
        name="fotmob",
        sport="football",
        competitions=FOOTBALL_COMPETITIONS,
        base_url="https://www.fotmob.com/api/data",
        endpoints={
            "matches_by_date": "/matches?date={YYYYMMDD}",
            "match_details": "/matchDetails?matchId={match_id}",
        },
        # Evidence (2026-12-02): every operational endpoint below returned HTTP
        # 401 with an empty body for an unauthenticated request, and the older
        # /api/matches path returned 404. The site root still answers 200, so
        # this is endpoint access control, not a network or DNS failure. No
        # header, token or signing scheme is fabricated to work around it.
        capabilities={
            "discovery": UNAVAILABLE,
            "prematch": UNAVAILABLE,
            "live": UNAVAILABLE,
            "final_result": UNAVAILABLE,
        },
        fields=["fixtures", "status", "score", "statistics"],
        auth_env=None,
        rate_limit="politeness limited; cached provider listing per day",
        id_namespace="fotmob",
        parser_version="fotmob_enrichment.v1",
        provenance="fotmob",
        freshness_minutes=60,
        limitations=[
            "Unavailable since 2026-12-01: /api/data/matches, /api/data/matchDetails and",
            "/api/data/teams returned HTTP 401 to unauthenticated requests; access",
            "controls are never bypassed, so no FotMob capability is currently routable.",
            "Supplies possession, xG, shots, shots on target, corners and cards when present.",
            "Not every match or season supplies xG; absence is recorded, never inferred.",
            "A capability may be restored only after record_capability_verification()",
            "records a successful, independently verified response.",
        ],
    ),
    # --------------------------------------------------------------- basketball
    "espn_nba": _entry(
        name="espn_nba",
        sport="basketball",
        competitions=BASKETBALL_COMPETITIONS,
        base_url="https://site.api.espn.com/apis/site/v2/sports/basketball/nba",
        endpoints={
            "scoreboard": "/scoreboard?dates={YYYYMMDD}",
            "team_schedule": "/teams/{team_id}/schedule?season={season}",
        },
        capabilities={
            # live_providers.espn_nba_games/espn_nba_game map the scoreboard into
            # the API-Basketball game shape, including the live quarter, clock and
            # score; espn_nba_team_scoring derives the season scoring averages
            # basketball_model requires from the team schedule.
            "discovery": VERIFIED,
            "prematch": VERIFIED,
            "live": VERIFIED,
            "final_result": VERIFIED,
        },
        fields=["fixtures", "status", "score", "statistics"],
        auth_env=None,
        rate_limit="politeness limited; cached",
        id_namespace="espn",
        parser_version="espn_nba.v1",
        provenance="espn_nba",
        freshness_minutes=30,
        limitations=[
            "Game ids and team ids are ESPN-native and are never reused as API-Basketball ids.",
            "Season scoring averages are derived from completed team-schedule games before kickoff.",
            "Live observations supply quarter, clock and score from the scoreboard only.",
            "In-play predictions condition point-in-time pre-match scoring on that",
            "quarter, clock and score; no possession or live team statistics are supplied.",
        ],
    ),
    # -------------------------------------------------- historical-only sources
    "football_data_csv": _entry(
        name="football_data_csv",
        sport="football",
        competitions=FOOTBALL_COMPETITIONS,
        base_url="https://www.football-data.co.uk/mmz4281",
        endpoints={"season_csv": "/{season_code}/{division_code}.csv"},
        capabilities={
            "discovery": HISTORICAL_ONLY,
            "prematch": HISTORICAL_ONLY,
            "live": HISTORICAL_ONLY,
            "final_result": HISTORICAL_ONLY,
        },
        fields=["fixtures", "statistics"],
        auth_env=None,
        rate_limit="static files",
        id_namespace="football_data_csv",
        parser_version="football_csv.v1",
        provenance="football_data_csv",
        freshness_minutes=0,
        limitations=["Historical results only; never a live observation."],
    ),
    "openfootball": _entry(
        name="openfootball",
        sport="football",
        competitions=FOOTBALL_COMPETITIONS,
        base_url="https://raw.githubusercontent.com/openfootball",
        endpoints={"json": "/football.json/master/{season}/{competition_file}", "txt": "/{repository}/master/{path}"},
        capabilities={
            "discovery": HISTORICAL_ONLY,
            "prematch": HISTORICAL_ONLY,
            "live": HISTORICAL_ONLY,
            "final_result": HISTORICAL_ONLY,
        },
        fields=["fixtures"],
        auth_env=None,
        rate_limit="static files",
        id_namespace="openfootball",
        parser_version="openfootball.v1",
        provenance="openfootball",
        freshness_minutes=0,
        limitations=["Historical fixtures and results only."],
    ),
    "openligadb": _entry(
        name="openligadb",
        sport="football",
        competitions=[78],
        base_url="https://api.openligadb.de",
        endpoints={"matchdata": "/getmatchdata/{league}/{season}"},
        capabilities={
            "discovery": HISTORICAL_ONLY,
            "prematch": HISTORICAL_ONLY,
            "live": HISTORICAL_ONLY,
            "final_result": HISTORICAL_ONLY,
        },
        fields=["fixtures"],
        auth_env=None,
        rate_limit="politeness limited",
        id_namespace="openligadb",
        parser_version="openligadb.v1",
        provenance="openligadb",
        freshness_minutes=0,
        limitations=["Coverage is limited to the Bundesliga competition it serves."],
    ),
    "fbref_soccerdata": _entry(
        name="fbref_soccerdata",
        sport="football",
        competitions=FOOTBALL_COMPETITIONS,
        base_url="https://fbref.com/",
        endpoints={},
        capabilities={
            "discovery": HISTORICAL_ONLY,
            "prematch": HISTORICAL_ONLY,
            "live": HISTORICAL_ONLY,
            "final_result": HISTORICAL_ONLY,
        },
        fields=["statistics"],
        auth_env=None,
        rate_limit="not routable",
        id_namespace="fbref",
        parser_version="soccerdata.v1",
        provenance="fbref",
        freshness_minutes=0,
        limitations=[
            "Automated access previously returned HTTP 403; access controls are never bypassed.",
            "Historical data must never be presented as a live observation.",
        ],
    ),
    "sofascore": _entry(
        name="sofascore",
        sport="football",
        competitions=FOOTBALL_COMPETITIONS,
        base_url="https://api.sofascore.com/api/v1/",
        endpoints={},
        capabilities={
            "discovery": UNAVAILABLE,
            "prematch": UNAVAILABLE,
            "live": UNAVAILABLE,
            "final_result": UNAVAILABLE,
        },
        fields=[],
        auth_env=None,
        rate_limit="not routable",
        id_namespace="sofascore",
        parser_version="none",
        provenance="sofascore",
        freshness_minutes=0,
        limitations=[
            "Earlier automated requests returned HTTP 403; treated as unavailable.",
            "Access controls are never bypassed and endpoints are never invented.",
        ],
    ),
}


# Capabilities exactly as declared at import, used by the controlled recovery
# reset so a test or diagnostic cannot leave a provider promoted by accident.
_DECLARED_CAPABILITIES: Dict[str, Dict[str, str]] = {
    name: dict(entry["capabilities"]) for name, entry in PROVIDERS.items()
}


def record_capability_verification(
    provider_name: str,
    context: str,
    *,
    ok: bool,
    failure_category: Optional[str] = None,
    observed_at: Optional[str] = None,
    evidence: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Controlled recovery path for a verified/unavailable capability.

    A capability is never promoted on assumption. ``ok=True`` must mean a real,
    independently verified response from that provider's endpoint; only then is
    the capability set back to ``VERIFIED`` and the permanent-failure block
    cleared. ``ok=False`` with a permanent access category marks the capability
    ``UNAVAILABLE`` and blocks routing until such a success is recorded.
    """
    entry = get_provider(provider_name)
    if entry is None:
        return None
    if context not in LIFECYCLE_CONTEXTS:
        raise ValueError(f"unknown lifecycle context: {context}")
    stamp = observed_at or _dt.datetime.now(_dt.timezone.utc).isoformat()
    if ok:
        entry["capabilities"][context] = VERIFIED
        entry["health"] = "healthy"
        entry["last_success_at"] = stamp
        entry["last_failure_category"] = None
    else:
        category = failure_category or "unknown"
        if category in PERMANENT_ACCESS_FAILURES:
            entry["capabilities"][context] = UNAVAILABLE
            entry["health"] = "blocked"
        else:
            entry["health"] = "failing"
        entry["last_failure_at"] = stamp
        entry["last_failure_category"] = category
    if evidence is not None:
        entry["verification_evidence"] = str(evidence)
    return entry


def reset_capability_state() -> None:
    """Restore declared capability/health state (test and diagnostic helper)."""
    for name, capabilities in _DECLARED_CAPABILITIES.items():
        entry = PROVIDERS[name]
        entry["capabilities"] = dict(capabilities)
        entry["health"] = "unknown"
        entry["last_success_at"] = None
        entry["last_failure_at"] = None
        entry["last_failure_category"] = None
        entry.pop("verification_evidence", None)


def get_provider(name: str) -> Optional[Dict[str, Any]]:
    """Return a provider entry by name."""
    if not isinstance(name, str):
        return None
    return PROVIDERS.get(name.strip().lower())


def list_providers(sport: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return provider entries, optionally filtered by sport."""
    entries = list(PROVIDERS.values())
    if sport:
        sport_clean = str(sport).lower()
        entries = [e for e in entries if e["sport"] == sport_clean]
    return entries


def supports(
    provider_name: str,
    context: str,
    field: Optional[str] = None,
    league_id: Optional[int] = None,
) -> bool:
    """True only when the capability is verified and the competition is covered."""
    entry = get_provider(provider_name)
    if entry is None:
        return False
    if context not in LIFECYCLE_CONTEXTS:
        return False
    if entry["capabilities"].get(context) != VERIFIED:
        return False
    # A provider that answered with a permanent authentication/access failure is
    # not an ordinary active provider again until a verified response restores it.
    if entry.get("health") == "blocked":
        return False
    # A credentialed provider is only routable when its secret is present: an
    # adapter existing is not proof that the provider is operational.
    auth_env = entry.get("auth_env")
    if auth_env and not (os.environ.get(auth_env) or getattr(_config, auth_env, None)):
        return False
    if field is not None and field not in entry["fields"]:
        return False
    if league_id is not None and int(league_id) not in entry["competitions"]:
        return False
    return True


def freshness_limit_minutes(context: str, field: Optional[str]) -> Optional[int]:
    """Maximum acceptable observation age for a field in a lifecycle context."""
    return FRESHNESS_LIMITS_MINUTES.get((context, field))


def record_health(
    provider_name: str,
    *,
    ok: bool,
    failure_category: Optional[str] = None,
    observed_at: Optional[str] = None,
    latency_ms: Optional[float] = None,
) -> None:
    """Record a health observation for a provider in memory for this process."""
    entry = get_provider(provider_name)
    if entry is None:
        return
    stamp = observed_at or _dt.datetime.now(_dt.timezone.utc).isoformat()
    if latency_ms is not None:
        entry["last_latency_ms"] = round(float(latency_ms), 1)
    if ok:
        entry["health"] = "healthy"
        entry["last_success_at"] = stamp
        entry["last_failure_category"] = None
    else:
        category = failure_category or "unknown"
        # A permanent 401/403 blocks the provider instead of merely demoting it,
        # so it is not retried as an ordinary fallback on every cycle.
        entry["health"] = "blocked" if category in PERMANENT_ACCESS_FAILURES else "failing"
        entry["last_failure_at"] = stamp
        entry["last_failure_category"] = category


def route_field(
    sport: str,
    field: str,
    context: str,
    league_id: Optional[int] = None,
    avoid: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """
    Return eligible providers for one field, best first.

    Only verified, competition-covered capabilities are returned. Providers
    marked failing are demoted behind healthy ones but remain available as
    fallbacks. A provider blocked by a permanent authentication/access failure
    (HTTP 401/403) is never returned as an ordinary fallback; unavailable and
    historical-only providers are never returned for a current observation.
    """
    skip = {str(a).lower() for a in (avoid or [])}
    eligible: List[Dict[str, Any]] = []
    for entry in list_providers(sport):
        if entry["provider"] in skip:
            continue
        if entry.get("health") == "blocked":
            continue
        if not supports(entry["provider"], context, field=field, league_id=league_id):
            continue
        eligible.append(entry)

    def _sort_key(entry: Dict[str, Any]):
        health_rank = 0 if entry["health"] in ("healthy", "unknown") else 1
        return (health_rank, entry["freshness_minutes"], entry["provider"])

    return sorted(eligible, key=_sort_key)


def capabilities_snapshot(sport: Optional[str] = None) -> Dict[str, Any]:
    """Serialisable snapshot of the registry, used by diagnostics and workflows."""
    return {
        "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "providers": [
            {
                k: v
                for k, v in entry.items()
            }
            for entry in list_providers(sport)
        ],
    }
