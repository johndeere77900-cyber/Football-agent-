"""P3 regression tests: rollback fail-closed and competition-aware fingerprints.

Covers the two follow-up findings on PR #67:
1. Rollback must refuse unverified football artifacts and leave the active row
   unchanged.
2. Target fingerprints must include normalised competition identity.
"""

from __future__ import annotations

import copy
import datetime as _dt

import pytest

import fixture_identity
import historical_target_policy
import model_training as mt

SPEED = {"min_train_samples": 20, "min_eval_samples": 10, "iterations": 25}

# A status change needs the production validation minimum (300 samples), so the
# corpora below produce more than that in one chronological validation period.
_CORPUS_START = _dt.date(2015, 1, 1)
_PROMOTION_CORPUS = 2600


@pytest.fixture(autouse=True)
def fresh_historical_source(monkeypatch):
    """The promotion freshness gate reads current history; keep it offline."""

    def load(sport, cutoff):
        if sport == "basketball":
            return _basketball_rows()
        return _football_rows()

    monkeypatch.setattr(mt, "load_rows", load)


def _football_rows(count: int = _PROMOTION_CORPUS):
    teams = ["A", "B", "C", "D"]
    rows = []
    for index in range(count):
        kickoff = _CORPUS_START + _dt.timedelta(days=index)
        rows.append(
            {
                "fixture_id": index,
                "source": "synthetic",
                "league_id": 39,
                "season": 2025,
                "kickoff_at": f"{kickoff.isoformat()}T15:00:00+00:00",
                "status_short": "FT",
                "home_team": teams[index % 4],
                "away_team": teams[(index + 1) % 4],
                "canonical_home_id": teams[index % 4],
                "canonical_away_id": teams[(index + 1) % 4],
                "home_goals": index % 3,
                "away_goals": (index + 1) % 2,
            }
        )
    return rows


def _basketball_rows(count: int = _PROMOTION_CORPUS):
    rows = []
    for index in range(count):
        kickoff = _CORPUS_START + _dt.timedelta(days=index)
        rows.append(
            {
                "fixture_id": index,
                "source": "synthetic",
                "league_id": 1,
                "season": 2025,
                "kickoff_at": f"{kickoff.isoformat()}T15:00:00+00:00",
                "status_short": "FT",
                "home_team": f"T{index % 10}",
                "away_team": f"T{(index + 1) % 10}",
                "home_team_id": f"T{index % 10}",
                "away_team_id": f"T{(index + 1) % 10}",
                "canonical_home_id": f"T{index % 10}",
                "canonical_away_id": f"T{(index + 1) % 10}",
                "home_points": 100 + index % 20,
                "away_points": 95 + index % 15,
                "season_type": "regular_season",
            }
        )
    return rows


def _verified_params(rows):
    dataset = mt.build_dataset("football", rows, "2026-01-01")
    return mt.fit_football_model(dataset["rows"], SPEED, target="regulation"), dataset


def _setup_two_verified():
    rows = _football_rows()
    ds1 = mt.build_dataset("football", rows, "2026-01-01")
    first = mt.train_candidate("football", ds1, settings=SPEED, persist=True)
    mt.establish_baseline(first["version"], reason="test baseline")

    ds2 = mt.build_dataset("football", rows, "2026-01-02")
    second = mt.train_candidate(
        "football", ds2, settings=SPEED, persist=True, incumbent=mt.active_artifact("football")
    )
    mt.promote(second["version"])
    return first, second


# --------------------------------------------------------------- rollback


def test_rollback_refuses_legacy_football_artifact_missing_target_provenance():
    first, second = _setup_two_verified()
    active_before = mt.active_artifact("football")["version"]

    legacy_params, dataset = _verified_params(_football_rows())
    legacy_params = {k: v for k, v in legacy_params.items() if k != "training_target"}
    mt.save_artifact(
        {
            "version": "football-legacy-rollback",
            "sport": "football",
            "status": "retired",
            "training_cutoff": dataset["cutoff"],
            "dataset_fingerprint": "0" * 64,
            "params": legacy_params,
            "metrics": {"samples": 0},
        }
    )

    with pytest.raises(mt.TrainingError, match="not a verified"):
        mt.rollback("football", "legacy", expected_active_version=second["version"])

    assert mt.active_artifact("football")["version"] == active_before


def test_rollback_refuses_unsupported_or_outdated_football_provenance():
    first, second = _setup_two_verified()
    active_before = mt.active_artifact("football")["version"]

    verified_params, dataset = _verified_params(_football_rows())
    for overrides in (
        {"target_policy_version": "historical-targets-v0"},
        {"model_eligibility_policy_version": "model-eligibility-v0"},
        {"training_target": "regulation_and_full"},
        {"kind": "football_unknown_model"},
    ):
        params = {**verified_params, **overrides}
        mt.save_artifact(
            {
                "version": f"football-bad-{list(overrides)[0]}",
                "sport": "football",
                "status": "retired",
                "training_cutoff": dataset["cutoff"],
                "dataset_fingerprint": "0" * 64,
                "params": params,
                "metrics": {"samples": 0},
            }
        )

    # Make the most recently retired one the unsupported-provenance artifact by
    # saving it last.
    bad_params = {**verified_params, "target_policy_version": "historical-targets-v0"}
    mt.save_artifact(
        {
            "version": "football-outdated-provenance",
            "sport": "football",
            "status": "retired",
            "training_cutoff": dataset["cutoff"],
            "dataset_fingerprint": "0" * 64,
            "params": bad_params,
            "metrics": {"samples": 0},
        }
    )

    with pytest.raises(mt.TrainingError):
        mt.rollback("football", "bad", expected_active_version=second["version"])

    assert mt.active_artifact("football")["version"] == active_before


def test_failed_rollback_leaves_current_active_unchanged():
    first, second = _setup_two_verified()
    active_before = mt.active_artifact("football")["version"]

    verified_params, dataset = _verified_params(_football_rows())
    legacy_params = {k: v for k, v in verified_params.items() if k != "training_target"}
    mt.save_artifact(
        {
            "version": "football-legacy-active-check",
            "sport": "football",
            "status": "retired",
            "training_cutoff": dataset["cutoff"],
            "dataset_fingerprint": "0" * 64,
            "params": legacy_params,
            "metrics": {"samples": 0},
        }
    )

    try:
        mt.rollback("football", "legacy", expected_active_version=second["version"])
    except mt.TrainingError:
        pass
    else:
        raise AssertionError("rollback should have failed")

    assert mt.active_artifact("football")["version"] == active_before == second["version"]


def test_rollback_succeeds_for_verified_regulation_football_artifact():
    first, second = _setup_two_verified()
    result = mt.rollback("football", "degraded", expected_active_version=second["version"])
    assert result["restored"] == first["version"]
    assert mt.active_artifact("football")["version"] == first["version"]


def test_basketball_rollback_remains_unchanged():
    rows = _basketball_rows()
    ds1 = mt.build_dataset("basketball", rows, "2026-01-01")
    first = mt.train_candidate("basketball", ds1, settings=SPEED, persist=True)
    mt.establish_baseline(first["version"], reason="test baseline")

    ds2 = mt.build_dataset("basketball", rows, "2026-01-02")
    second = mt.train_candidate(
        "basketball", ds2, settings=SPEED, persist=True, incumbent=mt.active_artifact("basketball")
    )
    mt.promote(second["version"])

    result = mt.rollback("basketball", "degraded", expected_active_version=second["version"])
    assert result["restored"] == first["version"]
    assert mt.active_artifact("basketball")["version"] == first["version"]


# ---------------------------------------------------------- fingerprints


def test_changing_only_league_id_changes_football_target_fingerprint():
    base_row = {
        "fixture_key": "f1",
        "kickoff": "2025-01-01T15:00:00+00:00",
        "home": "a",
        "away": "b",
        "canonical_home_id": "a",
        "canonical_away_id": "b",
        "home_score": 1,
        "away_score": 1,
        "status_short": "FT",
        "league_id": 39,
        "targets": {
            "full_home_score": 1,
            "full_away_score": 1,
            "regulation_home_score": 1,
            "regulation_away_score": 1,
        },
    }
    changed = copy.deepcopy(base_row)
    changed["league_id"] = 40

    for target in ("regulation", "full"):
        assert mt.target_fingerprint([base_row], "football", target) != mt.target_fingerprint(
            [changed], "football", target
        )


def test_identical_eligible_datasets_produce_identical_fingerprints():
    rows = _football_rows()
    first = mt.build_dataset("football", rows, "2026-01-01")
    second = mt.build_dataset("football", [dict(r) for r in rows], "2026-01-01")
    assert first["fingerprints"] == second["fingerprints"]
    assert first["fingerprints"]["regulation"] == first["fingerprint"]


def test_unresolved_and_quarantined_rows_cannot_change_fingerprints():
    eligible = _football_rows()
    baseline = mt.build_dataset("football", eligible, "2026-01-01")

    unresolved = {
        "fixture_id": 999,
        "source": "synthetic",
        "league_id": 39,
        "season": 2025,
        "kickoff_at": "2025-01-10T15:00:00+00:00",
        "status_short": "FT",
        "home_team": "A",
        "away_team": "B",
        "canonical_home_id": None,
        "canonical_away_id": None,
        "home_goals": 12,
        "away_goals": 0,
    }
    polluted = mt.build_dataset("football", eligible + [unresolved], "2026-01-01")
    assert polluted["fingerprints"] == baseline["fingerprints"]


def test_quarantined_rows_cannot_change_fingerprints():
    base_row = {
        "fixture_key": "f1",
        "kickoff": "2025-01-01T15:00:00+00:00",
        "home": "a",
        "away": "b",
        "canonical_home_id": "a",
        "canonical_away_id": "b",
        "home_score": 1,
        "away_score": 1,
        "status_short": "FT",
        "league_id": 39,
        "identity_status": "RESOLVED",
        "targets": {
            "full_home_score": 1,
            "full_away_score": 1,
            "regulation_home_score": 1,
            "regulation_away_score": 1,
        },
    }
    quarantined = copy.deepcopy(base_row)
    quarantined["fixture_key"] = "f2"
    quarantined["identity_status"] = "QUARANTINED"
    quarantined["home_score"] = 99
    quarantined["away_score"] = 0

    for target in ("regulation", "full"):
        assert mt.target_fingerprint([base_row], "football", target) == mt.target_fingerprint(
            [base_row, quarantined], "football", target
        )
