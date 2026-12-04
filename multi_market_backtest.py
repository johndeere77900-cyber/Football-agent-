"""Leakage-free, chronological evaluation of every supported football market.

This module answers a different question from ``model_training.primary_pick_report``
and from ``market_intelligence``'s ledger report:

* ``primary_pick_report`` scores only the 1X2 primary pick on a holdout.
* ``market_intelligence`` scores the selector against the bot's own *settled
  prediction ledger* - which is small, because production has only made a few
  hundred predictions.
* This module scores **every market the model produces** on the full historical
  corpus (tens of thousands of completed fixtures) and, on the same fixtures,
  scores the actual best-market selection strategy.

Method
------
1. Read completed results strictly before ``cutoff`` and freeze the same
   dataset ``model_training`` trains on (identical rejection rules/fingerprint).
2. Split the last ``eval_fraction`` of the chronological rows into ``folds``
   contiguous blocks.
3. For each fold: fit the football Poisson strength model on every match before
   the block's first kickoff, then predict the block. Nothing at or after a
   fold's boundary is ever visible to its fit.
4. For every fixture in the block, build the complete scoreline grid and derive
   all markets through ``poisson_model`` - the same code path production uses.
   Settle every selection through ``market_grading`` - the same rules the
   grading ledger uses.
5. Replay the selection strategy: for each fixture, only the outcomes of
   fixtures that kicked off **earlier** are in the evidence pool. The gate,
   confidence grades and rank key are ``market_intelligence``'s own, so this
   measures the shipped strategy rather than a variant of it.
6. Report accuracy, log loss, Brier, ECE, sample counts, confidence buckets,
   per-competition and per-selection breakdowns, selected-market accuracy,
   coverage and abstention rate.

Honest limitations (never silently smoothed over):

* The frozen dataset carries a final score but not the regulation/extra-time
  split, so goal markets are settled on the stored final score. Cup matches
  decided in extra time are therefore settled on 120-minute goals, exactly as
  the ``over_under``/``btts``/``team_goals`` rules specify, while 1X2 and double
  chance in this replay also use that stored score rather than a separate
  90-minute field. Production grading does distinguish them.
* Selection evidence is limited to fixtures inside the evaluation window: a
  fold's first fixture has no prior evidence and must abstain. That is the
  honest out-of-sample cost of a strategy whose evidence starts empty.
* Corners, cards, half-time markets and correct score are not evaluated because
  no prediction model for them exists (see the capability matrix).

Usage
-----
    python multi_market_backtest.py --sport football --folds 5 --eval-fraction 0.40 \
        --out multi_market_backtest.json
"""

from __future__ import annotations

import argparse
import json
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import market_grading
import market_intelligence as mi
import model_training as mt
import poisson_model
import validation_report as vr

FOOTBALL_BLOCKED_MARKETS = {
    "scoreline": "no bettable exact-score market: only top-5 scorelines are reported",
    "cards": "no historical card inputs or trained card model",
    "corners": "no historical corner inputs or trained corner model",
    "half_time_result": "no half-time model; half-time scores are not in the training dataset",
    "half_time_goals": "no half-time model; half-time scores are not in the training dataset",
}


# --------------------------------------------------------------------------- #
# Settlement (identical rules to live_lifecycle / market_grading)
# --------------------------------------------------------------------------- #

def settle(market: str, selection: Any, line: Optional[float], graded: Dict[str, Any]) -> Optional[bool]:
    """Settle one selection from the central grading record, or ``None``."""
    if not isinstance(graded, dict):
        return None
    if market == "match_result":
        record = graded.get("match_result")
        return None if not isinstance(record, dict) else record.get("outcome") == selection
    if market == "double_chance":
        record = (graded.get("double_chance") or {}).get(selection)
        return None if not isinstance(record, dict) else bool(record.get("won"))
    if market == "btts":
        record = (graded.get("btts") or {}).get(selection)
        return None if not isinstance(record, dict) else bool(record.get("won"))
    if market == "over_under":
        if not isinstance(line, (int, float)):
            return None
        key = f"{selection}_{str(line).replace('.', '_')}"
        record = (graded.get("over_under") or {}).get(key)
        return None if not isinstance(record, dict) else bool(record.get("won"))
    if market == "team_goals":
        record = (graded.get("team_goals") or {}).get(selection)
        return None if not isinstance(record, dict) else bool(record.get("won"))
    return None


# --------------------------------------------------------------------------- #
# Incremental evidence counters
# --------------------------------------------------------------------------- #

def _empty_block() -> Dict[str, Any]:
    return {
        "picks": 0,
        "wins": 0,
        "offered": 0,
        "offered_wins": 0,
        "sum_probability": 0.0,
        "log_loss": 0.0,
        "brier": 0.0,
        "buckets": {},
    }


def _update(
    block: Dict[str, Any],
    probability: float,
    won: Optional[bool],
    *,
    is_pick: bool,
) -> None:
    block["offered"] += 1
    if won is None:
        return
    block["offered_wins"] += 1 if won else 0
    if not is_pick:
        return
    # Calibration is measured on the predictions actually made for this
    # selection, exactly as production measures it on its own picked rows.
    p = _clip(probability)
    bucket = min(int(p * 10), 9)
    entry = block["buckets"].setdefault(bucket, {"samples": 0, "wins": 0, "sum_probability": 0.0})
    entry["samples"] += 1
    entry["wins"] += 1 if won else 0
    entry["sum_probability"] += p
    block["picks"] += 1
    block["wins"] += 1 if won else 0
    block["sum_probability"] += p
    block["log_loss"] += -math.log(p) if won else -math.log(1.0 - p)
    block["brier"] += (p - 1.0) ** 2 if won else p ** 2


def _clip(probability: Any) -> float:
    """A probability that log loss can always score.

    A model can legitimately round a selection to exactly 1.0 (for example
    "over 0.5 goals" late in a match) and that selection can still lose. Scoring
    the loss with ``log(1 - 1.0)`` would raise instead of recording the outcome,
    so both ends are clipped by the same epsilon.
    """
    p = min(max(float(probability), 1e-12), 1.0 - 1e-12)
    return p


def _calibration(buckets: Dict[int, Dict[str, Any]]) -> Tuple[Dict[str, Any], Optional[float]]:
    calibration = {
        f"{bucket / 10:.1f}-{(bucket + 1) / 10:.1f}": {
            "samples": int(data["samples"]),
            "observed_win_rate": data["wins"] / data["samples"],
            "mean_predicted_probability": data["sum_probability"] / data["samples"],
        }
        for bucket, data in sorted(buckets.items())
        if data["samples"]
    }
    total = sum(block["samples"] for block in calibration.values())
    if not total:
        return calibration, None
    ece = sum(
        (block["samples"] / total) * abs(block["mean_predicted_probability"] - block["observed_win_rate"])
        for block in calibration.values()
    )
    return calibration, ece


def evidence_from_block(block: Dict[str, Any], min_samples: int) -> Dict[str, Any]:
    """Turn accumulated counters into the same evidence shape production uses."""
    samples = int(block["picks"])
    wins = int(block["wins"])
    offered = int(block["offered"])
    offered_wins = int(block["offered_wins"])
    calibration, ece = _calibration(block["buckets"])
    if samples == 0:
        metrics: Dict[str, Any] = {
            "samples": 0,
            "wins": 0,
            "losses": 0,
            "accuracy": None,
            "accuracy_ci95": [0.0, 1.0],
            "log_loss": None,
            "brier": None,
            "baseline_win_rate": (offered_wins / offered) if offered else None,
            "baseline_samples": offered,
            "lift": None,
            "lift_wilson_low": None,
            "expected_calibration_error": ece,
            "calibration": calibration,
        }
        metrics["confidence"] = "INSUFFICIENT_DATA"
        return metrics
    accuracy = wins / samples
    low, high = mi.wilson_interval(wins, samples)
    baseline = (offered_wins / offered) if offered else None
    return {
        "samples": samples,
        "wins": wins,
        "losses": samples - wins,
        "accuracy": accuracy,
        "accuracy_ci95": [low, high],
        "log_loss": block["log_loss"] / samples,
        "brier": block["brier"] / samples,
        "baseline_win_rate": baseline,
        "baseline_samples": offered,
        "lift": None if baseline is None else accuracy - baseline,
        "lift_wilson_low": None if baseline is None else low - baseline,
        "expected_calibration_error": ece,
        "calibration": calibration,
        "confidence": mi.confidence_grade(
            {
                "samples": samples,
                "lift_wilson_low": None if baseline is None else low - baseline,
                "expected_calibration_error": ece,
            },
            min_samples=min_samples,
        ),
    }


def _rank_key(item: Dict[str, Any]) -> Tuple[float, float, float]:
    evidence = item["evidence"]
    return (
        evidence.get("lift_wilson_low") or 0.0,
        evidence.get("accuracy_ci95", [0.0, 0.0])[0],
        item["probability"],
    )


def select(
    candidates: Sequence[Dict[str, Any]],
    pool: Dict[Tuple[str, Any, Optional[float]], Dict[str, Any]],
    *,
    min_samples: int,
    probability_floor: float,
) -> Dict[str, Any]:
    """Apply the production gate to a candidate list using pooled evidence."""
    eligible: List[Dict[str, Any]] = []
    rejected: Dict[str, int] = {}
    for candidate in candidates:
        key = (candidate["market"], candidate["selection"], candidate["line"])
        block = pool.get(key)
        evidence = evidence_from_block(block, min_samples) if block else evidence_from_block(_empty_block(), min_samples)
        reason = None
        if evidence["samples"] < min_samples:
            reason = "insufficient_evidence"
        elif evidence["confidence"] not in mi.ELIGIBLE_GRADES:
            reason = "evidence_lift_below_threshold"
        elif candidate["probability"] < probability_floor:
            reason = "probability_below_floor"
        if reason is not None:
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        eligible.append({**candidate, "evidence": evidence})
    if not eligible:
        return {
            "status": "ABSTAINED",
            "rejected": rejected,
            "selection": None,
        }
    best = max(eligible, key=_rank_key)
    return {
        "status": "SELECTED",
        "rejected": rejected,
        "selection": best,
        "eligible_count": len(eligible),
    }


# --------------------------------------------------------------------------- #
# Walk-forward evaluation
# --------------------------------------------------------------------------- #

def _blank_metrics() -> Dict[str, Any]:
    return {
        "samples": 0,
        "wins": 0,
        "log_loss": 0.0,
        "brier": 0.0,
        "sum_probability": 0.0,
        "buckets": {},
    }


def _add_metric(target: Dict[str, Any], probability: float, won: bool) -> None:
    p = _clip(probability)
    target["samples"] += 1
    target["wins"] += 1 if won else 0
    target["sum_probability"] += p
    target["log_loss"] += -math.log(p) if won else -math.log(1.0 - p)
    target["brier"] += (p - 1.0) ** 2 if won else p ** 2
    bucket = min(int(p * 10), 9)
    entry = target["buckets"].setdefault(bucket, {"samples": 0, "wins": 0, "sum_probability": 0.0})
    entry["samples"] += 1
    entry["wins"] += 1 if won else 0
    entry["sum_probability"] += p


def _finish(metric: Dict[str, Any]) -> Dict[str, Any]:
    samples = int(metric["samples"])
    calibration, ece = _calibration(metric["buckets"])
    if not samples:
        return {
            "samples": 0,
            "accuracy": None,
            "accuracy_ci95": [0.0, 1.0],
            "log_loss": None,
            "brier": None,
            "mean_probability": None,
            "expected_calibration_error": None,
            "calibration": {},
        }
    low, high = mi.wilson_interval(int(metric["wins"]), samples)
    return {
        "samples": samples,
        "wins": int(metric["wins"]),
        "accuracy": metric["wins"] / samples,
        "accuracy_ci95": [low, high],
        "log_loss": metric["log_loss"] / samples,
        "brier": metric["brier"] / samples,
        "mean_probability": metric["sum_probability"] / samples,
        "expected_calibration_error": ece,
        "calibration": calibration,
    }


def _market_pick(candidates: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The model's highest-probability selection inside one market."""
    picks: Dict[str, Dict[str, Any]] = {}
    for candidate in candidates:
        current = picks.get(candidate["market"])
        if current is None or candidate["probability"] > current["probability"]:
            picks[candidate["market"]] = candidate
    return picks


def walk_forward_markets(
    sport: str = "football",
    *,
    cutoff: str,
    folds: int = 5,
    eval_fraction: float = 0.40,
    settings: Optional[Dict[str, Any]] = None,
    min_samples: Optional[int] = None,
    probability_floor: Optional[float] = None,
) -> Dict[str, Any]:
    if sport != "football":
        return {
            "sport": sport,
            "status": "UNSUPPORTED",
            "reason": "multi-market evaluation is implemented for football; basketball stays moneyline + total points",
        }
    settings = mt._settings(settings)
    threshold = int(min_samples if min_samples is not None else mi.MIN_SAMPLES)
    floor = float(probability_floor if probability_floor is not None else mi.MIN_SELECTION_PROBABILITY)

    raw = vr.load_rows(sport, cutoff)
    settled = vr.terminal_only(sport, raw)
    dataset = mt.build_dataset(sport, settled, cutoff)
    rows = dataset["rows"]
    base: Dict[str, Any] = {
        "sport": sport,
        "cutoff": cutoff,
        "rows_read": len(raw),
        "settled_rows": len(settled),
        "dataset_rows": len(rows),
        "dataset_fingerprint": dataset["fingerprint"],
        "rejected": dataset["rejected"],
        "min_samples": threshold,
        "probability_floor": floor,
        "folds_requested": folds,
        "eval_fraction": eval_fraction,
        "blocked_markets": FOOTBALL_BLOCKED_MARKETS,
        "model_version": None,
    }
    min_train = int(settings["min_train_samples"])
    if len(rows) < min_train:
        return {**base, "status": "INSUFFICIENT_DATA", "reason": "dataset below minimum train size"}

    eval_rows = int(len(rows) * max(0.0, min(1.0, eval_fraction)))
    start = len(rows) - eval_rows
    block = max(1, eval_rows // max(1, folds))

    by_market: Dict[str, Dict[str, Any]] = {}
    by_selection: Dict[str, Dict[str, Any]] = {}
    market_competition: Dict[str, Dict[str, Dict[str, Any]]] = {}
    primary_metric = _blank_metrics()
    primary_competition: Dict[str, Dict[str, Any]] = {}
    selector_metric = _blank_metrics()
    selector_competition: Dict[str, Dict[str, Any]] = {}
    selector_by_market: Dict[str, Dict[str, int]] = {}

    selected = 0
    abstained = 0
    evaluated = 0
    skipped_unseen = 0
    fold_reports: List[Dict[str, Any]] = []
    rejected_totals: Dict[str, int] = {}

    for index in range(folds):
        test_start = start + index * block
        test_end = len(rows) if index == folds - 1 else min(len(rows), test_start + block)
        if test_start >= len(rows) or test_end <= test_start:
            continue
        test_rows = rows[test_start:test_end]
        boundary = test_rows[0]["kickoff"]
        train_rows = [row for row in rows if row["kickoff"] < boundary]
        if len(train_rows) < min_train:
            fold_reports.append(
                {
                    "fold": index + 1,
                    "status": "INSUFFICIENT_DATA",
                    "train_samples": len(train_rows),
                    "test_samples": len(test_rows),
                }
            )
            continue
        params = mt.fit_football_model(train_rows, settings)

        # Evidence pool: settled fixtures from *earlier* evaluation fixtures.
        pool: Dict[Tuple[str, Any, Optional[float]], Dict[str, Any]] = {}
        # Per-market pick performance inside this fold's evidence window (used
        # only for the honest coverage figure, not for ranking).
        fold_selected = fold_correct = fold_evaluated = fold_abstained = 0

        for row in sorted(test_rows, key=lambda r: (r["kickoff"], r["fixture_key"])):
            prediction = mt.predict_football(params, row["home"], row["away"])
            if prediction is None:
                skipped_unseen += 1
                continue
            home_xg = prediction["expected_home_goals"]
            away_xg = prediction["expected_away_goals"]
            market_payload = poisson_model.market_probabilities(home_xg, away_xg)
            candidates = mi.extract_candidates("football", market_payload)
            if not candidates:
                skipped_unseen += 1
                continue
            graded = market_grading.grade_goal_markets(row["home_score"], row["away_score"])
            outcome: Dict[Tuple[str, Any, Optional[float]], Optional[bool]] = {}
            for candidate in candidates:
                key = (candidate["market"], candidate["selection"], candidate["line"])
                outcome[key] = settle(candidate["market"], candidate["selection"], candidate["line"], graded)

            evaluated += 1
            fold_evaluated += 1
            competition = str(row.get("league_id"))

            # 1. Evaluate the selection strategy on THIS fixture with evidence
            #    gathered strictly from earlier kickoffs.
            decision = select(candidates, pool, min_samples=threshold, probability_floor=floor)
            for reason, count in decision.get("rejected", {}).items():
                rejected_totals[reason] = rejected_totals.get(reason, 0) + count
            if decision["status"] == "SELECTED":
                best = decision["selection"]
                key = (best["market"], best["selection"], best["line"])
                won = outcome.get(key)
                if won is not None:
                    selected += 1
                    fold_selected += 1
                    fold_correct += 1 if won else 0
                    _add_metric(selector_metric, best["probability"], won)
                    market_key = best["market"]
                    bucket = selector_by_market.setdefault(market_key, {"selected": 0, "correct": 0})
                    bucket["selected"] += 1
                    bucket["correct"] += 1 if won else 0
                    comp = selector_competition.setdefault(competition, {"selected": 0, "correct": 0})
                    comp["selected"] += 1
                    comp["correct"] += 1 if won else 0
            else:
                abstained += 1
                fold_abstained += 1

            # 2. Evaluate the incumbent path: the highest-probability 1X2 pick.
            match_result = market_payload.get("match_result") or {}
            if match_result:
                top = max(match_result, key=match_result.get)
                won_primary = outcome.get(("match_result", top, None))
                if won_primary is not None:
                    _add_metric(primary_metric, match_result[top], won_primary)
                    comp = primary_competition.setdefault(competition, _blank_metrics())
                    _add_metric(comp, match_result[top], won_primary)

            # 3. Evaluate every market independently: the model's top selection
            #    inside each market, on every fixture it was offered for.
            picks = _market_pick(candidates)
            for market, pick in picks.items():
                won_market = outcome.get((pick["market"], pick["selection"], pick["line"]))
                if won_market is None:
                    continue
                target = by_market.setdefault(market, _blank_metrics())
                _add_metric(target, pick["probability"], won_market)
                comp = market_competition.setdefault(market, {}).setdefault(competition, _blank_metrics())
                _add_metric(comp, pick["probability"], won_market)
                selection_key = f"{market}:{pick['selection']}" + (
                    f":{pick['line']:g}" if pick["line"] is not None else ""
                )
                selection_target = by_selection.setdefault(selection_key, _blank_metrics())
                _add_metric(selection_target, pick["probability"], won_market)

            # 4. Only now does this fixture join the evidence pool.
            for candidate in candidates:
                key = (candidate["market"], candidate["selection"], candidate["line"])
                block_entry = pool.setdefault(key, _empty_block())
                pick = picks.get(candidate["market"])
                is_pick = (
                    pick is not None
                    and pick["market"] == candidate["market"]
                    and pick["selection"] == candidate["selection"]
                    and pick["line"] == candidate["line"]
                )
                _update(block_entry, candidate["probability"], outcome.get(key), is_pick=is_pick)

        fold_reports.append(
            {
                "fold": index + 1,
                "train_samples": len(train_rows),
                "test_samples": len(test_rows),
                "train_window": [train_rows[0]["kickoff"], train_rows[-1]["kickoff"]],
                "test_window": [test_rows[0]["kickoff"], test_rows[-1]["kickoff"]],
                "evaluated": fold_evaluated,
                "selected": fold_selected,
                "correct": fold_correct,
                "accuracy": (fold_correct / fold_selected) if fold_selected else None,
                "abstained": fold_abstained,
                "evidence_pool_keys": len(pool),
            }
        )

    selector_low, selector_high = mi.wilson_interval(selector_metric["wins"], selector_metric["samples"]) if selector_metric["samples"] else (0.0, 1.0)
    primary_finished = _finish(primary_metric)
    return {
        **base,
        "status": "EVALUATED" if evaluated else "INSUFFICIENT_DATA",
        "evaluated_fixtures": evaluated,
        "skipped_unseen_team": skipped_unseen,
        "folds": fold_reports,
        "by_market": {market: {**_finish(metric)} for market, metric in sorted(by_market.items())},
        "by_market_by_competition": {
            market: {league: _finish(metric) for league, metric in sorted(blocks.items())}
            for market, blocks in sorted(market_competition.items())
        },
        "by_selection": {
            selection: _finish(metric) for selection, metric in sorted(by_selection.items())
        },
        "primary_1x2": primary_finished,
        "primary_1x2_by_competition": {
            league: _finish(metric) for league, metric in sorted(primary_competition.items())
        },
        "selector": {
            "strategy": mi.SELECTOR_VERSION,
            "selected": selected,
            "correct": selector_metric["wins"],
            "accuracy": (selector_metric["wins"] / selected) if selected else None,
            "accuracy_ci95": [selector_low, selector_high],
            "coverage": (selected / evaluated) if evaluated else 0.0,
            "abstention_rate": (abstained / evaluated) if evaluated else 1.0,
            "abstained": abstained,
            "log_loss": (selector_metric["log_loss"] / selected) if selected else None,
            "brier": (selector_metric["brier"] / selected) if selected else None,
            "expected_calibration_error": _calibration(selector_metric["buckets"])[1],
            "calibration": _calibration(selector_metric["buckets"])[0],
            "by_market": {
                market: {
                    **values,
                    "accuracy": (values["correct"] / values["selected"]) if values["selected"] else None,
                }
                for market, values in sorted(selector_by_market.items())
            },
            "by_competition": {
                league: {
                    **values,
                    "accuracy": (values["correct"] / values["selected"]) if values["selected"] else None,
                }
                for league, values in sorted(selector_competition.items())
            },
            "rejection_totals": dict(sorted(rejected_totals.items())),
        },
        "comparison_identical_fixtures": {
            "fixtures": evaluated,
            "selector_accuracy": (selector_metric["wins"] / selected) if selected else None,
            "primary_accuracy": primary_finished.get("accuracy"),
            "selector_coverage": (selected / evaluated) if evaluated else 0.0,
            "note": (
                "The selector is compared with the highest-probability 1X2 pick on the "
                "same fixtures. Its headline accuracy is over the fixtures it chose to "
                "bet; coverage is reported alongside so a narrow sample cannot look like "
                "a broad improvement."
            ),
        },
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sport", default="football", choices=("football", "basketball"))
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--eval-fraction", type=float, default=0.40)
    parser.add_argument("--cutoff", default=None)
    parser.add_argument("--min-samples", type=int, default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    cutoff = args.cutoff or mt._now()
    report = walk_forward_markets(
        args.sport,
        cutoff=cutoff,
        folds=args.folds,
        eval_fraction=args.eval_fraction,
        min_samples=args.min_samples,
    )
    text = json.dumps(report, indent=2, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["walk_forward_markets", "settle", "evidence_from_block", "select", "main"]
