"""Deterministic, offline, read-only v3.0.0 baseline reconstruction harness.

This module reconstructs the historical production prediction paths for football
and basketball from *explicit in-memory rows* and compares a frozen candidate
artifact against them on the same eligible events. It is a research comparator,
not a promotion decision.

The baseline is a CURRENT-CODE RECONSTRUCTED LEGACY-PATH PROXY built from
repository code and configuration. It is not proof of historical deployment.
No database, artifact status, activation, calibration or production state is
read or written.

Football incumbent (authoritative existing path, called directly):
    backtest._historical_prediction_for_fixture()
    -> historical_features / historical_elo / historical_h2h
    -> prediction_engine.predict_historical_fixture()
    -> prediction_engine.predict_from_features()

Basketball incumbent (authoritative existing path, called directly):
    basketball_model.predict_game(
        model_artifact=None,
        home_stats_override=...,
        away_stats_override=...,
        calibrator=None,
    )

Candidate predictions first pass the production adapter eligibility checks
(``active_model.football_features`` / ``active_model.basketball_points``) for
the explicit frozen artifact, then use the frozen parameters through
``model_training.predict``. The artifact is never activated, saved or mutated.
Evaluation events before the candidate artifact's ``training_cutoff`` are
excluded because training includes only rows strictly before that cutoff.

Competition boundaries are preserved: an event only uses historical rows from
its own competition as feature evidence. Features only use rows strictly before
the event kickoff. The target event's final score never enters its prediction
inputs.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import active_model
import backtest
import basketball_model
import calibration
import candidate_comparison as comp
import config
import fixture_identity
import historical_basketball_features
import historical_features
import historical_match_policy
import historical_target_policy
import model_training as mt
import time_utils

SCHEMA_VERSION = "baseline-reconstruction-v1"
BASELINE_TYPE = "CURRENT-CODE RECONSTRUCTED LEGACY-PATH PROXY"
BASELINE_WARNING = (
    "CURRENT-CODE RECONSTRUCTED LEGACY-PATH PROXY from repository code and "
    "configuration. It is not proof of historical deployment unless exact "
    "historical deployment evidence is independently recovered."
)

FOOTBALL = "football"
BASKETBALL = "basketball"
SUPPORTED_SPORTS = (FOOTBALL, BASKETBALL)

FOOTBALL_CLASSES = ("home_win", "draw", "away_win")
BASKETBALL_CLASSES = ("home_win", "away_win")
FOOTBALL_LABELS = ("home", "draw", "away")
BASKETBALL_LABELS = ("home", "away")

_LABEL_TO_CLASS = {
    "home": "home_win",
    "draw": "draw",
    "away": "away_win",
}

_ARTIFACT_SNAPSHOT_KEYS = (
    "version",
    "sport",
    "status",
    "training_cutoff",
    "dataset_fingerprint",
    "feature_version",
)


# ---------------------------------------------------------------------------
# Small deterministic helpers
# ---------------------------------------------------------------------------


def _repository_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(Path(__file__).resolve().parent),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except Exception:
        pass
    return "UNAVAILABLE"


def _sha256(payload: Any) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        return False


def _class_keys(sport: str) -> Tuple[str, ...]:
    return FOOTBALL_CLASSES if sport == FOOTBALL else BASKETBALL_CLASSES


def _labels(sport: str) -> Tuple[str, ...]:
    return FOOTBALL_LABELS if sport == FOOTBALL else BASKETBALL_LABELS


def _validated_distribution(
    distribution: Any, keys: Sequence[str]
) -> Optional[Dict[str, float]]:
    """Return a validated probability map, or None to abstain (fail closed)."""
    if not isinstance(distribution, dict):
        return None
    result: Dict[str, float] = {}
    for key in keys:
        if key not in distribution:
            return None
        value = distribution[key]
        if not _is_finite_number(value):
            return None
        number = float(value)
        if number < 0.0 or number > 1.0:
            return None
        result[key] = number
    total = sum(result.values())
    if total <= 0.0:
        return None
    if abs(total - 1.0) > 1e-6:
        return None
    return result


def _parse_kickoff(value: Any) -> Optional[str]:
    parsed = time_utils.parse_utc_datetime(value)
    if parsed is None:
        return None
    return time_utils.format_utc_iso(parsed)


def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _maybe_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _falseish_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ---------------------------------------------------------------------------
# Row shape and competition boundaries
# ---------------------------------------------------------------------------


def _row_competition(sport: str, row: Any) -> Optional[str]:
    if not isinstance(row, dict):
        return None
    if sport == FOOTBALL:
        league = row.get("league")
        if isinstance(league, dict) and league.get("id") is not None:
            return str(league.get("id"))
        value = row.get("league_id")
    else:
        league = row.get("league")
        if isinstance(league, dict) and league.get("id") is not None:
            return str(league.get("id"))
        value = row.get("league_id")
    return _falseish_text(value)


def _assert_row_sport(sport: str, rows: Sequence[Any]) -> None:
    """Refuse rows that clearly belong to the other sport."""
    if sport == FOOTBALL:
        football_like = any(
            isinstance(row, dict) and isinstance(row.get("fixture"), dict)
            for row in rows
        )
        basketball_like = any(
            isinstance(row, dict)
            and "scores" in row
            and not isinstance(row.get("fixture"), dict)
            for row in rows
        )
        if not football_like and basketball_like:
            raise ValueError(
                "rows do not match sport 'football': basketball game rows supplied"
            )
    else:
        football_rows = any(
            isinstance(row, dict) and isinstance(row.get("fixture"), dict)
            for row in rows
        )
        if football_rows:
            raise ValueError(
                "rows do not match sport 'basketball': football fixture rows supplied"
            )


def _project_row(sport: str, row: Any) -> Dict[str, Any]:
    if not isinstance(row, dict):
        return {"invalid": repr(row)}
    if sport == FOOTBALL:
        fixture = row.get("fixture") if isinstance(row.get("fixture"), dict) else {}
        league = row.get("league") if isinstance(row.get("league"), dict) else {}
        teams = row.get("teams") if isinstance(row.get("teams"), dict) else {}
        home = teams.get("home") if isinstance(teams.get("home"), dict) else {}
        away = teams.get("away") if isinstance(teams.get("away"), dict) else {}
        status = fixture.get("status") if isinstance(fixture.get("status"), dict) else {}
        return {
            "fixture_id": fixture.get("id"),
            "kickoff": fixture.get("date"),
            "status": status.get("short"),
            "league_id": league.get("id") if league.get("id") is not None else row.get("league_id"),
            "season": league.get("season") if league.get("season") is not None else row.get("season"),
            "home_id": home.get("id"),
            "away_id": away.get("id"),
            "home_name": home.get("name"),
            "away_name": away.get("name"),
            "canonical_home_id": row.get("canonical_home_id"),
            "canonical_away_id": row.get("canonical_away_id"),
            "goals": row.get("goals"),
            "score": row.get("score"),
        }
    league = row.get("league") if isinstance(row.get("league"), dict) else {}
    teams = row.get("teams") if isinstance(row.get("teams"), dict) else {}
    home = teams.get("home") if isinstance(teams.get("home"), dict) else {}
    away = teams.get("away") if isinstance(teams.get("away"), dict) else {}
    status = row.get("status") if isinstance(row.get("status"), dict) else {}
    return {
        "game_id": row.get("id"),
        "kickoff": row.get("date"),
        "status": status.get("short"),
        "league_id": league.get("id") if league.get("id") is not None else row.get("league_id"),
        "season": league.get("season") if league.get("season") is not None else row.get("season"),
        "home_id": home.get("id"),
        "away_id": away.get("id"),
        "home_name": home.get("name"),
        "away_name": away.get("name"),
        "scores": row.get("scores"),
    }


def _dataset_fingerprint(
    sport: str,
    rows: Sequence[Any],
    *,
    evaluation_cutoff: str,
    window_start: Optional[str],
) -> str:
    projections = sorted(
        (json.dumps(_project_row(sport, row), sort_keys=True, default=str) for row in rows)
    )
    return _sha256(
        {
            "sport": sport,
            "evaluation_cutoff": evaluation_cutoff,
            "window_start": window_start,
            "rows": projections,
        }
    )


# ---------------------------------------------------------------------------
# Configuration and provenance
# ---------------------------------------------------------------------------


def _football_configuration(min_prior_matches: int) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    model = {
        "model_version": getattr(config, "MODEL_VERSION", None),
        "incumbent_path": (
            "backtest._historical_prediction_for_fixture -> historical_features / "
            "historical_elo / historical_h2h -> prediction_engine.predict_historical_fixture -> "
            "prediction_engine.predict_from_features"
        ),
        "elo_blend_weight": getattr(config, "ELO_BLEND_WEIGHT", None),
        "scoreline_model": "multiplicative_poisson",
        "fitted_artifact": None,
        "calibration_method": "NONE",
        "calibration_status": "UNAVAILABLE",
    }
    features = {
        "feature_version": getattr(config, "FEATURE_VERSION", None),
        "recent_form_matches": getattr(config, "RECENT_FORM_MATCHES", None),
        "head_to_head_matches": getattr(config, "HEAD_TO_HEAD_MATCHES", None),
        "min_historical_sample": getattr(config, "MIN_HISTORICAL_SAMPLE", 5),
        "min_prior_matches": int(min_prior_matches),
        "league_average": "historical_features.historical_league_avg_goals",
        "window_rule": "completed rows strictly before event kickoff",
        "competition_boundary": "history restricted to the event competition",
    }
    return model, features


def _basketball_configuration(min_prior_matches: int) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    model = {
        "model_version": getattr(config, "MODEL_VERSION", None),
        "incumbent_path": (
            "basketball_model.predict_game(model_artifact=None, calibrator=None, "
            "reconstructed point-in-time stats overrides)"
        ),
        "home_advantage_points": getattr(config, "BASKETBALL_HOME_ADVANTAGE_POINTS", 3.0),
        "margin_std_dev": getattr(basketball_model, "MARGIN_STD_DEV", None),
        "total_std_dev": getattr(basketball_model, "TOTAL_STD_DEV", None),
        "total_line": getattr(basketball_model, "TOTAL_LINE", None),
        "fitted_artifact": None,
        "calibration_method": "NONE",
        "calibration_status": "UNAVAILABLE",
    }
    features = {
        "feature_version": getattr(config, "FEATURE_VERSION", None),
        "min_historical_sample": getattr(config, "MIN_HISTORICAL_SAMPLE", 5),
        "min_prior_matches": int(min_prior_matches),
        "scoring_source": "historical_basketball_features.reconstruct_basketball_team_stats",
        "window_rule": "completed games strictly before event kickoff",
        "competition_boundary": "history restricted to the event competition",
    }
    return model, features


def _validate_candidate_artifact(
    sport: str, artifact: Any
) -> Tuple[Dict[str, Any], str, Any]:
    if not isinstance(artifact, dict):
        raise ValueError("candidate artifact must be a dictionary.")
    artifact_sport = artifact.get("sport")
    if artifact_sport != sport:
        raise ValueError(
            f"candidate artifact sport {artifact_sport!r} does not match requested sport {sport!r}."
        )
    # Candidate status is an explicit, fail-closed gate. Only a row that names
    # itself as a candidate may be compared; active/production/promoted or
    # missing/unknown statuses are never accepted.
    status = artifact.get("status")
    if status != "candidate":
        raise ValueError(
            f"candidate artifact status must be 'candidate' (got {status!r})."
        )
    params = artifact.get("params")
    if not isinstance(params, dict):
        raise ValueError("candidate artifact is missing a params dictionary.")
    raw_cutoff = artifact.get("training_cutoff")
    cutoff_dt = time_utils.parse_utc_datetime(raw_cutoff)
    if cutoff_dt is None:
        raise ValueError(
            "candidate artifact training_cutoff is missing or invalid."
        )
    cutoff_text = time_utils.format_utc_iso(cutoff_dt)
    # Feature version must match the currently supported feature version.
    feature_version = artifact.get("feature_version")
    supported_feature_version = getattr(config, "FEATURE_VERSION", None)
    if feature_version != supported_feature_version:
        raise ValueError(
            "candidate artifact feature_version "
            f"{feature_version!r} does not match the supported feature version "
            f"{supported_feature_version!r}."
        )
    # Correct artifact kind for the requested sport.
    expected_kind = (
        mt.FOOTBALL_ARTIFACT_KIND
        if sport == FOOTBALL
        else mt.BASKETBALL_ARTIFACT_KIND
    )
    if params.get("kind") != expected_kind:
        raise ValueError(
            f"candidate artifact kind {params.get('kind')!r} is not the correct "
            f"artifact kind for {sport!r} (expected {expected_kind!r})."
        )
    if sport == FOOTBALL:
        # Football target-policy version (checked before shared provenance).
        if (
            params.get("target_policy_version")
            != historical_target_policy.TARGET_POLICY_VERSION
        ):
            raise ValueError(
                "football candidate artifact target_policy_version is invalid."
            )
        # Football model eligibility policy version.
        if (
            params.get("model_eligibility_policy_version")
            != fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
        ):
            raise ValueError(
                "football candidate artifact model_eligibility_policy_version is invalid."
            )
        # Football target provenance (shared validation) must agree.
        if mt.football_target_provenance(params) != mt.FOOTBALL_LIVE_TARGET:
            raise ValueError(
                "football candidate artifact target provenance is invalid or unverified."
            )
    else:
        # Basketball must not bypass eligibility-policy verification.
        if (
            params.get("model_eligibility_policy_version")
            != fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
        ):
            raise ValueError(
                "basketball candidate artifact model_eligibility_policy_version is invalid."
            )
    verification = mt.artifact_verification(artifact)
    if not verification.get("verified"):
        raise ValueError(
            "candidate artifact is not verified: "
            + ",".join(verification.get("reasons") or ["UNKNOWN"])
        )
    if sport == FOOTBALL and verification.get("training_target") != mt.FOOTBALL_LIVE_TARGET:
        raise ValueError(
            "football candidate artifact must be verified for the regulation target."
        )
    return params, cutoff_text, cutoff_dt


def _artifact_snapshot(artifact: Dict[str, Any]) -> Dict[str, Any]:
    return {key: artifact.get(key) for key in _ARTIFACT_SNAPSHOT_KEYS}


# ---------------------------------------------------------------------------
# Point-in-time history availability (optional dataset contract field)
# ---------------------------------------------------------------------------


def _dataset_input_trust(
    container: Any,
    rows: Sequence[Any],
    sport: str,
    *,
    test_only_allow_unverified_dataset: bool,
    test_only_allow_legacy_rows: bool,
) -> Dict[str, Any]:
    """Resolve dataset trust from the authenticated envelope, never row markers.

    Production entry points require a ``VerifiedDatasetRows`` envelope produced
    from a signed export manifest and re-verify that signature here. Raw/legacy
    rows are rejected by default and accepted only through the separate
    explicit ``test_only_allow_legacy_rows`` test allowance. Any partial or
    malformed pipeline metadata is rejected even when that allowance is set.
    """
    import historical_dataset_pipeline as dataset_pipeline

    verified_container = (
        container
        if isinstance(container, dataset_pipeline.VerifiedDatasetRows)
        else None
    )
    if verified_container is not None:
        canonical_rows = None
        try:
            trust = dataset_pipeline.verify_verified_dataset_rows(
                verified_container, sport=sport
            )
            source_dataset = getattr(verified_container, "source_dataset", None)
            allow_unverified = getattr(
                verified_container, "allow_unverified", False
            )
            if isinstance(source_dataset, Mapping):
                canonical_rows = dataset_pipeline.comparator_rows(
                    sport,
                    source_dataset,
                    test_only_allow_unverified_dataset=bool(allow_unverified),
                )
        except Exception as exc:
            raise ValueError(
                "dataset verification metadata is missing, invalid or mixed: "
                f"{exc}"
            ) from exc
        verified = bool(trust.get("source_identity_verified"))
        if not verified and not test_only_allow_unverified_dataset:
            raise ValueError(
                "unverified dataset source identity is not allowed in production "
                "comparison; an authenticated VERIFIED export manifest is required. "
                "An explicit test-only allowance must be passed for synthetic fixtures."
            )
        return {
            "pipeline_backed": True,
            "strict_default": True,
            "verification": {
                "status": "VERIFIED" if verified else "UNVERIFIED",
                "verified": verified,
                "pipeline_rows": True,
                "manifest_key_id": trust.get("key_id"),
                "manifest_export_id": trust.get("export_id"),
                "manifest_signature_algorithm": trust.get("signature_algorithm"),
                "source_identity_verified": verified,
            },
        }, canonical_rows

    # Plain rows are not implicitly legacy or pipeline-backed. Any leftover
    # pipeline/verification marker is malformed/partial metadata and fails
    # closed even when the test-only legacy allowance is enabled.
    has_pipeline_metadata = False
    for row in rows:
        if not isinstance(row, dict):
            continue
        if any(
            key == "_requires_availability" or str(key).startswith("_dataset_")
            for key in row
        ):
            has_pipeline_metadata = True
            break
    if has_pipeline_metadata:
        raise ValueError(
            "dataset verification metadata is missing, invalid or mixed; "
            "rows carry partial pipeline metadata without a verified dataset envelope."
        )
    if not test_only_allow_legacy_rows:
        raise ValueError(
            "raw/legacy comparator rows are not allowed in production comparison; "
            "a verified dataset envelope with an authenticated export manifest is required. "
            "Only an explicit test-only legacy allowance may accept synthetic legacy rows."
        )
    return {
        "pipeline_backed": False,
        "strict_default": False,
        "verification": {
            "status": "NOT_APPLICABLE",
            "verified": None,
            "pipeline_rows": False,
            "manifest_key_id": None,
            "manifest_export_id": None,
            "manifest_signature_algorithm": None,
            "source_identity_verified": None,
            "test_only_legacy_allowance": True,
        },
    }, None


def _history_row_kickoff(row: Any) -> Optional[str]:
    if not isinstance(row, dict):
        return None
    fixture = row.get("fixture")
    if isinstance(fixture, dict):
        return fixture.get("date")
    return row.get("date")


def _available_history_rows(
    history_rows: Sequence[Any],
    event: Dict[str, Any],
    *,
    strict: bool = False,
) -> List[Any]:
    """Filter history rows by the point-in-time availability contract.

    Strict mode (required for pipeline-backed rows) requires every row to be a
    mapping with a valid, timezone-aware ``_available_at`` timestamp strictly
    before the evaluation kickoff. Both the historical kickoff and the
    availability timestamp must be strictly before that kickoff.

    Legacy mode keeps the old kickoff-only behaviour for rows that do not carry
    ``_available_at``. Rows that do carry it are always filtered.
    """
    filtered: List[Any] = []
    kickoff_dt = event.get("kickoff_dt")
    for row in history_rows:
        if not isinstance(row, dict):
            continue
        if "_available_at" not in row:
            if not strict:
                filtered.append(row)
            continue
        available_dt = time_utils.parse_utc_datetime(row.get("_available_at"))
        if available_dt is None or kickoff_dt is None or available_dt >= kickoff_dt:
            continue
        historical_kickoff_dt = time_utils.parse_utc_datetime(
            _history_row_kickoff(row)
        )
        if historical_kickoff_dt is None or historical_kickoff_dt >= kickoff_dt:
            continue
        filtered.append(row)
    return filtered


# ---------------------------------------------------------------------------
# Event normalisation and exclusion (shared cohort gate)
# ---------------------------------------------------------------------------


def _base_football_event(
    row: Any,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(row, dict):
        return None, "ROW_NOT_MAPPING"
    fixture = row.get("fixture")
    if not isinstance(fixture, dict):
        return None, "MISSING_FIXTURE_IDENTITY"
    raw_kickoff = fixture.get("date")
    kickoff = _parse_kickoff(raw_kickoff)
    if kickoff is None:
        return None, "INVALID_KICKOFF"
    league = row.get("league") if isinstance(row.get("league"), dict) else {}
    competition = _falseish_text(
        league.get("id") if league.get("id") is not None else row.get("league_id")
    )
    if competition is None:
        return None, "MISSING_COMPETITION"
    teams = row.get("teams") if isinstance(row.get("teams"), dict) else {}
    home = teams.get("home") if isinstance(teams.get("home"), dict) else {}
    away = teams.get("away") if isinstance(teams.get("away"), dict) else {}
    home_id = home.get("id")
    away_id = away.get("id")
    if (
        home_id is None
        or away_id is None
        or str(home_id).strip() == ""
        or str(away_id).strip() == ""
        or str(home_id) == str(away_id)
    ):
        return None, "MISSING_FIXTURE_IDENTITY"
    canonical_home = _falseish_text(row.get("canonical_home_id"))
    canonical_away = _falseish_text(row.get("canonical_away_id"))
    if canonical_home is None or canonical_away is None:
        return None, "MISSING_CANONICAL_IDENTITY"
    if canonical_home == canonical_away:
        return None, "INVALID_CANONICAL_IDENTITY"
    fixture_id = fixture.get("id")
    event_key = "|".join(
        [
            FOOTBALL,
            competition,
            kickoff,
            "|".join(sorted((canonical_home, canonical_away))),
        ]
    )
    return {
        "sport": FOOTBALL,
        "row": row,
        "fixture": row,
        "fixture_meta": fixture,
        "kickoff": kickoff,
        "competition": competition,
        "season": league.get("season") if league.get("season") is not None else row.get("season"),
        "home_id": home_id,
        "away_id": away_id,
        "home_name": home.get("name"),
        "away_name": away.get("name"),
        "canonical_home_id": canonical_home,
        "canonical_away_id": canonical_away,
        "fixture_id": fixture_id,
        "event_key": event_key,
        "kickoff_dt": time_utils.parse_utc_datetime(kickoff),
    }, None


def _base_basketball_event(
    row: Any,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(row, dict):
        return None, "ROW_NOT_MAPPING"
    raw_kickoff = row.get("date")
    kickoff = _parse_kickoff(raw_kickoff)
    if kickoff is None:
        return None, "INVALID_KICKOFF"
    league = row.get("league") if isinstance(row.get("league"), dict) else {}
    league_id = _positive_int(league.get("id"))
    season = _positive_int(league.get("season"))
    if league_id is None:
        return None, "MISSING_COMPETITION"
    if season is None:
        return None, "MISSING_SEASON"
    teams = row.get("teams") if isinstance(row.get("teams"), dict) else {}
    home = teams.get("home") if isinstance(teams.get("home"), dict) else {}
    away = teams.get("away") if isinstance(teams.get("away"), dict) else {}
    home_id = _positive_int(home.get("id"))
    away_id = _positive_int(away.get("id"))
    if home_id is None or away_id is None:
        return None, "MISSING_IDENTITY"
    if home_id == away_id:
        return None, "INVALID_IDENTITY"
    competition = str(league_id)
    game_id = row.get("id")
    event_key = "|".join(
        [
            BASKETBALL,
            competition,
            kickoff,
            "|".join(sorted((str(home_id), str(away_id)))),
        ]
    )
    return {
        "sport": BASKETBALL,
        "row": row,
        "game": row,
        "kickoff": kickoff,
        "competition": competition,
        "season": season,
        "league_id": league_id,
        "home_id": home_id,
        "away_id": away_id,
        "home_name": home.get("name"),
        "away_name": away.get("name"),
        "home_key": str(home_id),
        "away_key": str(away_id),
        "game_id": game_id,
        "event_key": event_key,
        "kickoff_dt": time_utils.parse_utc_datetime(kickoff),
    }, None


def _finish_football_event(
    event: Dict[str, Any],
    *,
    history_rows: Sequence[Dict[str, Any]],
    min_prior_matches: int,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    fixture = event["fixture"]
    if not historical_match_policy.is_finished_match(fixture, sport=FOOTBALL):
        return None, "NOT_FINISHED"
    outcome = comp._football_outcome(fixture)
    if outcome not in FOOTBALL_LABELS:
        return None, "MISSING_OUTCOME"
    has_history = historical_features.fixture_has_minimum_history(
        history_rows,
        event["home_id"],
        event["away_id"],
        event["kickoff"],
        min_prior_matches,
    )
    if not has_history:
        return None, "INSUFFICIENT_POINT_IN_TIME_HISTORY"
    event = dict(event)
    event["outcome"] = outcome
    event["history_rows"] = history_rows
    return event, None


def _finish_basketball_event(
    event: Dict[str, Any],
    *,
    history_rows: Sequence[Dict[str, Any]],
    min_prior_matches: int,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    game = event["game"]
    if not historical_match_policy.is_finished_match(game, sport=BASKETBALL):
        return None, "NOT_FINISHED"
    outcome = comp._basketball_outcome(game)
    if outcome not in BASKETBALL_LABELS:
        return None, "MISSING_OUTCOME"
    home_stats = historical_basketball_features.reconstruct_basketball_team_stats(
        history_rows, event["home_id"], event["kickoff"]
    )
    away_stats = historical_basketball_features.reconstruct_basketball_team_stats(
        history_rows, event["away_id"], event["kickoff"]
    )
    if (
        home_stats is None
        or away_stats is None
        or int(home_stats.get("matches") or 0) < min_prior_matches
        or int(away_stats.get("matches") or 0) < min_prior_matches
    ):
        return None, "INSUFFICIENT_POINT_IN_TIME_HISTORY"
    event = dict(event)
    event["outcome"] = outcome
    event["history_rows"] = history_rows
    event["home_stats"] = home_stats
    event["away_stats"] = away_stats
    return event, None


# ---------------------------------------------------------------------------
# Incumbent and candidate predictions
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _offline_identity_guard():
    """Prevent basketball contract provenance from touching identity storage.

    ``predict_game`` resolves team names for a provenance-only knowledge block
    inside a try/except. That resolver can query stored identities. This
    reconstruction is offline and read-only, so the resolver is temporarily
    disabled and the block falls back to an unknown context. Probabilities are
    produced before that block and are unaffected.
    """
    try:
        import team_identity
    except Exception:
        yield
        return
    original = team_identity.resolve_canonical_team_id

    def _no_storage_resolve(*_args: Any, **_kwargs: Any) -> None:
        return None

    team_identity.resolve_canonical_team_id = _no_storage_resolve
    try:
        yield
    finally:
        team_identity.resolve_canonical_team_id = original


def _football_incumbent(event: Dict[str, Any], min_prior_matches: int) -> Tuple[Optional[Dict[str, float]], Optional[str]]:
    league_id = _maybe_int(event["competition"])
    season = _maybe_int(event.get("season"))
    try:
        result = backtest._historical_prediction_for_fixture(
            event["history_rows"],
            event["fixture"],
            min_prior_matches=min_prior_matches,
            calibrator=None,
            league_id=league_id,
            season=season,
        )
    except Exception as exc:
        return None, f"incumbent_error:{type(exc).__name__}"
    if not isinstance(result, dict):
        return None, "incumbent_no_prediction"
    prediction = result.get("prediction")
    if not isinstance(prediction, dict):
        return None, "incumbent_no_prediction"
    if prediction.get("insufficient_data") or prediction.get("status") in {
        "INVALID_PROBABILITY",
        "CALIBRATION_ERROR",
    }:
        return None, "incumbent_no_prediction"
    metadata = prediction.get("calibration_metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    if (
        metadata.get("calibration_status") != "UNAVAILABLE"
        or metadata.get("calibration_method") != "NONE"
    ):
        return None, "incumbent_calibration_not_disabled"
    markets = prediction.get("markets") if isinstance(prediction.get("markets"), dict) else {}
    match_result = markets.get("match_result")
    if not isinstance(match_result, dict) or not match_result:
        return None, "incumbent_missing_probabilities"
    distribution = _validated_distribution(match_result, FOOTBALL_CLASSES)
    if distribution is None:
        return None, "incumbent_invalid_probabilities"
    return distribution, None


def _basketball_incumbent(event: Dict[str, Any]) -> Tuple[Optional[Dict[str, float]], Optional[str]]:
    try:
        with _offline_identity_guard():
            prediction = basketball_model.predict_game(
                event["game"],
                home_stats_override=event["home_stats"],
                away_stats_override=event["away_stats"],
                calibrator=None,
                data_cutoff_timestamp=event["kickoff"],
                prediction_timestamp=event["kickoff"],
                model_artifact=None,
            )
    except Exception as exc:
        return None, f"incumbent_error:{type(exc).__name__}"
    if not isinstance(prediction, dict):
        return None, "incumbent_no_prediction"
    if prediction.get("insufficient_data") or prediction.get("status") in {
        "INVALID_PROBABILITY",
        "INVALID_CALIBRATED_PROBABILITY",
        "CALIBRATION_ERROR",
    }:
        return None, "incumbent_no_prediction"
    metadata = prediction.get("calibration_metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    if (
        metadata.get("calibration_status") != "UNAVAILABLE"
        or metadata.get("calibration_method") != "NONE"
    ):
        return None, "incumbent_calibration_not_disabled"
    raw = prediction.get("raw_probabilities") if isinstance(prediction.get("raw_probabilities"), dict) else {}
    moneyline = raw.get("moneyline")
    if not isinstance(moneyline, dict) or not moneyline:
        return None, "incumbent_missing_probabilities"
    distribution = _validated_distribution(moneyline, BASKETBALL_CLASSES)
    if distribution is None:
        return None, "incumbent_invalid_probabilities"
    return distribution, None


def _football_competition_decision(
    params: Dict[str, Any], competition: str
) -> Tuple[bool, Optional[str]]:
    """Explicit competition eligibility, stricter than missing metadata passing."""
    competitions = params.get("competitions")
    if not isinstance(competitions, dict):
        return False, "candidate_competition_metadata_missing"
    entry = competitions.get(str(competition))
    if entry is None:
        return False, "candidate_competition_metadata_missing"
    if not isinstance(entry, dict) or not isinstance(entry.get("eligible"), bool):
        return False, "candidate_competition_metadata_invalid"
    if entry.get("eligible") is not True:
        return False, "candidate_competition_ineligible"
    return True, None


def _candidate_adapter_output(
    sport: str,
    artifact: Dict[str, Any],
    event: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Run the production adapter checks without activating the artifact.

    ``active_model.football_features`` and ``active_model.basketball_points``
    already accept an explicit artifact and never load or promote an active
    model. A football competition must also be explicitly eligible in the
    artifact's competition metadata; missing metadata fails closed here even
    though the production adapter treats an absent entry as unknown.
    """
    params = artifact.get("params") or {}
    if sport == FOOTBALL:
        allowed, reason = _football_competition_decision(params, event["competition"])
        if not allowed:
            return None, reason
        try:
            output = active_model.football_features(
                artifact,
                [
                    event["canonical_home_id"],
                    event["home_id"],
                    event.get("home_name"),
                ],
                [
                    event["canonical_away_id"],
                    event["away_id"],
                    event.get("away_name"),
                ],
                league_id=_maybe_int(event["competition"]),
            )
        except Exception as exc:
            return None, f"candidate_error:{type(exc).__name__}"
    else:
        try:
            output = active_model.basketball_points(
                artifact,
                [event["home_id"], event.get("home_name")],
                [event["away_id"], event.get("away_name")],
            )
        except Exception as exc:
            return None, f"candidate_error:{type(exc).__name__}"
    if not isinstance(output, dict):
        return None, "candidate_not_eligible"
    return output, None


def _candidate_prediction(
    sport: str,
    artifact: Dict[str, Any],
    event: Dict[str, Any],
) -> Tuple[Optional[Dict[str, float]], Optional[str]]:
    params = artifact.get("params") or {}
    adapter, adapter_reason = _candidate_adapter_output(sport, artifact, event)
    if adapter is None:
        return None, adapter_reason
    team_key = adapter.get("team_key")
    if not isinstance(team_key, dict):
        return None, "candidate_not_eligible"
    home = team_key.get("home")
    away = team_key.get("away")
    if not home or not away or home == away:
        return None, "candidate_not_eligible"
    try:
        prediction = mt.predict(params, sport, home, away)
    except Exception as exc:
        return None, f"candidate_error:{type(exc).__name__}"
    if prediction is None:
        return None, "candidate_no_prediction"
    if not isinstance(prediction, dict):
        return None, "candidate_no_prediction"
    distribution = _validated_distribution(prediction, _class_keys(sport))
    if distribution is None:
        return None, "candidate_invalid_probabilities"
    return distribution, None


# ---------------------------------------------------------------------------
# Metrics and paired statistics
# ---------------------------------------------------------------------------


def _cohort_summary(
    sport: str,
    records: Sequence[Dict[str, Any]],
    *,
    resamples: int,
    seed: int,
) -> Dict[str, Any]:
    labels = _labels(sport)
    if not records:
        empty = comp.score_records([], "candidate", labels)
        return {
            "samples": 0,
            "incumbent": comp.score_records([], "incumbent", labels),
            "candidate": empty,
            "paired_log_loss": {"pairs": 0, "status": "no_paired_fixtures"},
            "paired_brier_improvement": {
                "pairs": 0,
                "mean_improvement": None,
                "ci_low": None,
                "ci_high": None,
                "method": "none",
                "decision": "no_samples",
            },
        }
    incumbent_rows: List[Dict[str, Any]] = []
    candidate_rows: List[Dict[str, Any]] = []
    classes = _class_keys(sport)
    market_key = "match_result" if sport == FOOTBALL else "moneyline"
    for record in records:
        actual_class = record["actual"]
        for side, target in (("incumbent", incumbent_rows), ("candidate", candidate_rows)):
            probs = record[side]
            brier = sum(
                (probs[key] - (1.0 if key == actual_class else 0.0)) ** 2
                for key in classes
            )
            p_actual = min(max(float(probs[actual_class]), 1e-12), 1.0)
            target.append(
                {
                    "snapshot_id": record["snapshot_id"],
                    "timestamp": record["kickoff"],
                    "actual": actual_class,
                    "probabilities": {market_key: {key: probs[key] for key in classes}},
                    "brier": brier,
                    "log_loss": -math.log(p_actual),
                }
            )
    return {
        "samples": len(records),
        "incumbent": comp.score_records(records, "incumbent", labels),
        "candidate": comp.score_records(records, "candidate", labels),
        "paired_log_loss": comp.paired_delta(
            records, resamples=resamples, seed=seed
        ),
        "paired_brier_improvement": calibration.paired_bootstrap_improvement(
            incumbent_rows, candidate_rows, resamples=resamples, seed=seed
        ),
    }


def _sample_assessment(
    scored: int,
    *,
    min_competition_threshold: int,
    production_min: int,
) -> Dict[str, Any]:
    return {
        "scored_events": scored,
        "min_competition_sample_threshold": min_competition_threshold,
        "production_min_eval_samples": production_min,
        "sample_label": (
            "OK" if scored >= min_competition_threshold else "INSUFFICIENT_SAMPLE"
        ),
        "meets_production_min_eval_samples": scored >= production_min,
        "evidence_note": (
            "Research evidence only. Existing production evidence thresholds are "
            "reported unchanged and are not bypassed by this harness."
        ),
    }


# ---------------------------------------------------------------------------
# Main reconstruction entry points
# ---------------------------------------------------------------------------


def _reconstruct(
    sport: str,
    rows: Iterable[Dict[str, Any]],
    candidate_artifact: Dict[str, Any],
    *,
    evaluation_cutoff: str,
    window_start: Optional[str] = None,
    min_prior_matches: Optional[int] = None,
    resamples: int = 2000,
    seed: int = 20260101,
    include_records: bool = False,
    repository_commit: Optional[str] = None,
    strict_availability: Optional[bool] = None,
    test_only_allow_unverified_dataset: bool = False,
    test_only_allow_legacy_rows: bool = False,
) -> Dict[str, Any]:
    if sport not in SUPPORTED_SPORTS:
        raise ValueError(f"unsupported sport: {sport!r}")
    if min_prior_matches is None:
        min_prior_matches = int(getattr(config, "MIN_HISTORICAL_SAMPLE", 5))
    if (
        isinstance(min_prior_matches, bool)
        or not isinstance(min_prior_matches, int)
        or min_prior_matches < 0
    ):
        raise ValueError("min_prior_matches must be a non-negative integer.")
    if isinstance(resamples, bool) or not isinstance(resamples, int) or resamples <= 0:
        raise ValueError("resamples must be a positive integer.")
    cutoff_dt = time_utils.parse_utc_datetime(evaluation_cutoff)
    if cutoff_dt is None:
        raise ValueError("evaluation_cutoff must be a valid timezone-aware timestamp.")
    cutoff_normalised = time_utils.format_utc_iso(cutoff_dt)
    start_dt = None
    start_normalised = None
    if window_start is not None:
        start_dt = time_utils.parse_utc_datetime(window_start)
        if start_dt is None:
            raise ValueError("window_start must be a valid timezone-aware timestamp.")
        start_normalised = time_utils.format_utc_iso(start_dt)
        if start_dt > cutoff_dt:
            raise ValueError("window_start must not be after evaluation_cutoff.")

    input_container = rows
    rows = list(rows)
    _assert_row_sport(sport, rows)
    if not isinstance(test_only_allow_unverified_dataset, bool):
        raise ValueError(
            "test_only_allow_unverified_dataset must be a boolean when provided."
        )
    if not isinstance(test_only_allow_legacy_rows, bool):
        raise ValueError(
            "test_only_allow_legacy_rows must be a boolean when provided."
        )
    dataset_trust, canonical_rows = _dataset_input_trust(
        input_container,
        rows,
        sport,
        test_only_allow_unverified_dataset=test_only_allow_unverified_dataset,
        test_only_allow_legacy_rows=test_only_allow_legacy_rows,
    )
    if canonical_rows is not None:
        rows = list(canonical_rows)
    pipeline_backed = bool(dataset_trust["pipeline_backed"])
    dataset_verification = dataset_trust["verification"]
    if strict_availability is None:
        strict_availability = bool(dataset_trust["strict_default"])
    elif not isinstance(strict_availability, bool):
        raise ValueError("strict_availability must be a boolean when provided.")
    elif pipeline_backed and not strict_availability:
        raise ValueError(
            "pipeline-backed rows require strict point-in-time availability checks."
        )
    params, training_cutoff_text, training_cutoff_dt = _validate_candidate_artifact(
        sport, candidate_artifact
    )
    artifact_before = _artifact_snapshot(candidate_artifact)

    history_by_competition: Dict[str, List[Dict[str, Any]]] = {}
    if sport == FOOTBALL:
        history_by_competition = {
            comp_key: [
                row
                for row in rows
                if isinstance(row, dict)
                and _row_competition(FOOTBALL, row) == comp_key
            ]
            for comp_key in {
                _row_competition(FOOTBALL, row)
                for row in rows
                if isinstance(row, dict) and _row_competition(FOOTBALL, row) is not None
            }
        }
    else:
        history_by_competition = {
            comp_key: [
                row
                for row in rows
                if isinstance(row, dict)
                and _row_competition(BASKETBALL, row) == comp_key
            ]
            for comp_key in {
                _row_competition(BASKETBALL, row)
                for row in rows
                if isinstance(row, dict) and _row_competition(BASKETBALL, row) is not None
            }
        }

    exclusion_counts: Dict[str, int] = {}
    excluded_records: List[Dict[str, Any]] = []

    def _exclude(row_index: int, row: Any, reason: str) -> None:
        exclusion_counts[reason] = exclusion_counts.get(reason, 0) + 1
        if include_records:
            excluded_records.append(
                {
                    "row_index": row_index,
                    "reason": reason,
                    "projection": _project_row(sport, row),
                }
            )

    base_events: List[Dict[str, Any]] = []
    for index, row in enumerate(rows):
        base_fn = _base_football_event if sport == FOOTBALL else _base_basketball_event
        event, reason = base_fn(row)
        if reason is not None:
            _exclude(index, row, reason)
            continue
        event["row_index"] = index
        kickoff_dt = event["kickoff_dt"]
        if kickoff_dt > cutoff_dt or (start_dt is not None and kickoff_dt < start_dt):
            _exclude(index, row, "OUTSIDE_EVALUATION_WINDOW")
            continue
        # Training includes only rows strictly before its cutoff, so an event
        # before the candidate training cutoff could have been used to fit the
        # candidate. Exclude it from both models and from paired statistics.
        if kickoff_dt < training_cutoff_dt:
            _exclude(index, row, "BEFORE_CANDIDATE_TRAINING_CUTOFF")
            continue
        base_events.append(event)

    key_counts: Dict[str, int] = {}
    for event in base_events:
        key_counts[event["event_key"]] = key_counts.get(event["event_key"], 0) + 1

    eligible_events: List[Dict[str, Any]] = []
    for event in base_events:
        if key_counts.get(event["event_key"], 0) > 1:
            _exclude(event["row_index"], event["row"], "DUPLICATE_EVENT_KEY")
            continue
        history_rows = _available_history_rows(
            history_by_competition.get(event["competition"], []),
            event,
            strict=strict_availability,
        )
        finish_fn = (
            _finish_football_event if sport == FOOTBALL else _finish_basketball_event
        )
        finished, reason = finish_fn(
            event,
            history_rows=history_rows,
            min_prior_matches=min_prior_matches,
        )
        if reason is not None:
            _exclude(event["row_index"], event["row"], reason)
            continue
        eligible_events.append(finished)

    eligible_events.sort(key=lambda item: (item["kickoff"], item["event_key"]))

    candidate_abstentions: Dict[str, int] = {}
    incumbent_abstentions: Dict[str, int] = {}
    abstention_events: List[Dict[str, Any]] = []
    paired_records: List[Dict[str, Any]] = []
    candidate_present = 0
    incumbent_present = 0

    for event in eligible_events:
        if sport == FOOTBALL:
            incumbent, incumbent_reason = _football_incumbent(event, min_prior_matches)
        else:
            incumbent, incumbent_reason = _basketball_incumbent(event)
        candidate, candidate_reason = _candidate_prediction(
            sport, candidate_artifact, event
        )
        if incumbent is not None:
            incumbent_present += 1
        if candidate is not None:
            candidate_present += 1
        if incumbent_reason is not None:
            incumbent_abstentions[incumbent_reason] = (
                incumbent_abstentions.get(incumbent_reason, 0) + 1
            )
        if candidate_reason is not None:
            candidate_abstentions[candidate_reason] = (
                candidate_abstentions.get(candidate_reason, 0) + 1
            )
        if incumbent is None or candidate is None:
            abstention_events.append(
                {
                    "event_key": event["event_key"],
                    "kickoff": event["kickoff"],
                    "competition": event["competition"],
                    "incumbent_reason": incumbent_reason,
                    "candidate_reason": candidate_reason,
                }
            )
            continue
        paired_records.append(
            {
                "snapshot_id": event["event_key"],
                "event_key": event["event_key"],
                "kickoff": event["kickoff"],
                "competition": event["competition"],
                "season": event.get("season"),
                "outcome": event["outcome"],
                "actual": _LABEL_TO_CLASS[event["outcome"]],
                "incumbent": incumbent,
                "candidate": candidate,
            }
        )

    if _artifact_snapshot(candidate_artifact) != artifact_before:
        raise RuntimeError(
            "candidate artifact state changed during reconstruction; refusing to report."
        )

    scored = len(paired_records)
    eligible_count = len(eligible_events)
    production_min = int(mt.PRODUCTION_MIN_EVAL_SAMPLES)
    min_competition_threshold = int(
        getattr(config, "MIN_EVALUATION_SAMPLE_THRESHOLD", 30)
    )

    model_config, feature_config = (
        _football_configuration(min_prior_matches)
        if sport == FOOTBALL
        else _basketball_configuration(min_prior_matches)
    )
    dataset_fingerprint = _dataset_fingerprint(
        sport,
        rows,
        evaluation_cutoff=cutoff_normalised,
        window_start=start_normalised,
    )
    commit = repository_commit if repository_commit is not None else _repository_commit()

    eligible_by_competition: Dict[str, int] = {}
    for event in eligible_events:
        key = str(event["competition"])
        eligible_by_competition[key] = eligible_by_competition.get(key, 0) + 1
    records_by_competition: Dict[str, List[Dict[str, Any]]] = {}
    for record in paired_records:
        records_by_competition.setdefault(str(record["competition"]), []).append(record)

    competition_keys = sorted(
        set(eligible_by_competition) | set(records_by_competition)
    )
    per_competition: Dict[str, Any] = {}
    for key in competition_keys:
        cohort = records_by_competition.get(key, [])
        eligible_here = eligible_by_competition.get(key, 0)
        summary = _cohort_summary(
            sport, cohort, resamples=resamples, seed=seed
        )
        per_competition[key] = {
            "eligible_events": eligible_here,
            "scored_events": len(cohort),
            "paired_coverage": (len(cohort) / eligible_here) if eligible_here else 0.0,
            "sample_assessment": _sample_assessment(
                len(cohort),
                min_competition_threshold=min_competition_threshold,
                production_min=production_min,
            ),
            **summary,
        }

    overall_summary = _cohort_summary(
        sport, paired_records, resamples=resamples, seed=seed
    )
    incumbent_method = (
        "backtest._historical_prediction_for_fixture -> historical_features / historical_elo / "
        "historical_h2h -> prediction_engine.predict_historical_fixture -> "
        "prediction_engine.predict_from_features; calibrator=None"
        if sport == FOOTBALL
        else "basketball_model.predict_game(model_artifact=None, calibrator=None, "
        "point-in-time reconstructed home_stats_override/away_stats_override)"
    )
    if scored > 0:
        status = "EVALUATED"
    elif eligible_count > 0:
        status = "NO_SCORED_EVENTS"
    elif exclusion_counts.get("BEFORE_CANDIDATE_TRAINING_CUTOFF", 0) > 0:
        status = "INSUFFICIENT_POST_CUTOFF_EVIDENCE"
    else:
        status = "NO_ELIGIBLE_EVENTS"

    report: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "final_decision": status,
        "sport": sport,
        "provenance": {
            "repository_commit": commit,
            "baseline_type": BASELINE_TYPE,
            "baseline_label": BASELINE_TYPE,
            "baseline_warning": BASELINE_WARNING,
            "exact_historical_reproduction": False,
            "sport": sport,
            "candidate_training_cutoff": training_cutoff_text,
            "availability_contract": {
                "strict": bool(strict_availability),
                "pipeline_backed": bool(pipeline_backed),
                "rule": (
                    "historical kickoff and _available_at must both be strictly "
                    "before the evaluation event kickoff"
                ),
            },
            "dataset_identity_verification": {
                "status": dataset_verification["status"],
                "verified": dataset_verification["verified"],
                "pipeline_backed": bool(pipeline_backed),
                "test_only_allowance": bool(
                    test_only_allow_unverified_dataset
                    and pipeline_backed
                    and not dataset_verification.get("verified")
                ),
                "test_only_legacy_allowance": bool(
                    test_only_allow_legacy_rows and not pipeline_backed
                ),
                "manifest_key_id": dataset_verification.get("manifest_key_id"),
                "manifest_export_id": dataset_verification.get("manifest_export_id"),
                "manifest_signature_algorithm": dataset_verification.get(
                    "manifest_signature_algorithm"
                ),
            },
            "training_cutoff_rule": (
                "Evaluation events must have kickoff at or after the candidate "
                "training cutoff; model_training.build_dataset rejects rows at "
                "or after the cutoff."
            ),
            "model_configuration": model_config,
            "model_configuration_fingerprint": _sha256(model_config),
            "feature_configuration": feature_config,
            "feature_configuration_fingerprint": _sha256(feature_config),
            "dataset_fingerprint": dataset_fingerprint,
            "evaluation_window": {
                "start": start_normalised,
                "end": cutoff_normalised,
                "cutoff": cutoff_normalised,
                "rule": (
                    "evaluated events have kickoff in [start, cutoff]; features use only "
                    "completed rows strictly before the event kickoff"
                ),
            },
            "counts": {
                "input_rows": len(rows),
                "eligible_events": eligible_count,
                "excluded_rows": sum(exclusion_counts.values()),
                "scored_events": scored,
                "abstained_events": eligible_count - scored,
            },
            "exclusion_reasons": dict(sorted(exclusion_counts.items())),
            "prediction_method": {
                "incumbent": incumbent_method,
                "candidate": (
                    "active_model.football_features / active_model.basketball_points "
                    "eligibility checks with the explicit frozen artifact, then "
                    "model_training.predict(frozen artifact params); no activation"
                ),
            },
            "calibration_status": {
                "status": "NONE",
                "legacy_baseline_calibration": "UNAVAILABLE",
                "calibration_method": "NONE",
                "calibrator_loaded": False,
                "note": "Legacy v3.0.0 baseline calibration is UNAVAILABLE / NONE.",
            },
            "candidate_artifact": artifact_before,
            "candidate_artifact_unchanged": True,
            "comparison_is_promotion_decision": False,
        },
        "coverage": {
            "eligible_events": eligible_count,
            "paired_scored_events": scored,
            "paired_coverage": (scored / eligible_count) if eligible_count else 0.0,
            "candidate_predicted_events": candidate_present,
            "candidate_coverage": (
                candidate_present / eligible_count if eligible_count else 0.0
            ),
            "incumbent_predicted_events": incumbent_present,
            "incumbent_coverage": (
                incumbent_present / eligible_count if eligible_count else 0.0
            ),
        },
        "abstentions": {
            "candidate": dict(sorted(candidate_abstentions.items())),
            "incumbent": dict(sorted(incumbent_abstentions.items())),
            "events": abstention_events,
        },
        "metrics": {
            **overall_summary,
            "sample_assessment": _sample_assessment(
                scored,
                min_competition_threshold=min_competition_threshold,
                production_min=production_min,
            ),
            "primary_market": "match_result_1x2" if sport == FOOTBALL else "moneyline",
        },
        "per_competition": per_competition,
    }
    if include_records:
        report["records"] = paired_records
        report["excluded_records"] = sorted(
            excluded_records, key=lambda item: item["row_index"]
        )
    return report


def reconstruct_football(
    rows: Iterable[Dict[str, Any]],
    candidate_artifact: Dict[str, Any],
    *,
    evaluation_cutoff: str,
    window_start: Optional[str] = None,
    min_prior_matches: Optional[int] = None,
    resamples: int = 2000,
    seed: int = 20260101,
    include_records: bool = False,
    repository_commit: Optional[str] = None,
    strict_availability: Optional[bool] = None,
    test_only_allow_unverified_dataset: bool = False,
    test_only_allow_legacy_rows: bool = False,
) -> Dict[str, Any]:
    """Reconstruct the football legacy v3.0.0 incumbent and compare a candidate."""
    return _reconstruct(
        FOOTBALL,
        rows,
        candidate_artifact,
        evaluation_cutoff=evaluation_cutoff,
        window_start=window_start,
        min_prior_matches=min_prior_matches,
        resamples=resamples,
        seed=seed,
        include_records=include_records,
        repository_commit=repository_commit,
        strict_availability=strict_availability,
        test_only_allow_unverified_dataset=test_only_allow_unverified_dataset,
        test_only_allow_legacy_rows=test_only_allow_legacy_rows,
    )


def reconstruct_basketball(
    rows: Iterable[Dict[str, Any]],
    candidate_artifact: Dict[str, Any],
    *,
    evaluation_cutoff: str,
    window_start: Optional[str] = None,
    min_prior_matches: Optional[int] = None,
    resamples: int = 2000,
    seed: int = 20260101,
    include_records: bool = False,
    repository_commit: Optional[str] = None,
    strict_availability: Optional[bool] = None,
    test_only_allow_unverified_dataset: bool = False,
    test_only_allow_legacy_rows: bool = False,
) -> Dict[str, Any]:
    """Reconstruct the basketball legacy v3.0.0 incumbent and compare a candidate."""
    return _reconstruct(
        BASKETBALL,
        rows,
        candidate_artifact,
        evaluation_cutoff=evaluation_cutoff,
        window_start=window_start,
        min_prior_matches=min_prior_matches,
        resamples=resamples,
        seed=seed,
        include_records=include_records,
        repository_commit=repository_commit,
        strict_availability=strict_availability,
        test_only_allow_unverified_dataset=test_only_allow_unverified_dataset,
        test_only_allow_legacy_rows=test_only_allow_legacy_rows,
    )


def reconstruct_baseline(
    sport: str,
    rows: Iterable[Dict[str, Any]],
    candidate_artifact: Dict[str, Any],
    *,
    evaluation_cutoff: str,
    window_start: Optional[str] = None,
    min_prior_matches: Optional[int] = None,
    resamples: int = 2000,
    seed: int = 20260101,
    include_records: bool = False,
    repository_commit: Optional[str] = None,
    strict_availability: Optional[bool] = None,
    test_only_allow_unverified_dataset: bool = False,
    test_only_allow_legacy_rows: bool = False,
) -> Dict[str, Any]:
    """Dispatch reconstruction for one sport; sports cannot be mixed."""
    if sport == FOOTBALL:
        return reconstruct_football(
            rows,
            candidate_artifact,
            evaluation_cutoff=evaluation_cutoff,
            window_start=window_start,
            min_prior_matches=min_prior_matches,
            resamples=resamples,
            seed=seed,
            include_records=include_records,
            repository_commit=repository_commit,
            strict_availability=strict_availability,
            test_only_allow_unverified_dataset=test_only_allow_unverified_dataset,
            test_only_allow_legacy_rows=test_only_allow_legacy_rows,
        )
    if sport == BASKETBALL:
        return reconstruct_basketball(
            rows,
            candidate_artifact,
            evaluation_cutoff=evaluation_cutoff,
            window_start=window_start,
            min_prior_matches=min_prior_matches,
            resamples=resamples,
            seed=seed,
            include_records=include_records,
            repository_commit=repository_commit,
            strict_availability=strict_availability,
            test_only_allow_unverified_dataset=test_only_allow_unverified_dataset,
            test_only_allow_legacy_rows=test_only_allow_legacy_rows,
        )
    raise ValueError(f"unsupported sport: {sport!r}")


__all__ = [
    "SCHEMA_VERSION",
    "BASELINE_TYPE",
    "BASELINE_WARNING",
    "FOOTBALL",
    "BASKETBALL",
    "reconstruct_football",
    "reconstruct_basketball",
    "reconstruct_baseline",
]
