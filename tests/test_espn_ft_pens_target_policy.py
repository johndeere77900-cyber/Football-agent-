from __future__ import annotations

import historical_match_policy
import historical_target_policy


def _row(status="FT-Pens", home_goals=2, away_goals=1):
    return {
        "fixture_id": 1,
        "source": "espn_scoreboard",
        "league_id": 1,
        "season": 2022,
        "kickoff_at": "2022-12-18T15:00:00+00:00",
        "status_short": status,
        "home_team": "Home",
        "away_team": "Away",
        "home_goals": home_goals,
        "away_goals": away_goals,
    }


def _raw_with_breakdown(fulltime=(1, 1), goals=(2, 1)):
    return {
        "goals": {"home": goals[0], "away": goals[1]},
        "score": {
            "fulltime": {"home": fulltime[0], "away": fulltime[1]},
        },
    }


def test_ft_pens_no_breakdown_excludes_regulation_target():
    row = _row()
    raw = {"goals": {"home": 2, "away": 1}}
    targets = historical_target_policy.build_targets(row, "football", raw)
    assert targets["match_result"] is None
    assert targets["double_chance"] is None
    assert targets["regulation_home_score"] is None
    assert targets["regulation_away_score"] is None
    assert targets["target_status"] == "REGULATION_UNAVAILABLE"
    assert targets["target_notes"] == ["REGULATION_SCORE_UNAVAILABLE"]
    assert targets["total_goals"] == 3
    assert targets["full_home_score"] == 2
    assert targets["full_away_score"] == 1


def test_ft_pens_with_verifiable_breakdown():
    row = _row()
    raw = _raw_with_breakdown(fulltime=(1, 1), goals=(2, 1))
    targets = historical_target_policy.build_targets(row, "football", raw)
    assert targets["match_result"] == "draw"
    assert targets["regulation_home_score"] == 1
    assert targets["regulation_away_score"] == 1
    assert targets["total_goals"] == 3
    assert targets["full_home_score"] == 2
    assert targets["full_away_score"] == 1


def test_ft_pens_no_invented_regulation_target_in_fitting_scores():
    row = _row()
    frozen = {
        "status_short": "FT-Pens",
        "home_score": 2,
        "away_score": 1,
        "regulation_home_score": None,
        "regulation_away_score": None,
        "targets": {"regulation_home_score": None, "regulation_away_score": None},
    }
    assert historical_target_policy.fitting_scores(frozen, "regulation", "football") is None


def test_existing_aet_and_pen_behaviour_preserved():
    row = _row(status="PEN", home_goals=2, away_goals=1)
    raw = {"goals": {"home": 2, "away": 1}}
    targets = historical_target_policy.build_targets(row, "football", raw)
    assert targets["match_result"] is None
    assert targets["target_status"] == "REGULATION_UNAVAILABLE"

    row2 = _row(status="AET", home_goals=2, away_goals=1)
    raw2 = _raw_with_breakdown(fulltime=(0, 0), goals=(2, 1))
    targets2 = historical_target_policy.build_targets(row2, "football", raw2)
    assert targets2["match_result"] == "draw"
    assert targets2["regulation_home_score"] == 0


def test_ordinary_ft_unchanged():
    row = _row(status="FT", home_goals=2, away_goals=1)
    raw = {"goals": {"home": 2, "away": 1}}
    targets = historical_target_policy.build_targets(row, "football", raw)
    assert targets["match_result"] == "home_win"
    assert targets["regulation_home_score"] == 2
    assert targets["total_goals"] == 3


def test_historical_match_policy_ft_pens_no_fallback():
    fixture_no_breakdown = {
        "fixture": {"status": {"short": "FT-Pens"}},
        "goals": {"home": 2, "away": 1},
    }
    assert historical_match_policy.get_regulation_goals(fixture_no_breakdown) is None

    fixture_breakdown = {
        "fixture": {"status": {"short": "FT-Pens"}},
        "goals": {"home": 2, "away": 1},
        "score": {"fulltime": {"home": 1, "away": 1}},
    }
    assert historical_match_policy.get_regulation_goals(fixture_breakdown) == (1, 1)