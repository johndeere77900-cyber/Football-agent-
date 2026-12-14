"""Regression tests for the explicit basketball total line.

A historical replay settles a total-points market against a line it chooses. The
predictor must use that exact line for its over/under probability and report it
in the returned market, otherwise the replay would settle against a number the
model never used.
"""

from __future__ import annotations

import pytest

import basketball_model
import historical_basketball_features

LEAGUE = 12
SEASON = 2024
KICKOFF = "2025-01-13T00:00:00+00:00"
_DEFAULT = object()


def _game(game_id, kickoff, home, away, home_points=0, away_points=0):
    return {
        "id": game_id,
        "date": kickoff,
        "league": {"id": LEAGUE, "season": SEASON, "name": "NBA"},
        "teams": {
            "home": {"id": home, "name": f"Team {home}"},
            "away": {"id": away, "name": f"Team {away}"},
        },
        "scores": {
            "home": {"total": home_points},
            "away": {"total": away_points},
        },
        "status": {"short": "FT"},
    }


def _history():
    return [
        _game(1001, "2025-01-01T00:00:00+00:00", 1, 3, 101, 90),
        _game(1002, "2025-01-02T00:00:00+00:00", 2, 3, 99, 95),
        _game(1003, "2025-01-03T00:00:00+00:00", 3, 1, 88, 102),
        _game(1004, "2025-01-04T00:00:00+00:00", 3, 2, 91, 97),
        _game(1005, "2025-01-05T00:00:00+00:00", 1, 4, 110, 100),
        _game(1006, "2025-01-06T00:00:00+00:00", 2, 4, 105, 98),
        _game(1007, "2025-01-07T00:00:00+00:00", 4, 1, 95, 99),
        _game(1008, "2025-01-08T00:00:00+00:00", 4, 2, 100, 101),
        _game(1009, "2025-01-09T00:00:00+00:00", 1, 2, 108, 104),
        _game(1010, "2025-01-10T00:00:00+00:00", 2, 1, 99, 111),
        _game(1011, "2025-01-11T00:00:00+00:00", 1, 3, 115, 100),
        _game(1012, "2025-01-12T00:00:00+00:00", 2, 4, 102, 96),
    ]


def _predict(total_line=_DEFAULT):
    games = _history()
    game = _game(2001, KICKOFF, 1, 2)
    home_stats = historical_basketball_features.reconstruct_basketball_team_stats(
        games, 1, KICKOFF
    )
    away_stats = historical_basketball_features.reconstruct_basketball_team_stats(
        games, 2, KICKOFF
    )
    assert home_stats is not None and away_stats is not None
    kwargs = {
        "home_stats_override": home_stats,
        "away_stats_override": away_stats,
        "calibrator": None,
        "data_cutoff_timestamp": KICKOFF,
        "prediction_timestamp": KICKOFF,
        "model_artifact": None,
    }
    if total_line is not _DEFAULT:
        kwargs["total_line"] = total_line
    return basketball_model.predict_game(game, **kwargs)


def test_default_callers_keep_the_existing_default_line():
    prediction = _predict()
    assert prediction["raw_probabilities"]["total_points"]["line"] == basketball_model.TOTAL_LINE
    assert prediction["markets"]["total_points"]["line"] == basketball_model.TOTAL_LINE
    assert prediction["model_inputs"]["total_line"] == basketball_model.TOTAL_LINE


def test_custom_line_changes_the_probability_and_is_reported():
    default = _predict()
    low = _predict(190.0)
    high = _predict(260.0)

    low_over = low["raw_probabilities"]["total_points"]["over"]
    default_over = default["raw_probabilities"]["total_points"]["over"]
    high_over = high["raw_probabilities"]["total_points"]["over"]
    assert low_over > default_over > high_over

    for prediction, line in ((low, 190.0), (high, 260.0)):
        market = prediction["raw_probabilities"]["total_points"]
        assert market["line"] == line
        assert prediction["markets"]["total_points"]["line"] == line
        assert prediction["model_inputs"]["total_line"] == line
        assert market["over"] + market["under"] == pytest.approx(1.0)


def test_custom_line_is_not_replaced_by_the_global_constant():
    prediction = _predict(199.5)
    # If the constant leaked back in, the probability would equal the default
    # prediction's probability rather than the one for 199.5.
    default = _predict()
    over = prediction["raw_probabilities"]["total_points"]["over"]
    assert over != default["raw_probabilities"]["total_points"]["over"]
    assert prediction["raw_probabilities"]["total_points"]["line"] == 199.5


@pytest.mark.parametrize("line", [0, -12.5, float("nan"), float("inf"), True])
def test_invalid_lines_fail_clearly(line):
    with pytest.raises(ValueError):
        _predict(line)
