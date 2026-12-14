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
   grading ledger uses, including the regulation/extra-time split.
5. Replay the selection strategy in **kickoff groups**: every fixture sharing an
   exact kickoff timestamp is predicted and selected against the *same* evidence
   snapshot (strictly earlier kickoffs only). The group's outcomes join the
   evidence pool only after the whole group has been evaluated, so one result
   can never help or hurt a fixture that started at the same moment.
6. Report accuracy, log loss, Brier, ECE, sample counts, confidence buckets,
   per-competition and per-selection breakdowns, selected-market accuracy,
   coverage, abstention, same-kickoff group counts and block-bootstrap
   uncertainty alongside the Wilson interval.

Settlement rules (identical to production ``market_grading.grade_fixture_markets``):

* 1X2 and double chance settle on the **90-minute (regulation)** score.
  API-Football stores that in ``score.fulltime``; it is recovered from
  ``historical_fixtures.raw_json`` for every extra-time/penalty fixture.
* Total goals, BTTS and team goals settle on the **full match** score
  (120 minutes, excluding penalty shootouts).
* A cup fixture whose regulation score cannot be recovered (for example an ESPN
  row that stores no score breakdown) is **excluded** from 1X2 and double chance
  rather than guessed, with the count reported.

Honest limitations (never silently smoothed over):

* Selection evidence is limited to fixtures inside the evaluation window: a
  fold's first fixture has no prior evidence and must abstain. That is the
  honest out-of-sample cost of a strategy whose evidence starts empty.
* The Wilson interval assumes independent outcomes. Football results are
  correlated within a matchday and within a competition-season, so a date-block
  and a competition-season block bootstrap are reported next to it; neither
  interval is chosen for looking better.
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
import random
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import historical_match_policy
import historical_simulation_ledger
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

# A fixture in one of these states was not decided in 90 minutes, so the stored
# final score is NOT the 1X2/double-chance settlement score.
EXTRA_TIME_STATUSES = frozenset({"AET", "PEN"})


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


def graded_for_fixture(
    final_home: int,
    final_away: int,
    regulation: Optional[Tuple[Any, Any]],
) -> Dict[str, Any]:
    """Combine regulation settlement (1X2/DC) with full-match settlement (goals).

    ``regulation`` is ``None`` when the 90-minute score could not be recovered;
    in that case the result markets are left unsettled instead of borrowing the
    extra-time score.
    """
    graded = dict(market_grading.grade_goal_markets(final_home, final_away))
    if regulation is None:
        graded["match_result"] = None
        graded["double_chance"] = None
        return graded
    reg_home, reg_away = regulation
    reg_graded = market_grading.grade_goal_markets(reg_home, reg_away)
    graded["match_result"] = reg_graded["match_result"]
    graded["double_chance"] = reg_graded["double_chance"]
    return graded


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


def select(
    candidates: Sequence[Dict[str, Any]],
    pool: Dict[Tuple[str, Any, Optional[float]], Dict[str, Any]],
    *,
    min_samples: int,
    probability_floor: float,
) -> Dict[str, Any]:
    """Apply the production gate to a candidate list using pooled evidence.

    The gate, the probability floor, the ranking key and the abstention policy are
    *not* reimplemented here: they come from ``market_intelligence``'s
    ``evaluate_candidate_set``, which is the same function the live selector runs
    over ledger evidence. A backtest therefore cannot silently score a different
    selector than the one the bot uses.
    """
    with_evidence: List[Dict[str, Any]] = []
    for candidate in candidates:
        key = (candidate["market"], candidate["selection"], candidate["line"])
        block = pool.get(key)
        evidence = (
            evidence_from_block(block, min_samples)
            if block
            else evidence_from_block(_empty_block(), min_samples)
        )
        with_evidence.append({**candidate, "evidence": evidence})

    decision = mi.evaluate_candidate_set(
        with_evidence, min_samples=min_samples, probability_floor=probability_floor
    )
    if decision["best"] is None:
        return {
            "status": "ABSTAINED",
            "rejected": decision["rejected"],
            "selection": None,
        }
    return {
        "status": "SELECTED",
        "rejected": decision["rejected"],
        "selection": decision["best"],
        "eligible_count": len(decision["eligible"]),
    }


# --------------------------------------------------------------------------- #
# Metrics accumulation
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


def _merge_metric(target: Dict[str, Any], source: Dict[str, Any]) -> None:
    target["samples"] += source["samples"]
    target["wins"] += source["wins"]
    target["log_loss"] += source["log_loss"]
    target["brier"] += source["brier"]
    target["sum_probability"] += source["sum_probability"]
    for bucket, entry in source["buckets"].items():
        slot = target["buckets"].setdefault(bucket, {"samples": 0, "wins": 0, "sum_probability": 0.0})
        slot["samples"] += entry["samples"]
        slot["wins"] += entry["wins"]
        slot["sum_probability"] += entry["sum_probability"]


def _merge_competition(target: Dict[str, Dict[str, Any]], source: Dict[str, Dict[str, Any]]) -> None:
    for league, metric in source.items():
        _merge_metric(target.setdefault(league, _blank_metrics()), metric)


def _merge_selection_counts(
    target: Dict[str, Dict[str, int]], source: Dict[str, Dict[str, int]]
) -> None:
    for name, values in source.items():
        slot = target.setdefault(name, {"selected": 0, "correct": 0})
        slot["selected"] += values["selected"]
        slot["correct"] += values["correct"]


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


def _market_pick(candidates: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The model's highest-probability selection inside one market."""
    picks: Dict[str, Dict[str, Any]] = {}
    for candidate in candidates:
        current = picks.get(candidate["market"])
        if current is None or candidate["probability"] > current["probability"]:
            picks[candidate["market"]] = candidate
    return picks


# --------------------------------------------------------------------------- #
# Same-kickoff-safe replay
# --------------------------------------------------------------------------- #

def kickoff_group(kickoff: Any) -> str:
    """A comparable group key for one kickoff timestamp.

    Two stored strings can describe the same instant with different offsets, so
    the key is normalised to UTC before grouping. Anything unparseable falls
    back to its literal text: never guess that two fixtures are simultaneous.
    """
    import datetime as _dt

    from time_utils import parse_utc_datetime

    parsed = parse_utc_datetime(kickoff)
    if parsed is None:
        return str(kickoff)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.astimezone(_dt.timezone.utc).isoformat()


def evaluate_sequence(
    fixtures: Sequence[Dict[str, Any]],
    *,
    min_samples: int,
    probability_floor: float,
) -> Dict[str, Any]:
    """Replay fixtures in kickoff groups without same-kickoff information leakage.

    Every fixture in this list must carry:

    * ``kickoff``      - normalised kickoff timestamp (string, sortable),
    * ``fixture_key``  - stable unique key,
    * ``competition``  - league identifier for the competition breakdown,
    * ``season``       - season identifier for the block bootstrap,
    * ``candidates``   - settled market candidates for this fixture,
    * ``outcome``      - ``{(market, selection, line): won}``,
    * ``primary``      - ``(selection, probability, won)`` or ``None``.

    All fixtures sharing the exact same kickoff timestamp are evaluated against
    the same evidence pool, and the pool is only advanced once the whole group
    is scored. The caller owns model fitting: this function only replays the
    selector and the incumbent 1X2 path.
    """
    ordered = sorted(fixtures, key=lambda f: (kickoff_group(f["kickoff"]), f["fixture_key"]))
    pool: Dict[Tuple[str, Any, Optional[float]], Dict[str, Any]] = {}
    summary: Dict[str, Any] = {
        "evaluated": 0,
        "selected": 0,
        "correct": 0,
        "abstained": 0,
        "unsettleable_selection": 0,
        "by_market": {},
        "by_selection": {},
        "market_competition": {},
        "primary": _blank_metrics(),
        "primary_competition": {},
        "selector": _blank_metrics(),
        "selector_competition": {},
        "selector_by_market": {},
        "rejected": {},
        "records": [],
        "groups": 0,
        "same_kickoff_groups": 0,
        "same_kickoff_fixtures": 0,
        "evidence_pool_keys": 0,
        "decisions": [],
    }

    index = 0
    while index < len(ordered):
        kickoff = kickoff_group(ordered[index]["kickoff"])
        end = index
        while end < len(ordered) and kickoff_group(ordered[end]["kickoff"]) == kickoff:
            end += 1
        group = ordered[index:end]
        index = end

        summary["groups"] += 1
        if len(group) > 1:
            summary["same_kickoff_groups"] += 1
            summary["same_kickoff_fixtures"] += len(group)

        # The evidence pool is frozen for the whole group: every decision below
        # sees only outcomes from strictly earlier kickoff timestamps.
        staged: List[Tuple[List[Dict[str, Any]], Dict[Any, Optional[bool]], Dict[str, Dict[str, Any]]]] = []
        for fixture in group:
            candidates = fixture["candidates"]
            outcome = fixture["outcome"]
            competition = str(fixture.get("competition"))
            summary["evaluated"] += 1

            decision = select(
                candidates, pool, min_samples=min_samples, probability_floor=probability_floor
            )
            for reason, count in decision.get("rejected", {}).items():
                summary["rejected"][reason] = summary["rejected"].get(reason, 0) + count
            picks = _market_pick(candidates)

            if decision["status"] == "SELECTED":
                best = decision["selection"]
                summary["decisions"].append(
                    (
                        fixture["fixture_key"],
                        "SELECTED",
                        (best["market"], best["selection"], best["line"]),
                    )
                )
                key = (best["market"], best["selection"], best["line"])
                won = outcome.get(key)
                if won is None:
                    # Candidates are pre-filtered for settlement, so this is a
                    # bug rather than a gap in the result: never count it.
                    summary["unsettleable_selection"] += 1
                    summary["abstained"] += 1
                else:
                    summary["selected"] += 1
                    summary["correct"] += 1 if won else 0
                    _add_metric(summary["selector"], best["probability"], won)
                    bucket = summary["selector_by_market"].setdefault(
                        best["market"], {"selected": 0, "correct": 0}
                    )
                    bucket["selected"] += 1
                    bucket["correct"] += 1 if won else 0
                    comp = summary["selector_competition"].setdefault(
                        competition, {"selected": 0, "correct": 0}
                    )
                    comp["selected"] += 1
                    comp["correct"] += 1 if won else 0
                    summary["records"].append(
                        {
                            "date": str(fixture["kickoff"])[:10],
                            "competition": competition,
                            "season": fixture.get("season"),
                            "won": bool(won),
                        }
                    )
            else:
                summary["abstained"] += 1
                summary["decisions"].append((fixture["fixture_key"], "ABSTAINED", None))

            # Incumbent path: the highest-probability 1X2 pick.
            primary = fixture.get("primary")
            if primary:
                _add_metric(summary["primary"], primary[1], primary[2])
                comp = summary["primary_competition"].setdefault(competition, _blank_metrics())
                _add_metric(comp, primary[1], primary[2])

            # Every market independently: the model's top selection per market.
            for market, pick in picks.items():
                won_market = outcome.get((pick["market"], pick["selection"], pick["line"]))
                if won_market is None:
                    continue
                target = summary["by_market"].setdefault(market, _blank_metrics())
                _add_metric(target, pick["probability"], won_market)
                comp = summary["market_competition"].setdefault(market, {}).setdefault(
                    competition, _blank_metrics()
                )
                _add_metric(comp, pick["probability"], won_market)
                selection_key = f"{market}:{pick['selection']}" + (
                    f":{pick['line']:g}" if pick["line"] is not None else ""
                )
                selection_target = summary["by_selection"].setdefault(selection_key, _blank_metrics())
                _add_metric(selection_target, pick["probability"], won_market)

            staged.append((candidates, outcome, picks))

        # Only now may this timestamp's verified outcomes enter the evidence pool.
        for candidates, outcome, picks in staged:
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

    summary["evidence_pool_keys"] = len(pool)
    return summary


# --------------------------------------------------------------------------- #
# Uncertainty
# --------------------------------------------------------------------------- #

def block_bootstrap_interval(
    records: Sequence[Dict[str, Any]],
    key_fn: Callable[[Dict[str, Any]], Any],
    *,
    resamples: int = 2000,
    seed: int = 20261204,
) -> Optional[Dict[str, Any]]:
    """Percentile interval that resamples whole blocks, not single outcomes.

    Wilson's interval treats every selected outcome as an independent draw.
    Real fixtures are not: results cluster within a matchday (shared weather,
    refereeing trends, travel) and within a competition-season (a league's
    scoring level). This resamples whole blocks with replacement and recomputes
    accuracy, which widens the interval when correlation is strong.

    Blocks with no selected outcome are dropped, and a block is drawn only when
    it contributes at least one fixture; a block's outcomes are always kept
    together.
    """
    blocks: Dict[Any, Dict[str, int]] = {}
    for record in records:
        key = key_fn(record)
        entry = blocks.setdefault(key, {"wins": 0, "samples": 0})
        entry["samples"] += 1
        entry["wins"] += 1 if record["won"] else 0
    keys = sorted(blocks, key=lambda key: str(key))
    if len(keys) < 2:
        return None
    rng = random.Random(seed)
    accuracies: List[float] = []
    for _ in range(resamples):
        wins = 0
        samples = 0
        for _ in range(len(keys)):
            key = keys[rng.randrange(len(keys))]
            wins += blocks[key]["wins"]
            samples += blocks[key]["samples"]
        if samples:
            accuracies.append(wins / samples)
    if not accuracies:
        return None
    accuracies.sort()
    low_index = max(0, min(len(accuracies) - 1, int(round(0.025 * (len(accuracies) - 1)))))
    high_index = max(0, min(len(accuracies) - 1, int(round(0.975 * (len(accuracies) - 1)))))
    return {
        "ci95": [accuracies[low_index], accuracies[high_index]],
        "blocks": len(keys),
        "resamples": resamples,
        "seed": seed,
        "point_estimate": sum(entry["wins"] for entry in blocks.values())
        / sum(entry["samples"] for entry in blocks.values()),
    }


def uncertainty_report(records: Sequence[Dict[str, Any]], wins: int, samples: int) -> Dict[str, Any]:
    """Wilson plus two block-bootstrap intervals, with their limitations."""
    wilson = mi.wilson_interval(wins, samples) if samples else [0.0, 1.0]
    date_block = block_bootstrap_interval(records, lambda record: record.get("date"))
    competition_block = block_bootstrap_interval(
        records, lambda record: (record.get("competition"), record.get("season"))
    )
    return {
        "point_estimate": (wins / samples) if samples else None,
        "wilson_ci95": list(wilson),
        "date_block_bootstrap": date_block,
        "competition_season_block_bootstrap": competition_block,
        "resampling_method": (
            "percentile bootstrap over whole blocks: each resample draws as many blocks as "
            "there are distinct blocks, with replacement, and keeps every selected outcome "
            "belonging to a drawn block together"
        ),
        "limitations": [
            "Wilson treats every selected outcome as independent, which overstates "
            "precision when fixture results are correlated.",
            "Date blocks assume correlation does not extend beyond a calendar date "
            "and ignore repeated meetings between the same teams.",
            "Competition-season blocks are few and unequal in size, so that interval is "
            "coarse and can be unstable when a single competition dominates the sample.",
            "Both bootstraps condition on the fitted model and the selection rule; they "
            "do not represent the additional uncertainty of refitting on new data.",
        ],
    }


# --------------------------------------------------------------------------- #
# Walk-forward evaluation
# --------------------------------------------------------------------------- #

def regulation_score_index(
    sport: str,
    cutoff: str,
    settled: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Recover the 90-minute score for fixtures that went to extra time.

    ``historical_fixtures.status_short`` tells us which fixtures were not decided
    in 90 minutes; ``raw_json`` carries the provider score breakdown. API-Football
    (and the openfootball sources) store the regulation score in
    ``score.fulltime``, so the production rule is applied exactly. A fixture
    with no recoverable regulation score stays ``None`` and is excluded from the
    result markets rather than settled on its 120-minute score.
    """
    status_by_key: Dict[Tuple[str, str], str] = {}
    for row in settled:
        key = (str(row.get("source") or ""), str(row.get("fixture_id")))
        status_by_key[key] = str(row.get("status_short") or "").strip().upper()

    extra_time = sorted(key for key, status in status_by_key.items() if status in EXTRA_TIME_STATUSES)
    if not extra_time:
        return {
            "extra_time_fixtures": 0,
            "recovered": 0,
            "unrecoverable": 0,
            "by_source": {},
            "regulation_goals": {},
            "method": "no extra-time or penalty fixtures in the dataset",
        }

    raw_rows = vr.load_raw_rows(sport, cutoff)
    recovered: Dict[Tuple[str, str], Optional[Tuple[int, int]]] = {}
    by_source: Dict[str, Dict[str, int]] = {}
    for key in extra_time:
        fixture = raw_rows.get(key)
        goals = None
        if isinstance(fixture, dict):
            goals = historical_match_policy.get_regulation_goals(fixture)
        recovered[key] = goals
        source = key[0] or "unknown"
        bucket = by_source.setdefault(source, {"extra_time_fixtures": 0, "recovered": 0, "unrecoverable": 0})
        bucket["extra_time_fixtures"] += 1
        if goals is None:
            bucket["unrecoverable"] += 1
        else:
            bucket["recovered"] += 1

    return {
        "extra_time_fixtures": len(extra_time),
        "recovered": sum(1 for goals in recovered.values() if goals is not None),
        "unrecoverable": sum(1 for goals in recovered.values() if goals is None),
        "by_source": dict(sorted(by_source.items())),
        "regulation_goals": recovered,
        "method": (
            "status_short marks AET/PEN fixtures; the 90-minute score is read from "
            "historical_fixtures.raw_json via historical_match_policy.get_regulation_goals "
            "(score.fulltime), never inferred from the 120-minute score"
        ),
    }


def walk_forward_markets(
    sport: str = "football",
    *,
    cutoff: str,
    folds: int = 5,
    eval_fraction: float = 0.40,
    settings: Optional[Dict[str, Any]] = None,
    min_samples: Optional[int] = None,
    probability_floor: Optional[float] = None,
    include_decision_records: bool = False,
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
    raw_rows = vr.load_raw_rows(sport, cutoff)
    try:
        dataset = mt.build_dataset(sport, settled, cutoff, raw_rows=raw_rows)
    except TypeError as exc:
        # Existing callers inject a three-argument dataset builder in tests.
        if "raw_rows" not in str(exc):
            raise
        dataset = mt.build_dataset(sport, settled, cutoff)
    all_rows = dataset["rows"]
    rows, _excluded_identity = mt.model_eligible_rows(all_rows, sport)
    fingerprints = mt.dataset_fingerprints(dataset)
    model_version = (
        "candidate-football-strengths:"
        f"regulation={str(fingerprints.get('regulation') or '')[:12]}:"
        f"full={str(fingerprints.get('full') or '')[:12]}"
    )
    regulation = regulation_score_index(sport, cutoff, settled)

    base: Dict[str, Any] = {
        "sport": sport,
        "cutoff": cutoff,
        "rows_read": len(raw),
        "settled_rows": len(settled),
        "dataset_rows": len(all_rows),
        "identity_eligible_rows": len(rows),
        "dataset_fingerprint": dataset["fingerprint"],
        "dataset_fingerprints": fingerprints,
        "rejected": dataset["rejected"],
        "date_range": [rows[0]["kickoff"], rows[-1]["kickoff"]] if rows else None,
        "min_samples": threshold,
        "probability_floor": floor,
        "folds_requested": folds,
        "eval_fraction": eval_fraction,
        "blocked_markets": FOOTBALL_BLOCKED_MARKETS,
        "model_version": model_version,
        "identity_policy_version": dataset.get("identity_policy_version"),
        "model_eligibility_policy_version": dataset.get(
            "model_eligibility_policy_version"
        ),
        "target_policy_version": dataset.get("target_policy_version"),
        "training_targets": {
            "match_result": "regulation (90 minutes)",
            "double_chance": "regulation (90 minutes)",
            "over_under": "full match (120 minutes, penalties excluded)",
            "btts": "full match (120 minutes, penalties excluded)",
            "team_goals": "full match (120 minutes, penalties excluded)",
        },
        "eligibility": dataset.get("eligibility"),
        "quarantined_identity_records": dataset["rejected"].get("quarantined_identity", 0),
        "unresolved_identity_records": dataset["rejected"].get("unresolved_identity", 0),
        "missing_targets": (
            dataset["rejected"].get("incomplete_target", 0)
            + dataset["rejected"].get("contradictory_target", 0)
        ),
        "settlement_rules": {
            "match_result": "regulation (90 minutes)",
            "double_chance": "regulation (90 minutes)",
            "over_under": "full match (120 minutes, penalties excluded)",
            "btts": "full match (120 minutes, penalties excluded)",
            "team_goals": "full match (120 minutes, penalties excluded)",
        },
    }
    min_train = int(settings["min_train_samples"])
    if len(rows) < min_train:
        return {**base, "status": "INSUFFICIENT_DATA", "reason": "dataset below minimum train size"}

    status_by_key: Dict[Tuple[str, str], str] = {}
    for row in settled:
        status_by_key[(str(row.get("source") or ""), str(row.get("fixture_id")))] = str(
            row.get("status_short") or ""
        ).strip().upper()
    reg_by_key = regulation["regulation_goals"]

    eval_rows = int(len(rows) * max(0.0, min(1.0, eval_fraction)))
    start = len(rows) - eval_rows
    block = max(1, eval_rows // max(1, folds))

    totals: Dict[str, Any] = {
        "evaluated": 0,
        "selected": 0,
        "correct": 0,
        "abstained": 0,
        "unsettleable_selection": 0,
        "by_market": {},
        "by_selection": {},
        "market_competition": {},
        "primary": _blank_metrics(),
        "primary_competition": {},
        "selector": _blank_metrics(),
        "selector_competition": {},
        "selector_by_market": {},
        "rejected": {},
        "records": [],
        "groups": 0,
        "same_kickoff_groups": 0,
        "same_kickoff_fixtures": 0,
    }

    skipped_unseen = 0
    skipped_unsettleable = 0
    dropped_candidates = 0
    excluded_result_markets = 0
    fold_reports: List[Dict[str, Any]] = []
    decision_records: List[Dict[str, Any]] = []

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
        # 1X2 / double chance are fitted on the regulation score. Goal markets
        # are fitted on the full-match score. One parameter set never serves
        # both, because the two targets differ for an AET/PEN fixture.
        try:
            regulation_params = mt.fit_football_model(
                train_rows, settings, target="regulation"
            )
        except mt.TrainingError:
            regulation_params = None
        try:
            full_params = mt.fit_football_model(train_rows, settings, target="full")
        except mt.TrainingError:
            full_params = None
        if regulation_params is None and full_params is None:
            fold_reports.append(
                {
                    "fold": index + 1,
                    "status": "INSUFFICIENT_DATA",
                    "train_samples": len(train_rows),
                    "test_samples": len(test_rows),
                }
            )
            continue
        fold_id = index + 1

        fixtures: List[Dict[str, Any]] = []
        for row in test_rows:
            prediction = (
                mt.predict_football(regulation_params, row["home"], row["away"])
                if regulation_params is not None
                else None
            )
            full_goals = (
                mt.predict_football_full(full_params, row["home"], row["away"])
                if full_params is not None
                else None
            )
            if prediction is None and full_goals is None:
                skipped_unseen += 1
                if include_decision_records:
                    decision_records.append(
                        {
                            "logical_fixture_key": row["fixture_key"],
                            "sport": "football",
                            "competition": str(row.get("league_id")),
                            "season": row.get("season"),
                            "kickoff_at": row["kickoff"],
                            "decision_timestamp": row["kickoff"],
                            "fold_id": fold_id,
                            "training_cutoff": boundary,
                            "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
                            "model_version": model_version,
                            "feature_version": getattr(mt.config, "FEATURE_VERSION", None),
                            "market": "fixture",
                            "selection": None,
                            "line": None,
                            "actual_outcome": None,
                            "settlement_status": "EXCLUDED",
                            "exclusion_reason": "UNSEEN_TEAM",
                        }
                    )
                continue
            market_payload: Dict[str, Any] = {}
            if prediction is not None:
                market_payload.update(
                    poisson_model.market_probabilities(
                        prediction["expected_home_goals"],
                        prediction["expected_away_goals"],
                    )
                )
            if full_goals is not None:
                full_payload = poisson_model.market_probabilities(
                    full_goals["expected_home_goals"],
                    full_goals["expected_away_goals"],
                )
                for market in ("over_under", "btts", "team_goals", "scoreline"):
                    if market in full_payload:
                        market_payload[market] = full_payload[market]
            all_candidates = mi.extract_candidates("football", market_payload)
            if not all_candidates:
                skipped_unseen += 1
                if include_decision_records:
                    decision_records.append(
                        {
                            "logical_fixture_key": row["fixture_key"],
                            "sport": "football",
                            "competition": str(row.get("league_id")),
                            "season": row.get("season"),
                            "kickoff_at": row["kickoff"],
                            "decision_timestamp": row["kickoff"],
                            "fold_id": fold_id,
                            "training_cutoff": boundary,
                            "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
                            "model_version": model_version,
                            "feature_version": getattr(mt.config, "FEATURE_VERSION", None),
                            "market": "fixture",
                            "selection": None,
                            "line": None,
                            "actual_outcome": None,
                            "settlement_status": "EXCLUDED",
                            "exclusion_reason": "NO_QUALIFYING_MARKET",
                        }
                    )
                continue

            parts = str(row["fixture_key"]).split("|")
            source = str(row.get("source") or (parts[1] if len(parts) > 1 else ""))
            fixture_id = row.get("provider_fixture_id") or parts[0]
            status = status_by_key.get((source, fixture_id), "")
            if status in EXTRA_TIME_STATUSES:
                regulation_goals = reg_by_key.get((source, fixture_id))
            else:
                regulation_goals = (row["home_score"], row["away_score"])
            if regulation_goals is None or prediction is None:
                excluded_result_markets += 1

            graded = graded_for_fixture(row["home_score"], row["away_score"], regulation_goals)
            outcome: Dict[Tuple[str, Any, Optional[float]], Optional[bool]] = {}
            candidates: List[Dict[str, Any]] = []
            for candidate in all_candidates:
                key = (candidate["market"], candidate["selection"], candidate["line"])
                won = settle(candidate["market"], candidate["selection"], candidate["line"], graded)
                if won is None:
                    dropped_candidates += 1
                    continue
                outcome[key] = won
                candidates.append(candidate)
            if include_decision_records:
                for market, pick in _market_pick(candidates).items():
                    pick_key = (pick["market"], pick["selection"], pick["line"])
                    won = outcome.get(pick_key)
                    decision_records.append(
                        {
                            "logical_fixture_key": row["fixture_key"],
                            "sport": "football",
                            "competition": str(row.get("league_id")),
                            "season": row.get("season"),
                            "kickoff_at": row["kickoff"],
                            "decision_timestamp": row["kickoff"],
                            "fold_id": fold_id,
                            "training_cutoff": boundary,
                            "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
                            "model_version": model_version,
                            "feature_version": getattr(mt.config, "FEATURE_VERSION", None),
                            "market": market,
                            "selection": pick["selection"],
                            "line": pick.get("line"),
                            "probabilities": {pick["selection"]: pick["probability"]},
                            "actual_outcome": {"won": won},
                            "settlement_status": "SETTLED" if won is not None else "EXCLUDED",
                            "exclusion_reason": None if won is not None else "MISSING_SETTLEMENT_TARGET",
                            "source_provenance": row.get("source_provenance"),
                            "target_policy_version": dataset.get("target_policy_version"),
                        }
                    )
            if not candidates:
                skipped_unsettleable += 1
                if include_decision_records:
                    decision_records.append(
                        {
                            "logical_fixture_key": row["fixture_key"],
                            "sport": "football",
                            "competition": str(row.get("league_id")),
                            "season": row.get("season"),
                            "kickoff_at": row["kickoff"],
                            "decision_timestamp": row["kickoff"],
                            "fold_id": fold_id,
                            "training_cutoff": boundary,
                            "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
                            "model_version": model_version,
                            "feature_version": getattr(mt.config, "FEATURE_VERSION", None),
                            "market": "fixture",
                            "selection": None,
                            "line": None,
                            "actual_outcome": None,
                            "settlement_status": "EXCLUDED",
                            "exclusion_reason": "NO_SETTLEABLE_MARKET",
                        }
                    )
                continue

            primary = None
            match_result = market_payload.get("match_result") or {}
            if match_result:
                top = max(match_result, key=match_result.get)
                won_primary = outcome.get(("match_result", top, None))
                if won_primary is not None:
                    primary = (top, match_result[top], won_primary)

            fixtures.append(
                {
                    "kickoff": row["kickoff"],
                    "fixture_key": row["fixture_key"],
                    "competition": str(row.get("league_id")),
                    "season": row.get("season"),
                    "candidates": candidates,
                    "outcome": outcome,
                    "primary": primary,
                }
            )

        summary = evaluate_sequence(fixtures, min_samples=threshold, probability_floor=floor)

        if include_decision_records:
            by_fixture = {fixture["fixture_key"]: fixture for fixture in fixtures}
            for fixture_key, status, selection in summary["decisions"]:
                fixture = by_fixture.get(fixture_key) or {}
                won = (
                    fixture.get("outcome", {}).get(selection)
                    if status == "SELECTED" and selection
                    else None
                )
                decision_records.append(
                    {
                        "logical_fixture_key": fixture.get("fixture_key"),
                        "sport": "football",
                        "competition": fixture.get("competition"),
                        "season": fixture.get("season"),
                        "kickoff_at": fixture.get("kickoff"),
                        "decision_timestamp": fixture.get("kickoff"),
                        "fold_id": fold_id,
                        "training_cutoff": boundary,
                            "settlement_policy_version": historical_simulation_ledger.SETTLEMENT_POLICY_VERSION,
                        "model_version": model_version,
                        "feature_version": getattr(mt.config, "FEATURE_VERSION", None),
                        "market": "selector",
                        "selection": "|".join(str(part) for part in selection) if selection else None,
                        "line": None,
                        "probabilities": None,
                        "actual_outcome": {"won": won} if won is not None else None,
                        "settlement_status": (
                            "SETTLED"
                            if status == "SELECTED" and won is not None
                            else "ABSTAINED"
                            if status == "ABSTAINED"
                            else "UNSETTLED"
                        ),
                        "abstention_reason": None if status == "SELECTED" else "INSUFFICIENT_EVIDENCE",
                    }
                )

        for key in ("evaluated", "selected", "correct", "abstained", "unsettleable_selection", "groups", "same_kickoff_groups", "same_kickoff_fixtures"):
            totals[key] += summary[key]
        for reason, count in summary["rejected"].items():
            totals["rejected"][reason] = totals["rejected"].get(reason, 0) + count
        for market, metric in summary["by_market"].items():
            _merge_metric(totals["by_market"].setdefault(market, _blank_metrics()), metric)
        for selection, metric in summary["by_selection"].items():
            _merge_metric(totals["by_selection"].setdefault(selection, _blank_metrics()), metric)
        for market, blocks in summary["market_competition"].items():
            _merge_competition(totals["market_competition"].setdefault(market, {}), blocks)
        _merge_metric(totals["primary"], summary["primary"])
        _merge_competition(totals["primary_competition"], summary["primary_competition"])
        _merge_metric(totals["selector"], summary["selector"])
        _merge_selection_counts(totals["selector_competition"], summary["selector_competition"])
        _merge_selection_counts(totals["selector_by_market"], summary["selector_by_market"])
        totals["records"].extend(summary["records"])

        fold_reports.append(
            {
                "fold": index + 1,
                "train_samples": len(train_rows),
                "test_samples": len(test_rows),
                "train_window": [train_rows[0]["kickoff"], train_rows[-1]["kickoff"]],
                "test_window": [test_rows[0]["kickoff"], test_rows[-1]["kickoff"]],
                "evaluated": summary["evaluated"],
                "selected": summary["selected"],
                "correct": summary["correct"],
                "accuracy": (summary["correct"] / summary["selected"]) if summary["selected"] else None,
                "abstained": summary["abstained"],
                "groups": summary["groups"],
                "same_kickoff_groups": summary["same_kickoff_groups"],
                "evidence_pool_keys": summary["evidence_pool_keys"],
                "date_block_ci95": (
                    (block_bootstrap_interval(summary["records"], lambda record: record.get("date")) or {}).get("ci95")
                ),
            }
        )

    evaluated = totals["evaluated"]
    selected = totals["selected"]
    correct = totals["correct"]
    selector_low, selector_high = (
        mi.wilson_interval(correct, selected) if selected else (0.0, 1.0)
    )
    primary_finished = _finish(totals["primary"])
    result = {
        **base,
        "status": "EVALUATED" if evaluated else "INSUFFICIENT_DATA",
        "evaluated_fixtures": evaluated,
        "skipped_unseen_team": skipped_unseen,
        "skipped_unsettleable_fixture": skipped_unsettleable,
        "candidates_excluded_missing_settlement": dropped_candidates,
        "fixtures_excluded_from_result_markets": excluded_result_markets,
        "regulation_scores": {
            key: value
            for key, value in regulation.items()
            if key != "regulation_goals"
        },
        "same_kickoff_groups_processed": totals["same_kickoff_groups"],
        "same_kickoff_fixtures": totals["same_kickoff_fixtures"],
        "kickoff_groups_processed": totals["groups"],
        "folds": fold_reports,
        "by_market": {market: {**_finish(metric)} for market, metric in sorted(totals["by_market"].items())},
        "by_market_by_competition": {
            market: {league: _finish(metric) for league, metric in sorted(blocks.items())}
            for market, blocks in sorted(totals["market_competition"].items())
        },
        "by_selection": {
            selection: _finish(metric) for selection, metric in sorted(totals["by_selection"].items())
        },
        "primary_1x2": primary_finished,
        "primary_1x2_by_competition": {
            league: _finish(metric) for league, metric in sorted(totals["primary_competition"].items())
        },
        "selector": {
            "strategy": mi.SELECTOR_VERSION,
            "selected": selected,
            "correct": correct,
            "accuracy": (correct / selected) if selected else None,
            "accuracy_ci95": [selector_low, selector_high],
            "coverage": (selected / evaluated) if evaluated else 0.0,
            "abstention_rate": (totals["abstained"] / evaluated) if evaluated else 1.0,
            "abstained": totals["abstained"],
            "unsettleable_selection": totals["unsettleable_selection"],
            "log_loss": (totals["selector"]["log_loss"] / selected) if selected else None,
            "brier": (totals["selector"]["brier"] / selected) if selected else None,
            "expected_calibration_error": _calibration(totals["selector"]["buckets"])[1],
            "calibration": _calibration(totals["selector"]["buckets"])[0],
            "by_market": {
                market: {
                    **values,
                    "accuracy": (values["correct"] / values["selected"]) if values["selected"] else None,
                }
                for market, values in sorted(totals["selector_by_market"].items())
            },
            "by_competition": {
                league: {
                    **values,
                    "accuracy": (values["correct"] / values["selected"]) if values["selected"] else None,
                }
                for league, values in sorted(totals["selector_competition"].items())
            },
            "rejection_totals": dict(sorted(totals["rejected"].items())),
        },
        "uncertainty": uncertainty_report(totals["records"], correct, selected),
        "comparison_identical_fixtures": {
            "fixtures": evaluated,
            "selector_accuracy": (correct / selected) if selected else None,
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
    if include_decision_records:
        result["decision_records"] = decision_records
    return result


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


__all__ = [
    "walk_forward_markets",
    "evaluate_sequence",
    "block_bootstrap_interval",
    "regulation_score_index",
    "graded_for_fixture",
    "settle",
    "evidence_from_block",
    "select",
    "main",
]
