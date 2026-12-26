"""Tests for the candidate-versus-production comparison and offline calibration.

These cover the pure scoring/fitting logic. The database-backed scoring run is an
operational report, not a unit test.
"""

from __future__ import annotations

import math

import pytest

import calibration_candidates as cc
import candidate_comparison as comp
import fixture_identity
import historical_target_policy


def _record(kickoff: str, outcome: str, candidate: dict, incumbent: dict | None = None) -> dict:
    return {
        "kickoff": kickoff,
        "competition": "39",
        "outcome": outcome,
        "candidate": candidate,
        "incumbent": incumbent,
    }


def test_score_records_counts_abstentions_as_coverage_loss():
    records = [
        _record("2026-01-01T12:00:00+00:00", "home", {"home": 0.6, "draw": 0.2, "away": 0.2}),
        _record("2026-01-02T12:00:00+00:00", "away", {"home": 0.3, "draw": 0.2, "away": 0.5}),
        _record("2026-01-03T12:00:00+00:00", "home", None),
    ]
    scored = comp.score_records(records, "candidate")
    assert scored["evaluated"] == 3
    assert scored["samples"] == 2
    assert scored["abstentions"] == 1
    assert scored["coverage"] == 2 / 3
    assert scored["accuracy"] == 1.0
    assert scored["log_loss"] is not None and scored["log_loss"] > 0


def test_score_records_rejects_imputed_probabilities():
    # A side that never predicted anything must report None, not 0 or 1.
    scored = comp.score_records([_record("2026-01-01T12:00:00+00:00", "home", None)], "candidate")
    assert scored["samples"] == 0
    assert scored["accuracy"] is None
    assert scored["log_loss"] is None


def test_paired_delta_improvement_is_negative_and_detected():
    records = []
    for index in range(60):
        records.append(
            _record(
                f"2026-01-{index % 28 + 1:02d}T12:00:00+00:00",
                "home",
                {"home": 0.85, "draw": 0.10, "away": 0.05},
                {"home": 0.45, "draw": 0.30, "away": 0.25},
            )
        )
    paired = comp.paired_delta(records, resamples=300)
    assert paired["pairs"] == 60
    assert paired["mean_log_loss_delta"] < 0
    assert paired["significant_improvement"] is True
    assert paired["candidate_better_fixtures"] == 60


def test_paired_delta_requires_both_sides():
    records = [
        _record("2026-01-01T12:00:00+00:00", "home", {"home": 0.6, "draw": 0.2, "away": 0.2}, None),
    ]
    paired = comp.paired_delta(records)
    assert paired["pairs"] == 0
    assert paired["status"] == "no_paired_fixtures"


def test_summarise_uses_identical_fixture_set():
    records = [
        _record("2026-01-01T12:00:00+00:00", "home", {"home": 0.6, "draw": 0.2, "away": 0.2}, {"home": 0.5, "draw": 0.3, "away": 0.2}),
        _record("2026-01-02T12:00:00+00:00", "away", {"home": 0.4, "draw": 0.2, "away": 0.4}, None),
    ]
    summary = comp.summarise(records)
    assert summary["fixtures"] == 2
    assert summary["candidate"]["samples"] == 2
    assert summary["incumbent"]["samples"] == 1
    assert summary["paired"]["pairs"] == 1


def test_split_records_is_chronological_and_disjoint():
    records = [
        _record(f"2026-01-{day:02d}T12:00:00+00:00", "home", {"home": 0.5, "draw": 0.25, "away": 0.25})
        for day in range(1, 29)
    ]
    shuffled = list(reversed(records))
    split = cc.split_records(shuffled, sport="football")
    assert len(split["fit"]) == 14
    assert len(split["selection"]) == 7
    assert len(split["test"]) == 7
    assert split["fit"][-1]["kickoff"] < split["selection"][0]["kickoff"]
    assert split["selection"][-1]["kickoff"] < split["test"][0]["kickoff"]


def test_fit_candidates_refuses_small_samples():
    records = [
        _record(f"2026-01-{day % 28 + 1:02d}T12:00:{day % 60:02d}+00:00", "home", {"home": 0.6, "draw": 0.2, "away": 0.2})
        for day in range(30)
    ]
    report = cc.fit_candidates("football", records, model_version="test-model", persist=False)
    assert report["status"] == "insufficient_samples"
    assert report["persisted"] is None


def _overconfident_records(count: int = 600) -> list[dict]:
    """Model always claims 0.7 on a side that actually wins a third of the time."""
    outcomes = ["home", "draw", "away"]
    records = []
    for index in range(count):
        records.append(
            _record(
                f"2026-01-01T12:00:{index % 60:02d}+00:00.{index:05d}",
                outcomes[index % 3],
                {"home": 0.7, "draw": 0.2, "away": 0.1},
            )
        )
    return records


def test_fit_candidates_fits_and_reports_before_after():
    records = _overconfident_records()
    report = cc.fit_candidates("football", records, model_version="test-model", persist=False)
    assert report["status"] == "fitted"
    assert report["chosen_method"] in ("platt", "isotonic")
    assert report["test_baseline"]["log_loss"] > report["test"]["log_loss"]
    assert report["improvement"]["log_loss_delta"] > 0
    assert report["test"]["expected_calibration_error"] < report["test_baseline"]["expected_calibration_error"]
    params = report["parameters"]
    assert params["kind"] == report["chosen_method"]
    assert set(params["labels"]) == {"home", "draw", "away"}
    assert report["persisted"] is None


def test_apply_records_normalises_distributions():
    records = _overconfident_records()
    split = cc.split_records(records, sport="football")
    fitted = cc._fit_blocks(split["fit"])
    method = {"kind": "platt", **fitted}
    calibrated = cc.apply_records(split["test"], method)
    for record in calibrated:
        probabilities = record["calibrated"]
        assert probabilities is not None
        assert abs(sum(probabilities.values()) - 1.0) < 1e-9
        assert all(0.0 <= value <= 1.0 for value in probabilities.values())


def test_apply_records_abstains_when_candidate_abstained():
    records = [_record("2026-01-01T12:00:00+00:00", "home", None)]
    fitted = cc._fit_blocks(_overconfident_records())
    calibrated = cc.apply_records(records, {"kind": "platt", **fitted})
    assert calibrated[0]["calibrated"] is None


def test_temperature_scaling_is_fitted_and_normalised():
    records = _overconfident_records()
    split = cc.split_records(records, sport="football")
    temperature = cc._fit_temperature(split["fit"])
    assert temperature is not None and temperature > 0
    method = {
        "kind": "temperature",
        "labels": ["home", "draw", "away"],
        "temperature": temperature,
    }
    for record in cc.apply_records(split["test"], method):
        probabilities = record["calibrated"]
        assert probabilities is not None
        assert abs(sum(probabilities.values()) - 1.0) < 1e-9
    serialised = cc._serialise_method(method)
    assert serialised["parameters"] == {"temperature": temperature}


def test_basketball_labels_are_binary():
    records = []
    outcomes = ["home", "away"]
    for index in range(40):
        records.append(
            _record(
                f"2026-02-01T12:00:{index:02d}+00:00",
                outcomes[index % 2],
                {"home": 0.55, "away": 0.45},
            )
        )
    assert cc.labels_for("basketball") == ("home", "away")
    scored = comp.score_records(records, "candidate")
    assert scored["samples"] == 40
    # Binary Brier is the two-label sum, never a 3-outcome figure.
    assert 0.0 <= scored["brier"] <= 2.0


def _artifact_with_competitions(competitions: dict) -> dict:
    return {
        "version": "football-test",
        "params": {
            "kind": "football_poisson_strengths",
            "training_target": "regulation",
            "target_policy_version": historical_target_policy.TARGET_POLICY_VERSION,
            "model_eligibility_policy_version": (
                fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
            ),
            "league_home_goals": 1.5,
            "league_away_goals": 1.2,
            "attack": {"alpha": 1.1, "bravo": 0.9},
            "defence": {"alpha": 0.95, "bravo": 1.05},
            "team_matches": {"alpha": 30, "bravo": 30},
            "competitions": competitions,
        },
    }


def test_football_features_refuses_ineligible_competition():
    import active_model

    artifact = _artifact_with_competitions(
        {
            "39": {"rows": 5000, "teams": 40, "median_matches_per_team": 30, "eligible": True},
            "3": {"rows": 2088, "teams": 463, "median_matches_per_team": 5, "eligible": False},
        }
    )
    assert active_model.football_features(artifact, ["alpha"], ["bravo"], league_id=39) is not None
    assert active_model.football_features(artifact, ["alpha"], ["bravo"], league_id=3) is None
    # No league information means no basis to refuse a covered pairing.
    assert active_model.football_features(artifact, ["alpha"], ["bravo"]) is not None


def test_competition_coverage_marks_thin_competitions_ineligible():
    import model_training as mt

    rows = []
    for index in range(400):
        rows.append(
            {
                "league_id": 3,
                "home": f"home-{index % 200}",
                "away": f"away-{index % 200}",
                "kickoff": f"2026-01-{index % 28 + 1:02d}T12:00:00+00:00",
                "home_score": 1,
                "away_score": 1,
            }
        )
    coverage = mt.competition_coverage(rows)
    assert coverage["3"]["teams"] == 400
    assert coverage["3"]["median_matches_per_team"] < 8
    assert coverage["3"]["eligible"] is False


# ---------------------------------------------------------------------------
# Basketball candidate-comparison training boundary
# ---------------------------------------------------------------------------

def _basketball_game(game_id: int, date: str, home: str, away: str, home_points: int, away_points: int) -> dict:
    return {
        "id": game_id,
        "date": date,
        "league_id": 12,
        "season": 2025,
        "scores": {"home": {"total": home_points}, "away": {"total": away_points}},
        "teams": {"home": {"id": home}, "away": {"id": away}},
    }


def _basketball_games(days: int = 8) -> list[dict]:
    games = []
    for index in range(1, days + 1):
        home = "alpha" if index % 2 else "bravo"
        away = "bravo" if index % 2 else "alpha"
        games.append(
            _basketball_game(
                index, f"2025-01-{index:02d}T00:00:00+00:00", home, away, 112, 104
            )
        )
    return games


def _dataset_row(fixture_key: str, kickoff: str, kickoff_utc: str | None = None) -> dict:
    """One model-ready basketball dataset row, as ``build_dataset`` writes it."""
    return {
        "fixture_key": fixture_key,
        "kickoff": kickoff,
        "kickoff_utc": kickoff_utc,
        "home_score": 110,
        "away_score": 100,
    }


def _patch_basketball_block(monkeypatch) -> dict:
    captured: dict = {}
    monkeypatch.setattr(
        comp.storage, "get_historical_basketball_games", lambda league_id, season: _basketball_games()
    )

    def fake_fit(rows, settings=None):
        captured["train_rows"] = list(rows)
        return {}

    monkeypatch.setattr(comp.mt, "fit_basketball_model", fake_fit)
    monkeypatch.setattr(comp.mt, "predict_basketball", lambda params, home, away: None)
    return captured


def test_basketball_block_takes_training_rows_by_dataset_instant(monkeypatch):
    # The block used to hand the whole dataset row to the timestamp helper, so
    # every training selection failed instead of comparing instants.
    captured = _patch_basketball_block(monkeypatch)
    rows = [
        _dataset_row("before-utc", "2024-12-30T00:00:00+00:00"),
        _dataset_row(
            "before-offset", "2024-12-31T19:00:00-05:00", "2025-01-01T00:00:00+00:00"
        ),
        _dataset_row(
            "boundary-offset", "2025-01-06T01:00:00+01:00", "2025-01-06T00:00:00+00:00"
        ),
        _dataset_row(
            "boundary-other-spelling", "2025-01-05T19:00:00-05:00", "2025-01-06T00:00:00+00:00"
        ),
        _dataset_row("after", "2025-01-07T00:00:00+00:00"),
    ]
    block = comp._basketball_block(
        12,
        [2025],
        per_competition=3,
        dataset_rows=rows,
        min_prior_matches=1,
        settings={},
    )
    assert block["status"] == "EVALUATED"
    assert block["boundary"] == "2025-01-06T00:00:00+00:00"
    assert block["leak_free"] is True
    assert [row["fixture_key"] for row in captured["train_rows"]] == ["before-utc", "before-offset"]
    boundary = comp._basketball_instant(block["boundary"])
    for row in captured["train_rows"]:
        assert comp._basketball_instant(row["kickoff_utc"] or row["kickoff"]) < boundary


def test_basketball_block_fails_closed_on_ambiguous_dataset_kickoff(monkeypatch):
    # A row that cannot be normalised is refused, never silently dropped.
    _patch_basketball_block(monkeypatch)
    rows = [
        _dataset_row("before", "2024-12-30T00:00:00+00:00"),
        _dataset_row("ambiguous", "2025-01-01T00:00:00"),
    ]
    with pytest.raises(RuntimeError):
        comp._basketball_block(
            12,
            [2025],
            per_competition=3,
            dataset_rows=rows,
            min_prior_matches=1,
            settings={},
        )


# ---------------------------------------------------------------------------
# Calibration split: football keeps its string ordering, basketball uses instants
# ---------------------------------------------------------------------------

def _legacy_split(
    records, fit_fraction: float = 0.50, selection_fraction: float = 0.25
) -> dict:
    """The pre-existing splitter, kept here as the football reference."""
    ordered = sorted(records, key=lambda r: str(r.get("kickoff") or ""))
    n = len(ordered)
    fit_end = int(n * fit_fraction)
    selection_end = fit_end + int(n * selection_fraction)
    return {
        "fit": ordered[:fit_end],
        "selection": ordered[fit_end:selection_end],
        "test": ordered[selection_end:],
    }


def _football_records(count: int = 40) -> list[dict]:
    """Football history mixes naive strings, ``Z``, ``+00:00`` and offsets."""
    kickoffs = []
    for day in range(1, count + 1):
        if day % 4 == 1:
            kickoffs.append(f"2026-03-{day:02d}T12:00:00")
        elif day % 4 == 2:
            kickoffs.append(f"2026-03-{day:02d}T12:00:00Z")
        elif day % 4 == 3:
            kickoffs.append(f"2026-03-{day:02d}T13:00:00+01:00")
        else:
            kickoffs.append(f"2026-03-{day:02d}T12:00:00+00:00")
    return [_record(kickoff, "home", {"home": 0.5, "draw": 0.25, "away": 0.25}) for kickoff in kickoffs]


def test_football_split_matches_legacy_string_ordering():
    records = list(reversed(_football_records()))
    split = cc.split_records(records, sport="football")
    legacy = _legacy_split(records)
    for block in ("fit", "selection", "test"):
        assert [r["kickoff"] for r in split[block]] == [r["kickoff"] for r in legacy[block]]


def test_football_split_accepts_naive_timestamp_strings():
    records = _football_records(28)
    split = cc.split_records(records, sport="football")
    assert len(split["fit"]) == 14
    assert len(split["selection"]) == 7
    assert len(split["test"]) == 7


def test_football_split_counts_are_unchanged():
    for count in (7, 10, 28, 101):
        records = _football_records(count)
        split = cc.split_records(records, sport="football")
        assert {key: len(value) for key, value in split.items()} == {
            key: len(value) for key, value in _legacy_split(records).items()
        }
        assert sum(len(value) for value in split.values()) == count


def test_football_ordering_is_lexical_not_instants():
    records = [
        _record("2026-01-01T01:00:00+01:00", "home", {"home": 0.5, "draw": 0.3, "away": 0.2}),
        _record("2026-01-01T00:00:00+00:00", "away", {"home": 0.4, "draw": 0.3, "away": 0.3}),
        _record("2025-12-31T12:00:00+00:00", "home", {"home": 0.5, "draw": 0.3, "away": 0.2}),
        _record("2026-01-02T12:00:00+00:00", "draw", {"home": 0.3, "draw": 0.4, "away": 0.3}),
    ]
    split = cc.split_records(records, sport="football")
    assert [r["kickoff"] for r in split["fit"]] == [
        "2025-12-31T12:00:00+00:00",
        "2026-01-01T00:00:00+00:00",
    ]


def _basketball_instant_records() -> list[dict]:
    kickoffs = [
        "2026-02-01T00:00:00+00:00",
        "2026-02-02T00:00:00+00:00",
        "2026-02-03T00:00:00+00:00",
        "2026-02-05T01:00:00+01:00",
        "2026-02-05T00:00:00Z",
        "2026-02-06T00:00:00+00:00",
        "2026-02-07T00:00:00+00:00",
        "2026-02-08T00:00:00+00:00",
    ]
    return [
        {
            **_record(kickoff, "home" if index % 2 == 0 else "away", {"home": 0.55, "away": 0.45}),
            "fixture_key": f"game-{index}",
        }
        for index, kickoff in enumerate(kickoffs)
    ]


def test_basketball_split_orders_by_instant_and_groups_offset_spellings():
    records = list(reversed(_basketball_instant_records()))
    split = cc.split_records(records, sport="basketball")
    fit_instants = [cc.time_utils.parse_kickoff_utc(r["kickoff"]) for r in split["fit"]]
    assert fit_instants == sorted(fit_instants)
    assert len(split["fit"]) == 5
    same_instant = {r["kickoff"] for r in split["fit"] if r["kickoff"].startswith("2026-02-05")}
    assert same_instant == {"2026-02-05T01:00:00+01:00", "2026-02-05T00:00:00Z"}


def test_basketball_split_never_splits_an_equal_instant_group():
    split = cc.split_records(_basketball_instant_records(), sport="basketball")
    seen: dict = {}
    for name, block in split.items():
        for record in block:
            instant = cc.time_utils.parse_kickoff_utc(record["kickoff"])
            assert seen.setdefault(instant, name) == name
    assert sum(len(block) for block in split.values()) == 8
