"""Append-only audit trail for provider capability verification decisions.

``provider_registry.record_capability_verification()`` is the only path that can
promote a capability out of ``PARTIALLY_VERIFIED`` or ``UNAVAILABLE``. A decision
that reopens a provider is a production-impacting change, so it must leave a
durable record of *what* was verified, *which* fields the evidence covered and
*why* the capability was closed or reopened.

The table below is additive and never updated or deleted from: every call
appends one row keyed by a digest of the decision, so replaying an identical
decision is idempotent instead of duplicating history. The PostgreSQL DDL is
proposed in ``migrations/phase2_lifecycle_postgres.sql`` and is never executed
against production by the application; the local SQLite table is created lazily
so tests and development runs exercise the same code path.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
from typing import Any, Dict, Iterable, List, Optional

import secret_redaction
import storage

TABLE = "provider_capability_audit"

_SQLITE_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    event_id                 TEXT PRIMARY KEY,
    recorded_at              TEXT NOT NULL,
    provider                 TEXT NOT NULL,
    context                  TEXT NOT NULL,
    ok                       INTEGER NOT NULL,
    verified_fields_json     TEXT NOT NULL,
    verified_capabilities_json TEXT NOT NULL,
    evidence                 TEXT,
    evidence_source          TEXT,
    observed_at              TEXT,
    failure_category         TEXT,
    actor                    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_capability_audit_provider
    ON {TABLE} (provider, context, recorded_at);
"""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def verification_event_id(
    provider: str,
    context: str,
    *,
    ok: bool,
    verified_fields: Iterable[str] = (),
    verified_capabilities: Iterable[str] = (),
    evidence: Any = None,
    observed_at: Optional[str] = None,
) -> str:
    """Stable digest of one decision, used as the idempotency key."""
    payload = {
        "provider": provider,
        "context": context,
        "ok": bool(ok),
        "verified_fields": sorted(str(f) for f in verified_fields),
        "verified_capabilities": sorted(str(c) for c in verified_capabilities),
        "evidence": evidence,
        "observed_at": observed_at,
    }
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def record_verification_event(
    provider: str,
    context: str,
    *,
    ok: bool,
    verified_fields: Iterable[str] = (),
    verified_capabilities: Iterable[str] = (),
    evidence: Any = None,
    evidence_source: Optional[str] = None,
    observed_at: Optional[str] = None,
    failure_category: Optional[str] = None,
    actor: str = "system",
) -> Dict[str, Any]:
    """Append one verification/closure decision and return the recorded row.

    The returned mapping always describes the decision. ``persisted`` reports
    whether it reached durable storage: a PostgreSQL deployment that has not yet
    applied the reviewed migration keeps working (the decision still applies in
    process) but says so explicitly instead of pretending it was recorded.
    """
    fields = [str(f) for f in verified_fields]
    capabilities = [str(c) for c in verified_capabilities]
    evidence_text = None
    if isinstance(evidence, str):
        evidence_text = secret_redaction.redact_secrets(evidence.strip())
    elif evidence is not None:
        evidence_text = secret_redaction.redact_secrets(
            json.dumps(evidence, sort_keys=True, default=str)
        )
    event = {
        "event_id": verification_event_id(
            provider,
            context,
            ok=ok,
            verified_fields=fields,
            verified_capabilities=capabilities,
            evidence=evidence,
            observed_at=observed_at,
        ),
        "recorded_at": _now(),
        "provider": provider,
        "context": context,
        "ok": bool(ok),
        "verified_fields": fields,
        "verified_capabilities": capabilities,
        "evidence": evidence_text,
        "evidence_source": evidence_source,
        "observed_at": observed_at,
        "failure_category": failure_category,
        "actor": actor,
        "persisted": False,
    }

    conn = None
    try:
        conn, db_type = storage._connect()
        with contextlib.closing(conn.cursor()) as cur:
            if db_type == "postgres":
                cur.execute("SELECT to_regclass(%s)", (f"public.{TABLE}",))
                if cur.fetchone()[0] is None:
                    # Schema is owned by the reviewed migration, never created
                    # here. The decision still applies for this process.
                    return event
                cur.execute(
                    f"INSERT INTO {TABLE} (event_id, recorded_at, provider, context, ok,"
                    " verified_fields_json, verified_capabilities_json, evidence,"
                    " evidence_source, observed_at, failure_category, actor)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT (event_id) DO NOTHING",
                    (
                        event["event_id"],
                        event["recorded_at"],
                        provider,
                        context,
                        bool(ok),
                        json.dumps(fields, sort_keys=True),
                        json.dumps(capabilities, sort_keys=True),
                        evidence_text,
                        evidence_source,
                        observed_at,
                        failure_category,
                        actor,
                    ),
                )
            else:
                conn.executescript(_SQLITE_DDL)
                conn.execute(
                    f"INSERT OR IGNORE INTO {TABLE} (event_id, recorded_at, provider,"
                    " context, ok, verified_fields_json, verified_capabilities_json,"
                    " evidence, evidence_source, observed_at, failure_category, actor)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        event["event_id"],
                        event["recorded_at"],
                        provider,
                        context,
                        1 if ok else 0,
                        json.dumps(fields, sort_keys=True),
                        json.dumps(capabilities, sort_keys=True),
                        evidence_text,
                        evidence_source,
                        observed_at,
                        failure_category,
                        actor,
                    ),
                )
            conn.commit()
        event["persisted"] = True
    except Exception as exc:  # pragma: no cover - defensive, never leaks the DSN
        event["persist_error"] = type(exc).__name__
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return event


def list_verification_events(
    provider: Optional[str] = None, limit: int = 100
) -> List[Dict[str, Any]]:
    """Read the audit trail, newest first (in-memory SQLite is also supported)."""
    conn = None
    rows: List[Dict[str, Any]] = []
    try:
        conn, db_type = storage._connect()
        with contextlib.closing(conn.cursor()) as cur:
            if db_type == "postgres":
                cur.execute("SELECT to_regclass(%s)", (f"public.{TABLE}",))
                if cur.fetchone()[0] is None:
                    return []
                query = (
                    f"SELECT event_id, recorded_at, provider, context, ok,"
                    " verified_fields_json, verified_capabilities_json, evidence,"
                    " evidence_source, observed_at, failure_category, actor"
                    f" FROM {TABLE}"
                )
                params: tuple = ()
                if provider:
                    query += " WHERE provider = %s"
                    params = (provider,)
                cur.execute(query + " ORDER BY recorded_at DESC LIMIT %s", params + (int(limit),))
            else:
                conn.executescript(_SQLITE_DDL)
                query = (
                    f"SELECT event_id, recorded_at, provider, context, ok,"
                    " verified_fields_json, verified_capabilities_json, evidence,"
                    " evidence_source, observed_at, failure_category, actor"
                    f" FROM {TABLE}"
                )
                params = ()
                if provider:
                    query += " WHERE provider = ?"
                    params = (provider,)
                cur.execute(query + " ORDER BY recorded_at DESC LIMIT ?", params + (int(limit),))
            for row in cur.fetchall():
                rows.append(
                    {
                        "event_id": row[0],
                        "recorded_at": row[1],
                        "provider": row[2],
                        "context": row[3],
                        "ok": bool(row[4]),
                        "verified_fields": json.loads(row[5] or "[]"),
                        "verified_capabilities": json.loads(row[6] or "[]"),
                        "evidence": row[7],
                        "evidence_source": row[8],
                        "observed_at": row[9],
                        "failure_category": row[10],
                        "actor": row[11],
                    }
                )
    except Exception:
        return rows
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return rows


__all__ = ["record_verification_event", "list_verification_events", "verification_event_id"]
