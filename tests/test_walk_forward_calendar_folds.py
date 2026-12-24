"""Fail-closed calendar folds and paired-fixture parity for the backtest."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest

import walk_forward_backtest as wf

TEAMS = ["Alpha", "Bravo", "Charlie", "Delta"]
CUTOFF = "2030-01-01T00:00:00+00:00"


def _rows(count: int = 90, start: datetime | None = None, step_days: int = 5):
    start = start or datetime(2024, 1, 1, 15, 0, tzinfo=timezone.utc)
    rows = []
    for index in range(count):
        home = TEAMS[index % len(TEAMS)]
        away = TEAMS[(index + 1) % len(TEAMS)]
        rows.append(
            {
                "fixture_id": index + 1,
                "league_id": 39,
                "season": 2024,
                "kickoff_at": (start + timedelta(days=index * step_days)).isoformat(),
                "status_short": "FT",
                "home_team": home,
                "away_team": away,
                "home_goals": index % 3,
                "away_goals": (index + 1) % 3,
                "canonical_home_id": home,
                "canonical_away_id": away,
                "source": "test",
            }
        )
    return rows


def _run(monkeypatch, rows, **kwargs):
    monkeypatch.setattr(wf.vr, "load_rows", lambda sport, cutoff: rows)
    monkeypatch.setattr(wf.vr, "load_raw_rows", lambda sport, cutoff: {})
    params = {"cutoff": CUTOFF, "settings": {"min_train_samples": 5}}
    params.update(kwargs)
    return wf.walk_forward("football", **params)


def test_monthly_calendar_boundaries_are_utc_first_of_month(monkeypatch):
    report = _run(monkeypatch, _rows(120), folds=3, eval_fraction=0.8)
    assert report["calendar_period"] == "month"
    assert report["evaluation_protocol_version"] == "calendar-expanding-window-v2"
    assert report["periods_reported"] == 3
    for fold in report["folds"]:
        start = datetime.fromisoformat(fold["evaluation_start_utc"])
        assert start.day == 1
        assert start.hour == start.minute == start.second == 0
        assert fold["evaluation_start_utc"].endswith("+00:00")
        if fold["train_window"]:
            assert fold["train_window"][1] < fold["evaluation_start_utc"]


def test_quarterly_boundaries_start_in_january_april_july_or_october(monkeypatch):
    report = _run(monkeypatch, _rows(150, step_days=4), folds=2, eval_fraction=0.8, period="quarter")
    assert report["calendar_period"] == "quarter"
    for fold in report["folds"]:
        start = datetime.fromisoformat(fold["evaluation_start_utc"])
        assert start.month in (1, 4, 7, 10)
        assert start.day == 1


def test_offset_timestamps_are_normalised_to_utc(monkeypatch):
    rows = _rows(90)
    # A late-evening local timestamp that is the next UTC day must be grouped by
    # its UTC instant, and every reported boundary stays UTC.
    rows[40]["kickoff_at"] = "2024-07-31T23:30:00-05:00"
    report = _run(monkeypatch, rows, folds=2, eval_fraction=0.8)
    assert all(fold["evaluation_start_utc"].endswith("+00:00") for fold in report["folds"])
    assert wf._parse_utc_instant("2024-07-31T23:30:00-05:00") == datetime(
        2024, 8, 1, 4, 30, tzinfo=timezone.utc
    )


def test_exact_period_start_is_evaluation_not_training(monkeypatch):
    rows = _rows(90)
    boundary = datetime(2025, 3, 1, 0, 0, tzinfo=timezone.utc)
    rows.append(
        {
            "fixture_id": 999,
            "league_id": 39,
            "season": 2024,
            "kickoff_at": boundary.isoformat(),
            "status_short": "FT",
            "home_team": "Alpha",
            "away_team": "Bravo",
            "home_goals": 1,
            "away_goals": 0,
            "canonical_home_id": "Alpha",
            "canonical_away_id": "Bravo",
            "source": "test",
        }
    )
    report = _run(monkeypatch, rows, folds=3, eval_fraction=0.8)
    march = [
        fold
        for fold in report["folds"]
        if fold["evaluation_start_utc"] == boundary.isoformat()
    ]
    assert march, "March period must be evaluated"
    fold = march[0]
    assert fold["test_window"][0] == boundary.isoformat()
    assert fold["train_window"][1] < fold["evaluation_start_utc"]


def test_same_instant_fixtures_never_split_across_folds(monkeypatch):
    rows = _rows(90)
    instant = rows[-1]["kickoff_at"]
    clone = dict(rows[-1])
    clone["fixture_id"] = 5000
    clone["home_team"], clone["away_team"] = "Charlie", "Delta"
    clone["canonical_home_id"], clone["canonical_away_id"] = "Charlie", "Delta"
    rows.insert(-1, clone)
    report = _run(monkeypatch, rows, folds=3, eval_fraction=0.8)
    instant_dt = wf._parse_utc_instant(instant)
    containing = [
        fold
        for fold in report["folds"]
        if datetime.fromisoformat(fold["evaluation_start_utc"])
        <= instant_dt
        < datetime.fromisoformat(fold["evaluation_end_utc"])
    ]
    assert len(containing) == 1
    assert containing[0]["test_samples"] >= 2
    # The pair is never in training: that would be a leak of the evaluated instant.
    assert containing[0]["train_window"][1] < instant


def test_empty_calendar_period_is_reported_not_hidden(monkeypatch):
    # One fixture block per month, January..August 2024, with July removed.
    rows = []
    next_id = 1
    for month in range(1, 9):
        if month == 7:
            continue
        for day in (2, 9, 16, 23):
            kickoff = datetime(2024, month, day, 15, 0, tzinfo=timezone.utc)
            rows.append(
                {
                    "fixture_id": next_id,
                    "league_id": 39,
                    "season": 2024,
                    "kickoff_at": kickoff.isoformat(),
                    "status_short": "FT",
                    "home_team": TEAMS[next_id % 4],
                    "away_team": TEAMS[(next_id + 1) % 4],
                    "home_goals": next_id % 3,
                    "away_goals": (next_id + 1) % 3,
                    "canonical_home_id": TEAMS[next_id % 4],
                    "canonical_away_id": TEAMS[(next_id + 1) % 4],
                    "source": "test",
                }
            )
            next_id += 1
    report = _run(monkeypatch, rows, folds=8, eval_fraction=1.0)
    empty = [fold for fold in report["folds"] if fold.get("reason") == "empty_calendar_period"]
    assert empty, [fold.get("reason") for fold in report["folds"]]
    assert empty[0]["status"] == "INSUFFICIENT_DATA"
    assert empty[0]["test_samples"] == 0


@pytest.mark.parametrize(
    "bad",
    ["2024-05-01T15:00:00", "not-a-date", math.nan, None],
)
def test_fold_builder_rejects_invalid_kickoffs(monkeypatch, bad):
    assert wf._parse_utc_instant(bad) is None
    rows = _rows(40)
    rows[20]["kickoff_at"] = bad
    dataset = {
        "rows": rows,
        "rejected": {},
        "eligibility": {},
        "fingerprints": {"regulation": "x"},
        "fingerprint": "x",
    }
    monkeypatch.setattr(wf.vr, "load_rows", lambda sport, cutoff: rows)
    monkeypatch.setattr(wf.vr, "load_raw_rows", lambda sport, cutoff: {})
    monkeypatch.setattr(wf.mt, "build_dataset", lambda *a, **k: dataset)
    with pytest.raises(ValueError):
        wf.walk_forward(
            "football",
            cutoff=CUTOFF,
            folds=2,
            eval_fraction=0.5,
            settings={"min_train_samples": 5},
        )


def test_unsupported_period_and_invalid_fold_count_are_rejected(monkeypatch):
    rows = _rows(40)
    with pytest.raises(ValueError):
        _run(monkeypatch, rows, folds=2, period="week")
    with pytest.raises(ValueError):
        _run(monkeypatch, rows, folds=0)


def _identities(scored, excluded=None):
    return {
        "scored": list(scored),
        "excluded": dict(excluded or {}),
        "scored_count": len(scored),
        "excluded_count": len(excluded or {}),
    }


def test_fixture_parity_identical_population_is_conclusive():
    candidate = _identities(["a|1", "a|2"], {"a|3": "unscored_fixture"})
    baseline = _identities(["a|1", "a|2"], {"a|3": "unscored_fixture"})
    parity = wf._fixture_parity(candidate, baseline)
    assert parity["conclusive"] is True
    assert parity["matched_count"] == 2
    assert parity["reason"] is None


def test_fixture_parity_candidate_only_fixture_is_inconclusive():
    parity = wf._fixture_parity(
        _identities(["a|1", "a|2"]), _identities(["a|1"])
    )
    assert parity["conclusive"] is False
    assert parity["candidate_only"] == ["a|2"]
    assert parity["reason"] == "fixture_population_mismatch"


def test_fixture_parity_baseline_only_fixture_is_inconclusive():
    parity = wf._fixture_parity(
        _identities(["a|1"]), _identities(["a|1", "a|9"])
    )
    assert parity["conclusive"] is False
    assert parity["baseline_only"] == ["a|9"]


def test_fixture_parity_different_exclusion_reasons_are_inconclusive():
    parity = wf._fixture_parity(
        _identities(["a|1"], {"a|2": "unscored_fixture"}),
        _identities(["a|1"], {"a|2": "missing_target"}),
    )
    assert parity["conclusive"] is False
    assert parity["reason"] == "exclusion_reason_mismatch"
    assert parity["exclusion_reason_mismatches"][0]["fixture"] == "a|2"


def _patch_fake_models(monkeypatch, baseline_missing_months: set[str] | None = None):
    baseline_missing_months = baseline_missing_months or set()

    monkeypatch.setattr(wf.mt, "fit_football_model", lambda rows, settings: {"marker": "candidate"})
    monkeypatch.setattr(wf.vr, "baseline_params", lambda sport, rows: {"marker": "baseline"})

    def fake_identities(params, sport, rows):
        scored = []
        excluded = {}
        skipped_months = set()
        for row in rows:
            key = wf.mt.fixture_identity_value(row)
            month = str(row.get("kickoff"))[:7]
            if (
                params.get("marker") == "baseline"
                and month in baseline_missing_months
                and month not in skipped_months
            ):
                skipped_months.add(month)
                excluded[key] = "unscored_fixture"
            else:
                scored.append(key)
        return _identities(scored, excluded)

    def fake_report(params, sport, rows, **kwargs):
        return {
            "status": "OK",
            "overall": {
                "samples": len(rows),
                "accuracy": 0.5,
                "accuracy_ci95": [0.4, 0.6],
                "log_loss": 0.7,
                "brier": 0.25,
                "skipped_unseen_teams": 0,
            },
        }

    monkeypatch.setattr(wf.mt, "scored_fixture_identities", fake_identities)
    monkeypatch.setattr(wf.mt, "primary_pick_report", fake_report)


def test_candidate_fit_failure_is_reported_as_a_failed_fold(monkeypatch):
    def boom(rows, settings):
        raise RuntimeError("fit exploded")

    monkeypatch.setattr(wf.mt, "fit_football_model", boom)
    report = _run(monkeypatch, _rows(90), folds=2, eval_fraction=0.8)
    failed = [fold for fold in report["folds"] if fold["status"] == "FAILED"]
    assert failed
    assert "candidate fit failed" in failed[0]["reason"]
    assert report["status"] == "INSUFFICIENT_DATA"


def test_mixed_folds_pool_only_conclusive_paired_folds(monkeypatch):
    rows = _rows(160, step_days=4)
    _patch_fake_models(monkeypatch, set())
    baseline_report = _run(monkeypatch, rows, folds=3, eval_fraction=0.9)
    first_period = baseline_report["folds"][0]["evaluation_start_utc"][:7]
    # The baseline loses every fixture of the earliest evaluated period; the
    # other folds stay paired.
    _patch_fake_models(monkeypatch, {first_period})
    report = _run(monkeypatch, rows, folds=3, eval_fraction=0.9)
    statuses = report["fold_statuses"]
    assert statuses.get("INCONCLUSIVE")
    assert statuses.get("OK")
    inconclusive = [f for f in report["folds"] if f["status"] == "INCONCLUSIVE"]
    assert inconclusive[0]["reason"] == "fixture_population_mismatch"
    assert inconclusive[0]["candidate"] is None
    assert report["paired_population_summary"]["folds_pooled"] == statuses["OK"]
    valid_samples = sum(
        fold["candidate"]["samples"]
        for fold in report["folds"]
        if fold["status"] == "OK" and fold["candidate"]
    )
    assert report["candidate"]["samples"] == valid_samples
