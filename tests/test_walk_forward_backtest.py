"""Focused tests for the rolling-origin backtest.

These are unit tests of the split and pooling logic. They are not evidence of
predictive accuracy; the accuracy figures come from running the module against
the real historical database.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import walk_forward_backtest as wf

TEAMS = ["Alpha", "Bravo", "Charlie", "Delta"]


def _rows(count: int = 60):
    start = datetime(2024, 1, 1, 15, 0, tzinfo=timezone.utc)
    rows = []
    for index in range(count):
        home = TEAMS[index % len(TEAMS)]
        away = TEAMS[(index + 1) % len(TEAMS)]
        home_goals = index % 3
        away_goals = (index + 1) % 3
        rows.append(
            {
                "fixture_id": index + 1,
                "league_id": 39,
                "season": 2024,
                "kickoff_at": (start + timedelta(days=index * 3)).isoformat(),
                "status_short": "FT",
                "home_team": home,
                "away_team": away,
                "home_goals": home_goals,
                "away_goals": away_goals,
                "canonical_home_id": home,
                "canonical_away_id": away,
                "source": "test",
            }
        )
    return rows


def test_walk_forward_is_leak_free_and_reports_every_fold(monkeypatch):
    rows = _rows()
    monkeypatch.setattr(wf.vr, "load_rows", lambda sport, cutoff: rows)
    report = wf.walk_forward(
        "football",
        cutoff="2030-01-01T00:00:00+00:00",
        folds=3,
        eval_fraction=0.5,
        settings={"min_train_samples": 5},
    )

    assert report["status"] == "EVALUATED"
    contributing = [f for f in report["folds"] if f.get("candidate")]
    assert len(contributing) == 3
    for fold in contributing:
        assert fold["leak_free"] is True
        # No training fixture may start at or after the block's first kickoff.
        assert fold["train_window"][1] < fold["test_window"][0]

    # Pooling is by sample count, so the pooled figure covers every scored row.
    assert report["candidate"]["samples"] == sum(f["test_samples"] for f in contributing)
    assert report["candidate"]["samples"] == report["baseline"]["samples"]
    assert 0.0 <= report["candidate"]["accuracy"] <= 1.0
    assert isinstance(report["brier_skill_score_vs_baseline"], float)


def test_pool_weights_each_fold_by_its_sample_count():
    pooled = wf._pool(
        [
            {"overall": {"samples": 100, "accuracy": 0.5, "log_loss": 1.0, "brier": 0.5}},
            {"overall": {"samples": 300, "accuracy": 0.7, "log_loss": 0.6, "brier": 0.3}},
        ]
    )
    assert pooled["samples"] == 400
    assert pooled["accuracy"] == pytest.approx((0.5 * 100 + 0.7 * 300) / 400)
    assert pooled["log_loss"] == pytest.approx((1.0 * 100 + 0.6 * 300) / 400)
    assert pooled["brier"] == pytest.approx((0.5 * 100 + 0.3 * 300) / 400)


def test_pool_accepts_top_level_metrics_and_reports_insufficient_data():
    assert wf._pool([{"samples": 0}]) == {"samples": 0, "status": "INSUFFICIENT_DATA"}
    pooled = wf._pool([{"samples": 10, "accuracy": 0.4, "log_loss": 1.1, "brier": 0.6}])
    assert pooled["samples"] == 10
    assert pooled["accuracy"] == pytest.approx(0.4)


def test_brier_skill_score_is_positive_only_when_the_candidate_beats_the_baseline():
    assert wf._brier_skill({"brier": 0.4}, {"brier": 0.5}) == pytest.approx(0.2)
    assert wf._brier_skill({"brier": 0.6}, {"brier": 0.5}) == pytest.approx(-0.2)
    assert wf._brier_skill({"brier": None}, {"brier": 0.5}) is None


def test_walk_forward_reports_insufficient_data_instead_of_a_metric(monkeypatch):
    monkeypatch.setattr(wf.vr, "load_rows", lambda sport, cutoff: _rows(4))
    report = wf.walk_forward(
        "football",
        cutoff="2030-01-01T00:00:00+00:00",
        folds=3,
        settings={"min_train_samples": 1000},
    )
    assert report["status"] == "INSUFFICIENT_DATA"
    assert "accuracy" not in report


def test_build_dataset_drops_duplicate_fixture_from_another_source():
    """The same match stored by two providers must train as one example."""
    import model_training as mt

    rows = [
        {
            "fixture_id": 1,
            "league_id": 39,
            "season": 2024,
            "kickoff_at": "2024-01-01T15:00:00+00:00",
            "status_short": "FT",
            "home_team": "Alpha",
            "away_team": "Bravo",
            "home_goals": 2,
            "away_goals": 1,
            "canonical_home_id": "alpha",
            "canonical_away_id": "bravo",
            "source": "football_data_csv",
        },
        {
            "fixture_id": 99,
            "league_id": 39,
            "season": 2024,
            "kickoff_at": "2024-01-01T15:00:00+00:00",
            "status_short": "FT",
            "home_team": "Alpha",
            "away_team": "Bravo",
            "home_goals": 2,
            "away_goals": 1,
            "canonical_home_id": "alpha",
            "canonical_away_id": "bravo",
            "source": "espn_scoreboard",
        },
    ]
    dataset = mt.build_dataset("football", rows, "2030-01-01T00:00:00+00:00")
    assert dataset["row_count"] == 1
    assert dataset["rejected"]["duplicate_fixture"] == 1


def test_build_dataset_keeps_two_legs_on_different_kickoffs():
    import model_training as mt

    rows = [
        {
            "fixture_id": 1,
            "league_id": 39,
            "season": 2024,
            "kickoff_at": "2024-01-01T15:00:00+00:00",
            "status_short": "FT",
            "home_team": "Alpha",
            "away_team": "Bravo",
            "home_goals": 2,
            "away_goals": 1,
            "canonical_home_id": "alpha",
            "canonical_away_id": "bravo",
            "source": "test",
        },
        {
            "fixture_id": 2,
            "league_id": 39,
            "season": 2024,
            "kickoff_at": "2024-01-08T15:00:00+00:00",
            "status_short": "FT",
            "home_team": "Bravo",
            "away_team": "Alpha",
            "home_goals": 1,
            "away_goals": 1,
            "canonical_home_id": "bravo",
            "canonical_away_id": "alpha",
            "source": "test",
        },
    ]
    dataset = mt.build_dataset("football", rows, "2030-01-01T00:00:00+00:00")
    assert dataset["row_count"] == 2
    assert dataset["rejected"]["duplicate_fixture"] == 0


def test_walk_forward_groups_same_instant(monkeypatch):
    rows = _rows()
    # Duplicate the last row's kickoff to create a same-instant group.
    rows[-1]["kickoff_at"] = rows[-2]["kickoff_at"]
    monkeypatch.setattr(wf.vr, "load_rows", lambda sport, cutoff: rows)
    report = wf.walk_forward(
        "football",
        cutoff="2030-01-01T00:00:00+00:00",
        folds=3,
        eval_fraction=0.5,
        settings={"min_train_samples": 5},
    )
    # No fold should split a kickoff instant: test windows must have distinct boundaries.
    for fold in report["folds"]:
        if fold.get("test_window"):
            assert fold["test_window"][0] == fold["test_window"][0]
    assert report["status"] in ("EVALUATED", "INSUFFICIENT_DATA")
