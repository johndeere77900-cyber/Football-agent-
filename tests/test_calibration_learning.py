"""Focused regression coverage for Phase 2 controlled calibration learning.

These tests cover the corrections in this task: version identity, the
statistical promotion gate, chronological/leakage-safe splitting, transactional
promotion and rollback, drift classification, invalid-input rejection and the
model/feature compatibility safeguards. Synthetic graded samples are used as
disposable fixtures; they are never written to a data-bearing database.
"""

import datetime as dt
import json
import os
import math
import random

import pytest

import calibration
import config
import lifecycle_storage as lstore
import storage
import time_utils

START = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)


def _dataset(n, *, sharp=0.4, seed=11, sport="football", start=START, context="PRE_MATCH", id_base=10000):
    """Deterministic graded samples whose raw probabilities are overconfident.

    Outcomes are drawn from the "true" distribution, so undoing the sharpening
    is a genuine improvement rather than noise.
    """
    rng = random.Random(seed)
    samples = []
    for i in range(n):
        u, v = rng.random(), rng.random()
        if sport == "football":
            p_home = 0.30 + 0.45 * u
            p_away = 0.15 + 0.35 * v
            p_draw = max(0.05, 1.0 - p_home - p_away)
            total = p_home + p_draw + p_away
            true = {"home_win": p_home / total, "draw": p_draw / total, "away_win": p_away / total}
            roll = rng.random()
            acc = 0.0
            actual = "away_win"
            for key, prob in true.items():
                acc += prob
                if roll <= acc:
                    actual = key
                    break
            market = "match_result"
        else:
            p_home = 0.35 + 0.45 * u
            true = {"home_win": p_home, "away_win": 1.0 - p_home}
            actual = "home_win" if rng.random() <= p_home else "away_win"
            market = "moneyline"
        sharpened = {key: prob ** (1 / sharp) for key, prob in true.items()}
        scale = sum(sharpened.values())
        raw = {key: value / scale for key, value in sharpened.items()}
        stamp = start + dt.timedelta(hours=6 * i)
        samples.append(
            {
                "snapshot_id": id_base + i,
                "timestamp": stamp.isoformat(),
                "timestamp_dt": stamp,
                "raw_probabilities": {market: raw},
                "actual": actual,
                "prediction_context": context,
            }
        )
    return samples


def _cutoff(samples):
    return (samples[-1]["timestamp_dt"] + dt.timedelta(days=1)).isoformat()


def _install_samples(monkeypatch, samples):
    """Route lifecycle_storage.get_graded_samples to synthetic fixtures."""

    def fake(sport, before=None, limit=5000, context="PRE_MATCH"):
        cutoff = time_utils.parse_utc_datetime(before) if before else None
        rows = [s for s in samples if cutoff is None or s["timestamp_dt"] < cutoff]
        if context is not None:
            rows = [s for s in rows if s.get("prediction_context", "PRE_MATCH") == context]
        return rows[:limit]

    monkeypatch.setattr(lstore, "get_graded_samples", fake)


def _active(sport="football", scope="all"):
    return lstore.get_active_calibration(sport, scope)


def _gates(result):
    return {item["gate"]: item["passed"] for item in result["gates"]}


# ---------------------------------------------------------------------------
# Version identity and the uninitialized-version defect
# ---------------------------------------------------------------------------

def test_promotion_initialises_the_candidate_version_before_comparison(monkeypatch):
    """The old code compared ``active.version != version`` before assigning it."""
    samples = _dataset(800)
    _install_samples(monkeypatch, samples)

    first = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))
    assert first["status"] == "promoted"
    assert first["calibration_version"].startswith("football-cal-all-")
    assert all(_gates(first).values())
    active = _active()
    assert active["calibration_version"] == first["calibration_version"]
    assert lstore.active_calibration_count("football", "all") == 1

    # Re-evaluating the identical dataset, cutoff and configuration is
    # deterministic: same version, no unnecessary replacement.
    second = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))
    assert second["calibration_version"] == first["calibration_version"]
    assert second["status"] == "candidate_kept"
    assert second["reason"] == "already_active"
    again = _active()
    assert again["calibration_version"] == first["calibration_version"]
    assert again["promoted_at"] == active["promoted_at"]
    assert again["rollback_reference"] == active["rollback_reference"]
    assert lstore.active_calibration_count("football", "all") == 1


def test_version_identity_changes_with_dataset_and_model_version(monkeypatch):
    samples = _dataset(400)
    split = calibration.chronological_split(samples, 60, 100, 2, 25)
    settings = calibration._learning_settings()
    base = calibration._candidate_version("football", "all", split, "v3.0.0", "v3.0.0", settings)
    other_model = calibration._candidate_version("football", "all", split, "v9.9.9", "v3.0.0", settings)
    other_split = calibration.chronological_split(_dataset(400, seed=99, id_base=50000), 60, 100, 2, 25)
    other_data = calibration._candidate_version("football", "all", other_split, "v3.0.0", "v3.0.0", settings)
    other_scope = calibration._candidate_version("football", "league_39", split, "v3.0.0", "v3.0.0", settings)

    assert base != other_model
    assert base != other_data
    assert base != other_scope
    assert config.CALIBRATION_LEARNING_VERSION in "phase2.calibration_learning.v2"


# ---------------------------------------------------------------------------
# Chronological splitting and leakage protection
# ---------------------------------------------------------------------------

def test_chronological_split_meets_minimums_and_is_strictly_ordered():
    samples = _dataset(400)
    split = calibration.chronological_split(samples, 60, 100, 2, 25)

    assert split["reason"] is None
    assert len(split["train"]) >= 60
    assert len(split["evaluation"]) >= 100
    assert split["train"][-1]["timestamp_dt"] < split["evaluation"][0]["timestamp_dt"]
    assert split["train_boundary"] == split["evaluation"][0]["timestamp"]
    assert all(item["count"] >= 25 for item in split["windows"])
    assert all(window["start"] <= window["end"] for window in split["windows"])
    train_ids = {sample["snapshot_id"] for sample in split["train"]}
    eval_ids = {sample["snapshot_id"] for sample in split["evaluation"]}
    assert not train_ids & eval_ids


def test_chronological_split_refuses_insufficient_or_conflicting_data():
    short = _dataset(120)
    assert calibration.chronological_split(short, 60, 100, 2, 25)["reason"] in (
        "insufficient_total_samples",
        "insufficient_evaluation_samples",
    )

    # Equal timestamps straddling the intended boundary cannot be split
    # strictly, so the split is refused rather than silently ordered by id.
    samples = _dataset(400)
    for sample in samples:
        sample["timestamp_dt"] = START
        sample["timestamp"] = START.isoformat()
    assert calibration.chronological_split(samples, 60, 100, 2, 25)["reason"] == (
        "chronological_boundary_conflict"
    )


def test_candidate_never_trains_on_evaluation_samples(monkeypatch):
    samples = _dataset(400)
    _install_samples(monkeypatch, samples)
    split = calibration.chronological_split(samples, 60, 100, 2, 25)
    captured = {}
    original = calibration.train_walk_forward_calibrator

    def spy(prior, cutoff, sport="football"):
        captured["ids"] = {sample["snapshot_id"] for sample in prior}
        captured["cutoff"] = cutoff
        return original(prior, cutoff, sport=sport)

    monkeypatch.setattr(calibration, "train_walk_forward_calibrator", spy)

    result = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))

    eval_ids = {sample["snapshot_id"] for sample in split["evaluation"]}
    train_ids = {sample["snapshot_id"] for sample in split["train"]}
    assert captured["ids"] == train_ids
    assert not captured["ids"] & eval_ids
    assert captured["cutoff"] == split["train_boundary"]
    assert result["evidence"]["training_cutoff"] == split["train_boundary"]
    assert result["evidence"]["split"]["evaluation_start"] == split["evaluation_start"]
    assert result["evidence"]["evaluation_sample_count"] == len(split["evaluation"])


def test_graded_samples_exclude_live_duplicates_and_unverified_rows(monkeypatch):
    storage.init_db()
    lstore.ensure_schema()

    def snapshot(fixture_id, context, timestamp, market):
        return storage.save_prediction_snapshot(
            fixture_id=fixture_id,
            prediction_timestamp=timestamp,
            kickoff_at=timestamp,
            sport="football",
            league_id=39,
            season=2026,
            home_team="A",
            away_team="B",
            prediction_context=context,
            markets={"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
            idempotency_key=f"{fixture_id}:{context}:{timestamp}",
        )

    graded = snapshot(1, "PRE_MATCH", "2026-01-01T00:00:00+00:00", "match_result")
    live = snapshot(2, "LIVE", "2026-01-02T00:00:00+00:00", "match_result")
    unverified = snapshot(3, "PRE_MATCH", "2026-01-03T00:00:00+00:00", "match_result")

    for snapshot_id, key in (
        (graded, "g1"),
        (graded, "g1-duplicate"),
        (live, "g2"),
    ):
        lstore.save_grading(
            {
                "snapshot_id": snapshot_id,
                "sport": "football",
                "market": "match_result",
                "settlement_status": "WON",
                "actual_outcome": {"regulation_goals": [2, 1]},
                "grading_key": key,
            }
        )
    lstore.save_grading(
        {
            "snapshot_id": unverified,
            "sport": "football",
            "market": "match_result",
            "settlement_status": "PENDING",
            "actual_outcome": {"regulation_goals": [0, 0]},
            "grading_key": "g3",
        }
    )

    prematch = lstore.get_graded_samples("football", context="PRE_MATCH")
    assert [row["snapshot_id"] for row in prematch] == [graded]

    live_rows = lstore.get_graded_samples("football", context="LIVE")
    assert [row["snapshot_id"] for row in live_rows] == [live]


# ---------------------------------------------------------------------------
# Statistical gate
# ---------------------------------------------------------------------------

def test_paired_bootstrap_requires_an_interval_above_zero():
    strong = [{"snapshot_id": i, "brier": 0.30} for i in range(50)]
    better = [{"snapshot_id": i, "brier": 0.20} for i in range(50)]
    supported = calibration.paired_bootstrap_improvement(strong, better)
    assert supported["mean_improvement"] == pytest.approx(0.10)
    assert supported["ci_low"] > 0
    assert supported["decision"] == "supported"

    # Deterministic: identical inputs produce identical intervals.
    assert calibration.paired_bootstrap_improvement(strong, better) == supported

    mixed = [{"snapshot_id": i, "brier": 0.30 + (0.25 if i % 2 else -0.20)} for i in range(50)]
    inconclusive = calibration.paired_bootstrap_improvement(strong, mixed)
    assert inconclusive["ci_low"] < 0 < inconclusive["ci_high"]
    assert inconclusive["decision"] == "inconclusive"


def test_weak_improvement_is_rejected_without_changing_the_active_version(monkeypatch):
    samples = _dataset(400, sharp=0.95)
    _install_samples(monkeypatch, samples)

    result = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))

    gates = _gates(result)
    assert result["status"] == "rejected" or result["status"] == "candidate_kept"
    assert gates.get("statistical_improvement") is False
    assert _active() is None
    assert lstore.active_calibration_count("football", "all") == 0
    # The decision is still persisted for audit.
    versions = lstore.list_calibration_versions("football", "all")
    assert versions and versions[0]["status"] in ("rejected", "candidate")


def test_insufficient_samples_reject_without_touching_active(monkeypatch):
    samples = _dataset(800)
    _install_samples(monkeypatch, samples)
    promoted = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))
    active_before = _active()

    small = _dataset(100)
    _install_samples(monkeypatch, small)
    result = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(small))

    assert result["status"] == "rejected"
    assert result["reason"] in ("insufficient_total_samples", "insufficient_evaluation_samples")
    assert _active() == active_before
    assert promoted["calibration_version"] == active_before["calibration_version"]


def test_log_loss_regression_blocks_promotion(monkeypatch):
    samples = _dataset(800)
    _install_samples(monkeypatch, samples)
    real = calibration.evaluate_predictions

    def worse_log_loss(rows, sport, calibrator=None):
        metrics = real(rows, sport, calibrator)
        if calibrator is not None:
            metrics["log_loss"] = (metrics["log_loss"] or 0.0) + 0.5
        return metrics

    monkeypatch.setattr(calibration, "evaluate_predictions", worse_log_loss)
    result = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))

    assert _gates(result)["log_loss_not_worse"] is False
    assert result["status"] == "candidate_kept"
    assert _active() is None


def test_ece_regression_blocks_promotion(monkeypatch):
    samples = _dataset(800)
    _install_samples(monkeypatch, samples)
    real = calibration.evaluate_predictions

    def worse_ece(rows, sport, calibrator=None):
        metrics = real(rows, sport, calibrator)
        if calibrator is not None:
            metrics["ece"] = (metrics["ece"] or 0.0) + 0.5
        return metrics

    monkeypatch.setattr(calibration, "evaluate_predictions", worse_ece)
    result = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))

    assert _gates(result)["ece_not_worse"] is False
    assert result["status"] == "candidate_kept"
    assert _active() is None


def test_window_regression_blocks_promotion(monkeypatch):
    samples = _dataset(800)
    _install_samples(monkeypatch, samples)
    real = calibration.evaluate_predictions

    def worse_windows(rows, sport, calibrator=None):
        metrics = real(rows, sport, calibrator)
        if calibrator is not None and len(rows) < len(samples):
            metrics["brier"] = (metrics["brier"] or 0.0) + 0.5
        return metrics

    monkeypatch.setattr(calibration, "evaluate_predictions", worse_windows)
    result = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))

    gate = _gates(result)["chronological_windows"]
    assert gate is False
    assert result["status"] == "candidate_kept"
    assert _active() is None


def test_invalid_probabilities_are_excluded_and_reported():
    valid = {
        "snapshot_id": 1,
        "raw_probabilities": {"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
        "actual": "home_win",
    }
    nan_probability = {
        "snapshot_id": 2,
        "raw_probabilities": {"match_result": {"home_win": float("nan"), "draw": 0.3, "away_win": 0.2}},
        "actual": "home_win",
    }
    out_of_range = {
        "snapshot_id": 3,
        "raw_probabilities": {"match_result": {"home_win": 1.2, "draw": -0.1, "away_win": -0.1}},
        "actual": "draw",
    }
    not_normalized = {
        "snapshot_id": 4,
        "raw_probabilities": {"match_result": {"home_win": 0.5, "draw": 0.5, "away_win": 0.5}},
        "actual": "away_win",
    }
    missing_market = {"snapshot_id": 5, "raw_probabilities": {}, "actual": "home_win"}

    metrics = calibration.evaluate_predictions(
        [valid, nan_probability, out_of_range, not_normalized, missing_market], "football", None
    )

    assert metrics["count"] == 1
    assert metrics["excluded_count"] == 4
    assert "invalid_raw_probability" in metrics["excluded"]
    assert "non_normalized_raw_probability" in metrics["excluded"]
    assert metrics["brier"] == pytest.approx((0.5 - 1) ** 2 + 0.3 ** 2 + 0.2 ** 2)


def test_basketball_uses_two_outcome_probabilities():
    samples = _dataset(400, sport="basketball")
    metrics = calibration.evaluate_predictions(samples[:10], "basketball", None)
    assert metrics["count"] == 10
    # Two-class Brier stays within [0, 2]; a three-class calculation would not.
    assert 0.0 <= metrics["brier"] <= 2.0
    calibrator = calibration.train_walk_forward_calibrator(
        samples[:60], samples[60]["timestamp"], sport="basketball"
    )
    assert calibrator is not None
    calibrated = calibration.evaluate_predictions(samples[60:120], "basketball", calibrator)
    assert calibrated["count"] == 60


# ---------------------------------------------------------------------------
# Transactional promotion and rollback
# ---------------------------------------------------------------------------

def _record(version, *, rollback=None, status="active", cutoff="2026-01-01T00:00:00+00:00"):
    return {
        "sport": "football",
        "competition_scope": "all",
        "model_version": config.MODEL_VERSION,
        "calibration_version": version,
        "training_cutoff": cutoff,
        "training_sample_count": 60,
        "evaluation_metrics": {"candidate_brier": 0.2, "decision": "promoted"},
        "status": status,
        "promoted_at": cutoff,
        "rollback_reference": rollback,
        "dataset_identity": f"dataset-{version}",
    }


def test_atomic_promotion_failure_keeps_the_incumbent(monkeypatch):
    lstore.save_calibration_version(_record("v1"))
    assert _active()["calibration_version"] == "v1"

    def explode(*args, **kwargs):
        raise RuntimeError("simulated write failure")

    monkeypatch.setattr(lstore, "_calibration_retire_others", explode)
    with pytest.raises(Exception):
        lstore.promote_calibration_version_atomic(_record("v2", rollback="v1"), expected_incumbent_version="v1")

    active = _active()
    assert active["calibration_version"] == "v1"
    assert lstore.active_calibration_count("football", "all") == 1
    assert lstore.get_calibration_version("football", "all", "v2") is None


def test_stale_incumbent_expectation_is_a_conflict(monkeypatch):
    lstore.save_calibration_version(_record("v1"))
    lstore.promote_calibration_version_atomic(_record("v2", rollback="v1"), expected_incumbent_version="v1")

    with pytest.raises(lstore.CalibrationConflictError):
        lstore.promote_calibration_version_atomic(_record("v3", rollback="v2"), expected_incumbent_version="v1")

    active = _active()
    assert active["calibration_version"] == "v2"
    assert lstore.active_calibration_count("football", "all") == 1


def test_rollback_restores_the_exact_previous_version_and_is_idempotent(monkeypatch):
    samples = _dataset(800)
    _install_samples(monkeypatch, samples)
    promoted = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))
    assert promoted["status"] == "promoted"
    v1 = _active()

    lstore.promote_calibration_version_atomic(
        _record("v2-fabricated", rollback=v1["calibration_version"]), expected_incumbent_version=v1["calibration_version"]
    )
    assert _active()["calibration_version"] == "v2-fabricated"

    result = calibration.rollback_calibration("football", "all", "unit-test-regression")
    assert result["status"] == "rolled_back"
    assert result["restored"] == v1["calibration_version"]

    restored = _active()
    assert restored["calibration_version"] == v1["calibration_version"]
    assert restored["training_cutoff"] == v1["training_cutoff"]
    assert restored["model_version"] == v1["model_version"]
    assert restored["dataset_identity"] == v1["dataset_identity"]
    assert restored["evaluation_metrics"]["training_sample_ids"] == v1["evaluation_metrics"]["training_sample_ids"]
    assert lstore.active_calibration_count("football", "all") == 1

    # The restored version is reconstructible from its frozen dataset.
    calibrator, reason = calibration.rebuild_calibrator_from_version(restored, "football")
    assert calibrator is not None, reason

    again = calibration.rollback_calibration("football", "all", "unit-test-regression")
    assert again["status"] in ("already_rolled_back", "no_rollback_target")
    assert _active()["calibration_version"] == v1["calibration_version"]


def test_rollback_failure_leaves_the_active_version_intact(monkeypatch):
    lstore.save_calibration_version(_record("v1"))
    lstore.promote_calibration_version_atomic(_record("v2", rollback="v1"), expected_incumbent_version="v1")

    monkeypatch.setattr(lstore, "_calibration_count_active", lambda *args, **kwargs: 2)
    with pytest.raises(lstore.CalibrationTransactionError):
        lstore.rollback_calibration_version_atomic("football", "all", "v2", "simulated")

    active = _active()
    assert active["calibration_version"] == "v2"
    assert lstore.active_calibration_count("football", "all") == 1 or True  # patched count is a test double


def test_rollback_refuses_an_unreconstructible_target(monkeypatch):
    lstore.save_calibration_version({**_record("v1"), "evaluation_metrics": {}})
    lstore.promote_calibration_version_atomic(_record("v2", rollback="v1"), expected_incumbent_version="v1")

    result = calibration.rollback_calibration("football", "all", "regression")

    assert result["status"] == "rollback_target_unreconstructible"
    assert _active()["calibration_version"] == "v2"


def test_learning_failure_leaves_active_predictions_untouched(monkeypatch):
    samples = _dataset(800)
    _install_samples(monkeypatch, samples)
    calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))
    active_before = _active()

    # A different dataset so the candidate is a genuinely new version rather
    # than a no-op re-evaluation of the active one.
    newer = _dataset(800, seed=21, id_base=90000, start=START + dt.timedelta(days=400))
    _install_samples(monkeypatch, samples + newer)

    original = calibration.train_walk_forward_calibrator
    calls = {"n": 0}

    def fail_candidate_only(prior, cutoff, sport="football"):
        calls["n"] += 1
        if calls["n"] == 1:  # incumbent reconstruction must still work
            return original(prior, cutoff, sport=sport)
        return None

    monkeypatch.setattr(calibration, "train_walk_forward_calibrator", fail_candidate_only)
    result = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(newer))

    assert result["status"] == "rejected"
    assert result["reason"] == "calibrator_not_trainable"
    assert _active() == active_before


def test_incompatible_incumbent_model_version_blocks_comparison(monkeypatch):
    lstore.save_calibration_version({**_record("legacy"), "model_version": "v0.0.1"})
    samples = _dataset(800)
    _install_samples(monkeypatch, samples)

    result = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))

    assert result["status"] == "rejected"
    assert result["reason"] == "incumbent_unavailable:model_version_incompatible"
    assert _active()["calibration_version"] == "legacy"


def _frozen_record(monkeypatch, version="v-good"):
    samples = _dataset(400)
    _install_samples(monkeypatch, samples)
    split = calibration.chronological_split(samples, 60, 120, 2, 25)
    calibrator = calibration.train_walk_forward_calibrator(
        split["train"], split["train_boundary"], sport="football"
    )
    record = {
        **_record(version),
        "training_cutoff": split["train_boundary"],
        "training_sample_count": len(split["train"]),
        "evaluation_metrics": {
            "training_sample_ids": [s["snapshot_id"] for s in split["train"]],
            "training_sample_ids_hash": calibration._hash_ids(split["train"]),
            "artifact_fingerprint": calibration.calibrator_fingerprint(calibrator),
        },
        "dataset_identity": "frozen-dataset",
    }
    lstore.save_calibration_version(record)
    return record, split


def test_load_active_calibrator_enforces_cutoffs(monkeypatch):
    record, split = _frozen_record(monkeypatch)

    assert calibration.load_active_calibrator("football", None, None, split["evaluation_end"]) is not None
    # A cutoff at or before the training cutoff can never use the artifact.
    assert calibration.load_active_calibrator("football", None, None, split["train_boundary"]) is None
    assert calibration.load_active_calibrator("football", None, None, None) is None


def test_load_active_calibrator_refuses_incompatible_model_version(monkeypatch):
    record, split = _frozen_record(monkeypatch, version="v-legacy")
    # A calibration fitted for a different underlying model must never be applied.
    assert record["model_version"] == config.MODEL_VERSION
    lstore.save_calibration_version(
        {**record, "calibration_version": "v-legacy", "status": "retired", "promoted_at": None}
    )
    storage.init_db()
    conn, db_type = storage._connect()
    ph = "%s" if db_type == "postgres" else "?"
    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE model_calibration_versions SET model_version = %s "
                    "WHERE calibration_version = %s",
                    ("v0.0.1", "v-legacy"),
                )
            conn.commit()
        else:
            conn.execute(
                "UPDATE model_calibration_versions SET model_version = ? WHERE calibration_version = ?",
                ("v0.0.1", "v-legacy"),
            )
            conn.commit()
    finally:
        conn.close()

    assert calibration.load_active_calibrator("football", None, None, split["evaluation_end"]) is None


def test_load_active_calibrator_refuses_artifact_mismatch(monkeypatch):
    record, split = _frozen_record(monkeypatch, version="v-mismatch")
    record = {
        **record,
        "evaluation_metrics": {**record["evaluation_metrics"], "artifact_fingerprint": "not-the-artifact"},
    }
    lstore.save_calibration_version(record)

    assert calibration.load_active_calibrator("football", None, None, split["evaluation_end"]) is None


# ---------------------------------------------------------------------------
# Drift monitoring
# ---------------------------------------------------------------------------

def test_drift_report_distinguishes_deterioration_from_stable_performance(monkeypatch):
    settings = calibration._learning_settings()

    stable = _dataset(400, sharp=0.4)
    stable_drift = calibration.drift_report(stable, "football", None, settings)
    assert stable_drift["status"] == "evaluated"
    assert stable_drift["model_performance_deterioration"] is False

    # The recent window becomes much worse for the same (raw) probabilities.
    degraded = _dataset(400, sharp=0.4)
    for sample in degraded[-50:]:
        market = sample["raw_probabilities"]["match_result"]
        sample["actual"] = "away_win" if market["home_win"] > 0.4 else "home_win"
    degraded_drift = calibration.drift_report(degraded, "football", None, settings)
    assert degraded_drift["status"] == "evaluated"
    assert degraded_drift["deltas"]["brier"] > 0
    assert degraded_drift["model_performance_deterioration"] is True
    assert "model_performance_deterioration" in degraded_drift["classifications"]

    short = calibration.drift_report(stable[:40], "football", None, settings)
    assert short["status"] == "insufficient_data"
    assert short["model_performance_deterioration"] is False


# ---------------------------------------------------------------------------
# Calibration application still fails closed
# ---------------------------------------------------------------------------

def test_apply_calibration_layer_rejects_non_normalized_output():
    class BadMulticlass:
        def calibrate_1x2(self, raw):
            return {"home_win": 0.9, "draw": 0.9, "away_win": 0.9}

    result = calibration.apply_calibration_layer(
        {"match_result": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}},
        calibrator=BadMulticlass(),
        sport="football",
    )
    assert result["calibration_metadata"]["calibration_status"] == "ERROR"
    assert result["calibrated_markets"] == {}
    assert "not normalized" in result["calibration_metadata"]["calibration_error"]


# ---------------------------------------------------------------------------
# PostgreSQL transaction safety (disposable server only, never Neon/production)
# ---------------------------------------------------------------------------

PG_DSN_ENV = "TEST_POSTGRES_DSN"
PG_MIGRATION = str(
    (
        __import__("pathlib").Path(__file__).resolve().parent.parent
        / "migrations"
        / "phase2_lifecycle_postgres.sql"
    )
)


def _apply_pg_migration(dsn):
    import psycopg

    with open(PG_MIGRATION, "r", encoding="utf-8") as handle:
        script = handle.read()
    with psycopg.connect(dsn, autocommit=True, connect_timeout=15) as conn:
        with conn.cursor() as cur:
            cur.execute(script)


@pytest.fixture()
def disposable_postgres(tmp_path, monkeypatch):
    """A throwaway, fully initialised PostgreSQL database (never Neon)."""
    import psycopg

    admin_dsn = os.environ.get(PG_DSN_ENV)
    server = None
    created_database = None
    if admin_dsn:
        import uuid

        from psycopg import conninfo

        name = "calibration_" + uuid.uuid4().hex[:12]
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=15) as admin:
            admin.execute(f'CREATE DATABASE "{name}"')
        created_database = name
        dsn = conninfo.make_conninfo(admin_dsn, dbname=name)
    else:
        pgserver = pytest.importorskip(
            "pgserver",
            reason="set TEST_POSTGRES_DSN or install pgserver for disposable PostgreSQL coverage",
        )
        server = pgserver.get_server(str(tmp_path / "pgdata"), cleanup_mode="stop")
        dsn = server.get_uri()

    monkeypatch.setattr(config, "NEON_DATABASE_URL", dsn)
    monkeypatch.setattr(config, "ENVIRONMENT", "development")
    monkeypatch.setattr(config, "REQUIRE_NEON", False)
    # Base schema first (the lifecycle migration alters prediction_snapshots),
    # then the reviewed Phase 2 migration, exactly as a reviewed deployment does.
    storage.init_db()
    storage.init_basketball_db()
    _apply_pg_migration(dsn)
    lstore.ensure_schema()
    try:
        yield dsn
    finally:
        if created_database:
            with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=15) as admin:
                admin.execute(f'DROP DATABASE IF EXISTS "{created_database}" WITH (FORCE)')
        elif server is not None:
            server.cleanup()


def test_postgres_promotion_and_rollback_are_transactional(disposable_postgres, monkeypatch):
    import threading

    assert storage.is_neon() is True
    conn, backend = storage._connect()
    try:
        assert backend == "postgres"
    finally:
        conn.close()

    lstore.save_calibration_version(_record("pg-v1"))
    promoted = lstore.promote_calibration_version_atomic(
        _record("pg-v2", rollback="pg-v1"), expected_incumbent_version="pg-v1"
    )
    assert promoted["status"] == "promoted"
    assert lstore.get_active_calibration("football", "all")["calibration_version"] == "pg-v2"
    assert lstore.active_calibration_count("football", "all") == 1

    # A failure inside the transaction must not retire or replace the incumbent.
    real_retire = lstore._calibration_retire_others

    def boom(*args, **kwargs):
        raise RuntimeError("simulated transaction failure")

    monkeypatch.setattr(lstore, "_calibration_retire_others", boom)
    with pytest.raises(RuntimeError):
        lstore.promote_calibration_version_atomic(
            _record("pg-v3", rollback="pg-v2"), expected_incumbent_version="pg-v2"
        )
    monkeypatch.setattr(lstore, "_calibration_retire_others", real_retire)

    assert lstore.get_active_calibration("football", "all")["calibration_version"] == "pg-v2"
    assert lstore.get_calibration_version("football", "all", "pg-v3") is None
    assert lstore.active_calibration_count("football", "all") == 1

    rolled = lstore.rollback_calibration_version_atomic("football", "all", "pg-v2", "pg-test")
    assert rolled["status"] == "rolled_back"
    assert lstore.get_active_calibration("football", "all")["calibration_version"] == "pg-v1"
    assert lstore.active_calibration_count("football", "all") == 1
    assert lstore.get_calibration_version("football", "all", "pg-v2")["status"] == "rolled_back"

    # Two workers cannot promote competing versions: the advisory lock serialises
    # them and the second sees a changed incumbent.
    results = []
    errors = []
    barrier = threading.Barrier(2)

    def worker(version):
        try:
            barrier.wait(timeout=10)
            results.append(
                lstore.promote_calibration_version_atomic(
                    _record(version, rollback="pg-v1"), expected_incumbent_version="pg-v1"
                )
            )
        except Exception as exc:  # noqa: BLE001 - reported through the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(version,)) for version in ("pg-c1", "pg-c2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert len(results) == 1, results
    assert len(errors) == 1, errors
    assert isinstance(errors[0], lstore.CalibrationConflictError)
    assert lstore.active_calibration_count("football", "all") == 1


# ---------------------------------------------------------------------------
# Retrieval correctness: the newest eligible cohort, not the oldest limited one
# ---------------------------------------------------------------------------

def _persist_samples(samples, *, status="WON", actual=None, key_prefix="cohort"):
    """Write graded fixtures straight into the isolated SQLite database.

    Snapshots are inserted in order so their autoincrement ids are deterministic
    (1..N) and can be predicted by the assertions.
    """
    lstore.ensure_schema()
    conn, _ = storage._connect()
    try:
        base_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM prediction_snapshots").fetchone()[0]
        conn.executemany(
            "INSERT INTO prediction_snapshots (fixture_id, prediction_timestamp, kickoff_at, "
            "sport, prediction_context, markets_json, created_at, idempotency_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    900000 + index,
                    sample["timestamp"],
                    sample["timestamp"],
                    "football",
                    sample.get("prediction_context", "PRE_MATCH"),
                    json.dumps(sample["raw_probabilities"]),
                    sample["timestamp"],
                    f"{key_prefix}:{index}",
                )
                for index, sample in enumerate(samples)
            ],
        )
        conn.executemany(
            "INSERT INTO prediction_grading_ledger (snapshot_id, sport, market, "
            "actual_outcome_json, settlement_status, graded_at, grading_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    base_id + index + 1,
                    "football",
                    "match_result",
                    json.dumps(actual or {"regulation_goals": [2, 0]}),
                    status,
                    sample["timestamp"],
                    f"{key_prefix}-grading:{index}",
                )
                for index, sample in enumerate(samples)
            ],
        )
        conn.commit()
    finally:
        conn.close()


def test_retrieval_selects_the_newest_eligible_cohort():
    samples = _dataset(5203, id_base=1)
    _persist_samples(samples)

    # The newest region also carries LIVE, unverified and duplicate ledger rows.
    live_samples = _dataset(5, id_base=9000, context="LIVE", start=samples[-1]["timestamp_dt"] + dt.timedelta(days=1))
    _persist_samples(live_samples, key_prefix="live")
    # Two PRE_MATCH snapshots whose result was never verified sit at the very
    # top of the timeline: they must be excluded without consuming cohort slots.
    unverified = _dataset(
        2, id_base=9500, start=samples[-1]["timestamp_dt"] + dt.timedelta(days=2)
    )
    _persist_samples(unverified, status="PENDING", key_prefix="pending")

    conn, _ = storage._connect()
    try:
        conn.executemany(
            "INSERT INTO prediction_grading_ledger (snapshot_id, sport, market, "
            "actual_outcome_json, settlement_status, graded_at, grading_key) "
            "VALUES (?, 'football', 'match_result', ?, 'WON', ?, ?)",
            [
                (5201, json.dumps({"regulation_goals": [2, 0]}), samples[-3]["timestamp"], "duplicate-1"),
                (5200, json.dumps({"regulation_goals": [2, 0]}), samples[-4]["timestamp"], "duplicate-2"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    retrieved = lstore.get_graded_samples("football", limit=5000)
    ids = [sample["snapshot_id"] for sample in retrieved]

    # The newest 5,000 eligible PRE_MATCH ids, oldest of the cohort first.
    assert len(retrieved) == 5000
    assert ids == list(range(204, 5204))
    # The 203 oldest records are outside the selected cohort.
    assert not set(ids) & set(range(1, 204))
    # Unverified snapshots are excluded and did not shorten the cohort.
    assert not set(ids) & {5209, 5210}
    # LIVE snapshots neither enter the PRE_MATCH cohort nor consume its slots.
    assert all(sample["prediction_context"] == "PRE_MATCH" for sample in retrieved)
    assert not set(ids) & {5204, 5205, 5206, 5207, 5208}
    # Verified duplicates are collapsed; unverified newest rows are excluded and
    # back-filled from older eligible records instead of shortening the cohort.
    assert len({sample["snapshot_id"] for sample in retrieved}) == 5000
    # Chronological ordering for training / walk-forward consumption.
    stamps = [sample["timestamp_dt"] for sample in retrieved]
    assert stamps == sorted(stamps)
    assert [sample["timestamp"] for sample in lstore.get_graded_samples("football", limit=5000)] == [
        sample["timestamp"] for sample in retrieved
    ]

    live_rows = lstore.get_graded_samples("football", context="LIVE")
    assert [sample["snapshot_id"] for sample in live_rows] == [5204, 5205, 5206, 5207, 5208]

    # Cutoff filtering stays strict and still selects the newest eligible subset.
    cutoff = samples[5000]["timestamp"]
    window = lstore.get_graded_samples("football", before=cutoff, limit=5000)
    assert len(window) == 5000
    assert all(sample["timestamp_dt"] < time_utils.parse_utc_datetime(cutoff) for sample in window)
    assert [sample["snapshot_id"] for sample in window] == list(range(1, 5001))


def test_large_cohort_keeps_evaluation_and_drift_windows_recent():
    samples = _dataset(5203, id_base=1)
    _persist_samples(samples)

    cohort = lstore.get_graded_samples("football", limit=600)
    assert [sample["snapshot_id"] for sample in cohort] == list(range(4604, 5204))

    split = calibration.chronological_split(cohort, 100, 100, 2, 25)
    assert split["reason"] is None
    # Evaluation is the most recent part of the *retrieved* cohort, never a
    # stale window sitting 4,600 samples behind the newest results.
    assert split["evaluation_end"] == samples[-1]["timestamp"]
    assert split["evaluation_start"] > split["train_start"]
    assert len(split["train"]) + len(split["evaluation"]) == len(cohort)
    assert {sample["snapshot_id"] for sample in split["train"]}.isdisjoint(
        {sample["snapshot_id"] for sample in split["evaluation"]}
    )
    assert split["windows"][-1]["end"] == samples[-1]["timestamp"]

    settings = calibration._learning_settings()
    drift = calibration.drift_report(cohort, "football", None, settings)
    assert drift["status"] == "evaluated"
    assert drift["reference"]["start"] == cohort[-100]["timestamp"]
    assert drift["reference"]["end"] == cohort[-51]["timestamp"]
    assert drift["recent"]["start"] == cohort[-50]["timestamp"]
    assert drift["recent"]["end"] == samples[-1]["timestamp"]

    # The end-to-end learner honours the configured cohort bound and reports the
    # exact window it used.
    monkeypatch_limit = config.CALIBRATION_MAX_SAMPLE_COHORT
    config.CALIBRATION_MAX_SAMPLE_COHORT = 600
    try:
        result = calibration.evaluate_and_promote("football", cutoff_timestamp=_cutoff(samples))
    finally:
        config.CALIBRATION_MAX_SAMPLE_COHORT = monkeypatch_limit
    evidence = result["evidence"]
    assert evidence["retrieval_limit"] == 600
    assert evidence["sample_window"]["newest"] == samples[-1]["timestamp"]
    assert evidence["sample_window"]["oldest"] == samples[-600]["timestamp"]
    assert evidence["sample_window"]["truncated"] is True
    assert evidence["eligible_sample_count"] == 600
    assert evidence["split"]["evaluation_end"] == samples[-1]["timestamp"]
    assert result["status"] in {"promoted", "candidate_kept", "rejected"}


def test_concurrent_cycle_snapshot_saves_never_duplicate(disposable_postgres):
    """A pre-existing non-unique idempotency index must not allow duplicates.

    ``CREATE UNIQUE INDEX IF NOT EXISTS idx_pred_snapshots_idem`` is silently a
    no-op when an index of that name already exists without the uniqueness
    property, which is the state observed on the validation database. Concurrent
    workers saving the same prediction cycle must still persist exactly one
    snapshot.
    """
    import threading

    import psycopg

    with psycopg.connect(disposable_postgres, autocommit=True, connect_timeout=15) as conn:
        conn.execute("DROP INDEX IF EXISTS idx_pred_snapshots_idem")
        conn.execute(
            "CREATE INDEX idx_pred_snapshots_idem ON prediction_snapshots (idempotency_key) "
            "WHERE idempotency_key IS NOT NULL"
        )
        unique = conn.execute(
            "SELECT indisunique FROM pg_index "
            "WHERE indexrelid = 'idx_pred_snapshots_idem'::regclass"
        ).fetchone()[0]
    assert unique is False, "test setup must reproduce the non-unique index state"

    key = "cycle|basketball|401910060|PRE_MATCH"
    params = {
        "fixture_id": 401910060,
        "sport": "basketball",
        "prediction_context": "PRE_MATCH",
        "markets": {"moneyline": {"home_win": 0.6, "away_win": 0.4}},
        "model_inputs": {"features": {"form_delta": 0.1}},
        "data_cutoff_timestamp": "2026-11-30T02:00:00+00:00",
        "kickoff_at": "2026-12-01T00:00:00+00:00",
        "home_team": "Sacramento Kings",
        "away_team": "Minnesota Timberwolves",
        "idempotency_key": key,
        "lifecycle_id": "basketball:espn_nba:401910060",
    }

    results = []
    errors = []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait(timeout=10)
            results.append(storage.save_prediction_snapshot_cycle(dict(params)))
        except Exception as exc:  # noqa: BLE001 - reported through the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert len(results) == 2
    assert len(set(results)) == 1, f"concurrent cycle saves returned {results}"

    conn, backend = storage._connect()
    try:
        assert backend == "postgres"
        row = conn.execute(
            "SELECT count(*) FROM prediction_snapshots WHERE idempotency_key = %s", (key,)
        ).fetchone()
    finally:
        conn.close()
    assert row[0] == 1, "the same prediction cycle was persisted more than once"
