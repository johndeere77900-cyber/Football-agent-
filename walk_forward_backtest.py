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
3. Split kickoff instants into UTC calendar periods (month or quarter). Every
   fixture sharing a kickoff instant stays in the same period.
4. For each evaluation period: train on every fixture with
   ``kickoff < period_start`` (expanding window), score the period, and score
   the equal-strength baseline on the *identical* fixture identities.
5. Pool only conclusive paired folds and report accuracy, log loss, Brier, the
   Brier skill score against the baseline, and calibration buckets.

The evaluation is fail-closed. A missing, malformed, ambiguous (timezone-naive
with a time component) or non-finite kickoff raises instead of silently
changing the split. An unsupported period name raises. There is no fallback to
an instant-count split: the report always describes the declared calendar
protocol, or it describes a failure.

Nothing is written to the database. No model is promoted. No row after a fold's
period start is ever visible to that fold's fit.

Usage
-----
    python walk_forward_backtest.py --folds 6 --eval-fraction 0.40 --out report.json
    python walk_forward_backtest.py --sport football --folds 8 --period quarter
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
from typing import Any, Dict, List, Optional, Sequence

import model_training as mt
import validation_report as vr

SPORTS = ("football", "basketball")

# Supported calendar periods and their accepted aliases. Anything else is
# rejected instead of being coerced into a different protocol.
_PERIOD_ALIASES = {
    "month": "month",
    "monthly": "month",
    "m": "month",
    "quarter": "quarter",
    "quarterly": "quarter",
    "q": "quarter",
}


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
    """Resolve a calendar period name, or raise on an unsupported value."""
    text = (
        str(value if value is not None else "month")
        .strip()
        .lower()
        .replace("-", "_")
        .replace(" ", "_")
    )
    if text not in _PERIOD_ALIASES:
        raise ValueError(
            f"unsupported calendar period {value!r}: expected one of "
            f"{sorted(_PERIOD_ALIASES)}"
        )
    return _PERIOD_ALIASES[text]


def _parse_utc_instant(value: Any) -> Optional[_dt.datetime]:
    """A UTC-normalizable instant, or None.

    A date-only value (``2025-01-13``) is a calendar date and reads as UTC
    midnight, which is how basketball history stores a kickoff. A datetime that
    carries a time but no offset is ambiguous and is rejected rather than
    guessed. Non-finite and malformed values are rejected.
    """
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        if parsed.time() != _dt.time(0, 0) or "T" in text:
            return None
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    try:
        return parsed.astimezone(_dt.timezone.utc)
    except (OverflowError, ValueError):
        return None


def _is_date_only(value: Any) -> bool:
    text = str(value).strip()
    return bool(text) and "T" not in text and len(text) == 10


def _period_start(dt: _dt.datetime, period: str) -> _dt.datetime:
    if period == "quarter":
        month = ((dt.month - 1) // 3) * 3 + 1
        return dt.replace(month=month, day=1, hour=0, minute=0, second=0, microsecond=0)
    return dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _next_period_start(start: _dt.datetime, period: str) -> _dt.datetime:
    step = 3 if period == "quarter" else 1
    month = start.month + step
    year = start.year
    while month > 12:
        month -= 12
        year += 1
    return start.replace(
        year=year, month=month, day=1, hour=0, minute=0, second=0, microsecond=0
    )


def _fixture_parity(candidate: Dict[str, Any], baseline: Dict[str, Any]) -> Dict[str, Any]:
    """Compare the exact scored fixture populations of two models.

    A fold is only conclusive when both models scored the same identities, and
    any fixture neither scored was skipped for the same documented reason.
    """
    candidate_scored = set(candidate.get("scored") or [])
    baseline_scored = set(baseline.get("scored") or [])
    candidate_excluded = dict(candidate.get("excluded") or {})
    baseline_excluded = dict(baseline.get("excluded") or {})
    matched = sorted(candidate_scored & baseline_scored)
    candidate_only = sorted(candidate_scored - baseline_scored)
    baseline_only = sorted(baseline_scored - candidate_scored)
    reason_mismatches = [
        {
            "fixture": key,
            "candidate_reason": candidate_excluded[key],
            "baseline_reason": baseline_excluded[key],
        }
        for key in sorted(set(candidate_excluded) & set(baseline_excluded))
        if candidate_excluded[key] != baseline_excluded[key]
    ]
    conclusive = bool(matched) and not candidate_only and not baseline_only and not reason_mismatches
    if not matched:
        reason = "no_paired_fixtures"
    elif candidate_only or baseline_only:
        reason = "fixture_population_mismatch"
    elif reason_mismatches:
        reason = "exclusion_reason_mismatch"
    else:
        reason = None
    return {
        "conclusive": conclusive,
        "reason": reason,
        "candidate_count": len(candidate_scored),
        "baseline_count": len(baseline_scored),
        "matched_count": len(matched),
        "matched_fixtures": matched,
        "candidate_only": candidate_only,
        "baseline_only": baseline_only,
        "exclusion_reason_mismatches": reason_mismatches,
        "candidate_exclusion_reasons": dict(sorted(candidate_excluded.items())),
        "baseline_exclusion_reasons": dict(sorted(baseline_excluded.items())),
    }


def _fold_record(
    fold_no: int,
    period_type: str,
    period_start: Optional[_dt.datetime],
    period_end: Optional[_dt.datetime],
    train_rows: Sequence[Dict[str, Any]],
    test_rows: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "fold": fold_no,
        "calendar_period": period_type,
        "training_cutoff_utc": period_start.isoformat() if period_start else None,
        "evaluation_start_utc": period_start.isoformat() if period_start else None,
        "evaluation_end_utc": period_end.isoformat() if period_end else None,
        "train_boundary_utc": period_start.isoformat() if period_start else None,
        "train_samples": len(train_rows),
        "test_samples": len(test_rows),
        "train_window": (
            [train_rows[0]["kickoff"], train_rows[-1]["kickoff"]] if train_rows else None
        ),
        "test_window": (
            [test_rows[0]["kickoff"], test_rows[-1]["kickoff"]] if test_rows else None
        ),
        "leak_free": True,
    }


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
    if isinstance(folds, bool) or not isinstance(folds, int) or folds < 1:
        raise ValueError("folds must be a positive integer for calendar folds")
    period_type_resolved = _normalize_period(
        period
        if period is not None
        else (
            calendar_period
            if calendar_period is not None
            else (
                fold_period
                if fold_period is not None
                else (
                    calendar
                    if calendar is not None
                    else (
                        period_type
                        if period_type is not None
                        else calendar_boundaries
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
        "calendar_period": period_type_resolved,
        "evaluation_protocol_version": mt.EVALUATION_PROTOCOL_VERSION,
        "timestamp_policy": "utc-calendar-boundaries; date-only kickoffs read as UTC midnight",
    }
    if len(rows) < min_train:
        return {
            **base,
            "status": "INSUFFICIENT_DATA",
            "reason": "dataset below minimum train size",
        }

    # Fail closed on any kickoff that is not a valid UTC-normalizable instant.
    instant_to_rows: Dict[_dt.datetime, List[Dict[str, Any]]] = {}
    invalid_kickoffs: List[Any] = []
    date_only_kickoffs = 0
    for row in rows:
        parsed = _parse_utc_instant(row.get("kickoff"))
        if parsed is None:
            invalid_kickoffs.append(row.get("kickoff"))
            continue
        if _is_date_only(row.get("kickoff")):
            date_only_kickoffs += 1
        instant_to_rows.setdefault(parsed, []).append(row)
    if invalid_kickoffs:
        raise ValueError(
            "walk-forward requires valid UTC-normalizable kickoff timestamps; "
            f"rejected {len(invalid_kickoffs)} row(s), examples: "
            f"{invalid_kickoffs[:5]!r}"
        )
    if not instant_to_rows:
        return {**base, "status": "INSUFFICIENT_DATA", "reason": "no usable kickoff instants"}

    instants = sorted(instant_to_rows)
    for instant in instants:
        instant_to_rows[instant].sort(
            key=lambda r: str(r.get("fixture_key") or r.get("fixture_id") or "")
        )

    clamped_fraction = max(0.0, min(1.0, float(eval_fraction)))
    eval_instant_count = max(1, int(len(instants) * clamped_fraction))
    eval_start_idx = max(0, len(instants) - eval_instant_count)

    first_eval = instants[eval_start_idx]
    last_instant = instants[-1]
    first_period = _period_start(first_eval, period_type_resolved)
    last_period = _period_start(last_instant, period_type_resolved)
    all_periods: List[_dt.datetime] = []
    cursor = first_period
    while cursor <= last_period:
        all_periods.append(cursor)
        cursor = _next_period_start(cursor, period_type_resolved)
    if len(all_periods) > folds:
        selected_periods = all_periods[-folds:]
    else:
        selected_periods = all_periods
    if not selected_periods:
        return {
            **base,
            "status": "INSUFFICIENT_DATA",
            "reason": "no calendar evaluation periods",
        }

    fit = mt.fit_football_model if sport == "football" else mt.fit_basketball_model

    fold_reports: List[Dict[str, Any]] = []
    candidate_reports: List[Dict[str, Any]] = []
    baseline_reports: List[Dict[str, Any]] = []

    for index, period_start in enumerate(selected_periods):
        period_end = _next_period_start(period_start, period_type_resolved)
        train_rows = [
            row
            for instant, rows_at in instant_to_rows.items()
            if instant < period_start
            for row in rows_at
        ]
        test_rows = [
            row
            for instant, rows_at in instant_to_rows.items()
            if period_start <= instant < period_end
            for row in rows_at
        ]
        train_rows.sort(key=lambda r: str(r.get("kickoff")))
        test_rows.sort(key=lambda r: str(r.get("kickoff")))
        fold_no = index + 1
        record = _fold_record(
            fold_no, period_type_resolved, period_start, period_end, train_rows, test_rows
        )
        # Invariants: training strictly before the period, every test row inside
        # [period_start, period_end). A violation is a defect, not a data issue.
        if any(_parse_utc_instant(r["kickoff"]) >= period_start for r in train_rows) or any(
            not (period_start <= _parse_utc_instant(r["kickoff"]) < period_end)
            for r in test_rows
        ):
            raise RuntimeError("walk-forward split leaked rows across a calendar boundary")

        if not test_rows:
            fold_reports.append(
                {
                    **record,
                    "status": "INSUFFICIENT_DATA",
                    "reason": "empty_calendar_period",
                    "candidate": None,
                    "baseline": None,
                }
            )
            continue
        if len(train_rows) < min_train:
            fold_reports.append(
                {
                    **record,
                    "status": "INSUFFICIENT_DATA",
                    "reason": "insufficient_training_samples",
                    "candidate": None,
                    "baseline": None,
                }
            )
            continue
        try:
            params = fit(train_rows, settings)
        except Exception as exc:  # report the fold, never fabricate a metric
            fold_reports.append(
                {
                    **record,
                    "status": "FAILED",
                    "reason": f"candidate fit failed: {type(exc).__name__}: {str(exc)[:200]}",
                    "candidate": None,
                    "baseline": None,
                }
            )
            continue
        try:
            baseline = vr.baseline_params(sport, train_rows)
        except Exception as exc:
            fold_reports.append(
                {
                    **record,
                    "status": "INCONCLUSIVE",
                    "reason": f"baseline estimation failed: {type(exc).__name__}: {str(exc)[:200]}",
                    "candidate": None,
                    "baseline": None,
                }
            )
            continue

        candidate_identities = mt.scored_fixture_identities(params, sport, test_rows)
        baseline_identities = mt.scored_fixture_identities(baseline, sport, test_rows)
        parity = _fixture_parity(candidate_identities, baseline_identities)
        if not parity["conclusive"]:
            fold_reports.append(
                {
                    **record,
                    "status": "INCONCLUSIVE",
                    "reason": parity["reason"],
                    "paired_population": parity,
                    "candidate": None,
                    "baseline": None,
                }
            )
            continue

        matched = set(parity["matched_fixtures"])
        paired_rows = [
            row for row in test_rows if mt.fixture_identity_value(row) in matched
        ]
        candidate = mt.primary_pick_report(
            params, sport, paired_rows, target=0.70, min_samples=100
        )
        baseline_report = mt.primary_pick_report(
            baseline, sport, paired_rows, target=0.70, min_samples=100
        )
        candidate_samples = int((candidate.get("overall") or candidate).get("samples") or 0)
        baseline_samples = int((baseline_report.get("overall") or baseline_report).get("samples") or 0)
        paired_consistent = candidate_samples == baseline_samples == len(paired_rows)
        if not paired_consistent:
            fold_reports.append(
                {
                    **record,
                    "status": "INCONCLUSIVE",
                    "reason": "paired_sample_count_mismatch",
                    "paired_population": {
                        **parity,
                        "paired_rows": len(paired_rows),
                        "candidate_samples": candidate_samples,
                        "baseline_samples": baseline_samples,
                    },
                    "candidate": None,
                    "baseline": None,
                }
            )
            continue
        candidate_reports.append(candidate)
        baseline_reports.append(baseline_report)
        fold_reports.append(
            {
                **record,
                "status": candidate.get("status"),
                "paired_population": {
                    key: parity[key]
                    for key in (
                        "candidate_count",
                        "baseline_count",
                        "matched_count",
                        "candidate_only",
                        "baseline_only",
                        "exclusion_reason_mismatches",
                        "candidate_exclusion_reasons",
                        "baseline_exclusion_reasons",
                    )
                }
                | {
                    "candidate_samples": candidate_samples,
                    "baseline_samples": baseline_samples,
                },
                "candidate": {
                    key: (candidate.get("overall") or candidate).get(key)
                    for key in (
                        "samples",
                        "accuracy",
                        "accuracy_ci95",
                        "log_loss",
                        "brier",
                        "skipped_unseen_teams",
                    )
                },
                "baseline": {
                    key: (baseline_report.get("overall") or baseline_report).get(key)
                    for key in (
                        "samples",
                        "accuracy",
                        "accuracy_ci95",
                        "log_loss",
                        "brier",
                        "skipped_unseen_teams",
                    )
                },
            }
        )

    pooled_candidate = _pool(candidate_reports)
    pooled_baseline = _pool(baseline_reports)
    fold_statuses: Dict[str, int] = {}
    for fold in fold_reports:
        status = str(fold.get("status"))
        fold_statuses[status] = fold_statuses.get(status, 0) + 1
    return {
        **base,
        "status": "EVALUATED" if pooled_candidate.get("samples") else "INSUFFICIENT_DATA",
        "folds": fold_reports,
        "fold_statuses": fold_statuses,
        "periods_considered": len(all_periods),
        "periods_reported": len(selected_periods),
        "date_only_kickoffs_normalised": date_only_kickoffs,
        "candidate": pooled_candidate,
        "baseline": pooled_baseline,
        "brier_skill_score_vs_baseline": _brier_skill(pooled_candidate, pooled_baseline),
        "paired_population_summary": {
            "folds_pooled": len(candidate_reports),
            "folds_excluded": len(fold_reports) - len(candidate_reports),
            "pooled_samples": pooled_candidate.get("samples", 0),
        },
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sport", choices=SPORTS, action="append", dest="sports")
    parser.add_argument("--folds", type=int, default=6)
    parser.add_argument("--eval-fraction", type=float, default=0.40)
    parser.add_argument("--period", default="month")
    parser.add_argument("--cutoff", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    cutoff = args.cutoff or mt._now()
    report: Dict[str, Any] = {"cutoff": cutoff, "sports": {}}
    for sport in args.sports or list(SPORTS):
        try:
            report["sports"][sport] = walk_forward(
                sport,
                cutoff=cutoff,
                folds=args.folds,
                eval_fraction=args.eval_fraction,
                period=args.period,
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
