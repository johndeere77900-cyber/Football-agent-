"""Evaluation integrity and ESPN host fallback.

Two behaviours are pinned here because they decide how much the reported
accuracy can be trusted:

* the untouched holdout cannot influence model selection, and
* a blocked ESPN hostname cannot be mistaken for a provider with no data.
"""

import pytest

import live_providers as lp
import model_training as mt

SPEED = {"min_train_samples": 30, "min_eval_samples": 10, "iterations": 15}


def _rows(days=90):
    teams = ["A", "B", "C", "D", "E", "F"]
    rows = []
    for day in range(days):
        home = teams[day % 6]
        away = teams[(day + 3) % 6]
        rows.append(
            {
                "fixture_id": day,
                "source": "synthetic",
                "league_id": 39,
                "season": 2026,
                "kickoff_at": f"2026-{1 + day // 28:02d}-{1 + day % 28:02d}T15:00:00+00:00",
                "status_short": "FT",
                "home_team": home,
                "away_team": away,
                "canonical_home_id": home,
                "canonical_away_id": away,
                "home_goals": 2 if day % 3 else 0,
                "away_goals": 1 if day % 4 else 0,
            }
        )
    return rows


def _train(rows):
    cutoff = "2027-01-01T00:00:00+00:00"
    dataset = mt.build_dataset("football", rows, cutoff)
    return mt.train_candidate("football", dataset, settings=SPEED, persist=False)


def test_holdout_outcomes_cannot_change_selection():
    rows = _rows()
    baseline = _train(rows)

    split = mt.chronological_split(mt.build_dataset("football", rows, "2027-01-01T00:00:00+00:00"), SPEED)
    first_holdout_kickoff = min(row["kickoff"] for row in split["holdout"])
    # Flip every holdout result. If the holdout leaked into selection, the
    # decision or the selection metrics would move.
    flipped = [
        dict(row, home_goals=row["away_goals"] + 3, away_goals=0)
        if row["kickoff_at"] >= first_holdout_kickoff
        else row
        for row in rows
    ]
    assert flipped != rows
    after = _train(flipped)

    assert after["decision"]["promote"] == baseline["decision"]["promote"]
    assert after["decision"]["decision"] == baseline["decision"]["decision"]
    assert after["metrics"]["validation"] == baseline["metrics"]["validation"]
    assert after["metrics"]["holdout"] != baseline["metrics"]["holdout"]


def test_headline_metrics_are_the_selection_period():
    result = _train(_rows())
    metrics = result["metrics"]
    assert metrics["primary_evaluation"] == "validation"
    assert metrics["holdout_used_for_selection"] is False
    # The headline figures are the validation figures, not a validation+holdout
    # blend: the holdout has its own sample count.
    assert metrics["samples"] == metrics["validation"]["samples"]
    assert metrics["accuracy"] == metrics["validation"]["accuracy"]
    assert "holdout" in metrics and metrics["holdout"]["samples"] > 0


def test_incumbent_is_rescored_on_the_same_validation_rows():
    rows = _rows()
    cutoff = "2027-01-01T00:00:00+00:00"
    dataset = mt.build_dataset("football", rows, cutoff)
    split = mt.chronological_split(dataset, SPEED)
    params = mt.fit_football_model(split["train"], SPEED)
    incumbent = {
        "version": "incumbent-1",
        "params": params,
        # Deliberately bogus stored metrics: the gate must not trust them.
        "metrics": {"samples": 9999, "log_loss": 0.0},
    }
    result = mt.train_candidate(
        "football", dataset, settings=SPEED, incumbent=incumbent, persist=False
    )
    compared = result["metrics"]["incumbent_on_validation"]
    assert compared["version"] == "incumbent-1"
    assert compared["evaluation"] == "validation"
    # Re-scored on this candidate's validation rows, so the sample counts match.
    assert compared["samples"] == result["metrics"]["validation"]["samples"]


def test_espn_scoreboard_falls_back_to_the_web_host(monkeypatch):
    real = {
        "canonical": {"events": [{"id": "1"}]},
        "web": {"events": [{"id": "2"}]},
    }

    def fake_get_json(url):
        if url.startswith("https://site.api.espn.com/"):
            raise OSError("HTTP Error 403: Forbidden")
        assert url.startswith("https://site.web.api.espn.com/")
        return real["web"]

    monkeypatch.setattr(lp, "_get_json", fake_get_json)
    monkeypatch.setattr(lp, "_CACHE", {})

    payload = lp._espn_scoreboard("eng.1", "2026-12-02")
    assert payload == real["web"]
    assert (
        lp._espn_served_host("espn:eng.1:20261202")
        == "https://site.web.api.espn.com/apis/site/v2/sports/soccer"
    )


def test_espn_raises_when_every_host_fails(monkeypatch):
    def always_403(url):
        raise OSError("HTTP Error 403: Forbidden")

    monkeypatch.setattr(lp, "_get_json", always_403)
    monkeypatch.setattr(lp, "_CACHE", {})

    with pytest.raises(RuntimeError) as excinfo:
        lp._espn_scoreboard("eng.1", "2026-12-02")
    # Both hosts are named, so a blocked network is never read as "no fixtures".
    assert "site.api.espn.com" in str(excinfo.value)
    assert "site.web.api.espn.com" in str(excinfo.value)


def test_espn_nba_scoreboard_falls_back_to_the_web_host(monkeypatch):
    def fake_get_json(url):
        if url.startswith("https://site.api.espn.com/"):
            raise OSError("HTTP Error 403: Forbidden")
        return {"events": []}

    monkeypatch.setattr(lp, "_get_json", fake_get_json)
    monkeypatch.setattr(lp, "_CACHE", {})

    assert lp._espn_nba_scoreboard("2026-12-02") == {"events": []}
    assert (
        lp._espn_served_host("espn_nba:20261202")
        == "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba"
    )
