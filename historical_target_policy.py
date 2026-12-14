"""Explicit football and basketball training-target semantics.

The historical dataset used one score for every purpose. That is wrong for
football cup matches: 1X2 and double chance settle on the 90-minute score,
while totals, BTTS and team goals settle on the full match excluding the
penalty shootout. This module makes the target policy explicit and versioned.

Rules
-----
* A penalty-shootout score never enters any target.
* 1X2 and double chance use the regulation score.
* Totals, BTTS and team goals use the full-match score (extra time included,
  penalties excluded).
* An AET/PEN fixture without a recoverable regulation score gets
  ``None`` result targets. No regulation score is fabricated.
* Contradictory score components produce no affected target and an explicit
  reason.
* Basketball keeps its own semantics: final points including overtime.

The returned dictionary is stored with every frozen dataset row so the
settlement rule used by an evaluation is auditable.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

import historical_match_policy

TARGET_POLICY_VERSION = "historical-targets-v1"

FOOTBALL_RESULT_MARKETS = ("match_result", "double_chance")
FOOTBALL_FULL_MARKETS = ("over_under", "btts", "team_goals", "scoreline")

# The two football fitting targets. A regulation model predicts 1X2 and double
# chance; a full-match model predicts totals, BTTS and team goals. They are
# never swapped, because their training and settlement definitions differ.
FIT_TARGETS = ("regulation", "full")


def _pair(value: Any) -> Optional[Tuple[int, int]]:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        return None
    home = historical_match_policy.parse_strict_int(value[0])
    away = historical_match_policy.parse_strict_int(value[1])
    if home is None or away is None or home < 0 or away < 0:
        return None
    return home, away


def _row_full_scores(row: Dict[str, Any], sport: str) -> Optional[Tuple[int, int]]:
    if sport == "basketball":
        value = (row.get("home_points"), row.get("away_points"))
    else:
        value = (row.get("home_goals"), row.get("away_goals"))
    return _pair(value)


def _result(home: int, away: int) -> str:
    if home > away:
        return "home_win"
    if away > home:
        return "away_win"
    return "draw"


def _double_chance(home: int, away: int) -> Dict[str, bool]:
    result = _result(home, away)
    return {
        "home_or_draw": result in ("home_win", "draw"),
        "home_or_away": result in ("home_win", "away_win"),
        "draw_or_away": result in ("draw", "away_win"),
    }


def _football_status(row: Dict[str, Any]) -> str:
    return str(row.get("status_short") or row.get("status") or "").strip().upper()


def football_targets(
    row: Dict[str, Any], raw_fixture: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Build the explicit football target record for one completed fixture."""
    status = _football_status(row)
    notes = []
    row_full = _row_full_scores(row, "football")

    raw_full = None
    raw_regulation = None
    shootout = None
    if isinstance(raw_fixture, dict):
        raw_full = historical_match_policy.get_football_match_goals(raw_fixture)
        breakdown = historical_match_policy.get_score_breakdown(raw_fixture)
        shootout = breakdown.get("penalty")
        fulltime = breakdown.get("fulltime")
        if (
            isinstance(fulltime, tuple)
            and len(fulltime) == 2
            and fulltime[0] is not None
            and fulltime[1] is not None
        ):
            raw_regulation = (int(fulltime[0]), int(fulltime[1]))

    full = raw_full or row_full
    if raw_full is not None and row_full is not None and raw_full != row_full:
        notes.append("CONTRADICTORY_FULL_MATCH_SCORE")
        full = None

    if status in ("AET", "PEN", "FT-PENS"):
        # The row status is authoritative. A raw payload without
        # score.fulltime cannot supply a regulation score by falling back to
        # its full-match goals. ESPN's "FT-Pens" status is intentionally
        # treated the same way: its final score is not a verifiable
        # regulation-time score unless a score.fulltime breakdown exists.
        regulation = raw_regulation
        if regulation is None:
            notes.append("REGULATION_SCORE_UNAVAILABLE")
    else:
        regulation = full
        if raw_regulation is not None and full is not None and raw_regulation != full:
            notes.append("CONTRADICTORY_REGULATION_SCORE")
            regulation = None

    match_result = None
    double_chance = None
    if regulation is not None:
        match_result = _result(*regulation)
        double_chance = _double_chance(*regulation)

    total_goals = None
    btts = None
    team_goals = None
    scoreline = None
    if full is not None:
        total_goals = full[0] + full[1]
        btts = full[0] >= 1 and full[1] >= 1
        team_goals = {"home": full[0], "away": full[1]}
        scoreline = f"{full[0]}-{full[1]}"

    result_available = match_result is not None
    full_available = full is not None
    if not result_available and "REGULATION_SCORE_UNAVAILABLE" in notes:
        status_label = "REGULATION_UNAVAILABLE"
    elif notes:
        status_label = "INCOMPLETE"
    else:
        status_label = "COMPLETE"

    return {
        "target_policy_version": TARGET_POLICY_VERSION,
        "sport": "football",
        "source_status": status,
        "target_status": status_label,
        "target_notes": notes,
        "full_home_score": full[0] if full else None,
        "full_away_score": full[1] if full else None,
        "regulation_home_score": regulation[0] if regulation else None,
        "regulation_away_score": regulation[1] if regulation else None,
        "penalty_shootout": shootout,
        "match_result": match_result,
        "double_chance": double_chance,
        "full_time_result": _result(*full) if full else None,
        "total_goals": total_goals,
        "btts": btts,
        "team_goals": team_goals,
        "scoreline": scoreline,
        "result_targets_available": result_available,
        "full_match_targets_available": full_available,
        "missing_markets": [] if result_available else list(FOOTBALL_RESULT_MARKETS),
    }


def basketball_targets(
    row: Dict[str, Any], raw_game: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Basketball targets: final points including overtime, no football rules."""
    status = str(row.get("status_short") or row.get("status") or "").strip().upper()
    full = _row_full_scores(row, "basketball")
    notes = []
    if full is None and isinstance(raw_game, dict):
        full = _pair(
            (
                ((raw_game.get("scores") or {}).get("home") or {}).get("total"),
                ((raw_game.get("scores") or {}).get("away") or {}).get("total"),
            )
        )
        if full is None:
            full = historical_match_policy.get_basketball_match_points(raw_game)
    if full is None:
        notes.append("FINAL_POINTS_UNAVAILABLE")
    overtime = status == "AOT" or historical_match_policy.get_status_short(
        raw_game or {}, sport="basketball"
    ) == "AOT"
    return {
        "target_policy_version": TARGET_POLICY_VERSION,
        "sport": "basketball",
        "source_status": status,
        "target_status": "COMPLETE" if full else "INCOMPLETE",
        "target_notes": notes,
        "full_home_score": full[0] if full else None,
        "full_away_score": full[1] if full else None,
        "home_points": full[0] if full else None,
        "away_points": full[1] if full else None,
        "moneyline": _result(*full) if full else None,
        "total_points": full[0] + full[1] if full else None,
        "overtime": overtime,
        "result_targets_available": full is not None,
        "full_match_targets_available": full is not None,
        "missing_markets": [] if full else ["moneyline", "total_points"],
    }


def _int_score(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def fitting_scores(
    row: Dict[str, Any], target: str = "regulation", sport: str = "football"
) -> Optional[Tuple[int, int]]:
    """The score pair a target-specific football model may fit on.

    ``regulation`` returns only an explicit 90-minute score. For an AET/PEN row
    the full-match score is never used as a regulation score, so a row without
    a stored ``score.fulltime`` is excluded. ``full`` returns the full-match
    score without shootout goals. Basketball has one target: final points.
    """
    if target not in FIT_TARGETS:
        raise ValueError(f"unknown fitting target: {target}")
    if str(sport).lower() == "basketball":
        return _pair((row.get("home_score"), row.get("away_score")))

    targets = row.get("targets")
    if target == "full":
        if isinstance(targets, dict):
            home = _int_score(targets.get("full_home_score"))
            away = _int_score(targets.get("full_away_score"))
        else:
            home = _int_score(row.get("full_home_score"))
            away = _int_score(row.get("full_away_score"))
            if home is None or away is None:
                home = _int_score(row.get("home_score"))
                away = _int_score(row.get("away_score"))
        return (home, away) if home is not None and away is not None else None

    if isinstance(targets, dict):
        home = _int_score(targets.get("regulation_home_score"))
        away = _int_score(targets.get("regulation_away_score"))
        return (home, away) if home is not None and away is not None else None

    home = _int_score(row.get("regulation_home_score"))
    away = _int_score(row.get("regulation_away_score"))
    if home is not None and away is not None:
        return home, away
    # No explicit target record: a row that did not need extra time has one
    # score, but an AET/PEN row must supply its regulation score explicitly.
    if _football_status(row) in ("AET", "PEN", "FT-PENS"):
        return None
    return _pair((row.get("home_score"), row.get("away_score")))


def build_targets(
    row: Dict[str, Any],
    sport: str = "football",
    raw_fixture: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Choose the sport-specific target policy. Never invents a score."""
    if sport == "basketball":
        return basketball_targets(row, raw_fixture)
    return football_targets(row, raw_fixture)


def target_match_result(row: Dict[str, Any], sport: str = "football") -> Optional[str]:
    """Read the versioned target, falling back to the legacy final score.

    The fallback keeps already-frozen rows and existing callers working. For
    football an AET/PEN row with no target is skipped, never scored on its
    full-match score.
    """
    targets = row.get("targets")
    if isinstance(targets, dict):
        value = targets.get("match_result") if sport == "football" else targets.get("moneyline")
        return value
    if sport == "football" and row.get("target_match_result") is not None:
        return row.get("target_match_result")
    if sport == "football" and row.get("target_match_result") is None and "targets" in row:
        return None
    home, away = row.get("home_score"), row.get("away_score")
    if home is None or away is None:
        return None
    if home > away:
        return "home"
    if away > home:
        return "away"
    return "draw" if sport == "football" else None


__all__ = [
    "TARGET_POLICY_VERSION",
    "FIT_TARGETS",
    "fitting_scores",
    "build_targets",
    "football_targets",
    "basketball_targets",
    "target_match_result",
]
