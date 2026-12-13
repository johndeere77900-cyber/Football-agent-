"""Tests for the candidate-versus-production comparison and offline calibration.

These cover the pure scoring/fitting logic. The database-backed scoring run is an
operational report, not a unit test.
"""

from __future__ import annotations

import math

import calibration_candidates as cc
import candidate_comparison as comp
import fixture_identity
import historical_target_policy


def _record(kickoff: str, outcome: str, candidate: dict, incumbent: dict | None = None) -> dict:
    return {
        "kickoff": kickoff,
        "competition": "39",
        "outcome": outcome,
        "candidate": candidate,
        "incumbent": incumbent,
    }


def test_score_records_counts_abstentions_as_coverage_loss():
    records = [
        _record("2026-01-01T12:00:00+00:00", "home", {"home": 0.6, "draw": 0.2, "away": 0.2}),
        _record("2026-01-02T12:00:00+00:00", "away", {"home": 0.3, "draw": 0.2, "away": 0.5}),
        _record("2026-01-03T12:00:00+00:00", "home", None),
    ]
    scored = comp.score_records(records, "candidate")
    assert scored["evaluated"] == 3
    assert scored["samples"] == 2
    assert scored["abstentions"] == 1
    assert scored["coverage"] == 2 / 3
    assert scored["accuracy"] == 1.0
    assert scored["log_loss"] is not None and scored["log_loss"] > 0


def test_score_records_rejects_imputed_probabilities():
    # A side that never predicted anything must report None, not 0 or 1.
    scored = comp.score_records([_record("2026-01-01T12:00:00+00:00", "home", None)], "candidate")
    assert scored["samples"] == 0
    assert scored["accuracy"] is None
    assert scored["log_loss"] is None


def test_paired_delta_improvement_is_negative_and_detected():
    records = []
    for index in range(60):
        records.append(
            _record(
                f"2026-01-{index % 28 + 1:02d}T12:00:00+00:00",
                "home",
                {"home": 0.85, "draw": 0.10, "away": 0.05},
                {"home": 0.45, "draw": 0.30, "away": 0.25},
            )
        )
    paired = comp.paired_delta(records, resamples=300)
    assert paired["pairs"] == 60
    assert paired["mean_log_loss_delta"] < 0
    assert paired["significant_improvement"] is True
    assert paired["candidate_better_fixtures"] == 60


def test_paired_delta_requires_both_sides():
    records = [
        _record("2026-01-01T12:00:00+00:00", "home", {"home": 0.6, "draw": 0.2, "away": 0.2}, None),
    ]
    paired = comp.paired_delta(records)
    assert paired["pairs"] == 0
    assert paired["status"] == "no_paired_fixtures"


def test_summarise_uses_identical_fixture_set():
    records = [
        _record("2026-01-01T12:00:00+00:00", "home", {"home": 0.6, "draw": 0.2, "away": 0.2}, {"home": 0.5, "draw": 0.3, "away": 0.2}),
        _record("2026-01-02T12:00:00+00:00", "away", {"home": 0.4, "draw": 0.2, "away": 0.4}, None),
    ]
    summary = comp.summarise(records)
    assert summary["fixtures"] == 2
    assert summary["candidate"]["samples"] == 2
    assert summary["incumbent"]["samples"] == 1
    assert summary["paired"]["pairs"] == 1


def test_split_records_is_chronological_and_disjoint():
    records = [
        _record(f"2026-01-{day:02d}T12:00:00+00:00", "home", {"home": 0.5, "draw": 0.25, "away": 0.25})
        for day in range(1, 29)
    ]
    shuffled = list(reversed(records))
    split = cc.split_records(shuffled)
    assert len(split["fit"]) == 14
    assert len(split["selection"]) == 7
    assert len(split["test"]) == 7
    assert split["fit"][-1]["kickoff"] < split["selection"][0]["kickoff"]
    assert split["selection"][-1]["kickoff"] < split["test"][0]["kickoff"]


def test_fit_candidates_refuses_small_samples():
    records = [
        _record(f"2026-01-{day % 28 + 1:02d}T12:00:{day % 60:02d}+00:00", "home", {"home": 0.6, "draw": 0.2, "away": 0.2})
        for day in range(30)
    ]
    report = cc.fit_candidates("football", records, model_version="test-model", persist=False)
    assert report["status"] == "insufficient_samples"
    assert report["persisted"] is None


def _overconfident_records(count: int = 600) -> list[dict]:
    """Model always claims 0.7 on a side that actually wins a third of the time."""
    outcomes = ["home", "draw", "away"]
    records = []
    for index in range(count):
        records.append(
            _record(
                f"2026-01-01T12:00:{index % 60:02d}+00:00.{index:05d}",
                outcomes[index % 3],
                {"home": 0.7, "draw": 0.2, "away": 0.1},
            )
        )
    return records


def test_fit_candidates_fits_and_reports_before_after():
    records = _overconfident_records()
    report = cc.fit_candidates("football", records, model_version="test-model", persist=False)
    assert report["status"] == "fitted"
    assert report["chosen_method"] in ("platt", "isotonic")
    assert report["test_baseline"]["log_loss"] > report["test"]["log_loss"]
    assert report["improvement"]["log_loss_delta"] > 0
    assert report["test"]["expected_calibration_error"] < report["test_baseline"]["expected_calibration_error"]
    params = report["parameters"]
    assert params["kind"] == report["chosen_method"]
    assert set(params["labels"]) == {"home", "draw", "away"}
    assert report["persisted"] is None


def test_apply_records_normalises_distributions():
    records = _overconfident_records()
    split = cc.split_records(records)
    fitted = cc._fit_blocks(split["fit"])
    method = {"kind": "platt", **fitted}
    calibrated = cc.apply_records(split["test"], method)
    for record in calibrated:
        probabilities = record["calibrated"]
        assert probabilities is not None
        assert abs(sum(probabilities.values()) - 1.0) < 1e-9
        assert all(0.0 <= value <= 1.0 for value in probabilities.values())


def test_apply_records_abstains_when_candidate_abstained():
    records = [_record("2026-01-01T12:00:00+00:00", "home", None)]
    fitted = cc._fit_blocks(_overconfident_records())
    calibrated = cc.apply_records(records, {"kind": "platt", **fitted})
    assert calibrated[0]["calibrated"] is None


def test_temperature_scaling_is_fitted_and_normalised():
    records = _overconfident_records()
    split = cc.split_records(records)
    temperature = cc._fit_temperature(split["fit"])
    assert temperature is not None and temperature > 0
    method = {
        "kind": "temperature",
        "labels": ["home", "draw", "away"],
        "temperature": temperature,
    }
    for record in cc.apply_records(split["test"], method):
        probabilities = record["calibrated"]
        assert probabilities is not None
        assert abs(sum(probabilities.values()) - 1.0) < 1e-9
    serialised = cc._serialise_method(method)
    assert serialised["parameters"] == {"temperature": temperature}


def test_basketball_labels_are_binary():
    records = []
    outcomes = ["home", "away"]
    for index in range(40):
        records.append(
            _record(
                f"2026-02-01T12:00:{index:02d}+00:00",
                outcomes[index % 2],
                {"home": 0.55, "away": 0.45},
            )
        )
    assert cc.labels_for("basketball") == ("home", "away")
    scored = comp.score_records(records, "candidate")
    assert scored["samples"] == 40
    # Binary Brier is the two-label sum, never a 3-outcome figure.
    assert 0.0 <= scored["brier"] <= 2.0


def _artifact_with_competitions(competitions: dict) -> dict:
    return {
        "version": "football-test",
        "params": {
            "kind": "football_poisson_strengths",
            "training_target": "regulation",
            "target_policy_version": historical_target_policy.TARGET_POLICY_VERSION,
            "model_eligibility_policy_version": (
                fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
            ),
            "league_home_goals": 1.5,
            "league_away_goals": 1.2,
            "attack": {"alpha": 1.1, "bravo": 0.9},
            "defence": {"alpha": 0.95, "bravo": 1.05},
            "team_matches": {"alpha": 30, "bravo": 30},
            "competitions": competitions,
        },
    }


def test_football_features_refuses_ineligible_competition():
    import active_model

    artifact = _artifact_with_competitions(
        {
            "39": {"rows": 5000, "teams": 40, "median_matches_per_team": 30, "eligible": True},
            "3": {"rows": 2088, "teams": 463, "median_matches_per_team": 5, "eligible": False},
        }
    )
    assert active_model.football_features(artifact, ["alpha"], ["bravo"], league_id=39) is not None
    assert active_model.football_features(artifact, ["alpha"], ["bravo"], league_id=3) is None
    # No league information means no basis to refuse a covered pairing.
    assert active_model.football_features(artifact, ["alpha"], ["bravo"]) is not None


def test_competition_coverage_marks_thin_competitions_ineligible():
    import model_training as mt

    rows = []
    for index in range(400):
        rows.append(
            {
                "league_id": 3,
                "home": f"home-{index % 200}",
                "away": f"away-{index % 200}",
                "kickoff": f"2026-01-{index % 28 + 1:02d}T12:00:00+00:00",
                "home_score": 1,
                "away_score": 1,
            }
        )
    coverage = mt.competition_coverage(rows)
    assert coverage["3"]["teams"] == 400
    assert coverage["3"]["median_matches_per_team"] < 8
    assert coverage["3"]["eligible"] is False
