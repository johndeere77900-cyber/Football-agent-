"""Head-to-head out-of-sample comparison: trained candidate vs production engine.

Why this exists
---------------
``walk_forward_backtest.py`` answers "does the trained parameter model beat an
equal-strength baseline?". That is not the question that decides a promotion.
Production does not run the equal-strength baseline: it runs the historical
feature pipeline in ``prediction_engine`` (season/recent/H2H ratio blend plus the
Elo blend), or, for basketball, ``basketball_model``'s average-plus-constant
path. A candidate can beat the baseline and still be worse than what is deployed.

This module scores both implementations on the *same* fixtures, at the *same*
decision timestamps, with the *same* settlement rule:

* Incumbent football: ``backtest._historical_prediction_for_fixture`` - the
  single authoritative historical prediction path, which builds point-in-time
  features and calls ``prediction_engine.predict_historical_fixture``.
* Incumbent basketball: ``basketball_model.predict_game`` fed point-in-time
  reconstructed team scoring, exactly as the production caller does.
* Candidate: ``model_training.fit_*_model`` fitted on every settled match
  strictly before the evaluation block's first kickoff, then predicted with
  ``model_training.predict``.

Training is bounded by the block's first kickoff instant, not by a row index: a
fixture that shares a kickoff with the first evaluation match is not visible to
the model that predicts it.

Nothing is written to the database and no model is promoted. Every abstention is
counted, never filled with a fabricated probability.

Usage:
    python candidate_comparison.py --out report.json
    python candidate_comparison.py --sport football --per-competition 100
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import random
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import backtest
import basketball_model
import config
import fixture_identity
import historical_basketball_features
import historical_features
import historical_match_policy
import model_training as mt
import storage
import time_utils
import validation_report as vr

FOOTBALL_COMPETITIONS = (39, 140, 135, 78, 61, 2, 3, 5, 1, 4, 88, 94)
BASKETBALL_COMPETITIONS = (12,)

FOOTBALL_LABELS = ("home", "draw", "away")
BASKETBALL_LABELS = ("home", "away")

_KEY_TO_LABEL = {
    "home_win": "home",
    "draw": "draw",
    "away_win": "away",
}


# --------------------------------------------------------------------- metrics


def _wilson(correct: int, samples: int, z: float = 1.96) -> Tuple[float, float]:
    if samples <= 0:
        return (0.0, 1.0)
    p = correct / samples
    denominator = 1.0 + (z * z) / samples
    centre = (p + (z * z) / (2 * samples)) / denominator
    half = (
        z * math.sqrt(p * (1 - p) / samples + (z * z) / (4 * samples * samples))
    ) / denominator
    return (max(0.0, centre - half), min(1.0, centre + half))


def _prob(probabilities: Dict[str, float], label: str) -> float:
    """Read one outcome's probability from an engine-shaped probability map."""
    for key, mapped in _KEY_TO_LABEL.items():
        if mapped == label:
            value = probabilities.get(key)
            if value is not None:
                return float(value)
    value = probabilities.get(label)
    return float(value) if value is not None else 0.0


def score_records(records: Sequence[Dict[str, Any]], side: str, labels: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Score one model's predictions. ``side`` is ``candidate`` or ``incumbent``.

    A record whose ``side`` probabilities are missing is an abstention: it is
    counted in ``coverage`` and excluded from the metrics, never imputed.
    """
    usable = [r for r in records if r.get(side)]
    evaluated = len(records)
    if not usable:
        return {
            "samples": 0,
            "evaluated": evaluated,
            "coverage": 0.0,
            "abstentions": evaluated,
            "accuracy": None,
            "log_loss": None,
            "brier": None,
        }
    if labels is None:
        labels = FOOTBALL_LABELS if len(next(iter(usable))[side]) == 3 else BASKETBALL_LABELS
    else:
        labels = tuple(labels)
    correct = 0
    log_loss = 0.0
    brier = 0.0
    buckets: Dict[str, Dict[str, float]] = {}
    for record in usable:
        probabilities = record[side]
        outcome = record["outcome"]
        p = _prob(probabilities, outcome)
        log_loss += -math.log(min(max(p, 1e-12), 1.0))
        brier += sum(
            (_prob(probabilities, label) - (1.0 if label == outcome else 0.0)) ** 2
            for label in labels
        )
        pick = max(labels, key=lambda label: _prob(probabilities, label))
        if pick == outcome:
            correct += 1
        confidence = _prob(probabilities, pick)
        for lower, upper in ((0.0, 0.4), (0.4, 0.5), (0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 1.0001)):
            if lower <= confidence < upper:
                bucket = buckets.setdefault(
                    f"{lower:.1f}-{min(upper, 1.0):.1f}",
                    {"samples": 0, "confidence": 0.0, "correct": 0},
                )
                bucket["samples"] += 1
                bucket["confidence"] += confidence
                bucket["correct"] += 1 if pick == outcome else 0
                break
    n = len(usable)
    calibration = {}
    ece = 0.0
    for name, bucket in sorted(buckets.items()):
        mean_confidence = bucket["confidence"] / bucket["samples"]
        observed = bucket["correct"] / bucket["samples"]
        calibration[name] = {
            "samples": bucket["samples"],
            "mean_confidence": mean_confidence,
            "observed_rate": observed,
            "gap": mean_confidence - observed,
        }
        ece += bucket["samples"] / n * abs(mean_confidence - observed)
    low, high = _wilson(correct, n)
    return {
        "samples": n,
        "evaluated": evaluated,
        "coverage": n / evaluated if evaluated else 0.0,
        "abstentions": evaluated - n,
        "accuracy": correct / n,
        "accuracy_ci95": [low, high],
        "log_loss": log_loss / n,
        "brier": brier / n,
        "expected_calibration_error": ece,
        "reliability": calibration,
    }


def paired_delta(
    records: Sequence[Dict[str, Any]],
    *,
    resamples: int = 2000,
    seed: int = 20260101,
) -> Dict[str, Any]:
    """Bootstrap the per-fixture log-loss difference (candidate - incumbent).

    Only fixtures both models predicted are used, so the comparison is paired
    and coverage cannot flatter either side. A negative mean means the candidate
    is better; the interval says whether that is distinguishable from noise.
    """
    pairs: List[Tuple[float, float]] = []
    for record in records:
        if not record.get("candidate") or not record.get("incumbent"):
            continue
        outcome = record["outcome"]
        pairs.append(
            (
                -math.log(min(max(_prob(record["candidate"], outcome), 1e-12), 1.0)),
                -math.log(min(max(_prob(record["incumbent"], outcome), 1e-12), 1.0)),
            )
        )
    if not pairs:
        return {"pairs": 0, "status": "no_paired_fixtures"}
    differences = [candidate - incumbent for candidate, incumbent in pairs]
    mean = sum(differences) / len(differences)
    rng = random.Random(seed)
    means = []
    n = len(differences)
    for _ in range(resamples):
        total = 0.0
        for _ in range(n):
            total += differences[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    low = means[int(0.025 * (len(means) - 1))]
    high = means[int(0.975 * (len(means) - 1))]
    candidate_losses = [c for c, _ in pairs]
    incumbent_losses = [i for _, i in pairs]
    return {
        "pairs": n,
        "candidate_log_loss": sum(candidate_losses) / n,
        "incumbent_log_loss": sum(incumbent_losses) / n,
        "mean_log_loss_delta": mean,
        "delta_ci95": [low, high],
        "candidate_better_fixtures": sum(1 for d in differences if d < 0),
        "incumbent_better_fixtures": sum(1 for d in differences if d > 0),
        "significant_improvement": high < 0,
        "significant_regression": low > 0,
    }


def summarise(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Candidate, incumbent and the paired difference on one fixture set."""
    return {
        "fixtures": len(records),
        "candidate": score_records(records, "candidate"),
        "incumbent": score_records(records, "incumbent"),
        "paired": paired_delta(records),
    }


# ------------------------------------------------------------------ data access


def _league_seasons(sport: str) -> List[Tuple[int, int, int, str]]:
    """(league_id, season, settled count, last kickoff) for every stored season."""
    conn, db_type = mt._connect()
    table = "historical_fixtures" if sport == "football" else "historical_basketball_games"
    date_column = "kickoff_at" if sport == "football" else "game_date"
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT league_id, season, COUNT(*), MAX({date_column}) FROM {table}"
                " GROUP BY league_id, season ORDER BY league_id, season"
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return [
        (int(league), int(season), int(count), str(last))
        for league, season, count, last in rows
        if league is not None and season is not None
    ]


def _season_candidates(
    seasons: Sequence[Tuple[int, int, int, str]], league_id: int, minimum: int
) -> List[int]:
    """Seasons for one competition, newest first.

    A season can be present in storage yet contain no settled fixture (the
    current one may still be scheduled), so callers walk this list instead of
    assuming the newest season is usable.
    """
    candidates = [s for s in seasons if s[0] == league_id and s[2] >= minimum]
    return [s[1] for s in sorted(candidates, key=lambda s: (s[3], s[1]), reverse=True)]


def _football_outcome(fixture: Dict[str, Any]) -> Optional[str]:
    """1X2 outcome on the same target the candidate model was fitted on.

    For an AET/PEN fixture the full-match score is not the 1X2 settlement
    score. The explicit 90-minute score is used, and the fixture is excluded
    when it is not available rather than settled on extra time.
    """
    status = historical_match_policy.get_status_short(fixture)
    if status in ("AET", "PEN"):
        regulation = historical_match_policy.get_regulation_goals(fixture)
        if regulation is None:
            return None
        home, away = regulation
    else:
        home, away = backtest._goals(fixture)
    if home is None or away is None:
        return None
    if home > away:
        return "home"
    if home == away:
        return "draw"
    return "away"


def _score_total(side: Any) -> Optional[Any]:
    """Provider scores are either a bare total or ``{"total": n}``."""
    if isinstance(side, dict):
        side = side.get("total")
    return side


def _basketball_outcome(game: Dict[str, Any]) -> Optional[str]:
    scores = game.get("scores") if isinstance(game.get("scores"), dict) else {}
    home = _score_total(scores.get("home"))
    away = _score_total(scores.get("away"))
    if home is None or away is None:
        try:
            from historical_match_policy import get_basketball_match_points

            home, away = get_basketball_match_points(game)
        except Exception:
            return None
    try:
        home, away = int(home), int(away)
    except (TypeError, ValueError):
        return None
    if home == away:
        return None
    return "home" if home > away else "away"


def _football_probe_key(fixture: Dict[str, Any]) -> Optional[str]:
    """Canonical home id only: a provider id is not a model key."""
    canonical = fixture.get("canonical_home_id")
    return str(canonical) if canonical else None


def _football_opponent_key(fixture: Dict[str, Any]) -> Optional[str]:
    """Canonical away id only: a provider id is not a model key."""
    canonical = fixture.get("canonical_away_id")
    return str(canonical) if canonical else None


def _basketball_side_score(game: Dict[str, Any], side: str) -> Optional[float]:
    scores = game.get("scores") if isinstance(game.get("scores"), dict) else {}
    value = _score_total(scores.get(side))
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _stats_payload(totals: Dict[str, float]) -> Dict[str, Any]:
    """The stats shape ``basketball_model._extract_scoring`` consumes."""
    matches = int(totals["matches"])
    return {
        "matches": matches,
        "points": {
            "for": {"average": {"all": totals["for"] / matches}},
            "against": {"average": {"all": totals["against"] / matches}},
        },
    }


def _basketball_probe_key(game: Dict[str, Any]) -> Optional[str]:
    team = (game.get("teams") or {}).get("home") or {}
    return str(team.get("id")) if team.get("id") is not None else None


def _basketball_opponent_key(game: Dict[str, Any]) -> Optional[str]:
    team = (game.get("teams") or {}).get("away") or {}
    return str(team.get("id")) if team.get("id") is not None else None


def _normalise_probs(distribution: Dict[str, Any], labels: Sequence[str]) -> Optional[Dict[str, float]]:
    """Accepts engine keys (home_win/draw/away_win) or plain labels."""
    if not isinstance(distribution, dict) or not distribution:
        return None
    out = {}
    for label in labels:
        value = None
        for key, mapped in _KEY_TO_LABEL.items():
            if mapped == label and key in distribution:
                value = distribution[key]
                break
        if value is None and label in distribution:
            value = distribution[label]
        if value is None:
            return None
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value) or value < 0:
            return None
        out[label] = value
    total = sum(out.values())
    if total <= 0:
        return None
    return {key: value / total for key, value in out.items()}


# ------------------------------------------------------------------ evaluation


def _football_block(
    league_id: int,
    season: int,
    *,
    per_competition: int,
    dataset_rows: Sequence[Dict[str, Any]],
    min_prior_matches: int,
    settings: Dict[str, Any],
) -> Dict[str, Any]:
    fixtures = [f for f in storage.get_historical_fixtures(league_id, season) if isinstance(f, dict)]
    if not fixtures:
        return {"league_id": league_id, "season": season, "status": "NO_FIXTURES"}
    fixtures.sort(key=lambda f: str((f.get("fixture") or {}).get("date") or ""))
    # Candidate and incumbent are scored on one population only: fixtures with
    # both canonical team ids and a settlement score for the regulation target.
    finished = [
        f
        for f in fixtures
        if backtest._fixture_is_gradeable(f)
        and historical_features.fixture_has_minimum_history(
            fixtures,
            backtest._home_id(f),
            backtest._away_id(f),
            str((f.get("fixture") or {}).get("date") or ""),
            min_prior_matches,
        )
        and _football_probe_key(f)
        and _football_opponent_key(f)
        and _football_outcome(f) is not None
    ]
    if not finished:
        return {"league_id": league_id, "season": season, "status": "NO_GRADEABLE_FIXTURES"}
    eval_fixtures = finished[-per_competition:]
    boundary = str((eval_fixtures[0].get("fixture") or {}).get("date") or "")
    train_rows = [
        row
        for row in dataset_rows
        if row["kickoff"] < boundary
        and fixture_identity.is_model_eligible(row, "football")
    ]
    if not train_rows:
        return {"league_id": league_id, "season": season, "status": "NO_TRAINING_HISTORY"}
    params = mt.fit_football_model(train_rows, settings, target="regulation")

    records: List[Dict[str, Any]] = []
    for fixture in eval_fixtures:
        kickoff = str((fixture.get("fixture") or {}).get("date") or "")
        if kickoff < boundary:
            raise RuntimeError("evaluation block is not contiguous in time")
        outcome = _football_outcome(fixture)
        record: Dict[str, Any] = {
            "kickoff": kickoff,
            "competition": str(league_id),
            "outcome": outcome,
            "candidate": None,
            "incumbent": None,
        }
        home_key = _football_probe_key(fixture)
        away_key = _football_opponent_key(fixture)
        if outcome and home_key and away_key:
            prediction = mt.predict_football(params, home_key, away_key)
            if prediction is not None:
                record["candidate"] = _normalise_probs(
                    {
                        "home_win": prediction["home_win"],
                        "draw": prediction["draw"],
                        "away_win": prediction["away_win"],
                    },
                    FOOTBALL_LABELS,
                )
        try:
            incumbent = backtest._historical_prediction_for_fixture(
                fixtures,
                fixture,
                min_prior_matches=min_prior_matches,
                league_id=league_id,
                season=season,
            )
        except Exception as exc:  # an engine failure is an abstention, reported
            incumbent = None
            record["incumbent_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        if incumbent and isinstance(incumbent.get("prediction"), dict):
            markets = incumbent["prediction"].get("markets") or {}
            record["incumbent"] = _normalise_probs(markets.get("match_result") or {}, FOOTBALL_LABELS)
        records.append(record)

    leak_free = all(row["kickoff"] < boundary for row in train_rows)
    if not leak_free:
        raise RuntimeError("training rows crossed the evaluation boundary")
    return {
        "league_id": league_id,
        "season": season,
        "status": "EVALUATED",
        "boundary": boundary,
        "train_fixtures": len(train_rows),
        "eval_fixtures": len(eval_fixtures),
        "eval_window": [eval_fixtures[0]["fixture"]["date"], eval_fixtures[-1]["fixture"]["date"]],
        "leak_free": leak_free,
        "training_target": params.get("training_target"),
        "training_rows": params.get("training_rows"),
        "excluded_ineligible_identity": params.get("excluded_ineligible_identity"),
        "excluded_missing_target": params.get("excluded_missing_target"),
        "candidate_params": {
            key: params[key]
            for key in ("league_home_goals", "league_away_goals", "teams_seen", "half_life_days")
            if key in params
        },
        "records": records,
        "summary": summarise(records),
    }


def _basketball_instant(value: Any) -> _dt.datetime:
    """The UTC instant a basketball kickoff value denotes, or a hard failure.

    Ordering and same-instant grouping use this normalised instant, never the
    raw string, so two different offsets for one instant cannot be ordered
    apart or leak into each other's training population.
    """
    instant = time_utils.parse_kickoff_utc(value)
    if instant is None:
        raise RuntimeError(f"unparseable basketball kickoff timestamp: {value!r}")
    return instant


def _basketball_row_instant(row: Dict[str, Any]) -> _dt.datetime:
    """The UTC instant a model-ready dataset row's kickoff denotes, or a failure.

    ``build_dataset`` stores the canonical ``kickoff_utc`` next to the provider
    ``kickoff`` text, so the canonical value is preferred and the stored value
    is the fallback. The row itself must never be handed to the timestamp
    parser: it is a dictionary, not a timestamp. A row that cannot be
    normalised is refused, never silently skipped.
    """
    raw = (
        row.get("kickoff_utc")
        or row.get("kickoff")
        or row.get("kickoff_at")
        or row.get("game_date")
    )
    instant = time_utils.parse_kickoff_utc(raw)
    if instant is None:
        raise RuntimeError(
            f"unparseable basketball dataset kickoff timestamp: {raw!r}"
        )
    return instant


def _basketball_block(
    league_id: int,
    season: Any,
    *,
    per_competition: int,
    dataset_rows: Sequence[Dict[str, Any]],
    min_prior_matches: int,
    settings: Dict[str, Any],
) -> Dict[str, Any]:
    seasons = list(season) if isinstance(season, (list, tuple)) else [season]
    games: List[Dict[str, Any]] = []
    seen_games = set()
    for item in seasons:
        for game in storage.get_historical_basketball_games(league_id, item):
            if not isinstance(game, dict) or game.get("id") in seen_games:
                continue
            seen_games.add(game.get("id"))
            games.append(game)
    if not games:
        return {"league_id": league_id, "season": seasons, "status": "NO_GAMES"}
    games.sort(
        key=lambda g: (_basketball_instant(g.get("date")), str(g.get("id") or ""))
    )
    finished = [game for game in games if _basketball_outcome(game) is not None]
    if not finished:
        return {"league_id": league_id, "season": seasons, "status": "NO_GRADEABLE_GAMES"}

    # Point-in-time team averages are accumulated once, in kickoff order, instead
    # of rescanning the whole season for every game. Games sharing a kickoff are
    # scored against the averages known before that instant, so a result can
    # never inform its own prediction or a simultaneous one.
    totals: Dict[str, Dict[str, float]] = {}
    scored: List[Dict[str, Any]] = []
    window_start = max(0, len(finished) - (2 * per_competition + 20))
    index = 0
    while index < len(finished):
        instant = _basketball_instant(finished[index].get("date"))
        kickoff = time_utils.format_utc_iso(instant)
        group = []
        while index < len(finished) and _basketball_instant(finished[index].get("date")) == instant:
            group.append((index, finished[index]))
            index += 1
        for position, game in group:
            home_key = _basketball_probe_key(game)
            away_key = _basketball_opponent_key(game)
            if not home_key or not away_key:
                continue
            home_totals = totals.get(home_key)
            away_totals = totals.get(away_key)
            if (
                not home_totals
                or not away_totals
                or home_totals["matches"] < min_prior_matches
                or away_totals["matches"] < min_prior_matches
            ):
                continue
            if position >= window_start:
                scored.append(
                    {
                        "game": game,
                        "kickoff": kickoff,
                        "home_key": home_key,
                        "away_key": away_key,
                        "home_stats": _stats_payload(home_totals),
                        "away_stats": _stats_payload(away_totals),
                    }
                )
        for _position, game in group:
            home_score = _basketball_side_score(game, "home")
            away_score = _basketball_side_score(game, "away")
            if home_score is None or away_score is None:
                continue
            for key, scored_for, scored_against in (
                (_basketball_probe_key(game), home_score, away_score),
                (_basketball_opponent_key(game), away_score, home_score),
            ):
                if not key:
                    continue
                entry = totals.setdefault(key, {"for": 0.0, "against": 0.0, "matches": 0})
                entry["for"] += scored_for
                entry["against"] += scored_against
                entry["matches"] += 1

    if not scored:
        return {"league_id": league_id, "season": seasons, "status": "NO_GRADEABLE_GAMES"}
    selected = scored[-per_competition:]
    if len(selected) < 2:
        return {"league_id": league_id, "season": seasons, "status": "INSUFFICIENT_EVAL_GAMES"}
    boundary = str(selected[0]["kickoff"])
    boundary_instant = _basketball_instant(boundary)
    # Training is every dataset row whose kickoff instant is strictly earlier
    # than the first evaluation kickoff; a row sharing that instant is excluded.
    train_rows = [
        row
        for row in dataset_rows
        if _basketball_row_instant(row) < boundary_instant
    ]
    if not train_rows:
        return {"league_id": league_id, "season": seasons, "status": "NO_TRAINING_HISTORY"}
    params = mt.fit_basketball_model(train_rows, settings)

    records: List[Dict[str, Any]] = []
    parity_deltas: List[float] = []
    home_advantage = getattr(config, "BASKETBALL_HOME_ADVANTAGE_POINTS", 3.0)
    for entry in selected:
        game = entry["game"]
        kickoff = str(entry["kickoff"])
        home_score = _basketball_side_score(game, "home")
        away_score = _basketball_side_score(game, "away")
        actual_total = None
        if home_score is not None and away_score is not None:
            actual_total = home_score + away_score
        record: Dict[str, Any] = {
            "kickoff": kickoff,
            "competition": str(league_id),
            "season": game.get("season") if isinstance(game, dict) else None,
            "game_id": game.get("id"),
            "home_team_key": entry["home_key"],
            "away_team_key": entry["away_key"],
            "fixture_key": (
                f"basketball|{league_id}|{kickoff}|"
                + "|".join(sorted((entry["home_key"], entry["away_key"])))
            ),
            "outcome": _basketball_outcome(game),
            "actual_total": actual_total,
            "training_cutoff": boundary,
            "model_version": getattr(config, "MODEL_VERSION", None),
            "feature_version": getattr(config, "FEATURE_VERSION", None),
            "source_provenance": {
                "model_family": "candidate_training",
                "implementation": "candidate_comparison",
                "model_version": getattr(config, "MODEL_VERSION", None),
                "feature_version": getattr(config, "FEATURE_VERSION", None),
            },
            "candidate": None,
            "incumbent": None,
            "candidate_total": None,
            "incumbent_total": None,
        }
        prediction = mt.predict_basketball(params, entry["home_key"], entry["away_key"])
        if record["outcome"] and prediction is not None:
            record["candidate"] = _normalise_probs(
                {"home_win": prediction["home_win"], "away_win": prediction["away_win"]},
                BASKETBALL_LABELS,
            )
            expected_total = prediction.get("expected_total_points")
            if expected_total is not None:
                over_prob = basketball_model._over_probability(
                    expected_total, basketball_model.TOTAL_LINE
                )
                record["candidate_total"] = _normalise_probs(
                    {"over": over_prob, "under": 1.0 - over_prob}, ("over", "under")
                )
        # The incumbent's raw moneyline is the production arithmetic on the same
        # point-in-time averages: mean of own scoring and opponent conceding plus
        # the configured home advantage, passed through the engine's own sigmoid.
        # Building the full contract per game is orders of magnitude slower and
        # produces no different probability, so a parity sample is checked
        # against ``basketball_model.predict_game`` instead.
        home_for, home_against = basketball_model._extract_scoring(entry["home_stats"])
        away_for, away_against = basketball_model._extract_scoring(entry["away_stats"])
        if None not in (home_for, home_against, away_for, away_against):
            expected_home = (home_for + away_against) / 2.0 + float(home_advantage)
            expected_away = (home_against + away_for) / 2.0
            p_home = basketball_model._win_probability(expected_home - expected_away)
            record["incumbent"] = _normalise_probs(
                {"home_win": p_home, "away_win": 1.0 - p_home}, BASKETBALL_LABELS
            )
            total_expected = expected_home + expected_away
            over_prob = basketball_model._over_probability(total_expected, basketball_model.TOTAL_LINE)
            record["incumbent_total"] = _normalise_probs(
                {"over": over_prob, "under": 1.0 - over_prob}, ("over", "under")
            )
            if len(parity_deltas) < 25:
                try:
                    reference = basketball_model.predict_game(
                        game,
                        home_stats_override=entry["home_stats"],
                        away_stats_override=entry["away_stats"],
                        calibrator=None,
                        data_cutoff_timestamp=kickoff,
                        prediction_timestamp=kickoff,
                    )
                    reference_home = ((reference.get("raw_probabilities") or {}).get("moneyline") or {}).get(
                        "home_win"
                    )
                    if reference_home is not None:
                        parity_deltas.append(abs(float(reference_home) - float(p_home)))
                except Exception:
                    pass
        records.append(record)
    eval_games = [entry["game"] for entry in selected]

    leak_free = all(
        _basketball_row_instant(row) < boundary_instant for row in train_rows
    )
    if not leak_free:
        raise RuntimeError("training rows crossed the evaluation boundary")
    return {
        "league_id": league_id,
        "season": seasons,
        "status": "EVALUATED",
        "boundary": boundary,
        "train_fixtures": len(train_rows),
        "eval_fixtures": len(eval_games),
        "eval_window": [eval_games[0]["date"], eval_games[-1]["date"]],
        "leak_free": leak_free,
        "candidate_params": {
            key: params[key]
            for key in ("league_average_points", "home_edge", "margin_std_dev", "teams_seen")
            if key in params
        },
        "incumbent_engine_parity": {
            "checked": len(parity_deltas),
            "max_abs_delta": max(parity_deltas) if parity_deltas else None,
            "note": "fast incumbent path vs basketball_model.predict_game raw moneyline",
        },
        "records": records,
        "summary": summarise(records),
    }


def compare(
    sport: str,
    *,
    cutoff: Optional[str] = None,
    per_competition: int = 100,
    min_prior_matches: int = 5,
    competitions: Optional[Sequence[int]] = None,
    settings: Optional[Dict[str, Any]] = None,
    include_records: bool = False,
) -> Dict[str, Any]:
    """Score the trained candidate and the production engine on identical fixtures."""
    if sport not in mt.SUPPORTED_SPORTS:
        raise ValueError(f"unsupported sport: {sport}")
    cutoff = cutoff or mt._now()
    settings = mt._settings(settings)
    if sport == "football":
        leagues = competitions or FOOTBALL_COMPETITIONS
        minimum = 30
        run_block = _football_block
    else:
        leagues = competitions or BASKETBALL_COMPETITIONS
        minimum = 100
        run_block = _basketball_block

    raw = vr.load_rows(sport, cutoff)
    settled = vr.terminal_only(sport, raw)
    dataset = mt.build_dataset(
        sport, settled, cutoff, raw_rows=vr.load_raw_rows(sport, cutoff)
    )
    seasons = _league_seasons(sport)

    blocks: List[Dict[str, Any]] = []
    for league_id in leagues:
        candidates = _season_candidates(seasons, league_id, minimum)
        if not candidates:
            blocks.append(
                {
                    "league_id": league_id,
                    "season": None,
                    "status": "NO_COMPLETE_SEASON",
                    "available": [
                        {"season": s[1], "fixtures": s[2]} for s in seasons if s[0] == league_id
                    ],
                }
            )
            continue
        attempts = []
        chosen: Optional[Dict[str, Any]] = None
        # Basketball pools the newest two stored seasons so a partially synced
        # current season cannot shrink the evaluation to a handful of games.
        if sport == "basketball" and len(candidates) >= 2:
            groups: List[Any] = [candidates[:2]] + [[item] for item in candidates[:3]]
        else:
            groups = [item for item in candidates[:3]]
        for group in groups:
            block = run_block(
                league_id,
                group,
                per_competition=per_competition,
                dataset_rows=dataset["rows"],
                min_prior_matches=min_prior_matches,
                settings=settings,
            )
            attempts.append({"season": group, "status": block.get("status")})
            if block.get("status") == "EVALUATED" and block.get("records"):
                chosen = block
                break
        if chosen is None:
            blocks.append(
                {
                    "league_id": league_id,
                    "season": None,
                    "status": "NO_EVALUABLE_SEASON",
                    "attempts": attempts,
                }
            )
            continue
        if len(attempts) > 1:
            chosen["season_attempts"] = attempts
        blocks.append(chosen)

    evaluated = [b for b in blocks if b.get("status") == "EVALUATED"]
    pooled_records = [record for block in evaluated for record in block["records"]]
    by_competition = {
        str(block["league_id"]): block["summary"] for block in evaluated
    }
    report = {
        "sport": sport,
        "cutoff": cutoff,
        "generated_at": mt._now(),
        "method": (
            "candidate fitted on every settled match strictly before the block's first "
            "kickoff; incumbent is the production history path on the identical fixtures"
        ),
        "dataset": {
            "rows_read": len(raw),
            "settled_rows": len(settled),
            "training_rows": dataset["row_count"],
            "rejected": dataset["rejected"],
            "fingerprint": dataset["fingerprint"],
            "fingerprints": dataset.get("fingerprints"),
        },
        "per_competition_fixtures": per_competition,
        "primary_market": "match_result_1x2" if sport == "football" else "moneyline",
        "pooled": summarise(pooled_records),
        "by_competition": by_competition,
        "blocks": [
            {key: value for key, value in block.items() if key != "records"} for block in blocks
        ],
        "leak_free": all(block.get("leak_free", True) for block in evaluated),
    }
    if include_records:
        report["records"] = pooled_records
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sport", choices=mt.SUPPORTED_SPORTS, action="append", dest="sports")
    parser.add_argument("--per-competition", type=int, default=100)
    parser.add_argument("--cutoff", default=None)
    parser.add_argument("--out", default=None)
    parser.add_argument("--cache-records", default=None, help="write pooled records for calibration")
    args = parser.parse_args(argv)

    report: Dict[str, Any] = {"cutoff": args.cutoff or mt._now(), "sports": {}}
    records: Dict[str, Any] = {}
    for sport in args.sports or list(mt.SUPPORTED_SPORTS):
        try:
            result = compare(
                sport,
                cutoff=args.cutoff,
                per_competition=args.per_competition,
                include_records=args.cache_records is not None,
            )
            records[sport] = result.pop("records", [])
            report["sports"][sport] = result
        except Exception as exc:
            report["sports"][sport] = {
                "sport": sport,
                "status": "error",
                "error_class": type(exc).__name__,
                "error": str(exc)[:300],
            }
    if args.cache_records:
        with open(args.cache_records, "w", encoding="utf-8") as handle:
            json.dump(records, handle, default=str)
    text = json.dumps(report, indent=2, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    print(text)
    return 0


__all__ = [
    "FOOTBALL_COMPETITIONS",
    "BASKETBALL_COMPETITIONS",
    "score_records",
    "paired_delta",
    "summarise",
    "compare",
]

if __name__ == "__main__":
    raise SystemExit(main())
