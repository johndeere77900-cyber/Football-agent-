"""Checks for ranking qualifying selections across all fixtures and markets.

Every evidence number here is synthetic and explicitly constructed. These tests
prove the ordering and counting rules, not the accuracy of any market.
"""

import pytest

import market_intelligence as mi
import telegram_bot


def _decision(
    *,
    fixture,
    market="match_result",
    selection="home_win",
    probability=0.6,
    grade="HIGH",
    lift_low=0.12,
    accuracy=0.65,
    ci_low=0.50,
    samples=40,
    sport="football",
    home="Home",
    away="Away",
    status="SELECTED",
    line=None,
    **extra,
):
    evidence = {
        "confidence": grade,
        "samples": samples,
        "accuracy": accuracy,
        "accuracy_ci95": [ci_low, min(1.0, ci_low + 0.3)],
        "baseline_win_rate": 0.4,
        "lift": accuracy - 0.4,
        "lift_wilson_low": lift_low,
        "expected_calibration_error": 0.05,
        "scope": "sport",
    }
    decision = {
        "sport": sport,
        "status": status,
        "fixture_id": fixture,
        "home_team": home,
        "away_team": away,
        "market": market,
        "market_label": "1X2 — Match Result",
        "selection": selection,
        "selection_label": selection.replace("_", " ").title(),
        "line": line,
        "model_probability": probability,
        "confidence": grade,
        "evidence": evidence,
        "evidence_cutoff": "2026-11-02T00:00:00+00:00",
    }
    decision.update(extra)
    return decision


def _abstention(fixture, status="NO_STRONG_MARKET", **extra):
    decision = {
        "sport": "football",
        "status": status,
        "fixture_id": fixture,
        "market": None,
        "selection": None,
        "model_probability": None,
        "evidence": None,
        "abstention_detail": {"evidence_lift_below_threshold": 4},
    }
    decision.update(extra)
    return decision


# --- ordering -------------------------------------------------------------


def test_ranks_across_fixtures_by_evidence_not_probability():
    """A stronger lift from another fixture outranks a bigger probability."""
    ranking = mi.rank_selections(
        [
            _decision(fixture=1, probability=0.55, lift_low=0.12),
            _decision(fixture=2, probability=0.95, lift_low=0.05, grade="MODERATE"),
        ]
    )
    assert [pick["fixture_id"] for pick in ranking["ranked"]] == [1, 2]
    assert ranking["ranked"][0]["rank"] == 1
    assert ranking["ranked"][0]["probability"] == 0.55


def test_grade_tier_outranks_lift():
    ranking = mi.rank_selections(
        [
            _decision(fixture=1, grade="MODERATE", lift_low=0.30),
            _decision(fixture=2, grade="HIGH", lift_low=0.11),
        ]
    )
    assert [pick["fixture_id"] for pick in ranking["ranked"]] == [2, 1]


def test_probability_is_only_the_last_tie_break():
    ranking = mi.rank_selections(
        [
            _decision(fixture=1, probability=0.52),
            _decision(fixture=2, probability=0.88),
        ]
    )
    assert [pick["fixture_id"] for pick in ranking["ranked"]] == [2, 1]


def test_ranks_different_markets_of_different_fixtures_together():
    ranking = mi.rank_selections(
        [
            _decision(fixture=1, market="match_result", selection="home_win", lift_low=0.14),
            _decision(
                fixture=2,
                market="over_under",
                selection="over",
                line=2.5,
                probability=0.93,
                lift_low=0.04,
                grade="MODERATE",
            ),
            _decision(
                fixture=3,
                market="btts",
                selection="yes",
                lift_low=0.09,
            ),
        ]
    )
    assert [pick["fixture_id"] for pick in ranking["ranked"]] == [1, 3, 2]
    assert {pick["market"] for pick in ranking["ranked"]} == {"match_result", "over_under", "btts"}


def test_basketball_selections_are_ranked_and_keep_their_sport():
    ranking = mi.rank_selections(
        [
            _decision(fixture="nba-1", sport="basketball", market="moneyline", lift_low=0.15),
            _decision(fixture="fb-1", market="match_result", lift_low=0.12),
        ]
    )
    assert [pick["sport"] for pick in ranking["ranked"]] == ["basketball", "football"]


# --- duplicates -----------------------------------------------------------


def test_duplicate_selection_is_removed_once():
    ranking = mi.rank_selections(
        [
            _decision(fixture=1, lift_low=0.10),
            _decision(fixture=1, lift_low=0.10),
        ]
    )
    assert len(ranking["ranked"]) == 1
    assert ranking["duplicates_removed"]["duplicate_selection"] == 1


def test_duplicate_fixture_market_keeps_the_stronger_selection():
    ranking = mi.rank_selections(
        [
            _decision(fixture=1, selection="home_win", lift_low=0.04, grade="MODERATE"),
            _decision(fixture=1, selection="away_win", lift_low=0.20),
        ]
    )
    assert len(ranking["ranked"]) == 1
    assert ranking["ranked"][0]["selection"] == "away_win"
    assert ranking["duplicates_removed"]["duplicate_fixture_market"] == 1


def test_two_markets_on_one_fixture_are_not_a_duplicate():
    ranking = mi.rank_selections(
        [
            _decision(fixture=1, market="match_result", selection="home_win"),
            _decision(fixture=1, market="over_under", selection="over", line=2.5),
        ]
    )
    assert len(ranking["ranked"]) == 2
    assert sum(ranking["duplicates_removed"].values()) == 0


# --- limits and population honesty ---------------------------------------


def test_explicit_limit_truncates_and_says_so():
    ranking = mi.rank_selections(
        [_decision(fixture=index, lift_low=0.10 + index / 100) for index in range(1, 6)],
        limit=2,
    )
    assert ranking["returned"] == 2
    assert ranking["total_ranked"] == 5
    assert ranking["truncated"] is True
    assert [pick["fixture_id"] for pick in ranking["ranked"]] == [5, 4]


def test_unrestricted_request_returns_every_qualifying_selection():
    ranking = mi.rank_selections(
        [_decision(fixture=index) for index in range(1, 21)],
        limit=None,
    )
    assert ranking["returned"] == 20
    assert ranking["truncated"] is False
    assert ranking["status"] == "RANKED"


def test_population_count_includes_abstentions_and_reasons():
    ranking = mi.rank_selections(
        [
            _decision(fixture=1),
            _abstention(2),
            _abstention(3, status="INSUFFICIENT_DATA"),
            _abstention(4, status="EVIDENCE_ERROR"),
        ]
    )
    assert ranking["fixtures_considered"] == 4
    assert ranking["selectable_decisions"] == 1
    assert ranking["status_counts"]["SELECTED"] == 1
    assert ranking["status_counts"]["NO_STRONG_MARKET"] == 1
    assert ranking["rejected"]["evidence_lift_below_threshold"] == 12


def test_nothing_qualifies_is_reported_not_invented():
    ranking = mi.rank_selections([_abstention(1), _abstention(2)])
    assert ranking["status"] == "NO_QUALIFYING_SELECTION"
    assert ranking["ranked"] == []
    assert ranking["total_ranked"] == 0


def test_selected_without_rankable_grade_is_not_promoted():
    decision = _decision(fixture=1, grade="LOW")
    ranking = mi.rank_selections([decision])
    assert ranking["ranked"] == []
    assert ranking["rejected"]["evidence_grade_not_rankable"] == 1


def test_selected_below_probability_floor_is_not_promoted():
    ranking = mi.rank_selections([_decision(fixture=1, probability=0.30)])
    assert ranking["ranked"] == []
    assert ranking["rejected"]["probability_below_floor"] == 1


# --- real selector integration -------------------------------------------


def _row(
    *,
    fixture,
    market="match_result",
    selection="home_win",
    probability=0.6,
    line=None,
    won=True,
    result="home_win",
    total_goals=(2, 1),
):
    return {
        "sport": "football",
        "market": market,
        "selection": selection,
        "probability": probability,
        "line": line,
        "graded_at": "2026-11-01T03:00:00+00:00",
        "snapshot_id": fixture,
        "fixture_id": fixture,
        "prediction_context": "PRE_MATCH",
        "prediction_timestamp": "2026-11-01T00:00:00+00:00",
        "league_id": 39,
        "season": 2025,
        "markets": {},
        "home_team": "Home",
        "away_team": "Away",
        "result_goals": total_goals,
        "total_goals": total_goals,
        "actual_result": result,
        "settlement_status": "WON" if won else "LOST",
    }


def _strong_home_rows():
    """40 home wins (26 right) and 60 other picks; home base rate 40%."""
    rows = []
    for index in range(40):
        rows.append(
            _row(
                fixture=index + 1,
                won=index < 26,
                result="home_win" if index < 26 else "draw",
                probability=0.65,
            )
        )
    for index in range(60):
        fixture = 100 + index
        rows.append(
            _row(
                fixture=fixture,
                selection="draw" if index % 2 == 0 else "away_win",
                won=False,
                result="home_win" if index < 14 else "away_win",
                probability=0.35,
            )
        )
    return rows


def _markets(probability=0.62):
    return {
        "match_result": {"home_win": probability, "draw": 0.2, "away_win": 1 - probability - 0.2},
        "double_chance": {"home_or_draw": probability + 0.2, "away_or_draw": 0.4, "home_or_away": 0.8},
        "btts": {"yes": 0.5, "no": 0.5},
        "over_under": {"over_2_5": 0.6, "under_2_5": 0.4},
    }


def test_global_pick_ranking_ranks_one_pick_per_fixture_over_real_evidence():
    rows = _strong_home_rows()
    ranking = mi.global_pick_ranking(
        [
            {
                "sport": "football",
                "fixture_id": 5001,
                "markets": _markets(0.62),
                "evidence_cutoff": "2026-11-02T00:00:00+00:00",
                "home_team": "Alpha",
                "away_team": "Beta",
            },
            {
                "sport": "football",
                "fixture_id": 5002,
                "markets": _markets(0.90),
                "evidence_cutoff": "2026-11-02T00:00:00+00:00",
                "home_team": "Gamma",
                "away_team": "Delta",
            },
        ],
        rows=rows,
    )
    assert ranking["population"]["fixtures"] == 2
    assert ranking["fixtures_considered"] == 2
    assert ranking["status_counts"]["SELECTED"] == 2
    # Only the single strongest pick of each fixture is ranked.
    assert len(ranking["ranked"]) == 2
    assert {pick["fixture_id"] for pick in ranking["ranked"]} == {5001, 5002}
    keys = [pick["rank_key"] for pick in ranking["ranked"]]
    assert keys == sorted(keys, reverse=True)
    alphas = [pick for pick in ranking["ranked"] if pick["fixture_id"] == 5001]
    assert alphas and alphas[0]["samples"] >= mi.MIN_SAMPLES
    # Every ranked pick is the strongest market of its own fixture and carries
    # the evidence that justified it, never a bare probability.
    for pick in ranking["ranked"]:
        assert pick["confidence"] in mi.RANKABLE_GRADES
        assert pick["rank_key"][0] >= 1.0
        assert pick["probability"] is not None


def test_global_pick_ranking_reuses_a_stored_selection_without_recomputing():
    stored = _decision(fixture=77, probability=0.61, lift_low=0.13)
    ranking = mi.global_pick_ranking(
        [
            {
                "sport": "football",
                "fixture_id": 77,
                "markets": {},
                "market_selection": stored,
            }
        ]
    )
    assert ranking["ranked"][0]["fixture_id"] == 77
    assert ranking["ranked"][0]["lift_wilson_low"] == pytest.approx(0.13)
    assert ranking["status_counts"]["SELECTED"] == 1


def test_global_pick_ranking_reports_an_abstaining_fixture_in_the_population():
    rows = _strong_home_rows()
    ranking = mi.global_pick_ranking(
        [
            {
                "sport": "football",
                "fixture_id": 9001,
                "markets": _markets(0.62),
                "evidence_cutoff": "2026-11-02T00:00:00+00:00",
            },
            {
                # No decision timestamp: the gate must abstain, never guess.
                "sport": "football",
                "fixture_id": 9002,
                "markets": _markets(0.62),
            },
        ],
        rows=rows,
    )
    assert ranking["fixtures_considered"] == 2
    assert ranking["status_counts"]["METADATA_MISSING"] == 1
    assert [pick["fixture_id"] for pick in ranking["ranked"]] == [9001]


def test_predict_path_ranking_uses_the_selections_stored_with_each_fixture():
    results = [
        {
            "prediction": {
                "fixture_id": 1,
                "home_team": "Alpha",
                "away_team": "Beta",
                "kickoff_at": "2026-12-12T18:00:00+00:00",
                "market_selection": _decision(fixture=1, home="Alpha", away="Beta", lift_low=0.14),
            }
        },
        {
            "prediction": {
                "fixture_id": 2,
                "home_team": "Gamma",
                "away_team": "Delta",
                "kickoff_at": "2026-12-12T20:00:00+00:00",
                "market_selection": _abstention(2),
            }
        },
    ]
    ranking = telegram_bot._global_ranking_for("football", results)
    assert ranking["fixtures_considered"] == 2
    assert [pick["fixture_id"] for pick in ranking["ranked"]] == [1]
    assert ranking["ranked"][0]["home_team"] == "Alpha"
    text = telegram_bot._global_ranking_text(ranking)
    assert "Alpha vs Beta" in text
    assert "Gamma vs Delta" not in text


# --- evidence integrity ---------------------------------------------------


def test_data_integrity_detects_an_orphaned_ledger_row():
    import sqlite3

    import config
    import lifecycle_storage

    lifecycle_storage.ensure_schema()
    conn = sqlite3.connect(config.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO prediction_grading_ledger "
            "(snapshot_id, sport, market, settlement_status, graded_at, grading_key) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (999, "football", "match_result", "WON", "2026-11-01T00:00:00+00:00", "orphan-1"),
        )
        conn.commit()
    finally:
        conn.close()

    integrity = mi.data_integrity([])
    assert integrity["status"] == "OK"
    assert integrity["ledger_rows"] == 1
    assert integrity["ledger_rows_without_snapshot"] == 1
    assert integrity["settled_rows_loaded"] == 0


# --- Telegram rendering ---------------------------------------------------


def test_ranking_text_lists_every_rank_and_the_counts():
    ranking = mi.rank_selections(
        [
            _decision(fixture=1, home="Alpha", away="Beta", lift_low=0.15),
            _decision(fixture=2, home="Gamma", away="Delta", lift_low=0.05, grade="MODERATE"),
        ]
    )
    text = telegram_bot._global_ranking_text(ranking)
    assert "Alpha vs Beta" in text
    assert text.index("Alpha vs Beta") < text.index("Gamma vs Delta")
    assert "Ranked 2 of 2 qualifying selections" in text
    assert "2 fixtures" in text


def test_ranking_text_states_truncation_and_duplicates():
    ranking = mi.rank_selections(
        [_decision(fixture=index) for index in range(1, 4)] + [_decision(fixture=1)],
        limit=1,
    )
    text = telegram_bot._global_ranking_text(ranking)
    assert "Ranked 1 of 3 qualifying selections" in text
    assert "duplicate record(s) removed" in text
    assert "requested limit truncated" in text


def test_ranking_text_says_when_nothing_qualifies():
    text = telegram_bot._global_ranking_text(mi.rank_selections([_abstention(1)]))
    assert "none of the 1 evaluated fixtures produced a selection" in text
    assert "evidence_lift_below_threshold" in text
