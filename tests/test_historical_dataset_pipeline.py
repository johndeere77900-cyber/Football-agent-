"""Synthetic-only tests for the historical evaluation dataset pipeline.

Tests that use a mocked database driver are named ``test_mocked_*``. They prove
fail-closed control flow only; they are not PostgreSQL behaviour tests. The one
genuine PostgreSQL integration test is skipped unless
``FOOTBALL_TEST_READ_ONLY_POSTGRES_DSN`` names a disposable local database with
a read-only role. No test connects to Neon.
"""

from __future__ import annotations

import copy
import json
import os

import pytest

import baseline_reconstruction as br
import config
import fixture_identity
import historical_dataset_pipeline as pipeline
import historical_target_policy
import model_training as mt

FOOTBALL_LEAGUE = 39
BASKETBALL_LEAGUE = 12
FOOTBALL_TEAMS = [(101, "alpha"), (102, "bravo"), (103, "charlie"), (104, "delta")]
BASKETBALL_TEAMS = [(201, "Lakers"), (202, "Celtics"), (203, "Bulls"), (204, "Heat")]
ESPN_NBA_PRODUCTION_TEAMS = [
    (1, "Atlanta Hawks"),
    (2, "Boston Celtics"),
    (3, "New Orleans Pelicans"),
    (4, "Chicago Bulls"),
    (5, "Cleveland Cavaliers"),
    (6, "Dallas Mavericks"),
    (7, "Denver Nuggets"),
    (8, "Detroit Pistons"),
    (9, "Golden State Warriors"),
    (10, "Houston Rockets"),
    (11, "Indiana Pacers"),
    (12, "LA Clippers"),
    (13, "Los Angeles Lakers"),
    (14, "Miami Heat"),
    (15, "Milwaukee Bucks"),
    (16, "Minnesota Timberwolves"),
    (17, "Brooklyn Nets"),
    (18, "New York Knicks"),
    (19, "Orlando Magic"),
    (20, "Philadelphia 76ers"),
    (21, "Phoenix Suns"),
    (22, "Portland Trail Blazers"),
    (23, "Sacramento Kings"),
    (24, "San Antonio Spurs"),
    (25, "Oklahoma City Thunder"),
    (26, "Utah Jazz"),
    (27, "Washington Wizards"),
    (28, "Toronto Raptors"),
    (29, "Memphis Grizzlies"),
    (30, "Charlotte Hornets"),
]
FOOTBALL_SOURCE = "synthetic_football"
BASKETBALL_SOURCE = "synthetic_basketball"
DEFAULT_CUTOFF = "2025-01-01T00:00:00+00:00"
PRODUCTION_IDENTITY = {
    "project_id": "dark-hall-82163232",
    "branch_id": "br-long-mountain-b5zwly7k",
    "database": "neondb",
    "role": "football_audit_ro",
    "endpoint_id": "ep-test-endpoint",
}
VERIFIED_DATABASE_IDENTITY = {
    **PRODUCTION_IDENTITY,
    "verification_status": "VERIFIED",
    "verification_method": "server_metadata",
}
# Explicit test-only signing configuration. Production reads keys only from the
# external environment, and no production verification path is bypassed here.
TEST_MANIFEST_KEY_ID = "test-only-key-v1"
TEST_MANIFEST_KEY = "test-only-dataset-manifest-key-0123456789abcdef"


@pytest.fixture(autouse=True)
def _test_manifest_signing_config(monkeypatch):
    monkeypatch.setenv(pipeline.MANIFEST_KEY_ENV, TEST_MANIFEST_KEY)
    monkeypatch.setenv(pipeline.MANIFEST_KEY_ID_ENV, TEST_MANIFEST_KEY_ID)
    monkeypatch.delenv(pipeline.MANIFEST_TRUSTED_KEYS_ENV, raising=False)


def _football_canonical(slug: str, league: int = FOOTBALL_LEAGUE) -> str:
    return f"football_team_{league}_{slug}"


def _football_raw_row(
    fixture_id: int,
    date: str,
    home: tuple[int, str],
    away: tuple[int, str],
    home_goals,
    away_goals,
    *,
    league: int = FOOTBALL_LEAGUE,
    season: int = 2025,
    status: str = "FT",
    fetched_at: str | None = None,
    source: str = FOOTBALL_SOURCE,
    canonical_home: str | None = "__auto__",
    canonical_away: str | None = "__auto__",
    raw_json: object = "__auto__",
    target_score: dict | None = None,
) -> dict:
    if canonical_home == "__auto__":
        canonical_home = _football_canonical(home[1], league)
    if canonical_away == "__auto__":
        canonical_away = _football_canonical(away[1], league)
    if fetched_at is None:
        from datetime import datetime, timedelta, timezone

        kickoff = datetime.fromisoformat(date.replace("Z", "+00:00"))
        fetched_at = (kickoff + timedelta(hours=2)).astimezone(timezone.utc).isoformat()
    if raw_json == "__auto__":
        raw_json = {
            "fixture": {
                "id": fixture_id,
                "date": date,
                "status": {"short": status},
            },
            "league": {"id": league, "season": season},
            "teams": {
                "home": {"id": home[0], "name": home[1].title()},
                "away": {"id": away[0], "name": away[1].title()},
            },
            "goals": {"home": home_goals, "away": away_goals},
            "score": {
                "fulltime": target_score
                if target_score is not None
                else {"home": home_goals, "away": away_goals}
            },
            "source": source,
        }
    return {
        "fixture_id": fixture_id,
        "source": source,
        "league_id": league,
        "season": season,
        "kickoff_at": date,
        "status_short": status,
        "home_team_id": home[0],
        "away_team_id": away[0],
        "canonical_home_id": canonical_home,
        "canonical_away_id": canonical_away,
        "home_team": home[1].title(),
        "away_team": away[1].title(),
        "home_goals": home_goals,
        "away_goals": away_goals,
        "raw_json": raw_json,
        "fetched_at": fetched_at,
    }


def _basketball_raw_row(
    game_id: int,
    date: str,
    home: tuple[int, str],
    away: tuple[int, str],
    home_points,
    away_points,
    *,
    league: int = BASKETBALL_LEAGUE,
    season: int = 2025,
    status: str = "FT",
    fetched_at: str | None = None,
    source: str = BASKETBALL_SOURCE,
) -> dict:
    if fetched_at is None:
        from datetime import datetime, timedelta, timezone

        kickoff = datetime.fromisoformat(date.replace("Z", "+00:00"))
        fetched_at = (kickoff + timedelta(hours=2)).astimezone(timezone.utc).isoformat()
    return {
        "game_id": game_id,
        "source": source,
        "league_id": league,
        "season": season,
        "game_date": date,
        "status_short": status,
        "home_team_id": home[0],
        "away_team_id": away[0],
        "home_team": home[1],
        "away_team": away[1],
        "home_points": home_points,
        "away_points": away_points,
        "raw_json": {
            "id": game_id,
            "date": date,
            "status": {"short": status},
            "league": {"id": league, "season": season},
            "teams": {
                "home": {"id": home[0], "name": home[1]},
                "away": {"id": away[0], "name": away[1]},
            },
            "scores": {
                "home": {"total": home_points},
                "away": {"total": away_points},
            },
            "source": source,
            **(
                {
                    "provider_provenance": {
                        "provider": source,
                        "provider_team_ids": {"home": home[0], "away": away[0]},
                    }
                }
                if source == "espn_nba"
                else {}
            ),
        },
        "fetched_at": fetched_at,
    }


def _basketball_identity_rows() -> list[dict]:
    return [
        {
            "sport": "basketball",
            "canonical_id": f"basketball_team_{BASKETBALL_LEAGUE}_{team_id}",
            "provider": BASKETBALL_SOURCE,
            "provider_team_id": str(team_id),
            "normalized_name": name.lower(),
            "display_name": name,
            "league_id": BASKETBALL_LEAGUE,
        }
        for team_id, name in BASKETBALL_TEAMS
    ]


def _football_identity_rows(rows=None) -> list[dict]:
    entries = {}

    def _add(provider, team_id, canonical, name=None, league=FOOTBALL_LEAGUE):
        if not team_id or not canonical:
            return
        provider_key = str(provider).strip().lower()
        team_key = str(team_id).strip()
        if not provider_key or not team_key:
            return
        entries[(provider_key, team_key)] = {
            "sport": "football",
            "canonical_id": str(canonical),
            "provider": provider_key,
            "provider_team_id": team_key,
            "normalized_name": (name or team_key).lower(),
            "display_name": name or team_key,
            "league_id": league,
        }

    for team_id, name in FOOTBALL_TEAMS:
        _add(
            FOOTBALL_SOURCE,
            team_id,
            _football_canonical(name),
            name.title(),
        )
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        provider = row.get("source") or FOOTBALL_SOURCE
        for side in ("home", "away"):
            _add(
                provider,
                row.get(f"{side}_team_id"),
                row.get(f"canonical_{side}_id"),
                row.get(f"{side}_team"),
                row.get("league_id") or FOOTBALL_LEAGUE,
            )
    return list(entries.values())


def _football_history_rows() -> list[dict]:
    a, b, c, d = FOOTBALL_TEAMS
    schedule = [
        [(a, b, 2, 1), (c, d, 1, 0)],
        [(a, c, 1, 1), (b, d, 2, 0)],
        [(a, d, 3, 1), (b, c, 0, 2)],
        [(b, a, 1, 0), (d, c, 2, 1)],
        [(c, a, 0, 1), (d, b, 1, 1)],
    ]
    rows = []
    fixture_id = 1000
    for day_index, day_matches in enumerate(schedule, start=1):
        date = f"2025-01-{day_index:02d}T15:00:00+00:00"
        for home, away, home_goals, away_goals in day_matches:
            fixture_id += 1
            rows.append(
                _football_raw_row(
                    fixture_id, date, home, away, home_goals, away_goals
                )
            )
    return rows


def _football_full_rows() -> list[dict]:
    a, b, c, d = FOOTBALL_TEAMS
    rows = _football_history_rows()
    rows.extend(
        [
            _football_raw_row(2001, "2025-01-06T15:00:00+00:00", a, b, 2, 0),
            _football_raw_row(2002, "2025-01-07T15:00:00+00:00", c, d, 1, 2),
            _football_raw_row(2003, "2025-01-08T15:00:00+00:00", a, c, 0, 0),
        ]
    )
    return rows


def _basketball_full_rows() -> list[dict]:
    a, b, c, d = BASKETBALL_TEAMS
    schedule = [
        [(a, b, 112, 105), (c, d, 100, 98)],
        [(a, c, 108, 101), (b, d, 115, 110)],
        [(a, d, 119, 104), (b, c, 99, 102)],
        [(b, a, 106, 111), (d, c, 97, 103)],
        [(c, a, 95, 109), (d, b, 112, 108)],
    ]
    rows = []
    game_id = 5000
    for day_index, day_games in enumerate(schedule, start=1):
        date = f"2025-01-{day_index:02d}T23:00:00+00:00"
        for home, away, home_points, away_points in day_games:
            game_id += 1
            rows.append(
                _basketball_raw_row(
                    game_id, date, home, away, home_points, away_points
                )
            )
    rows.extend(
        [
            _basketball_raw_row(6001, "2025-01-06T23:00:00+00:00", a, b, 114, 107),
            _basketball_raw_row(6002, "2025-01-07T23:00:00+00:00", c, d, 101, 99),
            _basketball_raw_row(6003, "2025-01-08T23:00:00+00:00", a, c, 110, 104),
        ]
    )
    return rows


def _export_football(rows=None, **kwargs):
    effective_rows = _football_full_rows() if rows is None else rows
    if "identity_rows" in kwargs:
        identity_rows = kwargs.pop("identity_rows")
    else:
        identity_rows = _football_identity_rows(effective_rows)
    return pipeline.build_dataset_export(
        "football",
        effective_rows,
        identity_rows,
        kwargs.pop("artifact_rows", []),
        exported_at=kwargs.pop("exported_at", "2026-12-17T00:00:00+00:00"),
        **kwargs,
    )


def _export_basketball(rows=None, **kwargs):
    return pipeline.build_dataset_export(
        "basketball",
        _basketball_full_rows() if rows is None else rows,
        kwargs.pop("identity_rows", _basketball_identity_rows()),
        kwargs.pop("artifact_rows", []),
        exported_at=kwargs.pop("exported_at", "2026-12-17T00:00:00+00:00"),
        **kwargs,
    )


def _football_artifact() -> dict:
    params = {
        "kind": mt.FOOTBALL_ARTIFACT_KIND,
        "training_target": "regulation",
        "target_policy_version": historical_target_policy.TARGET_POLICY_VERSION,
        "model_eligibility_policy_version": fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION,
        "league_home_goals": 1.4,
        "league_away_goals": 1.1,
        "attack": {
            _football_canonical(slug): value
            for slug, value in (
                ("alpha", 1.1), ("bravo", 0.9), ("charlie", 1.0), ("delta", 1.05)
            )
        },
        "defence": {
            _football_canonical(slug): value
            for slug, value in (
                ("alpha", 0.95), ("bravo", 1.05), ("charlie", 1.0), ("delta", 0.98)
            )
        },
        "team_matches": {
            _football_canonical(slug): 10 for _, slug in FOOTBALL_TEAMS
        },
        "competitions": {
            str(FOOTBALL_LEAGUE): {
                "rows": 100,
                "teams": 4,
                "median_matches_per_team": 10,
                "eligible": True,
            }
        },
    }
    return {
        "version": "football-candidate-test",
        "sport": "football",
        "status": "candidate",
        "training_cutoff": "2025-01-01T00:00:00+00:00",
        "dataset_fingerprint": "candidate-football-fingerprint",
        "feature_version": config.FEATURE_VERSION,
        "params": params,
    }


# ---------------------------------------------------------------------------
# Timestamp validation
# ---------------------------------------------------------------------------


def test_missing_malformed_and_timezone_naive_timestamps_are_rejected():
    base = _football_raw_row(
        7001, "2025-01-10T15:00:00+00:00", FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1], 1, 0
    )
    rows = []
    missing_fetched = copy.deepcopy(base)
    missing_fetched["fixture_id"] = 7002
    missing_fetched["fetched_at"] = None
    rows.append(missing_fetched)

    malformed = copy.deepcopy(base)
    malformed["fixture_id"] = 7003
    malformed["fetched_at"] = "not-a-timestamp"
    rows.append(malformed)

    naive_fetched = copy.deepcopy(base)
    naive_fetched["fixture_id"] = 7004
    naive_fetched["fetched_at"] = "2025-01-10T17:00:00"
    rows.append(naive_fetched)

    naive_kickoff = copy.deepcopy(base)
    naive_kickoff["fixture_id"] = 7005
    naive_kickoff["kickoff_at"] = "2025-01-10T15:00:00"
    rows.append(naive_kickoff)

    payload = _export_football(rows)
    report = pipeline.build_quality_report(payload, candidate_training_cutoff=DEFAULT_CUTOFF)
    assert payload["counts"]["records"] == 0
    assert payload["counts"]["excluded_records"] == 4
    assert report["exclusion_reasons"][pipeline.REASON_MISSING_AVAILABILITY] == 1
    assert report["exclusion_reasons"][pipeline.REASON_INVALID_AVAILABILITY] == 2
    assert report["exclusion_reasons"][pipeline.REASON_INVALID_KICKOFF] == 1
    assert report["missing_timestamps"]["availability"] == 1
    assert report["invalid_timestamps"]["availability"] == 2
    assert report["invalid_timestamps"]["kickoff"] == 1
    # Rejected rows are preserved for audit, not deleted.
    assert all(entry["record"].get("fixture_id") for entry in payload["excluded_records"])


def test_timezone_aware_availability_is_normalized_to_utc():
    row = _football_raw_row(
        7101,
        "2025-01-10T15:00:00Z",
        FOOTBALL_TEAMS[0],
        FOOTBALL_TEAMS[1],
        2,
        1,
        fetched_at="2025-01-10T18:00:00+02:00",
    )
    payload = _export_football([row])
    record = payload["records"][0]
    assert record["kickoff_at"] == "2025-01-10T15:00:00+00:00"
    assert record["fetched_at"] == "2025-01-10T16:00:00+00:00"
    assert payload["excluded_records"] == []


# ---------------------------------------------------------------------------
# Point-in-time availability and ordering
# ---------------------------------------------------------------------------


def test_result_fetched_after_evaluation_kickoff_is_excluded_from_features():
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    prior = _football_raw_row(
        7201,
        "2025-01-01T15:00:00+00:00",
        a,
        b,
        1,
        0,
        fetched_at="2025-01-02T15:00:00+00:00",  # after Jan 2 evaluation kickoff
    )
    evaluation = _football_raw_row(
        7202,
        "2025-01-02T15:00:00+00:00",
        a,
        b,
        2,
        0,
        fetched_at="2025-01-02T17:00:00+00:00",
    )
    late = pipeline.build_dataset_export(
        "football",
        [prior, evaluation],
        _football_identity_rows([prior, evaluation]),
        [],
        exported_at="2026-12-17T00:00:00+00:00",
    )
    late_report = pipeline.build_quality_report(late, candidate_training_cutoff=DEFAULT_CUTOFF)
    assert late_report["point_in_time_availability_exclusions"]["history_row_exclusions"] == 1
    assert late_report["point_in_time_availability_exclusions"]["events_with_excluded_history"] == 1

    early_prior = copy.deepcopy(prior)
    early_prior["fetched_at"] = "2025-01-02T14:00:00+00:00"
    early = pipeline.build_dataset_export(
        "football",
        [early_prior, evaluation],
        _football_identity_rows([early_prior, evaluation]),
        [],
        exported_at="2026-12-17T00:00:00+00:00",
    )
    early_report = pipeline.build_quality_report(early, candidate_training_cutoff=DEFAULT_CUTOFF)
    assert early_report["point_in_time_availability_exclusions"]["history_row_exclusions"] == 0

    # The comparator adapter carries the availability timestamp and the
    # comparator filters the unavailable prior row out of feature history.
    adapter_rows = pipeline.comparator_rows(
        "football", late, test_only_allow_unverified_dataset=True
    )
    event = {
        "competition": str(FOOTBALL_LEAGUE),
        "kickoff_dt": __import__("time_utils").parse_utc_datetime(
            evaluation["kickoff_at"]
        ),
    }
    # Neither the late prior result nor the event's own post-kickoff fetch is
    # available at the event cutoff.
    available = br._available_history_rows(adapter_rows, event)
    assert available == []

    early_rows = pipeline.comparator_rows(
        "football", early, test_only_allow_unverified_dataset=True
    )
    available_early = br._available_history_rows(early_rows, event)
    assert len(available_early) == 1
    assert available_early[0]["fixture"]["id"] == prior["fixture_id"]


def test_same_day_event_ordering_uses_strict_kickoff_and_availability():
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    early = _football_raw_row(
        7301,
        "2025-01-05T15:00:00+00:00",
        a,
        b,
        1,
        0,
        fetched_at="2025-01-05T16:00:00+00:00",
    )
    later = _football_raw_row(
        7302,
        "2025-01-05T18:00:00+00:00",
        b,
        a,
        0,
        0,
        fetched_at="2025-01-05T19:00:00+00:00",
    )
    payload = pipeline.build_dataset_export(
        "football",
        [later, early],
        _football_identity_rows([later, early]),
        [],
        exported_at="2026-12-17T00:00:00+00:00",
    )
    report = pipeline.build_quality_report(payload, candidate_training_cutoff=DEFAULT_CUTOFF)
    # The 15:00 result was fetched at 16:00, before the 18:00 kickoff.
    assert report["point_in_time_availability_exclusions"]["history_row_exclusions"] == 0
    assert list(payload["records"][0]["event_key"].split("|")[2:3]) == [
        "2025-01-05T15:00:00+00:00"
    ]
    assert payload["records"][0]["kickoff_at"] < payload["records"][1]["kickoff_at"]

    # If fetched after the later kickoff, it cannot serve as later history.
    early_late_fetch = copy.deepcopy(early)
    early_late_fetch["fetched_at"] = "2025-01-05T18:00:00+00:00"
    payload2 = pipeline.build_dataset_export(
        "football",
        [early_late_fetch, later],
        _football_identity_rows([early_late_fetch, later]),
        [],
        exported_at="2026-12-17T00:00:00+00:00",
    )
    report2 = pipeline.build_quality_report(payload2, candidate_training_cutoff=DEFAULT_CUTOFF)
    # Equality is not "before", so the same-time availability is excluded.
    assert report2["point_in_time_availability_exclusions"]["history_row_exclusions"] == 1


def test_competition_isolation_prevents_cross_league_history():
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    rows = []
    for day in range(1, 7):
        rows.append(
            _football_raw_row(
                7400 + day,
                f"2025-01-{day:02d}T15:00:00+00:00",
                a,
                b,
                1,
                0,
                league=40,
                canonical_home=_football_canonical("alpha"),
                canonical_away=_football_canonical("bravo"),
            )
        )
    rows.append(
        _football_raw_row(
            7500,
            "2025-01-07T15:00:00+00:00",
            a,
            b,
            2,
            0,
            league=FOOTBALL_LEAGUE,
        )
    )
    payload = _export_football(rows)
    report = pipeline.build_quality_report(
        payload, candidate_training_cutoff=DEFAULT_CUTOFF, min_prior_matches=5
    )
    assert report["insufficient_history_by_competition"]["39"] == 1
    # League 40 has six sequential events; the first five lack five prior rows.
    assert report["insufficient_history_by_competition"]["40"] == 5
    # No pair crosses the competition boundary.
    assert report["point_in_time_availability_exclusions"]["by_competition"]["39"][
        "history_row_exclusions"
    ] == 0


# ---------------------------------------------------------------------------
# Identity, target and duplicate integrity
# ---------------------------------------------------------------------------


def test_unresolved_canonical_identities_are_excluded_for_both_sports():
    football = _football_raw_row(
        7601,
        "2025-01-10T15:00:00+00:00",
        FOOTBALL_TEAMS[0],
        FOOTBALL_TEAMS[1],
        1,
        0,
        canonical_home=None,
        canonical_away=None,
    )
    football_payload = _export_football([football], identity_rows=[])
    assert football_payload["records"] == []
    assert football_payload["excluded_records"][0]["reason"] == pipeline.REASON_UNRESOLVED_CANONICAL

    basketball = _basketball_raw_row(
        7602, "2025-01-10T23:00:00+00:00", BASKETBALL_TEAMS[0], BASKETBALL_TEAMS[1], 100, 99
    )
    no_identity = _export_basketball([basketball], identity_rows=[])
    assert no_identity["records"] == []
    assert no_identity["excluded_records"][0]["reason"] == pipeline.REASON_UNRESOLVED_CANONICAL
    with_identity = _export_basketball([basketball], identity_rows=_basketball_identity_rows())
    assert len(with_identity["records"]) == 1
    assert with_identity["records"][0]["canonical_home_id"].endswith("_201")


def test_ambiguous_football_regulation_target_is_excluded():
    ambiguous = _football_raw_row(
        7701,
        "2025-01-10T15:00:00+00:00",
        FOOTBALL_TEAMS[0],
        FOOTBALL_TEAMS[1],
        2,
        1,
        status="AET",
        target_score={"home": None, "away": None},
    )
    payload = _export_football([ambiguous])
    assert payload["records"] == []
    assert payload["excluded_records"][0]["reason"] == pipeline.REASON_AMBIGUOUS_TARGET
    report = pipeline.build_quality_report(payload, candidate_training_cutoff=DEFAULT_CUTOFF)
    assert report["ambiguous_or_missing_targets"] == 1

    explicit = _football_raw_row(
        7702,
        "2025-01-10T15:00:00+00:00",
        FOOTBALL_TEAMS[0],
        FOOTBALL_TEAMS[1],
        2,
        1,
        status="AET",
        target_score={"home": 1, "away": 0},
    )
    explicit_payload = _export_football([explicit])
    assert len(explicit_payload["records"]) == 1
    assert explicit_payload["records"][0]["targets"]["match_result"] == "home_win"


def test_duplicate_event_candidates_are_reported_and_excluded():
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    first = _football_raw_row(
        7801, "2025-01-10T15:00:00+00:00", a, b, 1, 0, source="source_a"
    )
    second = _football_raw_row(
        9801, "2025-01-10T15:00:00+00:00", a, b, 2, 1, source="source_b"
    )
    payload = _export_football([first, second])
    assert payload["records"] == []
    assert {entry["reason"] for entry in payload["excluded_records"]} == {
        pipeline.REASON_DUPLICATE_EVENT
    }
    report = pipeline.build_quality_report(payload, candidate_training_cutoff=DEFAULT_CUTOFF)
    assert report["duplicate_candidates"] == 2
    assert report["duplicate_event_groups"] == 1


def test_missing_raw_payload_is_excluded_and_counted():
    row = _football_raw_row(
        7901, "2025-01-10T15:00:00+00:00", FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1], 1, 0
    )
    row["raw_json"] = None
    payload = _export_football([row])
    report = pipeline.build_quality_report(payload, candidate_training_cutoff=DEFAULT_CUTOFF)
    assert payload["records"] == []
    assert payload["excluded_records"][0]["reason"] == pipeline.REASON_MISSING_RAW_PAYLOAD
    assert report["missing_raw_payloads"] == 1


# ---------------------------------------------------------------------------
# Import validation, checksums and deterministic fingerprints
# ---------------------------------------------------------------------------


def test_import_rejects_checksum_mismatch_corruption_and_incomplete_schema():
    payload = _export_football()
    pipeline.validate_dataset(payload)

    tampered = copy.deepcopy(payload)
    tampered["records"][0]["raw_json"]["fixture"]["status"]["short"] = "FT"
    tampered["records"][0]["home_score"] = 99
    with pytest.raises(pipeline.DatasetValidationError, match="CHECKSUM_MISMATCH"):
        pipeline.validate_dataset(tampered)

    # Even if the checksum is recomputed, the dataset fingerprint catches edits.
    tampered["content_checksum"] = pipeline.content_checksum(tampered)
    with pytest.raises(pipeline.DatasetValidationError, match="FINGERPRINT_MISMATCH"):
        pipeline.validate_dataset(tampered)

    missing = copy.deepcopy(payload)
    del missing["records"][0]["fetched_at"]
    missing["dataset_fingerprint"] = pipeline.dataset_fingerprint(missing)
    missing["content_checksum"] = pipeline.content_checksum(missing)
    with pytest.raises(pipeline.DatasetValidationError, match="missing required field"):
        pipeline.validate_dataset(missing)

    corrupted = copy.deepcopy(payload)
    corrupted["counts"]["records"] = 999
    with pytest.raises(pipeline.DatasetValidationError, match="CHECKSUM_MISMATCH"):
        pipeline.validate_dataset(corrupted)


def test_export_and_authenticated_verification_round_trip_and_fingerprints(tmp_path):
    first = _export_football(exported_at="2026-12-17T00:00:00+00:00")
    reordered = _export_football(
        list(reversed(_football_full_rows())),
        exported_at="2026-12-18T00:00:00+00:00",
        database_identity={"role": "football_audit_ro"},
    )
    assert first["dataset_fingerprint"] == reordered["dataset_fingerprint"]
    assert first["records"] == reordered["records"]

    path = tmp_path / "football.json"
    pipeline.write_dataset_file(first, path)
    verified = pipeline.verify_dataset_file(path)
    assert verified == first
    # The old name stays as a compatibility alias and still only verifies.
    assert pipeline.import_dataset_file(path) == first
    report = pipeline.build_quality_report(
        verified, candidate_training_cutoff=DEFAULT_CUTOFF
    )
    assert report["dataset_sha256_fingerprint"] == first["dataset_fingerprint"]
    assert report["export_timestamp"] == "2026-12-17T00:00:00+00:00"
    assert report["source_database_identity"]["verification_status"] == "UNVERIFIED"
    assert "project_id" not in report["source_database_identity"]

    # Any changed record changes the fingerprint deterministically.
    changed_rows = _football_full_rows()
    changed_rows[0]["home_goals"] = 7
    changed = _export_football(changed_rows)
    assert changed["dataset_fingerprint"] != first["dataset_fingerprint"]


def _fake_export_connection(
    metadata=None,
    rows=None,
    identity_rows=None,
    *,
    transaction_read_only="on",
    default_transaction_read_only="on",
    privilege_violations=(),
    read_only_error=None,
    statement_errors=None,
    rollback_error=None,
):
    default_metadata = (
        "neondb",
        "football_audit_ro",
        "10.0.0.1",
        "dark-hall-82163232",
        "br-long-mountain-b5zwly7k",
        "ep-test-endpoint",
    )
    metadata = default_metadata if metadata is None else metadata
    rows = _football_full_rows() if rows is None else rows
    if identity_rows is None:
        identity_rows = _football_identity_rows(rows)

    violations = list(privilege_violations)
    errors = dict(statement_errors or {})

    class FakeCursor:
        def __init__(self, connection):
            self.connection = connection
            self._rows = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params=()):
            self.connection.executed.append((sql.strip(), tuple(params)))
            for marker, error in errors.items():
                if marker in sql:
                    raise error
            if sql.strip().startswith("SET TRANSACTION READ ONLY"):
                self._rows = []
            elif "transaction_read_only" in sql and "current_database()" not in sql:
                self._rows = [
                    (transaction_read_only, default_transaction_read_only)
                ]
            elif "has_table_privilege" in sql:
                self._rows = [(violation,) for violation in violations]
            elif "current_database()" in sql and "current_setting" in sql:
                self._rows = [metadata]
            elif "historical_fixtures" in sql:
                self._rows = [
                    tuple(row.get(field) for field in pipeline._FOOTBALL_FIELDS)
                    for row in rows
                ]
            elif "team_identities" in sql:
                self._rows = [
                    tuple(row.get(field) for field in pipeline._IDENTITY_FIELDS)
                    for row in identity_rows
                ]
            else:
                self._rows = []

        def fetchall(self):
            return list(self._rows)

    class FakeConnection:
        def __init__(self):
            self.executed = []
            self._read_only = False
            self.read_only_attempts = 0
            self.rollback_called = False
            self.commit_called = False
            self.closed = False

        def close(self):
            self.closed = True

        @property
        def read_only(self):
            return self._read_only

        @read_only.setter
        def read_only(self, value):
            self.read_only_attempts += 1
            if read_only_error is not None:
                raise read_only_error
            self._read_only = bool(value)

        def cursor(self):
            return FakeCursor(self)

        def rollback(self):
            self.rollback_called = True
            if rollback_error is not None:
                raise rollback_error

        def commit(self):
            self.commit_called = True

    return FakeConnection()


def test_mocked_exporter_uses_read_only_transaction_and_never_commits():
    connection = _fake_export_connection()
    payload = pipeline.export_from_connection("football", connection)
    assert connection.read_only is True
    assert connection.read_only_attempts == 1
    assert connection.rollback_called is True
    assert connection.commit_called is False
    statements = [sql for sql, _ in connection.executed]
    assert statements[0] == "SET TRANSACTION READ ONLY"
    read_only_index = next(
        index for index, sql in enumerate(statements) if "transaction_read_only" in sql
    )
    identity_index = next(
        index for index, sql in enumerate(statements) if "inet_server_addr()" in sql
    )
    data_index = next(
        index for index, sql in enumerate(statements)
        if "FROM public.historical_fixtures" in sql
    )
    assert read_only_index < identity_index < data_index
    # SELECT and read-only setup only; no write statement is ever issued.
    # The privilege probe mentions write privilege names as literals, but it is
    # a read-only SELECT. Nothing may start with a write or role statement.
    write_prefixes = (
        "INSERT", "UPDATE", "DELETE", "TRUNCATE", "CREATE", "DROP",
        "ALTER", "GRANT", "REVOKE", "SET ROLE",
    )
    for sql, _ in connection.executed:
        assert (
            sql.startswith("SELECT")
            or sql.startswith("WITH")
            or sql == "SET TRANSACTION READ ONLY"
        )
        assert not sql.upper().startswith(write_prefixes)
    identity = payload["source_database"]
    assert identity["project_id"] == "dark-hall-82163232"
    assert identity["branch_id"] == "br-long-mountain-b5zwly7k"
    assert identity["database"] == "neondb"
    assert identity["role"] == "football_audit_ro"
    assert identity["verification_status"] == "VERIFIED"
    assert identity["verification_method"] == "server_metadata"
    serialized = json.dumps(payload, sort_keys=True)
    assert "postgresql://" not in serialized
    assert "password" not in serialized.lower()


def test_mocked_exporter_rejects_wrong_database():
    metadata = (
        "wrong_database",
        "football_audit_ro",
        "10.0.0.1",
        "dark-hall-82163232",
        "br-long-mountain-b5zwly7k",
        "ep-test-endpoint",
    )
    connection = _fake_export_connection(metadata=metadata)
    with pytest.raises(pipeline.DatasetValidationError, match="does not match required database"):
        pipeline.export_from_connection("football", connection)


def test_mocked_exporter_rejects_wrong_role():
    metadata = (
        "neondb",
        "neondb_owner",
        "10.0.0.1",
        "dark-hall-82163232",
        "br-long-mountain-b5zwly7k",
        "ep-test-endpoint",
    )
    connection = _fake_export_connection(metadata=metadata)
    with pytest.raises(pipeline.DatasetValidationError, match="read-only role"):
        pipeline.export_from_connection("football", connection)


def test_mocked_exporter_rejects_wrong_project_or_branch():
    wrong_project = (
        "neondb",
        "football_audit_ro",
        "10.0.0.1",
        "other-project-12345",
        "br-long-mountain-b5zwly7k",
        "ep-test-endpoint",
    )
    with pytest.raises(pipeline.DatasetValidationError, match="project identity"):
        pipeline.export_from_connection(
            "football", _fake_export_connection(metadata=wrong_project)
        )
    wrong_branch = (
        "neondb",
        "football_audit_ro",
        "10.0.0.1",
        "dark-hall-82163232",
        "br-other-branch-999",
        "ep-test-endpoint",
    )
    with pytest.raises(pipeline.DatasetValidationError, match="branch identity"):
        pipeline.export_from_connection(
            "football", _fake_export_connection(metadata=wrong_branch)
        )


def test_mocked_exporter_rejects_missing_or_unverifiable_identity():
    unverifiable = (
        "neondb",
        "football_audit_ro",
        "10.0.0.1",
        "",
        "",
        "ep-test-endpoint",
    )
    with pytest.raises(pipeline.DatasetValidationError, match="could not be verified"):
        pipeline.export_from_connection(
            "football", _fake_export_connection(metadata=unverifiable)
        )
    malformed = ("neondb", "football_audit_ro")
    with pytest.raises(pipeline.DatasetValidationError, match="metadata could not be read"):
        pipeline.export_from_connection(
            "football", _fake_export_connection(metadata=malformed)
        )


def test_mocked_driver_connection_failure_never_exposes_credentials(monkeypatch):
    import sys
    import types

    secret = "postgresql://football_audit_ro:super-secret-password@ep-x.neon.tech/neondb"

    class FailingPsycopg:
        @staticmethod
        def connect(url, autocommit=False, options=None):
            raise RuntimeError(f"connection failed for {url} options={options}")

    monkeypatch.setitem(sys.modules, "psycopg", FailingPsycopg)
    with pytest.raises(pipeline.DatasetValidationError) as excinfo:
        pipeline.export_from_dsn("football", secret)
    assert "super-secret-password" not in str(excinfo.value)
    assert "postgresql://" not in str(excinfo.value)


# ---------------------------------------------------------------------------
# Candidate cutoff and comparator integration
# ---------------------------------------------------------------------------


def test_candidate_training_cutoff_leakage_is_reported_and_equality_is_allowed():
    artifact_rows = [
        {
            "version": "football-candidate-test",
            "sport": "football",
            "status": "candidate",
            "training_cutoff": "2025-01-07T15:00:00+00:00",
            "dataset_fingerprint": "candidate-football-fingerprint",
            "feature_version": config.FEATURE_VERSION,
            "created_at": "2026-12-01T00:00:00+00:00",
        }
    ]
    payload = _export_football(artifact_rows=artifact_rows)
    report = pipeline.build_quality_report(
        payload, candidate_version="football-candidate-test"
    )
    cutoff = report["candidate_training_cutoff_exclusions"]
    assert cutoff["status"] == "APPLIED"
    assert cutoff["candidate_training_cutoff"] == "2025-01-07T15:00:00+00:00"
    # All six predecessor rows and the Jan 6 evaluation event are before cutoff.
    assert cutoff["excluded_events"] == 11
    assert cutoff["by_competition"]["39"] == 11
    assert "2025-01-07T15:00:00+00:00" >= cutoff["candidate_training_cutoff"]
    # Jan 7 (equality) and Jan 8 remain usable.
    assert report["eligible_events_by_competition"]["39"] == 2
    assert report["final_usable_evaluation_sample_size"] == 2


def test_comparator_integration_preserves_identical_paired_cohorts_and_cutoff():
    football_payload = _export_football()
    football_rows = pipeline.comparator_rows(
        "football", football_payload, test_only_allow_unverified_dataset=True
    )
    football_report = br.reconstruct_football(
        football_rows,
        _football_artifact(),
        evaluation_cutoff="2025-01-09T00:00:00+00:00",
        window_start="2025-01-06T00:00:00+00:00",
        resamples=50,
        include_records=True,
        repository_commit="test-commit-sha",
        test_only_allow_unverified_dataset=True,
    )
    assert football_report["status"] == "EVALUATED"
    assert football_report["metrics"]["samples"] == 3
    assert football_report["metrics"]["incumbent"]["samples"] == football_report["metrics"]["samples"]
    assert football_report["metrics"]["candidate"]["samples"] == football_report["metrics"]["samples"]
    assert football_report["metrics"]["paired_log_loss"]["pairs"] == football_report["metrics"]["samples"]
    dataset_eval_keys = {
        record["event_key"]
        for record in football_payload["records"]
        if record["kickoff_at"] >= "2025-01-06T00:00:00+00:00"
    }
    paired_keys = {
        record["snapshot_id"] for record in football_report["records"]
    }
    assert paired_keys == dataset_eval_keys

    # Candidate cutoff leakage is enforced identically by the comparator.
    cutoff_artifact = _football_artifact()
    cutoff_artifact["training_cutoff"] = "2025-01-07T15:00:00+00:00"
    cutoff_report = br.reconstruct_football(
        football_rows,
        cutoff_artifact,
        evaluation_cutoff="2025-01-09T00:00:00+00:00",
        window_start="2025-01-06T00:00:00+00:00",
        resamples=50,
        repository_commit="test-commit-sha",
        test_only_allow_unverified_dataset=True,
    )
    assert cutoff_report["provenance"]["exclusion_reasons"].get(
        "BEFORE_CANDIDATE_TRAINING_CUTOFF"
    ) == 1
    assert cutoff_report["metrics"]["samples"] == 2
    assert cutoff_report["coverage"]["eligible_events"] == 2

    # Basketball adapter also feeds the comparator with identical paired cohorts.
    basketball_payload = _export_basketball()
    basketball_rows = pipeline.comparator_rows(
        "basketball", basketball_payload, test_only_allow_unverified_dataset=True
    )
    basketball_artifact = {
        "version": "basketball-candidate-test",
        "sport": "basketball",
        "status": "candidate",
        "training_cutoff": "2025-01-01T00:00:00+00:00",
        "dataset_fingerprint": "candidate-basketball-fingerprint",
        "feature_version": config.FEATURE_VERSION,
        "params": {
            "kind": mt.BASKETBALL_ARTIFACT_KIND,
            "training_target": "final",
            "model_eligibility_policy_version": fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION,
            "league_average_points": 110.0,
            "home_edge": 3.0,
            "margin_std_dev": 12.0,
            "offence": {str(team_id): 1.0 for team_id, _ in BASKETBALL_TEAMS},
            "defence": {str(team_id): 1.0 for team_id, _ in BASKETBALL_TEAMS},
            "team_matches": {str(team_id): 10 for team_id, _ in BASKETBALL_TEAMS},
        },
    }
    basketball_report = br.reconstruct_basketball(
        basketball_rows,
        basketball_artifact,
        evaluation_cutoff="2025-01-09T00:00:00+00:00",
        window_start="2025-01-06T00:00:00+00:00",
        resamples=50,
        repository_commit="test-commit-sha",
        test_only_allow_unverified_dataset=True,
    )
    assert basketball_report["status"] == "EVALUATED"
    assert basketball_report["metrics"]["samples"] == 3
    assert basketball_report["metrics"]["candidate"]["samples"] == 3
    assert basketball_report["metrics"]["incumbent"]["samples"] == 3
    assert basketball_report["metrics"]["paired_log_loss"]["pairs"] == 3


def test_quality_report_matches_required_fields_for_both_sports():
    football = pipeline.build_quality_report(
        _export_football(), candidate_training_cutoff=DEFAULT_CUTOFF
    )
    basketball = pipeline.build_quality_report(
        _export_basketball(), candidate_training_cutoff=DEFAULT_CUTOFF
    )
    for report, sport in ((football, "football"), (basketball, "basketball")):
        assert report["sport"] == sport
        assert report["model_comparison_performed"] is False
        assert report["status"] == "DATASET_QUALITY_ONLY"
        for key in (
            "total_records",
            "unique_event_keys",
            "date_coverage",
            "source_distribution",
            "missing_timestamps",
            "invalid_timestamps",
            "missing_raw_payloads",
            "unresolved_canonical_identities",
            "ambiguous_or_missing_targets",
            "duplicate_candidates",
            "point_in_time_availability_exclusions",
            "candidate_training_cutoff_exclusions",
            "eligible_events_by_competition",
            "final_usable_evaluation_sample_size",
            "dataset_sha256_fingerprint",
            "export_timestamp",
            "source_database_identity",
        ):
            assert key in report
        assert len(report["dataset_sha256_fingerprint"]) == 64
        assert report["final_usable_evaluation_sample_size"] == 3
        assert report["eligible_events_by_competition"] == {
            str(FOOTBALL_LEAGUE if sport == "football" else BASKETBALL_LEAGUE): 3
        }
        assert report["source_database_identity"]["verification_status"] == "UNVERIFIED"
        assert report["source_database_identity_verification_status"] == "UNVERIFIED"


# ---------------------------------------------------------------------------
# Identity snapshot validation
# ---------------------------------------------------------------------------


def _football_identity(team_id, canonical, provider=FOOTBALL_SOURCE):
    return {
        "sport": "football",
        "canonical_id": canonical,
        "provider": provider,
        "provider_team_id": str(team_id),
        "normalized_name": "alpha",
        "display_name": "Alpha",
        "league_id": FOOTBALL_LEAGUE,
    }


def test_known_canonical_identity_is_accepted():
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    row = _football_raw_row(
        8101, "2025-01-10T15:00:00+00:00", a, b, 1, 0
    )
    payload = _export_football([row])
    assert len(payload["records"]) == 1
    assert payload["records"][0]["canonical_home_id"] == _football_canonical("alpha")


def test_unknown_stored_canonical_identity_is_rejected():
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    row = _football_raw_row(
        8102,
        "2025-01-10T15:00:00+00:00",
        a,
        b,
        1,
        0,
        canonical_home="football_team_39_not_in_snapshot",
    )
    payload = _export_football([row], identity_rows=_football_identity_rows())
    assert payload["records"] == []
    assert payload["excluded_records"][0]["reason"] == pipeline.REASON_UNKNOWN_CANONICAL
    assert payload["excluded_records"][0]["record"]["fixture_id"] == 8102


def test_conflicting_provider_mappings_are_rejected_and_not_overwritten():
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    row = _football_raw_row(
        8103, "2025-01-10T15:00:00+00:00", a, b, 1, 0
    )
    identities = _football_identity_rows([row]) + [
        _football_identity(a[0], _football_canonical("other_team"))
    ]
    payload = _export_football([row], identity_rows=identities)
    assert payload["records"] == []
    assert payload["excluded_records"][0]["reason"] == pipeline.REASON_IDENTITY_MAPPING_CONFLICT
    canonical_values = {
        entry["canonical_id"]
        for entry in payload["identity_snapshot"]
        if entry["provider_team_id"] == str(a[0])
    }
    assert canonical_values == {
        _football_canonical("alpha"),
        _football_canonical("other_team"),
    }
    report = pipeline.build_quality_report(payload, candidate_training_cutoff=DEFAULT_CUTOFF)
    assert report["identity_snapshot_conflicting_mappings"] == 1
    assert report["excluded_records"] == 1


def test_duplicate_identical_identity_mappings_are_detected():
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    row = _football_raw_row(
        8104, "2025-01-10T15:00:00+00:00", a, b, 1, 0
    )
    identities = _football_identity_rows([row]) + [
        _football_identity(a[0], _football_canonical("alpha"))
    ]
    payload = _export_football([row], identity_rows=identities)
    assert len(payload["records"]) == 1
    report = pipeline.build_quality_report(payload, candidate_training_cutoff=DEFAULT_CUTOFF)
    assert report["identity_snapshot_duplicate_mappings"] == 1
    assert report["identity_snapshot_conflicting_mappings"] == 0


def test_cross_sport_identity_mapping_collision_is_isolated():
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    football_row = _football_raw_row(
        8105, "2025-01-10T15:00:00+00:00", a, b, 1, 0
    )
    basketball_row = _football_identity(
        a[0], "basketball_team_12_collision", provider=FOOTBALL_SOURCE
    )
    basketball_row["sport"] = "basketball"
    payload = _export_football(
        [football_row],
        identity_rows=_football_identity_rows([football_row]) + [basketball_row],
    )
    assert len(payload["records"]) == 1
    assert payload["records"][0]["canonical_home_id"] == _football_canonical("alpha")
    assert all(entry["sport"] == "football" for entry in payload["identity_snapshot"])

    unresolved_row = _football_raw_row(
        8106,
        "2025-01-10T15:00:00+00:00",
        a,
        b,
        1,
        0,
        canonical_home=None,
        canonical_away=None,
    )
    basketball_only = _export_football(
        [unresolved_row], identity_rows=[basketball_row]
    )
    assert basketball_only["records"] == []
    assert basketball_only["excluded_records"][0]["reason"] == pipeline.REASON_UNRESOLVED_CANONICAL


def test_missing_identity_snapshot_entry_is_rejected():
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    row = _football_raw_row(
        8107, "2025-01-10T15:00:00+00:00", a, b, 1, 0
    )
    row["home_team_id"] = 999
    identities = [
        _football_identity(a[0], _football_canonical("alpha")),
        _football_identity(b[0], _football_canonical("bravo")),
    ]
    payload = _export_football([row], identity_rows=identities)
    assert payload["records"] == []
    assert payload["excluded_records"][0]["reason"] == pipeline.REASON_MISSING_IDENTITY_MAPPING


def test_import_rejects_record_not_verified_by_identity_snapshot():
    payload = _export_football()
    altered = copy.deepcopy(payload)
    altered["identity_snapshot"] = [
        entry
        for entry in altered["identity_snapshot"]
        if not (
            entry["provider_team_id"] == str(FOOTBALL_TEAMS[0][0])
            and entry["canonical_id"] == _football_canonical("alpha")
        )
    ]
    altered["dataset_fingerprint"] = pipeline.dataset_fingerprint(altered)
    altered["content_checksum"] = pipeline.content_checksum(altered)
    with pytest.raises(
        pipeline.DatasetValidationError, match="not verified by the identity snapshot"
    ):
        pipeline.validate_dataset(altered)


# ---------------------------------------------------------------------------
# Explicit candidate selection
# ---------------------------------------------------------------------------


def _artifact_row(version, sport="football", cutoff="2025-01-07T15:00:00+00:00"):
    return {
        "version": version,
        "sport": sport,
        "status": "candidate",
        "training_cutoff": cutoff,
        "dataset_fingerprint": f"fingerprint-{version}",
        "feature_version": config.FEATURE_VERSION,
        "created_at": "2026-12-01T00:00:00+00:00",
    }


def test_multiple_candidates_without_selection_fail_closed():
    payload = _export_football(
        artifact_rows=[
            _artifact_row("candidate-a"),
            _artifact_row("candidate-b"),
        ]
    )
    with pytest.raises(pipeline.DatasetValidationError, match="selection is missing"):
        pipeline.build_quality_report(payload)


def test_explicit_valid_candidate_version_is_selected():
    payload = _export_football(
        artifact_rows=[
            _artifact_row("candidate-a"),
            _artifact_row("candidate-b"),
        ]
    )
    report = pipeline.build_quality_report(payload, candidate_version="candidate-b")
    cutoff = report["candidate_training_cutoff_exclusions"]
    assert cutoff["candidate_version"] == "candidate-b"
    assert cutoff["candidate_training_cutoff"] == "2025-01-07T15:00:00+00:00"
    assert cutoff["selection_source"] == "candidate_version"
    assert cutoff["status"] == "APPLIED"


def test_candidate_belonging_to_wrong_sport_is_rejected():
    payload = _export_football(
        artifact_rows=[_artifact_row("basketball-candidate", sport="basketball")]
    )
    with pytest.raises(pipeline.DatasetValidationError, match="belongs to sport"):
        pipeline.build_quality_report(payload, candidate_version="basketball-candidate")


def test_missing_candidate_is_rejected():
    payload = _export_football(artifact_rows=[_artifact_row("candidate-a")])
    with pytest.raises(pipeline.DatasetValidationError, match="was not found"):
        pipeline.build_quality_report(payload, candidate_version="missing-candidate")


def test_invalid_or_naive_candidate_cutoff_is_rejected():
    for bad in (
        "2025-01-01T00:00:00",
        "not-a-timestamp",
        "",
    ):
        payload = _export_football()
        with pytest.raises(
            pipeline.DatasetValidationError, match="invalid or timezone-naive"
        ):
            pipeline.build_quality_report(payload, candidate_training_cutoff=bad)


def test_explicit_cutoff_without_candidate_version_is_allowed():
    payload = _export_football()
    report = pipeline.build_quality_report(
        payload, candidate_training_cutoff="2025-01-07T15:00:00Z"
    )
    cutoff = report["candidate_training_cutoff_exclusions"]
    assert cutoff["candidate_version"] is None
    assert cutoff["candidate_training_cutoff"] == "2025-01-07T15:00:00+00:00"
    assert cutoff["selection_source"] == "explicit_training_cutoff"
    assert cutoff["status"] == "APPLIED"


def test_candidate_selection_is_never_automatic_even_with_one_candidate():
    payload = _export_football(artifact_rows=[_artifact_row("only-candidate")])
    with pytest.raises(pipeline.DatasetValidationError, match="selection is missing"):
        pipeline.build_quality_report(payload)


# ---------------------------------------------------------------------------
# Strict availability contract for both sports
# ---------------------------------------------------------------------------


def _history_row(sport, kickoff, available_at=None, *, include_available=True):
    if sport == "football":
        row = {
            "fixture": {"id": 1, "date": kickoff, "status": {"short": "FT"}},
            "league": {"id": FOOTBALL_LEAGUE, "season": 2025},
            "teams": {
                "home": {"id": FOOTBALL_TEAMS[0][0], "name": "Alpha"},
                "away": {"id": FOOTBALL_TEAMS[1][0], "name": "Bravo"},
            },
        }
    else:
        row = {
            "id": 1,
            "date": kickoff,
            "status": {"short": "FT"},
            "league": {"id": BASKETBALL_LEAGUE, "season": 2025},
            "teams": {
                "home": {"id": BASKETBALL_TEAMS[0][0], "name": "Lakers"},
                "away": {"id": BASKETBALL_TEAMS[1][0], "name": "Celtics"},
            },
        }
    if include_available:
        row["_available_at"] = available_at
    return row


def test_strict_availability_excludes_missing_invalid_equal_and_late_rows_for_both_sports():
    import time_utils

    evaluation_kickoff = "2025-01-10T15:00:00+00:00"
    event = {
        "kickoff_dt": time_utils.parse_utc_datetime(evaluation_kickoff),
        "competition": str(FOOTBALL_LEAGUE),
    }
    for sport in ("football", "basketball"):
        prior_kickoff = "2025-01-09T15:00:00+00:00"
        cases = [
            (_history_row(sport, prior_kickoff, include_available=False), False),
            (_history_row(sport, prior_kickoff, "not-a-timestamp"), False),
            (_history_row(sport, prior_kickoff, "2025-01-09T16:00:00"), False),
            (_history_row(sport, prior_kickoff, "2025-01-10T15:00:00+00:00"), False),
            (_history_row(sport, prior_kickoff, "2025-01-10T16:00:00+00:00"), False),
            (_history_row(sport, prior_kickoff, "2025-01-09T16:00:00+00:00"), True),
            (_history_row(sport, evaluation_kickoff, "2025-01-09T16:00:00+00:00"), False),
        ]
        for row, expected in cases:
            result = br._available_history_rows([row], event, strict=True)
            assert (len(result) == 1) is expected, (sport, row, result)

        legacy = _history_row(sport, prior_kickoff, include_available=False)
        assert br._available_history_rows([legacy], event) == [legacy]
        assert br._available_history_rows([legacy], event, strict=True) == []


def test_pipeline_backed_rows_cannot_bypass_strict_availability():
    football_payload = _export_football()
    football_rows = pipeline.comparator_rows(
        "football", football_payload, test_only_allow_unverified_dataset=True
    )
    assert all(row.get("_requires_availability") is True for row in football_rows)
    artifact = _football_artifact()
    artifact["training_cutoff"] = DEFAULT_CUTOFF
    with pytest.raises(ValueError, match="require strict point-in-time availability"):
        br.reconstruct_football(
            football_rows,
            artifact,
            evaluation_cutoff="2025-01-09T00:00:00+00:00",
            window_start="2025-01-06T00:00:00+00:00",
            resamples=50,
            repository_commit="test-commit-sha",
            strict_availability=False,
            test_only_allow_unverified_dataset=True,
        )
    report = br.reconstruct_football(
        football_rows,
        artifact,
        evaluation_cutoff="2025-01-09T00:00:00+00:00",
        window_start="2025-01-06T00:00:00+00:00",
        resamples=50,
        repository_commit="test-commit-sha",
        test_only_allow_unverified_dataset=True,
    )
    assert report["provenance"]["availability_contract"]["strict"] is True
    assert report["provenance"]["availability_contract"]["pipeline_backed"] is True

    basketball_payload = _export_basketball()
    basketball_rows = pipeline.comparator_rows(
        "basketball", basketball_payload, test_only_allow_unverified_dataset=True
    )
    assert all(row.get("_requires_availability") is True for row in basketball_rows)
    assert all("_available_at" in row for row in basketball_rows)
    assert br._available_history_rows(
        basketball_rows, {"kickoff_dt": None, "competition": str(BASKETBALL_LEAGUE)}, strict=True
    ) == []


# ---------------------------------------------------------------------------
# Candidate artifact status (Finding 1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    ["active", "archived", "rejected", "candidate-pending", "unknown", "", None],
)
def test_non_candidate_artifact_status_is_rejected(status):
    artifact = _artifact_row("status-candidate")
    if status is None:
        del artifact["status"]
    else:
        artifact["status"] = status
    payload = _export_football(artifact_rows=[artifact])
    with pytest.raises(
        pipeline.DatasetValidationError,
        match=r"has status .*only artifacts with status 'candidate' may be selected",
    ):
        pipeline.build_quality_report(payload, candidate_version="status-candidate")


def test_valid_candidate_artifact_status_is_accepted():
    payload = _export_football(artifact_rows=[_artifact_row("valid-candidate")])
    report = pipeline.build_quality_report(payload, candidate_version="valid-candidate")
    cutoff = report["candidate_training_cutoff_exclusions"]
    assert cutoff["candidate_version"] == "valid-candidate"
    assert cutoff["status"] == "APPLIED"


def test_duplicate_candidate_version_selection_remains_fail_closed():
    payload = _export_football(
        artifact_rows=[
            _artifact_row("duplicate-candidate"),
            _artifact_row("duplicate-candidate"),
        ]
    )
    with pytest.raises(pipeline.DatasetValidationError, match="appears more than once"):
        pipeline.build_quality_report(payload, candidate_version="duplicate-candidate")


# ---------------------------------------------------------------------------
# Verified source identity gate for production comparison (Finding 2)
# ---------------------------------------------------------------------------


def _verified_football_export():
    return _export_football(database_identity=VERIFIED_DATABASE_IDENTITY)


def _reconstruct_football_with(rows, **kwargs):
    artifact = _football_artifact()
    return br.reconstruct_football(
        rows,
        artifact,
        evaluation_cutoff=kwargs.pop("evaluation_cutoff", "2025-01-09T00:00:00+00:00"),
        window_start=kwargs.pop("window_start", "2025-01-06T00:00:00+00:00"),
        resamples=kwargs.pop("resamples", 50),
        repository_commit=kwargs.pop("repository_commit", "test-commit-sha"),
        **kwargs,
    )


def test_verified_production_dataset_is_accepted_by_comparator():
    payload = _verified_football_export()
    assert payload["source_database"]["verification_status"] == "VERIFIED"
    assert pipeline.dataset_identity_verified(payload) is True
    rows = pipeline.comparator_rows("football", payload)
    assert all(row["_dataset_identity_verified"] is True for row in rows)
    assert all(
        row["_dataset_identity_verification_status"] == "VERIFIED" for row in rows
    )
    assert all(row["_dataset_test_only_allowance"] is False for row in rows)
    report = _reconstruct_football_with(rows)
    assert report["status"] == "EVALUATED"
    verification = report["provenance"]["dataset_identity_verification"]
    assert verification["status"] == "VERIFIED"
    assert verification["verified"] is True
    assert verification["test_only_allowance"] is False


def test_unverified_dataset_is_rejected_by_default_for_production_comparison():
    payload = _export_football()
    assert payload["source_database"]["verification_status"] == "UNVERIFIED"
    assert pipeline.dataset_identity_verified(payload) is False
    with pytest.raises(pipeline.DatasetValidationError, match="not VERIFIED"):
        pipeline.comparator_rows("football", payload)


def test_missing_verification_metadata_is_rejected():
    payload = _verified_football_export()
    del payload["source_database"]["verification_status"]
    payload["dataset_fingerprint"] = pipeline.dataset_fingerprint(payload)
    payload["content_checksum"] = pipeline.content_checksum(payload)
    assert pipeline.dataset_identity_verified(payload) is False
    with pytest.raises(pipeline.DatasetValidationError, match="EXPORT_MANIFEST_BINDING_MISMATCH"):
        pipeline.comparator_rows("football", payload)

    missing_section = _verified_football_export()
    del missing_section["source_database"]
    missing_section["dataset_fingerprint"] = pipeline.dataset_fingerprint(
        missing_section
    )
    missing_section["content_checksum"] = pipeline.content_checksum(missing_section)
    with pytest.raises(pipeline.DatasetValidationError, match="missing required field"):
        pipeline.comparator_rows("football", missing_section)


def test_pipeline_rows_without_verification_metadata_are_rejected_by_comparator():
    rows = pipeline.comparator_rows("football", _verified_football_export())
    stripped = [
        {
            key: value
            for key, value in row.items()
            if not key.startswith("_dataset_identity")
        }
        for row in rows
    ]
    with pytest.raises(ValueError, match="missing, invalid or mixed"):
        _reconstruct_football_with(stripped)


def test_explicit_synthetic_test_allowance_works():
    payload = _export_football()
    rows = pipeline.comparator_rows(
        "football", payload, test_only_allow_unverified_dataset=True
    )
    assert all(row["_dataset_identity_verified"] is False for row in rows)
    assert all(
        row["_dataset_identity_verification_status"] == "UNVERIFIED" for row in rows
    )
    assert all(row["_dataset_test_only_allowance"] is True for row in rows)
    report = _reconstruct_football_with(
        rows, test_only_allow_unverified_dataset=True
    )
    assert report["status"] == "EVALUATED"
    verification = report["provenance"]["dataset_identity_verification"]
    assert verification["status"] == "UNVERIFIED"
    assert verification["verified"] is False
    assert verification["test_only_allowance"] is True
    assert report["provenance"]["availability_contract"]["strict"] is True


def test_test_allowance_cannot_be_activated_implicitly():
    payload = _export_football()
    for bad in (1, "yes", object()):
        with pytest.raises(ValueError, match="must be a boolean"):
            pipeline.comparator_rows(
                "football", payload, test_only_allow_unverified_dataset=bad
            )

    rows = pipeline.comparator_rows(
        "football", payload, test_only_allow_unverified_dataset=True
    )
    # The adapter allowance does not silently enable the comparator gate.
    with pytest.raises(ValueError, match="unverified dataset source identity"):
        _reconstruct_football_with(rows)
    for bad in (1, "yes"):
        with pytest.raises(ValueError, match="must be a boolean"):
            _reconstruct_football_with(
                rows, test_only_allow_unverified_dataset=bad
            )

    # The allowance cannot mask missing verification metadata.
    stripped = [
        {
            key: value
            for key, value in row.items()
            if not key.startswith("_dataset_identity")
        }
        for row in rows
    ]
    with pytest.raises(ValueError, match="missing, invalid or mixed"):
        _reconstruct_football_with(
            stripped, test_only_allow_unverified_dataset=True
        )


def test_direct_comparator_invocation_cannot_bypass_production_verification_gate():
    unverified_rows = pipeline.comparator_rows(
        "football", _export_football(), test_only_allow_unverified_dataset=True
    )
    with pytest.raises(ValueError, match="unverified dataset source identity"):
        _reconstruct_football_with(unverified_rows)

    raw_pipeline_row = copy.deepcopy(unverified_rows[0])
    for key in list(raw_pipeline_row):
        if key.startswith("_dataset_identity") or key.startswith("_dataset_test"):
            del raw_pipeline_row[key]
    with pytest.raises(ValueError, match="missing, invalid or mixed"):
        _reconstruct_football_with([raw_pipeline_row])


# ---------------------------------------------------------------------------
# Authenticated export manifest and trust boundary (PR #72 corrective pass)
# ---------------------------------------------------------------------------


def _basketball_candidate_artifact():
    return {
        "version": "basketball-candidate-test",
        "sport": "basketball",
        "status": "candidate",
        "training_cutoff": "2025-01-01T00:00:00+00:00",
        "dataset_fingerprint": "candidate-basketball-fingerprint",
        "feature_version": config.FEATURE_VERSION,
        "params": {
            "kind": mt.BASKETBALL_ARTIFACT_KIND,
            "training_target": "final",
            "model_eligibility_policy_version": fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION,
            "league_average_points": 110.0,
            "home_edge": 3.0,
            "margin_std_dev": 12.0,
            "offence": {str(team_id): 1.0 for team_id, _ in BASKETBALL_TEAMS},
            "defence": {str(team_id): 1.0 for team_id, _ in BASKETBALL_TEAMS},
            "team_matches": {str(team_id): 10 for team_id, _ in BASKETBALL_TEAMS},
        },
    }


def test_export_manifest_binds_complete_dataset_and_signature_verifies():
    payload = _verified_football_export()
    manifest = payload["export_manifest"]
    assert manifest["manifest_version"] == pipeline.EXPORT_MANIFEST_VERSION
    assert manifest["signature_algorithm"] == "HMAC-SHA256"
    assert manifest["key_id"] == TEST_MANIFEST_KEY_ID
    assert manifest["export_id"].startswith("exp_")
    assert manifest["schema_version"] == payload["schema_version"]
    assert manifest["sport"] == payload["sport"]
    assert manifest["exported_at"] == payload["exported_at"]
    assert manifest["dataset_fingerprint"] == payload["dataset_fingerprint"]
    assert manifest["content_checksum"] == payload["content_checksum"]
    assert manifest["records_checksum"] == pipeline._sha256(payload["records"])
    assert manifest["excluded_records_checksum"] == pipeline._sha256(payload["excluded_records"])
    assert manifest["identity_snapshot_checksum"] == pipeline._sha256(payload["identity_snapshot"])
    assert manifest["candidate_artifacts_checksum"] == pipeline._sha256(payload["candidate_artifacts"])
    assert manifest["counts"] == payload["counts"]
    assert manifest["source_database"] == payload["source_database"]
    assert len(manifest["signature"]) == 64
    assert pipeline.validate_dataset(payload) is payload
    trust = pipeline.verify_export_manifest(payload)
    assert trust["source_identity_verified"] is True
    assert trust["key_id"] == TEST_MANIFEST_KEY_ID
    assert pipeline.dataset_identity_verified(payload) is True
    report = pipeline.build_quality_report(payload, candidate_training_cutoff=DEFAULT_CUTOFF)
    assert report["export_manifest_verification"]["verified"] is True
    assert report["export_manifest_verification"]["export_id"] == manifest["export_id"]


def test_manifest_rejects_tampered_records_metadata_checksums_and_signature():
    payload = _verified_football_export()

    # Edited records with recomputed checksum/fingerprint still fail the signed binding.
    forged = copy.deepcopy(payload)
    forged["records"][0]["home_score"] = 99
    forged["dataset_fingerprint"] = pipeline.dataset_fingerprint(forged)
    forged["content_checksum"] = pipeline.content_checksum(forged)
    with pytest.raises(pipeline.DatasetValidationError, match="EXPORT_MANIFEST_BINDING_MISMATCH"):
        pipeline.validate_dataset(forged)
    assert pipeline.dataset_identity_verified(forged) is False

    # Edited source metadata (e.g. changing role or endpoint) is bound too.
    for field, value in (
        ("role", "neondb_owner"),
        ("project_id", "other-project-999"),
        ("branch_id", "br-other-999"),
        ("database", "otherdb"),
        ("endpoint_id", "ep-other"),
    ):
        metadata = copy.deepcopy(payload)
        metadata["source_database"][field] = value
        metadata["dataset_fingerprint"] = pipeline.dataset_fingerprint(metadata)
        metadata["content_checksum"] = pipeline.content_checksum(metadata)
        with pytest.raises(pipeline.DatasetValidationError, match="EXPORT_MANIFEST_BINDING_MISMATCH"):
            pipeline.validate_dataset(metadata)

    # Tampered manifest fields, export id and signature are rejected.
    bad_sig = copy.deepcopy(payload)
    bad_sig["export_manifest"]["signature"] = "0" * 64
    with pytest.raises(pipeline.DatasetValidationError, match="EXPORT_MANIFEST_SIGNATURE_INVALID"):
        pipeline.validate_dataset(bad_sig)

    bad_field = copy.deepcopy(payload)
    bad_field["export_manifest"]["schema_version"] = "tampered"
    with pytest.raises(pipeline.DatasetValidationError, match="EXPORT_MANIFEST_INVALID"):
        pipeline.validate_dataset(bad_field)

    bad_counts = copy.deepcopy(payload)
    bad_counts["export_manifest"]["counts"]["records"] = 1
    with pytest.raises(pipeline.DatasetValidationError, match="EXPORT_MANIFEST_INVALID"):
        pipeline.validate_dataset(bad_counts)

    missing_manifest = copy.deepcopy(payload)
    del missing_manifest["export_manifest"]
    with pytest.raises(pipeline.DatasetValidationError, match="missing required field 'export_manifest'"):
        pipeline.validate_dataset(missing_manifest)

    # Old weakness: adding VERIFIED JSON flags and recomputing checksums is not authentication.
    forged_verified = copy.deepcopy(_export_football())
    forged_verified["source_database"].update(VERIFIED_DATABASE_IDENTITY)
    forged_verified["dataset_fingerprint"] = pipeline.dataset_fingerprint(forged_verified)
    forged_verified["content_checksum"] = pipeline.content_checksum(forged_verified)
    assert pipeline.dataset_identity_verified(forged_verified) is False
    with pytest.raises(pipeline.DatasetValidationError, match="EXPORT_MANIFEST_BINDING_MISMATCH"):
        pipeline.validate_dataset(forged_verified)
    with pytest.raises(pipeline.DatasetValidationError):
        pipeline.comparator_rows("football", forged_verified)


def test_missing_or_short_manifest_keys_fail_closed(monkeypatch):
    payload = _verified_football_export()
    monkeypatch.delenv(pipeline.MANIFEST_KEY_ENV, raising=False)
    with pytest.raises(pipeline.DatasetValidationError, match="verification key is not configured"):
        pipeline.validate_dataset(payload)
    assert pipeline.dataset_identity_verified(payload) is False
    with pytest.raises(pipeline.DatasetValidationError, match="verification key is not configured"):
        pipeline.comparator_rows("football", payload)
    with pytest.raises(pipeline.DatasetValidationError, match="signing key is not configured"):
        _export_football()

    monkeypatch.setenv(pipeline.MANIFEST_KEY_ENV, "short-key")
    with pytest.raises(pipeline.DatasetValidationError, match="shorter than 32 UTF-8 bytes"):
        pipeline.validate_dataset(payload)
    with pytest.raises(pipeline.DatasetValidationError, match="shorter than 32 UTF-8 bytes"):
        _export_football()


def test_untrusted_or_malformed_trusted_key_configuration_fails_closed(monkeypatch):
    payload = _verified_football_export()
    other_key = "another-test-only-manifest-key-0123456789abcdef"
    monkeypatch.setenv(
        pipeline.MANIFEST_TRUSTED_KEYS_ENV,
        json.dumps({"unrelated-key": other_key}),
    )
    with pytest.raises(pipeline.DatasetValidationError, match="EXPORT_MANIFEST_UNTRUSTED_KEY"):
        pipeline.validate_dataset(payload)
    assert pipeline.dataset_identity_verified(payload) is False

    monkeypatch.setenv(pipeline.MANIFEST_TRUSTED_KEYS_ENV, "{not-json")
    with pytest.raises(pipeline.DatasetValidationError, match="is not valid JSON"):
        pipeline.validate_dataset(payload)

    monkeypatch.setenv(pipeline.MANIFEST_TRUSTED_KEYS_ENV, json.dumps({}))
    with pytest.raises(pipeline.DatasetValidationError, match="non-empty JSON object"):
        pipeline.validate_dataset(payload)

    monkeypatch.setenv(
        pipeline.MANIFEST_TRUSTED_KEYS_ENV,
        json.dumps({TEST_MANIFEST_KEY_ID: "short"}),
    )
    with pytest.raises(pipeline.DatasetValidationError, match="shorter than 32 UTF-8 bytes"):
        pipeline.validate_dataset(payload)


def test_manifest_key_rotation_accepts_only_trusted_keys(monkeypatch):
    old_payload = _verified_football_export()
    old_manifest = old_payload["export_manifest"]
    assert old_manifest["key_id"] == TEST_MANIFEST_KEY_ID

    new_id = "test-only-key-v2"
    new_key = "test-only-rotated-manifest-key-0123456789abcdef"
    monkeypatch.setenv(
        pipeline.MANIFEST_TRUSTED_KEYS_ENV,
        json.dumps({TEST_MANIFEST_KEY_ID: TEST_MANIFEST_KEY, new_id: new_key}),
    )
    monkeypatch.setenv(pipeline.MANIFEST_KEY_ENV, new_key)
    monkeypatch.setenv(pipeline.MANIFEST_KEY_ID_ENV, new_id)
    new_payload = _export_football(
        exported_at="2026-12-18T00:00:00+00:00",
        database_identity=VERIFIED_DATABASE_IDENTITY,
    )
    assert new_payload["export_manifest"]["key_id"] == new_id
    pipeline.validate_dataset(old_payload)
    pipeline.validate_dataset(new_payload)
    assert pipeline.dataset_identity_verified(old_payload) is True
    assert pipeline.dataset_identity_verified(new_payload) is True

    # Retiring the old key rejects exports signed with it.
    monkeypatch.setenv(
        pipeline.MANIFEST_TRUSTED_KEYS_ENV,
        json.dumps({new_id: new_key}),
    )
    with pytest.raises(pipeline.DatasetValidationError, match="EXPORT_MANIFEST_UNTRUSTED_KEY"):
        pipeline.validate_dataset(old_payload)
    pipeline.validate_dataset(new_payload)


def test_comparator_boundary_reverifies_authenticated_envelope(monkeypatch):
    payload = _verified_football_export()
    rows = pipeline.comparator_rows("football", payload)
    assert isinstance(rows, pipeline.VerifiedDatasetRows)
    report = _reconstruct_football_with(rows)
    assert report["provenance"]["dataset_identity_verification"]["manifest_key_id"] == TEST_MANIFEST_KEY_ID

    # Verification happens again at the comparator boundary: removing trust config fails closed.
    monkeypatch.delenv(pipeline.MANIFEST_KEY_ENV, raising=False)
    with pytest.raises(ValueError, match="missing, invalid or mixed"):
        _reconstruct_football_with(rows)
    with pytest.raises(ValueError, match="missing, invalid or mixed"):
        br.reconstruct_baseline(
            "football",
            rows,
            _football_artifact(),
            evaluation_cutoff="2025-01-09T00:00:00+00:00",
            window_start="2025-01-06T00:00:00+00:00",
            resamples=50,
            repository_commit="test-commit-sha",
        )
    monkeypatch.setenv(pipeline.MANIFEST_KEY_ENV, TEST_MANIFEST_KEY)

    # Mutating comparator rows or the envelope after creation is rejected.
    tampered_rows = pipeline.comparator_rows("football", payload)
    tampered_rows[0]["fixture"]["date"] = "2025-01-08T00:00:00+00:00"
    with pytest.raises(ValueError, match="missing, invalid or mixed"):
        _reconstruct_football_with(tampered_rows)

    tampered_envelope = pipeline.comparator_rows("football", payload)
    tampered_envelope.trust_result["manifest"]["signature"] = "0" * 64
    with pytest.raises(ValueError, match="missing, invalid or mixed"):
        _reconstruct_football_with(tampered_envelope)


def test_comparator_row_tampering_is_rejected_after_recomputing_rows_checksum_football():
    payload = _verified_football_export()
    rows = pipeline.comparator_rows("football", payload)
    original_manifest = copy.deepcopy(payload["export_manifest"])

    rows[0]["goals"]["home"] = 999
    rows.rows_checksum = pipeline._rows_checksum(rows)
    assert payload["export_manifest"] == original_manifest

    with pytest.raises(pipeline.DatasetValidationError, match="authenticated source data"):
        pipeline.verify_verified_dataset_rows(rows, sport="football")
    with pytest.raises(ValueError, match="missing, invalid or mixed"):
        _reconstruct_football_with(rows)


def test_comparator_row_tampering_is_rejected_after_recomputing_rows_checksum_basketball():
    payload = _export_basketball(database_identity=VERIFIED_DATABASE_IDENTITY)
    rows = pipeline.comparator_rows("basketball", payload)
    original_manifest = copy.deepcopy(payload["export_manifest"])

    rows[0]["scores"]["home"]["total"] = 999
    rows.rows_checksum = pipeline._rows_checksum(rows)
    assert payload["export_manifest"] == original_manifest

    with pytest.raises(pipeline.DatasetValidationError, match="authenticated source data"):
        pipeline.verify_verified_dataset_rows(rows, sport="basketball")
    with pytest.raises(ValueError, match="missing, invalid or mixed"):
        br.reconstruct_basketball(
            rows,
            _basketball_candidate_artifact(),
            evaluation_cutoff="2025-01-09T00:00:00+00:00",
            window_start="2025-01-06T00:00:00+00:00",
            resamples=50,
            repository_commit="test-commit-sha",
        )


def _strip_all_pipeline_fields(rows):
    return [
        {key: value for key, value in row.items() if not str(key).startswith("_")}
        for row in rows
    ]


def test_marker_stripped_pipeline_rows_are_rejected_by_all_production_entry_points():
    football_rows = pipeline.comparator_rows(
        "football",
        _verified_football_export(),
    )
    basketball_rows = pipeline.comparator_rows(
        "basketball",
        _export_basketball(database_identity=VERIFIED_DATABASE_IDENTITY),
    )
    stripped_football = _strip_all_pipeline_fields(football_rows)
    stripped_basketball = _strip_all_pipeline_fields(basketball_rows)
    assert stripped_football and stripped_basketball
    assert all(
        not str(key).startswith("_")
        for row in stripped_football + stripped_basketball
        for key in row
    )

    football_artifact = _football_artifact()
    basketball_artifact = _basketball_candidate_artifact()
    common = {
        "evaluation_cutoff": "2025-01-09T00:00:00+00:00",
        "window_start": "2025-01-06T00:00:00+00:00",
        "resamples": 50,
        "repository_commit": "test-commit-sha",
    }
    for call in (
        lambda: br.reconstruct_football(stripped_football, football_artifact, **common),
        lambda: br.reconstruct_basketball(stripped_basketball, basketball_artifact, **common),
        lambda: br.reconstruct_baseline("football", stripped_football, football_artifact, **common),
        lambda: br.reconstruct_baseline("basketball", stripped_basketball, basketball_artifact, **common),
    ):
        with pytest.raises(ValueError, match="raw/legacy comparator rows"):
            call()

    # Only the separate explicit test-only legacy path accepts these synthetic rows.
    football_legacy = br.reconstruct_football(
        stripped_football,
        football_artifact,
        test_only_allow_legacy_rows=True,
        **common,
    )
    assert football_legacy["status"] == "EVALUATED"
    assert football_legacy["provenance"]["dataset_identity_verification"][
        "test_only_legacy_allowance"
    ] is True
    assert football_legacy["provenance"]["dataset_identity_verification"][
        "pipeline_backed"
    ] is False
    basketball_legacy = br.reconstruct_baseline(
        "basketball",
        stripped_basketball,
        basketball_artifact,
        test_only_allow_legacy_rows=True,
        **common,
    )
    assert basketball_legacy["status"] == "EVALUATED"
    assert basketball_legacy["provenance"]["dataset_identity_verification"][
        "test_only_legacy_allowance"
    ] is True


def test_test_only_allowances_are_distinct_and_reject_partial_metadata():
    unverified_rows = pipeline.comparator_rows(
        "football",
        _export_football(),
        test_only_allow_unverified_dataset=True,
    )
    stripped = _strip_all_pipeline_fields(unverified_rows)
    football_artifact = _football_artifact()
    common = {
        "evaluation_cutoff": "2025-01-09T00:00:00+00:00",
        "window_start": "2025-01-06T00:00:00+00:00",
        "resamples": 50,
        "repository_commit": "test-commit-sha",
    }

    # The legacy allowance does not allow an unverified authenticated pipeline dataset.
    with pytest.raises(ValueError, match="unverified dataset source identity"):
        br.reconstruct_football(
            unverified_rows,
            football_artifact,
            test_only_allow_legacy_rows=True,
            **common,
        )
    # The unverified-dataset allowance does not allow raw legacy rows.
    with pytest.raises(ValueError, match="raw/legacy comparator rows"):
        br.reconstruct_football(
            stripped,
            football_artifact,
            test_only_allow_unverified_dataset=True,
            **common,
        )
    # Non-boolean allowances fail closed.
    for flag in (1, "yes", None):
        with pytest.raises(ValueError, match="must be a boolean"):
            br.reconstruct_football(
                stripped,
                football_artifact,
                test_only_allow_legacy_rows=flag,
                **common,
            )

    # Partially stripped pipeline markers are malformed metadata and are rejected
    # even when the test-only legacy allowance is enabled.
    partial = [
        {
            key: value
            for key, value in row.items()
            if not key.startswith("_dataset_identity") and not key.startswith("_dataset_test")
        }
        for row in unverified_rows
    ]
    with pytest.raises(ValueError, match="missing, invalid or mixed"):
        br.reconstruct_football(
            partial,
            football_artifact,
            test_only_allow_legacy_rows=True,
            **common,
        )

    # Synthetic legacy rows still evaluate only through the explicit legacy allowance.
    legacy = br.reconstruct_football(
        _strip_all_pipeline_fields(
            pipeline.comparator_rows("football", _export_football(), test_only_allow_unverified_dataset=True)
        ),
        football_artifact,
        test_only_allow_legacy_rows=True,
        **common,
    )
    assert legacy["status"] == "EVALUATED"
    assert legacy["provenance"]["dataset_identity_verification"]["test_only_allowance"] is False


# ---------------------------------------------------------------------------
# Read-only fail-closed enforcement (mocked driver, control flow only)
# ---------------------------------------------------------------------------


def test_read_only_session_setup_failure_fails_closed():
    connection = _fake_export_connection(
        read_only_error=RuntimeError("driver refused read-only mode")
    )
    with pytest.raises(
        pipeline.DatasetValidationError,
        match="read-only session could not be established",
    ):
        pipeline.export_from_connection("football", connection)
    assert connection.executed == []
    assert connection.commit_called is False


def test_transaction_read_only_state_disabled_fails_closed():
    connection = _fake_export_connection(transaction_read_only="off")
    with pytest.raises(
        pipeline.DatasetValidationError, match="transaction is not read-only"
    ):
        pipeline.export_from_connection("football", connection)
    statements = [sql for sql, _ in connection.executed]
    assert not any("FROM public.historical_fixtures" in sql for sql in statements)
    assert not any("current_database()" in sql for sql in statements)
    assert connection.commit_called is False
    assert connection.rollback_called is True


def test_default_transaction_read_only_disabled_fails_closed():
    connection = _fake_export_connection(default_transaction_read_only="off")
    with pytest.raises(
        pipeline.DatasetValidationError, match="default_transaction_read_only"
    ):
        pipeline.export_from_connection("football", connection)
    statements = [sql for sql, _ in connection.executed]
    assert not any("FROM public.historical_fixtures" in sql for sql in statements)
    assert not any("current_database()" in sql for sql in statements)
    assert connection.rollback_called is True


def test_write_privilege_on_required_object_fails_closed():
    violations = [
        "table historical_fixtures INSERT",
        "schema public CREATE",
        "sequence historical_fixtures_fixture_id_seq USAGE",
        "role football_audit_ro CREATEROLE",
        "membership neondb_owner",
        "owner table model_artifacts",
    ]
    connection = _fake_export_connection(privilege_violations=violations)
    with pytest.raises(
        pipeline.DatasetValidationError,
        match="read-only role can write or owns required objects",
    ) as excinfo:
        pipeline.export_from_connection("football", connection)
    for violation in violations:
        assert violation in str(excinfo.value)
    statements = [sql for sql, _ in connection.executed]
    assert not any("FROM public.historical_fixtures" in sql for sql in statements)
    assert not any("inet_server_addr()" in sql for sql in statements)
    assert connection.commit_called is False
    assert connection.rollback_called is True


def test_nested_role_membership_and_inherited_attributes_are_detected():
    nested = [
        "inherited membership level 1 mid_reader",
        "inherited membership level 2 elevated_writer",
        "inherited role elevated_writer CREATEDB",
        "role football_audit_ro SUPERUSER",
    ]
    connection = _fake_export_connection(privilege_violations=nested)
    with pytest.raises(
        pipeline.DatasetValidationError,
        match="read-only role can write or owns required objects",
    ) as excinfo:
        pipeline.export_from_connection("football", connection)
    for violation in nested:
        assert violation in str(excinfo.value)
    assert connection.rollback_called is True
    sql, params = next(
        (sql, params)
        for sql, params in connection.executed
        if "has_table_privilege" in sql
    )
    upper = sql.upper()
    # Membership is recursive, not one level deep.
    assert upper.startswith("WITH RECURSIVE")
    assert "ROLE_CLOSURE" in upper
    assert "PG_AUTH_MEMBERS" in upper
    assert "C.DEPTH + 1" in upper
    assert "INHERITED ROLE " in upper
    assert "INHERITED MEMBERSHIP LEVEL " in upper
    # The probe is a single read-only statement with schema-qualified tables.
    assert params[0] == list(pipeline.REQUIRED_TABLE_IDENTITIES)
    assert all("." in identity for identity in params[0])


def test_write_privileges_outside_public_schema_fail_closed():
    violations = [
        "table audit_scratch.raw_fixtures INSERT",
        "sequence audit_scratch.raw_fixtures_id_seq USAGE",
        "schema audit_scratch CREATE",
        "owner schema audit_scratch",
        "owner table audit_scratch.raw_fixtures",
    ]
    connection = _fake_export_connection(privilege_violations=violations)
    with pytest.raises(
        pipeline.DatasetValidationError,
        match="read-only role can write or owns required objects",
    ) as excinfo:
        pipeline.export_from_connection("football", connection)
    for violation in violations:
        assert violation in str(excinfo.value)
    sql = next(
        sql for sql, _ in connection.executed if "has_table_privilege" in sql
    )
    upper = sql.upper()
    # The sweep covers every non-system schema, not only public.
    assert "PG_NAMESPACE" in upper
    assert "N.NSPNAME NOT IN ('PG_CATALOG', 'INFORMATION_SCHEMA')" in upper
    assert "HAS_SCHEMA_PRIVILEGE" in upper
    assert "HAS_SEQUENCE_PRIVILEGE" in upper
    assert "RELOWNER IN (SELECT ROLE_OID FROM ROLE_CLOSURE)" in upper
    assert connection.rollback_called is True


def test_required_tables_are_schema_qualified_and_resolved():
    assert pipeline.REQUIRED_TABLE_IDENTITIES == (
        "public.historical_fixtures",
        "public.historical_basketball_games",
        "public.team_identities",
        "public.model_artifacts",
    )
    assert pipeline.DEFAULT_DATABASE_IDENTITY["tables"] == list(
        pipeline.REQUIRED_TABLE_IDENTITIES
    )
    connection = _fake_export_connection()
    pipeline.export_from_connection("football", connection)
    statements = [sql for sql, _ in connection.executed]
    data_sql = next(
        sql for sql in statements if "public.historical_fixtures" in sql
    )
    assert "FROM public.historical_fixtures" in data_sql
    identity_sql = next(sql for sql in statements if "team_identities" in sql)
    assert "FROM public.team_identities" in identity_sql
    artifact_sql = next(sql for sql in statements if "model_artifacts" in sql)
    assert "FROM public.model_artifacts" in artifact_sql
    probe = next(sql for sql in statements if "has_table_privilege" in sql)
    assert "to_regclass" in probe
    assert "position('.' in t.identity)" in probe
    assert "unqualified required table" in probe
    assert connection.rollback_called is True

    missing = _fake_export_connection(
        privilege_violations=["missing required table public.model_artifacts"]
    )
    with pytest.raises(
        pipeline.DatasetValidationError, match="missing required table"
    ):
        pipeline.export_from_connection("football", missing)
    assert missing.rollback_called is True

    unqualified = _fake_export_connection(
        privilege_violations=["unqualified required table historical_fixtures"]
    )
    with pytest.raises(
        pipeline.DatasetValidationError, match="unqualified required table"
    ):
        pipeline.export_from_connection("football", unqualified)
    assert unqualified.rollback_called is True


def test_database_temp_privilege_fails_closed():
    connection = _fake_export_connection(
        privilege_violations=["database neondb TEMP"]
    )
    with pytest.raises(
        pipeline.DatasetValidationError,
        match="read-only role can write or owns required objects",
    ) as excinfo:
        pipeline.export_from_connection("football", connection)
    assert "database neondb TEMP" in str(excinfo.value)
    probe = next(
        sql for sql, _ in connection.executed if "has_table_privilege" in sql
    )
    assert "has_database_privilege" in probe
    assert "'TEMP'" in probe
    assert connection.rollback_called is True
    assert connection.commit_called is False


def test_rollback_failure_on_successful_export_fails_closed():
    connection = _fake_export_connection(
        rollback_error=RuntimeError("rollback refused")
    )
    with pytest.raises(
        pipeline.DatasetValidationError, match="rollback failed; export refused"
    ) as excinfo:
        pipeline.export_from_connection("football", connection)
    assert "rollback refused" in str(excinfo.value)
    assert connection.rollback_called is True
    assert connection.commit_called is False


def test_rollback_failure_on_failed_export_keeps_original_exception():
    connection = _fake_export_connection(
        statement_errors={
            "FROM public.historical_fixtures": RuntimeError("data select failed")
        },
        rollback_error=RuntimeError("rollback refused"),
    )
    with pytest.raises(RuntimeError, match="data select failed") as excinfo:
        pipeline.export_from_connection("football", connection)
    notes = getattr(excinfo.value, "__notes__", [])
    assert any(
        "rollback failed; export refused" in note
        and "rollback refused" in note
        for note in notes
    ), notes
    assert connection.rollback_called is True
    assert connection.commit_called is False


def test_every_export_failure_stage_rolls_back():
    # 1. read-only session setup
    setup = _fake_export_connection(
        read_only_error=RuntimeError("driver refused read-only mode")
    )
    with pytest.raises(pipeline.DatasetValidationError, match="read-only session"):
        pipeline.export_from_connection("football", setup)
    assert setup.rollback_called is True
    assert setup.commit_called is False

    # 2. transaction read-only state
    transaction = _fake_export_connection(transaction_read_only="off")
    with pytest.raises(pipeline.DatasetValidationError, match="transaction is not read-only"):
        pipeline.export_from_connection("football", transaction)
    assert transaction.rollback_called is True
    assert transaction.commit_called is False

    # 3. privilege check
    privileges = _fake_export_connection(
        privilege_violations=["schema public CREATE"]
    )
    with pytest.raises(pipeline.DatasetValidationError, match="read-only role can write"):
        pipeline.export_from_connection("football", privileges)
    assert privileges.rollback_called is True
    assert privileges.commit_called is False

    # 4. identity metadata check
    identity = _fake_export_connection(metadata=("neondb", "football_audit_ro"))
    with pytest.raises(pipeline.DatasetValidationError, match="metadata could not be read"):
        pipeline.export_from_connection("football", identity)
    assert identity.rollback_called is True
    assert identity.commit_called is False

    # 5. identity SELECT failure
    identity_select = _fake_export_connection(
        statement_errors={"inet_server_addr()": RuntimeError("identity select failed")}
    )
    with pytest.raises(RuntimeError, match="identity select failed"):
        pipeline.export_from_connection("football", identity_select)
    assert identity_select.rollback_called is True
    assert identity_select.commit_called is False

    # 6. dataset SELECT failure
    data_select = _fake_export_connection(
        statement_errors={
            "FROM public.historical_fixtures": RuntimeError("data select failed")
        }
    )
    with pytest.raises(RuntimeError, match="data select failed"):
        pipeline.export_from_connection("football", data_select)
    assert data_select.rollback_called is True
    assert data_select.commit_called is False


def test_mocked_dsn_connection_is_started_read_only_and_never_commits(monkeypatch):
    import sys

    connection = _fake_export_connection()
    calls = {}

    class FakePsycopg:
        @staticmethod
        def connect(url, autocommit=True, options=None):
            calls.update({"autocommit": autocommit, "options": options})
            return connection

    monkeypatch.setitem(sys.modules, "psycopg", FakePsycopg)
    payload = pipeline.export_from_dsn(
        "football", "postgresql://readonly@localhost:5432/neondb"
    )
    assert calls["autocommit"] is False
    assert calls["options"] == pipeline.READ_ONLY_CONNECTION_OPTIONS
    assert "default_transaction_read_only=on" in calls["options"]
    assert connection.read_only is True
    assert connection.commit_called is False
    assert connection.rollback_called is True
    assert connection.closed is True
    assert payload["source_database"]["verification_status"] == "VERIFIED"


def test_local_verification_never_opens_a_database_connection(monkeypatch, tmp_path):
    import sys

    class ExplodingPsycopg:
        @staticmethod
        def connect(*args, **kwargs):
            raise AssertionError(
                "local verification must not open a database connection"
            )

    monkeypatch.setitem(sys.modules, "psycopg", ExplodingPsycopg)
    payload = _export_football()
    path = tmp_path / "football.json"
    pipeline.write_dataset_file(payload, path)
    verified = pipeline.verify_dataset_file(path)
    report = pipeline.build_quality_report(
        verified, candidate_training_cutoff=DEFAULT_CUTOFF
    )
    assert report["status"] == "DATASET_QUALITY_ONLY"


# ---------------------------------------------------------------------------
# Genuine PostgreSQL integration test (never Neon, never production)
# ---------------------------------------------------------------------------

READ_ONLY_POSTGRES_DSN_ENV = "FOOTBALL_TEST_READ_ONLY_POSTGRES_DSN"


@pytest.mark.skipif(
    not os.environ.get(READ_ONLY_POSTGRES_DSN_ENV),
    reason=(
        f"set {READ_ONLY_POSTGRES_DSN_ENV} to a disposable local PostgreSQL "
        "read-only role DSN to run the integration test"
    ),
)
def test_real_postgresql_transaction_rejects_writes():
    """Genuine PostgreSQL check: a read-only transaction refuses writes."""
    psycopg = pytest.importorskip("psycopg")
    connection = psycopg.connect(
        os.environ[READ_ONLY_POSTGRES_DSN_ENV], autocommit=False
    )
    try:
        with connection.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT current_setting('transaction_read_only')")
            assert cur.fetchall() == [("on",)]
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                cur.execute("CREATE TABLE dataset_read_only_probe (id integer)")
    finally:
        connection.rollback()
        connection.close()


# ---------------------------------------------------------------------------
# Scoped espn_nba -> espn_url identity alias (historical dataset export)
# ---------------------------------------------------------------------------

def _basketball_espn_url_identity_rows(team_specs):
    """Identity rows under the espn_url provider for basketball competition 12."""
    rows = []
    for team_id, name in team_specs:
        rows.append(
            {
                "sport": "basketball",
                "canonical_id": f"basketball_team_{BASKETBALL_LEAGUE}_{team_id}",
                "provider": "espn_url",
                "provider_team_id": str(team_id),
                "normalized_name": str(name).lower(),
                "display_name": name,
                "league_id": BASKETBALL_LEAGUE,
            }
        )
    return rows


def _espn_nba_basketball_row(game_id, home, away):
    return _basketball_raw_row(
        game_id,
        "2025-01-06T23:00:00+00:00",
        home,
        away,
        110,
        100,
        source="espn_nba",
    )


def test_espn_nba_alias_valid_resolves():
    row = _espn_nba_basketball_row(6101, BASKETBALL_TEAMS[0], BASKETBALL_TEAMS[1])
    identities = _basketball_espn_url_identity_rows(
        [(BASKETBALL_TEAMS[0][0], BASKETBALL_TEAMS[0][1]), (BASKETBALL_TEAMS[1][0], BASKETBALL_TEAMS[1][1])]
    )
    payload = _export_basketball([row], identity_rows=identities)
    assert len(payload["records"]) == 1
    rec = payload["records"][0]
    assert rec["canonical_home_id"] == f"basketball_team_{BASKETBALL_LEAGUE}_{BASKETBALL_TEAMS[0][0]}"
    assert rec["canonical_away_id"] == f"basketball_team_{BASKETBALL_LEAGUE}_{BASKETBALL_TEAMS[1][0]}"
    assert rec["source"] == "espn_nba"
    assert rec["raw_json"] is not None


def test_espn_nba_alias_all_thirty_observed_ids():
    # Exercise every production-observed ESPN NBA team id/name through the
    # narrowly scoped alias, using the actual nested provenance shape.
    for tid, name in ESPN_NBA_PRODUCTION_TEAMS:
        identities = _basketball_espn_url_identity_rows([(tid, name)])
        snapshot = pipeline._build_identity_snapshot("basketball", identities)
        raw_payload = {
            "provider_provenance": {
                "provider": "espn_nba",
                "provider_team_ids": {"home": str(tid), "away": str(tid + 1000)},
            },
            "teams": {
                "home": {"id": tid, "name": name},
                "away": {"id": tid + 1000, "name": "Other"},
            },
        }
        record = {
            "home_team_id": tid,
            "home_team": name,
            "league_id": BASKETBALL_LEAGUE,
        }
        resolved, reason = pipeline._resolve_canonical(
            "basketball",
            snapshot,
            raw_payload,
            "espn_nba",
            tid,
            None,
            record,
        )
        assert resolved == f"basketball_team_{BASKETBALL_LEAGUE}_{tid}", (tid, name, resolved, reason)


def test_espn_nba_alias_unknown_provider_id():
    identities = _basketball_espn_url_identity_rows([(BASKETBALL_TEAMS[0][0], BASKETBALL_TEAMS[0][1])])
    row = _espn_nba_basketball_row(6102, (9999, "Ghost"), BASKETBALL_TEAMS[1])
    # identity rows do not contain 9999
    payload = _export_basketball([row], identity_rows=identities)
    assert payload["records"] == []
    assert payload["excluded_records"][0]["reason"] in (
        pipeline.REASON_UNRESOLVED_CANONICAL,
        pipeline.REASON_MISSING_IDENTITY_MAPPING,
    )


def test_espn_nba_alias_wrong_name_rejected():
    identities = _basketball_espn_url_identity_rows(
        [(BASKETBALL_TEAMS[0][0], "CompletelyDifferentName")]
    )
    row = _espn_nba_basketball_row(6103, BASKETBALL_TEAMS[0], BASKETBALL_TEAMS[1])
    # identity for team 0 has wrong name; away team has no identity at all
    payload = _export_basketball([row], identity_rows=identities)
    assert payload["records"] == []
    assert payload["excluded_records"][0]["reason"] in (
        pipeline.REASON_UNRESOLVED_CANONICAL,
        pipeline.REASON_MISSING_IDENTITY_MAPPING,
    )


def test_espn_nba_alias_conflicting_canonical_rejected():
    a = BASKETBALL_TEAMS[0]
    identities = _basketball_espn_url_identity_rows([(a[0], a[1])]) + [
        {
            "sport": "basketball",
            "canonical_id": "basketball_team_12_conflict",
            "provider": "espn_url",
            "provider_team_id": str(a[0]),
            "normalized_name": a[1].lower(),
            "display_name": a[1],
            "league_id": BASKETBALL_LEAGUE,
        }
    ]
    row = _espn_nba_basketball_row(6104, a, BASKETBALL_TEAMS[1])
    payload = _export_basketball([row], identity_rows=identities)
    assert payload["records"] == []
    assert payload["excluded_records"][0]["reason"] == pipeline.REASON_IDENTITY_MAPPING_CONFLICT


def test_espn_nba_alias_duplicate_identical_rejected():
    a = BASKETBALL_TEAMS[0]
    identities = _basketball_espn_url_identity_rows([(a[0], a[1])]) + [
        {
            "sport": "basketball",
            "canonical_id": f"basketball_team_{BASKETBALL_LEAGUE}_{a[0]}",
            "provider": "espn_url",
            "provider_team_id": str(a[0]),
            "normalized_name": a[1].lower(),
            "display_name": a[1],
            "league_id": BASKETBALL_LEAGUE,
        }
    ]
    row = _espn_nba_basketball_row(6105, a, BASKETBALL_TEAMS[1])
    # away team lacks identity -> overall unresolved, but home alias must be rejected as conflict.
    # Build a scenario where both teams resolve via espn_url duplicate-identical for home only is enough to
    # observe conflict on home: provide identity for away via normal espn_url too.
    away = BASKETBALL_TEAMS[1]
    identities = identities + _basketball_espn_url_identity_rows([(away[0], away[1])])
    payload = _export_basketball([row], identity_rows=identities)
    assert payload["records"] == []
    assert payload["excluded_records"][0]["reason"] == pipeline.REASON_IDENTITY_MAPPING_CONFLICT


def test_espn_nba_alias_ambiguous_name_rejected():
    a = BASKETBALL_TEAMS[0]
    b = BASKETBALL_TEAMS[1]
    # Two different canonicals share the same normalized name "lakers".
    identities = [
        {
            "sport": "basketball",
            "canonical_id": "basketball_team_12_201",
            "provider": "espn_url",
            "provider_team_id": str(a[0]),
            "normalized_name": "lakers",
            "display_name": "Lakers",
            "league_id": BASKETBALL_LEAGUE,
        },
        {
            "sport": "basketball",
            "canonical_id": "basketball_team_12_999",
            "provider": "espn_url",
            "provider_team_id": str(b[0]),
            "normalized_name": "lakers",
            "display_name": "Lakers",
            "league_id": BASKETBALL_LEAGUE,
        },
    ]
    # incoming espn_nba row for team a (id present) with name Lakers
    row = _espn_nba_basketball_row(6106, a, b)
    # provide espn_url identity for away team b under its own name to avoid away-side noise
    identities = identities + _basketball_espn_url_identity_rows([(b[0], b[1])])
    payload = _export_basketball([row], identity_rows=identities)
    assert payload["records"] == []
    assert payload["excluded_records"][0]["reason"] == pipeline.REASON_IDENTITY_MAPPING_CONFLICT


def test_espn_nba_alias_outside_competition_12_rejected():
    a, bb = BASKETBALL_TEAMS[0], BASKETBALL_TEAMS[1]
    identities = _basketball_espn_url_identity_rows([(a[0], a[1]), (bb[0], bb[1])])
    row = _basketball_raw_row(
        6107, "2025-01-06T23:00:00+00:00", a, bb, 110, 100, source="espn_nba", league=13
    )
    payload = _export_basketball([row], identity_rows=identities)
    # competition 13 not 12 -> alias not applied; identities are for comp 12 but league_id in row 13.
    # Either way should not resolve cleanly.
    assert payload["records"] == []


def test_espn_url_direct_behavior_preserved():
    a, bb = BASKETBALL_TEAMS[0], BASKETBALL_TEAMS[1]
    identities = _basketball_espn_url_identity_rows([(a[0], a[1]), (bb[0], bb[1])])
    row = _basketball_raw_row(
        6108, "2025-01-06T23:00:00+00:00", a, bb, 110, 100, source="espn_url"
    )
    payload = _export_basketball([row], identity_rows=identities)
    assert len(payload["records"]) == 1
    assert payload["records"][0]["source"] == "espn_url"


def test_football_identity_resolution_unchanged():
    a, b = FOOTBALL_TEAMS[0], FOOTBALL_TEAMS[1]
    row = _football_raw_row(6109, "2025-01-10T15:00:00+00:00", a, b, 1, 0)
    payload = _export_football([row])
    assert len(payload["records"]) == 1
    assert payload["records"][0]["canonical_home_id"] == _football_canonical("alpha")


def test_espn_nba_alias_source_and_provenance_preserved():
    a, bb = BASKETBALL_TEAMS[0], BASKETBALL_TEAMS[1]
    identities = _basketball_espn_url_identity_rows([(a[0], a[1]), (bb[0], bb[1])])
    row = _espn_nba_basketball_row(6110, a, bb)
    # Production ESPN NBA rows carry nested provider team ids as strings.
    row["raw_json"]["provider_provenance"]["provider_team_ids"] = {
        "home": str(a[0]),
        "away": str(bb[0]),
    }
    payload = _export_basketball([row], identity_rows=identities)
    assert len(payload["records"]) == 1
    rec = payload["records"][0]
    assert rec["source"] == "espn_nba"
    assert rec["raw_json"]["source"] == "espn_nba"
    assert rec["raw_json"]["provider_provenance"]["provider"] == "espn_nba"
    assert rec["raw_json"]["provider_provenance"]["provider_team_ids"]["home"] == str(a[0])
    assert rec["raw_json"]["provider_provenance"]["provider_team_ids"]["away"] == str(bb[0])


def test_names_match_helper_rejects_empty_normalized():
    assert pipeline._names_match_helper("", "") is False
    assert pipeline._names_match_helper(None, "Lakers") is False
    assert pipeline._names_match_helper("Lakers", "") is False
    # normalized empty from whitespace-only stored name
    assert pipeline._names_match_helper("Lakers", "   ") is False
