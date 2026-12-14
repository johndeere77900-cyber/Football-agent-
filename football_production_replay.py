"""Genuine production football historical simulation replay.

This module mirrors ``basketball_production_replay`` for football. It replays
finished football fixtures through the authoritative production prediction path
(``prediction_engine.predict_from_features``) and settles the approved football
markets through the existing market grading helpers.

Point-in-time rules
-------------------
* Features come only from matches strictly before the fixture kickoff. A
  simultaneous game and every later game are excluded.
* The model artefact is resolved as of the decision timestamp. An artefact is
  used only when it genuinely existed then: its ``created_at`` and its
  ``training_cutoff`` must both be readable and at or before the decision
  instant, it must be a verified football artefact, it must have been promoted
  (``active`` or ``retired``), and a recorded activation interval must prove it
  was active at the decision instant. A candidate artefact is refused, and a
  retired row is used only inside the interval when it was really active.
* A readable timestamp later than the decision is proof of absence and may
  exclude an artefact. A missing or unreadable timestamp is *not*: it cannot
  establish that the artefact was absent, so such a row blocks resolution.
* The built-in feature model is used only when the registry is genuinely empty,
  and the provenance records that fallback explicitly. When artefacts exist but
  activation history is missing, ambiguous, unreadable or does not identify the
  model active at the decision instant, the fixture is reported INCOMPLETE, is
  excluded with a specific reason, and never enters the ledger.
* A registry or activation-history read failure is also incomplete evidence and
  is never called a built-in fallback.

Settlement
----------
* Match result settles on the final score (home/draw/away).
* Total goals settle against the configured line; a total exactly equal to the
  line is a PUSH and produces no total row.

Dry run is the default. Nothing is written to the ledger unless the caller
passes ``dry_run=False`` and a ``simulation_run_id``.
"""

from __future__ import annotations

import argparse
import json
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import active_model
import backtest
import config
import fixture_identity
import historical_features
import historical_match_policy
import historical_simulation_ledger
import market_grading
import model_activation
import model_training
import prediction_engine
import storage
import time_utils
from basketball_production_replay import resolve_as_of_artifact

SPORT = "football"
MODEL_FAMILY = "production"
IMPLEMENTATION = "football_production_replay"
REPLAY_VERSION = "football-production-replay-v1"

_PROMOTED_STATUSES = ("active", "retired")


def _parse(value: Any):
    try:
        return time_utils.parse_utc_datetime(value)
    except Exception:
        return None


def _team_id(fixture: Dict[str, Any], side: str) -> Optional[int]:
    teams = fixture.get("teams")
    if not isinstance(teams, dict):
        return None
    team = teams.get(side)
    if not isinstance(team, dict):
        return None
    value = team.get("id")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _kickoff(fixture: Dict[str, Any]) -> str:
    return str(fixture.get("fixture", {}).get("date") or "")


def logical_fixture_key(fixture: Dict[str, Any], competition: Any) -> Optional[str]:
    home = _team_id(fixture, "home")
    away = _team_id(fixture, "away")
    kickoff = _kickoff(fixture)
    try:
        kickoff_norm = fixture_identity.normalize_kickoff(kickoff)
    except Exception:
        kickoff_norm = kickoff
    if home is None or away is None or home == away or not kickoff_norm:
        return None
    if competition is None or str(competition) == "":
        return None
    low, high = sorted((home, away))
    return f"{SPORT}|{competition}|{kickoff_norm}|{low}|{high}"


class ArtifactRegistryError(RuntimeError):
    pass


def _validated_rows(rows: Any, what: str) -> List[Dict[str, Any]]:
    if not isinstance(rows, (list, tuple)):
        raise ArtifactRegistryError(f"{what} returned an invalid response")
    items = list(rows)
    for item in items:
        if not isinstance(item, dict):
            raise ArtifactRegistryError(f"{what} returned a malformed row")
    return items


_UNESTABLISHED_TIMELINE_REASONS = (
    "missing_created_at",
    "malformed_created_at",
    "missing_training_cutoff",
    "malformed_training_cutoff",
)


def _final_goals(fixture: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    goals = historical_match_policy.get_football_match_goals(fixture)
    if goals is None:
        return None
    home, away = goals
    if isinstance(home, bool) or isinstance(away, bool):
        return None
    try:
        return int(home), int(away)
    except (TypeError, ValueError):
        return None


def _valid_prob(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    if math.isnan(number) or math.isinf(number):
        return False
    return 0.0 <= number <= 1.0


def _provenance(
    *,
    resolution: Dict[str, Any],
    kickoff: str,
    training_cutoff: str,
    model_version: Optional[str],
    feature_version: Optional[str],
    fixture_key: str,
    simulation_run_id: Optional[str],
    line: Optional[float],
) -> Dict[str, Any]:
    provenance = {
        "model_family": MODEL_FAMILY,
        "implementation": IMPLEMENTATION,
        "implementation_version": REPLAY_VERSION,
        "model_source": resolution["model_source"],
        "model_version": model_version,
        "feature_version": feature_version,
        "artifact_version": resolution["artifact_version"],
        "artifact_status": resolution["artifact_status"],
        "artifact_created_at": resolution["artifact_created_at"],
        "artifact_training_cutoff": resolution["artifact_training_cutoff"],
        "artifact_feature_version": resolution["artifact_feature_version"],
        "artifact_dataset_fingerprint": resolution["artifact_dataset_fingerprint"],
        "artifact_activated_at": (resolution.get("activation_interval") or {}).get(
            "activated_at"
        ),
        "artifact_deactivated_at": (resolution.get("activation_interval") or {}).get(
            "deactivated_at"
        ),
        "artifact_resolution_status": resolution.get("resolution_status"),
        "decision_timestamp": kickoff,
        "data_cutoff_timestamp": kickoff,
        "training_cutoff": training_cutoff,
        "training_cutoff_is_feature_data_cutoff": resolution["artifact"] is None,
        "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
        "logical_fixture_key": fixture_key,
        "simulation_run_id": simulation_run_id,
        "total_line": line,
    }
    if resolution.get("registry_error"):
        provenance["artifact_registry_error"] = resolution["registry_error"]
    return provenance


def _replay_fixture(
    fixture: Dict[str, Any],
    fixtures: Sequence[Dict[str, Any]],
    *,
    competition: str,
    season: Any,
    minimum_matches: int,
    total_line: float,
    simulation_run_id: Optional[str],
    registry: Optional[Sequence[Dict[str, Any]]],
    activations: Optional[Sequence[Dict[str, Any]]],
) -> Dict[str, Any]:
    outcome: Dict[str, Any] = {
        "status": "EXCLUDED",
        "reason": None,
        "records": [],
        "model_source": None,
        "resolution_status": None,
        "rejections": {},
        "total_goals_excluded": False,
        "total_goals_exclusion_reason": None,
        "total_goals_exclusion_detail": None,
        "logical_fixture_key": None,
    }
    match_result_settled = False
    total_goals_settled = False
    kickoff = _kickoff(fixture)
    if not kickoff:
        outcome["reason"] = "UNRESOLVED_KICKOFF"
        return outcome
    try:
        kickoff_norm = fixture_identity.normalize_kickoff(kickoff)
    except Exception:
        kickoff_norm = kickoff
    if not kickoff_norm:
        outcome["reason"] = "UNRESOLVED_KICKOFF"
        return outcome

    fixture_key = logical_fixture_key(fixture, competition)
    outcome["logical_fixture_key"] = fixture_key
    home_id = _team_id(fixture, "home")
    away_id = _team_id(fixture, "away")
    identity_row = {
        "home_team_id": home_id,
        "away_team_id": away_id,
        "canonical_home_id": fixture.get("teams", {}).get("home", {}).get("id"),
        "canonical_away_id": fixture.get("teams", {}).get("away", {}).get("id"),
        "identity_status": fixture.get("identity_status"),
    }
    eligibility = fixture_identity.model_eligibility(identity_row, SPORT)
    if eligibility == "QUARANTINED":
        outcome["reason"] = "QUARANTINED_IDENTITY"
        return outcome
    if eligibility != "ELIGIBLE" or fixture_key is None:
        outcome["reason"] = "UNRESOLVED_IDENTITY"
        return outcome

    if not historical_features.fixture_has_minimum_history(
        list(fixtures), home_id, away_id, kickoff_norm, minimum_matches=minimum_matches
    ):
        outcome["reason"] = "INSUFFICIENT_HISTORY"
        return outcome

    regulation_goals = historical_match_policy.get_regulation_goals(fixture)
    total_goals_score = historical_match_policy.get_totals_and_btts_goals(fixture)
    if regulation_goals is None and total_goals_score is None:
        outcome["reason"] = "MISSING_TARGET"
        return outcome

    resolution = resolve_as_of_artifact(
        kickoff_norm, sport=SPORT, artifacts=registry, activations=activations
    )
    outcome["rejections"] = resolution.get("rejections") or {}
    outcome["resolution_status"] = resolution.get("resolution_status")
    if resolution.get("resolution_status") not in ("resolved", "fallback"):
        if resolution.get("resolution_status") == "activation_unresolved":
            outcome["reason"] = "ARTIFACT_ACTIVATION_UNRESOLVED"
            outcome["error"] = "activation evidence unresolved: " + str(
                resolution.get("resolution_reason")
            )
            return outcome
        outcome["reason"] = "ARTIFACT_RESOLUTION_UNAVAILABLE"
        outcome["error"] = resolution.get("registry_error") or (
            resolution.get("activation_error")
        )
        return outcome

    # Build prediction.
    prediction = None
    model_source = resolution["model_source"]
    artifact = resolution["artifact"]

    home_name = str(fixture.get("teams", {}).get("home", {}).get("name") or "")
    away_name = str(fixture.get("teams", {}).get("away", {}).get("name") or "")
    league_id = None
    league = fixture.get("league")
    if isinstance(league, dict):
        league_id = league.get("id")
    season_val = None
    if isinstance(league, dict):
        season_val = league.get("season")

    if artifact is not None and model_source == "trained_artifact":
        # A trained artifact that has been resolved must never be replaced by
        # the built-in fallback. Preserve its identity on every failure below.
        outcome["model_source"] = "trained_artifact"
        outcome["artifact_version"] = resolution.get("artifact_version")
        outcome["resolution_status"] = resolution.get("resolution_status")
        try:
            features = active_model.football_features(
                artifact,
                [home_id, home_name],
                [away_id, away_name],
                league_id=league_id,
            )
        except Exception as exc:
            outcome["reason"] = "PREDICTION_UNAVAILABLE"
            outcome["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            return outcome
        if features is None:
            outcome["reason"] = "PREDICTION_UNAVAILABLE"
            outcome["error"] = "trained artifact feature extraction returned None"
            return outcome
        try:
            prediction = prediction_engine.predict_from_features(
                features,
                elo_probabilities=None,
                elo_weight=None,
                calibrator=None,
                data_cutoff_timestamp=kickoff_norm,
                prediction_timestamp=kickoff_norm,
                fixture_id=fixture.get("fixture", {}).get("id"),
                league_id=league_id,
                season=season_val,
            )
        except Exception as exc:
            outcome["reason"] = "PREDICTION_UNAVAILABLE"
            outcome["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            return outcome
        if not isinstance(prediction, dict):
            outcome["reason"] = "PREDICTION_UNAVAILABLE"
            outcome["error"] = "trained artifact prediction returned no contract"
            return outcome
    else:
        # Fall back to historical feature path (built-in feature model).
        hist = backtest._historical_prediction_for_fixture(
            list(fixtures),
            fixture,
            min_prior_matches=minimum_matches,
            league_id=league_id,
            season=season_val,
        )
        if hist and isinstance(hist.get("prediction"), dict):
            prediction = hist["prediction"]
            model_source = "builtin_fallback"
        else:
            prediction = None

    if not isinstance(prediction, dict):
        outcome["reason"] = "PREDICTION_UNAVAILABLE"
        return outcome
    if prediction.get("insufficient_data"):
        outcome["reason"] = "PREDICTION_UNAVAILABLE"
        return outcome

    markets = prediction.get("markets") or prediction.get("raw_markets") or {}
    match_result = markets.get("match_result") or {}
    home_prob = match_result.get("home_win")
    draw_prob = match_result.get("draw")
    away_prob = match_result.get("away_win")

    numbers = (home_prob, draw_prob, away_prob)
    if any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.0 <= float(v) <= 1.0
        for v in numbers
    ):
        outcome["reason"] = "PREDICTION_UNAVAILABLE"
        return outcome

    over_under = markets.get("over_under") or {}
    # Only probabilities explicitly for the requested total line may be used.
    line_key = str(total_line).replace(".", "_")
    over_key = f"over_{line_key}"
    under_key = f"under_{line_key}"
    over_prob = over_under.get(over_key)
    under_prob = over_under.get(under_key)
    # Track an explicit market-level exclusion for the total-goals market when
    # its requested-line probabilities are unavailable or invalid. Never
    # substitute probabilities from another line.
    total_goals_excluded = False
    total_goals_exclusion_reason = None
    total_goals_exclusion_detail = {
        "market": "total_goals",
        "requested_line": total_line,
        "over_key": over_key,
        "under_key": under_key,
        "available_keys": sorted(str(k) for k in over_under.keys()),
    }
    if over_prob is None or under_prob is None:
        total_goals_excluded = True
        if over_prob is None and under_prob is None:
            total_goals_exclusion_reason = "TOTAL_GOALS_PROBABILITY_MISSING"
        else:
            total_goals_exclusion_reason = "TOTAL_GOALS_PROBABILITY_MISSING_SIDE"
        over_prob = None
        under_prob = None
    elif not _valid_prob(over_prob) or not _valid_prob(under_prob):
        total_goals_excluded = True
        total_goals_exclusion_reason = "TOTAL_GOALS_PROBABILITY_INVALID"
        over_prob = None
        under_prob = None
    total_goals_exclusion_detail["reason"] = total_goals_exclusion_reason

    model_inputs = prediction.get("model_inputs") or {}
    resolved_model_source = model_inputs.get("model_source") or model_source
    if resolved_model_source not in ("trained_artifact", "builtin_fallback"):
        resolved_model_source = model_source
    model_version = prediction.get("model_version") or model_inputs.get("model_version")
    feature_version = prediction.get("feature_version") or model_inputs.get("feature_version")
    if resolved_model_source == "trained_artifact":
        training_cutoff = (
            model_inputs.get("training_cutoff")
            or resolution["artifact_training_cutoff"]
            or kickoff_norm
        )
    else:
        training_cutoff = kickoff_norm
    outcome["model_source"] = resolved_model_source

    provenance = _provenance(
        resolution=resolution,
        kickoff=kickoff_norm,
        training_cutoff=training_cutoff,
        model_version=model_version,
        feature_version=feature_version,
        fixture_key=fixture_key,
        simulation_run_id=simulation_run_id,
        line=total_line,
    )
    provenance["model_source"] = resolved_model_source
    provenance["training_cutoff_is_feature_data_cutoff"] = (
        resolved_model_source == "builtin_fallback"
    )

    # match_result record (uses 90-minute regulation score)
    reg = regulation_goals
    if reg is not None:
        reg_home, reg_away = reg
        selection = max(
            ("home", float(home_prob)), ("draw", float(draw_prob)), ("away", float(away_prob)),
            key=lambda x: x[1],
        )[0]
        actual_outcome = "home" if reg_home > reg_away else ("away" if reg_away > reg_home else "draw")
        won = selection == actual_outcome
        outcome["records"].append(
            {
                "simulation_run_id": simulation_run_id,
                "evaluator_version": REPLAY_VERSION,
                "sport": SPORT,
                "competition": competition,
                "season": season,
                "logical_fixture_key": fixture_key,
                "kickoff_at": kickoff_norm,
                "decision_timestamp": kickoff_norm,
                "fold_id": None,
                "training_cutoff": training_cutoff,
                "model_version": model_version,
                "feature_version": feature_version,
                "market": "match_result",
                "selection": selection,
                "line": None,
                "probabilities": {
                    "home": float(home_prob),
                    "draw": float(draw_prob),
                    "away": float(away_prob),
                },
                "actual_outcome": {
                    "won": won,
                    "outcome": actual_outcome,
                    "home_goals": reg_home,
                    "away_goals": reg_away,
                },
                "settlement_status": "SETTLED",
                "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
                "exclusion_reason": None,
                "source_provenance": provenance,
            }
        )
        match_result_settled = True

    # total goals record (uses full-match goals, excluding penalty shootout kicks)
    total = total_goals_score
    if total is not None and over_prob is not None and under_prob is not None:
        total_home, total_away = total
        actual_total = total_home + total_away
        if actual_total == total_line:
            outcome["push"] = True
            total_goals_settled = True
    if total is not None and over_prob is not None and under_prob is not None:
        total_home, total_away = total
        actual_total = total_home + total_away
        if actual_total != total_line:
            total_sel = "over" if float(over_prob) >= float(under_prob) else "under"
            actual_selection = "over" if actual_total > total_line else "under"
            outcome["records"].append(
                {
                    "simulation_run_id": simulation_run_id,
                    "evaluator_version": REPLAY_VERSION,
                    "sport": SPORT,
                    "competition": competition,
                    "season": season,
                    "logical_fixture_key": fixture_key,
                    "kickoff_at": kickoff_norm,
                    "decision_timestamp": kickoff_norm,
                    "fold_id": None,
                    "training_cutoff": training_cutoff,
                    "model_version": model_version,
                    "feature_version": feature_version,
                    "market": "total_goals",
                    "selection": total_sel,
                    "line": total_line,
                    "probabilities": {
                        "over": float(over_prob),
                        "under": float(under_prob),
                    },
                    "actual_outcome": {
                        "won": total_sel == actual_selection,
                        "total_goals": actual_total,
                        "over_under": actual_selection,
                    },
                    "settlement_status": "SETTLED",
                    "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
                    "exclusion_reason": None,
                    "source_provenance": provenance,
                }
            )
            total_goals_settled = True

    # Preserve explicit total-goals market exclusion information even when the
    # fixture still has other settleable markets.
    if total_goals_excluded:
        outcome["total_goals_excluded"] = True
        outcome["total_goals_exclusion_reason"] = total_goals_exclusion_reason
        outcome["total_goals_exclusion_detail"] = total_goals_exclusion_detail
    else:
        outcome["total_goals_excluded"] = False
        outcome["total_goals_exclusion_reason"] = None

    if match_result_settled and total_goals_settled:
        outcome["status"] = "SETTLED"
    elif match_result_settled or total_goals_settled:
        outcome["status"] = "PARTIALLY_SETTLED"
    else:
        outcome["reason"] = "NO_SETTLABLE_MARKETS"
        outcome["status"] = "EXCLUDED"

    return outcome


def _load_fixtures(league_id: int, seasons: Iterable[Any]) -> List[Dict[str, Any]]:
    games: List[Dict[str, Any]] = []
    seen = set()
    for season in seasons:
        for game in storage.get_historical_fixtures(league_id, season):
            if not isinstance(game, dict):
                continue
            fid = game.get("fixture", {}).get("id")
            if fid is not None and fid in seen:
                continue
            if fid is not None:
                seen.add(fid)
            games.append(game)
    games.sort(key=lambda g: _kickoff(g))
    return games


def replay(
    league_id: int,
    seasons: Sequence[Any],
    *,
    simulation_run_id: Optional[str] = None,
    total_line: Optional[float] = None,
    minimum_matches: Optional[int] = None,
    dry_run: bool = True,
    fixtures: Optional[Sequence[Dict[str, Any]]] = None,
    artifacts: Optional[Sequence[Dict[str, Any]]] = None,
    activations: Optional[Sequence[Dict[str, Any]]] = None,
    include_records: bool = False,
) -> Dict[str, Any]:
    seasons = list(seasons)
    line = total_line if total_line is not None else 2.5
    if isinstance(line, bool) or not isinstance(line, (int, float)):
        raise ValueError("total_line must be a finite number")
    line = float(line)
    if not math.isfinite(line) or line <= 0:
        raise ValueError("total_line must be a positive finite number")
    minimum = (
        int(minimum_matches)
        if minimum_matches is not None
        else int(getattr(config, "MIN_HISTORICAL_SAMPLE", 5))
    )
    if not dry_run and not simulation_run_id:
        raise ValueError("simulation_run_id is required when dry_run is False")

    all_games = list(fixtures) if fixtures is not None else _load_fixtures(league_id, seasons)
    all_games = [g for g in all_games if isinstance(g, dict)]
    all_games.sort(key=lambda g: _kickoff(g))

    registry: Optional[Sequence[Dict[str, Any]]] = None
    registry_error: Optional[str] = None
    if artifacts is None:
        try:
            registry_rows = model_training.list_artifacts(SPORT)
        except Exception as exc:
            registry_error = f"{type(exc).__name__}: {str(exc)[:200]}"
        else:
            registry = _validated_rows(registry_rows, "artifact registry")
    else:
        registry = _validated_rows(artifacts, "artifact registry")

    activation_rows: Optional[Sequence[Dict[str, Any]]] = None
    activation_error: Optional[str] = None
    if activations is None:
        try:
            rows = model_activation.list_activations(sport=SPORT)
        except Exception as exc:
            activation_error = f"{type(exc).__name__}: {str(exc)[:200]}"
        else:
            activation_rows = _validated_rows(rows, "activation history")
    else:
        activation_rows = _validated_rows(activations, "activation history")

    report: Dict[str, Any] = {
        "implementation": IMPLEMENTATION,
        "replay_version": REPLAY_VERSION,
        "sport": SPORT,
        "model_family": MODEL_FAMILY,
        "league_id": league_id,
        "seasons": seasons,
        "simulation_run_id": simulation_run_id,
        "dry_run": bool(dry_run),
        "total_line": line,
        "minimum_matches": minimum,
        "fixtures_scanned": len(all_games),
        "eligible_fixtures": 0,
        "exclusions": {
            "insufficient_history": 0,
            "unresolved_identity": 0,
            "quarantined_identity": 0,
            "missing_target": 0,
            "prediction_unavailable": 0,
            "unresolved_kickoff": 0,
            "artifact_resolution_unavailable": 0,
            "artifact_activation_unresolved": 0,
            "total_line_mismatch": 0,
            "total_goals_excluded": 0,
            "total_goals_market_excluded": 0,
            "total_market_excluded": 0,
            "total_goals_unavailable": 0,
            "total_probabilities_unavailable": 0,
            "total_goals_probability_missing": 0,
            "total_goals_probability_invalid": 0,
            "no_settleable_markets": 0,
        },
        "evidence_status": "COMPLETE",
        "artifact_registry": {"status": "ok", "error": None},
        "activation_history": {"status": "ok", "error": None},
        "activation_history_coverage": {
            "artifacts": 0,
            "with_activation": 0,
            "without_activation": 0,
        },
        "artifact_rejections": {},
        "future_artifact_rejections": 0,
        "model_source_counts": {"trained_artifact": 0, "builtin_fallback": 0},
        "match_result_decisions": 0,
        "total_goals_decisions": 0,
        "partially_settled_fixtures": 0,
        "market_exclusions": [],
        "pushes": 0,
        "expected_ledger_rows": 0,
        "ledger": None,
        "errors": [],
    }

    versions = {
        str(a.get("version")) for a in (registry or []) if a.get("version")
    }
    activated_versions = {
        str(i.get("version")) for i in (activation_rows or []) if i.get("version")
    }
    report["activation_history_coverage"] = {
        "artifacts": len(versions),
        "with_activation": len(versions & activated_versions),
        "without_activation": len(versions - activated_versions),
    }

    if registry_error or activation_error:
        report["evidence_status"] = "INCOMPLETE"
        report["artifact_registry"] = {
            "status": "unavailable" if registry_error else "ok",
            "error": registry_error,
        }
        report["activation_history"] = {
            "status": "unavailable" if activation_error else "ok",
            "error": activation_error,
        }
        report["exclusions"]["artifact_resolution_unavailable"] = sum(
            1 for g in all_games if historical_match_policy.is_finished_match(g, sport=SPORT)
        )
        if include_records:
            report["records"] = []
        if not dry_run:
            raise ArtifactRegistryError(
                "artefact registry or activation history unavailable; refusing to "
                "write incomplete replay evidence"
            )
        return report

    records: List[Dict[str, Any]] = []
    for game in all_games:
        if not historical_match_policy.is_finished_match(game, sport=SPORT):
            continue
        league = game.get("league") if isinstance(game.get("league"), dict) else {}
        competition = str(league.get("id") or league_id)
        result = _replay_fixture(
            game,
            all_games,
            competition=competition,
            season=game.get("season") or league.get("season") or (seasons[0] if seasons else None),
            minimum_matches=minimum,
            total_line=line,
            simulation_run_id=simulation_run_id,
            registry=registry,
            activations=activation_rows,
        )
        for reason, count in (result.get("rejections") or {}).items():
            report["artifact_rejections"][reason] = (
                report["artifact_rejections"].get(reason, 0) + int(count)
            )
        report["future_artifact_rejections"] += int(
            (result.get("rejections") or {}).get("future_created_at", 0)
        ) + int((result.get("rejections") or {}).get("future_training_cutoff", 0))
        # Record explicit total-goals market exclusions regardless of whether
        # the fixture still has other settleable markets.
        if result.get("total_goals_excluded"):
            report["exclusions"]["total_line_mismatch"] += 1
            for _counter in (
                "total_goals_excluded",
                "total_goals_market_excluded",
                "total_market_excluded",
                "total_goals_unavailable",
                "total_probabilities_unavailable",
            ):
                report["exclusions"][_counter] = (
                    report["exclusions"].get(_counter, 0) + 1
                )
            _reason = result.get("total_goals_exclusion_reason")
            if _reason == "TOTAL_GOALS_PROBABILITY_MISSING" or _reason == "TOTAL_GOALS_PROBABILITY_MISSING_SIDE":
                report["exclusions"]["total_goals_probability_missing"] += 1
            elif _reason == "TOTAL_GOALS_PROBABILITY_INVALID":
                report["exclusions"]["total_goals_probability_invalid"] += 1
            report["market_exclusions"].append(
                {
                    "fixture_id": game.get("fixture", {}).get("id"),
                    "logical_fixture_key": result.get("logical_fixture_key"),
                    "market": "total_goals",
                    "requested_line": result.get("total_goals_exclusion_detail", {}).get(
                        "requested_line"
                    )
                    if isinstance(result.get("total_goals_exclusion_detail"), dict)
                    else line,
                    "reason": _reason,
                    "detail": result.get("total_goals_exclusion_detail"),
                }
            )

        settled_statuses = ("SETTLED", "PARTIALLY_SETTLED")
        if result["status"] not in settled_statuses:
            key = {
                "INSUFFICIENT_HISTORY": "insufficient_history",
                "UNRESOLVED_IDENTITY": "unresolved_identity",
                "QUARANTINED_IDENTITY": "quarantined_identity",
                "MISSING_TARGET": "missing_target",
                "PREDICTION_UNAVAILABLE": "prediction_unavailable",
                "UNRESOLVED_KICKOFF": "unresolved_kickoff",
                "ARTIFACT_RESOLUTION_UNAVAILABLE": "artifact_resolution_unavailable",
                "ARTIFACT_ACTIVATION_UNRESOLVED": "artifact_activation_unresolved",
                "TOTAL_LINE_MISMATCH": "total_line_mismatch",
                "NO_SETTLABLE_MARKETS": "no_settleable_markets",
            }.get(result.get("reason"))
            if key:
                report["exclusions"][key] += 1
            if result.get("error"):
                report["errors"].append(
                    {"fixture_id": game.get("fixture", {}).get("id"), "error": result["error"]}
                )
            continue
        report["eligible_fixtures"] += 1
        report["model_source_counts"][result["model_source"]] = (
            report["model_source_counts"].get(result["model_source"], 0) + 1
        )
        if result.get("status") == "PARTIALLY_SETTLED":
            report["partially_settled_fixtures"] += 1
        if result.get("push"):
            report["pushes"] += 1
        for record in result["records"]:
            records.append(record)
            if record["market"] == "match_result":
                report["match_result_decisions"] += 1
            elif record["market"] == "total_goals":
                report["total_goals_decisions"] += 1

    if report["exclusions"]["artifact_resolution_unavailable"]:
        report["evidence_status"] = "INCOMPLETE"
        report["artifact_registry"] = {
            "status": "inconsistent",
            "error": report["errors"][0]["error"] if report["errors"] else None,
        }

    if report["exclusions"]["artifact_activation_unresolved"]:
        report["evidence_status"] = "INCOMPLETE"
        report["activation_history"] = {
            "status": "insufficient",
            "error": (
                "artifacts exist but their activation history does not establish "
                "the model active at the decision timestamp"
            ),
        }

    report["expected_ledger_rows"] = len(records)
    if include_records:
        report["records"] = records
    if not dry_run:
        if report["evidence_status"] != "COMPLETE":
            raise ArtifactRegistryError(
                "replay evidence is incomplete; refusing to write it to the ledger"
            )
        prepared = []
        for record in records:
            item = dict(record)
            item["simulation_run_id"] = simulation_run_id
            item["evaluator_version"] = REPLAY_VERSION
            prepared.append(item)
        report["ledger"] = historical_simulation_ledger.persist_records(prepared)
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--league", type=int, required=True)
    parser.add_argument("--season", type=int, action="append", dest="seasons", required=True)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--total-line", type=float, default=None)
    parser.add_argument("--minimum-matches", type=int, default=None)
    parser.add_argument(
        "--write",
        action="store_true",
        help="persist to the historical simulation ledger (default: dry run)",
    )
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    if args.write and not args.run_id:
        parser.error("--write requires --run-id")
    report = replay(
        args.league,
        args.seasons,
        simulation_run_id=args.run_id,
        total_line=args.total_line,
        minimum_matches=args.minimum_matches,
        dry_run=not args.write,
    )
    text = json.dumps(report, indent=2, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    print(text)
    return 0


__all__ = [
    "ArtifactRegistryError",
    "IMPLEMENTATION",
    "MODEL_FAMILY",
    "REPLAY_VERSION",
    "logical_fixture_key",
    "resolve_as_of_artifact",
    "replay",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
