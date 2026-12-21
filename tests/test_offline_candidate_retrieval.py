"""Focused regression tests for explicit read-only candidate retrieval.

All database behaviour is mocked. These tests prove fail-closed control flow
only; they never connect to Neon and never read a real secret.
"""

from __future__ import annotations

import json
import sys

import pytest

import historical_dataset_pipeline as pipeline
import offline_candidate_retrieval as retrieval

PRODUCTION_METADATA = (
    "neondb",
    "football_audit_ro",
    "10.0.0.1",
    "dark-hall-82163232",
    "br-long-mountain-b5zwly7k",
    "ep-test-endpoint",
)
PARAMS = {"kind": "football_poisson_strengths", "league_home_goals": 1.4}


@pytest.fixture(autouse=True)
def _signing_env(monkeypatch):
    monkeypatch.setenv(pipeline.MANIFEST_KEY_ENV, "test-only-candidate-bundle-key-0123456789")
    monkeypatch.setenv(pipeline.MANIFEST_KEY_ID_ENV, "test-only-key-v1")
    monkeypatch.delenv(pipeline.MANIFEST_TRUSTED_KEYS_ENV, raising=False)


def _artifact_row(version="football-candidate-test", sport="football", status="candidate"):
    return (
        version,
        sport,
        status,
        "2026-12-20T09:28:43+00:00",
        "2026-12-20T09:28:43+00:00",
        "candidate-football-fingerprint",
        json.dumps(PARAMS),
        None,
        "features-v1",
    )


def _connection(
    *,
    metadata=PRODUCTION_METADATA,
    transaction_state="on",
    default_state="on",
    violations=(),
    artifact_rows=None,
    read_only_error=None,
):
    rows = (
        [_artifact_row("football-candidate-test", "football")]
        + [_artifact_row("basketball-candidate-test", "basketball")]
        if artifact_rows is None
        else artifact_rows
    )

    class FakeCursor:
        def __init__(self, connection):
            self.connection = connection
            self._rows = []

        description = ()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params=()):
            self.connection.statements.append(sql)
            if sql.strip().startswith("SET TRANSACTION READ ONLY"):
                self._rows = []
            elif "transaction_read_only" in sql and "current_database()" not in sql:
                self._rows = [(transaction_state, default_state)]
            elif "has_table_privilege" in sql:
                self._rows = [(violation,) for violation in violations]
            elif "current_database()" in sql and "current_setting" in sql:
                self._rows = [metadata]
            elif "model_artifacts" in sql:
                sport = params[0] if params else None
                self._rows = [row for row in rows if row[1] == sport]
            else:
                self._rows = []

        def fetchall(self):
            return list(self._rows)

    class FakeConnection:
        def __init__(self):
            self.statements = []
            self._read_only = False
            self.commit_called = False
            self.rollback_called = False
            self.closed = False

        @property
        def read_only(self):
            return self._read_only

        @read_only.setter
        def read_only(self, value):
            if read_only_error is not None:
                raise read_only_error
            self._read_only = bool(value)

        def cursor(self):
            return FakeCursor(self)

        def rollback(self):
            self.rollback_called = True

        def commit(self):
            self.commit_called = True

        def close(self):
            self.closed = True

    return FakeConnection()


def test_missing_read_only_dsn_fails_closed(monkeypatch):
    monkeypatch.delenv(retrieval.DSN_ENV, raising=False)
    with pytest.raises(retrieval.CandidateRetrievalError, match="is not set"):
        retrieval.retrieve_candidate_bundle()


def test_no_sqlite_fallback_when_driver_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(retrieval.CandidateRetrievalError, match="no SQLite fallback"):
        retrieval.retrieve_candidate_bundle(dsn="postgresql://example/db")


def test_connection_failure_fails_closed(monkeypatch):
    class _BrokenDriver:
        @staticmethod
        def connect(*_args, **_kwargs):
            raise OSError("connection refused")

    monkeypatch.setitem(sys.modules, "psycopg", _BrokenDriver)
    with pytest.raises(retrieval.CandidateRetrievalError, match="connection failed"):
        retrieval.retrieve_candidate_bundle(dsn="postgresql://example/db")


def test_read_only_transaction_failure_fails_closed():
    connection = _connection(transaction_state="off")
    with pytest.raises(retrieval.CandidateRetrievalError, match="not read-only"):
        retrieval.retrieve_candidate_bundle(connection=connection)


def test_read_only_role_with_write_privilege_fails_closed():
    connection = _connection(violations=("table public.model_artifacts UPDATE",))
    with pytest.raises(retrieval.CandidateRetrievalError, match="read-only role"):
        retrieval.retrieve_candidate_bundle(connection=connection)


def test_missing_database_identity_fails_closed():
    metadata = ("neondb", "football_audit_ro", "10.0.0.1", "", "", "ep-test-endpoint")
    connection = _connection(metadata=metadata)
    with pytest.raises(retrieval.CandidateRetrievalError, match="identity"):
        retrieval.retrieve_candidate_bundle(connection=connection)


def test_wrong_project_identity_fails_closed():
    metadata = list(PRODUCTION_METADATA)
    metadata[3] = "another-project"
    connection = _connection(metadata=tuple(metadata))
    with pytest.raises(retrieval.CandidateRetrievalError, match="project identity"):
        retrieval.retrieve_candidate_bundle(connection=connection)


def test_missing_candidate_artifact_fails_closed():
    connection = _connection(artifact_rows=[])
    with pytest.raises(retrieval.CandidateRetrievalError, match="no candidate artifact"):
        retrieval.retrieve_candidate_bundle(connection=connection)


def test_read_only_retrieval_never_writes_or_commits():
    connection = _connection()
    bundle = retrieval.retrieve_candidate_bundle(connection=connection)

    assert connection.commit_called is False
    assert connection.read_only is True
    for statement in connection.statements:
        normalized = statement.strip().upper()
        assert (
            normalized.startswith("SELECT")
            or normalized.startswith("WITH ")
            or normalized.startswith("SET ")
        )
        assert "INSERT" not in normalized
        assert "UPDATE " not in normalized
        assert "DELETE" not in normalized

    assert bundle["source_database"]["verification_status"] == "VERIFIED"
    assert [item["version"] for item in bundle["artifacts"]] == [
        "football-candidate-test",
        "basketball-candidate-test",
    ]
    # Parameters travel in the signed bundle, never in console output.
    assert json.dumps(bundle["artifacts"][0]["params"], sort_keys=True) == json.dumps(
        PARAMS, sort_keys=True
    )


def test_bundle_verifies_with_trusted_keys_only(monkeypatch):
    connection = _connection()
    bundle = retrieval.retrieve_candidate_bundle(connection=connection)

    # Simulate the second job: only the trusted-key ring is configured.
    trusted = {bundle["key_id"]: pipeline._require_manifest_secret(
        "test-only-candidate-bundle-key-0123456789", label="trusted key"
    )}
    monkeypatch.delenv(pipeline.MANIFEST_KEY_ENV, raising=False)
    monkeypatch.delenv(pipeline.MANIFEST_KEY_ID_ENV, raising=False)
    monkeypatch.setenv(pipeline.MANIFEST_TRUSTED_KEYS_ENV, json.dumps(trusted))

    trust = retrieval.verify_candidate_bundle(bundle)
    assert trust["bundle_id"] == bundle["bundle_id"]
    assert len(trust["artifacts"]) == 2
    assert retrieval.select_candidate(trust, "football")["sport"] == "football"


def test_untampered_bundle_round_trip_is_deterministic():
    bundle = retrieval.retrieve_candidate_bundle(connection=_connection())
    again = retrieval.retrieve_candidate_bundle(
        connection=_connection(), retrieved_at=bundle["retrieved_at"]
    )
    assert bundle == again
