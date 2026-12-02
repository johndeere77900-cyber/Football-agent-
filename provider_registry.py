"""
Authoritative provider capability registry and field-level routing.

Every entry below records only capabilities that the repository already
integrates and therefore can call. A provider is never advertised as
live-capable or final-result-capable merely because a historical endpoint
exists: the ``capabilities`` mapping is authoritative and unverified
capabilities are excluded from routing.

Two levels are recorded, because a broad lifecycle flag cannot honestly
describe a partial feed:

* ``capabilities`` — whether the lifecycle context is routable at all.
* ``context_fields`` — exactly which fields are verified *in that context*.
  ``supports()`` refuses a field that is not listed for the context even when
  the context itself is verified, so a working scoreboard cannot drag an
  unimplemented in-play statistics feed into a route with it.
* ``capability_detail`` — the acquisition-level evidence for each named
  capability (discovery, pre-match features, live scoreboard status/score/
  clock, repeated polling, live prediction inputs, live snapshot persistence,
  detailed live statistics, event timeline, final result). Values use the same
  vocabulary, including ``PARTIALLY_VERIFIED`` for a path that exists but was
  only partly demonstrated. No detail value is routable on its own.

``supports()`` enforces both levels. A field is routable only when its context
is ``VERIFIED`` *and* the acquisition capability that owns that exact
(context, field) route is also ``VERIFIED``. A broad lifecycle declaration can
therefore never reopen a partially verified path: ESPN NBA's live context is
``PARTIALLY_VERIFIED`` precisely because each of its live capabilities is, so
``supports("espn_nba", "live", "score")`` is False until a verified in-play
observation is recorded through :func:`record_capability_verification`.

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
# Implemented and exercised in part (for example a parser verified against a
# real payload but no end-to-end live cycle observed). Never routable, and
# never a substitute for a field-level VERIFIED declaration.
PARTIALLY_VERIFIED = "partially_verified"
UNVERIFIED = "unverified"
UNAVAILABLE = "unavailable"
HISTORICAL_ONLY = "historical_only"

# A permanent authentication/access failure blocks a provider outright: it is
# not a transient outage to demote behind a healthy fallback, because retrying
# an access-controlled endpoint on every cycle is pointless and abusive.
PERMANENT_ACCESS_FAILURES = frozenset(
    {"http_401", "http_403", "expired_credentials", "access_denied"}
)

# Granular acquisition capability -> the (context, field) route it gates. A
# provider that declares ``capability_detail`` is bound by it: the owning
# capability must itself be VERIFIED before that field is routable, so a broad
# context declaration cannot carry a partially verified field into a route.
# ``live_period_and_clock`` is ESPN NBA's spelling of the soccer
# ``live_clock_and_period`` capability; both gate the live ``clock`` field.
_DETAIL_ROUTES: Dict[str, tuple] = {
    "discovery_and_fixture_identity": (("discovery", "fixtures"),),
    "prematch_features": (("prematch", "statistics"),),
    "live_scoreboard_status": (("live", "status"),),
    "live_scoreboard_score": (("live", "score"),),
    "live_clock_and_period": (("live", "clock"),),
    "live_period_and_clock": (("live", "clock"),),
    "live_detailed_statistics": (("live", "statistics"),),
    "live_event_timeline": (("live", "events"),),
    "final_result_verification": (("final_result", "status"), ("final_result", "score")),
}


def detail_capabilities(context: str, field: str) -> List[str]:
    """Granular acquisition capabilities that own one (context, field) route."""
    return [
        name
        for name, routes in _DETAIL_ROUTES.items()
        if (context, field) in routes
    ]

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
    context_fields: Optional[Dict[str, Iterable[str]]] = None,
    capability_detail: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    verified_fields = sorted(fields)
    return {
        "provider": name,
        "sport": sport,
        "competitions": sorted(competitions),
        "base_url": base_url,
        "endpoints": dict(endpoints),
        "capabilities": dict(capabilities),
        "fields": verified_fields,
        # Per-context verified fields. A provider that declares none keeps the
        # historical behaviour of advertising its whole field set in every
        # context; the ESPN entries below are explicit.
        "context_fields": (
            {
                str(context): sorted(set(fields_for_context))
                for context, fields_for_context in context_fields.items()
            }
            if context_fields is not None
            else {context: verified_fields for context in LIFECYCLE_CONTEXTS}
        ),
        "capability_detail": dict(capability_detail or {}),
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
            # as discovery. Verified against a real in-play scoreboard payload
            # (event 401930044, 2026-12-02T01:17Z: state "in", period 1,
            # displayClock "45'+1'", score 0-0, parsed to 1H/elapsed 45).
            "final_result": VERIFIED,
        },
        # The scoreboard's status/score/clock are verified for live use. The
        # scoreboard carries no team statistics, so live ``statistics`` is
        # declared but owned by the still-UNVERIFIED ``live_detailed_statistics``
        # capability: the lifecycle asks the summary endpoint for it only once
        # that route is verified, and until then the field is absent from every
        # live payload. Declaring the route is what makes a future verification
        # explicit instead of a silent broadening of the scoreboard.
        fields=["fixtures", "status", "score", "clock", "statistics"],
        context_fields={
            "discovery": ["fixtures", "status"],
            "prematch": ["statistics"],
            "live": ["score", "status", "clock", "statistics"],
            "final_result": ["status", "score"],
        },
        capability_detail={
            "discovery_and_fixture_identity": VERIFIED,
            "prematch_features": VERIFIED,
            "live_scoreboard_status": VERIFIED,
            "live_scoreboard_score": VERIFIED,
            "live_clock_and_period": VERIFIED,
            "repeated_live_polling": PARTIALLY_VERIFIED,
            "live_prediction_inputs": PARTIALLY_VERIFIED,
            "live_snapshot_persistence": PARTIALLY_VERIFIED,
            "live_detailed_statistics": UNVERIFIED,
            "live_event_timeline": UNVERIFIED,
            "final_result_verification": VERIFIED,
        },
        auth_env=None,
        rate_limit="politeness limited; cached",
        id_namespace="espn",
        parser_version="espn_soccer.v1",
        provenance="espn_soccer",
        freshness_minutes=30,
        limitations=[
            "Existing summary parser extracts possession, shots, shots on target, corners and cards",
            "from the historical summary endpoint; xG is not established by it.",
            "Live observations come from the scoreboard only: period, elapsed minute,",
            "status and score. The repository does not request the summary endpoint",
            "during a live cycle, so no in-play statistics or event timeline is claimed.",
            "The summary endpoint does publish an in-play boxscore (observed 2026-12-02);",
            "consuming it live is unverified and would need its own verified implementation.",
            "Repeated live polling, live prediction input construction and LIVE snapshot",
            "persistence are implemented and unit-tested but were not exercised against a",
            "configured in-play fixture in this audit.",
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
        fields=["fixtures", "status", "score", "clock", "statistics"],
        context_fields={
            "discovery": ["fixtures", "status"],
            "prematch": ["statistics"],
            "live": ["score", "status", "clock"],
            "final_result": ["status", "score"],
        },
        # Every named capability is currently access-blocked. The adapters and
        # entity mappings are retained; only routing is closed.
        capability_detail={
            "discovery_and_fixture_identity": UNAVAILABLE,
            "prematch_features": UNAVAILABLE,
            "live_scoreboard_status": UNAVAILABLE,
            "live_scoreboard_score": UNAVAILABLE,
            "live_clock_and_period": UNAVAILABLE,
            "repeated_live_polling": UNAVAILABLE,
            "live_prediction_inputs": UNAVAILABLE,
            "live_snapshot_persistence": UNAVAILABLE,
            "live_detailed_statistics": UNAVAILABLE,
            "live_event_timeline": UNAVAILABLE,
            "final_result_verification": UNAVAILABLE,
        },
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
            # Live is only PARTIALLY_VERIFIED (see capability_detail): the
            # scoreboard schema carries period/clock/score and the mapping is
            # unit-tested, but no in-play NBA game was observed. A partially
            # verified capability is never routable, so live polling and live
            # prediction stay closed until a real independent in-play
            # observation is recorded through record_capability_verification().
            "live": PARTIALLY_VERIFIED,
            "final_result": VERIFIED,
        },
        fields=["fixtures", "status", "score", "clock", "statistics"],
        context_fields={
            "discovery": ["fixtures", "status"],
            "prematch": ["statistics"],
            "live": ["score", "status", "clock"],
            "final_result": ["status", "score"],
        },
        capability_detail={
            "discovery_and_fixture_identity": VERIFIED,
            "prematch_features": VERIFIED,
            # The scoreboard schema carries period/clock and the mapping is
            # covered by tests, but no in-play NBA game existed during the
            # 2026-12-02 audit window, so the live fields are only partly
            # demonstrated at acquisition level.
            "live_scoreboard_status": PARTIALLY_VERIFIED,
            "live_scoreboard_score": PARTIALLY_VERIFIED,
            "live_period_and_clock": PARTIALLY_VERIFIED,
            "repeated_live_polling": PARTIALLY_VERIFIED,
            "live_prediction_inputs": PARTIALLY_VERIFIED,
            "live_snapshot_persistence": PARTIALLY_VERIFIED,
            "live_detailed_statistics": UNVERIFIED,
            "live_event_timeline": UNVERIFIED,
            "final_result_verification": VERIFIED,
        },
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
            "Live routing is closed while the live context is PARTIALLY_VERIFIED; discovery,",
            "pre-match features and final-result verification remain routable.",
            "No in-play NBA game was available during the 2026-12-02 audit, so repeated",
            "live polling was not demonstrated against a real in-play game.",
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

# Granular capability state is promoted at runtime too, so the reset must restore
# it; otherwise a promoted detail would leak into the next decision (or test).
_DECLARED_DETAIL: Dict[str, Dict[str, str]] = {
    name: dict(entry.get("capability_detail") or {}) for name, entry in PROVIDERS.items()
}


# Capabilities that describe a lifecycle-level property rather than one
# (context, field) route. They are recorded for audit only: promoting them can
# never route a field on its own, because routing is gated by the field's own
# acquisition capability.
CROSS_CUTTING_CAPABILITIES = frozenset(
    {"repeated_live_polling", "live_prediction_inputs", "live_snapshot_persistence"}
)


def _validate_evidence(provider_name: str, context: str, evidence: Any) -> str:
    """Validate and normalise the evidence reference for a promotion.

    Evidence may be an operator-supplied string reference (a log line, probe
    name or fixture id) or a mapping. A mapping is checked against the decision
    it is meant to support, so evidence gathered for one provider or context can
    never be replayed to open another.
    """
    if evidence is None:
        raise ValueError(
            "ok=True requires an auditable evidence reference; a capability is "
            "never promoted on assumption."
        )
    if isinstance(evidence, str):
        text = evidence.strip()
        if not text:
            raise ValueError("ok=True requires a non-empty evidence reference.")
        return text
    if isinstance(evidence, dict):
        claimed_provider = evidence.get("provider")
        claimed_context = evidence.get("context")
        if claimed_provider is not None and str(claimed_provider).strip().lower() != provider_name:
            raise ValueError(
                f"evidence belongs to provider {claimed_provider!r}, not {provider_name!r}."
            )
        if claimed_context is not None and str(claimed_context).strip() != context:
            raise ValueError(
                f"evidence belongs to context {claimed_context!r}, not {context!r}."
            )
        reference = none_or_blank(
            evidence.get("ref")
            or evidence.get("reference")
            or evidence.get("url")
            or evidence.get("detail")
        )
        if reference is None:
            raise ValueError(
                "evidence mapping must carry a non-empty ref/reference/url/detail value."
            )
        return reference
    raise ValueError("evidence must be a string reference or a mapping with a ref.")


def none_or_blank(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def record_capability_verification(
    provider_name: str,
    context: str,
    *,
    ok: bool,
    verified_fields: Optional[Iterable[str]] = None,
    verified_capabilities: Optional[Iterable[str]] = None,
    failure_category: Optional[str] = None,
    observed_at: Optional[str] = None,
    evidence: Any = None,
    evidence_source: Optional[str] = None,
    actor: str = "system",
    persist_audit: bool = True,
) -> Optional[Dict[str, Any]]:
    """Controlled recovery path for a verified/unavailable capability.

    A capability is never promoted on assumption, and a successful probe never
    promotes a whole context by default. ``ok=True`` requires:

    * a non-empty ``evidence`` reference (a string, or a mapping whose
      ``provider``/``context`` must match this decision);
    * an explicit ``verified_fields`` list of the (context, field) routes the
      evidence proves. Each name must be a field already mapped to this context
      by ``context_fields`` — the caller cannot invent coverage;
    * optionally, ``verified_capabilities`` naming lifecycle-level capabilities
      (repeated polling, live prediction input construction, LIVE snapshot
      persistence) proven separately by more than one response.

    Only the acquisition capabilities that own those exact routes are promoted,
    so a verified scoreboard can never reopen live statistics or an event
    timeline. The broad context flag becomes ``VERIFIED`` because a verified
    observation now exists; per-field routing is still governed by each field's
    own capability state.

    ``ok=False`` with a permanent access category marks the context
    ``UNAVAILABLE`` and blocks routing until a verified response is recorded.

    Every decision is appended to ``capability_audit``; the returned entry
    carries the audit event id under ``verification_audit_event_id``.
    """
    entry = get_provider(provider_name)
    if entry is None:
        return None
    if context not in LIFECYCLE_CONTEXTS:
        raise ValueError(f"unknown lifecycle context: {context}")

    fields: List[str] = []
    capabilities: List[str] = []
    reference: Optional[str] = None

    if ok:
        if verified_fields is None:
            raise ValueError(
                "ok=True requires the explicit verified_fields this evidence proves; "
                "a broad context promotion is not allowed."
            )
        requested = [str(f).strip() for f in verified_fields if str(f).strip()]
        if not requested:
            raise ValueError("ok=True requires at least one explicitly verified field.")
        allowed = set(context_fields(provider_name, context))
        unsupported = sorted(set(requested) - allowed)
        if unsupported:
            raise ValueError(
                f"{provider_name}/{context} does not declare verified fields "
                f"{unsupported}; mapping says {sorted(allowed)}."
            )
        fields = sorted(set(requested))
        capabilities = sorted(
            {
                str(c).strip()
                for c in (verified_capabilities or [])
                if str(c).strip()
            }
        )
        detail_declared = entry.get("capability_detail") or {}
        unknown_caps = sorted(set(capabilities) - set(detail_declared))
        if unknown_caps:
            raise ValueError(
                f"{provider_name} declares no capability detail {unknown_caps}."
            )
        for capability in capabilities:
            routes = _DETAIL_ROUTES.get(capability)
            if routes is not None and not any(
                route_context == context for route_context, _ in routes
            ):
                raise ValueError(
                    f"capability {capability!r} has no route in context {context!r}."
                )
        reference = _validate_evidence(provider_name, context, evidence)

    stamp = observed_at or _dt.datetime.now(_dt.timezone.utc).isoformat()
    if ok:
        assert reference is not None  # narrowed by validation above
        entry["capabilities"][context] = VERIFIED
        detail = entry.get("capability_detail")
        if detail:
            # Promote exactly the capabilities that own the validated fields.
            for verified_field in fields:
                for capability in detail_capabilities(context, verified_field):
                    if capability in detail:
                        detail[capability] = VERIFIED
            for capability in capabilities:
                if capability in detail:
                    detail[capability] = VERIFIED
        entry["health"] = "healthy"
        entry["last_success_at"] = stamp
        entry["last_failure_category"] = None
        entry["verification_evidence"] = reference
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

    if persist_audit:
        # Imported lazily so the registry keeps no storage dependency at import
        # time and can be used by pure diagnostic tools.
        import capability_audit

        event = capability_audit.record_verification_event(
            provider_name,
            context,
            ok=ok,
            verified_fields=fields,
            verified_capabilities=capabilities,
            evidence=evidence,
            evidence_source=evidence_source,
            observed_at=observed_at,
            failure_category=None if ok else (failure_category or "unknown"),
            actor=actor,
        )
        entry["verification_audit_event_id"] = event["event_id"]
        entry["verification_audit_persisted"] = bool(event.get("persisted"))
    return entry


def reset_capability_state() -> None:
    """Restore declared capability/health state (test and diagnostic helper)."""
    for name, capabilities in _DECLARED_CAPABILITIES.items():
        entry = PROVIDERS[name]
        entry["capabilities"] = dict(capabilities)
        if entry.get("capability_detail") is not None:
            entry["capability_detail"] = dict(_DECLARED_DETAIL.get(name) or {})
        entry["health"] = "unknown"
        entry["last_success_at"] = None
        entry["last_failure_at"] = None
        entry["last_failure_category"] = None
        entry.pop("verification_evidence", None)
        entry.pop("verification_audit_event_id", None)
        entry.pop("verification_audit_persisted", None)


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
    if field is not None:
        # Field-level gate: the field must be verified for this context, not
        # merely advertised anywhere by the provider. This keeps a working
        # scoreboard from routing an unimplemented live statistics feed.
        allowed = (entry.get("context_fields") or {}).get(context)
        if allowed is None:
            allowed = entry["fields"]
        if field not in allowed:
            return False
        # Granular gate: the acquisition capability that owns this exact route
        # must itself be VERIFIED. Without this, flipping a broad context flag
        # would silently route a PARTIALLY_VERIFIED field.
        detail = entry.get("capability_detail") or {}
        for capability in detail_capabilities(context, field):
            if capability in detail and detail[capability] != VERIFIED:
                return False
    if league_id is not None and int(league_id) not in entry["competitions"]:
        return False
    return True


def context_fields(provider_name: str, context: str) -> List[str]:
    """Fields verified for one provider in one lifecycle context."""
    entry = get_provider(provider_name)
    if entry is None or context not in LIFECYCLE_CONTEXTS:
        return []
    return list((entry.get("context_fields") or {}).get(context, entry.get("fields") or []))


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
