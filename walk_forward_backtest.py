"""Chronological rolling-origin (walk-forward) backtest for both sports.

Why this exists
---------------
``validation_report.py`` scores a single chronological split: one train period,
one selection period, one final holdout. A single split says nothing about
whether a result is stable across time. This module runs the evaluation the way
production actually works - the model is refitted as history grows, then asked
to predict the *next* block of fixtures it has never seen - and reports every
fold separately plus a pooled figure.

Method
------
1. Read settled rows strictly before the cutoff (read-only).
2. Freeze the dataset with ``model_training.build_dataset`` (same as training,
   so identical rejection rules and fingerprint).
3. Split the final ``--eval-fraction`` of the chronological rows into ``--folds``
   contiguous blocks.
4. For each fold: fit on every row *before* the block (expanding window), score
   the block, and score the equal-strength baseline on the identical rows.
5. Pool the folds by sample count and report accuracy, log loss, Brier, the
   Brier skill score against the baseline, and calibration buckets.

Nothing is written to the database. No model is promoted. No row after a fold's
first fixture is ever visible to that fold's fit.

Usage
-----
    python walk_forward_backtest.py --folds 6 --eval-fraction 0.40 --out report.json
    python walk_forward_backtest.py --sport football --folds 8
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
from typing import Any, Dict, List, Optional, Sequence

import model_training as mt
import validation_report as vr

SPORTS = ("football", "basketball")


def _mean(values: Sequence[float], weights: Sequence[int]) -> Optional[float]:
    total = sum(weights)
    if not total:
        return None
    return sum(v * w for v, w in zip(values, weights)) / total


def _pool(reports: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Pool per-fold primary-pick reports by sample count.

    Accuracy, log loss and Brier are all means over predictions, so weighting
    each fold by its sample count reproduces the pooled mean exactly.
    """
    # ``primary_pick_report`` nests its metrics under ``overall``; older shapes
    # returned them at the top level, so accept either.
    usable = [(r.get("overall") or r) for r in reports]
    usable = [r for r in usable if r.get("samples")]
    if not usable:
        return {"samples": 0, "status": "INSUFFICIENT_DATA"}
    samples = [int(r["samples"]) for r in usable]
    pooled: Dict[str, Any] = {
        "samples": sum(samples),
        "folds_contributing": len(usable),
        "accuracy": _mean([float(r["accuracy"]) for r in usable], samples),
        "log_loss": _mean([float(r["log_loss"]) for r in usable], samples),
        "brier": _mean([float(r["brier"]) for r in usable], samples),
    }
    buckets: Dict[str, Dict[str, float]] = {}
    for report in usable:
        for name, bucket in (report.get("calibration") or {}).items():
            count = int(bucket.get("samples") or 0)
            if not count:
                continue
            entry = buckets.setdefault(
                name, {"samples": 0, "confidence_x_n": 0.0, "observed_x_n": 0.0}
            )
            entry["samples"] += count
            entry["confidence_x_n"] += float(bucket["mean_confidence"]) * count
            entry["observed_x_n"] += float(bucket["observed_rate"]) * count
    calibration = {}
    for name, entry in buckets.items():
        count = entry["samples"]
        calibration[name] = {
            "samples": count,
            "mean_confidence": entry["confidence_x_n"] / count,
            "observed_rate": entry["observed_x_n"] / count,
        }
    if calibration:
        total = sum(b["samples"] for b in calibration.values())
        ece = sum(
            b["samples"] / total * abs(b["mean_confidence"] - b["observed_rate"])
            for b in calibration.values()
        )
        pooled["calibration"] = calibration
        pooled["expected_calibration_error"] = ece
    # ``by_competition`` stays at the report's top level, alongside ``overall``.
    competitions: Dict[str, Dict[str, Any]] = {}
    for report in reports:
        for league, block in (report.get("by_competition") or {}).items():
            entry = competitions.setdefault(
                league, {"samples": 0, "correct_x_n": 0.0, "ll_x_n": 0.0}
            )
            count = int(block.get("samples") or 0)
            if not count:
                continue
            entry["samples"] += count
            entry["correct_x_n"] += float(block.get("accuracy") or 0.0) * count
            entry["ll_x_n"] += float(block.get("log_loss") or 0.0) * count
    pooled["by_competition"] = {
        league: {
            "samples": entry["samples"],
            "accuracy": entry["correct_x_n"] / entry["samples"],
            "log_loss": entry["ll_x_n"] / entry["samples"],
        }
        for league, entry in competitions.items()
        if entry["samples"]
    }
    return pooled


def _brier_skill(candidate: Dict[str, Any], baseline: Dict[str, Any]) -> Optional[float]:
    c, b = candidate.get("brier"), baseline.get("brier")
    if not c or not b:
        return None
    return 1.0 - (float(c) / float(b))


def _normalize_period(value: Any) -> str:
    text = str(value or "month").strip().lower().replace("-", "_").replace(" ", "_")
    if text in ("month", "monthly", "m"):
        return "month"
    if text in ("quarter", "quarterly", "q"):
        return "quarter"
    return "month"


def _period_start(dt: _dt.datetime, period: str) -> _dt.datetime:
    if period == "quarter":
        month = ((dt.month - 1) // 3) * 3 + 1
        return dt.replace(month=month, day=1, hour=0, minute=0, second=0, microsecond=0)
    return dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _next_period_start(start: _dt.datetime, period: str) -> _dt.datetime:
    if period == "quarter":
        month = start.month + 3
        year = start.year
        if month > 12:
            month -= 12
            year += 1
        return start.replace(year=year, month=month, day=1, hour=0, minute=0, second=0, microsecond=0)
    # next month
    year = start.year
    month = start.month + 1
    if month > 12:
        month = 1
        year += 1
    return start.replace(year=year, month=month, day=1, hour=0, minute=0, second=0, microsecond=0)


def walk_forward(
    sport: str,
    *,
    cutoff: str,
    folds: int = 6,
    eval_fraction: float = 0.40,
    settings: Optional[Dict[str, Any]] = None,
    period: Optional[Any] = None,
    calendar_period: Optional[Any] = None,
    fold_period: Optional[Any] = None,
    calendar: Optional[Any] = None,
    period_type: Optional[Any] = None,
    calendar_boundaries: Optional[Any] = None,
) -> Dict[str, Any]:
    settings = mt._settings(settings)
    period_type_resolved = _normalize_period(
        period if period is not None else (
            calendar_period if calendar_period is not None else (
                fold_period if fold_period is not None else (
                    calendar if calendar is not None else (
                        period_type if period_type is not None else calendar_boundaries
                    )
                )
            )
        )
    )
    raw = vr.load_rows(sport, cutoff)
    settled = vr.terminal_only(sport, raw)
    dataset = mt.build_dataset(
        sport, settled, cutoff, raw_rows=vr.load_raw_rows(sport, cutoff)
    )
    all_rows = dataset["rows"]
    rows, excluded_identity = mt.model_eligible_rows(all_rows, sport)
    min_train = int(settings["min_train_samples"])

    base = {
        "sport": sport,
        "cutoff": cutoff,
        "rows_read": len(raw),
        "settled_rows": len(settled),
        "dataset_rows": len(all_rows),
        "identity_eligible_rows": len(rows),
        "excluded_ineligible_identity": (
            excluded_identity["unresolved_identity"]
            + excluded_identity["quarantined_identity"]
        ),
        "eligibility": dataset.get("eligibility"),
        "training_target": "regulation" if sport == "football" else "final",
        "rejected": dataset["rejected"],
        "dataset_fingerprint": mt.fingerprint_for(
            dataset, "regulation" if sport == "football" else "final"
        ),
        "dataset_fingerprints": dataset.get("fingerprints"),
        "feature_version": getattr(mt.config, "FEATURE_VERSION", None),
        "primary_market": "match_result_1x2" if sport == "football" else "moneyline",
        "fold_count_requested": folds,
        "eval_fraction": eval_fraction,
        "min_train_samples": min_train,
    }
    if len(rows) < min_train:
        return {**base, "status": "INSUFFICIENT_DATA", "reason": "dataset below minimum train size"}

    # Group rows into kickoff instants so all fixtures sharing a kickoff stay
    # in the same evaluation block.
    instant_to_rows: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        k = r["kickoff"]
        instant_to_rows.setdefault(k, []).append(r)
    instants = sorted(instant_to_rows.keys())

    # Parse instants to datetimes for calendar boundaries.
    def _parse(s: str) -> Optional[_dt.datetime]:
        text = str(s).strip().replace("Z", "+00:00")
        try:
            parsed = _dt.datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(_dt.timezone.utc)

    instants_dt = [_parse(s) for s in instants]
    # If any instant cannot be parsed, fall back to instant-based grouping.
    use_calendar = all(d is not None for d in instants_dt)

    # Determine evaluation start instant based on eval_fraction.
    eval_instant_count = int(len(instants) * max(0.0, min(1.0, eval_fraction)))
    eval_instant_count = max(1, eval_instant_count) if instants else 0
    eval_start_idx = max(0, len(instants) - eval_instant_count)

    if use_calendar:
        first_eval_dt = instants_dt[eval_start_idx] if eval_start_idx < len(instants_dt) else instants_dt[-1]
        first_period_start = _period_start(first_eval_dt, period_type_resolved)
        # evaluation periods from first_period_start through last instant's period
        last_dt = instants_dt[-1]
        last_period_start = _period_start(last_dt, period_type_resolved)
        periods: List[_dt.datetime] = []
        cur = first_period_start
        while cur <= last_period_start:
            periods.append(cur)
            cur = _next_period_start(cur, period_type_resolved)
        # Take the last `folds` periods (if folds > 0).
        if folds and folds > 0 and len(periods) > folds:
            periods = periods[-folds:]
    else:
        # Fallback: use instants as boundaries (no calendar).
        periods = None

    fit = mt.fit_football_model if sport == "football" else mt.fit_basketball_model

    fold_reports: List[Dict[str, Any]] = []
    candidate_reports: List[Dict[str, Any]] = []
    baseline_reports: List[Dict[str, Any]] = []

    # Build list of period folds.
    if use_calendar:
        period_folds = periods
    else:
        # Original instant-based folds.
        eval_instants = instants[eval_start_idx:]
        fold_instant_groups: List[List[str]] = [[] for _ in range(folds)]
        if eval_instants:
            per_fold = max(1, len(eval_instants) // folds)
            remainder = len(eval_instants) % folds
            cursor = 0
            for i in range(folds):
                take = per_fold + (1 if i < remainder else 0)
                group = eval_instants[cursor:cursor + take]
                cursor += take
                fold_instant_groups[i] = group
        period_folds = None

    if use_calendar:
        for index, period_start in enumerate(period_folds):
            period_end = _next_period_start(period_start, period_type_resolved)
            # test rows in [period_start, period_end)
            test_rows = []
            for inst in instants:
                dti = _parse(inst)
                if dti is None:
                    continue
                if period_start <= dti < period_end:
                    test_rows.extend(instant_to_rows.get(inst, []))
            train_rows = [r for r in rows if _parse(r["kickoff"]) is not None and _parse(r["kickoff"]) < period_start]
            # Actually filter by kickoff < period_start using string compare? Use parsed.
            train_rows = [r for r in rows if (lambda d: d is not None and d < period_start)(_parse(r["kickoff"]))]
            boundary_str = period_start.isoformat()
            leak_free = all((_parse(r["kickoff"]) is not None and _parse(r["kickoff"]) < period_start) for r in train_rows) and all((_parse(r["kickoff"]) is not None and period_start <= _parse(r["kickoff"]) < period_end) for r in test_rows)
            if not leak_free and (train_rows or test_rows):
                raise RuntimeError("walk-forward split leaked future rows into training")
            fold_no = index + 1
            if not test_rows:
                fold_reports.append(
                    {
                        "fold": fold_no,
                        "status": "INSUFFICIENT_DATA",
                        "reason": "empty_calendar_period",
                        "train_samples": len(train_rows),
                        "test_samples": 0,
                        "training_cutoff_utc": period_start.isoformat(),
                        "evaluation_start_utc": period_start.isoformat(),
                        "evaluation_end_utc": period_end.isoformat(),
                        "train_boundary_utc": period_start.isoformat(),
                        "test_window": None,
                        "leak_free": True,
                    }
                )
                continue
            if len(train_rows) < min_train:
                fold_reports.append(
                    {
                        "fold": fold_no,
                        "status": "INSUFFICIENT_DATA",
                        "reason": "insufficient_training_samples",
                        "train_samples": len(train_rows),
                        "test_samples": len(test_rows),
                        "training_cutoff_utc": period_start.isoformat(),
                        "evaluation_start_utc": period_start.isoformat(),
                        "evaluation_end_utc": period_end.isoformat(),
                        "train_boundary_utc": period_start.isoformat(),
                        "test_window": [test_rows[0]["kickoff"], test_rows[-1]["kickoff"]] if test_rows else None,
                        "leak_free": True,
                    }
                )
                continue
            try:
                params = fit(train_rows, settings)
            except Exception as exc:
                fold_reports.append(
                    {
                        "fold": fold_no,
                        "status": "FAILED",
                        "reason": f"{type(exc).__name__}: {str(exc)[:200]}",
                        "train_samples": len(train_rows),
                        "test_samples": len(test_rows),
                        "training_cutoff_utc": period_start.isoformat(),
                        "evaluation_start_utc": period_start.isoformat(),
                        "evaluation_end_utc": period_end.isoformat(),
                        "train_boundary_utc": period_start.isoformat(),
                        "test_window": [test_rows[0]["kickoff"], test_rows[-1]["kickoff"]] if test_rows else None,
                        "leak_free": True,
                    }
                )
                continue
            try:
                baseline = vr.baseline_params(sport, train_rows)
            except Exception as exc:
                fold_reports.append(
                    {
                        "fold": fold_no,
                        "status": "INCONCLUSIVE",
                        "reason": f"baseline estimation failed: {type(exc).__name__}: {str(exc)[:200]}",
                        "train_samples": len(train_rows),
                        "test_samples": len(test_rows),
                        "training_cutoff_utc": period_start.isoformat(),
                        "evaluation_start_utc": period_start.isoformat(),
                        "evaluation_end_utc": period_end.isoformat(),
                        "train_boundary_utc": period_start.isoformat(),
                        "test_window": [test_rows[0]["kickoff"], test_rows[-1]["kickoff"]] if test_rows else None,
                        "leak_free": True,
                        "candidate": None,
                        "baseline": None,
                    }
                )
                continue
            candidate = mt.primary_pick_report(params, sport, test_rows, target=0.70, min_samples=100)
            baseline_report = mt.primary_pick_report(
                baseline, sport, test_rows, target=0.70, min_samples=100
            )
            candidate_reports.append(candidate)
            baseline_reports.append(baseline_report)
            fold_reports.append(
                {
                    "fold": fold_no,
                    "status": candidate.get("status"),
                    "train_samples": len(train_rows),
                    "test_samples": len(test_rows),
                    "train_window": [train_rows[0]["kickoff"], train_rows[-1]["kickoff"]] if train_rows else None,
                    "test_window": [test_rows[0]["kickoff"], test_rows[-1]["kickoff"]] if test_rows else None,
                    "training_cutoff_utc": period_start.isoformat(),
                    "evaluation_start_utc": period_start.isoformat(),
                    "evaluation_end_utc": period_end.isoformat(),
                    "train_boundary_utc": period_start.isoformat(),
                    "leak_free": True,
                    "candidate": {
                        key: (candidate.get("overall") or candidate).get(key)
                        for key in ("samples", "accuracy", "accuracy_ci95", "log_loss", "brier", "skipped_unseen_teams")
                    },
                    "baseline": {
                        key: (baseline_report.get("overall") or baseline_report).get(key)
                        for key in ("samples", "accuracy", "accuracy_ci95", "log_loss", "brier", "skipped_unseen_teams")
                    },
                }
            )
    else:
        # Fallback instant-based (original behaviour).
        fold_instant_groups = fold_instant_groups
        for index in range(folds):
            group = fold_instant_groups[index]
            if not group:
                fold_reports.append({"fold": index + 1, "status": "INSUFFICIENT_DATA", "reason": "no_evaluation_instants", "train_samples": 0, "test_samples": 0})
                continue
            boundary = group[0]
            test_rows = [r for inst in group for r in instant_to_rows.get(inst, [])]
            train_rows = [r for r in rows if r["kickoff"] < boundary]
            leak_free = bool(train_rows) and all(r["kickoff"] < boundary for r in train_rows) and all(r["kickoff"] >= boundary for r in test_rows)
            if not leak_free:
                raise RuntimeError("walk-forward split leaked future rows into training")
            if len(train_rows) < min_train:
                fold_reports.append({"fold": index + 1, "status": "INSUFFICIENT_DATA", "reason": "insufficient_training_samples", "train_samples": len(train_rows), "test_samples": len(test_rows), "train_boundary_utc": boundary, "test_window": [test_rows[0]["kickoff"], test_rows[-1]["kickoff"]] if test_rows else None, "leak_free": leak_free})
                continue
            try:
                params = fit(train_rows, settings)
            except Exception as exc:
                fold_reports.append({"fold": index + 1, "status": "FAILED", "reason": f"{type(exc).__name__}: {str(exc)[:200]}", "train_samples": len(train_rows), "test_samples": len(test_rows), "train_boundary_utc": boundary, "test_window": [test_rows[0]["kickoff"], test_rows[-1]["kickoff"]] if test_rows else None, "leak_free": leak_free})
                continue
            try:
                baseline = vr.baseline_params(sport, train_rows)
            except Exception as exc:
                fold_reports.append({"fold": index + 1, "status": "INCONCLUSIVE", "reason": f"baseline estimation failed: {type(exc).__name__}: {str(exc)[:200]}", "train_samples": len(train_rows), "test_samples": len(test_rows), "train_boundary_utc": boundary, "test_window": [test_rows[0]["kickoff"], test_rows[-1]["kickoff"]] if test_rows else None, "leak_free": leak_free})
                continue
            candidate = mt.primary_pick_report(params, sport, test_rows, target=0.70, min_samples=100)
            baseline_report = mt.primary_pick_report(baseline, sport, test_rows, target=0.70, min_samples=100)
            candidate_reports.append(candidate)
            baseline_reports.append(baseline_report)
            fold_reports.append({
                "fold": index + 1,
                "status": candidate.get("status"),
                "train_samples": len(train_rows),
                "test_samples": len(test_rows),
                "train_window": [train_rows[0]["kickoff"], train_rows[-1]["kickoff"]] if train_rows else None,
                "test_window": [test_rows[0]["kickoff"], test_rows[-1]["kickoff"]] if test_rows else None,
                "train_boundary_utc": boundary,
                "leak_free": leak_free,
                "candidate": {key: (candidate.get("overall") or candidate).get(key) for key in ("samples", "accuracy", "accuracy_ci95", "log_loss", "brier", "skipped_unseen_teams")},
                "baseline": {key: (baseline_report.get("overall") or baseline_report).get(key) for key in ("samples", "accuracy", "accuracy_ci95", "log_loss", "brier", "skipped_unseen_teams")},
            })

    pooled_candidate = _pool(candidate_reports)
    pooled_baseline = _pool(baseline_reports)
    return {
        **base,
        "status": "EVALUATED" if pooled_candidate.get("samples") else "INSUFFICIENT_DATA",
        "folds": fold_reports,
        "candidate": pooled_candidate,
        "baseline": pooled_baseline,
        "brier_skill_score_vs_baseline": _brier_skill(pooled_candidate, pooled_baseline),
        "calendar_period": period_type_resolved,
        "evaluation_protocol_version": mt.EVALUATION_PROTOCOL_VERSION,
    }

    pooled_candidate = _pool(candidate_reports)
    pooled_baseline = _pool(baseline_reports)
    return {
        **base,
        "status": "EVALUATED" if pooled_candidate.get("samples") else "INSUFFICIENT_DATA",
        "folds": fold_reports,
        "candidate": pooled_candidate,
        "baseline": pooled_baseline,
        "brier_skill_score_vs_baseline": _brier_skill(pooled_candidate, pooled_baseline),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sport", choices=SPORTS, action="append", dest="sports")
    parser.add_argument("--folds", type=int, default=6)
    parser.add_argument("--eval-fraction", type=float, default=0.40)
    parser.add_argument("--cutoff", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    cutoff = args.cutoff or mt._now()
    report: Dict[str, Any] = {"cutoff": cutoff, "sports": {}}
    for sport in args.sports or list(SPORTS):
        try:
            report["sports"][sport] = walk_forward(
                sport, cutoff=cutoff, folds=args.folds, eval_fraction=args.eval_fraction
            )
        except Exception as exc:  # report the failure, never fabricate a metric
            report["sports"][sport] = {
                "sport": sport,
                "status": "error",
                "error_class": type(exc).__name__,
                "error": str(exc)[:300],
            }
    text = json.dumps(report, indent=2, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
