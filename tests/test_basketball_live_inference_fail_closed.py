"""Live basketball inference must refuse a rejected calibrated artifact.

``active_model.basketball_points`` refuses an unverified artifact. Before this
test existed, ``basketball_model.predict_game`` could then quietly use the
built-in model, and its calibration check only ran when the artifact had already
produced points. A declared calibration must be proven before any fallback.
"""

from __future__ import annotations

import pytest

import basketball_model
import model_training as mt
from tests.test_model_training import SPEED, _basketball_rows, _football_rows

FINGERPRINT = "f" * 64
KICKOFF = "2026-01-01T00:00:00+00:00"


@pytest.fixture(scope="module")
def fitted_params():
    dataset = mt.build_dataset("basketball", _basketball_rows(), "2026-01-01")
    return mt.fit_basketball_model(dataset["rows"], SPEED)


def _artifact(params, fingerprint=FINGERPRINT):
    return {
        "version": "live-inference-test",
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


def _stats(points_for, points_against, matches=40):
    return {
        "matches": matches,
        "points": {
            "for": {"average": {"all": points_for}},
            "against": {"average": {"all": points_against}},
        },
    }


def _game():
    return {
        "id": 9001,
        "date": KICKOFF,
        "league": {"id": 12, "season": 2026, "name": "NBA"},
        "teams": {
            "home": {"id": 1, "name": "Home"},
            "away": {"id": 2, "name": "Away"},
        },
        "scores": {"home": {"total": 0}, "away": {"total": 0}},
        "status": {"short": "FT"},
    }


def _predict(model_artifact):
    return basketball_model.predict_game(
        _game(),
        home_stats_override=_stats(112.0, 104.0),
        away_stats_override=_stats(104.0, 110.0),
        calibrator=None,
        data_cutoff_timestamp=KICKOFF,
        prediction_timestamp=KICKOFF,
        model_artifact=model_artifact,
    )


def test_valid_calibrated_artifact_uses_calibrated_moneyline(fitted_params):
    params = _calibrated_params(fitted_params)
    artifact = _artifact(params)
    prediction = _predict(artifact)

    assert not prediction.get("insufficient_data")
    assert prediction["model_source"] == "trained_artifact"
    raw = prediction["model_inputs"]["raw_moneyline"]["home_win"]
    expected = mt.basketball_apply_moneyline_calibration(
        raw, mt.basketball_calibration(params)
    )
    moneyline = prediction["raw_probabilities"]["moneyline"]
    assert moneyline["home_win"] == pytest.approx(expected)
    assert moneyline["home_win"] != pytest.approx(raw)
    assert moneyline["away_win"] == pytest.approx(1.0 - moneyline["home_win"])
    assert prediction["model_inputs"]["calibration"]["status"] == "CALIBRATED"
    assert prediction["model_inputs"]["calibration"]["version"] == mt.BASKETBALL_CALIBRATION_VERSION


def test_invalid_declared_calibration_refuses_the_prediction(fitted_params):
    params = _calibrated_params(fitted_params, calibration_parameters={"a": float("inf"), "b": 0.0})
    prediction = _predict(_artifact(params))

    assert prediction["insufficient_data"] is True
    assert "cannot be verified" in prediction["reason"]
    assert prediction["markets"] == {}
    # The refused calibrated artifact was not replaced by built-in numbers.
    assert not (prediction.get("raw_probabilities") or {}).get("moneyline")


def test_missing_calibration_evidence_refuses_the_prediction(fitted_params):
    missing_parameters = _calibrated_params(fitted_params)
    missing_parameters.pop("calibration_parameters")
    prediction = _predict(_artifact(missing_parameters))
    assert prediction["insufficient_data"] is True
    assert "MISSING_CALIBRATION_PARAMETERS" in prediction["reason"]

    missing_protocol = _calibrated_params(fitted_params, calibration_protocol_version=None)
    prediction = _predict(_artifact(missing_protocol))
    assert prediction["insufficient_data"] is True
    assert "MISSING_OR_STALE_CALIBRATION_PROTOCOL_VERSION" in prediction["reason"]

    stale_protocol = _calibrated_params(fitted_params, calibration_protocol_version="calendar-expanding-window-v1")
    prediction = _predict(_artifact(stale_protocol))
    assert prediction["insufficient_data"] is True
    assert "MISSING_OR_STALE_CALIBRATION_PROTOCOL_VERSION" in prediction["reason"]


def test_calibrated_artifact_failing_verification_is_refused(fitted_params):
    params = _calibrated_params(fitted_params)
    params = dict(params)
    sums = dict(params["team_training_weight_sums"])
    sums["Home"] = sums["Home"] * 2.0
    params["team_training_weight_sums"] = sums
    prediction = _predict(_artifact(params))

    assert prediction["insufficient_data"] is True
    assert "artifact itself cannot be verified" in prediction["reason"]


def test_no_artifact_keeps_the_builtin_fallback():
    prediction = _predict(None)

    assert not prediction.get("insufficient_data")
    assert prediction["model_inputs"]["model_source"] == "builtin_fallback"
    assert prediction["model_inputs"]["calibration"]["status"] == "UNCALIBRATED"
    assert prediction.get("model_source") != "trained_artifact"


def test_honest_uncalibrated_artifact_falls_back_without_refusal(fitted_params):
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
    prediction = _predict(_artifact(params))

    assert not prediction.get("insufficient_data")
    assert prediction["model_inputs"]["calibration"]["status"] == "UNCALIBRATED"


def test_football_prediction_is_unchanged_by_basketball_calibration_fields():
    dataset = mt.build_dataset("football", _football_rows(120), "2026-01-01")
    params = mt.fit_football_model(dataset["rows"], SPEED)
    before = mt.predict_football(params, "Strong", "Weak")
    polluted = dict(params)
    polluted.update(_calibrated_params(params))
    assert mt.predict_football(polluted, "Strong", "Weak") == before


def test_declared_calibration_with_absent_kind_refuses(fitted_params):
    params = _calibrated_params(fitted_params)
    params.pop("kind", None)
    prediction = _predict(_artifact(params))

    assert prediction["insufficient_data"] is True
    assert "cannot be verified" in prediction["reason"]
    assert "UNSUPPORTED_ARTIFACT_KIND" in prediction["reason"]
    assert prediction["markets"] == {}
    assert not (prediction.get("raw_probabilities") or {}).get("moneyline")


def test_declared_calibration_with_none_kind_refuses(fitted_params):
    params = _calibrated_params(fitted_params, kind=None)
    prediction = _predict(_artifact(params))

    assert prediction["insufficient_data"] is True
    assert "cannot be verified" in prediction["reason"]
    assert prediction["markets"] == {}
    assert not (prediction.get("raw_probabilities") or {}).get("moneyline")


def test_declared_calibration_with_incorrect_kind_refuses(fitted_params):
    params = _calibrated_params(fitted_params, kind="football_poisson_strengths")
    prediction = _predict(_artifact(params))

    assert prediction["insufficient_data"] is True
    assert "cannot be verified" in prediction["reason"]
    assert prediction["markets"] == {}
    assert not (prediction.get("raw_probabilities") or {}).get("moneyline")


@pytest.mark.parametrize("bad_kind", [123, 0, "", [], {}, True, 1.5])
def test_declared_calibration_with_malformed_kind_refuses(fitted_params, bad_kind):
    params = _calibrated_params(fitted_params, kind=bad_kind)
    prediction = _predict(_artifact(params))

    assert prediction["insufficient_data"] is True
    assert "cannot be verified" in prediction["reason"]
    assert not (prediction.get("raw_probabilities") or {}).get("moneyline")


@pytest.mark.parametrize(
    "field",
    [
        "calibration_version",
        "calibration_method",
        "calibration_parameters",
        "calibration_source_policy_version",
        "calibration_cutoff",
        "calibration_last_fold_cutoff",
        "calibration_protocol_version",
        "calibration_dataset_fingerprint",
    ],
)
def test_false_valued_non_count_calibration_field_is_declared_and_refused(
    fitted_params, field
):
    params = _calibrated_params(fitted_params, **{field: False})
    prediction = _predict(_artifact(params))

    assert prediction["insufficient_data"] is True
    assert "cannot be verified" in prediction["reason"]
    assert not (prediction.get("raw_probabilities") or {}).get("moneyline")


def test_false_calibration_parameters_is_declared_and_refused(fitted_params):
    params = _calibrated_params(fitted_params, calibration_parameters=False)
    prediction = _predict(_artifact(params))

    assert prediction["insufficient_data"] is True
    assert "MISSING_CALIBRATION_PARAMETERS" in prediction["reason"]
    assert not (prediction.get("raw_probabilities") or {}).get("moneyline")


@pytest.mark.parametrize(
    "field",
    [
        "calibration_version",
        "calibration_method",
        "calibration_parameters",
        "calibration_source_policy_version",
        "calibration_cutoff",
        "calibration_last_fold_cutoff",
        "calibration_protocol_version",
        "calibration_dataset_fingerprint",
    ],
)
def test_zero_valued_non_counter_calibration_field_is_declared_and_refused(
    fitted_params, field
):
    params = _calibrated_params(fitted_params, **{field: 0})
    prediction = _predict(_artifact(params))

    assert prediction["insufficient_data"] is True
    assert "cannot be verified" in prediction["reason"]
    assert not (prediction.get("raw_probabilities") or {}).get("moneyline")


@pytest.mark.parametrize("field", ["calibration_observations", "calibration_fold_count"])
def test_false_calibration_counter_is_declared_and_refused(fitted_params, field):
    params = _calibrated_params(fitted_params, **{field: False})
    prediction = _predict(_artifact(params))

    assert prediction["insufficient_data"] is True
    assert "cannot be verified" in prediction["reason"]
    assert not (prediction.get("raw_probabilities") or {}).get("moneyline")


def test_zero_calibration_counters_remain_valid_for_uncalibrated_artifact(fitted_params):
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
    prediction = _predict(_artifact(params))

    assert not prediction.get("insufficient_data")
    assert prediction["model_inputs"]["calibration"]["status"] == "UNCALIBRATED"
