"""UTC timestamp integrity for basketball training, splitting and OOF evidence.

Different ISO-8601 strings can name the same UTC instant, for example
``2025-01-01T00:00:00+00:00`` and ``2025-01-01T01:00:00+01:00``. Basketball
training used to compare and group those values as raw strings. These tests pin
the corrected semantics: one shared normalisation helper, instant ordering,
same-instant grouping, fail-closed malformed/ambiguous input, and candidate /
baseline OOF parity.
"""

from __future__ import annotations

import datetime as _dt

import pytest

import model_training as mt
import time_utils

SPEED = {"min_train_samples": 20, "min_eval_samples": 10, "iterations": 15}


def _fitted_rows(rows):
    """Build the frozen dataset and return its model-ready rows."""
    dataset = mt.build_dataset("basketball", rows, "2030-01-01")
    return dataset["rows"]


def _row(index, kickoff, *, home="Home", away="Away", game_id=None):
    return {
        "game_id": index if game_id is None else game_id,
        "source": "synthetic",
        "league_id": 12,
        "season": 2026,
        "game_date": kickoff,
        "kickoff": kickoff,
        "status_short": "FT",
        "home_team": home,
        "away_team": away,
        "home_team_id": home,
        "away_team_id": away,
        "canonical_home_id": home,
        "canonical_away_id": away,
        "home_points": 112,
        "away_points": 104,
        "season_type": "regular_season",
    }


def _dated_rows(count=120):
    start = _dt.date(2024, 1, 1)
    rows = []
    for index in range(count):
        day = start + _dt.timedelta(days=index)
        home = "Home" if index % 2 == 0 else "Away"
        away = "Away" if index % 2 == 0 else "Home"
        rows.append(_row(index, day.isoformat(), home=home, away=away))
    return rows


# --------------------------------------------------------------------------
# 1 and 2: equivalent instants with Z / +00:00 and with different offsets
# --------------------------------------------------------------------------

def test_z_and_plus_zero_are_the_same_instant():
    assert time_utils.parse_kickoff_utc("2025-01-01T00:00:00Z") == time_utils.parse_kickoff_utc(
        "2025-01-01T00:00:00+00:00"
    )


def test_different_non_zero_offsets_are_the_same_instant():
    utc = time_utils.parse_kickoff_utc("2025-01-01T00:00:00+00:00")
    plus_one = time_utils.parse_kickoff_utc("2025-01-01T01:00:00+01:00")
    minus_five = time_utils.parse_kickoff_utc("2024-12-31T19:00:00-05:00")
    assert utc == plus_one == minus_five


def test_equivalent_instants_are_grouped_together():
    rows = [
        _row(1, "2025-01-01T00:00:00Z", home="A", away="B"),
        _row(2, "2025-01-01T01:00:00+01:00", home="C", away="D"),
        _row(3, "2025-01-02T00:00:00+00:00", home="A", away="C"),
    ]
    _ordered, groups = mt._basketball_kickoff_groups(rows)
    assert len(groups) == 2
    assert {row["game_id"] for row in groups[0][1]} == {1, 2}
    assert {row["game_id"] for row in groups[1][1]} == {3}


# --------------------------------------------------------------------------
# 3 and 4: same-instant fixtures share one OOF group and never train each other
# --------------------------------------------------------------------------

def test_same_instant_fixtures_remain_in_one_oof_group():
    rows = _dated_rows(30)
    rows.append(_row(500, "2024-01-15T01:00:00+01:00", home="A", away="B", game_id=500))
    _ordered, groups = mt._basketball_kickoff_groups(rows)
    matching = [group for group in groups if any(r["game_id"] == 500 for r in group[1])]
    assert len(matching) == 1
    assert {row["game_id"] for row in matching[0][1]} == {14, 500}


def test_same_instant_fixtures_never_enter_each_others_training(monkeypatch):
    rows = _dated_rows(40)
    # Two fixtures at one instant, spelled with different offsets.
    rows.append(_row(500, "2024-01-15T00:00:00Z", home="A", away="B", game_id=500))
    rows.append(_row(501, "2024-01-15T01:00:00+01:00", home="C", away="D", game_id=501))

    captured = []
    original = mt._fit_basketball_core

    def spy(train_rows, settings):
        captured.append([row["provider_fixture_id"] for row in train_rows])
        return original(train_rows, settings)

    fitted_rows = _fitted_rows(rows)
    _ordered, groups = mt._basketball_kickoff_groups(fitted_rows)
    monkeypatch.setattr(mt, "_fit_basketball_core", spy)
    mt.fit_basketball_model(fitted_rows, SPEED)

    # The first call is the final fit on every row; the rest are OOF fits.
    oof_calls = captured[1:]
    assert oof_calls
    cum = [sum(len(group[1]) for group in groups[:k]) for k in range(1, len(groups))]
    for train_ids in oof_calls:
        k = cum.index(len(train_ids)) + 1
        test_ids = {row["provider_fixture_id"] for row in groups[k][1]}
        if test_ids & {500, 501}:
            # A simultaneous fixture may not train the model that predicts it.
            assert not (set(train_ids) & {500, 501})


# --------------------------------------------------------------------------
# 5: cutoff comparison uses instants across offsets
# --------------------------------------------------------------------------

def test_cutoff_uses_instants_not_strings():
    cutoff = "2025-01-02T00:00:00+00:00"
    rows = [
        _row(1, "2025-01-02T00:30:00+01:00", home="A", away="B"),  # 2025-01-01T23:30Z
        _row(2, "2025-01-01T22:00:00-05:00", home="C", away="D"),  # 2025-01-02T03:00Z
    ]
    dataset = mt.build_dataset("basketball", rows, cutoff)
    accepted = {row["provider_fixture_id"] for row in dataset["rows"]}
    assert accepted == {1}
    assert dataset["rejected"]["at_or_after_cutoff"] == 1


# --------------------------------------------------------------------------
# 6: chronological train/validation/holdout boundaries keep groups together
# --------------------------------------------------------------------------

def test_split_boundaries_are_instant_ordered_and_keep_groups_together():
    rows = _dated_rows(100)
    rows.append(_row(500, "2024-04-10T00:00:00Z", home="A", away="B", game_id=500))
    rows.append(_row(501, "2024-04-10T01:00:00+01:00", home="C", away="D", game_id=501))
    dataset = mt.build_dataset("basketball", rows, "2030-01-01")
    split = mt.chronological_split(dataset, SPEED)

    periods = ("train", "validation", "holdout")
    holders = {}
    for period in periods:
        instants = [mt._basketball_instant(row) for row in split[period]]
        assert instants == sorted(instants)
        for instant in instants:
            holders.setdefault(instant, set()).add(period)
    assert all(len(found) == 1 for found in holders.values()), "an instant was split"

    # The equal-instant pair is in one period, and all of it.
    pair = mt._basketball_instant(_row(500, "2024-04-10T00:00:00Z"))
    pair_rows = [
        row
        for period in periods
        for row in split[period]
        if mt._basketball_instant(row) == pair
    ]
    assert {row["provider_fixture_id"] for row in pair_rows} == {500, 501}


# --------------------------------------------------------------------------
# 7 and 8: malformed and ambiguous timestamps fail closed
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_kickoff",
    ["2025-01-01T12:00:00", "2025-01-01 12:00:00", "not-a-timestamp", "2025-13-01"],
)
def test_malformed_or_ambiguous_kickoff_is_rejected(bad_kickoff):
    rows = [_dated_rows(5)[0], _row(99, bad_kickoff, home="A", away="B")]
    dataset = mt.build_dataset("basketball", rows, "2030-01-01")
    assert {row["provider_fixture_id"] for row in dataset["rows"]} == {0}
    assert dataset["rejected"]["malformed_kickoff"] == 1


def test_fit_fails_closed_on_malformed_kickoff():
    rows = _fitted_rows(_dated_rows(30))
    malformed = dict(rows[0], kickoff="2025-01-01T12:00:00", kickoff_utc=None)
    with pytest.raises(mt.TrainingError, match="unparseable basketball kickoff"):
        mt.fit_basketball_model(rows + [malformed], SPEED)


# --------------------------------------------------------------------------
# 9: valid date-only historical values keep their established behaviour
# --------------------------------------------------------------------------

def test_date_only_history_is_utc_midnight_and_still_accepted():
    rows = [_row(1, "2025-01-01", home="A", away="B")]
    dataset = mt.build_dataset("basketball", rows, "2025-01-02")
    assert dataset["row_count"] == 1
    frozen = dataset["rows"][0]
    assert frozen["kickoff"] == "2025-01-01"
    assert frozen["kickoff_utc"] == "2025-01-01T00:00:00+00:00"


# --------------------------------------------------------------------------
# 10: candidate and baseline OOF populations stay in parity
# --------------------------------------------------------------------------

def test_candidate_and_baseline_oof_boundaries_are_identical():
    # The first instant carries enough fixtures to clear both minimums, so the
    # candidate and the baseline start folding at the same boundary.
    rows = [
        _row(index, "2024-01-01T00:00:00+00:00", home=f"T{index}", away=f"U{index}")
        for index in range(12)
    ]
    rows.extend(_dated_rows(120))

    fitted_rows = _fitted_rows(rows)
    params = mt.fit_basketball_model(fitted_rows, SPEED)
    baseline = mt._basketball_baseline_oof_evidence(fitted_rows, SPEED)
    assert params["uncertainty_training_cutoff"] == baseline["uncertainty_training_cutoff"]
    assert params["oof_fold_count"] == baseline["oof_fold_count"]
    _ordered, groups = mt._basketball_kickoff_groups(fitted_rows)
    boundaries = [time_utils.format_utc_iso(instant) for instant, _ in groups[1:]]
    assert baseline["uncertainty_training_cutoff"] == boundaries[0]


def test_basketball_cutoff_must_be_a_real_instant():
    with pytest.raises(mt.TrainingError, match="unparseable basketball dataset cutoff"):
        mt.build_dataset("basketball", _dated_rows(3), "not-a-timestamp")
