"""PostgreSQL concurrency verification for the historical simulation ledger.

These tests use a disposable PostgreSQL database (never Neon). They prove
real multi-session behaviour that SQLite cannot establish.
"""

import threading
import uuid

import pytest

import config
import historical_simulation_ledger as hsl
import storage


def _ledger_record(run="run-1", key="fixture-1"):
    return {
        "simulation_run_id": run,
        "logical_fixture_key": key,
        "sport": "football",
        "competition": "39",
        "kickoff_at": "2025-01-01T15:00:00+00:00",
        "decision_timestamp": "2025-01-01T15:00:00+00:00",
        "fold_id": 1,
        "training_cutoff": "2025-01-01T15:00:00+00:00",
        "market": "match_result",
        "selection": "home_win",
        "line": None,
        "probabilities": {"home_win": 0.6},
        "actual_outcome": {"won": True},
        "settlement_status": "SETTLED",
        "model_version": "model-v1",
        "feature_version": "feature-v1",
        "source_provenance": {"model_family": "production"},
    }


MIGRATION = None


@pytest.fixture()
def postgres_ledger_backend(tmp_path, monkeypatch):
    import os

    admin_dsn = os.environ.get("TEST_POSTGRES_DSN") or ""
    server = None
    created_database = None
    if admin_dsn:
        import psycopg
        from psycopg import conninfo

        name = "ledger_" + uuid.uuid4().hex[:12]
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=15) as admin:
            admin.execute(f'CREATE DATABASE "{name}"')
        created_database = name
        uri = conninfo.make_conninfo(admin_dsn, dbname=name)
    else:
        pgserver = pytest.importorskip(
            "pgserver",
            reason="set TEST_POSTGRES_DSN or install pgserver for disposable PostgreSQL verification",
        )
        server = pgserver.get_server(str(tmp_path / "pgdata"), cleanup_mode="stop")
        uri = server.get_uri()

    monkeypatch.setattr(config, "NEON_DATABASE_URL", uri)
    monkeypatch.setattr(config, "ENVIRONMENT", "development")
    monkeypatch.setattr(config, "REQUIRE_NEON", False)
    storage.init_db()
    migration_path = (
        __import__("pathlib").Path(__file__).resolve().parent.parent
        / "migrations"
        / "historical_simulation_ledger_postgres.sql"
    )
    import psycopg

    with open(migration_path, encoding="utf-8") as handle:
        ddl = handle.read()
    with psycopg.connect(uri, autocommit=True, connect_timeout=15) as conn:
        with conn.cursor() as cur:
            cur.execute(ddl)
    hsl.ensure_schema()
    try:
        yield uri
    finally:
        if created_database:
            with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=15) as admin:
                admin.execute(f'DROP DATABASE IF EXISTS "{created_database}" WITH (FORCE)')
        elif server is not None:
            server.cleanup()


def test_postgres_identical_concurrent_records_are_idempotent(postgres_ledger_backend):
    run = "run-" + uuid.uuid4().hex
    base = _ledger_record(run=run)
    base["record_key"] = hsl.record_key(base)

    results = []
    errors = []

    def worker():
        barrier.wait()
        try:
            results.append(hsl.persist_records([dict(base)]))
        except Exception as exc:  # noqa: BLE001 - report exact failure
            errors.append(exc)

    barrier = threading.Barrier(2)
    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors
    assert len(results) == 2
    assert sorted((r["inserted"], r["existing"]) for r in results) == [(0, 1), (1, 0)]
    rows = hsl.get_records(run)
    assert len(rows) == 1


def test_postgres_conflicting_concurrent_records_raise(postgres_ledger_backend):
    run = "run-" + uuid.uuid4().hex
    base = _ledger_record(run=run)
    base["record_key"] = hsl.record_key(base)

    conflicting = dict(base)
    conflicting["probabilities"] = {"home_win": 0.1}
    conflicting["record_key"] = base["record_key"]

    outcomes = []
    errors = []

    def worker(payload):
        barrier.wait()
        try:
            outcomes.append(hsl.persist_records([dict(payload)]))
        except Exception as exc:  # noqa: BLE001 - report exact failure
            errors.append(exc)

    barrier = threading.Barrier(2)
    threads = [
        threading.Thread(target=worker, args=(base,)),
        threading.Thread(target=worker, args=(conflicting,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(errors) == 1
    assert isinstance(errors[0], hsl.HistoricalSimulationConflict)
    assert len(outcomes) == 1
    assert outcomes[0]["inserted"] == 1
    rows = hsl.get_records(run)
    assert len(rows) == 1
