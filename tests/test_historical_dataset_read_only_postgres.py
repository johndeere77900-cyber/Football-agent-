"""Genuine PostgreSQL tests for the read-only export privilege probe.

These tests use a disposable local PostgreSQL server only. They run when
``TEST_POSTGRES_DSN`` names a database whose user may create roles and
databases; otherwise they are skipped. They never use Neon and never touch a
production database. Every role, database, schema and table they create is
unique per run and dropped afterwards.
"""

from __future__ import annotations

import os
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")

import historical_dataset_pipeline as pipeline  # noqa: E402

DSN_ENV = "TEST_POSTGRES_DSN"


class _ProbeEnvironment:
    def __init__(self, dsn, dbname, roles, scratch_table):
        self.dsn = dsn
        self.dbname = dbname
        self.roles = roles
        self.scratch_table = scratch_table

    def admin_connection(self):
        return psycopg.connect(self.dsn, dbname=self.dbname, autocommit=True)

    def read_only_connection(self):
        return psycopg.connect(
            self.dsn,
            dbname=self.dbname,
            user=self.roles["reader"],
            password="probe-password",
            autocommit=False,
            options=pipeline.READ_ONLY_CONNECTION_OPTIONS,
        )

    def revoke_elevation(self):
        """Remove the nested memberships and all write privileges."""
        admin = self.admin_connection()
        try:
            admin.execute('DROP SCHEMA IF EXISTS audit_scratch CASCADE')
            admin.execute(
                f'REVOKE "{self.roles["mid"]}" FROM "{self.roles["reader"]}"'
            )
            admin.execute(
                f'REVOKE "{self.roles["parent"]}" FROM "{self.roles["mid"]}"'
            )
        finally:
            admin.close()


def _fetch_via(connection):
    def _fetch(sql, params=()):
        with connection.cursor() as cur:
            cur.execute(sql, params)
            if getattr(cur, "description", ()) is None:
                return []
            return list(cur.fetchall())

    return _fetch


@pytest.fixture()
def probe_environment():
    dsn = os.environ.get(DSN_ENV)
    if not dsn:
        pytest.skip(f"set {DSN_ENV} to a disposable local PostgreSQL DSN")

    suffix = uuid.uuid4().hex[:10]
    dbname = f"dataset_ro_probe_{suffix}"
    roles = {
        "suffix": suffix,
        "reader": f"probe_reader_{suffix}",
        "mid": f"probe_mid_{suffix}",
        "parent": f"probe_parent_{suffix}",
    }
    scratch_table = f"audit_scratch.probe_raw_{suffix}"

    admin = psycopg.connect(dsn, autocommit=True)
    try:
        admin.execute(f'CREATE DATABASE "{dbname}"')
    finally:
        admin.close()

    admin = psycopg.connect(dsn, dbname=dbname, autocommit=True)
    try:
        # A two-level membership chain: reader -> mid -> parent, where the
        # outer role holds an elevated attribute.
        admin.execute(f'CREATE ROLE "{roles["reader"]}" LOGIN PASSWORD '
                      "'probe-password'")
        admin.execute(f'CREATE ROLE "{roles["mid"]}" NOLOGIN')
        admin.execute(f'CREATE ROLE "{roles["parent"]}" NOLOGIN CREATEDB')
        admin.execute(f'GRANT "{roles["parent"]}" TO "{roles["mid"]}"')
        admin.execute(f'GRANT "{roles["mid"]}" TO "{roles["reader"]}"')

        for table in pipeline.REQUIRED_TABLES:
            admin.execute(f'CREATE TABLE public."{table}" (id integer)')
        admin.execute(
            f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{roles["reader"]}"'
        )

        # Write privilege outside the public schema.
        admin.execute("CREATE SCHEMA audit_scratch")
        admin.execute(
            f'CREATE TABLE audit_scratch."probe_raw_{suffix}" (id integer)'
        )
        admin.execute(
            f'GRANT INSERT ON audit_scratch."probe_raw_{suffix}" '
            f'TO "{roles["reader"]}"'
        )
    finally:
        admin.close()

    environment = _ProbeEnvironment(dsn, dbname, roles, scratch_table)
    try:
        yield environment
    finally:
        try:
            maintenance = psycopg.connect(dsn, autocommit=True)
            try:
                maintenance.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()",
                    (dbname,),
                )
                maintenance.execute(f'DROP DATABASE IF EXISTS "{dbname}"')
                for role in (roles["reader"], roles["mid"], roles["parent"]):
                    maintenance.execute(f'DROP ROLE IF EXISTS "{role}"')
            finally:
                maintenance.close()
        except Exception:  # pragma: no cover - cleanup must not mask a result
            pass


def test_nested_membership_and_foreign_schema_write_are_detected(probe_environment):
    environment = probe_environment
    connection = environment.read_only_connection()
    try:
        fetch = _fetch_via(connection)
        pipeline._establish_read_only_transaction(connection, fetch)
        with pytest.raises(
            pipeline.DatasetValidationError,
            match="read-only role can write or owns required objects",
        ) as excinfo:
            pipeline._assert_read_only_privileges(
                fetch, pipeline.REQUIRED_TABLE_IDENTITIES
            )
        message = str(excinfo.value)
        # Direct membership (level 1) and nested membership (level 2).
        assert f"membership {environment.roles['mid']}" in message
        assert (
            f"inherited membership level 2 {environment.roles['parent']}" in message
        )
        # The elevated attribute is inherited through the nested chain.
        assert (
            f"inherited role {environment.roles['parent']} CREATEDB" in message
        )
        # The write privilege is outside the public schema.
        assert f"table {environment.scratch_table} INSERT" in message
    finally:
        connection.close()


def test_clean_role_probe_passes_and_schema_qualification_is_enforced(
    probe_environment,
):
    environment = probe_environment
    environment.revoke_elevation()
    connection = environment.read_only_connection()
    try:
        fetch = _fetch_via(connection)
        pipeline._establish_read_only_transaction(connection, fetch)
        # No violation: the role holds SELECT only and inherits nothing.
        pipeline._assert_read_only_privileges(
            fetch, pipeline.REQUIRED_TABLE_IDENTITIES
        )
        # A required table must be schema-qualified and must exist.
        with pytest.raises(
            pipeline.DatasetValidationError, match="unqualified required table"
        ):
            pipeline._assert_read_only_privileges(fetch, ("historical_fixtures",))
        with pytest.raises(
            pipeline.DatasetValidationError, match="missing required table"
        ):
            pipeline._assert_read_only_privileges(
                fetch, ("public.not_a_dataset_table",)
            )
    finally:
        connection.close()


def test_refused_export_rolls_back_on_every_failure_path(probe_environment):
    environment = probe_environment
    connection = environment.read_only_connection()
    try:
        # The privilege check refuses; the finally block must roll back. An
        # un-rolled-back transaction would stay INTRANS.
        with pytest.raises(
            pipeline.DatasetValidationError, match="read-only role can write"
        ):
            pipeline.export_from_connection("football", connection)
        assert connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE

        # The same connection is still usable: a SELECT succeeds.
        with connection.cursor() as cur:
            cur.execute("SELECT current_setting('transaction_read_only')")
            assert cur.fetchall() == [("on",)]
    finally:
        connection.close()
