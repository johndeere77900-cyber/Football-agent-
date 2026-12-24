"""Calibration inference, ESS reproducibility and fail-closed verification."""

from __future__ import annotations

import math

import pytest

import active_model
import model_training as mt
from tests.test_model_training import SPEED, _basketball_rows, _football_rows

FINGERPRINT = "f" * 64


@pytest.fixture(scope="module")
def fitted_params():
    dataset = mt.build_dataset("basketball", _basketball_rows(), "2026-01-01")
    return mt.fit_basketball_model(dataset["rows"], SPEED)


def _artifact(params, fingerprint=FINGERPRINT):
    return {
        "version": "test-version",
        "sport": "basketball",
        "training_cutoff": "2026-01-01",
        "dataset_fingerprint": fingerprint,
        "params": params,
    }


def _calibrated_params(fitted_params, **overrides):
    params = dict(fitted_params)
    params.update(
        {
            "calibration_version": mt.BASKETBALL_CALIBRATION_VERSION,
            "calibration_method": mt.BASKETBALL_CALIBRATION_METHOD,
            "calibration_parameters": {"a": 1.5, "b": -0.2},
            "calibration_observations": 120,
            "calibration_fold_count": 3,
            "calibration_source_policy_version": mt.BASKETBALL_CALIBRATION_SOURCE_POLICY_VERSION,
            "calibration_cutoff": "2024-06-01T00:00:00+00:00",
            "calibration_last_fold_cutoff": "2025-01-01T00:00:00+00:00",
            "calibration_protocol_version": mt.EVALUATION_PROTOCOL_VERSION,
            "calibration_dataset_fingerprint": FINGERPRINT,
        }
    )
    params.update(overrides)
    return params


def test_fit_persists_training_only_calibration_evidence(fitted_params):
    if fitted_params.get("calibration_version") is None:
        pytest.skip("synthetic corpus did not produce enough OOF calibration rows")
    assert fitted_params["calibration_version"] == mt.BASKETBALL_CALIBRATION_VERSION
    assert fitted_params["calibration_method"] == "platt"
    assert fitted_params["calibration_observations"] >= 20
    assert fitted_params["calibration_fold_count"] >= 1
    assert fitted_params["calibration_cutoff"] <= fitted_params["calibration_last_fold_cutoff"]
    # The cutoff is the OOF population's own earliest boundary, not a default.
    assert fitted_params["calibration_cutoff"] == fitted_params["uncertainty_training_cutoff"]
    resolved = mt.basketball_calibration(fitted_params)
    assert resolved["status"] == "CALIBRATED"


def test_predict_basketball_applies_calibrator_and_keeps_raw(fitted_params):
    params = _calibrated_params(fitted_params)
    prediction = mt.predict_basketball(params, "Home", "Away")
    assert prediction is not None
    raw = prediction["raw_home_win"]
    expected = mt.basketball_apply_moneyline_calibration(raw, mt.basketball_calibration(params))
    assert prediction["home_win"] == pytest.approx(expected)
    assert prediction["home_win"] != pytest.approx(raw)
    assert prediction["away_win"] == pytest.approx(1.0 - prediction["home_win"])
    assert prediction["raw_away_win"] == pytest.approx(1.0 - raw)
    assert prediction["calibration_applied"] == 1.0


def test_predict_basketball_is_explicitly_uncalibrated_without_evidence(fitted_params):
    params = dict(fitted_params)
    for key, value in {
        "calibration_version": None,
        "calibration_method": None,
        "calibration_parameters": None,
        "calibration_observations": 0,
        "calibration_fold_count": 0,
        "calibration_source_policy_version": None,
        "calibration_cutoff": None,
        "calibration_last_fold_cutoff": None,
        "calibration_protocol_version": None,
        "calibration_dataset_fingerprint": None,
    }.items():
        params[key] = value
    prediction = mt.predict_basketball(params, "Home", "Away")
    assert prediction is not None
    assert prediction["calibration_applied"] == 0.0
    assert prediction["home_win"] == prediction["raw_home_win"]


@pytest.mark.parametrize(
    "override",
    [
        {"calibration_parameters": {"a": "x", "b": 0.0}},
        {"calibration_parameters": {"a": None, "b": 0.0}},
        {"calibration_parameters": {"a": math.inf, "b": 0.0}},
        {"calibration_source_policy_version": "some-other-policy"},
        {"calibration_cutoff": None},
        {"calibration_cutoff": "not-a-timestamp"},
        {"calibration_observations": 3},
        {"calibration_fold_count": 0},
        {"calibration_version": "basketball-platt-v0"},
    ],
)
def test_predict_basketball_refuses_unverifiable_calibration(fitted_params, override):
    params = _calibrated_params(fitted_params, **override)
    assert mt.predict_basketball(params, "Home", "Away") is None
    with pytest.raises(mt.TrainingError):
        mt.basketball_calibration(params)


def test_football_prediction_ignores_basketball_calibration_fields():
    dataset = mt.build_dataset("football", _football_rows(120), "2026-01-01")
    params = mt.fit_football_model(dataset["rows"], SPEED)
    before = mt.predict_football(params, "Strong", "Weak")
    polluted = dict(params)
    polluted.update(
        {
            "calibration_version": mt.BASKETBALL_CALIBRATION_VERSION,
            "calibration_method": "platt",
            "calibration_parameters": {"a": 9.0, "b": -9.0},
            "calibration_observations": 500,
            "calibration_fold_count": 5,
            "calibration_source_policy_version": mt.BASKETBALL_CALIBRATION_SOURCE_POLICY_VERSION,
            "calibration_cutoff": "2024-01-01T00:00:00+00:00",
            "calibration_last_fold_cutoff": "2024-06-01T00:00:00+00:00",
        }
    )
    assert mt.predict_football(polluted, "Strong", "Weak") == before


def test_valid_calibrated_artifact_verifies(fitted_params):
    result = mt.artifact_verification(_artifact(_calibrated_params(fitted_params)))
    assert result["verified"] is True, result["reasons"]


def test_honest_uncalibrated_artifact_verifies(fitted_params):
    params = dict(fitted_params)
    for key in (
        "calibration_version",
        "calibration_method",
        "calibration_parameters",
        "calibration_source_policy_version",
        "calibration_cutoff",
        "calibration_last_fold_cutoff",
        "calibration_protocol_version",
        "calibration_dataset_fingerprint",
    ):
        params[key] = None
    params["calibration_observations"] = 0
    params["calibration_fold_count"] = 0
    result = mt.artifact_verification(_artifact(params))
    assert result["verified"] is True, result["reasons"]


def test_missing_calibration_provenance_is_rejected(fitted_params):
    params = _calibrated_params(fitted_params, calibration_cutoff=None)
    result = mt.artifact_verification(_artifact(params))
    assert result["verified"] is False
    assert "INVALID_CALIBRATION_CUTOFF" in result["reasons"]

    params = _calibrated_params(fitted_params, calibration_parameters=None)
    result = mt.artifact_verification(_artifact(params))
    assert "MISSING_CALIBRATION_PARAMETERS" in result["reasons"]

    params = _calibrated_params(fitted_params, calibration_dataset_fingerprint=None)
    result = mt.artifact_verification(_artifact(params))
    assert "MISSING_CALIBRATION_DATASET_FINGERPRINT" in result["reasons"]


def test_correct_calibration_protocol_version_passes(fitted_params):
    result = mt.artifact_verification(_artifact(_calibrated_params(fitted_params)))
    assert result["verified"] is True, result["reasons"]
    assert mt.basketball_calibration(_calibrated_params(fitted_params))["status"] == "CALIBRATED"


@pytest.mark.parametrize(
    "protocol",
    [
        None,
        "calendar-expanding-window-v1",
        "not-a-protocol",
        2,
        [mt.EVALUATION_PROTOCOL_VERSION],
        mt.EVALUATION_PROTOCOL_VERSION + " ",
    ],
)
def test_missing_or_unsupported_calibration_protocol_version_fails(fitted_params, protocol):
    params = _calibrated_params(fitted_params, calibration_protocol_version=protocol)
    result = mt.artifact_verification(_artifact(params))
    assert result["verified"] is False
    assert "MISSING_OR_STALE_CALIBRATION_PROTOCOL_VERSION" in result["reasons"]
    with pytest.raises(mt.TrainingError):
        mt.basketball_calibration(params)
    with pytest.raises(mt.TrainingError):
        mt.basketball_calibration_evidence(_artifact(params))


def test_missing_calibration_protocol_version_is_not_skipped(fitted_params):
    params = _calibrated_params(fitted_params)
    params.pop("calibration_protocol_version")
    result = mt.artifact_verification(_artifact(params))
    assert result["verified"] is False
    assert "MISSING_OR_STALE_CALIBRATION_PROTOCOL_VERSION" in result["reasons"]


def test_invalid_calibration_parameters_are_rejected(fitted_params):
    params = _calibrated_params(fitted_params, calibration_parameters={"a": math.nan, "b": 0.0})
    result = mt.artifact_verification(_artifact(params))
    assert "INVALID_CALIBRATION_PARAMETERS" in result["reasons"]


def test_wrong_dataset_fingerprint_is_rejected(fitted_params):
    params = _calibrated_params(fitted_params)
    result = mt.artifact_verification(_artifact(params, fingerprint="a" * 64))
    assert "CALIBRATION_DATASET_FINGERPRINT_MISMATCH" in result["reasons"]


def test_wrong_source_policy_is_rejected(fitted_params):
    params = _calibrated_params(fitted_params, calibration_source_policy_version="other")
    result = mt.artifact_verification(_artifact(params))
    assert "MISSING_OR_STALE_CALIBRATION_SOURCE_POLICY" in result["reasons"]


def test_insufficient_oof_evidence_is_allowed_only_when_honest(fitted_params):
    params = _calibrated_params(fitted_params, calibration_observations=5)
    result = mt.artifact_verification(_artifact(params))
    assert "INSUFFICIENT_CALIBRATION_EVIDENCE" in result["reasons"]


def test_unexpected_calibration_exception_is_not_hidden(fitted_params, monkeypatch):
    def boom(params):
        raise RuntimeError("programming error")

    monkeypatch.setattr(mt, "basketball_calibration", boom)
    with pytest.raises(RuntimeError):
        mt.artifact_verification(_artifact(_calibrated_params(fitted_params)))


def test_inference_refuses_unverifiable_calibration_artifact(fitted_params):
    params = _calibrated_params(fitted_params, calibration_parameters={"a": math.inf, "b": 0.0})
    artifact = _artifact(params)
    assert active_model.basketball_points(artifact, ["Home"], ["Away"]) is None


def test_inference_uses_verified_calibrated_artifact(fitted_params):
    artifact = _artifact(_calibrated_params(fitted_params))
    points = active_model.basketball_points(artifact, ["Home"], ["Away"])
    assert points is not None
    assert points["margin_std_dev"] > 0


def test_tampered_ess_evidence_is_rejected(fitted_params):
    params = _calibrated_params(fitted_params)
    tampered = dict(params)
    sums = dict(params["team_training_weight_sums"])
    sums["Home"] = sums["Home"] * 2.0
    tampered["team_training_weight_sums"] = sums
    result = mt.artifact_verification(_artifact(tampered))
    assert "INCONSISTENT_EFFECTIVE_SAMPLE_SIZE" in result["reasons"]


def test_missing_team_in_weight_evidence_is_rejected(fitted_params):
    params = _calibrated_params(fitted_params)
    tampered = dict(params)
    ess = dict(params["team_effective_sample_sizes"])
    ess.pop(next(iter(ess)))
    tampered["team_effective_sample_sizes"] = ess
    result = mt.artifact_verification(_artifact(tampered))
    assert "MISSING_OR_EXTRA_TEAM_EFFECTIVE_SAMPLE_SIZES" in result["reasons"]


def test_invalid_weight_evidence_is_rejected(fitted_params):
    params = _calibrated_params(fitted_params)
    tampered = dict(params)
    sumsq = dict(params["team_training_weight_sumsq"])
    sumsq["Home"] = -1.0
    tampered["team_training_weight_sumsq"] = sumsq
    result = mt.artifact_verification(_artifact(tampered))
    assert "INVALID_TEAM_WEIGHT_EVIDENCE" in result["reasons"]

    missing = dict(params)
    missing.pop("team_training_weight_sums")
    result = mt.artifact_verification(_artifact(missing))
    assert "MISSING_TEAM_TRAINING_WEIGHT_SUMS" in result["reasons"]


def test_inconsistent_shrinkage_factor_is_rejected(fitted_params):
    params = _calibrated_params(fitted_params)
    tampered = dict(params)
    factors = dict(params["team_shrinkage_factors"])
    factors["Home"] = 0.999
    tampered["team_shrinkage_factors"] = factors
    result = mt.artifact_verification(_artifact(tampered))
    assert "INCONSISTENT_SHRINKAGE_FACTOR" in result["reasons"]


def test_training_binds_calibration_to_the_dataset_fingerprint():
    dataset = mt.build_dataset("basketball", _basketball_rows(), "2026-01-01")
    result = mt.train_candidate("basketball", dataset, settings=SPEED, persist=False)
    params = result["candidate"]["params"]
    if params.get("calibration_version"):
        assert params["calibration_dataset_fingerprint"] == result["candidate"]["dataset_fingerprint"]
    assert params["team_training_weight_sums"]
