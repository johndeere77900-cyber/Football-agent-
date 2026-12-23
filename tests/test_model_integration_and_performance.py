"""Production model integration and settled-prediction performance reporting."""

import pytest

import active_model
import model_training as mt
import prediction_engine
import prediction_performance
import storage


def _row(**overrides):
    row = {
        "fixture_id": 1,
        "source": "espn_soccer",
        "league_id": 39,
        "season": 2026,
        "kickoff_at": "2025-01-01T15:00:00+00:00",
        "status_short": "FT",
        "home_team": "Arsenal",
        "away_team": "Chelsea",
        "home_goals": 2,
        "away_goals": 1,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("status", ["", "   ", "SCHEDULED", "PST", "ABD", "SUSP", None])
def test_completed_result_requires_a_terminal_status(status):
    dataset = mt.build_dataset("football", [_row(status_short=status)], "2026-01-01")
    assert dataset["row_count"] == 0
    assert dataset["rejected"]["incomplete"] == 1


@pytest.mark.parametrize("status", ["FT", "AET", "PEN"])
def test_football_terminal_statuses_are_accepted(status):
    dataset = mt.build_dataset("football", [_row(status_short=status)], "2026-01-01")
    assert dataset["row_count"] == 1


def test_basketball_requires_its_own_terminal_statuses():
    base = {
        "game_id": 1,
        "source": "espn_nba",
        "league_id": 12,
        "season": 2026,
        "game_date": "2025-01-01",
                    "home_team": "Celtics",
            "away_team": "Lakers",
            "canonical_home_id": "celtics",
            "canonical_away_id": "lakers",
            "home_points": 110,
        "away_points": 104,
        "season_type": "regular_season",
    }
    assert mt.build_dataset("basketball", [dict(base, status_short="AOT")], "2026-01-01")["row_count"] == 1
    assert mt.build_dataset("basketball", [dict(base, status_short="PEN")], "2026-01-01")["row_count"] == 0
    assert mt.build_dataset("basketball", [dict(base, status_short=None)], "2026-01-01")["row_count"] == 0


def test_missing_source_provenance_is_not_a_training_example():
    dataset = mt.build_dataset("football", [_row(source=None)], "2026-01-01")
    assert dataset["row_count"] == 0
    assert dataset["rejected"]["no_provenance"] == 1


def _artifact():
    return {
        "version": "football-2025-01-01-abc123",
        "sport": "football",
        "status": "active",
        "training_cutoff": "2025-01-01T00:00:00+00:00",
        "dataset_fingerprint": "abc123",
        "feature_version": "v3.0.0",
        "params": {
            "kind": "football_poisson_strengths",
            # A live artifact must prove its regulation target and policy
            # provenance; a legacy row without it is refused (see P2 tests).
            "training_target": "regulation",
            "target_policy_version": mt.historical_target_policy.TARGET_POLICY_VERSION,
            "model_eligibility_policy_version": (
                mt.fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
            ),
            "league_home_goals": 1.6,
            "league_away_goals": 1.1,
            "attack": {"arsenal": 1.4, "chelsea": 0.9},
            "defence": {"arsenal": 0.8, "chelsea": 1.2},
            "team_matches": {"arsenal": 30, "chelsea": 28},
        },
    }


def test_football_artifact_conversion_and_unseen_team_refusal():
    features = active_model.football_features(_artifact(), ["arsenal"], ["chelsea"])
    assert features is not None
    assert features["model_version"] == "football-2025-01-01-abc123"
    assert features["sample_count"] == 28
    assert features["home_league_avg_goals"] == 1.6
    assert features["away_league_avg_goals"] == 1.1
    # An unseen club is refused rather than given a default strength.
    assert active_model.football_features(_artifact(), ["arsenal"], ["united"]) is None


def _basketball_artifact(team_matches):
    return {
        "version": "basketball-2025-01-01-abc123",
        "sport": "basketball",
        "status": "active",
        "training_cutoff": "2025-01-01T00:00:00+00:00",
        "dataset_fingerprint": "abc123",
        "params": {
            "kind": "basketball_offence_defence",
            "training_target": "final",
            "model_eligibility_policy_version": mt.fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION,
            "offence": {"celtics": 1.1, "lakers": 0.9},
            "defence": {"celtics": 0.95, "lakers": 1.05},
            "league_average_points": 110.0,
            "home_edge": 2.0,
            "margin_std_dev": 12.0,
            "team_matches": team_matches,
        },
    }


def test_trained_artifacts_require_minimum_team_evidence():
    import config

    minimum = int(config.MIN_HISTORICAL_SAMPLE)
    assert minimum >= 5

    thin_football = _artifact()
    thin_football["params"]["team_matches"] = {"arsenal": minimum - 1, "chelsea": 30}
    assert active_model.football_features(thin_football, ["arsenal"], ["chelsea"]) is None

    enough_football = _artifact()
    enough_football["params"]["team_matches"] = {"arsenal": minimum, "chelsea": 30}
    assert active_model.football_features(enough_football, ["arsenal"], ["chelsea"]) is not None

    # Basketball uses the same threshold, so a one-game estimate is refused.
    assert (
        active_model.basketball_points(
            _basketball_artifact({"celtics": minimum - 1, "lakers": 50}),
            ["celtics"],
            ["lakers"],
        )
        is None
    )
    assert (
        active_model.basketball_points(
            _basketball_artifact({"celtics": minimum, "lakers": 50}), ["celtics"], ["lakers"]
        )
        is not None
    )


def test_prediction_engine_uses_per_side_base_rates():
    features = {
        "home_attack": 1.2,
        "home_defence": 0.9,
        "away_attack": 1.0,
        "away_defence": 1.1,
        "league_avg_goals": 1.35,
        "home_league_avg_goals": 1.8,
        "away_league_avg_goals": 0.8,
        "sample_count": 20,
        "feature_coverage": 1.0,
    }
    prediction = prediction_engine.predict_from_features(
        features,
        prediction_timestamp="2025-01-01T12:00:00+00:00",
        data_cutoff_timestamp="2025-01-01T12:00:00+00:00",
    )
    xg = prediction["expected_goals"]
    assert xg["home"] > xg["away"]
    assert abs(sum(prediction["markets"]["match_result"].values()) - 1.0) < 1e-6


def _seed_settled_prediction(fixture_id, context, prob, won, snapshot_offset=0):
    snapshot_id = storage.save_prediction_snapshot(
        fixture_id=fixture_id,
        prediction_timestamp="2025-01-02T12:00:00+00:00",
        kickoff_at="2025-01-02T15:00:00+00:00",
        sport="football",
        league_id=39,
        season=2025,
        prediction_context=context,
        markets={"match_result": {"home_win": prob, "draw": 0.2, "away_win": 0.2}},
        idempotency_key=f"perf-{fixture_id}-{context}-{snapshot_offset}",
    )
    import lifecycle_storage as lstore

    lstore.save_grading(
        {
            "snapshot_id": snapshot_id,
            "lifecycle_id": f"football:espn_soccer:{fixture_id}",
            "sport": "football",
            "market": "match_result",
            "predicted_output": {"selection": "home_win", "probability": prob},
            "actual_outcome": {"won": won},
            "settlement_status": "WON" if won else "LOST",
            "settlement_rules_version": "v1",
            "result_provenance": {"provider": "espn_soccer"},
            "grading_key": f"{snapshot_id}:match_result:v1",
        }
    )
    return snapshot_id


def test_settled_report_dedupes_fixtures_and_separates_contexts():
    _seed_settled_prediction(5001, "PRE_MATCH", 0.7, True, snapshot_offset=0)
    # A second polling snapshot for the same fixture/context must not inflate it.
    _seed_settled_prediction(5001, "PRE_MATCH", 0.6, False, snapshot_offset=1)
    _seed_settled_prediction(5001, "LIVE", 0.8, True, snapshot_offset=2)
    _seed_settled_prediction(5002, "PRE_MATCH", 0.5, False, snapshot_offset=3)

    report = prediction_performance.settled_prediction_report(min_samples=500)
    football = report["by_sport"]["football"]
    assert football["primary_market"] == "match_result"
    # One settled prediction per fixture and context: 5001 PRE_MATCH is counted once.
    assert football["settled_predictions"] == 3
    assert football["by_context"]["PRE_MATCH"]["samples"] == 2
    assert football["by_context"]["LIVE"]["samples"] == 1
    assert football["by_context"]["PRE_MATCH"]["status"] == "insufficient_sample"
    assert football["by_context"]["PRE_MATCH"]["target_met"] is False
    assert 0.0 <= football["by_context"]["PRE_MATCH"]["log_loss"]
    assert football["by_context"]["PRE_MATCH"]["calibration"]


def test_pending_settlements_are_never_scored():
    import lifecycle_storage as lstore

    snapshot_id = storage.save_prediction_snapshot(
        fixture_id=6001,
        prediction_timestamp="2025-01-02T12:00:00+00:00",
        kickoff_at="2025-01-02T15:00:00+00:00",
        sport="football",
        league_id=39,
        season=2025,
        prediction_context="PRE_MATCH",
        markets={"match_result": {"home_win": 0.6, "draw": 0.2, "away_win": 0.2}},
        idempotency_key="perf-pending-6001",
    )
    lstore.save_grading(
        {
            "snapshot_id": snapshot_id,
            "lifecycle_id": "football:espn_soccer:6001",
            "sport": "football",
            "market": "match_result",
            "predicted_output": {"selection": "home_win", "probability": 0.6},
            "actual_outcome": {"won": None},
            "settlement_status": "PENDING",
            "settlement_rules_version": "v1",
            "result_provenance": {"provider": "espn_soccer"},
            "grading_key": f"{snapshot_id}:match_result:v1",
        }
    )
    report = prediction_performance.settled_prediction_report()
    assert report["by_sport"]["football"]["settled_predictions"] == 0
