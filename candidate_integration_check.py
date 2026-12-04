"""Runtime evidence: does the real prediction path consume a trained candidate?

Read-only against production except for the artifact rows already registered by
``model_training.run_training``. Nothing is promoted: the candidate is injected
into the loader in-process (``model_training.active_artifact``) so the production
functions are exercised without changing any status column.

Writes a JSON report to stdout (or --out).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
from typing import Any, Dict, List, Optional

import active_model
import basketball_model
import calibration
import config
import historical_basketball_features
import model_training as mt
import prediction_engine
import storage


def candidate_versions() -> Dict[str, str]:
    conn, _ = mt._connect()
    found: Dict[str, str] = {}
    try:
        with contextlib.closing(conn.cursor()) as cur:
            for sport in mt.SUPPORTED_SPORTS:
                cur.execute(
                    "SELECT version FROM model_artifacts WHERE sport = %s AND status = 'candidate'"
                    " ORDER BY created_at DESC LIMIT 1",
                    (sport,),
                )
                row = cur.fetchone()
                if row:
                    found[sport] = row[0]
    finally:
        conn.close()
    return found


def _football_calibrator(params: Dict[str, Any], version: str) -> Optional[Any]:
    mapping = params.get("parameters") or {}
    classes = {}
    for label, values in mapping.items():
        if not values:
            return None
        classes[label] = calibration.PlattCalibrator(a=values["a"], b=values["b"])
    if not {"home", "draw", "away"}.issubset(classes):
        return None
    calibrator = calibration.MulticlassPlattCalibrator(
        classes["home"], classes["draw"], classes["away"]
    )
    calibrator.calibration_version = version
    return calibrator


def _basketball_calibrator(params: Dict[str, Any], version: str) -> Optional[Any]:
    values = (params.get("parameters") or {}).get("home")
    if not values:
        return None
    calibrator = calibration.PlattCalibrator(a=values["a"], b=values["b"])
    calibrator.calibration_version = version
    return calibrator


def football_evidence(version: str, calibrator_params: Optional[Dict[str, Any]], calibrator_version: Optional[str]) -> Dict[str, Any]:
    league_id = 39
    artifact = mt.get_artifact(version)
    fixtures = storage.get_historical_fixtures(39, 2025)
    fixture = fixtures[-1]
    features = active_model.football_features(
        artifact,
        [fixture.get("canonical_home_id"), fixture["teams"]["home"]["id"], fixture["teams"]["home"]["name"]],
        [fixture.get("canonical_away_id"), fixture["teams"]["away"]["id"], fixture["teams"]["away"]["name"]],
    )
    if features is None:
        return {"status": "candidate_could_not_score_fixture"}
    kickoff = fixture["fixture"]["date"]
    base = dict(
        prediction_timestamp=kickoff,
        data_cutoff_timestamp=kickoff,
        fixture_id=fixture["fixture"]["id"],
        league_id=39,
        season=2025,
    )
    raw = prediction_engine.predict_from_features(dict(features), **base)
    report: Dict[str, Any] = {
        "fixture": fixture["fixture"]["id"],
        "league_id": 39,
        "season": 2025,
        "kickoff": kickoff,
        "feature_model_version": features.get("model_version"),
        "model_source": features.get("model_source"),
        "raw_match_result": raw.get("markets", {}).get("match_result"),
        "raw_calibration_status": (raw.get("calibration_metadata") or {}).get("calibration_status"),
    }
    # The artefact abstains for a competition it declares ineligible, so the
    # caller keeps the historical feature path instead of forcing a weak model.
    report["competition_gate"] = {
        str(league_id): active_model.football_features(
            artifact,
            [fixture.get("canonical_home_id"), fixture["teams"]["home"]["id"], fixture["teams"]["home"]["name"]],
            [fixture.get("canonical_away_id"), fixture["teams"]["away"]["id"], fixture["teams"]["away"]["name"]],
            league_id=league_id,
        )
        is not None,
    }
    for spelled in (3, 5, 2, 1):
        report["competition_gate"][str(spelled)] = (
            active_model.football_features(
                artifact,
                [fixture.get("canonical_home_id"), fixture["teams"]["home"]["id"], fixture["teams"]["home"]["name"]],
                [fixture.get("canonical_away_id"), fixture["teams"]["away"]["id"], fixture["teams"]["away"]["name"]],
                league_id=spelled,
            )
            is not None
        )
    report["competition_coverage"] = (artifact or {}).get("params", {}).get("competitions")
    calibrator = _football_calibrator(calibrator_params or {}, calibrator_version or "") if calibrator_params else None
    if calibrator is not None:
        calibrated = prediction_engine.predict_from_features(dict(features), calibrator=calibrator, **base)
        metadata = calibrated.get("calibration_metadata") or {}
        report["calibrated_match_result"] = calibrated.get("markets", {}).get("match_result")
        report["calibration_metadata"] = {
            key: metadata.get(key)
            for key in (
                "calibration_version",
                "calibration_method",
                "calibration_status",
                "calibration_dataset_identity",
            )
        }
        report["calibrator_version_in_metadata"] = metadata.get("calibration_version")
        report["calibrator_version_expected"] = calibrator_version
    return report


def basketball_evidence(
    version: str, calibrator_params: Optional[Dict[str, Any]], calibrator_version: Optional[str]
) -> Dict[str, Any]:
    artifact = mt.get_artifact(version)
    original = mt.active_artifact
    mt.active_artifact = lambda sport: artifact if sport == "basketball" else None
    active_model.clear_cache()
    try:
        games = storage.get_historical_basketball_games(12, 2025)
        game = games[-1]
        stats_home = historical_basketball_features.reconstruct_basketball_team_stats(
            games, game["teams"]["home"]["id"], game["date"]
        )
        stats_away = historical_basketball_features.reconstruct_basketball_team_stats(
            games, game["teams"]["away"]["id"], game["date"]
        )
        prediction = basketball_model.predict_game(
            game,
            home_stats_override=stats_home,
            away_stats_override=stats_away,
            data_cutoff_timestamp=game["date"],
            prediction_timestamp=game["date"],
        )
        inputs = prediction.get("model_inputs") or {}
        report: Dict[str, Any] = {
            "game": game.get("id"),
            "kickoff": game.get("date"),
            "model_source": inputs.get("model_source"),
            "model_version": inputs.get("model_version"),
            "expected_points": inputs.get("expected_points"),
            "raw_moneyline": (prediction.get("raw_probabilities") or {}).get("moneyline"),
            "raw_calibration_status": (prediction.get("calibration_metadata") or {}).get("calibration_status"),
        }
        calibrator = (
            _basketball_calibrator(calibrator_params or {}, calibrator_version or "")
            if calibrator_params
            else None
        )
        if calibrator is not None:
            calibrated = basketball_model.predict_game(
                game,
                home_stats_override=stats_home,
                away_stats_override=stats_away,
                calibrator=calibrator,
                data_cutoff_timestamp=game["date"],
                prediction_timestamp=game["date"],
            )
            metadata = calibrated.get("calibration_metadata") or {}
            report["calibrated_moneyline"] = (calibrated.get("markets") or {}).get("moneyline")
            report["calibration_metadata"] = {
                key: metadata.get(key)
                for key in ("calibration_version", "calibration_method", "calibration_status")
            }
        return report
    finally:
        mt.active_artifact = original
        active_model.clear_cache()


def production_state() -> Dict[str, Any]:
    state = {
        "active_models": {
            sport: (mt.active_artifact(sport) or {}).get("version") for sport in mt.SUPPORTED_SPORTS
        },
        "active_calibrators": {
            sport: (calibration.load_active_calibrator(sport, cutoff_timestamp=mt._now()) or None)
            for sport in mt.SUPPORTED_SPORTS
        },
        "config_labels": {
            "model_version": getattr(config, "MODEL_VERSION", None),
            "calibration_version": getattr(config, "CALIBRATION_VERSION", None),
            "feature_version": getattr(config, "FEATURE_VERSION", None),
        },
    }
    state["active_calibrators"] = {
        sport: (value if value is None else getattr(value, "calibration_version", "unknown"))
        for sport, value in state["active_calibrators"].items()
    }
    return state


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calibrators", default=None, help="calibration_candidates report JSON")
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    versions = candidate_versions()
    calibrators: Dict[str, Any] = {}
    if args.calibrators and os.path.exists(args.calibrators):
        with open(args.calibrators, encoding="utf-8") as handle:
            report = json.load(handle)
        for sport, entry in (report.get("sports") or {}).items():
            if entry.get("status") == "fitted":
                calibrators[sport] = entry

    evidence: Dict[str, Any] = {"candidate_versions": versions, "production_state": production_state()}
    if "football" in versions:
        entry = calibrators.get("football") or {}
        evidence["football_engine"] = football_evidence(
            versions["football"], entry.get("parameters"), entry.get("calibration_version")
        )
    if "basketball" in versions:
        entry = calibrators.get("basketball") or {}
        evidence["basketball_engine"] = basketball_evidence(
            versions["basketball"], entry.get("parameters"), entry.get("calibration_version")
        )
    text = json.dumps(evidence, indent=2, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
