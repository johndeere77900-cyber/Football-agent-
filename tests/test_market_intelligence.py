"""Focused checks for the evidence-based market selector.

These are code-correctness tests over synthetic, explicitly-labelled evidence
rows. They are not, and must never be reported as, proof of market accuracy.
Real accuracy is measured only from settled production ledger rows.
"""

import pytest

import market_intelligence as mi
import telegram_bot


def _row(
    *,
    sport="football",
    market="match_result",
    selection="home_win",
    probability=0.6,
    line=None,
    won=True,
    fixture=1,
    snapshot=1,
    ts="2026-11-01T00:00:00+00:00",
    graded_at="2026-11-01T03:00:00+00:00",
    context="PRE_MATCH",
    league=39,
    result="home_win",
    total_goals=(2, 1),
    markets=None,
):
    return {
        "sport": sport,
        "market": market,
        "selection": selection,
        "probability": probability,
        "line": line,
        "graded_at": graded_at,
        "snapshot_id": snapshot,
        "fixture_id": fixture,
        "prediction_context": context,
        "prediction_timestamp": ts,
        "league_id": league,
        "season": 2025,
        "markets": markets or {},
        "home_team": "Home",
        "away_team": "Away",
        "result_goals": total_goals,
        "total_goals": total_goals,
        "actual_result": result,
        "settlement_status": "WON" if won else "LOST",
    }


def _lift_rows():
    """40 home picks (26 right) plus 60 other picks, home base rate 40%."""
    rows = []
    for index in range(40):
        rows.append(
            _row(
                fixture=index + 1,
                snapshot=index + 1,
                won=index < 26,
                result="home_win" if index < 26 else "draw",
                probability=0.65,
            )
        )
    for index in range(60):
        fixture = 100 + index
        result = "home_win" if index < 14 else "away_win"
        rows.append(
            _row(
                fixture=fixture,
                snapshot=fixture,
                selection="draw" if index % 2 == 0 else "away_win",
                won=False,
                result=result,
                probability=0.35,
            )
        )
    return rows


def _easy_market_rows():
    """40 over picks (36 right) and 10 under picks; over base rate 90%."""
    rows = []
    for index in range(40):
        rows.append(
            _row(
                market="over_under",
                selection="over",
                line=2.5,
                fixture=index + 1,
                snapshot=index + 1,
                won=index < 36,
                probability=0.9,
                total_goals=(3, 0) if index < 36 else (1, 0),
                result="home_win",
            )
        )
    for index in range(10):
        fixture = 200 + index
        rows.append(
            _row(
                market="over_under",
                selection="under",
                line=2.5,
                fixture=fixture,
                snapshot=fixture,
                won=False,
                probability=0.7,
                total_goals=(2, 1) if index < 9 else (0, 1),
                result="home_win",
            )
        )
    return rows


def _markets():
    return {
        "match_result": {"home_win": 0.62, "draw": 0.22, "away_win": 0.16},
        "double_chance": {"home_or_draw": 0.84, "away_or_draw": 0.38, "home_or_away": 0.78},
        "btts": {"yes": 0.55, "no": 0.45},
        "over_under": {
            "over_2_5": 0.95,
            "under_2_5": 0.05,
            "over_3_5": 0.4,
            "under_3_5": 0.6,
            "over_1_5": 0.7,
            "under_1_5": 0.3,
            "over_4_5": 0.2,
            "under_4_5": 0.8,
            "over_5_5": 0.1,
            "under_5_5": 0.9,
        },
    }


def test_inventory_marks_only_really_supported_markets_eligible():
    football = mi.market_inventory("football")
    assert football["match_result"]["eligible"] is True
    assert football["over_under"]["eligible"] is True
    assert football["team_goals"]["graded"] is True
    assert football["scoreline"]["eligible"] is False
    assert football["cards"]["eligible"] is False

    basketball = mi.market_inventory("basketball")
    assert basketball["moneyline"]["eligible"] is True
    assert basketball["total_points"]["eligible"] is True
    assert basketball["expected_points"]["eligible"] is False


def test_wilson_interval_brackets_the_observed_rate():
    low, high = mi.wilson_interval(26, 40)
    assert low < 26 / 40 < high
    assert 0.45 < low < 0.55
    assert high < 0.80


def test_confidence_is_insufficient_below_the_sample_threshold():
    rows = _lift_rows()[:10]
    evidence = mi.market_evidence(
        "football", "match_result", "home_win", min_samples=30, rows=rows
    )
    assert evidence["samples"] == 10
    assert evidence["confidence"] == "INSUFFICIENT_DATA"


def test_confidence_rewards_lift_over_base_rate_not_raw_hit_rate():
    evidence = mi.market_evidence(
        "football", "match_result", "home_win", min_samples=30, rows=_lift_rows()
    )
    assert evidence["samples"] == 40
    assert evidence["accuracy"] == pytest.approx(26 / 40)
    assert evidence["baseline_win_rate"] == pytest.approx(0.40)
    assert evidence["lift"] > 0.2
    assert evidence["confidence"] in ("MODERATE", "HIGH")

    easy = mi.market_evidence(
        "football",
        "over_under",
        "over",
        line=2.5,
        min_samples=30,
        rows=_easy_market_rows(),
    )
    # 90% hit rate, but the same 90% is the unconditional base rate: no skill.
    assert easy["accuracy"] == pytest.approx(36 / 40)
    assert easy["baseline_win_rate"] == pytest.approx(0.90)
    assert easy["confidence"] == "LOW"


def test_selector_ignores_a_higher_probability_market_without_evidence():
    rows = _lift_rows() + _easy_market_rows()
    result = mi.select_best_market(
        "football",
        _markets(),
        fixture_id=999,
        evidence_cutoff="2026-12-01T00:00:00+00:00",
        min_samples=30,
        rows=rows,
    )
    assert result["status"] == "SELECTED"
    assert result["market"] == "match_result"
    assert result["selection"] == "home_win"
    assert result["model_probability"] == pytest.approx(0.62)
    assert result["confidence"] in ("MODERATE", "HIGH")
    over = next(
        item for item in result["evaluated"] if item["market"] == "over_under" and item["selection"] == "over" and item["line"] == 2.5
    )
    assert over["confidence"] == "LOW"
    assert over["reason"] == "evidence_lift_below_threshold"


def test_selector_reports_insufficient_data_without_settled_evidence():
    result = mi.select_best_market(
        "football",
        _markets(),
        fixture_id=1,
        evidence_cutoff="2026-12-01T00:00:00+00:00",
        rows=[],
    )
    assert result["status"] == "INSUFFICIENT_DATA"
    assert result["market"] is None
    assert result["selection"] is None
    assert result["reason"] == "no_market_meets_evidence_gate"


def test_selector_returns_no_strong_market_when_evidence_has_no_lift():
    result = mi.select_best_market(
        "football",
        _markets(),
        fixture_id=999,
        evidence_cutoff="2026-12-01T00:00:00+00:00",
        min_samples=30,
        rows=_easy_market_rows(),
    )
    assert result["status"] == "NO_STRONG_MARKET"
    assert result["market"] is None
    assert result["confidence"] == "NO_STRONG_MARKET"


def test_selector_enforces_the_probability_floor():
    markets = _markets()
    markets["match_result"] = {"home_win": 0.40, "draw": 0.35, "away_win": 0.25}
    result = mi.select_best_market(
        "football",
        markets,
        fixture_id=999,
        evidence_cutoff="2026-12-01T00:00:00+00:00",
        min_samples=30,
        rows=_lift_rows(),
    )
    assert result["status"] in ("NO_STRONG_MARKET", "INSUFFICIENT_DATA")
    home = next(
        item for item in result["evaluated"] if item["market"] == "match_result" and item["selection"] == "home_win"
    )
    assert home["reason"] == "probability_below_floor"


def test_evidence_is_strictly_as_of_and_never_uses_the_fixture_itself():
    rows = _lift_rows()
    rows.append(
        _row(
            fixture=999,
            snapshot=9999,
            won=False,
            result="away_win",
            graded_at="2026-12-02T00:00:00+00:00",
            ts="2026-12-02T00:00:00+00:00",
        )
    )
    evidence = mi.market_evidence(
        "football",
        "match_result",
        "home_win",
        before="2026-12-01T00:00:00+00:00",
        exclude_fixture=999,
        min_samples=30,
        rows=rows,
    )
    assert evidence["samples"] == 40
    assert evidence["wins"] == 26

    # A row graded after the decision is not available to that decision.
    future_only = [_row(fixture=5, graded_at="2026-12-02T00:00:00+00:00", ts="2026-11-30T00:00:00+00:00")]
    assert (
        mi.market_evidence(
            "football",
            "match_result",
            "home_win",
            before="2026-12-01T00:00:00+00:00",
            min_samples=1,
            rows=future_only,
        )["samples"]
        == 0
    )


def test_pre_match_and_live_evidence_are_never_combined():
    rows = _lift_rows()
    for row in rows:
        row["prediction_context"] = "LIVE"
    evidence = mi.market_evidence(
        "football", "match_result", "home_win", context="PRE_MATCH", min_samples=1, rows=rows
    )
    assert evidence["samples"] == 0
    assert evidence["confidence"] == "INSUFFICIENT_DATA"


def test_competition_scope_is_used_only_with_enough_evidence(monkeypatch):
    monkeypatch.setattr(mi, "COMPETITION_MIN_SAMPLES", 30)
    rows = _lift_rows()
    small = mi.market_evidence(
        "football",
        "match_result",
        "home_win",
        league_id=88,
        min_samples=50,
        rows=rows,
    )
    assert small["scope"] == "sport"

    scoped = mi.market_evidence(
        "football",
        "match_result",
        "home_win",
        league_id=39,
        min_samples=5,
        rows=rows,
    )
    assert scoped["scope"] == "competition"


def test_value_is_only_reported_with_fresh_odds():
    rows = _lift_rows()
    fresh = {
        "match_result": {
            "home_win": {
                "odds": 2.0,
                "implied_probability": 0.5,
                "edge": 0.12,
                "ev": 0.24,
                "odds_status": "AVAILABLE",
            }
        }
    }
    result = mi.select_best_market(
        "football",
        _markets(),
        fixture_id=999,
        evidence_cutoff="2026-12-01T00:00:00+00:00",
        min_samples=30,
        rows=rows,
        market_analysis=fresh,
    )
    assert result["market"] == "match_result"
    assert result["value"]["odds_status"] == "AVAILABLE"
    assert result["value"]["ev"] == pytest.approx(0.24)

    stale = {"match_result": {"home_win": {"odds": 2.0, "odds_status": "STALE"}}}
    result = mi.select_best_market(
        "football",
        _markets(),
        fixture_id=999,
        evidence_cutoff="2026-12-01T00:00:00+00:00",
        min_samples=30,
        rows=rows,
        market_analysis=stale,
    )
    assert result["value"]["ev"] is None
    assert result["value"]["odds_status"] == "STALE"


def test_snapshot_persists_selector_evidence_immutably():
    import storage

    selection = {
        "selector_version": mi.SELECTOR_VERSION,
        "status": "SELECTED",
        "market": "match_result",
        "selection": "home_win",
        "model_probability": 0.62,
        "confidence": "MODERATE",
    }
    for attempt in (1, 2):
        snapshot_id = storage.save_prediction_snapshot(
            fixture_id=4242,
            prediction_timestamp="2026-12-01T00:00:00+00:00",
            sport="football",
            league_id=39,
            season=2025,
            markets={"match_result": {"home_win": 0.62, "draw": 0.22, "away_win": 0.16}},
            confidence={"label": "Moderate"},
            market_selection=selection,
            prediction_record={"market_selection": selection},
            idempotency_key="fixture-4242-prematch",
        )
        first = snapshot_id if attempt == 1 else first
    assert first is not None

    snapshots = storage.get_prediction_snapshots(fixture_id=4242, sport="football")
    assert len(snapshots) == 1
    stored = snapshots[0]["confidence"]["market_selection"]
    assert stored["market"] == "match_result"
    assert stored["confidence"] == "MODERATE"
    assert snapshots[0]["confidence"]["label"] == "Moderate"


def test_concise_reply_shows_market_probability_and_historical_confidence():
    prediction = {
        "prediction_record": {
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "market_selection": {
                "status": "SELECTED",
                "market_label": "1X2 — Match Result",
                "selection_label": "Arsenal Win",
                "model_probability": 0.62,
                "confidence": "MODERATE",
                "evidence": {"accuracy": 0.65, "samples": 40, "accuracy_ci95": [0.497, 0.78]},
            },
        }
    }
    message = telegram_bot.format_prediction_concise(prediction)
    assert message.splitlines() == [
        "Fixture: Arsenal vs Chelsea",
        "Best Market: 1X2 — Match Result",
        "Selection: Arsenal Win",
        "Model probability: 62% for this fixture",
        "Historical market accuracy: 65.0% on 40 settled examples (95% CI 50%–78%)",
        "Confidence: MODERATE",
    ]


def test_concise_reply_says_no_strong_market_without_inventing_a_pick():
    prediction = {
        "prediction_record": {
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "market_selection": {
                "status": "INSUFFICIENT_DATA",
                "reason": "no_market_meets_evidence_gate",
            },
        }
    }
    message = telegram_bot.format_prediction_concise(prediction)
    assert "Best Market: NO STRONG MARKET" in message
    assert "Confidence: INSUFFICIENT_DATA" in message
    assert "Selection: —" in message


def test_detailed_reply_keeps_the_full_breakdown():
    prediction = {
        "prediction_record": {
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "league_name": "Premier League",
            "quality_gate": "SIGNAL",
            "raw_probabilities": {"match_result": {"home_win": 0.62, "draw": 0.22, "away_win": 0.16}},
            "market_selection": {
                "status": "SELECTED",
                "market_label": "1X2 — Match Result",
                "selection_label": "Arsenal Win",
                "model_probability": 0.62,
                "confidence": "MODERATE",
                "selector_version": mi.SELECTOR_VERSION,
                "evidence": {
                    "accuracy": 0.65,
                    "wins": 26,
                    "losses": 14,
                    "samples": 40,
                    "accuracy_ci95": [0.497, 0.78],
                    "baseline_win_rate": 0.40,
                    "lift": 0.25,
                    "expected_calibration_error": 0.05,
                    "scope": "sport",
                    "prediction_context": "PRE_MATCH",
                },
            },
        }
    }
    detailed = telegram_bot.format_prediction_contract_telegram(prediction)
    assert "Quality Gate" in detailed
    assert "Historical Confidence:* MODERATE" in detailed
    assert "Historical Accuracy:* 65.0%" in detailed
    assert "Lift vs Base Rate" in detailed
    assert "market_intelligence.v1" in detailed


def test_football_line_totals_and_team_goals_are_gradeable():
    import live_lifecycle
    import market_grading

    markets = {
        "over_under": {"over_2_5": 0.71, "under_2_5": 0.29, "over_1_5": 0.85, "under_1_5": 0.15},
        "team_goals": {
            "home_over_1_5": 0.44,
            "home_under_1_5": 0.56,
            "away_over_0_5": 0.78,
            "away_under_0_5": 0.22,
        },
    }
    over = live_lifecycle._predicted_selection(markets, "over_under")
    assert over == {"selection": "over", "probability": 0.85, "line": 1.5}

    team = live_lifecycle._predicted_selection(markets, "team_goals")
    assert team["selection"] == "away_over_0_5"
    assert team["line"] == 0.5

    graded = {"goal_markets": market_grading.grade_goal_markets(3, 1)}
    assert live_lifecycle._settle_football("over_under", "over", graded, 1.5) is True
    assert live_lifecycle._settle_football("team_goals", "away_over_0_5", graded, 0.5) is True
    assert live_lifecycle._settle_football("team_goals", "home_over_1_5", graded, 1.5) is True


def _historical_record(*, sport="basketball", market="moneyline", source_provenance=None, model_version="prod-model", feature_version="prod-features"):
    return {
        "sport": sport,
        "market": market,
        "actual_outcome": {"won": True, "outcome": "home_win" if sport == "football" else "home"},
        "settlement_status": "WON",
        "model_version": model_version,
        "feature_version": feature_version,
        "settlement_policy_version": "policy-v1",
        "decision_timestamp": "2025-01-02T00:00:00+00:00",
        "training_cutoff": "2025-01-02T00:00:00+00:00",
        "probabilities": {"home_win": 0.6},
        "selection": "home_win",
        "logical_fixture_key": "fixture-1",
        "source_provenance": source_provenance,
    }


def test_basketball_candidate_family_is_rejected_from_live_evidence():
    record = _historical_record(
        source_provenance={"model_family": "candidate_training", "model_version": "prod-model", "feature_version": "prod-features"}
    )
    assert mi._historical_simulation_record_to_market_row(
        record, "basketball", "moneyline", model_version="prod-model", feature_version="prod-features", settlement_policy_version="policy-v1"
    ) is None


def test_basketball_candidate_family_is_rejected_even_when_versions_are_spoofed():
    record = _historical_record(
        source_provenance={"model_family": "candidate_training", "model_version": "prod-model", "feature_version": "prod-features"},
        model_version="prod-model",
        feature_version="prod-features",
    )
    assert mi._historical_simulation_record_to_market_row(
        record, "basketball", "moneyline", model_version="prod-model", feature_version="prod-features", settlement_policy_version="policy-v1"
    ) is None


def test_basketball_missing_or_unknown_model_family_fails_closed():
    for provenance in (None, "not-a-dict", {}, {"model_family": None}, {"model_family": ""}, {"model_family": "unknown_family"}):
        record = _historical_record(source_provenance=provenance)
        assert mi._historical_simulation_record_to_market_row(
            record, "basketball", "moneyline", model_version="prod-model", feature_version="prod-features", settlement_policy_version="policy-v1"
        ) is None


def test_basketball_genuine_production_family_remains_accepted():
    record = _historical_record(
        source_provenance={"model_family": "production", "model_version": "prod-model", "feature_version": "prod-features"}
    )
    row = mi._historical_simulation_record_to_market_row(
        record, "basketball", "moneyline", model_version="prod-model", feature_version="prod-features", settlement_policy_version="policy-v1"
    )
    assert row is not None
    assert row["sport"] == "basketball"


def test_football_live_evidence_behavior_is_unchanged_without_model_family():
    record = _historical_record(
        sport="football",
        market="match_result",
        source_provenance=None,
    )
    record["actual_outcome"] = {"won": True, "outcome": "home_win"}
    row = mi._historical_simulation_record_to_market_row(
        record, "football", "match_result", model_version="prod-model", feature_version="prod-features", settlement_policy_version="policy-v1"
    )
    assert row is not None
    assert row["sport"] == "football"


def test_exclusive_training_cutoff_equality_is_accepted():
    record = _historical_record(
        source_provenance={"model_family": "production"}
    )
    row = mi._historical_simulation_record_to_market_row(
        record, "basketball", "moneyline", model_version="prod-model", feature_version="prod-features", settlement_policy_version="policy-v1"
    )
    assert row is not None


def test_training_cutoff_later_than_decision_is_rejected():
    record = _historical_record(
        source_provenance={"model_family": "production"}
    )
    record["training_cutoff"] = "2025-01-02T01:00:00+00:00"
    assert mi._historical_simulation_record_to_market_row(
        record, "basketball", "moneyline", model_version="prod-model", feature_version="prod-features", settlement_policy_version="policy-v1"
    ) is None


def test_decision_before_cutoff_remains_strict():
    rows = [_row(fixture=1, ts="2026-12-01T00:00:00+00:00", graded_at="2026-12-01T00:00:00+00:00")]
    evidence = mi.market_evidence(
        "football", "match_result", "home_win", before="2026-12-01T00:00:00+00:00", min_samples=1, rows=rows
    )
    assert evidence["samples"] == 0


# ---------------------------------------------------------------------------
# Market label formatting
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("selection", "line", "expected"),
    [
        ("home_win", None, "Arsenal Win"),
        ("away_win", None, "Chelsea Win"),
        ("draw", None, "Draw"),
        ("home_or_draw", None, "Arsenal or Draw"),
        ("away_or_draw", None, "Chelsea or Draw"),
        ("home_or_away", None, "Home or Away (No Draw)"),
        ("yes", None, "Yes"),
        ("no", None, "No"),
        ("over", 2.5, "Over 2.5"),
        ("under", 3.5, "Under 3.5"),
        ("home_over_0_5", 0.5, "Home Over 0.5"),
        ("home_under_2_5", 2.5, "Home Under 2.5"),
        ("away_over_1_5", 1.5, "Away Over 1.5"),
        ("away_under_2_5", 2.5, "Away Under 2.5"),
        ("over_2_5", None, "Over 2.5"),
        ("under_3_5", None, "Under 3.5"),
        ("home_under_2_5", None, "Home Under 2.5"),
    ],
)
def test_selection_labels_are_rendered_once_with_a_single_line(selection, line, expected):
    label = mi._selection_label(selection, line, "Arsenal", "Chelsea")
    assert label == expected
    # A line is a decimal number, never spaced digits followed by the line again.
    assert " 2 5" not in label


def test_team_goal_candidates_carry_a_clean_label():
    candidates = mi.extract_candidates(
        "football",
        {"team_goals": {"home_under_2_5": 0.44, "away_over_0_5": 0.71}},
        home_team="Arsenal",
        away_team="Chelsea",
    )
    labels = {candidate["selection"]: candidate["label"] for candidate in candidates}
    assert labels["home_under_2_5"] == "Home Under 2.5"
    assert labels["away_over_0_5"] == "Away Over 0.5"
