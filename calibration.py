"""
Calibration layer for Football and Basketball prediction models.

Supports:
- Platt / Logistic scaling for binary markets.
- Vectorized / Multinomial Platt scaling for multiclass 1X2 markets.
- Isotonic regression / Piecewise linear calibration.
- Strict walk-forward chronological boundary enforcement (zero future outcome leakage).
- Safe fallback when calibration data is unavailable or insufficient.
"""

import hashlib
import json
import logging
import math
import random
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple, Union

import config

_LOGGER = logging.getLogger(__name__)


class PlattCalibrator:
    """Platt scaling (logistic regression on log-odds)."""

    def __init__(self, a: float = 1.0, b: float = 0.0) -> None:
        self.a = a
        self.b = b

    def calibrate(self, p: float) -> float:
        p = max(1e-6, min(1.0 - 1e-6, float(p)))
        logit = math.log(p / (1.0 - p))
        scaled = self.a * logit + self.b
        calibrated = 1.0 / (1.0 + math.exp(-scaled))
        return max(0.0, min(1.0, calibrated))


def fit_platt_scaling(samples: List[Tuple[float, int]]) -> Optional[PlattCalibrator]:
    """
    Fit Platt scaling (a, b) on a list of (predicted_prob, actual_binary_outcome) samples using gradient descent.

    Requires at least 20 samples with both positive and negative outcomes.
    """
    if len(samples) < 20:
        return None

    positives = sum(y for _, y in samples)
    if positives == 0 or positives == len(samples):
        return None

    a, b = 1.0, 0.0
    lr = 0.05

    for _ in range(100):
        grad_a, grad_b = 0.0, 0.0
        for p, y in samples:
            p_c = max(1e-6, min(1.0 - 1e-6, float(p)))
            logit = math.log(p_c / (1.0 - p_c))
            pred = 1.0 / (1.0 + math.exp(-(a * logit + b)))
            err = pred - float(y)
            grad_a += err * logit
            grad_b += err

        n = len(samples)
        a -= lr * (grad_a / n)
        b -= lr * (grad_b / n)

    return PlattCalibrator(a=a, b=b)


class MulticlassPlattCalibrator:
    """Multiclass Platt calibrator for 1X2 distributions."""

    def __init__(self, home_calibrator: PlattCalibrator, draw_calibrator: PlattCalibrator, away_calibrator: PlattCalibrator) -> None:
        self.home_calibrator = home_calibrator
        self.draw_calibrator = draw_calibrator
        self.away_calibrator = away_calibrator

    def calibrate_1x2(self, raw_1x2: Dict[str, float]) -> Dict[str, float]:
        if not isinstance(raw_1x2, dict):
            raise ValueError("raw_1x2 must be a dictionary.")

        if "home_win" not in raw_1x2 or "draw" not in raw_1x2 or "away_win" not in raw_1x2:
            raise ValueError("Missing required 1X2 keys (home_win, draw, away_win) in raw_1x2.")

        p_home = raw_1x2["home_win"]
        p_draw = raw_1x2["draw"]
        p_away = raw_1x2["away_win"]

        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) for v in (p_home, p_draw, p_away)):
            raise ValueError("Invalid non-numeric or boolean value in raw_1x2.")

        c_home = self.home_calibrator.calibrate(float(p_home))
        c_draw = self.draw_calibrator.calibrate(float(p_draw))
        c_away = self.away_calibrator.calibrate(float(p_away))

        total = c_home + c_draw + c_away
        if total <= 0:
            raise ValueError("Calibrated 1X2 probabilities summed to non-positive total.")

        return {
            "home_win": c_home / total,
            "draw": c_draw / total,
            "away_win": c_away / total,
        }


class IsotonicCalibrator:
    """Piecewise linear isotonic calibrator based on Pool Adjacent Violators (PAV)."""

    def __init__(self, x_thresholds: List[float], y_values: List[float]) -> None:
        self.x_thresholds = x_thresholds
        self.y_values = y_values

    def calibrate(self, p: float) -> float:
        p = max(0.0, min(1.0, float(p)))
        if not self.x_thresholds:
            return p

        if p <= self.x_thresholds[0]:
            return self.y_values[0]

        if p >= self.x_thresholds[-1]:
            return self.y_values[-1]

        for i in range(len(self.x_thresholds) - 1):
            if self.x_thresholds[i] <= p <= self.x_thresholds[i + 1]:
                x0, x1 = self.x_thresholds[i], self.x_thresholds[i + 1]
                y0, y1 = self.y_values[i], self.y_values[i + 1]
                if abs(x1 - x0) < 1e-9:
                    return y0
                t = (p - x0) / (x1 - x0)
                return y0 + t * (y1 - y0)

        return p


def fit_isotonic_scaling(samples: List[Tuple[float, int]]) -> Optional[IsotonicCalibrator]:
    """Fit isotonic calibration on (predicted_prob, actual_outcome) samples."""
    if len(samples) < 20:
        return None

    sorted_samples = sorted(samples, key=lambda s: s[0])
    x_vals = [float(s[0]) for s in sorted_samples]
    y_vals = [float(s[1]) for s in sorted_samples]
    weights = [1.0] * len(samples)

    # PAV algorithm
    blocks = [[x_vals[i], y_vals[i], weights[i]] for i in range(len(samples))]
    i = 0
    while i < len(blocks) - 1:
        if blocks[i][1] > blocks[i + 1][1]:
            # Merge blocks i and i+1
            w1, w2 = blocks[i][2], blocks[i + 1][2]
            v1, v2 = blocks[i][1], blocks[i + 1][1]
            merged_val = (w1 * v1 + w2 * v2) / (w1 + w2)
            merged_w = w1 + w2
            merged_x = (blocks[i][0] + blocks[i + 1][0]) / 2.0
            blocks[i] = [merged_x, merged_val, merged_w]
            blocks.pop(i + 1)
            if i > 0:
                i -= 1
        else:
            i += 1

    x_thresh = [b[0] for b in blocks]
    y_calib = [b[1] for b in blocks]
    return IsotonicCalibrator(x_thresholds=x_thresh, y_values=y_calib)


from time_utils import parse_utc_datetime, format_utc_iso


def filter_samples_by_cutoff(
    samples: List[Dict[str, Any]],
    cutoff_timestamp: str,
) -> List[Dict[str, Any]]:
    """
    Reject/exclude every sample where sample_timestamp >= cutoff_timestamp.
    Only samples strictly earlier than cutoff_timestamp (sample_timestamp < cutoff_timestamp) are eligible.
    Both timestamps are parsed as timezone-aware UTC datetimes.
    """
    cutoff_dt = parse_utc_datetime(cutoff_timestamp)
    if cutoff_dt is None:
        return []

    eligible = []
    for s in samples:
        if not isinstance(s, dict):
            continue

        ts_val = s.get("timestamp") or s.get("date") or s.get("prediction_timestamp")
        sample_dt = parse_utc_datetime(ts_val)
        if sample_dt is None:
            continue

        if sample_dt < cutoff_dt:
            eligible.append(s)

    return eligible


def train_walk_forward_calibrator(
    prior_prediction_samples: List[Dict[str, Any]],
    cutoff_timestamp: str,
    sport: str = "football",
) -> Optional[Any]:
    """
    Train a walk-forward calibrator using only eligible prior samples strictly before cutoff_timestamp.
    """
    eligible = filter_samples_by_cutoff(prior_prediction_samples, cutoff_timestamp)
    if len(eligible) < 20:
        return None

    sport_clean = str(sport).lower()

    if sport_clean == "football":
        home_samples = []
        draw_samples = []
        away_samples = []

        for s in eligible:
            raw_m = s.get("raw_probabilities") or s.get("probabilities") or {}
            mr = raw_m.get("match_result", {}) if isinstance(raw_m, dict) else {}
            act = s.get("actual") or s.get("actual_outcome")

            if act in ("home_win", "draw", "away_win") and isinstance(mr, dict):
                p_h = mr.get("home_win")
                p_d = mr.get("draw")
                p_a = mr.get("away_win")

                if all(v is not None for v in (p_h, p_d, p_a)):
                    home_samples.append((p_h, 1 if act == "home_win" else 0))
                    draw_samples.append((p_d, 1 if act == "draw" else 0))
                    away_samples.append((p_a, 1 if act == "away_win" else 0))

        if len(home_samples) < 20:
            return None

        cal_h = fit_platt_scaling(home_samples)
        cal_d = fit_platt_scaling(draw_samples)
        cal_a = fit_platt_scaling(away_samples)

        if cal_h is None or cal_d is None or cal_a is None:
            return None

        return MulticlassPlattCalibrator(cal_h, cal_d, cal_a)

    elif sport_clean == "basketball":
        ml_samples = []
        for s in eligible:
            raw_m = s.get("raw_probabilities") or s.get("probabilities") or {}
            ml = raw_m.get("moneyline", {}) if isinstance(raw_m, dict) else {}
            act = s.get("actual") or s.get("actual_outcome")

            if act in ("home_win", "away_win") and isinstance(ml, dict):
                p_h = ml.get("home_win")
                if p_h is not None:
                    ml_samples.append((p_h, 1 if act == "home_win" else 0))

        if len(ml_samples) < 20:
            return None

        return fit_platt_scaling(ml_samples)

    return None


def apply_calibration_layer(
    raw_markets: Dict[str, Any],
    calibrator: Optional[Any] = None,
    sport: str = "football",
    dataset_identity: Optional[str] = None,
    cutoff_timestamp: Optional[str] = None,
    prediction_timestamp: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Apply calibration layer to raw markets.
    """
    sport_clean = str(sport).lower()
    # A calibrated prediction must record the version of the calibrator that
    # actually produced it. The static config label is only the fallback for an
    # uncalibrated prediction; a fitted artifact carries its own identity.
    calibration_version = (
        getattr(calibrator, "calibration_version", None)
        or getattr(config, "CALIBRATION_VERSION", "v3.0.0")
    )

    dt_pred = parse_utc_datetime(prediction_timestamp) or parse_utc_datetime(cutoff_timestamp)
    pred_ts = format_utc_iso(dt_pred)
    dt_cutoff = parse_utc_datetime(cutoff_timestamp) or dt_pred
    cutoff_ts = format_utc_iso(dt_cutoff)
    calib_ts = pred_ts or cutoff_ts

    if calibrator is None:
        return {
            "calibrated_markets": {},
            "calibration_metadata": {
                "calibration_version": calibration_version,
                "calibration_method": "NONE",
                "calibration_status": "UNAVAILABLE",
                "calibration_dataset_identity": dataset_identity or "UNKNOWN",
                "calibration_cutoff_timestamp": cutoff_ts,
                "prediction_timestamp": pred_ts,
                "calibration_timestamp": calib_ts,
            },
        }

    calibrated_markets = {}
    method_name = calibrator.__class__.__name__

    try:
        if sport_clean == "football":
            if "match_result" in raw_markets and isinstance(raw_markets["match_result"], dict):
                if hasattr(calibrator, "calibrate_1x2"):
                    calibrated_markets["match_result"] = calibrator.calibrate_1x2(raw_markets["match_result"])
                else:
                    raise ValueError("Calibrator lacks calibrate_1x2 method for football.")

        elif sport_clean == "basketball":
            if "moneyline" in raw_markets and isinstance(raw_markets["moneyline"], dict):
                ml = raw_markets["moneyline"]
                p_home = ml.get("home_win")
                p_away = ml.get("away_win")
                if p_home is None or p_away is None or isinstance(p_home, bool) or isinstance(p_away, bool):
                    raise ValueError("Basketball moneyline missing or invalid home_win/away_win.")
                p_home = float(p_home)
                p_away = float(p_away)
                if not math.isfinite(p_home) or not math.isfinite(p_away):
                    raise ValueError("Basketball moneyline probabilities must be finite.")

                if hasattr(calibrator, "calibrate"):
                    c_home = calibrator.calibrate(p_home)
                    c_away = 1.0 - c_home
                    calibrated_markets["moneyline"] = {"home_win": c_home, "away_win": c_away}
                else:
                    raise ValueError("Calibrator lacks calibrate method for basketball.")

        # A calibrated distribution is only usable when it is finite, bounded
        # and normalized; anything else is a calibration failure, never a value
        # to publish as calibrated.
        for market, probs in calibrated_markets.items():
            if not isinstance(probs, dict) or not probs:
                raise ValueError(f"Calibrated {market} market is empty.")
            for key, value in probs.items():
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                    or not 0.0 <= float(value) <= 1.0
                ):
                    raise ValueError(f"Calibrated probability {market}.{key} is invalid.")
            total = sum(float(value) for value in probs.values())
            if abs(total - 1.0) > 1e-6:
                raise ValueError(f"Calibrated {market} probabilities are not normalized.")

        status = "APPLIED"
        calibration_error = None

    except Exception as exc:
        # Fail closed: no calibrated markets are returned and the reason is
        # recorded, so a broken calibrator can never look like a working one.
        calibrated_markets = {}
        status = "ERROR"
        calibration_error = f"{type(exc).__name__}: {exc}"[:200]
        _LOGGER.warning(
            "calibration failed for %s/%s: %s", sport_clean, dataset_identity or "UNKNOWN", calibration_error
        )

    metadata = {
        "calibration_version": calibration_version,
        "calibration_method": method_name if status == "APPLIED" else "NONE",
        "calibration_status": status,
        "calibration_dataset_identity": dataset_identity or "UNKNOWN",
        "calibration_cutoff_timestamp": cutoff_ts,
        "prediction_timestamp": pred_ts,
        "calibration_timestamp": calib_ts if status == "APPLIED" else None,
    }
    if calibration_error:
        metadata["calibration_error"] = calibration_error

    return {
        "calibrated_markets": calibrated_markets,
        "calibration_metadata": metadata,
    }
# ---------------------------------------------------------------------------
# Phase 2: controlled calibration learning (candidate -> gate -> promote)
#
# This section decides whether a fitted calibration may replace the active one.
# It deliberately separates four outcomes that were previously conflated:
#   * candidate creation (fitting on strictly earlier, verified PRE_MATCH data)
#   * evaluation (paired comparison against the active version on held-out data)
#   * promotion (atomic, evidence-preserving activation)
#   * rollback (atomic restoration of the exact previous version)
#
# Decision rule (documented so it can be audited and reproduced):
#   1. Training and evaluation samples are chronological and disjoint; every
#      training prediction is strictly earlier than every evaluation one.
#   2. The candidate is fitted on the training window only, using a cutoff equal
#      to the first evaluation timestamp, so no evaluation outcome can leak in.
#   3. Candidate and incumbent are scored on the same held-out fixtures, and the
#      per-fixture Brier improvement (incumbent - candidate) is summarised with a
#      deterministic paired bootstrap confidence interval.
#   4. Promotion requires ALL of: enough evaluation samples; an interval whose
#      lower bound is above zero (improvement is supported, not noise) AND a
#      point estimate at least the configured practical minimum; no log-loss
#      deterioration; no ECE deterioration; and no material Brier regression in
#      any required chronological window.
#   5. An interval that crosses zero is never treated as improvement.
#   6. Drift findings never promote a candidate; they are persisted and may only
#      trigger a rollback when the active version itself has measurably regressed
#      against an independent, earlier evaluation window.
# ---------------------------------------------------------------------------

FOOTBALL_CLASSES = ("home_win", "draw", "away_win")
BASKETBALL_CLASSES = ("home_win", "away_win")
MAX_FROZEN_SAMPLE_IDS = 5000


def _sport_key(sport: Any) -> str:
    return "basketball" if str(sport or "").strip().lower() == "basketball" else "football"


def _classes_for(sport: Any) -> Tuple[str, ...]:
    return FOOTBALL_CLASSES if _sport_key(sport) == "football" else BASKETBALL_CLASSES


def _valid_probability(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value)) and 0.0 <= float(value) <= 1.0


def _valid_probability_vector(probs: Dict[str, float]) -> bool:
    if not isinstance(probs, dict) or not probs:
        return False
    if any(not _valid_probability(p) for p in probs.values()):
        return False
    return abs(sum(float(p) for p in probs.values()) - 1.0) <= 1e-6


def _probabilities_for(sample, sport, calibrator=None):
    """Probability vector used to score a sample, or ``(None, reason)``.

    Raw probabilities must be finite, bounded and normalized before they are
    used; a calibrator that fails, returns invalid values or produces a
    non-normalized distribution yields no probability (the sample is counted as
    excluded) rather than silently falling back to the raw values.
    """
    if not isinstance(sample, dict):
        return None, "invalid_sample"
    raw = sample.get("raw_probabilities")
    if not isinstance(raw, dict) or not raw:
        raw = sample.get("probabilities")
    if not isinstance(raw, dict):
        return None, "missing_raw_probabilities"

    if _sport_key(sport) == "football":
        market = raw.get("match_result")
        if not isinstance(market, dict):
            return None, "missing_match_result"
        probs = {key: market.get(key) for key in FOOTBALL_CLASSES}
        if any(not _valid_probability(value) for value in probs.values()):
            return None, "invalid_raw_probability"
        probs = {key: float(value) for key, value in probs.items()}
        # Snapshot markets are rounded to a few decimals, so normalization is
        # checked with a rounding tolerance rather than exactly.
        if abs(sum(probs.values()) - 1.0) > 2e-3:
            return None, "non_normalized_raw_probability"
        if calibrator is None:
            return probs, None
        if not hasattr(calibrator, "calibrate_1x2"):
            return None, "calibrator_not_multiclass"
        try:
            calibrated = calibrator.calibrate_1x2(probs)
        except Exception:
            return None, "calibrator_error"
        if not isinstance(calibrated, dict):
            return None, "calibrator_invalid_output"
        calibrated = {key: calibrated.get(key) for key in FOOTBALL_CLASSES}
        if any(not _valid_probability(value) for value in calibrated.values()):
            return None, "calibrator_invalid_output"
        calibrated = {key: float(value) for key, value in calibrated.items()}
        total = sum(calibrated.values())
        if total <= 0:
            return None, "calibrator_invalid_output"
        return {key: value / total for key, value in calibrated.items()}, None

    market = raw.get("moneyline")
    if not isinstance(market, dict):
        return None, "missing_moneyline"
    p_home = market.get("home_win")
    if not _valid_probability(p_home):
        return None, "invalid_raw_probability"
    p_home = float(p_home)
    if calibrator is not None:
        if not hasattr(calibrator, "calibrate"):
            return None, "calibrator_not_binary"
        try:
            p_home = calibrator.calibrate(p_home)
        except Exception:
            return None, "calibrator_error"
        if not _valid_probability(p_home):
            return None, "calibrator_invalid_output"
        p_home = float(p_home)
    return {"home_win": p_home, "away_win": 1.0 - p_home}, None


def _actual_for(sample, sport):
    actual = sample.get("actual") or sample.get("actual_outcome")
    actual = str(actual or "").strip().lower()
    return actual if actual in _classes_for(sport) else None


def _sample_losses(samples, sport, calibrator=None):
    """Per-fixture Brier and log-loss values for paired comparisons."""
    rows = []
    excluded = {}
    for sample in samples:
        actual = _actual_for(sample, sport)
        if actual is None:
            excluded["invalid_actual_outcome"] = excluded.get("invalid_actual_outcome", 0) + 1
            continue
        probs, reason = _probabilities_for(sample, sport, calibrator)
        if probs is None:
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        brier = sum(
            (p - (1.0 if key == actual else 0.0)) ** 2 for key, p in probs.items()
        )
        p_actual = min(max(float(probs[actual]), 1e-12), 1.0 - 1e-12)
        rows.append(
            {
                "snapshot_id": sample.get("snapshot_id"),
                "timestamp": sample.get("timestamp"),
                "timestamp_dt": sample.get("timestamp_dt"),
                "actual": actual,
                "probabilities": probs,
                "brier": brier,
                "log_loss": -math.log(p_actual),
            }
        )
    return rows, excluded


def _metrics_from_rows(rows):
    if not rows:
        return {
            "count": 0,
            "brier": None,
            "log_loss": None,
            "ece": None,
            "confidence_mean": None,
            "outcome_distribution": {},
        }
    count = len(rows)
    brier = sum(row["brier"] for row in rows) / count
    log_loss = sum(row["log_loss"] for row in rows) / count
    bin_conf = [[] for _ in range(10)]
    bin_hit = [[] for _ in range(10)]
    outcome_distribution: Dict[str, int] = {}
    confidence_total = 0.0
    for row in rows:
        probs = row["probabilities"]
        top_key = max(probs, key=probs.get)
        confidence = float(probs[top_key])
        confidence_total += confidence
        idx = min(9, max(0, int(confidence * 10)))
        bin_conf[idx].append(confidence)
        bin_hit[idx].append(1.0 if top_key == row["actual"] else 0.0)
        outcome_distribution[row["actual"]] = outcome_distribution.get(row["actual"], 0) + 1
    ece = 0.0
    for idx in range(10):
        if bin_conf[idx]:
            ece += abs(
                sum(bin_conf[idx]) / len(bin_conf[idx]) - sum(bin_hit[idx]) / len(bin_hit[idx])
            ) * (len(bin_conf[idx]) / count)
    return {
        "count": count,
        "brier": brier,
        "log_loss": log_loss,
        "ece": ece,
        "confidence_mean": confidence_total / count,
        "outcome_distribution": {
            key: value / count for key, value in sorted(outcome_distribution.items())
        },
    }


def evaluate_predictions(samples, sport, calibrator=None):
    """Brier score, log loss and expected calibration error on graded samples.

    Probabilities are validated before use, so invalid or non-normalized
    outputs are excluded and reported by reason instead of silently distorting
    the metrics.
    """
    rows, excluded = _sample_losses(samples, sport, calibrator)
    metrics = _metrics_from_rows(rows)
    metrics["excluded"] = excluded
    metrics["excluded_count"] = sum(excluded.values())
    return metrics


def _hash_ids(samples) -> str:
    ids = ",".join(str(sample.get("snapshot_id")) for sample in samples)
    return hashlib.sha256(ids.encode("utf-8")).hexdigest()


def _sort_key(sample):
    stamp = sample.get("timestamp_dt")
    if stamp is None:
        stamp = parse_utc_datetime(sample.get("timestamp"))
    return (stamp, str(sample.get("snapshot_id")))


def calibrator_fingerprint(calibrator) -> Optional[str]:
    """Deterministic fingerprint of a fitted calibrator's parameters."""
    if calibrator is None:
        return None
    if hasattr(calibrator, "calibrate_1x2"):
        parts = []
        for attr in ("home_calibrator", "draw_calibrator", "away_calibrator"):
            sub = getattr(calibrator, attr, None)
            parts.append([repr(getattr(sub, "a", None)), repr(getattr(sub, "b", None))])
        payload = {"type": "multiclass_platt", "parts": parts}
    elif hasattr(calibrator, "calibrate"):
        payload = {"type": "platt", "a": repr(getattr(calibrator, "a", None)), "b": repr(getattr(calibrator, "b", None))}
    else:
        payload = {"type": calibrator.__class__.__name__}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def paired_bootstrap_improvement(
    incumbent_rows,
    candidate_rows,
    level: Optional[float] = None,
    resamples: Optional[int] = None,
    seed: Optional[int] = None,
):
    """Bootstrap interval for Brier improvement (positive = candidate better).

    When the two sets share fixture ids the comparison is *paired*: the
    improvement per fixture is ``incumbent_brier - candidate_brier`` and the
    interval is a percentile bootstrap over those paired differences. For two
    disjoint chronological windows (used by drift monitoring) it falls back to
    an unpaired two-sample bootstrap of the difference in mean Brier score,
    which is explicitly reported as ``unpaired``. A fixed seed makes every
    decision reproducible, and an interval that includes zero is never evidence
    of improvement.
    """
    level = float(level if level is not None else getattr(config, "CALIBRATION_CONFIDENCE_LEVEL", 0.95))
    resamples = int(resamples or getattr(config, "CALIBRATION_BOOTSTRAP_RESAMPLES", 2000))
    seed = int(seed if seed is not None else getattr(config, "CALIBRATION_BOOTSTRAP_SEED", 20260101))
    candidate_by_id = {row["snapshot_id"]: row for row in candidate_rows}
    deltas = []
    for row in incumbent_rows:
        other = candidate_by_id.get(row["snapshot_id"])
        if other is None:
            continue
        deltas.append(row["brier"] - other["brier"])
    rng = random.Random(seed)
    method = "paired"
    if not deltas:
        # Disjoint samples: compare group means instead.
        reference = [row["brier"] for row in incumbent_rows]
        recent = [row["brier"] for row in candidate_rows]
        if not reference or not recent:
            return {
                "pairs": 0,
                "mean_improvement": None,
                "ci_low": None,
                "ci_high": None,
                "level": level,
                "resamples": resamples,
                "seed": seed,
                "method": "none",
                "decision": "no_samples",
            }
        method = "unpaired"
        reference_mean = sum(reference) / len(reference)
        recent_mean = sum(recent) / len(recent)
        means = []
        for _ in range(resamples):
            sample_ref = sum(reference[rng.randrange(len(reference))] for _ in range(len(reference))) / len(reference)
            sample_rec = sum(recent[rng.randrange(len(recent))] for _ in range(len(recent))) / len(recent)
            means.append(sample_ref - sample_rec)
        mean_improvement = reference_mean - recent_mean
        pairs = min(len(reference), len(recent))
    else:
        mean_improvement = sum(deltas) / len(deltas)
        n = len(deltas)
        means = []
        for _ in range(resamples):
            total = 0.0
            for _ in range(n):
                total += deltas[rng.randrange(n)]
            means.append(total / n)
        pairs = n
    means.sort()
    alpha = (1.0 - level) / 2.0
    low_index = min(len(means) - 1, max(0, int(math.floor(alpha * len(means)))))
    high_index = min(len(means) - 1, max(0, int(math.ceil((1.0 - alpha) * len(means))) - 1))
    ci_low = means[low_index]
    ci_high = means[high_index]
    return {
        "pairs": pairs,
        "mean_improvement": mean_improvement,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "level": level,
        "resamples": resamples,
        "seed": seed,
        "method": method,
        "decision": "supported" if ci_low > 0 else "inconclusive",
    }


def chronological_split(samples, min_train: int, min_eval: int, windows: int, min_window: int):
    """Chronological train/evaluation split with explicit boundaries.

    The evaluation set is the most recent ``max(min_eval, 20% of samples)``
    observations; training is everything strictly earlier (expanding window).
    A split that cannot satisfy both minimum sizes, a strict timestamp boundary
    or the required evaluation windows is refused with a reason instead of being
    silently re-balanced.
    """
    ordered = sorted(samples, key=_sort_key)
    total = len(ordered)
    if total < int(min_train) + int(min_eval):
        return {"reason": "insufficient_total_samples", "total": total}
    eval_count = max(int(min_eval), int(round(total * 0.2)))
    if total - eval_count < int(min_train):
        eval_count = total - int(min_train)
    if eval_count < int(min_eval):
        return {"reason": "insufficient_evaluation_samples", "total": total, "eval": eval_count}
    split = total - eval_count
    # Never let equal timestamps straddle the boundary: the evaluation set must
    # be strictly later than the training set, so boundary ties move to eval.
    while split > 0 and _sort_key(ordered[split - 1])[0] >= _sort_key(ordered[split])[0]:
        split -= 1
    if split < int(min_train):
        return {"reason": "chronological_boundary_conflict", "total": total, "train": split}
    train = ordered[:split]
    evaluation = ordered[split:]
    if len(evaluation) < int(min_eval):
        return {"reason": "insufficient_evaluation_samples", "total": total, "eval": len(evaluation)}
    windows = max(1, int(windows))
    chunks = []
    size = len(evaluation) // windows
    if size < int(min_window):
        return {
            "reason": "evaluation_windows_insufficient",
            "total": total,
            "eval": len(evaluation),
            "window_size": size,
            "required": int(min_window),
        }
    remainder = len(evaluation) % windows
    cursor = 0
    for index in range(windows):
        take = size + (1 if index < remainder else 0)
        chunk = evaluation[cursor:cursor + take]
        cursor += take
        chunks.append(
            {
                "index": index,
                "count": len(chunk),
                "start": chunk[0].get("timestamp"),
                "end": chunk[-1].get("timestamp"),
            }
        )
    return {
        "reason": None,
        "train": train,
        "evaluation": evaluation,
        "train_boundary": evaluation[0].get("timestamp"),
        "train_start": train[0].get("timestamp"),
        "evaluation_start": evaluation[0].get("timestamp"),
        "evaluation_end": evaluation[-1].get("timestamp"),
        "windows": chunks,
        "total": total,
    }


def evaluate_windows(evaluation, split, sport, incumbent_calibrator, candidate_calibrator, tolerance):
    """Per-chronological-window comparison of incumbent and candidate.

    A candidate may not buy its overall gain by regressing in an earlier
    evaluation period, so every required window is scored separately.
    """
    results = []
    all_ok = True
    for index, window in enumerate(split["windows"]):
        start = sum(item["count"] for item in split["windows"][:index])
        chunk = evaluation[start:start + window["count"]]
        incumbent_metrics = evaluate_predictions(chunk, sport, incumbent_calibrator)
        candidate_metrics = evaluate_predictions(chunk, sport, candidate_calibrator)
        passed = (
            incumbent_metrics.get("brier") is not None
            and candidate_metrics.get("brier") is not None
            and candidate_metrics["brier"] <= incumbent_metrics["brier"] + tolerance
        )
        all_ok = all_ok and passed
        results.append(
            {
                "index": index,
                "count": window["count"],
                "start": window["start"],
                "end": window["end"],
                "candidate_brier": candidate_metrics.get("brier"),
                "incumbent_brier": incumbent_metrics.get("brier"),
                "passed": passed,
            }
        )
    return results, all_ok


def _learning_settings(min_train=None, min_eval=None, overrides=None) -> Dict[str, Any]:
    settings = {
        "min_train_samples": int(min_train if min_train is not None else getattr(config, "CALIBRATION_MIN_TRAIN_SAMPLES", 60)),
        "min_eval_samples": int(min_eval if min_eval is not None else getattr(config, "CALIBRATION_MIN_EVAL_SAMPLES", 100)),
        "min_brier_improvement": float(getattr(config, "CALIBRATION_MIN_BRIER_IMPROVEMENT", 0.005)),
        "confidence_level": float(getattr(config, "CALIBRATION_CONFIDENCE_LEVEL", 0.95)),
        "bootstrap_resamples": int(getattr(config, "CALIBRATION_BOOTSTRAP_RESAMPLES", 2000)),
        "bootstrap_seed": int(getattr(config, "CALIBRATION_BOOTSTRAP_SEED", 20260101)),
        "max_log_loss_deterioration": float(getattr(config, "CALIBRATION_MAX_LOG_LOSS_DETERIORATION", 0.005)),
        "max_ece_deterioration": float(getattr(config, "CALIBRATION_MAX_ECE_DETERIORATION", 0.010)),
        "max_window_brier_regression": float(getattr(config, "CALIBRATION_MAX_WINDOW_BRIER_REGRESSION", 0.010)),
        "eval_windows": int(getattr(config, "CALIBRATION_EVAL_WINDOWS", 2)),
        "min_window_samples": int(getattr(config, "CALIBRATION_MIN_WINDOW_SAMPLES", 25)),
        "drift_window": int(getattr(config, "CALIBRATION_DRIFT_WINDOW_SAMPLES", 50)),
        "drift_brier_threshold": float(getattr(config, "CALIBRATION_DRIFT_BRIER_THRESHOLD", 0.010)),
        "drift_log_loss_threshold": float(getattr(config, "CALIBRATION_DRIFT_LOG_LOSS_THRESHOLD", 0.010)),
        "drift_ece_threshold": float(getattr(config, "CALIBRATION_DRIFT_ECE_THRESHOLD", 0.010)),
        "drift_confidence_threshold": float(getattr(config, "CALIBRATION_DRIFT_CONFIDENCE_SHIFT_THRESHOLD", 0.050)),
        "drift_outcome_threshold": float(getattr(config, "CALIBRATION_DRIFT_OUTCOME_SHIFT_THRESHOLD", 0.100)),
        "rollback_brier_regression": float(getattr(config, "CALIBRATION_ROLLBACK_BRIER_REGRESSION", 0.010)),
    }
    for key, value in (overrides or {}).items():
        if key not in settings:
            raise ValueError(f"unknown calibration setting override: {key}")
        settings[key] = value
    return settings


def _candidate_version(sport, scope, split, model_version, feature_version, settings) -> str:
    """Deterministic candidate identity covering dataset, model and gate config."""
    payload = {
        "sport": sport,
        "scope": scope,
        "learning_version": getattr(config, "CALIBRATION_LEARNING_VERSION", "unknown"),
        "model_version": model_version,
        "feature_version": feature_version,
        "training_cutoff": split.get("train_boundary"),
        "training_sample_count": len(split.get("train") or []),
        "evaluation_sample_count": len(split.get("evaluation") or []),
        "training_ids": _hash_ids(split.get("train") or []),
        "evaluation_ids": _hash_ids(split.get("evaluation") or []),
        "settings": {key: settings[key] for key in sorted(settings)},
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:10]
    cutoff_day = str(split.get("train_boundary") or "none")[:10]
    return (
        f"{sport}-cal-{scope}-{model_version}-{cutoff_day}"
        f"-n{len(split.get('train') or [])}-e{len(split.get('evaluation') or [])}-{digest}"
    )


def _frozen_training_samples(version_record, sport):
    """Rebuild the exact training dataset a version was fitted on.

    A version stores the ids of the samples it learned from, so later grading of
    other results can never silently change the reconstruction.
    """
    import lifecycle_storage

    metrics = (version_record.get("evaluation_metrics") or {}) if isinstance(version_record, dict) else {}
    cutoff = version_record.get("training_cutoff")
    frozen_ids = metrics.get("training_sample_ids")
    if not cutoff or not isinstance(frozen_ids, list) or not frozen_ids:
        return None, "training_dataset_not_recorded"
    available = lifecycle_storage.get_graded_samples(str(sport).lower(), before=cutoff, context="PRE_MATCH")
    wanted = {str(sample_id) for sample_id in frozen_ids}
    selected = [sample for sample in available if str(sample.get("snapshot_id")) in wanted]
    if len(selected) != len(wanted):
        return None, "training_samples_missing"
    return selected, None


def rebuild_calibrator_from_version(version_record, sport):
    """Rebuild a promoted calibrator exactly, or refuse with a reason."""
    sport_key = _sport_key(sport)
    if not version_record:
        return None, "no_version"
    expected_model = version_record.get("model_version")
    if expected_model and expected_model != getattr(config, "MODEL_VERSION", None):
        return None, "model_version_incompatible"
    samples, reason = _frozen_training_samples(version_record, sport_key)
    if samples is None:
        return None, reason
    metrics = version_record.get("evaluation_metrics") or {}
    cutoff = version_record.get("training_cutoff")
    expected_count = version_record.get("training_sample_count")
    if expected_count is not None and int(expected_count) != len(samples):
        return None, "training_dataset_changed"
    if metrics.get("training_sample_ids_hash") and _hash_ids(samples) != metrics["training_sample_ids_hash"]:
        return None, "training_dataset_changed"
    calibrator = train_walk_forward_calibrator(samples, cutoff, sport=sport_key)
    if calibrator is None:
        return None, "calibrator_unavailable"
    expected_fingerprint = metrics.get("artifact_fingerprint")
    if expected_fingerprint and calibrator_fingerprint(calibrator) != expected_fingerprint:
        return None, "artifact_mismatch"
    try:
        setattr(calibrator, "calibration_version", version_record.get("calibration_version"))
    except Exception:
        pass
    return calibrator, None


def load_active_calibrator(sport, league_id=None, season=None, cutoff_timestamp=None):
    """Load the promoted calibrator for a sport/competition scope.

    Returns ``None`` when nothing was promoted, when the promoted artifact was
    fitted for a different model version, when it cannot be rebuilt exactly from
    its frozen training dataset, or when the requested cutoff is not after its
    training cutoff. A prediction therefore never claims calibration that was
    not actually applied and reproducible.
    """
    try:
        import lifecycle_storage
    except Exception:
        return None

    sport_key = _sport_key(sport)
    scopes = ["all"]
    if league_id is not None:
        scopes.insert(0, f"league_{league_id}")

    active = None
    for scope in scopes:
        active = lifecycle_storage.get_active_calibration(sport_key, scope)
        if active:
            break
    if not active or not cutoff_timestamp:
        return None

    expected_model = active.get("model_version")
    if expected_model and expected_model != getattr(config, "MODEL_VERSION", None):
        _LOGGER.warning(
            "active calibration %s ignored: fitted for model %s, current model %s",
            active.get("calibration_version"),
            expected_model,
            getattr(config, "MODEL_VERSION", None),
        )
        return None

    cutoff_dt = parse_utc_datetime(cutoff_timestamp)
    training_dt = parse_utc_datetime(active.get("training_cutoff"))
    if cutoff_dt is None or training_dt is None or cutoff_dt <= training_dt:
        return None

    calibrator, reason = rebuild_calibrator_from_version(active, sport_key)
    if calibrator is None:
        _LOGGER.warning(
            "active calibration %s not reproducible (%s); predictions continue uncalibrated",
            active.get("calibration_version"),
            reason,
        )
        return None
    return calibrator


def drift_report(samples, sport, calibrator, settings):
    """Recent-versus-preceding window comparison for the active calibration.

    Distinguishes outcome-distribution drift, prediction-confidence drift,
    calibration drift and genuine performance deterioration. A drift finding is
    never sufficient to promote anything.
    """
    window = int(settings["drift_window"])
    if len(samples) < 2 * window:
        return {
            "status": "insufficient_data",
            "window": window,
            "available": len(samples),
            "classifications": [],
            "model_performance_deterioration": False,
        }
    reference_samples = samples[-2 * window:-window]
    recent_samples = samples[-window:]
    reference_rows, _ = _sample_losses(reference_samples, sport, calibrator)
    recent_rows, _ = _sample_losses(recent_samples, sport, calibrator)
    reference_metrics = _metrics_from_rows(reference_rows)
    recent_metrics = _metrics_from_rows(recent_rows)
    if not reference_rows or not recent_rows:
        return {
            "status": "insufficient_data",
            "window": window,
            "classifications": [],
            "model_performance_deterioration": False,
        }

    improvement = paired_bootstrap_improvement(
        reference_rows,
        recent_rows,
        level=settings["confidence_level"],
        resamples=settings["bootstrap_resamples"],
        seed=settings["bootstrap_seed"],
    )
    brier_delta = recent_metrics["brier"] - reference_metrics["brier"]
    log_loss_delta = recent_metrics["log_loss"] - reference_metrics["log_loss"]
    ece_delta = recent_metrics["ece"] - reference_metrics["ece"]
    confidence_delta = recent_metrics["confidence_mean"] - reference_metrics["confidence_mean"]
    outcomes = set(reference_metrics["outcome_distribution"]) | set(recent_metrics["outcome_distribution"])
    outcome_delta = max(
        abs(
            recent_metrics["outcome_distribution"].get(key, 0.0)
            - reference_metrics["outcome_distribution"].get(key, 0.0)
        )
        for key in outcomes
    ) if outcomes else 0.0

    classifications = []
    if outcome_delta >= settings["drift_outcome_threshold"]:
        classifications.append("data_distribution_drift")
    if abs(confidence_delta) >= settings["drift_confidence_threshold"]:
        classifications.append("prediction_distribution_drift")
    if ece_delta >= settings["drift_ece_threshold"]:
        classifications.append("calibration_drift")

    deterioration = (
        brier_delta >= settings["rollback_brier_regression"]
        and log_loss_delta >= 0.0
        and improvement.get("pairs", 0) > 0
        and improvement.get("ci_high") is not None
        and improvement["ci_high"] < 0
    )
    if deterioration:
        classifications.append("model_performance_deterioration")

    return {
        "status": "evaluated",
        "window": window,
        "reference": {
            "start": reference_samples[0].get("timestamp"),
            "end": reference_samples[-1].get("timestamp"),
            "brier": reference_metrics["brier"],
            "log_loss": reference_metrics["log_loss"],
            "ece": reference_metrics["ece"],
            "confidence_mean": reference_metrics["confidence_mean"],
        },
        "recent": {
            "start": recent_samples[0].get("timestamp"),
            "end": recent_samples[-1].get("timestamp"),
            "brier": recent_metrics["brier"],
            "log_loss": recent_metrics["log_loss"],
            "ece": recent_metrics["ece"],
            "confidence_mean": recent_metrics["confidence_mean"],
        },
        "deltas": {
            "brier": brier_delta,
            "log_loss": log_loss_delta,
            "ece": ece_delta,
            "confidence_mean": confidence_delta,
            "outcome_share_max": outcome_delta,
        },
        "paired_improvement": improvement,
        "classifications": classifications,
        "model_performance_deterioration": deterioration,
    }


def rollback_calibration(sport, scope, reason, cutoff_timestamp=None, expected_active_version=None, evidence=None):
    """Atomically restore the previous active calibration version.

    The regressing version must still be the active one, its rollback reference
    must be restorable from its frozen training dataset, and the swap happens in
    a single transaction. Repeated calls are idempotent; a failure leaves the
    active version untouched.
    """
    import lifecycle_storage

    sport_key = _sport_key(sport)
    active = lifecycle_storage.get_active_calibration(sport_key, scope)
    if not active:
        return {"status": "no_active_version"}
    if expected_active_version is not None and active.get("calibration_version") != expected_active_version:
        return {"status": "conflict", "active": active.get("calibration_version")}
    target_version = active.get("rollback_reference")
    if not target_version:
        return {"status": "no_rollback_target"}
    target = lifecycle_storage.get_calibration_version(sport_key, scope, target_version)
    if not target:
        return {"status": "rollback_target_missing", "target": target_version}
    calibrator, failure = rebuild_calibrator_from_version(target, sport_key)
    if calibrator is None:
        return {
            "status": "rollback_target_unreconstructible",
            "target": target_version,
            "reason": failure,
        }
    result = lifecycle_storage.rollback_calibration_version_atomic(
        sport_key,
        scope,
        expected_active_version=active.get("calibration_version"),
        reason=reason,
        evidence=evidence or {"cutoff_timestamp": cutoff_timestamp},
    )
    return {**result, "reason": reason}


def evaluate_and_promote(
    sport="football",
    cutoff_timestamp=None,
    scope="all",
    min_train=None,
    min_eval=None,
    overrides=None,
):
    """Walk-forward candidate evaluation with an evidence-based promotion gate.

    Returns one of ``promoted``, ``candidate_kept``, ``rejected`` or
    ``rolled_back``. Only ``promoted`` and ``rolled_back`` change the active
    calibration, and both do so atomically. Every outcome persists its full
    evidence so the decision can be reproduced.
    """
    import lifecycle_storage

    sport_key = _sport_key(sport)
    cutoff = cutoff_timestamp or format_utc_iso(datetime.now(timezone.utc))
    settings = _learning_settings(min_train=min_train, min_eval=min_eval, overrides=overrides)
    model_version = getattr(config, "MODEL_VERSION", None)
    feature_version = getattr(config, "FEATURE_VERSION", None)
    samples = lifecycle_storage.get_graded_samples(sport_key, before=cutoff, context="PRE_MATCH")
    active = lifecycle_storage.get_active_calibration(sport_key, scope)
    incumbent_version = (active or {}).get("calibration_version")
    # Screen the eligible pool once so every decision records why individual
    # observations were unusable (invalid/non-normalized probabilities, unknown
    # outcomes, missing timestamps) rather than only the surviving count.
    screening_rows, screening_excluded = _sample_losses(samples, sport_key, None)
    cohort_limit = int(getattr(config, "CALIBRATION_MAX_SAMPLE_COHORT", 5000))

    evidence: Dict[str, Any] = {
        "learning_version": getattr(config, "CALIBRATION_LEARNING_VERSION", "unknown"),
        "decision_timestamp": cutoff,
        "sport": sport_key,
        "competition_scope": scope,
        "model_version": model_version,
        "feature_version": feature_version,
        "evaluation_config": settings,
        "eligible_sample_count": len(samples),
        "usable_sample_count": len(screening_rows),
        # The exact retrieval window, so evaluation/drift can be audited against
        # the cohort that was actually selected (newest eligible records first).
        "retrieval_limit": cohort_limit,
        "sample_window": {
            "oldest": samples[0].get("timestamp") if samples else None,
            "newest": samples[-1].get("timestamp") if samples else None,
            "truncated": bool(samples) and len(samples) >= cohort_limit,
        },
        "excluded": dict(screening_excluded),
        "excluded_count": sum(screening_excluded.values()),
        "sample_filter": {
            "context": "PRE_MATCH",
            "verified_results_only": True,
            "prediction_timestamp_before": cutoff,
            "sport": sport_key,
        },
        "prediction_context": "PRE_MATCH",
        "incumbent_version": incumbent_version,
        "incumbent_training_cutoff": (active or {}).get("training_cutoff"),
        "incumbent_model_version": (active or {}).get("model_version"),
        "gates": [],
        "drift": {"status": "not_evaluated"},
    }

    def reject(reason, *, version_suffix="rejected", extra=None):
        version = (
            f"{sport_key}-cal-{scope}-{model_version}-{cutoff[:10]}-"
            f"{version_suffix}-{hashlib.sha256(json.dumps(evidence, sort_keys=True, default=str).encode()).hexdigest()[:8]}"
        )
        record = {
            "sport": sport_key,
            "competition_scope": scope,
            "model_version": model_version,
            "calibration_version": version,
            "training_cutoff": evidence.get("training_cutoff"),
            "training_sample_count": evidence.get("training_sample_count"),
            "evaluation_metrics": {
                **evidence,
                "decision": "rejected",
                "rejection_reason": reason,
                "evaluated_at": cutoff,
                **(extra or {}),
            },
            "status": "rejected",
            "dataset_identity": evidence.get("dataset_identity") or f"{sport_key}_PRE_MATCH_graded",
        }
        lifecycle_storage.save_calibration_version(record)
        return {
            "sport": sport_key,
            "status": "rejected",
            "reason": reason,
            "calibration_version": version,
            "sample_size": len(samples),
            "metrics": None,
            "gates": evidence["gates"],
            "incumbent_version": incumbent_version,
            "evidence": evidence,
        }

    split = chronological_split(
        samples,
        settings["min_train_samples"],
        settings["min_eval_samples"],
        settings["eval_windows"],
        settings["min_window_samples"],
    )
    if split.get("reason"):
        evidence.update(
            {
                "split_reason": split["reason"],
                "split": {key: value for key, value in split.items() if key != "reason"},
            }
        )
        return reject(split["reason"])

    train = split["train"]
    evaluation = split["evaluation"]
    train_cutoff = split["train_boundary"]
    candidate_version = _candidate_version(
        sport_key, scope, split, model_version, feature_version, settings
    )

    split_evidence = {
        "train_start": split["train_start"],
        "training_cutoff": train_cutoff,
        "evaluation_start": split["evaluation_start"],
        "evaluation_end": split["evaluation_end"],
        "windows": split["windows"],
    }
    if incumbent_version and incumbent_version == candidate_version:
        # The identical dataset, cutoff and gate configuration produce the same
        # candidate identity: there is nothing to replace, so the active version
        # (and its rollback reference) is left exactly as it is.
        evidence.update(
            {
                "split": split_evidence,
                "training_cutoff": train_cutoff,
                "training_sample_count": len(train),
                "evaluation_sample_count": len(evaluation),
                "decision": "candidate_kept",
                "reason": "already_active",
                "statistical_decision": "no_change",
                "promotion_decision": "do_not_promote",
            }
        )
        active_metrics = dict(active.get("evaluation_metrics") or {})
        active_metrics["last_evaluation"] = {
            "evaluated_at": cutoff,
            "training_cutoff": train_cutoff,
            "training_sample_count": len(train),
            "evaluation_sample_count": len(evaluation),
            "decision": "already_active",
        }
        lifecycle_storage.save_calibration_version(
            {
                **active,
                "evaluation_metrics": active_metrics,
                "status": "active",
            }
        )
        return {
            "sport": sport_key,
            "status": "candidate_kept",
            "reason": "already_active",
            "calibration_version": candidate_version,
            "sample_size": len(samples),
            "metrics": None,
            "incumbent_version": incumbent_version,
            "gates": [],
            "evidence": evidence,
        }

    incumbents: List[Dict[str, Any]] = []
    incumbent_failure = None
    if active:
        calibrator, reason = rebuild_calibrator_from_version(active, sport_key)
        if calibrator is None:
            incumbent_failure = reason
        else:
            incumbents.append({"calibrator": calibrator, "version": incumbent_version, "kind": "active"})
    if not incumbents and active and incumbent_failure:
        evidence["incumbent_failure"] = incumbent_failure
        return reject(f"incumbent_unavailable:{incumbent_failure}")

    raw_metrics = evaluate_predictions(evaluation, sport_key, None)
    incumbent_metrics = (
        evaluate_predictions(evaluation, sport_key, incumbents[0]["calibrator"])
        if incumbents
        else raw_metrics
    )
    incumbent_kind = "active" if incumbents else "raw_baseline"

    candidate = train_walk_forward_calibrator(train, train_cutoff, sport=sport_key)
    if candidate is None:
        evidence.update(
            {
                "training_cutoff": train_cutoff,
                "training_sample_count": len(train),
                "evaluation_sample_count": len(evaluation),
                "raw_metrics": raw_metrics,
                "incumbent_metrics": incumbent_metrics,
                "incumbent_kind": incumbent_kind,
                "split": {key: split[key] for key in ("train_start", "train_boundary", "evaluation_start", "evaluation_end", "windows")},
            }
        )
        return reject("calibrator_not_trainable")

    candidate_metrics = evaluate_predictions(evaluation, sport_key, candidate)
    incumbent_rows, _ = _sample_losses(evaluation, sport_key, incumbents[0]["calibrator"] if incumbents else None)
    candidate_rows, _ = _sample_losses(evaluation, sport_key, candidate)
    improvement = paired_bootstrap_improvement(
        incumbent_rows,
        candidate_rows,
        level=settings["confidence_level"],
        resamples=settings["bootstrap_resamples"],
        seed=settings["bootstrap_seed"],
    )

    gates: List[Dict[str, Any]] = []

    def gate(name, passed, detail):
        gates.append({"gate": name, "passed": bool(passed), "detail": detail})
        return bool(passed)

    gate(
        "min_evaluation_samples",
        candidate_metrics["count"] >= settings["min_eval_samples"],
        {"count": candidate_metrics["count"], "required": settings["min_eval_samples"]},
    )
    gate(
        "statistical_improvement",
        improvement.get("ci_low") is not None and improvement["ci_low"] > 0,
        {
            "ci_low": improvement.get("ci_low"),
            "ci_high": improvement.get("ci_high"),
            "level": improvement.get("level"),
            "mean_improvement": improvement.get("mean_improvement"),
        },
    )
    gate(
        "practical_improvement",
        improvement.get("mean_improvement") is not None
        and improvement["mean_improvement"] >= settings["min_brier_improvement"],
        {
            "mean_improvement": improvement.get("mean_improvement"),
            "required": settings["min_brier_improvement"],
        },
    )
    gate(
        "log_loss_not_worse",
        incumbent_metrics["log_loss"] is not None
        and candidate_metrics["log_loss"] is not None
        and candidate_metrics["log_loss"] <= incumbent_metrics["log_loss"] + settings["max_log_loss_deterioration"],
        {
            "candidate": candidate_metrics["log_loss"],
            "incumbent": incumbent_metrics["log_loss"],
            "tolerance": settings["max_log_loss_deterioration"],
        },
    )
    gate(
        "ece_not_worse",
        incumbent_metrics["ece"] is not None
        and candidate_metrics["ece"] is not None
        and candidate_metrics["ece"] <= incumbent_metrics["ece"] + settings["max_ece_deterioration"],
        {
            "candidate": candidate_metrics["ece"],
            "incumbent": incumbent_metrics["ece"],
            "tolerance": settings["max_ece_deterioration"],
        },
    )

    window_results, window_ok = evaluate_windows(
        evaluation,
        split,
        sport_key,
        incumbents[0]["calibrator"] if incumbents else None,
        candidate,
        settings["max_window_brier_regression"],
    )
    gate(
        "chronological_windows",
        window_ok and bool(window_results),
        {"tolerance": settings["max_window_brier_regression"], "windows": window_results},
    )

    drift = drift_report(evaluation, sport_key, incumbents[0]["calibrator"] if incumbents else None, settings)

    evidence.update(
        {
            "split": {
                "train_start": split["train_start"],
                "training_cutoff": train_cutoff,
                "evaluation_start": split["evaluation_start"],
                "evaluation_end": split["evaluation_end"],
                "windows": split["windows"],
            },
            "training_cutoff": train_cutoff,
            "training_sample_count": len(train),
            "training_sample_ids": [sample.get("snapshot_id") for sample in train][:MAX_FROZEN_SAMPLE_IDS],
            "training_sample_ids_hash": _hash_ids(train),
            "evaluation_cutoff": split["evaluation_end"],
            "evaluation_sample_count": candidate_metrics["count"],
            "evaluation_sample_ids_hash": _hash_ids(evaluation),
            "raw_metrics": raw_metrics,
            "candidate_metrics": candidate_metrics,
            "incumbent_metrics": incumbent_metrics,
            "incumbent_kind": incumbent_kind,
            "candidate_brier": candidate_metrics["brier"],
            "incumbent_brier": incumbent_metrics["brier"],
            "raw_brier": raw_metrics["brier"],
            "candidate_log_loss": candidate_metrics["log_loss"],
            "incumbent_log_loss": incumbent_metrics["log_loss"],
            "candidate_ece": candidate_metrics["ece"],
            "incumbent_ece": incumbent_metrics["ece"],
            "paired_improvement": improvement,
            "windows": window_results,
            "drift": drift,
            "gates": gates,
            "artifact_fingerprint": calibrator_fingerprint(candidate),
            "dataset_identity": (
                f"{sport_key}|PRE_MATCH|model={model_version}|feature={feature_version}"
                f"|cutoff={train_cutoff}|n={len(train)}|ids={_hash_ids(train)[:16]}"
                f"|learn={getattr(config, 'CALIBRATION_LEARNING_VERSION', 'unknown')}"
            ),
        }
    )
    all_gates_pass = all(item["passed"] for item in gates)
    evidence["statistical_decision"] = (
        "promote" if all_gates_pass else "retain_incumbent"
    )
    evidence["promotion_decision"] = "promote" if all_gates_pass else "do_not_promote"

    if not all_gates_pass:
        # Failure to clear a gate never modifies the active version. The
        # candidate is retained as evidence with a non-active status.
        evidence["decision"] = "candidate_kept"
        evidence["rejection_reasons"] = [item["gate"] for item in gates if not item["passed"]]
        lifecycle_storage.save_calibration_version(
            {
                "sport": sport_key,
                "competition_scope": scope,
                "model_version": model_version,
                "calibration_version": candidate_version,
                "training_cutoff": train_cutoff,
                "training_sample_count": len(train),
                "evaluation_metrics": {**evidence, "evaluated_at": cutoff},
                "status": "candidate",
                "dataset_identity": evidence["dataset_identity"],
            }
        )
        rollback = None
        if (
            incumbents
            and drift.get("model_performance_deterioration")
            and active
            and active.get("rollback_reference")
        ):
            rollback = rollback_calibration(
                sport_key,
                scope,
                "active_version_degraded",
                cutoff,
                expected_active_version=incumbent_version,
                evidence={"drift": drift, "candidate_version": candidate_version},
            )
            if rollback.get("status") != "rolled_back":
                evidence["rollback_refused"] = rollback
        result = {
            "sport": sport_key,
            "status": "candidate_kept",
            "reason": evidence["rejection_reasons"],
            "calibration_version": candidate_version,
            "sample_size": len(samples),
            "metrics": candidate_metrics,
            "baseline_brier": incumbent_metrics["brier"],
            "incumbent_version": incumbent_version,
            "gates": gates,
            "evidence": evidence,
        }
        if rollback is not None:
            result["rollback"] = rollback
            if rollback.get("status") == "rolled_back":
                result["status"] = "rolled_back"
        return result

    record = {
        "sport": sport_key,
        "competition_scope": scope,
        "model_version": model_version,
        "calibration_version": candidate_version,
        "training_cutoff": train_cutoff,
        "training_sample_count": len(train),
        "evaluation_metrics": {**evidence, "evaluated_at": cutoff},
        "status": "active",
        "promoted_at": cutoff,
        "rollback_reference": incumbent_version,
        "dataset_identity": evidence["dataset_identity"],
    }
    try:
        promotion = lifecycle_storage.promote_calibration_version_atomic(
            record, expected_incumbent_version=incumbent_version
        )
    except Exception as exc:
        # A failed promotion must leave the incumbent exactly as it was.
        evidence["decision"] = "promotion_failed"
        evidence["promotion_error"] = f"{type(exc).__name__}: {exc}"[:300]
        lifecycle_storage.save_calibration_version({**record, "status": "candidate"})
        return {
            "sport": sport_key,
            "status": "candidate_kept",
            "reason": "promotion_failed",
            "error": evidence["promotion_error"],
            "calibration_version": candidate_version,
            "sample_size": len(samples),
            "metrics": candidate_metrics,
            "baseline_brier": incumbent_metrics["brier"],
            "incumbent_version": incumbent_version,
            "gates": gates,
            "evidence": evidence,
        }

    evidence["decision"] = "promoted"
    evidence["promotion"] = promotion
    lifecycle_storage.save_calibration_version(
        {**record, "evaluation_metrics": {**evidence, "promoted_at": cutoff}}
    )
    return {
        "sport": sport_key,
        "status": "promoted",
        "calibration_version": candidate_version,
        "incumbent_version": incumbent_version,
        "sample_size": len(samples),
        "metrics": candidate_metrics,
        "baseline_brier": incumbent_metrics["brier"],
        "improvement": improvement,
        "gates": gates,
        "evidence": evidence,
    }
