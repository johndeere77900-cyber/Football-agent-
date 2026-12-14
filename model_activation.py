"""Durable activation history for promoted model artefacts.

``model_artifacts`` stores only the *current* status of an artefact. That is
enough for live prediction, but not for a point-in-time replay: a row that is
``retired`` today may have been the production model last season, and a row that
is ``active`` today did not exist before it was promoted. Status alone can never
prove that an artefact was genuinely active at a past decision timestamp.

This module records that missing fact. Every promotion opens an interval
(``activated_at``) and retires the open interval of the incumbent
(``deactivated_at``). The start of an interval is never rewritten, so retiring or
replacing an artefact cannot erase when it was active.

Rules:
* An artefact with no recorded interval is *unknown*, not "active since it was
  created". Replay must reject it; nothing here invents a promotion date.
* A replay may use an artefact only when ``activated_at <= decision`` and the
  interval was still open (or ended after) the decision instant.
* Persistence is best effort only in the sense that a PostgreSQL deployment
  without the reviewed migration keeps working: the decision still applies in
  process and the returned record says ``persisted: False``. The replay then
  rejects the artefact, so missing history can never become evidence.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
from typing import Any, Dict, List, Optional

import storage

TABLE = "model_artifact_activations"

_SQLITE_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    activation_id        TEXT PRIMARY KEY,
    version              TEXT NOT NULL,
    sport                TEXT NOT NULL,
    activated_at         TEXT NOT NULL,
    deactivated_at       TEXT,
    reason               TEXT,
    actor                TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_model_activations_sport_version
    ON {TABLE} (sport, version, activated_at);
"""


class ActivationHistoryUnavailable(RuntimeError):
    """Raised when the activation history cannot be established."""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def activation_id(version: str, activated_at: str) -> str:
    """Stable key for one activation, so a repeated promotion is idempotent."""
    blob = f"{version}|{activated_at}".encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def ensure_schema() -> None:
    """Create the local table; a PostgreSQL deployment owns it by migration."""
    conn, db_type = storage._connect()
    try:
        with contextlib.closing(conn.cursor()) as cur:
            if db_type == "postgres":
                cur.execute("SELECT to_regclass(%s)", (f"public.{TABLE}",))
                if cur.fetchone()[0] is None:
                    raise ActivationHistoryUnavailable(
                        f"{TABLE} is absent from PostgreSQL; apply the reviewed "
                        "migration before relying on historical activation."
                    )
                return
            conn.executescript(_SQLITE_DDL)
            conn.commit()
    finally:
        conn.close()


def _placeholders(db_type: str) -> str:
    return "%s" if db_type == "postgres" else "?"


def activation_record(
    version: str,
    sport: str,
    *,
    activated_at: Optional[str] = None,
    reason: Optional[str] = None,
    actor: str = "system",
) -> Dict[str, Any]:
    """The row one activation writes. Validation happens here, once."""
    if not isinstance(version, str) or not version.strip():
        raise ValueError("version must be a non-empty string")
    if not isinstance(sport, str) or not sport.strip():
        raise ValueError("sport must be a non-empty string")
    at = activated_at or _now()
    return {
        "activation_id": activation_id(version, at),
        "version": version,
        "sport": sport,
        "activated_at": at,
        "deactivated_at": None,
        "reason": reason,
        "actor": actor,
        "persisted": False,
    }


def _insert_activation(cur: Any, db_type: str, record: Dict[str, Any]) -> None:
    """Write one interval with the caller's cursor. Never commits."""
    values = (
        record["activation_id"],
        record["version"],
        record["sport"],
        record["activated_at"],
        None,
        record["reason"],
        record["actor"],
    )
    if db_type == "postgres":
        cur.execute(
            f"INSERT INTO {TABLE} (activation_id, version, sport, activated_at,"
            " deactivated_at, reason, actor) VALUES (%s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (activation_id) DO NOTHING",
            values,
        )
    else:
        cur.execute(
            f"INSERT OR IGNORE INTO {TABLE} (activation_id, version, sport,"
            " activated_at, deactivated_at, reason, actor)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            values,
        )


def _close_open_interval(
    cur: Any, db_type: str, version: str, sport: str, at: str, reason: Optional[str]
) -> int:
    """Close the newest open interval. The start timestamp is not touched."""
    placeholders = _placeholders(db_type)
    cur.execute(
        f"UPDATE {TABLE} SET deactivated_at = {placeholders}, reason ="
        f" COALESCE({placeholders}, reason) WHERE activation_id = ("
        f"SELECT activation_id FROM {TABLE} WHERE version = {placeholders}"
        f" AND sport = {placeholders} AND deactivated_at IS NULL"
        " ORDER BY activated_at DESC LIMIT 1)",
        (at, reason, version, sport),
    )
    return int(cur.rowcount or 0)


def open_interval(
    cur: Any, db_type: str, version: str, sport: str
) -> Optional[Dict[str, Any]]:
    """The newest open interval for one version, or None."""
    placeholders = _placeholders(db_type)
    cur.execute(
        f"SELECT activation_id, activated_at FROM {TABLE}"
        f" WHERE version = {placeholders} AND sport = {placeholders}"
        " AND deactivated_at IS NULL ORDER BY activated_at DESC LIMIT 1",
        (version, sport),
    )
    row = cur.fetchone()
    if not row:
        return None
    return {"activation_id": row[0], "activated_at": row[1]}


def has_history(cur: Any, db_type: str, version: str, sport: str) -> bool:
    """Whether any interval, open or closed, exists for one version."""
    placeholders = _placeholders(db_type)
    cur.execute(
        f"SELECT 1 FROM {TABLE} WHERE version = {placeholders}"
        f" AND sport = {placeholders} LIMIT 1",
        (version, sport),
    )
    return cur.fetchone() is not None


def interval_is_closed(
    cur: Any, db_type: str, interval_id: str, deactivated_at: str
) -> bool:
    """Whether one interval carries exactly the close timestamp it should."""
    placeholders = _placeholders(db_type)
    cur.execute(
        f"SELECT deactivated_at FROM {TABLE} WHERE activation_id = {placeholders}",
        (interval_id,),
    )
    row = cur.fetchone()
    return bool(row) and row[0] == deactivated_at


def activation_is_persisted(cur: Any, db_type: str, interval_id: str) -> bool:
    """Whether the activation row is readable in the caller's transaction."""
    placeholders = _placeholders(db_type)
    cur.execute(
        f"SELECT 1 FROM {TABLE} WHERE activation_id = {placeholders}",
        (interval_id,),
    )
    return cur.fetchone() is not None


def record_activation(
    version: str,
    sport: str,
    *,
    activated_at: Optional[str] = None,
    reason: Optional[str] = None,
    actor: str = "system",
    connection: Optional[Any] = None,
) -> Dict[str, Any]:
    """Open an activation interval for ``version``. Never rewrites an old one.

    With ``connection=(conn, db_type)`` the insert joins the caller's open
    transaction and is not committed here, so a promotion can write the status
    and the interval together or not at all. The caller must have called
    ``ensure_schema`` first and must verify and commit.
    """
    record = activation_record(
        version, sport, activated_at=activated_at, reason=reason, actor=actor
    )
    if connection is not None:
        conn, db_type = connection
        with contextlib.closing(conn.cursor()) as cur:
            _insert_activation(cur, db_type, record)
        record["persisted"] = True
        return record
    conn = None
    try:
        conn, db_type = storage._connect()
        with contextlib.closing(conn.cursor()) as cur:
            if db_type == "postgres":
                cur.execute("SELECT to_regclass(%s)", (f"public.{TABLE}",))
                if cur.fetchone()[0] is None:
                    record["persist_error"] = "ACTIVATION_TABLE_MISSING"
                    return record
            else:
                conn.executescript(_SQLITE_DDL)
            _insert_activation(cur, db_type, record)
        conn.commit()
        record["persisted"] = True
    except Exception as exc:  # pragma: no cover - defensive, never leaks the DSN
        record["persist_error"] = type(exc).__name__
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return record


def record_deactivation(
    version: str,
    sport: str,
    *,
    deactivated_at: Optional[str] = None,
    reason: Optional[str] = None,
    connection: Optional[Any] = None,
) -> Dict[str, Any]:
    """Close the open interval for ``version``, keeping its start intact.

    ``connection=(conn, db_type)`` joins the caller's transaction; see
    ``record_activation``.
    """
    if not isinstance(version, str) or not version.strip():
        raise ValueError("version must be a non-empty string")
    if not isinstance(sport, str) or not sport.strip():
        raise ValueError("sport must be a non-empty string")
    at = deactivated_at or _now()
    record: Dict[str, Any] = {
        "version": version,
        "sport": sport,
        "deactivated_at": at,
        "reason": reason,
        "closed": False,
        "persisted": False,
    }
    if connection is not None:
        conn, db_type = connection
        with contextlib.closing(conn.cursor()) as cur:
            record["closed"] = bool(
                _close_open_interval(cur, db_type, version, sport, at, reason)
            )
        record["persisted"] = True
        return record
    conn = None
    try:
        conn, db_type = storage._connect()
        with contextlib.closing(conn.cursor()) as cur:
            if db_type == "postgres":
                cur.execute("SELECT to_regclass(%s)", (f"public.{TABLE}",))
                if cur.fetchone()[0] is None:
                    record["persist_error"] = "ACTIVATION_TABLE_MISSING"
                    return record
            else:
                conn.executescript(_SQLITE_DDL)
            record["closed"] = bool(
                _close_open_interval(cur, db_type, version, sport, at, reason)
            )
        conn.commit()
        record["persisted"] = True
    except Exception as exc:  # pragma: no cover - defensive, never leaks the DSN
        record["persist_error"] = type(exc).__name__
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return record


def list_activations(
    sport: Optional[str] = None, version: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Every recorded activation interval, oldest first.

    Raises ``ActivationHistoryUnavailable`` when the history cannot be read: a
    missing table is a failure, never an empty history.
    """
    conn = None
    try:
        ensure_schema()
        conn, db_type = storage._connect()
        with contextlib.closing(conn.cursor()) as cur:
            if db_type == "postgres":
                placeholders = "%s"
            else:
                placeholders = "?"
            query = (
                f"SELECT activation_id, version, sport, activated_at,"
                f" deactivated_at, reason, actor FROM {TABLE}"
            )
            clauses: List[str] = []
            params: List[Any] = []
            if sport is not None:
                clauses.append(f"sport = {placeholders}")
                params.append(sport)
            if version is not None:
                clauses.append(f"version = {placeholders}")
                params.append(version)
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            cur.execute(query + " ORDER BY activated_at ASC, version ASC", tuple(params))
            rows = cur.fetchall()
    except ActivationHistoryUnavailable:
        raise
    except Exception as exc:
        raise ActivationHistoryUnavailable(
            f"activation history unavailable: {type(exc).__name__}"
        ) from None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return [
        {
            "activation_id": row[0],
            "version": row[1],
            "sport": row[2],
            "activated_at": row[3],
            "deactivated_at": row[4],
            "reason": row[5],
            "actor": row[6],
        }
        for row in rows
    ]


__all__ = [
    "TABLE",
    "ActivationHistoryUnavailable",
    "activation_id",
    "activation_is_persisted",
    "activation_record",
    "ensure_schema",
    "has_history",
    "interval_is_closed",
    "list_activations",
    "open_interval",
    "record_activation",
    "record_deactivation",
]
