"""
Configuration for the football and basketball prediction agent.
"""

import os

# --- API Keys -------------------------------------------------------------
# Credentials must be supplied through the runtime environment.
# GitHub Actions is responsible for validating required credentials.
API_FOOTBALL_KEY = os.environ.get("API_FOOTBALL_KEY")
# API-Sports issues one key per sport. The historical acquisition workflow exposes
# the basketball key as API_BASKETBALL_KEY, so the basketball adapter must read it
# rather than requiring the football key to be present. The football key remains a
# supported fallback for deployments that use a single shared API-Sports key.
API_BASKETBALL_KEY = os.environ.get("API_BASKETBALL_KEY") or os.environ.get("API_FOOTBALL_KEY")
ODDS_API_KEY = os.environ.get("ODDS_API_KEY")

# --- API endpoints ----------------------------------------------------------
API_FOOTBALL_BASE_URL = "https://v3.football.api-sports.io"
API_BASKETBALL_BASE_URL = "https://v1.basketball.api-sports.io"
ODDS_API_BASE_URL = "https://api.the-odds-api.com/v4"

# --- API Quotas & Limits -----------------------------------------------------
API_FOOTBALL_DAILY_CREDIT_LIMIT = 100

def _parse_historical_daily_budget(env_var_name, default=50, max_cap=50):
    val_str = os.environ.get(env_var_name)
    if val_str is None:
        return default
    val_str = str(val_str).strip()
    if val_str.lower() in ("false", "0"):
        return 0
    if val_str.lower() in ("true", "none", "null"):
        return default
    if "." in val_str:
        return default
    try:
        val = int(val_str)
        if val < 0:
            return 0
        return min(max_cap, val)
    except (ValueError, TypeError):
        return default

API_FOOTBALL_HISTORICAL_DAILY_BUDGET = _parse_historical_daily_budget("API_FOOTBALL_HISTORICAL_DAILY_BUDGET", default=50, max_cap=50)

API_BASKETBALL_DAILY_CREDIT_LIMIT = int(
    os.environ.get("API_BASKETBALL_DAILY_CREDIT_LIMIT", 100)
)
API_BASKETBALL_HISTORICAL_DAILY_BUDGET = _parse_historical_daily_budget("API_BASKETBALL_HISTORICAL_DAILY_BUDGET", default=50, max_cap=50)
ODDS_API_MONTHLY_REQUEST_LIMIT = 500

# --- Cache TTL Settings -----------------------------------------------------
CACHE_TTL_HOURS = 20
ODDS_CACHE_TTL_MINUTES = 15
FIXTURE_RESULT_CACHE_TTL_MINUTES = 6
CACHE_DIR = ".api_cache"
# --- Model settings (football) ----------------------------------------------
RECENT_FORM_MATCHES = 8
HEAD_TO_HEAD_MATCHES = 6

# How much each signal counts toward a team's attack/defense estimate.
# Must sum to 1.0.
SEASON_WEIGHT = 0.40
RECENT_FORM_WEIGHT = 0.45
HEAD_TO_HEAD_WEIGHT = 0.15

# How much Elo's independent view gets blended into the final
# match-result probabilities.
ELO_BLEND_WEIGHT = 0.15

# Dixon-Coles low-score correction factor.
DIXON_COLES_RHO = -0.13

MAX_GOALS_GRID = 10

# Home advantage multipliers. Home/away ratio is about 1.27 and the two
# average to 1.0, so total goals are not inflated.
HOME_ADVANTAGE_MULTIPLIER = 1.12
AWAY_DISADVANTAGE_MULTIPLIER = 0.88

# Fallback per-league averages, used only when live standings data isn't
# available.
LEAGUE_AVG_GOALS = {
    39: 1.40, 140: 1.30, 135: 1.35, 78: 1.55, 61: 1.35,
    2: 1.40, 3: 1.35, 5: 1.30, 1: 1.30, 4: 1.30,
    88: 1.50, 94: 1.35,
}
LEAGUE_AVG_GOALS_FALLBACK = 1.35

# --- Phase 3 Version Identifiers --------------------------------------------
MODEL_VERSION = "v3.0.0"
FEATURE_VERSION = "v3.0.0"
CALIBRATION_VERSION = "v3.0.0"

# --- Phase 3 Quality Gate & Market Thresholds ------------------------------
MIN_FEATURE_COVERAGE = 0.50
MIN_HISTORICAL_SAMPLE = 5
MIN_EDGE_THRESHOLD = 0.02
MIN_EV_THRESHOLD = 0.00
MAX_ODDS_AGE_HOURS = 24.0

# --- Phase 2 controlled calibration learning --------------------------------
# Version of the learning decision procedure itself. It is part of every
# candidate version identity, so evidence produced by an older procedure can
# never be confused with a current one.
CALIBRATION_LEARNING_VERSION = "phase2.calibration_learning.v2"
# A calibrator is only fitted above the historical fit floor; promotion
# additionally requires the gates below. Defaults are deliberately conservative:
# - 60 training fixtures is the smallest set where three-class Platt scaling can
#   be identified without fitting noise.
# - 100 held-out fixtures keeps a paired bootstrap interval from being dominated
#   by one or two matches.
# - 0.005 Brier improvement over three outcomes (~0.0017 per outcome) is roughly
#   a 1-2% relative gain on a typical 0.20-0.30 Brier baseline: large enough to
#   be practically meaningful rather than numerical noise.
CALIBRATION_MIN_TRAIN_SAMPLES = 60
CALIBRATION_MIN_EVAL_SAMPLES = 100
CALIBRATION_MIN_BRIER_IMPROVEMENT = 0.005
# The paired bootstrap interval must exclude zero at this confidence level; the
# interval is also recorded so the decision can be re-audited.
CALIBRATION_CONFIDENCE_LEVEL = 0.95
CALIBRATION_BOOTSTRAP_RESAMPLES = 2000
CALIBRATION_BOOTSTRAP_SEED = 20260101
# Deterioration tolerances. A candidate may not buy Brier improvement by
# becoming worse at log loss or calibration.
CALIBRATION_MAX_LOG_LOSS_DETERIORATION = 0.005
CALIBRATION_MAX_ECE_DETERIORATION = 0.010
# Every required chronological evaluation window must stay within this Brier
# regression tolerance, so a gain concentrated in one period cannot promote.
CALIBRATION_MAX_WINDOW_BRIER_REGRESSION = 0.010
CALIBRATION_EVAL_WINDOWS = 2
CALIBRATION_MIN_WINDOW_SAMPLES = 25
# Drift monitoring: recent versus preceding equally sized evaluation windows.
CALIBRATION_DRIFT_WINDOW_SAMPLES = 50
CALIBRATION_DRIFT_BRIER_THRESHOLD = 0.010
CALIBRATION_DRIFT_LOG_LOSS_THRESHOLD = 0.010
CALIBRATION_DRIFT_ECE_THRESHOLD = 0.010
CALIBRATION_DRIFT_CONFIDENCE_SHIFT_THRESHOLD = 0.050
CALIBRATION_DRIFT_OUTCOME_SHIFT_THRESHOLD = 0.100
# A rollback needs an independent incumbent comparison: the recent window must
# be worse than the preceding window by more than this Brier regression AND the
# paired interval must exclude zero.
CALIBRATION_ROLLBACK_BRIER_REGRESSION = 0.010
# Largest eligible sample cohort handed to the learner. Retrieval takes the most
# recent eligible graded snapshots first and orders them chronologically
# afterwards, so the bound can never silently starve evaluation or drift of the
# newest results. Raise it only with the cost of fitting/bootstrap in mind.
CALIBRATION_MAX_SAMPLE_COHORT = 5000

# --- Confidence flag thresholds ----------------------------------------------
CONFIDENCE_HIGH_GAP = 0.20
CONFIDENCE_MODERATE_GAP = 0.08

# --- Evaluation Thresholds ----------------------------------------------------
MIN_EVALUATION_SAMPLE_THRESHOLD = 30

# --- Timezone ---------------------------------------------------------------
# Calendar dates a Telegram user speaks ("today", "tomorrow", "2026-11-28") are
# *local* calendar dates in this IANA timezone. Kickoff instants themselves are
# absolute and stay in UTC everywhere else: storage, snapshots and every
# database comparison. A selected local date is converted to a half-open UTC
# interval before it reaches SQL (see time_utils.local_date_bounds_utc).
PREDICTION_TIMEZONE = os.environ.get("PREDICTION_TIMEZONE", "Africa/Lagos")

# --- Pre-match snapshot freshness -------------------------------------------
# How old a stored PRE_MATCH snapshot may be and still be presented as a current
# pre-match prediction. Until now no rule existed, so a snapshot survived
# indefinitely and was offered as current for a fixture that had already kicked
# off (Heerenveen vs SC Cambuur, snapshot 74). Two independent rules apply:
#
# 1. Kickoff and status are absolute. A snapshot for a fixture that has started,
#    finished, or been postponed is never presented as a current prediction; it
#    is routed to LIVE monitoring or result verification and reported as the
#    original, timestamped record.
# 2. Age is a horizon. The discovery horizon is 14 days, so a snapshot older than
#    the near half of it (7 days) is reported as STALE_SNAPSHOT and labelled with
#    its age instead of being silently offered as fresh. The threshold is
#    deliberately wider than one matchweek: it flags predictions built before the
#    current week's information, not every prediction older than a few hours.
PREMATCH_SNAPSHOT_MAX_AGE_HOURS = float(
    os.environ.get("PREMATCH_SNAPSHOT_MAX_AGE_HOURS", "24")
)

# A stored snapshot is immutable history, but a fixture still ahead of kickoff
# may legitimately receive a newer prediction when enough time has passed for
# the inputs to change. The refresh generation is a deterministic bucket of this
# interval: every request in the same bucket reuses the same snapshot, and the
# next bucket creates exactly one new immutable snapshot. Discovery and
# pre-match run every 20 minutes, so a 6-hour generation keeps acquisition cost
# bounded (at most four refreshed cycles for a fixture a day out) while never
# presenting evidence older than the 24-hour display horizon as current.
PREMATCH_REFRESH_INTERVAL_HOURS = float(
    os.environ.get("PREMATCH_REFRESH_INTERVAL_HOURS", "6")
)

# --- Storage ------------------------------------------------------------
DB_PATH = os.environ.get("FOOTBALL_AGENT_DB", "predictions.db")
NEON_DATABASE_URL = os.environ.get("NEON_DATABASE_URL")
ENVIRONMENT = os.environ.get("ENVIRONMENT", "development")
REQUIRE_NEON = os.environ.get("REQUIRE_NEON", "false").lower() in ("true", "1", "yes")
ENABLE_ESPN_BASKETBALL = os.environ.get("ENABLE_ESPN_BASKETBALL", "false" if ENVIRONMENT == "development" else "true").lower() in ("true", "1", "yes")

# --- Historical Seasons Target ----------------------------------------------
TARGET_SEASONS = [2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026]

# --- Approved historical football acquisition providers ---------------------
# The only providers whose records may be reconciled as one canonical logical
# fixture. They are listed in approved acquisition order.
#
# Cross-provider identity matching exists because these providers use different
# native fixture ids for the same match. It must never widen to the legacy live
# namespaces (`api_football`, `football_data_org`) or to the umbrella
# `soccerdata` writer label: those rows belong to a different acquisition
# contract, and merging them would rewrite source/provenance and destroy the
# provider-native ids that live and historical lookups depend on. Legacy rows
# therefore stay isolated and are only ever addressed by their exact
# `(source, fixture_id)` key.
FOOTBALL_APPROVED_HISTORICAL_PROVIDERS = (
    "openfootball_json",
    "openfootball_txt",
    "openfootball_internationals",
    "openligadb",
    "football_data_csv",
    "soccerdata_fbref",
    "soccerdata_match_history",
)

# Writer/provenance namespaces that belong to the approved historical football
# acquisition cohort. Legacy `api_football`, `football_data_org` and the old
# umbrella `soccerdata` label remain physically present but are excluded from
# acquisition validation and physical-cohort counts.
FOOTBALL_APPROVED_HISTORICAL_SOURCES = FOOTBALL_APPROVED_HISTORICAL_PROVIDERS

# Verified stage exclusions for championships whose legacy fixture data includes
# matches that are not part of the regular-season cohort. They are excluded from
# regular-season coverage only; the persisted records are never deleted or
# rewritten. Bundesliga 2024-25 has two relegation-playoff fixtures involving
# SV Elversberg.
FOOTBALL_NON_REGULAR_STAGE_EXCLUSIONS = {
    ("football", 78, 2024): {
        "stage": "relegation_playoff",
        "team_name_tokens": ("elversberg",),
        "reason": "two verified relegation-playoff fixtures are outside the 18-team, 306-match regular season",
    },
}

# --- Canonical Team Aliases (Competition-Aware & Sport-Specific) ----------
# Keyed by (normalized_alias, league_id) where competition context is required,
# or string normalized_alias for uniquely named clubs across competitions.

FOOTBALL_CANONICAL_TEAM_ALIASES = {
    # Premier League (39)
    ("arsenal", 39): "arsenal",
    ("aston villa", 39): "aston villa",
    ("bournemouth", 39): "bournemouth",
    ("afc bournemouth", 39): "bournemouth",
    ("brentford", 39): "brentford",
    ("brighton and hove albion", 39): "brighton",
    ("brighton", 39): "brighton",
    ("burnley", 39): "burnley",
    ("chelsea", 39): "chelsea",
    ("crystal palace", 39): "crystal palace",
    ("everton", 39): "everton",
    ("fulham", 39): "fulham",
    ("liverpool", 39): "liverpool",
    ("luton town", 39): "39_luton_town",
    ("39_luton_town", 39): "39_luton_town",
    ("39_luton", 39): "39_luton_town",
    ("luton", 39): "39_luton_town",
    ("manchester city", 39): "manchester city",
    ("man city", 39): "manchester city",
    ("manchester united", 39): "manchester united",
    ("man united", 39): "manchester united",
    ("man utd", 39): "manchester united",
    ("newcastle united", 39): "newcastle",
    ("newcastle", 39): "newcastle",
    ("nottingham forest", 39): "39_nottingham",
    ("39_nottingham_forest", 39): "39_nottingham",
    ("39_nottingham", 39): "39_nottingham",
    ("nottingham", 39): "39_nottingham",
    ("nott'm forest", 39): "39_nottingham",
    ("nottm forest", 39): "39_nottingham",
    ("ipswich town", 39): "39_ipswich",
    ("ipswich", 39): "39_ipswich",
    ("southampton fc", 39): "southampton",
    ("southampton", 39): "southampton",
    ("leicester city", 39): "leicester",
    ("leicester", 39): "leicester",
    # Hull City carries two canonical IDs in team_identities (football-data
    # imports and an api-football seed), which makes the normalized-name lookup
    # ambiguous and fails closed. Pin the football-data canonical explicitly.
    ("hull city", 39): "hull",
    ("hull", 39): "hull",
    ("sheffield united", 39): "sheffield united",
    ("tottenham hotspur", 39): "tottenham",
    ("tottenham", 39): "tottenham",
    ("spurs", 39): "tottenham",
    ("west ham united", 39): "west ham",
    ("west ham", 39): "west ham",
    ("wolverhampton wanderers", 39): "39_wolverhampton",
    ("39_wolverhampton", 39): "39_wolverhampton",
    ("wolverhampton", 39): "39_wolverhampton",
    ("wolves", 39): "39_wolverhampton",

    # Continental (UCL: 2, UEL: 3) & International (1, 4, 5) - Same football clubs retain identical canonical identities
    ("real madrid", 2): "real madrid",
    ("real madrid cf", 2): "real madrid",
    ("barcelona", 2): "barcelona",
    ("fc barcelona", 2): "barcelona",
    ("bayern munich", 2): "bayern munich",
    ("fc bayern munchen", 2): "bayern munich",
    ("paris saint germain", 2): "paris saint germain",
    ("psg", 2): "paris saint germain",
    ("inter milan", 2): "inter milan",
    ("inter", 2): "inter milan",
    ("manchester city", 2): "manchester city",
    ("man city", 2): "manchester city",
    ("arsenal", 2): "arsenal",
    ("borussia dortmund", 2): "borussia dortmund",
    ("atletico madrid", 2): "atletico madrid",
    ("bayer leverkusen", 2): "bayer leverkusen",
    ("juventus", 2): "juventus",
    ("benfica", 2): "benfica",
    ("porto", 2): "porto",
    ("sporting cp", 2): "sporting cp",

    # La Liga (140)
    ("fc barcelona", 140): "barcelona",
    ("barcelona", 140): "barcelona",
    ("real madrid cf", 140): "real madrid",
    ("real madrid", 140): "real madrid",
    ("atletico de madrid", 140): "atletico madrid",
    ("club atletico de madrid", 140): "atletico madrid",
    ("atletico madrid", 140): "atletico madrid",
    ("ath madrid", 140): "atletico madrid",
    ("athletic club", 140): "athletic bilbao",
    ("athletic bilbao", 140): "athletic bilbao",
    ("ath bilbao", 140): "athletic bilbao",
    ("real sociedad de futbol", 140): "real sociedad",
    ("real sociedad", 140): "real sociedad",
    ("sociedad", 140): "real sociedad",
    ("sevilla fc", 140): "sevilla",
    ("sevilla", 140): "sevilla",
    ("real betis balompie", 140): "real betis",
    ("real betis", 140): "real betis",
    ("betis", 140): "real betis",
    ("villarreal cf", 140): "villarreal",
    ("villarreal", 140): "villarreal",
    ("espanol", 140): "espanyol",
    ("espanyol", 140): "espanyol",
    ("rcd espanyol", 140): "espanyol",
    ("rcd espanyol de barcelona", 140): "espanyol",
    ("celta de vigo", 140): "celta vigo",
    ("rc celta", 140): "celta vigo",
    ("rc celta de vigo", 140): "celta vigo",
    ("ca osasuna", 140): "osasuna",
    ("cd leganes", 140): "leganes",
    ("sd eibar", 140): "eibar",
    ("sd huesca", 140): "huesca",
    ("ud almeria", 140): "almeria",
    ("ud las palmas", 140): "las palmas",
    ("girona fc", 140): "girona",
    ("getafe cf", 140): "getafe",
    ("levante ud", 140): "levante",
    ("elche cf", 140): "elche",
    ("cadiz cf", 140): "cadiz",
    ("deportivo alaves", 140): "alaves",
    ("granada cf", 140): "granada",
    ("rcd mallorca", 140): "mallorca",
    ("valencia", 140): "valencia",
    ("valencia cf", 140): "valencia",
    ("vallecano", 140): "rayo vallecano",
    ("rayo vallecano", 140): "rayo vallecano",
    ("granada", 140): "granada",
    ("eibar", 140): "eibar",
    ("huesca", 140): "huesca",
    ("celta", 140): "celta vigo",
    ("celta vigo", 140): "celta vigo",
    ("cadiz", 140): "cadiz",
    ("elche", 140): "elche",
    ("levante", 140): "levante",
    ("getafe", 140): "getafe",
    ("osasuna", 140): "osasuna",
    ("mallorca", 140): "mallorca",
    ("alaves", 140): "alaves",
    ("real valladolid", 140): "valladolid",
    ("valladolid", 140): "valladolid",
    ("almeria", 140): "almeria",
    ("girona", 140): "girona",
    ("las palmas", 140): "las palmas",
    ("leganes", 140): "leganes",

    # Serie A (135)
    ("fc internazionale milano", 135): "inter milan",
    ("inter milan", 135): "inter milan",
    ("inter", 135): "inter milan",
    ("ac milan", 135): "ac milan",
    ("milan", 135): "ac milan",
    ("juventus fc", 135): "juventus",
    ("juventus", 135): "juventus",
    ("ss lazio", 135): "lazio",
    ("lazio", 135): "lazio",
    ("as roma", 135): "roma",
    ("roma", 135): "roma",
    ("ssc napoli", 135): "napoli",
    ("napoli", 135): "napoli",
    ("atalanta bc", 135): "atalanta",
    ("atalanta", 135): "atalanta",
    ("acf fiorentina", 135): "fiorentina",
    ("fiorentina", 135): "fiorentina",

    # Bundesliga (78)
    ("fc bayern munchen", 78): "bayern munich",
    ("fc bayern munich", 78): "bayern munich",
    ("bayern munich", 78): "bayern munich",
    ("bayern munchen", 78): "bayern munich",
    ("borussia dortmund", 78): "borussia dortmund",
    ("bvb", 78): "borussia dortmund",
    ("rb leipzig", 78): "rb leipzig",
    ("bayer 04 leverkusen", 78): "bayer leverkusen",
    ("bayer leverkusen", 78): "bayer leverkusen",
    ("eintracht frankfurt", 78): "eintracht frankfurt",

    # Ligue 1 (61)
    ("paris saint germain fc", 61): "paris saint germain",
    ("paris saint germain", 61): "paris saint germain",
    ("psg", 61): "paris saint germain",
    ("olympic de marseille", 61): "marseille",
    ("olympique de marseille", 61): "marseille",
    ("marseille", 61): "marseille",
    ("olympique lyonnais", 61): "lyon",
    ("lyon", 61): "lyon",
    ("as monaco fc", 61): "monaco",
    ("as monaco", 61): "monaco",
    ("monaco", 61): "monaco",
    ("losc lille", 61): "lille",
    ("lille osc", 61): "lille",
    ("lille", 61): "lille",

    # Eredivisie (88) & Primeira Liga (94)
    ("afc ajax", 88): "ajax",
    ("ajax", 88): "ajax",
    # ESPN Soccer calls the club "Ajax Amsterdam"; without this the fixture is
    # dropped as an unresolved identity instead of being predicted.
    ("ajax amsterdam", 88): "ajax",
    ("psv eindhoven", 88): "psv",
    ("psv", 88): "psv",
    ("feyenoord rotterdam", 88): "feyenoord",
    ("feyenoord", 88): "feyenoord",
    ("sl benfica", 94): "benfica",
    ("benfica", 94): "benfica",
    ("fc porto", 94): "porto",
    ("porto", 94): "porto",
    ("sporting cp", 94): "sporting cp",
    ("sporting lisbon", 94): "sporting cp",

    # Eredivisie clubs that providers abbreviate differently. These aliases
    # resolve before a new canonical id is minted; they never reassign an
    # existing provider mapping, which is reported for manual reconciliation.
    ("az alkmaar", 88): "az alkmaar",
    ("az", 88): "az alkmaar",
    ("go ahead eagles", 88): "go ahead eagles",
    ("go ahead", 88): "go ahead eagles",
    ("fortuna sittard", 88): "fortuna sittard",
    ("for sittard", 88): "fortuna sittard",
    ("nec nijmegen", 88): "nec nijmegen",
    ("nijmegen", 88): "nec nijmegen",
    ("fc volendam", 88): "volendam",
    ("volendam", 88): "volendam",
    ("rkc waalwijk", 88): "rkc waalwijk",
    ("waalwijk", 88): "rkc waalwijk",
    ("sparta rotterdam", 88): "sparta rotterdam",
    ("sparta", 88): "sparta rotterdam",

    # Generic Test Fixtures (League 39 & 2026 test fixtures)
    ("home fc", 39): "39_home_fc",
    ("away fc", 39): "39_away_fc",
    ("home", 39): "39_home_fc",
    ("away", 39): "39_away_fc",
    ("team a", 39): "39_team_a",
    ("team b", 39): "39_team_b",
    ("team c", 39): "39_team_c",
    ("team 1", 39): "39_team_1",
    ("team 2", 39): "39_team_2",
    ("team 3", 39): "39_team_3",
    ("team 4", 39): "39_team_4",
    ("team 5", 39): "39_team_5",
    ("team 6", 39): "39_team_6",
    ("team 10", 39): "39_team_10",
    ("team 11", 39): "39_team_11",
    ("team 12", 39): "39_team_12",
    ("team 13", 39): "39_team_13",
    ("team 14", 39): "39_team_14",
    ("team 20", 39): "39_team_20",
    ("team 30", 39): "39_team_30",
    ("team 55", 39): "39_team_55",
    ("team 66", 39): "39_team_66",

    # --- Season-spanning membership coverage -------------------------------
    # Promoted/relegated clubs observed in the primary Football-Data.co.uk
    # source across the configured seasons (2019-20 .. 2025-26). Without these
    # entries the primary-source name never matches an alias, so the identity
    # layer either fails closed (unresolved team) or silently mints a second
    # canonical id for a club that already exists under another provider's
    # spelling. Targets are the normalized primary-source name, except where an
    # existing canonical already owns the club, in which case the primary-source
    # spelling is mapped onto that canonical to prevent duplicate identities.
    #
    # Premier League (39): promoted clubs across the target seasons.
    ("norwich", 39): "norwich",
    ("norwich city", 39): "norwich",
    ("watford", 39): "watford",
    ("leeds", 39): "leeds",
    ("leeds united", 39): "leeds",
    ("west brom", 39): "west brom",
    ("west bromwich albion", 39): "west brom",
    ("sunderland", 39): "sunderland",

    # Ligue 1 (61): "Paris SG" is the primary-source spelling of PSG, so it must
    # resolve to the existing canonical instead of minting football_team_paris_sg.
    ("paris sg", 61): "paris saint germain",
    ("st etienne", 61): "st etienne",
    ("saint etienne", 61): "st etienne",
    ("le havre", 61): "le havre",
    ("lens", 61): "lens",
    ("rennes", 61): "rennes",
    ("reims", 61): "reims",
    ("nice", 61): "nice",
    ("nantes", 61): "nantes",
    ("montpellier", 61): "montpellier",
    ("metz", 61): "metz",
    ("lorient", 61): "lorient",
    ("bordeaux", 61): "bordeaux",
    ("brest", 61): "brest",
    ("angers", 61): "angers",
    ("auxerre", 61): "auxerre",
    ("toulouse", 61): "toulouse",
    ("strasbourg", 61): "strasbourg",
    ("clermont", 61): "clermont",
    ("dijon", 61): "dijon",
    ("amiens", 61): "amiens",
    ("nimes", 61): "nimes",
    ("ajaccio", 61): "ajaccio",
    ("troyes", 61): "troyes",
    ("paris fc", 61): "paris fc",

    # Bundesliga (78): "Dortmund", "Ein Frankfurt" and "Leverkusen" are the
    # primary-source spellings of clubs that already own canonical identities.
    ("dortmund", 78): "borussia dortmund",
    ("ein frankfurt", 78): "eintracht frankfurt",
    ("leverkusen", 78): "bayer leverkusen",
    ("augsburg", 78): "augsburg",
    ("bielefeld", 78): "bielefeld",
    ("bochum", 78): "bochum",
    ("darmstadt", 78): "darmstadt",
    ("fortuna dusseldorf", 78): "fortuna dusseldorf",
    ("freiburg", 78): "freiburg",
    ("greuther furth", 78): "greuther furth",
    ("hamburg", 78): "hamburg",
    ("heidenheim", 78): "heidenheim",
    ("hertha", 78): "hertha",
    ("hertha berlin", 78): "hertha",
    ("hoffenheim", 78): "hoffenheim",
    ("holstein kiel", 78): "holstein kiel",
    ("koln", 78): "koln",
    ("1 fc koln", 78): "koln",
    ("cologne", 78): "koln",
    ("m gladbach", 78): "m gladbach",
    ("borussia monchengladbach", 78): "m gladbach",
    ("mainz", 78): "mainz",
    ("paderborn", 78): "paderborn",
    ("schalke 04", 78): "schalke 04",
    ("schalke", 78): "schalke 04",
    ("st pauli", 78): "st pauli",
    ("stuttgart", 78): "stuttgart",
    ("vfb stuttgart", 78): "stuttgart",
    ("union berlin", 78): "union berlin",
    ("werder bremen", 78): "werder bremen",
    ("wolfsburg", 78): "wolfsburg",
    ("vfl wolfsburg", 78): "wolfsburg",

    # Eredivisie (88): the division had no club-level aliases beyond Ajax, PSV
    # and Feyenoord, so every other club (including the reported FC Volendam
    # identity) failed closed or minted an unregistered identity.
    ("almere city", 88): "almere city",
    ("az alkmaar", 88): "az alkmaar",
    ("az", 88): "az alkmaar",
    ("cambuur", 88): "cambuur",
    ("den haag", 88): "den haag",
    ("ado den haag", 88): "den haag",
    ("emmen", 88): "emmen",
    ("excelsior", 88): "excelsior",
    ("for sittard", 88): "fortuna sittard",
    ("fortuna sittard", 88): "fortuna sittard",
    ("go ahead eagles", 88): "go ahead eagles",
    ("groningen", 88): "groningen",
    ("heerenveen", 88): "heerenveen",
    ("heracles", 88): "heracles",
    ("nac breda", 88): "nac breda",
    ("nijmegen", 88): "nijmegen",
    ("nec nijmegen", 88): "nijmegen",
    ("n.e.c.", 88): "nijmegen",
    ("n.e.c. nijmegen", 88): "nijmegen",
    ("sparta rotterdam", 88): "sparta rotterdam",
    ("telstar", 88): "telstar",
    ("twente", 88): "twente",
    ("utrecht", 88): "utrecht",
    ("vitesse", 88): "vitesse",
    ("volendam", 88): "volendam",
    ("vvv venlo", 88): "vvv venlo",
    ("waalwijk", 88): "waalwijk",
    ("rkc waalwijk", 88): "waalwijk",
    ("willem ii", 88): "willem ii",
    ("zwolle", 88): "zwolle",
    ("pec zwolle", 88): "zwolle",

    # Primeira Liga (94): "Sp Lisbon" is the primary-source spelling of
    # Sporting CP and must not create a second canonical identity.
    ("sp lisbon", 94): "sporting cp",
    ("sp braga", 94): "sp braga",
    ("braga", 94): "sp braga",
    ("alverca", 94): "alverca",
    ("arouca", 94): "arouca",
    ("aves", 94): "aves",
    ("avs", 94): "avs",
    ("belenenses", 94): "belenenses",
    ("boavista", 94): "boavista",
    ("casa pia", 94): "casa pia",
    ("chaves", 94): "chaves",
    ("estoril", 94): "estoril",
    ("estrela", 94): "estrela",
    ("famalicao", 94): "famalicao",
    ("farense", 94): "farense",
    ("gil vicente", 94): "gil vicente",
    ("guimaraes", 94): "guimaraes",
    ("vitoria de guimaraes", 94): "guimaraes",
    ("maritimo", 94): "maritimo",
    ("moreirense", 94): "moreirense",
    ("nacional", 94): "nacional",
    ("cd nacional", 94): "nacional",
    ("c.d. nacional", 94): "nacional",
    # ESPN Soccer's "Académico de Viseu" normalises to "academico de viseu",
    # which matched no stored canonical and dropped the fixture.
    ("academico de viseu", 94): "academico_viseu",
    ("pacos ferreira", 94): "pacos ferreira",
    ("portimonense", 94): "portimonense",
    ("rio ave", 94): "rio ave",
    ("santa clara", 94): "santa clara",
    ("setubal", 94): "setubal",
    ("tondela", 94): "tondela",
    ("vizela", 94): "vizela",

    # Serie A (135): clubs without any alias entry, plus the "Verona" spelling
    # used by the primary source for Hellas Verona.
    ("benevento", 135): "benevento",
    ("bologna", 135): "bologna",
    ("brescia", 135): "brescia",
    ("cagliari", 135): "cagliari",
    ("como", 135): "como",
    ("cremonese", 135): "cremonese",
    ("crotone", 135): "crotone",
    ("empoli", 135): "empoli",
    ("frosinone", 135): "frosinone",
    ("genoa", 135): "genoa",
    ("lecce", 135): "lecce",
    ("monza", 135): "monza",
    ("parma", 135): "parma",
    ("pisa", 135): "pisa",
    ("salernitana", 135): "salernitana",
    ("sampdoria", 135): "sampdoria",
    ("sassuolo", 135): "sassuolo",
    ("spal", 135): "spal",
    ("spezia", 135): "spezia",
    ("torino", 135): "torino",
    ("udinese", 135): "udinese",
    ("venezia", 135): "venezia",
    ("verona", 135): "verona",
    ("hellas verona", 135): "verona",

    # La Liga (140): Real Oviedo returned to the division in 2025-26.
    ("oviedo", 140): "oviedo",
    ("real oviedo", 140): "oviedo",
}

BASKETBALL_CANONICAL_TEAM_ALIASES = {
    # NBA (12)
    ("boston celtics", 12): "boston celtics",
    ("celtics", 12): "boston celtics",
    ("los angeles lakers", 12): "la lakers",
    ("la lakers", 12): "la lakers",
    ("lakers", 12): "la lakers",
    ("golden state warriors", 12): "golden state warriors",
    ("warriors", 12): "golden state warriors",
    ("milwaukee bucks", 12): "milwaukee bucks",
    ("bucks", 12): "milwaukee bucks",
    ("chicago bulls", 12): "chicago bulls",
    ("bulls", 12): "chicago bulls",
    ("miami heat", 12): "miami heat",
    ("heat", 12): "miami heat",
    ("denver nuggets", 12): "denver nuggets",
    ("nuggets", 12): "denver nuggets",
    ("phoenix suns", 12): "phoenix suns",
    ("suns", 12): "phoenix suns",
    ("dallas mavericks", 12): "dallas mavericks",
    ("mavericks", 12): "dallas mavericks",
    ("mavs", 12): "dallas mavericks",
    ("philadelphia 76ers", 12): "philadelphia 76ers",
    ("76ers", 12): "philadelphia 76ers",
    ("sixers", 12): "philadelphia 76ers",
    ("houston rockets", 12): "houston rockets",
    ("rockets", 12): "houston rockets",
    ("la clippers", 12): "la clippers",
    ("los angeles clippers", 12): "la clippers",
    ("clippers", 12): "la clippers",
    ("brooklyn nets", 12): "brooklyn nets",
    ("nets", 12): "brooklyn nets",
    ("toronto raptors", 12): "toronto raptors",
    ("raptors", 12): "toronto raptors",
    ("utah jazz", 12): "utah jazz",
    ("jazz", 12): "utah jazz",
    ("sacramento kings", 12): "sacramento kings",
    ("kings", 12): "sacramento kings",
    ("atlanta hawks", 12): "atlanta hawks",
    ("hawks", 12): "atlanta hawks",
    ("charlotte hornets", 12): "charlotte hornets",
    ("hornets", 12): "charlotte hornets",
    ("cleveland cavaliers", 12): "cleveland cavaliers",
    ("cavaliers", 12): "cleveland cavaliers",
    ("cavs", 12): "cleveland cavaliers",
    ("detroit pistons", 12): "detroit pistons",
    ("pistons", 12): "detroit pistons",
    ("indiana pacers", 12): "indiana pacers",
    ("pacers", 12): "indiana pacers",
    ("new york knicks", 12): "new york knicks",
    ("knicks", 12): "new york knicks",
    ("oklahoma city thunder", 12): "oklahoma city thunder",
    ("thunder", 12): "oklahoma city thunder",
    ("orlando magic", 12): "orlando magic",
    ("magic", 12): "orlando magic",
    ("memphis grizzlies", 12): "memphis grizzlies",
    ("grizzlies", 12): "memphis grizzlies",
    ("new orleans pelicans", 12): "new orleans pelicans",
    ("pelicans", 12): "new orleans pelicans",
    ("portland trail blazers", 12): "portland trail blazers",
    ("trail blazers", 12): "portland trail blazers",
    ("blazers", 12): "portland trail blazers",
    ("san antonio spurs", 12): "san antonio spurs",
    ("spurs", 12): "san antonio spurs",
    ("minnesota timberwolves", 12): "minnesota timberwolves",
    ("timberwolves", 12): "minnesota timberwolves",
    ("wolves", 12): "minnesota timberwolves",
    ("washington wizards", 12): "washington wizards",
    ("wizards", 12): "washington wizards",
    ("brooklyn", 12): "brooklyn nets",
    ("new york", 12): "new york knicks",
}

# Provider-supplied NBA abbreviations (tricodes) and stylised spellings.
#
# ESPN and other feeds emit the tricode instead of the full club name in
# several payloads, and a name-only alias cannot live in `team_identities`
# because that table is keyed by (provider, provider_team_id). Every entry maps
# only to a canonical id that already exists in `team_identities`, so nothing
# here creates or reassigns a team.
BASKETBALL_CANONICAL_TEAM_ALIASES.update({
    ("atl", 12): "atlanta hawks",
    ("bos", 12): "boston celtics",
    ("bkn", 12): "brooklyn nets",
    ("cha", 12): "charlotte hornets",
    ("chi", 12): "chicago bulls",
    ("cle", 12): "cleveland cavaliers",
    ("dal", 12): "dallas mavericks",
    ("den", 12): "denver nuggets",
    ("det", 12): "detroit pistons",
    ("gsw", 12): "golden state warriors",
    ("hou", 12): "houston rockets",
    ("ind", 12): "indiana pacers",
    ("lac", 12): "la clippers",
    ("lal", 12): "la lakers",
    ("l.a. lakers", 12): "la lakers",
    ("l.a. clippers", 12): "la clippers",
    ("mem", 12): "memphis grizzlies",
    ("mia", 12): "miami heat",
    ("mil", 12): "milwaukee bucks",
    ("min", 12): "minnesota timberwolves",
    ("nop", 12): "new orleans pelicans",
    ("nwk", 12): "brooklyn nets",
    ("nyk", 12): "new york knicks",
    ("okc", 12): "oklahoma city thunder",
    ("orl", 12): "orlando magic",
    ("phi", 12): "philadelphia 76ers",
    ("phx", 12): "phoenix suns",
    ("pho", 12): "phoenix suns",
    ("por", 12): "portland trail blazers",
    ("sac", 12): "sacramento kings",
    ("sas", 12): "san antonio spurs",
    ("tor", 12): "toronto raptors",
    ("uta", 12): "utah jazz",
    ("was", 12): "washington wizards",
    ("gs", 12): "golden state warriors",
    ("no", 12): "new orleans pelicans",
    ("ny", 12): "new york knicks",
    ("sa", 12): "san antonio spurs",
})

# Provider shorthand and spellings observed in the historical catalogue that
# must resolve to the existing unqualified canonical team, not to a new
# league-qualified duplicate. Declaring the alias is additive: it states which
# identity is canonical and never rewrites or deletes an existing mapping.
FOOTBALL_CANONICAL_TEAM_ALIASES.update({
    ("atleti", 140): "atletico madrid",
    ("barca", 140): "barcelona",
    ("bayern", 78): "bayern munich",
    ("1. fc heidenheim", 78): "heidenheim",
    ("b. dortmund", 2): "borussia dortmund",
    ("ac milan", 2): "ac milan",
    ("athletic club", 3): "athletic bilbao",
    ("1899 hoffenheim", 3): "hoffenheim",
    ("aek athens", 3): "aek athens",
    ("ajax", 3): "ajax",
    # ESPN Europa League spellings observed unresolved in the production
    # discovery log. Each target is an identity this club already has, so the
    # alias adds a competitor-scoped spelling to an existing canonical team
    # instead of minting a duplicate:
    #   RB Salzburg    -> football_team_rb_salzburg   (openfootball_json/txt)
    #   Sparta Prague  -> football_team_sparta_praha  (uefa_match_v5, league 3)
    # RB Salzburg already carries three pre-existing canonical ids across
    # providers; choosing one here does NOT merge the others (that is still a
    # reported, unmerged identity split).
    ("rb salzburg", 3): "rb salzburg",
    ("sparta prague", 3): "sparta praha",
})

# Backwards compatibility reference
CANONICAL_TEAM_ALIASES = FOOTBALL_CANONICAL_TEAM_ALIASES

# --- League restriction (football) -----------------------------------------
ALLOWED_LEAGUE_IDS = [39, 140, 135, 78, 61, 2, 3, 5, 1, 4, 88, 94]

LEAGUE_NAME_TO_ID = {
    "premier league": 39, "english premier league": 39, "epl": 39,
    "la liga": 140, "spanish la liga": 140,
    "serie a": 135, "italian serie a": 135,
    "bundesliga": 78, "german bundesliga": 78,
    "ligue 1": 61, "french ligue 1": 61,
    "champions league": 2, "uefa champions league": 2, "ucl": 2,
    "europa league": 3, "uefa europa league": 3, "uel": 3,
    "nations league": 5, "uefa nations league": 5,
    "world cup": 1, "fifa world cup": 1,
    "euro championship": 4, "uefa euro championship": 4,
    "european championship": 4, "euros": 4,
    "eredivisie": 88, "dutch eredivisie": 88,
    "primeira liga": 94, "portuguese primeira liga": 94, "liga portugal": 94,
}

LEAGUE_ID_TO_ODDS_SPORT_KEY = {
    39: "soccer_epl",
    140: "soccer_spain_la_liga",
    135: "soccer_italy_serie_a",
    78: "soccer_germany_bundesliga",
    61: "soccer_france_ligue_one",
    2: "soccer_uefa_champs_league",
    3: "soccer_uefa_europa_league",
    1: "soccer_fifa_world_cup",
    88: "soccer_netherlands_eredivisie",
    94: "soccer_portugal_primeira_liga",
}

# --- League restriction (basketball) ----------------------------------------
ALLOWED_BASKETBALL_LEAGUE_IDS = [12]
BASKETBALL_HOME_ADVANTAGE_POINTS = 3.0
BASKETBALL_ODDS_SPORT_KEY = "basketball_nba"

# --- Competition lifecycle metadata (authoritative season windows) ----------
# Declared season windows keyed by (sport, league_id).
#
# `start` and `end` are (year_offset, month, day) relative to the season's
# nominal start year, so a European domestic season runs from (0, 8, 1) to
# (1, 5, 31) of the following calendar year.
#
# This is the authoritative competition metadata used by the historical
# lifecycle decision (see historical_sync.get_competition_lifecycle).
# A competition season is only eligible to be marked COMPLETED when its
# declared window has closed AND independently verified coverage exists for
# the persisted data. Competitions absent from this map fail closed with a
# lifecycle state of UNKNOWN, so a dataset is never promoted to COMPLETE on
# the strength of a generic calendar boundary plus non-empty records.
#
# `format` describes the expected competition shape used for coverage checks:
#   double_round_robin - every pair plays home and away
#   cup                - knockout/group hybrid (no fixed pair schedule)
#   international      - multi-window international competition
#   tournament         - single-window finals tournament
#   league             - regular-season league (basketball)
COMPETITION_SEASON_WINDOWS = {
    # European domestic leagues
    ("football", 39): {"start": (0, 8, 1), "end": (1, 6, 15), "format": "double_round_robin"},
    ("football", 140): {"start": (0, 8, 1), "end": (1, 6, 15), "format": "double_round_robin"},
    ("football", 135): {"start": (0, 8, 1), "end": (1, 6, 15), "format": "double_round_robin"},
    ("football", 78): {"start": (0, 8, 1), "end": (1, 5, 31), "format": "double_round_robin"},
    ("football", 61): {"start": (0, 8, 1), "end": (1, 6, 15), "format": "double_round_robin"},
    ("football", 88): {"start": (0, 8, 1), "end": (1, 6, 15), "format": "double_round_robin"},
    ("football", 94): {"start": (0, 8, 1), "end": (1, 6, 15), "format": "double_round_robin"},
    # European club cups (qualifying begins in July)
    ("football", 2): {"start": (0, 7, 1), "end": (1, 6, 30), "format": "cup"},
    ("football", 3): {"start": (0, 7, 1), "end": (1, 6, 30), "format": "cup"},
    # International competitions.
    # The UEFA Nations League is NOT an annual competition: its editions are
    # biennial (2018-19, 2020-21, 2022-23, 2024-25, 2026-27) and each edition's
    # league phase occupies different months, so a generic annual window would
    # judge every edition against the wrong dates. Editions are declared in
    # COMPETITION_SEASON_WINDOW_OVERRIDES only where a boundary is documented;
    # everything else fails closed with lifecycle UNKNOWN.
    ("football", 1): {"start": (0, 6, 1), "end": (0, 7, 31), "format": "tournament"},
    ("football", 4): {"start": (0, 6, 1), "end": (0, 7, 31), "format": "tournament"},
    # NBA regular season and playoffs
    ("basketball", 12): {"start": (0, 10, 1), "end": (1, 6, 30), "format": "league"},
}

# Grace period applied after a declared season window before a season is
# considered closed, absorbing rescheduled/postponed fixtures, suspensions and
# schedule drift without weakening the coverage requirement.
COMPETITION_SEASON_COMPLETION_GRACE_DAYS = 21

# Season-specific competition window overrides.
#
# Some competition seasons do not follow the standing calendar window above.
# These entries are keyed by (sport, league_id, season_start_year) and take
# precedence over the generic window. They describe authoritative, externally
# documented season boundaries instead of derived year offsets, so a season whose
# schedule genuinely deviates is never judged against the wrong dates.
#
# 2019-20 NBA: the season was suspended on 2020-03-11 and resumed in the Orlando
# bubble on 2020-07-30; the Finals ended 2020-10-11. The completed season
# therefore extends well past the usual June boundary and must be judged against
# a window that includes the resumption.
# 2020-21 NBA: the season started late (2020-12-22) and the Finals ended
# 2021-07-20.
COMPETITION_SEASON_WINDOW_OVERRIDES = {
    ("basketball", 12, 2019): {
        "start": (0, 10, 1),
        "end": (1, 10, 31),
        "format": "league",
        "exception": "covid19_suspension_and_orlando_resumption",
    },
    ("basketball", 12, 2020): {
        "start": (0, 12, 22),
        "end": (1, 7, 31),
        "format": "league",
        "exception": "late_start_and_covid_schedule_changes",
    },
    # 2019-20 domestic seasons affected by the COVID-19 suspension. These are
    # exact, externally documented boundaries rather than generic May/June
    # arithmetic. Ligue 1 and Eredivisie were curtailed; their verified fixture
    # totals remain in FOOTBALL_SEASON_COVERAGE_EXCEPTIONS below.
    ("football", 39, 2019): {
        "start": (0, 8, 9),
        "end": (1, 7, 26),
        "format": "double_round_robin",
        "exception": "covid19_extended_season_window",
    },
    ("football", 140, 2019): {
        "start": (0, 8, 16),
        "end": (1, 7, 19),
        "format": "double_round_robin",
        "exception": "covid19_extended_season_window",
    },
    ("football", 135, 2019): {
        "start": (0, 8, 24),
        "end": (1, 8, 2),
        "format": "double_round_robin",
        "exception": "covid19_extended_season_window",
    },
    ("football", 78, 2019): {
        "start": (0, 8, 16),
        "end": (1, 6, 27),
        "format": "double_round_robin",
        "exception": "covid19_extended_season_window",
    },
    ("football", 61, 2019): {
        "start": (0, 8, 9),
        "end": (1, 4, 30),
        "format": "double_round_robin",
        "exception": "covid19_curtailed_season_window",
    },
    ("football", 88, 2019): {
        "start": (0, 8, 2),
        "end": (1, 4, 24),
        "format": "double_round_robin",
        "exception": "covid19_abandoned_season_window",
    },
    ("football", 94, 2019): {
        "start": (0, 8, 9),
        "end": (1, 7, 26),
        "format": "double_round_robin",
        "exception": "covid19_extended_season_window",
    },
    # FIFA World Cup: the finals tournament is quadrennial and its window is not
    # derivable from a generic summer boundary (2022 was played in November and
    # December). Only editions whose dates are documented are declared.
    # 2018: 14 June - 15 July 2018 (FIFA).
    # 2022: 20 November - 18 December 2022 (FIFA).
    # 2026: 11 June - 19 July 2026 (FIFA).
    ("football", 1, 2018): {
        "start": (0, 6, 14),
        "end": (0, 7, 15),
        "format": "tournament",
        "exception": "world_cup_finals_window",
    },
    ("football", 1, 2022): {
        "start": (0, 11, 20),
        "end": (0, 12, 18),
        "format": "tournament",
        "exception": "world_cup_finals_window",
    },
    ("football", 1, 2026): {
        "start": (0, 6, 11),
        "end": (0, 7, 19),
        "format": "tournament",
        "exception": "world_cup_finals_window",
    },
    # UEFA European Championship: Euro 2020 was played 11 June - 11 July 2021
    # (postponed by COVID-19), so the season labelled 2020 is judged against the
    # window it was actually played in. Euro 2024 ran 14 June - 14 July 2024.
    ("football", 4, 2020): {
        "start": (1, 6, 11),
        "end": (1, 7, 11),
        "format": "tournament",
        "exception": "euro_2020_played_in_2021",
    },
    ("football", 4, 2024): {
        "start": (0, 6, 14),
        "end": (0, 7, 14),
        "format": "tournament",
        "exception": "euro_2024_finals_window",
    },
    # UEFA Nations League 2026-27: league phase 24 September - 17 November 2026,
    # League A quarter-finals and promotion/relegation play-offs 25-30 March 2027
    # (UEFA). The June 2027 finals window is not declared here because it is not
    # verified in this repository, so the window ends at the last confirmed date
    # and any later fixture fails closed instead of being assumed complete.
    ("football", 5, 2026): {
        "start": (0, 9, 24),
        "end": (1, 3, 31),
        "format": "international",
        "exception": "nations_league_2026_27_league_phase_and_playoffs",
    },
}

# Independently established expected NBA coverage: the published number of
# regular-season games the league actually played in each season (a full season
# is 82 games per team across 30 teams, i.e. 30 * 82 / 2 = 1230 games).
#
# 2019-20 was interrupted and resumed with a shortened schedule (1059 regular
# season games played, including the Orlando seeding games); 2020-21 was a
# 72-game season (30 * 72 / 2 = 1080).
#
# The ESPN and API-Basketball routes also acquire playoff games, so a complete
# dataset holds AT LEAST this many persisted games. A season absent from this map
# has no independently established expectation and therefore fails closed: its
# stored record count is never treated as its own evidence of completeness.
#
# 2026 is deliberately absent. The 2026-27 NBA season is in progress (it began in
# October 2026) and its final regular-season game total is not established, so no
# expectation can be asserted for it; copying 1230 from a previous season would
# be an unverified assumption and would let an ongoing season be judged complete.
# The entry is added only once the season's schedule total is independently
# documented.
NBA_EXPECTED_MIN_REGULAR_SEASON_GAMES = {
    2019: 1059,
    2020: 1080,
    2021: 1230,
    2022: 1230,
    2023: 1230,
    2024: 1230,
    2025: 1230,
}

# Documented match totals for cup / international / tournament editions.
#
# Single-elimination cups, two-legged ties, group stages, knockout rounds and
# international finals tournaments have no fixed pair schedule, so the domestic
# double-round-robin expectation (N * (N - 1) fixtures with a balanced home/away
# record per team) must never be applied to them.
#
# An edition is listed here only when its completed match total is independently
# documented:
# - FIFA World Cup 2018: 32 teams, 64 matches (14 June - 15 July 2018).
# - FIFA World Cup 2022: 32 teams, 64 matches (20 November - 18 December 2022).
# - UEFA EURO 2020: 24 teams, 51 matches (played 11 June - 11 July 2021).
# - UEFA EURO 2024: 24 teams, 51 matches (14 June - 14 July 2024).
#
# Editions whose format or total is not documented here (for example the UEFA
# Champions League, the UEFA Europa League and the Nations League, whose league
# phase and knockout rounds vary by edition) remain deliberately absent: their
# coverage stays UNKNOWN and therefore INCOMPLETE instead of receiving an
# invented expected count. The 2026 World Cup is also absent because its 104-match
# total is not asserted in this repository.
FOOTBALL_TOURNAMENT_COVERAGE_EXPECTATIONS = {
    ("football", 1, 2018): {
        "expected_fixture_count": 64,
        "evidence": "FIFA World Cup 2018: 32 teams, 64 matches (14 June - 15 July 2018).",
    },
    ("football", 1, 2022): {
        "expected_fixture_count": 64,
        "evidence": "FIFA World Cup 2022: 32 teams, 64 matches (20 November - 18 December 2022).",
    },
    ("football", 4, 2020): {
        "expected_fixture_count": 51,
        "evidence": "UEFA EURO 2020: 24 teams, 51 matches (played 11 June - 11 July 2021).",
    },
    ("football", 4, 2024): {
        "expected_fixture_count": 51,
        "evidence": "UEFA EURO 2024: 24 teams, 51 matches (14 June - 14 July 2024).",
    },
}


def documented_football_tournament_editions(league_id):
    """
    Return the tournament editions of one football competition that are documented.

    Only editions carrying an independently established match total are returned,
    and only for the requested competition. This is what lets a finished edition
    outside the generic season range (for example the 2018 FIFA World Cup) be
    acquired and inventoried, while an undocumented season of the same competition
    - or the same calendar year in another competition - is still rejected.
    """
    editions = set()
    try:
        requested_league = int(league_id)
    except (TypeError, ValueError):
        return editions

    expectations = FOOTBALL_TOURNAMENT_COVERAGE_EXPECTATIONS or {}
    for key in expectations:
        if not isinstance(key, tuple) or len(key) != 3:
            continue
        sport_key, documented_league, documented_season = key
        if str(sport_key).strip().lower() != "football":
            continue
        try:
            if int(documented_league) != requested_league:
                continue
            editions.add(int(documented_season))
        except (TypeError, ValueError):
            continue
    return editions


# Season-specific authoritative football coverage expectations.
#
# Keyed by (sport, league_id, season_start_year). These entries describe a
# competition season whose actual schedule differs from the generic
# double-round-robin expectation of N * (N - 1) fixtures with a balanced
# N-1 home / N-1 away participation record per team.
#
# `expected_fixture_count` is the number of matches the competition actually
# completed, established from authoritative season records rather than from the
# dataset being validated. When present it replaces the generic expectation in
# structural coverage validation, so a legitimately shortened season can be
# verified while a partially acquired one still fails closed.
#
# `curtailed` marks a season whose per-team participation cannot be balanced
# (clubs stopped with different numbers of games played); the per-team balance
# check is replaced by the exact authoritative fixture count plus the expected
# team-universe check, both of which remain mandatory.
#
# Sources:
# - Ligue 1 2019-20: LFP terminated the season on 2020-04-28 (finalised
#   2020-04-30) after matchday 28; 279 of the planned 380 matches were played.
#   (RSSSF France 2019/20; 2019-20 Ligue 1 season record.)
# - Eredivisie 2019-20: KNVB abandoned the season on 2020-04-24; 232 of the
#   planned 306 matches were played. (RSSSF Netherlands 2019/20; 2019-20
#   Eredivisie season record.)
#
# Seasons absent from this map keep the generic expectation; a season that is
# neither generic nor recorded here fails closed rather than being assumed whole.
FOOTBALL_SEASON_COVERAGE_EXCEPTIONS = {
    ("football", 61, 2019): {
        "expected_fixture_count": 279,
        "curtailed": True,
        "exception": "covid19_curtailed_after_matchday_28",
        "evidence": (
            "LFP terminated Ligue 1 2019-20 on 2020-04-28 (finalised 2020-04-30) "
            "after matchday 28; 279 of 380 matches played. "
            "RSSSF France 2019/20 and the 2019-20 Ligue 1 season record."
        ),
    },
    ("football", 88, 2019): {
        "expected_fixture_count": 232,
        "curtailed": True,
        "exception": "covid19_abandoned_after_matchday_26",
        "evidence": (
            "KNVB abandoned Eredivisie 2019-20 on 2020-04-24; "
            "232 of 306 matches played. "
            "RSSSF Netherlands 2019/20 and the 2019-20 Eredivisie season record."
        ),
    },
}


# ---------------------------------------------------------------------------
# Market intelligence (evidence-based confidence and best-market selection)
# ---------------------------------------------------------------------------
# A market/selection segment needs this many settled predictions, settled
# strictly before the decision timestamp, before any confidence grade is
# issued. Until then the selector reports INSUFFICIENT_DATA.
MARKET_EVIDENCE_MIN_SAMPLES = 30
# Competition-specific evidence is used only when it reaches this many settled
# fixtures; otherwise sport-wide evidence is used and the scope is reported.
MARKET_EVIDENCE_COMPETITION_MIN_SAMPLES = 50
# A recommendation must clear this model probability floor before evidence is
# even considered.
MARKET_MIN_SELECTION_PROBABILITY = 0.50
# Reliability is graded on the lower 95% confidence bound of accuracy ABOVE the
# market selection's own unconditional base rate (so an easy, high-hit-rate
# market does not win by being easy).
MARKET_EVIDENCE_MODERATE_LIFT = 0.03
MARKET_EVIDENCE_HIGH_LIFT = 0.10
# Historical probability calibration (expected calibration error) above this is
# treated as unreliable regardless of hit rate.
MARKET_MAX_CALIBRATION_ERROR = 0.15
# Only these grades may produce a recommendation.
MARKET_ELIGIBLE_GRADES = ("MODERATE", "HIGH")
