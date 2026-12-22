"""Genuine production basketball historical simulation replay.

This module replays finished basketball fixtures through the authoritative
production engine, ``basketball_model.predict_game``. It is not the candidate
comparison: a candidate artefact is never scored here, and no candidate row is
relabelled as production.

Point-in-time rules
-------------------
* Feature history comes only from ``historical_basketball_features``, which
  keeps completed games strictly before the fixture's kickoff. A simultaneous
  game and every later game are excluded from that fixture's features.
* The minimum-history and identity checks of the existing basketball pipeline
  are preserved.
* The model artefact is resolved as of the decision timestamp. An artefact is
  used only when it genuinely existed then: its ``created_at`` and its
  ``training_cutoff`` must both be readable and at or before the decision
  instant, it must be a verified basketball artefact, it must have been
  promoted (``active`` or ``retired``), and a recorded activation interval must
  prove it was active at the decision instant. A candidate artefact is refused,
  and a retired row is used only inside the interval when it was really active.
* A readable timestamp later than the decision is proof of absence and may
  exclude an artefact. A missing or unreadable timestamp is *not*: it cannot
  establish that the artefact was absent from production, so such a row blocks
  resolution unless its activation history proves it was not the model then.
  Both current writers (``model_training.save_artifact`` and the reviewed
  migrations) store both timestamps NOT NULL, so this branch only reacts to a
  legacy or damaged row, and it still refuses to guess.
* The built-in production model is used only when the registry is genuinely
  empty, and the provenance records that fallback explicitly. When artefacts
  exist but activation history is missing, ambiguous, unreadable or does not
  identify the model active at the decision instant, the fixture is reported
  INCOMPLETE, is excluded with a specific reason, and never enters the ledger.
  A registry or activation-history read failure is also incomplete evidence and
  is never called a built-in fallback.
* A single artefact is not enough: no artefact is selected while another
  artefact that could plausibly have been deployed at the decision instant has
  unestablished activation history. Only artefacts that are conclusively ruled
  out (candidate-only, created later, failed integrity) may compete without
  evidence.

Settlement
----------
* Moneyline settles on the final winner.
* Total points settle on the final combined score, including overtime.
* A total exactly equal to the configured line is a PUSH and produces no
  win/loss row.
* Missing, invalid or level final scores are excluded, never invented.

Dry run is the default. Nothing is written to the ledger unless the caller
passes ``dry_run=False`` and a ``simulation_run_id``.
"""

from __future__ import annotations

import argparse
import json
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import basketball_model
import config
import fixture_identity
import historical_basketball_features
import historical_match_policy
import historical_simulation_ledger
import model_activation
import model_training
import storage
import time_utils

SPORT = "basketball"
MODEL_FAMILY = "production"
IMPLEMENTATION = "basketball_production_replay"
REPLAY_VERSION = "basketball-production-replay-v5"

_PROMOTED_STATUSES = ("active", "retired")


def _parse(value: Any):
    try:
        return time_utils.parse_utc_datetime(value)
    except Exception:
        return None


def _team_id(game: Dict[str, Any], side: str) -> Optional[int]:
    teams = game.get("teams")
    if not isinstance(teams, dict):
        return None
    team = teams.get(side)
    if not isinstance(team, dict):
        return None
    value = team.get("id")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _kickoff(game: Dict[str, Any]) -> str:
    return fixture_identity.normalize_kickoff(game.get("date"))


def logical_fixture_key(game: Dict[str, Any], competition: Any) -> Optional[str]:
    """Orientation-free identity scoped by sport and competition.

    Both provider team ids and the kickoff instant are required. A fixture
    without them stays unresolved and is never given a synthetic identity.
    """
    home = _team_id(game, "home")
    away = _team_id(game, "away")
    kickoff = _kickoff(game)
    if home is None or away is None or home == away or not kickoff:
        return None
    if competition is None or str(competition) == "":
        return None
    low, high = sorted((home, away))
    return f"{SPORT}|{competition}|{kickoff}|{low}|{high}"


class ArtifactRegistryError(RuntimeError):
    """Raised when the artefact registry cannot support replay evidence."""


def _validated_rows(rows: Any, what: str) -> List[Dict[str, Any]]:
    """A registry read is either a usable list of rows or a hard failure."""
    if not isinstance(rows, (list, tuple)):
        raise ArtifactRegistryError(f"{what} returned an invalid response")
    items = list(rows)
    for item in items:
        if not isinstance(item, dict):
            raise ArtifactRegistryError(f"{what} returned a malformed row")
    return items


# Rejections that say the point-in-time eligibility of a promoted artefact is
# simply unknown. They are never proof that the artefact was absent.
_UNESTABLISHED_TIMELINE_REASONS = (
    "missing_created_at",
    "malformed_created_at",
    "missing_training_cutoff",
    "malformed_training_cutoff",
)


def _timeline_evidence(
    artifact: Dict[str, Any], decision: Any
) -> Tuple[str, bool]:
    """Whether the artefact provably existed and was trained by the decision.

    Returns ``("ok", False)`` when both instants are readable and at or before
    the decision, a reason with ``True`` when a readable instant proves the
    artefact cannot have been in production then, and a reason with ``False``
    when an instant is missing or unreadable. The last case is *not* evidence of
    absence: the row might have been promoted before, so it is reported
    separately and never used to exclude an artefact on its own.
    """
    created_raw = artifact.get("created_at")
    trained_raw = artifact.get("training_cutoff")
    created = _parse(created_raw)
    if created is None:
        present = created_raw is not None and str(created_raw).strip() != ""
        return ("malformed_created_at" if present else "missing_created_at"), False
    if not created <= decision:
        return "future_created_at", True
    trained = _parse(trained_raw)
    if trained is None:
        present = trained_raw is not None and str(trained_raw).strip() != ""
        return (
            "malformed_training_cutoff" if present else "missing_training_cutoff"
        ), False
    if not trained <= decision:
        return "future_training_cutoff", True
    return "ok", False


def _activation_evidence(
    artifact: Dict[str, Any],
    activations: Sequence[Dict[str, Any]],
    decision: Any,
    sport: str = SPORT,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], bool]:
    """The recorded activation history for one artefact.

    Returns ``(interval, None, True)`` when exactly one interval covers the
    decision. Otherwise returns ``(None, reason, conclusive)`` where
    ``conclusive`` says whether the history *proves* the artefact was not
    deployed at the decision instant. A missing, malformed, ambiguous or
    incomplete history is not conclusive, so it can never be ruled out. Nothing
    is inferred from the current status or from the creation time.
    """
    version = str(artifact.get("version") or "")
    artifact_sport = str(artifact.get("sport") or "").lower()
    target_sport = str(sport).lower()
    rows = [
        item
        for item in activations
        if str(item.get("version") or "") == version
        and str(item.get("sport") or "").lower() == artifact_sport
        and artifact_sport == target_sport
    ]
    if not rows:
        return None, "missing_activation_history", False
    parsed: List[Tuple[Any, Any, Dict[str, Any]]] = []
    malformed = False
    for item in rows:
        start = _parse(item.get("activated_at"))
        if start is None:
            malformed = True
            continue
        raw_end = item.get("deactivated_at")
        end = _parse(raw_end) if raw_end else None
        if raw_end and end is None:
            malformed = True
            continue
        parsed.append((start, end, item))
    if malformed:
        # An unreadable interval might have covered the decision.
        return None, "malformed_activation_history", False
    covering = [
        (start, end, item)
        for start, end, item in parsed
        if start <= decision and (end is None or decision < end)
    ]
    if len(covering) > 1:
        return None, "ambiguous_activation_history", False
    if covering:
        return covering[0][2], None, True
    if str(artifact.get("status") or "").lower() == "active" and not any(
        end is None for _, end, _ in parsed
    ):
        # A currently active artefact must have an open interval. If it does
        # not, the gap since its last close is unrecorded, so its status alone
        # cannot prove it was not deployed then.
        return None, "insufficient_activation_history", False
    return None, "not_active_at_decision", True


def resolve_as_of_artifact(
    decision_timestamp: Any,
    *,
    sport: str = SPORT,
    artifacts: Optional[Sequence[Dict[str, Any]]] = None,
    activations: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Resolve the model artefact that was genuinely active at ``decision``.

    An artefact is eligible only when every existing check passes *and* a
    recorded activation interval proves it was active at the decision instant.
    A registry or activation-history read failure is reported as such; it is
    never turned into an empty registry or a normal built-in fallback.
    """
    decision = _parse(decision_timestamp)
    result: Dict[str, Any] = {
        "decision_timestamp": decision_timestamp,
        "artifact": None,
        "model_source": "unresolved",
        "resolution_status": "unresolved",
        "artifact_version": None,
        "artifact_status": None,
        "artifact_created_at": None,
        "artifact_training_cutoff": None,
        "artifact_feature_version": None,
        "artifact_dataset_fingerprint": None,
        "activation_interval": None,
        "resolution_reason": None,
        "rejections": {},
        "unresolved_artifact_versions": [],
        "registry_error": None,
        "activation_error": None,
    }
    if decision is None:
        result["rejections"]["invalid_decision_timestamp"] = 1
        return result

    def unavailable(error: Optional[str]) -> Dict[str, Any]:
        result["model_source"] = "registry_unavailable"
        result["resolution_status"] = "registry_unavailable"
        result["registry_error"] = error
        return result

    target_sport = str(sport).lower()
    if artifacts is None:
        try:
            artifacts = _validated_rows(
                model_training.list_artifacts(target_sport), "artifact registry"
            )
        except Exception as exc:  # never disguised as an empty registry
            return unavailable(f"{type(exc).__name__}: {str(exc)[:200]}")
    else:
        try:
            artifacts = _validated_rows(artifacts, "artifact registry")
        except ArtifactRegistryError as exc:
            return unavailable(str(exc))

    if activations is None:
        try:
            activations = _validated_rows(
                model_activation.list_activations(sport=target_sport),
                "activation history",
            )
        except Exception as exc:
            result["activation_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            return unavailable(result["activation_error"])
    else:
        try:
            activations = _validated_rows(activations, "activation history")
        except ArtifactRegistryError as exc:
            result["activation_error"] = str(exc)
            return unavailable(str(exc))

    eligible: List[Tuple[Any, Dict[str, Any], Dict[str, Any]]] = []
    unresolved: List[str] = []
    rejections: Dict[str, int] = {}
    for artifact in artifacts:
        version = artifact.get("version")
        if not isinstance(version, str) or not version.strip():
            rejections["malformed_artifact"] = rejections.get("malformed_artifact", 0) + 1
            continue
        target_sport = str(sport).lower()
        if str(artifact.get("sport") or "").lower() != target_sport:
            rejections["sport_mismatch"] = rejections.get("sport_mismatch", 0) + 1
            continue
        if str(artifact.get("status") or "").lower() not in _PROMOTED_STATUSES:
            rejections["not_promoted"] = rejections.get("not_promoted", 0) + 1
            continue
        verification = artifact.get("verification") or model_training.artifact_verification(
            artifact
        )
        if not verification.get("verified"):
            rejections["unverified_integrity"] = (
                rejections.get("unverified_integrity", 0) + 1
            )
            continue
        # Timing and activation are evaluated together: a readable future
        # timestamp excludes an artefact, but a missing one must not, and a
        # recorded interval is what says whether it was deployed at all.
        timeline_reason, timeline_excluded = _timeline_evidence(artifact, decision)
        interval, reason, conclusive = _activation_evidence(
            artifact, activations, decision, sport=target_sport
        )
        if timeline_excluded:
            rejections[timeline_reason] = rejections.get(timeline_reason, 0) + 1
            continue
        if interval is None:
            rejections[reason] = rejections.get(reason, 0) + 1
            if not conclusive:
                # This artefact could have been deployed at the decision, but
                # its history cannot establish or exclude it. No other artefact
                # can then be called the unique production model.
                unresolved.append(str(version))
            continue
        if timeline_reason != "ok":
            # The history proves it was in production then, but the registry
            # cannot prove when it was created or trained. Its point-in-time
            # eligibility is unestablished, so it is not usable and it also
            # blocks any other artefact from being called the unique model.
            rejections[timeline_reason] = rejections.get(timeline_reason, 0) + 1
            unresolved.append(str(version))
            continue
        created = _parse(artifact.get("created_at"))
        eligible.append((created, artifact, interval))

    result["rejections"] = rejections
    if unresolved:
        result["model_source"] = "unresolved"
        result["resolution_status"] = "activation_unresolved"
        result["resolution_reason"] = "ACTIVATION_HISTORY_UNESTABLISHED"
        result["unresolved_artifact_versions"] = sorted(unresolved)
        return result
    if not eligible:
        if not artifacts:
            # A genuinely empty registry is the only case where the documented
            # built-in fallback applies.
            result["model_source"] = "builtin_fallback"
            result["resolution_status"] = "fallback"
            return result
        # Artefacts exist, so the built-in model cannot stand in for them: the
        # model in production at the decision instant is unknown, not built-in.
        # The fixture stays unresolved with a specific reason and cannot become
        # production evidence.
        activation_reasons = (
            "missing_activation_history",
            "malformed_activation_history",
            "ambiguous_activation_history",
            "insufficient_activation_history",
            "not_active_at_decision",
        ) + _UNESTABLISHED_TIMELINE_REASONS
        result["model_source"] = "unresolved"
        result["resolution_status"] = "activation_unresolved"
        result["resolution_reason"] = (
            "ACTIVATION_HISTORY_UNESTABLISHED"
            if any(rejections.get(reason) for reason in activation_reasons)
            else "NO_ELIGIBLE_ARTIFACT"
        )
        return result

    versions = {str(item[1].get("version")) for item in eligible}
    if len(versions) > 1:
        # Two artefacts claim the same instant: the activation history is not a
        # trustworthy basis for evidence, so nothing is selected.
        rejections["multiple_active_artifacts"] = len(eligible)
        result["rejections"] = rejections
        result["model_source"] = "unresolved"
        result["resolution_status"] = "inconsistent"
        return result

    eligible.sort(key=lambda item: (item[0], str(item[1].get("version") or "")))
    chosen_created, chosen, interval = eligible[-1]
    result.update(
        {
            "artifact": chosen,
            "model_source": "trained_artifact",
            "resolution_status": "resolved",
            "artifact_version": chosen.get("version"),
            "artifact_status": chosen.get("status"),
            "artifact_created_at": chosen.get("created_at"),
            "artifact_training_cutoff": chosen.get("training_cutoff"),
            "artifact_feature_version": chosen.get("feature_version"),
            "artifact_dataset_fingerprint": chosen.get("dataset_fingerprint"),
            "activation_interval": {
                "activated_at": interval.get("activated_at"),
                "deactivated_at": interval.get("deactivated_at"),
            },
        }
    )
    return result


def _final_points(game: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    return historical_match_policy.get_basketball_match_points(game)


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
    game: Dict[str, Any],
    games: Sequence[Dict[str, Any]],
    *,
    competition: str,
    season: Any,
    minimum_matches: int,
    total_line: float,
    simulation_run_id: Optional[str],
    registry: Optional[Sequence[Dict[str, Any]]],
    activations: Optional[Sequence[Dict[str, Any]]],
) -> Dict[str, Any]:
    """Score one fixture. Returns a result dict with ``status`` and records."""
    outcome: Dict[str, Any] = {
        "status": "EXCLUDED",
        "reason": None,
        "records": [],
        "model_source": None,
        "resolution_status": None,
        "rejections": {},
    }
    kickoff = _kickoff(game)
    if not kickoff:
        outcome["reason"] = "UNRESOLVED_KICKOFF"
        return outcome
    fixture_key = logical_fixture_key(game, competition)
    home_id = _team_id(game, "home")
    away_id = _team_id(game, "away")
    # Resolve a canonical identity when a verified mapping exists; otherwise
    # fall back to a provider-namespaced key so a live fixture with usable
    # team ids is not misclassified as unresolved. Provider ids are never
    # treated as interchangeable across providers.
    provider = (game.get("provider_provenance") or {}).get("provider") or "espn_nba"
    teams = game.get("teams") or {}
    home_name = (teams.get("home") or {}).get("name")
    away_name = (teams.get("away") or {}).get("name")
    league_id = (game.get("league") or {}).get("id")
    home_canonical = None
    away_canonical = None
    try:
        import team_identity

        home_canonical = team_identity.resolve_canonical_team_id(
            home_name, provider, home_id, league_id=league_id, sport="basketball"
        )
        away_canonical = team_identity.resolve_canonical_team_id(
            away_name, provider, away_id, league_id=league_id, sport="basketball"
        )
    except Exception:
        home_canonical = None
        away_canonical = None
    if home_canonical is None and home_id is not None:
        home_canonical = f"{provider}:{home_id}"
    if away_canonical is None and away_id is not None:
        away_canonical = f"{provider}:{away_id}"
    identity_row = {
        "home_team_id": home_id,
        "away_team_id": away_id,
        "canonical_home_id": home_canonical,
        "canonical_away_id": away_canonical,
        "identity_status": game.get("identity_status"),
    }
    eligibility = fixture_identity.model_eligibility(identity_row, SPORT)
    if eligibility == "QUARANTINED":
        outcome["reason"] = "QUARANTINED_IDENTITY"
        return outcome
    if eligibility != "ELIGIBLE" or fixture_key is None:
        outcome["reason"] = "UNRESOLVED_IDENTITY"
        return outcome

    home_id = _team_id(game, "home")
    away_id = _team_id(game, "away")
    if not historical_basketball_features.game_has_minimum_history(
        list(games), home_id, away_id, kickoff, minimum_matches=minimum_matches
    ):
        outcome["reason"] = "INSUFFICIENT_HISTORY"
        return outcome

    home_stats = historical_basketball_features.reconstruct_basketball_team_stats(
        list(games), home_id, kickoff
    )
    away_stats = historical_basketball_features.reconstruct_basketball_team_stats(
        list(games), away_id, kickoff
    )
    if home_stats is None or away_stats is None:
        outcome["reason"] = "INSUFFICIENT_HISTORY"
        return outcome

    points = _final_points(game)
    if points is None or points[0] == points[1]:
        outcome["reason"] = "MISSING_TARGET"
        return outcome

    resolution = resolve_as_of_artifact(
        kickoff, artifacts=registry, activations=activations
    )
    outcome["rejections"] = resolution.get("rejections") or {}
    outcome["resolution_status"] = resolution.get("resolution_status")
    if resolution.get("resolution_status") not in ("resolved", "fallback"):
        if resolution.get("resolution_status") == "activation_unresolved":
            # Artefacts exist but their activation history cannot establish which
            # model was in production. The fixture is incomplete evidence and
            # must never be replaced by the built-in model.
            outcome["reason"] = "ARTIFACT_ACTIVATION_UNRESOLVED"
            outcome["error"] = "activation evidence unresolved: " + str(
                resolution.get("resolution_reason")
            )
            return outcome
        # The registry or the activation history could not establish a basis for
        # evidence. This fixture produces no record and is never called a
        # legitimate built-in fallback.
        outcome["reason"] = "ARTIFACT_RESOLUTION_UNAVAILABLE"
        outcome["error"] = resolution.get("registry_error") or (
            resolution.get("activation_error")
        )
        return outcome

    try:
        prediction = basketball_model.predict_game(
            game,
            home_stats_override=home_stats,
            away_stats_override=away_stats,
            calibrator=None,
            data_cutoff_timestamp=kickoff,
            prediction_timestamp=kickoff,
            model_artifact=resolution["artifact"],
            total_line=total_line,
        )
    except Exception as exc:
        outcome["reason"] = "PREDICTION_UNAVAILABLE"
        outcome["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        return outcome

    if prediction.get("insufficient_data"):
        outcome["reason"] = "PREDICTION_UNAVAILABLE"
        return outcome
    raw = prediction.get("raw_probabilities") or {}
    moneyline = raw.get("moneyline") or {}
    total_market = raw.get("total_points") or {}
    home_prob = moneyline.get("home_win")
    away_prob = moneyline.get("away_win")
    over_prob = total_market.get("over")
    under_prob = total_market.get("under")
    numbers = (home_prob, away_prob, over_prob, under_prob)
    if any(
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0.0 <= float(value) <= 1.0
        for value in numbers
    ):
        outcome["reason"] = "PREDICTION_UNAVAILABLE"
        return outcome

    # The line the predictor actually used must be the line this replay settles
    # against. A silent substitution of the global constant is a hard failure.
    reported_line = total_market.get("line")
    try:
        reported_line_value = float(reported_line)
    except (TypeError, ValueError):
        reported_line_value = None
    if reported_line_value is None or abs(reported_line_value - total_line) > 1e-9:
        outcome["reason"] = "TOTAL_LINE_MISMATCH"
        outcome["error"] = (
            f"prediction line {reported_line!r} differs from replay line {total_line!r}"
        )
        return outcome

    model_inputs = prediction.get("model_inputs") or {}
    model_source = model_inputs.get("model_source") or resolution["model_source"]
    if model_source not in ("trained_artifact", "builtin_fallback"):
        model_source = resolution["model_source"]
    model_version = prediction.get("model_version") or model_inputs.get("model_version")
    feature_version = prediction.get("feature_version") or model_inputs.get(
        "feature_version"
    )
    if model_source == "trained_artifact":
        training_cutoff = (
            model_inputs.get("training_cutoff")
            or resolution["artifact_training_cutoff"]
            or kickoff
        )
    else:
        training_cutoff = kickoff
    outcome["model_source"] = model_source

    provenance = _provenance(
        resolution=resolution,
        kickoff=kickoff,
        training_cutoff=training_cutoff,
        model_version=model_version,
        feature_version=feature_version,
        fixture_key=fixture_key,
        simulation_run_id=simulation_run_id,
        line=total_line,
    )
    provenance["model_source"] = model_source
    provenance["training_cutoff_is_feature_data_cutoff"] = (
        model_source == "builtin_fallback"
    )

    home, away = points
    home_sel = "home" if float(home_prob) >= float(away_prob) else "away"
    won = home_sel == ("home" if home > away else "away")
    outcome["records"].append(
        {
            "simulation_run_id": simulation_run_id,
            "evaluator_version": REPLAY_VERSION,
            "sport": SPORT,
            "competition": competition,
            "season": season,
            "logical_fixture_key": fixture_key,
            "kickoff_at": kickoff,
            "decision_timestamp": kickoff,
            "fold_id": None,
            "training_cutoff": training_cutoff,
            "model_version": model_version,
            "feature_version": feature_version,
            "market": "moneyline",
            "selection": home_sel,
            "line": None,
            "probabilities": {"home": float(home_prob), "away": float(away_prob)},
            "actual_outcome": {
                "won": won,
                "outcome": "home" if home > away else "away",
                "home_points": home,
                "away_points": away,
            },
            "settlement_status": "SETTLED",
            "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
            "exclusion_reason": None,
            "source_provenance": provenance,
        }
    )

    actual_total = home + away
    if actual_total == total_line:
        outcome["push"] = True
    else:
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
                "kickoff_at": kickoff,
                "decision_timestamp": kickoff,
                "fold_id": None,
                "training_cutoff": training_cutoff,
                "model_version": model_version,
                "feature_version": feature_version,
                "market": "total_points",
                "selection": total_sel,
                "line": total_line,
                "probabilities": {"over": float(over_prob), "under": float(under_prob)},
                "actual_outcome": {
                    "won": total_sel == actual_selection,
                    "total_points": actual_total,
                    "over_under": actual_selection,
                },
                "settlement_status": "SETTLED",
                "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
                "exclusion_reason": None,
                "source_provenance": provenance,
            }
        )
    outcome["status"] = "SETTLED"
    return outcome


def _load_games(
    league_id: int, seasons: Iterable[Any]
) -> List[Dict[str, Any]]:
    games: List[Dict[str, Any]] = []
    seen = set()
    for season in seasons:
        for game in storage.get_historical_basketball_games(league_id, season):
            if not isinstance(game, dict):
                continue
            game_id = game.get("id")
            if game_id is not None and game_id in seen:
                continue
            if game_id is not None:
                seen.add(game_id)
            games.append(game)
    games.sort(key=lambda game: _kickoff(game))
    return games


def replay(
    league_id: int,
    seasons: Sequence[Any],
    *,
    simulation_run_id: Optional[str] = None,
    total_line: Optional[float] = None,
    minimum_matches: Optional[int] = None,
    dry_run: bool = True,
    games: Optional[Sequence[Dict[str, Any]]] = None,
    artifacts: Optional[Sequence[Dict[str, Any]]] = None,
    activations: Optional[Sequence[Dict[str, Any]]] = None,
    include_records: bool = False,
) -> Dict[str, Any]:
    """Replay eligible basketball fixtures in chronological order.

    Dry run is the default and never touches the ledger. A write requires
    ``dry_run=False`` and a non-empty ``simulation_run_id``, and is refused when
    the artefact registry or its activation history could not be read.
    """
    seasons = list(seasons)
    line = total_line if total_line is not None else basketball_model.TOTAL_LINE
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

    all_games = list(games) if games is not None else _load_games(league_id, seasons)
    all_games = [game for game in all_games if isinstance(game, dict)]
    all_games.sort(key=lambda game: _kickoff(game))

    # A registry read that fails is not an empty registry: it is reported and
    # the replay cannot claim complete production evidence.
    registry: Optional[Sequence[Dict[str, Any]]] = None
    registry_error: Optional[str] = None
    if artifacts is None:
        try:
            registry_rows = model_training.list_artifacts(SPORT)
        except Exception as exc:
            registry_error = f"{type(exc).__name__}: {str(exc)[:200]}"
        else:
            # A registry that answers with the wrong shape is a hard error, not
            # an empty registry and not a fallback.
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
        "moneyline_decisions": 0,
        "total_points_decisions": 0,
        "pushes": 0,
        "expected_ledger_rows": 0,
        "ledger": None,
        "errors": [],
    }

    versions = {
        str(artifact.get("version")) for artifact in (registry or []) if artifact.get("version")
    }
    activated_versions = {
        str(item.get("version")) for item in (activation_rows or []) if item.get("version")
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
            1
            for game in all_games
            if historical_match_policy.is_finished_match(game, sport=SPORT)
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
        if result["status"] != "SETTLED":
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
            }.get(result.get("reason"))
            if key:
                report["exclusions"][key] += 1
            if result.get("error"):
                report["errors"].append(
                    {"fixture_id": game.get("id"), "error": result["error"]}
                )
            continue
        report["eligible_fixtures"] += 1
        report["model_source_counts"][result["model_source"]] = (
            report["model_source_counts"].get(result["model_source"], 0) + 1
        )
        if result.get("push"):
            report["pushes"] += 1
        for record in result["records"]:
            records.append(record)
            if record["market"] == "moneyline":
                report["moneyline_decisions"] += 1
            elif record["market"] == "total_points":
                report["total_points_decisions"] += 1

    if report["exclusions"]["artifact_resolution_unavailable"]:
        report["evidence_status"] = "INCOMPLETE"
        report["artifact_registry"] = {
            "status": "inconsistent",
            "error": report["errors"][0]["error"] if report["errors"] else None,
        }

    if report["exclusions"]["artifact_activation_unresolved"]:
        # The registry itself was read, but it cannot prove which artefact was
        # active. That is incomplete evidence, not a fallback and not an empty
        # registry, so a write must be refused below.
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
