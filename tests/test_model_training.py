"""Underlying-model training: frozen data, out-of-time gating, safe promotion."""

import pytest

import model_activation
import model_training as mt

SPEED = {"min_train_samples": 20, "min_eval_samples": 10, "iterations": 25}


def _football_rows(days=60):
    """Synthetic league with a real attacking *and* defensive ordering.

    Goals are generated from per-team attack and defence factors, so a fit that
    simply reproduces league averages cannot pass the ordering assertions.
    """
    teams = ["Strong", "Good", "Mid", "Weak"]
    attack = {"Strong": 1.8, "Good": 1.3, "Mid": 1.0, "Weak": 0.6}
    defence = {"Strong": 0.7, "Good": 0.9, "Mid": 1.0, "Weak": 1.4}
    rows = []
    for day in range(days):
        home = teams[day % len(teams)]
        away = teams[(day + 1 + (day % 2)) % len(teams)]
        if home == away:
            away = teams[(teams.index(away) + 1) % len(teams)]
        home_goals = max(int(round(1.3 * attack[home] * defence[away] * 1.15)), 0)
        away_goals = max(int(round(1.3 * attack[away] * defence[home] * 0.90)), 0)
        rows.append(
            {
                "fixture_id": day,
                "source": "synthetic",
                "league_id": 39,
                "season": 2026,
                "kickoff_at": f"2025-{1 + day // 28:02d}-{1 + day % 28:02d}T15:00:00+00:00",
                "status_short": "FT",
                "home_team": home,
                "away_team": away,
                # A football training row needs verified canonical identities.
                "canonical_home_id": home,
                "canonical_away_id": away,
                "home_goals": home_goals,
                "away_goals": away_goals,
            }
        )
    return rows


def _basketball_rows(games=60):
    rows = []
    for day in range(games):
        home = "Home" if day % 2 == 0 else "Away"
        away = "Away" if day % 2 == 0 else "Home"
        rows.append(
            {
                "game_id": day,
                "source": "synthetic",
                "league_id": 12,
                "season": 2026,
                "game_date": f"2025-{1 + day // 28:02d}-{1 + day % 28:02d}",
                "status_short": "FT",
                "home_team": home,
                "away_team": away,
                "home_points": 118 if home == "Home" else 104,
                "away_points": 104 if home == "Home" else 118,
            }
        )
    return rows


def test_dataset_is_point_in_time_and_deduplicated():
    rows = _football_rows()
    cutoff = rows[40]["kickoff_at"]
    dataset = mt.build_dataset("football", rows, cutoff)
    assert dataset["row_count"] == 40
    assert all(row["kickoff"] < cutoff for row in dataset["rows"])
    assert dataset["rejected"]["at_or_after_cutoff"] == len(rows) - 40
    assert dataset["fingerprint"] == mt.build_dataset("football", rows, cutoff)["fingerprint"]

    incomplete = [dict(rows[0], home_goals=None)]
    built = mt.build_dataset("football", incomplete, cutoff)
    assert built["row_count"] == 0
    assert built["rejected"]["incomplete"] == 1


def test_chronological_split_never_mixes_periods():
    dataset = mt.build_dataset("football", _football_rows(), "2026-01-01")
    split = mt.chronological_split(dataset, SPEED)
    boundaries = [row["kickoff"] for row in split["train"]]
    assert boundaries == sorted(boundaries)
    assert max(split["train"], key=lambda r: r["kickoff"])["kickoff"] <= min(
        split["validation"], key=lambda r: r["kickoff"]
    )["kickoff"]
    assert max(split["validation"], key=lambda r: r["kickoff"])["kickoff"] <= min(
        split["holdout"], key=lambda r: r["kickoff"]
    )["kickoff"]


def test_football_fit_learns_strength_and_home_advantage():
    dataset = mt.build_dataset("football", _football_rows(), "2026-01-01")
    params = mt.fit_football_model(dataset["rows"], SPEED)
    assert params["attack"]["Strong"] > params["attack"]["Weak"]
    assert params["defence"]["Weak"] > params["defence"]["Strong"]
    assert params["league_home_goals"] > 0 and params["league_away_goals"] > 0
    prediction = mt.predict(params, "football", "Strong", "Weak")
    assert prediction is not None
    assert prediction["home_win"] > prediction["away_win"]
    assert abs(sum(prediction[k] for k in ("home_win", "draw", "away_win")) - 1.0) < 1e-9
    # An unseen team is refused, never given a fabricated default strength.
    assert mt.predict(params, "football", "Unknown", "Weak") is None


def test_basketball_fit_learns_ratings_and_margin_spread():
    dataset = mt.build_dataset("basketball", _basketball_rows(), "2026-01-01")
    params = mt.fit_basketball_model(dataset["rows"], SPEED)
    prediction = mt.predict(params, "basketball", "Home", "Away")
    assert prediction is not None
    assert prediction["home_win"] > 0.5
    assert prediction["expected_margin"] > 0
    assert params["margin_std_dev"] > 0


def test_evaluation_reports_honest_metrics():
    dataset = mt.build_dataset("football", _football_rows(), "2026-01-01")
    split = mt.chronological_split(dataset, SPEED)
    params = mt.fit_football_model(split["train"], SPEED)
    metrics = mt.evaluate_model(params, "football", split["validation"])
    assert metrics["samples"] > 0
    assert 0.0 <= metrics["accuracy"] <= 1.0
    assert metrics["log_loss"] > 0
    assert metrics["brier"] >= 0
    # A team with no training history cannot be scored and is counted, not guessed.
    metrics_unseen = mt.evaluate_model(
        params,
        "football",
        [
            {
                "home": "Zero",
                "away": "One",
                "canonical_home_id": "Zero",
                "canonical_away_id": "One",
                "home_score": 1,
                "away_score": 0,
                "league_id": 39,
            }
        ],
    )
    assert metrics_unseen["samples"] == 0
    assert metrics_unseen["skipped_unseen_teams"] == 1
    assert metrics_unseen["accuracy"] is None
    # A row without canonical identities is excluded before prediction.
    metrics_ineligible = mt.evaluate_model(
        params,
        "football",
        [{"home": "Zero", "away": "One", "home_score": 1, "away_score": 0}],
    )
    assert metrics_ineligible["samples"] == 0
    assert metrics_ineligible["excluded_ineligible_identity"] == 1


def test_promotion_gate_requires_evidence_and_no_regression():
    small = {"samples": 5, "log_loss": 0.5, "by_competition": {}}
    assert mt.compare_candidate(small, None, SPEED)["decision"] == "insufficient_evidence"

    candidate = {"samples": 100, "log_loss": 0.9, "by_competition": {}}
    incumbent = {"samples": 100, "log_loss": 0.8, "by_competition": {}}
    decision = mt.compare_candidate(candidate, incumbent, SPEED)
    assert decision["promote"] is False
    assert decision["decision"] == "retain_incumbent"

    better = {"samples": 100, "log_loss": 0.7, "by_competition": {}}
    assert mt.compare_candidate(better, incumbent, SPEED)["promote"] is True

    # A competition regression is not hidden by a better aggregate.
    candidate_comp = {
        "samples": 100,
        "log_loss": 0.7,
        "by_competition": {"140": {"samples": 40, "log_loss": 1.01, "accuracy": 0.4}},
    }
    incumbent_comp = {
        "samples": 100,
        "log_loss": 0.8,
        "by_competition": {"140": {"samples": 40, "log_loss": 0.9, "accuracy": 0.5}},
    }
    blocked = mt.compare_candidate(candidate_comp, incumbent_comp, SPEED)
    assert blocked["promote"] is False
    assert any("140" in reason for reason in blocked["reasons"])


def test_training_promotion_and_rollback_are_versioned_and_reversible():
    football = mt.build_dataset("football", _football_rows(), "2026-01-01")
    first = mt.train_candidate("football", football, settings=SPEED)
    assert first["status"] == "trained"
    assert first["candidate"]["status"] == "candidate"
    assert first["promotion_applied"] is False

    promoted = mt.promote(first["version"])
    assert promoted["promoted"] == first["version"]
    assert mt.active_artifact("football")["version"] == first["version"]

    # A second, deliberately different artefact (new cutoff/fingerprint).
    second_dataset = mt.build_dataset("football", _football_rows(), "2026-01-02")
    second = mt.train_candidate(
        "football",
        second_dataset,
        settings=SPEED,
        incumbent=mt.active_artifact("football"),
    )
    assert second["version"] != first["version"]
    mt.promote(second["version"])
    assert mt.active_artifact("football")["version"] == second["version"]

    rollback = mt.rollback("football", "candidate degraded", expected_active_version=second["version"])
    assert rollback["restored"] == first["version"]
    assert mt.active_artifact("football")["version"] == first["version"]

    with pytest.raises(mt.TrainingError, match="changed"):
        mt.rollback("football", "stale expectation", expected_active_version=second["version"])


def test_promotion_and_rollback_append_activation_history():
    football = mt.build_dataset("football", _football_rows(), "2026-01-01")
    first = mt.train_candidate("football", football, settings=SPEED)
    promoted_first = mt.promote(first["version"])
    first_start = promoted_first["promoted_at"]
    assert first_start is not None

    second_dataset = mt.build_dataset("football", _football_rows(), "2026-01-02")
    second = mt.train_candidate(
        "football",
        second_dataset,
        settings=SPEED,
        incumbent=mt.active_artifact("football"),
    )
    promoted_second = mt.promote(second["version"])

    first_intervals = model_activation.list_activations(
        sport="football", version=first["version"]
    )
    assert len(first_intervals) == 1
    # Replacement closes the interval but never rewrites when it started.
    assert first_intervals[0]["activated_at"] == first_start
    assert first_intervals[0]["deactivated_at"] == promoted_second["promoted_at"]

    second_intervals = model_activation.list_activations(
        sport="football", version=second["version"]
    )
    assert len(second_intervals) == 1
    assert second_intervals[0]["activated_at"] == promoted_second["promoted_at"]
    assert second_intervals[0]["deactivated_at"] is None

    rollback = mt.rollback(
        "football", "candidate degraded", expected_active_version=second["version"]
    )
    second_after = model_activation.list_activations(
        sport="football", version=second["version"]
    )
    assert second_after[0]["deactivated_at"] == rollback["restored_at"]

    first_after = model_activation.list_activations(
        sport="football", version=first["version"]
    )
    assert first_after[0]["activated_at"] == first_start
    assert len(first_after) == 2
    assert first_after[-1]["activated_at"] == rollback["restored_at"]
    assert first_after[-1]["deactivated_at"] is None


def test_artifacts_without_activation_history_are_not_assumed_active():
    # No promotion has happened in this isolated database, so nothing may be
    # reported as having been active.
    assert model_activation.list_activations(sport="basketball") == []


def test_run_training_reports_insufficient_data_without_writing():
    rows = _football_rows(days=4)
    result = mt.run_training("football", "2026-01-01", rows=rows, settings=SPEED)
    assert result["status"] == "insufficient_training_data"
    assert result["decision"]["promote"] is False
    assert mt.active_artifact("football") is None


def test_basketball_run_training_end_to_end():
    # Selection is gated on the validation period alone, so the fixture has to
    # supply enough validation rows (min_eval_samples) independently of the
    # holdout rather than reaching the threshold only when the two are pooled.
    rows = _basketball_rows(games=140)
    settings = dict(SPEED, min_train_samples=20)
    result = mt.run_training(
        "basketball", "2026-01-01", rows=rows, settings=settings, promote_if_better=True
    )
    assert result["status"] == "trained"
    artifact = mt.active_artifact("basketball")
    assert artifact is not None
    assert artifact["params"]["kind"] == "basketball_offence_defence"
    assert artifact["metrics"]["dataset_rows"] == len(rows)


def test_primary_pick_report_is_separate_per_sport_context_and_honest():
    dataset = mt.build_dataset("football", _football_rows(), "2026-01-01")
    split = mt.chronological_split(dataset, SPEED)
    params = mt.fit_football_model(split["train"], SPEED)
    rows = split["validation"]

    report = mt.primary_pick_report(params, "football", rows, min_samples=5)
    assert report["primary_market"] == "match_result_1x2"
    assert report["overall"]["samples"] == len(rows)
    assert report["overall"]["correct"] + report["overall"]["incorrect"] == len(rows)
    low, high = report["overall"]["accuracy_ci95"]
    assert 0.0 <= low <= high <= 1.0
    assert report["status"] in ("target_met", "target_not_met")

    # Too small a cohort can never be reported as meeting the target.
    small = mt.primary_pick_report(params, "football", rows[:3], min_samples=500)
    assert small["status"] == "insufficient_sample"
    assert small["target_met"] is False

    # PRE_MATCH and LIVE are reported separately, never pooled into one number.
    tagged = [dict(row, prediction_context="PRE_MATCH") for row in rows]
    tagged += [dict(row, prediction_context="LIVE") for row in rows[:2]]
    split_report = mt.primary_pick_report(params, "football", tagged, min_samples=5)
    assert set(split_report["by_context"]) == {"PRE_MATCH", "LIVE"}
    assert split_report["by_context"]["LIVE"]["samples"] == 2
