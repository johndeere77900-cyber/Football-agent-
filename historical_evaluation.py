"""Milestone 2 unified out-of-time historical evaluation.

This module does not implement another predictor. It composes the existing
production components on one frozen, identity-checked population:

* ``model_training`` freezes the dataset, fits the candidate and reports the
  equal-strength baseline.
* ``walk_forward_backtest`` provides chronological expanding-window folds.
* ``multi_market_backtest`` builds every supported football market through
  ``poisson_model`` and settles it through ``market_grading``.
* ``candidate_comparison`` scores the incumbent production path on the same
  fixtures and decision timestamps.

The only new responsibility here is orchestration and honest reporting: sample
counts, coverage, abstentions, missing targets, quarantine counts, uncertainty
and an explicit ``INSUFFICIENT_DATA`` result when the evidence is too small.

The optional ledger writer persists the fixture-level decisions to the separate
``historical_simulation_ledger``. It is off by default: no read-only evaluation
call writes to a database unless the caller asks for it.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
from typing import Any, Dict, List, Optional, Sequence

import candidate_comparison
import config
import historical_simulation_ledger
import multi_market_backtest
import walk_forward_backtest

EVALUATOR_VERSION = "historical-evaluator-v1"


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _fold_coverage(report: Dict[str, Any]) -> Dict[str, Any]:
    folds = report.get("folds") or []
    requested = int(report.get("folds_requested") or report.get("fold_count_requested") or 0)
    contributing = [
        fold
        for fold in folds
        if fold.get("status") not in (None, "INSUFFICIENT_DATA")
        and (fold.get("evaluated") or fold.get("test_samples"))
    ]
    return {
        "requested": requested,
        "reported": len(folds),
        "contributing": len(contributing),
        "insufficient": sum(
            1 for fold in folds if fold.get("status") == "INSUFFICIENT_DATA"
        ),
    }


def evaluate_football(
    cutoff: str,
    *,
    folds: int = 5,
    eval_fraction: float = 0.40,
    settings: Optional[Dict[str, Any]] = None,
    per_competition: int = 100,
    include_incumbent: bool = True,
    include_decision_records: bool = False,
) -> Dict[str, Any]:
    """Evaluate football markets and the incumbent production path together."""
    multi = multi_market_backtest.walk_forward_markets(
        "football",
        cutoff=cutoff,
        folds=folds,
        eval_fraction=eval_fraction,
        settings=settings,
        include_decision_records=include_decision_records,
    )
    baseline = walk_forward_backtest.walk_forward(
        "football", cutoff=cutoff, folds=folds, eval_fraction=eval_fraction, settings=settings
    )
    incumbent: Dict[str, Any]
    if include_incumbent:
        incumbent = candidate_comparison.compare(
            "football",
            cutoff=cutoff,
            per_competition=per_competition,
            settings=settings,
            include_records=False,
        )
    else:
        incumbent = {"status": "NOT_REQUESTED"}

    selector = multi.get("selector") or {}
    status = multi.get("status")
    minimum_samples = int(multi.get("min_samples") or 0)
    sample_sufficient = int(selector.get("selected") or 0) >= minimum_samples
    insufficient = []
    if status != "EVALUATED":
        insufficient.append(multi.get("reason") or "no evaluated fixtures")
    if not selector.get("selected"):
        insufficient.append("selector made no selected decision")
    elif not sample_sufficient:
        insufficient.append(
            f"selected sample below the evaluation minimum ({selector.get('selected')} < {minimum_samples})"
        )
    if not multi.get("by_market"):
        insufficient.append("no per-market sample")

    report = {
        "evaluator_version": EVALUATOR_VERSION,
        "sport": "football",
        "cutoff": cutoff,
        "status": "EVALUATED" if not insufficient else "INSUFFICIENT_DATA",
        "insufficient_reasons": insufficient,
        "samples": {
            "scanned_rows": multi.get("rows_read", 0),
            "settled_rows": multi.get("settled_rows", 0),
            "dataset_rows": multi.get("dataset_rows", 0),
            "evaluated_fixtures": multi.get("evaluated_fixtures", 0),
            "selected": selector.get("selected", 0),
            "abstained": selector.get("abstained", 0),
            "excluded_from_result_markets": multi.get(
                "fixtures_excluded_from_result_markets", 0
            ),
            "missing_targets": multi.get("missing_targets", 0),
            "quarantined_identity_records": multi.get(
                "quarantined_identity_records", 0
            ),
            "unresolved_identity_records": multi.get(
                "unresolved_identity_records", 0
            ),
            "identity_eligible_rows": (multi.get("eligibility") or {}).get(
                "model_eligible_rows", 0
            ),
            "regulation_fit_rows": (multi.get("eligibility") or {}).get(
                "regulation_fit_rows", 0
            ),
            "full_match_fit_rows": (multi.get("eligibility") or {}).get(
                "full_match_fit_rows", 0
            ),
        },
        "training_targets": multi.get("training_targets"),
        "model_eligibility_policy_version": multi.get(
            "model_eligibility_policy_version"
        ),
        "fold_coverage": _fold_coverage(multi),
        "minimum_samples": minimum_samples,
        "sample_sufficient": sample_sufficient,
        "accuracy": selector.get("accuracy"),
        "accuracy_ci95": selector.get("accuracy_ci95"),
        "log_loss": selector.get("log_loss"),
        "brier": selector.get("brier"),
        "expected_calibration_error": selector.get("expected_calibration_error"),
        "calibration": selector.get("calibration"),
        "coverage": selector.get("coverage"),
        "abstention_rate": selector.get("abstention_rate"),
        "abstention_reasons": selector.get("rejection_totals"),
        "by_market": multi.get("by_market"),
        "by_market_by_competition": multi.get("by_market_by_competition"),
        "by_competition": selector.get("by_competition")
        or (incumbent.get("by_competition") if include_incumbent else {}),
        "measured_lift": {
            "selector_vs_primary_accuracy": (
                (multi.get("comparison_identical_fixtures") or {}).get("selector_accuracy")
                - (multi.get("comparison_identical_fixtures") or {}).get("primary_accuracy")
                if (
                    (multi.get("comparison_identical_fixtures") or {}).get("selector_accuracy")
                    is not None
                    and (multi.get("comparison_identical_fixtures") or {}).get("primary_accuracy")
                    is not None
                )
                else None
            ),
            "brier_skill_vs_equal_strength": baseline.get(
                "brier_skill_score_vs_baseline"
            ),
            "note": "Lift is only reported with its paired sample and interval.",
        },
        "uncertainty": multi.get("uncertainty"),
        "incumbent_vs_candidate": (
            incumbent.get("pooled") if include_incumbent else incumbent
        ),
        "equal_strength_baseline": {
            "candidate": baseline.get("candidate"),
            "baseline": baseline.get("baseline"),
            "brier_skill_score_vs_baseline": baseline.get(
                "brier_skill_score_vs_baseline"
            ),
            "status": baseline.get("status"),
        },
        "components": {
            "multi_market": {k: v for k, v in multi.items() if k != "decision_records"},
            "walk_forward": baseline,
            "candidate_comparison": incumbent,
        },
        "target_policy_version": multi.get("target_policy_version"),
        "identity_policy_version": multi.get("identity_policy_version"),
        "notes": [
            "Accuracy alone is not evidence of predictive advantage.",
            "No model is promoted and no picker threshold is changed.",
            "Insufficient data stays INSUFFICIENT_DATA.",
        ],
    }
    if include_decision_records:
        report["decision_records"] = multi.get("decision_records") or []
    return report


def _basketball_total_line(total_line=None):
    if total_line is None:
        try:
            import basketball_model

            total_line = basketball_model.TOTAL_LINE
        except Exception:
            return None
    if isinstance(total_line, bool) or not isinstance(total_line, (int, float)):
        return None
    value = float(total_line)
    if not math.isfinite(value):
        return None
    return value


def _basketball_decision_records(
    records: Sequence[Dict[str, Any]],
    model_version: Optional[str] = None,
    training_cutoff=None,
    total_line=None,
) -> list:
    """Turn candidate-comparison records into fixture-level ledger decisions."""
    decisions = []
    valid_total_line = _basketball_total_line(total_line)
    feature_version_default = getattr(config, "FEATURE_VERSION", None)
    for record in records:
        kickoff = record.get("kickoff")
        fixture_key = record.get("fixture_key")
        competition = record.get("competition")
        season = record.get("season")
        actual_total = record.get("actual_total")
        record_training_cutoff = record.get("training_cutoff")
        if record_training_cutoff is None:
            record_training_cutoff = training_cutoff
        mv = record.get("model_version")
        if mv is None:
            mv = model_version
        fv = record.get("feature_version")
        if fv is None:
            fv = feature_version_default

        # Moneyline decision.
        candidate = record.get("candidate")
        selection = None
        won = None
        status = "EXCLUDED"
        exclusion = "PREDICTION_UNAVAILABLE"
        if isinstance(candidate, dict) and candidate:
            selection = max(candidate, key=candidate.get)
            won = selection == record.get("outcome")
            status = "SETTLED"
            exclusion = None
        decisions.append(
            {
                "logical_fixture_key": fixture_key,
                "sport": "basketball",
                "competition": competition,
                "season": season,
                "kickoff_at": kickoff,
                "decision_timestamp": kickoff,
                "fold_id": None,
                "training_cutoff": record_training_cutoff,
                "model_version": mv,
                "feature_version": fv,
                "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
                "source_provenance": record.get("source_provenance"),
                "market": "moneyline",
                "selection": selection,
                "line": None,
                "probabilities": candidate,
                "actual_outcome": (
                    {"won": won, "outcome": record.get("outcome")}
                    if won is not None
                    else {"outcome": record.get("outcome")}
                ),
                "settlement_status": status,
                "exclusion_reason": exclusion,
            }
        )

        # Total-points decision, generated by the point-in-time total-points
        # model rather than by the moneyline probability.
        candidate_total = record.get("candidate_total")
        if not (isinstance(candidate_total, dict) and candidate_total):
            continue
        if valid_total_line is None:
            continue
        total_selection = max(candidate_total, key=candidate_total.get)
        total_won = None
        total_status = "EXCLUDED"
        total_exclusion = "PREDICTION_UNAVAILABLE"
        if actual_total is not None:
            if actual_total == valid_total_line:
                total_status = "EXCLUDED"
                total_exclusion = "PUSH"
                total_won = None
            else:
                actual_selection = "over" if actual_total > valid_total_line else "under"
                total_won = total_selection == actual_selection
                total_status = "SETTLED"
                total_exclusion = None
        else:
            total_status = "EXCLUDED"
            total_exclusion = "MISSING_SETTLEMENT_TARGET"
        decisions.append(
            {
                "logical_fixture_key": fixture_key,
                "sport": "basketball",
                "competition": competition,
                "season": season,
                "kickoff_at": kickoff,
                "decision_timestamp": kickoff,
                "fold_id": None,
                "training_cutoff": record_training_cutoff,
                "model_version": mv,
                "feature_version": fv,
                "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
                "source_provenance": record.get("source_provenance"),
                "market": "total_points",
                "selection": total_selection,
                "line": valid_total_line,
                "probabilities": candidate_total,
                "actual_outcome": (
                    {"won": total_won, "total_points": actual_total}
                    if total_won is not None
                    else {"total_points": actual_total}
                ),
                "settlement_status": total_status,
                "exclusion_reason": total_exclusion,
            }
        )
    return decisions



def evaluate_basketball(
    cutoff: str,
    *,
    folds: int = 5,
    eval_fraction: float = 0.40,
    settings: Optional[Dict[str, Any]] = None,
    per_competition: int = 100,
    include_incumbent: bool = True,
    include_decision_records: bool = False,
) -> Dict[str, Any]:
    """Separate basketball path: moneyline and total points, final-point semantics."""
    walk = walk_forward_backtest.walk_forward(
        "basketball", cutoff=cutoff, folds=folds, eval_fraction=eval_fraction, settings=settings
    )
    incumbent = (
        candidate_comparison.compare(
            "basketball",
            cutoff=cutoff,
            per_competition=per_competition,
            settings=settings,
            include_records=True,
        )
        if include_incumbent
        else {"status": "NOT_REQUESTED"}
    )
    decision_records = (
        _basketball_decision_records(incumbent.get("records") or [])
        if include_decision_records and include_incumbent
        else []
    )

    try:
        import basketball_model

        total_line = basketball_model.TOTAL_LINE
    except Exception:
        total_line = None
    valid_total_line = _basketball_total_line(total_line)
    if valid_total_line is None:
        # Fail closed: no authoritative configured total line.
        report = {
            "evaluator_version": EVALUATOR_VERSION,
            "sport": "basketball",
            "cutoff": cutoff,
            "status": "UNAVAILABLE",
            "insufficient_reasons": ["configured basketball total line is missing or invalid"],
            "samples": {},
            "notes": ["Basketball total-points evaluation unavailable: no valid configured TOTAL_LINE."],
        }
        if include_decision_records:
            report["decision_records"] = []
        return report

    total_candidate_records: List[Dict[str, Any]] = []
    total_incumbent_records: List[Dict[str, Any]] = []
    total_pushes = 0
    total_missing = 0
    total_exclusions = 0
    for record in (incumbent.get("records") or []) if include_incumbent else []:
        actual_total = record.get("actual_total")
        candidate_total = record.get("candidate_total")
        incumbent_total = record.get("incumbent_total")
        has_candidate = isinstance(candidate_total, dict) and bool(candidate_total)
        has_incumbent = isinstance(incumbent_total, dict) and bool(incumbent_total)
        if not (has_candidate or has_incumbent):
            total_exclusions += 1
            continue
        if actual_total is None:
            total_missing += 1
            continue
        if actual_total == valid_total_line:
            total_pushes += 1
            continue
        outcome = "over" if actual_total > valid_total_line else "under"
        if has_candidate:
            total_candidate_records.append({"candidate": candidate_total, "outcome": outcome})
        if has_incumbent:
            total_incumbent_records.append({"incumbent": incumbent_total, "outcome": outcome})
    total_candidate_metrics = candidate_comparison.score_records(
        total_candidate_records, "candidate", labels=("over", "under")
    )
    total_incumbent_metrics = candidate_comparison.score_records(
        total_incumbent_records, "incumbent", labels=("over", "under")
    )
    total_candidate_metrics["pushes"] = total_pushes
    total_candidate_metrics["missing_targets"] = total_missing
    total_candidate_metrics["exclusions"] = total_exclusions
    total_incumbent_metrics["pushes"] = total_pushes
    total_incumbent_metrics["missing_targets"] = total_missing
    total_incumbent_metrics["exclusions"] = total_exclusions
    # decision records generated with actual configured line.
    if include_decision_records and include_incumbent:
        decision_records = _basketball_decision_records(
            incumbent.get("records") or [],
            total_line=valid_total_line,
        )
    candidate = walk.get("candidate") or {}
    minimum_samples = int((settings or {}).get("min_eval_samples", 300))
    sample_sufficient = int(candidate.get("samples") or 0) >= minimum_samples
    status = (
        "EVALUATED"
        if candidate.get("samples") and sample_sufficient
        else "INSUFFICIENT_DATA"
    )
    insufficient = []
    if not candidate.get("samples"):
        insufficient.append(walk.get("reason") or "no evaluated games")
    elif not sample_sufficient:
        insufficient.append(
            f"evaluated sample below the evaluation minimum ({candidate.get('samples')} < {minimum_samples})"
        )
    report = {
        "evaluator_version": EVALUATOR_VERSION,
        "sport": "basketball",
        "cutoff": cutoff,
        "status": status,
        "insufficient_reasons": insufficient,
        "samples": {
            "scanned_rows": walk.get("rows_read", 0),
            "settled_rows": walk.get("settled_rows", 0),
            "dataset_rows": walk.get("dataset_rows", 0),
            "evaluated_fixtures": candidate.get("samples", 0),
        },
        "fold_coverage": _fold_coverage(walk),
        "minimum_samples": minimum_samples,
        "sample_sufficient": sample_sufficient,
        "accuracy": candidate.get("accuracy"),
        "accuracy_ci95": candidate.get("accuracy_ci95"),
        "log_loss": candidate.get("log_loss"),
        "brier": candidate.get("brier"),
        "expected_calibration_error": candidate.get("expected_calibration_error"),
        "calibration": candidate.get("calibration"),
        "by_market": {
            "moneyline": candidate,
            "total_points": {
                "candidate": total_candidate_metrics,
                "incumbent": total_incumbent_metrics,
            },
            "total_points_candidate": total_candidate_metrics,
            "total_points_incumbent": total_incumbent_metrics,
        },
        "total_points": {
            "candidate": total_candidate_metrics,
            "incumbent": total_incumbent_metrics,
            "pushes": total_pushes,
            "missing_targets": total_missing,
            "exclusions": total_exclusions,
        },
        "by_competition": walk.get("by_competition") or {},
        "uncertainty": {
            "method": "Wilson interval on the primary pick",
            "accuracy_ci95": candidate.get("accuracy_ci95"),
        },
        "incumbent_vs_candidate": incumbent.get("pooled") if include_incumbent else incumbent,
        "equal_strength_baseline": {
            "candidate": walk.get("candidate"),
            "baseline": walk.get("baseline"),
            "brier_skill_score_vs_baseline": walk.get("brier_skill_score_vs_baseline"),
        },
        "components": {"walk_forward": walk, "candidate_comparison": incumbent},
        "notes": [
            "Basketball keeps final-point semantics including overtime.",
            "No model is promoted and no picker threshold is changed.",
        ],
    }
    if include_decision_records:
        report["decision_records"] = decision_records
    return report


def evaluate(
    sport: str,
    cutoff: str,
    *,
    folds: int = 5,
    eval_fraction: float = 0.40,
    settings: Optional[Dict[str, Any]] = None,
    per_competition: int = 100,
    include_incumbent: bool = True,
    include_decision_records: bool = False,
) -> Dict[str, Any]:
    if sport == "football":
        return evaluate_football(
            cutoff,
            folds=folds,
            eval_fraction=eval_fraction,
            settings=settings,
            per_competition=per_competition,
            include_incumbent=include_incumbent,
            include_decision_records=include_decision_records,
        )
    if sport == "basketball":
        return evaluate_basketball(
            cutoff,
            folds=folds,
            eval_fraction=eval_fraction,
            settings=settings,
            per_competition=per_competition,
            include_incumbent=include_incumbent,
            include_decision_records=include_decision_records,
        )
    raise ValueError(f"unsupported sport: {sport}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sport", choices=("football", "basketball"), action="append", dest="sports")
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--eval-fraction", type=float, default=0.40)
    parser.add_argument("--per-competition", type=int, default=100)
    parser.add_argument("--out", default=None)
    parser.add_argument("--persist", action="store_true")
    parser.add_argument("--run-id", default=None)
    args = parser.parse_args(argv)
    sports = args.sports or ["football", "basketball"]
    report: Dict[str, Any] = {"cutoff": args.cutoff, "sports": {}}
    for sport in sports:
        if args.persist:
            if not args.run_id:
                raise SystemExit("--persist requires --run-id")
            result = run_and_persist(
                sport,
                args.cutoff,
                simulation_run_id=f"{args.run_id}:{sport}",
                folds=args.folds,
                eval_fraction=args.eval_fraction,
                per_competition=args.per_competition,
            )
        else:
            result = evaluate(
                sport,
                args.cutoff,
                folds=args.folds,
                eval_fraction=args.eval_fraction,
                per_competition=args.per_competition,
            )
        report["sports"][sport] = result
    text = json.dumps(report, indent=2, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    print(text)
    return 0


def run_and_persist(
    sport: str,
    cutoff: str,
    *,
    simulation_run_id: str,
    folds: int = 5,
    eval_fraction: float = 0.40,
    settings: Optional[Dict[str, Any]] = None,
    per_competition: int = 100,
    include_incumbent: bool = True,
) -> Dict[str, Any]:
    """Evaluate and persist fixture-level decisions to the simulation ledger.

    Only this explicit function writes. The ledger is separate from the live
    ``prediction_grading_ledger`` and every row is marked
    ``HISTORICAL_SIMULATION``.
    """
    report = evaluate(
        sport,
        cutoff,
        folds=folds,
        eval_fraction=eval_fraction,
        settings=settings,
        per_competition=per_competition,
        include_incumbent=include_incumbent,
        include_decision_records=True,
    )
    records = report.get("decision_records") or []
    prepared = []
    for record in records:
        item = dict(record)
        item["simulation_run_id"] = simulation_run_id
        item["evaluator_version"] = EVALUATOR_VERSION
        prepared.append(item)
    persistence = historical_simulation_ledger.persist_records(prepared)
    aggregate = historical_simulation_ledger.aggregate_report(simulation_run_id)
    report.pop("decision_records", None)
    report["simulation_ledger"] = {
        "simulation_run_id": simulation_run_id,
        "persistence": persistence,
        "aggregate": aggregate,
    }
    return report


__all__ = [
    "EVALUATOR_VERSION",
    "evaluate",
    "evaluate_football",
    "evaluate_basketball",
    "run_and_persist",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
