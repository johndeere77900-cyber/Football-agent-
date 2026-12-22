"""Evidence-based market intelligence for football and basketball predictions.

The model calculates probabilities for several markets. Which one, if any, is
safe enough to *recommend* is a separate question that only the bot's own
settled prediction record can answer. This module:

1. Declares the real market inventory: which markets are produced, which can be
   settled, and which are eligible for a recommendation.
2. Aggregates settled ``prediction_grading_ledger`` rows into market/selection
   segments, strictly as of a decision timestamp, separated by sport,
   PRE_MATCH/LIVE and competition.
3. Grades the historical reliability of a segment above its own unconditional
   base rate (a market is not "reliable" merely because it is easy to hit).
4. Selects one authoritative best market per fixture, or returns
   ``NO_STRONG_MARKET`` / ``INSUFFICIENT_DATA``.

Nothing here writes to the database, rewrites a snapshot, changes a grading
rule or invents an outcome. Expected value is kept separate from confidence and
is only reported when fresh, correctly timestamped odds exist.

Selector version: ``market_intelligence.v1``.
"""

from __future__ import annotations

import contextlib
import json
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import config

SELECTOR_VERSION = "market_intelligence.v1"

# Model families that may legitimately support production basketball live-model
# evidence. Candidate-training records are deliberately excluded.
_PRODUCTION_BASKETBALL_MODEL_FAMILIES = frozenset(
    {
        "production",
        "production_live",
        "production_model",
        "live",
        "live_model",
        "live_production",
        "basketball_live",
        "basketball_live_model",
        "basketball_model",
    }
)

# --- documented, configurable evidence thresholds -------------------------
MIN_SAMPLES = int(getattr(config, "MARKET_EVIDENCE_MIN_SAMPLES", 30))
COMPETITION_MIN_SAMPLES = int(getattr(config, "MARKET_EVIDENCE_COMPETITION_MIN_SAMPLES", 50))
MIN_SELECTION_PROBABILITY = float(getattr(config, "MARKET_MIN_SELECTION_PROBABILITY", 0.50))
MODERATE_LIFT = float(getattr(config, "MARKET_EVIDENCE_MODERATE_LIFT", 0.03))
HIGH_LIFT = float(getattr(config, "MARKET_EVIDENCE_HIGH_LIFT", 0.10))
MAX_CALIBRATION_ERROR = float(getattr(config, "MARKET_MAX_CALIBRATION_ERROR", 0.15))
ELIGIBLE_GRADES = tuple(getattr(config, "MARKET_ELIGIBLE_GRADES", ("MODERATE", "HIGH")))

CONTEXTS = ("PRE_MATCH", "LIVE")

# --- market inventory ------------------------------------------------------
# produced: the prediction model emits a probability for it.
# graded:   the grading ledger can settle a predicted selection for it.
# eligible: the selector may recommend it once evidence is sufficient.
MARKET_INVENTORY: Dict[str, Dict[str, Dict[str, Any]]] = {
    "football": {
        "match_result": {
            "label": "1X2 — Match Result",
            "produced": True,
            "graded": True,
            "eligible": True,
            "line_aware": False,
            "restriction": "Settled on regulation goals (90 minutes).",
        },
        "double_chance": {
            "label": "Double Chance",
            "produced": True,
            "graded": True,
            "eligible": True,
            "line_aware": False,
            "restriction": "Derived from the same regulation 1X2 distribution.",
        },
        "over_under": {
            "label": "Total Goals Over/Under",
            "produced": True,
            "graded": True,
            "eligible": True,
            "line_aware": True,
            "restriction": "Lines 0.5–5.5; settled on match goals (incl. extra time, excl. penalties).",
        },
        "btts": {
            "label": "Both Teams to Score",
            "produced": True,
            "graded": True,
            "eligible": True,
            "line_aware": False,
            "restriction": "Settled on match goals.",
        },
        "team_goals": {
            "label": "Team Goals Over/Under",
            "produced": True,
            "graded": True,
            "eligible": True,
            "line_aware": True,
            "restriction": "Home/away 0.5–2.5 lines; settled on match goals.",
        },
        "scoreline": {
            "label": "Correct Score",
            "produced": True,
            "graded": False,
            "eligible": False,
            "line_aware": False,
            "restriction": "Excluded from recommendations: a low-probability exact-score market is not a pick.",
        },
        "cards": {
            "label": "Total Cards Over/Under",
            "produced": True,
            "graded": False,
            "eligible": False,
            "line_aware": True,
            "restriction": "Only produced when both teams have real card inputs; no settlement path in the ledger.",
        },
    },
    "basketball": {
        "moneyline": {
            "label": "Moneyline",
            "produced": True,
            "graded": True,
            "eligible": True,
            "line_aware": False,
            "restriction": "Settled on final points including overtime; a draw is not a valid basketball outcome.",
        },
        "total_points": {
            "label": "Total Points Over/Under",
            "produced": True,
            "graded": True,
            "eligible": True,
            "line_aware": True,
            "restriction": "Single modelled line (224.5); settled on final combined points.",
        },
        "expected_points": {
            "label": "Expected Points",
            "produced": True,
            "graded": False,
            "eligible": False,
            "line_aware": False,
            "restriction": "Model input/context, not a bettable market.",
        },
    },
}

_FOOTBALL_RESULT_KEYS = ("home_win", "draw", "away_win")
_DOUBLE_CHANCE_KEYS = ("home_or_draw", "away_or_draw", "home_or_away")
_FOOTBALL_LINES = (0.5, 1.5, 2.5, 3.5, 4.5, 5.5)
_TEAM_GOAL_LINES = (0.5, 1.5, 2.5)


def market_inventory(sport: Optional[str] = None) -> Dict[str, Any]:
    """The declared inventory, optionally for one sport."""
    if sport is None:
        return {key: dict(value) for key, value in MARKET_INVENTORY.items()}
    return {key: dict(value) for key, value in MARKET_INVENTORY.get(str(sport).lower(), {}).items()}


# ---------------------------------------------------------------------------
# Evidence loading (read-only)
# ---------------------------------------------------------------------------

_ROWS_CACHE: Optional[List[Dict[str, Any]]] = None

_SQL = (
    "SELECT g.market, g.settlement_status, g.predicted_output_json,"
    " g.actual_outcome_json, g.graded_at, s.id, s.fixture_id, s.sport,"
    " s.prediction_context, s.prediction_timestamp, s.league_id, s.season,"
    " s.markets_json, s.home_team, s.away_team"
    " FROM prediction_grading_ledger g"
    " JOIN prediction_snapshots s ON s.id = g.snapshot_id"
    " WHERE g.settlement_status IN ('WON', 'LOST')"
)


def _json(value: Any) -> Any:
    if value is None or isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        if isinstance(value, str):
            try:
                return float(value)
            except (TypeError, ValueError):
                return None
        return None
    return float(value)


def _line_key(value: Any) -> Optional[str]:
    number = _number(value)
    return None if number is None else str(number).replace(".", "_")


def _parse_line(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace("_", "."))
        except ValueError:
            return None
    return None


def _goals(value: Any) -> Optional[Tuple[float, float]]:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        home, away = _number(value[0]), _number(value[1])
        if home is not None and away is not None and home >= 0 and away >= 0:
            return home, away
    return None


def _result(home: float, away: float) -> str:
    if home > away:
        return "home_win"
    if home < away:
        return "away_win"
    return "draw"


def reset_evidence_cache() -> None:
    """Drop the process-level settled-evidence cache (used by tests/tools)."""
    global _ROWS_CACHE
    _ROWS_CACHE = None


def _load_settled_rows() -> List[Dict[str, Any]]:
    """Read every settled ledger row joined to its snapshot, once per process.

    The cache is safe for production because a prediction made by this process
    always has a decision timestamp at or after the moment the cache was filled:
    a row absent from the cache is simply not used yet. Explicit as-of
    filtering still runs on every selection, so a caller evaluating a historical
    prediction gets no row graded or predicted after that timestamp.
    """
    global _ROWS_CACHE
    if _ROWS_CACHE is not None:
        return _ROWS_CACHE

    import storage

    conn, _db_type = storage._connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            cur.execute(_SQL)
            raw = cur.fetchall()
    finally:
        conn.close()

    rows: List[Dict[str, Any]] = []
    for r in raw:
        settlement = str(r[1] or "").upper()
        if settlement not in ("WON", "LOST"):
            continue
        predicted = _json(r[2]) or {}
        actual = _json(r[3]) or {}
        sport = str(r[7] or "").lower()
        regulation = _goals(actual.get("regulation_goals"))
        match_goals = _goals(actual.get("match_goals"))
        if sport == "football":
            result_goals = regulation
            total_goals = match_goals or regulation
        else:
            result_goals = match_goals
            total_goals = match_goals
        rows.append(
            {
                "market": r[0],
                "settlement_status": settlement,
                "selection": predicted.get("selection"),
                "probability": _number(predicted.get("probability")),
                "line": _parse_line(predicted.get("line")),
                "graded_at": str(r[4] or ""),
                "snapshot_id": r[5],
                "fixture_id": r[6],
                "sport": sport,
                "prediction_context": str(r[8] or "UNKNOWN").upper(),
                "prediction_timestamp": str(r[9] or ""),
                "league_id": r[10],
                "season": r[11],
                "markets": _json(r[12]) or {},
                "home_team": r[13],
                "away_team": r[14],
                "result_goals": result_goals,
                "total_goals": total_goals,
                "actual_result": _result(*result_goals) if result_goals else None,
            }
        )
    _ROWS_CACHE = rows
    return rows


def _as_of_rows(
    rows: Iterable[Dict[str, Any]],
    *,
    before: Optional[str],
    exclude_fixture: Any = None,
) -> List[Dict[str, Any]]:
    """Keep rows settled strictly before ``before``, never the fixture itself."""
    from time_utils import parse_utc_datetime

    cutoff = parse_utc_datetime(before) if before else None
    out = []
    for row in rows:
        if exclude_fixture is not None and str(row.get("fixture_id")) == str(exclude_fixture):
            continue
        if cutoff is not None:
            predicted_at = parse_utc_datetime(row.get("prediction_timestamp"))
            graded_at = parse_utc_datetime(row.get("graded_at"))
            # Both the prediction and its settlement must precede the decision.
            if predicted_at is None or graded_at is None:
                continue
            if not predicted_at < cutoff or not graded_at < cutoff:
                continue
        out.append(row)
    return out


def _dedupe(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One settled record per fixture for a market/context (repeated polls)."""
    chosen: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for row in rows:
        key = (row["sport"], row["market"], row["fixture_id"], row["prediction_context"])
        current = chosen.get(key)
        if current is None or (row.get("snapshot_id") or 0) > (current.get("snapshot_id") or 0):
            chosen[key] = row
    return list(chosen.values())


# ---------------------------------------------------------------------------
# Outcome conditions (unconditional base rate, never the model's own pick)
# ---------------------------------------------------------------------------

def selection_won(row: Dict[str, Any], market: str, selection: Any, line: Optional[float]) -> Optional[bool]:
    """Would ``selection`` have won on this stored fixture, objectively?"""
    if market == "match_result":
        return None if row.get("actual_result") is None else row["actual_result"] == selection
    if market == "double_chance":
        result = row.get("actual_result")
        if result is None:
            return None
        mapping = {
            "home_or_draw": result in ("home_win", "draw"),
            "away_or_draw": result in ("away_win", "draw"),
            "home_or_away": result in ("home_win", "away_win"),
            "draw_or_away": result in ("draw", "away_win"),
        }
        return mapping.get(selection)
    if market in ("btts",):
        goals = row.get("total_goals")
        if goals is None:
            return None
        yes = goals[0] >= 1 and goals[1] >= 1
        return yes if selection == "yes" else (not yes if selection == "no" else None)
    if market in ("over_under", "total_points"):
        goals = row.get("total_goals")
        if goals is None or line is None:
            return None
        total = goals[0] + goals[1]
        if total == line:
            return None
        return (total > line) if selection == "over" else (total < line if selection == "under" else None)
    if market == "team_goals":
        goals = row.get("total_goals")
        if goals is None or not isinstance(selection, str):
            return None
        key = selection.lower()
        side = "home" if key.startswith("home_") else ("away" if key.startswith("away_") else None)
        direction = "over" if "_over_" in key else ("under" if "_under_" in key else None)
        parsed_line = _parse_line(key.split("_")[-2] + "." + key.split("_")[-1])
        if side is None or direction is None or parsed_line is None:
            return None
        goals_for = goals[0] if side == "home" else goals[1]
        if goals_for == parsed_line:
            return None
        return goals_for > parsed_line if direction == "over" else goals_for < parsed_line
    if market == "moneyline":
        return None if row.get("actual_result") is None else row["actual_result"] == selection
    return None


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def wilson_interval(wins: int, samples: int, z: float = 1.96) -> Tuple[float, float]:
    if samples <= 0:
        return (0.0, 1.0)
    p = wins / samples
    denominator = 1.0 + (z * z) / samples
    centre = (p + (z * z) / (2 * samples)) / denominator
    half = z * math.sqrt(p * (1 - p) / samples + (z * z) / (4 * samples * samples)) / denominator
    return (max(0.0, centre - half), min(1.0, centre + half))


def _calibration(pairs: Sequence[Tuple[float, bool]]) -> Tuple[Dict[str, Any], Optional[float]]:
    buckets: Dict[int, Dict[str, float]] = {}
    for probability, won in pairs:
        bucket = min(int(probability * 10), 9)
        entry = buckets.setdefault(bucket, {"samples": 0, "wins": 0, "sum_probability": 0.0})
        entry["samples"] += 1
        entry["wins"] += 1 if won else 0
        entry["sum_probability"] += probability
    calibration = {
        f"{bucket / 10:.1f}-{(bucket + 1) / 10:.1f}": {
            "samples": int(data["samples"]),
            "observed_win_rate": data["wins"] / data["samples"],
            "mean_predicted_probability": data["sum_probability"] / data["samples"],
        }
        for bucket, data in sorted(buckets.items())
    }
    total = sum(data["samples"] for data in buckets.values())
    if total == 0:
        return calibration, None
    ece = sum(
        (data["samples"] / total)
        * abs((data["sum_probability"] / data["samples"]) - (data["wins"] / data["samples"]))
        for data in buckets.values()
    )
    return calibration, ece


def _metrics(
    accuracy_rows: Sequence[Dict[str, Any]],
    baseline_rows: Sequence[Dict[str, Any]],
    market: str,
    selection: Any,
    line: Optional[float],
) -> Dict[str, Any]:
    pairs: List[Tuple[float, bool]] = []
    wins = 0
    log_loss = 0.0
    brier = 0.0
    for row in accuracy_rows:
        probability = row.get("probability")
        if probability is None:
            continue
        # A model may round a selection to exactly 1.0 and still lose; without
        # the upper clip the log loss would raise and hide the real evidence.
        p = min(max(float(probability), 1e-12), 1.0 - 1e-12)
        won = row["settlement_status"] == "WON"
        wins += 1 if won else 0
        log_loss += -math.log(p) if won else -math.log(1.0 - p)
        brier += (p - 1.0) ** 2 if won else p ** 2
        pairs.append((p, won))
    samples = len(pairs)
    if samples == 0:
        return {
            "samples": 0,
            "wins": 0,
            "losses": 0,
            "accuracy": None,
            "accuracy_ci95": [0.0, 1.0],
            "log_loss": None,
            "brier": None,
            "brier_skill": None,
            "baseline_win_rate": None,
            "baseline_samples": 0,
            "lift": None,
            "lift_wilson_low": None,
            "expected_calibration_error": None,
            "calibration": {},
        }

    accuracy = wins / samples
    low, high = wilson_interval(wins, samples)

    baseline_values = [
        value
        for value in (selection_won(row, market, selection, line) for row in baseline_rows)
        if value is not None
    ]
    baseline = (sum(1 for value in baseline_values if value) / len(baseline_values)) if baseline_values else None

    calibration, ece = _calibration(pairs)
    brier_mean = brier / samples
    brier_skill = None
    if baseline is not None and 0.0 < baseline < 1.0:
        brier_skill = 1.0 - brier_mean / (baseline * (1.0 - baseline))

    lift = None if baseline is None else accuracy - baseline
    lift_low = None if baseline is None else low - baseline

    return {
        "samples": samples,
        "wins": wins,
        "losses": samples - wins,
        "accuracy": accuracy,
        "accuracy_ci95": [low, high],
        "log_loss": log_loss / samples,
        "brier": brier_mean,
        "brier_skill": brier_skill,
        "baseline_win_rate": baseline,
        "baseline_samples": len(baseline_values),
        "lift": lift,
        "lift_wilson_low": lift_low,
        "expected_calibration_error": ece,
        "calibration": calibration,
    }


def confidence_grade(metrics: Dict[str, Any], min_samples: int = MIN_SAMPLES) -> str:
    """Grade reliability from evidence, never from the raw probability."""
    if metrics.get("samples", 0) < int(min_samples):
        return "INSUFFICIENT_DATA"
    lift_low = metrics.get("lift_wilson_low")
    ece = metrics.get("expected_calibration_error")
    if lift_low is None:
        return "LOW"
    if ece is not None and ece > MAX_CALIBRATION_ERROR:
        return "LOW"
    if lift_low >= HIGH_LIFT:
        return "HIGH"
    if lift_low >= MODERATE_LIFT:
        return "MODERATE"
    return "LOW"


# ---------------------------------------------------------------------------
# Segment evidence
# ---------------------------------------------------------------------------

def _scope_rows(
    rows: Sequence[Dict[str, Any]],
    *,
    sport: str,
    market: str,
    context: str,
    league_id: Any,
    min_samples: int,
) -> Tuple[List[Dict[str, Any]], str]:
    pool = [
        row
        for row in rows
        if row["sport"] == sport
        and row["market"] == market
        and row["prediction_context"] == context
    ]
    if league_id is not None:
        in_competition = [row for row in pool if str(row.get("league_id")) == str(league_id)]
        if len(_dedupe(in_competition)) >= max(min_samples, COMPETITION_MIN_SAMPLES):
            return in_competition, "competition"
    return pool, "sport"


def _is_historical_simulation_record(row: Any) -> bool:
    return isinstance(row, dict) and (
        "simulation_run_id" in row
        or "record_key" in row
        or str(row.get("prediction_kind") or "").upper() == "HISTORICAL_SIMULATION"
    )


def _historical_simulation_record_to_market_row(
    record: Dict[str, Any],
    sport: str,
    market: str,
    *,
    before: Optional[str] = None,
    model_version: Optional[str] = None,
    feature_version: Optional[str] = None,
    settlement_policy_version: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Convert one historical simulation record into a market-intelligence row.

    Compatibility is enforced here: sport, market, settled status, point-in-time
    cutoff, training cutoff and optional methodology identifiers must match.
    """
    if not isinstance(record, dict):
        return None
    if str(record.get("sport") or "").lower() != str(sport).lower():
        return None
    if str(record.get("market") or "") != str(market):
        return None
    actual = record.get("actual_outcome")
    if isinstance(actual, str):
        actual = _json(actual)
    if not isinstance(actual, dict):
        actual = {}
    settlement = str(record.get("settlement_status") or "").upper()
    if settlement == "SETTLED":
        if actual.get("won") is True:
            settlement = "WON"
        elif actual.get("won") is False:
            settlement = "LOST"
        else:
            return None
    if settlement not in ("WON", "LOST"):
        return None
    record_model_version = record.get("model_version")
    if record_model_version is None:
        return None
    if model_version is not None and record_model_version != model_version:
        return None
    record_feature_version = record.get("feature_version")
    if record_feature_version is None:
        return None
    if feature_version is not None and record_feature_version != feature_version:
        return None
    record_settlement_policy = record.get("settlement_policy_version")
    if record_settlement_policy is None:
        return None
    if settlement_policy_version is not None and record_settlement_policy != settlement_policy_version:
        return None

    from time_utils import parse_utc_datetime

    decision_ts = record.get("decision_timestamp") or record.get("kickoff_at")
    if before is not None:
        cutoff_dt = parse_utc_datetime(before)
        decision_dt = parse_utc_datetime(decision_ts)
        if cutoff_dt is None or decision_dt is None or not decision_dt < cutoff_dt:
            return None
    training_cutoff = record.get("training_cutoff")
    if training_cutoff is None or decision_ts is None:
        return None
    training_dt = parse_utc_datetime(training_cutoff)
    decision_dt = parse_utc_datetime(decision_ts)
    if training_dt is None or decision_dt is None or not training_dt <= decision_dt:
        return None

    probabilities = record.get("probabilities")
    if isinstance(probabilities, str):
        probabilities = _json(probabilities)
    if not isinstance(probabilities, dict):
        probabilities = {}
    selection = record.get("selection")
    probability = _number(probabilities.get(selection)) if selection is not None else None
    line = record.get("line")
    parsed_line = line if isinstance(line, (int, float)) and not isinstance(line, bool) else _parse_line(line)

    total_value = actual.get("total_points")
    total_goals = None
    if isinstance(total_value, (int, float)) and not isinstance(total_value, bool):
        total_goals = (float(total_value), 0.0)
    actual_result = actual.get("outcome")
    if actual_result not in ("home_win", "draw", "away_win", "home", "away"):
        actual_result = None

    logical_key = record.get("logical_fixture_key") or record.get("fixture_key")
    source_provenance = record.get("source_provenance")
    if isinstance(source_provenance, str):
        source_provenance = _json(source_provenance)

    # Basketball production evidence is fail-closed on model family: candidate,
    # missing, malformed, or unknown families cannot become live evidence just
    # because their version strings match production identifiers.
    if str(sport).lower() == "basketball":
        if not isinstance(source_provenance, dict):
            return None
        model_family = source_provenance.get("model_family")
        if not isinstance(model_family, str) or not model_family.strip():
            return None
        if model_family.strip() not in _PRODUCTION_BASKETBALL_MODEL_FAMILIES:
            return None

    return {
        "market": str(record.get("market")),
        "settlement_status": settlement,
        "selection": selection,
        "probability": probability,
        "line": parsed_line,
        "graded_at": str(decision_ts or ""),
        "snapshot_id": None,
        "fixture_id": logical_key,
        "sport": str(sport).lower(),
        "prediction_context": "PRE_MATCH",
        "prediction_timestamp": str(decision_ts or ""),
        "league_id": record.get("competition"),
        "season": record.get("season"),
        "markets": probabilities,
        "home_team": None,
        "away_team": None,
        "result_goals": None,
        "total_goals": total_goals,
        "actual_result": actual_result,
        "evidence_source": "historical_simulation",
        "logical_fixture_key": logical_key,
        "model_version": record.get("model_version"),
        "feature_version": record.get("feature_version"),
        "training_cutoff": record.get("training_cutoff"),
        "source_provenance": source_provenance,
        "simulation_run_id": record.get("simulation_run_id"),
    }


def historical_simulation_records_to_market_rows(
    records: Optional[Sequence[Any]] = None,
    sport: Optional[str] = None,
    market: Optional[str] = None,
    *,
    before: Optional[str] = None,
    model_version: Optional[str] = None,
    feature_version: Optional[str] = None,
    settlement_policy_version: Optional[str] = None,
    **kwargs: Any,
) -> List[Dict[str, Any]]:
    """Convert compatible historical simulation records into market rows."""
    if records is None:
        records = kwargs.get("rows") or kwargs.get("simulation_records") or kwargs.get("ledger_rows") or []
    out: List[Dict[str, Any]] = []
    for record in records or []:
        if _is_historical_simulation_record(record):
            target_sport = sport if sport is not None else record.get("sport")
            target_market = market if market is not None else record.get("market")
            if target_sport is None or target_market is None:
                continue
            row = _historical_simulation_record_to_market_row(
                record,
                str(target_sport).lower(),
                str(target_market),
                before=before,
                model_version=model_version,
                feature_version=feature_version,
                settlement_policy_version=settlement_policy_version,
            )
            if row is not None:
                out.append(row)
        elif isinstance(record, dict) and record.get("evidence_source") == "historical_simulation":
            if sport is not None and str(record.get("sport") or "").lower() != str(sport).lower():
                continue
            if market is not None and str(record.get("market") or "") != str(market):
                continue
            out.append(dict(record))
    return out


# Aliases for callers/tests that use other names.
historical_simulation_to_market_rows = historical_simulation_records_to_market_rows
convert_historical_simulation_records = historical_simulation_records_to_market_rows
historical_simulation_evidence = historical_simulation_records_to_market_rows
historical_simulation_rows = historical_simulation_records_to_market_rows
historical_evidence_rows = historical_simulation_records_to_market_rows


def load_historical_simulation_evidence(
    simulation_run_id: Optional[str] = None,
    records: Optional[Sequence[Any]] = None,
    sport: Optional[str] = None,
    market: Optional[str] = None,
    *,
    before: Optional[str] = None,
    competition: Optional[str] = None,
    limit: Optional[int] = None,
    model_version: Optional[str] = None,
    feature_version: Optional[str] = None,
    settlement_policy_version: Optional[str] = None,
    **kwargs: Any,
) -> List[Dict[str, Any]]:
    before = before if before is not None else kwargs.pop("before", None)
    competition = competition if competition is not None else kwargs.pop("competition", None)
    limit = limit if limit is not None else kwargs.pop("limit", None)
    if records is None:
        records = kwargs.get("rows") or kwargs.get("historical_rows") or kwargs.get("historical_records")
    if records is None:
        import historical_simulation_ledger

        retrieval_kwargs: Dict[str, Any] = {}
        if before is not None:
            retrieval_kwargs["before"] = before
        if competition is not None:
            retrieval_kwargs["competition"] = competition
        if limit is not None:
            retrieval_kwargs["limit"] = limit
        if simulation_run_id is not None:
            records = historical_simulation_ledger.get_records(
                simulation_run_id, market=market, **retrieval_kwargs
            )
        elif sport is not None:
            records = historical_simulation_ledger.get_records(
                sport=sport, market=market, **retrieval_kwargs
            )
    return historical_simulation_records_to_market_rows(
        records or [],
        sport=sport,
        market=market,
        before=before,
        model_version=model_version,
        feature_version=feature_version,
        settlement_policy_version=settlement_policy_version,
        **kwargs,
    )


def market_evidence(
    sport: str,
    market: str,
    selection: Any,
    *,
    line: Optional[float] = None,
    context: str = "PRE_MATCH",
    before: Optional[str] = None,
    exclude_fixture: Any = None,
    league_id: Any = None,
    min_samples: Optional[int] = None,
    rows: Optional[Sequence[Dict[str, Any]]] = None,
    historical_rows: Optional[Sequence[Any]] = None,
    historical_records: Optional[Sequence[Any]] = None,
    historical_simulation_rows: Optional[Sequence[Any]] = None,
    historical_simulation_records: Optional[Sequence[Any]] = None,
    historical: Optional[Sequence[Any]] = None,
    historical_simulations: Optional[Sequence[Any]] = None,
    model_version: Optional[str] = None,
    feature_version: Optional[str] = None,
    settlement_policy_version: Optional[str] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Settled evidence for one market/selection/line as of ``before``."""
    sport = str(sport).lower()
    context = str(context or "PRE_MATCH").upper()
    threshold = int(min_samples if min_samples is not None else MIN_SAMPLES)
    live_rows = list(_load_settled_rows() if rows is None else rows)
    for row in live_rows:
        if isinstance(row, dict) and "evidence_source" not in row:
            row["evidence_source"] = "live_grading"

    historical_input = []
    for candidate in (
        historical_rows,
        historical_records,
        historical_simulation_rows,
        historical_simulation_records,
        historical,
        historical_simulations,
        kwargs.get("historical_rows"),
        kwargs.get("historical_records"),
        kwargs.get("historical_simulation_rows"),
        kwargs.get("historical_simulation_records"),
        kwargs.get("historical"),
        kwargs.get("historical_simulations"),
        kwargs.get("records"),
    ):
        if candidate is not None:
            historical_input.extend(list(candidate))

    historical_market_rows = historical_simulation_records_to_market_rows(
        historical_input,
        sport=sport,
        market=market,
        before=before,
        model_version=model_version,
        feature_version=feature_version,
        settlement_policy_version=settlement_policy_version,
    )

    # Logical fixtures may appear in both live grading and historical simulation.
    # Live grading is real evidence and takes precedence; a fixture never counts
    # twice across sources.
    seen_fixtures: set = set()
    merged_rows: List[Dict[str, Any]] = []
    source_counts = {"live_grading": 0, "historical_simulation": 0}
    for row in list(live_rows) + historical_market_rows:
        if not isinstance(row, dict):
            continue
        fixture_key = row.get("logical_fixture_key") or row.get("fixture_id")
        dedupe_key = (str(row.get("sport") or sport), str(row.get("market") or market), str(fixture_key))
        if fixture_key is not None and dedupe_key in seen_fixtures:
            continue
        if fixture_key is not None:
            seen_fixtures.add(dedupe_key)
        source = str(row.get("evidence_source") or "live_grading")
        if source not in source_counts:
            source_counts[source] = 0
        source_counts[source] += 1
        merged_rows.append(row)

    all_rows = merged_rows

    scoped, scope = _scope_rows(
        all_rows,
        sport=sport,
        market=market,
        context=context,
        league_id=league_id,
        min_samples=threshold,
    )
    scoped = _as_of_rows(scoped, before=before, exclude_fixture=exclude_fixture)

    accuracy_rows = [
        row
        for row in _dedupe(scoped)
        if row.get("selection") == selection
        and (line is None or (row.get("line") is not None and abs(row["line"] - line) < 1e-9))
    ]
    baseline_rows = _dedupe(scoped)

    metrics = _metrics(accuracy_rows, baseline_rows, market, selection, line)
    grade = confidence_grade(metrics, min_samples=threshold)
    graded_at = sorted(row["graded_at"] for row in accuracy_rows if row.get("graded_at"))
    return {
        "sport": sport,
        "market": market,
        "selection": selection,
        "line": line,
        "prediction_context": context,
        "scope": scope,
        "min_samples": threshold,
        "evidence_cutoff": graded_at[-1] if graded_at else None,
        **metrics,
        "confidence": grade,
        "source_counts": source_counts,
        "live_samples": source_counts.get("live_grading", 0),
        "historical_samples": source_counts.get("historical_simulation", 0),
        "evidence_sources": sorted(source_counts),
    }


# ---------------------------------------------------------------------------
# Candidate extraction
# ---------------------------------------------------------------------------

_SELECTION_LABELS = {
    "home_win": "Home Win",
    "draw": "Draw",
    "away_win": "Away Win",
    "home_or_draw": "Home or Draw",
    "away_or_draw": "Away or Draw",
    "home_or_away": "Home or Away",
    "yes": "Yes",
    "no": "No",
    "over": "Over",
    "under": "Under",
}


def _line_from_selection_key(selection: Any) -> Optional[float]:
    """The line embedded in a selection key (``home_under_2_5`` -> 2.5)."""
    parts = str(selection).split("_")
    if len(parts) < 3 or parts[-3] not in ("over", "under"):
        return None
    whole, decimal = parts[-2], parts[-1]
    if not whole.isdigit() or not decimal.isdigit():
        return None
    try:
        return float(f"{int(whole)}.{decimal}")
    except ValueError:  # pragma: no cover - defensive
        return None


def _line_selection_label(selection: Any) -> Optional[str]:
    """Label a line-bearing selection key exactly once.

    ``home_under_2_5`` is one selection with a line of 2.5. Rendering its raw
    underscores gave ``Home Under 2 5`` and then appended the caller's line
    again, which produced ``Home Under 2 5 2.5``. The key is authoritative for
    its own line, so the caller's line is never appended on top of it.
    """
    parts = str(selection).split("_")
    if len(parts) < 3 or parts[-3] not in ("over", "under"):
        return None
    line = _line_from_selection_key(selection)
    if line is None:
        return None
    prefix = " ".join(part.title() for part in parts[:-3] if part)
    side = parts[-3].title()
    return " ".join(part for part in (prefix, side, f"{line:g}") if part)


def _selection_label(selection: Any, line: Optional[float], home: str, away: str) -> str:
    if selection == "home_win":
        return f"{home} Win" if home else "Home Win"
    if selection == "away_win":
        return f"{away} Win" if away else "Away Win"
    if selection in ("over", "under") and line is not None:
        return f"{selection.title()} {line:g}"
    if selection == "home_or_draw":
        return f"{home or 'Home'} or Draw"
    if selection == "away_or_draw":
        return f"{away or 'Away'} or Draw"
    if selection == "home_or_away":
        return "Home or Away (No Draw)"
    embedded = _line_selection_label(selection)
    if embedded:
        return embedded
    base = _SELECTION_LABELS.get(str(selection), str(selection).replace("_", " ").title())
    if line is not None and str(selection).startswith(("home_", "away_")):
        return f"{base} {line:g}"
    return base


def _football_candidates(markets: Dict[str, Any], home: str, away: str) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []

    match_result = markets.get("match_result")
    if isinstance(match_result, dict):
        for key in _FOOTBALL_RESULT_KEYS:
            probability = _number(match_result.get(key))
            if probability is not None:
                candidates.append(
                    {"market": "match_result", "selection": key, "line": None, "probability": probability}
                )

    double_chance = markets.get("double_chance")
    if isinstance(double_chance, dict):
        for key in _DOUBLE_CHANCE_KEYS:
            probability = _number(double_chance.get(key))
            if probability is not None:
                candidates.append(
                    {"market": "double_chance", "selection": key, "line": None, "probability": probability}
                )

    btts = markets.get("btts")
    if isinstance(btts, dict):
        for key in ("yes", "no"):
            probability = _number(btts.get(key))
            if probability is not None:
                candidates.append(
                    {"market": "btts", "selection": key, "line": None, "probability": probability}
                )

    over_under = markets.get("over_under")
    if isinstance(over_under, dict):
        for line in _FOOTBALL_LINES:
            key_line = _line_key(line)
            for side in ("over", "under"):
                probability = _number(over_under.get(f"{side}_{key_line}"))
                if probability is not None:
                    candidates.append(
                        {"market": "over_under", "selection": side, "line": line, "probability": probability}
                    )

    team_goals = markets.get("team_goals")
    if isinstance(team_goals, dict):
        for side in ("home", "away"):
            for line in _TEAM_GOAL_LINES:
                key_line = _line_key(line)
                for direction in ("over", "under"):
                    key = f"{side}_{direction}_{key_line}"
                    probability = _number(team_goals.get(key))
                    if probability is not None:
                        candidates.append(
                            {
                                "market": "team_goals",
                                "selection": key,
                                "line": line,
                                "probability": probability,
                            }
                        )

    for candidate in candidates:
        candidate["label"] = _selection_label(candidate["selection"], candidate["line"], home, away)
        candidate["market_label"] = MARKET_INVENTORY["football"][candidate["market"]]["label"]
    return candidates


def _basketball_candidates(markets: Dict[str, Any], home: str, away: str) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    moneyline = markets.get("moneyline")
    if isinstance(moneyline, dict):
        for key in ("home_win", "away_win"):
            probability = _number(moneyline.get(key))
            if probability is not None:
                candidates.append(
                    {"market": "moneyline", "selection": key, "line": None, "probability": probability}
                )

    total_points = markets.get("total_points")
    if isinstance(total_points, dict):
        line = _parse_line(total_points.get("line"))
        for side in ("over", "under"):
            probability = _number(total_points.get(side))
            if probability is not None:
                candidates.append(
                    {"market": "total_points", "selection": side, "line": line, "probability": probability}
                )

    for candidate in candidates:
        candidate["label"] = _selection_label(candidate["selection"], candidate["line"], home, away)
        candidate["market_label"] = MARKET_INVENTORY["basketball"][candidate["market"]]["label"]
    return candidates


def extract_candidates(
    sport: str,
    markets: Dict[str, Any],
    *,
    home_team: Optional[str] = None,
    away_team: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Every recommendable-candidate probability the model actually produced."""
    if not isinstance(markets, dict):
        return []
    sport = str(sport).lower()
    home = home_team or "Home"
    away = away_team or "Away"
    if sport == "football":
        return _football_candidates(markets, home, away)
    if sport == "basketball":
        return _basketball_candidates(markets, home, away)
    return []


# ---------------------------------------------------------------------------
# Selector
# ---------------------------------------------------------------------------

_EXPECTED_DISTRIBUTIONS: Dict[str, Tuple[str, ...]] = {
    "football": ("match_result", "double_chance", "btts", "over_under", "team_goals"),
    "basketball": ("moneyline", "total_points"),
}


def data_completeness(sport: str, markets: Dict[str, Any]) -> Dict[str, Any]:
    """Which model distributions the prediction actually carried.

    A selection is only comparable with another when the prediction that
    produced it had the same inputs. The caller can therefore see whether a
    higher-confidence pick came from a complete prediction or from a payload
    that was missing a market's distribution entirely.
    """
    expected = _EXPECTED_DISTRIBUTIONS.get(str(sport).lower(), ())
    present = [
        name
        for name in expected
        if isinstance(markets, dict) and isinstance(markets.get(name), dict) and markets.get(name)
    ]
    missing = [name for name in expected if name not in present]
    return {
        "distributions_expected": list(expected),
        "distributions_present": present,
        "missing": missing,
        "ratio": (len(present) / len(expected)) if expected else 0.0,
    }


def _rationale(item: Dict[str, Any]) -> str:
    """One evidence-based sentence, from measured numbers only."""
    evidence = item.get("evidence") or {}
    parts = [f"{item.get('market_label')} — {item.get('label')}"]
    accuracy = evidence.get("accuracy")
    samples = evidence.get("samples") or 0
    if accuracy is not None:
        parts.append(f"{accuracy:.1%} on {samples} settled examples")
    if evidence.get("baseline_win_rate") is not None and evidence.get("lift") is not None:
        parts.append(
            f"{evidence['lift']:+.1%} vs {evidence['baseline_win_rate']:.1%} own base rate"
        )
    if evidence.get("expected_calibration_error") is not None:
        parts.append(f"ECE {evidence['expected_calibration_error']:.3f}")
    parts.append(f"{evidence.get('confidence')} evidence ({evidence.get('scope')} scope)")
    return "; ".join(parts)


def _value_block(market_analysis: Optional[Dict[str, Any]], market: str, selection: str) -> Optional[Dict[str, Any]]:
    """EV/edge only when the caller supplies fresh, correctly mapped odds."""
    if not isinstance(market_analysis, dict):
        return None
    item = (market_analysis.get(market) or {}).get(selection)
    if not isinstance(item, dict):
        return None
    if item.get("odds_status") != "AVAILABLE":
        return {"odds_status": item.get("odds_status") or "MISSING", "ev": None, "edge": None}
    return {
        "odds_status": "AVAILABLE",
        "odds": item.get("odds"),
        "implied_probability": item.get("implied_probability"),
        "edge": item.get("edge"),
        "ev": item.get("ev"),
    }


def evaluate_candidate_set(
    candidates: Sequence[Dict[str, Any]],
    *,
    min_samples: Optional[int] = None,
    probability_floor: Optional[float] = None,
) -> Dict[str, Any]:
    """The one gate and ranking every caller must share.

    ``candidates`` are the model's selections, each already carrying the
    ``evidence`` block its caller could compute: ``select_best_market`` derives
    it from the bot's settled ledger and ``multi_market_backtest`` derives it
    from a chronological evidence pool. Both then run *this* function, so a
    backtest can never score a different eligibility rule, probability floor,
    tie-break or abstention policy than production.

    Positional facts about the decision - which candidates were rejected and
    why, whether any evidence was sufficient, and which candidate wins - are
    returned together so every surface can explain itself from the same data.
    """
    threshold = int(min_samples if min_samples is not None else MIN_SAMPLES)
    floor = float(probability_floor if probability_floor is not None else MIN_SELECTION_PROBABILITY)
    evaluated: List[Dict[str, Any]] = []
    eligible: List[Dict[str, Any]] = []
    saw_sufficient_evidence = False

    for candidate in candidates:
        item = dict(candidate)
        evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
        item["evidence"] = evidence
        confidence = evidence.get("confidence")
        if confidence is None:
            confidence = "INSUFFICIENT_DATA"
            item["confidence"] = confidence
        reason = None
        if confidence == "INSUFFICIENT_DATA" or int(evidence.get("samples") or 0) < threshold:
            confidence = "INSUFFICIENT_DATA"
            item["confidence"] = confidence
            reason = "insufficient_evidence"
        elif confidence not in ELIGIBLE_GRADES:
            saw_sufficient_evidence = True
            reason = "evidence_lift_below_threshold"
        elif float(item.get("probability") or 0.0) < floor:
            saw_sufficient_evidence = True
            reason = "probability_below_floor"
        item["reason"] = reason
        evaluated.append(item)
        if reason is None:
            eligible.append(item)

    rejected: Dict[str, int] = {}
    for item in evaluated:
        if item.get("reason"):
            rejected[item["reason"]] = rejected.get(item["reason"], 0) + 1

    if not eligible:
        return {
            "status": (
                "INSUFFICIENT_DATA"
                if not saw_sufficient_evidence
                else "NO_STRONG_MARKET"
            ),
            "best": None,
            "evaluated": evaluated,
            "eligible": eligible,
            "rejected": rejected,
            "saw_sufficient_evidence": saw_sufficient_evidence,
            "min_samples": threshold,
            "probability_floor": floor,
        }

    return {
        "status": "SELECTED",
        "best": max(eligible, key=_rank_key),
        "evaluated": evaluated,
        "eligible": eligible,
        "rejected": rejected,
        "saw_sufficient_evidence": True,
        "min_samples": threshold,
        "probability_floor": floor,
    }


def _rank_key(item: Dict[str, Any]) -> Tuple[float, float, float]:
    """Reliability first: lift lower bound, interval width, then probability."""
    evidence = item.get("evidence") or {}
    interval = evidence.get("accuracy_ci95")
    width = interval[0] if isinstance(interval, (list, tuple)) and interval else 0.0
    return (
        evidence.get("lift_wilson_low") or 0.0,
        width,
        float(item.get("probability") or 0.0),
    )


# ---------------------------------------------------------------------------
# Global ranking across every eligible fixture
# ---------------------------------------------------------------------------

#: Only these grades may be ranked. Declared again here so a ranking caller
#: cannot widen the gate by passing its own list.
RANKABLE_GRADES = ("MODERATE", "HIGH")
GRADE_TIER = {"HIGH": 2, "MODERATE": 1}

#: The documented order of the comparison. Probability is the LAST key, so a
#: selection can never win on a high probability alone.
RANKING_CRITERIA = (
    "evidence_grade_tier (HIGH outranks MODERATE; both already cleared the gate)",
    "lift_wilson_low (lower 95% bound of accuracy minus the selection's own base rate)",
    "accuracy_ci95_low (lower 95% bound of the measured hit rate)",
    "settled_samples (capped at 1000 so volume alone cannot dominate)",
    "model_probability (last tie-break only)",
)


def _key(value: Any) -> str:
    return "" if value is None else str(value)


def _global_rank_key(item: Dict[str, Any]) -> Tuple[float, ...]:
    """Total order for the documented criteria; never probability first."""
    evidence = item.get("evidence") or {}
    interval = evidence.get("accuracy_ci95")
    low = interval[0] if isinstance(interval, (list, tuple)) and interval else 0.0
    samples = min(int(evidence.get("samples") or 0), 1000)
    return (
        float(GRADE_TIER.get(str(evidence.get("confidence") or ""), 0)),
        float(evidence.get("lift_wilson_low") or 0.0),
        float(low or 0.0),
        float(samples),
        float(item.get("probability") or 0.0),
    )


def rank_selections(
    decisions: Iterable[Dict[str, Any]],
    *,
    limit: Optional[int] = None,
    population: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Rank the qualifying selection of every fixture against each other.

    ``decisions`` are the selector results the prediction pipeline already
    produced per fixture (``select_best_market`` output, or the persisted
    ``market_selection`` block read back from a snapshot). This function does
    not recompute evidence and does not change a single gate: it keeps only the
    ``SELECTED`` results that carry a ``MODERATE``/``HIGH`` grade, removes
    duplicates, orders them by :data:`RANKING_CRITERIA`, and reports exact
    population counts.

    ``limit`` is the user's explicit limit. ``None`` means the request was
    unrestricted (``ALL``): every qualifying selection is returned. When a
    limit truncates the list the result says so (``truncated``,
    ``total_ranked``, ``returned``), so a caller can never present a shortened
    list as the whole population.
    """
    decisions = [item for item in decisions if isinstance(item, dict)]
    status_counts: Dict[str, int] = {}
    rejected: Dict[str, int] = {}
    fixtures: Dict[Tuple[str, str], None] = {}
    considered = 0
    collected: List[Dict[str, Any]] = []

    for item in decisions:
        sport = str(item.get("sport") or "").lower()
        fixtures[(sport, _key(item.get("fixture_id")))] = None
        status = str(item.get("status") or "UNKNOWN").upper()
        status_counts[status] = status_counts.get(status, 0) + 1
        for reason, count in (item.get("abstention_detail") or {}).items():
            rejected[str(reason)] = rejected.get(str(reason), 0) + int(count or 0)

        if status != "SELECTED" or item.get("market") is None or item.get("selection") is None:
            continue
        considered += 1
        evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
        grade = str(evidence.get("confidence") or "")
        if grade not in RANKABLE_GRADES:
            # The per-fixture gate already rejected it; never promote it here.
            rejected["evidence_grade_not_rankable"] = rejected.get("evidence_grade_not_rankable", 0) + 1
            continue
        probability = _number(item.get("probability"))
        if probability is None:
            probability = _number(item.get("model_probability"))
        declared_floor = (population or {}).get("probability_floor")
        floor = float(
            declared_floor
            if isinstance(declared_floor, (int, float)) and not isinstance(declared_floor, bool)
            else MIN_SELECTION_PROBABILITY
        )
        if probability is None or probability < floor:
            rejected["probability_below_floor"] = rejected.get("probability_below_floor", 0) + 1
            continue

        candidate = dict(item)
        candidate["sport"] = sport
        candidate["probability"] = probability
        candidate["evidence"] = evidence
        candidate["_identity"] = (
            sport,
            _key(item.get("fixture_id")),
            str(item.get("market")),
            str(item.get("selection")),
            _key(item.get("line")),
        )
        collected.append(candidate)

    return _rank_collected(
        collected,
        limit=limit,
        population=population,
        status_counts=status_counts,
        rejected=rejected,
        fixture_count=len(fixtures),
        considered=considered,
    )


def _rank_collected(
    collected: Sequence[Dict[str, Any]],
    *,
    limit: Optional[int],
    population: Optional[Dict[str, Any]],
    status_counts: Dict[str, int],
    rejected: Dict[str, int],
    fixture_count: int,
    considered: int,
) -> Dict[str, Any]:
    """Deduplicate, order and truncate the collected qualifying selections."""
    # Duplicate selections (the same fixture reported twice) and duplicate
    # fixture-market records (two selections of one market for one fixture) are
    # both removed, keeping the stronger one.
    by_identity: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    duplicate_selections = 0
    for item in collected:
        existing = by_identity.get(item["_identity"])
        if existing is None:
            by_identity[item["_identity"]] = item
            continue
        duplicate_selections += 1
        if _global_rank_key(item) > _global_rank_key(existing):
            by_identity[item["_identity"]] = item

    by_fixture_market: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    duplicate_fixture_markets = 0
    for item in by_identity.values():
        key = (item["sport"], _key(item.get("fixture_id")), str(item.get("market")))
        existing = by_fixture_market.get(key)
        if existing is None:
            by_fixture_market[key] = item
            continue
        duplicate_fixture_markets += 1
        if _global_rank_key(item) > _global_rank_key(existing):
            by_fixture_market[key] = item

    ordered = sorted(by_fixture_market.values(), key=_global_rank_key, reverse=True)
    ranked: List[Dict[str, Any]] = []
    for position, item in enumerate(ordered, start=1):
        rank = {
            "rank": position,
            "sport": item["sport"],
            "fixture_id": item.get("fixture_id"),
            "home_team": item.get("home_team"),
            "away_team": item.get("away_team"),
            "kickoff_at": item.get("kickoff_at"),
            "league_id": item.get("league_id"),
            "league_name": item.get("league_name"),
            "market": item.get("market"),
            "market_label": item.get("market_label"),
            "selection": item.get("selection"),
            "selection_label": item.get("selection_label") or item.get("label"),
            "line": item.get("line"),
            "probability": item.get("probability"),
            "confidence": item["evidence"].get("confidence"),
            "samples": item["evidence"].get("samples"),
            "accuracy": item["evidence"].get("accuracy"),
            "accuracy_ci95": item["evidence"].get("accuracy_ci95"),
            "baseline_win_rate": item["evidence"].get("baseline_win_rate"),
            "lift": item["evidence"].get("lift"),
            "lift_wilson_low": item["evidence"].get("lift_wilson_low"),
            "expected_calibration_error": item["evidence"].get("expected_calibration_error"),
            "evidence_cutoff": item.get("evidence_cutoff"),
            "rank_key": list(_global_rank_key(item)),
        }
        ranked.append(rank)

    requested = None if limit is None else max(0, int(limit))
    returned = ranked if requested is None else ranked[:requested]
    return {
        "selector_version": SELECTOR_VERSION,
        "status": "RANKED" if ranked else "NO_QUALIFYING_SELECTION",
        "ranked": returned,
        "truncated": requested is not None and len(ranked) > requested,
        "limit": requested,
        "returned": len(returned),
        "total_ranked": len(ranked),
        "rankable": len(collected),
        "selectable_decisions": considered,
        "fixtures_considered": fixture_count,
        "duplicates_removed": {
            "duplicate_selection": duplicate_selections,
            "duplicate_fixture_market": duplicate_fixture_markets,
        },
        "rejected": rejected,
        "status_counts": status_counts,
        "ranking_criteria": list(RANKING_CRITERIA),
        "population": dict(population or {}),
    }


def global_pick_ranking(
    fixtures: Iterable[Dict[str, Any]],
    *,
    limit: Optional[int] = None,
    min_samples: Optional[int] = None,
    rows: Optional[Sequence[Dict[str, Any]]] = None,
    population: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One ranked list of the best qualifying selection of every fixture.

    Each fixture entry must carry ``sport``, ``markets`` and an
    ``evidence_cutoff``; ``market_selection`` is reused when the caller already
    holds the persisted selector result, so a stored snapshot is never
    re-evaluated against later evidence.
    """
    decisions: List[Dict[str, Any]] = []
    entries = [entry for entry in fixtures if isinstance(entry, dict)]
    for entry in entries:
        stored = entry.get("market_selection")
        if isinstance(stored, dict) and stored:
            decision = dict(stored)
        else:
            decision = select_best_market(
                entry.get("sport") or "football",
                entry.get("markets") or {},
                prediction_context=entry.get("prediction_context") or "PRE_MATCH",
                fixture_id=entry.get("fixture_id"),
                league_id=entry.get("league_id"),
                evidence_cutoff=entry.get("evidence_cutoff"),
                home_team=entry.get("home_team"),
                away_team=entry.get("away_team"),
                market_analysis=entry.get("market_analysis"),
                min_samples=min_samples,
                rows=rows,
                model_version=entry.get("model_version"),
            )
        decision = dict(decision)
        decision.setdefault("sport", str(entry.get("sport") or "football").lower())
        for field in ("fixture_id", "home_team", "away_team", "kickoff_at", "league_id", "league_name"):
            if decision.get(field) is None and entry.get(field) is not None:
                decision[field] = entry[field]
        decisions.append(decision)

    summary = dict(population or {})
    summary.setdefault("fixtures", len(entries))
    return rank_selections(decisions, limit=limit, population=summary)


def select_best_market(
    sport: str,
    markets: Dict[str, Any],
    *,
    prediction_context: str = "PRE_MATCH",
    fixture_id: Any = None,
    league_id: Any = None,
    evidence_cutoff: Optional[str] = None,
    home_team: Optional[str] = None,
    away_team: Optional[str] = None,
    market_analysis: Optional[Dict[str, Any]] = None,
    min_samples: Optional[int] = None,
    rows: Optional[Sequence[Dict[str, Any]]] = None,
    historical_rows: Optional[Sequence[Any]] = None,
    historical_records: Optional[Sequence[Any]] = None,
    historical_simulation_rows: Optional[Sequence[Any]] = None,
    historical_simulation_records: Optional[Sequence[Any]] = None,
    historical: Optional[Sequence[Any]] = None,
    historical_simulations: Optional[Sequence[Any]] = None,
    model_version: Optional[str] = None,
    feature_version: Optional[str] = None,
    settlement_policy_version: Optional[str] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Evaluate every valid market and return at most one recommendation."""
    sport = str(sport).lower()
    context = str(prediction_context or "PRE_MATCH").upper()
    if context not in CONTEXTS:
        context = "PRE_MATCH"
    threshold = int(min_samples if min_samples is not None else MIN_SAMPLES)
    cutoff = evidence_cutoff
    inventory = MARKET_INVENTORY.get(sport, {})
    completeness = data_completeness(sport, markets)

    # A decision without a decision timestamp cannot prove that its evidence is
    # point-in-time, so it is refused rather than graded against all history.
    if not isinstance(cutoff, str) or not cutoff.strip():
        return {
            "selector_version": SELECTOR_VERSION,
            # A missing decision timestamp is an absent record, not evidence
            # that the market was evaluated and rejected.
            "status": "METADATA_MISSING",
            "sport": sport,
            "prediction_context": context,
            "fixture_id": fixture_id,
            "league_id": league_id,
            "competition": league_id,
            "model_version": model_version,
            "data_completeness": completeness,
            "market": None,
            "market_label": None,
            "selection": None,
            "selection_label": None,
            "line": None,
            "model_probability": None,
            "confidence": "METADATA_MISSING",
            "evidence": None,
            "reason": "missing_decision_timestamp",
            "abstention_reason": "missing_decision_timestamp",
            "rationale": "No decision timestamp: point-in-time evidence cannot be proven, so no market is selected.",
            "evidence_cutoff": None,
            "value": None,
            "evaluated": [],
        }

    candidates = extract_candidates(
        sport, markets, home_team=home_team, away_team=away_team
    )

    evaluated_ineligible: List[Dict[str, Any]] = []
    gated: List[Dict[str, Any]] = []
    for candidate in candidates:
        spec = inventory.get(candidate["market"])
        if not spec or not spec.get("eligible"):
            evaluated_ineligible.append(
                {
                    **candidate,
                    "confidence": "NOT_ELIGIBLE",
                    "reason": spec.get("restriction") if spec else "unknown_market",
                }
            )
            continue
        evidence = market_evidence(
            sport,
            candidate["market"],
            candidate["selection"],
            line=candidate["line"],
            context=context,
            before=cutoff,
            exclude_fixture=fixture_id,
            league_id=league_id,
            min_samples=threshold,
            rows=rows,
            historical_rows=historical_rows,
            historical_records=historical_records,
            historical_simulation_rows=historical_simulation_rows,
            historical_simulation_records=historical_simulation_records,
            historical=historical,
            historical_simulations=historical_simulations,
            model_version=model_version,
            feature_version=feature_version,
            settlement_policy_version=settlement_policy_version,
            **kwargs,
        )
        gated.append(
            {
                **candidate,
                "confidence": evidence["confidence"],
                "evidence": evidence,
            }
        )

    decision = evaluate_candidate_set(gated, min_samples=threshold)
    evaluated = evaluated_ineligible + decision["evaluated"]

    if decision["best"] is None:
        rejection_counts = decision["rejected"]
        for item in evaluated_ineligible:
            reason = item.get("reason") or "not_eligible"
            rejection_counts[reason] = rejection_counts.get(reason, 0) + 1
        status = decision["status"]
        return {
            "selector_version": SELECTOR_VERSION,
            "status": status,
            "sport": sport,
            "prediction_context": context,
            "fixture_id": fixture_id,
            "league_id": league_id,
            "competition": league_id,
            "model_version": model_version,
            "data_completeness": completeness,
            "model_probability": None,
            "confidence": "INSUFFICIENT_DATA" if status == "INSUFFICIENT_DATA" else "NO_STRONG_MARKET",
            "market": None,
            "market_label": None,
            "selection": None,
            "selection_label": None,
            "line": None,
            "evidence": None,
            "reason": "no_market_meets_evidence_gate",
            "abstention_reason": "no_market_meets_evidence_gate",
            "abstention_detail": rejection_counts,
            "rationale": (
                "No market cleared the evidence gate; abstaining rather than "
                f"forcing a pick (rejections: {rejection_counts})."
            ),
            "evidence_cutoff": cutoff,
            "value": None,
            "evaluated": evaluated,
        }

    best = decision["best"]
    evidence = best["evidence"]
    value = _value_block(market_analysis, best["market"], best["selection"])
    return {
        "selector_version": SELECTOR_VERSION,
        "status": "SELECTED",
        "sport": sport,
        "prediction_context": context,
        "fixture_id": fixture_id,
        "league_id": league_id,
        "competition": league_id,
        "model_version": model_version,
        "data_completeness": completeness,
        "market": best["market"],
        "market_label": best["market_label"],
        "selection": best["selection"],
        "selection_label": best["label"],
        "line": best["line"],
        "model_probability": best["probability"],
        "confidence": evidence["confidence"],
        "evidence": evidence,
        "reason": "selected_on_historical_evidence",
        "abstention_reason": None,
        "rationale": _rationale({**best, "market_label": best["market_label"]}),
        "evidence_cutoff": cutoff,
        "value": value,
        "evaluated": evaluated,
    }


# ---------------------------------------------------------------------------
# Contract / prediction integration
# ---------------------------------------------------------------------------

def attach_market_selection(
    prediction: Dict[str, Any],
    *,
    sport: str,
    prediction_context: str = "PRE_MATCH",
    fixture_id: Any = None,
    league_id: Any = None,
    evidence_cutoff: Optional[str] = None,
    markets: Optional[Dict[str, Any]] = None,
    market_analysis: Optional[Dict[str, Any]] = None,
    min_samples: Optional[int] = None,
    rows: Optional[Sequence[Dict[str, Any]]] = None,
    historical_rows: Optional[Sequence[Any]] = None,
    historical_records: Optional[Sequence[Any]] = None,
    historical_simulation_rows: Optional[Sequence[Any]] = None,
    historical_simulation_records: Optional[Sequence[Any]] = None,
    historical: Optional[Sequence[Any]] = None,
    historical_simulations: Optional[Sequence[Any]] = None,
    model_version: Optional[str] = None,
    feature_version: Optional[str] = None,
    settlement_policy_version: Optional[str] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Attach the authoritative selection to a prediction/contract in memory.

    Evidence is read from the bot's own settled record. If that record cannot
    be read, the prediction is still returned, but the selection is explicitly
    marked unavailable rather than silently invented.
    """
    if not isinstance(prediction, dict):
        raise ValueError("prediction must be a dictionary")

    record = prediction.get("prediction_record") if isinstance(prediction.get("prediction_record"), dict) else prediction
    source_markets = markets
    if not isinstance(source_markets, dict):
        source_markets = record.get("calibrated_probabilities") or record.get("markets") or prediction.get("markets") or {}

    try:
        selection = select_best_market(
            sport,
            source_markets,
            prediction_context=prediction_context,
            fixture_id=fixture_id if fixture_id is not None else record.get("fixture_id"),
            league_id=league_id if league_id is not None else record.get("league_id"),
            evidence_cutoff=evidence_cutoff or record.get("prediction_timestamp") or record.get("data_cutoff_timestamp"),
            home_team=record.get("home_team") or prediction.get("home_team"),
            away_team=record.get("away_team") or prediction.get("away_team"),
            market_analysis=market_analysis if market_analysis is not None else record.get("market_analysis"),
            min_samples=min_samples,
            rows=rows,
            historical_rows=historical_rows,
            historical_records=historical_records,
            historical_simulation_rows=historical_simulation_rows,
            historical_simulation_records=historical_simulation_records,
            historical=historical,
            historical_simulations=historical_simulations,
            model_version=model_version if model_version is not None else (record.get("model_version") or prediction.get("model_version")),
            feature_version=feature_version,
            settlement_policy_version=settlement_policy_version,
            **kwargs,
        )
    except Exception as exc:  # never fail a prediction because evidence is unreadable
        selection = {
            "selector_version": SELECTOR_VERSION,
            # An unreadable evidence store is an error, never a genuine
            # abstention; the renderer must be able to tell them apart.
            "status": "EVIDENCE_ERROR",
            "sport": str(sport).lower(),
            "prediction_context": str(prediction_context or "PRE_MATCH").upper(),
            "fixture_id": fixture_id,
            "league_id": league_id,
            "competition": league_id,
            "model_version": prediction.get("model_version"),
            "data_completeness": data_completeness(sport, source_markets),
            "market": None,
            "selection": None,
            "selection_label": None,
            "model_probability": None,
            "confidence": "EVIDENCE_ERROR",
            "evidence": None,
            "reason": f"evidence_unavailable: {type(exc).__name__}",
            "abstention_reason": f"evidence_unavailable: {type(exc).__name__}",
            "rationale": "Settled evidence could not be read, so no market is selected.",
            "evidence_cutoff": evidence_cutoff,
            "value": None,
            "evaluated": [],
        }

    prediction["market_selection"] = selection
    if isinstance(prediction.get("prediction_record"), dict):
        prediction["prediction_record"]["market_selection"] = selection
    return selection


# ---------------------------------------------------------------------------
# Chronological out-of-sample selector evaluation
# ---------------------------------------------------------------------------

def chronological_evaluation(
    *,
    min_samples: Optional[int] = None,
    strict_settlement: bool = True,
    rows: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Score the selector only on evidence available before each prediction.

    ``strict_settlement`` (the authoritative mode) additionally requires the
    row to have been graded before the decision timestamp. The non-strict mode
    is a sensitivity check and is labelled as such.
    """
    from time_utils import parse_utc_datetime

    all_rows = list(_load_settled_rows() if rows is None else rows)
    fixtures: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for row in all_rows:
        key = (row["sport"], row["fixture_id"], row["prediction_context"])
        current = fixtures.get(key)
        if current is None or (row.get("snapshot_id") or 0) > (current.get("snapshot_id") or 0):
            fixtures[key] = row

    ordered = sorted(
        fixtures.values(),
        key=lambda row: (parse_utc_datetime(row.get("prediction_timestamp")) is None, row.get("prediction_timestamp") or ""),
    )

    per_market: Dict[str, Dict[str, Any]] = {}
    selector_selected = 0
    selector_correct = 0
    primary_correct = 0
    primary_total = 0
    skipped_no_evidence_time = 0
    evaluated_fixtures = 0
    selector_pairs: List[Tuple[float, bool]] = []
    selector_log_loss = 0.0
    selector_brier = 0.0
    by_competition: Dict[str, Dict[str, int]] = {}

    for row in ordered:
        cutoff = row.get("prediction_timestamp")
        if parse_utc_datetime(cutoff) is None:
            skipped_no_evidence_time += 1
            continue
        evaluated_fixtures += 1
        market_rows = all_rows
        if not strict_settlement:
            market_rows = _as_of_rows(all_rows, before=cutoff, exclude_fixture=row["fixture_id"])
        result = select_best_market(
            row["sport"],
            row.get("markets") or {},
            prediction_context=row["prediction_context"],
            fixture_id=row["fixture_id"],
            league_id=row.get("league_id"),
            evidence_cutoff=cutoff,
            home_team=row.get("home_team"),
            away_team=row.get("away_team"),
            min_samples=min_samples,
            rows=market_rows,
        )
        row_primary = _primary_pick(row)
        if row_primary is not None:
            won = selection_won(row, row_primary[0], row_primary[1], row_primary[2])
            if won is not None:
                primary_total += 1
                primary_correct += 1 if won else 0

        if result["status"] != "SELECTED":
            continue
        key = str(result["market"])
        entry = per_market.setdefault(key, {"selected": 0, "correct": 0})
        won = selection_won(row, result["market"], result["selection"], result["line"])
        if won is None:
            continue
        selector_selected += 1
        selector_correct += 1 if won else 0
        entry["selected"] += 1
        entry["correct"] += 1 if won else 0
        probability = result.get("model_probability")
        if probability is not None:
            p = min(max(float(probability), 1e-12), 1.0)
            selector_pairs.append((p, bool(won)))
            selector_log_loss += -math.log(p) if won else -math.log(1.0 - p)
            selector_brier += (p - 1.0) ** 2 if won else p ** 2
        competition = str(row.get("league_id"))
        block = by_competition.setdefault(competition, {"selected": 0, "correct": 0})
        block["selected"] += 1
        block["correct"] += 1 if won else 0

    calibration, ece = _calibration(selector_pairs)
    selector_low, selector_high = wilson_interval(selector_correct, selector_selected)
    coverage = (selector_selected / evaluated_fixtures) if evaluated_fixtures else 0.0

    return {
        "fixtures": len(ordered),
        "evaluated_fixtures": evaluated_fixtures,
        "skipped_missing_timestamp": skipped_no_evidence_time,
        "strict_settlement_cutoff": strict_settlement,
        "min_samples": int(min_samples if min_samples is not None else MIN_SAMPLES),
        "coverage": coverage,
        "abstention_rate": 1.0 - coverage,
        "selector": {
            "selected": selector_selected,
            "correct": selector_correct,
            "accuracy": (selector_correct / selector_selected) if selector_selected else None,
            "accuracy_ci95": [selector_low, selector_high],
            "log_loss": (selector_log_loss / selector_selected) if selector_selected else None,
            "brier": (selector_brier / selector_selected) if selector_selected else None,
            "expected_calibration_error": ece,
            "calibration": calibration,
        },
        "by_competition": {
            competition: {
                "selected": values["selected"],
                "correct": values["correct"],
                "accuracy": values["correct"] / values["selected"],
            }
            for competition, values in sorted(by_competition.items())
        },
        "primary_market_approach": {
            "selected": primary_total,
            "correct": primary_correct,
            "accuracy": (primary_correct / primary_total) if primary_total else None,
        },
        "by_market": {
            market: {
                **values,
                "accuracy": (values["correct"] / values["selected"]) if values["selected"] else None,
            }
            for market, values in sorted(per_market.items())
        },
    }


def _primary_pick(row: Dict[str, Any]) -> Optional[Tuple[str, str, Optional[float]]]:
    """The existing primary-market approach: the highest-probability outcome."""
    markets = row.get("markets") or {}
    if row["sport"] == "football":
        values = markets.get("match_result")
        if isinstance(values, dict):
            numeric = {k: _number(v) for k, v in values.items() if _number(v) is not None}
            if numeric:
                key = max(numeric, key=numeric.get)
                return ("match_result", key, None)
    else:
        values = markets.get("moneyline")
        if isinstance(values, dict):
            numeric = {k: _number(v) for k, v in values.items() if _number(v) is not None}
            if numeric:
                key = max(numeric, key=numeric.get)
                return ("moneyline", key, None)
    return None


# ---------------------------------------------------------------------------
# Read-only report / CLI
# ---------------------------------------------------------------------------

_INTEGRITY_SQL = (
    "SELECT COUNT(*),"
    " SUM(CASE WHEN s.id IS NULL THEN 1 ELSE 0 END)"
    " FROM prediction_grading_ledger g"
    " LEFT JOIN prediction_snapshots s ON s.id = g.snapshot_id"
)


def data_integrity(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Read-only counts that can distort evidence, stated as measured.

    The ledger has no foreign key to ``prediction_snapshots``, so an orphaned
    ledger row is possible. The evidence query joins the two tables, which
    means an orphan can never inflate a sample; this block reports whether any
    exist instead of assuming none do.
    """
    import storage

    ledger_rows = 0
    orphans = 0
    try:
        conn, _db_type = storage._connect()
        try:
            with contextlib.closing(conn.cursor()) as cur:
                cur.execute(_INTEGRITY_SQL)
                result = cur.fetchone()
        finally:
            conn.close()
        if result:
            ledger_rows = int(result[0] or 0)
            orphans = int(result[1] or 0)
    except Exception as exc:  # a missing table is a gap, not a crash
        return {"status": "UNAVAILABLE", "reason": f"{type(exc).__name__}: {exc}"}

    without_outcome = sum(
        1
        for row in rows
        if row.get("actual_result") is None and row.get("total_goals") is None
    )
    return {
        "status": "OK",
        "ledger_rows": ledger_rows,
        "ledger_rows_without_snapshot": orphans,
        "settled_rows_loaded": len(rows),
        "settled_rows_without_usable_outcome": without_outcome,
        "duplicate_settled_rows_collapsed": len(rows) - len(_dedupe(rows)),
    }


def report(
    *,
    min_samples: Optional[int] = None,
    evaluation_min_samples: Optional[int] = None,
    rows: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    all_rows = list(_load_settled_rows() if rows is None else rows)
    threshold = int(min_samples if min_samples is not None else MIN_SAMPLES)
    evidence: Dict[str, Any] = {}
    for sport, markets in MARKET_INVENTORY.items():
        evidence[sport] = {}
        for market, spec in markets.items():
            if not spec.get("graded"):
                evidence[sport][market] = {
                    "graded": False,
                    "reason": spec.get("restriction"),
                }
                continue
            selections = sorted(
                {
                    (row.get("selection"), row.get("line"))
                    for row in all_rows
                    if row["sport"] == sport and row["market"] == market
                },
                key=lambda item: (str(item[0]), item[1] or 0.0),
            )
            evidence[sport][market] = {
                "graded": True,
                "segments": [
                    market_evidence(
                        sport,
                        market,
                        selection,
                        line=line,
                        context="PRE_MATCH",
                        min_samples=threshold,
                        rows=all_rows,
                    )
                    for selection, line in selections
                ],
            }
    return {
        "selector_version": SELECTOR_VERSION,
        "inventory": MARKET_INVENTORY,
        "thresholds": {
            "min_samples": threshold,
            "competition_min_samples": COMPETITION_MIN_SAMPLES,
            "min_selection_probability": MIN_SELECTION_PROBABILITY,
            "moderate_lift": MODERATE_LIFT,
            "high_lift": HIGH_LIFT,
            "max_calibration_error": MAX_CALIBRATION_ERROR,
            "eligible_grades": list(ELIGIBLE_GRADES),
        },
        "settled_rows": len(all_rows),
        "data_integrity": data_integrity(all_rows),
        "evidence": evidence,
        "chronological_evaluation": chronological_evaluation(
            min_samples=evaluation_min_samples,
            rows=all_rows,
        ),
        "chronological_evaluation_prediction_time_cutoff": chronological_evaluation(
            min_samples=evaluation_min_samples,
            strict_settlement=False,
            rows=all_rows,
        ),
    }


def _main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Read-only market intelligence report.")
    parser.add_argument("--min-samples", type=int, default=None, help="Evidence sample threshold (default from config).")
    parser.add_argument(
        "--evaluation-min-samples",
        type=int,
        default=None,
        help="Threshold used only for the chronological selector evaluation.",
    )
    parser.add_argument("--out", default=None, help="Write the full report JSON to this path.")
    args = parser.parse_args(argv)

    payload = report(min_samples=args.min_samples, evaluation_min_samples=args.evaluation_min_samples)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, default=str)
    print(json.dumps(payload, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())


__all__ = [
    "SELECTOR_VERSION",
    "MARKET_INVENTORY",
    "market_inventory",
    "market_evidence",
    "evaluate_candidate_set",
    "rank_selections",
    "global_pick_ranking",
    "data_integrity",
    "RANKING_CRITERIA",
    "RANKABLE_GRADES",
    "select_best_market",
    "attach_market_selection",
    "chronological_evaluation",
    "report",
    "reset_evidence_cache",
    "wilson_interval",
    "confidence_grade",
]
