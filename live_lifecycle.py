"""
Autonomous live-match lifecycle for football and basketball.

Durable, resumable stages:

    DISCOVERED -> IDENTITY_RESOLVED -> TRACKED -> PREMATCH_DATA_READY
    -> PREMATCH_PREDICTION_CREATED -> PREMATCH_SNAPSHOT_SAVED -> LIVE
    -> INPLAY_OBSERVATION_RECORDED -> FINAL_RESULT_PENDING
    -> FINAL_RESULT_VERIFIED -> PREDICTION_GRADED
    -> HISTORICAL_RECORD_UPDATED -> MODEL_EVALUATED
    -> LEARNING_UPDATE_COMPLETED

Guarantees implemented here:

* unresolved fixtures stay DISCOVERED and never reach prediction;
* TRACKED requires both canonical team identities;
* stage transitions are legal, conditional and restart-safe;
* retry backoff is enforced through ``next_retry_at``;
* provider selection is driven by ``provider_registry`` capabilities;
* graded outcomes come from the durable verified-result observation, never a
  refetch requirement;
* historical persistence happens only after grading and is retried until it
  succeeds, so the lifecycle never advances past an incomplete historical
  update.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

import config
import lifecycle_storage as lstore
import live_providers
import market_grading
import provider_registry
import time_utils
from historical_match_policy import (
    BASKETBALL_FINISHED_STATUSES,
    FOOTBALL_FINISHED_STATUSES,
    is_live_match,
    get_basketball_match_points,
    get_football_match_goals,
    get_regulation_goals,
    get_status_short,
    is_finished_match,
    is_postponed_or_cancelled,
)

STAGES = [
    "DISCOVERED",
    "IDENTITY_RESOLVED",
    "TRACKED",
    "PREMATCH_DATA_READY",
    "PREMATCH_PREDICTION_CREATED",
    "PREMATCH_SNAPSHOT_SAVED",
    "LIVE",
    "INPLAY_OBSERVATION_RECORDED",
    "FINAL_RESULT_PENDING",
    "FINAL_RESULT_VERIFIED",
    "PREDICTION_GRADED",
    "HISTORICAL_RECORD_UPDATED",
    "MODEL_EVALUATED",
    "LEARNING_UPDATE_COMPLETED",
]

STAGE_INDEX = {stage: index for index, stage in enumerate(STAGES)}

LEGAL_TRANSITIONS: Dict[str, set] = {
    "DISCOVERED": {"IDENTITY_RESOLVED"},
    "IDENTITY_RESOLVED": {"TRACKED"},
    # A fixture discovered after kickoff enters at LIVE instead of being forced
    # through the pre-match stages, which would require a fabricated PRE_MATCH
    # prediction or snapshot.
    "TRACKED": {"PREMATCH_DATA_READY", "LIVE"},
    "PREMATCH_DATA_READY": {"PREMATCH_PREDICTION_CREATED", "LIVE"},
    "PREMATCH_PREDICTION_CREATED": {"PREMATCH_SNAPSHOT_SAVED", "LIVE"},
    "PREMATCH_SNAPSHOT_SAVED": {"LIVE", "FINAL_RESULT_PENDING"},
    # A verified final result may arrive while the fixture is still in an
    # in-play stage (it can finish before the monitor's pause threshold).
    "LIVE": {"INPLAY_OBSERVATION_RECORDED", "FINAL_RESULT_PENDING", "FINAL_RESULT_VERIFIED"},
    "INPLAY_OBSERVATION_RECORDED": {
        "INPLAY_OBSERVATION_RECORDED",
        "FINAL_RESULT_PENDING",
        "FINAL_RESULT_VERIFIED",
    },
    "FINAL_RESULT_PENDING": {"FINAL_RESULT_VERIFIED"},
    "FINAL_RESULT_VERIFIED": {"PREDICTION_GRADED"},
    "PREDICTION_GRADED": {"HISTORICAL_RECORD_UPDATED"},
    "HISTORICAL_RECORD_UPDATED": {"MODEL_EVALUATED"},
    "MODEL_EVALUATED": {"LEARNING_UPDATE_COMPLETED", "MODEL_EVALUATED"},
    "LEARNING_UPDATE_COMPLETED": set(),
}

FOOTBALL_COMPETITIONS = list(getattr(config, "ALLOWED_LEAGUE_IDS", [39, 140, 135, 78, 61, 2, 3, 5, 1, 4, 88, 94]))
BASKETBALL_COMPETITIONS = list(getattr(config, "ALLOWED_BASKETBALL_LEAGUE_IDS", [12]))

# Providers with no bulk live endpoint: each tracked fixture is polled through
# its own scoreboard namespace.
ESPN_LIVE_PROVIDERS = {"espn_soccer", "espn_nba"}

DISCOVERY_HORIZON_DAYS = 14
GRADING_RULES_VERSION = "phase2.market_grading.v1"
INPLAY_CYCLE_BUCKET_MINUTES = 5
# ESPN dates its scoreboards by US local day, so an in-play game just after
# midnight UTC is listed on the previous day's scoreboard.
LIVE_DISCOVERY_DATE_OFFSETS = (0, -1)


class LifecycleTransitionError(RuntimeError):
    """Raised when a stage change is not legal for the stored lifecycle."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _parse(value: Any) -> Optional[dt.datetime]:
    from time_utils import parse_utc_datetime

    return parse_utc_datetime(value) if value else None


def _items(result: Any) -> List[Dict[str, Any]]:
    if result is None:
        return []
    if isinstance(result, dict):
        for key in ("fixtures", "games", "data", "items", "results"):
            value = result.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return []
    if isinstance(result, (list, tuple)):
        for part in result:
            if isinstance(part, list):
                return [item for item in part if isinstance(item, dict)]
    return []


def calendar_days(
    horizon_days: int = DISCOVERY_HORIZON_DAYS,
    today: Optional[dt.date] = None,
    start_date: Optional[str] = None,
) -> List[str]:
    """Calendar dates to walk, counted from today in the prediction timezone.

    The horizon itself is unchanged: ``horizon_days`` further local dates. Only
    the starting date follows the configured user-facing timezone, so a cycle
    running just after 23:00 UTC still starts on the correct local day.
    """
    if start_date:
        base = dt.date.fromisoformat(str(start_date)[:10])
    else:
        base = today or time_utils.local_today()
    return [(base + dt.timedelta(days=offset)).isoformat() for offset in range(0, int(horizon_days) + 1)]


PREMATCH_QUEUE_STAGES = ["TRACKED", "PREMATCH_DATA_READY", "PREMATCH_PREDICTION_CREATED"]
# A saved snapshot stays at PREMATCH_SNAPSHOT_SAVED (moving a lifecycle
# backwards is illegal and would break grading associations). It becomes a
# refresh candidate only when the deterministic refresh generation has moved
# on, which is a new immutable snapshot rather than a lifecycle transition.
PREMATCH_REFRESH_STAGE = "PREMATCH_SNAPSHOT_SAVED"
PREMATCH_UNRESOLVED_STAGES = ["DISCOVERED", "IDENTITY_RESOLVED"]
MAX_PREMATCH_RETRIES = 5
# Rows are read in stable pages so selection and expiry never depend on one
# page being large enough to contain every eligible record.
PREMATCH_PAGE_SIZE = 200
# Expiry marks rows in the window that can still be selected (a Telegram date or
# the autonomous queue from today onward). A month of lookback keeps the sweep
# bounded while still marking rescheduled/late kickoffs; anything older can
# never be selected as an upcoming fixture anyway.
PREMATCH_EXPIRY_LOOKBACK_DAYS = 30


def _retry_pending(row: Dict[str, Any]) -> bool:
    """True when the stored retry time has not arrived yet."""
    next_retry = _parse(row.get("next_retry_at"))
    return next_retry is not None and next_retry > dt.datetime.now(dt.timezone.utc)


def _retry_exhausted(row: Dict[str, Any]) -> bool:
    """A bounded-retry failure must stop consuming pre-match capacity."""
    error_class = str(row.get("error_class") or "")
    return error_class.endswith("_exhausted") or int(row.get("retry_count") or 0) >= MAX_PREMATCH_RETRIES


# A pre-match outcome that intentionally records no prediction. The fixture is
# excluded from the predicted population; it is not a failed prediction.
_INELIGIBLE_ERROR_CLASSES = frozenset({"kickoff_passed"})
_INELIGIBLE_ERROR_STATES = frozenset({"kickoff_passed_before_prematch"})

# Structured persisted failure states mapped to the stable diagnostic codes the
# Telegram layer reports. A class that is not listed stays ``PROCESSING_ERROR``
# instead of being relabelled as a missing snapshot.
_FAILURE_REASON_BY_CLASS = {
    "provider_error": "PROVIDER_FAILURE",
    "provider_not_eligible": "PROVIDER_FAILURE",
    "feature_acquisition_error": "PROVIDER_FAILURE",
    "discovery_failed": "PROVIDER_FAILURE",
    "model_error": "MODEL_NOT_READY",
    "model_input_fidelity_error": "MODEL_NOT_READY",
    "prediction_not_created": "PREDICTION_UNAVAILABLE",
    "transition_error": "PROCESSING_ERROR",
}


def is_quota_reason(*reasons: Any) -> bool:
    """True when a recorded reason names provider quota or rate limiting."""
    for reason in reasons:
        text = str(reason or "").strip().lower()
        if not text:
            continue
        if "quota" in text or "rate_limit" in text or "rate limit" in text:
            return True
    return False


def is_ineligible_outcome(error_class: Any, error_state: Any = None) -> bool:
    """True when the recorded outcome means the fixture is not predict-able."""
    return (
        str(error_class or "") in _INELIGIBLE_ERROR_CLASSES
        or str(error_state or "") in _INELIGIBLE_ERROR_STATES
    )


def failure_reason_code(error_class: Any, error_state: Any = None) -> str:
    """Stable diagnostic code for one persisted pre-match failure.

    The structured ``error_class``/``error_state`` fields are the primary
    classifier. String inspection is only used to recognise the quota family,
    which is reported by providers under several names.
    """
    error_class = str(error_class or "")
    error_state = str(error_state or "")
    if is_quota_reason(error_class, error_state):
        return "QUOTA_EXHAUSTED"
    if error_class.endswith("_exhausted"):
        return "RETRY_EXHAUSTED"
    return _FAILURE_REASON_BY_CLASS.get(error_class, "PROCESSING_ERROR")


def fixture_failure_reason(row: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """The persisted failure state of a tracked fixture, as ``(code, detail)``.

    ``None`` means no failure was recorded. A pending retry is reported as
    ``RETRY_DEFERRED`` and an exhausted bounded retry as ``RETRY_EXHAUSTED``, so
    neither state can be read as a generic missing snapshot.
    """
    error_class = str(row.get("error_class") or "")
    error_state = str(row.get("error_state") or "")
    if error_class.endswith("_exhausted") or int(row.get("retry_count") or 0) >= MAX_PREMATCH_RETRIES:
        return "RETRY_EXHAUSTED", error_state or error_class
    if _retry_pending(row):
        return "RETRY_DEFERRED", error_state or error_class or "retry scheduled"
    if not error_class and not error_state:
        return None, None
    if is_ineligible_outcome(error_class, error_state):
        return "IN_PLAY", error_state or error_class
    return failure_reason_code(error_class, error_state), error_state or error_class


def _fail(
    row: Dict[str, Any],
    error: Exception,
    error_class: str = "provider_error",
    max_retries: Optional[int] = None,
) -> Dict[str, Any]:
    retry = int(row.get("retry_count") or 0) + 1
    exhausted = max_retries is not None and retry > max_retries
    next_retry = (
        None
        if exhausted
        else (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=min(60, 2 ** min(retry, 5)))).isoformat()
    )
    import secret_redaction

    updated = lstore.update_lifecycle(
        row["lifecycle_id"],
        retry_count=retry,
        error_state=secret_redaction.redact_secrets(error, limit=500),
        error_class=(f"{error_class}_exhausted" if exhausted else error_class),
        next_retry_at=next_retry,
    )
    return updated or row


def _advance(row: Dict[str, Any], to_stage: str, **fields) -> Dict[str, Any]:
    """Advance one legal step, clearing resolved retry/error state."""
    current = row.get("stage")
    if current == to_stage:
        if fields:
            return lstore.update_lifecycle(row["lifecycle_id"], **fields) or row
        return row
    if to_stage not in LEGAL_TRANSITIONS.get(str(current), set()):
        raise LifecycleTransitionError(f"illegal transition {current} -> {to_stage}")

    fields.setdefault("retry_count", 0)
    fields["error_state"] = None
    fields["error_class"] = None
    fields["next_retry_at"] = None
    updated = lstore.transition_lifecycle(
        row["lifecycle_id"],
        to_stage,
        from_stages=[current],
        **fields,
    )
    if updated is None:
        # Another worker already advanced this record; reload instead of forcing.
        return lstore.get_lifecycle(row["lifecycle_id"]) or row
    return updated


# ---------------------------------------------------------------------------
# Provider adapters (routing decisions come from provider_registry)
# ---------------------------------------------------------------------------

# Every remaining adapter is keyless. API-Football and API-Basketball are
# retired: no lifecycle row can be routed to either provider, and a legacy row
# that still carries one fails ``_provider_eligible`` instead of being fetched.
def _fetch_result(
    sport: str,
    provider: str,
    fixture_id: int,
    league_id: Any = None,
    kickoff: Any = None,
) -> Optional[Dict[str, Any]]:
    """Fetch one fixture using only the provider that issued its id."""
    if sport == "football" and provider == "espn_soccer":
        try:
            payload = live_providers.espn_soccer_fixture(league_id, fixture_id, kickoff)
        except Exception as exc:
            provider_registry.record_health(provider, ok=False, failure_category=type(exc).__name__)
            return None
        provider_registry.record_health(provider, ok=bool(payload))
        if payload and provider_registry.supports("espn_soccer", "live", "statistics"):
            # In-play statistics/timeline are a separate capability. They are only
            # requested once that exact route is VERIFIED, and a summary failure
            # never turns a healthy scoreboard poll into a failed cycle.
            try:
                summary = live_providers.espn_soccer_live_summary(league_id, fixture_id)
            except Exception:
                summary = None
            if summary:
                payload = {
                    **payload,
                    "statistics": summary["statistics"],
                    "events": summary["events"],
                    "statistics_provenance": {
                        "provider": summary["provider"],
                        "endpoint": "summary",
                        "retrieved_at": summary["retrieved_at"],
                        "parser_version": summary["parser_version"],
                    },
                }
        return payload
    if sport == "football" and provider == "fotmob":
        try:
            payload = live_providers.fotmob_fixture(fixture_id, kickoff)
        except Exception as exc:
            provider_registry.record_health(provider, ok=False, failure_category=type(exc).__name__)
            return None
        provider_registry.record_health(provider, ok=bool(payload))
        return payload
    if sport == "basketball" and provider == "espn_nba":
        try:
            payload = live_providers.espn_nba_game(fixture_id, kickoff)
        except Exception as exc:
            provider_registry.record_health(provider, ok=False, failure_category=type(exc).__name__)
            return None
        provider_registry.record_health(provider, ok=bool(payload))
        return payload
    return None


def _is_stale(observed_at: Any, context: str, field: str) -> bool:
    """Reject an observation older than the configured freshness limit."""
    limit = provider_registry.freshness_limit_minutes(context, field)
    observed = _parse(observed_at)
    if limit is None or observed is None:
        return False
    return (dt.datetime.now(dt.timezone.utc) - observed) > dt.timedelta(minutes=limit)


def _providers(sport: str, context: str, field: str, league_id: Any) -> List[str]:
    try:
        league = int(league_id) if league_id is not None else None
    except (TypeError, ValueError):
        league = None
    return [entry["provider"] for entry in provider_registry.route_field(sport, field, context, league)]


# Verified keyless channels are the only acquisition providers. A lifecycle row
# without a recorded provider cannot be attributed to either retired provider.
DEFAULT_PROVIDER = {"football": "espn_soccer", "basketball": "espn_nba"}

# Stages at which a fixture is meaningfully tracked for listing purposes.
ACTIVE_TRACKED_STAGES = [
    "TRACKED",
    "PREMATCH_DATA_READY",
    "PREMATCH_PREDICTION_CREATED",
    "PREMATCH_SNAPSHOT_SAVED",
    "LIVE",
    "INPLAY_OBSERVATION_RECORDED",
    "FINAL_RESULT_PENDING",
]


def is_active_tracked_stage(stage: Any) -> bool:
    """True only for an approved active tracked stage, never a terminal/unknown one."""
    return isinstance(stage, str) and stage in ACTIVE_TRACKED_STAGES


# ---------------------------------------------------------------------------
# Placeholder participants
# ---------------------------------------------------------------------------
#
# A provider sometimes publishes a fixture before it publishes the participants:
# ESPN NBA emits ``raw_name='TBD'`` with provider team ids ``-1``/``-2``. Those
# are placeholders, not teams. Resolving them would either invent a canonical
# team or retry the same impossible lookup on every cycle, so they are deferred
# explicitly instead: the fixture is retained with its provider-native identity,
# carries an accurate reason, and is revisited on a later cycle once the
# provider publishes real participants.
PLACEHOLDER_TEAM_NAMES = frozenset(
    {"tbd", "tba", "tbc", "unknown", "n a", "n a", "none", "?"}
)


def _participant_is_placeholder(name: Any, provider_team_id: Any) -> bool:
    """True only for a provider placeholder participant, never for a real team."""
    text = str(name or "").strip().lower()
    if text in PLACEHOLDER_TEAM_NAMES:
        return True
    # A negative provider team id is a provider sentinel (-1/-2 in ESPN NBA),
    # never a real team namespace id.
    try:
        if provider_team_id is not None and int(str(provider_team_id).strip()) < 0:
            return True
    except (TypeError, ValueError):
        pass
    return False


def _fixture_has_placeholder(fixture: Dict[str, Any], sport: str) -> bool:
    teams = fixture.get("teams") or {}
    home = teams.get("home") or {}
    away = teams.get("away") or {}
    return _participant_is_placeholder(home.get("name"), home.get("id")) or _participant_is_placeholder(
        away.get("name"), away.get("id")
    )


def _persist_deferred_placeholder(
    identity: Dict[str, Any], sport: str, day: str
) -> Dict[str, Any]:
    """Retain a placeholder fixture without inventing any team identity.

    The row keeps the provider namespace and native id so a later cycle can
    update it in place, stays ``DISCOVERED`` (which never reaches prediction),
    and records the deferral reason once per fixture.
    """
    scoped_key = f"{identity['provider']}:{identity['provider_fixture_id']}"
    existing = lstore.get_lifecycle_by_fixture(sport, scoped_key)
    if existing is not None and existing.get("home_team_id") and existing.get("away_team_id"):
        # A placeholder must never erase an identity that was already resolved
        # for this fixture: the row keeps its stage and only the observation is
        # recorded, so a provider glitch cannot un-track a real match.
        lstore.record_event(
            "identity_deferred",
            sport=sport,
            lifecycle_id=existing.get("lifecycle_id"),
            provider=identity.get("provider"),
            stage=existing.get("stage"),
            outcome="placeholder_after_resolution_ignored",
            detail={"provider_fixture_id": identity.get("provider_fixture_id"), "date": day},
            event_key=f"deferred|{existing.get('lifecycle_id')}|placeholder-ignored",
        )
        existing["_discovery_persist_action"] = "unchanged"
        return existing
    record = {
        "lifecycle_id": f"{sport}:{scoped_key}",
        "sport": sport,
        "canonical_fixture_key": scoped_key,
        "provider": identity["provider"],
        "provider_fixture_id": identity["provider_fixture_id"],
        "league_id": identity.get("league_id"),
        "season": identity.get("season"),
        "home_team_id": None,
        "away_team_id": None,
        "kickoff_at": identity.get("kickoff_at"),
        "stage": "DISCOVERED",
        "provider_status": identity.get("status"),
    }
    row = lstore.upsert_lifecycle(record)
    row = (
        lstore.update_lifecycle(
            row["lifecycle_id"],
            error_state="participants not yet published by the provider",
            error_class="deferred_placeholder_participant",
            next_retry_at=None,
        )
        or row
    )
    lstore.record_event(
        "identity_deferred",
        sport=sport,
        lifecycle_id=row.get("lifecycle_id"),
        provider=identity.get("provider"),
        stage=row.get("stage"),
        outcome="deferred_placeholder_participant",
        detail={
            "provider_fixture_id": identity.get("provider_fixture_id"),
            "home_name": identity.get("home_name"),
            "away_name": identity.get("away_name"),
            "date": day,
        },
        event_key=f"deferred|{row.get('lifecycle_id')}|placeholder",
    )
    row["_discovery_persist_action"] = "inserted" if existing is None else "updated"
    return row


def _row_provider(row: Dict[str, Any]) -> str:
    provider = row.get("provider") or DEFAULT_PROVIDER.get(str(row.get("sport")), "")
    return str(provider).strip().lower()


def _provider_eligible(row: Dict[str, Any], context: str, field: str) -> Tuple[Optional[str], Optional[str]]:
    """Return the row's own provider only when the registry verifies it here.

    A provider-native fixture id is only meaningful inside the namespace that
    issued it, so another provider is never substituted for this row.
    """
    provider = _row_provider(row)
    if not provider:
        return None, "provider_missing"
    if not provider_registry.supports(provider, context, field=field, league_id=row.get("league_id")):
        return None, f"provider_{provider}_not_verified_for_{context}"
    return provider, None


def list_tracked(
    sport: str,
    date_str: Optional[str] = None,
    league_id: Any = None,
    limit: Optional[int] = 500,
) -> List[Dict[str, Any]]:
    """Persisted lifecycle rows that are actually tracked (never a provider query).

    Date scoping is applied in SQL so tracked rows from another day cannot
    consume the delivery limit before the requested day is reached. ``limit=None``
    walks stable pages until the scoped window is exhausted, so an all-fixtures
    request is never silently truncated at one page or 500 rows.
    """
    kickoff_on = str(date_str)[:10] if date_str else None
    rows: List[Dict[str, Any]] = []
    page = max(1, int(limit or 1000))
    if limit is not None:
        rows = lstore.list_lifecycles(
            sport=sport, stages=ACTIVE_TRACKED_STAGES, limit=page, kickoff_on=kickoff_on
        )
    else:
        offset = 0
        while len(rows) < 20000:
            batch = lstore.list_lifecycles(
                sport=sport,
                stages=ACTIVE_TRACKED_STAGES,
                limit=page,
                offset=offset,
                kickoff_on=kickoff_on,
            )
            if not batch:
                break
            rows.extend(batch)
            if len(batch) < page:
                break
            offset += page
    if league_id is not None:
        rows = [row for row in rows if str(row.get("league_id")) == str(league_id)]
    return rows


def diagnostics(
    sport: str,
    date_str: Optional[str] = None,
    league_id: Any = None,
    horizon_days: Optional[int] = None,
) -> Dict[str, Any]:
    """Counts and recorded reasons behind an empty fixture list or prediction run.

    ``total`` is a real count of every stored row for the sport, so an empty
    listing can never be explained by a number that was itself date-scoped.
    ``on_date``/``tracked`` describe the requested local day, and
    ``tracked_in_horizon`` describes the same forward window a
    ``next``/``week`` listing used.
    """
    result: Dict[str, Any] = {
        "sport": sport,
        "date": date_str,
        "schema_error": None,
        "total": 0,
        "on_date": 0,
        "tracked": 0,
        "tracked_in_horizon": 0,
        "unresolved": 0,
        "errors": [],
    }
    day = str(date_str)[:10] if date_str else None
    try:
        result["total"] = lstore.count_lifecycles(sport=sport)
        rows = lstore.list_lifecycles(sport=sport, limit=2000, kickoff_on=day)
    except Exception as exc:
        result["schema_error"] = f"{type(exc).__name__}: {exc}"[:300]
        return result
    # Re-check membership in the same half-open local-day UTC interval the SQL
    # filter used, instead of comparing the stored string's first ten
    # characters (which is a UTC date, not the requested local date).
    scoped = [row for row in rows if day is None or time_utils.in_local_day(row.get("kickoff_at"), day)]
    if league_id is not None:
        scoped = [row for row in scoped if str(row.get("league_id")) == str(league_id)]
    result["on_date"] = len(scoped)
    result["tracked"] = sum(1 for row in scoped if is_active_tracked_stage(row.get("stage")))
    result["unresolved"] = sum(1 for row in scoped if row.get("stage") in ("DISCOVERED", "IDENTITY_RESOLVED"))
    if horizon_days:
        # Same window the listing itself queries: kickoff between now and
        # now + horizon_days, restricted to genuinely tracked stages.
        now = dt.datetime.now(dt.timezone.utc)
        horizon_end = now + dt.timedelta(days=max(0, int(horizon_days)))
        try:
            candidates = lstore.list_lifecycles(
                sport=sport,
                stages=ACTIVE_TRACKED_STAGES,
                limit=2000,
                kickoff_from=time_utils.local_today(now).isoformat(),
            )
        except Exception as exc:
            result["schema_error"] = f"{type(exc).__name__}: {exc}"[:300]
            return result
        result["tracked_in_horizon"] = sum(
            1
            for row in candidates
            if league_id is None or str(row.get("league_id")) == str(league_id)
            for kickoff in (_parse(row.get("kickoff_at")),)
            if kickoff is not None and now <= kickoff <= horizon_end
        )
    result["errors"] = [
        {
            "lifecycle_id": row.get("lifecycle_id"),
            "stage": row.get("stage"),
            "error": row.get("error_state"),
            "error_class": row.get("error_class"),
        }
        for row in scoped
        if row.get("error_state")
    ][:10]
    return result


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

def _in_discovery_local_day(instant: Any, local_date: Any) -> bool:
    """Date gate for discovery.

    A provider scoreboard for a local day can include a fixture whose kickoff
    is a few hours after that day ends (for example a match starting just
    after midnight). Such a fixture is still part of the same discovery pass,
    so it is retained instead of being dropped and leaving an empty lifecycle
    list. Fixtures further away stay excluded.
    """
    parsed = time_utils.parse_utc_datetime(instant)
    if parsed is None:
        return False
    start, end = time_utils.local_date_bounds_utc(local_date)
    if start <= parsed < end:
        return True
    grace_end = end + dt.timedelta(hours=6)
    return end <= parsed < grace_end


def _accept_football(fixtures: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    accepted: List[Dict[str, Any]] = []
    for fixture in fixtures:
        league = fixture.get("league") or {}
        if league.get("id") not in FOOTBALL_COMPETITIONS:
            continue
        provenance = fixture.get("provider_provenance") or {}
        # A fixture with no provider attribution has no verified source, so it is
        # rejected rather than credited to a retired provider.
        provider = provenance.get("provider") or fixture.get("source") or ""
        # Only providers verified for current discovery may enter the lifecycle.
        if not provider_registry.supports(provider, "discovery", "fixtures", league.get("id")):
            continue
        accepted.append(fixture)
    return accepted


def _record_discovery_events(sport: str, date_str: str, outcome: Dict[str, Any]) -> None:
    """Persist every provider attempt, merge, conflict and unresolved identity."""
    for attempt in outcome.get("attempts", []):
        provider = attempt.get("provider")
        if attempt.get("outcome") == "not_eligible" or not provider:
            continue
        key = f"discover|{sport}|{date_str}|{provider}"
        if attempt.get("outcome") == "failure":
            lstore.record_event(
                "provider_failed",
                sport=sport,
                provider=provider,
                outcome=attempt.get("failure_category"),
                detail=attempt,
                event_key=key + "|failed",
            )
            continue
        lstore.record_event(
            "provider_queried",
            sport=sport,
            provider=provider,
            outcome=attempt.get("outcome"),
            detail=attempt,
            event_key=key,
        )
        if attempt.get("outcome") == "empty":
            lstore.record_event(
                "provider_no_matching_fixture",
                sport=sport,
                provider=provider,
                detail={"date": date_str, "empty_is_not_proof": True},
                event_key=key + "|empty",
            )
    for fixture in outcome.get("fixtures", []):
        fixture_id = (fixture.get("fixture") or {}).get("id") or fixture.get("id")
        if fixture.get("match_status") == "merged":
            lstore.record_event(
                "provider_observation_merged",
                sport=sport,
                provider=(fixture.get("provider_provenance") or {}).get("provider"),
                outcome="merged",
                detail={
                    "fixture_id": str(fixture_id),
                    "date": date_str,
                    "providers": fixture.get("merged_providers"),
                    "provider_fixture_ids": fixture.get("provider_fixture_ids"),
                    "field_provenance": fixture.get("field_provenance"),
                },
                event_key=f"merge|{sport}|{date_str}|{fixture_id}",
            )
        for conflict in fixture.get("conflicts", []):
            lstore.record_event(
                "provider_conflict_detected",
                sport=sport,
                provider=(fixture.get("provider_provenance") or {}).get("provider"),
                outcome=conflict.get("field"),
                detail={"fixture_id": str(fixture_id), "date": date_str, **conflict},
                event_key=f"conflict|{sport}|{fixture_id}|{conflict.get('field')}",
            )
    for record in outcome.get("unmatched", []):
        native = (record.get("fixture") or {}).get("id") or record.get("id")
        lstore.record_event(
            "identity_unresolved",
            sport=sport,
            provider=(record.get("provider_provenance") or {}).get("provider"),
            outcome=record.get("identity_unresolved_reason"),
            detail={"fixture_id": str(native), "date": date_str, "candidates": record.get("identity_candidates")},
            event_key=f"unresolved|{sport}|{date_str}|{native}",
        )


def provider_dates_for_local_day(date_str: str) -> List[str]:
    """Every provider scoreboard date needed to cover one local calendar day.

    The local day is a half-open UTC interval; providers index scoreboards by
    their own calendar date (ESPN by US local day, FotMob by UTC day). Requesting
    every UTC date the interval touches, then filtering against the interval, is
    the only way to include a fixture near local midnight without inventing one
    from another day."""
    start, end = time_utils.local_date_bounds_utc(str(date_str)[:10])
    last = end - dt.timedelta(seconds=1)
    return sorted({start.date().isoformat(), last.date().isoformat()})


def _football_fixtures_for_date(date_str: str) -> Dict[str, Any]:
    """Discover one day from every eligible provider and merge at fixture level.

    No provider is skipped because another one returned fixtures: a provider
    returning some fixtures must not prevent another eligible provider from
    being queried. Unambiguous matches are merged with field-level provenance;
    ambiguous or conflicting records stay separate with an explicit reason.
    """
    import fixture_merger

    outcome = fixture_merger.discover(
        "football",
        date_str,
        FOOTBALL_COMPETITIONS,
        dates=provider_dates_for_local_day(date_str),
    )
    _record_discovery_events("football", date_str, outcome)
    accepted = [
        fixture
        for fixture in _accept_football(outcome["fixtures"])
        if _in_discovery_local_day((fixture.get("fixture") or {}).get("date"), date_str)
    ]
    return {
        "fixtures": accepted,
        "providers_used": [
            attempt["provider"]
            for attempt in outcome["attempts"]
            if int(attempt.get("count") or 0) > 0
        ],
        "errors": outcome["errors"],
        "attempts": outcome["attempts"],
        "merged": outcome["merged_count"],
        "unmatched": outcome["unmatched_count"],
        "conflicts": outcome["conflicts"],
    }


def _basketball_games_for_date(date_str: str) -> Dict[str, Any]:
    """Discover one day from every eligible basketball provider.

    ESPN NBA is the active source: it is keyless and publishes the scoreboard,
    per-game status and season scoring history the model needs. API-Basketball is
    retired from active acquisition and is never queried here.
    """
    import fixture_merger

    outcome = fixture_merger.discover(
        "basketball",
        date_str,
        BASKETBALL_COMPETITIONS,
        dates=provider_dates_for_local_day(date_str),
    )
    _record_discovery_events("basketball", date_str, outcome)
    accepted = [
        game
        for game in outcome["fixtures"]
        if (game.get("league") or {}).get("id") in BASKETBALL_COMPETITIONS
        and _in_discovery_local_day(game.get("date"), date_str)
    ]
    return {
        "games": accepted,
        "errors": outcome["errors"],
        "providers_used": [
            attempt["provider"]
            for attempt in outcome["attempts"]
            if int(attempt.get("count") or 0) > 0
        ],
        "attempts": outcome["attempts"],
        "merged": outcome["merged_count"],
        "unmatched": outcome["unmatched_count"],
        "conflicts": outcome["conflicts"],
    }


def _football_identity(fixture: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    fixture_data = fixture.get("fixture") or {}
    league = fixture.get("league") or {}
    teams = fixture.get("teams") or {}
    home = teams.get("home") or {}
    away = teams.get("away") or {}
    fixture_id = fixture_data.get("id")
    if not fixture_id or not league.get("id"):
        return None
    provenance = fixture.get("provider_provenance") or {}
    return {
        "sport": "football",
        "provider": provenance.get("provider") or fixture.get("source") or DEFAULT_PROVIDER.get("football") or "",
        "provider_fixture_id": str(fixture_id),
        "league_id": league.get("id"),
        "season": league.get("season"),
        "kickoff_at": fixture_data.get("date"),
        "home_provider_id": home.get("id"),
        "away_provider_id": away.get("id"),
        "home_name": home.get("name"),
        "away_name": away.get("name"),
        "status": (fixture_data.get("status") or {}).get("short"),
    }


def _basketball_identity(game: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    league = game.get("league") or {}
    teams = game.get("teams") or {}
    home = teams.get("home") or {}
    away = teams.get("away") or {}
    game_id = game.get("id")
    if not game_id or not league.get("id"):
        return None
    provenance = game.get("provider_provenance") or {}
    return {
        "sport": "basketball",
        "provider": provenance.get("provider") or game.get("source") or DEFAULT_PROVIDER.get("basketball") or "",
        "provider_fixture_id": str(game_id),
        "league_id": league.get("id"),
        "season": league.get("season"),
        "kickoff_at": game.get("date"),
        "home_provider_id": home.get("id"),
        "away_provider_id": away.get("id"),
        "home_name": home.get("name"),
        "away_name": away.get("name"),
        "status": get_status_short(game, sport="basketball"),
    }


def _canonical_team_id(
    name: Optional[str], provider: str, provider_id: Any, league_id: Any, sport: str = "football"
) -> Optional[str]:
    if not name:
        return None
    try:
        import team_identity

        resolved = team_identity.resolve_canonical_team_id(
            name, provider, provider_id, league_id=league_id, sport=sport
        )
    except Exception:
        return None
    return str(resolved) if resolved is not None else None


def _persist_identity(identity: Dict[str, Any]) -> Dict[str, Any]:
    resolution_started = dt.datetime.now(dt.timezone.utc)
    home_canonical = _canonical_team_id(
        identity.get("home_name"),
        identity["provider"],
        identity.get("home_provider_id"),
        identity.get("league_id"),
        identity.get("sport", "football"),
    )
    away_canonical = _canonical_team_id(
        identity.get("away_name"),
        identity["provider"],
        identity.get("away_provider_id"),
        identity.get("league_id"),
        identity.get("sport", "football"),
    )
    resolution_ms = (dt.datetime.now(dt.timezone.utc) - resolution_started).total_seconds() * 1000.0
    persistence_started = dt.datetime.now(dt.timezone.utc)

    # Provider-native ids are namespaced: the same numeric id from two providers
    # is not the same fixture. Legacy rows keyed by the bare id stay addressable
    # for the providers that created them.
    scoped_key = f"{identity['provider']}:{identity['provider_fixture_id']}"
    existing = lstore.get_lifecycle_by_fixture(identity["sport"], scoped_key)
    # Legacy rows written before API-Football and API-Basketball were retired are
    # keyed by the bare provider id; they stay addressable but are never re-created.
    if existing is None and identity["provider"] in ("api_football", "api_basketball"):
        existing = lstore.get_lifecycle_by_fixture(identity["sport"], str(identity["provider_fixture_id"]))
    if existing is not None:
        updates: Dict[str, Any] = {}
        # Never overwrite an already verified canonical identity.
        if not existing.get("home_team_id") and home_canonical:
            updates["home_team_id"] = home_canonical
        if not existing.get("away_team_id") and away_canonical:
            updates["away_team_id"] = away_canonical
        changed = bool(updates)
        if updates:
            existing = lstore.update_lifecycle(existing["lifecycle_id"], **updates) or existing
        if (
            existing.get("stage") in ("DISCOVERED", "IDENTITY_RESOLVED")
            and existing.get("home_team_id")
            and existing.get("away_team_id")
        ):
            existing = _advance(existing, "IDENTITY_RESOLVED")
            existing = _advance(existing, "TRACKED")
            changed = True
        existing["_discovery_persist_action"] = "updated" if changed else "unchanged"
        existing["_discovery_identity_ms"] = resolution_ms
        existing["_discovery_persistence_ms"] = (
            dt.datetime.now(dt.timezone.utc) - persistence_started
        ).total_seconds() * 1000.0
        return existing

    record = {
        "lifecycle_id": f"{identity['sport']}:{scoped_key}",
        "sport": identity["sport"],
        "canonical_fixture_key": scoped_key,
        "provider": identity["provider"],
        "provider_fixture_id": identity["provider_fixture_id"],
        "league_id": identity.get("league_id"),
        "season": identity.get("season"),
        # Canonical identity fields never carry provider-native ids.
        "home_team_id": home_canonical,
        "away_team_id": away_canonical,
        "kickoff_at": identity.get("kickoff_at"),
        "stage": "DISCOVERED",
        "provider_status": identity.get("status"),
    }
    row = lstore.upsert_lifecycle(record)
    if row.get("stage") == "DISCOVERED" and row.get("home_team_id") and row.get("away_team_id"):
        row = _advance(row, "IDENTITY_RESOLVED")
        row = _advance(row, "TRACKED")
    row["_discovery_persist_action"] = "inserted"
    row["_discovery_identity_ms"] = resolution_ms
    row["_discovery_persistence_ms"] = (
        dt.datetime.now(dt.timezone.utc) - persistence_started
    ).total_seconds() * 1000.0
    return row


def _fixture_native_key(payload: Dict[str, Any], sport: str) -> Optional[str]:
    if sport == "football":
        value = (payload.get("fixture") or {}).get("id")
    else:
        value = payload.get("id")
    return str(value) if value not in (None, "") else None


def _record_identity_event(row: Dict[str, Any], sport: str, identity: Dict[str, Any]) -> None:
    """Record the identity outcome for a lifecycle row exactly once per stage."""
    resolved = bool(row.get("home_team_id") and row.get("away_team_id"))
    lstore.record_event(
        "fixture_identity_resolved" if resolved else "identity_unresolved",
        sport=sport,
        lifecycle_id=row.get("lifecycle_id"),
        provider=identity.get("provider"),
        stage=row.get("stage"),
        outcome="resolved" if resolved else "canonical_team_identity_missing",
        detail={
            "provider_fixture_id": identity.get("provider_fixture_id"),
            "league_id": identity.get("league_id"),
            "season": identity.get("season"),
            "kickoff_at": identity.get("kickoff_at"),
            "home_team_id": row.get("home_team_id"),
            "away_team_id": row.get("away_team_id"),
            "provider_fixture_ids": (identity.get("provider_fixture_ids") or {}),
        },
        event_key=f"identity|{row.get('lifecycle_id')}|{row.get('stage')}",
    )


def discover(
    sport: Optional[str] = None,
    horizon_days: int = DISCOVERY_HORIZON_DAYS,
    start_date: Optional[str] = None,
) -> Dict[str, Any]:
    sports = [sport] if sport in ("football", "basketball") else ["football", "basketball"]
    rows: List[Dict[str, Any]] = []
    provider_attempts: List[Dict[str, Any]] = []
    errors: List[str] = []
    provider_counts: Dict[str, int] = {}
    timings_ms: Dict[str, float] = {
        "provider_acquisition": 0.0,
        "identity_resolution": 0.0,
        "persistence": 0.0,
        "identity_and_persistence": 0.0,
    }
    run_started = dt.datetime.now(dt.timezone.utc)

    def _elapsed(started: float) -> float:
        return (dt.datetime.now(dt.timezone.utc) - started).total_seconds() * 1000.0

    # One bounded identity scope per discovery run: repeated clubs across the
    # 14-day horizon and across providers are resolved once, and a long-running
    # process never answers from a mapping changed since the previous run.
    try:
        import team_identity

        team_identity.begin_resolution_scope()
    except Exception:  # pragma: no cover - identity layer is optional at runtime
        team_identity = None

    try:
        # Discovery acquires provider data outside any connection scope. Only
        # the bounded persistence phase inside _discover_days opens one.
        result = _discover_days(
            sports,
            horizon_days=horizon_days,
            start_date=start_date,
            rows=rows,
            counters={
                "identity_failures": 0,
                "identity_resolved": 0,
                "deferred_placeholders": 0,
                "persisted": 0,
                "merged_fixtures": 0,
                "unmatched_fixtures": 0,
                "provider_conflicts": 0,
                "new_fixtures": 0,
                "rediscovered_fixtures": 0,
                "persistence_attempts": 0,
                "rows_inserted": 0,
                "rows_updated": 0,
                "rows_unchanged": 0,
                "deferred_placeholder_records": 0,
                "accepted_records": 0,
                "attempt_records_processed": 0,
                "provider_record_counts": {},
                "accepted_provider_counts": {},
                "_deferred_keys": set(),
            },
            provider_attempts=provider_attempts,
            errors=errors,
            provider_counts=provider_counts,
            timings_ms=timings_ms,
            elapsed=_elapsed,
        )
        result["timings_ms"]["total"] = round(_elapsed(run_started), 1)
        return result
    finally:
        if team_identity is not None:
            try:
                team_identity.end_resolution_scope()
            except Exception:  # pragma: no cover - defensive
                pass


def _run_with_connection_retry(operation, *args, retries: int = 2, **kwargs):
    """Retry a bounded idempotent DB operation after a dropped connection.

    Only connection-loss errors are retried. The failed connection is dropped
    from the active scope and the next call reconnects; existing rows and stable
    event keys make the retry safe against duplicates.
    """
    last_exc = None
    for attempt in range(retries):
        try:
            return operation(*args, **kwargs)
        except Exception as exc:
            last_exc = exc
            if attempt >= retries - 1 or not lstore.is_connection_error(exc):
                raise
            lstore.invalidate_active_connection()
    raise last_exc


def _persist_identity_with_retry(identity: Dict[str, Any]) -> Dict[str, Any]:
    return _run_with_connection_retry(_persist_identity, identity)


def _discover_days(
    sports: List[str],
    *,
    horizon_days: int,
    start_date: Optional[str],
    rows: List[Dict[str, Any]],
    counters: Dict[str, Any],
    provider_attempts: List[Dict[str, Any]],
    errors: List[str],
    provider_counts: Dict[str, int],
    timings_ms: Dict[str, float],
    elapsed,
) -> Dict[str, Any]:
    """The bounded per-day discovery loop, instrumented per stage."""
    identity_failures = counters["identity_failures"]
    identity_resolved = counters["identity_resolved"]
    persisted = counters["persisted"]
    merged_fixtures = counters["merged_fixtures"]
    unmatched_fixtures = counters["unmatched_fixtures"]
    provider_conflicts = counters["provider_conflicts"]
    new_fixtures = counters.get("new_fixtures", 0)
    rediscovered_fixtures = counters.get("rediscovered_fixtures", 0)
    persistence_attempts = counters.get("persistence_attempts", 0)
    rows_inserted = counters.get("rows_inserted", 0)
    rows_updated = counters.get("rows_updated", 0)
    rows_unchanged = counters.get("rows_unchanged", 0)
    deferred_placeholder_records = counters.get("deferred_placeholder_records", 0)
    accepted_records = counters.get("accepted_records", 0)
    attempt_records_processed = counters.get("attempt_records_processed", 0)
    provider_record_counts = counters.setdefault("provider_record_counts", {})
    accepted_provider_counts = counters.setdefault("accepted_provider_counts", {})
    deferred_keys = counters.setdefault("_deferred_keys", set())
    for key in ("provider_acquisition", "identity_resolution", "persistence", "identity_and_persistence"):
        timings_ms.setdefault(key, 0.0)

    seen_lifecycle_ids: set = set()
    recorded_identity_events: set = set()

    def _note_attempts(attempts, sport: str, day: str) -> None:
        nonlocal attempt_records_processed
        for attempt in attempts or []:
            provider_attempts.append({**attempt, "sport": sport, "date": day})
            count = int(attempt.get("count") or 0)
            if count:
                attempt_records_processed += count
                provider = attempt.get("provider") or "unknown"
                provider_record_counts[provider] = provider_record_counts.get(provider, 0) + count

    def _note_accepted(provider: Optional[str]) -> None:
        nonlocal accepted_records
        accepted_records += 1
        name = provider or "unknown"
        accepted_provider_counts[name] = accepted_provider_counts.get(name, 0) + 1

    def _note_persist_action(row: Any, track_fixture: bool = True) -> None:
        nonlocal rows_inserted, rows_updated, rows_unchanged, new_fixtures, rediscovered_fixtures
        if not isinstance(row, dict):
            return
        action = row.get("_discovery_persist_action")
        if action == "inserted":
            rows_inserted += 1
        elif action == "updated":
            rows_updated += 1
        elif action == "unchanged":
            rows_unchanged += 1
        if not track_fixture:
            return
        lifecycle_id = row.get("lifecycle_id")
        if lifecycle_id and lifecycle_id not in seen_lifecycle_ids:
            seen_lifecycle_ids.add(lifecycle_id)
            if action == "inserted":
                new_fixtures += 1
            elif action in ("updated", "unchanged"):
                rediscovered_fixtures += 1

    # Phase 1: external provider acquisition. No lifecycle connection scope is
    # open here, so a slow ESPN request never holds a database connection.
    acquired: List[Dict[str, Any]] = []
    for day in calendar_days(horizon_days, start_date=start_date):
        day_payload: Dict[str, Any] = {"day": day, "football": None, "basketball": None}
        if "football" in sports:
            acquisition_started = dt.datetime.now(dt.timezone.utc)
            football = _football_fixtures_for_date(day)
            timings_ms["provider_acquisition"] += elapsed(acquisition_started)
            errors.extend(football["errors"])
            _note_attempts(football.get("attempts"), "football", day)
            merged_fixtures += int(football.get("merged") or 0)
            unmatched_fixtures += int(football.get("unmatched") or 0)
            provider_conflicts += len(football.get("conflicts") or [])
            for provider in football["providers_used"]:
                provider_counts[provider] = provider_counts.get(provider, 0) + 1
            day_payload["football"] = football
        if "basketball" in sports:
            acquisition_started = dt.datetime.now(dt.timezone.utc)
            basketball = _basketball_games_for_date(day)
            timings_ms["provider_acquisition"] += elapsed(acquisition_started)
            errors.extend(basketball["errors"])
            _note_attempts(basketball.get("attempts"), "basketball", day)
            merged_fixtures += int(basketball.get("merged") or 0)
            unmatched_fixtures += int(basketball.get("unmatched") or 0)
            provider_conflicts += len(basketball.get("conflicts") or [])
            for provider in basketball["providers_used"]:
                provider_counts[provider] = provider_counts.get(provider, 0) + 1
            day_payload["basketball"] = basketball
        acquired.append(day_payload)

    # Phase 2: bounded persistence/read work. One connection is reused only for
    # this DB phase; it is released before discovery returns or raises.
    if acquired:
        with lstore.connection_scope():
            for day_payload in acquired:
                day = day_payload["day"]
                football = day_payload["football"]
                if football is not None:
                    for fixture in football["fixtures"]:
                        _note_accepted(
                            (fixture.get("provider_provenance") or {}).get("provider")
                            or fixture.get("source")
                            or DEFAULT_PROVIDER.get("football")
                        )
                        identity = _football_identity(fixture)
                        if identity is None:
                            identity_failures += 1
                            _run_with_connection_retry(
                                lstore.record_event,
                                "identity_unresolved",
                                sport="football",
                                outcome="missing_fixture_or_league_identity",
                                detail={"date": day},
                                event_key=f"identity-unresolved|football|{day}|{_fixture_native_key(fixture, 'football')}",
                            )
                            continue
                        if _fixture_has_placeholder(fixture, "football"):
                            deferred_placeholder_records += 1
                            persistence_attempts += 1
                            placeholder_started = dt.datetime.now(dt.timezone.utc)
                            placeholder_row = _run_with_connection_retry(
                                _persist_deferred_placeholder, identity, "football", day
                            )
                            placeholder_ms = elapsed(placeholder_started)
                            timings_ms["identity_and_persistence"] += placeholder_ms
                            timings_ms["persistence"] += placeholder_ms
                            if (
                                isinstance(placeholder_row, dict)
                                and placeholder_row.get("lifecycle_id")
                                and placeholder_row.get("error_class") == "deferred_placeholder_participant"
                            ):
                                deferred_keys.add(placeholder_row["lifecycle_id"])
                            _note_persist_action(placeholder_row, track_fixture=False)
                            continue
                        identity_started = dt.datetime.now(dt.timezone.utc)
                        row = _persist_identity_with_retry(identity)
                        persistence_attempts += 1
                        timings_ms["identity_and_persistence"] += elapsed(identity_started)
                        if isinstance(row, dict):
                            timings_ms["identity_resolution"] += float(row.get("_discovery_identity_ms") or 0.0)
                            timings_ms["persistence"] += float(row.get("_discovery_persistence_ms") or 0.0)
                        _note_persist_action(row)
                        if row and row.get("home_team_id") and row.get("away_team_id"):
                            identity_resolved += 1
                        persisted += 1
                        rows.append(row)
                        if row:
                            event_key = (row.get("lifecycle_id"), row.get("stage"))
                            if event_key not in recorded_identity_events:
                                recorded_identity_events.add(event_key)
                                _run_with_connection_retry(
                                    _record_identity_event, row, "football", identity
                                )
                basketball = day_payload["basketball"]
                if basketball is not None:
                    for game in basketball["games"]:
                        _note_accepted(
                            (game.get("provider_provenance") or {}).get("provider")
                            or game.get("source")
                            or DEFAULT_PROVIDER.get("basketball")
                        )
                        identity = _basketball_identity(game)
                        if identity is None:
                            identity_failures += 1
                            _run_with_connection_retry(
                                lstore.record_event,
                                "identity_unresolved",
                                sport="basketball",
                                outcome="missing_game_or_league_identity",
                                detail={"date": day},
                                event_key=f"identity-unresolved|basketball|{day}|{_fixture_native_key(game, 'basketball')}",
                            )
                            continue
                        if _fixture_has_placeholder(game, "basketball"):
                            deferred_placeholder_records += 1
                            persistence_attempts += 1
                            placeholder_started = dt.datetime.now(dt.timezone.utc)
                            placeholder_row = _run_with_connection_retry(
                                _persist_deferred_placeholder, identity, "basketball", day
                            )
                            placeholder_ms = elapsed(placeholder_started)
                            timings_ms["identity_and_persistence"] += placeholder_ms
                            timings_ms["persistence"] += placeholder_ms
                            if (
                                isinstance(placeholder_row, dict)
                                and placeholder_row.get("lifecycle_id")
                                and placeholder_row.get("error_class") == "deferred_placeholder_participant"
                            ):
                                deferred_keys.add(placeholder_row["lifecycle_id"])
                            _note_persist_action(placeholder_row, track_fixture=False)
                            continue
                        identity_started = dt.datetime.now(dt.timezone.utc)
                        row = _persist_identity_with_retry(identity)
                        persistence_attempts += 1
                        timings_ms["identity_and_persistence"] += elapsed(identity_started)
                        if isinstance(row, dict):
                            timings_ms["identity_resolution"] += float(row.get("_discovery_identity_ms") or 0.0)
                            timings_ms["persistence"] += float(row.get("_discovery_persistence_ms") or 0.0)
                        _note_persist_action(row)
                        if row and row.get("home_team_id") and row.get("away_team_id"):
                            identity_resolved += 1
                        persisted += 1
                        rows.append(row)
                        if row:
                            event_key = (row.get("lifecycle_id"), row.get("stage"))
                            if event_key not in recorded_identity_events:
                                recorded_identity_events.add(event_key)
                                _run_with_connection_retry(
                                    _record_identity_event, row, "basketball", identity
                                )

    unique = {row["lifecycle_id"]: row for row in rows if row}
    deferred_placeholders = len(deferred_keys) if deferred_keys else deferred_placeholder_records
    if attempt_records_processed:
        provider_records_processed = attempt_records_processed
        final_provider_record_counts = provider_record_counts
    else:
        provider_records_processed = accepted_records
        final_provider_record_counts = accepted_provider_counts
    # A discovery pass that finds nothing while providers were reporting errors
    # is an outage, not an empty fixture list. Individual provider errors on an
    # otherwise productive pass stay informational.
    stage_failures: List[Dict[str, Any]] = []
    if not unique and errors:
        stage_failures.append(
            {
                "error_class": "discovery_failed",
                "error": "no fixtures discovered and providers reported errors",
                "errors": errors[:5],
            }
        )
    provider_failures = [
        attempt for attempt in provider_attempts if attempt.get("outcome") == "failure"
    ]
    if stage_failures:
        status = "failed"
    elif errors or provider_failures:
        status = "partial"
    else:
        status = "success"
    prematch_candidate_stages = set(PREMATCH_QUEUE_STAGES) | {PREMATCH_REFRESH_STAGE}
    return {
        "stage": "discover",
        "status": status,
        "stage_failures": stage_failures,
        "horizon_days": horizon_days,
        "start_date": start_date,
        "competitions": {"football": FOOTBALL_COMPETITIONS, "basketball": BASKETBALL_COMPETITIONS},
        "discovered": len(unique),
        "new_fixtures": new_fixtures,
        "rediscovered_fixtures": rediscovered_fixtures,
        "tracked": sum(1 for row in unique.values() if is_active_tracked_stage(row.get("stage"))),
        "prematch_candidates": sum(
            1 for row in unique.values() if row.get("stage") in prematch_candidate_stages
        ),
        "unresolved": sum(
            1
            for row in unique.values()
            if row.get("stage") == "DISCOVERED"
            and row.get("error_class") != "deferred_placeholder_participant"
        ),
        "identity_failures": identity_failures,
        "identity_resolved": identity_resolved,
        "deferred_placeholders": deferred_placeholders,
        "deferred_placeholder_records": deferred_placeholder_records,
        "persisted": persisted,
        "persistence_attempts": persistence_attempts,
        "rows_inserted": rows_inserted,
        "rows_updated": rows_updated,
        "rows_unchanged": rows_unchanged,
        "provider_records_processed": provider_records_processed,
        "provider_record_counts": final_provider_record_counts,
        "provider_error_count": len(errors),
        "merged_fixtures": merged_fixtures,
        "unmatched_fixtures": unmatched_fixtures,
        "provider_conflicts": provider_conflicts,
        "provider_attempts": provider_attempts,
        "provider_counts": provider_counts,
        "timings_ms": {name: round(value, 1) for name, value in timings_ms.items()},
        "errors": errors[:10],
    }


# ---------------------------------------------------------------------------
# Autonomous adoption of already-in-play fixtures
# ---------------------------------------------------------------------------

def _live_fixtures(sport: str) -> List[Dict[str, Any]]:
    """Every currently in-play fixture from providers verified for live scores.

    This is deliberately independent of pre-match discovery: a fixture that was
    never tracked can still be found here. Only providers whose registry entry
    verifies live score acquisition are queried, and only configured
    competitions are returned. Nothing is invented when a provider is silent.
    """
    now = dt.datetime.now(dt.timezone.utc)
    days = [
        (now + dt.timedelta(days=offset)).date().isoformat()
        for offset in LIVE_DISCOVERY_DATE_OFFSETS
    ]
    competitions = FOOTBALL_COMPETITIONS if sport == "football" else BASKETBALL_COMPETITIONS
    found: List[Dict[str, Any]] = []
    seen: set = set()

    def add(payload: Any, provider: Optional[str] = None) -> None:
        if not isinstance(payload, dict):
            return
        provenance = payload.get("provider_provenance")
        provenance = provenance if isinstance(provenance, dict) else {}
        name = provenance.get("provider") or provider
        if not name:
            return
        league_id = (payload.get("league") or {}).get("id")
        if league_id not in competitions:
            return
        if not is_live_match(payload, sport=sport):
            return
        native = _fixture_native_key(payload, sport)
        if not native:
            return
        key = (str(name), native)
        if key in seen:
            return
        seen.add(key)
        if provenance.get("provider") == name:
            found.append(payload)
        else:
            found.append({**payload, "provider_provenance": {**provenance, "provider": name}})

    if sport == "football":
        if provider_registry.supports("espn_soccer", "live", "score"):
            for day in days:
                for league_id in FOOTBALL_COMPETITIONS:
                    try:
                        fixtures = live_providers.espn_soccer_fixtures(day, [league_id])
                    except Exception as exc:
                        provider_registry.record_health(
                            "espn_soccer", ok=False, failure_category=type(exc).__name__
                        )
                        continue
                    provider_registry.record_health("espn_soccer", ok=True)
                    for fixture in fixtures:
                        add(fixture)
        return found

    if provider_registry.supports("espn_nba", "live", "score"):
        for day in days:
            try:
                games = live_providers.espn_nba_games(day)
            except Exception as exc:
                provider_registry.record_health(
                    "espn_nba", ok=False, failure_category=type(exc).__name__
                )
                continue
            provider_registry.record_health("espn_nba", ok=True)
            for game in games:
                add(game)
    return found


def _adopt_live_fixture(row: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    """Move an untracked in-play fixture to LIVE without a PRE_MATCH snapshot.

    Provenance is recorded exactly once per fixture; repeated polling cycles
    therefore refresh nothing and cannot create a second adoption.
    """
    sport = row["sport"]
    status = get_status_short(payload, sport=sport)
    if not is_live_match(payload, sport=sport):
        raise LifecycleTransitionError(f"payload is not in play ({status or 'unknown'})")

    if row.get("stage") not in ("LIVE", "INPLAY_OBSERVATION_RECORDED"):
        row = _advance(row, "LIVE", provider_status=status)
    else:
        row = lstore.update_lifecycle(row["lifecycle_id"], provider_status=status) or row

    kickoff_ref = str(row.get("kickoff_at") or row.get("provider_fixture_id"))
    fields = _observation_fields(sport, payload)
    stamp = _now()
    lstore.record_observation(
        lifecycle_id=row["lifecycle_id"],
        provider=row.get("provider") or "",
        context="live_adoption",
        observation_timestamp=stamp,
        provider_status=status,
        observed_fields=fields,
        payload=payload,
        parser_version=(provider_registry.get_provider(row.get("provider") or "") or {}).get(
            "parser_version"
        ),
        provenance={
            "provider": row.get("provider"),
            "adoption": "mid_match",
            "kickoff_at": row.get("kickoff_at"),
            "retrieved_at": payload.get("retrieved_at"),
            "had_prematch_snapshot": False,
        },
        provider_fixture_id=row["provider_fixture_id"],
        observation_key=f"{row['lifecycle_id']}|live_adoption|{kickoff_ref}",
    )
    lstore.record_event(
        "fixture_adopted_live",
        sport=sport,
        lifecycle_id=row["lifecycle_id"],
        provider=row.get("provider"),
        stage="LIVE",
        outcome=status,
        detail={
            "provider_fixture_id": row.get("provider_fixture_id"),
            "league_id": row.get("league_id"),
            "kickoff_at": row.get("kickoff_at"),
            "adoption_reason": "discovered_in_play_without_prematch_snapshot",
            "had_prematch_snapshot": False,
            "observed": fields,
            "retrieved_at": payload.get("retrieved_at"),
        },
        event_key=f"adopt-live|{row['lifecycle_id']}|{kickoff_ref}",
    )
    return row


LIVE_ADOPTION_SKIP_STAGES = {
    "PREMATCH_SNAPSHOT_SAVED",
    "LIVE",
    "INPLAY_OBSERVATION_RECORDED",
    "FINAL_RESULT_PENDING",
    "FINAL_RESULT_VERIFIED",
    "PREDICTION_GRADED",
    "HISTORICAL_RECORD_UPDATED",
    "MODEL_EVALUATED",
    "LEARNING_UPDATE_COMPLETED",
}


def adopt_live(sport: Optional[str] = None, limit: Optional[int] = None) -> Dict[str, Any]:
    """Adopt every eligible in-play fixture that has no live lifecycle yet.

    Entry path 2 of the lifecycle: live discovery -> identity resolution ->
    adoption -> LIVE observation -> LIVE prediction, with no dependency on a
    pre-match snapshot, a manual command or a manual database insert. Resolved
    identities are required; an unresolved fixture is left untouched and is
    retried on the next cycle.
    """
    sports = [sport] if sport in ("football", "basketball") else ["football", "basketball"]
    considered = adopted = already_tracked = unresolved = ineligible = 0
    inplay_snapshots = 0
    stage_failures: List[Dict[str, Any]] = []
    budget = int(limit) if limit is not None else None

    for scope in sports:
        try:
            candidates = _live_fixtures(scope)
        except Exception as exc:
            stage_failures.append(
                {"sport": scope, "error_class": type(exc).__name__, "error": str(exc)[:300]}
            )
            continue
        for payload in candidates:
            if budget is not None and considered >= budget:
                break
            considered += 1
            identity = _football_identity(payload) if scope == "football" else _basketball_identity(payload)
            if identity is None:
                unresolved += 1
                continue
            competitions = FOOTBALL_COMPETITIONS if scope == "football" else BASKETBALL_COMPETITIONS
            if identity.get("league_id") not in competitions:
                ineligible += 1
                continue
            try:
                row = _persist_identity(identity)
            except Exception as exc:
                stage_failures.append(
                    {
                        "sport": scope,
                        "provider_fixture_id": identity.get("provider_fixture_id"),
                        "error_class": type(exc).__name__,
                        "error": str(exc)[:300],
                    }
                )
                continue
            if not row.get("home_team_id") or not row.get("away_team_id"):
                unresolved += 1
                continue
            if row.get("stage") in LIVE_ADOPTION_SKIP_STAGES:
                already_tracked += 1
                continue
            try:
                row = _adopt_live_fixture(row, payload)
            except LifecycleTransitionError:
                # Another worker advanced the row first; the next cycle continues.
                continue
            except Exception as exc:
                _fail(row, exc, "live_adoption_error")
                stage_failures.append(
                    {
                        "sport": scope,
                        "lifecycle_id": row.get("lifecycle_id"),
                        "error_class": type(exc).__name__,
                        "error": str(exc)[:300],
                    }
                )
                continue
            adopted += 1
            try:
                if _inplay_snapshot(row, payload) is not None:
                    inplay_snapshots += 1
            except LifecycleTransitionError:
                pass
            except Exception as exc:
                _fail(row, exc, "inplay_prediction_error")

    return {
        "stage": "adopt-live",
        "sport": sport,
        "considered": considered,
        "adopted": adopted,
        "already_tracked": already_tracked,
        "unresolved": unresolved,
        "ineligible": ineligible,
        "inplay_snapshots": inplay_snapshots,
        "stage_failures": stage_failures[:20],
    }


# ---------------------------------------------------------------------------
# Pre-match prediction
# ---------------------------------------------------------------------------

def _kickoff_key(kickoff: Any) -> str:
    parsed = _parse(kickoff)
    return parsed.isoformat() if parsed is not None else str(kickoff or "unknown")


def _cycle_generation(now: Optional[dt.datetime] = None) -> str:
    """Deterministic refresh generation for the configured interval.

    Every process computes the same bucket for the same instant, so a retry or
    a second worker reuses the generation instead of inventing a new one.
    """
    interval = float(getattr(config, "PREMATCH_REFRESH_INTERVAL_HOURS", 6.0) or 6.0)
    seconds = max(60.0, interval * 3600.0)
    moment = now or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return f"g{int(moment.timestamp() // seconds)}"


def _snapshot_key(
    sport: str, fixture_id: Any, context: str, kickoff: Any, generation: Optional[str] = None
) -> str:
    """Stable per-generation key: a retry reuses it, a new cycle differs."""
    base = f"{sport}:{fixture_id}:{context}:{_kickoff_key(kickoff)}"
    return f"{base}:{generation}" if generation else base


def _prematch_cycle_key(row: Dict[str, Any], now: Optional[dt.datetime] = None) -> str:
    return _snapshot_key(
        str(row.get("sport")),
        row.get("provider_fixture_id"),
        "PRE_MATCH",
        row.get("kickoff_at"),
        _cycle_generation(now),
    )


def _refresh_due(row: Dict[str, Any], now: Optional[dt.datetime] = None) -> bool:
    """True when the stored snapshot belongs to an older refresh generation."""
    return str(row.get("prediction_cycle_key") or "") != _prematch_cycle_key(row, now)


def _calibrator(sport: str, league_id: Any, season: Any, cutoff: Any):
    try:
        import calibration

        return calibration.load_active_calibrator(
            sport=sport, league_id=league_id, season=season, cutoff_timestamp=cutoff
        )
    except Exception:
        return None


def _persist_cycle_key(row: Dict[str, Any], key: str) -> Dict[str, Any]:
    """Persist a non-pre-match cycle key (used by live snapshot buckets)."""
    if row.get("prediction_cycle_key") == key:
        return row
    return lstore.update_lifecycle(row["lifecycle_id"], prediction_cycle_key=key) or row


def _cycle_snapshot_persisted(key: str) -> bool:
    """True when the immutable snapshot for this exact generation exists."""
    import storage

    try:
        return storage.prediction_snapshot_id_for_key(key) is not None
    except Exception:
        # An unreadable snapshot table must not manufacture ownership: the
        # idempotent insert below is still safe, so proceeding is the honest
        # recovery path rather than pretending the generation is complete.
        return False


def _claim_cycle(row: Dict[str, Any], key: str) -> Tuple[Dict[str, Any], bool]:
    """Claim this refresh generation atomically before the snapshot side effect.

    Returns the freshest row and whether this worker must produce the snapshot.

    * The database update is the only source of ownership: exactly one worker
      changes the stored cycle key, and only that worker's ``rowcount`` is 1.
    * The loser of an overlapping cycle re-reads the row. If the snapshot for
      the generation is already persisted it does no work and reuses it.
    * A stored cycle key without its snapshot means the previous owner stopped
      between the claim and the insert. That is a crash retry, not a second
      owner, so this worker continues to the idempotent insert instead of
      leaving the generation permanently unrecovered.
    * The insert itself is serialised on the idempotency key, so two workers
      that both continue can still persist at most one snapshot.
    """
    if row.get("prediction_cycle_key") == key:
        return row, not _cycle_snapshot_persisted(key)
    won = bool(
        lstore.claim_prediction_cycle(
            row["lifecycle_id"], key, expected_stage=row.get("stage")
        )
    )
    fresh = lstore.get_lifecycle(row["lifecycle_id"]) or row
    if won:
        return fresh, True
    if fresh.get("prediction_cycle_key") != key:
        # Another worker claimed a different generation; it owns the snapshot.
        return fresh, False
    return fresh, not _cycle_snapshot_persisted(key)


def _prematch_football(row: Dict[str, Any]) -> Dict[str, Any]:
    import storage

    fixture_id = int(row["provider_fixture_id"])
    provider, reason = _provider_eligible(row, "prematch", "statistics")
    if not provider:
        return _fail(
            row, RuntimeError(reason), "provider_not_eligible", max_retries=MAX_PREMATCH_RETRIES
        )
    fixture = _fetch_result("football", provider, fixture_id, row.get("league_id"), row.get("kickoff_at"))
    if not fixture:
        return _fail(
            row,
            RuntimeError("prematch fixture payload unavailable"),
            max_retries=MAX_PREMATCH_RETRIES,
        )

    kickoff = ((fixture.get("fixture") or {}).get("date")) or row.get("kickoff_at")
    kickoff_dt = _parse(kickoff)
    if kickoff_dt is None or kickoff_dt <= dt.datetime.now(dt.timezone.utc):
        return lstore.update_lifecycle(
            row["lifecycle_id"],
            error_state="kickoff_passed_before_prematch",
            error_class="kickoff_passed",
            next_retry_at=None,
        ) or row

    import main as app_main

    league_avg = float(
        getattr(config, "LEAGUE_AVG_GOALS", {}).get(row.get("league_id"), getattr(config, "LEAGUE_AVG_GOALS_FALLBACK", 1.35))
    )
    prediction = app_main.predict_fixture(fixture, league_avg, provider_meta={"provider": row.get("provider")})
    if not isinstance(prediction, dict) or prediction.get("insufficient_data"):
        reason = prediction.get("reason") if isinstance(prediction, dict) else "invalid prediction"
        return _fail(
            row, RuntimeError(str(reason)), "model_error", max_retries=MAX_PREMATCH_RETRIES
        )

    # predict_fixture() nests the exact inputs consumed by
    # prediction_engine.predict_from_features() inside its prediction_record.
    # Extract that envelope; the outer feature_snapshot is raw evidence only and
    # must not be mislabelled as the model input.
    prediction_record = prediction.get("prediction_record")
    exact_inputs = (
        prediction_record.get("model_inputs")
        if isinstance(prediction_record, dict)
        else None
    )
    if not isinstance(exact_inputs, dict) or not isinstance(exact_inputs.get("features"), dict):
        return _fail(
            row,
            RuntimeError("model_inputs missing from football prediction record"),
            "model_input_fidelity_error",
            max_retries=MAX_PREMATCH_RETRIES,
        )

    # Features and the model prediction are proven before the lifecycle claims
    # pre-match data readiness. A restart that already recorded a stage is never
    # moved backwards, so the snapshot below stays idempotent. A refresh of an
    # already-saved cycle keeps its stage and only adds a new immutable snapshot.
    refreshing = row.get("stage") == PREMATCH_REFRESH_STAGE
    if not refreshing:
        if row.get("stage") == "TRACKED":
            row = _advance(row, "PREMATCH_DATA_READY")
        row = _advance(row, "PREMATCH_PREDICTION_CREATED")
    lstore.record_event(
        "prediction_generated",
        sport="football",
        lifecycle_id=row["lifecycle_id"],
        provider=provider,
        stage=row.get("stage"),
        outcome="PRE_MATCH",
        detail={
            "provider_fixture_id": str(fixture_id),
            "kickoff_at": kickoff,
            "data_cutoff_timestamp": exact_inputs.get("data_cutoff_timestamp"),
            "model_inputs_present": True,
            "feature_provenance": (prediction.get("provenance") or {}).get("provider_statistics"),
        },
        event_key=f"prediction|{row['lifecycle_id']}|PRE_MATCH|{kickoff}",
    )
    timestamp = _now()
    key = _snapshot_key("football", fixture_id, "PRE_MATCH", kickoff, _cycle_generation())
    # The immutable snapshot stores the exact engineered features and Elo inputs
    # supplied to the model, with raw feature evidence and provenance kept as
    # separate audit fields so they are never confused with model inputs.
    model_inputs = {
        **exact_inputs,
        "feature_snapshot": prediction.get("feature_snapshot"),
        "feature_provenance": prediction.get("provenance"),
        "provider": row.get("provider"),
        "provider_fixture_id": str(fixture_id),
    }
    engineered_features = dict(exact_inputs["features"])
    row, owned = _claim_cycle(row, key)
    if not owned:
        return row

    snapshot_id = storage.save_prediction_snapshot(
        fixture_id=fixture_id,
        prediction_timestamp=timestamp,
        kickoff_at=kickoff,
        sport="football",
        league_id=row.get("league_id"),
        season=row.get("season"),
        canonical_home_id=row.get("home_team_id"),
        canonical_away_id=row.get("away_team_id"),
        home_team=prediction.get("home_team"),
        away_team=prediction.get("away_team"),
        prediction_context="PRE_MATCH",
        # The exact model version that produced this prediction is part of the
        # immutable snapshot, so a later promotion never rewrites history.
        model_version=prediction.get("model_version")
        or (model_inputs.get("model_version") if isinstance(model_inputs, dict) else None),
        feature_version=prediction.get("feature_version"),
        calibration_version=prediction.get("calibration_version"),
        data_cutoff_timestamp=exact_inputs.get("data_cutoff_timestamp") or timestamp,
        markets=prediction.get("markets"),
        features=engineered_features,
        confidence=prediction.get("confidence"),
        market_selection=prediction.get("market_selection"),
        prediction_record=prediction,
        idempotency_key=key,
        lifecycle_id=row["lifecycle_id"],
        model_inputs=model_inputs,
    )
    if not refreshing:
        row = _advance(row, "PREMATCH_SNAPSHOT_SAVED")
    lstore.record_event(
        "snapshot_persisted",
        sport="football",
        lifecycle_id=row["lifecycle_id"],
        provider=provider,
        stage=row.get("stage"),
        outcome="PRE_MATCH",
        detail={"snapshot_id": snapshot_id, "idempotency_key": key},
        event_key=f"snapshot|{row['lifecycle_id']}|PRE_MATCH|{kickoff}",
    )
    return {**row, "snapshot_id": snapshot_id}


def _prematch_basketball(row: Dict[str, Any]) -> Dict[str, Any]:
    import basketball_model
    import storage

    game_id = int(row["provider_fixture_id"])
    provider, reason = _provider_eligible(row, "prematch", "statistics")
    if not provider:
        return _fail(
            row, RuntimeError(reason), "provider_not_eligible", max_retries=MAX_PREMATCH_RETRIES
        )
    game = _fetch_result("basketball", provider, game_id, row.get("league_id"), row.get("kickoff_at"))
    if not game:
        return _fail(
            row,
            RuntimeError("prematch game payload unavailable"),
            max_retries=MAX_PREMATCH_RETRIES,
        )

    kickoff = game.get("date") or row.get("kickoff_at")
    kickoff_dt = _parse(kickoff)
    if kickoff_dt is None or kickoff_dt <= dt.datetime.now(dt.timezone.utc):
        return lstore.update_lifecycle(
            row["lifecycle_id"],
            error_state="kickoff_passed_before_prematch",
            error_class="kickoff_passed",
            next_retry_at=None,
        ) or row

    timestamp = _now()
    home_stats = away_stats = None
    if row.get("provider") == "espn_nba":
        # basketball_model needs season scoring averages. ESPN publishes them
        # only as a game-by-game team schedule, so they are derived from that
        # provider's own completed games before kickoff. Nothing is borrowed
        # from API-Basketball's namespace.
        home_stats = live_providers.espn_nba_team_scoring(
            ((game.get("teams") or {}).get("home") or {}).get("id"), row.get("season"), kickoff
        )
        away_stats = live_providers.espn_nba_team_scoring(
            ((game.get("teams") or {}).get("away") or {}).get("id"), row.get("season"), kickoff
        )
        min_games = int(getattr(config, "MIN_HISTORICAL_SAMPLE", 5))
        if (
            not isinstance(home_stats, dict)
            or not isinstance(away_stats, dict)
            or int(home_stats.get("games_played") or 0) < min_games
            or int(away_stats.get("games_played") or 0) < min_games
        ):
            return _fail(
                row,
                RuntimeError(
                    "espn_nba team scoring history is insufficient: "
                    f"home={((home_stats or {}).get('games_played'))}, "
                    f"away={((away_stats or {}).get('games_played'))}, minimum={min_games}"
                ),
                "feature_acquisition_error",
                max_retries=MAX_PREMATCH_RETRIES,
            )

    prediction = basketball_model.predict_game(
        game,
        home_stats_override=home_stats,
        away_stats_override=away_stats,
        prediction_timestamp=timestamp,
        data_cutoff_timestamp=timestamp,
        calibrator=_calibrator("basketball", row.get("league_id"), row.get("season"), timestamp),
    )
    if not isinstance(prediction, dict) or prediction.get("insufficient_data"):
        reason = prediction.get("reason") if isinstance(prediction, dict) else "invalid prediction"
        return _fail(
            row, RuntimeError(str(reason)), "model_error", max_retries=MAX_PREMATCH_RETRIES
        )

    import historical_simulation_ledger

    historical_records = historical_simulation_ledger.get_records(
        sport="basketball", before=timestamp
    )

    import market_intelligence

    market_intelligence.attach_market_selection(
        prediction,
        sport="basketball",
        prediction_context="PRE_MATCH",
        fixture_id=game_id,
        league_id=row.get("league_id"),
        evidence_cutoff=timestamp,
        model_version=prediction.get("model_version"),
        feature_version=prediction.get("feature_version") or getattr(config, "FEATURE_VERSION", None),
        settlement_policy_version=historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
        historical_simulation_records=historical_records,
    )

    exact_inputs = prediction.get("model_inputs")
    if not isinstance(exact_inputs, dict):
        return _fail(
            row,
            RuntimeError("model_inputs missing from basketball prediction"),
            "model_input_fidelity_error",
            max_retries=MAX_PREMATCH_RETRIES,
        )

    refreshing = row.get("stage") == PREMATCH_REFRESH_STAGE
    if not refreshing:
        if row.get("stage") == "TRACKED":
            row = _advance(row, "PREMATCH_DATA_READY")
        row = _advance(row, "PREMATCH_PREDICTION_CREATED")
    lstore.record_event(
        "prediction_generated",
        sport="basketball",
        lifecycle_id=row["lifecycle_id"],
        provider=provider,
        stage=row.get("stage"),
        outcome="PRE_MATCH",
        detail={
            "provider_fixture_id": str(game_id),
            "kickoff_at": kickoff,
            "data_cutoff_timestamp": exact_inputs.get("data_cutoff_timestamp"),
            "model_inputs_present": True,
            "sample_sizes": {
                "home": (home_stats or {}).get("matches") or (home_stats or {}).get("games_played"),
                "away": (away_stats or {}).get("matches") or (away_stats or {}).get("games_played"),
            },
        },
        event_key=f"prediction|{row['lifecycle_id']}|PRE_MATCH|{kickoff}",
    )
    key = _snapshot_key("basketball", game_id, "PRE_MATCH", kickoff, _cycle_generation())
    row, owned = _claim_cycle(row, key)
    if not owned:
        return row

    snapshot_id = storage.save_prediction_snapshot(
        fixture_id=game_id,
        prediction_timestamp=timestamp,
        kickoff_at=kickoff,
        sport="basketball",
        league_id=row.get("league_id"),
        season=row.get("season"),
        canonical_home_id=row.get("home_team_id"),
        canonical_away_id=row.get("away_team_id"),
        home_team=prediction.get("home_team"),
        away_team=prediction.get("away_team"),
        prediction_context="PRE_MATCH",
        model_version=prediction.get("model_version") or exact_inputs.get("model_version"),
        feature_version=prediction.get("feature_version") or exact_inputs.get("feature_version"),
        calibration_version=prediction.get("calibration_version"),
        data_cutoff_timestamp=exact_inputs.get("data_cutoff_timestamp") or timestamp,
        markets=prediction.get("markets"),
        features=exact_inputs.get("features") if isinstance(exact_inputs.get("features"), dict) else None,
        confidence=prediction.get("confidence"),
        market_selection=prediction.get("market_selection"),
        prediction_record=prediction,
        idempotency_key=key,
        lifecycle_id=row["lifecycle_id"],
        model_inputs=exact_inputs,
    )
    if not refreshing:
        row = _advance(row, "PREMATCH_SNAPSHOT_SAVED")
    lstore.record_event(
        "snapshot_persisted",
        sport="basketball",
        lifecycle_id=row["lifecycle_id"],
        provider=provider,
        stage=row.get("stage"),
        outcome="PRE_MATCH",
        detail={"snapshot_id": snapshot_id, "idempotency_key": key},
        event_key=f"snapshot|{row['lifecycle_id']}|PRE_MATCH|{kickoff}",
    )
    return {**row, "snapshot_id": snapshot_id}


def _expire_past_prematch(
    sport: Optional[str],
    date_str: Optional[str],
    league_id: Any,
    now: dt.datetime,
) -> int:
    """Mark pre-match candidates whose kickoff has passed, without deleting them.

    The stage and all history are preserved; the row simply stops being a
    pre-match candidate. This is separate from ``kickoff_passed`` rows the
    provider may have reported late. Rows are swept in stable pages so a large
    backlog of expired fixtures is marked completely instead of being truncated
    at one page.
    """
    today = time_utils.local_today(now)
    boundary = str(date_str)[:10] if date_str else today.isoformat()
    lookback = (today - dt.timedelta(days=PREMATCH_EXPIRY_LOOKBACK_DAYS)).isoformat()
    expired = 0
    offset = 0
    while True:
        rows = lstore.list_lifecycles(
            sport=sport,
            stages=PREMATCH_QUEUE_STAGES + [PREMATCH_REFRESH_STAGE] + PREMATCH_UNRESOLVED_STAGES,
            limit=PREMATCH_PAGE_SIZE,
            offset=offset,
            kickoff_from=min(boundary, lookback),
            kickoff_to=boundary,
        )
        if not rows:
            break
        for row in rows:
            if league_id is not None and str(row.get("league_id")) != str(league_id):
                continue
            kickoff = _parse(row.get("kickoff_at"))
            if kickoff is None or kickoff > now:
                continue
            expired += 1
            if row.get("error_class") != "kickoff_passed":
                lstore.update_lifecycle(
                    row["lifecycle_id"],
                    error_state="kickoff_passed_before_prematch",
                    error_class="kickoff_passed",
                    next_retry_at=None,
                )
        if len(rows) < PREMATCH_PAGE_SIZE:
            break
        offset += PREMATCH_PAGE_SIZE
    return expired


def prematch(
    limit: Optional[int] = None,
    *,
    sport: Optional[str] = None,
    date_str: Optional[str] = None,
    league_id: Any = None,
) -> Dict[str, Any]:
    """Process eligible pre-match work, scoped and without queue starvation.

    Selection rules:

    * only stages that can still produce a PRE_MATCH snapshot are loaded;
    * the kickoff window is filtered in SQL (``kickoff_on`` for a Telegram
      request, ``kickoff_from`` for an autonomous cycle) as a UTC instant
      interval derived from the requested local calendar date in
      ``config.PREDICTION_TIMEZONE``;
    * expired candidates are marked once and excluded by the window;
    * unresolved identities are reported but never consume the batch;
    * bounded-exhausted or backoff-pending rows are skipped after selection;
    * candidate rows are read in stable pages until ``limit`` eligible fixtures
      are found or the window is exhausted, so any number of ineligible rows
      ahead of a valid fixture cannot hide it.

    ``limit`` therefore applies to genuinely eligible work, and one fixture that
    fails during processing cannot prevent the rest of the batch from running.
    """
    started_at = dt.datetime.now(dt.timezone.utc)
    now = dt.datetime.now(dt.timezone.utc)
    # ``None`` means every eligible fixture in the scoped window. A bounded
    # integer remains an explicit cap for callers that want one.
    budget = int(limit) if limit else None
    scope_sport = sport if sport in ("football", "basketball") else None

    expired = _expire_past_prematch(scope_sport, date_str, league_id, now)

    candidate_kwargs: Dict[str, Any] = {
        "sport": scope_sport,
        "stages": PREMATCH_QUEUE_STAGES + [PREMATCH_REFRESH_STAGE],
    }
    today = time_utils.local_today(now)
    if date_str:
        candidate_kwargs["kickoff_on"] = str(date_str)[:10]
    else:
        candidate_kwargs["kickoff_from"] = today.isoformat()
    candidates = lstore.list_lifecycles(**candidate_kwargs)

    unresolved = lstore.list_lifecycles(
        sport=scope_sport,
        stages=PREMATCH_UNRESOLVED_STAGES,
        limit=5000,
        kickoff_on=str(date_str)[:10] if date_str else None,
        kickoff_from=None if date_str else today.isoformat(),
    )
    unresolved_count = sum(
        1
        for row in unresolved
        if league_id is None or str(row.get("league_id")) == str(league_id)
    )

    page_size = max(PREMATCH_PAGE_SIZE, min(1000, budget or 1000))
    eligible: List[Dict[str, Any]] = []
    retry_deferred = exhausted = wrong_league = scanned = pages = refresh_reused = 0
    refresh_recovered = 0
    deferred_rows: List[Dict[str, Any]] = []
    exhausted_rows: List[Dict[str, Any]] = []
    offset = 0
    window_exhausted = False
    while budget is None or len(eligible) < budget:
        candidates = lstore.list_lifecycles(
            limit=page_size, offset=offset, **candidate_kwargs
        )
        if not candidates:
            window_exhausted = True
            break
        pages += 1
        scanned += len(candidates)
        batch_full = False
        for row in candidates:
            if league_id is not None and str(row.get("league_id")) != str(league_id):
                wrong_league += 1
                continue
            if not row.get("home_team_id") or not row.get("away_team_id"):
                unresolved_count += 1
                continue
            kickoff = _parse(row.get("kickoff_at"))
            if kickoff is None or kickoff <= now:
                continue
            if _retry_exhausted(row):
                exhausted += 1
                exhausted_rows.append(row)
                continue
            if _retry_pending(row):
                retry_deferred += 1
                deferred_rows.append(row)
                continue
            # A snapshot saved in the current refresh generation is reused, not
            # regenerated on every request or every 20-minute autonomous cycle.
            # A stored cycle key whose snapshot is missing is a crashed refresh:
            # it stays eligible so the generation can still be recovered.
            if row.get("stage") == PREMATCH_REFRESH_STAGE and not _refresh_due(row, now):
                if _cycle_snapshot_persisted(_prematch_cycle_key(row, now)):
                    refresh_reused += 1
                    continue
                refresh_recovered += 1
            eligible.append(row)
            if budget is not None and len(eligible) >= budget:
                batch_full = True
                break
        # Continue only while this page was full and the batch is still short:
        # a short page means the SQL window itself is exhausted.
        if len(candidates) < page_size:
            window_exhausted = True
        if batch_full or len(candidates) < page_size:
            break
        offset += page_size

    processed = saved = 0
    evaluated = ineligible_excluded = failed_predictions = 0
    failure_reasons: Dict[str, int] = {}
    outcomes: List[Dict[str, Any]] = []

    def _outcome(
        row: Dict[str, Any],
        reason_code: str,
        detail: Any,
        *,
        eligible_for_prematch: bool,
        evaluation_attempted: bool,
    ) -> Dict[str, Any]:
        """One traceable fixture-level reason record."""
        return {
            "sport": row.get("sport"),
            "fixture_id": row.get("provider_fixture_id"),
            "provider": row.get("provider"),
            "lifecycle_id": row.get("lifecycle_id"),
            "home_team_id": row.get("home_team_id"),
            "away_team_id": row.get("away_team_id"),
            "kickoff_at": row.get("kickoff_at"),
            "stage": row.get("stage"),
            "reason_code": reason_code,
            "detail": str(detail)[:300] if detail is not None else None,
            "eligible_for_prematch": eligible_for_prematch,
            "evaluation_attempted": evaluation_attempted,
        }

    def _record_failure(row, reason_code, detail, attempted=True):
        nonlocal failed_predictions
        failed_predictions += 1
        failure_reasons[reason_code] = failure_reasons.get(reason_code, 0) + 1
        outcomes.append(
            _outcome(
                row,
                reason_code,
                detail,
                eligible_for_prematch=True,
                evaluation_attempted=attempted,
            )
        )

    # Per-fixture ineligibility (missing history, an ineligible provider, a
    # kickoff already gone) is expected production traffic and must not fail the
    # workflow. An unexpected exception inside the stage is different: it means
    # the stage itself could not do its job, so it is collected separately and
    # surfaces as a non-zero exit code instead of a green run. Both are counted
    # as failed predictions for coverage purposes.
    error_classes: Dict[str, int] = {}
    stage_failures: List[Dict[str, Any]] = []
    for row in eligible:
        try:
            result = _prematch_football(row) if row["sport"] == "football" else _prematch_basketball(row)
            processed += 1
            result = result if isinstance(result, dict) else {}
            error_class = str(result.get("error_class") or "")
            error_state = str(result.get("error_state") or "")
            if (
                str(result.get("stage") or "") == PREMATCH_REFRESH_STAGE
                and not error_class
                and not error_state
            ):
                # The row carries a persisted snapshot for this generation (or a
                # concurrent worker owns it and has claimed the generation).
                evaluated += 1
                saved += 1
            elif is_ineligible_outcome(error_class, error_state):
                # Intentionally not predict-able: counted separately, never as a
                # failed prediction.
                ineligible_excluded += 1
                outcomes.append(
                    _outcome(
                        row,
                        "IN_PLAY",
                        error_state or error_class,
                        eligible_for_prematch=False,
                        evaluation_attempted=True,
                    )
                )
            else:
                error_class = error_class or "prediction_not_created"
                error_classes[error_class] = error_classes.get(error_class, 0) + 1
                _record_failure(
                    row,
                    failure_reason_code(error_class, error_state),
                    error_state or error_class,
                )
                lstore.record_event(
                    "prediction_skipped",
                    sport=row.get("sport"),
                    lifecycle_id=row.get("lifecycle_id"),
                    provider=row.get("provider"),
                    stage=result.get("stage") or row.get("stage"),
                    outcome=error_state or "prediction_not_created",
                    detail={"error_class": error_class},
                    event_key=f"skip|{row.get('lifecycle_id')}|{row.get('stage')}",
                )
        except LifecycleTransitionError as exc:
            # A concurrent worker advanced this row first; the next cycle picks it up.
            _fail(row, exc, "transition_error", max_retries=MAX_PREMATCH_RETRIES)
            _record_failure(row, "PROCESSING_ERROR", f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            _fail(row, exc, max_retries=MAX_PREMATCH_RETRIES)
            _record_failure(row, "PROCESSING_ERROR", f"{type(exc).__name__}: {exc}")
            stage_failures.append(
                {
                    "lifecycle_id": row.get("lifecycle_id"),
                    "sport": row.get("sport"),
                    "provider_fixture_id": row.get("provider_fixture_id"),
                    "error_class": type(exc).__name__,
                    "error": str(exc)[:300],
                }
            )

    # Eligible work that was never selected for evaluation is still part of the
    # population. It is recorded with its persisted reason instead of silently
    # disappearing from the coverage claim.
    for row in deferred_rows:
        reason_code, detail = fixture_failure_reason(row)
        outcomes.append(
            _outcome(
                row,
                "RETRY_DEFERRED",
                detail or "bounded retry is still in backoff",
                eligible_for_prematch=True,
                evaluation_attempted=False,
            )
        )
        failure_reasons["RETRY_DEFERRED"] = failure_reasons.get("RETRY_DEFERRED", 0) + 1
    for row in exhausted_rows:
        reason_code, detail = fixture_failure_reason(row)
        outcomes.append(
            _outcome(
                row,
                reason_code or "RETRY_EXHAUSTED",
                detail or row.get("error_class"),
                eligible_for_prematch=True,
                evaluation_attempted=False,
            )
        )
        resolved = reason_code or "RETRY_EXHAUSTED"
        failure_reasons[resolved] = failure_reasons.get(resolved, 0) + 1

    quota_exhausted = any(
        is_quota_reason(key) for key in list(error_classes) + list(failure_reasons)
    ) or any(
        is_quota_reason(row.get("error_class"), row.get("error_state"))
        for row in exhausted_rows + deferred_rows
    )
    deferred_predictions = retry_deferred
    # Eligible rows selected for evaluation that produced no success, exclusion
    # or recorded failure. A bug here must never read as complete coverage.
    unresolved_eligible = max(
        0, len(eligible) - evaluated - ineligible_excluded - failed_predictions
    )
    # Every eligible fixture that did not end with a successful evaluation: a
    # recorded failure is still an unevaluated prediction, not a covered one.
    unevaluated = max(0, len(eligible) - evaluated - ineligible_excluded) + deferred_predictions + exhausted
    eligible_population_complete = (
        window_exhausted
        and deferred_predictions == 0
        and exhausted == 0
        and unresolved_eligible == 0
    )
    prediction_coverage_complete = (
        eligible_population_complete
        and failed_predictions == 0
        and not quota_exhausted
    )
    # Conservative overall indicator: never true while eligible prediction work
    # is deferred, exhausted, failed, quota-blocked or otherwise unevaluated.
    coverage_complete = prediction_coverage_complete
    if stage_failures:
        prematch_status = "failed"
    elif prediction_coverage_complete:
        prematch_status = "success"
    else:
        prematch_status = "partial"
    return {
        "stage": "prematch",
        "status": prematch_status,
        "timings_ms": {
            "total": round((dt.datetime.now(dt.timezone.utc) - started_at).total_seconds() * 1000.0, 1)
        },
        "sport": scope_sport,
        "date": str(date_str)[:10] if date_str else None,
        "league_id": league_id,
        "considered": scanned,
        "scanned_pages": pages,
        "eligible": len(eligible),
        "processed": processed,
        "evaluated": evaluated,
        "ineligible_excluded": ineligible_excluded,
        "snapshots_saved": saved,
        "error_classes": error_classes,
        "failure_reasons": failure_reasons,
        "outcomes": outcomes[:500],
        "stage_failures": stage_failures[:20],
        "coverage_complete": coverage_complete,
        "eligible_population_complete": eligible_population_complete,
        "prediction_coverage_complete": prediction_coverage_complete,
        "window_exhausted": window_exhausted,
        "quota_exhausted": quota_exhausted,
        "unresolved_skipped": unresolved_count,
        "expired": expired,
        "retry_deferred": retry_deferred,
        "retry_exhausted": exhausted,
        "deferred_predictions": deferred_predictions,
        "failed_predictions": failed_predictions,
        "unevaluated": unevaluated,
        "refresh_reused": refresh_reused,
        "refresh_recovered": refresh_recovered,
        "wrong_league_skipped": wrong_league,
    }


# ---------------------------------------------------------------------------
# Live monitoring and in-play snapshots
# ---------------------------------------------------------------------------

def _observation_fields(sport: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    fields: Dict[str, Any] = {"status": get_status_short(payload, sport=sport)}
    if sport == "football":
        goals = payload.get("goals") or {}
        status = (payload.get("fixture") or {}).get("status") or {}
        fields["score"] = {"home": goals.get("home"), "away": goals.get("away")}
        fields["clock"] = status.get("elapsed")
        fields["period"] = status.get("short")
        statistics = payload.get("statistics")
        if isinstance(statistics, (list, dict)):
            fields["statistics"] = statistics
        if isinstance(payload.get("events"), list):
            fields["events"] = payload.get("events")
    else:
        scores = payload.get("scores") or {}
        status = payload.get("status") or {}
        fields["score"] = {
            "home": (scores.get("home") or {}).get("total"),
            "away": (scores.get("away") or {}).get("total"),
        }
        fields["clock"] = status.get("timer") or status.get("long")
        fields["period"] = status.get("short")
    return fields


def _observation_state_key(sport: str, fields: Dict[str, Any]) -> str:
    """Content key for one observed fixture state.

    Repeated polling of an unchanged fixture must not accumulate duplicate
    observations, while any real change (status, score, clock or period) is new
    information and is recorded. The clock is part of the key: a new minute is
    genuine in-play evidence, not a duplicate poll of the same state.
    """
    state = {
        "sport": sport,
        "status": fields.get("status"),
        "score": fields.get("score"),
        "clock": fields.get("clock"),
        "period": fields.get("period"),
    }
    encoded = json.dumps(state, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:20]


def _live_capability_state(row: Dict[str, Any]) -> Optional[str]:
    entry = provider_registry.get_provider(_row_provider(row)) or {}
    return (entry.get("capabilities") or {}).get("live")


def _promote_verified_live_capability(
    row: Dict[str, Any], payload: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Open live routing only from a genuine, fresh, in-play provider payload.

    A provider declared ``PARTIALLY_VERIFIED`` has an adapter that was never
    exercised against a real in-play response. Polling it is what produces that
    evidence: when the provider answers with an in-play state for the tracked
    fixture id, the fields actually present in the payload are promoted and the
    decision is written to the capability audit. Nothing is promoted from a
    scoreboard that is not in play, from a stale response, or for a field the
    payload does not carry, and a permanently unavailable provider (FotMob) is
    never probed here.
    """
    provider = _row_provider(row)
    if _live_capability_state(row) != provider_registry.PARTIALLY_VERIFIED:
        return None
    sport = row["sport"]
    if not is_live_match(payload, sport=sport):
        return None
    if _is_stale(payload.get("retrieved_at"), "live", "score"):
        return None

    fields = _observation_fields(sport, payload)
    declared = set(provider_registry.context_fields(provider, "live"))
    verified: List[str] = []
    if "status" in declared and fields.get("status"):
        verified.append("status")
    score = fields.get("score") or {}
    if "score" in declared and all(
        isinstance(score.get(side), int)
        and not isinstance(score.get(side), bool)
        and score.get(side) >= 0
        for side in ("home", "away")
    ):
        verified.append("score")
    if "clock" in declared and fields.get("clock") is not None:
        verified.append("clock")
    if not verified:
        return None

    provenance = payload.get("provider_provenance") or {}
    reference = (
        f"{provider} in-play payload "
        f"{provenance.get('provider_fixture_id') or row['provider_fixture_id']}"
        f" status={fields.get('status')}"
        f" score={score.get('home')}-{score.get('away')}"
        f" clock={fields.get('clock')} period={fields.get('period')}"
        f" retrieved_at={payload.get('retrieved_at')}"
    )
    entry = provider_registry.record_capability_verification(
        provider,
        "live",
        ok=True,
        verified_fields=sorted(set(verified)),
        observed_at=payload.get("retrieved_at") or _now(),
        evidence={"provider": provider, "context": "live", "ref": reference},
        evidence_source="live_lifecycle.monitor",
        actor="live_monitor",
    )
    return {
        "provider": provider,
        "verified_fields": sorted(set(verified)),
        "audit_event_id": (entry or {}).get("verification_audit_event_id"),
        "evidence": reference,
    }


def _basketball_live_state(payload: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Extract a validated basketball in-play state from a provider payload.

    Returns ``(state, None)`` or ``(None, reason)``. A missing quarter, clock or
    score is an explicit refusal, never a default: the in-play model must not
    guess how much of the game is left.
    """
    import basketball_model

    status_block = payload.get("status") if isinstance(payload.get("status"), dict) else {}
    status = get_status_short(payload, sport="basketball")
    if status not in ("Q1", "Q2", "Q3", "Q4", "OT", "HT", "BT"):
        return None, "status"

    period = status_block.get("period")
    if isinstance(period, bool) or not isinstance(period, int):
        if status.startswith("Q") and status[1:].isdigit():
            period = int(status[1:])
        elif status == "OT":
            period = basketball_model.REGULATION_PERIODS + 1
        elif status in ("HT", "BT"):
            period = 2
        else:
            period = None

    clock_seconds = basketball_model.parse_clock_seconds(
        status_block.get("timer")
        or status_block.get("displayClock")
        or status_block.get("clock")
    )
    if status in ("HT", "BT"):
        # Halftime: the second half (two quarters) is still to be played.
        period, clock_seconds = 2, 0
    if clock_seconds is None:
        return None, "without_clock"

    timing = basketball_model.live_remaining(period, clock_seconds)
    if timing is None:
        return None, "invalid_period_clock"

    scores = payload.get("scores") if isinstance(payload.get("scores"), dict) else {}
    home_score = (scores.get("home") or {}).get("total")
    away_score = (scores.get("away") or {}).get("total")
    for value in (home_score, away_score):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None, "missing_score"

    return {
        "status": status,
        "period": timing["period"],
        "overtime": timing["overtime"],
        "clock_seconds": timing["period_seconds_remaining"],
        "remaining_seconds": timing["remaining_seconds"],
        "home_score": home_score,
        "away_score": away_score,
        "kickoff_at": payload.get("date"),
        "observed_at": payload.get("retrieved_at"),
    }, None


def _basketball_inplay_snapshot(
    row: Dict[str, Any], payload: Dict[str, Any]
) -> Optional[int]:
    """Persist a genuine basketball LIVE prediction conditioned on game state."""
    import basketball_model
    import storage

    live_state, reason = _basketball_live_state(payload)
    if live_state is None:
        lstore.record_observation(
            lifecycle_id=row["lifecycle_id"],
            provider=row.get("provider") or DEFAULT_PROVIDER.get("basketball") or "",
            context="live",
            observation_timestamp=_now(),
            provider_status=get_status_short(payload, sport="basketball"),
            observed_fields={"inplay_prediction": f"unsupported_{reason}"},
            provenance={"provider": row.get("provider"), "supported": False},
            provider_fixture_id=row["provider_fixture_id"],
            observation_key=f"{row['lifecycle_id']}|inplay_unsupported|{_now()[:16]}",
        )
        return None

    kickoff = live_state.get("kickoff_at") or row.get("kickoff_at")
    live_state["kickoff_at"] = kickoff

    home_stats = away_stats = None
    if row.get("provider") == "espn_nba":
        # Season scoring averages must be point-in-time: ESPN only publishes
        # them as a game-by-game schedule, so they are derived from completed
        # games strictly before this kickoff. Never borrow another provider's
        # team namespace.
        teams = payload.get("teams") or {}
        home_stats = live_providers.espn_nba_team_scoring(
            (teams.get("home") or {}).get("id"), row.get("season"), kickoff
        )
        away_stats = live_providers.espn_nba_team_scoring(
            (teams.get("away") or {}).get("id"), row.get("season"), kickoff
        )
        min_games = int(getattr(config, "MIN_HISTORICAL_SAMPLE", 5))
        if (
            not isinstance(home_stats, dict)
            or not isinstance(away_stats, dict)
            or int(home_stats.get("games_played") or 0) < min_games
            or int(away_stats.get("games_played") or 0) < min_games
        ):
            lstore.record_observation(
                lifecycle_id=row["lifecycle_id"],
                provider=row.get("provider"),
                context="live",
                observation_timestamp=_now(),
                provider_status=live_state["status"],
                observed_fields={
                    "inplay_prediction": "unsupported_insufficient_prematch_scoring",
                    "home_games": (home_stats or {}).get("games_played"),
                    "away_games": (away_stats or {}).get("games_played"),
                    "minimum": min_games,
                },
                provenance={"provider": row.get("provider"), "supported": False},
                provider_fixture_id=row["provider_fixture_id"],
                observation_key=f"{row['lifecycle_id']}|inplay_no_history|{_now()[:16]}",
            )
            return None

    timestamp = _now()
    prediction = basketball_model.predict_live_game(
        payload,
        live_state,
        home_stats_override=home_stats,
        away_stats_override=away_stats,
        calibrator=_calibrator("basketball", row.get("league_id"), row.get("season"), timestamp),
        prediction_timestamp=timestamp,
    )
    if not isinstance(prediction, dict) or prediction.get("insufficient_data"):
        return None
    if not prediction.get("is_live"):
        # Never persist a pre-match view under a LIVE context.
        return None

    import historical_simulation_ledger

    historical_records = historical_simulation_ledger.get_records(
        sport="basketball", before=timestamp
    )

    import market_intelligence

    market_intelligence.attach_market_selection(
        prediction,
        sport="basketball",
        prediction_context="LIVE",
        fixture_id=int(row["provider_fixture_id"]),
        league_id=row.get("league_id"),
        evidence_cutoff=timestamp,
        model_version=prediction.get("model_version"),
        feature_version=prediction.get("feature_version") or getattr(config, "FEATURE_VERSION", None),
        settlement_policy_version=historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
        historical_simulation_records=historical_records,
    )

    bucket = int(live_state["remaining_seconds"]) // (INPLAY_CYCLE_BUCKET_MINUTES * 60)
    key = f"{_snapshot_key('basketball', row['provider_fixture_id'], 'LIVE', kickoff)}:{bucket}"
    row = _persist_cycle_key(row, key)

    snapshot_id = storage.save_prediction_snapshot(
        fixture_id=int(row["provider_fixture_id"]),
        prediction_timestamp=timestamp,
        kickoff_at=kickoff,
        sport="basketball",
        league_id=row.get("league_id"),
        season=row.get("season"),
        canonical_home_id=row.get("home_team_id"),
        canonical_away_id=row.get("away_team_id"),
        home_team=prediction.get("home_team"),
        away_team=prediction.get("away_team"),
        prediction_context="LIVE",
        model_version=prediction.get("model_version") or basketball_model.LIVE_MODEL_VERSION,
        feature_version=prediction.get("feature_version") or basketball_model.LIVE_FEATURE_VERSION,
        data_cutoff_timestamp=prediction.get("data_cutoff_timestamp") or timestamp,
        markets=prediction.get("markets"),
        confidence=prediction.get("confidence"),
        quality_gate=prediction.get("quality_gate"),
        prediction_record=prediction,
        idempotency_key=key,
        lifecycle_id=row["lifecycle_id"],
        model_inputs=prediction.get("model_inputs"),
    )
    lstore.record_event(
        "prediction_generated",
        sport="basketball",
        lifecycle_id=row["lifecycle_id"],
        provider=row.get("provider"),
        stage=row.get("stage"),
        outcome="LIVE",
        detail={
            "snapshot_id": snapshot_id,
            "idempotency_key": key,
            "period": live_state["period"],
            "overtime": live_state["overtime"],
            "remaining_seconds": live_state["remaining_seconds"],
            "score": {"home": live_state["home_score"], "away": live_state["away_score"]},
            "model_version": prediction.get("model_version"),
            "feature_version": prediction.get("feature_version"),
        },
        event_key=f"prediction|{row['lifecycle_id']}|LIVE|{kickoff}|{bucket}",
    )
    return snapshot_id


def _inplay_snapshot(row: Dict[str, Any], payload: Dict[str, Any]) -> Optional[int]:
    """Create a separate immutable in-play snapshot when the model supports it."""
    if row["sport"] == "basketball":
        return _basketball_inplay_snapshot(row, payload)

    import main as app_main
    import storage

    status_block = (payload.get("fixture") or {}).get("status") or {}
    status_short = str(status_block.get("short") or "")
    elapsed = status_block.get("elapsed")
    if status_short in ("", "NS") or get_status_short(payload, sport="football") not in (
        "1H", "HT", "2H", "ET", "BT", "P", "SUSP", "INT", "LIVE",
    ):
        return None
    if status_short != "HT" and elapsed is None:
        # Without a match clock the live model would assume the full 90 minutes
        # remain, which would label a pre-match view as an in-play prediction.
        lstore.record_observation(
            lifecycle_id=row["lifecycle_id"],
            provider=row.get("provider") or "live_provider",
            context="live",
            observation_timestamp=_now(),
            provider_status=status_short,
            observed_fields={"inplay_prediction": "unsupported_without_match_clock"},
            provenance={"provider": row.get("provider"), "supported": False},
            provider_fixture_id=row["provider_fixture_id"],
            observation_key=f"{row['lifecycle_id']}|inplay_no_clock|{_now()[:16]}",
        )
        return None

    kickoff = ((payload.get("fixture") or {}).get("date")) or row.get("kickoff_at")
    league_avg = float(
        getattr(config, "LEAGUE_AVG_GOALS", {}).get(row.get("league_id"), getattr(config, "LEAGUE_AVG_GOALS_FALLBACK", 1.35))
    )
    prediction = app_main.predict_fixture(payload, league_avg, provider_meta={"provider": row.get("provider")})
    if not isinstance(prediction, dict) or prediction.get("insufficient_data"):
        return None
    if not prediction.get("is_live"):
        # Never persist a pre-match view under a LIVE context.
        return None

    try:
        bucket = int(elapsed) // INPLAY_CYCLE_BUCKET_MINUTES
    except (TypeError, ValueError):
        bucket = 0
    key = f"{_snapshot_key('football', row['provider_fixture_id'], 'LIVE', kickoff)}:{bucket}"
    row = _persist_cycle_key(row, key)

    return storage.save_prediction_snapshot(
        fixture_id=int(row["provider_fixture_id"]),
        prediction_timestamp=_now(),
        kickoff_at=kickoff,
        sport="football",
        league_id=row.get("league_id"),
        season=row.get("season"),
        canonical_home_id=row.get("home_team_id"),
        canonical_away_id=row.get("away_team_id"),
        home_team=prediction.get("home_team"),
        away_team=prediction.get("away_team"),
        prediction_context="LIVE",
        model_version=prediction.get("model_version"),
        feature_version=prediction.get("feature_version"),
        calibration_version=prediction.get("calibration_version"),
        data_cutoff_timestamp=prediction.get("data_cutoff_timestamp") or _now(),
        markets=prediction.get("markets"),
        confidence=prediction.get("confidence"),
        market_selection=prediction.get("market_selection"),
        prediction_record=prediction,
        idempotency_key=key,
        lifecycle_id=row["lifecycle_id"],
        model_inputs=prediction.get("model_inputs"),
        features=prediction.get("model_inputs", {}).get("features") if isinstance(prediction.get("model_inputs"), dict) else None,
    )


def monitor(limit: Optional[int] = None) -> Dict[str, Any]:
    rows = lstore.list_lifecycles(
        stages=["PREMATCH_SNAPSHOT_SAVED", "LIVE", "INPLAY_OBSERVATION_RECORDED"],
        limit=limit or 500,
    )
    observed = inplay_snapshots = finished = promoted = interrupted = 0
    now = dt.datetime.now(dt.timezone.utc)

    for row in rows:
        if _retry_pending(row):
            continue
        sport = row["sport"]
        # Live observations come from the provider that owns this fixture id;
        # ids are not portable between providers.
        live_provider, _reason = _provider_eligible(row, "live", "score")
        # The verified live providers publish in-play state per fixture; there is
        # no bulk live index to consult first.
        payload = None
        if live_provider in ESPN_LIVE_PROVIDERS:
            # ESPN publishes in-play state on the same per-fixture scoreboard
            # that discovery and final results use; it has no bulk live
            # endpoint, so poll only the tracked fixture id.
            payload = _fetch_result(
                sport,
                live_provider,
                int(row["provider_fixture_id"]),
                row.get("league_id"),
                row.get("kickoff_at"),
            )
        elif _live_capability_state(row) == provider_registry.PARTIALLY_VERIFIED:
            # The adapter exists but its live route is closed because no real
            # in-play response was ever observed. Poll the tracked fixture; a
            # genuine in-play payload promotes exactly the fields it proves and
            # the fixture continues through this same cycle.
            payload = _fetch_result(
                sport,
                _row_provider(row),
                int(row["provider_fixture_id"]),
                row.get("league_id"),
                row.get("kickoff_at"),
            )
            if payload is not None:
                promoted_row = _promote_verified_live_capability(row, payload)
                if promoted_row:
                    live_provider = _row_provider(row)
                    promoted += 1
                    lstore.record_event(
                        "live_capability_verified",
                        sport=sport,
                        lifecycle_id=row["lifecycle_id"],
                        provider=live_provider,
                        stage=row.get("stage"),
                        outcome="verified",
                        detail=promoted_row,
                        event_key=f"live-capability|{live_provider}|{promoted_row['verified_fields']}",
                    )

        if payload is not None and not is_live_match(payload, sport=sport):
            status = get_status_short(payload, sport=sport)
            classification = classify_non_play(payload, sport=sport)
            if classification == "finished":
                # A terminal status observed directly is routed to result
                # verification now instead of waiting for the post-kickoff
                # timeout below.
                try:
                    row = _advance(row, "FINAL_RESULT_PENDING", provider_status=status)
                    finished += 1
                    lstore.record_event(
                        "live_monitoring_completed",
                        sport=sport,
                        lifecycle_id=row["lifecycle_id"],
                        provider=row.get("provider") or live_provider,
                        stage="FINAL_RESULT_PENDING",
                        outcome=status,
                        event_key=f"live-finished|{row['lifecycle_id']}|{status}",
                    )
                except LifecycleTransitionError:
                    pass
            elif classification == "interrupted":
                # Postponed, abandoned, cancelled or suspended: preserve the
                # observed status, never classify it as a completed match.
                interrupted += 1
                lstore.record_event(
                    "live_monitoring_interrupted",
                    sport=sport,
                    lifecycle_id=row["lifecycle_id"],
                    provider=row.get("provider") or live_provider,
                    stage=row.get("stage"),
                    outcome=status,
                    detail={"retrieved_at": payload.get("retrieved_at")},
                    event_key=f"live-interrupted|{row['lifecycle_id']}|{status}",
                )
            payload = None

        if payload is not None:
            status = get_status_short(payload, sport=sport)
            if _is_stale(payload.get("retrieved_at"), "live", "score"):
                continue
            fields = _observation_fields(sport, payload)
            stamp = _now()
            state_key = _observation_state_key(sport, fields)
            recorded = lstore.record_observation(
                lifecycle_id=row["lifecycle_id"],
                provider=row.get("provider") or live_provider,
                context="live",
                observation_timestamp=stamp,
                provider_status=status,
                observed_fields=fields,
                payload=payload,
                parser_version=(provider_registry.get_provider(row.get("provider") or "") or {}).get("parser_version"),
                provenance={"provider": row.get("provider"), "retrieved_at": stamp, "lifecycle_context": "live"},
                provider_fixture_id=row["provider_fixture_id"],
                observation_key=f"{row['lifecycle_id']}|live|{state_key}",
            )
            if recorded.get("recorded"):
                # Repeated polling of an unchanged fixture is not a new
                # observation, so only a real state change is counted/logged.
                observed += 1
                lstore.record_event(
                    "live_observation_received",
                    sport=sport,
                    lifecycle_id=row["lifecycle_id"],
                    provider=row.get("provider") or live_provider,
                    stage=row.get("stage"),
                    outcome=status,
                    detail={"fields": sorted(fields.keys()), "observation_timestamp": stamp, "retrieved_at": payload.get("retrieved_at"), "state_key": state_key},
                    event_key=f"live|{row['lifecycle_id']}|{state_key}",
                )
            if row.get("stage") == "PREMATCH_SNAPSHOT_SAVED":
                row = _advance(row, "LIVE", provider_status=status)
                lstore.record_event(
                    "live_monitoring_started",
                    sport=sport,
                    lifecycle_id=row["lifecycle_id"],
                    provider=row.get("provider") or live_provider,
                    stage="LIVE",
                    outcome=status,
                    event_key=f"live-start|{row['lifecycle_id']}",
                )
            # A poll is processing activity even when the fixture state has not
            # changed, so refresh the health timestamp on every successful
            # poll instead of only when the stage transitions.
            row = _advance(
                row,
                "INPLAY_OBSERVATION_RECORDED",
                provider_status=status,
                last_processed_at=stamp,
            )
            try:
                if _inplay_snapshot(row, payload) is not None:
                    inplay_snapshots += 1
            except LifecycleTransitionError:
                pass
            except Exception as exc:
                _fail(row, exc, "inplay_prediction_error")
            continue

        kickoff_dt = _parse(row.get("kickoff_at"))
        if kickoff_dt and now - kickoff_dt > dt.timedelta(hours=3):
            try:
                _advance(row, "FINAL_RESULT_PENDING")
                lstore.record_event(
                    "live_monitoring_paused",
                    sport=sport,
                    lifecycle_id=row["lifecycle_id"],
                    provider=row.get("provider"),
                    stage="FINAL_RESULT_PENDING",
                    outcome="awaiting_final_result",
                    event_key=f"live-pause|{row['lifecycle_id']}",
                )
            except LifecycleTransitionError:
                pass

    return {
        "stage": "live",
        "considered": len(rows),
        "live_observations": observed,
        "inplay_snapshots": inplay_snapshots,
        "finished_detected": finished,
        "interrupted_detected": interrupted,
        "live_capabilities_promoted": promoted,
    }


def live_stage(limit: Optional[int] = None) -> Dict[str, Any]:
    """The autonomous live stage: adopt untracked in-play fixtures, then monitor.

    Adoption runs first so a match discovered only after kickoff can produce
    its LIVE prediction in the same execution, then continue through monitor,
    result verification and grading like any other tracked fixture.
    """
    adoption = adopt_live(limit=limit)
    monitored = monitor(limit=limit)
    return {**monitored, "adoption": adoption}


# ---------------------------------------------------------------------------
# Final-result verification
# ---------------------------------------------------------------------------

# Suspensions are not "postponed or cancelled" in the shared policy, but they
# are interruptions: open play has stopped and the result is unresolved.
LIVE_INTERRUPTED_EXTRAS = frozenset({"SUSP", "INT"})


def classify_non_play(payload: Dict[str, Any], sport: str = "football") -> str:
    """Classify a payload that the provider is not reporting as in play.

    ``finished``   - a terminal status with a result: verify it now.
    ``interrupted`` - postponed, cancelled, abandoned, awarded, suspended or
                      interrupted: preserve the status, never settle it.
    ``scheduled``  - not started yet (NS/TBD). Waiting for kick-off is *not* an
                      interruption and must not be recorded as one.
    """
    if is_finished_match(payload, sport=sport):
        return "finished"
    status = str(get_status_short(payload, sport=sport) or "").upper()
    if is_postponed_or_cancelled(payload, sport=sport) or status in LIVE_INTERRUPTED_EXTRAS:
        return "interrupted"
    return "scheduled"


def _verify_football(row: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    status = get_status_short(payload, sport="football")
    fixture = payload.get("fixture") or {}
    teams = payload.get("teams") or {}
    league = payload.get("league") or {}
    evidence = {
        "provider": row.get("provider") or DEFAULT_PROVIDER.get("football") or "",
        "sport": "football",
        "retrieved_at": _now(),
        "provider_fixture_id": str(fixture.get("id")),
        "status": status,
        "home_id": (teams.get("home") or {}).get("id"),
        "away_id": (teams.get("away") or {}).get("id"),
        "league_id": league.get("id"),
        "season": league.get("season"),
        "goals": payload.get("goals"),
        "score": payload.get("score"),
    }
    if str(fixture.get("id")) != str(row["provider_fixture_id"]):
        return False, {**evidence, "reason": "fixture_identity_mismatch"}
    if row.get("league_id") and str(league.get("id")) != str(row["league_id"]):
        return False, {**evidence, "reason": "competition_mismatch"}
    if row.get("season") and str(league.get("season")) != str(row["season"]):
        return False, {**evidence, "reason": "season_mismatch"}
    if is_postponed_or_cancelled(payload, sport="football"):
        return False, {**evidence, "reason": "postponed_or_cancelled"}
    if status not in FOOTBALL_FINISHED_STATUSES:
        return False, {**evidence, "reason": "not_finished"}
    if get_football_match_goals(payload) is None:
        return False, {**evidence, "reason": "missing_goals"}
    return True, evidence


def _verify_basketball(row: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    status = get_status_short(payload, sport="basketball")
    teams = payload.get("teams") or {}
    league = payload.get("league") or {}
    evidence = {
        "provider": row.get("provider") or DEFAULT_PROVIDER.get("basketball") or "",
        "sport": "basketball",
        "retrieved_at": _now(),
        "provider_fixture_id": str(payload.get("id")),
        "status": status,
        "home_id": (teams.get("home") or {}).get("id"),
        "away_id": (teams.get("away") or {}).get("id"),
        "league_id": league.get("id"),
        "season": league.get("season"),
        "scores": payload.get("scores"),
    }
    if str(payload.get("id")) != str(row["provider_fixture_id"]):
        return False, {**evidence, "reason": "game_identity_mismatch"}
    if row.get("league_id") and str(league.get("id")) != str(row["league_id"]):
        return False, {**evidence, "reason": "competition_mismatch"}
    if row.get("season") and str(league.get("season")) != str(row["season"]):
        return False, {**evidence, "reason": "season_mismatch"}
    if is_postponed_or_cancelled(payload, sport="basketball"):
        return False, {**evidence, "reason": "postponed_or_cancelled"}
    if status not in BASKETBALL_FINISHED_STATUSES:
        return False, {**evidence, "reason": "not_finished"}
    if get_basketball_match_points(payload) is None:
        return False, {**evidence, "reason": "missing_points"}
    return True, evidence


def _observed_final_score(sport: str, fields: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    """A final score as recorded in an observation, or None when absent."""
    if not isinstance(fields, dict):
        return None
    if sport == "football":
        goals = fields.get("goals")
        if not isinstance(goals, dict):
            return None
        home, away = goals.get("home"), goals.get("away")
    else:
        scores = fields.get("score")
        if not isinstance(scores, dict):
            scores = fields.get("scores")
        if not isinstance(scores, dict):
            return None
        home, away = scores.get("home"), scores.get("away")
        if isinstance(home, dict):
            home = home.get("total")
        if isinstance(away, dict):
            away = away.get("total")
    for value in (home, away):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
    return home, away


def _result_confirmation(row: Dict[str, Any], provider: str) -> Dict[str, Any]:
    """Which independent sources exist that could confirm this result.

    Exactly one provider is routable per sport today, so every verification is
    recorded as single-source instead of implying a cross-check that never
    happened.
    """
    others: List[str] = []
    try:
        for entry in provider_registry.route_field(
            row["sport"], "score", "final_result", row.get("league_id"), avoid=[provider]
        ):
            name = entry.get("provider")
            if name in ESPN_LIVE_PROVIDERS or name == "fotmob":
                others.append(name)
    except Exception:
        others = []
    return {
        "confirmation": "single_source" if not others else "independent_source_available",
        "primary_provider": provider,
        "independent_providers": others,
        "reason": (
            "no_second_provider_is_routable_for_this_fixture"
            if not others
            else "independent_provider_needs_a_fixture_identity_mapping"
        ),
    }


def _result_conflict(row: Dict[str, Any], evidence: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Preserve an independent provider's disagreement instead of picking one.

    Providers are matched on canonical fixture identity and kickoff only, never
    by a shared provider id. A score that another provider recorded differently
    is a conflict: the result stays unresolved and is never graded.
    """
    try:
        others = lstore.find_final_result_conflicts(
            row["sport"],
            row.get("home_team_id"),
            row.get("away_team_id"),
            row.get("kickoff_at"),
            exclude_provider=_row_provider(row),
        )
    except Exception:
        return None
    if not others:
        return None
    ours = _observed_final_score(row["sport"], evidence)
    disagreements = []
    for other in others:
        theirs = _observed_final_score(row["sport"], other.get("observed_fields") or {})
        if ours is None or theirs is None or theirs == ours:
            continue
        disagreements.append(
            {
                "provider": other.get("provider"),
                "status": other.get("provider_status"),
                "score": {"home": theirs[0], "away": theirs[1]},
                "observed_at": other.get("observation_timestamp"),
            }
        )
    if not disagreements:
        return None
    return {
        "primary_provider": _row_provider(row),
        "primary_score": {"home": (ours or (None, None))[0], "away": (ours or (None, None))[1]},
        "disagreements": disagreements,
    }


def _record_verification(row: Dict[str, Any], payload: Dict[str, Any], evidence: Dict[str, Any]) -> Dict[str, Any]:
    evidence["result_confirmation"] = _result_confirmation(
        row, evidence.get("provider") or _row_provider(row)
    )
    lstore.record_observation(
        lifecycle_id=row["lifecycle_id"],
        provider=evidence["provider"],
        context="final_result",
        observation_timestamp=evidence["retrieved_at"],
        provider_status=evidence.get("status"),
        observed_fields=evidence,
        payload=payload,
        parser_version=(provider_registry.get_provider(evidence["provider"]) or {}).get("parser_version"),
        provenance={"provider": evidence["provider"], "verified": True},
        provider_fixture_id=row["provider_fixture_id"],
        observation_key=f"{row['lifecycle_id']}|final_result|{evidence.get('status')}",
    )
    return _advance(row, "FINAL_RESULT_VERIFIED", provider_status=evidence.get("status"))


# ---------------------------------------------------------------------------
# Grading from the durable verified observation
# ---------------------------------------------------------------------------

def _predicted_selection(markets: Dict[str, Any], market: str) -> Optional[Dict[str, Any]]:
    values = markets.get(market)
    if not isinstance(values, dict):
        return None

    if market == "over_under":
        # Football totals are stored per line (over_2_5, under_3_5, ...), so the
        # strongest *line-specific* selection is the gradeable one. Reading a
        # bare "over"/"under" key silently skipped every football total.
        picks = []
        for key, value in values.items():
            if not isinstance(key, str) or not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            side = "over" if key.startswith("over_") else ("under" if key.startswith("under_") else None)
            if side is None:
                continue
            try:
                line = float(key.split("_", 1)[1].replace("_", "."))
            except ValueError:
                continue
            picks.append((side, float(value), line))
        if not picks:
            return None
        side, probability, line = max(picks, key=lambda item: item[1])
        return {"selection": side, "probability": probability, "line": line}

    if market == "team_goals":
        # Team-goal totals are stored as home_over_1_5 / away_under_0_5 / ...;
        # the stored key itself is the settlement key in market_grading.
        picks = []
        for key, value in values.items():
            if not isinstance(key, str) or not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            if not (key.startswith("home_") or key.startswith("away_")):
                continue
            try:
                line = float(key.rsplit("_", 2)[-2] + "." + key.rsplit("_", 1)[-1])
            except ValueError:
                continue
            picks.append((key, float(value), line))
        if not picks:
            return None
        selection, probability, line = max(picks, key=lambda item: item[1])
        return {"selection": selection, "probability": probability, "line": line}

    keys = {
        "match_result": ("home_win", "draw", "away_win"),
        "double_chance": ("home_or_draw", "home_or_away", "away_or_draw", "draw_or_away"),
        "btts": ("yes", "no"),
        "moneyline": ("home_win", "away_win"),
        "total_points": ("over", "under"),
    }.get(market)
    if not keys:
        return None

    numeric = {
        key: values.get(key)
        for key in keys
        if isinstance(values.get(key), (int, float)) and not isinstance(values.get(key), bool)
    }
    if not numeric:
        return None
    selection = max(numeric, key=numeric.get)
    return {"selection": selection, "probability": float(numeric[selection]), "line": values.get("line")}


def _line_key(line: Any) -> Optional[str]:
    if not isinstance(line, (int, float)):
        return None
    return str(line).replace(".", "_")


def _settle_football(market: str, selection: str, graded: Dict[str, Any], line: Any) -> Optional[bool]:
    """Settle from the central market_grading record (policy-driven)."""
    goal_markets = graded.get("goal_markets") or {}
    if market == "match_result":
        record = goal_markets.get("match_result")
        return None if not isinstance(record, dict) else record.get("outcome") == selection
    if market == "double_chance":
        record = (goal_markets.get("double_chance") or {}).get(selection)
        return None if not isinstance(record, dict) else bool(record.get("won"))
    if market == "btts":
        record = (goal_markets.get("btts") or {}).get(selection)
        return None if not isinstance(record, dict) else bool(record.get("won"))
    if market == "over_under":
        key_line = _line_key(line)
        if key_line is None:
            return None
        record = (goal_markets.get("over_under") or {}).get(f"{selection}_{key_line}")
        return None if not isinstance(record, dict) else bool(record.get("won"))
    if market == "team_goals":
        record = (goal_markets.get("team_goals") or {}).get(selection)
        return None if not isinstance(record, dict) else bool(record.get("won"))
    return None


def _settle_basketball(market: str, selection: str, graded: Dict[str, Any], line: Any) -> Optional[bool]:
    if not graded.get("settleable"):
        return None
    if market == "moneyline":
        record = graded.get("moneyline") or {}
        return bool(record.get(selection)) if selection in record else None
    if market == "total_points":
        total = (graded.get("total_points") or {}).get("total")
        if not isinstance(line, (int, float)) or total is None:
            return None
        difference = total - float(line)
        if difference == 0:
            return None
        return selection == ("over" if difference > 0 else "under")
    return None


def _grade_row(
    row: Dict[str, Any],
    payload: Dict[str, Any],
    *,
    key_suffix: str = "",
    provenance_extra: Optional[Dict[str, Any]] = None,
) -> int:
    """Grade every eligible snapshot once from the verified result payload.

    ``key_suffix`` is used only by a controlled replay: it creates a new,
    clearly-labelled grading row while leaving the original ledger entry and
    every prediction snapshot untouched.
    """
    import storage

    graded = (
        market_grading.grade_fixture_markets(payload)
        if row["sport"] == "football"
        else market_grading.grade_basketball_markets(payload)
    )
    try:
        snapshots = storage.get_prediction_snapshots(
            fixture_id=int(row["provider_fixture_id"]), sport=row["sport"], limit=100
        )
    except Exception:
        snapshots = []

    graded_markets = 0
    for snapshot in snapshots:
        markets = snapshot.get("markets") or {}
        for market in (
            "match_result",
            "double_chance",
            "btts",
            "over_under",
            "team_goals",
            "moneyline",
            "total_points",
        ):
            selection = _predicted_selection(markets, market)
            if selection is None:
                continue
            key = f"{snapshot['id']}:{market}:{GRADING_RULES_VERSION}"
            if key_suffix:
                key = f"{key}:{key_suffix}"
            if lstore.get_grading(key) is not None:
                continue
            won = (
                _settle_football(market, selection["selection"], graded, selection.get("line"))
                if row["sport"] == "football"
                else _settle_basketball(market, selection["selection"], graded, selection.get("line"))
            )
            lstore.save_grading(
                {
                    "snapshot_id": snapshot["id"],
                    "lifecycle_id": row["lifecycle_id"],
                    "sport": row["sport"],
                    "market": market,
                    "predicted_output": selection,
                    "actual_outcome": {
                        "won": won,
                        "status": get_status_short(payload, sport=row["sport"]),
                        "regulation_goals": get_regulation_goals(payload) if row["sport"] == "football" else None,
                        "match_goals": (
                            get_football_match_goals(payload)
                            if row["sport"] == "football"
                            else get_basketball_match_points(payload)
                        ),
                        "central_grading": graded,
                    },
                    "settlement_status": "PENDING" if won is None else ("WON" if won else "LOST"),
                    "settlement_rules_version": GRADING_RULES_VERSION,
                    "result_provenance": {
                        "provider": row.get("provider"),
                        "status": get_status_short(payload, sport=row["sport"]),
                        **(provenance_extra or {}),
                    },
                    "grading_key": key,
                }
            )
            graded_markets += 1
    return graded_markets


# ---------------------------------------------------------------------------
# Result pipeline: verify -> grade -> persist -> historical update
# ---------------------------------------------------------------------------

def grade(limit: Optional[int] = None, sport: Optional[str] = None) -> Dict[str, Any]:
    """Grade rows whose final result is already verified and durable.

    ``verify_results()`` verifies and grades in one pass. This is the
    grading-only entry point behind ``main.py --autonomous grade`` (and the
    ``cycle`` stage): it never contacts a provider, it re-reads the durable
    ``final_result`` observation and settles the stored snapshots, so a run that
    verified a result and stopped before grading can finish without refetching.

    Grading is idempotent through the ledger key, and neither the original
    prediction snapshots nor existing ledger rows are ever modified.
    """
    rows = lstore.list_lifecycles(
        stages=["FINAL_RESULT_VERIFIED"], limit=limit or 500, sport=sport
    )
    graded_rows = 0
    missing_evidence = 0
    stage_failures: List[Dict[str, Any]] = []

    for row in rows:
        if _retry_pending(row):
            continue
        try:
            observation = lstore.get_latest_final_observation(row["lifecycle_id"])
            if not observation or not isinstance(observation.get("payload"), dict):
                lstore.update_lifecycle(
                    row["lifecycle_id"],
                    error_state="verified_observation_missing",
                    error_class="recovery",
                )
                missing_evidence += 1
                continue
            _grade_row(row, observation["payload"])
            row = _advance(row, "PREDICTION_GRADED")
            graded_rows += 1
            lstore.record_event(
                "prediction_graded",
                sport=row["sport"],
                lifecycle_id=row["lifecycle_id"],
                provider=observation.get("provider"),
                stage=row.get("stage"),
                outcome="graded",
                event_key=f"graded|{row['lifecycle_id']}",
            )
        except LifecycleTransitionError as exc:
            # A concurrent worker already moved this row; the ledger key keeps
            # a repeat harmless.
            _fail(row, exc, "transition_error")
        except Exception as exc:
            _fail(row, exc)
            stage_failures.append(
                {
                    "lifecycle_id": row.get("lifecycle_id"),
                    "sport": row.get("sport"),
                    "provider_fixture_id": row.get("provider_fixture_id"),
                    "error_class": type(exc).__name__,
                    "error": str(exc)[:300],
                }
            )

    return {
        "stage": "grade",
        "considered": len(rows),
        "graded": graded_rows,
        "missing_evidence": missing_evidence,
        "stage_failures": stage_failures[:20],
    }


def verify_results(limit: Optional[int] = None, sport: Optional[str] = None) -> Dict[str, Any]:
    import storage

    # In-play rows are verified too: a fixture can finish before the monitor's
    # timing thresholds, and a completed result must still be gradeable. Such a
    # row is only verified when the provider reports a finished status; while it
    # is still in play it is deferred without touching its live state.
    in_play_stages = ("LIVE", "INPLAY_OBSERVATION_RECORDED")
    # A PRE_MATCH prediction must remain gradeable even when the bot never
    # observed the match in play: a missed polling cycle must not strand it.
    # Such a row is only settled once the match can actually have finished.
    rows = lstore.list_lifecycles(
        stages=[
            "PREMATCH_SNAPSHOT_SAVED",
            "LIVE",
            "INPLAY_OBSERVATION_RECORDED",
            "FINAL_RESULT_PENDING",
            "FINAL_RESULT_VERIFIED",
            "PREDICTION_GRADED",
        ],
        limit=limit or 500,
        sport=sport,
    )
    verified = graded_rows = persisted = retrying = deferred_in_play = 0

    for row in rows:
        if _retry_pending(row):
            retrying += 1
            continue
        try:
            if row.get("stage") == "PREMATCH_SNAPSHOT_SAVED":
                kickoff_dt = _parse(row.get("kickoff_at"))
                if kickoff_dt is None:
                    lstore.update_lifecycle(
                        row["lifecycle_id"],
                        error_state="kickoff_unknown_for_settlement",
                        error_class="missing_kickoff",
                    )
                    retrying += 1
                    continue
                if dt.datetime.now(dt.timezone.utc) - kickoff_dt < dt.timedelta(hours=3):
                    # Still inside the plausible playing window: leave it to the
                    # live monitor and never settle it early.
                    deferred_in_play += 1
                    continue
                row = _advance(row, "FINAL_RESULT_PENDING")
            if row.get("stage") == "FINAL_RESULT_PENDING" or row.get("stage") in in_play_stages:
                provider, reason = _provider_eligible(row, "final_result", "score")
                if not provider:
                    lstore.update_lifecycle(
                        row["lifecycle_id"], error_state=reason, error_class="provider_not_eligible"
                    )
                    retrying += 1
                    continue
                payload = _fetch_result(
                    row["sport"],
                    provider,
                    int(row["provider_fixture_id"]),
                    row.get("league_id"),
                    row.get("kickoff_at"),
                )
                if not payload:
                    _fail(row, RuntimeError("final result provider unavailable"))
                    retrying += 1
                    continue
                lstore.record_event(
                    "result_retrieved",
                    sport=row["sport"],
                    lifecycle_id=row["lifecycle_id"],
                    provider=provider,
                    stage=row.get("stage"),
                    outcome=get_status_short(payload, sport=row["sport"]),
                    detail={"provider_fixture_id": str(row.get("provider_fixture_id"))},
                    event_key=f"result-retrieved|{row['lifecycle_id']}|{str(payload.get('retrieved_at') or _now())[:16]}",
                )
                ok, evidence = (
                    _verify_football(row, payload)
                    if row["sport"] == "football"
                    else _verify_basketball(row, payload)
                )
                if not ok:
                    if row.get("stage") in in_play_stages and evidence.get("reason") == "not_finished":
                        # Still in play: leave the tracked live state intact and
                        # verify the result once the provider reports one.
                        deferred_in_play += 1
                        continue
                    lstore.update_lifecycle(
                        row["lifecycle_id"],
                        provider_status=evidence.get("status"),
                        error_state=evidence.get("reason"),
                        error_class="result_not_verified",
                    )
                    lstore.record_event(
                        "result_conflict_detected",
                        sport=row["sport"],
                        lifecycle_id=row["lifecycle_id"],
                        provider=provider,
                        stage=row.get("stage"),
                        outcome=str(evidence.get("reason")),
                        detail=evidence,
                        event_key=f"result-unverified|{row['lifecycle_id']}|{evidence.get('status')}|{evidence.get('reason')}",
                    )
                    retrying += 1
                    continue
                conflict = _result_conflict(row, evidence)
                if conflict is not None:
                    # An independent provider recorded a different final score.
                    # The disagreement is preserved and the result stays
                    # unresolved, so it can never be graded.
                    lstore.update_lifecycle(
                        row["lifecycle_id"],
                        provider_status=evidence.get("status"),
                        error_state="result_conflict",
                        error_class="conflicting_results",
                    )
                    lstore.record_event(
                        "result_conflict_preserved",
                        sport=row["sport"],
                        lifecycle_id=row["lifecycle_id"],
                        provider=provider,
                        stage=row.get("stage"),
                        outcome="unresolved_conflict",
                        detail=conflict,
                        event_key=f"result-conflict|{row['lifecycle_id']}|{evidence.get('status')}",
                    )
                    retrying += 1
                    continue
                row = _record_verification(row, payload, evidence)
                verified += 1
                lstore.record_event(
                    "result_verified",
                    sport=row["sport"],
                    lifecycle_id=row["lifecycle_id"],
                    provider=provider,
                    stage=row.get("stage"),
                    outcome=evidence.get("status"),
                    detail=evidence,
                    event_key=f"result-verified|{row['lifecycle_id']}|{evidence.get('status')}|{evidence.get('home_score')}-{evidence.get('away_score')}",
                )

            observation = lstore.get_latest_final_observation(row["lifecycle_id"])
            if not observation or not isinstance(observation.get("payload"), dict):
                lstore.update_lifecycle(
                    row["lifecycle_id"], error_state="verified_observation_missing", error_class="recovery"
                )
                retrying += 1
                continue
            payload = observation["payload"]

            if row.get("stage") == "FINAL_RESULT_VERIFIED":
                _grade_row(row, payload)
                row = _advance(row, "PREDICTION_GRADED")
                graded_rows += 1
                lstore.record_event(
                    "prediction_graded",
                    sport=row["sport"],
                    lifecycle_id=row["lifecycle_id"],
                    provider=observation.get("provider"),
                    stage="PREDICTION_GRADED",
                    outcome="graded",
                    event_key=f"graded|{row['lifecycle_id']}",
                )

            save = storage.save_verified_live_result(
                lifecycle_id=row["lifecycle_id"],
                sport=row["sport"],
                fixture=payload,
                evidence=observation.get("observed_fields") or {},
                source=observation.get("provider"),
            )
            if save.get("saved"):
                _advance(row, "HISTORICAL_RECORD_UPDATED")
                persisted += 1
            else:
                # Stay PREDICTION_GRADED so the next eligible run retries the write.
                lstore.update_lifecycle(
                    row["lifecycle_id"],
                    error_state=str(save.get("reason"))[:200],
                    error_class="historical_persistence_failed",
                )
                retrying += 1
        except LifecycleTransitionError as exc:
            _fail(row, exc, "transition_error")
            retrying += 1
        except Exception as exc:
            _fail(row, exc)
            retrying += 1

    return {
        "stage": "verify-results",
        "considered": len(rows),
        "verified": verified,
        "graded_rows": graded_rows,
        "persisted": persisted,
        "deferred": retrying + deferred_in_play,
        "deferred_in_play": deferred_in_play,
    }


# ---------------------------------------------------------------------------
# Controlled learning
# ---------------------------------------------------------------------------

def learn(limit: Optional[int] = None) -> Dict[str, Any]:
    import calibration
    import model_training

    cutoff_timestamp = _now()
    evaluations: Dict[str, Dict[str, Any]] = {}
    stage_failures: List[Dict[str, Any]] = []
    for sport in ("football", "basketball"):
        try:
            evaluations[sport] = calibration.evaluate_and_promote(
                sport=sport, cutoff_timestamp=cutoff_timestamp
            )
        except Exception as exc:
            evaluations[sport] = {"sport": sport, "status": "error", "reason": str(exc)}
            # Evaluation itself could not run, so this is reported as a stage
            # failure rather than a rejected candidate.
            stage_failures.append(
                {
                    "sport": sport,
                    "stage": "calibration",
                    "error_class": type(exc).__name__,
                    "error": str(exc)[:300],
                }
            )
        # Retraining the underlying model is a separate stage from refitting its
        # calibrator. A candidate is trained, frozen and evaluated out of time,
        # but never promoted here: promotion is an explicit operator decision on
        # an auditable model_artifacts version.
        try:
            training = model_training.run_training(
                sport, cutoff_timestamp, promote_if_better=False
            )
            evaluations.setdefault(sport, {"sport": sport})["model_training"] = {
                "status": training.get("status"),
                "version": training.get("version"),
                "decision": (training.get("decision") or {}).get("decision"),
                "dataset_rows": (training.get("dataset") or {}).get("rows"),
                "promotion_applied": False,
            }
        except Exception as exc:
            evaluations.setdefault(sport, {"sport": sport})["model_training"] = {
                "status": "error",
                "error_class": type(exc).__name__,
                "error": str(exc)[:300],
            }
            stage_failures.append(
                {
                    "sport": sport,
                    "stage": "model_training",
                    "error_class": type(exc).__name__,
                    "error": str(exc)[:300],
                }
            )

    rows = lstore.list_lifecycles(
        stages=["HISTORICAL_RECORD_UPDATED", "MODEL_EVALUATED"],
        limit=limit or 500,
    )
    completed = 0
    for row in rows:
        outcome = evaluations.get(row["sport"]) or {}
        status = outcome.get("status")
        try:
            if row.get("stage") == "HISTORICAL_RECORD_UPDATED":
                row = _advance(row, "MODEL_EVALUATED")
            lstore.record_event(
                "learning_evaluation_completed",
                sport=row.get("sport"),
                lifecycle_id=row["lifecycle_id"],
                stage=row.get("stage"),
                outcome=status or "unknown",
                detail={
                    "sample_size": outcome.get("sample_size"),
                    "metrics": outcome.get("metrics"),
                    "calibration_version": outcome.get("calibration_version"),
                },
                event_key=f"learning-eval|{row['lifecycle_id']}|{outcome.get('calibration_version') or status}",
            )
            if status in ("promoted", "candidate_kept"):
                _advance(row, "LEARNING_UPDATE_COMPLETED", error_state=None)
                completed += 1
                lstore.record_event(
                    "learning_update_accepted",
                    sport=row.get("sport"),
                    lifecycle_id=row["lifecycle_id"],
                    stage="LEARNING_UPDATE_COMPLETED",
                    outcome=status,
                    detail={"calibration_version": outcome.get("calibration_version")},
                    event_key=f"learning-accepted|{row['lifecycle_id']}|{outcome.get('calibration_version') or status}",
                )
            else:
                lstore.update_lifecycle(
                    row["lifecycle_id"],
                    error_state=str(outcome.get("reason") or status or "learning_not_completed")[:200],
                    error_class="learning_not_completed",
                )
                lstore.record_event(
                    "learning_update_rejected",
                    sport=row.get("sport"),
                    lifecycle_id=row["lifecycle_id"],
                    stage=row.get("stage"),
                    outcome=str(status or "learning_not_completed"),
                    detail={"reason": outcome.get("reason")},
                    event_key=f"learning-rejected|{row['lifecycle_id']}|{status}",
                )
        except LifecycleTransitionError as exc:
            _fail(row, exc, "transition_error")

    return {
        "stage": "learn",
        "evaluations": evaluations,
        "learning_completed": completed,
        "stage_failures": stage_failures,
    }
