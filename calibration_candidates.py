"""Fit, evaluate and register genuine probability calibrators for the candidates.

The audit found ``config.CALIBRATION_VERSION`` was a static label: no calibrator
had ever been fitted, and every production snapshot recorded calibration status
``UNAVAILABLE``. This module fits real calibrators from the *candidate model's own
out-of-sample predictions* and proves - before and after - whether they improve
the stated probabilities.

Method (no leakage)
-------------------
1. Take the chronological out-of-sample records produced by
   ``candidate_comparison.compare`` (each record was predicted by a model fitted
   strictly before that fixture's kickoff).
2. Split each competition's records in time: the earliest 50% fit the calibrator,
   the next 25% select the method, the final 25% are the untouched test block.
3. Fit multiclass Platt scaling (one logistic map per outcome) and, when the fit
   block is large enough, multiclass isotonic regression. Both are renormalised
   so each distribution sums to 1.
4. Select the method on the selection block, then report the winner on the test
   block, which neither the model nor the calibrator was fitted on.

The fitted parameters are persisted to ``model_calibration_versions`` with status
``candidate``. Nothing is promoted: ``calibration.load_active_calibrator`` only
reads ``status = 'active'`` rows, so production behaviour is unchanged.

Honest limitation, reported with every record
---------------------------------------------
These calibrators are fitted on offline backtest predictions, not on production
graded snapshots, so ``calibration.rebuild_calibrator_from_version`` cannot yet
reconstruct them from the live ledger. Activation therefore needs a refit on the
production graded cohort once it reaches the minimum sample size, which
``graded_cohort_report`` measures.

Usage:
    python calibration_candidates.py --records records.json --out calibrators.json
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import calibration
import config
import lifecycle_storage
import model_training as mt
import time_utils
from candidate_comparison import BASKETBALL_LABELS, FOOTBALL_LABELS, score_records

MIN_FIT_SAMPLES = 200
MIN_TEST_SAMPLES = 50
MIN_ISOTONIC_SAMPLES = 400


def labels_for(sport: str) -> Tuple[str, ...]:
    return FOOTBALL_LABELS if sport == "football" else BASKETBALL_LABELS


def split_records(
    records: Sequence[Dict[str, Any]],
    *,
    sport: str = "football",
    fit_fraction: float = 0.50,
    selection_fraction: float = 0.25,
) -> Dict[str, List[Dict[str, Any]]]:
    """Split one competition's records chronologically into fit/selection/test.

    The ordering rule follows the sport, because the two histories store their
    kickoff differently:

    - Basketball (``sport="basketball"``): order by the normalised UTC instant,
      so two kickoff strings that name the same instant are adjacent, and let
      the cuts advance to the end of an equal-instant group so simultaneous
      fixtures are never spread across two blocks.
    - Football (the default, and its previous behaviour): order by the raw
      kickoff string and cut at the plain fractions. Football kickoff strings
      are compared as text, never parsed, so a naive or unusual spelling is
      neither reordered nor refused.

    Every production caller passes ``sport`` explicitly; the default keeps the
    historical behaviour for a direct caller that does not know the sport.
    """
    if sport != "basketball":
        ordered = sorted(records, key=lambda r: str(r.get("kickoff") or ""))
        n = len(ordered)
        fit_end = int(n * fit_fraction)
        selection_end = fit_end + int(n * selection_fraction)
        return {
            "fit": ordered[:fit_end],
            "selection": ordered[fit_end:selection_end],
            "test": ordered[selection_end:],
        }

    def instant(record: Dict[str, Any]) -> _dt.datetime:
        parsed = time_utils.parse_kickoff_utc(record.get("kickoff"))
        if parsed is None:
            raise ValueError(
                f"unparseable kickoff timestamp: {record.get('kickoff')!r}"
            )
        return parsed

    ordered = sorted(records, key=lambda r: (instant(r), str(r.get("fixture_key") or "")))
    instants = [instant(record) for record in ordered]
    n = len(ordered)

    def group_boundary(target: int) -> int:
        cut = max(0, min(target, n))
        while 0 < cut < n and instants[cut] == instants[cut - 1]:
            cut += 1
        return cut

    fit_end = group_boundary(int(n * fit_fraction))
    selection_end = group_boundary(int(n * (fit_fraction + selection_fraction)))
    selection_end = max(selection_end, fit_end)
    return {
        "fit": ordered[:fit_end],
        "selection": ordered[fit_end:selection_end],
        "test": ordered[selection_end:],
    }


def _outcome_prob(sample: Dict[str, Any], label: str, side: str = "candidate") -> float:
    return float((sample.get(side) or {}).get(label, 0.0))


def _fit_blocks(records: Sequence[Dict[str, Any]], side: str = "candidate") -> Dict[str, Optional[Any]]:
    """Fit Platt (always) and isotonic (when the sample supports it) per outcome."""
    usable = [record for record in records if record.get(side)]
    labels = list(usable[0][side].keys()) if usable else []
    platt = {}
    isotonic = {}
    for label in labels:
        samples = [(_outcome_prob(r, label, side), 1 if r["outcome"] == label else 0) for r in usable]
        platt[label] = calibration.fit_platt_scaling(samples)
        isotonic[label] = calibration.fit_isotonic_scaling(samples) if len(samples) >= MIN_ISOTONIC_SAMPLES else None
    return {"labels": labels, "platt": platt, "isotonic": isotonic}


def _fit_temperature(records: Sequence[Dict[str, Any]]) -> Optional[float]:
    """Fit one temperature on the logits, minimising fit-block log loss.

    Temperature scaling cannot reorder outcomes - it only softens or sharpens a
    distribution - which makes it the safest calibrator when the fit block is
    small. It is selected on evidence like every other method, never assumed.
    """
    if not records:
        return None
    best: Optional[Tuple[float, float]] = None
    steps = [0.5 + 0.05 * index for index in range(61)]  # 0.50 .. 3.50
    for temperature in steps:
        loss = 0.0
        for record in records:
            probabilities = record.get("candidate") or {}
            scaled = {}
            for label, value in probabilities.items():
                base = max(float(value), 1e-9)
                scaled[label] = base ** (1.0 / temperature)
            total = sum(scaled.values())
            if total <= 0:
                loss = float("inf")
                break
            p = scaled.get(record["outcome"], 0.0) / total
            loss += -math.log(min(max(p, 1e-12), 1.0))
        if not math.isfinite(loss):
            continue
        if best is None or loss < best[0]:
            best = (loss, temperature)
    return best[1] if best else None


def _apply(method: Dict[str, Any], probabilities: Dict[str, float]) -> Optional[Dict[str, float]]:
    """Apply per-outcome maps and renormalise; refuse an unusable map."""
    if method["kind"] == "temperature":
        temperature = method.get("temperature")
        if not temperature or temperature <= 0:
            return None
        scaled = {}
        for label in method["labels"]:
            scaled[label] = max(float(probabilities.get(label, 0.0)), 1e-9) ** (1.0 / temperature)
        total = sum(scaled.values())
        if total <= 0 or not math.isfinite(total):
            return None
        return {label: value / total for label, value in scaled.items()}
    out = {}
    for label in method["labels"]:
        if method["kind"] == "platt":
            calibrator = method["platt"].get(label)
        else:
            calibrator = method["isotonic"].get(label)
        if calibrator is None:
            return None
        out[label] = float(calibrator.calibrate(float(probabilities.get(label, 0.0))))
    total = sum(out.values())
    if total <= 0 or not math.isfinite(total):
        return None
    return {label: value / total for label, value in out.items()}


def apply_records(
    records: Sequence[Dict[str, Any]],
    method: Dict[str, Any],
    *,
    side: str = "calibrated",
) -> List[Dict[str, Any]]:
    """Attach calibrated probabilities to each record (unusable ones abstain)."""
    out = []
    for record in records:
        probabilities = record.get("candidate")
        calibrated = _apply(method, probabilities) if probabilities else None
        out.append({**record, side: calibrated})
    return out


def _reliability(records: Sequence[Dict[str, Any]], side: str) -> Dict[str, Any]:
    scored = score_records(records, side)
    return {
        "samples": scored["samples"],
        "accuracy": scored["accuracy"],
        "log_loss": scored["log_loss"],
        "brier": scored["brier"],
        "expected_calibration_error": scored.get("expected_calibration_error"),
        "reliability": scored.get("reliability"),
    }


def _serialise_method(method: Dict[str, Any]) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"kind": method["kind"], "labels": list(method["labels"])}
    if method["kind"] == "temperature":
        payload["parameters"] = {"temperature": method.get("temperature")}
        return payload
    if method["kind"] == "platt":
        payload["parameters"] = {
            label: {"a": cal.a, "b": cal.b} if cal is not None else None
            for label, cal in method["platt"].items()
        }
    else:
        payload["parameters"] = {
            label: {"x_thresholds": cal.x_thresholds, "y_values": cal.y_values} if cal is not None else None
            for label, cal in method["isotonic"].items()
        }
    return payload


def _candidate_version(sport: str, model_version: str, test_cutoff: str, evidence: Dict[str, Any]) -> str:
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:10]
    day = str(test_cutoff)[:10]
    return f"{sport}-cal-offline-{model_version}-{day}-{digest}"


def fit_candidates(
    sport: str,
    records: Sequence[Dict[str, Any]],
    *,
    model_version: str,
    persist: bool = True,
    min_fit_samples: int = MIN_FIT_SAMPLES,
    min_test_samples: int = MIN_TEST_SAMPLES,
) -> Dict[str, Any]:
    """Fit, select and test a calibrator for one sport's out-of-sample records."""
    labels = labels_for(sport)
    usable = [r for r in records if r.get("candidate") and r.get("outcome") in labels]
    split = split_records(usable, sport=sport)
    counts = {key: len(value) for key, value in split.items()}
    report: Dict[str, Any] = {
        "sport": sport,
        "model_version": model_version,
        "prediction_context": "PRE_MATCH",
        "split_samples": counts,
        "window": {
            "fit": [split["fit"][0]["kickoff"], split["fit"][-1]["kickoff"]] if split["fit"] else None,
            "selection": [split["selection"][0]["kickoff"], split["selection"][-1]["kickoff"]]
            if split["selection"]
            else None,
            "test": [split["test"][0]["kickoff"], split["test"][-1]["kickoff"]] if split["test"] else None,
        },
    }
    if counts["fit"] < min_fit_samples or counts["test"] < min_test_samples:
        report.update(
            status="insufficient_samples",
            required={"fit": min_fit_samples, "test": min_test_samples},
            reason=(
                f"fit block {counts['fit']} < {min_fit_samples} or test block "
                f"{counts['test']} < {min_test_samples}"
            ),
            persisted=None,
        )
        return report

    fitted = _fit_blocks(split["fit"])
    methods: Dict[str, Dict[str, Any]] = {"platt": {"kind": "platt", **fitted}}
    temperature = _fit_temperature(split["fit"])
    if temperature:
        methods["temperature"] = {
            "kind": "temperature",
            "labels": fitted["labels"],
            "temperature": temperature,
        }
    if all(cal is not None for cal in fitted["isotonic"].values()) and counts["fit"] >= MIN_ISOTONIC_SAMPLES:
        methods["isotonic"] = {"kind": "isotonic", **fitted}

    selection_baseline = _reliability(split["selection"], "candidate")
    selection_results = {}
    for name, method in methods.items():
        scored = _reliability(apply_records(split["selection"], method), "calibrated")
        selection_results[name] = scored
    chosen = min(
        (name for name in selection_results if selection_results[name]["log_loss"] is not None),
        key=lambda name: selection_results[name]["log_loss"],
        default=None,
    )
    if chosen is None:
        report.update(status="no_fittable_method", persisted=None)
        return report

    method = methods[chosen]
    test_baseline = _reliability(split["test"], "candidate")
    test_calibrated = _reliability(apply_records(split["test"], method), "calibrated")
    improvement = {
        "log_loss_delta": (
            test_baseline["log_loss"] - test_calibrated["log_loss"]
            if test_baseline["log_loss"] is not None and test_calibrated["log_loss"] is not None
            else None
        ),
        "brier_delta": (
            test_baseline["brier"] - test_calibrated["brier"]
            if test_baseline["brier"] is not None and test_calibrated["brier"] is not None
            else None
        ),
        "ece_delta": (
            test_baseline["expected_calibration_error"] - test_calibrated["expected_calibration_error"]
            if test_baseline["expected_calibration_error"] is not None
            and test_calibrated["expected_calibration_error"] is not None
            else None
        ),
    }
    decision = (
        "improves_test_block"
        if (improvement["log_loss_delta"] or 0) > 0 and (improvement["brier_delta"] or 0) > 0
        else "no_material_improvement"
    )
    evidence = {
        "method": chosen,
        "fit_samples": counts["fit"],
        "selection_samples": counts["selection"],
        "test_samples": counts["test"],
        "selection_baseline": selection_baseline,
        "selection_by_method": selection_results,
        "test_baseline": test_baseline,
        "test_calibrated": test_calibrated,
        "improvement": improvement,
        "decision": decision,
        "fit_window": report["window"]["fit"],
        "test_window": report["window"]["test"],
        "parameters": _serialise_method(method),
        "activation_blocked_reason": (
            "calibrator fitted on offline backtest predictions; production activation "
            "requires a refit on the graded PRE_MATCH cohort so it is reproducible "
            "from model_calibration_versions"
        ),
        "dataset_identity": f"{sport}_PRE_MATCH_offline_oos",
        "created_at": mt._now(),
    }
    version = _candidate_version(sport, model_version, str(report["window"]["test"][1]), evidence)
    report.update(
        status="fitted",
        chosen_method=chosen,
        selection=selection_baseline,
        selection_by_method=selection_results,
        test=test_calibrated,
        test_baseline=test_baseline,
        improvement=improvement,
        decision=decision,
        calibration_version=version,
        parameters=_serialise_method(method),
        evidence=evidence,
        persisted=None,
    )
    if persist:
        record = {
            "sport": sport,
            "competition_scope": "all",
            "model_version": model_version,
            "calibration_version": version,
            "training_cutoff": report["window"]["fit"][1],
            "training_sample_count": counts["fit"],
            "evaluation_metrics": evidence,
            "status": "candidate",
            "dataset_identity": evidence["dataset_identity"],
        }
        lifecycle_storage.save_calibration_version(record)
        report["persisted"] = {
            "calibration_version": version,
            "status": "candidate",
            "sport": sport,
            "competition_scope": "all",
            "training_cutoff": record["training_cutoff"],
            "training_sample_count": counts["fit"],
        }
    return report


def graded_cohort_report() -> Dict[str, Any]:
    """Measure the production graded cohort that an activatable calibrator needs.

    ``calibration.load_active_calibrator`` rebuilds a calibrator from
    ``lifecycle_storage.get_graded_samples``; without enough verified graded
    PRE_MATCH snapshots no calibrator can be activated reproducibly.
    """
    report: Dict[str, Any] = {}
    for sport in ("football", "basketball"):
        samples = lifecycle_storage.get_graded_samples(sport, context="PRE_MATCH")
        outcomes = sorted({str(s.get("actual")) for s in samples})
        report[sport] = {
            "graded_prematch_samples": len(samples),
            "outcomes_present": outcomes,
            "platt_minimum": 20,
            "activatable": len(samples) >= 20 and len(outcomes) > 1,
            "reason": None
            if len(samples) >= 20 and len(outcomes) > 1
            else f"{len(samples)} verified graded PRE_MATCH samples; Platt needs >= 20 with both outcomes",
        }
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", required=True, help="per-sport records written by candidate_comparison")
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    with open(args.records, encoding="utf-8") as handle:
        records = json.load(handle)
    artifacts = {sport: mt.active_artifact(sport) for sport in mt.SUPPORTED_SPORTS}
    report: Dict[str, Any] = {"sports": {}, "graded_cohort": graded_cohort_report()}
    for sport, sport_records in records.items():
        fallback = f"{sport}-untrained"
        model_version = (artifacts.get(sport) or {}).get("version") or fallback
        report["sports"][sport] = fit_candidates(sport, sport_records, model_version=model_version)
    text = json.dumps(report, indent=2, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    print(text)
    return 0


__all__ = [
    "split_records",
    "fit_candidates",
    "apply_records",
    "graded_cohort_report",
    "labels_for",
]

if __name__ == "__main__":
    raise SystemExit(main())
