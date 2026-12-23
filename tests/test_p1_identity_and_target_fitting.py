"""P1 regression tests: identity eligibility and target separation at fitting.

Two defects are pinned here:

1. A row without verified canonical team ids must not reach a fitted parameter,
   a prediction or an evaluation metric, through *any* entry point.
2. A football model must fit only the target it predicts. Regulation-time 1X2
   and double chance fit the 90-minute score; totals, BTTS and team goals fit
   the full-match score without shootout goals.
"""

from __future__ import annotations

import pytest

import candidate_comparison
import fixture_identity
import historical_target_policy
import model_training as mt
import multi_market_backtest as mmb
import walk_forward_backtest as wfb

SPEED = {"min_train_samples": 20, "min_eval_samples": 10, "iterations": 25}


def _row(
    index: int,
    *,
    home: str = "A",
    away: str = "B",
    kickoff: str = "2025-01-01T15:00:00+00:00",
    status: str = "FT",
    home_goals: int = 1,
    away_goals: int = 0,
    canonical: bool = True,
    source: str = "synthetic",
    league_id: int = 39,
    season: int = 2025,
):
    return {
        "fixture_id": index,
        "source": source,
        "league_id": league_id,
        "season": season,
        "kickoff_at": kickoff,
        "status_short": status,
        "home_team": home,
        "away_team": away,
        "home_goals": home_goals,
        "away_goals": away_goals,
        "canonical_home_id": f"team_{home}" if canonical else None,
        "canonical_away_id": f"team_{away}" if canonical else None,
    }


def _corpus(count: int = 60):
    teams = ["A", "B", "C", "D"]
    rows = []
    for index in range(count):
        home = teams[index % 4]
        away = teams[(index + 1) % 4]
        rows.append(
            _row(
                index,
                home=home,
                away=away,
                kickoff=f"2025-{1 + index // 28:02d}-{1 + index % 28:02d}T15:00:00+00:00",
                home_goals=index % 3,
                away_goals=(index + 1) % 2,
            )
        )
    return rows


def _pen_row(index: int, *, kickoff: str = "2025-03-05T15:00:00+00:00"):
    return _row(
        index,
        home="A",
        away="B",
        kickoff=kickoff,
        status="PEN",
        home_goals=2,
        away_goals=1,
    )


def _fitted(params):
    """The fitted model state only, without exclusion diagnostics."""
    keys = (
        "kind",
        "training_target",
        "league_home_goals",
        "league_away_goals",
        "attack",
        "defence",
        "teams_seen",
        "training_rows",
    )
    return {key: params[key] for key in keys if key in params}


def _pen_raw(*, fulltime=(1, 1), goals=(2, 1), penalty=(4, 3)):
    return {
        "goals": {"home": goals[0], "away": goals[1]},
        "score": {
            "fulltime": {"home": fulltime[0], "away": fulltime[1]},
            "penalty": {"home": penalty[0], "away": penalty[1]},
        },
    }


# --------------------------------------------------------- identity eligibility


def test_unresolved_row_cannot_change_fit_or_fingerprint():
    eligible = _corpus()
    baseline = mt.build_dataset("football", eligible, "2026-01-01")
    baseline_params = mt.fit_football_model(baseline["rows"], SPEED)

    unresolved = _row(
        999,
        home="A",
        away="B",
        kickoff="2025-01-10T15:00:00+00:00",
        home_goals=12,
        away_goals=0,
        canonical=False,
    )
    polluted = mt.build_dataset("football", eligible + [unresolved], "2026-01-01")
    polluted_params = mt.fit_football_model(polluted["rows"], SPEED)

    assert polluted["row_count"] == baseline["row_count"] + 1
    assert polluted["eligibility"]["model_eligible_rows"] == baseline["row_count"]
    assert polluted["rejected"]["ineligible_model_identity"] == 1
    assert polluted["fingerprint"] == baseline["fingerprint"]
    assert _fitted(polluted_params) == _fitted(baseline_params)
    assert polluted_params["excluded_ineligible_identity"] == 1
    assert mt.predict(polluted_params, "football", "team_A", "team_B") == mt.predict(
        baseline_params, "football", "team_A", "team_B"
    )


def test_ambiguous_identity_is_excluded_and_diagnosed():
    rows = [
        _row(1, home="A", away="B", kickoff="2025-01-01T15:00:00Z"),
        _row(2, home="A", away="C", kickoff="2025-01-01T15:00:00+00:00"),
    ]
    dataset = mt.build_dataset("football", rows, "2026-01-01")
    assert dataset["row_count"] == 0
    assert dataset["eligibility"]["ambiguous_or_quarantined_rows"] == 2
    assert dataset["eligibility"]["model_eligible_rows"] == 0
    assert dataset["rejected"]["ineligible_model_identity"] == 0
    with pytest.raises(mt.TrainingError):
        mt.fit_football_model(dataset["rows"], SPEED)


def test_valid_canonical_rows_remain_eligible():
    dataset = mt.build_dataset("football", _corpus(10), "2026-01-01")
    assert dataset["row_count"] == 10
    assert dataset["eligibility"]["model_eligible_rows"] == 10
    assert all(row["model_eligible"] for row in dataset["rows"])
    assert dataset["eligibility"]["regulation_fit_rows"] == 10
    assert dataset["eligibility"]["full_match_fit_rows"] == 10


def test_excluded_source_row_keeps_its_provenance():
    row = _row(7, canonical=False)
    dataset = mt.build_dataset("football", [row], "2026-01-01")
    frozen = dataset["rows"][0]
    assert frozen["model_eligible"] is False
    assert frozen["eligibility_reason"] == "UNRESOLVED"
    assert frozen["home"] is None and frozen["away"] is None
    assert frozen["source_records"][0]["fixture_id"] == "7"
    assert frozen["source_provenance"]["source"] == "synthetic"
    assert frozen["source_provenance"]["source_records"] == frozen["source_records"]


def test_every_entry_point_applies_the_same_eligibility_rule(monkeypatch):
    eligible = _corpus()
    unresolved = _row(
        999,
        home="A",
        away="B",
        kickoff="2025-01-10T15:00:00+00:00",
        home_goals=12,
        away_goals=0,
        canonical=False,
    )
    rows = eligible + [unresolved]
    dataset = mt.build_dataset("football", rows, "2026-01-01")

    # Split population.
    split = mt.chronological_split(dataset, SPEED)
    assert sum(len(part) for part in split.values()) == len(eligible)

    # Fitting boundary.
    clean = mt.build_dataset("football", eligible, "2026-01-01")
    params = mt.fit_football_model(dataset["rows"], SPEED)
    assert _fitted(params) == _fitted(mt.fit_football_model(clean["rows"], SPEED))
    assert params["excluded_ineligible_identity"] == 1

    # Predictive evaluation boundaries.
    report = mt.primary_pick_report(params, "football", dataset["rows"], min_samples=1)
    assert report["overall"]["samples"] == len(eligible)
    assert report["overall"]["excluded_ineligible_identity"] == 1
    metrics = mt.evaluate_model(params, "football", dataset["rows"])
    assert metrics["samples"] == len(eligible)
    assert metrics["excluded_ineligible_identity"] == 1

    # Walk-forward and multi-market evaluation populations.
    monkeypatch.setattr(wfb.vr, "load_rows", lambda sport, cutoff: rows)
    monkeypatch.setattr(wfb.vr, "load_raw_rows", lambda sport, cutoff: {})
    walk = wfb.walk_forward(
        "football", cutoff="2026-01-01", folds=2, eval_fraction=0.3, settings=SPEED
    )
    assert walk["dataset_rows"] == len(rows)
    assert walk["identity_eligible_rows"] == len(eligible)
    assert all(fold.get("leak_free", True) for fold in walk["folds"])

    monkeypatch.setattr(mmb.vr, "load_rows", lambda sport, cutoff: rows)
    monkeypatch.setattr(mmb.vr, "load_raw_rows", lambda sport, cutoff: {})
    multi = mmb.walk_forward_markets(
        "football",
        cutoff="2026-01-01",
        folds=2,
        eval_fraction=0.3,
        settings=SPEED,
        min_samples=1,
    )
    assert multi["identity_eligible_rows"] == len(eligible)
    assert multi["eligibility"]["model_eligible_rows"] == len(eligible)


# -------------------------------------------------- regulation versus full match


def test_extra_time_goals_do_not_change_the_regulation_fit():
    base = _corpus()
    row_a = _pen_row(100)
    row_b = _row(
        101,
        home="A",
        away="B",
        kickoff="2025-03-05T15:00:00+00:00",
        status="PEN",
        home_goals=4,
        away_goals=1,
    )
    raw_a = _pen_raw(fulltime=(1, 1), goals=(2, 1))
    raw_b = _pen_raw(fulltime=(1, 1), goals=(4, 1))

    dataset_a = mt.build_dataset(
        "football", base + [row_a], "2026-01-01", raw_rows={("synthetic", "100"): raw_a}
    )
    dataset_b = mt.build_dataset(
        "football", base + [row_b], "2026-01-01", raw_rows={("synthetic", "101"): raw_b}
    )
    regulation_a = mt.fit_football_model(dataset_a["rows"], SPEED, target="regulation")
    regulation_b = mt.fit_football_model(dataset_b["rows"], SPEED, target="regulation")
    assert _fitted(regulation_a) == _fitted(regulation_b)
    assert mt.predict(regulation_a, "football", "team_A", "team_B") == mt.predict(
        regulation_b, "football", "team_A", "team_B"
    )

    # The full-match model must see the extra-time goals, so the two models are
    # visibly different for the same fixtures.
    full_a = mt.fit_football_model(dataset_a["rows"], SPEED, target="full")
    full_b = mt.fit_football_model(dataset_b["rows"], SPEED, target="full")
    assert full_a["league_home_goals"] != full_b["league_home_goals"]


def test_aet_without_regulation_score_cannot_influence_regulation_fit():
    base = _corpus()
    missing = _row(
        100,
        home="A",
        away="B",
        kickoff="2025-03-05T15:00:00+00:00",
        status="PEN",
        home_goals=5,
        away_goals=0,
    )
    clean = mt.build_dataset("football", base, "2026-01-01")
    polluted = mt.build_dataset("football", base + [missing], "2026-01-01")

    assert polluted["row_count"] == clean["row_count"] + 1
    assert polluted["eligibility"]["regulation_fit_rows"] == clean["row_count"]
    assert polluted["rejected"]["missing_regulation_target"] == 1

    clean_params = mt.fit_football_model(clean["rows"], SPEED, target="regulation")
    polluted_params = mt.fit_football_model(
        polluted["rows"], SPEED, target="regulation"
    )
    assert _fitted(polluted_params) == _fitted(clean_params)
    assert polluted_params["excluded_missing_target"] == 1


def test_valid_regulation_score_does_change_the_regulation_fit():
    base = _corpus()
    draw = _row(
        100,
        home="A",
        away="B",
        kickoff="2025-03-05T15:00:00+00:00",
        status="AET",
        home_goals=2,
        away_goals=1,
    )
    raw_draw = _pen_raw(fulltime=(0, 0), goals=(2, 1), penalty=(0, 0))
    raw_home = _pen_raw(fulltime=(1, 0), goals=(2, 1), penalty=(0, 0))

    draw_dataset = mt.build_dataset(
        "football", base + [draw], "2026-01-01", raw_rows={("synthetic", "100"): raw_draw}
    )
    home_dataset = mt.build_dataset(
        "football", base + [draw], "2026-01-01", raw_rows={("synthetic", "100"): raw_home}
    )
    draw_params = mt.fit_football_model(draw_dataset["rows"], SPEED, target="regulation")
    home_params = mt.fit_football_model(home_dataset["rows"], SPEED, target="regulation")
    assert _fitted(draw_params) != _fitted(home_params)


def test_full_match_model_responds_to_full_match_goals_only():
    base = _corpus()
    row_low = _pen_row(100)
    row_high = _row(
        101,
        home="A",
        away="B",
        kickoff="2025-03-05T15:00:00+00:00",
        status="PEN",
        home_goals=6,
        away_goals=1,
    )
    raw_low = _pen_raw(fulltime=(1, 1), goals=(2, 1))
    raw_high = _pen_raw(fulltime=(1, 1), goals=(6, 1))

    dataset_low = mt.build_dataset(
        "football", base + [row_low], "2026-01-01", raw_rows={("synthetic", "100"): raw_low}
    )
    dataset_high = mt.build_dataset(
        "football", base + [row_high], "2026-01-01", raw_rows={("synthetic", "101"): raw_high}
    )
    low = mt.fit_football_model(dataset_low["rows"], SPEED, target="full")
    high = mt.fit_football_model(dataset_high["rows"], SPEED, target="full")
    assert low["league_home_goals"] != high["league_home_goals"]


def test_shootout_score_never_enters_any_fitting_target():
    row = _pen_row(100)
    raw = _pen_raw(fulltime=(1, 1), goals=(2, 1), penalty=(9, 8))
    dataset = mt.build_dataset(
        "football", [row], "2026-01-01", raw_rows={("synthetic", "100"): raw}
    )
    frozen = dataset["rows"][0]
    assert historical_target_policy.fitting_scores(frozen, "regulation") == (1, 1)
    assert historical_target_policy.fitting_scores(frozen, "full") == (2, 1)
    assert frozen["targets"]["penalty_shootout"] == (9, 8)
    assert frozen["targets"]["total_goals"] == 3

    no_penalty = _pen_raw(fulltime=(1, 1), goals=(2, 1), penalty=(0, 0))
    plain = mt.build_dataset(
        "football", [row], "2026-01-01", raw_rows={("synthetic", "100"): no_penalty}
    )
    assert _fitted(
        mt.fit_football_model(dataset["rows"], SPEED, target="full")
    ) == _fitted(mt.fit_football_model(plain["rows"], SPEED, target="full"))


def test_targets_and_market_semantics_agree():
    row = _pen_row(100)
    raw = _pen_raw(fulltime=(1, 1), goals=(2, 1), penalty=(4, 3))
    targets = historical_target_policy.build_targets(row, "football", raw)
    assert targets["match_result"] == "draw"
    assert targets["full_time_result"] == "home_win"
    assert targets["total_goals"] == 3

    graded = mmb.graded_for_fixture(2, 1, (1, 1))
    assert mmb.settle("match_result", targets["match_result"], None, graded) is True
    assert mmb.settle("over_under", "over", 2.5, graded) is True
    assert mmb.settle("match_result", "home_win", None, graded) is False


def test_models_refuse_the_wrong_market_target():
    dataset = mt.build_dataset("football", _corpus(), "2026-01-01")
    regulation = mt.fit_football_model(dataset["rows"], SPEED, target="regulation")
    full = mt.fit_football_model(dataset["rows"], SPEED, target="full")
    assert regulation["training_target"] == "regulation"
    assert full["training_target"] == "full"

    assert mt.predict_football(regulation, "team_A", "team_B") is not None
    assert mt.predict_football(full, "team_A", "team_B") is None
    assert mt.predict_football_full(full, "team_A", "team_B") is not None
    assert mt.predict_football_full(regulation, "team_A", "team_B") is None


def test_basketball_final_score_semantics_are_unchanged():
    rows = []
    for index in range(40):
        rows.append(
            {
                "game_id": index,
                "source": "synthetic",
                "league_id": 12,
                "season": 2025,
                "game_date": f"2025-{1 + index // 28:02d}-{1 + index % 28:02d}",
                "status_short": "AOT" if index == 0 else "FT",
                "home_team": "Home" if index % 2 == 0 else "Away",
                "away_team": "Away" if index % 2 == 0 else "Home",
                "canonical_home_id": "Home" if index % 2 == 0 else "Away",
                "canonical_away_id": "Away" if index % 2 == 0 else "Home",
                                    "home_points": 118 if index % 2 == 0 else 104,
                    "away_points": 104 if index % 2 == 0 else 118,
                    "season_type": "regular_season",
                }
        )
    dataset = mt.build_dataset("basketball", rows, "2026-01-01")
    assert dataset["row_count"] == 40
    params = mt.fit_basketball_model(dataset["rows"], SPEED)
    assert params["training_target"] == "final"
    assert params["training_rows"] == 40
    assert mt.predict(params, "basketball", "Home", "Away") is not None


# ------------------------------------------------------------ comparison parity


def test_candidate_uses_nothing_but_canonical_team_identities():
    fixture = {
        "fixture": {"id": 1, "date": "2025-01-01T15:00:00+00:00", "status": {"short": "FT"}},
        "goals": {"home": 2, "away": 1},
        "teams": {"home": {"id": 10}, "away": {"id": 20}},
    }
    assert candidate_comparison._football_probe_key(fixture) is None
    assert candidate_comparison._football_opponent_key(fixture) is None
    fixture["canonical_home_id"] = "team_A"
    fixture["canonical_away_id"] = "team_B"
    assert candidate_comparison._football_probe_key(fixture) == "team_A"
    assert candidate_comparison._football_opponent_key(fixture) == "team_B"


def test_candidate_outcome_uses_the_regulation_target():
    fixture = {
        "fixture": {"id": 1, "date": "2025-01-01T15:00:00+00:00", "status": {"short": "AET"}},
        "goals": {"home": 2, "away": 1},
        "score": {"fulltime": {"home": 1, "away": 1}},
    }
    assert candidate_comparison._football_outcome(fixture) == "draw"
    del fixture["score"]
    assert candidate_comparison._football_outcome(fixture) is None
    fixture["fixture"]["status"]["short"] = "FT"
    assert candidate_comparison._football_outcome(fixture) == "home"


def test_eligibility_policy_is_shared_and_versioned():
    assert (
        fixture_identity.model_eligibility({"home": "A", "away": "B"}, "football")
        == "UNRESOLVED"
    )
    assert (
        fixture_identity.model_eligibility(
            {"canonical_home_id": "a", "canonical_away_id": "b"}, "football"
        )
        == "ELIGIBLE"
    )
    assert fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION == "model-eligibility-v2"
    # Basketball now shares the canonical-identity contract: a provider id or
    # display name alone is unresolved, and a verified canonical pair is eligible.
    assert (
        fixture_identity.model_eligibility(
            {"home_team_id": 1, "away_team_id": 2}, "basketball"
        )
        == "UNRESOLVED"
    )
    assert (
        fixture_identity.model_eligibility(
            {"canonical_home_id": "a", "canonical_away_id": "b"}, "basketball"
        )
        == "ELIGIBLE"
    )
