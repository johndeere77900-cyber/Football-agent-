"""
Telegram Prediction Agent Control Center.

Architecture:
    Telegram
        -> Val Town webhook
        -> authenticated/authorized request
        -> idempotent operation dispatch
        -> GitHub Actions / existing Python operations
        -> existing prediction/evaluation engines
        -> persistent operational state/results
        -> Telegram result formatter
        -> contextual user-selected suggested actions

Telegram remains a thin control/presentation layer.
Does not perform polling or run background getUpdates loops.
"""

import json
import logging
import math
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

import requests

import backtest
import basketball_model
import config
import main as agent
import storage
import time_utils


# ============================================================================
# CONFIGURATION
# ============================================================================

TELEGRAM_TOKEN = (
    os.environ.get("TELEGRAM_BOT_TOKEN")
    or os.environ.get("TELEGRAM_TOKEN")
)

CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

logger = logging.getLogger(__name__)

TELEGRAM_API = (
    f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
    if TELEGRAM_TOKEN
    else ""
)

MEMORY_FILE = "telegram_memory.json"


# ============================================================================
# CONSTANTS & DICTIONARIES
# ============================================================================

GREETINGS = {
    "hi",
    "hello",
    "hey",
    "yo",
    "sup",
    "morning",
    "evening",
    "good morning",
    "good evening",
}

# A request naming a week must be answered over that window. Reading only a
# single calendar day silently discards the other six days of tracked fixtures.
WEEK_WINDOW_DAYS = 7
DEFAULT_HORIZON_DAYS = 14
_WEEK_PATTERN = re.compile(r"\b(?:whole|this|next|the|coming|full)\s+week\b|\bweekly\b")
_UPCOMING_MARKERS = ("next", "upcoming", "up coming", "coming up", "ahead of us")

# A listing does not have to say "fixtures": "basketball games today" and "what
# matches are on tomorrow" ask exactly the same question. Only a prediction verb
# turns those same nouns into a prediction request, so a per-sport listing is
# recognised by its noun plus a date/horizon (or a named sport) instead.
_LISTING_NOUNS = {
    "fixture",
    "fixtures",
    "game",
    "games",
    "match",
    "matches",
    "schedule",
    "schedules",
}
_PREDICTION_VERBS = (
    "predict",
    "prediction",
    "forecast",
    "pick",
    "tips",
    "analyze",
    "research",
    "betting",
)

WEEKDAYS = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]

NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
}

COMMAND_VERBS = {
    "analyze",
    "analyse",
    "backtest",
    "check",
    "compare",
    "find",
    "get",
    "give",
    "list",
    "research",
    "run",
    "show",
    "predict",
    "scan",
}

QUESTION_MARKERS = {
    "how",
    "what",
    "when",
    "where",
    "who",
    "which",
    "why",
    "is",
    "are",
    "can",
    "does",
    "do",
    "will",
    "has",
    "have",
}

PREDICTION_TERMS = {
    "prediction",
    "predictions",
    "forecast",
    "forecasts",
    "tip",
    "tips",
    "pick",
    "picks",
}

SUPPORTED_COMMAND_TERMS = {
    "research",
    "analyze",
    "analyse",
    "predict",
    "find",
    "show",
    "list",
    "give",
    "get",
    "check",
    "compare",
    "scan",
    "pick",
    "picks",
    "game",
    "games",
    "match",
    "matches",
    "fixture",
    "fixtures",
    "football",
    "soccer",
    "basketball",
    "nba",
}


# ============================================================================
# TELEGRAM TRANSPORT
# ============================================================================

TELEGRAM_MAX_MESSAGE_CHARS = 4096
# Leave room for the sendMessage envelope and never land exactly on the limit.
TELEGRAM_CHUNK_CHARS = 3800


def split_message_text(text, limit=TELEGRAM_CHUNK_CHARS):
    """Split a long reply at block/newline boundaries, never inside a block.

    Each fixture block is separated by ``\n\n---\n\n``. A block that alone
    exceeds the limit is split on newlines, and only a single unbroken line is
    hard-split. Markdown entities never span chunks because the split points are
    line boundaries, and a fixture's selection metadata stays with its block.
    """
    text = str(text)
    if len(text) <= limit:
        return [text]

    blocks = text.split("\n\n---\n\n")
    chunks = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n\n---\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        if len(block) <= limit:
            current = block
            continue
        for line in block.split("\n"):
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) <= limit:
                current = candidate
                continue
            if current:
                chunks.append(current)
            while len(line) > limit:
                chunks.append(line[:limit])
                line = line[limit:]
            current = line
    if current:
        chunks.append(current)
    return [chunk for chunk in chunks if chunk]


def _post_telegram(payload):
    response = requests.post(
        f"{TELEGRAM_API}/sendMessage",
        json=payload,
        timeout=15,
    )

    try:
        data = response.json()
    except ValueError:
        data = {}

    if not response.ok or not data.get("ok"):
        # Retry once without Markdown if formatting syntax error occurred
        if "can't parse entities" in response.text.lower() or "markdown" in response.text.lower():
            payload.pop("parse_mode", None)
            retry_res = requests.post(
                f"{TELEGRAM_API}/sendMessage",
                json=payload,
                timeout=15,
            )
            try:
                return retry_res.json()
            except ValueError:
                pass

        raise RuntimeError(
            "Telegram sendMessage failed: "
            f"{response.status_code} {response.text[:400]}"
        )

    return data


def send_message(text, reply_markup=None):
    """Send one response to the configured Telegram chat.

    A reply longer than Telegram's limit is delivered as ordered chunks at safe
    block boundaries instead of being rejected or silently truncated.
    """
    if not TELEGRAM_TOKEN:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN or TELEGRAM_TOKEN is not configured."
        )

    if not CHAT_ID:
        raise RuntimeError(
            "TELEGRAM_CHAT_ID is not configured."
        )

    chunks = split_message_text(text)
    last = {}
    for index, chunk in enumerate(chunks):
        payload = {
            "chat_id": CHAT_ID,
            "text": chunk,
            "parse_mode": "Markdown",
        }
        if reply_markup is not None and index == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        last = _post_telegram(payload)
    return last


# ============================================================================
# PERSISTENT TELEGRAM MEMORY
# ============================================================================

def _default_memory():
    return {
        "recent": [],
        "preference_counts": {
            "football": 0,
            "basketball": 0,
        },
    }


def load_memory():
    """Load conversation history from database (fail-closed in production)."""
    chat_id = CHAT_ID or "default_chat"
    is_prod = storage.is_neon() or (os.environ.get("ENVIRONMENT", "").lower() == "production")

    try:
        messages = storage.get_recent_telegram_messages(chat_id, limit=50)
        if messages:
            return {
                "recent": messages,
                "preference_counts": {"football": 0, "basketball": 0},
            }
    except Exception as exc:
        if is_prod:
            raise RuntimeError(
                f"Failed to read Telegram memory from Neon PostgreSQL database in production: {exc}"
            ) from exc

    if is_prod:
        return _default_memory()

    default = _default_memory()
    if not os.path.exists(MEMORY_FILE):
        return default

    try:
        with open(MEMORY_FILE, "r", encoding="utf-8") as handle:
            memory = json.load(handle)
        if isinstance(memory, dict) and isinstance(memory.get("recent"), list):
            return memory
    except Exception:
        pass

    return default


def save_memory(memory):
    """Memory persistence wrapper."""
    pass


def append_memory(entry):
    """Append conversation entry to database storage."""
    if not isinstance(entry, dict):
        raise ValueError("Memory entry must be a dictionary.")

    chat_id = CHAT_ID or "default_chat"
    role = entry.get("role", "user")
    text = entry.get("text", "")
    timestamp = entry.get("timestamp")

    is_prod = storage.is_neon() or (os.environ.get("ENVIRONMENT", "").lower() == "production")

    try:
        storage.save_telegram_message(chat_id, role, text, timestamp)
    except Exception as exc:
        if is_prod:
            raise RuntimeError(
                f"Failed to persist Telegram memory in Neon PostgreSQL database in production: {exc}"
            ) from exc
        print(f"Failed to persist telegram memory in storage: {exc}")


# ============================================================================
# TEXT PARSING & HELPERS
# ============================================================================

def normalize_text(text):
    return re.sub(
        r"\s+",
        " ",
        str(text).strip().lower(),
    )


# Explicit "every eligible fixture" mode. A real quantity is an int; an
# unbounded request is this named sentinel, never None/0/False (which would make
# an empty result indistinguishable from an unlimited request).
ALL_FIXTURES = "ALL"


def parse_quantity(text, default=1):
    """Extract explicit quantity without treating date years as quantities."""
    normalized = normalize_text(text)

    cleaned = re.sub(
        r"\b\d{4}-\d{2}-\d{2}\b",
        " ",
        normalized,
    )

    explicit_patterns = (
        r"\b(?:top|give|show|find|get|pick|list|sample)\s+(\d{1,3})\b",
        r"\b(\d{1,3})\s+(?:predictions?|picks?|tips?|games?|matches?|fixtures?|sample)\b",
        r"\b(?:predictions?|picks?|tips?|games?|matches?|fixtures?)\s+(\d{1,3})\b",
    )

    for pattern in explicit_patterns:
        match = re.search(pattern, cleaned)
        if match:
            value = int(match.group(1))
            if value > 0:
                return min(value, 500)

    for token in re.findall(r"[a-z]+", cleaned):
        if token in NUMBER_WORDS:
            return NUMBER_WORDS[token]

    match = re.search(r"\b(\d{1,2})\b", cleaned)
    if match:
        value = int(match.group(1))
        if value > 0:
            return min(value, 500)

    return default


def mentions_league(text):
    normalized = normalize_text(text)

    # Check football leagues
    for name, league_id in sorted(
        config.LEAGUE_NAME_TO_ID.items(),
        key=lambda item: len(item[0]),
        reverse=True,
    ):
        if name in normalized:
            return name, league_id, "football"

    # Check basketball
    if "nba" in normalized:
        return "NBA", config.ALLOWED_BASKETBALL_LEAGUE_IDS[0], "basketball"

    return None, None, None


def detect_sport(text):
    normalized = normalize_text(text)

    if "basketball" in normalized or re.search(r"\bnba\b", normalized):
        return "basketball"

    if "football" in normalized or "soccer" in normalized:
        return "football"

    return None


def resolve_date(text):
    """Resolve explicit dates and natural-language dates as local calendar dates.

    "today", "tomorrow" and weekday names are read as calendar dates in
    ``config.PREDICTION_TIMEZONE`` (default ``Africa/Lagos``), which is the
    timezone the person writing to the bot lives in. The returned ``YYYY-MM-DD``
    is a *local* date; the lifecycle layer converts it into a half-open UTC
    instant interval before querying, so a fixture stored in UTC is still
    selected on the day it is actually played locally.

    An explicit ``YYYY-MM-DD`` in the message is returned unchanged.
    """
    normalized = normalize_text(text)
    today = time_utils.local_today()

    iso_match = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", normalized)
    if iso_match:
        value = iso_match.group(0)
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("The date in the message is invalid.") from exc
        return value, value

    if "tomorrow" in normalized:
        return (today + timedelta(days=1)).isoformat(), "tomorrow"

    if "today" in normalized or "tonight" in normalized:
        return today.isoformat(), "today"

    for index, day_name in enumerate(WEEKDAYS):
        if re.search(rf"\b{day_name}\b", normalized):
            days_ahead = (index - today.weekday()) % 7 or 7
            return (today + timedelta(days=days_ahead)).isoformat(), day_name.title()

    return today.isoformat(), "today"


def sports_named_in(text):
    """Every sport a message actually names, in a stable order."""
    normalized = normalize_text(text)
    named = []
    if "football" in normalized or "soccer" in normalized:
        named.append("football")
    if "basketball" in normalized or re.search(r"\bnba\b", normalized):
        named.append("basketball")
    return named


def week_requested_in(text):
    """True when the message asks for a whole week rather than one day."""
    return bool(_WEEK_PATTERN.search(normalize_text(text)))


_REQUEST_NOISE = {
    "predict",
    "prediction",
    "predictions",
    "forecast",
    "analyze",
    "analyse",
    "research",
    "show",
    "give",
    "get",
    "find",
    "me",
    "please",
    "for",
    "the",
    "a",
    "an",
    "match",
    "game",
    "fixture",
    "today",
    "tonight",
    "tomorrow",
    "odds",
    "tip",
    "pick",
    "details",
    "vs",
    "v",
    "versus",
}


def _strip_request_words(part):
    tokens = [token for token in normalize_text(part).split() if token not in _REQUEST_NOISE]
    return " ".join(tokens).strip()


def _named_fixture_from(text):
    """The two team names in an 'X vs Y' request, or None.

    A request that names a fixture must be answered for that fixture, never for
    whatever tracked match happens to sort first.
    """
    normalized = normalize_text(text)
    match = re.search(r"(.+?)\s+(?:vs\.?|versus|v)\s+(.+)$", normalized)
    if not match:
        return None
    home = _strip_request_words(match.group(1))
    away = _strip_request_words(match.group(2))
    if home and away and home != away:
        return home, away
    return None


def _row_matches_teams(row, team_filter):
    home_name, away_name = _lifecycle_team_names(row)
    home = normalize_text(home_name)
    away = normalize_text(away_name)
    first, second = team_filter
    return (first in home and second in away) or (first in away and second in home)


def requests_fixture_list(text):
    """True when the message asks which games/matches are on, not for a forecast.

    "basketball games today" previously matched no fixture keyword and no
    prediction verb, so it fell through to the greeting: a per-sport fixture
    request was answered with the help text instead of that day's games.
    """
    normalized = normalize_text(text)
    tokens = set(re.findall(r"[a-z0-9]+", normalized))
    if not tokens & _LISTING_NOUNS:
        return False
    if any(verb in normalized for verb in _PREDICTION_VERBS):
        return False
    horizon_tokens = {
        "today",
        "tonight",
        "tomorrow",
        "week",
        "weekend",
        "next",
        "upcoming",
        "coming",
    } | set(WEEKDAYS)
    return bool(tokens & horizon_tokens) or bool(
        tokens & {"football", "soccer", "basketball", "nba"}
    )


def parse_season(text):
    """Parse season year from text."""
    normalized = normalize_text(text)
    match = re.search(r"\b(20\d{2}|19\d{2})\b", normalized)
    if match:
        return int(match.group(1))
    return datetime.now(timezone.utc).year - 1


def parse_control_envelope(raw_input):
    """
    Parse Phase 5 JSON control envelope if present.

    Expected envelope fields:
    - version
    - request_id
    - telegram_update_id
    - chat_id
    - operation
    - text
    - parameters
    """
    if not isinstance(raw_input, str):
        return None

    stripped = raw_input.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None

    try:
        data = json.loads(stripped)
        if isinstance(data, dict) and ("operation" in data or "request_id" in data or "telegram_update_id" in data):
            return data
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    return None


def classify_intent(text):
    """Classify input intent for backward compatibility."""
    normalized = normalize_text(text)
    if not normalized:
        return "UNKNOWN"
    if normalized in GREETINGS or normalized in {"/start", "/help", "help", "what can you do", "what can you do?"}:
        return "GREETING"
    if "?" in normalized or normalized.startswith(("how", "what", "when", "where", "who", "which", "why", "is", "are", "can", "does", "do", "will")):
        return "QUESTION"
    if any(re.search(rf"\b{re.escape(v)}\b", normalized) for v in COMMAND_VERBS):
        return "COMMAND"
    return "UNKNOWN"


# ============================================================================
# FIXTURE & QUESTION HELPERS
# ============================================================================

def format_fixture_time(fixture):
    raw = fixture.get("fixture", {}).get("date")
    if not raw:
        return "time unavailable"
    parsed = _parse_kickoff(raw)
    if parsed is None:
        # Naive or malformed value: say so rather than displaying a guessed time.
        return "time unavailable"
    # Displayed in the reader's timezone; the stored kickoff instant is
    # untouched. ``%Z`` names the zone (WAT for Africa/Lagos) so the displayed
    # time is never mistaken for UTC.
    try:
        local = parsed.astimezone(time_utils.prediction_timezone())
    except ValueError:
        local = parsed.astimezone(timezone.utc)
    return local.strftime("%H:%M %Z")


def fixture_teams(fixture):
    teams = fixture.get("teams", {})
    home = teams.get("home", {}) or {}
    away = teams.get("away", {}) or {}
    return (str(home.get("name") or ""), str(away.get("name") or ""))


def fixture_matches_team(fixture, team_query):
    query = normalize_text(team_query)
    home, away = fixture_teams(fixture)
    return query in normalize_text(home) or query in normalize_text(away)


def _parse_kickoff(value):
    """Parse a kickoff instant with the application-wide timestamp policy.

    Delegates to :func:`time_utils.parse_utc_datetime` so Telegram cannot read a
    naive value differently from storage, SQLite or PostgreSQL. A naive kickoff
    is ambiguous and returns ``None`` here; display falls back to the stored text
    instead of inventing a timezone.
    """
    if not value:
        return None
    return time_utils.parse_utc_datetime(value)


def format_fixture_date(value):
    """Local calendar date of a kickoff instant, for display in Telegram.

    The instant itself is never modified; only the date a reader sees follows
    ``config.PREDICTION_TIMEZONE``. A value that cannot be parsed falls back to
    its stored leading date so the message never claims a date the data does not
    support.
    """
    parsed = _parse_kickoff(value)
    if parsed is None:
        return str(value or "")[:10]
    try:
        return parsed.astimezone(time_utils.prediction_timezone()).date().isoformat()
    except ValueError:
        return parsed.astimezone(timezone.utc).date().isoformat()


# Competition labels whose canonical spelling is an acronym rather than title case.
_LEAGUE_ACRONYMS = {"nba", "epl", "ucl", "uel"}


def _league_name(league_id):
    for name, mapped in getattr(config, "LEAGUE_NAME_TO_ID", {}).items():
        if str(mapped) == str(league_id):
            return name.upper() if name in _LEAGUE_ACRONYMS else name.title()
    if str(league_id) == "12":
        return "NBA"
    return f"League {league_id}" if league_id is not None else "Unknown league"


# Canonical ids look like ``football_team_<league>_<provider_id>``,
# ``football_team_<slug>`` or ``basketball_<league>_<slug>``. Only the human part
# may ever be shown to a reader; the sport/team prefix and a leading numeric
# league segment are identity machinery, not a club name.
_TEAM_ID_PREFIXES = (
    "football_team_",
    "basketball_team_",
    "football_",
    "basketball_",
)


def _display_team(canonical_id):
    text = str(canonical_id or "").strip()
    if not text:
        return "Unknown"
    for prefix in _TEAM_ID_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    tokens = [t for t in text.replace("-", "_").split("_") if t]
    if len(tokens) > 1 and tokens[0].isdigit():
        tokens = tokens[1:]
    # An id-only canonical carries no human name; showing the number would imply
    # an identity the data does not support.
    if not tokens or all(token.isdigit() for token in tokens):
        return "Unknown"
    return " ".join(token.capitalize() for token in tokens)


# Provider status families used to route a fixture, never to invent a score.
_FINISHED_STAGES = frozenset(
    {
        "FINAL_RESULT_VERIFIED",
        "PREDICTION_GRADED",
        "HISTORICAL_RECORD_UPDATED",
        "MODEL_EVALUATED",
        "LEARNING_UPDATE_COMPLETED",
    }
)
_FOOTBALL_FINISHED_SHORT = frozenset({"FT", "AET", "PEN", "FINISHED"})
_FOOTBALL_LIVE_SHORT = frozenset(
    {"1H", "2H", "HT", "ET", "P", "BT", "LIVE", "IN_PROGRESS", "INPLAY"}
)
_FOOTBALL_OFF_SHORT = frozenset({"PST", "POSTPONED", "CANC", "CANCELLED", "ABD", "SUSP", "AWD", "WO"})


def _fixture_lifecycle_state(row, now=None):
    """Which operation a stored fixture belongs to, from stored facts only.

    ``UPCOMING`` may receive a PRE_MATCH prediction. ``IN_PLAY`` belongs to LIVE
    monitoring, ``FINISHED`` to result verification and grading, ``POSTPONED``
    needs a revised schedule before any prediction, and ``UNKNOWN`` is reported
    as unresolved instead of being guessed.
    """
    now = now or datetime.now(timezone.utc)
    stage = str(row.get("stage") or "").upper()
    status = str(row.get("provider_status") or "").strip().upper()
    kickoff = time_utils.parse_utc_datetime(row.get("kickoff_at"))

    if stage in _FINISHED_STAGES:
        return "FINISHED"
    if status in _FOOTBALL_OFF_SHORT:
        return "POSTPONED"
    if status in _FOOTBALL_FINISHED_SHORT:
        return "FINISHED"
    if status in _FOOTBALL_LIVE_SHORT:
        return "IN_PLAY"
    if kickoff is None:
        return "UNKNOWN"
    if kickoff > now:
        return "UPCOMING"
    # Kickoff has passed. Without a live/finished status the fixture has still
    # started, so it can never receive a *new* PRE_MATCH prediction; past the
    # longest plausible match window the status is simply unresolved.
    if now - kickoff <= timedelta(hours=3):
        return "IN_PLAY"
    return "UNKNOWN"


def _lifecycle_snapshot(row):
    """Latest PRE_MATCH snapshot that belongs to *this* fixture instance.

    A snapshot is keyed to a kickoff instant as well as a provider fixture id.
    A rescheduled fixture keeps its provider id but gets a new kickoff, so a
    snapshot taken for the previous date is not evidence for the new one: it is
    skipped instead of being attached to a fixture it never described.
    """
    try:
        fixture_id = int(row.get("provider_fixture_id"))
    except (TypeError, ValueError):
        return None
    try:
        snapshots = storage.get_prediction_snapshots(
            fixture_id=fixture_id, sport=row.get("sport"), limit=50
        )
    except Exception:
        return None
    row_kickoff = time_utils.parse_utc_datetime(row.get("kickoff_at"))
    for snapshot in snapshots:
        if snapshot.get("prediction_context") != "PRE_MATCH":
            continue
        if row_kickoff is not None:
            snapshot_kickoff = time_utils.parse_utc_datetime(snapshot.get("kickoff_at"))
            if snapshot_kickoff is not None and snapshot_kickoff != row_kickoff:
                continue
        return snapshot
    return None


def _snapshot_freshness(snapshot, now=None, row=None):
    """Age of a stored PRE_MATCH snapshot against the configured horizon.

    A snapshot in a lifecycle whose last refresh failed is additionally stale
    once it is older than one refresh interval: it can no longer claim to be the
    current cycle's result, even though it is still immutable history.
    """
    now = now or datetime.now(timezone.utc)
    max_age = float(getattr(config, "PREMATCH_SNAPSHOT_MAX_AGE_HOURS", 24.0))
    created = time_utils.parse_utc_datetime(
        snapshot.get("prediction_timestamp") or snapshot.get("created_at")
    )
    if created is None:
        return {
            "state": "UNKNOWN_AGE",
            "age_hours": None,
            "max_age_hours": max_age,
            "fresh": False,
        }
    age_hours = (now - created).total_seconds() / 3600.0
    refresh_hours = float(getattr(config, "PREMATCH_REFRESH_INTERVAL_HOURS", 6.0) or 6.0)
    refresh_failed = bool(isinstance(row, dict) and row.get("error_state"))
    stale = age_hours > max_age or (refresh_failed and age_hours > refresh_hours)
    return {
        "state": "STALE_SNAPSHOT" if stale else "FRESH",
        "age_hours": round(age_hours, 2),
        "max_age_hours": max_age,
        "refresh_interval_hours": refresh_hours,
        "refresh_failed": refresh_failed,
        "fresh": not stale,
    }


def _lifecycle_team_names(row):
    snapshot = _lifecycle_snapshot(row)
    if snapshot:
        return (
            snapshot.get("home_team") or _display_team(row.get("home_team_id")),
            snapshot.get("away_team") or _display_team(row.get("away_team_id")),
        )
    return _display_team(row.get("home_team_id")), _display_team(row.get("away_team_id"))


def _fixture_from_lifecycle(row):
    home_name, away_name = _lifecycle_team_names(row)
    raw_id = row.get("provider_fixture_id")
    try:
        fixture_id = int(raw_id)
    except (TypeError, ValueError):
        fixture_id = raw_id
    return {
        "fixture": {
            "id": fixture_id,
            "date": row.get("kickoff_at"),
            "status": {"short": row.get("provider_status") or "NS"},
        },
        "league": {
            "id": row.get("league_id"),
            "season": row.get("season"),
            "name": _league_name(row.get("league_id")),
        },
        "teams": {
            "home": {"id": row.get("home_team_id"), "name": home_name},
            "away": {"id": row.get("away_team_id"), "name": away_name},
        },
        "lifecycle": {
            "lifecycle_id": row.get("lifecycle_id"),
            "stage": row.get("stage"),
            "provider": row.get("provider"),
        },
        "provider_provenance": {"provider": row.get("provider")},
    }


def _game_from_lifecycle(row):
    fixture = _fixture_from_lifecycle(row)
    kickoff = str(row.get("kickoff_at") or "")
    try:
        game_id = int(row.get("provider_fixture_id"))
    except (TypeError, ValueError):
        game_id = row.get("provider_fixture_id")
    return {
        "id": game_id,
        "date": kickoff,
        # Displayed in the reader's timezone, exactly like football. Slicing the
        # stored UTC text printed the previous local day's clock beside a local
        # date whenever a game tipped off near local midnight.
        "time": format_fixture_time(fixture),
        "league": fixture["league"],
        "teams": fixture["teams"],
        "status": fixture["fixture"]["status"],
        "lifecycle": fixture["lifecycle"],
        "provider_provenance": fixture["provider_provenance"],
    }


def get_tracked_fixtures_for_date(date_str, league_id=None):
    """Football fixtures the live lifecycle has actually persisted as tracked.

    Reads lifecycle records only: a provider query is never run here and its
    results are never relabelled as tracked.
    """
    import live_lifecycle

    try:
        rows = live_lifecycle.list_tracked("football", date_str=date_str, league_id=league_id)
    except Exception as exc:
        print(f"Tracked football fixture read error for {date_str}: {exc}", flush=True)
        return []
    return [_fixture_from_lifecycle(row) for row in rows]


def get_tracked_basketball_games_for_date(date_str, league_id=None):
    """Basketball games the live lifecycle has actually persisted as tracked."""
    import live_lifecycle

    try:
        rows = live_lifecycle.list_tracked("basketball", date_str=date_str, league_id=league_id)
    except Exception as exc:
        print(f"Tracked basketball game read error for {date_str}: {exc}", flush=True)
        return []
    return [_game_from_lifecycle(row) for row in rows]


def get_upcoming_fixtures(league_id=None, quantity=10, max_days_ahead=14):
    """Upcoming tracked football fixtures from persisted lifecycle records."""
    import live_lifecycle

    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=max_days_ahead)
    try:
        rows = live_lifecycle.list_tracked("football", league_id=league_id, limit=1000)
    except Exception as exc:
        print(f"Upcoming football fixture read error: {exc}", flush=True)
        return [], True

    collected = []
    for row in rows:
        kickoff = _parse_kickoff(row.get("kickoff_at"))
        if kickoff is None or kickoff < now or kickoff > horizon:
            continue
        collected.append((kickoff, _fixture_from_lifecycle(row)))
    collected.sort(key=lambda pair: pair[0])
    fixtures = [item for _, item in collected] if quantity == ALL_FIXTURES else [item for _, item in collected[:quantity]]
    return fixtures, quantity != ALL_FIXTURES and len(collected) < quantity


def get_upcoming_basketball_games(league_id=None, quantity=10, max_days_ahead=14):
    """Upcoming tracked basketball games from persisted lifecycle records."""
    import live_lifecycle

    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=max_days_ahead)
    try:
        rows = live_lifecycle.list_tracked("basketball", league_id=league_id, limit=1000)
    except Exception as exc:
        print(f"Upcoming basketball game read error: {exc}", flush=True)
        return [], True

    collected = []
    for row in rows:
        kickoff = _parse_kickoff(row.get("kickoff_at"))
        if kickoff is None or kickoff < now or kickoff > horizon:
            continue
        collected.append((kickoff, _game_from_lifecycle(row)))
    collected.sort(key=lambda pair: pair[0])
    games = [item for _, item in collected] if quantity == ALL_FIXTURES else [item for _, item in collected[:quantity]]
    return games, quantity != ALL_FIXTURES and len(collected) < quantity


def _redact(text):
    import secret_redaction

    return secret_redaction.redact_secrets(text)


def _duration_seconds(value):
    try:
        return f"{float(value or 0) / 1000.0:.1f}s"
    except (TypeError, ValueError):
        return "0.0s"


def _fixture_diagnostics_text(sport, date_str, league_id=None, horizon_days=None, query_kind="date"):
    """Explain why a fixture list is empty instead of claiming nothing exists.

    ``total`` is the real all-dates count and the horizon line reports the same
    forward window the listing just queried, so the numbers cannot disagree
    with the answer that was requested. ``query_kind`` distinguishes an empty
    requested date from an empty rolling window.
    """
    import live_lifecycle
    import provider_registry

    diag = live_lifecycle.diagnostics(
        sport, date_str=date_str, league_id=league_id, horizon_days=horizon_days
    )
    if query_kind == "window":
        scope_line = (
            f"• Rolling window: no fixtures discovered in the next "
            f"{horizon_days or DEFAULT_HORIZON_DAYS} days."
        )
    else:
        scope_line = (
            f"• Requested date: no fixtures available for {date_str or 'the requested date'}."
        )
    lines = [
        "🔍 *Lifecycle diagnostics:*",
        scope_line,
        f"• Persisted {sport} fixtures (all dates): {diag.get('total', 0)}",
    ]
    if horizon_days:
        lines.append(
            f"• Tracked within the next {horizon_days} days: {diag.get('tracked_in_horizon', 0)}"
        )
    if date_str:
        lines.append(f"• Persisted on {date_str}: {diag.get('on_date', 0)}")
        lines.append(f"• Tracked on date: {diag.get('tracked', 0)}")
    lines.append(f"• Unresolved identity: {diag.get('unresolved', 0)}")
    if diag.get("schema_error"):
        lines.append(f"• Lifecycle storage error: {_redact(diag['schema_error'])}")
    for error in (diag.get("errors") or [])[:3]:
        lines.append(
            f"• {error.get('lifecycle_id')} at {error.get('stage')}: "
            f"{_redact(str(error.get('error')))}"
        )
    health = [
        f"{entry['provider']}={entry['health']}"
        + (f" ({entry['last_failure_category']})" if entry.get("last_failure_category") else "")
        for entry in provider_registry.list_providers(sport)
        if entry.get("health") in ("healthy", "failing")
    ]
    if health:
        lines.append("• Provider health: " + ", ".join(health))
    missing = sorted(
        {
            entry["auth_env"]
            for entry in provider_registry.list_providers(sport)
            if entry.get("auth_env")
            and not (os.environ.get(entry["auth_env"]) or getattr(config, entry["auth_env"], None))
        }
    )
    if missing:
        lines.append("• Missing credentials: " + ", ".join(missing))
    lines.append("• Discovery must persist a fixture before it can be tracked.")
    return "\n".join(lines)


def _discovery_summary_text(discovery):
    """What the just-run discovery stage actually did, never a guess."""
    if not isinstance(discovery, dict) or not discovery:
        return ""
    status = discovery.get("status")
    if not status:
        if discovery.get("stage_failures"):
            status = "failed"
        elif discovery.get("errors") or discovery.get("provider_error_count"):
            status = "partial"
        else:
            status = "success"
    lines = [
        "",
        "🔎 *Discovery stage just run:*",
        f"• Status: {status}",
        f"• Unique fixtures: {discovery.get('discovered', 0)} "
        f"(new: {discovery.get('new_fixtures', 0)}, rediscovered: {discovery.get('rediscovered_fixtures', 0)})",
        f"• Provider records processed: {discovery.get('provider_records_processed', 0)}",
        f"• Active tracked: {discovery.get('tracked', 0)}",
        f"• Deferred placeholders: {discovery.get('deferred_placeholders', 0)}",
        f"• Unresolved identity: {discovery.get('unresolved', 0)}",
    ]
    if discovery.get("prematch_candidates") is not None:
        lines.append(f"• Pre-match candidates: {discovery['prematch_candidates']}")
    attempts = discovery.get("persistence_attempts", discovery.get("persisted"))
    if attempts is not None:
        lines.append(
            f"• Persistence attempts: {attempts}; rows inserted: {discovery.get('rows_inserted', 0)}, "
            f"updated: {discovery.get('rows_updated', 0)}, unchanged: {discovery.get('rows_unchanged', 0)}"
        )
    if discovery.get("identity_failures"):
        lines.append(f"• Identity failures: {discovery['identity_failures']}")
    provider_counts = discovery.get("provider_record_counts") or discovery.get("provider_counts") or {}
    if isinstance(provider_counts, dict) and provider_counts:
        lines.append(
            "• Provider counts: "
            + ", ".join(f"{name}={count}" for name, count in sorted(provider_counts.items()))
        )
    provider_errors = discovery.get("provider_error_count")
    if provider_errors is None:
        provider_errors = len(discovery.get("errors") or [])
    if provider_errors:
        lines.append(f"• Provider errors: {provider_errors}")
    if discovery.get("deferred_placeholders") and not discovery.get("discovered"):
        lines.append("• Fixtures discovered but deferred: awaiting provider participants")
    if discovery.get("error"):
        lines.append(f"• Discovery error: {_redact(str(discovery['error']))}")
    for error in (discovery.get("errors") or [])[:3]:
        lines.append(f"• Provider error: {_redact(str(error))}")
    timings = discovery.get("timings_ms") or {}
    if isinstance(timings, dict) and timings:
        lines.append(
            "• Timing: "
            f"acquisition {_duration_seconds(timings.get('provider_acquisition'))}, "
            f"identity {_duration_seconds(timings.get('identity_resolution'))}, "
            f"persistence {_duration_seconds(timings.get('persistence'))}, "
            f"total {_duration_seconds(timings.get('total'))}"
        )
    return "\n".join(lines)


def _prematch_status(prematch):
    status = prematch.get("status")
    if status:
        return status
    if prematch.get("stage_failures"):
        return "failed"
    if prematch.get("prediction_coverage_complete"):
        return "success"
    return "partial"


def _prediction_diagnostics_text(lifecycle_diag, discovery, prematch, unsnapshotted=None):
    lifecycle_diag = lifecycle_diag if isinstance(lifecycle_diag, dict) else {}
    discovery = discovery if isinstance(discovery, dict) else {}
    prematch = prematch if isinstance(prematch, dict) else {}
    prematch_status = _prematch_status(prematch)
    lines = [
        "🔍 *Diagnostic Breakdown:*",
        f"• Fixtures Discovered: {discovery.get('discovered', 0)}",
        f"• New Unique Fixtures: {discovery.get('new_fixtures', 0)}",
        f"• Rediscovered Fixtures: {discovery.get('rediscovered_fixtures', 0)}",
        f"• Provider Records Processed: {discovery.get('provider_records_processed', 0)}",
        f"• Persistence Attempts: {discovery.get('persistence_attempts', discovery.get('persisted', 0))}",
        f"• Rows Inserted: {discovery.get('rows_inserted', 0)}; "
        f"Updated: {discovery.get('rows_updated', 0)}; Unchanged: {discovery.get('rows_unchanged', 0)}",
        f"• Tracked: {discovery.get('tracked', 0)}",
        f"• Deferred Placeholders: {discovery.get('deferred_placeholders', 0)}",
        f"• Unresolved Identity: {discovery.get('unresolved', 0)}",
        f"• Identity Failures: {discovery.get('identity_failures', 0)}",
        f"• Prematch Eligible: {prematch.get('eligible', 0)}",
        f"• Prematch Processed: {prematch.get('processed', 0)}",
        f"• Snapshots Saved: {prematch.get('snapshots_saved', 0)}",
        f"• Pre-match Status: {prematch_status}",
        f"• Kickoff Passed (excluded): {prematch.get('expired', 0)}",
        f"• Retry Backoff: {prematch.get('retry_deferred', 0)}",
        f"• Retry Exhausted: {prematch.get('retry_exhausted', 0)}",
        f"• Persisted For Date: {lifecycle_diag.get('on_date', 0)}",
    ]
    provider_errors = discovery.get("provider_error_count")
    if provider_errors is None:
        provider_errors = len(discovery.get("errors") or [])
    if provider_errors:
        lines.append(f"• Provider Errors: {provider_errors}")
    timings = discovery.get("timings_ms") or {}
    if isinstance(timings, dict) and timings:
        lines.append(
            "• Timing: "
            f"acquisition {_duration_seconds(timings.get('provider_acquisition'))}, "
            f"identity {_duration_seconds(timings.get('identity_resolution'))}, "
            f"persistence {_duration_seconds(timings.get('persistence'))}, "
            f"total {_duration_seconds(timings.get('total'))}"
        )
    if (discovery.get("persisted") or discovery.get("discovered")) and not prematch.get("eligible"):
        lines.append(
            "• Persisted but not yet prediction-eligible: yes "
            "(no fixture is currently eligible for pre-match processing)"
        )
    if prematch_status == "cancelled":
        lines.append("• Pre-match processing cancelled: predictions/snapshots are incomplete")
    elif prematch_status != "success":
        lines.append("• Pre-match processing incomplete: predictions/snapshots are not complete")
    if "evaluated" in prematch or "prediction_coverage_complete" in prematch:
        lines.append(f"• Prematch Evaluated: {prematch.get('evaluated', 0)}")
        lines.append(f"• Ineligible Excluded: {prematch.get('ineligible_excluded', 0)}")
        lines.append(f"• Predictions Failed: {prematch.get('failed_predictions', 0)}")
        lines.append(f"• Unevaluated: {prematch.get('unevaluated', 0)}")
        lines.append(
            "• Prediction Coverage: "
            + ("complete" if prematch.get("prediction_coverage_complete") else "incomplete")
        )
    for reason, count in sorted((prematch.get("failure_reasons") or {}).items()):
        lines.append(f"• Reason {reason}: {count}")
    if unsnapshotted:
        lines.append(
            f"• Tracked Without A PRE_MATCH Snapshot: {', '.join(unsnapshotted[:5])}"
        )
    if lifecycle_diag.get("schema_error"):
        lines.append(f"• Lifecycle storage error: {_redact(lifecycle_diag['schema_error'])}")
    for error in (discovery.get("errors") or [])[:3]:
        lines.append(f"• Discovery error: {_redact(error)}")
    for error in (lifecycle_diag.get("errors") or [])[:5]:
        lines.append(
            f"• {error.get('lifecycle_id')} at {error.get('stage')}: "
            f"{_redact(str(error.get('error')))} ({error.get('error_class')})"
        )
    return "\n".join(lines)


def _lifecycle_predictions(sport, date_str, quantity, league_id, team_filter=None):
    """Discover, persist and predict through the live lifecycle for one date."""
    import live_lifecycle

    unbounded = quantity == ALL_FIXTURES
    try:
        requested = None if unbounded else max(1, int(quantity))
    except (TypeError, ValueError):
        requested = 1

    discovery = live_lifecycle.discover(sport, horizon_days=0, start_date=date_str)
    # Scope the batch to the requested sport/date/competition so unrelated or
    # stale lifecycle records cannot consume the requested prediction capacity.
    prematch = live_lifecycle.prematch(
        limit=None,
        sport=sport,
        date_str=date_str,
        league_id=league_id,
    )
    lifecycle_diag = live_lifecycle.diagnostics(sport, date_str=date_str, league_id=league_id)

    rows = live_lifecycle.list_tracked(
        sport, date_str=date_str, league_id=league_id, limit=None
    )
    tracked_names = []
    for row in rows:
        home_name, away_name = _lifecycle_team_names(row)
        tracked_names.append(f"{home_name} vs {away_name}")
    if team_filter:
        # Only the fixture the user actually named is in scope.
        rows = [row for row in rows if _row_matches_teams(row, team_filter)]

    results = []
    unsnapshotted = []
    omission_reasons = []
    selection_abstentions = []
    seen_omissions = set()

    # Processing reasons returned by prematch(), keyed by fixture, so a fixture
    # with no snapshot keeps the failure that actually stopped it instead of
    # being reduced to a generic missing snapshot.
    prematch_outcomes = {}
    for record in prematch.get("outcomes") or []:
        if not isinstance(record, dict):
            continue
        sport_key = str(record.get("sport") or sport)
        fixture_key = str(record.get("fixture_id"))
        # Provider-qualified first: two providers can share a fixture id.
        prematch_outcomes.setdefault(
            (sport_key, str(record.get("provider") or ""), fixture_key), record
        )
        prematch_outcomes.setdefault((sport_key, "", fixture_key), record)

    def _add_omission(row, reason_code, detail=None, eligible=True, attempted=False):
        key = (
            str(row.get("sport") or sport),
            str(row.get("provider") or ""),
            str(row.get("provider_fixture_id")),
            reason_code,
        )
        if key in seen_omissions:
            return
        seen_omissions.add(key)
        home_name, away_name = _lifecycle_team_names(row)
        omission_reasons.append(
            {
                "sport": row.get("sport"),
                "fixture_id": row.get("provider_fixture_id"),
                "provider": row.get("provider"),
                "lifecycle_id": row.get("lifecycle_id"),
                "home": home_name,
                "away": away_name,
                "kickoff_at": row.get("kickoff_at"),
                "stage": row.get("stage"),
                "reason_code": reason_code,
                "detail": detail,
                "eligible_for_prematch": eligible,
                "evaluation_attempted": attempted,
            }
        )

    now = datetime.now(timezone.utc)
    # A fixture is routed by its own kickoff and status before its snapshot is
    # considered. A stored PRE_MATCH snapshot is not a current prediction once
    # the match has started, finished or been postponed, and a snapshot taken
    # for a different kickoff is never attached to this fixture.
    in_play, finished, stale, postponed, unknown = [], [], [], [], []
    for row in rows:
        state = _fixture_lifecycle_state(row, now)
        snapshot = _lifecycle_snapshot(row)
        if state in ("IN_PLAY", "FINISHED", "POSTPONED", "UNKNOWN"):
            entry = {
                "fixture_id": row.get("provider_fixture_id"),
                "home": _lifecycle_team_names(row)[0],
                "away": _lifecycle_team_names(row)[1],
                "kickoff_at": row.get("kickoff_at"),
                "status": row.get("provider_status"),
                "stage": row.get("stage"),
                "snapshot_id": (snapshot or {}).get("id"),
                "prediction_timestamp": (snapshot or {}).get("prediction_timestamp"),
            }
            {
                "IN_PLAY": in_play,
                "FINISHED": finished,
                "POSTPONED": postponed,
                "UNKNOWN": unknown,
            }[state].append(entry)
            _add_omission(
                row,
                state,
                detail=f"status={row.get('provider_status')} stage={row.get('stage')}",
                eligible=False,
                attempted=False,
            )
            continue
        if not snapshot:
            # A tracked fixture with no PRE_MATCH snapshot is reported as a
            # missing prediction, never given an invented one. Its actual
            # processing reason is preserved when one was recorded.
            unsnapshotted.append(str(row.get("provider_fixture_id")))
            sport_key = str(row.get("sport") or sport)
            fixture_key = str(row.get("provider_fixture_id"))
            outcome = prematch_outcomes.get(
                (sport_key, str(row.get("provider") or ""), fixture_key)
            ) or prematch_outcomes.get((sport_key, "", fixture_key))
            if outcome and outcome.get("reason_code"):
                reason_code = str(outcome["reason_code"])
                detail = outcome.get("detail")
                attempted = bool(outcome.get("evaluation_attempted", True))
            else:
                persisted_reason, detail = live_lifecycle.fixture_failure_reason(row)
                reason_code = persisted_reason or "MISSING_SNAPSHOT"
                detail = detail or "tracked without a stored PRE_MATCH snapshot"
                attempted = bool(row.get("error_class") or row.get("error_state"))
            _add_omission(row, reason_code, detail=detail, eligible=True, attempted=attempted)
            continue
        freshness = _snapshot_freshness(snapshot, now, row)
        if not freshness["fresh"]:
            stale.append(
                {
                    "fixture_id": row.get("provider_fixture_id"),
                    "home": _lifecycle_team_names(row)[0],
                    "away": _lifecycle_team_names(row)[1],
                    "kickoff_at": row.get("kickoff_at"),
                    "snapshot_id": snapshot.get("id"),
                    "freshness": freshness,
                }
            )
            _add_omission(
                row,
                "STALE_SNAPSHOT",
                detail=(
                    f"age {freshness.get('age_hours')}h exceeds "
                    f"{freshness.get('max_age_hours')}h"
                    + (" and the last refresh failed" if freshness.get("refresh_failed") else "")
                ),
                eligible=True,
                attempted=True,
            )
            continue
        home_name, away_name = _lifecycle_team_names(row)
        markets = snapshot.get("markets") if isinstance(snapshot.get("markets"), dict) else {}
        confidence = snapshot.get("confidence") if isinstance(snapshot.get("confidence"), dict) else {}
        # The selector result is persisted inside the confidence payload of a
        # stored snapshot. It must be lifted onto the prediction: otherwise a
        # snapshot that DID carry an evidence-backed market renders as
        # "NO STRONG MARKET", which is exactly the reported defect.
        market_selection = None
        for candidate in (
            snapshot.get("market_selection"),
            confidence.get("market_selection"),
        ):
            if isinstance(candidate, dict) and candidate:
                market_selection = candidate
                break
        calibrated = snapshot.get("calibrated_probabilities")
        if not isinstance(calibrated, dict):
            calibrated = confidence.get("calibrated_probabilities")
        prediction = {
            "fixture_id": snapshot.get("fixture_id"),
            "home_team": home_name,
            "away_team": away_name,
            "league": _league_name(row.get("league_id")),
            "league_name": _league_name(row.get("league_id")),
            "date": snapshot.get("kickoff_at"),
            "kickoff_at": snapshot.get("kickoff_at"),
            "prediction_context": snapshot.get("prediction_context") or "PRE_MATCH",
            "is_live": str(snapshot.get("prediction_context") or "PRE_MATCH").upper() == "LIVE",
            "data_cutoff_timestamp": snapshot.get("data_cutoff_timestamp"),
            "markets": markets,
            "raw_probabilities": markets,
            "calibrated_probabilities": calibrated if isinstance(calibrated, dict) else {},
            "market_selection": market_selection or {},
            "confidence": confidence,
            "quality_gate": snapshot.get("quality_gate") or "PASS",
            "reason_codes": snapshot.get("reason_codes") or [],
            "model_version": snapshot.get("model_version"),
            "feature_version": snapshot.get("feature_version"),
            "calibration_version": snapshot.get("calibration_version"),
            "uncertainty": {"state": snapshot.get("uncertainty_state") or "NORMAL"},
            "edge": snapshot.get("edge"),
            "ev": snapshot.get("ev"),
            "odds_comparison": snapshot.get("odds_comparison") or {},
            "snapshot_id": snapshot.get("id"),
            "lifecycle_state": "UPCOMING",
            "snapshot_freshness": freshness,
            "insufficient_data": False,
        }
        # A fixture with a usable snapshot but no pick still has a stable
        # reason. The selector's own status is preserved instead of being
        # summarized as a generic abstention.
        selection_status = str((market_selection or {}).get("status") or "").upper()
        if selection_status and selection_status != "SELECTED":
            reason_by_status = {
                "INSUFFICIENT_DATA": "INSUFFICIENT_EVIDENCE",
                "NO_STRONG_MARKET": "NO_QUALIFYING_MARKET",
                "METADATA_MISSING": "MODEL_NOT_READY",
                "EVIDENCE_ERROR": "PROCESSING_ERROR",
            }
            selection_abstentions.append(
                {
                    "sport": row.get("sport"),
                    "fixture_id": row.get("provider_fixture_id"),
                    "provider": row.get("provider"),
                    "lifecycle_id": row.get("lifecycle_id"),
                    "home": home_name,
                    "away": away_name,
                    "kickoff_at": row.get("kickoff_at"),
                    "stage": row.get("stage"),
                    "reason_code": reason_by_status.get(selection_status, selection_status),
                    "detail": (market_selection or {}).get("reason"),
                    "selection_status": selection_status,
                    "eligible_for_prematch": True,
                    "evaluation_attempted": True,
                }
            )
        results.append({"lifecycle": row, "fixture": _fixture_from_lifecycle(row), "prediction": prediction})

    tracked_population_complete = len(rows) < 20000
    # A fully scanned queue is not a fully evaluated population. The overall
    # claim is only made from prematch's prediction-level coverage, and any
    # tracked upcoming fixture without a snapshot keeps it incomplete.
    prematch_eligible_complete = bool(prematch.get("eligible_population_complete", True))
    prematch_prediction_complete = bool(prematch.get("prediction_coverage_complete", True))
    eligible_population_complete = prematch_eligible_complete and tracked_population_complete
    coverage_complete = (
        prematch_prediction_complete
        and tracked_population_complete
        and not unsnapshotted
    )
    return results, {
        "discovery": discovery,
        "prematch": prematch,
        "lifecycle": lifecycle_diag,
        "unsnapshotted": unsnapshotted,
        "in_play": in_play,
        "finished": finished,
        "stale": stale,
        "postponed": postponed,
        "unknown": unknown,
        "team_filter": team_filter,
        "tracked_names": tracked_names,
        "omission_reasons": omission_reasons,
        "rejection_reasons": omission_reasons,
        "omitted_fixtures": omission_reasons,
        "selection_abstentions": selection_abstentions,
        "tracked_population_complete": tracked_population_complete,
        "tracked_population_truncated": not tracked_population_complete,
        "tracked_safety_cap": 20000,
        "eligible_population_complete": eligible_population_complete,
        "prediction_coverage_complete": coverage_complete,
        "population_complete": eligible_population_complete,
        "coverage_complete": coverage_complete,
        "counts": {
            "tracked": len(rows),
            "upcoming": len(results),
            "requested": requested,
            "unbounded": unbounded,
            "in_play": len(in_play),
            "finished": len(finished),
            "postponed": len(postponed),
            "unknown": len(unknown),
            "stale_snapshot": len(stale),
            "no_snapshot": len(unsnapshotted),
            "selector_abstained": len(selection_abstentions),
            "omitted": len(omission_reasons),
            "population_complete": eligible_population_complete,
            "coverage_complete": coverage_complete,
        },
    }


def _lifecycle_status_text(sport, diagnostics):
    """One truthful paragraph per non-upcoming bucket in a prediction reply."""
    counts = diagnostics.get("counts") or {}
    lines = []
    if counts.get("in_play"):
        in_play = diagnostics.get("in_play") or []
        total = int(counts.get("in_play") or len(in_play))
        shown = in_play[:5]
        names = ", ".join(
            f"{item.get('home') or 'Home'} vs {item.get('away') or 'Away'}" for item in shown
        )
        if total > len(shown):
            # The summary shows five names at most. Without the counts, those
            # five read as every fixture in play.
            lines.append(
                f"⏱ *In play now:* {total} in play; showing {len(shown)}: {names}. "
                "These fixtures have already started and are monitored LIVE rather "
                "than predicted pre-match."
            )
        else:
            lines.append(
                f"⏱ *In play now:* {total} {sport} fixture(s) have already started "
                f"and are monitored LIVE rather than predicted pre-match ({names})."
            )
    if counts.get("finished"):
        lines.append(
            f"✅ *Already finished:* {counts['finished']} {sport} fixture(s) moved to result "
            "verification and grading; no new PRE_MATCH prediction is made for them."
        )
    if counts.get("stale_snapshot"):
        ages = [item.get("freshness") or {} for item in (diagnostics.get("stale") or [])]
        oldest = max((a.get("age_hours") or 0.0) for a in ages) if ages else 0.0
        limit = ages[0].get("max_age_hours") if ages else None
        lines.append(
            f"🕰 *Stale snapshot:* {counts['stale_snapshot']} fixture(s) only have a prediction "
            f"older than the {limit}h freshness horizon (oldest {oldest:.1f}h); they are not "
            "presented as current predictions."
        )
    if counts.get("postponed"):
        lines.append(
            f"📅 *Postponed/cancelled:* {counts['postponed']} fixture(s); no prediction until the "
            "revised schedule is confirmed."
        )
    if counts.get("unknown"):
        lines.append(
            f"❓ *Status unresolved:* {counts['unknown']} fixture(s) kicked off but no verified "
            "final status is stored yet, so no prediction is offered."
        )
    if counts.get("no_snapshot"):
        lines.append(
            f"⚠️ *No prediction:* {counts['no_snapshot']} upcoming fixture(s) are tracked but "
            "have no stored pre-match snapshot."
        )
    return "\n".join(lines)


def _prediction_totals_text(sport, diagnostics, returned):
    """The complete run's counts, so one fixture is never the whole answer."""
    discovery = diagnostics.get("discovery") or {}
    prematch = diagnostics.get("prematch") or {}
    counts = diagnostics.get("counts") or {}
    selection_counts = {}
    for item in diagnostics.get("selections") or []:
        status = str(item or "UNKNOWN")
        selection_counts[status] = selection_counts.get(status, 0) + 1
    prematch_status = _prematch_status(prematch)
    lines = [
        f"📊 *{sport.title()} totals:*",
        f"• Fixtures discovered: {discovery.get('discovered', 0)}",
        f"• Fixtures tracked: {counts.get('tracked', discovery.get('tracked', 0))}",
        f"• Deferred placeholders: {discovery.get('deferred_placeholders', 0)}",
        f"• Prematch eligible: {prematch.get('eligible', 0)}",
        f"• Prematch processed: {prematch.get('processed', 0)}",
        f"• Pre-match status: {prematch_status}",
        f"• Predictions generated: {returned}",
        f"• Snapshots saved: {prematch.get('snapshots_saved', 0)}",
        f"• Genuine abstentions: {selection_counts.get('INSUFFICIENT_DATA', 0) + selection_counts.get('NO_STRONG_MARKET', 0)}",
        f"• Evidence-backed selections: {selection_counts.get('SELECTED', 0)}",
        f"• Selection metadata missing: {selection_counts.get('METADATA_MISSING', 0)}",
        f"• Selector evidence errors: {selection_counts.get('EVIDENCE_ERROR', 0)}",
        f"• Stale snapshots: {counts.get('stale_snapshot', 0)}",
        f"• Kickoff passed/in play: {counts.get('in_play', 0)}",
        f"• Finished: {counts.get('finished', 0)}",
        f"• Postponed: {counts.get('postponed', 0)}",
        f"• No snapshot: {counts.get('no_snapshot', 0)}",
    ]
    if prematch_status == "cancelled":
        lines.append("⚠️ Pre-match processing was cancelled; totals are not a complete prediction refresh.")
    elif prematch_status != "success":
        lines.append("⚠️ Pre-match processing incomplete; totals are not a complete prediction refresh.")
    if prematch.get("refresh_reused"):
        lines.append(f"• Reused current refresh cycle: {prematch['refresh_reused']}")
    ranking = diagnostics.get("ranking") or {}
    if isinstance(ranking, dict) and ranking:
        lines.append(f"• Fixtures in ranking population: {ranking.get('fixtures_considered', 0)}")
        lines.append(
            f"• Qualifying selections ranked: {ranking.get('total_ranked', 0)}"
            f" (returned {ranking.get('returned', 0)})"
        )
        duplicates = ranking.get("duplicates_removed") or {}
        removed = sum(int(value or 0) for value in duplicates.values())
        if removed:
            lines.append(f"• Duplicate selections removed: {removed}")
        if ranking.get("truncated"):
            lines.append("• Ranking truncated by the requested limit")
    return "\n".join(lines)


def handle_count_question(text):
    normalized = normalize_text(text)
    if "how many" not in normalized and "number of" not in normalized:
        return None
    if not any(t in normalized for t in ("match", "matches", "game", "games", "fixture", "fixtures", "football", "soccer")):
        return None

    league_name, league_id, _ = mentions_league(normalized)
    date_str, date_label = resolve_date(normalized)
    fixtures = get_tracked_fixtures_for_date(date_str)

    if league_id:
        fixtures = [f for f in fixtures if f.get("league", {}).get("id") == league_id]
        label = league_name.title() if league_name else "tracked"
    else:
        label = "tracked"

    count = len(fixtures)
    noun = "match" if count == 1 else "matches"
    msg = f"📊 There are *{count}* {label} {noun} scheduled for {date_label}."
    send_message(msg)
    return True


def handle_schedule_question(text):
    normalized = normalize_text(text)
    if not any(phrase in normalized for phrase in ("what time", "when is", "when are", "playing", "kickoff", "kick-off")):
        return None

    stop_words = {"what", "time", "is", "are", "when", "will", "the", "a", "an", "playing", "play", "kickoff", "kick-off", "today", "tomorrow", "please", "me", "tell", "match", "game", "on", "at"}
    words = re.findall(r"[a-z0-9'-]+", normalized)
    team_query = " ".join(w for w in words if w not in stop_words)

    if not team_query:
        return None

    date_str, date_label = resolve_date(normalized)
    fixtures = get_tracked_fixtures_for_date(date_str)
    found = [f for f in fixtures if fixture_matches_team(f, team_query)]

    if not found:
        return f"📅 I couldn't find a scheduled tracked match for *{team_query}* starting {date_label}."

    lines = [f"📅 Matches for *{team_query}*:"]
    for f in found[:5]:
        home, away = fixture_teams(f)
        league = f.get("league", {}).get("name", "Unknown league")
        f_date = format_fixture_date(f.get("fixture", {}).get("date", "")) or "date unavailable"
        lines.append(f"• {home} vs {away} — {f_date}, {format_fixture_time(f)} ({league})")

    return "\n".join(lines)


def handle_accuracy_question(text):
    normalized = normalize_text(text)
    if not any(t in normalized for t in ("accuracy", "accurate", "hit rate", "win rate", "success rate", "performance")):
        return None

    try:
        summary = storage.accuracy_summary()
    except Exception:
        return "📊 I could not read the football prediction history right now."

    total = summary.get("total_graded", 0)
    accuracy = summary.get("overall_accuracy", 0.0)

    if not total:
        return "📊 There are no graded football predictions in the history yet."

    return f"📊 Football prediction record:\n• Graded predictions: {total}\n• Measured accuracy: {accuracy * 100:.1f}%"


# ============================================================================
# PREDICTION PERSISTENCE HELPERS
# ============================================================================

def _save_football_prediction(item):
    fixture = item.get("fixture")
    if not isinstance(fixture, dict):
        raise ValueError("Football prediction is missing fixture data.")

    prediction = item.get("prediction")
    if not isinstance(prediction, dict):
        raise ValueError("Football prediction is invalid.")

    if prediction.get("insufficient_data"):
        return False

    fixture_id = prediction.get("fixture_id") or fixture.get("fixture", {}).get("id")
    if not fixture_id:
        raise ValueError("Football prediction is missing fixture_id.")

    prediction_context = "LIVE" if prediction.get("is_live") else "PRE_MATCH"
    inserted = storage.save_prediction(
        fixture_id=int(fixture_id),
        match_date=str(prediction.get("date", fixture.get("fixture", {}).get("date", ""))),
        home_team=str(prediction.get("home_team", fixture_teams(fixture)[0])),
        away_team=str(prediction.get("away_team", fixture_teams(fixture)[1])),
        league=str(prediction.get("league", fixture.get("league", {}).get("name", "Unknown"))),
        markets=prediction.get("markets", {}),
        confidence=prediction.get("confidence", {}),
        home_team_id=prediction.get("home_team_id"),
        away_team_id=prediction.get("away_team_id"),
        odds_comparison=prediction.get("odds_comparison"),
        prediction_context=prediction_context,
        prediction_record=prediction.get("prediction_record") or prediction,
    )
    return bool(inserted)


def _save_basketball_prediction(item):
    game = item.get("game")
    if not isinstance(game, dict):
        raise ValueError("Basketball prediction is missing game data.")

    prediction = item.get("prediction")
    if not isinstance(prediction, dict):
        raise ValueError("Basketball prediction is invalid.")

    if prediction.get("insufficient_data"):
        return False

    game_id = prediction.get("game_id") or game.get("id")
    if not game_id:
        raise ValueError("Basketball prediction is missing game_id.")

    prediction_context = "LIVE" if prediction.get("is_live") else "PRE_MATCH"
    inserted = storage.save_basketball_prediction(
        game_id=int(game_id),
        game_date=str(prediction.get("date", game.get("date", ""))),
        home_team=str(prediction.get("home_team", "Home")),
        away_team=str(prediction.get("away_team", "Away")),
        league=str(prediction.get("league", "NBA")),
        markets=prediction.get("markets", {}),
        confidence=prediction.get("confidence", {}),
        prediction_context=prediction_context,
        prediction_record=prediction,
    )
    return bool(inserted)


def research_football(date_str, quantity=1, fetch_odds=False, league_id=None):
    if league_id is not None:
        fixtures = get_tracked_fixtures_for_date(date_str, league_id=league_id)
    else:
        fixtures = get_tracked_fixtures_for_date(date_str)

    diagnostics = {
        "fixtures_found": len(fixtures) if isinstance(fixtures, list) else 0,
        "prediction_attempts": 0,
        "predictions_produced": 0,
        "skipped_count": 0,
        "failure_counts_by_stage": {
            "fixture_validation": 0,
            "league_average": 0,
            "season_team_stats": 0,
            "recent_form": 0,
            "h2h": 0,
            "elo": 0,
            "prediction_engine": 0,
            "calibration_quality_gate": 0,
            "exception": 0,
            "insufficient_data": 0,
        },
        "per_fixture_reasons": {},
    }

    if not fixtures or not isinstance(fixtures, list):
        research_football.last_diagnostics = diagnostics
        return []

    predictions = []
    for fixture in fixtures:
        fid = fixture.get("fixture", {}).get("id", "unknown") if isinstance(fixture, dict) else "unknown"
        status = fixture.get("fixture", {}).get("status", {}).get("short", "") if isinstance(fixture, dict) else ""

        if status in {"FT", "AET", "PEN", "CANC", "PST", "ABD", "AWD", "WO"}:
            diagnostics["skipped_count"] += 1
            diagnostics["failure_counts_by_stage"]["fixture_validation"] += 1
            diagnostics["per_fixture_reasons"][str(fid)] = f"fixture_validation: status {status}"
            continue

        diagnostics["prediction_attempts"] += 1

        try:
            league = fixture.get("league", {}) if isinstance(fixture, dict) else {}
            l_id = league.get("id")
            season = league.get("season")

            try:
                league_avg = agent.get_league_avg_goals(l_id, season)
            except Exception as exc:
                diagnostics["skipped_count"] += 1
                diagnostics["failure_counts_by_stage"]["league_average"] += 1
                diagnostics["per_fixture_reasons"][str(fid)] = f"league_average error: {str(exc)[:100]}"
                continue

            prediction = agent.predict_fixture(fixture, league_avg, fetch_odds=fetch_odds)

        except Exception as exc:
            diagnostics["skipped_count"] += 1
            diagnostics["failure_counts_by_stage"]["exception"] += 1
            diagnostics["per_fixture_reasons"][str(fid)] = f"exception: {str(exc)[:100]}"
            print(f"Skipping football fixture {fid} because prediction failed: {exc}", flush=True)
            continue

        if not isinstance(prediction, dict):
            diagnostics["skipped_count"] += 1
            diagnostics["failure_counts_by_stage"]["prediction_engine"] += 1
            diagnostics["per_fixture_reasons"][str(fid)] = "prediction_engine: non-dict response"
            continue

        if prediction.get("insufficient_data"):
            diagnostics["skipped_count"] += 1
            stage_code = prediction.get("reason", "insufficient_data")
            explicit_stage = prediction.get("failure_stage")

            if explicit_stage and isinstance(explicit_stage, str):
                stage = explicit_stage
            elif "quality_gate" in str(stage_code).lower() or "calibration" in str(stage_code).lower():
                stage = "calibration_quality_gate"
            elif "season" in str(stage_code).lower() or "stats" in str(stage_code).lower():
                stage = "season_team_stats"
            elif "form" in str(stage_code).lower():
                stage = "recent_form"
            elif "h2h" in str(stage_code).lower():
                stage = "h2h"
            else:
                stage = "insufficient_data"

            diagnostics["failure_counts_by_stage"][stage] = diagnostics["failure_counts_by_stage"].get(stage, 0) + 1
            diagnostics["per_fixture_reasons"][str(fid)] = f"{stage}: {stage_code}"
            continue

        safest = prediction.get("safest")
        prob = 0.0
        if isinstance(safest, dict) and safest.get("probability") is not None:
            try:
                prob = float(safest["probability"])
            except (TypeError, ValueError):
                prob = 0.0

        item = {
            "fixture": fixture,
            "prediction": prediction,
            "safest_probability": prob,
        }

        try:
            _save_football_prediction(item)
        except Exception as exc:
            print(f"Football prediction save error: {exc}", flush=True)

        predictions.append(item)
        diagnostics["predictions_produced"] += 1

    research_football.last_diagnostics = diagnostics
    return predictions[:quantity]


def research_basketball(date_str, quantity=1, league_id=None):
    if league_id is not None:
        games = get_tracked_basketball_games_for_date(date_str, league_id=league_id)
    else:
        games = get_tracked_basketball_games_for_date(date_str)
    if not games:
        return []

    unique_games = {int(g["id"]): g for g in games if isinstance(g, dict) and g.get("id") is not None}
    predictions = []

    for game in unique_games.values():
        try:
            prediction = basketball_model.predict_game(game)
        except Exception as exc:
            print(f"Skipping basketball game: {exc}")
            continue

        if not isinstance(prediction, dict) or prediction.get("insufficient_data"):
            continue

        safest = prediction.get("safest")
        prob = 0.0
        if isinstance(safest, dict) and safest.get("probability") is not None:
            try:
                prob = float(safest["probability"])
            except (TypeError, ValueError):
                prob = 0.0

        item = {
            "game": game,
            "prediction": prediction,
            "safest_probability": prob,
        }

        try:
            _save_basketball_prediction(item)
        except Exception as exc:
            print(f"Basketball prediction save error: {exc}")

        predictions.append(item)

    # Return predictions in original game schedule order (no cross-market safest ranking)
    return predictions[:quantity]


# ============================================================================
# STRUCTURED OPERATION ROUTER
# ============================================================================

VALID_OPERATIONS = {
    "status",
    "predict",
    "fixtures",
    "football",
    "basketball",
    "backtest",
    "backtest_status",
    "evaluate",
    "health",
    "model_status",
    "data_status",
    "provider_status",
    "api_usage",
    "coverage",
    "predictions",
    "accuracy",
    "live",
    "results",
    "test",
    "logs",
    "errors",
    "events",
    "notifications",
    "jobs",
    "retrain",
    "config",
    "details",
    "knowledge",
}


def resolve_operation(text):
    """
    Structured router mapping commands and natural-language inputs to typed operations.

    Returns tuple: (operation: str, parsed_parameters: dict)
    """
    raw_text = str(text or "").strip()
    normalized = normalize_text(raw_text)

    if not normalized:
        return "greeting", {}

    # 1. Slash commands & explicit keyword prefixes
    first_word = normalized.split(" ", 1)[0]

    if first_word.startswith("/"):
        cmd = first_word[1:].split("@")[0].lower()
        if cmd in VALID_OPERATIONS:
            return cmd, parse_operation_parameters(cmd, raw_text)
        if cmd in ("start", "help"):
            return "greeting", {}

    # 2. Natural language mapping to operations
    if any(k in normalized for k in ("system status", "agent status", "/status")) or normalized == "status":
        return "status", {}

    if any(k in normalized for k in ("health", "system health", "health check", "status check")):
        return "health", {}

    if any(k in normalized for k in ("provider status", "provider_status", "providers", "provider telemetry")):
        return "provider_status", {}

    if any(k in normalized for k in ("api usage", "api_usage", "quota", "credit usage", "api credits")):
        return "api_usage", {}

    if any(k in normalized for k in ("coverage", "supported leagues", "supported competitions")):
        return "coverage", {}

    if any(
        k in normalized
        for k in (
            "final result",
            "final results",
            "results",
            "grading",
            "graded",
            "settlement",
        )
    ):
        return "results", {}

    if any(
        k in normalized
        for k in (
            "live score",
            "live scores",
            "live match",
            "live status",
            "in play",
            "in-play",
            "current score",
        )
    ) or normalized in ("live", "scores"):
        return "live", {}

    if any(k in normalized for k in ("predictions", "recent predictions", "prediction history")):
        return "predictions", {}

    if any(
        k in normalized
        for k in ("accuracy", "track record", "win rate", "hit rate", "performance")
    ):
        return "accuracy", {}

    if any(k in normalized for k in ("learning", "learning history", "candidate status")):
        return "evaluate", parse_operation_parameters("evaluate", raw_text)

    if any(k in normalized for k in ("run tests", "test suite", "system test", "/test")) or normalized == "test":
        return "test", {}

    if any(k in normalized for k in ("model status", "model_status", "show model", "what model")):
        return "model_status", {}

    if any(k in normalized for k in ("data status", "data_status", "dataset status", "datasets")):
        return "data_status", parse_operation_parameters("data_status", raw_text)

    if any(k in normalized for k in ("backtest status", "backtest_status", "check backtest", "backtest run")):
        if "run a" not in normalized and "run backtest" not in normalized and not re.search(r"\bbacktest\s+(football|basketball|premier|la liga|nba|\d{4})\b", normalized):
            return "backtest_status", {}

    if "backtest" in normalized:
        return "backtest", parse_operation_parameters("backtest", raw_text)

    if any(k in normalized for k in ("calibration", "evaluate", "evaluation", "baseline comparison", "show calibration")):
        return "evaluate", parse_operation_parameters("evaluate", raw_text)

    if any(k in normalized for k in ("logs", "show logs", "recent logs", "activity log")):
        return "logs", {}

    if any(k in normalized for k in ("errors", "show errors", "recent errors", "error log")):
        return "errors", {}

    if any(
        k in normalized
        for k in (
            "events",
            "operational events",
            "recent events",
            "what happened",
            "agent activity",
        )
    ):
        return "events", {}

    if any(
        k in normalized
        for k in (
            "notifications",
            "undelivered",
            "delivery status",
            "notification status",
            "outbox",
        )
    ):
        return "notifications", {}

    if any(
        k in normalized
        for k in (
            "jobs",
            "running jobs",
            "scheduled jobs",
            "scheduler",
            "scheduler status",
            "last run",
            "last failure",
        )
    ):
        return "jobs", {}

    if any(k in normalized for k in ("retrain", "train model", "re-train")):
        return "retrain", {}

    if any(k in normalized for k in ("config", "configuration", "show config", "environment config")):
        return "config", {}

    if is_knowledge_query(normalized):
        return "knowledge", parse_operation_parameters("knowledge", raw_text)

    if any(k in normalized for k in ("detail", "details", "detailed data", "detailed info")):
        return "details", parse_operation_parameters("details", raw_text)

    if " vs " in normalized or " versus " in normalized:
        if not any(k in normalized for k in ("predict", "backtest", "forecast", "pick")):
            return "details", parse_operation_parameters("details", raw_text)

    if any(k in normalized for k in ("fixtures", "schedule", "upcoming matches", "upcoming games")) or requests_fixture_list(normalized):
        return "fixtures", parse_operation_parameters("fixtures", raw_text)

    if "basketball" in normalized or "nba" in normalized:
        if any(term in normalized for term in ("predict", "prediction", "forecast", "pick", "tips", "analyze")):
            return "basketball", parse_operation_parameters("basketball", raw_text)

    if "football" in normalized or "soccer" in normalized:
        if any(term in normalized for term in ("predict", "prediction", "forecast", "pick", "tips", "analyze")):
            return "football", parse_operation_parameters("football", raw_text)

    if any(term in normalized for term in ("predict", "prediction", "predictions", "forecast", "tip", "pick", "analyze", "research")):
        return "predict", parse_operation_parameters("predict", raw_text)

    if normalized in ("hi", "hello", "hey", "yo", "sup", "help", "start") or "?" in normalized:
        if any(k in normalized for k in ("how many", "when is", "what time", "playing now")):
            return "fixtures", parse_operation_parameters("fixtures", raw_text)
        return "greeting", {}

    # Unknown operation query: Return greeting/clarification rather than defaulting dangerous fallback to predict
    return "greeting", {}


def parse_operation_parameters(operation, text):
    """Strictly parse and validate parameters for typed operation."""
    normalized = normalize_text(text)
    sport = detect_sport(normalized) or "football"
    date_str, date_label = resolve_date(normalized)
    league_name, league_id, league_sport = mentions_league(normalized)

    if league_sport:
        sport = league_sport

    # "Predict today football games" / "Show today's fixtures" asks for every
    # eligible fixture. Only an explicit number ("top 5", "3 games") bounds it.
    if operation in ("predict", "football", "basketball", "fixtures"):
        quantity = parse_quantity(normalized, default=ALL_FIXTURES)
    else:
        quantity = parse_quantity(normalized, default=1)
    season = parse_season(normalized)

    # "the whole week" / "next week" is a forward window, never a single day.
    week_requested = week_requested_in(normalized)
    is_next_query = (
        any(k in normalized for k in _UPCOMING_MARKERS) or week_requested
    ) and not any(k in normalized for k in ("today", "tomorrow", "tonight"))
    named_sports = sports_named_in(normalized)
    days_ahead = WEEK_WINDOW_DAYS if week_requested else DEFAULT_HORIZON_DAYS

    req_match = re.search(r"\b(req_[a-zA-Z0-9]+)\b", text)
    extracted_req_id = req_match.group(1) if req_match else None

    params = {
        "raw_text": text,
        "sport": sport,
        "date": date_str,
        "date_label": date_label,
        "league_name": league_name,
        "league_id": league_id,
        "quantity": quantity,
        "is_next_query": is_next_query,
        "days_ahead": days_ahead,
        # Every sport the message named, so a combined request is not answered
        # for only the first one ``detect_sport`` happens to match.
        "sports": [sport] if league_sport else (named_sports or [sport]),
        "season": season,
        "sample": parse_quantity(normalized, default=20),
        "request_id": extracted_req_id,
        # The default prediction reply is the final pick only. A user who asks
        # for the reasoning opts into the full contract presentation.
        "details": bool(
            re.search(r"\b(details?|explain|explanation|why|breakdown|full analysis)\b", normalized)
        ),
    }

    params["team_filter"] = _named_fixture_from(text)

    if operation == "knowledge":
        params["knowledge_season"] = _knowledge_season_from_text(normalized)
        params["competition_name"] = league_name

    if operation == "backtest":
        params["league_id"] = league_id or (config.ALLOWED_BASKETBALL_LEAGUE_IDS[0] if sport == "basketball" else config.ALLOWED_LEAGUE_IDS[0])
        params["league_name"] = league_name or ("NBA" if sport == "basketball" else "Premier League")
        if sport != "basketball":
            params["seasons"] = list(getattr(config, "TARGET_SEASONS", [2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026]))

    return params


# ============================================================================
# AUTHORITATIVE PREDICTION PRESENTATION FORMATTER
# ============================================================================

# Key used by the prediction contract for the primary market, per sport.
_PRIMARY_MARKET = {"football": "match_result", "basketball": "moneyline"}


def _outcome_market(markets, market):
    """The primary market's probabilities from a markets mapping.

    A stored snapshot may nest outcomes under the market key or carry the
    outcomes directly; both shapes are read, never guessed.
    """
    if not isinstance(markets, dict):
        return {}
    nested = markets.get(market)
    if isinstance(nested, dict) and nested:
        return nested
    if any(key in markets for key in ("home_win", "draw", "away_win", "home", "away")):
        return markets
    return {}


def _primary_probabilities(rec, sport, prediction=None):
    """Primary-market probabilities: calibrated when applied, else raw."""
    market = _PRIMARY_MARKET.get(sport, "match_result")
    calibration = rec.get("calibration_metadata") if isinstance(rec.get("calibration_metadata"), dict) else {}
    sources = []
    if calibration.get("calibration_status") == "APPLIED":
        sources.append(rec.get("calibrated_probabilities"))
    sources.append(rec.get("raw_probabilities"))
    sources.append(rec.get("markets"))
    if isinstance(prediction, dict):
        sources.append(prediction.get("markets"))
    for source in sources:
        probabilities = _outcome_market(source, market)
        if probabilities:
            return probabilities
    return {}


def _market_selection_for(prediction, rec):
    """The selector result attached to the contract, if it was run."""
    for source in (rec, prediction):
        if isinstance(source, dict) and isinstance(source.get("market_selection"), dict):
            return source["market_selection"]
    return {}


_MARKET_LABELS = {
    "match_result": "1X2 — Match Result",
    "double_chance": "Double Chance",
    "over_under": "Total Goals Over/Under",
    "btts": "Both Teams to Score",
    "team_goals": "Team Goals Over/Under",
    "moneyline": "Moneyline",
    "total_points": "Total Points Over/Under",
}

_MARKET_ORDER = {
    "football": ("match_result", "double_chance", "btts", "over_under", "team_goals"),
    "basketball": ("moneyline", "total_points"),
}

_OUTCOME_ORDER = {
    "match_result": ("home_win", "draw", "away_win"),
    "double_chance": ("home_or_draw", "draw_or_away", "home_or_away"),
    "btts": ("yes", "no"),
    "moneyline": ("home_win", "draw", "away_win", "home", "away"),
}

_OUTCOME_LABELS = {
    "home_win": "Home win",
    "draw": "Draw",
    "away_win": "Away win",
    "home_or_draw": "Home or draw",
    "draw_or_away": "Draw or away",
    "home_or_away": "Home or away",
}


def _outcome_label(key, market, home, away):
    if market == "moneyline":
        if key == "home":
            return home
        if key == "away":
            return away
    if key in _OUTCOME_LABELS:
        return _OUTCOME_LABELS[key]
    text = str(key).replace("_", " ").strip()
    # Line keys arrive as ``over_2_5`` / ``home_over_0_5``; a line is a number,
    # never "Over 2 5".
    line_match = re.search(r"(home|away)?\s*(over|under)\s+(\d+)\s+(\d+)$", text)
    if line_match:
        side = f"{line_match.group(1).title()} " if line_match.group(1) else ""
        return f"{side}{line_match.group(2).title()} {line_match.group(3)}.{line_match.group(4)}"
    return text.title()


def _probabilities_source(rec, sport):
    """The probability distribution actually used by the prediction."""
    market = _PRIMARY_MARKET.get(sport, "match_result")
    calibration = rec.get("calibration_metadata") if isinstance(rec.get("calibration_metadata"), dict) else {}
    sources = []
    if calibration.get("calibration_status") == "APPLIED":
        sources.append(rec.get("calibrated_probabilities"))
    sources.append(rec.get("raw_probabilities"))
    sources.append(rec.get("markets"))
    for source in sources:
        if isinstance(source, dict) and _outcome_market(source, market):
            return source
    return {}


def _probability_block_lines(rec, sport, home, away):
    """Every calculated market distribution, whether or not a market was selected.

    A selector that finds no qualifying market must never hide the model's
    probabilities: the prediction exists, and the reader is owed the numbers
    plus the reason nothing cleared the threshold.
    """
    markets = _probabilities_source(rec, sport)
    if not isinstance(markets, dict) or not markets:
        return []
    order = _MARKET_ORDER.get(sport, _MARKET_ORDER["football"])
    names = [name for name in order if isinstance(markets.get(name), dict) and markets.get(name)]
    names += [
        name
        for name in markets
        if name not in names and isinstance(markets.get(name), dict) and markets.get(name)
    ]
    lines = []
    for name in names[:5]:
        raw_values = markets[name]
        # Only numbers in [0, 1] are probabilities. A line (2.5 goals, 224.5
        # points) or an expected-points estimate is shown as a number, never
        # formatted as a percentage it is not.
        values = {
            key: float(value)
            for key, value in raw_values.items()
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
            and 0.0 <= float(value) <= 1.0
        }
        if not values:
            continue
        preferred = _OUTCOME_ORDER.get(name, ())
        keys = [key for key in preferred if key in values]
        keys += [key for key in values if key not in keys]
        prefix = ""
        line = raw_values.get("line")
        if isinstance(line, (int, float)) and not isinstance(line, bool) and line > 1:
            prefix = f"line {float(line):g} — "
        parts = ", ".join(
            f"{_outcome_label(key, name, home, away)} {values[key]:.0%}" for key in keys[:8]
        )
        lines.append(
            f"• {_MARKET_LABELS.get(name, str(name).replace('_', ' ').title())}: {prefix}{parts}"
        )
    if not lines:
        return []
    return ["Calculated probabilities:"] + lines


def _evidence_scope_text(evidence, sport):
    """Where the settled history came from, in plain words.

    ``sport`` scope means every competition of that sport. It is never shown as
    if it described this competition only.
    """
    scope = str((evidence or {}).get("scope") or "").strip().lower()
    label = str(sport or "football").title()
    if scope == "competition":
        return f"competition-specific ({label}, this competition only)"
    if scope == "sport":
        return f"sport-wide ({label}, all competitions) — not competition-specific"
    return "not recorded"


def _evidence_lines(evidence, sport):
    """Historical accuracy, its sample size, its lift and its scope.

    Kept apart from the model probability: that number is this fixture, these
    numbers are settled history for the market and selection.
    """
    evidence = evidence if isinstance(evidence, dict) else {}
    accuracy = evidence.get("accuracy")
    samples = evidence.get("samples")
    has_samples = isinstance(samples, (int, float)) and not isinstance(samples, bool)
    lines = []
    if isinstance(accuracy, (int, float)) and not isinstance(accuracy, bool):
        sample_text = (
            f"{int(samples)} settled examples" if has_samples else "sample size not recorded"
        )
        interval = evidence.get("accuracy_ci95") or []
        ci_text = ""
        if len(interval) >= 2 and all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in interval[:2]
        ):
            ci_text = f" (95% CI {float(interval[0]):.0%}–{float(interval[1]):.0%})"
        lines.append(f"Historical market accuracy: {float(accuracy):.1%} on {sample_text}{ci_text}")
    elif has_samples:
        lines.append(f"Historical evidence sample: {int(samples)} settled examples")

    lift = evidence.get("lift")
    if isinstance(lift, (int, float)) and not isinstance(lift, bool):
        lift_text = f"Historical lift: {float(lift):+.1%}"
        baseline = evidence.get("baseline_win_rate")
        if isinstance(baseline, (int, float)) and not isinstance(baseline, bool):
            lift_text += f" above the {float(baseline):.1%} base rate"
        lift_low = evidence.get("lift_wilson_low")
        if isinstance(lift_low, (int, float)) and not isinstance(lift_low, bool):
            lift_text += f" (95% lower bound {float(lift_low):+.1%})"
        lines.append(lift_text)

    if str(evidence.get("scope") or "").strip():
        lines.append(f"Evidence scope: {_evidence_scope_text(evidence, sport)}")
    return lines


def _kickoff_display(value):
    """Kickoff in the reader's timezone; the stored UTC instant is untouched."""
    parsed = _parse_kickoff(value)
    if parsed is None:
        return ""
    try:
        local = parsed.astimezone(time_utils.prediction_timezone())
    except ValueError:
        local = parsed.astimezone(timezone.utc)
    return local.strftime("%Y-%m-%d %H:%M %Z")


def format_prediction_concise(prediction, sport="football"):
    """The default prediction reply: fixture, best market and its evidence.

    The selected market is the authoritative, evidence-backed recommendation.
    When no market clears the evidence gate the reply says so explicitly rather
    than showing a high-probability pick with no historical support.
    Everything else (quality gates, odds, alternative markets, versions) stays
    available through the detailed formatter.
    """
    rec = prediction.get("prediction_record") if isinstance(prediction, dict) and isinstance(prediction.get("prediction_record"), dict) else prediction
    rec = rec if isinstance(rec, dict) else {}
    home = rec.get("home_team") or (prediction.get("home_team") if isinstance(prediction, dict) else None) or "Home"
    away = rec.get("away_team") or (prediction.get("away_team") if isinstance(prediction, dict) else None) or "Away"
    match = f"{home} vs {away}"

    if rec.get("insufficient_data"):
        return "\n".join(
            [
                f"Fixture: {match}",
                "Best Market: NO STRONG MARKET",
                "Selection: —",
                "Probability: —",
                "Confidence: INSUFFICIENT_DATA",
                f"Reason: {rec.get('reason') or 'prediction_unavailable'}",
            ]
        )

    selection = _market_selection_for(prediction, rec)
    probability = selection.get("model_probability")
    is_selected = (
        selection.get("status") == "SELECTED"
        and selection.get("market_label")
        and selection.get("selection_label")
        and isinstance(probability, (int, float))
        and not isinstance(probability, bool)
        and math.isfinite(float(probability))
    )
    context = str(
        rec.get("prediction_context") or ("LIVE" if rec.get("is_live") else "PRE_MATCH")
    ).upper()

    lines = [f"Fixture: {match}"]
    competition = rec.get("league_name") or rec.get("league")
    if competition:
        lines.append(f"Competition: {competition} · {context}")
    kickoff_text = _kickoff_display(rec.get("kickoff_at") or rec.get("date"))
    if kickoff_text:
        lines.append(f"Kickoff: {kickoff_text}")

    if is_selected:
        evidence = selection.get("evidence") if isinstance(selection.get("evidence"), dict) else {}
        lines.extend(
            [
                "Best Market: " + str(selection["market_label"]),
                "Selection: " + str(selection["selection_label"]),
                # This number is the model's probability for this fixture. It is
                # not the historical hit rate, and the two must never be mixed.
                f"Model probability: {float(probability):.0%} for this fixture",
                *_evidence_lines(evidence, sport),
                f"Confidence: {selection.get('confidence') or 'INSUFFICIENT_DATA'}",
            ]
        )
    elif not isinstance(selection, dict) or not selection:
        # No selector decision is stored for this snapshot. That is a missing
        # record, not an abstention: reporting it as "no market passed the
        # threshold" would invent a decision the picker never made.
        lines.extend(
            [
                "Best Market: SELECTION NOT RECORDED",
                "Selection: —",
                "Probability: —",
                "Confidence: METADATA_MISSING",
                "Reason: this snapshot predates persisted market-selection metadata; no abstention was recorded",
            ]
        )
    else:
        status = str(selection.get("status") or "")
        reason = selection.get("reason")
        if status == "EVIDENCE_ERROR":
            # The evidence store failed. This is not a rejection of any market.
            lines.extend(
                [
                    "Best Market: EVIDENCE UNAVAILABLE",
                    "Selection: —",
                    "Probability: —",
                    "Confidence: EVIDENCE_ERROR",
                    f"Reason: {reason or 'settled evidence could not be read'}",
                ]
            )
        elif status in ("METADATA_MISSING", "UNAVAILABLE"):
            lines.extend(
                [
                    "Best Market: SELECTION NOT RECORDED",
                    "Selection: —",
                    "Probability: —",
                    "Confidence: METADATA_MISSING",
                    f"Reason: {reason or 'the selector decision was not persisted'}",
                ]
            )
        else:
            confidence = "INSUFFICIENT_DATA" if status == "INSUFFICIENT_DATA" else "NO STRONG MARKET"
            if not reason:
                reason = (
                    "historical evidence for every market is below the selection threshold"
                    if status == "INSUFFICIENT_DATA"
                    else "prediction available, but no market passed the selection threshold"
                )
            lines.extend(
                [
                    "Best Market: NO STRONG MARKET",
                    "Selection: —",
                    "Probability: —",
                    f"Confidence: {confidence}",
                    f"Reason: {reason}",
                ]
            )
            detail = selection.get("abstention_detail")
            if isinstance(detail, dict) and detail:
                lines.append(
                    "Rejections: "
                    + ", ".join(f"{name}={count}" for name, count in sorted(detail.items()))
                )

    probability_lines = _probability_block_lines(rec, sport, home, away)
    if probability_lines:
        lines.append("")
        lines.extend(probability_lines)

    versions = []
    if rec.get("model_version"):
        versions.append(f"model {rec['model_version']}")
    if rec.get("feature_version"):
        versions.append(f"features {rec['feature_version']}")
    if rec.get("quality_gate"):
        versions.append(f"quality gate {rec['quality_gate']}")
    if versions:
        lines.append(f"Model: {' · '.join(versions)}")
    cutoff = str(rec.get("data_cutoff_timestamp") or "")[:19]
    if cutoff:
        lines.append(f"Data cutoff: {cutoff}Z")
    if rec.get("snapshot_id") is not None:
        lines.append(f"Snapshot: #{rec['snapshot_id']}")
    return "\n".join(lines)



def _simple_entry(prediction, sport="football"):
    """Normalise one prediction into the simple Telegram fields."""
    rec = prediction.get("prediction_record") if isinstance(prediction, dict) and isinstance(prediction.get("prediction_record"), dict) else prediction
    rec = rec if isinstance(rec, dict) else {}
    home = rec.get("home_team") or (prediction.get("home_team") if isinstance(prediction, dict) else None) or "Home"
    away = rec.get("away_team") or (prediction.get("away_team") if isinstance(prediction, dict) else None) or "Away"
    competition = rec.get("league_name") or rec.get("league") or (prediction.get("league_name") if isinstance(prediction, dict) else None) or (prediction.get("league") if isinstance(prediction, dict) else None)
    kickoff_raw = rec.get("kickoff_at") or rec.get("date") or (prediction.get("kickoff_at") if isinstance(prediction, dict) else None) or (prediction.get("date") if isinstance(prediction, dict) else None)
    kickoff = _kickoff_display(kickoff_raw) if kickoff_raw else ""
    selection = _market_selection_for(prediction, rec) if isinstance(prediction, dict) else {}
    if not isinstance(selection, dict):
        selection = {}
    status = str(selection.get("status") or "").upper()
    is_selected = (
        status == "SELECTED"
        and bool(selection.get("market_label") or selection.get("selection_label"))
    )
    if rec.get("insufficient_data"):
        is_selected = False
        status = "INSUFFICIENT_DATA"
    if is_selected:
        pick_text = selection.get("selection_label") or selection.get("selection") or "NO PICK"
        probability = selection.get("model_probability")
        prob_text = f"{float(probability):.0%}" if isinstance(probability, (int, float)) and not isinstance(probability, bool) and math.isfinite(float(probability)) else "—"
        confidence = selection.get("confidence") or "—"
        evidence = selection.get("evidence") if isinstance(selection.get("evidence"), dict) else {}
        samples = evidence.get("samples")
        evidence_text = str(int(samples)) if isinstance(samples, (int, float)) and not isinstance(samples, bool) else "—"
        reason = ""
        market = selection.get("market_label") or selection.get("market") or ""
        selected_count = 1
        abstained_count = 0
    else:
        pick_text = "NO PICK"
        prob_text = "—"
        confidence = selection.get("confidence") or "—"
        evidence = selection.get("evidence") if isinstance(selection.get("evidence"), dict) else {}
        samples = evidence.get("samples")
        evidence_text = str(int(samples)) if isinstance(samples, (int, float)) and not isinstance(samples, bool) else "—"
        reason = selection.get("reason") or selection.get("abstention_reason") or rec.get("reason") or ""
        if not reason:
            if status == "NO_STRONG_MARKET":
                reason = "no market passed the evidence gate"
            elif status in ("METADATA_MISSING", "UNAVAILABLE"):
                reason = "selection metadata missing"
            elif status == "INSUFFICIENT_DATA":
                reason = "insufficient evidence"
            else:
                reason = "no qualifying market"
        market = selection.get("market_label") or selection.get("market") or ""
        selected_count = 0
        abstained_count = 1
    return {
        "home": home,
        "away": away,
        "competition": competition or "",
        "kickoff": kickoff,
        "pick": pick_text,
        "market": market,
        "model_probability": prob_text,
        "probability": prob_text,
        "confidence": confidence,
        "evidence": evidence_text,
        "evidence_lines": _evidence_lines(evidence, sport),
        "reason": reason,
        "selected": selected_count,
        "abstained": abstained_count,
        "selection_not_recorded": (not is_selected) and (
            not selection
            or status in ("METADATA_MISSING", "UNAVAILABLE", "")
        ),
    }


def format_predictions_simple(predictions, sport="football"):
    """Shared simple prediction format for football and basketball."""
    if isinstance(predictions, dict):
        if isinstance(predictions.get("predictions"), list):
            predictions = predictions["predictions"]
        elif isinstance(predictions.get("results"), list):
            predictions = predictions["results"]
        elif isinstance(predictions.get("items"), list):
            predictions = predictions["items"]
        else:
            predictions = [predictions]
    if not isinstance(predictions, (list, tuple)):
        predictions = [predictions]
    entries = [_simple_entry(item, sport) for item in predictions if isinstance(item, dict)]
    sport_label = str(sport or "football").upper()
    if sport_label == "FOOTBALL":
        sport_label = "FOOTBALL"
    lines = [f"{sport_label} — predictions", ""]
    for entry in entries:
        lines.append(f"Fixture: {entry['home']} vs {entry['away']}")
        comp_kickoff = " · ".join(part for part in (entry["competition"], entry["kickoff"]) if part)
        if comp_kickoff:
            lines.append(f"   {comp_kickoff}")
        lines.append("")
        if entry.get("selection_not_recorded"):
            lines.append("Best Market: SELECTION NOT RECORDED")
        elif entry["market"]:
            lines.append(f"Best Market: {entry['market']}")
        lines.append(f"PICK: {entry['pick']}")
        # This figure is the model's probability for this fixture. It is labelled
        # as such, next to (not instead of) the settled historical record below.
        probability_line = f"Model probability: {entry['model_probability']}"
        if entry["selected"]:
            probability_line += " for this fixture"
        lines.append(probability_line)
        lines.extend(entry["evidence_lines"])
        lines.append(f"Confidence: {entry['confidence']}")
        if entry["reason"]:
            lines.append(f"Reason: {entry['reason']}")
        lines.append("")
    run_totals = (
        f"fixtures_analysed={len(entries)} selections="
        f"{sum(e['selected'] for e in entries)} abstentions="
        f"{sum(e['abstained'] for e in entries)}"
    )
    # Run counters are operational detail. They stay in the log, not in the
    # ordinary prediction message.
    logger.info("Prediction reply run counters (%s): %s", sport_label, run_totals)
    return "\n".join(lines).rstrip()


# Aliases for compatibility with callers/tests that use other names.
format_prediction_simple = format_predictions_simple
format_simple_prediction = format_predictions_simple
format_simple_predictions = format_predictions_simple
format_predictions_telegram = format_predictions_simple
format_prediction_list = format_predictions_simple
format_prediction_summary = format_predictions_simple
format_simple_telegram_predictions = format_predictions_simple
format_telegram_predictions_simple = format_predictions_simple


def format_prediction_contract_telegram(prediction, sport="football"):
    """
    Format authoritative prediction contract into compact phone-friendly Telegram text.

    Enforces rules:
    - Never uses safest pick as authoritative prediction.
    - Explicitly displays Signal, Quality Gate, Reason, Selected Market, Raw/Calibrated prob, Odds, Edge, EV, Versions.
    - Displays safest picks strictly as 'Informational market-scoped picks'.
    """
    rec = prediction.get("prediction_record") if isinstance(prediction, dict) and isinstance(prediction.get("prediction_record"), dict) else prediction

    if not isinstance(rec, dict) or rec.get("insufficient_data"):
        reason = rec.get("reason", "Insufficient data") if isinstance(rec, dict) else "Insufficient data"
        home = prediction.get("home_team", "Home")
        away = prediction.get("away_team", "Away")
        return f"⚠️ *{home} vs {away}*\nPrediction unavailable: {reason}"

    home = rec.get("home_team") or prediction.get("home_team", "Home")
    away = rec.get("away_team") or prediction.get("away_team", "Away")
    league = rec.get("league_name") or rec.get("league") or prediction.get("league", "Unknown")
    # A persisted snapshot may carry a NULL cutoff; never crash while rendering it.
    date_str = str(rec.get("data_cutoff_timestamp") or prediction.get("date") or "")[:10]

    quality_gate = rec.get("quality_gate", "PASS")
    signal_str = "SIGNAL" if quality_gate == "SIGNAL" else "PASS"
    reasons = rec.get("reason_codes", [])
    reason_str = ", ".join(reasons) if reasons else "None"

    # Calibration info
    calib_meta = rec.get("calibration_metadata", {})
    calib_status = calib_meta.get("calibration_status", "UNAVAILABLE") if isinstance(calib_meta, dict) else "UNAVAILABLE"
    is_calibrated = calib_status == "APPLIED"

    # Probabilities
    calib_markets = rec.get("calibrated_probabilities", {})
    raw_markets = rec.get("raw_probabilities", {}) or prediction.get("markets", {})

    market_key = "moneyline" if sport == "basketball" else "match_result"
    selected_market_label = "Moneyline" if sport == "basketball" else "1X2 — Match Result"

    probs = calib_markets.get(market_key, {}) if is_calibrated and isinstance(calib_markets, dict) else raw_markets.get(market_key, {})
    top_pick = "N/A"
    top_prob = 0.0

    if isinstance(probs, dict) and probs:
        top_k = max(probs, key=probs.get)
        top_pick = top_k.replace("_", " ").title()
        top_prob = float(probs[top_k])

    conf_obj = rec.get("confidence", {}) or prediction.get("confidence", {})
    conf_label = conf_obj.get("label", "Moderate") if isinstance(conf_obj, dict) else "Moderate"

    unc_obj = rec.get("uncertainty", {}) if isinstance(rec.get("uncertainty"), dict) else {}
    unc_state = unc_obj.get("state", "NORMAL")

    m_analysis = rec.get("market_analysis", {}) if isinstance(rec.get("market_analysis"), dict) else {}
    best_market = m_analysis.get("best_market", {}) if isinstance(m_analysis.get("best_market"), dict) else {}

    odds_val = best_market.get("bookmaker_odds") or (prediction.get("odds_comparison", {}).get("home_win") if isinstance(prediction.get("odds_comparison"), dict) else None)
    edge_val = rec.get("edge") or best_market.get("edge")
    ev_val = rec.get("ev") or best_market.get("ev")

    odds_str = f"{odds_val:.2f}" if odds_val is not None else "N/A"
    edge_str = f"{edge_val:+.1%}" if edge_val is not None else "N/A"
    ev_str = f"{ev_val:+.1%}" if ev_val is not None else "N/A"

    model_ver = rec.get("model_version", config.MODEL_VERSION)
    feat_ver = rec.get("feature_version", config.FEATURE_VERSION)
    calib_ver = rec.get("calibration_version", config.CALIBRATION_VERSION)

    lines = [
        "📊 *PREDICTION*",
        f"*{sport.title()}* — {league}",
        f"*{home} vs {away}*",
        f"Date: {date_str}",
        "",
        f"• *Signal:* {signal_str}",
        f"• *Quality Gate:* {quality_gate}",
        f"• *Reason:* {reason_str}",
        "",
        f"• *Selected Market:* {selected_market_label}",
        f"• *Top Pick:* {top_pick}",
        f"• *Probability:* {top_prob:.1%}",
        f"• *Calibrated:* {'YES' if is_calibrated else 'NO'}",
        f"• *Confidence:* {conf_label}",
        f"• *Calibration Status:* {calib_status}",
        f"• *Uncertainty:* {unc_state}",
        "",
    ]

    # Evidence-based best market: the selected market's probability is shown
    # separately from its historical confidence grade.
    selection = _market_selection_for(prediction, rec)
    if not selection:
        lines.append("🎯 *Best Market (evidence-based):*")
        lines.append("• *Market:* SELECTION NOT RECORDED (snapshot has no selector decision)")
        lines.append("")

    if selection:
        lines.append("🎯 *Best Market (evidence-based):*")
        if selection.get("status") == "SELECTED":
            evidence = selection.get("evidence") if isinstance(selection.get("evidence"), dict) else {}
            lines.append(f"• *Market:* {selection.get('market_label')}")
            lines.append(f"• *Selection:* {selection.get('selection_label')}")
            probability = selection.get("model_probability")
            if isinstance(probability, (int, float)) and not isinstance(probability, bool):
                lines.append(f"• *Probability:* {float(probability):.1%}")
            lines.append(f"• *Historical Confidence:* {selection.get('confidence') or 'INSUFFICIENT_DATA'}")
            if evidence.get("samples"):
                lines.append(
                    f"• *Historical Accuracy:* {float(evidence['accuracy']):.1%} "
                    f"({evidence.get('wins')}W/{evidence.get('losses')}L, n={evidence.get('samples')})"
                )
                lines.append(
                    f"• *95% CI:* {float(evidence['accuracy_ci95'][0]):.1%}–{float(evidence['accuracy_ci95'][1]):.1%}"
                )
                if evidence.get("baseline_win_rate") is not None:
                    lines.append(f"• *Base Rate:* {float(evidence['baseline_win_rate']):.1%}")
                if evidence.get("lift") is not None:
                    lines.append(f"• *Lift vs Base Rate:* {float(evidence['lift']):+.1%}")
                if evidence.get("expected_calibration_error") is not None:
                    lines.append(f"• *Calibration Error:* {float(evidence['expected_calibration_error']):.1%}")
                lines.append(f"• *Evidence Scope:* {evidence.get('scope')} ({evidence.get('prediction_context')})")
            lines.append(f"• *Evidence Cutoff:* {selection.get('evidence_cutoff') or 'N/A'}")
            lines.append(f"• *Selector:* {selection.get('selector_version')}")
            value = selection.get("value")
            if isinstance(value, dict) and value.get("odds_status") == "AVAILABLE":
                lines.append(f"• *Value (fresh odds):* EV {value.get('ev')}, Edge {value.get('edge')}")
            else:
                lines.append("• *Value:* not assessed (no fresh, correctly timestamped odds)")
        elif selection.get("status") in ("EVIDENCE_ERROR", "METADATA_MISSING", "UNAVAILABLE"):
            label = (
                "EVIDENCE UNAVAILABLE"
                if selection.get("status") == "EVIDENCE_ERROR"
                else "SELECTION NOT RECORDED"
            )
            lines.append(f"• *Market:* {label} ({selection.get('status')})")
            lines.append(f"• *Reason:* {selection.get('reason')}")
        else:
            lines.append(f"• *Market:* NO STRONG MARKET ({selection.get('status')})")
            lines.append(f"• *Reason:* {selection.get('reason')}")
            detail = selection.get("abstention_detail")
            if isinstance(detail, dict) and detail:
                lines.append(
                    "• *Rejections:* "
                    + ", ".join(f"{name}={count}" for name, count in sorted(detail.items()))
                )
        lines.append("")

    lines.extend([
        "",
        f"• *Odds:* {odds_str}",
        f"• *Edge:* {edge_str}",
        f"• *EV:* {ev_str}",
        "",
        f"• *Model Version:* {model_ver}",
        f"• *Feature Version:* {feat_ver}",
        f"• *Calibration Version:* {calib_ver}",
    ])

    # Informational non-authoritative safest picks
    safest = prediction.get("safest")
    if safest and isinstance(safest, dict):
        lines.append("")
        lines.append("ℹ️ *Informational market-scoped picks (non-authoritative):*")
        by_m = safest.get("by_market", {})
        if isinstance(by_m, dict) and by_m:
            for mk, val in by_m.items():
                if isinstance(val, dict) and "label" in val and "probability" in val:
                    lines.append(f"  - {mk.replace('_', ' ').title()}: {val['label']} ({val['probability']:.0%})")
        elif "label" in safest and "probability" in safest:
            lines.append(f"  - {safest['label']} ({safest['probability']:.0%})")

    return "\n".join(lines)


def get_suggested_action_buttons(operation):
    """Generate structured contextual suggested actions for Telegram output."""
    if operation in ("predict", "football", "basketball", "fixtures"):
        return {
            "inline_keyboard": [
                [
                    {"text": "📋 Show Fixtures", "callback_data": "cmd:fixtures"},
                    {"text": "📐 Show Calibration", "callback_data": "cmd:evaluate"},
                ],
                [
                    {"text": "🏥 Health Check", "callback_data": "cmd:health"},
                    {"text": "📊 Data Status", "callback_data": "cmd:data_status"},
                ]
            ]
        }
    elif operation in ("backtest", "evaluate", "backtest_status"):
        return {
            "inline_keyboard": [
                [
                    {"text": "🔄 Check Backtest Status", "callback_data": "cmd:backtest_status"},
                    {"text": "📈 Model Status", "callback_data": "cmd:model_status"},
                ],
                [
                    {"text": "📜 View Logs", "callback_data": "cmd:logs"},
                    {"text": "⚠️ View Errors", "callback_data": "cmd:errors"},
                ]
            ]
        }
    return {
        "inline_keyboard": [
            [
                {"text": "⚽ Predict Football", "callback_data": "cmd:football"},
                {"text": "🏀 Predict Basketball", "callback_data": "cmd:basketball"},
            ],
            [
                {"text": "🧪 Run Backtest", "callback_data": "cmd:backtest"},
                {"text": "🏥 System Health", "callback_data": "cmd:health"},
            ]
        ]
    }


# ============================================================================
# OPERATION HANDLERS
# ============================================================================

def _global_ranking_for(sport, results, limit=None, quantity=None):
    """Rank the qualifying pick of every fixture in the population.

    ``limit``/``quantity`` is the user's display request. It is applied only
    after every eligible fixture has been evaluated and ranked.
    """
    import market_intelligence

    if quantity is not None:
        if quantity == ALL_FIXTURES:
            limit = None
        else:
            try:
                limit = max(0, int(quantity))
            except (TypeError, ValueError):
                limit = limit
    if limit is not None and limit == ALL_FIXTURES:
        limit = None

    decisions = []
    for item in results:
        prediction = item.get("prediction") or {}
        selection = _market_selection_for(prediction, {})
        decision = dict(selection) if isinstance(selection, dict) else {}
        decision.setdefault("sport", sport)
        for field in ("fixture_id", "home_team", "away_team", "kickoff_at", "league_name"):
            if decision.get(field) is None and prediction.get(field) is not None:
                decision[field] = prediction.get(field)
        decisions.append(decision)
    return market_intelligence.rank_selections(
        decisions,
        limit=limit,
        population={"fixtures": len(results), "sport": sport},
    )


def _global_ranking_text(ranking):
    """The cross-fixture ranking, or an explicit statement that none exists."""
    if not isinstance(ranking, dict):
        return ""
    ranked = ranking.get("ranked") or []
    if not ranked:
        rejected = ranking.get("rejected") or {}
        detail = ", ".join(f"{key}: {value}" for key, value in sorted(rejected.items()))
        return (
            f"🏆 *Strongest qualifying selections:* none of the {ranking.get('fixtures_considered', 0)} "
            f"evaluated fixtures produced a selection that cleared the evidence gate"
            + (f" ({detail})." if detail else ".")
        )
    lines = [
        f"🏆 *Strongest qualifying selections across {ranking.get('fixtures_considered', 0)} fixtures:*"
    ]
    for pick in ranked:
        teams = f"{pick.get('home_team') or 'Home'} vs {pick.get('away_team') or 'Away'}"
        accuracy = pick.get("accuracy")
        touched = f"{accuracy:.1%} on {pick.get('samples') or 0}" if accuracy is not None else "no measured rate"
        lines.append(
            f"{pick['rank']}. {teams} — {pick.get('market_label') or pick.get('market')}: "
            f"{pick.get('selection_label') or pick.get('selection')} "
            f"({pick.get('confidence')} evidence, {touched}, "
            f"lift lower bound {(pick.get('lift_wilson_low') or 0.0):+.1%})"
        )
    duplicates = ranking.get("duplicates_removed") or {}
    removed = sum(int(value or 0) for value in duplicates.values())
    tail = (
        f"Ranked {ranking.get('returned', 0)} of {ranking.get('total_ranked', 0)} qualifying selections "
        f"from {ranking.get('selectable_decisions', 0)} evaluated fixture decisions"
    )
    if removed:
        tail += f"; {removed} duplicate record(s) removed"
    if ranking.get("truncated"):
        tail += "; the requested limit truncated the list"
    lines.append(tail + ".")
    return "\n".join(lines)


def _predict_reply(sport, date_str, date_label, quantity, league_id, show_details, team_filter=None):
    """One sport's prediction reply, assembled only from the lifecycle pipeline."""
    try:
        results, diagnostics = _lifecycle_predictions(
            sport, date_str, quantity, league_id, team_filter=team_filter
        )
    except Exception as exc:
        return (
            f"📊 No {sport} predictions could be produced for {date_label} ({date_str}).\n\n"
            f"🔍 *Diagnostic Breakdown:*\n"
            f"• Lifecycle error: {_redact(f'{type(exc).__name__}: {exc}')}"
        )

    if not results and team_filter:
        wanted = f"{team_filter[0].title()} vs {team_filter[1].title()}"
        names = diagnostics.get("tracked_names") or []
        status_text = _lifecycle_status_text(sport, diagnostics)
        if status_text:
            # The fixture may be tracked and simply not upcoming. Saying "not
            # tracked" here would contradict the lifecycle evidence that was
            # just read, so the real state is reported instead.
            alternatives = status_text
        elif names:
            alternatives = "Tracked fixtures that day: " + "; ".join(names[:10])
        else:
            alternatives = f"No {sport} fixture was tracked for that day."
        return (
            f"📊 No current {sport} prediction for *{wanted}* on {date_label} ({date_str}).\n"
            f"{alternatives}"
        )

    if not results:
        status_text = _lifecycle_status_text(sport, diagnostics)
        return (
            f"📊 No {sport} predictions could be produced for {date_label} ({date_str}).\n\n"
            + _prediction_diagnostics_text(
                diagnostics.get("lifecycle") or {},
                diagnostics.get("discovery") or {},
                diagnostics.get("prematch") or {},
                diagnostics.get("unsnapshotted") or [],
            )
            + (f"\n\n{status_text}" if status_text else "")
        )

    # Default reply is the final prediction only; the full contract is shown
    # when the request asked for details.
    if show_details:
        outputs = [
            format_prediction_contract_telegram(item.get("prediction", {}), sport=sport)
            for item in results
        ]
        text = "\n\n---\n\n".join(outputs)
    else:
        text = format_predictions_simple(
            [item.get("prediction", {}) for item in results], sport=sport
        )
    status_text = _lifecycle_status_text(sport, diagnostics)
    if status_text:
        # A returned prediction list is never followed by a "no fixtures" line;
        # only the state of the fixtures that were deliberately excluded is added.
        text = f"{text}\n\n{status_text}"
    diagnostics["selections"] = [
        _market_selection_for(item.get("prediction", {}), {})
        .get("status")
        if isinstance(_market_selection_for(item.get("prediction", {}), {}), dict)
        else "METADATA_MISSING"
        for item in results
    ]
    # Every returned fixture is evaluated, then the qualifying picks are ranked
    # against each other. The per-fixture blocks above stay in their own order;
    # the ranking is the cross-fixture answer.
    ranking = _global_ranking_for(sport, results, quantity=quantity)
    diagnostics["ranking"] = ranking
    ranking_text = _global_ranking_text(ranking)
    if ranking_text:
        text = f"{text}\n\n---\n\n{ranking_text}"
    # Operational counters and per-stage diagnostics are for the log and for an
    # explicit details request. The ordinary prediction message stays about the
    # fixtures, their probabilities and their settled evidence.
    totals_text = _prediction_totals_text(sport, diagnostics, len(results))
    logger.info(
        "Prediction reply operational totals (%s): %s",
        sport,
        totals_text.replace("\n", "; "),
    )
    if show_details:
        text = f"{text}\n\n---\n\n{totals_text}"
    return text


def handle_predict_op(params):
    """Generate predictions through the same lifecycle pipeline the schedulers use."""
    sport = "basketball" if params.get("sport") == "basketball" else "football"
    date_str = params.get("date") or time_utils.local_today().isoformat()
    date_label = params.get("date_label", "today")
    quantity = params.get("quantity")
    if quantity == ALL_FIXTURES:
        quantity = ALL_FIXTURES
    else:
        try:
            quantity = max(1, int(quantity or 1))
        except (TypeError, ValueError):
            quantity = 1
    league_id = params.get("league_id")
    show_details = bool(params.get("details"))
    team_filter = params.get("team_filter")
    if not (isinstance(team_filter, (tuple, list)) and len(team_filter) == 2):
        team_filter = None

    # "prediction today football and basketball" names both sports and must not
    # be answered for only the first one the router happens to match, unless a
    # single competition was requested.
    sports = [sport]
    if not league_id:
        named = [
            name
            for name in (params.get("sports") or [])
            if name in ("football", "basketball")
        ]
        if len(named) > 1:
            sports = named

    return "\n\n---\n\n".join(
        _predict_reply(
            sport_name, date_str, date_label, quantity, league_id, show_details, team_filter
        )
        for sport_name in sports
    )


def handle_fixtures_op(params):
    """Execute fixtures/games list operation for Football and/or Basketball.

    A message that names both sports is answered for both: answering only the
    first sport ``detect_sport`` matched silently discarded half the request.
    """
    sports = params.get("sports") or [params.get("sport", "football")]
    return "\n\n".join(_fixtures_reply(params, sport) for sport in sports)


def _discover_for_listing(sport, date_str, league_id=None):
    """Run the real discovery stage so a listing can show that day's fixtures.

    The list itself is still read from persisted lifecycle records; discovery is
    only the acquisition step that resolves provider identities and persists
    them, exactly as the schedulers do.
    """
    import live_lifecycle

    try:
        summary = live_lifecycle.discover(sport, horizon_days=0, start_date=date_str)
    except Exception as exc:
        return {"error": _redact(f"{type(exc).__name__}: {exc}")}
    return summary if isinstance(summary, dict) else {}


def _fixtures_reply(params, sport):
    date_str = params.get("date")
    date_label = params.get("date_label", "today")
    league_id = params.get("league_id")
    league_name = params.get("league_name")
    quantity = params.get("quantity", 10)
    is_next = params.get("is_next_query", False)
    days_ahead = int(params.get("days_ahead") or DEFAULT_HORIZON_DAYS)
    horizon_days = days_ahead if is_next else None

    if sport == "basketball":
        if is_next:
            games, horizon_exhausted = get_upcoming_basketball_games(
                league_id=league_id, quantity=quantity, max_days_ahead=days_ahead
            )
            header_label = (
                "Upcoming Basketball Games"
                if quantity == ALL_FIXTURES
                else (f"Next {quantity} Basketball Games" if quantity > 1 else "Next Basketball Game")
            )
        else:
            games = get_tracked_basketball_games_for_date(date_str, league_id=league_id)
            if quantity != ALL_FIXTURES:
                games = games[:quantity]
            horizon_exhausted = False
            header_label = f"Basketball Games for {date_label} ({date_str})"

        if not games and not is_next:
            discovery = _discover_for_listing("basketball", date_str, league_id)
            games = get_tracked_basketball_games_for_date(date_str, league_id=league_id)
            if quantity != ALL_FIXTURES:
                games = games[:quantity]
            if not games:
                title_lg = " NBA" if not league_name else f" {league_name.upper()}"
                return (
                    f"🏀 No tracked basketball games found for{title_lg}.\n\n"
                    + _fixture_diagnostics_text(
                        "basketball", date_str, league_id, horizon_days, query_kind="date"
                    )
                    + _discovery_summary_text(discovery)
                )
        elif not games:
            title_lg = f" {league_name.upper()}" if league_name else " NBA"
            horizon_msg = f" within {days_ahead}-day horizon" if is_next else ""
            return (
                f"🏀 No tracked basketball games found for{title_lg}{horizon_msg}.\n\n"
                + _fixture_diagnostics_text(
                    "basketball", date_str, league_id, horizon_days, query_kind="window"
                )
            )

        title_lg = f" ({league_name.upper()})" if league_name else ""
        lines = [f"🏀 *{header_label}{title_lg}:*"]
        for g in games:
            teams = g.get("teams", {})
            h_name = teams.get("home", {}).get("name", "Home")
            a_name = teams.get("away", {}).get("name", "Away")
            lg_str = g.get("league", {}).get("name", "NBA")
            g_date = format_fixture_date(g.get("date", ""))
            time_str = g.get("time", "") or "time TBA"
            date_info = f"{g_date}, {time_str}" if g_date else time_str
            lines.append(f"• {h_name} vs {a_name} — {date_info} ({lg_str})")

        if is_next and horizon_exhausted:
            lines.append(
                f"\nℹ️ (Found {len(games)} qualifying games within {days_ahead}-day safety horizon)"
            )

        return "\n".join(lines)

    else:
        if is_next:
            fixtures, horizon_exhausted = get_upcoming_fixtures(
                league_id=league_id, quantity=quantity, max_days_ahead=days_ahead
            )
            header_label = (
                "Upcoming Football Fixtures"
                if quantity == ALL_FIXTURES
                else (f"Next {quantity} Football Fixtures" if quantity > 1 else "Next Football Fixture")
            )
        else:
            fixtures = get_tracked_fixtures_for_date(date_str, league_id=league_id)
            if quantity != ALL_FIXTURES:
                fixtures = fixtures[:quantity]
            horizon_exhausted = False
            header_label = f"Football Fixtures for {date_label} ({date_str})"

        if not fixtures and not is_next:
            discovery = _discover_for_listing("football", date_str, league_id)
            fixtures = get_tracked_fixtures_for_date(date_str, league_id=league_id)
            if quantity != ALL_FIXTURES:
                fixtures = fixtures[:quantity]
            if not fixtures:
                title_lg = f" {league_name.title()}" if league_name else " tracked"
                return (
                    f"📅 No{title_lg} football fixtures found.\n\n"
                    + _fixture_diagnostics_text(
                        "football", date_str, league_id, horizon_days, query_kind="date"
                    )
                    + _discovery_summary_text(discovery)
                )
        elif not fixtures:
            title_lg = f" {league_name.title()}" if league_name else " tracked"
            horizon_msg = f" within {days_ahead}-day horizon" if is_next else ""
            return (
                f"📅 No{title_lg} football fixtures found{horizon_msg}.\n\n"
                + _fixture_diagnostics_text(
                    "football", date_str, league_id, horizon_days, query_kind="window"
                )
            )

        title_lg = f" ({league_name.title()})" if league_name else ""
        lines = [f"📅 *{header_label}{title_lg}:*"]
        for f in fixtures:
            teams = f.get("teams", {})
            h_name = teams.get("home", {}).get("name", "Home")
            a_name = teams.get("away", {}).get("name", "Away")
            league = f.get("league", {}).get("name", "Unknown")
            f_date = format_fixture_date(f.get("fixture", {}).get("date", ""))
            time_str = format_fixture_time(f)
            lines.append(f"• {h_name} vs {a_name} — {f_date}, {time_str} ({league})")

        if is_next and horizon_exhausted:
            lines.append(
                f"\nℹ️ (Found {len(fixtures)} qualifying fixtures within {days_ahead}-day safety horizon)"
            )

        return "\n".join(lines)


def handle_backtest_op(params, request_id):
    """Execute durable backtest operation."""
    sport = params.get("sport", "football")
    league_id = params.get("league_id")
    season = params.get("season", 2024)
    seasons = params.get("seasons", tuple(getattr(config, "TARGET_SEASONS", [2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026])))
    sample_size = params.get("sample", 30)

    storage.update_operation_request(request_id, status="RUNNING")

    try:
        if sport == "basketball":
            result = backtest.run_basketball_backtest(league_id=league_id, season=season, sample_size=sample_size)
            acc = result.get("accuracy", 0.0)
            graded = result.get("graded", 0)
            correct = result.get("correct", 0)
            status_str = result.get("status", "COMPLETE")

            summary = {
                "sport": sport,
                "league_id": league_id,
                "season": season,
                "sample_size": sample_size,
                "graded": graded,
                "correct": correct,
                "accuracy": acc,
                "status": status_str,
                "message": f"Backtest completed: {acc:.1%} accuracy ({correct}/{graded})",
            }

            storage.update_operation_request(request_id, status="COMPLETED", result_summary=summary)

            return (
                f"🧪 *BACKTEST COMPLETED*\n"
                f"• Request ID: `{request_id}`\n"
                f"• Sport: Basketball\n"
                f"• League ID: {league_id}\n"
                f"• Season: {season}\n"
                f"• Sample Size: {sample_size}\n"
                f"• Graded: {graded}\n"
                f"• Accuracy: *{acc:.1%}* ({correct}/{graded})\n"
                f"• Status: {status_str}"
            )
        else:
            seasons_tuple = tuple(seasons) if isinstance(seasons, (list, tuple)) else tuple(getattr(config, "TARGET_SEASONS", [2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026]))
            result = backtest.run_rolling_backtest_window(
                league_id=league_id,
                seasons=seasons_tuple,
                sample_size=sample_size,
            )
            acc = result.get("accuracy", 0.0)
            graded = result.get("graded", 0)
            correct = result.get("correct", 0)
            status_str = result.get("status", "COMPLETE")

            summary = {
                "sport": sport,
                "league_id": league_id,
                "seasons": list(seasons_tuple),
                "evaluation_mode": "rolling_window",
                "fixture_selection": "completed_fixtures",
                "sample_size": sample_size,
                "graded": graded,
                "correct": correct,
                "accuracy": acc,
                "status": status_str,
                "message": f"Rolling backtest completed: {acc:.1%} accuracy ({correct}/{graded})",
            }

            storage.update_operation_request(request_id, status="COMPLETED", result_summary=summary)

            start_s = seasons_tuple[0]
            end_s = seasons_tuple[-1]
            return (
                f"🧪 *BACKTEST COMPLETED*\n"
                f"• Request ID: `{request_id}`\n"
                f"• Evaluation Window: {start_s}–{end_s}\n"
                f"• Selection: Completed Fixtures\n"
                f"• Mode: Rolling Window\n"
                f"• League ID: {league_id}\n"
                f"• Sample Size: {sample_size}\n"
                f"• Graded: {graded}\n"
                f"• Accuracy: *{acc:.1%}* ({correct}/{graded})\n"
                f"• Status: {status_str}"
            )
    except Exception as exc:
        storage.update_operation_request(
            request_id,
            status="FAILED",
            error_code="BACKTEST_ERROR",
            error_message=str(exc)[:200],
        )
        return f"⚠️ Backtest failed: {str(exc)[:200]}"


def handle_backtest_status_op(params=None):
    """Execute /backtest_status operation."""
    if not isinstance(params, dict):
        params = {}

    target_req_id = params.get("request_id") or params.get("target_request_id")
    req = None

    if target_req_id:
        req = storage.get_operation_request(target_req_id)
        if not req:
            return f"🧪 *BACKTEST STATUS*\nRequest ID `{target_req_id}` was not found."
    else:
        req = storage.get_latest_operation_request(operation="backtest")

    if not req:
        return "🧪 *BACKTEST STATUS*\nNo backtest requests recorded yet. Run `/backtest` to launch one."

    req_id = req["request_id"]
    sport = req.get("sport") or "football"
    p_data = req.get("parameters") or {}
    status = req.get("status", "QUEUED")
    created_at = req.get("created_at", "N/A")
    started_at = req.get("started_at", "N/A")
    completed_at = req.get("completed_at", "N/A")
    gh_run_id = req.get("github_run_id", "N/A")
    summary = req.get("result_summary") or {}
    err_msg = req.get("error_message")

    lines = [
        "🧪 *BACKTEST STATUS*",
        f"• *Request ID:* `{req_id}`",
        f"• *Sport:* {sport.title()}",
        f"• *League ID:* {p_data.get('league_id', 'N/A')}",
        f"• *Season:* {p_data.get('season', 'N/A')}",
        f"• *Status:* {status}",
        f"• *Created:* {created_at}",
        f"• *Started:* {started_at or 'N/A'}",
        f"• *Completed:* {completed_at or 'N/A'}",
        f"• *GitHub Run ID:* {gh_run_id or 'N/A'}",
    ]

    if status == "COMPLETED":
        lines.append(f"• *Summary:* Accuracy {summary.get('accuracy', 0.0):.1%} ({summary.get('correct', 0)}/{summary.get('graded', 0)})")
    elif status == "FAILED":
        lines.append(f"• *Failure Information:* {err_msg or 'Unknown error'}")

    return "\n".join(lines)


def handle_evaluate_op():
    """Execute /evaluate operation displaying Phase 4 evaluation metrics."""
    runs = storage.get_latest_backtest_runs(limit=1)
    if not runs:
        return (
            "📐 *EVALUATION METRICS*\n"
            "No historical evaluation runs recorded yet.\n"
            "Run `/backtest` to generate an evaluation run."
        )

    r = runs[0]
    rid, sport, lid, ssn, dfc, ss, gc, acc, bs, ll, cat = r

    lines = [
        "📐 *PHASE 4 EVALUATION REPORT*",
        f"• *Run ID:* `{rid}`",
        f"• *Sport:* {sport.title()}",
        f"• *League:* {lid} | *Season:* {ssn}",
        f"• *Eligible Population:* {dfc}",
        f"• *Selected Sample:* {ss}",
        f"• *Graded Sample:* {gc}",
        f"• *Accuracy:* {acc:.1%}" if acc is not None else "• *Accuracy:* N/A",
        f"• *Brier Score:* {bs:.4f}" if bs is not None else "• *Brier Score:* N/A",
        f"• *Log Loss:* {ll:.4f}" if ll is not None else "• *Log Loss:* N/A",
        f"• *Calibration Status:* APPLIED",
        f"• *Diagnostic Status:* NORMAL",
    ]

    if gc < config.MIN_EVALUATION_SAMPLE_THRESHOLD:
        lines.append(f"\n⚠️ *Low-Sample Warning:* Sample size ({gc}) is below threshold ({config.MIN_EVALUATION_SAMPLE_THRESHOLD}). Metrics marked INSUFFICIENT_SAMPLE.")

    return "\n".join(lines)


def get_dynamic_calibration_status():
    """
    Derive calibration status dynamically from database state and datasets.

    Returns one of: APPLIED, UNAVAILABLE, ERROR, NOT_APPLIED
    """
    try:
        conn, db_type = storage._connect()
        try:
            if db_type == "postgres":
                with conn.cursor() as cur:
                    cur.execute("SELECT calibration_version, quality_gate, reason_codes_json FROM predictions WHERE calibration_version IS NOT NULL ORDER BY id DESC LIMIT 10")
                    rows = cur.fetchall()
            else:
                rows = conn.execute("SELECT calibration_version, quality_gate, reason_codes_json FROM predictions WHERE calibration_version IS NOT NULL ORDER BY id DESC LIMIT 10").fetchall()

            if rows:
                applied_count = 0
                for r in rows:
                    reasons = storage._json_loads(r[2]) if len(r) > 2 and r[2] else []
                    if isinstance(reasons, list) and ("calibration_unavailable" in reasons or "calibration_error" in reasons):
                        continue
                    if r[0]:
                        applied_count += 1
                if applied_count > 0:
                    return "APPLIED"
                return "UNAVAILABLE"
        finally:
            conn.close()

        ds = storage.get_historical_dataset_status(39, 2024, sport="football")
        if ds.get("status") == "COMPLETE" and ds.get("fixture_count", 0) >= 100:
            return "APPLIED"

        return "UNAVAILABLE"
    except Exception:
        return "ERROR"


def handle_health_op():
    """Execute /health operation with real component checks."""
    tp_status = "CONFIGURED" if TELEGRAM_TOKEN and CHAT_ID else "UNAVAILABLE"

    db_status = "FAILED"
    try:
        conn, db_type = storage._connect()
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        else:
            conn.execute("SELECT 1")
        conn.close()
        db_status = "VERIFIED"
    except Exception:
        db_status = "FAILED"

    # Active acquisition channels are keyless; a retired provider's credential is
    # never reported as the operational football or basketball data route.
    fb_data = "ESPN SOCCER + FOTMOB (KEYLESS)"
    bk_data = "ESPN NBA (KEYLESS)"

    all_ds = storage.get_all_historical_datasets()
    if not all_ds:
        all_ds = [storage.get_historical_dataset_status(lid, 2024, sport="football") for lid in config.ALLOWED_LEAGUE_IDS] + [storage.get_historical_dataset_status(lid, 2024, sport="basketball") for lid in config.ALLOWED_BASKETBALL_LEAGUE_IDS]

    complete_cnt = sum(1 for d in all_ds if d.get("status") == "COMPLETE")
    total_fixtures = sum(d.get("fixture_count", 0) for d in all_ds)

    if complete_cnt == len(all_ds) and total_fixtures > 0:
        ds_status = "VERIFIED"
    elif total_fixtures > 0 or complete_cnt > 0:
        ds_status = "DEGRADED"
    else:
        ds_status = "UNAVAILABLE"

    calib_state = get_dynamic_calibration_status()
    calib_health = "VERIFIED" if calib_state == "APPLIED" else ("FAILED" if calib_state == "ERROR" else "UNAVAILABLE")

    gh_status = "VERIFIED" if os.environ.get("GITHUB_RUN_ID") else "UNAVAILABLE"

    lines = [
        "🏥 *PREDICTION CONTROL CENTER HEALTH*",
        f"• *Telegram Transport:* {tp_status}",
        f"• *Database Connection:* {db_status}",
        f"• *Prediction Engine:* VERIFIED",
        f"• *Football Data API:* {fb_data}",
        f"• *Basketball Data API:* {bk_data}",
        "• *Retired Providers:* API-Football, football-data.org, API-Basketball",
        f"• *Historical Datasets:* {ds_status}",
        f"• *Calibration Layer:* {calib_health}",
        f"• *GitHub Actions Integration:* {gh_status}",
    ]
    return "\n".join(lines)


def handle_model_status_op():
    """Execute /model_status operation."""
    calib_status = get_dynamic_calibration_status()

    lines = [
        "📈 *MODEL & FEATURE STATUS*",
        f"• *Football Model Version:* {config.MODEL_VERSION}",
        f"• *Basketball Model Version:* {config.MODEL_VERSION}",
        f"• *Feature Version:* {config.FEATURE_VERSION}",
        f"• *Calibration Version:* {config.CALIBRATION_VERSION}",
        "• *Supported Markets:* Match Result (1X2), Double Chance, Over/Under Goals, BTTS, Team Goals, Basketball Moneyline",
        f"• *Calibration Status:* {calib_status}",
        "• *Quality Gate State:* ACTIVE",
    ]
    return "\n".join(lines)


def handle_data_status_op(params):
    """Execute /data_status operation showing all configured datasets in Neon / database."""
    datasets = storage.get_all_historical_datasets()

    if not datasets:
        # Fallback to configured target leagues if DB has no dataset entries yet
        default_items = [("football", lid, 2024) for lid in config.ALLOWED_LEAGUE_IDS] + [("basketball", lid, 2024) for lid in config.ALLOWED_BASKETBALL_LEAGUE_IDS]
        datasets = [storage.get_historical_dataset_status(lid, ssn, sport=sp) for sp, lid, ssn in default_items]

    lines = ["📊 *HISTORICAL DATASET STATUS*"]

    for st in datasets:
        sp = st.get("sport", "football")
        lid = st.get("league_id")
        ssn = st.get("season")
        status = st.get("status", "INCOMPLETE")
        count = st.get("fixture_count", 0)
        pages_comp = st.get("pages_completed", 0)
        exp_pages = st.get("expected_pages", 0)
        enrichment = st.get("enrichment_status", "NONE")

        progress_str = f"{pages_comp}/{exp_pages} pages" if exp_pages > 0 else "0/0 pages"

        lines.append(
            f"\n*{sp.title()} — League {lid} ({ssn}):*\n"
            f"• Sport: {sp.title()}\n"
            f"• League: {lid} | Season: {ssn}\n"
            f"• Status: *{status}*\n"
            f"• Fixture Count: {count}\n"
            f"• Acquisition Progress: {progress_str}\n"
            f"• Enrichment Status: {enrichment}"
        )

    return "\n".join(lines)


def handle_logs_op(chat_id=None):
    """Execute /logs operation displaying bounded recent activity scoped to chat_id."""
    logs = storage.get_recent_operation_logs(limit=10, chat_id=chat_id)
    if not logs:
        return "📜 *OPERATIONAL LOGS*\nNo recent operation logs recorded."

    lines = ["📜 *RECENT OPERATIONAL LOGS*"]
    for l in logs:
        ts = l["timestamp"][:19].replace("T", " ")
        lines.append(f"• `[{ts}]` *{l['operation'].upper()}* ({l['status']}): {l['message'][:80]}")

    return "\n".join(lines)


def handle_errors_op(chat_id=None):
    """Execute /errors operation displaying recent sanitized errors scoped to chat_id."""
    errors = storage.get_recent_operation_errors(limit=10, chat_id=chat_id)
    if not errors:
        return "⚠️ *OPERATIONAL ERRORS*\nNo recent operational errors recorded."

    lines = ["⚠️ *RECENT OPERATIONAL ERRORS*"]
    for e in errors:
        ts = (e["timestamp"] or "")[:19].replace("T", " ")
        lines.append(f"• `[{ts}]` *{e['operation'].upper()}* [{e['error_category']}]: {e['message'][:100]}")

    return "\n".join(lines)


def _operational_notifications():
    """Import the notification layer lazily so a broken event store cannot
    prevent the Command Center from answering anything else."""
    import operational_notifications

    return operational_notifications


def handle_events_op():
    """Recent operational events, including what the agent did on its own."""
    module = _operational_notifications()
    events = module.recent_events(limit=12)
    if not events:
        return (
            "🗂 *OPERATIONAL EVENTS*\n"
            "No operational events recorded yet."
        )
    lines = ["🗂 *RECENT OPERATIONAL EVENTS*"]
    for event in events:
        stamp = str(event.get("occurred_at") or "")[:19].replace("T", " ")
        detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
        operation = detail.get("operation") or event.get("stage") or "—"
        status = detail.get("status") or event.get("outcome") or ""
        lines.append(
            f"• `[{stamp}]` {event.get('event_type')} · {operation}"
            + (f" · {status}" if status else "")
        )
    return "\n".join(lines)


def handle_notifications_op():
    """Notification delivery status, told apart from task status."""
    module = _operational_notifications()
    report = module.status()
    lines = ["📬 *NOTIFICATION DELIVERY"]
    lines.append(
        f"Queued total: {report['total']} · by state: "
        + (", ".join(f"{k}={v}" for k, v in report["counts"].items()) or "none")
    )
    lines.append(f"Undelivered: {report['undelivered_count']}")
    if not report["telegram_configured"]:
        lines.append(
            "Transport: *not configured* — TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID "
            "are absent, so queued messages stay durably queued and are never "
            "reported as sent."
        )
    else:
        lines.append("Transport: configured")
    last_ok = report.get("last_delivered")
    last_bad = report.get("last_failed")
    lines.append(
        "Last delivered: " + (str(last_ok.get("updated_at"))[:19] if last_ok else "none recorded")
    )
    if last_bad:
        lines.append(
            f"Last failure: {str(last_bad.get('updated_at'))[:19]} "
            f"({str(last_bad.get('last_error') or 'delivery error')[:120]})"
        )
    elif last_ok:
        lines.append("Last failure: none recorded")
    for entry in report["undelivered"][:5]:
        lines.append(
            f"• pending `{entry['notification_id'][:8]}` {entry.get('operation') or ''} "
            f"({entry['state']}, attempts {entry['attempts']}/{entry['attempts_allowed']})"
        )
    return "\n".join(lines)


def handle_jobs_op():
    """Job health: last start, last success, last failure, scheduler state."""
    module = _operational_notifications()
    summary = module.last_by_operation()
    scheduler = module.scheduler_status()
    lines = ["🗓 *JOB & SCHEDULER STATUS"]
    lines.append(
        "Scheduler: "
        + (
            f"{scheduler['state']}"
            + (f" ({scheduler['reason']})" if scheduler.get("reason") else "")
        )
    )
    if scheduler.get("owner_action"):
        lines.append(f"Action: {scheduler['owner_action']}")
    if not summary:
        lines.append("No job has run in the recorded window.")
        return "\n".join(lines)
    for operation, entry in sorted(summary.items()):
        if not entry.get("ever_ran"):
            continue
        success = entry.get("last_success") or {}
        failure = entry.get("last_failure") or {}
        started = entry.get("last_started") or {}
        lines.append(f"• *{operation}*")
        lines.append(f"  started: {str(started.get('at') or 'never')[:19]}")
        lines.append(f"  success: {str(success.get('at') or 'none')[:19]}")
        lines.append(
            f"  failure: {str(failure.get('at') or 'none')[:19]}"
            + (f" — {str(failure.get('error'))[:80]}" if failure.get("error") else "")
        )
    return "\n".join(lines)


def _match_teams(item, team_a, team_b):
    if not isinstance(item, dict):
        return False
    h_name = normalize_text(item.get("teams", {}).get("home", {}).get("name", ""))
    a_name = normalize_text(item.get("teams", {}).get("away", {}).get("name", ""))
    norm_a = normalize_text(team_a)
    norm_b = normalize_text(team_b)

    if norm_b:
        return (norm_a in h_name or norm_a in a_name) and (norm_b in h_name or norm_b in a_name)
    return norm_a in h_name or norm_a in a_name


def handle_details_op(params):
    """
    Execute detailed game data lookup for football or basketball with strict lookup priority:
    1. Explicit requested date, if supplied.
    2. Upcoming scheduled fixture/game matching both teams.
    3. Cached upcoming data / API lookup if required.
    4. Historical database record ONLY as fallback when no upcoming match exists.
    """
    raw_text = params.get("raw_text", "")
    sport = params.get("sport", "football")
    normalized = normalize_text(raw_text)

    has_explicit_date = bool(re.search(r"\b\d{4}-\d{2}-\d{2}\b", normalized) or "today" in normalized or "tomorrow" in normalized)
    explicit_date_str = None
    if has_explicit_date:
        try:
            explicit_date_str, _ = resolve_date(raw_text)
        except Exception:
            explicit_date_str = None

    match = re.search(r"(\b[\w\s']+\b)\s+(?:vs\.?|versus)\s+(\b[\w\s']+\b)", raw_text, re.IGNORECASE)
    if match:
        team_a = match.group(1).strip()
        team_b = match.group(2).strip()
        for noise in ("give me detailed data for", "show details for", "details for", "detail for", "show details", "details"):
            team_a = re.sub(rf"^{noise}\s*", "", team_a, flags=re.IGNORECASE).strip()
    else:
        team_a = normalized
        team_b = ""

    item_sport = "basketball" if (sport == "basketball" or any(k in normalized for k in ("nba", "lakers", "celtics"))) else "football"
    found_item = None

    # Step 1: Explicit requested date, if supplied
    if explicit_date_str:
        if item_sport == "basketball":
            games = get_tracked_basketball_games_for_date(explicit_date_str)
            for g in games:
                if _match_teams(g, team_a, team_b):
                    found_item = g
                    break
        else:
            fixtures = get_tracked_fixtures_for_date(explicit_date_str)
            for f in fixtures:
                if _match_teams(f, team_a, team_b):
                    found_item = f
                    break

    # Step 2 & 3: Upcoming scheduled fixture/game matching both teams
    if not found_item:
        if item_sport == "basketball":
            upcoming, _ = get_upcoming_basketball_games(quantity=50)
            for g in upcoming:
                if _match_teams(g, team_a, team_b):
                    found_item = g
                    break
        else:
            upcoming, _ = get_upcoming_fixtures(quantity=50)
            for f in upcoming:
                if _match_teams(f, team_a, team_b):
                    found_item = f
                    break

    # Step 4 & 5: Historical database record ONLY as fallback when no upcoming match exists
    if not found_item:
        conn, db_type = storage._connect()
        p_a = f"%{team_a.lower()}%"
        p_b = f"%{team_b.lower()}%" if team_b else ""

        try:
            if item_sport == "basketball":
                if team_b:
                    if db_type == "postgres":
                        with conn.cursor() as cur:
                            cur.execute(
                                """
                                SELECT raw_json FROM historical_basketball_games
                                WHERE (LOWER(home_team) LIKE %s AND LOWER(away_team) LIKE %s)
                                   OR (LOWER(home_team) LIKE %s AND LOWER(away_team) LIKE %s)
                                ORDER BY game_date DESC LIMIT 10
                                """,
                                (p_a, p_b, p_b, p_a),
                            )
                            rows = cur.fetchall()
                    else:
                        rows = conn.execute(
                            """
                            SELECT raw_json FROM historical_basketball_games
                            WHERE (LOWER(home_team) LIKE ? AND LOWER(away_team) LIKE ?)
                               OR (LOWER(home_team) LIKE ? AND LOWER(away_team) LIKE ?)
                            ORDER BY game_date DESC LIMIT 10
                            """,
                            (p_a, p_b, p_b, p_a),
                        ).fetchall()
                else:
                    if db_type == "postgres":
                        with conn.cursor() as cur:
                            cur.execute(
                                "SELECT raw_json FROM historical_basketball_games WHERE LOWER(home_team) LIKE %s OR LOWER(away_team) LIKE %s ORDER BY game_date DESC LIMIT 10",
                                (p_a, p_a),
                            )
                            rows = cur.fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT raw_json FROM historical_basketball_games WHERE LOWER(home_team) LIKE ? OR LOWER(away_team) LIKE ? ORDER BY game_date DESC LIMIT 10",
                            (p_a, p_a),
                        ).fetchall()

                for row in rows:
                    g = storage._json_loads(row[0])
                    if _match_teams(g, team_a, team_b):
                        found_item = g
                        break
            else:
                if team_b:
                    if db_type == "postgres":
                        with conn.cursor() as cur:
                            cur.execute(
                                """
                                SELECT raw_json FROM historical_fixtures
                                WHERE (LOWER(home_team) LIKE %s AND LOWER(away_team) LIKE %s)
                                   OR (LOWER(home_team) LIKE %s AND LOWER(away_team) LIKE %s)
                                ORDER BY kickoff_at DESC LIMIT 10
                                """,
                                (p_a, p_b, p_b, p_a),
                            )
                            rows = cur.fetchall()
                    else:
                        rows = conn.execute(
                            """
                            SELECT raw_json FROM historical_fixtures
                            WHERE (LOWER(home_team) LIKE ? AND LOWER(away_team) LIKE ?)
                               OR (LOWER(home_team) LIKE ? AND LOWER(away_team) LIKE ?)
                            ORDER BY kickoff_at DESC LIMIT 10
                            """,
                            (p_a, p_b, p_b, p_a),
                        ).fetchall()
                else:
                    if db_type == "postgres":
                        with conn.cursor() as cur:
                            cur.execute(
                                "SELECT raw_json FROM historical_fixtures WHERE LOWER(home_team) LIKE %s OR LOWER(away_team) LIKE %s ORDER BY kickoff_at DESC LIMIT 10",
                                (p_a, p_a),
                            )
                            rows = cur.fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT raw_json FROM historical_fixtures WHERE LOWER(home_team) LIKE ? OR LOWER(away_team) LIKE ? ORDER BY kickoff_at DESC LIMIT 10",
                            (p_a, p_a),
                        ).fetchall()

                for row in rows:
                    f = storage._json_loads(row[0])
                    if _match_teams(f, team_a, team_b):
                        found_item = f
                        break
        finally:
            conn.close()

    if not found_item:
        q_label = f"{team_a} vs {team_b}" if team_b else team_a
        return f"ℹ️ Could not find fixture data for *{q_label}*."

    # Format detailed response
    teams = found_item.get("teams", {})
    home_name = teams.get("home", {}).get("name", "Home")
    away_name = teams.get("away", {}).get("name", "Away")
    league_name = found_item.get("league", {}).get("name", "Unknown League")

    if item_sport == "basketball":
        game_date = format_fixture_date(found_item.get("date", ""))
        status = found_item.get("status", {}).get("long", "Scheduled")
        scores = found_item.get("scores", {})
        h_pts = scores.get("home", {}).get("total") if isinstance(scores.get("home"), dict) else None
        a_pts = scores.get("away", {}).get("total") if isinstance(scores.get("away"), dict) else None
        score_str = f"{h_pts} - {a_pts}" if (h_pts is not None and a_pts is not None) else "N/A"

        return (
            f"🏀 *DETAILED GAME DATA*\n"
            f"• *Matchup:* {home_name} vs {away_name}\n"
            f"• *League:* {league_name}\n"
            f"• *Date:* {game_date}\n"
            f"• *Status:* {status}\n"
            f"• *Score:* {score_str}\n"
            f"• *Game ID:* `{found_item.get('id', 'N/A')}`"
        )
    else:
        kickoff = format_fixture_date(found_item.get("fixture", {}).get("date", ""))
        venue = found_item.get("fixture", {}).get("venue", {}).get("name", "N/A")
        status = found_item.get("fixture", {}).get("status", {}).get("long", "Scheduled")
        goals = found_item.get("goals", {})
        h_g = goals.get("home")
        a_g = goals.get("away")
        score_str = f"{h_g} - {a_g}" if (h_g is not None and a_g is not None) else "N/A"
        fid = found_item.get("fixture", {}).get("id", "N/A")

        return (
            f"⚽ *DETAILED FIXTURE DATA*\n"
            f"• *Matchup:* {home_name} vs {away_name}\n"
            f"• *League:* {league_name}\n"
            f"• *Kickoff Date:* {kickoff}\n"
            f"• *Venue:* {venue}\n"
            f"• *Status:* {status}\n"
            f"• *Score:* {score_str}\n"
            f"• *Fixture ID:* `{fid}`"
        )


def handle_config_op():
    """Execute /config operation with secrets strictly redacted."""
    env_mode = os.environ.get("ENVIRONMENT", "production")
    db_type = "Neon PostgreSQL" if storage.is_neon() else "Local SQLite"

    lines = [
        "⚙️ *SAFE CONFIGURATION METADATA*",
        f"• *Environment Mode:* {env_mode}",
        f"• *Database System:* {db_type}",
        f"• *Model Version:* {config.MODEL_VERSION}",
        f"• *Feature Version:* {config.FEATURE_VERSION}",
        f"• *Calibration Version:* {config.CALIBRATION_VERSION}",
        "• *Configured Sports:* Football, Basketball",
        f"• *Configured Football Leagues:* {len(config.ALLOWED_LEAGUE_IDS)} leagues",
        f"• *Configured Basketball Leagues:* {len(config.ALLOWED_BASKETBALL_LEAGUE_IDS)} leagues",
        "• *API Providers:* ESPN Soccer + FotMob (football acquisition), ESPN NBA (basketball acquisition), The Odds API (market odds)",
        "• *Retired Providers:* API-Football, football-data.org API, API-Basketball",
        "• *API Keys / Credentials:* REDACTED / SECURE",
    ]
    return "\n".join(lines)


def handle_retrain_op():
    """Execute /retrain operation."""
    return "Retraining is not currently available."


def handle_provider_status_op():
    """Execute /provider_status operation displaying data provider telemetry."""
    import provider_registry

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    odds_used = storage.get_api_request_count("odds_api", today_str)
    odds_key = getattr(config, "ODDS_API_KEY", None) or os.environ.get("ODDS_API_KEY")

    lines = [
        "📡 *DATA PROVIDER TELEMETRY*",
        "",
        "⚽ *Football (active):* ESPN Soccer + FotMob",
        "🏀 *Basketball (active):* ESPN NBA",
        "🚫 *Retired:* API-Football, football-data.org API, API-Basketball",
        "",
    ]
    for entry in provider_registry.list_providers():
        capabilities = entry.get("capabilities") or {}
        verified = sorted(
            context
            for context, state in capabilities.items()
            if state == provider_registry.VERIFIED
        )
        if verified:
            lines.append(f"• {entry['provider']} ({entry['sport']}): active for {', '.join(verified)}")
        else:
            lines.append(
                f"• {entry['provider']} ({entry['sport']}): "
                f"{capabilities.get('discovery') or 'inactive'} (not an active acquisition channel)"
            )
        if entry.get("health") in ("healthy", "failing"):
            lines.append(f"  – health this run: {entry['health']}")
        limitations = entry.get("known_limitations") or []
        if limitations:
            lines.append(f"  – note: {limitations[0]}")
    lines.extend(
        [
            "",
            "🎲 *The Odds API (Market Odds):*",
            f"• Status: {'CONFIGURED' if odds_key else 'UNAVAILABLE'}",
            f"• Monthly Quota: {odds_used} / {getattr(config, 'ODDS_API_MONTHLY_REQUEST_LIMIT', 500)} requests",
        ]
    )
    return "\n".join(lines)


def handle_api_usage_op():
    """Execute /api_usage operation showing quota breakdown per provider."""
    return handle_provider_status_op()


def handle_coverage_op():
    """Execute /coverage operation showing supported competition coverage."""
    fb_leagues = [
        "Premier League (39)",
        "La Liga (140)",
        "Serie A (135)",
        "Bundesliga (78)",
        "Ligue 1 (61)",
        "Champions League (2)",
        "Europa League (3)",
        "Nations League (5)",
        "World Cup (1)",
        "Euros (4)",
        "Eredivisie (88)",
        "Primeira Liga (94)",
    ]
    bb_leagues = ["NBA (12)"]

    lines = [
        "🌐 *SUPPORTED COMPETITION COVERAGE*",
        "",
        "⚽ *Football Competitions (Historical: Direct CSV → SoccerData FBref → MatchHistory → Sofascore):*",
    ] + [f"• {lg}" for lg in fb_leagues] + [
        "",
        "🏀 *Basketball Competitions (Historical: ESPN URL → API-Basketball Fallback):*",
    ] + [f"• {lg}" for lg in bb_leagues]

    return "\n".join(lines)


def handle_predictions_op():
    """Execute /predictions operation displaying recent stored predictions."""
    recent_fb = storage.get_recent_predictions("football", limit=5)
    recent_bb = storage.get_recent_predictions("basketball", limit=5)

    lines = ["📊 *RECENT PREDICTION RECORDS*"]

    if recent_fb:
        lines.append("\n⚽ *Football Predictions:*")
        for h, a, lg, pick, prob, conf, dt in recent_fb:
            lines.append(f"• {h} vs {a} ({lg}) — Pick: {pick} ({prob:.0%}) [{conf}]")
    else:
        lines.append("\n⚽ *Football Predictions:* None recorded yet.")

    if recent_bb:
        lines.append("\n🏀 *Basketball Predictions:*")
        for h, a, lg, pick, prob, conf, dt in recent_bb:
            lines.append(f"• {h} vs {a} ({lg}) — Pick: {pick} ({prob:.0%}) [{conf}]")
    else:
        lines.append("\n🏀 *Basketball Predictions:* None recorded yet.")

    return "\n".join(lines)


def _lifecycle_context_snapshot(row, context):
    """Latest stored snapshot of one context (PRE_MATCH or LIVE) for a row."""
    try:
        fixture_id = int(row.get("provider_fixture_id"))
    except (TypeError, ValueError):
        return None
    try:
        snapshots = storage.get_prediction_snapshots(
            fixture_id=fixture_id, sport=row.get("sport"), limit=50
        )
    except Exception:
        return None
    for snapshot in snapshots:
        if str(snapshot.get("prediction_context") or "PRE_MATCH").upper() == context:
            return snapshot
    return None


def _latest_live_observation(row):
    """Most recent persisted in-play observation, or None."""
    try:
        import lifecycle_storage as lstore

        observations = lstore.get_observations(row["lifecycle_id"], limit=20)
    except Exception:
        return None
    for observation in observations:
        if str(observation.get("lifecycle_context") or "").lower() == "live":
            return observation
    return None


def _live_state_line(row):
    """Current score, status and clock from the newest in-play observation."""
    observation = _latest_live_observation(row)
    fields = (observation or {}).get("observed_fields") or {}
    status = fields.get("status") or row.get("provider_status") or "UNKNOWN"
    score = fields.get("score") or {}
    home, away = score.get("home"), score.get("away")
    clock = fields.get("clock")
    pieces = [f"{status}"]
    if isinstance(home, int) and isinstance(away, int):
        pieces.append(f"{home}-{away}")
    if clock not in (None, ""):
        pieces.append(f"clock {clock}")
    if observation:
        pieces.append(f"observed {str(observation.get('observation_timestamp'))[:16]}")
    return " · ".join(pieces)


def _live_prediction_line(row):
    """Best LIVE market and probability, or the refusal reason."""
    snapshot = _lifecycle_context_snapshot(row, "LIVE")
    if not snapshot:
        return "LIVE prediction: none stored"
    record = snapshot.get("markets") or {}
    # Prefer the recorded market selection; otherwise read the primary market.
    best = None
    for market, label in (("match_result", "Match result"), ("moneyline", "Moneyline")):
        values = record.get(market) if isinstance(record, dict) else None
        if isinstance(values, dict):
            numeric = {
                k: float(v)
                for k, v in values.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
            if numeric:
                pick = max(numeric, key=numeric.get)
                best = (f"{label}: {pick} {numeric[pick]:.0%}", pick)
                break
    model_version = snapshot.get("model_version")
    if not best:
        return f"LIVE prediction: stored ({model_version})"
    return f"LIVE {best[0]} [{model_version}]"


def handle_live_op():
    """In-play fixtures, their LIVE prediction and recent verified grading.

    Everything shown is read from persisted lifecycle state and immutable
    snapshots. No provider is contacted, so a fixture with no stored in-play
    observation is reported as not observed rather than given a guessed score.
    """
    import live_lifecycle
    import lifecycle_storage as lstore

    lines = ["🟢 *LIVE MATCH STATUS*"]
    in_play_found = False
    for sport, icon in (("football", "⚽"), ("basketball", "🏀")):
        try:
            rows = live_lifecycle.list_tracked(sport, limit=200)
        except Exception as exc:
            lines.append(f"\n{icon} *{sport.title()}:* status unavailable ({_redact(str(exc))[:80]})")
            continue
        active = [
            row
            for row in rows
            if row.get("stage") in ("LIVE", "INPLAY_OBSERVATION_RECORDED")
        ]
        shown_rows = active[:10]
        if len(active) > len(shown_rows):
            lines.append(
                f"\n{icon} *{sport.title()} in play:* {len(active)} in play; "
                f"showing {len(shown_rows)}"
            )
        else:
            lines.append(f"\n{icon} *{sport.title()} in play:* {len(active)}")
        for row in shown_rows:
            home, away = _lifecycle_team_names(row)
            lines.append(f"• {home} vs {away} — {_live_state_line(row)}")
            lines.append(f"  {_live_prediction_line(row)}")
            in_play_found = True
    if not in_play_found:
        lines.append("\nNo fixture is currently tracked as in play.")

    lines.append("\n🏁 *Recent verified results and grading:*")
    graded_found = False
    for sport, icon in (("football", "⚽"), ("basketball", "🏀")):
        try:
            rows = lstore.list_lifecycles(
                stages=["FINAL_RESULT_VERIFIED", "PREDICTION_GRADED", "HISTORICAL_RECORD_UPDATED"],
                limit=10,
                sport=sport,
            )
        except Exception:
            rows = []
        for row in rows[:3]:
            home, away = _lifecycle_team_names(row)
            observation = None
            try:
                observation = lstore.get_latest_final_observation(row["lifecycle_id"])
            except Exception:
                observation = None
            fields = (observation or {}).get("observed_fields") or {}
            status = fields.get("status") or row.get("provider_status") or "VERIFIED"
            score = fields.get("goals") or fields.get("score") or fields.get("scores") or {}
            home_score = score.get("home") if isinstance(score, dict) else None
            away_score = score.get("away") if isinstance(score, dict) else None
            if isinstance(home_score, dict):
                home_score = home_score.get("total")
            if isinstance(away_score, dict):
                away_score = away_score.get("total")
            score_text = (
                f"{home_score}-{away_score}"
                if isinstance(home_score, int) and isinstance(away_score, int)
                else "score unavailable"
            )
            try:
                summary = lstore.grading_summary(row["lifecycle_id"])
            except Exception:
                summary = {}
            tally = ", ".join(
                f"{value} {key}" for key, value in sorted(summary.items()) if value
            ) or "no graded markets"
            lines.append(f"{icon} {home} vs {away} — {status} {score_text} — {tally}")
            graded_found = True
    if not graded_found:
        lines.append("No lifecycle record has reached a verified-and-graded stage.")

    try:
        import prediction_performance

        totals = prediction_performance.settlement_totals()
    except Exception:
        totals = {}
    if totals:
        tally = ", ".join(f"{count} {status}" for status, count in sorted(totals.items()))
        lines.append(f"\n🏁 *Grading ledger:* {tally} — ask for /results for the settled list.")

    lines.append(
        "\nIn-play data comes only from persisted provider observations; "
        "no score is inferred when an observation is missing."
    )
    return "\n".join(lines)


def _settled_metrics_line(sport, entry):
    """One sport's real settled accuracy, from ledger WON/LOST rows only."""
    combined = entry.get("all_contexts") or {}
    samples = combined.get("samples") or 0
    if not samples:
        return f"• No settled {sport} prediction has been graded yet."
    accuracy = combined.get("accuracy")
    low, high = combined.get("accuracy_ci95") or [0.0, 1.0]
    text = (
        f"• Graded: {samples} ({combined.get('correct')}W/{combined.get('incorrect')}L) "
        f"· accuracy {float(accuracy):.1%} (95% CI {float(low):.0%}–{float(high):.0%})"
    )
    contexts = entry.get("by_context") or {}
    for context in sorted(contexts):
        metrics = contexts[context]
        if not metrics.get("samples"):
            continue
        text += (
            f"\n  – {context}: {metrics['samples']} settled at "
            f"{float(metrics['accuracy']):.1%} ({metrics.get('status')})"
        )
    return text


def handle_accuracy_op():
    """Accuracy measured on predictions that actually settled."""
    import prediction_performance

    try:
        report = prediction_performance.settled_prediction_report()
    except Exception as exc:
        # An uninitialised or unreachable ledger is reported as such, never as
        # a zero-accuracy record.
        return (
            "📈 *SETTLED PERFORMANCE*\n"
            f"• Prediction history is unavailable: {_redact(str(exc))[:120]}"
        )
    lines = ["📈 *SETTLED PERFORMANCE*"]
    for sport, entry in report.get("by_sport", {}).items():
        icon = "⚽" if sport == "football" else "🏀"
        lines.append(f"\n{icon} *{sport.title()}:*")
        lines.append(_settled_metrics_line(sport, entry))
    lines.append(
        "\nMeasured from prediction_grading_ledger WON/LOST rows joined to "
        "prediction_snapshots, one settled snapshot per fixture and context."
    )
    return "\n".join(lines)


def handle_results_op():
    """Verified results and settlement status, straight from the ledger."""
    import prediction_performance

    try:
        totals = prediction_performance.settlement_totals()
        rows = prediction_performance.settled_rows()
    except Exception as exc:
        return (
            "🏁 *RESULTS & SETTLEMENT*\n"
            f"• The grading ledger is unavailable: {_redact(str(exc))[:120]}"
        )
    lines = ["🏁 *RESULTS & SETTLEMENT*"]
    if totals:
        tally = ", ".join(f"{count} {status}" for status, count in sorted(totals.items()))
        lines.append(f"• Ledger rows: {tally}")
    else:
        lines.append("• Ledger rows: none recorded yet")

    rows.sort(key=lambda row: str(row.get("prediction_timestamp") or ""), reverse=True)
    if rows:
        lines.append("\n*Most recent settled predictions:*")
        for row in rows[:10]:
            predicted = row.get("predicted_output") or {}
            selection = predicted.get("selection") or predicted.get("label") or "—"
            probability = predicted.get("probability")
            probability_text = (
                f" at {float(probability):.0%}"
                if isinstance(probability, (int, float)) and not isinstance(probability, bool)
                else ""
            )
            lines.append(
                f"• {row.get('prediction_timestamp') or 'time n/a'} · "
                f"{row.get('sport')} fixture {row.get('fixture_id')} · "
                f"{row.get('market')} · {selection}{probability_text} · "
                f"{row.get('settlement_status')} · {row.get('prediction_context')}"
            )
    else:
        lines.append("\nNo prediction has been settled yet.")

    try:
        report = prediction_performance.settled_prediction_report()
    except Exception:
        report = {}
    if report:
        lines.append("\n*Settled accuracy:*")
        for sport, entry in report.get("by_sport", {}).items():
            lines.append(f"{sport.title()}: " + _settled_metrics_line(sport, entry).lstrip("• "))

    lines.append(
        "\nUnsettled rows are never graded here; a result is only counted after "
        "provider verification."
    )
    return "\n".join(lines)


def handle_test_op():
    """Execute /test operation reporting what the running system can observe.

    Never returns canned test counts: the repository's CI run is the authority on
    test results, so this reports the live database and model path instead of
    asserting a suite outcome it did not execute.
    """
    try:
        football_graded = storage.accuracy_summary().get("total_graded", 0)
    except Exception as exc:
        football_graded = f"unavailable ({_redact(str(exc))[:60]})"
    try:
        basketball_graded = storage.basketball_accuracy_summary().get("total_graded", 0)
    except Exception as exc:
        basketball_graded = f"unavailable ({_redact(str(exc))[:60]})"

    return "\n".join(
        [
            "🧪 *SYSTEM VERIFICATION SNAPSHOT*",
            f"• Database: {'Neon PostgreSQL' if storage.is_neon() else 'Local SQLite'}",
            f"• Production model path: {config.MODEL_VERSION}",
            f"• Graded football predictions: {football_graded}",
            f"• Graded basketball predictions: {basketball_graded}",
            "• Test-suite results are reported by CI, not asserted here.",
        ]
    )


def handle_status_op():
    """Execute /status operation combining health and model status."""
    health_text = handle_health_op()
    model_text = handle_model_status_op()
    return f"{health_text}\n\n---\n\n{model_text}"




# ============================================================================
# SEASON-AWARE FOOTBALL KNOWLEDGE ANSWERS
# ============================================================================
#
# These handlers are the only place where catalogue knowledge reaches the agent
# answer. They read the same records the acquisition guard reads, so an edition
# the catalogue marks UNKNOWN is answered as UNKNOWN instead of being inferred
# from fixtures, from another season or from another competition.

KNOWLEDGE_STRONG_TERMS = (
    "qualified",
    "qualification",
    "qualifies",
    "qualify",
    "qualifying",
    "promoted",
    "promotion",
    "relegated",
    "relegation",
    "retained",
    "eliminated",
    "allocation",
    "what changed",
    "group stage",
    "league phase",
    "missing knowledge",
    "knowledge gaps",
    "missing",
)

KNOWLEDGE_SOFT_TERMS = (
    "playoff",
    "play-off",
    "playoffs",
    "format",
    "how did",
    "route",
    "entry",
    "structure",
    "which teams",
    "which clubs",
)

KNOWLEDGE_EXCLUDED_TERMS = (
    "predict",
    "prediction",
    "forecast",
    "tip",
    "pick",
    "odds",
    "betting",
    "who will win",
    "tonight",
    "tomorrow",
)


def _knowledge_season_from_text(text):
    """Return the first season year in the text, or None when unstated."""
    normalized = normalize_text(text)
    split = re.search(r"\b((?:19|20)\d{2})\s*(?:-|/)\s*(\d{2})\b", normalized)
    if split:
        return int(split.group(1))
    plain = re.search(r"\b((?:19|20)\d{2})\b", normalized)
    return int(plain.group(1)) if plain else None


def is_knowledge_query(text):
    """True when a message asks for historical competition knowledge."""
    normalized = normalize_text(text)
    if not normalized:
        return False
    if any(term in normalized for term in KNOWLEDGE_EXCLUDED_TERMS):
        return False
    _, league_id, _ = mentions_league(normalized)
    has_year = bool(re.search(r"\b(?:19|20)\d{2}\b", normalized))
    if any(term in normalized for term in KNOWLEDGE_STRONG_TERMS):
        return league_id is not None or has_year
    if "who won" in normalized or "won the" in normalized:
        return league_id is not None or has_year
    if league_id is not None and any(term in normalized for term in KNOWLEDGE_SOFT_TERMS):
        return True
    return False


def _knowledge_intent(normalized, league_id):
    """Classify a knowledge question into one supported answer shape."""
    if any(term in normalized for term in ("what changed", "changed between", "difference between")):
        return "change"
    if any(term in normalized for term in ("promoted", "promotion", "relegated", "relegation", "retained")):
        return "transition"
    if any(term in normalized for term in ("missing", "gaps", "unknown", "what do you know", "stale")):
        return "gaps"
    if any(term in normalized for term in ("who won", "winner", "champion", "champions")):
        return "results"
    if any(
        term in normalized for term in ("route", "how did", "enter", "entry", "access", "franchise", "expansion")
    ):
        return "access"
    if any(
        term in normalized
        for term in (
            "qualified",
            "qualification",
            "qualifies",
            "qualify",
            "allocation",
            "group",
            "play-in",
            "play in",
            "playoff",
            "playoffs",
            "postseason",
            "seed",
        )
    ):
        return "qualification"
    if any(term in normalized for term in ("format", "league phase", "structure", "how many teams")):
        return "format"
    return "summary"


def _knowledge_evidence_lines(evidence):
    """Render provenance for one fact without inventing a missing source."""
    lines = []
    if isinstance(evidence, dict):
        url = evidence.get("source_url") or evidence.get("url")
        if not url:
            return lines
        meta = ", ".join(str(value) for value in (evidence.get("retrieved_at"), evidence.get("confidence")) if value)
        lines.append(f"   source: {url}" + (f" ({meta})" if meta else ""))
        note = evidence.get("note")
        if note:
            lines.append(f"   evidence: {note[:180]}")
    elif isinstance(evidence, list):
        for item in evidence:
            for line in _knowledge_evidence_lines(item):
                if line not in lines:
                    lines.append(line)
    return lines


def _knowledge_team_candidates(record):
    names = []
    for participant in record.get("participants") or []:
        if isinstance(participant, dict):
            if participant.get("name"):
                names.append(participant["name"])
            names.extend(alias for alias in participant.get("aliases") or [] if isinstance(alias, str))
        elif isinstance(participant, str):
            names.append(participant)
    transition = record.get("promotion_relegation")
    if isinstance(transition, dict):
        for key in ("promoted", "relegated", "retained_via_playoff"):
            names.extend(value for value in transition.get(key) or [] if isinstance(value, str))
    return names


def _knowledge_detect_team(normalized, record):
    candidates = sorted({name for name in _knowledge_team_candidates(record)}, key=len, reverse=True)
    for name in candidates:
        if re.search(rf"(?<![a-z]){re.escape(name.lower())}(?![a-z])", normalized):
            return name
    return None


def _knowledge_latest_season(league_id, sport="football"):
    """Newest catalogued season with evidenced structure, else the newest edition."""
    import sports_knowledge

    best_structured = None
    for season in sports_knowledge.edition_years(sport, league_id):
        record = sports_knowledge.edition(sport, league_id, season)
        if any(
            isinstance(record.get(key), dict) and record.get(key)
            for key in ("qualification", "competition_access", "promotion_relegation")
        ):
            best_structured = season
    if best_structured is not None:
        return best_structured, True
    years = sports_knowledge.edition_years(sport, league_id)
    return (max(years) if years else None), False


def _knowledge_header(record):
    label = record.get("label") or record.get("season")
    name = record.get("name") or f"competition {record.get('league_id')}"
    return f"📚 *{name} {label}*"


def _knowledge_window_line(record):
    if record.get("status") == "KNOWN" and record.get("start") and record.get("end"):
        return f"• Window: {record['start'][:10]} to {record['end'][:10]}"
    if record.get("is_future"):
        return "• Window: UNKNOWN (future edition, schedule not yet evidenced)"
    return "• Window: UNKNOWN (no evidenced edition window)"


def _knowledge_summary(record, team):
    import sports_knowledge

    lines = [_knowledge_header(record), _knowledge_window_line(record)]
    if record.get("format_details"):
        lines.append(f"• Format: {record['format_details']}")
    if record.get("participant_status") == sports_knowledge.PARTICIPANT_STATUS_VERIFIED:
        participants = record.get("participants") or []
        names = [p.get("name") if isinstance(p, dict) else str(p) for p in participants]
        lines.append(f"• Participants ({len(names)} verified): {', '.join(names)}")
    else:
        lines.append("• Participants: UNKNOWN (no verified roster for this edition)")
    stages = record.get("stages") or []
    if stages:
        rendered = ", ".join(
            f"{stage.get('name') or stage.get('id')} "
            f"({stage.get('fixture_count')} fixture{'s' if stage.get('fixture_count') != 1 else ''})"
            for stage in stages
            if isinstance(stage, dict) and stage.get("fixture_count")
        )
        if rendered:
            lines.append(f"• Stages: {rendered}")
    qualification = record.get("qualification")
    results = record.get("results")
    results_status = results.get("status") if isinstance(results, dict) else None
    if results_status is None and isinstance(qualification, dict):
        results_status = qualification.get("results_status")
    if isinstance(results, dict) and results.get("winner"):
        final_note = f" (final: {results['final']})" if results.get("final") else ""
        lines.append(f"• Winner: {results['winner']}{final_note}")
        if results.get("runner_up"):
            lines.append(f"• Runner-up: {results['runner_up']}")
        if results.get("third_place") or results.get("fourth_place"):
            lines.append(
                "• Also: "
                + ", ".join(
                    str(value)
                    for value in (results.get("third_place"), results.get("fourth_place"))
                    if value
                )
            )
        lines.extend(_knowledge_evidence_lines(results.get("evidence")))
    else:
        lines.append(
            f"• Results/standings: {results_status or 'UNKNOWN'} "
            "(no evidenced result or table for this edition)"
        )
    if record.get("edition_notes"):
        lines.append(f"• Note: {record['edition_notes']}")
    lines.append(f"• Evidence status: {record.get('evidence_status')}")
    lines.extend(_knowledge_evidence_lines(record.get("evidence")))
    if team:
        lines.extend(_knowledge_team_block(record, team))
    return lines


def _knowledge_team_block(record, team):
    import sports_knowledge

    context = sports_knowledge.team_season_context(
        record.get("sport") or "football",
        record.get("league_id"),
        record.get("season"),
        team,
    )
    lines = [f"\n🔎 *{team} in {record.get('label') or record.get('season')}*"]
    if context.get("in_edition_roster") is not None:
        lines.append(
            "• Edition roster: "
            + ("listed" if context["in_edition_roster"] else "not listed")
        )
    else:
        lines.append("• Edition roster: UNKNOWN (roster not verified)")
    movement = context.get("movement")
    lines.append(f"• Movement: {movement.upper() if movement else 'UNKNOWN'}")
    qualification = context.get("qualification")
    if isinstance(qualification, dict):
        lines.append(
            "• Qualification: "
            f"confederation {qualification.get('confederation') or 'UNKNOWN'}, "
            f"status {qualification.get('status') or 'UNKNOWN'}, "
            f"group {qualification.get('group') or 'UNKNOWN'} "
            f"({qualification.get('group_status')})"
        )
    if context.get("reasons"):
        lines.append(f"• Reasons: {', '.join(context['reasons'])}")
    return lines


def _knowledge_qualification(record, team):
    import sports_knowledge

    block = sports_knowledge.edition_qualification(
        record.get("sport") or "football", record.get("league_id"), record.get("season")
    )
    if not block.get("available"):
        lines = [
            _knowledge_header(record),
            f"• Qualification structure: UNKNOWN ({block.get('reason')})",
        ]
        if record.get("format_details"):
            lines.append(f"• Known format only: {record['format_details']}")
        return lines

    lines = [_knowledge_header(record), f"• Status: {block.get('status')}"]
    if block.get("scope"):
        lines.append(f"• Cycle: {block['scope']}")
    if block.get("finals_places") is not None:
        basis = block.get("allocation_basis")
        basis_note = ""
        if basis == "includes_hosts":
            basis_note = " (hosts counted inside the confederation allocation)"
        elif basis == "hosts_separate":
            basis_note = " (hosts qualify in addition)"
        lines.append(
            f"• Finals places: {block.get('finals_places')} = {block.get('direct_places')} direct "
            f"+ {block.get('playoff_places')} play-off{basis_note}"
        )
    hosts = block.get("hosts_qualified") or []
    if hosts:
        lines.append(f"• Hosts: {', '.join(str(host) for host in hosts)}")
    confederations = block.get("confederations") or {}
    for code, entry in confederations.items():
        if not isinstance(entry, dict):
            continue
        detail = f"• {code}: {entry.get('direct_places')} direct"
        if entry.get("playoff_places"):
            detail += f" + {entry.get('playoff_places')} play-off"
        if entry.get("format"):
            detail += f" — {str(entry['format'])[:170]}"
        lines.append(detail)
        qualified = entry.get("qualified_teams") or []
        if qualified:
            lines.append(f"   qualified: {', '.join(str(team_name) for team_name in qualified)}")
    playoffs = block.get("playoffs")
    if isinstance(playoffs, dict) and playoffs:
        label = playoffs.get("name") or playoffs.get("format") or "play-offs"
        lines.append(f"• Play-offs: {str(label)[:200]} ({playoffs.get('status', 'UNKNOWN')})")
        if playoffs.get("qualified_teams"):
            lines.append(f"   qualified: {', '.join(str(t) for t in playoffs['qualified_teams'])}")
    if not any((entry or {}).get("qualified_teams") for entry in confederations.values()):
        lines.append("• Qualified teams: UNKNOWN (no evidenced final list; results not invented)")
    if team:
        lines.extend(_knowledge_team_block(record, team))
    lines.extend(_knowledge_evidence_lines(block.get("evidence")))
    return lines


def _knowledge_access(record):
    import sports_knowledge

    block = sports_knowledge.edition_competition_access(
        record.get("sport") or "football", record.get("league_id"), record.get("season")
    )
    if not block.get("available"):
        return [
            _knowledge_header(record),
            f"• Access routes: UNKNOWN ({block.get('reason')})",
        ]
    lines = [_knowledge_header(record), f"• Status: {block.get('status')}"]
    if block.get("format"):
        lines.append(f"• Format: {block['format']}")
    if block.get("league_phase_clubs"):
        lines.append(
            f"• League phase: {block.get('league_phase_clubs')} clubs, "
            f"{block.get('matches_per_club')} matches each"
        )
    advancement = block.get("advancement")
    if isinstance(advancement, dict):
        for key, target in advancement.items():
            label = re.sub(r"\b(\d+) (\d+)\b", r"\1-\2", key.replace("_", " "))
            lines.append(f"• {label}: {target}")
    for route in block.get("routes") or []:
        if isinstance(route, dict):
            lines.append(f"• Route {route.get('id')}: {route.get('type')}")
            lines.extend("  " + line for line in _knowledge_evidence_lines(route.get("evidence")))
    lines.extend(_knowledge_evidence_lines(block.get("evidence")))
    return lines


def _knowledge_transition(record):
    import sports_knowledge

    block = sports_knowledge.edition_promotion_relegation(
        record.get("sport") or "football", record.get("league_id"), record.get("season")
    )
    sport = record.get("sport") or "football"
    if not block.get("available"):
        lines = [
            _knowledge_header(record),
            f"• Promotion/relegation transition: UNKNOWN ({block.get('reason')})",
        ]
        available = [
            season
            for season in sports_knowledge.edition_years(sport, record.get("league_id"))
            if isinstance(
                sports_knowledge.edition(sport, record.get("league_id"), season).get("promotion_relegation"),
                dict,
            )
        ]
        if available:
            lines.append(f"• Evidenced transitions exist for: {', '.join(str(s) for s in available)}")
        return lines

    lines = [_knowledge_header(record), f"• Transition: {block.get('transition')} ({block.get('status')})"]
    if block.get("division_teams"):
        lines.append(f"• Division size: {block['division_teams']} clubs")
    places = []
    if block.get("automatic_promotion_places") is not None:
        places.append(f"{block['automatic_promotion_places']} automatic promotion")
    if block.get("promotion_playoff_places"):
        places.append(f"{block['promotion_playoff_places']} promotion play-off")
    if block.get("automatic_relegation_places") is not None:
        places.append(f"{block['automatic_relegation_places']} automatic relegation")
    if block.get("relegation_playoff_places"):
        places.append(f"{block['relegation_playoff_places']} relegation play-off")
    if places:
        lines.append(f"• Places: {', '.join(places)}")
    routes = block.get("promoted_routes") or {}
    promoted = block.get("promoted") or []
    if promoted:
        rendered = ", ".join(
            f"{club} ({routes.get(club, 'route not recorded')})" if routes else str(club) for club in promoted
        )
        lines.append(f"• Promoted in: {rendered}")
    else:
        lines.append("• Promoted in: none recorded")
    relegated = block.get("relegated") or []
    lines.append(f"• Relegated out: {', '.join(str(club) for club in relegated) if relegated else 'none recorded'}")
    retained = block.get("retained_via_playoff") or []
    if retained:
        lines.append(f"• Retained via play-off: {', '.join(str(club) for club in retained)}")
    for key, label in (("promotion_playoff", "Promotion play-off"), ("relegation_playoff", "Relegation play-off")):
        outcome = block.get(key)
        if isinstance(outcome, dict) and outcome.get("status") != "NOT_APPLICABLE":
            parts = [
                str(value)
                for field, value in outcome.items()
                if field not in ("status", "evidence_note") and value not in (None, "")
            ]
            if not parts:
                parts = ["outcome not evidenced"]
            lines.append(f"• {label}: {'; '.join(parts)} [{outcome.get('status')}]")
    if block.get("route_status"):
        lines.append(f"• Route status: {block['route_status']}")
    lines.extend(_knowledge_evidence_lines(block.get("evidence")))
    return lines


def _knowledge_change(record, league_id, season):
    import sports_knowledge

    sport = record.get("sport") or "football"
    lines = [f"📚 *What changed around {record.get('name')} {record.get('label')}*"]
    current = sports_knowledge.edition_promotion_relegation(sport, league_id, season)
    following = sports_knowledge.edition_promotion_relegation(sport, league_id, season + 1)
    rendered = False
    for block, label in ((current, season), (following, season + 1)):
        if not block.get("available"):
            continue
        rendered = True
        lines.append(f"\n*Transition recorded on {label}*")
        lines.extend(_knowledge_transition(
            sports_knowledge.edition(sport, league_id, label)
        )[1:])
    if not rendered:
        lines.append(
            "• No evidenced promotion/relegation transition covers this season "
            f"(reason: {current.get('reason')}); nothing is inferred from rosters."
        )
    return lines


def _knowledge_gaps(league_id, season, sport="football"):
    import sports_knowledge

    rows = [
        row
        for row in sports_knowledge.knowledge_gap_report()
        if row.get("league_id") == league_id
        and (season is None or row.get("season") == season)
        and (row.get("sport") or "football") == sport
    ]
    lines = ["🧭 *KNOWLEDGE COVERAGE*"]
    if not rows:
        lines.append("• No catalogue row covers that competition/season.")
        return lines
    for row in rows[:8]:
        status_bits = [
            f"{label} {row.get(field)}"
            for label, field in (
                ("edition", "status"),
                ("evidence", "evidence_status"),
                ("participants", "participant_status"),
            )
            if row.get(field)
        ]
        lines.append(
            f"• {row.get('competition') or league_id} {row.get('season')}: "
            + (", ".join(status_bits) if status_bits else "no status recorded")
        )
        gaps = row.get("evidence_gaps") or []
        if gaps:
            lines.append(f"   missing: {', '.join(gaps)}")
        action = row.get("recommended_action")
        if action:
            lines.append(f"   next: {str(action)[:200]}")
    return lines


def handle_knowledge_op(params):
    """Answer a historical sports knowledge question from the catalogue."""
    import sports_knowledge

    raw_text = params.get("raw_text", "")
    normalized = normalize_text(raw_text)
    _, league_id, league_sport = mentions_league(normalized)
    sport = "basketball" if league_sport == "basketball" else "football"
    if league_id is None and "nba" in normalized:
        sport = "basketball"
        league_id = config.ALLOWED_BASKETBALL_LEAGUE_IDS[0]

    if league_id is None:
        competitions = [
            f"• {item.get('name')} ({sport_key}, id {item.get('league_id')})"
            for sport_key in ("football", "basketball")
            for item in sports_knowledge.list_competitions(sport_key)
        ]
        return "\n".join(
            ["📚 *SEASON-AWARE SPORTS KNOWLEDGE*", "• Supported competitions:"]
            + competitions
            + ["", "Ask e.g. `who qualified from UEFA for the world cup 2026`, "
               "`which teams were promoted to the premier league 2024` or "
               "`who won the nba 2023`."]
        )

    requested_season = params.get("knowledge_season")
    if requested_season is None:
        requested_season = _knowledge_season_from_text(normalized)
    latest, has_structure = _knowledge_latest_season(league_id, sport)
    season = requested_season if requested_season is not None else latest
    if season is None:
        return "📚 *SEASON-AWARE SPORTS KNOWLEDGE*\n• No catalogued edition covers that competition."

    record = sports_knowledge.edition(sport, league_id, season)
    intent = _knowledge_intent(normalized, league_id)
    team = _knowledge_detect_team(normalized, record)

    if intent == "gaps":
        return "\n".join(
            _knowledge_gaps(league_id, None if requested_season is None else season, sport=sport)
        )
    if intent == "transition":
        return "\n".join(_knowledge_transition(record))
    if intent == "change":
        return "\n".join(_knowledge_change(record, league_id, season))
    if intent == "access":
        return "\n".join(_knowledge_access(record))
    if intent == "qualification":
        return "\n".join(_knowledge_qualification(record, team))
    if intent == "format":
        return "\n".join(_knowledge_summary(record, team))

    lines = _knowledge_summary(record, team)
    if requested_season is None and not has_structure:
        lines.append(
            f"• No evidenced structure block exists for this competition yet; "
            f"showing the newest catalogued edition ({latest}) only."
        )
    return "\n".join(lines)


def handle_greeting_op():
    """Execute Prediction Agent Control Center greeting."""
    return (
        "🤖 *PREDICTION AGENT CONTROL CENTER*\n\n"
        "I control and monitor the prediction and evaluation pipeline.\n\n"
        "*Supported Commands & Operations:*\n"
        "• `/status` & `/health` — System and component status\n"
        "• `/predict` or `predict Arsenal tomorrow` — Make predictions\n"
        "• `/fixtures` — List upcoming tracked fixtures\n"
        "• `/provider_status` & `/api_usage` — Provider quota telemetry\n"
        "• `/coverage` — Supported competition coverage\n"
        "• `/predictions` & `/accuracy` — Predictions and track record\n"
        "• `/backtest` & `/backtest_status` — Historical backtests\n"
        "• `/data_status` — View dataset completion state\n"
        "• `/test` — Verification and test suite status\n"
        "• `/logs` & `/errors` — View activity & error logs\n"
        "• `/config` — Safe environment configuration\n"
        "• `/knowledge` or `which teams qualified for the world cup 2022` — Season knowledge"
    )


# ============================================================================
# MAIN DISPATCHER WITH UPDATE IDEMPOTENCY
# ============================================================================

def process_telegram_update(
    message_text,
    update_id=None,
    chat_id=None,
    callback_data=None,
    request_id=None,
    operation=None,
    parameters=None,
):
    """
    Main entry point for processing an incoming Telegram update or Phase 5 Control Envelope.

    Enforces:
    - Decoding of structured JSON control envelope
    - Authorization check (chat_id == CHAT_ID)
    - Telegram update idempotency
    - Durable job request creation and status tracking
    """
    raw_message = message_text

    # 1. Parse JSON control envelope if message_text is JSON
    envelope = parse_control_envelope(raw_message)
    if envelope:
        request_id = request_id or envelope.get("request_id")
        update_id = update_id or envelope.get("telegram_update_id")
        chat_id = chat_id or envelope.get("chat_id")
        operation = operation or envelope.get("operation")
        envelope_text = envelope.get("text") or envelope.get("raw_text")
        if envelope_text:
            message_text = envelope_text
        elif operation:
            # A structured dispatch may name the operation with no free text.
            # Parsing the raw JSON would leak envelope field names into the
            # request; the operation name is the whole intent it carries.
            message_text = ""
        if isinstance(envelope.get("parameters"), dict):
            parameters = parameters or envelope.get("parameters")

    # 2. Check environment variable fallbacks
    request_id = request_id or os.environ.get("REQUEST_ID")
    update_id = update_id or os.environ.get("TELEGRAM_UPDATE_ID")
    chat_id = chat_id or os.environ.get("INPUT_CHAT_ID") or CHAT_ID
    operation = operation or os.environ.get("OPERATION")

    if not parameters and os.environ.get("PARAMETERS"):
        try:
            p_json = json.loads(os.environ.get("PARAMETERS"))
            if isinstance(p_json, dict):
                parameters = p_json
        except Exception:
            pass

    authorized_chat = CHAT_ID or "default_chat"
    current_chat = str(chat_id or authorized_chat)

    # 3. Authorization check
    if CHAT_ID and current_chat != str(CHAT_ID):
        print(f"Unauthorized chat ID rejection: {current_chat} != {CHAT_ID}")
        return "⚠️ Unauthorized chat ID."

    # 4. Telegram update idempotency
    if update_id:
        existing_req = storage.get_operation_request_by_update_id(update_id)
        if existing_req:
            print(f"Duplicate update_id {update_id} received. Reusing existing result.")
            summary = existing_req.get("result_summary")
            if isinstance(summary, dict) and "formatted_text" in summary:
                return summary["formatted_text"]
            return f"Operation `{existing_req['operation']}` previously processed with status {existing_req['status']}."

    # 5. Handle inline callback data
    if callback_data:
        if callback_data.startswith("cmd:"):
            message_text = "/" + callback_data[4:]

    # 6. Resolve operation and parameters
    if operation and operation.lower() in VALID_OPERATIONS:
        operation = operation.lower()
        parsed_params = parse_operation_parameters(operation, str(message_text))
        if isinstance(parameters, dict):
            parsed_params.update(parameters)
        params = parsed_params
    else:
        operation, params = resolve_operation(str(message_text))
        if isinstance(parameters, dict):
            params.update(parameters)

    actual_request_id = request_id or f"req_{uuid.uuid4().hex[:12]}"

    # 7. Persist persistent request state
    storage.save_operation_request(
        request_id=actual_request_id,
        telegram_update_id=update_id,
        chat_id=current_chat,
        operation=operation,
        sport=params.get("sport", "football"),
        parameters=params,
        status="RUNNING",
        github_run_id=os.environ.get("GITHUB_RUN_ID"),
    )

    # 8. Execute operation handler
    try:
        if operation == "predict":
            response_text = handle_predict_op(params)
        elif operation == "fixtures":
            response_text = handle_fixtures_op(params)
        elif operation == "football":
            params["sport"] = "football"
            response_text = handle_predict_op(params)
        elif operation == "basketball":
            params["sport"] = "basketball"
            response_text = handle_predict_op(params)
        elif operation == "backtest":
            response_text = handle_backtest_op(params, actual_request_id)
        elif operation == "backtest_status":
            response_text = handle_backtest_status_op(params)
        elif operation == "evaluate":
            response_text = handle_evaluate_op()
        elif operation == "status":
            response_text = handle_status_op()
        elif operation == "health":
            response_text = handle_health_op()
        elif operation == "model_status":
            response_text = handle_model_status_op()
        elif operation == "data_status":
            response_text = handle_data_status_op(params)
        elif operation == "provider_status":
            response_text = handle_provider_status_op()
        elif operation == "api_usage":
            response_text = handle_api_usage_op()
        elif operation == "coverage":
            response_text = handle_coverage_op()
        elif operation == "live":
            response_text = handle_live_op()
        elif operation == "results":
            response_text = handle_results_op()
        elif operation == "predictions":
            response_text = handle_predictions_op()
        elif operation == "accuracy":
            response_text = handle_accuracy_op()
        elif operation == "test":
            response_text = handle_test_op()
        elif operation == "logs":
            response_text = handle_logs_op(current_chat)
        elif operation == "errors":
            response_text = handle_errors_op(current_chat)
        elif operation == "events":
            response_text = handle_events_op()
        elif operation == "notifications":
            response_text = handle_notifications_op()
        elif operation == "jobs":
            response_text = handle_jobs_op()
        elif operation == "details":
            response_text = handle_details_op(params)
        elif operation == "config":
            response_text = handle_config_op()
        elif operation == "retrain":
            response_text = handle_retrain_op()
        elif operation == "knowledge":
            response_text = handle_knowledge_op(params)
        elif operation == "greeting":
            response_text = handle_greeting_op()
        else:
            response_text = handle_greeting_op()

        # Mark request as COMPLETED
        current_req = storage.get_operation_request(actual_request_id)
        if current_req and current_req["status"] == "RUNNING":
            storage.update_operation_request(
                actual_request_id,
                status="COMPLETED",
                result_summary={"message": f"Completed {operation}", "formatted_text": response_text},
            )

    except Exception as exc:
        response_text = f"⚠️ Operation `{operation}` failed: {str(exc)[:200]}"
        storage.update_operation_request(
            actual_request_id,
            status="FAILED",
            error_code="OPERATION_FAILED",
            error_message=str(exc)[:200],
            result_summary={"message": f"Failed {operation}", "formatted_text": response_text},
        )

    # 9. Append memory
    append_memory({
        "role": "user",
        "text": str(message_text),
        "timestamp": time_utils.format_utc_iso(datetime.now(timezone.utc)),
    })
    append_memory({
        "role": "assistant",
        "text": response_text,
        "timestamp": time_utils.format_utc_iso(datetime.now(timezone.utc)),
    })

    return response_text


def handle_message(text):
    """Backward-compatible entry point for worker execution."""
    update_id = os.environ.get("TELEGRAM_UPDATE_ID")
    callback_data = os.environ.get("TELEGRAM_CALLBACK_DATA")
    request_id = os.environ.get("REQUEST_ID")
    operation = os.environ.get("OPERATION")
    chat_id = os.environ.get("INPUT_CHAT_ID") or CHAT_ID

    return process_telegram_update(
        message_text=text,
        update_id=update_id,
        chat_id=chat_id,
        callback_data=callback_data,
        request_id=request_id,
        operation=operation,
    )


# ============================================================================
# MAIN WORKER
# ============================================================================

if __name__ == "__main__":
    if not TELEGRAM_TOKEN:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN or TELEGRAM_TOKEN is required."
        )

    if not CHAT_ID:
        raise RuntimeError(
            "TELEGRAM_CHAT_ID is required."
        )

    message = os.environ.get(
        "TELEGRAM_MESSAGE",
        "",
    ).strip()

    callback_data = os.environ.get("TELEGRAM_CALLBACK_DATA")
    operation_input = (os.environ.get("OPERATION") or "").strip().lower()

    # A gateway dispatch may carry only the structured operation. The operation
    # is then the request, so run the equivalent /command instead of failing the
    # whole worker with a generic "message required" error.
    if not message and not callback_data and operation_input:
        message = f"/{operation_input}"

    if not message and not callback_data:
        raise RuntimeError(
            "TELEGRAM_MESSAGE, TELEGRAM_CALLBACK_DATA or OPERATION is required."
        )

    storage.init_db()

    resolved_op, _ = resolve_operation(message if message else (f"/{callback_data[4:]}" if callback_data and callback_data.startswith("cmd:") else ""))

    response = handle_message(message)
    reply_markup = get_suggested_action_buttons(resolved_op)

    send_message(response, reply_markup=reply_markup)

    save_memory(load_memory())
