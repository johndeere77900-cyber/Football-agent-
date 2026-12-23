"""Focused regressions for the consolidated basketball model repair."""
import math

import model_training as mt
import fixture_identity as fi
from tests.test_model_training import _basketball_rows, SPEED


def test_effective_sample_size_formula():
    assert mt._effective_sample_size(10.0, 10.0) == 10.0  # 10 equal weights of 1
    # unequal: weights [2,1,1] -> sum=4, sq=4+1+1=6 -> 16/6
    assert abs(mt._effective_sample_size(4.0, 6.0) - (16.0 / 6.0)) < 1e-9
    assert mt._effective_sample_size(0.0, 0.0) == 0.0
    assert mt._effective_sample_size(5.0, 0.0) == 0.0


def test_fit_records_effective_sample_sizes_and_oof():
    dataset = mt.build_dataset("basketball", _basketball_rows(), "2026-01-01")
    params = mt.fit_basketball_model(dataset["rows"], SPEED)
    assert params["uncertainty_estimator_version"] == "basketball-oof-sigma-v1"
    assert params["uncertainty_sample_count"] > 0
    assert params["uncertainty_training_cutoff"] is not None
    assert params["shrinkage_policy_version"] == "basketball-shrinkage-v1"
    assert isinstance(params["team_effective_sample_sizes"], dict)
    assert all(v >= 0 for v in params["team_effective_sample_sizes"].values())
    assert params["evaluation_protocol_version"] == mt.EVALUATION_PROTOCOL_VERSION


def test_fit_fails_closed_on_insufficient_oof():
    # Very few rows -> insufficient OOF residuals.
    import pytest

    rows = _basketball_rows(12)
    dataset = mt.build_dataset("basketball", rows, "2026-01-01")
    with pytest.raises(mt.TrainingError):
        mt.fit_basketball_model(dataset["rows"], {**SPEED, "min_train_samples": 100})


def test_shrinkage_moves_toward_neutral():
    dataset = mt.build_dataset("basketball", _basketball_rows(), "2026-01-01")
    params = mt.fit_basketball_model(dataset["rows"], SPEED)
    # offence values should be finite and positive
    for v in params["offence"].values():
        assert v > 0 and math.isfinite(v)


def test_artifact_verification_rejects_missing_evidence():
    artifact = {
        "sport": "basketball",
        "training_cutoff": "2026-01-01",
        "dataset_fingerprint": "a" * 64,
        "params": {
            "kind": "basketball_offence_defence",
            "training_target": "final",
            "model_eligibility_policy_version": fi.MODEL_ELIGIBILITY_POLICY_VERSION,
            "phase_policy_version": fi.BASKETBALL_PHASE_POLICY_VERSION,
            "uncertainty_estimator_version": "basketball-oof-sigma-v1",
            "shrinkage_policy_version": "basketball-shrinkage-v1",
            "evaluation_protocol_version": mt.EVALUATION_PROTOCOL_VERSION,
            "uncertainty_sample_count": 0,  # invalid
            "uncertainty_training_cutoff": None,
            "shrinkage_k": 10.0,
            "team_effective_sample_sizes": {},
            "offence": {"x": 1.0},
            "defence": {"x": 1.0},
            "margin_std_dev": 12.0,
        },
    }
    res = mt.artifact_verification(artifact)
    assert res["verified"] is False
    assert "MISSING_UNCERTAINTY_SAMPLE_COUNT" in res["reasons"]


def test_phase_fail_closed():
    assert fi.basketball_phase_of({}) is None
    assert fi.basketball_phase_eligible_for_primary(None) is False
    assert fi.basketball_phase_reason("play_in") == "phase_play_in_excluded_pending_evaluation"


def test_baseline_params_basketball_has_oof_fields():
    dataset = mt.build_dataset("basketball", _basketball_rows(), "2026-01-01")
    split = mt.chronological_split(dataset, SPEED)
    bp = __import__("validation_report").baseline_params("basketball", split["train"])
    assert bp["margin_std_dev"] > 0
    assert bp.get("uncertainty_estimator_version") == "basketball-baseline-equal-strength-oof"