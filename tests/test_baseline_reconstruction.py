"""Focused tests for the offline v3.0.0 baseline reconstruction harness."""

from __future__ import annotations

import copy

import pytest

import backtest
import baseline_reconstruction as br
import basketball_model
import calibration
import config
import fixture_identity
import historical_basketball_features
import historical_target_policy
import model_training as mt

FOOTBALL_TEAMS = [(101, "alpha"), (102, "bravo"), (103, "charlie"), (104, "delta")]
BASKETBALL_TEAMS = [(201, "Lakers"), (202, "Celtics"), (203, "Bulls"), (204, "Heat")]

FOOTBALL_EVAL_CUTOFF = "2025-01-09T00:00:00+00:00"
FOOTBALL_WINDOW_START = "2025-01-06T00:00:00+00:00"
BASKETBALL_EVAL_CUTOFF = "2025-01-09T00:00:00+00:00"
BASKETBALL_WINDOW_START = "2025-01-06T00:00:00+00:00"


# ---------------------------------------------------------------------------
# Deterministic in-memory fixtures
# ---------------------------------------------------------------------------


def _football_canonical(slug: str, league: int = 39) -> str:
    return f"football_team_{league}_{slug}"


def _football_fixture(
    fixture_id: int,
    date: str,
    home: tuple[int, str],
    away: tuple[int, str],
    home_goals,
    away_goals,
    *,
    league: int = 39,
    season: int = 2024,
    status: str = "FT",
    canonical: bool = True,
) -> dict:
    return {
        "fixture": {
            "id": fixture_id,
            "date": date,
            "status": {"short": status},
        },
        "league": {"id": league, "season": season, "name": "Test League"},
        "teams": {
            "home": {"id": home[0], "name": home[1].title()},
            "away": {"id": away[0], "name": away[1].title()},
        },
        "goals": {"home": home_goals, "away": away_goals},
        "canonical_home_id": _football_canonical(home[1], league) if canonical else None,
        "canonical_away_id": _football_canonical(away[1], league) if canonical else None,
    }


def _football_rows() -> list[dict]:
    a, b, c, d = FOOTBALL_TEAMS
    schedule = [
        [(a, b, 2, 1), (c, d, 1, 0)],
        [(a, c, 1, 1), (b, d, 2, 0)],
        [(a, d, 3, 1), (b, c, 0, 2)],
        [(b, a, 1, 0), (d, c, 2, 1)],
        [(c, a, 0, 1), (d, b, 1, 1)],
    ]
    rows = []
    fixture_id = 1000
    for day_index, day_matches in enumerate(schedule, start=1):
        date = f"2025-01-{day_index:02d}T15:00:00+00:00"
        for home, away, home_goals, away_goals in day_matches:
            fixture_id += 1
            rows.append(
                _football_fixture(
                    fixture_id, date, home, away, home_goals, away_goals
                )
            )
    evaluation = [
        (_football_fixture(2001, "2025-01-06T15:00:00+00:00", a, b, 2, 0)),
        (_football_fixture(2002, "2025-01-07T15:00:00+00:00", c, d, 1, 2)),
        (_football_fixture(2003, "2025-01-08T15:00:00+00:00", a, c, 0, 0)),
    ]
    rows.extend(evaluation)
    return rows


def _football_artifact() -> dict:
    params = {
        "kind": mt.FOOTBALL_ARTIFACT_KIND,
        "training_target": "regulation",
        "target_policy_version": historical_target_policy.TARGET_POLICY_VERSION,
        "model_eligibility_policy_version": fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION,
        "league_home_goals": 1.4,
        "league_away_goals": 1.1,
        "attack": {
            _football_canonical(slug): value
            for slug, value in (
                ("alpha", 1.1),
                ("bravo", 0.9),
                ("charlie", 1.0),
                ("delta", 1.05),
            )
        },
        "defence": {
            _football_canonical(slug): value
            for slug, value in (
                ("alpha", 0.95),
                ("bravo", 1.05),
                ("charlie", 1.0),
                ("delta", 0.98),
            )
        },
        "team_matches": {_football_canonical(slug): 10 for _, slug in FOOTBALL_TEAMS},
        "competitions": {
            "39": {
                "rows": 100,
                "teams": 4,
                "median_matches_per_team": 10,
                "eligible": True,
            }
        },
    }
    return {
        "version": "football-candidate-test",
        "sport": "football",
        "status": "candidate",
        "training_cutoff": "2025-01-01T00:00:00+00:00",
        "dataset_fingerprint": "candidate-football-fingerprint",
        "feature_version": config.FEATURE_VERSION,
        "params": params,
    }


def _basketball_game(
    game_id: int,
    date: str,
    home: tuple[int, str],
    away: tuple[int, str],
    home_points: int,
    away_points: int,
    *,
    league: int = 12,
    season: int = 2024,
    status: str = "FT",
) -> dict:
    return {
        "id": game_id,
        "date": date,
        "status": {"short": status},
        "league": {"id": league, "season": season, "name": "NBA"},
        "teams": {
            "home": {"id": home[0], "name": home[1]},
            "away": {"id": away[0], "name": away[1]},
        },
        "scores": {
            "home": {"total": home_points},
            "away": {"total": away_points},
        },
    }


def _basketball_rows() -> list[dict]:
    a, b, c, d = BASKETBALL_TEAMS
    schedule = [
        [(a, b, 112, 105), (c, d, 100, 98)],
        [(a, c, 108, 101), (b, d, 115, 110)],
        [(a, d, 119, 104), (b, c, 99, 102)],
        [(b, a, 106, 111), (d, c, 97, 103)],
        [(c, a, 95, 109), (d, b, 112, 108)],
    ]
    rows = []
    game_id = 5000
    for day_index, day_games in enumerate(schedule, start=1):
        date = f"2025-01-{day_index:02d}T23:00:00+00:00"
        for home, away, home_points, away_points in day_games:
            game_id += 1
            rows.append(
                _basketball_game(
                    game_id, date, home, away, home_points, away_points
                )
            )
    rows.extend(
        [
            _basketball_game(6001, "2025-01-06T23:00:00+00:00", a, b, 114, 107),
            _basketball_game(6002, "2025-01-07T23:00:00+00:00", c, d, 101, 99),
            _basketball_game(6003, "2025-01-08T23:00:00+00:00", a, c, 110, 104),
        ]
    )
    return rows


def _basketball_artifact() -> dict:
    params = {
        "kind": mt.BASKETBALL_ARTIFACT_KIND,
        "training_target": "final",
        "model_eligibility_policy_version": fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION,
        "league_average_points": 110.0,
        "home_edge": 3.0,
        "margin_std_dev": 12.0,
        "offence": {str(team_id): 1.0 for team_id, _ in BASKETBALL_TEAMS},
        "defence": {str(team_id): 1.0 for team_id, _ in BASKETBALL_TEAMS},
        "team_matches": {str(team_id): 10 for team_id, _ in BASKETBALL_TEAMS},
    }
    return {
        "version": "basketball-candidate-test",
        "sport": "basketball",
        "status": "candidate",
        "training_cutoff": "2025-01-01T00:00:00+00:00",
        "dataset_fingerprint": "candidate-basketball-fingerprint",
        "feature_version": config.FEATURE_VERSION,
        "params": params,
    }


def _football_report(rows=None, **kwargs):
    artifact = kwargs.pop("artifact", None)
    return br.reconstruct_football(
        _football_rows() if rows is None else rows,
        _football_artifact() if artifact is None else artifact,
        evaluation_cutoff=kwargs.pop("evaluation_cutoff", FOOTBALL_EVAL_CUTOFF),
        window_start=kwargs.pop("window_start", FOOTBALL_WINDOW_START),
        resamples=kwargs.pop("resamples", 100),
        repository_commit=kwargs.pop("repository_commit", "test-commit-sha"),
        test_only_allow_legacy_rows=kwargs.pop("test_only_allow_legacy_rows", True),
        **kwargs,
    )


def _basketball_report(rows=None, **kwargs):
    artifact = kwargs.pop("artifact", None)
    return br.reconstruct_basketball(
        _basketball_rows() if rows is None else rows,
        _basketball_artifact() if artifact is None else artifact,
        evaluation_cutoff=kwargs.pop("evaluation_cutoff", BASKETBALL_EVAL_CUTOFF),
        window_start=kwargs.pop("window_start", BASKETBALL_WINDOW_START),
        resamples=kwargs.pop("resamples", 100),
        repository_commit=kwargs.pop("repository_commit", "test-commit-sha"),
        test_only_allow_legacy_rows=kwargs.pop("test_only_allow_legacy_rows", True),
        **kwargs,
    )


def _record_for(report: dict, *, kickoff: str, key_parts: tuple[str, ...]) -> dict:
    matches = [
        record
        for record in report["records"]
        if record["kickoff"] == kickoff
        and all(part in record["event_key"] for part in key_parts)
    ]
    assert len(matches) == 1, matches
    return matches[0]


# ---------------------------------------------------------------------------
# Required legacy path tests
# ---------------------------------------------------------------------------


def test_football_legacy_path_matches_authoritative_historical_predictor():
    rows = _football_rows()
    report = _football_report(rows, include_records=True)
    assert report["status"] == "EVALUATED"
    assert report["sport"] == "football"
    assert report["records"]
    fixtures = {fixture["fixture"]["id"]: fixture for fixture in rows}
    for record in report["records"]:
        # Match by kickoff and canonical teams.
        fixture = next(
            fixture
            for fixture in fixtures.values()
            if fixture["fixture"]["date"] == record["kickoff"]
            and fixture["canonical_home_id"] in record["event_key"]
            and fixture["canonical_away_id"] in record["event_key"]
        )
        expected = backtest._historical_prediction_for_fixture(
            rows,
            fixture,
            min_prior_matches=5,
            calibrator=None,
            league_id=39,
            season=2024,
        )["prediction"]["markets"]["match_result"]
        assert record["incumbent"]["home_win"] == pytest.approx(expected["home_win"])
        assert record["incumbent"]["draw"] == pytest.approx(expected["draw"])
        assert record["incumbent"]["away_win"] == pytest.approx(expected["away_win"])
    provenance = report["provenance"]
    assert "backtest._historical_prediction_for_fixture" in provenance["prediction_method"]["incumbent"]
    assert provenance["calibration_status"]["status"] == "NONE"
    assert provenance["calibration_status"]["legacy_baseline_calibration"] == "UNAVAILABLE"
    assert len(provenance["model_configuration_fingerprint"]) == 64
    assert len(provenance["feature_configuration_fingerprint"]) == 64


def test_basketball_legacy_path_matches_predict_game_with_explicit_none_artifact():
    rows = _basketball_rows()
    report = _basketball_report(rows, include_records=True)
    assert report["status"] == "EVALUATED"
    assert report["sport"] == "basketball"
    assert report["records"]
    games = {game["id"]: game for game in rows}
    for record in report["records"]:
        game_id_text = record["event_key"]
        game = next(
            game
            for game in games.values()
            if game["date"] == record["kickoff"]
            and str(game["teams"]["home"]["id"]) in game_id_text
            and str(game["teams"]["away"]["id"]) in game_id_text
        )
        kickoff = record["kickoff"]
        home_stats = historical_basketball_features.reconstruct_basketball_team_stats(
            rows, game["teams"]["home"]["id"], kickoff
        )
        away_stats = historical_basketball_features.reconstruct_basketball_team_stats(
            rows, game["teams"]["away"]["id"], kickoff
        )
        expected = basketball_model.predict_game(
            game,
            home_stats_override=home_stats,
            away_stats_override=away_stats,
            calibrator=None,
            data_cutoff_timestamp=kickoff,
            prediction_timestamp=kickoff,
            model_artifact=None,
        )
        expected_line = expected["raw_probabilities"]["moneyline"]
        assert record["incumbent"]["home_win"] == pytest.approx(expected_line["home_win"])
        assert record["incumbent"]["away_win"] == pytest.approx(expected_line["away_win"])
    provenance = report["provenance"]
    assert "basketball_model.predict_game" in provenance["prediction_method"]["incumbent"]
    assert provenance["calibration_status"]["calibration_method"] == "NONE"
    assert provenance["calibration_status"]["legacy_baseline_calibration"] == "UNAVAILABLE"


# ---------------------------------------------------------------------------
# Cohort, cutoff and leakage tests
# ---------------------------------------------------------------------------


def test_same_fixture_cohort_is_used_for_incumbent_and_candidate():
    for report in (_football_report(), _basketball_report()):
        assert report["metrics"]["samples"] == report["coverage"]["paired_scored_events"]
        assert report["metrics"]["incumbent"]["samples"] == report["metrics"]["samples"]
        assert report["metrics"]["candidate"]["samples"] == report["metrics"]["samples"]
        assert report["metrics"]["paired_log_loss"]["pairs"] == report["metrics"]["samples"]
        assert report["coverage"]["paired_coverage"] == pytest.approx(1.0)
        per_competition_scored = sum(
            entry["scored_events"] for entry in report["per_competition"].values()
        )
        per_competition_eligible = sum(
            entry["eligible_events"] for entry in report["per_competition"].values()
        )
        assert per_competition_scored == report["coverage"]["paired_scored_events"]
        assert per_competition_eligible == report["coverage"]["eligible_events"]


def test_strict_pre_event_cutoff_excludes_same_time_and_future_events():
    base_rows = _football_rows()
    a, b, c, d = FOOTBALL_TEAMS
    target = base_rows[-3]  # Jan 6, alpha vs bravo
    same_time = _football_fixture(
        9001, "2025-01-06T15:00:00+00:00", c, d, 9, 0
    )
    future = _football_fixture(
        9002, "2025-01-07T15:00:00+00:00", a, d, 8, 0
    )
    cutoff = "2025-01-06T15:00:00+00:00"
    window_start = "2025-01-06T00:00:00+00:00"

    first = _football_report(
        base_rows,
        evaluation_cutoff=cutoff,
        window_start=window_start,
        include_records=True,
    )
    second = _football_report(
        base_rows + [same_time, future],
        evaluation_cutoff=cutoff,
        window_start=window_start,
        include_records=True,
    )
    first_record = _record_for(
        first,
        kickoff="2025-01-06T15:00:00+00:00",
        key_parts=(target["canonical_home_id"], target["canonical_away_id"]),
    )
    second_record = _record_for(
        second,
        kickoff="2025-01-06T15:00:00+00:00",
        key_parts=(target["canonical_home_id"], target["canonical_away_id"]),
    )
    assert first_record["candidate"] == second_record["candidate"]
    assert first_record["incumbent"] == second_record["incumbent"]
    assert all(
        record["kickoff"] <= cutoff for record in second["records"]
    )
    assert second["provenance"]["exclusion_reasons"].get("OUTSIDE_EVALUATION_WINDOW", 0) >= 1
    assert (
        second["provenance"]["counts"]["eligible_events"]
        == first["provenance"]["counts"]["eligible_events"] + 1
    )


def test_no_target_score_leakage():
    rows = _football_rows()
    first = _football_report(rows, include_records=True)
    changed = copy.deepcopy(rows)
    changed[-3]["goals"] = {"home": 5, "away": 0}
    changed[-2]["goals"] = {"home": 4, "away": 4}
    second = _football_report(changed, include_records=True)
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    first_record = _record_for(
        first,
        kickoff="2025-01-06T15:00:00+00:00",
        key_parts=(a[1], b[1]),
    )
    second_record = _record_for(
        second,
        kickoff="2025-01-06T15:00:00+00:00",
        key_parts=(a[1], b[1]),
    )
    assert first_record["incumbent"] == second_record["incumbent"]
    assert first_record["candidate"] == second_record["candidate"]
    assert changed[-3]["goals"] != rows[-3]["goals"]

    games = _basketball_rows()
    first_b = _basketball_report(games, include_records=True)
    changed_games = copy.deepcopy(games)
    changed_games[-3]["scores"] = {"home": {"total": 150}, "away": {"total": 100}}
    second_b = _basketball_report(changed_games, include_records=True)
    home, away = BASKETBALL_TEAMS[0], BASKETBALL_TEAMS[1]
    first_b_record = _record_for(
        first_b,
        kickoff="2025-01-06T23:00:00+00:00",
        key_parts=(str(home[0]), str(away[0])),
    )
    second_b_record = _record_for(
        second_b,
        kickoff="2025-01-06T23:00:00+00:00",
        key_parts=(str(home[0]), str(away[0])),
    )
    assert first_b_record["incumbent"] == second_b_record["incumbent"]
    assert first_b_record["candidate"] == second_b_record["candidate"]


# ---------------------------------------------------------------------------
# Fail-closed identity, outcome and probability tests
# ---------------------------------------------------------------------------


def test_missing_canonical_identities_and_outcomes_fail_closed():
    rows = _football_rows()
    missing_canonical = copy.deepcopy(rows)
    missing_canonical[-3]["canonical_home_id"] = None
    report = _football_report(missing_canonical, include_records=True)
    assert report["provenance"]["exclusion_reasons"].get("MISSING_CANONICAL_IDENTITY") == 1
    assert report["provenance"]["counts"]["eligible_events"] == 2
    assert all(
        record["event_key"] != f"football|39|{rows[-3]['fixture']['date']}|"
        + "|".join(sorted((rows[-3]["canonical_away_id"], rows[-3]["canonical_home_id"])))
        for record in report["records"]
    )

    missing_outcome = copy.deepcopy(rows)
    missing_outcome[-3]["goals"] = {"home": None, "away": None}
    report = _football_report(missing_outcome)
    assert report["provenance"]["exclusion_reasons"].get("MISSING_OUTCOME") == 1
    assert report["provenance"]["counts"]["eligible_events"] == 2

    games = _basketball_rows()
    missing_team = copy.deepcopy(games)
    missing_team[-3]["teams"]["home"]["id"] = None
    report_b = _basketball_report(missing_team)
    assert report_b["provenance"]["exclusion_reasons"].get("MISSING_IDENTITY") == 1
    assert report_b["provenance"]["counts"]["eligible_events"] == 2


def test_missing_or_invalid_probability_distributions_fail_closed(monkeypatch):
    def invalid_sum(params, sport, home, away):
        return {"home_win": 0.8, "draw": 0.4, "away_win": 0.1}

    monkeypatch.setattr(mt, "predict", invalid_sum)
    report = _football_report(include_records=True)
    assert report["status"] == "NO_SCORED_EVENTS"
    assert report["abstentions"]["candidate"].get("candidate_invalid_probabilities") == 3
    assert report["coverage"]["paired_scored_events"] == 0
    assert report["metrics"]["samples"] == 0
    assert report["metrics"]["candidate"]["log_loss"] is None
    assert report["metrics"]["candidate"]["brier"] is None
    assert report["records"] == []

    def nan_distribution(params, sport, home, away):
        return {"home_win": float("nan"), "away_win": 1.0}

    monkeypatch.setattr(mt, "predict", nan_distribution)
    report_b = _basketball_report(include_records=True)
    assert report_b["status"] == "NO_SCORED_EVENTS"
    assert report_b["abstentions"]["candidate"].get("candidate_invalid_probabilities") == 3
    assert report_b["metrics"]["candidate"]["accuracy"] is None
    assert report_b["records"] == []


def test_missing_candidate_predictions_cannot_improve_coverage_or_metrics(monkeypatch):
    original_predict = mt.predict

    def sometimes_missing(params, sport, home, away):
        if away == _football_canonical("bravo"):
            return None
        return original_predict(params, sport, home, away)

    monkeypatch.setattr(mt, "predict", sometimes_missing)
    report = _football_report(include_records=True)
    assert report["coverage"]["eligible_events"] == 3
    assert report["coverage"]["paired_scored_events"] == 2
    assert report["coverage"]["paired_coverage"] == pytest.approx(2 / 3)
    assert report["coverage"]["candidate_coverage"] == pytest.approx(2 / 3)
    assert report["coverage"]["incumbent_coverage"] == pytest.approx(1.0)
    assert report["abstentions"]["candidate"].get("candidate_no_prediction") == 1
    assert report["metrics"]["samples"] == 2
    assert report["metrics"]["candidate"]["samples"] == 2
    assert report["metrics"]["incumbent"]["samples"] == 2
    assert report["metrics"]["paired_log_loss"]["pairs"] == 2
    assert len(report["records"]) == 2
    manual_loss = sum(
        -__import__("math").log(
            min(max(record["candidate"][record["actual"]], 1e-12), 1.0)
        )
        for record in report["records"]
    ) / 2
    assert report["metrics"]["candidate"]["log_loss"] == pytest.approx(manual_loss)


def test_no_fitted_calibrator_is_loaded_or_applied(monkeypatch):
    import active_model

    def fail(*args, **kwargs):
        raise AssertionError("fitted calibrator or active artifact lookup was attempted")

    monkeypatch.setattr(calibration, "load_active_calibrator", fail)
    monkeypatch.setattr(active_model, "load_active", fail)
    football = _football_report()
    basketball = _basketball_report()
    for report in (football, basketball):
        assert report["status"] == "EVALUATED"
        assert report["provenance"]["calibration_status"]["status"] == "NONE"
        assert report["provenance"]["calibration_status"]["calibration_method"] == "NONE"
        assert report["provenance"]["calibration_status"]["calibrator_loaded"] is False
        assert report["provenance"]["calibration_status"]["legacy_baseline_calibration"] == "UNAVAILABLE"


def test_candidate_evaluation_cannot_mutate_artifact_or_invoke_activation(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("promotion or artifact write was attempted")

    for name in ("save_artifact", "promote", "establish_baseline", "_activate_candidate"):
        if hasattr(mt, name):
            monkeypatch.setattr(mt, name, fail)

    football_artifact = _football_artifact()
    original_football = copy.deepcopy(football_artifact)
    report = br.reconstruct_football(
        _football_rows(),
        football_artifact,
        evaluation_cutoff=FOOTBALL_EVAL_CUTOFF,
        window_start=FOOTBALL_WINDOW_START,
        resamples=50,
        repository_commit="test-commit-sha",
        test_only_allow_legacy_rows=True,
    )
    assert football_artifact == original_football
    assert football_artifact["status"] == "candidate"
    assert report["provenance"]["candidate_artifact"]["status"] == "candidate"
    assert report["provenance"]["candidate_artifact_unchanged"] is True
    assert report["provenance"]["comparison_is_promotion_decision"] is False

    basketball_artifact = _basketball_artifact()
    original_basketball = copy.deepcopy(basketball_artifact)
    report_b = br.reconstruct_basketball(
        _basketball_rows(),
        basketball_artifact,
        evaluation_cutoff=BASKETBALL_EVAL_CUTOFF,
        window_start=BASKETBALL_WINDOW_START,
        resamples=50,
        repository_commit="test-commit-sha",
        test_only_allow_legacy_rows=True,
    )
    assert basketball_artifact == original_basketball
    assert basketball_artifact["status"] == "candidate"
    assert report_b["provenance"]["candidate_artifact_unchanged"] is True


# ---------------------------------------------------------------------------
# Determinism, sport separation and sample labelling
# ---------------------------------------------------------------------------


def test_identical_inputs_produce_deterministic_fingerprints_and_results():
    first = _basketball_report(include_records=True, repository_commit="fixed-sha")
    second = _basketball_report(include_records=True, repository_commit="fixed-sha")
    assert first == second
    provenance = first["provenance"]
    assert provenance["repository_commit"] == "fixed-sha"
    assert provenance["baseline_type"] == "CURRENT-CODE RECONSTRUCTED LEGACY-PATH PROXY"
    assert provenance["baseline_label"] == "CURRENT-CODE RECONSTRUCTED LEGACY-PATH PROXY"
    assert provenance["exact_historical_reproduction"] is False
    assert "not proof of historical deployment" in provenance["baseline_warning"]
    assert len(provenance["dataset_fingerprint"]) == 64
    assert len(provenance["model_configuration_fingerprint"]) == 64
    assert len(provenance["feature_configuration_fingerprint"]) == 64
    for key in (
        "eligible_events",
        "excluded_rows",
        "scored_events",
        "input_rows",
    ):
        assert key in provenance["counts"]

    changed = _basketball_rows()
    changed[-1]["scores"] = {"home": {"total": 120}, "away": {"total": 100}}
    third = _basketball_report(
        changed, include_records=True, repository_commit="fixed-sha"
    )
    assert third["provenance"]["dataset_fingerprint"] != provenance["dataset_fingerprint"]


def test_football_and_basketball_reports_cannot_be_mixed():
    with pytest.raises(ValueError, match="do not match sport"):
        br.reconstruct_basketball(
            _football_rows(),
            _basketball_artifact(),
            evaluation_cutoff=BASKETBALL_EVAL_CUTOFF,
            repository_commit="test-commit-sha",
        )
    with pytest.raises(ValueError, match="do not match sport"):
        br.reconstruct_football(
            _basketball_rows(),
            _football_artifact(),
            evaluation_cutoff=FOOTBALL_EVAL_CUTOFF,
            repository_commit="test-commit-sha",
        )
    with pytest.raises(ValueError, match="does not match requested sport"):
        br.reconstruct_football(
            _football_rows(),
            _basketball_artifact(),
            evaluation_cutoff=FOOTBALL_EVAL_CUTOFF,
            repository_commit="test-commit-sha",
            test_only_allow_legacy_rows=True,
        )
    with pytest.raises(ValueError, match="unsupported sport"):
        br.reconstruct_baseline(
            "hockey",
            _football_rows(),
            _football_artifact(),
            evaluation_cutoff=FOOTBALL_EVAL_CUTOFF,
        )
    football = _football_report()
    basketball = _basketball_report()
    assert football["sport"] == "football"
    assert football["provenance"]["sport"] == "football"
    assert basketball["sport"] == "basketball"
    assert basketball["provenance"]["sport"] == "basketball"
    assert all("football" in record["event_key"] for record in _football_report(include_records=True)["records"])
    assert all("basketball" in record["event_key"] for record in _basketball_report(include_records=True)["records"])


def test_small_or_incomplete_competition_samples_are_labelled_without_bypassing_thresholds():
    report = _football_report()
    assert report["status"] == "EVALUATED"
    assert config.MIN_EVALUATION_SAMPLE_THRESHOLD == 30
    assert mt.PRODUCTION_MIN_EVAL_SAMPLES == 300
    assert report["metrics"]["samples"] == 3
    overall = report["metrics"]["sample_assessment"]
    assert overall["sample_label"] == "INSUFFICIENT_SAMPLE"
    assert overall["min_competition_sample_threshold"] == 30
    assert overall["production_min_eval_samples"] == 300
    assert overall["meets_production_min_eval_samples"] is False
    assert "not bypassed" in overall["evidence_note"]
    competition = report["per_competition"]["39"]
    assert competition["scored_events"] == 3
    assert competition["sample_assessment"]["sample_label"] == "INSUFFICIENT_SAMPLE"
    assert competition["sample_assessment"]["meets_production_min_eval_samples"] is False
    assert competition["sample_assessment"]["min_competition_sample_threshold"] == 30
    assert report["provenance"]["comparison_is_promotion_decision"] is False


# ---------------------------------------------------------------------------
# Production candidate eligibility parity
# ---------------------------------------------------------------------------


def _artifact_with(artifact: dict, **changes) -> dict:
    updated = copy.deepcopy(artifact)
    updated.update(changes)
    return updated


def test_football_team_with_four_historical_samples_abstains_and_five_scores():
    assert config.MIN_HISTORICAL_SAMPLE == 5
    thin = _football_artifact()
    thin["params"]["team_matches"][_football_canonical("alpha")] = 4
    thin_report = _football_report(artifact=thin, include_records=True)
    assert thin_report["coverage"]["eligible_events"] == 3
    assert thin_report["coverage"]["paired_scored_events"] == 1
    assert thin_report["coverage"]["candidate_predicted_events"] == 1
    assert thin_report["coverage"]["incumbent_predicted_events"] == 3
    assert thin_report["abstentions"]["candidate"].get("candidate_not_eligible") == 2
    assert thin_report["metrics"]["samples"] == thin_report["coverage"]["paired_scored_events"]
    assert thin_report["metrics"]["candidate"]["samples"] == 1
    assert thin_report["metrics"]["incumbent"]["samples"] == 1
    assert thin_report["metrics"]["paired_log_loss"]["pairs"] == 1
    assert all(
        _football_canonical("alpha") not in record["event_key"]
        for record in thin_report["records"]
    )
    assert thin_report["per_competition"]["39"]["scored_events"] == 1

    enough = _football_artifact()
    enough["params"]["team_matches"][_football_canonical("alpha")] = 5
    enough_report = _football_report(artifact=enough)
    assert enough_report["coverage"]["paired_scored_events"] == 3
    assert enough_report["coverage"]["paired_coverage"] == pytest.approx(1.0)
    assert enough_report["abstentions"]["candidate"] == {}


def test_football_ineligible_or_missing_competition_metadata_abstains():
    ineligible = _football_artifact()
    ineligible["params"]["competitions"]["39"]["eligible"] = False
    report = _football_report(artifact=ineligible)
    assert report["status"] == "NO_SCORED_EVENTS"
    assert report["abstentions"]["candidate"].get("candidate_competition_ineligible") == 3
    assert report["coverage"]["candidate_predicted_events"] == 0
    assert report["coverage"]["incumbent_predicted_events"] == 3
    assert report["metrics"]["samples"] == 0
    assert report["metrics"]["incumbent"]["samples"] == 0

    missing = _football_artifact()
    del missing["params"]["competitions"]
    report_missing = _football_report(artifact=missing)
    assert report_missing["status"] == "NO_SCORED_EVENTS"
    assert (
        report_missing["abstentions"]["candidate"].get(
            "candidate_competition_metadata_missing"
        )
        == 3
    )
    assert report_missing["metrics"]["samples"] == 0

    empty = _football_artifact()
    empty["params"]["competitions"] = {}
    assert _football_report(artifact=empty)["metrics"]["samples"] == 0


def test_basketball_team_with_four_historical_samples_abstains_and_five_scores():
    thin = _basketball_artifact()
    thin["params"]["team_matches"]["201"] = 4
    thin_report = _basketball_report(artifact=thin, include_records=True)
    assert thin_report["coverage"]["eligible_events"] == 3
    assert thin_report["coverage"]["paired_scored_events"] == 1
    assert thin_report["coverage"]["candidate_coverage"] == pytest.approx(1 / 3)
    assert thin_report["coverage"]["incumbent_coverage"] == pytest.approx(1.0)
    assert thin_report["abstentions"]["candidate"].get("candidate_not_eligible") == 2
    assert thin_report["metrics"]["samples"] == 1
    assert thin_report["metrics"]["candidate"]["samples"] == 1
    assert thin_report["metrics"]["incumbent"]["samples"] == 1
    assert thin_report["metrics"]["paired_log_loss"]["pairs"] == 1
    assert all("201" not in record["event_key"] for record in thin_report["records"])
    assert thin_report["per_competition"]["12"]["scored_events"] == 1
    assert sum(
        entry["scored_events"] for entry in thin_report["per_competition"].values()
    ) == thin_report["coverage"]["paired_scored_events"]

    enough = _basketball_artifact()
    enough["params"]["team_matches"]["201"] = 5
    enough_report = _basketball_report(artifact=enough)
    assert enough_report["coverage"]["paired_scored_events"] == 3
    assert enough_report["abstentions"]["candidate"] == {}


def test_candidate_eligibility_matches_active_model_adapter():
    import active_model

    football = _football_artifact()
    event = {
        "competition": "39",
        "canonical_home_id": _football_canonical("alpha"),
        "canonical_away_id": _football_canonical("bravo"),
        "home_id": 101,
        "away_id": 102,
        "home_name": "Alpha",
        "away_name": "Bravo",
    }
    adapter_keys = (
        [_football_canonical("alpha"), 101, "Alpha"],
        [_football_canonical("bravo"), 102, "Bravo"],
    )
    cases = [football]
    thin = copy.deepcopy(football)
    thin["params"]["team_matches"][_football_canonical("alpha")] = 4
    cases.append(thin)
    ineligible = copy.deepcopy(football)
    ineligible["params"]["competitions"]["39"]["eligible"] = False
    cases.append(ineligible)
    for artifact in cases:
        output, _reason = br._candidate_adapter_output("football", artifact, event)
        reference = active_model.football_features(
            artifact, adapter_keys[0], adapter_keys[1], league_id=39
        )
        assert (output is not None) == (reference is not None)
        if output is None:
            assert reference is None

    missing_metadata = copy.deepcopy(football)
    del missing_metadata["params"]["competitions"]
    output, reason = br._candidate_adapter_output("football", missing_metadata, event)
    assert output is None
    assert reason == "candidate_competition_metadata_missing"

    basketball = _basketball_artifact()
    game_event = {
        "home_id": 201,
        "away_id": 202,
        "home_name": "Lakers",
        "away_name": "Celtics",
    }
    for artifact in (basketball, _basketball_artifact()):
        if artifact is not basketball:
            artifact["params"]["team_matches"]["201"] = 4
        output, _reason = br._candidate_adapter_output(
            "basketball", artifact, game_event
        )
        reference = active_model.basketball_points(
            artifact, [201, "Lakers"], [202, "Celtics"]
        )
        assert (output is not None) == (reference is not None)
        if output is None:
            assert reference is None


# ---------------------------------------------------------------------------
# Candidate training cutoff
# ---------------------------------------------------------------------------


def test_football_candidate_training_cutoff_excludes_before_and_allows_at_and_after():
    cutoff = "2025-01-07T15:00:00+00:00"
    artifact = _artifact_with(_football_artifact(), training_cutoff=cutoff)
    report = _football_report(artifact=artifact, include_records=True)
    assert report["provenance"]["candidate_training_cutoff"] == cutoff
    assert (
        report["provenance"]["exclusion_reasons"].get(
            "BEFORE_CANDIDATE_TRAINING_CUTOFF"
        )
        == 1
    )
    assert report["coverage"]["eligible_events"] == 2
    assert report["coverage"]["paired_scored_events"] == 2
    assert report["metrics"]["samples"] == 2
    assert report["metrics"]["candidate"]["samples"] == 2
    assert report["metrics"]["incumbent"]["samples"] == 2
    assert report["metrics"]["paired_log_loss"]["pairs"] == 2
    kickoffs = sorted(record["kickoff"] for record in report["records"])
    assert kickoffs == ["2025-01-07T15:00:00+00:00", "2025-01-08T15:00:00+00:00"]
    assert all(record["kickoff"] >= cutoff for record in report["records"])
    assert any(
        item["reason"] == "BEFORE_CANDIDATE_TRAINING_CUTOFF"
        and item["projection"]["kickoff"] == "2025-01-06T15:00:00+00:00"
        for item in report["excluded_records"]
    )
    assert report["per_competition"]["39"]["scored_events"] == 2


def test_basketball_candidate_training_cutoff_excludes_before_and_allows_at_and_after():
    cutoff = "2025-01-07T23:00:00+00:00"
    artifact = _artifact_with(_basketball_artifact(), training_cutoff=cutoff)
    report = _basketball_report(artifact=artifact, include_records=True)
    assert report["provenance"]["candidate_training_cutoff"] == cutoff
    assert (
        report["provenance"]["exclusion_reasons"].get(
            "BEFORE_CANDIDATE_TRAINING_CUTOFF"
        )
        == 1
    )
    assert report["coverage"]["eligible_events"] == 2
    assert report["coverage"]["paired_scored_events"] == 2
    assert report["metrics"]["samples"] == 2
    assert report["metrics"]["candidate"]["samples"] == 2
    assert report["metrics"]["incumbent"]["samples"] == 2
    assert report["metrics"]["paired_log_loss"]["pairs"] == 2
    kickoffs = sorted(record["kickoff"] for record in report["records"])
    assert kickoffs == ["2025-01-07T23:00:00+00:00", "2025-01-08T23:00:00+00:00"]
    assert all(record["kickoff"] >= cutoff for record in report["records"])
    assert any(
        item["reason"] == "BEFORE_CANDIDATE_TRAINING_CUTOFF"
        and item["projection"]["kickoff"] == "2025-01-06T23:00:00+00:00"
        for item in report["excluded_records"]
    )
    assert report["per_competition"]["12"]["scored_events"] == 2


def test_missing_or_invalid_candidate_training_cutoff_rejects_evaluation():
    for base, report_fn in (
        (_football_artifact(), _football_report),
        (_basketball_artifact(), _basketball_report),
    ):
        missing = copy.deepcopy(base)
        del missing["training_cutoff"]
        with pytest.raises(ValueError, match="training_cutoff"):
            report_fn(artifact=missing)
        for bad in (None, "", "not-a-timestamp", "2025-01-01T00:00:00", 12345):
            invalid = _artifact_with(base, training_cutoff=bad)
            with pytest.raises(ValueError, match="training_cutoff"):
                report_fn(artifact=invalid)


def test_training_cutoff_rule_matches_build_dataset_inclusion():
    cutoff = "2025-01-07T15:00:00+00:00"
    football_rows = []
    for index, kickoff in enumerate(
        [
            "2025-01-06T15:00:00+00:00",
            "2025-01-07T15:00:00+00:00",
            "2025-01-08T15:00:00+00:00",
        ]
    ):
        football_rows.append(
            {
                "fixture_id": index,
                "source": "synthetic",
                "league_id": 39,
                "season": 2025,
                "kickoff_at": kickoff,
                "status_short": "FT",
                "home_team": "Alpha",
                "away_team": "Bravo",
                "canonical_home_id": "football_team_39_alpha",
                "canonical_away_id": "football_team_39_bravo",
                "home_goals": 1,
                "away_goals": 0,
            }
        )
    football_dataset = mt.build_dataset("football", football_rows, cutoff)
    assert football_dataset["rejected"]["at_or_after_cutoff"] == 2
    assert [row["kickoff"] for row in football_dataset["rows"]] == [
        "2025-01-06T15:00:00+00:00"
    ]

    basketball_rows = []
    for index, kickoff in enumerate(
        [
            "2025-01-06T23:00:00+00:00",
            "2025-01-07T15:00:00+00:00",
            "2025-01-08T23:00:00+00:00",
        ]
    ):
        basketball_rows.append(
            {
                "game_id": index,
                "source": "synthetic",
                "league_id": 12,
                "season": 2025,
                "game_date": kickoff,
                "status_short": "FT",
                "home_team": "Lakers",
                "away_team": "Celtics",
                                    "home_team_id": "201",
                    "away_team_id": "202",
                    "canonical_home_id": "201",
                    "canonical_away_id": "202",
                    "home_points": 110,
                "away_points": 100,
                "season_type": "regular_season",
            }
        )
    basketball_dataset = mt.build_dataset("basketball", basketball_rows, cutoff)
    assert basketball_dataset["rejected"]["at_or_after_cutoff"] == 2
    assert [row["kickoff"] for row in basketball_dataset["rows"]] == [
        "2025-01-06T23:00:00+00:00"
    ]


# ---------------------------------------------------------------------------
# Candidate artifact validation (fail-closed)
# ---------------------------------------------------------------------------


def _rejects(artifact, report_fn, match):
    with pytest.raises(ValueError, match=match):
        report_fn(artifact=artifact)


def test_valid_football_candidate_accepted():
    report = _football_report()
    assert report["sport"] == "football"
    assert report["provenance"]["candidate_artifact"]["status"] == "candidate"


def test_valid_basketball_candidate_accepted():
    report = _basketball_report()
    assert report["sport"] == "basketball"
    assert report["provenance"]["candidate_artifact"]["status"] == "candidate"


def test_active_artifact_rejected():
    artifact = _artifact_with(_football_artifact(), status="active")
    _rejects(artifact, _football_report, "status")


def test_production_artifact_rejected():
    artifact = _artifact_with(_football_artifact(), status="production")
    _rejects(artifact, _football_report, "status")


def test_promoted_artifact_rejected():
    artifact = _artifact_with(_football_artifact(), status="promoted")
    _rejects(artifact, _football_report, "status")


def test_missing_status_rejected():
    artifact = copy.deepcopy(_football_artifact())
    del artifact["status"]
    _rejects(artifact, _football_report, "status")


def test_unknown_status_rejected():
    artifact = _artifact_with(_football_artifact(), status="unknown")
    _rejects(artifact, _football_report, "status")


def test_missing_feature_version_rejected():
    artifact = copy.deepcopy(_football_artifact())
    del artifact["feature_version"]
    _rejects(artifact, _football_report, "feature_version")


def test_stale_feature_version_rejected():
    artifact = _artifact_with(_football_artifact(), feature_version="stale-version")
    _rejects(artifact, _football_report, "feature_version")


def test_invalid_football_target_provenance_rejected():
    artifact = copy.deepcopy(_football_artifact())
    artifact["params"].pop("training_target", None)
    _rejects(artifact, _football_report, "target")


def test_invalid_football_target_policy_version_rejected():
    artifact = copy.deepcopy(_football_artifact())
    artifact["params"]["target_policy_version"] = "historical-targets-v0"
    _rejects(artifact, _football_report, "target_policy_version")


def test_invalid_football_eligibility_policy_version_rejected():
    artifact = copy.deepcopy(_football_artifact())
    artifact["params"]["model_eligibility_policy_version"] = "model-eligibility-v0"
    _rejects(artifact, _football_report, "eligibility_policy_version")


def test_invalid_basketball_artifact_kind_rejected():
    artifact = copy.deepcopy(_basketball_artifact())
    artifact["params"]["kind"] = "not_basketball"
    _rejects(artifact, _basketball_report, "kind")


def test_invalid_basketball_eligibility_policy_version_rejected():
    artifact = copy.deepcopy(_basketball_artifact())
    artifact["params"]["model_eligibility_policy_version"] = "model-eligibility-v0"
    _rejects(artifact, _basketball_report, "eligibility_policy_version")


def test_cross_sport_artifact_rejected():
    with pytest.raises(ValueError, match="does not match requested sport"):
        _football_report(artifact=_basketball_artifact())
    with pytest.raises(ValueError, match="does not match requested sport"):
        _basketball_report(artifact=_football_artifact())


def test_rejected_candidate_does_not_modify_artifact():
    artifact = copy.deepcopy(_football_artifact())
    artifact["status"] = "active"
    snapshot = copy.deepcopy(artifact)
    try:
        _football_report(artifact=artifact)
    except ValueError:
        pass
    assert artifact == snapshot
    # A fresh valid artifact is untouched.
    assert _football_artifact()["status"] == "candidate"


def test_basketball_policy_consistency_reconstruction_and_production_agree():
    import active_model

    artifact = _basketball_artifact()
    artifact["params"]["model_eligibility_policy_version"] = "model-eligibility-v0"
    # Reconstruction rejects.
    with pytest.raises(ValueError, match="eligibility_policy_version"):
        _basketball_report(artifact=artifact)
    # Production verification rejects.
    assert mt.artifact_verification(artifact)["verified"] is False
    # Production adapter refuses.
    assert active_model.basketball_points(artifact, [201, "Lakers"], [202, "Celtics"]) is None
