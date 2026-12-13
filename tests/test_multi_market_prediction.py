"""Focused checks for multi-market prediction, selection and evaluation.

Every number in these tests is synthetic and explicitly labelled as such. They
prove code correctness (derivation, consistency, settlement, gating, ranking,
leakage-freedom), never a real-world accuracy figure.
"""

import datetime

import pytest

import market_grading
import market_intelligence as mi
import multi_market_backtest as mmb
import poisson_model
import probability_validation


def _graded(home=2, away=1):
    return market_grading.grade_goal_markets(home, away)


# --------------------------------------------------------------------------- #
# Market probability derivation
# --------------------------------------------------------------------------- #

def test_zero_five_line_is_derived_from_the_same_normalized_grid():
    markets = poisson_model.market_probabilities(1.6, 1.2)
    over_under = markets["over_under"]

    for line in ("0_5", "1_5", "2_5", "3_5", "4_5", "5_5"):
        assert f"over_{line}" in over_under
        assert f"under_{line}" in over_under
        assert over_under[f"over_{line}"] + over_under[f"under_{line}"] == pytest.approx(1.0)

    overs = [over_under[f"over_{line}"] for line in ("0_5", "1_5", "2_5", "3_5", "4_5", "5_5")]
    assert overs == sorted(overs, reverse=True)

    # Over 0.5 goals is exactly "not 0-0" in the same normalized score grid.
    grid = poisson_model.build_scoreline_grid(1.6, 1.2)
    assert over_under["over_0_5"] == pytest.approx(1.0 - grid[0][0])


def test_double_chance_agrees_with_the_1x2_distribution():
    markets = poisson_model.market_probabilities(1.4, 1.5)
    match_result = markets["match_result"]
    double_chance = markets["double_chance"]

    assert double_chance["home_or_draw"] == pytest.approx(match_result["home_win"] + match_result["draw"])
    assert double_chance["away_or_draw"] == pytest.approx(match_result["away_win"] + match_result["draw"])
    assert double_chance["home_or_away"] == pytest.approx(match_result["home_win"] + match_result["away_win"])


def test_team_goal_lines_and_btts_are_consistent_with_the_grid():
    markets = poisson_model.market_probabilities(1.7, 0.9)
    team_goals = markets["team_goals"]
    for line in ("0_5", "1_5", "2_5"):
        assert team_goals[f"home_over_{line}"] + team_goals[f"home_under_{line}"] == pytest.approx(1.0)
        assert team_goals[f"away_over_{line}"] + team_goals[f"away_under_{line}"] == pytest.approx(1.0)
    # Over 0.5 for one side must be at least as likely as over 1.5.
    assert team_goals["home_over_0_5"] >= team_goals["home_over_1_5"] >= team_goals["home_over_2_5"]
    assert markets["btts"]["yes"] + markets["btts"]["no"] == pytest.approx(1.0)


def test_probability_validation_rejects_inverted_totals_across_the_new_line():
    bad = {
        "over_under": {
            "over_0_5": 0.50,
            "under_0_5": 0.50,
            "over_1_5": 0.70,
            "under_1_5": 0.30,
        }
    }
    with pytest.raises(probability_validation.ProbabilityValidationError):
        probability_validation.validate_all_probabilities(bad, sport="football")


# --------------------------------------------------------------------------- #
# Settlement and grading
# --------------------------------------------------------------------------- #

def test_every_supported_market_settles_through_the_central_grading_record():
    graded = _graded(2, 1)

    assert mmb.settle("match_result", "home_win", None, graded) is True
    assert mmb.settle("match_result", "draw", None, graded) is False
    assert mmb.settle("double_chance", "home_or_draw", None, graded) is True
    assert mmb.settle("double_chance", "away_or_draw", None, graded) is False
    assert mmb.settle("btts", "yes", None, graded) is True
    assert mmb.settle("btts", "no", None, graded) is False
    assert mmb.settle("over_under", "over", 0.5, graded) is True
    assert mmb.settle("over_under", "over", 2.5, graded) is True
    assert mmb.settle("over_under", "over", 3.5, graded) is False
    assert mmb.settle("over_under", "under", 2.5, graded) is False
    assert mmb.settle("team_goals", "home_over_1_5", 1.5, graded) is True
    assert mmb.settle("team_goals", "away_over_0_5", 0.5, graded) is True
    assert mmb.settle("team_goals", "away_over_1_5", 1.5, graded) is False
    assert mmb.settle("scoreline", "2-1", None, graded) is None


def test_grading_matches_settlement_for_the_zero_five_line():
    graded = _graded(0, 0)
    assert graded["over_under"]["over_0_5"]["won"] is False
    assert graded["over_under"]["under_0_5"]["won"] is True
    assert mmb.settle("over_under", "under", 0.5, graded) is True


# --------------------------------------------------------------------------- #
# Evidence and the selection gate
# --------------------------------------------------------------------------- #

def _block(picks, wins, offered, offered_wins, probability=0.75):
    block = mmb._empty_block()
    for index in range(picks):
        mmb._update(block, probability, index < wins, is_pick=True)
    for index in range(max(offered - picks, 0)):
        mmb._update(block, probability, index < max(offered_wins - wins, 0), is_pick=False)
    return block


def test_evidence_never_claims_confidence_without_selected_samples():
    block = mmb._empty_block()
    for _ in range(60):
        mmb._update(block, 0.9, True, is_pick=False)
    evidence = mmb.evidence_from_block(block, 30)
    assert evidence["samples"] == 0
    assert evidence["confidence"] == "INSUFFICIENT_DATA"
    assert evidence["baseline_win_rate"] == 1.0


def test_evidence_rewards_calibrated_lift_not_raw_hit_rate():
    strong = mmb.evidence_from_block(_block(40, 34, 100, 50, 0.85), 30)
    assert strong["samples"] == 40
    assert strong["accuracy"] == pytest.approx(0.85)
    assert strong["baseline_win_rate"] == pytest.approx(0.5)
    assert strong["confidence"] in mi.ELIGIBLE_GRADES

    # Same 40 samples, but the model's "80%" only wins 50% of the time: no lift.
    weak = mmb.evidence_from_block(_block(40, 20, 100, 50, 0.80), 30)
    assert weak["confidence"] == "LOW"


def test_a_certainty_that_loses_is_scored_instead_of_raising():
    block = mmb._empty_block()
    mmb._update(block, 1.0, False, is_pick=True)
    mmb._update(block, 1.0, True, is_pick=True)
    evidence = mmb.evidence_from_block(block, 1)
    assert evidence["samples"] == 2
    assert evidence["accuracy"] == pytest.approx(0.5)
    assert evidence["log_loss"] is not None


def test_selector_prefers_a_reliable_market_over_a_higher_probability_one():
    pool = {
        ("btts", "yes", None): _block(40, 34, 100, 50, 0.85),
        ("over_under", "over", 2.5): _block(40, 20, 100, 50, 0.93),
    }
    candidates = [
        {"market": "btts", "selection": "yes", "line": None, "probability": 0.70},
        {"market": "over_under", "selection": "over", "line": 2.5, "probability": 0.93},
    ]
    decision = mmb.select(candidates, pool, min_samples=30, probability_floor=0.50)
    assert decision["status"] == "SELECTED"
    assert decision["selection"]["market"] == "btts"
    assert decision["rejected"].get("evidence_lift_below_threshold") == 1


def test_selector_abstains_when_no_market_clears_the_gate():
    pool = {("btts", "yes", None): _block(40, 20, 100, 50, 0.80)}
    candidates = [{"market": "btts", "selection": "yes", "line": None, "probability": 0.80}]
    decision = mmb.select(candidates, pool, min_samples=30, probability_floor=0.50)
    assert decision["status"] == "ABSTAINED"
    assert decision["selection"] is None


def test_selector_enforces_the_probability_floor_after_evidence():
    pool = {("btts", "yes", None): _block(40, 34, 100, 50, 0.85)}
    candidates = [{"market": "btts", "selection": "yes", "line": None, "probability": 0.45}]
    decision = mmb.select(candidates, pool, min_samples=30, probability_floor=0.50)
    assert decision["status"] == "ABSTAINED"
    assert decision["rejected"].get("probability_below_floor") == 1


# --------------------------------------------------------------------------- #
# Chronological walk-forward evaluation
# --------------------------------------------------------------------------- #

def _synthetic_rows(count=400):
    start = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc)
    teams = [f"T{index}" for index in range(8)]
    rows = []
    for index in range(count):
        kickoff = (start + datetime.timedelta(hours=6 * index)).isoformat()
        home = teams[index % 8]
        away = teams[(index + 1) % 8]
        rows.append(
            {
                "fixture_key": f"f{index}",
                "kickoff": kickoff,
                "home": home,
                "away": away,
                "canonical_home_id": f"team_{home}",
                "canonical_away_id": f"team_{away}",
                "home_score": (index * 7 + 3) % 4,
                "away_score": (index * 5 + 1) % 3,
                "league_id": "39" if index % 2 else "78",
                "season": 2025,
                "source": "test",
            }
        )
    return rows


@pytest.fixture
def synthetic_walk_forward(monkeypatch):
    rows = _synthetic_rows()
    monkeypatch.setattr(mmb.vr, "load_rows", lambda sport, cutoff: [])
    monkeypatch.setattr(mmb.vr, "terminal_only", lambda sport, loaded: [])
    monkeypatch.setattr(
        mmb.mt,
        "build_dataset",
        lambda sport, settled, cutoff: {"rows": rows, "fingerprint": "synthetic", "rejected": {}},
    )

    def run(**kwargs):
        return mmb.walk_forward_markets(
            "football", cutoff="2026-12-04T00:00:00+00:00", folds=3, eval_fraction=0.4, **kwargs
        )

    return run


def test_walk_forward_is_chronological_and_never_trains_on_the_fold(synthetic_walk_forward):
    report = synthetic_walk_forward(min_samples=5)
    assert report["status"] == "EVALUATED"
    assert report["evaluated_fixtures"] > 0
    folds = [fold for fold in report["folds"] if fold.get("test_window")]
    assert len(folds) == 3
    for fold in folds:
        assert fold["train_window"][1] < fold["test_window"][0]
        assert fold["train_samples"] > 0


def test_walk_forward_scores_every_supported_market_independently(synthetic_walk_forward):
    report = synthetic_walk_forward(min_samples=5)
    assert set(report["by_market"]) == {"match_result", "double_chance", "btts", "over_under", "team_goals"}
    for market, metrics in report["by_market"].items():
        assert metrics["samples"] > 0, market
        assert 0.0 <= metrics["accuracy"] <= 1.0
        assert metrics["log_loss"] is not None and metrics["brier"] is not None
        assert metrics["expected_calibration_error"] is not None
    assert report["by_selection"], "per-selection metrics must be reported"
    assert any(key.startswith("over_under:over:0.5") for key in report["by_selection"])


def test_walk_forward_reports_coverage_and_abstention(synthetic_walk_forward):
    report = synthetic_walk_forward(min_samples=5)
    selector = report["selector"]
    assert selector["selected"] + selector["abstained"] == report["evaluated_fixtures"]
    assert selector["coverage"] + selector["abstention_rate"] == pytest.approx(1.0)
    assert report["comparison_identical_fixtures"]["fixtures"] == report["evaluated_fixtures"]
    # The first evaluated fixture can never have evidence for itself.
    assert report["folds"][0]["abstained"] >= 1


def test_walk_forward_abstains_on_every_fixture_when_the_threshold_is_unreachable(synthetic_walk_forward):
    report = synthetic_walk_forward(min_samples=10**6)
    assert report["selector"]["selected"] == 0
    assert report["selector"]["coverage"] == 0.0
    assert report["selector"]["abstention_rate"] == 1.0
    assert report["selector"]["accuracy"] is None


def test_walk_forward_rejects_an_unsupported_sport_cleanly():
    report = mmb.walk_forward_markets("basketball", cutoff="2026-12-04T00:00:00+00:00")
    assert report["status"] == "UNSUPPORTED"


# --------------------------------------------------------------------------- #
# Selector payload / integration
# --------------------------------------------------------------------------- #

def _evidence_rows():
    rows = []
    for index in range(40):
        rows.append(
            {
                "sport": "football",
                "market": "match_result",
                "selection": "home_win",
                "probability": 0.65,
                "line": None,
                "graded_at": "2026-11-01T03:00:00+00:00",
                "snapshot_id": index + 1,
                "fixture_id": index + 1,
                "prediction_context": "PRE_MATCH",
                "prediction_timestamp": "2026-11-01T00:00:00+00:00",
                "league_id": 39,
                "season": 2025,
                "markets": {},
                "home_team": "Home",
                "away_team": "Away",
                "result_goals": (2, 0) if index < 26 else (0, 1),
                "total_goals": (2, 0) if index < 26 else (0, 1),
                "actual_result": "home_win" if index < 26 else "away_win",
                "settlement_status": "WON" if index < 26 else "LOST",
            }
        )
    for index in range(60):
        rows.append(
            {
                **rows[0],
                "selection": "away_win",
                "probability": 0.30,
                "snapshot_id": 100 + index,
                "fixture_id": 100 + index,
                "result_goals": (2, 0) if index < 14 else (0, 1),
                "total_goals": (2, 0) if index < 14 else (0, 1),
                "actual_result": "home_win" if index < 14 else "away_win",
                "settlement_status": "LOST" if index < 14 else "WON",
            }
        )
    return rows


def test_selection_carries_competition_version_completeness_and_rationale():
    markets = poisson_model.market_probabilities(2.4, 0.7)
    result = mi.select_best_market(
        "football",
        markets,
        fixture_id=999,
        league_id=39,
        evidence_cutoff="2026-12-01T00:00:00+00:00",
        min_samples=30,
        rows=_evidence_rows(),
        model_version="football-test-v1",
    )
    assert result["status"] == "SELECTED"
    assert result["market"] == "match_result"
    assert result["competition"] == 39
    assert result["model_version"] == "football-test-v1"
    assert result["data_completeness"]["ratio"] == 1.0
    assert result["abstention_reason"] is None
    assert "settled examples" in result["rationale"]
    assert result["evidence"]["samples"] >= 30


def test_abstention_reports_reason_detail_and_completeness():
    markets = poisson_model.market_probabilities(1.6, 1.2)
    result = mi.select_best_market(
        "football",
        markets,
        fixture_id=1000,
        league_id=39,
        evidence_cutoff="2026-12-01T00:00:00+00:00",
        min_samples=30,
        rows=[],
    )
    assert result["status"] in ("INSUFFICIENT_DATA", "NO_STRONG_MARKET")
    assert result["abstention_reason"] == "no_market_meets_evidence_gate"
    assert result["abstention_detail"]
    assert result["data_completeness"]["ratio"] == 1.0
    assert "abstaining" in result["rationale"]
    assert any(item["market"] == "over_under" and item["line"] == 0.5 for item in result["evaluated"])


def test_every_market_candidate_offer_includes_the_zero_five_line():
    candidates = mi.extract_candidates("football", poisson_model.market_probabilities(1.5, 1.2))
    over_lines = sorted({c["line"] for c in candidates if c["market"] == "over_under"})
    assert over_lines == [0.5, 1.5, 2.5, 3.5, 4.5, 5.5]
    assert {c["market"] for c in candidates} == {
        "match_result",
        "double_chance",
        "btts",
        "over_under",
        "team_goals",
    }
