"""PostgreSQL verification of live discovery connection scope and retry safety.

These tests run against a disposable PostgreSQL database (never Neon, never
production). They prove connection lifetime, cleanup on exceptions/cancellation,
recovery after a dropped connection, persistence idempotency after retry, and
that external provider acquisition never runs inside the persistence scope.
"""

import asyncio
import datetime as dt

import pytest

import lifecycle_storage as lstore
import live_lifecycle
import storage
import team_identity
import time_utils


def _empty_day():
    return {
        "fixtures": [],
        "games": [],
        "errors": [],
        "attempts": [],
        "providers_used": [],
        "merged": 0,
        "unmatched": 0,
        "conflicts": [],
    }


def _record(fixture_id, *, day, stage="DISCOVERED"):
    key = f"espn_soccer:{fixture_id}"
    return {
        "lifecycle_id": f"football:{key}",
        "sport": "football",
        "canonical_fixture_key": key,
        "provider": "espn_soccer",
        "provider_fixture_id": str(fixture_id),
        "league_id": 39,
        "season": 2026,
        "home_team_id": "arsenal",
        "away_team_id": "chelsea",
        "kickoff_at": f"{day}T15:00:00+00:00",
        "stage": stage,
        "provider_status": "NS",
    }


def _terminate_backend(dsn, pid):
    import psycopg

    with psycopg.connect(dsn, autocommit=True, connect_timeout=15) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))


def _count_events(event_key):
    conn, db_type = storage._connect()
    assert db_type == "postgres"
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM lifecycle_events WHERE event_key = %s",
                (event_key,),
            )
            return cur.fetchone()[0]
    finally:
        conn.close()


def test_postgres_connection_scope_reuses_one_connection_and_closes(
    disposable_postgres, monkeypatch
):
    connects = []
    real_connect = storage._connect

    def counted_connect():
        conn, db_type = real_connect()
        connects.append((conn, db_type))
        return conn, db_type

    monkeypatch.setattr(storage, "_connect", counted_connect)
    day = time_utils.local_today().isoformat()

    assert not lstore.active_connection_scope()
    with lstore.connection_scope():
        assert lstore.active_connection_scope()
        scoped_conn = lstore._ACTIVE_CONNECTION.get().conn
        lstore.upsert_lifecycle(_record(1, day=day))
        lstore.upsert_lifecycle(_record(2, day=day))
        with lstore.connection_scope():
            assert lstore.get_lifecycle_by_fixture("football", "espn_soccer:1") is not None
        assert lstore._ACTIVE_CONNECTION.get().conn is scoped_conn
        assert len(connects) == 1
        assert not scoped_conn.closed

    assert not lstore.active_connection_scope()
    assert scoped_conn.closed
    assert len(connects) == 1
    rows = lstore.list_lifecycles(limit=10)
    assert {row["lifecycle_id"] for row in rows} == {
        "football:espn_soccer:1",
        "football:espn_soccer:2",
    }


def test_postgres_connection_scope_cleans_up_on_exception(disposable_postgres):
    with pytest.raises(RuntimeError, match="boom"):
        with lstore.connection_scope():
            conn = lstore._ACTIVE_CONNECTION.get().conn
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO lifecycle_events (event_key, event_type, occurred_at, created_at) "
                    "VALUES (%s, %s, %s, %s)",
                    ("rollback-exception", "test", "2026-12-18T00:00:00+00:00", "2026-12-18T00:00:00+00:00"),
                )
            raise RuntimeError("boom")

    assert not lstore.active_connection_scope()
    assert conn.closed
    assert _count_events("rollback-exception") == 0


def test_postgres_connection_scope_cleans_up_on_cancellation(disposable_postgres):
    with pytest.raises(asyncio.CancelledError):
        with lstore.connection_scope():
            conn = lstore._ACTIVE_CONNECTION.get().conn
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO lifecycle_events (event_key, event_type, occurred_at, created_at) "
                    "VALUES (%s, %s, %s, %s)",
                    ("rollback-cancel", "test", "2026-12-18T00:00:00+00:00", "2026-12-18T00:00:00+00:00"),
                )
            raise asyncio.CancelledError()

    assert not lstore.active_connection_scope()
    assert conn.closed
    assert _count_events("rollback-cancel") == 0


def test_postgres_scope_recovers_from_dropped_connection(disposable_postgres):
    day = time_utils.local_today().isoformat()
    with lstore.connection_scope():
        first = lstore._ACTIVE_CONNECTION.get().conn
        lstore.upsert_lifecycle(_record(10, day=day))
        _terminate_backend(disposable_postgres, first.info.backend_pid)
        with pytest.raises(Exception) as excinfo:
            lstore.upsert_lifecycle(_record(11, day=day))
        assert lstore.is_connection_error(excinfo.value)

        lstore.invalidate_active_connection()
        assert first.closed
        row = lstore.upsert_lifecycle(_record(11, day=day))
        second = lstore._ACTIVE_CONNECTION.get().conn
        assert second is not first
        assert not second.closed
        assert row["lifecycle_id"] == "football:espn_soccer:11"

    assert not lstore.active_connection_scope()
    rows = lstore.list_lifecycles(limit=100)
    assert {row["lifecycle_id"] for row in rows} == {
        "football:espn_soccer:10",
        "football:espn_soccer:11",
    }


def _seed_football_identities():
    for name, provider_id, canonical in (
        ("Arsenal", "1001", "football_team_arsenal"),
        ("Chelsea", "1002", "football_team_chelsea"),
        ("Liverpool", "1003", "football_team_liverpool"),
        ("Everton", "1004", "football_team_everton"),
    ):
        storage.save_team_identity(
            sport="football",
            canonical_id=canonical,
            provider="espn_soccer",
            provider_team_id=provider_id,
            normalized_name=team_identity.normalize_team_name(name),
            display_name=name,
            league_id=39,
        )


def _fixtures(day):
    def fixture(fixture_id, home_name, home_id, away_name, away_id):
        return {
            "fixture": {
                "id": fixture_id,
                "date": f"{day}T15:00:00+00:00",
                "status": {"short": "NS"},
            },
            "league": {"id": 39, "season": 2026},
            "teams": {
                "home": {"id": home_id, "name": home_name},
                "away": {"id": away_id, "name": away_name},
            },
            "provider_provenance": {"provider": "espn_soccer"},
        }

    return [
        fixture(301, "Arsenal", 1001, "Chelsea", 1002),
        fixture(302, "Liverpool", 1003, "Everton", 1004),
    ]


def _install_fake_providers(monkeypatch, day, seen=None, connects=None):
    def record(sport):
        if seen is not None:
            seen.append(
                {
                    "sport": sport,
                    "scope_active": lstore.active_connection_scope(),
                    "connects": len(connects) if connects is not None else None,
                }
            )

    def fake_football(_day):
        record("football")
        return {**_empty_day(), "fixtures": _fixtures(day)}

    def fake_basketball(_day):
        record("basketball")
        return _empty_day()

    monkeypatch.setattr(live_lifecycle, "_football_fixtures_for_date", fake_football)
    monkeypatch.setattr(live_lifecycle, "_basketball_games_for_date", fake_basketball)


def test_postgres_provider_acquisition_does_not_hold_persistence_connection(
    disposable_postgres, monkeypatch
):
    day = time_utils.local_today().isoformat()
    _seed_football_identities()

    connects = []
    real_connect = storage._connect

    def counted_connect():
        conn, db_type = real_connect()
        connects.append((conn, db_type))
        return conn, db_type

    monkeypatch.setattr(storage, "_connect", counted_connect)
    seen = []
    _install_fake_providers(monkeypatch, day, seen, connects)

    result = live_lifecycle.discover(horizon_days=0, start_date=day)

    assert seen == [
        {"sport": "football", "scope_active": False, "connects": 0},
        {"sport": "basketball", "scope_active": False, "connects": 0},
    ]
    # No persistence connection existed while provider acquisition ran.
    assert connects, "persistence must still use a bounded connection"
    assert result["discovered"] == 2
    assert result["tracked"] == 2


def test_postgres_discovery_persists_correctly_and_retries_idempotently(
    disposable_postgres, monkeypatch
):
    day = time_utils.local_today().isoformat()
    _seed_football_identities()
    _install_fake_providers(monkeypatch, day)

    real_persist = live_lifecycle._persist_identity
    persist_drop = {"done": False}

    def persist_with_one_drop(identity):
        if not persist_drop["done"]:
            persist_drop["done"] = True
            scope = lstore._ACTIVE_CONNECTION.get()
            assert scope is not None and scope.conn is not None
            _terminate_backend(disposable_postgres, scope.conn.info.backend_pid)
        return real_persist(identity)

    monkeypatch.setattr(live_lifecycle, "_persist_identity", persist_with_one_drop)

    result = live_lifecycle.discover("football", horizon_days=0, start_date=day)
    assert persist_drop["done"] is True
    assert result["discovered"] == 2
    assert result["new_fixtures"] == 2
    assert result["tracked"] == 2
    assert result["stage_failures"] == []

    rows = lstore.list_lifecycles(limit=100)
    assert {row["lifecycle_id"] for row in rows} == {
        "football:espn_soccer:301",
        "football:espn_soccer:302",
    }
    assert {row["stage"] for row in rows} == {"TRACKED"}
    by_id = {row["provider_fixture_id"]: row for row in rows}
    assert by_id["301"]["home_team_id"] == "football_team_arsenal"
    assert by_id["301"]["away_team_id"] == "football_team_chelsea"
    assert by_id["302"]["home_team_id"] == "football_team_liverpool"
    assert by_id["302"]["away_team_id"] == "football_team_everton"
    assert by_id["301"]["kickoff_at"].endswith("+00:00")

    events = [
        event
        for event in lstore.get_events(limit=1000)
        if event["event_type"] == "fixture_identity_resolved"
    ]
    assert len(events) == 2
    assert {event["lifecycle_id"] for event in events} == {
        "football:espn_soccer:301",
        "football:espn_soccer:302",
    }

    # Now drop the connection during the first identity-event write and retry.
    monkeypatch.setattr(live_lifecycle, "_persist_identity", real_persist)
    real_record_event = lstore.record_event
    event_drop = {"done": False}

    def record_event_with_one_drop(*args, **kwargs):
        event_type = kwargs.get("event_type") or (args[0] if args else None)
        if not event_drop["done"] and event_type == "fixture_identity_resolved":
            event_drop["done"] = True
            scope = lstore._ACTIVE_CONNECTION.get()
            assert scope is not None and scope.conn is not None
            _terminate_backend(disposable_postgres, scope.conn.info.backend_pid)
        return real_record_event(*args, **kwargs)

    monkeypatch.setattr(lstore, "record_event", record_event_with_one_drop)
    second = live_lifecycle.discover("football", horizon_days=0, start_date=day)
    assert event_drop["done"] is True
    assert second["discovered"] == 2
    assert second["new_fixtures"] == 0
    assert second["rediscovered_fixtures"] == 2
    assert second["rows_inserted"] == 0
    assert second["tracked"] == 2

    rows_after = lstore.list_lifecycles(limit=100)
    assert len(rows_after) == 2
    assert {row["stage"] for row in rows_after} == {"TRACKED"}
    events_after = [
        event
        for event in lstore.get_events(limit=1000)
        if event["event_type"] == "fixture_identity_resolved"
    ]
    assert len(events_after) == 2

    # A clean third run still creates no duplicate rows or events.
    monkeypatch.setattr(lstore, "record_event", real_record_event)
    third = live_lifecycle.discover("football", horizon_days=0, start_date=day)
    assert third["discovered"] == 2
    assert third["rows_inserted"] == 0
    assert len(lstore.list_lifecycles(limit=100)) == 2
    assert (
        len(
            [
                event
                for event in lstore.get_events(limit=1000)
                if event["event_type"] == "fixture_identity_resolved"
            ]
        )
        == 2
    )
    # The UTC offset is preserved through every retry cycle.
    assert all(
        dt.datetime.fromisoformat(row["kickoff_at"]).utcoffset() == dt.timedelta(0)
        for row in lstore.list_lifecycles(limit=100)
    )
