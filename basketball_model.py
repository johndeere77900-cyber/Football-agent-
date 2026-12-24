"""
Basketball prediction model.

Uses team scoring/allowance statistics to estimate expected points and
derive moneyline and total-points probabilities.

Pipeline:
DATA → VALIDATION → POINT-IN-TIME FEATURES → MODEL → RAW PROBABILITIES → PROBABILITY VALIDATION → CALIBRATION → MARKET PROBABILITIES → ODDS / IMPLIED PROBABILITY → EDGE / EV → UNCERTAINTY → QUALITY GATE → SIGNAL / PASS → PERSISTENCE
"""

import datetime as dt
import math
from typing import Any, Dict, Optional

import calibration
import config
import confidence
import market_analysis
import prediction_contract
import probability_validation
import quality_gate
import uncertainty


MARGIN_STD_DEV = 12.0
TOTAL_STD_DEV = 15.0
TOTAL_LINE = 224.5

# ``predict_game`` normally resolves the currently active artefact itself. A
# historical replay must instead state the as-of artefact explicitly, including
# the deliberate choice of the built-in fallback (``None``). This sentinel keeps
# the live behaviour unchanged for every existing caller.
_AUTO_ARTIFACT = object()

# In-play model. The pre-match scoring expectations are conditioned on the
# observed score and the time actually left, so a LIVE prediction is a genuine
# recalculation from the current game state rather than a relabelled pre-match
# view. Version identifiers are persisted with every live snapshot.
LIVE_MODEL_VERSION = "basketball.live.v1"
LIVE_FEATURE_VERSION = "basketball.live.features.v1"
QUARTER_SECONDS = 12 * 60
REGULATION_PERIODS = 4
REGULATION_SECONDS = QUARTER_SECONDS * REGULATION_PERIODS
OVERTIME_SECONDS = 5 * 60
# A normal approximation cannot represent the discrete 1/2/3-point swing of a
# single possession, so late-game (and overtime) uncertainty never collapses
# below one possession's worth of margin and total points.
MARGIN_SD_FLOOR = 3.0
TOTAL_SD_FLOOR = 4.0
# Live scoring pace is only trusted gradually: the weight ramps with the share
# of the game observed and is capped, and an implausible extrapolation is
# ignored entirely instead of being allowed to dominate the prediction.
LIVE_MAX_PACE_WEIGHT = 0.35
LIVE_PACE_MIN_RATIO = 0.5
LIVE_PACE_MAX_RATIO = 2.0


def _valid_number(value):
    if isinstance(value, bool):
        return False

    try:
        value = float(value)
    except (TypeError, ValueError):
        return False

    return math.isfinite(value)


def _extract_scoring(stats):
    if not isinstance(stats, dict):
        return None, None

    try:
        points_for = stats["points"]["for"]["average"]["all"]
        points_against = stats["points"]["against"]["average"]["all"]
    except (KeyError, TypeError, AttributeError):
        return None, None

    if not _valid_number(points_for) or not _valid_number(points_against):
        return None, None

    points_for = float(points_for)
    points_against = float(points_against)

    if points_for < 0 or points_against < 0:
        return None, None

    return points_for, points_against


def _validate_probability(value):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0.0 <= float(value) <= 1.0
    ):
        raise ValueError("Probability must be a finite number between 0 and 1.")

    return float(value)


def _win_probability(point_diff, std_dev=None):
    if not _valid_number(point_diff):
        raise ValueError("point_diff must be a finite number.")

    if std_dev is None:
        std_dev = MARGIN_STD_DEV
    if not _valid_number(std_dev) or float(std_dev) <= 0:
        raise ValueError("std_dev must be a positive finite number.")

    probability = 0.5 * (
        1 + math.erf(float(point_diff) / (float(std_dev) * math.sqrt(2)))
    )

    return _validate_probability(probability)


def _over_probability(expected_total, line, std_dev=None):
    if not _valid_number(expected_total):
        raise ValueError("expected_total must be a finite number.")

    if not _valid_number(line):
        raise ValueError("line must be a finite number.")

    if std_dev is None:
        std_dev = TOTAL_STD_DEV
    if not _valid_number(std_dev) or float(std_dev) <= 0:
        raise ValueError("std_dev must be a positive finite number.")

    diff = float(expected_total) - float(line)

    probability = 0.5 * (
        1 + math.erf(diff / (float(std_dev) * math.sqrt(2)))
    )

    return _validate_probability(probability)


def parse_clock_seconds(clock):
    """Parse a basketball period clock ("6:17", "0:04.5", "5.8") into seconds.

    Returns None for anything that cannot be trusted. The value is floored so
    the remaining time is never over-estimated. ESPN reports the last minute of
    a period as bare seconds ("5.8", "0.0") rather than "0:05.8", and a period
    clock never exceeds one minute, so a bare number in that range is seconds;
    a larger bare number is ambiguous and refused.
    """
    if clock is None or isinstance(clock, bool):
        return None
    if isinstance(clock, (int, float)):
        value = float(clock)
        if not math.isfinite(value) or value < 0 or value > QUARTER_SECONDS:
            return None
        return int(value)
    text = str(clock).strip()
    if not text:
        return None
    if ":" not in text:
        try:
            seconds_only = float(text)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(seconds_only) or not 0 <= seconds_only <= 60:
            return None
        return int(seconds_only)
    minutes_text, _, seconds_text = text.partition(":")
    try:
        minutes = int(minutes_text)
        seconds = float(seconds_text)
    except (TypeError, ValueError):
        return None
    if minutes < 0 or seconds < 0 or seconds >= 60:
        return None
    return int(minutes * 60 + seconds)


def live_remaining(period, clock_seconds):
    """Remaining game time from a period and its clock.

    ``remaining_seconds`` is the time left before the game can end if no
    further overtime is required. Regulation and overtime are distinguished so
    a caller never has to infer one from the other.
    """
    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        return None
    if isinstance(clock_seconds, bool) or not isinstance(clock_seconds, int) or clock_seconds < 0:
        return None
    if period <= REGULATION_PERIODS:
        if clock_seconds > QUARTER_SECONDS:
            return None
        return {
            "period": period,
            "overtime": False,
            "period_seconds_remaining": clock_seconds,
            "remaining_seconds": (REGULATION_PERIODS - period) * QUARTER_SECONDS + clock_seconds,
        }
    if clock_seconds > OVERTIME_SECONDS:
        return None
    return {
        "period": period,
        "overtime": True,
        "period_seconds_remaining": clock_seconds,
        "remaining_seconds": clock_seconds,
    }


def _live_insufficient(game, reason, live_state=None):
    teams = game.get("teams") or {}
    league = game.get("league") or {}
    return {
        "sport": "basketball",
        "fixture_id": game.get("id"),
        "home_team": (teams.get("home") or {}).get("name"),
        "away_team": (teams.get("away") or {}).get("name"),
        "league": league.get("name", "NBA"),
        "is_live": False,
        "prediction_context": "LIVE",
        "insufficient_data": True,
        "reason": reason,
        "markets": {},
        "live_state": live_state,
        "model_version": LIVE_MODEL_VERSION,
        "feature_version": LIVE_FEATURE_VERSION,
    }


def predict_live_game(
    game: Dict[str, Any],
    live_state: Dict[str, Any],
    home_stats_override: Optional[Dict[str, Any]] = None,
    away_stats_override: Optional[Dict[str, Any]] = None,
    calibrator: Optional[Any] = None,
    pre_match_prediction: Optional[Dict[str, Any]] = None,
    prediction_timestamp: Optional[str] = None,
) -> Dict[str, Any]:
    """Genuine basketball in-play prediction from the current game state.

    The pre-match expected scoring is converted to a regulation-time scoring
    rate, scaled to the time actually remaining (with a bounded,
    observation-weighted pace adjustment inside regulation), added to the
    current score, and converted to win/total probabilities with a variance
    that shrinks with the remaining time. Overtime is extrapolated from that
    scoring rate over the overtime clock, never from a fraction of the
    full-regulation total. Nothing about the final result is used, and no input
    is invented: an unusable clock, a missing score or unavailable pre-match
    expectations refuse the prediction instead.
    """
    if not isinstance(game, dict):
        raise ValueError("game must be a dictionary.")
    if not isinstance(live_state, dict):
        raise ValueError("live_state must be a dictionary.")

    home_score = live_state.get("home_score")
    away_score = live_state.get("away_score")
    for value in (home_score, away_score):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("live_state requires non-negative integer home_score and away_score.")

    status = str(live_state.get("status") or "").strip().upper()
    if status in ("FT", "AOT", "PST", "CANC", "ABD"):
        raise ValueError(f"live_state is not an in-play game state ({status}).")

    timing = live_remaining(live_state.get("period"), live_state.get("clock_seconds"))
    if timing is None:
        raise ValueError("live_state has an unknown or invalid period/clock.")
    if timing["remaining_seconds"] <= 0:
        raise ValueError("live_state has no remaining game time.")

    kickoff = live_state.get("kickoff_at") or game.get("date")
    if prediction_timestamp is None:
        prediction_timestamp = live_state.get("observed_at") or dt.datetime.now(dt.timezone.utc).isoformat()

    if pre_match_prediction is None:
        pre_match_prediction = predict_game(
            game,
            home_stats_override=home_stats_override,
            away_stats_override=away_stats_override,
            calibrator=calibrator,
            data_cutoff_timestamp=kickoff,
            prediction_timestamp=kickoff,
        )

    if not isinstance(pre_match_prediction, dict) or pre_match_prediction.get("insufficient_data"):
        reason = (pre_match_prediction or {}).get("reason") if isinstance(pre_match_prediction, dict) else None
        return _live_insufficient(
            game,
            f"Pre-match expectations unavailable for live conditioning: {reason or 'unknown reason'}",
            live_state,
        )

    expected = ((pre_match_prediction.get("markets") or {}).get("expected_points")) or {}
    home_full = expected.get("home")
    away_full = expected.get("away")
    if not _valid_number(home_full) or not _valid_number(away_full):
        return _live_insufficient(
            game, "Pre-match expected points missing from the model output.", live_state
        )
    home_full = float(home_full)
    away_full = float(away_full)
    if home_full < 0 or away_full < 0:
        return _live_insufficient(game, "Pre-match expected points are not valid.", live_state)

    # Remaining scoring is a rate x time calculation on a regulation-time
    # basis (expected points per regulation second). Overtime is NOT a fraction
    # of the full-regulation expected score: a five-minute overtime is about a
    # ninth of a 48-minute game, so scaling the whole game's points by the
    # overtime clock would forecast a full game's worth of scoring in five
    # minutes. Every overtime period (including the second and beyond) resets
    # to its own clock and is extrapolated from the same scoring rate.
    remaining_seconds = timing["remaining_seconds"]
    remaining_fraction = min(1.0, remaining_seconds / REGULATION_SECONDS)
    if timing["overtime"]:
        overtime_index = timing["period"] - REGULATION_PERIODS - 1
        elapsed_seconds = (
            REGULATION_SECONDS
            + overtime_index * OVERTIME_SECONDS
            + (OVERTIME_SECONDS - timing["period_seconds_remaining"])
        )
    else:
        elapsed_seconds = (
            (REGULATION_PERIODS - timing["period"]) * QUARTER_SECONDS
            + (QUARTER_SECONDS - timing["period_seconds_remaining"])
        )
    elapsed_fraction = elapsed_seconds / REGULATION_SECONDS

    expected_full_total = home_full + away_full
    current_total = home_score + away_score
    pace_factor = 1.0
    pace_applied = False
    if (
        not timing["overtime"]
        and 0 < elapsed_fraction < 1
        and expected_full_total > 0
        and current_total > 0
    ):
        live_pace_total = current_total / elapsed_fraction
        ratio = live_pace_total / expected_full_total
        if LIVE_PACE_MIN_RATIO <= ratio <= LIVE_PACE_MAX_RATIO:
            pace_factor = 1.0 + (ratio - 1.0) * min(LIVE_MAX_PACE_WEIGHT, elapsed_fraction)
            pace_applied = True

    expected_remaining_home = home_full * remaining_fraction * pace_factor
    expected_remaining_away = away_full * remaining_fraction * pace_factor
    expected_final_home = home_score + expected_remaining_home
    expected_final_away = away_score + expected_remaining_away

    # Scoring variance is proportional to the play time left (regulation and
    # overtime alike), with a discrete-possession floor so that a leading team
    # late in the game is never reported as a near-certainty.
    margin_sd = max(MARGIN_STD_DEV * math.sqrt(remaining_fraction), MARGIN_SD_FLOOR)
    total_sd = max(TOTAL_STD_DEV * math.sqrt(remaining_fraction), TOTAL_SD_FLOOR)

    diff = expected_final_home - expected_final_away
    p_home = _win_probability(diff, std_dev=margin_sd)
    p_away = _validate_probability(1.0 - p_home)
    total_expected = expected_final_home + expected_final_away
    over_prob = _over_probability(total_expected, TOTAL_LINE, std_dev=total_sd)
    under_prob = _validate_probability(1.0 - over_prob)

    raw_markets = {
        "expected_points": {
            "home": round(expected_final_home, 1),
            "away": round(expected_final_away, 1),
        },
        "moneyline": {"home_win": p_home, "away_win": p_away},
        "total_points": {
            "line": TOTAL_LINE,
            "expected_total": round(total_expected, 1),
            "over": over_prob,
            "under": under_prob,
        },
    }
    validated_markets = probability_validation.validate_all_probabilities(
        raw_markets, sport="basketball"
    )

    teams = game.get("teams") or {}
    home_team = teams.get("home") or {}
    away_team = teams.get("away") or {}
    league = game.get("league") or {}
    league_id = league.get("id", 12)
    season = league.get("season", 2024)

    pre_inputs = pre_match_prediction.get("model_inputs") or {}
    sample_counts = pre_inputs.get("historical_sample_count") or {}
    samples = min(
        int(sample_counts.get("home") or 0), int(sample_counts.get("away") or 0)
    )

    lives = {
        "status": status,
        "period": timing["period"],
        "overtime": timing["overtime"],
        "clock_seconds": timing["period_seconds_remaining"],
        "remaining_seconds": remaining_seconds,
        "remaining_game_fraction": round(remaining_fraction, 4),
        "elapsed_seconds": elapsed_seconds,
        "regulation_seconds": REGULATION_SECONDS,
        "home_score": home_score,
        "away_score": away_score,
        "score_differential": home_score - away_score,
        "observed_at": live_state.get("observed_at") or prediction_timestamp,
    }

    live_inputs = {
        "model_version": LIVE_MODEL_VERSION,
        "feature_version": LIVE_FEATURE_VERSION,
        "calibration_version": getattr(config, "CALIBRATION_VERSION", None),
        "prediction_timestamp": prediction_timestamp,
        "game_state_timestamp": lives["observed_at"],
        "data_cutoff_timestamp": kickoff,
        "live_state": lives,
        "pre_match_expectations": {
            "expected_home": round(home_full, 2),
            "expected_away": round(away_full, 2),
            "expected_total": round(expected_full_total, 2),
            "source": "basketball_model.predict_game",
        },
        "expected_remaining_points": {
            "home": round(expected_remaining_home, 2),
            "away": round(expected_remaining_away, 2),
        },
        "scoring_basis": {
            "method": "regulation_points_per_second",
            "regulation_seconds": REGULATION_SECONDS,
            "overtime_seconds": OVERTIME_SECONDS,
            "remaining_fraction": round(remaining_fraction, 4),
            "elapsed_fraction": round(elapsed_fraction, 4),
            "overtime_uses_rate_not_full_game": True,
        },
        "probability_basis": {
            "distribution": "normal_approximation",
            "margin_std_dev": round(margin_sd, 4),
            "total_std_dev": round(total_sd, 4),
            "variance_scales_with_remaining_time": True,
        },
        "pace": {
            "factor": round(pace_factor, 4),
            "applied": pace_applied,
            "weight_cap": LIVE_MAX_PACE_WEIGHT,
        },
        "historical_sample_count": {
            "home": int(sample_counts.get("home") or 0),
            "away": int(sample_counts.get("away") or 0),
        },
        "input_completeness": 1.0,
        "provenance": {
            "provider": (game.get("provider_provenance") or {}).get("provider"),
            "game_payload_retrieved_at": game.get("retrieved_at"),
            "pre_match_prediction_timestamp": pre_match_prediction.get("prediction_timestamp")
            or pre_match_prediction.get("data_cutoff_timestamp"),
        },
    }

    unc_info = uncertainty.calculate_uncertainty(
        feature_coverage=1.0 if samples >= getattr(config, "MIN_HISTORICAL_SAMPLE", 5) else (samples / 5.0),
        sample_count=samples,
        top_probability=max(p_home, p_away),
        calibration_status="UNAVAILABLE",
        odds_status="MISSING",
        is_live=True,
    )
    gate_res = quality_gate.evaluate_quality_gate(
        uncertainty_info=unc_info,
        probability_valid=True,
        odds_status="MISSING",
        calibration_status="UNAVAILABLE",
    )

    contract = prediction_contract.build_prediction_contract(
        sport="basketball",
        fixture_id=game.get("id"),
        league_id=league_id,
        season=season,
        raw_markets=validated_markets,
        calibrated_markets={},
        calibration_metadata={
            "calibration_version": getattr(config, "CALIBRATION_VERSION", "v3.0.0"),
            "calibration_method": "NONE",
            "calibration_status": "UNAVAILABLE",
            "calibration_dataset_identity": f"basketball_{league_id}_{season}",
            "calibration_cutoff_timestamp": prediction_timestamp,
        },
        market_analysis={},
        uncertainty_info=unc_info,
        quality_gate_result=gate_res,
        data_cutoff_timestamp=prediction_timestamp,
        prediction_timestamp=prediction_timestamp,
        home_team=home_team.get("name"),
        away_team=away_team.get("name"),
        league_name=league.get("name", "NBA"),
        additional_metadata={
            "is_live": True,
            "live_state": lives,
            "model_version": LIVE_MODEL_VERSION,
            "feature_version": LIVE_FEATURE_VERSION,
        },
    )
    contract["is_live"] = True
    contract["prediction_context"] = "LIVE"
    contract["model_version"] = LIVE_MODEL_VERSION
    contract["feature_version"] = LIVE_FEATURE_VERSION
    contract["live_state"] = lives
    contract["model_inputs"] = live_inputs
    active_moneyline = contract.get("markets", {}).get("moneyline", raw_markets["moneyline"])
    contract.setdefault(
        "confidence",
        confidence.confidence_flag(active_moneyline, calibration_status="UNAVAILABLE"),
    )
    contract.setdefault(
        "safest", confidence.safest_pick(build_basketball_safest_candidates(validated_markets))
    )
    return contract


def build_basketball_safest_candidates(markets):
    if not isinstance(markets, dict):
        raise ValueError("markets must be a dictionary.")

    moneyline = markets.get("moneyline")
    total_points = markets.get("total_points")

    if not isinstance(moneyline, dict):
        raise ValueError("moneyline market is missing.")

    if not isinstance(total_points, dict):
        raise ValueError("total_points market is missing.")

    candidates = [
        ("Home Win", _validate_probability(moneyline["home_win"])),
        ("Away Win", _validate_probability(moneyline["away_win"])),
        (f"Over {total_points['line']} Points", _validate_probability(total_points["over"])),
        (f"Under {total_points['line']} Points", _validate_probability(total_points["under"])),
    ]

    return candidates


def _insufficient_prediction(game, reason):
    teams = game.get("teams", {})
    home_team = teams.get("home", {})
    away_team = teams.get("away", {})
    league = game.get("league", {})

    now_ts = None
    if isinstance(game, dict):
        now_ts = game.get("date")

    unc_info = uncertainty.calculate_uncertainty(
        feature_coverage=0.0,
        sample_count=0,
        top_probability=0.0,
    )

    gate_res = quality_gate.evaluate_quality_gate(
        uncertainty_info=unc_info,
        probability_valid=False,
        model_error=True,
    )

    contract = prediction_contract.build_prediction_contract(
        sport="basketball",
        fixture_id=game.get("id"),
        league_id=league.get("id", 12),
        season=league.get("season", 2024),
        raw_markets={},
        calibrated_markets={},
        calibration_metadata={
            "calibration_version": getattr(config, "CALIBRATION_VERSION", "v3.0.0"),
            "calibration_method": "NONE",
            "calibration_status": "UNAVAILABLE",
        },
        market_analysis={},
        uncertainty_info=unc_info,
        quality_gate_result=gate_res,
        data_cutoff_timestamp=now_ts,
        home_team=home_team.get("name"),
        away_team=away_team.get("name"),
        league_name=league.get("name", "NBA"),
    )

    contract["insufficient_data"] = True
    contract["reason"] = reason
    contract["confidence"] = None
    contract["safest"] = None
    return contract


def predict_game(
    game: Dict[str, Any],
    home_stats_override: Optional[Dict[str, Any]] = None,
    away_stats_override: Optional[Dict[str, Any]] = None,
    calibrator: Optional[Any] = None,
    odds_data: Optional[Dict[str, Any]] = None,
    odds_timestamp: Optional[str] = None,
    data_cutoff_timestamp: Optional[str] = None,
    prediction_timestamp: Optional[str] = None,
    model_artifact: Any = _AUTO_ARTIFACT,
    total_line: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Authoritative basketball prediction path through Phase 3 pipeline.

    ``model_artifact`` is optional and exists for point-in-time historical
    replay. Left at its sentinel, the live behaviour is unchanged: the active
    artefact is loaded and used when it covers both teams. Given an explicit
    artefact, only that artefact is considered. Given ``None``, the built-in
    feature model is used on purpose and no registry lookup happens.

    ``total_line`` is optional and exists so a replay can predict and settle on
    the exact same line. Left as ``None`` the live default ``TOTAL_LINE`` is
    used unchanged. An explicit line is validated and used for the over/under
    probability, the returned market and the recorded model inputs; it never
    falls back to the constant.
    """
    if not isinstance(game, dict):
        raise ValueError("game must be a dictionary.")

    teams = game.get("teams")
    if not isinstance(teams, dict):
        raise ValueError("game is missing teams.")

    home_team = teams.get("home")
    away_team = teams.get("away")
    if not isinstance(home_team, dict) or not isinstance(away_team, dict):
        raise ValueError("game is missing the home or away team.")

    league = game.get("league")
    if not isinstance(league, dict):
        raise ValueError("game is missing league information.")

    league_id = league.get("id")
    season = league.get("season")
    home_id = home_team.get("id")
    away_id = away_team.get("id")

    if isinstance(home_id, bool) or not isinstance(home_id, int) or home_id <= 0:
        raise ValueError("Invalid home team ID.")
    if isinstance(away_id, bool) or not isinstance(away_id, int) or away_id <= 0:
        raise ValueError("Invalid away team ID.")
    if isinstance(league_id, bool) or not isinstance(league_id, int) or league_id <= 0:
        raise ValueError("Invalid league ID.")
    if isinstance(season, bool) or not isinstance(season, int) or season <= 0:
        raise ValueError("Invalid season.")

    # One line for the whole prediction: probability, returned market and the
    # recorded inputs must all point at the same number. An explicit line is
    # never replaced by the global constant.
    if total_line is None:
        line = TOTAL_LINE
    else:
        if not _valid_number(total_line) or float(total_line) <= 0:
            raise ValueError("total_line must be a positive finite number.")
        line = float(total_line)

    _home_source = "provider"
    _away_source = "provider"

    if home_stats_override is not None and away_stats_override is not None:
        home_stats = home_stats_override
        away_stats = away_stats_override
        _home_source = _away_source = "override"
    else:
        import storage
        import historical_basketball_features
        cutoff_date = data_cutoff_timestamp or game.get("date")
        db_games = storage.get_historical_basketball_games(league_id, season)
        min_matches = getattr(config, "MIN_HISTORICAL_SAMPLE", 5)
        reconstructed = None
        if db_games and cutoff_date and historical_basketball_features.game_has_minimum_history(
            db_games, home_id, away_id, cutoff_date, minimum_matches=min_matches
        ):
            h_reconstructed = historical_basketball_features.reconstruct_basketball_team_stats(db_games, home_id, cutoff_date)
            a_reconstructed = historical_basketball_features.reconstruct_basketball_team_stats(db_games, away_id, cutoff_date)
            if h_reconstructed is not None and a_reconstructed is not None:
                reconstructed = (h_reconstructed, a_reconstructed)
        if reconstructed is None:
            # API-Basketball is retired from active acquisition, so stored history
            # is the only source here. A caller with no override and no stored
            # sample gets an explicit insufficiency, never a retired-provider call.
            return _insufficient_prediction(
                game,
                "No stored basketball history for this game and no provider statistics were "
                "supplied (API-Basketball is retired from active acquisition).",
            )
        home_stats, away_stats = reconstructed
        _home_source = _away_source = "historical_reconstruction"

    home_for, home_against = _extract_scoring(home_stats)

    away_for, away_against = _extract_scoring(away_stats)

    # Captured after both scoring pairs are resolved: the previous ordering
    # referenced away_for before assignment and could raise UnboundLocalError.
    _model_inputs_payload = {
        "home_stats": home_stats,
        "away_stats": away_stats,
        "stats_source": {"home": _home_source, "away": _away_source},
        "historical_sample_count": {
            "home": int(home_stats.get("matches", 0) or 0) if isinstance(home_stats, dict) else 0,
            "away": int(away_stats.get("matches", 0) or 0) if isinstance(away_stats, dict) else 0,
        },
        "home_scoring": {"for": home_for, "against": home_against},
        "away_scoring": {"for": away_for, "against": away_against},
        "prediction_timestamp": prediction_timestamp,
        "data_cutoff_timestamp": data_cutoff_timestamp or game.get("date"),
        "total_line": line,
        "model_version": getattr(config, "MODEL_VERSION", None),
        "feature_version": getattr(config, "FEATURE_VERSION", None),
        "calibration_version": getattr(config, "CALIBRATION_VERSION", None),
    }

    if home_for is None or home_against is None:
        return _insufficient_prediction(game, "Missing or invalid home-team scoring statistics.")

    if away_for is None or away_against is None:
        return _insufficient_prediction(game, "Missing or invalid away-team scoring statistics.")

    home_advantage = getattr(config, "BASKETBALL_HOME_ADVANTAGE_POINTS", 3.0)
    if not _valid_number(home_advantage):
        raise ValueError("BASKETBALL_HOME_ADVANTAGE_POINTS must be a finite number.")

    # A promoted, versioned artefact is the authoritative underlying model when
    # it covers both teams. Its per-team offence/defence ratings, learned home
    # edge and margin spread replace the built-in average-plus-constant path;
    # when it cannot score both teams the caller keeps that path unchanged.
    trained_artifact = None
    trained_points = None
    explicit_artifact = model_artifact is not _AUTO_ARTIFACT
    if explicit_artifact:
        trained_artifact = model_artifact
    else:
        try:
            import active_model

            trained_artifact = active_model.load_active("basketball")
        except Exception:
            trained_artifact = None
    # A supplied or registered basketball artifact that declares a calibration
    # must prove it before any fallback decision. A rejected calibrated artifact
    # is refused, never silently replaced with built-in probabilities.
    stored_calibration = None
    if trained_artifact is not None:
        _artifact_params = trained_artifact.get("params")
        # Detect declared calibration independent of artifact kind so a missing,
        # malformed or incorrect kind cannot bypass the preflight.
        if isinstance(_artifact_params, dict):
            import model_training as _mt

            if _mt.basketball_calibration_declared(_artifact_params):
                try:
                    stored_calibration = _mt.basketball_calibration_evidence(
                        trained_artifact
                    )
                except _mt.TrainingError as exc:
                    return _insufficient_prediction(
                        game,
                        "Stored basketball artifact declares a calibration that cannot be "
                        f"verified ({exc}).",
                    )
                if stored_calibration["status"] == "CALIBRATED" and not _mt.artifact_verification(
                    trained_artifact
                ).get("verified"):
                    return _insufficient_prediction(
                        game,
                        "Stored basketball artifact declares a calibration but the artifact "
                        "itself cannot be verified.",
                    )

    if trained_artifact is not None:
        try:
            import active_model

            trained_points = active_model.basketball_points(
                trained_artifact,
                [home_id, home_team.get("name")],
                [away_id, away_team.get("name")],
            )
        except Exception:
            trained_points = None

    margin_std = None
    if trained_points is not None:
        expected_home = trained_points["expected_home"]
        expected_away = trained_points["expected_away"]
        margin_std = trained_points["margin_std_dev"]
        _model_inputs_payload.update(
            {
                "model_source": "trained_artifact",
                "model_version": trained_points["model_version"],
                "dataset_fingerprint": trained_points.get("dataset_fingerprint"),
                "training_cutoff": trained_points.get("training_cutoff"),
                "margin_std_dev": margin_std,
                "expected_points": {"home": expected_home, "away": expected_away},
            }
        )
    else:
        expected_home = (home_for + away_against) / 2.0 + float(home_advantage)
        expected_away = (home_against + away_for) / 2.0
        if explicit_artifact:
            _model_inputs_payload["model_source"] = "builtin_fallback"
            if trained_artifact is not None:
                _model_inputs_payload["model_artifact_version"] = trained_artifact.get(
                    "version"
                )
                _model_inputs_payload["model_artifact_training_cutoff"] = (
                    trained_artifact.get("training_cutoff")
                )

    if not _valid_number(expected_home) or not _valid_number(expected_away) or expected_home < 0 or expected_away < 0:
        return _insufficient_prediction(game, "Unable to construct valid expected points.")

    # 1. MODEL -> RAW PROBABILITIES
    point_diff = expected_home - expected_away
    raw_p_home = _win_probability(point_diff, margin_std)
    p_home = raw_p_home
    # The raw probability is kept for auditability beside the calibrated one, so
    # a calibration change can never hide what the ratings actually said.
    _model_inputs_payload["raw_moneyline"] = {
        "home_win": raw_p_home,
        "away_win": _validate_probability(1.0 - raw_p_home),
    }
    _model_inputs_payload["calibration"] = {"status": "UNCALIBRATED", "version": None}
    if trained_points is not None and stored_calibration is not None:
        import model_training as _mt

        if stored_calibration["status"] == "CALIBRATED":
            p_home = _validate_probability(
                _mt.basketball_apply_moneyline_calibration(raw_p_home, stored_calibration)
            )
            _model_inputs_payload["calibration"] = {
                "status": "CALIBRATED",
                "version": stored_calibration["version"],
                "method": stored_calibration["method"],
                "cutoff": stored_calibration["cutoff"],
                "last_fold_cutoff": stored_calibration["last_fold_cutoff"],
                "observations": stored_calibration["observations"],
                "fold_count": stored_calibration["fold_count"],
            }
    p_away = _validate_probability(1.0 - p_home)

    total_expected = expected_home + expected_away
    over_prob = _over_probability(total_expected, line)
    under_prob = _validate_probability(1.0 - over_prob)

    raw_markets = {
        "expected_points": {
            "home": round(expected_home, 1),
            "away": round(expected_away, 1),
        },
        "moneyline": {
            "home_win": p_home,
            "away_win": p_away,
        },
        "total_points": {
            "line": line,
            "expected_total": round(total_expected, 1),
            "over": over_prob,
            "under": under_prob,
        },
    }

    # 2. PROBABILITY VALIDATION ON RAW MARKETS
    try:
        validated_raw_markets = probability_validation.validate_all_probabilities(raw_markets, sport="basketball")
        prob_valid = True
    except probability_validation.ProbabilityValidationError as exc:
        prob_valid = False
        unc_info = uncertainty.calculate_uncertainty(
            feature_coverage=0.0,
            sample_count=0,
            top_probability=0.0,
        )
        gate_res = quality_gate.evaluate_quality_gate(
            uncertainty_info=unc_info,
            probability_valid=False,
            model_error=True,
        )
        contract = prediction_contract.build_prediction_contract(
            sport="basketball",
            fixture_id=game["id"],
            league_id=league_id,
            season=season,
            raw_markets={},
            calibrated_markets={},
            calibration_metadata={
                "calibration_version": getattr(config, "CALIBRATION_VERSION", "v3.0.0"),
                "calibration_method": "NONE",
                "calibration_status": "UNAVAILABLE",
            },
            market_analysis={},
            uncertainty_info=unc_info,
            quality_gate_result=gate_res,
            data_cutoff_timestamp=data_cutoff_timestamp or game.get("date"),
            home_team=home_team["name"],
            away_team=away_team["name"],
            league_name=league.get("name", "NBA"),
        )
        contract["status"] = "INVALID_PROBABILITY"
        contract["insufficient_data"] = True
        contract["reason"] = f"Model probability validation error: {exc}"
        contract.setdefault("model_inputs", _model_inputs_payload)
        return contract

    if prediction_timestamp is None and data_cutoff_timestamp is None:
        data_cutoff_timestamp = game.get("date") if isinstance(game, dict) else None

    if prediction_timestamp is None and data_cutoff_timestamp is None:
        raise ValueError("Authoritative prediction_timestamp or data_cutoff_timestamp must be provided.")

    if prediction_timestamp is None:
        prediction_timestamp = data_cutoff_timestamp
    if data_cutoff_timestamp is None:
        data_cutoff_timestamp = prediction_timestamp

    from time_utils import parse_utc_datetime, format_utc_iso
    dt_pred = parse_utc_datetime(prediction_timestamp)
    dt_cutoff = parse_utc_datetime(data_cutoff_timestamp)

    if dt_pred is None or dt_cutoff is None:
        raise ValueError(
            f"Invalid or timezone-naive timestamp: prediction_timestamp={prediction_timestamp!r}, data_cutoff_timestamp={data_cutoff_timestamp!r}"
        )

    prediction_timestamp = format_utc_iso(dt_pred)
    data_cutoff_timestamp = format_utc_iso(dt_cutoff)

    # 3. CALIBRATION
    cutoff_ts = data_cutoff_timestamp
    dataset_identity = f"basketball_{league_id}_{season}"
    calibration_res = calibration.apply_calibration_layer(
        raw_markets=validated_raw_markets,
        calibrator=calibrator,
        sport="basketball",
        dataset_identity=dataset_identity,
        cutoff_timestamp=cutoff_ts,
    )
    calibrated_markets = calibration_res["calibrated_markets"]
    calib_meta = calibration_res["calibration_metadata"]

    # 3b. RE-VALIDATE CALIBRATED MARKETS
    if calib_meta["calibration_status"] == "APPLIED":
        try:
            calibrated_markets = probability_validation.validate_all_probabilities(calibrated_markets, sport="basketball")
        except probability_validation.ProbabilityValidationError as exc:
            unc_info = uncertainty.calculate_uncertainty(
                feature_coverage=0.0,
                sample_count=0,
                top_probability=0.0,
            )
            gate_res = quality_gate.evaluate_quality_gate(
                uncertainty_info=unc_info,
                probability_valid=False,
                model_error=True,
            )
            contract = prediction_contract.build_prediction_contract(
                sport="basketball",
                fixture_id=game["id"],
                league_id=league_id,
                season=season,
                raw_markets=validated_raw_markets,
                calibrated_markets={},
                calibration_metadata=calib_meta,
                market_analysis={},
                uncertainty_info=unc_info,
                quality_gate_result=gate_res,
            data_cutoff_timestamp=data_cutoff_timestamp,
            prediction_timestamp=prediction_timestamp,
                home_team=home_team["name"],
                away_team=away_team["name"],
                league_name=league.get("name", "NBA"),
            )
            contract["status"] = "INVALID_CALIBRATED_PROBABILITY"
            contract["insufficient_data"] = True
            contract["reason"] = f"Calibrated probability validation error: {exc}"
            contract.setdefault("model_inputs", _model_inputs_payload)
            return contract
    elif calib_meta["calibration_status"] == "ERROR":
        calibrated_markets = {}

    if calibrated_markets:
        calibrated_markets["expected_points"] = raw_markets["expected_points"]
        if "total_points" in calibrated_markets and isinstance(calibrated_markets["total_points"], dict):
            calibrated_markets["total_points"]["line"] = line
            calibrated_markets["total_points"]["expected_total"] = round(total_expected, 1)

    # 4. MARKET ANALYSIS
    m_analysis = market_analysis.analyze_market_odds(
        calibrated_markets=calibrated_markets,
        odds_data=odds_data,
        raw_markets=validated_raw_markets,
        odds_timestamp=odds_timestamp,
        cutoff_timestamp=cutoff_ts,
    )

    if calib_meta["calibration_status"] == "ERROR":
        for m_key, m_val in m_analysis.items():
            if isinstance(m_val, dict):
                for o_key, o_val in m_val.items():
                    if isinstance(o_val, dict):
                        o_val["edge"] = None
                        o_val["ev"] = None

    odds_status = market_analysis.check_odds_chronology_and_staleness(odds_timestamp, cutoff_ts) if odds_data else "MISSING"

    # 5. UNCERTAINTY (Use actual historical sample counts from stats payload)
    home_matches = home_stats.get("matches", 0) if isinstance(home_stats, dict) else 0
    away_matches = away_stats.get("matches", 0) if isinstance(away_stats, dict) else 0

    if home_matches > 0 and away_matches > 0:
        samples = min(home_matches, away_matches)
    else:
        samples = home_matches or away_matches or 0

    ml = calibrated_markets.get("moneyline") or raw_markets.get("moneyline", {})
    top_p = max(ml.values()) if isinstance(ml, dict) and ml else 0.0
    unc_info = uncertainty.calculate_uncertainty(
        feature_coverage=1.0 if samples >= 5 else (samples / 5.0),
        sample_count=samples,
        top_probability=top_p,
        calibration_status=calib_meta["calibration_status"],
        odds_status=odds_status,
    )

    # 6. QUALITY GATE
    top_key = "home_win" if ml["home_win"] >= ml["away_win"] else "away_win"
    top_analysis = m_analysis.get("moneyline", {}).get(top_key, {})
    edge_val = top_analysis.get("edge")
    ev_val = top_analysis.get("ev")

    gate_res = quality_gate.evaluate_quality_gate(
        uncertainty_info=unc_info,
        probability_valid=prob_valid,
        edge=edge_val,
        ev=ev_val,
        odds_status=odds_status,
        calibration_status=calib_meta["calibration_status"],
        model_error=(not prob_valid),
    )

    active_moneyline = calibrated_markets.get("moneyline") or raw_markets.get("moneyline", {})
    conf = confidence.confidence_flag(active_moneyline, calibration_status=calib_meta.get("calibration_status", "UNAVAILABLE"))
    # A calibrator may map only some markets (the moneyline calibrator leaves
    # total_points untouched), so calibrated markets are overlaid on the raw
    # ones instead of replacing them. Replacing them removed total_points and
    # made the safest-pick builder raise on every calibrated prediction.
    candidate_markets = dict(raw_markets)
    candidate_markets.update(calibrated_markets or {})
    safest = confidence.safest_pick(build_basketball_safest_candidates(candidate_markets))

    # 7. STANDARDIZED CONTRACT OUTPUT
    contract = prediction_contract.build_prediction_contract(
        sport="basketball",
        fixture_id=game["id"],
        league_id=league_id,
        season=season,
        raw_markets=validated_raw_markets,
        calibrated_markets=calibrated_markets,
        calibration_metadata=calib_meta,
        market_analysis=m_analysis,
        uncertainty_info=unc_info,
        quality_gate_result=gate_res,
        data_cutoff_timestamp=cutoff_ts,
        home_team=home_team["name"],
        away_team=away_team["name"],
        league_name=league.get("name", "NBA"),
        additional_metadata={
            "confidence": conf,
            "safest": safest,
        },
    )

    if calib_meta["calibration_status"] == "ERROR":
        contract["status"] = "CALIBRATION_ERROR"

    # Knowledge context is provenance only: it never changes basketball model
    # probabilities, but it records whether the NBA edition's roster and regular
    # season expectation are confirmed, provisional or unknown.
    try:
        import sports_knowledge
        import team_identity

        # Resolve identity in the namespace of the provider that issued the game.
        provenance = game.get("provider_provenance") or {}
        game_provider = provenance.get("provider") or "espn_nba"
        home_canonical = team_identity.resolve_canonical_team_id(
            home_team.get("name"), game_provider, home_id, league_id=league_id, sport="basketball"
        )
        away_canonical = team_identity.resolve_canonical_team_id(
            away_team.get("name"), game_provider, away_id, league_id=league_id, sport="basketball"
        )
        contract["sports_knowledge_context"] = sports_knowledge.prediction_context(
            "basketball",
            league_id,
            season,
            team_ids=[home_canonical, away_canonical],
        )
    except Exception:
        contract["sports_knowledge_context"] = {
            "source": "sports_knowledge",
            "evidence_status": "UNKNOWN",
        }

    if trained_points is not None:
        contract["model_version"] = trained_points["model_version"]
        contract["model_source"] = "trained_artifact"

    contract.setdefault("model_inputs", _model_inputs_payload)

    return contract


def print_prediction(pred):
    if not isinstance(pred, dict):
        raise ValueError("Prediction must be a dictionary.")

    if pred.get("insufficient_data"):
        print(f"\n{pred.get('home_team')} vs {pred.get('away_team')} ({pred.get('league')})")
        print(f"  Prediction unavailable: {pred.get('reason')}")
        return

    m = pred["markets"]
    calib_st = pred.get("calibration_metadata", {}).get("calibration_status", "UNAVAILABLE") if isinstance(pred, dict) else "UNAVAILABLE"
    c = pred.get("confidence") or confidence.confidence_flag(m["moneyline"], calibration_status=calib_st)
    s = pred.get("safest") or confidence.safest_pick(build_basketball_safest_candidates(m))

    print(f"\n{pred['home_team']} vs {pred['away_team']} ({pred['league']})")
    print(f"  Expected points: {m['expected_points']['home']} - {m['expected_points']['away']}")
    print(f"  Moneyline:       Home {m['moneyline']['home_win']:.0%} | Away {m['moneyline']['away_win']:.0%}")
    print(f"  Total points:    Line {m['total_points']['line']} | Expected {m['total_points']['expected_total']} | Over {m['total_points']['over']:.0%} | Under {m['total_points']['under']:.0%}")
    print(f"  Confidence:      {c['emoji']} {c['label']} (pick: {c['top_pick']}, {c['top_probability']:.0%})")

    if s:
        if isinstance(s, dict) and "by_market" in s:
            formatted_picks = ", ".join(f"{v['label']} ({v['probability']:.0%})" for v in s["by_market"].values() if isinstance(v, dict) and "label" in v)
            print(f"  >>> SAFEST PICKS (BY MARKET): {formatted_picks} <<<")
        elif isinstance(s, dict) and "label" in s:
            print(f"  >>> SAFEST PICK: {s['label']} ({s['probability']:.0%}) <<<")
        else:
            print(f"  >>> SAFEST PICK: {s} <<<")
