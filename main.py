"""
Main entry point for the football and basketball prediction agent.

Production football prediction uses prediction_engine as the
authoritative mathematical prediction path.

This module is responsible for:
- API-backed feature retrieval
- production feature construction
- prediction orchestration
- storage
- grading
- reporting
- CLI handling

Important feature contract:
prediction_engine expects goals_for and goals_against as PER-MATCH
averages, not cumulative season totals.
"""

import argparse
import math
import os
import sys
from datetime import datetime, timezone

import requests

from data_resolver import DataResolver, APIFootballError, APIFootballQuotaExhaustedError
import backtest
import basketball_api
import basketball_model
import confidence
import config
import elo
import historical_elo
import live_model
import odds_api
import poisson_model
import prediction_contract
import prediction_engine
import quality_gate
import storage
import time_utils
import uncertainty


FOOTBALL_FINISHED_STATUSES = {
    "FT",
    "AET",
    "PEN",
    "PST",
    "CANC",
    "ABD",
    "AWD",
    "WO",
}

FOOTBALL_LIVE_STATUSES = {
    "1H",
    "2H",
    "HT",
    "ET",
    "BT",
    "P",
    "SUSP",
    "INT",
    # Providers that publish an in-play state without a period still mean the
    # match is under way; treating it as pre-match would mislabel the output.
    "LIVE",
}

BASKETBALL_FINISHED_STATUSES = {
    "FT",
    "AOT",
    "CANC",
    "ABD",
}

_league_avg_cache = {}


# ----------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------


def validate_date_string(date_str):
    """Validate a date strictly as YYYY-MM-DD."""
    if not isinstance(date_str, str):
        raise ValueError(
            "date must be a string in YYYY-MM-DD format."
        )

    try:
        parsed = datetime.strptime(
            date_str,
            "%Y-%m-%d",
        )
    except ValueError as exc:
        raise ValueError(
            f"Invalid date '{date_str}'. "
            "Expected YYYY-MM-DD."
        ) from exc

    if parsed.strftime("%Y-%m-%d") != date_str:
        raise ValueError(
            f"Invalid date '{date_str}'. "
            "Expected YYYY-MM-DD."
        )

    return date_str


def validate_positive_int(value, name):
    """Validate an optional positive integer."""
    if value is None:
        return None

    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value <= 0
    ):
        raise ValueError(
            f"{name} must be a positive integer."
        )

    return value


def validate_allowed_league(league_id):
    """
    Enforce the configured football league allow-list.

    An explicitly supplied league must never bypass the configured
    allowed league IDs.
    """
    if league_id is None:
        return None

    if (
        isinstance(league_id, bool)
        or not isinstance(league_id, int)
    ):
        raise ValueError(
            "league_id must be an integer."
        )

    if league_id not in config.ALLOWED_LEAGUE_IDS:
        raise ValueError(
            f"League ID {league_id} is not in the "
            "configured allowed league list."
        )

    return league_id


def _valid_nonnegative_number(value):
    """Return True for finite, non-negative numeric values."""
    if isinstance(value, bool):
        return False

    try:
        number = float(value)
    except (TypeError, ValueError):
        return False

    return math.isfinite(number) and number >= 0


def _valid_probability(value):
    """Return True when value is a finite probability in [0, 1]."""
    if isinstance(value, bool):
        return False

    try:
        number = float(value)
    except (TypeError, ValueError):
        return False

    return math.isfinite(number) and 0.0 <= number <= 1.0


def _valid_goal(value):
    """Return True for a finite, non-negative whole-number goal/score."""
    if isinstance(value, bool):
        return False

    try:
        number = float(value)
    except (TypeError, ValueError):
        return False

    if not math.isfinite(number):
        return False

    return number >= 0 and number.is_integer()


# ----------------------------------------------------------------------
# General football helpers
# ----------------------------------------------------------------------


_coverage_preflight_cache = {}


def check_competition_coverage(league_id, season, max_budget=None):
    """
    Preflight check for provider coverage for a league + season.
    Cached per (league_id, season).
    Explicitly checks whether the requested season is present in provider's coverage list.
    Returns:
    - ("coverage_available", msg) if season is explicitly listed as covered
    - ("season_not_available", msg) if season is present in coverage list as not available or absent from list
    - ("UNKNOWN", msg) if coverage response is empty or malformed
    """
    cache_key = (league_id, season)
    if cache_key in _coverage_preflight_cache:
        return _coverage_preflight_cache[cache_key]

    try:
        resolver = DataResolver()
        seasons = resolver.get_league_coverage(league_id, max_budget=max_budget)
    except Exception as exc:
        res = ("UNKNOWN", f"Provider coverage call failed: {exc}")
        _coverage_preflight_cache[cache_key] = res
        return res

    if not isinstance(seasons, list) or not seasons:
        res = ("UNKNOWN", f"Empty or malformed coverage metadata for league {league_id}.")
        _coverage_preflight_cache[cache_key] = res
        return res

    valid_season_years = [s.get("year") for s in seasons if isinstance(s, dict) and isinstance(s.get("year"), int)]
    if not valid_season_years:
        res = ("UNKNOWN", f"No valid season years found in coverage metadata for league {league_id}.")
        _coverage_preflight_cache[cache_key] = res
        return res

    if season in valid_season_years:
        res = ("coverage_available", "Coverage available.")
    else:
        res = ("season_not_available", f"Season {season} is not available in provider coverage for league {league_id}.")

    _coverage_preflight_cache[cache_key] = res
    return res


def get_league_avg_goals(league_id, season):
    """
    Return the configured league scoring average using DataResolver (primary -> secondary).

    API standings are preferred. The calculation is:

        total goals for / total matches played

    across the available teams.

    A configured fallback is used only when the API does not provide
    usable standings data.
    """
    cache_key = (league_id, season)

    if cache_key in _league_avg_cache:
        return _league_avg_cache[cache_key]

    average = None

    try:
        from data_resolver import DataResolver
        resolver = DataResolver()
        standings, _ = resolver.get_standings(
            league_id,
            season,
        )

        total_goals = 0.0
        total_played = 0

        for team in standings or []:
            if not isinstance(team, dict):
                continue

            all_data = team.get("all", {})
            if not isinstance(all_data, dict):
                continue

            played = all_data.get("played")

            goals_data = all_data.get(
                "goals",
                {},
            )

            if not isinstance(goals_data, dict):
                continue

            goals_for = goals_data.get("for")

            if (
                isinstance(played, (int, float))
                and not isinstance(played, bool)
                and played > 0
                and isinstance(
                    goals_for,
                    (int, float),
                )
                and not isinstance(
                    goals_for,
                    bool,
                )
                and math.isfinite(float(goals_for))
                and goals_for >= 0
            ):
                total_played += int(played)
                total_goals += float(goals_for)

        if total_played > 0:
            average = total_goals / total_played

    except Exception:
        average = None

    if (
        average is None
        or average <= 0
    ):
        average = config.LEAGUE_AVG_GOALS.get(
            league_id,
            config.LEAGUE_AVG_GOALS_FALLBACK,
        )

    if (
        not _valid_nonnegative_number(average)
        or float(average) <= 0
    ):
        raise ValueError(
            f"Invalid league average goals for league "
            f"{league_id}: {average!r}"
        )

    average = float(average)

    _league_avg_cache[cache_key] = average

    return average


def resolve_league_id(
    league_arg,
    league_name_arg,
):
    """Resolve a configured football league ID."""
    if league_name_arg:
        key = " ".join(
            league_name_arg.strip().lower().split()
        )

        if not key:
            raise ValueError(
                "league-name cannot be empty."
            )

        if key in config.LEAGUE_NAME_TO_ID:
            return config.LEAGUE_NAME_TO_ID[key]

        key_without_plural = (
            key.rstrip("s")
            if (
                key.endswith("s")
                and not key.endswith("ss")
            )
            else key
        )

        if (
            key_without_plural
            in config.LEAGUE_NAME_TO_ID
        ):
            return config.LEAGUE_NAME_TO_ID[
                key_without_plural
            ]

        matches = [
            (name, league_id)
            for name, league_id
            in config.LEAGUE_NAME_TO_ID.items()
            if (
                key in name
                or name in key
            )
        ]

        if len(matches) == 1:
            print(
                f"Matched '{league_name_arg}' "
                f"to '{matches[0][0]}'."
            )
            return matches[0][1]

        raise ValueError(
            f"Unrecognized league name "
            f"'{league_name_arg}'."
        )

    return league_arg


# ----------------------------------------------------------------------
# Production feature construction
# ----------------------------------------------------------------------


def _extract_average_goals(
    team_stats,
    side,
):
    """
    Extract a team's average goals per match.

    API-Football's statistics endpoint exposes values under:

        goals -> for/against -> average -> total

    This function deliberately returns the average, not the cumulative
    season total.
    """
    if not isinstance(team_stats, dict):
        return None

    try:
        value = (
            team_stats
            .get("goals", {})
            .get(side, {})
            .get("average", {})
            .get("total")
        )

        if value is None or value == "":
            return None

        value = float(value)

        if (
            not math.isfinite(value)
            or value < 0
        ):
            return None

        return value

    except (
        TypeError,
        ValueError,
        AttributeError,
    ):
        return None


def _estimate_avg_cards_from_db(db_fixtures, team_id, cutoff):
    """
    Calculate observed yellow cards per played match from stored DB historical fixtures.
    """
    import historical_match_policy
    import market_grading

    total_yellow = 0.0
    match_count = 0

    for fixture in db_fixtures or []:
        if not historical_match_policy.is_finished_match(fixture, sport="football"):
            continue

        fixture_date = fixture.get("fixture", {}).get("date")
        if cutoff and not time_utils.is_strictly_before(fixture_date, cutoff):
            continue

        home_id = fixture.get("teams", {}).get("home", {}).get("id")
        away_id = fixture.get("teams", {}).get("away", {}).get("id")

        if team_id not in (home_id, away_id):
            continue

        stats = market_grading.extract_fixture_statistics(fixture)
        if home_id == team_id and stats.get("home_yellow_cards") is not None:
            total_yellow += stats["home_yellow_cards"]
            match_count += 1
        elif away_id == team_id and stats.get("away_yellow_cards") is not None:
            total_yellow += stats["away_yellow_cards"]
            match_count += 1

    if match_count == 0:
        return None

    return total_yellow / match_count


def _current_team_feature(
    team_stats,
    name,
):
    """
    Build the season feature snapshot expected by prediction_engine.

    CRITICAL:
    goals_for and goals_against are PER-MATCH averages.

    Do not multiply them by fixtures_played. The prediction engine
    normalizes these values against league_avg_goals and therefore
    expects average goals per match.
    """
    if not isinstance(team_stats, dict):
        return None

    fixtures_played = (
        team_stats
        .get("fixtures", {})
        .get("played", {})
        .get("total")
    )

    try:
        fixtures_played = int(
            fixtures_played
        )
    except (
        TypeError,
        ValueError,
    ):
        return None

    if fixtures_played <= 0:
        return None

    goals_for = _extract_average_goals(
        team_stats,
        "for",
    )

    goals_against = _extract_average_goals(
        team_stats,
        "against",
    )

    if (
        goals_for is None
        or goals_against is None
    ):
        return None

    return {
        "matches": fixtures_played,
        "goals_for": goals_for,
        "goals_against": goals_against,
        "source": name,
    }


def _recent_feature(
    team_id,
    last,
    league_id=None,
    season=None,
    fixture_date=None,
    team_name=None,
    matches=None,
):
    """
    Build recent-form features as per-match averages using DataResolver.
    Strictly filters out matches occurring on or after fixture_date or with missing/invalid kickoff dates.

    ``matches`` lets a caller supply history it already retrieved from the
    fixture's own provider namespace instead of querying the resolver.
    """
    if matches is None:
        try:
            from data_resolver import DataResolver
            resolver = DataResolver()
            matches = resolver.get_team_recent_matches(
                team_id,
                last=last,
                league_id=league_id,
                season=season,
                team_name=team_name,
            )
        except Exception:
            matches = None

    if not matches:
        matches = []

    goals_for = []
    goals_against = []

    for match in matches or []:
        if not isinstance(match, dict):
            continue

        # Strict temporal safety: filter matches on/after fixture_date or without valid dates
        fixture_dict = match.get("fixture")
        if isinstance(fixture_dict, dict):
            m_date = fixture_dict.get("date")
            if fixture_date is not None:
                if not m_date or not isinstance(m_date, str):
                    continue
                if time_utils.parse_utc_datetime(m_date) is None:
                    continue
                if not time_utils.is_strictly_before(m_date, fixture_date):
                    continue
            elif m_date and isinstance(m_date, str):
                if time_utils.parse_utc_datetime(m_date) is None:
                    continue

        home = (
            match
            .get("teams", {})
            .get("home", {})
        )

        away = (
            match
            .get("teams", {})
            .get("away", {})
        )

        if (
            not isinstance(home, dict)
            or not isinstance(away, dict)
        ):
            continue

        home_goals = (
            match
            .get("goals", {})
            .get("home")
        )

        away_goals = (
            match
            .get("goals", {})
            .get("away")
        )

        if (
            not _valid_nonnegative_number(
                home_goals
            )
            or not _valid_nonnegative_number(
                away_goals
            )
        ):
            continue

        home_id = home.get("id")
        away_id = away.get("id")

        import team_identity
        home_name = home.get("name", "")
        away_name = away.get("name", "")

        is_home = (home_id is not None and str(home_id) == str(team_id)) or (team_name and team_identity.normalize_team_name(team_name) == team_identity.normalize_team_name(home_name))
        is_away = (away_id is not None and str(away_id) == str(team_id)) or (team_name and team_identity.normalize_team_name(team_name) == team_identity.normalize_team_name(away_name))

        if is_home:
            goals_for.append(
                float(home_goals)
            )
            goals_against.append(
                float(away_goals)
            )

        elif is_away:
            goals_for.append(
                float(away_goals)
            )
            goals_against.append(
                float(home_goals)
            )

    if not goals_for:
        return None

    match_count = len(goals_for)

    # Historical acquisition retired: recent-form lookups never persist provider fixtures.

    return {
        "matches": match_count,
        "goals_for": (
            sum(goals_for) / match_count
        ),
        "goals_against": (
            sum(goals_against) / match_count
        ),
    }


def _h2h_feature(
    home_id,
    away_id,
    last,
    fixture_date=None,
    home_team_name=None,
    away_team_name=None,
    matches=None,
):
    """
    Build H2H features as per-meeting averages with strict temporal safety using DataResolver.

    ``matches`` lets a caller supply history it already retrieved from the
    fixture's own provider namespace instead of querying the resolver.
    """
    if matches is None:
        from data_resolver import DataResolver
        resolver = DataResolver()

        matches = resolver.get_head_to_head(
            home_id,
            away_id,
            last=last,
            home_team_name=home_team_name,
            away_team_name=away_team_name,
        )

    goals_for = []
    goals_against = []

    for match in matches or []:
        if not isinstance(match, dict):
            continue

        # Strict H2H temporal safety: filter matches on/after fixture_date or without valid dates
        fixture_dict = match.get("fixture")
        if isinstance(fixture_dict, dict):
            m_date = fixture_dict.get("date")
            if fixture_date is not None:
                if not m_date or not isinstance(m_date, str):
                    continue
                if time_utils.parse_utc_datetime(m_date) is None:
                    continue
                if not time_utils.is_strictly_before(m_date, fixture_date):
                    continue
            elif m_date and isinstance(m_date, str):
                if time_utils.parse_utc_datetime(m_date) is None:
                    continue

        home = (
            match
            .get("teams", {})
            .get("home", {})
        )

        away = (
            match
            .get("teams", {})
            .get("away", {})
        )

        if (
            not isinstance(home, dict)
            or not isinstance(away, dict)
        ):
            continue

        home_goals = (
            match
            .get("goals", {})
            .get("home")
        )

        away_goals = (
            match
            .get("goals", {})
            .get("away")
        )

        if (
            not _valid_nonnegative_number(
                home_goals
            )
            or not _valid_nonnegative_number(
                away_goals
            )
        ):
            continue

        if (
            home.get("id") == home_id
            and away.get("id") == away_id
        ):
            goals_for.append(
                float(home_goals)
            )
            goals_against.append(
                float(away_goals)
            )

        elif (
            home.get("id") == away_id
            and away.get("id") == home_id
        ):
            goals_for.append(
                float(away_goals)
            )
            goals_against.append(
                float(home_goals)
            )

    if not goals_for:
        return None

    meeting_count = len(goals_for)

    return {
        "meetings": meeting_count,
        "goals_for": (
            sum(goals_for) / meeting_count
        ),
        "goals_against": (
            sum(goals_against) / meeting_count
        ),
        "h2h_scope": "GENERAL H2H",
    }


def _competition_season_bounds(league_id, season):
    """Configured start/end datetimes of a competition season, or (None, None)."""
    try:
        window = (
            getattr(config, "COMPETITION_SEASON_WINDOWS", {}) or {}
        ).get(("football", int(league_id))) or {}
        start = window.get("start") or (0, 8, 1)
        end = window.get("end") or (1, 6, 15)
        start_date = datetime(int(season) + int(start[0]), int(start[1]), int(start[2]), tzinfo=timezone.utc)
        end_date = datetime(int(season) + int(end[0]), int(end[1]), int(end[2]), tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None, None
    return start_date, end_date


def _provider_team_history(provider_name, league_id, season, team_id, fixture_date):
    """Completed same-season matches for one team, from its own provider.

    Only the provider that issued the fixture is asked, and only matches inside
    the configured competition season and strictly before kickoff are kept, so
    a pre-match feature never sees a future or previous-season result.
    """
    import live_providers

    if provider_name == "espn_soccer":
        raw = live_providers.espn_soccer_team_matches(league_id, team_id, season)
    elif provider_name == "fotmob":
        raw = live_providers.fotmob_team_matches(team_id)
    else:
        return []

    start, end = _competition_season_bounds(league_id, season)
    history = []
    for match in raw or []:
        date = ((match.get("fixture") or {}).get("date"))
        parsed = time_utils.parse_utc_datetime(date) if isinstance(date, str) else None
        if parsed is None:
            continue
        if fixture_date is not None and not time_utils.is_strictly_before(date, fixture_date):
            continue
        if start is not None and parsed < start:
            continue
        if end is not None and parsed > end:
            continue
        history.append(match)
    history.sort(key=lambda item: str((item.get("fixture") or {}).get("date")))
    return history


def _provider_prematch_features(provider_name, league, home_team, away_team, fixture_date):
    """Pre-match features for a keyless provider, from that provider's history.

    Returns either the three feature groups the prediction engine consumes or
    an explicit reason for why the provider could not supply them. Statistics
    are only ever derived from matches the provider itself published for the
    same provider-native team id.
    """
    import live_providers
    from data_resolver import validate_team_stats_sufficiency

    league_id = league.get("id")
    season = league.get("season")
    home_history = _provider_team_history(provider_name, league_id, season, home_team["id"], fixture_date)
    away_history = _provider_team_history(provider_name, league_id, season, away_team["id"], fixture_date)

    home_stats = live_providers.team_stats_from_matches(home_history, home_team["id"], provider_name)
    away_stats = live_providers.team_stats_from_matches(away_history, away_team["id"], provider_name)

    min_matches = getattr(config, "MIN_HISTORICAL_SAMPLE", 5)
    if not validate_team_stats_sufficiency(home_stats, min_matches) or not validate_team_stats_sufficiency(
        away_stats, min_matches
    ):
        return {
            "reason": (
                f"{provider_name} season team statistics are incomplete "
                f"(min {min_matches} matches required; "
                f"home={((home_stats or {}).get('fixtures') or {}).get('played', {}).get('total')}, "
                f"away={((away_stats or {}).get('fixtures') or {}).get('played', {}).get('total')})."
            ),
            "failure_stage": "season_team_stats",
            "provenance": {"provider": provider_name, "home_matches": len(home_history), "away_matches": len(away_history)},
        }

    home_feature = _current_team_feature(home_stats, f"{provider_name}_season_home")
    away_feature = _current_team_feature(away_stats, f"{provider_name}_season_away")
    if home_feature is None or away_feature is None:
        return {
            "reason": f"{provider_name} season goal averages are incomplete.",
            "failure_stage": "season_team_stats",
            "provenance": {"provider": provider_name},
        }

    recent_window = int(getattr(config, "RECENT_FORM_MATCHES", 8))
    recent_home = _recent_feature(
        home_team["id"],
        recent_window,
        fixture_date=fixture_date,
        team_name=home_team["name"],
        matches=home_history[-recent_window:],
    )
    recent_away = _recent_feature(
        away_team["id"],
        recent_window,
        fixture_date=fixture_date,
        team_name=away_team["name"],
        matches=away_history[-recent_window:],
    )
    if recent_home is None or recent_away is None:
        return {
            "reason": f"{provider_name} recent team form is incomplete.",
            "failure_stage": "recent_form",
            "provenance": {"provider": provider_name},
        }

    combined = {}
    for match in home_history + away_history:
        fixture_key = ((match.get("fixture") or {}).get("id"))
        if fixture_key is not None:
            combined[str(fixture_key)] = match
    h2h = _h2h_feature(
        home_team["id"],
        away_team["id"],
        getattr(config, "HEAD_TO_HEAD_MATCHES", 6),
        fixture_date=fixture_date,
        home_team_name=home_team["name"],
        away_team_name=away_team["name"],
        matches=list(combined.values()),
    )

    return {
        "home_feature": home_feature,
        "away_feature": away_feature,
        "recent_home": recent_home,
        "recent_away": recent_away,
        "h2h": h2h,
        "provenance": {
            "provider": provider_name,
            "statistics_source": (home_stats or {}).get("provider_provenance"),
            "home_matches_used": home_feature.get("matches"),
            "away_matches_used": away_feature.get("matches"),
            "h2h_meetings": (h2h or {}).get("meetings") if isinstance(h2h, dict) else 0,
        },
    }


def _estimate_avg_cards(team_stats):
    """
    Calculate observed yellow cards per played match.

    Missing card data returns None. No card value is fabricated.
    """
    if not isinstance(team_stats, dict):
        return None

    try:
        yellow = (
            team_stats
            .get("cards", {})
            .get("yellow", {})
        )

        if not isinstance(yellow, dict):
            return None

        total_yellow = 0.0
        found_card_values = False

        for value in yellow.values():
            if not isinstance(value, dict):
                continue

            total = value.get("total")

            if total is None or total == "":
                continue

            if isinstance(total, bool):
                return None

            total = float(total)

            if (
                not math.isfinite(total)
                or total < 0
            ):
                return None

            total_yellow += total
            found_card_values = True

        fixtures_played = int(
            team_stats
            .get("fixtures", {})
            .get("played", {})
            .get("total")
        )

        if (
            fixtures_played <= 0
            or not found_card_values
        ):
            return None

        return total_yellow / fixtures_played

    except (
        TypeError,
        ValueError,
        AttributeError,
    ):
        return None


# ----------------------------------------------------------------------
# Safest-pick construction
# ----------------------------------------------------------------------


def build_football_safest_candidates(markets):
    """Build validated candidate markets for safest_pick()."""
    if not isinstance(markets, dict):
        return []

    candidates = []

    def add_pair(prefix, values):
        if not isinstance(values, dict):
            return

        for key, probability in values.items():
            if not _valid_probability(
                probability
            ):
                continue

            label = (
                str(key)
                .replace("_", " ")
                .title()
            )

            candidates.append(
                (
                    f"{prefix}{label}",
                    float(probability),
                )
            )

    add_pair(
        "",
        markets.get("match_result"),
    )

    double_chance_labels = {
        "home_or_draw": "Home or Draw",
        "away_or_draw": "Away or Draw",
        "home_or_away": "Home or Away (no draw)",
    }

    double_chance = markets.get(
        "double_chance",
        {},
    )

    if isinstance(double_chance, dict):
        for key, label in double_chance_labels.items():
            probability = double_chance.get(key)

            if _valid_probability(
                probability
            ):
                candidates.append(
                    (
                        label,
                        float(probability),
                    )
                )

    add_pair(
        "",
        markets.get("over_under"),
    )

    add_pair(
        "BTTS ",
        markets.get("btts"),
    )

    add_pair(
        "",
        markets.get("team_goals"),
    )

    cards = markets.get("cards")

    if isinstance(cards, dict):
        over = cards.get("over")
        under = cards.get("under")
        line = cards.get("over_line")

        if _valid_probability(over):
            candidates.append(
                (
                    f"Over {line} Cards",
                    float(over),
                )
            )

        if _valid_probability(under):
            candidates.append(
                (
                    f"Under {line} Cards",
                    float(under),
                )
            )

    return candidates


# ----------------------------------------------------------------------
# Prediction construction
# ----------------------------------------------------------------------


def _fixture_identity(fixture):
    """
    Validate and extract the minimum fixture structure needed by the
    production prediction path.
    """
    if not isinstance(fixture, dict):
        raise ValueError(
            "fixture must be a dictionary."
        )

    fixture_data = fixture.get("fixture")
    teams = fixture.get("teams")
    league = fixture.get("league")

    if not isinstance(fixture_data, dict):
        raise ValueError(
            "fixture.fixture is missing."
        )

    if not isinstance(teams, dict):
        raise ValueError(
            "fixture.teams is missing."
        )

    if not isinstance(league, dict):
        raise ValueError(
            "fixture.league is missing."
        )

    home_team = teams.get("home")
    away_team = teams.get("away")

    if (
        not isinstance(home_team, dict)
        or not isinstance(away_team, dict)
    ):
        raise ValueError(
            "fixture home/away teams are missing."
        )

    required_home = (
        home_team.get("id"),
        home_team.get("name"),
    )

    required_away = (
        away_team.get("id"),
        away_team.get("name"),
    )

    if (
        required_home[0] is None
        or not required_home[1]
        or required_away[0] is None
        or not required_away[1]
    ):
        raise ValueError(
            "fixture team identity is incomplete."
        )

    if (
        fixture_data.get("id") is None
        or not fixture_data.get("date")
    ):
        raise ValueError(
            "fixture identity/date is incomplete."
        )

    if (
        league.get("id") is None
        or league.get("season") is None
        or not league.get("name")
    ):
        raise ValueError(
            "fixture league identity is incomplete."
        )

    return (
        fixture_data,
        home_team,
        away_team,
        league,
    )


def _insufficient_prediction(
    fixture,
    is_live,
    reason="Validated prediction inputs were unavailable.",
    failure_stage="insufficient_data",
    provider_meta=None,
):
    """Return a consistent non-prediction result."""
    (
        fixture_data,
        home_team,
        away_team,
        league,
    ) = _fixture_identity(fixture)

    prov_meta = provider_meta or fixture.get("provider_provenance") or {}
    now_utc = time_utils.format_utc_iso(datetime.now(timezone.utc))

    return {
        "fixture_id": fixture_data["id"],
        "date": fixture_data["date"],
        "home_team": home_team["name"],
        "away_team": away_team["name"],
        "home_team_id": home_team["id"],
        "away_team_id": away_team["id"],
        "league": league["name"],
        "markets": None,
        "confidence": None,
        "safest": None,
        "is_live": bool(is_live),
        "insufficient_data": True,
        "failure_stage": failure_stage,
        "reason": reason,
        "odds_comparison": None,
        "elo_cross_check": None,
        "provenance": {
            "provider": prov_meta.get("data_source") or prov_meta.get("provider") or "unknown",
            "fallback_used": prov_meta.get("fallback_used", False),
            "fallback_reason": prov_meta.get("fallback_reason"),
            "data_scope": f"league_{league.get('id')}_season_{league.get('season')}",
            "retrieved_at": now_utc,
            "as_of": now_utc,
        },
    }


def _retired_provider_opt_in_enabled():
    """True only for an explicitly authorized legacy/historical run.

    API-Football, football-data.org and API-Basketball are retired from active
    acquisition. The retired resolver and the legacy API-Basketball CLI paths
    stay reachable behind this single opt-in so historical work is preserved,
    but no default environment, scheduled workflow or Telegram operation can
    reach them.
    """
    return os.environ.get("ENABLE_RETIRED_PROVIDER_RESOLVER", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _load_active_calibrator(sport, league_id=None, season=None, cutoff_timestamp=None):
    """Load the promoted calibrator, or None when no version is active."""
    try:
        import calibration

        return calibration.load_active_calibrator(
            sport=sport,
            league_id=league_id,
            season=season,
            cutoff_timestamp=cutoff_timestamp,
        )
    except Exception:
        return None


def predict_fixture(
    fixture,
    league_avg_goals,
    fetch_odds=False,
    provider_meta=None,
):
    """
    Generate one authoritative football prediction.

    All production feature snapshots are converted to per-match
    averages before being handed to prediction_engine.
    """
    (
        fixture_data,
        home_team,
        away_team,
        league,
    ) = _fixture_identity(fixture)

    status = fixture_data.get(
        "status",
        {},
    )

    if not isinstance(status, dict):
        status = {}

    status_short = status.get(
        "short",
        "",
    )

    elapsed = status.get(
        "elapsed"
    )

    is_live = (
        status_short
        in FOOTBALL_LIVE_STATUSES
    )

    if (
        not _valid_nonnegative_number(
            league_avg_goals
        )
        or float(league_avg_goals) <= 0
    ):
        raise ValueError(
            "league_avg_goals must be a positive number."
        )

    league_avg_goals = float(
        league_avg_goals
    )

    prov_meta = provider_meta or fixture.get("provider_provenance") or {}
    provider_name = (
        prov_meta.get("provider")
        or prov_meta.get("data_source")
        or fixture.get("source")
        or ("api_football" if _retired_provider_opt_in_enabled() else "")
    )

    # Enforce Provider ID Isolation: a fixture's team ids belong to the namespace
    # that issued them and are never passed to another provider's endpoints.
    if provider_name == "football_data_org":
        return _insufficient_prediction(
            fixture,
            is_live,
            "Secondary provider fixture requires compatible team statistics features.",
            failure_stage="season_team_stats",
        )

    import historical_features
    import historical_h2h
    import team_identity

    c_home_id = team_identity.resolve_canonical_team_id(home_team["name"], provider_name, home_team["id"], league_id=league["id"])
    c_away_id = team_identity.resolve_canonical_team_id(away_team["name"], provider_name, away_team["id"], league_id=league["id"])

    if c_home_id is None or c_away_id is None:
        return _insufficient_prediction(
            fixture,
            is_live,
            f"Canonical team identity could not be established safely (home={c_home_id}, away={c_away_id}).",
            failure_stage="unresolved_team_identity",
            provider_meta=provider_meta,
        )

    cutoff = fixture_data.get("date")

    # Historical acquisition retired: predictions only read history. New completed
    # matches are persisted exclusively by the verified live-match lifecycle.

    # DATABASE FIRST: Retrieve team-centric history directly from stored database using canonical IDs
    home_db_matches = storage.get_team_historical_fixtures(c_home_id, cutoff=cutoff, limit=30)
    away_db_matches = storage.get_team_historical_fixtures(c_away_id, cutoff=cutoff, limit=30)

    # Combine unique DB fixtures for both teams
    seen_fids = set()
    db_fixtures = []
    for f in home_db_matches + away_db_matches + storage.get_historical_fixtures(league["id"], league["season"]):
        fid = f.get("fixture", {}).get("id")
        if fid and fid not in seen_fids:
            seen_fids.add(fid)
            db_fixtures.append(f)

    historical_snapshot = None
    recent_snapshot = None
    h2h_snapshot = None
    data_source = "internal_db"
    provider_feature_provenance = None

    min_matches = getattr(config, "MIN_HISTORICAL_SAMPLE", 5)
    if db_fixtures:
        historical_snapshot = historical_features.historical_feature_snapshot(
            db_fixtures,
            home_team["id"],
            away_team["id"],
            cutoff,
            minimum_matches=min_matches,
            canonical_home_id=c_home_id,
            canonical_away_id=c_away_id,
        )
        recent_snapshot = historical_features.fixture_recent_form(
            db_fixtures,
            home_team["id"],
            away_team["id"],
            cutoff,
            window=config.RECENT_FORM_MATCHES,
            minimum_matches=min_matches,
            canonical_home_id=c_home_id,
            canonical_away_id=c_away_id,
        )
        h2h_snapshot = historical_h2h.historical_h2h_snapshot(
            db_fixtures,
            home_team["id"],
            away_team["id"],
            cutoff,
            window=config.HEAD_TO_HEAD_MATCHES,
            minimum_matches=0,
            canonical_home_id=c_home_id,
            canonical_away_id=c_away_id,
        )

    if historical_snapshot is not None and recent_snapshot is not None:
        home_feature = historical_snapshot["home"]
        away_feature = historical_snapshot["away"]
        recent_home = recent_snapshot["home"]
        recent_away = recent_snapshot["away"]
        h2h = h2h_snapshot

        db_league_avg = historical_features.historical_league_avg_goals(db_fixtures, cutoff)
        if db_league_avg is not None and db_league_avg > 0:
            league_avg_goals = db_league_avg
    else:
        # Fall back to external provider API when DB history is insufficient
        data_source = provider_name

        # Keyless providers publish their own team history. Their team ids are
        # namespaced to the provider that issued the fixture, so the resolver
        # (which queries API-Football) must never be asked about them.
        if provider_name in ("espn_soccer", "fotmob"):
            bundle = _provider_prematch_features(
                provider_name,
                league,
                home_team,
                away_team,
                fixture_data.get("date"),
            )
            if bundle.get("reason"):
                return _insufficient_prediction(
                    fixture,
                    is_live,
                    bundle["reason"],
                    failure_stage=bundle.get("failure_stage", "season_team_stats"),
                    provider_meta=provider_meta,
                )
            home_feature = bundle["home_feature"]
            away_feature = bundle["away_feature"]
            recent_home = bundle["recent_home"]
            recent_away = bundle["recent_away"]
            h2h = bundle["h2h"]
            provider_feature_provenance = bundle.get("provenance")
        else:
            # API-Football and football-data.org are retired from active football
            # acquisition. Their resolver is reachable only for an explicitly
            # authorized legacy/historical run, so the autonomous lifecycle can
            # never treat a retired provider as a silent fallback.
            if not _retired_provider_opt_in_enabled():
                return _insufficient_prediction(
                    fixture,
                    is_live,
                    (
                        f"Fixture provider '{provider_name or 'unknown'}' is not an active football "
                        "acquisition channel (API-Football and football-data.org are retired)."
                    ),
                    failure_stage="provider_retired",
                    provider_meta=provider_meta,
                )

            from data_resolver import DataResolver

            resolver = DataResolver()
            home_stats = resolver.get_team_statistics(
                home_team["id"],
                league["id"],
                league["season"],
                team_name=home_team["name"],
            )

            away_stats = resolver.get_team_statistics(
                away_team["id"],
                league["id"],
                league["season"],
                team_name=away_team["name"],
            )

            home_feature = _current_team_feature(
                home_stats,
                "season_home",
            )

            away_feature = _current_team_feature(
                away_stats,
                "season_away",
            )

            if (
                home_feature is None
                or away_feature is None
            ):
                return _insufficient_prediction(
                    fixture,
                    is_live,
                    "Season team statistics are incomplete.",
                    failure_stage="season_team_stats",
                )

            recent_home = _recent_feature(
                home_team["id"],
                config.RECENT_FORM_MATCHES,
                league_id=league["id"],
                season=league["season"],
                fixture_date=fixture_data.get("date"),
                team_name=home_team["name"],
            )

            recent_away = _recent_feature(
                away_team["id"],
                config.RECENT_FORM_MATCHES,
                league_id=league["id"],
                season=league["season"],
                fixture_date=fixture_data.get("date"),
                team_name=away_team["name"],
            )

            if (
                recent_home is None
                or recent_away is None
            ):
                return _insufficient_prediction(
                    fixture,
                    is_live,
                    "Recent team form data is incomplete.",
                    failure_stage="recent_form",
                )

            h2h = _h2h_feature(
                home_team["id"],
                away_team["id"],
                config.HEAD_TO_HEAD_MATCHES,
                fixture_date=fixture_data.get("date"),
                home_team_name=home_team["name"],
                away_team_name=away_team["name"],
            )


    elo_snap = historical_elo.fixture_elo_snapshot(
        db_fixtures,
        home_team["id"],
        away_team["id"],
        cutoff,
        canonical_home_id=c_home_id,
        canonical_away_id=c_away_id,
    )
    home_elo = elo_snap["home_rating"]
    away_elo = elo_snap["away_rating"]

    elo_probabilities = (
        elo.win_draw_loss_probabilities(
            home_elo,
            away_elo,
        )
    )

    features = (
        prediction_engine.build_historical_features(
            historical_snapshot={
                "home": home_feature,
                "away": away_feature,
            },
            recent_snapshot={
                "home": recent_home,
                "away": recent_away,
            },
            h2h_snapshot=h2h,
            league_avg_goals=league_avg_goals,
        )
    )

    now_utc = time_utils.format_utc_iso(datetime.now(timezone.utc))
    prediction = (
        prediction_engine.predict_from_features(
            features,
            elo_probabilities=elo_probabilities,
            elo_weight=config.ELO_BLEND_WEIGHT,
            calibrator=_load_active_calibrator("football", league["id"], league["season"], now_utc),
            prediction_timestamp=now_utc,
            data_cutoff_timestamp=now_utc,
            fixture_id=fixture_data["id"],
            league_id=league["id"],
            season=league["season"],
        )
    )

    if not isinstance(prediction, dict):
        raise ValueError(
            "prediction_engine returned an invalid result."
        )

    # Immutable snapshot payload: the exact features and Elo inputs supplied to
    # the model, never a later reconstruction of database state.
    prediction["model_inputs"] = {
        "features": dict(features),
        "elo_probabilities": dict(elo_probabilities) if elo_probabilities is not None else None,
        "elo_weight": config.ELO_BLEND_WEIGHT,
        "prediction_timestamp": now_utc,
        "data_cutoff_timestamp": now_utc,
        "model_version": getattr(config, "MODEL_VERSION", None),
        "feature_version": getattr(config, "FEATURE_VERSION", None),
    }

    prov_meta = provider_meta or {}
    provenance_info = {
        "provider": data_source,
        "fallback_used": prov_meta.get("fallback_used", False),
        "fallback_reason": prov_meta.get("fallback_reason"),
        "data_scope": f"league_{league['id']}_season_{league['season']}",
        "retrieved_at": now_utc,
        "as_of": now_utc,
    }
    if provider_feature_provenance:
        provenance_info["provider_statistics"] = provider_feature_provenance
    prediction["provenance"] = provenance_info

    if is_live:
        current_home_goals = (
            fixture.get("goals") or {}
        ).get("home")

        current_away_goals = (
            fixture.get("goals") or {}
        ).get("away")

        if not (
            _valid_nonnegative_number(
                current_home_goals
            )
            and _valid_nonnegative_number(
                current_away_goals
            )
        ):
            # An in-play fixture without a trustworthy current score is refused
            # instead of being predicted as 0-0, which would fabricate a match
            # state that the provider never reported.
            raise ValueError(
                "Live fixture is missing a valid current score."
            )

        markets = (
            live_model.live_market_probabilities(
                prediction[
                    "expected_goals"
                ]["home"],
                prediction[
                    "expected_goals"
                ]["away"],
                elapsed,
                status_short,
                current_home_goals,
                current_away_goals,
            )
        )

        live_calib_meta = {
            "calibration_version": prediction.get("calibration_version") or getattr(config, "CALIBRATION_VERSION", "v3.0.0"),
            "calibration_method": "NONE",
            "calibration_status": "UNAVAILABLE",
            "calibration_dataset_identity": f"football_{league['id']}_{league['season']}",
            "calibration_cutoff_timestamp": now_utc,
            "prediction_timestamp": now_utc,
            "calibration_timestamp": now_utc,
        }

        mr_live = markets.get("match_result", {}) if isinstance(markets, dict) else {}
        top_p_live = max(mr_live.values()) if (isinstance(mr_live, dict) and mr_live) else 0.0
        live_sample_count = features.get("sample_count", 0)

        live_unc_info = uncertainty.calculate_uncertainty(
            feature_coverage=features.get("feature_coverage", 0.85),
            sample_count=live_sample_count,
            top_probability=top_p_live,
            calibration_status="UNAVAILABLE",
            odds_status="MISSING",
            is_live=True,
        )
        live_gate_res = quality_gate.evaluate_quality_gate(
            uncertainty_info=live_unc_info,
            probability_valid=True,
            odds_status="MISSING",
            calibration_status="UNAVAILABLE",
        )
        prediction = prediction_contract.build_prediction_contract(
            sport="football",
            fixture_id=fixture_data["id"],
            league_id=league["id"],
            season=league["season"],
            raw_markets=markets,
            calibrated_markets={},
            calibration_metadata=live_calib_meta,
            market_analysis={},
            uncertainty_info=live_unc_info,
            quality_gate_result=live_gate_res,
            data_cutoff_timestamp=now_utc,
            prediction_timestamp=now_utc,
            home_team=home_team["name"],
            away_team=away_team["name"],
            league_name=league["name"],
            additional_metadata={
                "is_live": True,
                "elapsed": elapsed,
                "status_short": status_short,
                "current_score": {"home": current_home_goals, "away": current_away_goals},
            },
        )
        prediction["prediction_context"] = "LIVE"

    else:
        markets = dict(
            prediction.get(
                "markets",
                {},
            )
        )

        markets["is_live"] = False

        home_cards = None
        away_cards = None

        if data_source == "internal_db" and db_fixtures:
            home_cards = _estimate_avg_cards_from_db(db_fixtures, home_team["id"], cutoff)
            away_cards = _estimate_avg_cards_from_db(db_fixtures, away_team["id"], cutoff)
        elif "home_stats" in locals() and "away_stats" in locals():
            home_cards = _estimate_avg_cards(home_stats)
            away_cards = _estimate_avg_cards(away_stats)

        if (
            home_cards is not None
            and away_cards is not None
        ):
            markets["cards"] = (
                poisson_model.cards_market(
                    home_cards,
                    away_cards,
                )
            )

    # Knowledge context is provenance, never a prediction input. It records
    # whether the competition edition and participant universe are confirmed,
    # provisional or unknown, and whether the resolved canonical clubs belong to
    # a verified roster when the catalogue has one.
    try:
        import sports_knowledge

        prediction["sports_knowledge_context"] = sports_knowledge.prediction_context(
            "football",
            league["id"],
            league["season"],
            team_ids=[c_home_id, c_away_id],
        )
    except Exception:
        prediction["sports_knowledge_context"] = {
            "source": "sports_knowledge",
            "evidence_status": sports_knowledge.EVIDENCE_UNKNOWN if "sports_knowledge" in locals() else "UNKNOWN",
        }

    if not isinstance(markets, dict):
        raise ValueError(
            "Prediction markets are invalid."
        )

    match_result = markets.get(
        "match_result"
    )

    if not isinstance(match_result, dict):
        raise ValueError(
            "Prediction is missing match_result probabilities."
        )

    cal_status = prediction.get("calibration_metadata", {}).get("calibration_status") if isinstance(prediction, dict) else "UNAVAILABLE"
    conf = confidence.confidence_flag(
        match_result,
        calibration_status=cal_status,
    )

    safest = confidence.safest_pick(
        build_football_safest_candidates(
            markets
        )
    )

    odds_comparison = None

    if fetch_odds:
        sport_key = (
            config.LEAGUE_ID_TO_ODDS_SPORT_KEY.get(
                league["id"]
            )
        )

        if sport_key:
            try:
                odds_comparison = (
                    odds_api.get_odds_for_match(
                        sport_key,
                        home_team["name"],
                        away_team["name"],
                    )
                )
            except requests.exceptions.RequestException as exc:
                print(
                    f"  Odds lookup failed: {exc}"
                )

    return {
        "fixture_id": fixture_data["id"],
        "date": fixture_data["date"],
        "home_team": home_team["name"],
        "away_team": away_team["name"],
        "home_team_id": home_team["id"],
        "away_team_id": away_team["id"],
        "league": league["name"],
        "markets": markets,
        "confidence": conf,
        "safest": safest,
        "is_live": is_live,
        "insufficient_data": False,
        "odds_comparison": odds_comparison,
        "elo_cross_check": elo_probabilities,
        "provenance": provenance_info,
        "feature_snapshot": {
            "season": {
                "home": home_feature,
                "away": away_feature,
            },
            "recent": {
                "home": recent_home,
                "away": recent_away,
            },
            "h2h": h2h,
            "league_avg_goals": league_avg_goals,
        },
        "prediction_record": prediction,
    }


# ----------------------------------------------------------------------
# Presentation
# ----------------------------------------------------------------------


def print_prediction(pred):
    """Print one production prediction safely."""
    if not isinstance(pred, dict):
        raise ValueError(
            "Prediction must be a dictionary."
        )

    if pred.get("insufficient_data"):
        print(
            f"\n{pred.get('home_team')} vs "
            f"{pred.get('away_team')} "
            f"({pred.get('league')})"
        )
        print(
            "  Prediction unavailable: "
            f"{pred.get('reason', 'insufficient data')}"
        )
        return

    markets = pred["markets"]
    confidence_data = pred["confidence"]
    safest = pred["safest"]

    print(
        f"\n{pred['home_team']} vs "
        f"{pred['away_team']} "
        f"({pred['league']})"
    )

    if pred.get("is_live"):
        print(
            f"  LIVE - "
            f"{markets.get('minutes_elapsed', '?')}' "
            f"(est. "
            f"{markets.get('minutes_remaining_estimate', '?')} "
            f"min remaining)"
        )

        score = markets.get(
            "current_score",
            {},
        )

        print(
            f"  Current score: "
            f"{score.get('home', 0)} - "
            f"{score.get('away', 0)}"
        )

        additional = markets.get(
            "expected_additional_goals",
            {},
        )

        print(
            f"  Expected additional goals: "
            f"{additional.get('home', 0):.2f} - "
            f"{additional.get('away', 0):.2f}"
        )

    else:
        expected = markets.get(
            "expected_goals",
            {},
        )

        print(
            f"  Expected goals: "
            f"{expected.get('home', 0):.2f} - "
            f"{expected.get('away', 0):.2f}"
        )

    result = markets.get(
        "match_result",
        {},
    )

    print(
        f"  Win/Draw/Loss: "
        f"Home {result.get('home_win', 0):.0%} | "
        f"Draw {result.get('draw', 0):.0%} | "
        f"Away {result.get('away_win', 0):.0%}"
    )

    over_under = markets.get(
        "over_under",
        {},
    )

    if (
        isinstance(over_under, dict)
        and "over_2_5" in over_under
        and "under_2_5" in over_under
    ):
        print(
            f"  Over/Under 2.5: "
            f"Over {over_under['over_2_5']:.0%} | "
            f"Under {over_under['under_2_5']:.0%}"
        )

    btts = markets.get(
        "btts",
        {},
    )

    if (
        isinstance(btts, dict)
        and "yes" in btts
        and "no" in btts
    ):
        print(
            f"  BTTS: "
            f"Yes {btts['yes']:.0%} | "
            f"No {btts['no']:.0%}"
        )

    cards = markets.get("cards")

    if isinstance(cards, dict):
        print(
            f"  Cards: "
            f"Over {cards.get('over_line')}: "
            f"{cards.get('over', 0):.0%} | "
            f"Under: "
            f"{cards.get('under', 0):.0%}"
        )

    scorelines = markets.get(
        "top_scorelines",
        [],
    )

    if isinstance(scorelines, list) and scorelines:
        top = scorelines[0]

        if isinstance(top, dict):
            print(
                f"  Top scoreline: "
                f"{top.get('score')} "
                f"({top.get('probability', 0):.0%})"
            )

    if isinstance(confidence_data, dict):
        print(
            f"  Confidence: "
            f"{confidence_data.get('emoji', '')} "
            f"{confidence_data.get('label', '')} "
            f"(pick: "
            f"{confidence_data.get('top_pick', '')}, "
            f"{confidence_data.get('top_probability', 0):.0%})"
        )

    if safest:
        if isinstance(safest, dict) and "by_market" in safest:
            formatted_picks = ", ".join(f"{v['label']} ({v['probability']:.0%})" for v in safest["by_market"].values() if isinstance(v, dict) and "label" in v)
            print(f"  Safest generated markets: {formatted_picks}")
        elif isinstance(safest, dict) and "label" in safest:
            print(f"  Safest generated market: {safest['label']} ({safest['probability']:.0%})")
        else:
            print(f"  Safest generated market: {safest}")

    elo_data = pred.get(
        "elo_cross_check"
    )

    if isinstance(elo_data, dict):
        print(
            f"  Elo pre-blend: "
            f"Home {elo_data.get('home', 0):.0%} | "
            f"Draw {elo_data.get('draw', 0):.0%} | "
            f"Away {elo_data.get('away', 0):.0%}"
        )

    odds = pred.get(
        "odds_comparison"
    )

    if isinstance(odds, dict):
        print(
            f"  Market odds: "
            f"Home {odds.get('implied_home_win', 0):.0%} | "
            f"Draw {odds.get('implied_draw', 0):.0%} | "
            f"Away {odds.get('implied_away_win', 0):.0%}"
        )


# ----------------------------------------------------------------------
# Football daily prediction
# ----------------------------------------------------------------------

def run_daily(
    date_str,
    league_id=None,
    limit=None,
    fetch_odds=False,
):
    """
    Generate and persist football predictions for a date.

    Only configured leagues are allowed. Finished fixtures are excluded.
    Predictions with insufficient validated data are not persisted.
    """
    validate_date_string(date_str)
    validate_positive_int(limit, "limit")
    validate_allowed_league(league_id)

    storage.init_db()

    from data_resolver import DataResolver
    resolver = DataResolver()
    fixtures, resolver_meta = resolver.get_fixtures_for_date(
        date_str,
        league_id=league_id,
    )

    # Enforce the configured league allow-list even when the API
    # returns more leagues than requested.
    fixtures = [
        fixture
        for fixture in fixtures or []
        if fixture.get("league", {}).get("id")
        in config.ALLOWED_LEAGUE_IDS
    ]

    # Do not create a new prediction for an already-finished fixture.
    fixtures = [
        fixture
        for fixture in fixtures
        if fixture.get("fixture", {})
        .get("status", {})
        .get("short")
        not in FOOTBALL_FINISHED_STATUSES
    ]

    if limit is not None:
        fixtures = fixtures[:limit]

    if not fixtures:
        print(
            f"No eligible football fixtures "
            f"found for {date_str}."
        )
        return

    print(
        f"Found {len(fixtures)} "
        f"eligible football fixture(s) "
        f"for {date_str}."
    )

    predicted_count = 0
    skipped_no_data = 0
    skipped_errors = 0
    quota_hit = False

    for fixture in fixtures:
        if quota_hit:
            print(
                "  Skipping remaining fixtures - "
                "daily API quota appears exhausted."
            )
            break

        try:
            league = fixture.get(
                "league",
                {},
            )

            league_id_value = league.get("id")
            season = league.get("season")

            if (
                league_id_value
                not in config.ALLOWED_LEAGUE_IDS
            ):
                continue

            if (
                isinstance(season, bool)
                or not isinstance(season, int)
                or season < 1900
            ):
                print(
                    "  Skipped a fixture: "
                    "invalid league season."
                )
                skipped_errors += 1
                continue

            league_avg = get_league_avg_goals(
                league_id_value,
                season,
            )

            prediction = predict_fixture(
                fixture,
                league_avg,
                fetch_odds=fetch_odds,
                provider_meta=resolver_meta,
            )

            if prediction["insufficient_data"]:
                print(
                    f"\n{prediction['home_team']} "
                    f"vs "
                    f"{prediction['away_team']} "
                    f"({prediction['league']})"
                )

                print(
                    "  Skipped: insufficient "
                    "validated team data."
                )

                skipped_no_data += 1
                continue

            print_prediction(prediction)

            prediction_context = "LIVE" if prediction.get("is_live") else "PRE_MATCH"
            rec = prediction.get("prediction_record") or prediction
            storage.save_prediction(
                fixture_id=prediction["fixture_id"],
                match_date=prediction["date"],
                home_team=prediction["home_team"],
                away_team=prediction["away_team"],
                league=prediction["league"],
                markets=prediction["markets"],
                confidence=prediction["confidence"],
                home_team_id=prediction["home_team_id"],
                away_team_id=prediction["away_team_id"],
                odds_comparison=prediction.get(
                    "odds_comparison"
                ),
                prediction_context=prediction_context,
                prediction_record=rec,
                features=(
                    rec.get("model_inputs", {}).get("features")
                    if isinstance(rec.get("model_inputs"), dict)
                    else rec.get("features")
                ),
                model_inputs=rec.get("model_inputs"),
                idempotency_key=(
                    f"football:{prediction['fixture_id']}:{prediction_context}:"
                    f"{prediction['date']}:{time_utils.format_utc_iso(datetime.now(timezone.utc))[:16]}"
                ),
            )

            storage.save_prediction_snapshot(
                fixture_id=prediction["fixture_id"],
                prediction_timestamp=time_utils.format_utc_iso(datetime.now(timezone.utc)),
                kickoff_at=prediction["date"],
                sport="football",
                league_id=league_id_value,
                season=season,
                home_team=prediction["home_team"],
                away_team=prediction["away_team"],
                prediction_context=prediction_context,
                prediction_record=rec,
            )

            predicted_count += 1

        except requests.exceptions.HTTPError as exc:
            if (
                exc.response is not None
                and exc.response.status_code == 429
            ):
                print(
                    "  Skipped a fixture: "
                    "daily API quota exhausted (429)."
                )
                quota_hit = True
            else:
                print(
                    f"  Skipped a fixture due "
                    f"to an HTTP API error: {exc}"
                )
                skipped_errors += 1

        except requests.exceptions.RequestException as exc:
            print(
                f"  Skipped a fixture due "
                f"to a request error: {exc}"
            )
            skipped_errors += 1

        except APIFootballError as exc:
            message = str(exc)

            if (
                "429" in message
                or "rate limit" in message.lower()
                or "quota" in message.lower()
            ):
                print(
                    "  Daily API quota appears exhausted."
                )
                quota_hit = True
            else:
                print(
                    f"  Skipped a fixture due "
                    f"to an API/data error: {exc}"
                )

            skipped_errors += 1

    print(
        f"\nSuccessfully predicted "
        f"{predicted_count} of "
        f"{len(fixtures)} fixture(s)."
    )

    if skipped_no_data:
        print(
            f"Skipped {skipped_no_data} "
            f"fixture(s) due to insufficient data."
        )

    if skipped_errors:
        print(
            f"Skipped {skipped_errors} "
            f"fixture(s) due to errors."
        )


def run_grading():
    """
    Grade all pending football predictions whose fixtures have finished.

    Uses batched API requests (batch_size=20) via DataResolver.get_enriched_fixtures
    to minimize API credit consumption.
    """
    storage.init_db()

    pending = storage.get_pending_fixtures()

    if not pending:
        print("No pending predictions to grade.")
        return

    # Deduplicate pending fixture IDs while preserving fixture info
    seen = set()
    unique_pending = []
    for item in pending:
        fid = item[0]
        if fid not in seen:
            seen.add(fid)
            unique_pending.append(item)

    pending_ids = [item[0] for item in unique_pending]

    graded_count = 0
    skipped_count = 0

    from data_resolver import DataResolver
    resolver = DataResolver()

    try:
        enriched_results = resolver.get_enriched_fixtures(pending_ids, batch_size=20)
    except APIFootballQuotaExhaustedError:
        print("Daily API quota exhausted during grading batch fetch.")
        enriched_results = {}
    except Exception as exc:
        print(f"Error fetching batch fixture results for grading: {exc}")
        enriched_results = {}

    for fixture_id, match_date, home_team, away_team in unique_pending:
        result = enriched_results.get(fixture_id)

        if not result or not isinstance(result, dict):
            skipped_count += 1
            continue

        status_short = result.get("fixture", {}).get("status", {}).get("short")
        if status_short not in {"FT", "AET", "PEN"}:
            skipped_count += 1
            continue

        home_goals = result.get("goals", {}).get("home")
        away_goals = result.get("goals", {}).get("away")

        if not _valid_goal(home_goals) or not _valid_goal(away_goals):
            skipped_count += 1
            continue

        try:
            storage.record_result(fixture_id, int(home_goals), int(away_goals))
            print(f"Graded: {home_team} {int(home_goals)}-{int(away_goals)} {away_team}")
            graded_count += 1
        except Exception as exc:
            print(f"Could not grade {home_team} vs {away_team}: {exc}")
            skipped_count += 1

    print(f"\nGraded {graded_count} of {len(unique_pending)} pending fixture(s).")
    if skipped_count:
        print(f"Skipped {skipped_count} fixture(s) that were not ready or valid.")


# ----------------------------------------------------------------------
# Cleanup / reporting
# ----------------------------------------------------------------------

def run_cleanup(confirm=False):
    """
    Cleanup is destructive.

    It therefore requires explicit confirmation from the CLI.
    """
    storage.init_db()

    if not confirm:
        print(
            "Cleanup is disabled by default. "
            "No predictions were deleted."
        )
        print(
            "Use --cleanup --confirm-cleanup "
            "only after reviewing the target policy."
        )
        return

    keep_keywords = [
        "Premier League",
        "La Liga",
        "Serie A",
        "Bundesliga",
        "Ligue 1",
        "Champions League",
        "Europa League",
        "Nations League",
        "World Cup",
        "Euro",
    ]

    deleted, total = (
        storage.cleanup_non_target_leagues(
            keep_keywords
        )
    )

    print(
        f"Removed {deleted} of {total} "
        "predictions from leagues outside "
        "your current tracked list."
    )

    print(
        f"Kept {total - deleted} "
        "prediction(s) from your tracked leagues."
    )


def run_accuracy_report():
    storage.init_db()

    summary = storage.accuracy_summary()

    if summary["total_graded"] == 0:
        print(
            "No graded predictions yet - "
            "run --grade after matches finish."
        )
        return

    print(
        f"Total graded predictions: "
        f"{summary['total_graded']}"
    )

    print(
        f"Overall accuracy "
        f"(top pick correct): "
        f"{summary['overall_accuracy']:.1%}"
    )

    print(
        "\nAccuracy by confidence level:"
    )

    for label, stats in (
        summary.get(
            "by_confidence",
            {},
        ).items()
    ):
        print(
            f"  {label}: "
            f"{stats['accuracy']:.1%} "
            f"({stats['count']} predictions)"
        )


def run_backtest_command(
    league_id,
    season,
    sample_size=20,
):
    validate_positive_int(
        sample_size,
        "sample_size",
    )

    if league_id is None:
        league_id = config.ALLOWED_LEAGUE_IDS[0]

    validate_allowed_league(league_id)

    if season is None:
        season = (
            datetime.now(
                timezone.utc
            ).year - 1
        )

    if (
        isinstance(season, bool)
        or not isinstance(season, int)
        or season < 1900
    ):
        raise ValueError(
            "season must be a valid integer year."
        )

    print(
        f"Running backtest: "
        f"league {league_id}, "
        f"season {season}, "
        f"sample size {sample_size}..."
    )

    result = backtest.run_real_backtest(
        league_id,
        season,
        sample_size,
    )

    if result.get("graded", 0) == 0:
        print(
            "No matches could be backtested."
        )
        return 1 if result.get("status") == "PERSISTENCE_FAILED" or result.get("persisted") is False else 0

    print(
        f"\nBacktest accuracy: "
        f"{result['accuracy']:.1%} "
        f"({result['correct']}/"
        f"{result['graded']})"
    )

    print("\nSample results:")

    for entry in result["log"][:10]:
        mark = (
            "✓"
            if entry["correct"]
            else "✗"
        )

        print(
            f"  {mark} "
            f"{entry['match']} | "
            f"predicted: "
            f"{entry['predicted']}"
        )

    if result.get("status") == "PERSISTENCE_FAILED" or result.get("persisted") is False:
        print("\nERROR: Backtest run failed to persist to database.", file=sys.stderr)
        return 1

    return 0


def run_find_league(name):
    resolver = DataResolver()
    results = resolver.search_leagues(name)

    if not results:
        print(
            f"No leagues found matching "
            f"'{name}'."
        )
        return

    print(
        f"Matches for '{name}':"
    )

    for result in results:
        league = result.get("league", {})
        country = result.get(
            "country",
            {},
        ).get(
            "name",
            "",
        )

        if not league:
            continue

        print(
            f"  ID {league.get('id')}: "
            f"{league.get('name')} "
            f"({country})"
        )


def run_check_coverage(league_id):
    validate_allowed_league(league_id)

    resolver = DataResolver()
    seasons = resolver.get_league_coverage(
        league_id
    )

    if not seasons:
        print(
            f"No season data found "
            f"for league {league_id}."
        )
        return

    print(
        f"Seasons available for "
        f"league {league_id}:"
    )

    for season in seasons:
        year = season.get("year")
        current = season.get("current")
        coverage = season.get(
            "coverage",
            {},
        )

        fixtures = coverage.get(
            "fixtures",
            {},
        )

        print(
            f"  Year {year} "
            f"{'(current)' if current else ''}: "
            f"fixtures events="
            f"{fixtures.get('events')}, "
            f"stats="
            f"{fixtures.get('statistics_fixtures')}, "
            f"standings="
            f"{coverage.get('standings')}"
        )


def run_raw_debug(
    league_id,
    season,
):
    if (
        isinstance(season, bool)
        or not isinstance(season, int)
        or season < 1900
    ):
        raise ValueError(
            "season must be a valid integer year."
        )

    resolver = DataResolver()
    data = resolver.raw_debug_call(
        "fixtures",
        {
            "league": league_id,
            "season": season,
        },
    )

    print("Full raw response:")

    print(
        f"  results: "
        f"{data.get('results')}"
    )

    print(
        f"  errors: "
        f"{data.get('errors')}"
    )

    print(
        f"  paging: "
        f"{data.get('paging')}"
    )

    print(
        f"  parameters: "
        f"{data.get('parameters')}"
    )

    print(
        f"  response length: "
        f"{len(data.get('response', []))}"
    )


# ----------------------------------------------------------------------
# Basketball
# ----------------------------------------------------------------------

def run_daily_basketball(
    date_str,
    limit=None,
):
    if not _retired_provider_opt_in_enabled():
        raise SystemExit(
            "Basketball acquisition now runs on ESPN NBA through the autonomous lifecycle. "
            "The legacy API-Basketball CLI path is retired from active operations; set "
            "ENABLE_RETIRED_PROVIDER_RESOLVER=1 only for an authorized historical run."
        )
    validate_date_string(date_str)
    validate_positive_int(limit, "limit")

    storage.init_basketball_db()

    league_id = (
        config.ALLOWED_BASKETBALL_LEAGUE_IDS[0]
    )

    games = basketball_api.get_games_by_date(
        date_str,
        league_id,
    )

    games = [
        game
        for game in games or []
        if game.get("status", {}).get("short")
        not in BASKETBALL_FINISHED_STATUSES
    ]

    if limit is not None:
        games = games[:limit]

    if not games:
        print(
            f"No basketball games found "
            f"for {date_str}."
        )
        return

    print(
        f"Found {len(games)} "
        f"basketball game(s) for "
        f"{date_str}."
    )

    quota_hit = False
    predicted_count = 0
    skipped_count = 0

    now_utc = time_utils.format_utc_iso(datetime.now(timezone.utc))
    for game in games:
        if quota_hit:
            break

        try:
            prediction = (
                basketball_model.predict_game(
                    game,
                    prediction_timestamp=now_utc,
                    data_cutoff_timestamp=now_utc,
                    calibrator=_load_active_calibrator(
                        "basketball",
                        league_id,
                        game.get("league", {}).get("season") if isinstance(game.get("league"), dict) else None,
                        now_utc,
                    ),
                )
            )

            if not isinstance(prediction, dict):
                raise RuntimeError(
                    "Basketball model returned "
                    "an invalid prediction object."
                )

            basketball_model.print_prediction(
                prediction
            )

            prediction_context = "LIVE" if prediction.get("is_live") else "PRE_MATCH"
            storage.save_basketball_prediction(
                game_id=prediction["game_id"],
                game_date=prediction.get("date") or prediction.get("data_cutoff_timestamp") or game.get("date"),
                home_team=prediction["home_team"],
                away_team=prediction["away_team"],
                league=prediction["league"],
                markets=prediction["markets"],
                confidence=prediction["confidence"],
                prediction_context=prediction_context,
                prediction_record=prediction,
                features=prediction.get("model_inputs"),
                model_inputs=prediction.get("model_inputs"),
                idempotency_key=(
                    f"basketball:{prediction['game_id']}:{prediction_context}:"
                    f"{prediction.get('date') or now_utc[:10]}"
                ),
            )

            storage.save_prediction_snapshot(
                fixture_id=prediction["game_id"],
                prediction_timestamp=now_utc,
                kickoff_at=prediction.get("date") or prediction.get("data_cutoff_timestamp") or game.get("date"),
                sport="basketball",
                league_id=league_id,
                season=game.get("league", {}).get("season") if isinstance(game.get("league"), dict) else None,
                home_team=prediction["home_team"],
                away_team=prediction["away_team"],
                prediction_context=prediction_context,
                prediction_record=prediction,
            )

            predicted_count += 1

        except requests.exceptions.HTTPError as exc:
            if (
                exc.response is not None
                and exc.response.status_code == 429
            ):
                print(
                    "  Skipped a game: "
                    "daily API quota exhausted (429)."
                )
                quota_hit = True
            else:
                print(
                    f"  Skipped a game due "
                    f"to an API error: {exc}"
                )
                skipped_count += 1

        except requests.exceptions.RequestException as exc:
            print(
                f"  Skipped a game due "
                f"to a request error: {exc}"
            )
            skipped_count += 1

        except RuntimeError as exc:
            print(
                f"  Skipped a game due "
                f"to a model/API error: {exc}"
            )
            skipped_count += 1

    print(
        f"\nSuccessfully predicted "
        f"{predicted_count} of "
        f"{len(games)} game(s)."
    )

    if skipped_count:
        print(
            f"Skipped {skipped_count} "
            f"game(s) due to errors."
        )


def run_grading_basketball():
    if not _retired_provider_opt_in_enabled():
        raise SystemExit(
            "Basketball grading now runs on ESPN NBA results through the autonomous "
            "lifecycle. The legacy API-Basketball grading path is retired from active "
            "operations; set ENABLE_RETIRED_PROVIDER_RESOLVER=1 only for an authorized "
            "historical run."
        )
    storage.init_basketball_db()

    pending = (
        storage.get_pending_basketball_games()
    )

    if not pending:
        print(
            "No pending basketball "
            "predictions to grade."
        )
        return

    graded_count = 0
    skipped_count = 0
    quota_hit = False

    for (
        game_id,
        game_date,
        home_team,
        away_team,
    ) in pending:

        if quota_hit:
            break

        try:
            result = (
                basketball_api.get_game_result(
                    game_id
                )
            )

            if not result:
                skipped_count += 1
                continue
        
            status_short = (
                result
                .get("status", {})
                .get("short")
            ) 
            
            if status_short not in {
                "FT",
                "AOT",
            }:
                skipped_count += 1
                continue

            home_points = (
                result
                .get("scores", {})
                .get("home", {})
                .get("total")
            )

            away_points = (
                result
                .get("scores", {})
                .get("away", {})
                .get("total")
            )

            if (
                not _valid_goal(home_points)
                or not _valid_goal(away_points)
            ):
                skipped_count += 1
                continue

            storage.record_basketball_result(
                game_id,
                int(home_points),
                int(away_points),
            )

            print(
                f"Graded: "
                f"{home_team} "
                f"{int(home_points)}-"
                f"{int(away_points)} "
                f"{away_team}"
            )

            graded_count += 1

        except requests.exceptions.HTTPError as exc:
            if (
                exc.response is not None
                and exc.response.status_code == 429
            ):
                print(
                    "Daily API quota exhausted "
                    "(429)."
                )
                quota_hit = True
            else:
                print(
                    f"Could not grade "
                    f"{home_team} vs "
                    f"{away_team}: {exc}"
                )
                skipped_count += 1

        except requests.exceptions.RequestException as exc:
            print(
                f"Could not grade "
                f"{home_team} vs "
                f"{away_team}: {exc}"
            )
            skipped_count += 1

        except RuntimeError as exc:
            print(
                f"Could not grade "
                f"{home_team} vs "
                f"{away_team}: {exc}"
            )
            skipped_count += 1

    print(
        f"\nGraded {graded_count} of "
        f"{len(pending)} pending game(s)."
    )

    if skipped_count:
        print(
            f"Skipped {skipped_count} "
            f"game(s) that were not ready or valid."
        )


def run_accuracy_report_basketball():
    storage.init_basketball_db()

    summary = (
        storage.basketball_accuracy_summary()
    )

    if summary["total_graded"] == 0:
        print(
            "No graded basketball "
            "predictions yet."
        )
        return

    print(
        f"Total graded basketball "
        f"predictions: "
        f"{summary['total_graded']}"
    )

    print(
        f"Overall accuracy "
        f"(top pick correct): "
        f"{summary['overall_accuracy']:.1%}"
    )

    print(
        "\nAccuracy by confidence level:"
    )

    for label, stats in (
        summary.get(
            "by_confidence",
            {},
        ).items()
    ):
        print(
            f"  {label}: "
            f"{stats['accuracy']:.1%} "
            f"({stats['count']} predictions)"
        )


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        description="Sports prediction agent"
    )

    parser.add_argument(
        "--sport",
        choices=[
            "football",
            "basketball",
        ],
        default="football",
    )

    parser.add_argument(
        "--date",
        help="Date in YYYY-MM-DD format.",
    )

    parser.add_argument(
        "--league",
        type=int,
        help="Football league ID.",
    )

    parser.add_argument(
        "--league-name",
        help="Football league name.",
    )

    parser.add_argument(
        "--limit",
        type=int,
        help="Maximum number of matches/games.",
    )

    parser.add_argument(
        "--grade",
        action="store_true",
        help="Grade completed predictions.",
    )

    parser.add_argument(
        "--accuracy",
        action="store_true",
        help="Show prediction accuracy.",
    )

    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="Request prediction cleanup.",
    )

    parser.add_argument(
        "--confirm-cleanup",
        action="store_true",
        help=(
            "Explicitly authorize destructive cleanup."
        ),
    )

    parser.add_argument(
        "--with-odds",
        action="store_true",
        help="Fetch bookmaker odds for comparison.",
    )

    parser.add_argument(
        "--backtest",
        action="store_true",
        help="Run a historical backtest.",
    )

    parser.add_argument(
        "--historical-sync",
        action="store_true",
        help="Acquire historical league data.",
    )

    parser.add_argument(
        "--historical-queue",
        action="store_true",
        help="Run historical acquisition queue across configured leagues.",
    )

    parser.add_argument(
        "--dataset-status",
        action="store_true",
        help="Check historical dataset status.",
    )

    parser.add_argument(
        "--verify-historical-datasets",
        action="store_true",
        help="Verify persisted historical datasets and manifest statuses.",
    )

    parser.add_argument(
        "--provider-health",
        action="store_true",
        help="Print persisted provider health and registry capability states.",
    )

    parser.add_argument(
        "--lifecycle-events",
        action="store_true",
        help="Print structured lifecycle event metrics.",
    )

    parser.add_argument(
        "--report-nba-phase-recovery",
        action="store_true",
        help="Compare persisted NBA identities with fresh ESPN identities (read-only).",
    )

    parser.add_argument(
        "--report-football-reconciliation",
        action="store_true",
        help="Reconcile every persisted football manifest with its stored records (read-only).",
    )

    parser.add_argument(
        "--report-basketball-reconciliation",
        action="store_true",
        help="Reconcile every persisted basketball manifest and phase count (read-only).",
    )

    parser.add_argument(
        "--report-team-identity-conflicts",
        action="store_true",
        help="Report conflicting team identity mappings and proposed reconciliation (read-only).",
    )

    parser.add_argument(
        "--backtest-history",
        action="store_true",
        help="Show past backtest runs.",
    )

    parser.add_argument(
        "--with-enrichment",
        action="store_true",
        help="Fetch statistical enrichment during sync.",
    )

    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Force re-fetch dataset during sync.",
    )

    parser.add_argument(
        "--season",
        type=int,
        help="Season year for historical/backtest.",
    )

    parser.add_argument(
        "--seasons",
        nargs="+",
        type=int,
        help="Explicit list of seasons for historical queue (e.g. --seasons 2020 2021 2022 2023 2024 2025 2026)",
    )

    parser.add_argument(
        "--sample",
        type=int,
        default=20,
        help="Number of matches to sample.",
    )

    parser.add_argument(
        "--find-league",
        help="Search for a league by name.",
    )

    parser.add_argument(
        "--check-coverage",
        type=int,
        help="Check league coverage.",
    )

    parser.add_argument(
        "--raw-debug",
        action="store_true",
        help="Dump raw API response.",
    )

    parser.add_argument(
        "--autonomous",
        choices=["cycle", "discover", "prematch", "live", "verify-results", "grade", "learn"],
        help="Run an autonomous live-match lifecycle stage and exit.",
    )

    parser.add_argument(
        "--horizon-days",
        type=int,
        default=14,
        help="Rolling discovery horizon in days (default 14).",
    )

    return parser


def _autonomous_stage_failures(result):
    """Collect stage-level failures from an autonomous stage result.

    Per-fixture ineligibility (missing history, provider not eligible, kickoff
    already passed) is normal production traffic and is reported through
    ``error_classes`` so it never turns a scheduled run red. Only a stage that
    could not do its own job -- discovery with no fixtures while providers
    failed, or a learning evaluation that raised -- lands in
    ``stage_failures`` and fails the workflow via a non-zero exit code.
    """
    if not isinstance(result, dict):
        return []
    if "stage_failures" in result:
        return list(result.get("stage_failures") or [])
    # ``--autonomous cycle`` returns one result per stage.
    failures = []
    for name, value in result.items():
        if not isinstance(value, dict):
            continue
        for failure in value.get("stage_failures") or []:
            if isinstance(failure, dict):
                failures.append({**failure, "lifecycle_stage": name})
            else:
                failures.append({"lifecycle_stage": name, "error": str(failure)})
    return failures


def main():
    parser = build_parser()
    args = parser.parse_args()

    if getattr(args, "autonomous", None):
        import json as _json
        import live_lifecycle

        storage.init_db()
        stage = args.autonomous
        horizon = int(getattr(args, "horizon_days", 14) or 14)
        if stage == "discover":
            result = live_lifecycle.discover(horizon_days=horizon)
        elif stage == "prematch":
            result = live_lifecycle.prematch()
        elif stage == "live":
            result = live_lifecycle.live_stage()
        elif stage == "verify-results":
            result = live_lifecycle.verify_results()
        elif stage == "grade":
            result = live_lifecycle.grade()
        elif stage == "learn":
            result = live_lifecycle.learn()
        else:
            result = {
                "discover": live_lifecycle.discover(horizon_days=horizon),
                "prematch": live_lifecycle.prematch(),
                "live": live_lifecycle.live_stage(),
                "verify-results": live_lifecycle.verify_results(),
                "grade": live_lifecycle.grade(),
                "learn": live_lifecycle.learn(),
            }
        print(_json.dumps(result, indent=2, default=str))
        failures = _autonomous_stage_failures(result)
        if failures:
            print(
                f"::error::autonomous stage '{stage}' reported {len(failures)} "
                "stage-level failure(s); see stage_failures above.",
                flush=True,
            )
            return 1
        return 0

    try:
        # Validate numeric CLI arguments before dispatch.
        if args.limit is not None:
            validate_positive_int(
                args.limit,
                "limit",
            )

        if args.sample is not None:
            validate_positive_int(
                args.sample,
                "sample",
            )

        if args.date is not None:
            validate_date_string(args.date)

        # --------------------------------------------------------------
        # Informational commands
        # --------------------------------------------------------------

        if args.find_league:
            run_find_league(args.find_league)
            return 0

        if args.check_coverage is not None:
            validate_allowed_league(
                args.check_coverage
            )

            run_check_coverage(
                args.check_coverage
            )

            return 0

        if args.raw_debug:
            league_id = (
                args.league
                if args.league is not None
                else config.ALLOWED_LEAGUE_IDS[0]
            )

            validate_allowed_league(league_id)

            season = (
                args.season
                if args.season is not None
                else (
                    datetime.now(
                        timezone.utc
                    ).year - 1
                )
            )

            if (
                isinstance(season, bool)
                or not isinstance(season, int)
                or season < 1900
            ):
                raise ValueError(
                    "season must be a valid integer year."
                )

            run_raw_debug(
                league_id,
                season,
            )

            return 0

        # --------------------------------------------------------------
        # Multi-sport Historical & Backtest commands
        # --------------------------------------------------------------
        import historical_sync

        if args.season is not None and getattr(args, "seasons", None) is not None:
            raise ValueError("Cannot specify both --season and --seasons together.")

        if args.report_football_reconciliation:
            storage.init_db()
            historical_sync.build_football_manifest_reconciliation(
                league_ids=[args.league] if args.league else None,
                seasons=getattr(args, "seasons", None) or ([args.season] if args.season else None),
            )
            return 0

        if args.report_basketball_reconciliation:
            storage.init_db()
            historical_sync.build_basketball_manifest_reconciliation(
                league_ids=[args.league] if args.league else None,
                seasons=getattr(args, "seasons", None) or ([args.season] if args.season else None),
            )
            return 0

        if args.report_team_identity_conflicts:
            storage.init_db()
            import team_identity

            team_identity.build_identity_conflict_report(sport=args.sport or "football")
            return 0

        if args.report_nba_phase_recovery:
            storage.init_db()
            historical_sync.build_basketball_phase_recovery_report(
                league_id=args.league,
                seasons=getattr(args, "seasons", None) or ([args.season] if args.season else None),
            )
            return 0

        if args.verify_historical_datasets:
            storage.init_db()
            summary = historical_sync.verify_persisted_historical_datasets(
                sport=args.sport,
                league_id=args.league,
                seasons=getattr(args, "seasons", None),
                season=args.season,
                is_queue=args.historical_queue,
            )
            if not summary.get("success"):
                print("Verification failed for one or more requested historical datasets.", file=sys.stderr)
                return 1
            return 0

        if getattr(args, "provider_health", False):
            import json as _json

            import provider_health
            import provider_registry

            print(
                _json.dumps(
                    {
                        "health": provider_health.snapshot(),
                        "registry": provider_registry.capabilities_snapshot(args.sport),
                    },
                    indent=2,
                    default=str,
                )
            )
            return 0

        if getattr(args, "lifecycle_events", False):
            import json as _json

            import lifecycle_storage

            storage.init_db()
            print(_json.dumps(lifecycle_storage.event_metrics(sport=args.sport), indent=2, default=str))
            return 0

        if args.historical_queue:
            storage.init_db()

            summary = historical_sync.run_historical_queue(
                seasons=getattr(args, "seasons", None),
                season=args.season,
                with_enrichment=args.with_enrichment,
                refresh=args.refresh,
            )

            if isinstance(summary, dict) and summary.get("interrupted"):
                print(
                    f"Historical queue was interrupted ({summary.get('interrupt_signal')}); "
                    "committed records and checkpoints were preserved.",
                    file=sys.stderr,
                )
                return 130

            reports = summary.get("reports", []) if isinstance(summary, dict) else []
            incomplete_count = sum(
                1 for r in reports
                if isinstance(r, dict) and r.get("status") != "COMPLETE"
            )
            if incomplete_count > 0:
                print(
                    f"Historical queue finished with {incomplete_count} incomplete dataset(s) out of {len(reports)}.",
                    file=sys.stderr,
                )
                return 1

            return 0

        if args.historical_sync:
            sport = args.sport or "football"
            league_id = args.league or (config.ALLOWED_BASKETBALL_LEAGUE_IDS[0] if sport == "basketball" else config.ALLOWED_LEAGUE_IDS[0])
            storage.init_db()

            seasons_list = getattr(args, "seasons", None)
            if seasons_list and isinstance(seasons_list, (list, tuple)):
                reports = []
                for ssn in seasons_list:
                    if sport == "basketball":
                        rep = historical_sync.sync_historical_basketball_games(
                            league_id=league_id, season=ssn, refresh=args.refresh
                        )
                    else:
                        rep = historical_sync.sync_historical_fixtures(
                            league_id=league_id, season=ssn, with_enrichment=args.with_enrichment, refresh=args.refresh
                        )
                    reports.append(rep)

                incomplete_count = sum(
                    1 for r in reports if not isinstance(r, dict) or r.get("status") != "COMPLETE"
                )
                if incomplete_count > 0:
                    print(
                        f"Historical sync ended with {incomplete_count} incomplete dataset(s) out of {len(reports)}. Exiting with code 1.",
                        file=sys.stderr,
                    )
                    return 1
                return 0

            season = args.season or (datetime.now(timezone.utc).year - 1)
            if sport == "basketball":
                report = historical_sync.sync_historical_basketball_games(
                    league_id=league_id,
                    season=season,
                    refresh=args.refresh,
                )
            else:
                report = historical_sync.sync_historical_fixtures(
                    league_id=league_id,
                    season=season,
                    with_enrichment=args.with_enrichment,
                    refresh=args.refresh,
                )

            if not isinstance(report, dict) or report.get("status") != "COMPLETE":
                print(f"Historical sync ended with status '{report.get('status', 'FAILED')}' (non-COMPLETE). Exiting with code 1.", file=sys.stderr)
                return 1
            return 0

        if args.dataset_status:
            sport = args.sport or "football"
            league_id = args.league or (config.ALLOWED_BASKETBALL_LEAGUE_IDS[0] if sport == "basketball" else config.ALLOWED_LEAGUE_IDS[0])
            season = args.season or (datetime.now(timezone.utc).year - 1)
            storage.init_db()

            st = storage.get_historical_dataset_status(league_id, season, sport=sport)
            print(f"\nDataset Status ({sport.upper()}):")
            print(f"  League: {st['league_id']}, Season: {st['season']}")
            print(f"  Status: {st['status']}")
            print(f"  Game/Fixture Count: {st['fixture_count']}")
            print(f"  Enrichment Status: {st['enrichment_status']}")
            print(f"  Pages Completed: {st['pages_completed']}/{st['expected_pages']}")
            print(f"  Updated At: {st['updated_at']}\n")
            return 0

        if args.backtest_history:
            sport = args.sport
            storage.init_db()
            runs = storage.get_latest_backtest_runs(sport=sport, limit=10)
            if not runs:
                print("No recorded backtest runs found.")
                return 0

            print("\nRecent Backtest Runs:")
            print(f"{'Run ID':35} {'Sport':10} {'League':8} {'Season':8} {'Graded':8} {'Accuracy':10} {'Completed'}")
            print("-" * 90)
            for r in runs:
                rid, sp, lid, ssn, dfc, ss, gc, acc, bs, ll, cat = r
                acc_str = f"{acc:.1%}" if acc is not None else "N/A"
                print(f"{rid:35} {sp:10} {lid:<8} {ssn:<8} {gc:<8} {acc_str:10} {cat}")
            print("-" * 90 + "\n")
            return 0

        if args.sport == "basketball":

            if args.league_name is not None:
                raise ValueError("--league-name is only valid for football.")

            if args.with_odds:
                print("Basketball odds comparison is not enabled by the current basketball model.")

            if args.cleanup:
                raise ValueError("Cleanup is currently a football prediction database operation.")

            if args.grade:
                run_grading_basketball()
                return 0

            if args.accuracy:
                run_accuracy_report_basketball()
                return 0

            if args.backtest:
                league_id = args.league or config.ALLOWED_BASKETBALL_LEAGUE_IDS[0]
                season = args.season or (datetime.now(timezone.utc).year - 1)
                storage.init_db()
                res = backtest.run_basketball_backtest(league_id=league_id, season=season, sample_size=args.sample)
                print(f"\nBasketball Backtest Accuracy: {res['accuracy']:.1%} ({res['correct']}/{res['graded']})")
                if res.get("status") == "PERSISTENCE_FAILED" or res.get("persisted") is False:
                    print("\nERROR: Backtest run failed to persist to database.", file=sys.stderr)
                    return 1
                return 0

            date_str = args.date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
            validate_date_string(date_str)
            run_daily_basketball(date_str, args.limit)
            return 0

        # --------------------------------------------------------------
        # Football
        # --------------------------------------------------------------

        if args.grade:
            if (
                args.date is not None
                or args.limit is not None
                or args.with_odds
                or args.backtest
            ):
                raise ValueError(
                    "--grade cannot be combined with "
                    "date, limit, odds, or backtest options."
                )

            run_grading()
            return 0

        if args.accuracy:
            if (
                args.date is not None
                or args.limit is not None
                or args.with_odds
                or args.backtest
            ):
                raise ValueError(
                    "--accuracy cannot be combined with "
                    "date, limit, odds, or backtest options."
                )

            run_accuracy_report()
            return 0

        if args.cleanup:
            if (
                args.date is not None
                or args.limit is not None
                or args.with_odds
                or args.backtest
            ):
                raise ValueError(
                    "--cleanup cannot be combined with "
                    "prediction-generation options."
                )

            run_cleanup(
                confirm=args.confirm_cleanup
            )

            return 0

        if args.backtest:
            if (
                args.date is not None
                or args.limit is not None
                or args.with_odds
            ):
                raise ValueError(
                    "--backtest cannot be combined with "
                    "date, limit, or odds options."
                )

            league_id = resolve_league_id(
                args.league,
                args.league_name,
            )

            if league_id is not None:
                validate_allowed_league(
                    league_id
                )

            return run_backtest_command(
                league_id,
                args.season,
                args.sample,
            )

        # --------------------------------------------------------------
        # Normal football prediction path
        # --------------------------------------------------------------

        if args.confirm_cleanup:
            raise ValueError(
                "--confirm-cleanup requires --cleanup."
            )

        date_str = (
            args.date
            or datetime.now(
                timezone.utc
            ).strftime("%Y-%m-%d")
        )

        validate_date_string(date_str)

        league_id = resolve_league_id(
            args.league,
            args.league_name,
        )

        if league_id is not None:
            validate_allowed_league(
                league_id
            )

        run_daily(
            date_str,
            league_id,
            args.limit,
            args.with_odds,
        )

        return 0

    except ValueError as exc:
        print(
            f"Input validation error: {exc}",
            file=sys.stderr,
        )
        return 2

    except requests.exceptions.RequestException as exc:
        print(
            f"API request error: {exc}",
            file=sys.stderr,
        )
        return 1

    except KeyboardInterrupt:
        print(
            "\nOperation cancelled.",
            file=sys.stderr,
        )
        return 130


if __name__ == "__main__":
    sys.exit(main())
            
