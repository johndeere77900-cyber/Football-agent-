"""Actual settled-prediction accuracy from the bot's own prediction record.

``model_training.primary_pick_report()`` measures a model on historical holdout
fixtures. That is a model-quality measurement, never the bot's real accuracy.
This module reports the other number: how the persisted predictions actually
settled, read from ``prediction_snapshots`` joined to the append-only
``prediction_grading_ledger``.

Rules enforced here:

* Only ``WON``/``LOST`` ledger rows count; ``PENDING`` and unsettled rows are
  excluded rather than scored as correct or incorrect.
* One fixture can produce many polling snapshots. The report keeps a single
  settled snapshot per (fixture, context), so repeated cycles cannot inflate the
  sample.
* Football (1X2) and basketball (moneyline) are reported separately, PRE_MATCH
  and LIVE are reported separately, and the 70% target is only called met when
  the observed sample reaches the agreed minimum.
"""

from __future__ import annotations

import contextlib
import json
import math
from typing import Any, Dict, Iterable, List, Optional, Tuple

TABLE_LEDGER = "prediction_grading_ledger"
TABLE_SNAPSHOTS = "prediction_snapshots"

PRIMARY_MARKETS = {"football": "match_result", "basketball": "moneyline"}
DEFAULT_TARGET = 0.70
DEFAULT_MIN_SAMPLES = 500


def _json(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _wilson(correct: int, samples: int, z: float = 1.96) -> Tuple[float, float]:
    if samples <= 0:
        return (0.0, 1.0)
    p = correct / samples
    denominator = 1.0 + (z * z) / samples
    centre = (p + (z * z) / (2 * samples)) / denominator
    half = z * math.sqrt(p * (1 - p) / samples + (z * z) / (4 * samples * samples)) / denominator
    return (max(0.0, centre - half), min(1.0, centre + half))


def _load_rows() -> List[Dict[str, Any]]:
    import storage

    conn, db_type = storage._connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            cur.execute(
                f"SELECT g.grading_key, g.snapshot_id, g.sport, g.market,"
                f" g.settlement_status, g.predicted_output_json, g.actual_outcome_json,"
                f" s.fixture_id, s.prediction_context, s.prediction_timestamp, s.model_version,"
                f" s.league_id, s.season"
                f" FROM {TABLE_LEDGER} g LEFT JOIN {TABLE_SNAPSHOTS} s ON s.id = g.snapshot_id"
                f" WHERE g.settlement_status IN ('WON', 'LOST')"
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    output = []
    for row in rows:
        output.append(
            {
                "grading_key": row[0],
                "snapshot_id": row[1],
                "sport": str(row[2] or "").lower(),
                "market": row[3],
                "settlement_status": row[4],
                "predicted_output": _json(row[5]),
                "actual_outcome": _json(row[6]),
                "fixture_id": row[7],
                "prediction_context": str(row[8] or "UNKNOWN").upper(),
                "prediction_timestamp": str(row[9] or ""),
                "model_version": row[10],
                "league_id": row[11],
                "season": row[12],
            }
        )
    return output


def _dedupe(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep one settled prediction per fixture and context (latest snapshot)."""
    chosen: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for row in rows:
        key = (row["sport"], row["market"], row["fixture_id"], row["prediction_context"])
        current = chosen.get(key)
        if current is None or (row.get("snapshot_id") or 0) > (current.get("snapshot_id") or 0):
            chosen[key] = row
    return list(chosen.values())


def _metrics(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    correct = 0
    log_loss = 0.0
    brier = 0.0
    buckets: Dict[int, Dict[str, int]] = {}
    probabilities: List[float] = []
    wins: List[bool] = []
    for row in rows:
        predicted = row.get("predicted_output") or {}
        try:
            probability = float(predicted.get("probability"))
        except (TypeError, ValueError):
            continue
        won = row["settlement_status"] == "WON"
        p = min(max(probability, 1e-12), 1.0)
        correct += 1 if won else 0
        log_loss += -math.log(p) if won else -math.log(1.0 - p)
        brier += (p - 1.0) ** 2 if won else p ** 2
        probabilities.append(p)
        wins.append(won)
        bucket = min(int(p * 10), 9)
        entry = buckets.setdefault(bucket, {"samples": 0, "wins": 0, "sum_probability": 0.0})
        entry["samples"] += 1
        entry["wins"] += 1 if won else 0
        entry["sum_probability"] += p
    samples = len(probabilities)
    if samples == 0:
        return {
            "samples": 0,
            "correct": 0,
            "incorrect": 0,
            "accuracy": None,
            "accuracy_ci95": [0.0, 1.0],
            "log_loss": None,
            "brier": None,
            "calibration": {},
        }
    low, high = _wilson(correct, samples)
    calibration = {
        f"{bucket / 10:.1f}-{(bucket + 1) / 10:.1f}": {
            "samples": data["samples"],
            "observed_win_rate": data["wins"] / data["samples"],
            "mean_predicted_probability": data["sum_probability"] / data["samples"],
        }
        for bucket, data in sorted(buckets.items())
    }
    return {
        "samples": samples,
        "correct": correct,
        "incorrect": samples - correct,
        "accuracy": correct / samples,
        "accuracy_ci95": [low, high],
        "log_loss": log_loss / samples,
        "brier": brier / samples,
        "calibration": calibration,
    }


def _range(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    stamps = sorted(r["prediction_timestamp"] for r in rows if r.get("prediction_timestamp"))
    versions = sorted({str(r.get("model_version")) for r in rows if r.get("model_version")})
    return {
        "first_prediction": stamps[0] if stamps else None,
        "last_prediction": stamps[-1] if stamps else None,
        "model_versions": versions,
    }


def settled_prediction_report(
    *,
    target: float = DEFAULT_TARGET,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    rows: Optional[Iterable[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Report the bot's real settled accuracy, or an explicit insufficiency."""
    rows = _load_rows() if rows is None else list(rows)
    report: Dict[str, Any] = {
        "source": (
            "prediction_grading_ledger (WON/LOST) joined to prediction_snapshots; "
            "one settled snapshot per fixture and context"
        ),
        "target": float(target),
        "min_samples": int(min_samples),
        "by_sport": {},
    }
    for sport, primary_market in PRIMARY_MARKETS.items():
        sport_rows = [r for r in rows if r["sport"] == sport]
        primary = _dedupe(r for r in sport_rows if r["market"] == primary_market)
        contexts = {"PRE_MATCH": [], "LIVE": [], "UNKNOWN": []}
        for row in primary:
            contexts.setdefault(row["prediction_context"], []).append(row)
        entry: Dict[str, Any] = {
            "sport": sport,
            "primary_market": primary_market,
            "by_context": {},
        }
        for context, subset in contexts.items():
            if not subset:
                continue
            metrics = _metrics(subset)
            metrics.update(_range(subset))
            status = "insufficient_sample"
            target_met = False
            if metrics["samples"] >= int(min_samples) and metrics["accuracy"] is not None:
                if metrics["accuracy"] >= float(target):
                    status = "target_met"
                    target_met = True
                else:
                    status = "target_not_met"
            metrics["status"] = status
            metrics["target_met"] = target_met
            entry["by_context"][context] = metrics
        combined = _metrics(primary) if primary else _metrics([])
        combined.update(_range(primary))
        entry["all_contexts"] = combined
        entry["settled_predictions"] = len(primary)
        report["by_sport"][sport] = entry
    report["minimum_sample_note"] = (
        "A sport/context with fewer settled predictions than min_samples is reported as "
        "insufficient_sample; it is not evidence that the target was met or missed."
    )
    return report


def settled_rows() -> List[Dict[str, Any]]:
    """The settled ledger rows behind the report (WON/LOST only)."""
    return _load_rows()


def settlement_totals() -> Dict[str, int]:
    """Every ledger row counted by settlement status, including unsettled ones."""
    import storage

    conn, _db_type = storage._connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            cur.execute(f"SELECT settlement_status, count(*) FROM {TABLE_LEDGER} GROUP BY 1")
            rows = cur.fetchall()
    finally:
        conn.close()
    return {str(status or "UNKNOWN"): int(count) for status, count in rows}


__all__ = [
    "settled_prediction_report",
    "settled_rows",
    "settlement_totals",
    "PRIMARY_MARKETS",
]
