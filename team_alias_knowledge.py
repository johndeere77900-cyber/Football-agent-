"""
Durable canonical team alias knowledge and competition identity coverage.

Why this module exists
----------------------
``team_identity`` resolves providers to canonical teams, but the knowledge it
uses was spread across three places with different lifetimes:

* ``config.FOOTBALL_CANONICAL_TEAM_ALIASES`` / ``BASKETBALL_...`` -- hardcoded.
* ``team_identities`` -- durable, but keyed by provider team id, so it cannot
  hold a name-only alias such as "psg" or "ath madrid".
* ``sports_knowledge/*.json`` -- durable edition catalogues.

This module gives that knowledge one auditable home and one coverage report.
Every alias row records sport, competition scope, canonical team id, provider,
provider team id, normalized alias, display name, source, verification status
and timestamps -- exactly the shape a reviewer needs to audit a mapping without
reading code.

Storage contract
----------------
``storage.init_db()`` already creates its own tables idempotently on both
SQLite and PostgreSQL, so this table follows that same established pattern:
``ensure_schema()`` runs an idempotent ``CREATE TABLE IF NOT EXISTS`` plus two
indexes and never alters an existing object. ``migrations/team_alias_knowledge_postgres.sql``
carries the identical definition for review and parity.

A read never requires the table: when it is absent (a fresh local database, or
a deployment that has not run ``ensure_schema()`` yet) the registry is rebuilt
from ``team_identities`` + config + catalogue, and ``schema_status()`` reports
``mode: derived`` so a reader can tell which source answered.

Nothing here reassigns or deletes an existing identity. ``record_alias`` refuses
to move a name that is already bound to a different canonical team.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import config
import storage

logger = logging.getLogger(__name__)

TABLE = "team_aliases"
_SCHEMA_READY_FOR: set = set()
# Both caches are keyed by the configured store so a process that switches
# database (tests, local SQLite, production Neon) never reuses another store's
# knowledge.
_SCHEMA_STATUS_CACHE: Dict[Any, Dict[str, Any]] = {}
_ALIAS_CACHE: Dict[Any, List[Dict[str, Any]]] = {}

# An alias that is inferred from a provider mapping is verified by construction:
# the provider itself supplied the id/name pair. Anything derived from a static
# dictionary or catalogue is only "configured" until a run resolves it.
VALID_SOURCES = {"observed_identity", "configured_alias", "knowledge_catalogue", "manual"}
VALID_VERIFICATION = {"verified", "configured", "unverified", "conflict"}

GLOBAL_SCOPE = "all"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _store_key() -> Tuple[str, str]:
    """Identity of the configured store, used to key the module caches."""
    if storage.is_neon():
        return (
            "postgres",
            str(getattr(config, "NEON_DATABASE_URL", None) or os.environ.get("NEON_DATABASE_URL") or ""),
        )
    return ("sqlite", str(getattr(config, "DB_PATH", "")))


def _dialect() -> str:
    conn, db_type = storage._connect()
    conn.close()
    return db_type


def _scope(league_id) -> str:
    """Return the competition scope key for an alias row."""
    try:
        if league_id is None or str(league_id).strip() == "":
            return GLOBAL_SCOPE
        return str(int(league_id))
    except (TypeError, ValueError):
        return GLOBAL_SCOPE


def _normalize(name: str) -> str:
    # Imported lazily: team_identity imports this module lazily in turn, so a
    # module-level import in both directions would be circular.
    import team_identity

    return team_identity.normalize_team_name(name)


def _split_key(key) -> Tuple[str, Optional[int]]:
    """Normalize a config alias key into (normalized name, league_id | None)."""
    if isinstance(key, tuple) and len(key) == 2:
        raw_name, raw_league = key
        try:
            league_id = int(raw_league) if raw_league is not None else None
        except (TypeError, ValueError):
            league_id = None
        return _normalize(str(raw_name)), league_id
    return _normalize(str(key)), None


def _canonical_for(sport: str, target: str) -> str:
    import team_identity

    return f"{sport}_team_{team_identity.sanitize_canonical_slug(str(target))}"


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------

_SQLITE_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sport TEXT NOT NULL,
    competition_scope TEXT NOT NULL DEFAULT '{GLOBAL_SCOPE}',
    canonical_id TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    provider_team_id TEXT NOT NULL DEFAULT '',
    normalized_alias TEXT NOT NULL,
    display_name TEXT,
    alias_source TEXT NOT NULL,
    verification_status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (sport, competition_scope, provider, provider_team_id, normalized_alias)
)
"""


def schema_status(*, refresh: bool = False) -> Dict[str, Any]:
    """Report whether the durable alias table is usable and how reads work.

    ``mode`` is ``table`` when rows are read from / written to ``team_aliases``,
    and ``derived`` when the table is absent and the registry is rebuilt from
    ``team_identities`` plus the configured/catalogue knowledge.
    """
    key = _store_key()
    if not refresh and key in _SCHEMA_STATUS_CACHE:
        return dict(_SCHEMA_STATUS_CACHE[key])
    db_type = _dialect()
    present = False
    error = None
    conn, _ = storage._connect()
    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (f"public.{TABLE}",))
                present = cur.fetchone()[0] is not None
        else:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (TABLE,)
            ).fetchone()
            present = row is not None
    except Exception as exc:  # pragma: no cover - defensive
        error = str(exc)
    finally:
        conn.close()
    status = {
        "dialect": db_type,
        "table": TABLE,
        "table_present": present,
        "mode": "table" if present else "derived",
    }
    if not present:
        status["pending_migration"] = "migrations/team_alias_knowledge_postgres.sql"
    if error:
        status["error"] = error
    _SCHEMA_STATUS_CACHE[key] = status
    return dict(status)


_POSTGRES_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id BIGSERIAL PRIMARY KEY,
    sport TEXT NOT NULL,
    competition_scope TEXT NOT NULL DEFAULT '{GLOBAL_SCOPE}',
    canonical_id TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    provider_team_id TEXT NOT NULL DEFAULT '',
    normalized_alias TEXT NOT NULL,
    display_name TEXT,
    alias_source TEXT NOT NULL,
    verification_status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CONSTRAINT uq_team_alias UNIQUE (
        sport, competition_scope, provider, provider_team_id, normalized_alias
    )
)
"""


def ensure_schema() -> Dict[str, Any]:
    """Create the alias table and its indexes if absent (idempotent).

    Matches ``storage.init_db()``: an additive ``CREATE TABLE IF NOT EXISTS`` on
    the configured store, with no ALTER, DROP, UPDATE or DELETE against any
    existing object.
    """
    db_type = _dialect()
    conn, _ = storage._connect()
    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(_POSTGRES_DDL)
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_team_aliases_lookup "
                    f"ON {TABLE} (sport, normalized_alias, competition_scope)"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_team_aliases_canonical "
                    f"ON {TABLE} (sport, canonical_id)"
                )
            conn.commit()
        else:
            conn.execute(_SQLITE_DDL)
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_team_aliases_lookup "
                f"ON {TABLE} (sport, normalized_alias, competition_scope)"
            )
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_team_aliases_canonical "
                f"ON {TABLE} (sport, canonical_id)"
            )
            conn.commit()
    finally:
        conn.close()
    _ALIAS_CACHE.clear()
    _SCHEMA_STATUS_CACHE.pop(_store_key(), None)
    _SCHEMA_READY_FOR.add(db_type)
    return schema_status(refresh=True)


# ---------------------------------------------------------------------------
# writes
# ---------------------------------------------------------------------------

def record_alias(
    sport: str,
    canonical_id: str,
    alias: str,
    *,
    league_id=None,
    provider: str = "",
    provider_team_id: str = "",
    display_name: Optional[str] = None,
    alias_source: str = "manual",
    verification_status: str = "configured",
) -> Dict[str, Any]:
    """Record one alias, refusing to rebind a name to a different canonical team.

    Returns ``{"recorded": bool, "reason": str, ...}`` rather than raising for a
    conflict: a contested name must be reported, never silently overwritten.
    """
    sport = str(sport or "").strip().lower()
    canonical_id = str(canonical_id or "").strip()
    normalized_alias = _normalize(alias)
    if sport not in ("football", "basketball"):
        return {"recorded": False, "reason": "invalid_sport", "sport": sport}
    if not canonical_id or not normalized_alias:
        return {"recorded": False, "reason": "missing_canonical_or_alias"}
    if alias_source not in VALID_SOURCES:
        return {"recorded": False, "reason": "invalid_source", "alias_source": alias_source}
    if verification_status not in VALID_VERIFICATION:
        return {"recorded": False, "reason": "invalid_verification", "verification_status": verification_status}

    status = ensure_schema()
    if status["mode"] != "table":
        # No durable table: keep the alias knowledge usable this run and report
        # the missing persistence instead of claiming a write happened.
        return {
            "recorded": False,
            "reason": "alias_table_missing",
            "pending_migration": status.get("pending_migration"),
            "canonical_id": canonical_id,
            "normalized_alias": normalized_alias,
        }

    scope = _scope(league_id)
    provider = str(provider or "").strip().lower()
    provider_team_id = str(provider_team_id or "").strip()
    now = _now()
    conn, db_type = storage._connect()
    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT canonical_id FROM {TABLE} WHERE sport = %s AND competition_scope = %s "
                    "AND provider = %s AND provider_team_id = %s AND normalized_alias = %s",
                    (sport, scope, provider, provider_team_id, normalized_alias),
                )
                existing = cur.fetchone()
                if existing and existing[0] and existing[0] != canonical_id:
                    return {
                        "recorded": False,
                        "reason": "alias_conflict",
                        "existing_canonical_id": existing[0],
                        "canonical_id": canonical_id,
                        "normalized_alias": normalized_alias,
                    }
                cur.execute(
                    f"""
                    INSERT INTO {TABLE} (
                        sport, competition_scope, canonical_id, provider, provider_team_id,
                        normalized_alias, display_name, alias_source, verification_status,
                        created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (sport, competition_scope, provider, provider_team_id, normalized_alias)
                    DO UPDATE SET canonical_id = EXCLUDED.canonical_id,
                                  display_name = EXCLUDED.display_name,
                                  alias_source = EXCLUDED.alias_source,
                                  verification_status = EXCLUDED.verification_status,
                                  updated_at = EXCLUDED.updated_at
                    """,
                    (
                        sport, scope, canonical_id, provider, provider_team_id,
                        normalized_alias, display_name or str(alias), alias_source,
                        verification_status, now, now,
                    ),
                )
            conn.commit()
        else:
            existing = conn.execute(
                f"SELECT canonical_id FROM {TABLE} WHERE sport = ? AND competition_scope = ? "
                "AND provider = ? AND provider_team_id = ? AND normalized_alias = ?",
                (sport, scope, provider, provider_team_id, normalized_alias),
            ).fetchone()
            if existing and existing[0] and existing[0] != canonical_id:
                return {
                    "recorded": False,
                    "reason": "alias_conflict",
                    "existing_canonical_id": existing[0],
                    "canonical_id": canonical_id,
                    "normalized_alias": normalized_alias,
                }
            conn.execute(
                f"""
                INSERT INTO {TABLE} (
                    sport, competition_scope, canonical_id, provider, provider_team_id,
                    normalized_alias, display_name, alias_source, verification_status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (sport, competition_scope, provider, provider_team_id, normalized_alias)
                DO UPDATE SET canonical_id = excluded.canonical_id,
                              display_name = excluded.display_name,
                              alias_source = excluded.alias_source,
                              verification_status = excluded.verification_status,
                              updated_at = excluded.updated_at
                """,
                (
                    sport, scope, canonical_id, provider, provider_team_id,
                    normalized_alias, display_name or str(alias), alias_source,
                    verification_status, now, now,
                ),
            )
            conn.commit()
    finally:
        conn.close()

    _ALIAS_CACHE.clear()
    return {
        "recorded": True,
        "canonical_id": canonical_id,
        "normalized_alias": normalized_alias,
        "competition_scope": scope,
        "provider": provider,
    }


def bulk_record(entries: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Record many aliases, reporting written / conflicting / skipped counts."""
    written = conflicts = skipped = 0
    conflict_rows: List[Dict[str, Any]] = []
    for entry in entries:
        result = record_alias(**entry)
        if result.get("recorded"):
            written += 1
        elif result.get("reason") == "alias_conflict":
            conflicts += 1
            conflict_rows.append(result)
        else:
            skipped += 1
    return {
        "written": written,
        "conflicts": conflicts,
        "skipped": skipped,
        "conflict_rows": conflict_rows,
    }


# ---------------------------------------------------------------------------
# reads
# ---------------------------------------------------------------------------

def _row_dict(row) -> Dict[str, Any]:
    return {
        "sport": row[0],
        "competition_scope": row[1],
        "canonical_id": row[2],
        "provider": row[3],
        "provider_team_id": row[4],
        "normalized_alias": row[5],
        "display_name": row[6],
        "alias_source": row[7],
        "verification_status": row[8],
        "updated_at": row[9],
    }


def _table_rows(sport: str) -> List[Dict[str, Any]]:
    conn, db_type = storage._connect()
    try:
        sql = (
            "SELECT sport, competition_scope, canonical_id, provider, provider_team_id, "
            "normalized_alias, display_name, alias_source, verification_status, updated_at "
            f"FROM {TABLE} WHERE sport = {'%s' if db_type == 'postgres' else '?'}"
        )
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(sql, (sport,))
                rows = cur.fetchall()
        else:
            rows = conn.execute(sql, (sport,)).fetchall()
    finally:
        conn.close()
    return [_row_dict(row) for row in rows]


def _derived_rows(sport: str) -> List[Dict[str, Any]]:
    """Build alias rows from the durable identity store plus configured knowledge."""
    import sports_knowledge

    rows: List[Dict[str, Any]] = []
    for identity in storage.list_team_identities(sport):
        name = identity.get("normalized_name") or identity.get("display_name") or ""
        if not name:
            continue
        rows.append(
            {
                "sport": sport,
                "competition_scope": _scope(identity.get("league_id")),
                "canonical_id": identity.get("canonical_id"),
                "provider": identity.get("provider") or "",
                "provider_team_id": identity.get("provider_team_id") or "",
                "normalized_alias": name,
                "display_name": identity.get("display_name") or name,
                "alias_source": "observed_identity",
                "verification_status": "verified" if identity.get("provider_team_id") else "configured",
                "updated_at": None,
            }
        )

    alias_map = (
        getattr(config, "BASKETBALL_CANONICAL_TEAM_ALIASES", {})
        if sport == "basketball"
        else getattr(config, "FOOTBALL_CANONICAL_TEAM_ALIASES", {})
    ) or {}
    seen = {(row["normalized_alias"], row["competition_scope"], row["canonical_id"]) for row in rows}
    for key, target in alias_map.items():
        normalized, league_id = _split_key(key)
        if not normalized:
            continue
        canonical_id = _canonical_for(sport, target)
        scope = _scope(league_id)
        if (normalized, scope, canonical_id) in seen:
            continue
        rows.append(
            {
                "sport": sport,
                "competition_scope": scope,
                "canonical_id": canonical_id,
                "provider": "",
                "provider_team_id": "",
                "normalized_alias": normalized,
                "display_name": str(target),
                "alias_source": "configured_alias",
                "verification_status": "configured",
                "updated_at": None,
            }
        )
        seen.add((normalized, scope, canonical_id))

    try:
        catalogue = sports_knowledge.participant_alias_entries(sport)
    except Exception:  # pragma: no cover - optional catalogue
        catalogue = {}
    for (name, league_id), target in catalogue.items():
        normalized = _normalize(name)
        if not normalized:
            continue
        canonical_id = _canonical_for(sport, target)
        scope = _scope(league_id)
        if (normalized, scope, canonical_id) in seen:
            continue
        rows.append(
            {
                "sport": sport,
                "competition_scope": scope,
                "canonical_id": canonical_id,
                "provider": "",
                "provider_team_id": "",
                "normalized_alias": normalized,
                "display_name": str(name),
                "alias_source": "knowledge_catalogue",
                "verification_status": "configured",
                "updated_at": None,
            }
        )
        seen.add((normalized, scope, canonical_id))
    return rows


def alias_rows(sport: str, *, refresh: bool = False) -> List[Dict[str, Any]]:
    """Return every known alias row for a sport, from the table or derived."""
    sport = str(sport or "football").strip().lower()
    key = (_store_key(), sport)
    if not refresh and key in _ALIAS_CACHE:
        return _ALIAS_CACHE[key]
    status = schema_status()
    rows = _table_rows(sport) if status["mode"] == "table" else _derived_rows(sport)
    _ALIAS_CACHE[key] = rows
    return rows


def invalidate_cache() -> None:
    _ALIAS_CACHE.clear()


def resolve_alias(sport: str, alias: str, league_id=None) -> Optional[str]:
    """Resolve one alias to a canonical id, competition scope first, then global.

    Returns ``None`` when the alias is unknown or when two different canonical
    teams claim the same alias in the same scope: an ambiguous name must fail
    closed, exactly like an unknown one.
    """
    normalized = _normalize(alias)
    if not normalized:
        return None
    sport = str(sport or "football").strip().lower()
    rows = alias_rows(sport)
    if not rows:
        return None
    scope = _scope(league_id)
    candidates: List[str] = []
    for row in rows:
        if row.get("normalized_alias") != normalized:
            continue
        if scope != GLOBAL_SCOPE and row.get("competition_scope") == scope:
            candidates.append(row.get("canonical_id"))
    if not candidates:
        # A global alias is only safe when it is explicit knowledge. An identity
        # observed without a competition is not evidence that the same name in
        # another competition is the same club, so it is never promoted to a
        # cross-competition alias.
        for row in rows:
            if row.get("normalized_alias") != normalized:
                continue
            if row.get("competition_scope") != GLOBAL_SCOPE:
                continue
            if row.get("alias_source") == "observed_identity":
                continue
            candidates.append(row.get("canonical_id"))
    unique = {cid for cid in candidates if cid}
    if len(unique) == 1:
        return next(iter(unique))
    return None


# ---------------------------------------------------------------------------
# synchronisation
# ---------------------------------------------------------------------------

def _write_rows_bulk(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Insert many alias rows over one connection, refusing conflicts.

    ``record_alias`` is correct but opens a connection per alias; a full identity
    mirror is thousands of rows. This keeps the same guarantees -- an existing
    name is never rebound to a different canonical team -- while running as a
    single transaction.
    """
    if not rows:
        return {"written": 0, "conflicts": 0, "skipped": 0, "conflict_rows": []}
    now = _now()
    conn, db_type = storage._connect()
    written = conflicts = skipped = 0
    conflict_rows: List[Dict[str, Any]] = []
    try:
        if db_type == "postgres":
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT sport, competition_scope, provider, provider_team_id, "
                    f"normalized_alias, canonical_id FROM {TABLE}"
                )
                existing = {
                    (row[0], row[1], row[2], row[3], row[4]): row[5] for row in cur.fetchall()
                }
                payload = []
                for row in rows:
                    key = (
                        row["sport"], row["competition_scope"], row["provider"],
                        row["provider_team_id"], row["normalized_alias"],
                    )
                    if key in existing and existing[key] != row["canonical_id"]:
                        conflicts += 1
                        conflict_rows.append(
                            {
                                "reason": "alias_conflict",
                                "normalized_alias": row["normalized_alias"],
                                "existing_canonical_id": existing[key],
                                "canonical_id": row["canonical_id"],
                            }
                        )
                        continue
                    if key in existing:
                        skipped += 1
                        continue
                    payload.append(
                        (
                            row["sport"], row["competition_scope"], row["canonical_id"],
                            row["provider"], row["provider_team_id"], row["normalized_alias"],
                            row["display_name"], row["alias_source"], row["verification_status"],
                            now, now,
                        )
                    )
                    existing[key] = row["canonical_id"]
                if payload:
                    cur.executemany(
                        f"""
                        INSERT INTO {TABLE} (
                            sport, competition_scope, canonical_id, provider, provider_team_id,
                            normalized_alias, display_name, alias_source, verification_status,
                            created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (sport, competition_scope, provider, provider_team_id, normalized_alias)
                        DO NOTHING
                        """,
                        payload,
                    )
                    written = len(payload)
            conn.commit()
        else:
            existing = {
                (row[0], row[1], row[2], row[3], row[4]): row[5]
                for row in conn.execute(
                    f"SELECT sport, competition_scope, provider, provider_team_id, "
                    f"normalized_alias, canonical_id FROM {TABLE}"
                ).fetchall()
            }
            payload = []
            for row in rows:
                key = (
                    row["sport"], row["competition_scope"], row["provider"],
                    row["provider_team_id"], row["normalized_alias"],
                )
                if key in existing and existing[key] != row["canonical_id"]:
                    conflicts += 1
                    conflict_rows.append(
                        {
                            "reason": "alias_conflict",
                            "normalized_alias": row["normalized_alias"],
                            "existing_canonical_id": existing[key],
                            "canonical_id": row["canonical_id"],
                        }
                    )
                    continue
                if key in existing:
                    skipped += 1
                    continue
                payload.append(
                    (
                        row["sport"], row["competition_scope"], row["canonical_id"],
                        row["provider"], row["provider_team_id"], row["normalized_alias"],
                        row["display_name"], row["alias_source"], row["verification_status"],
                        now, now,
                    )
                )
                existing[key] = row["canonical_id"]
            if payload:
                conn.executemany(
                    f"""
                    INSERT INTO {TABLE} (
                        sport, competition_scope, canonical_id, provider, provider_team_id,
                        normalized_alias, display_name, alias_source, verification_status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (sport, competition_scope, provider, provider_team_id, normalized_alias)
                    DO NOTHING
                    """,
                    payload,
                )
                written = len(payload)
            conn.commit()
    finally:
        conn.close()
    _ALIAS_CACHE.clear()
    return {
        "written": written,
        "conflicts": conflicts,
        "skipped": skipped,
        "conflict_rows": conflict_rows[:50],
    }


def sync_from_identities(sport: str) -> Dict[str, Any]:
    """Mirror ``team_identities`` provider mappings into the alias table."""
    status = ensure_schema()
    if status["mode"] != "table":
        return {
            "persisted": False,
            "reason": "alias_table_missing",
            "pending_migration": status.get("pending_migration"),
        }
    entries = []
    for identity in storage.list_team_identities(sport):
        name = identity.get("normalized_name") or identity.get("display_name") or ""
        if not name:
            continue
        entries.append(
            {
                "sport": sport,
                "competition_scope": _scope(identity.get("league_id")),
                "canonical_id": identity.get("canonical_id"),
                "provider": identity.get("provider") or "",
                "provider_team_id": identity.get("provider_team_id") or "",
                "normalized_alias": name,
                "display_name": identity.get("display_name") or name,
                "alias_source": "observed_identity",
                "verification_status": "verified" if identity.get("provider_team_id") else "configured",
            }
        )
    result = _write_rows_bulk(entries)
    result["persisted"] = True
    result["source"] = "team_identities"
    result["counted"] = len(entries)
    return result


def sync_from_config(sport: str) -> Dict[str, Any]:
    """Mirror configured and catalogue aliases into the alias table."""
    status = ensure_schema()
    if status["mode"] != "table":
        return {
            "persisted": False,
            "reason": "alias_table_missing",
            "pending_migration": status.get("pending_migration"),
        }
    entries = []
    for row in _derived_rows(sport):
        if row["alias_source"] == "observed_identity":
            continue
        entries.append(
            {
                "sport": sport,
                "competition_scope": row["competition_scope"],
                "canonical_id": row["canonical_id"],
                "provider": "",
                "provider_team_id": "",
                "normalized_alias": row["normalized_alias"],
                "display_name": row["display_name"],
                "alias_source": row["alias_source"],
                "verification_status": row["verification_status"],
            }
        )
    result = _write_rows_bulk(entries)
    result["persisted"] = True
    result["source"] = "config+sports_knowledge"
    result["counted"] = len(entries)
    return result


# ---------------------------------------------------------------------------
# competition inventory & coverage
# ---------------------------------------------------------------------------

def _competition_league_ids(sport: str) -> List[int]:
    if sport == "basketball":
        return list(getattr(config, "ALLOWED_BASKETBALL_LEAGUE_IDS", []) or [])
    return list(getattr(config, "ALLOWED_LEAGUE_IDS", []) or [])


def _fetch_inventory(sport: str, league_ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
    """Read the observed team inventory for every configured competition.

    Football reads canonical ids plus raw provider names from
    ``historical_fixtures``; basketball reads raw names from
    ``historical_basketball_games`` and canonical ids from the lifecycle rows.
    Both merge ``team_identities`` for the competition. Read-only.
    """
    inventory: Dict[int, Dict[str, Any]] = {
        league_id: {
            "canonical_ids": set(),
            "raw_names": set(),
            "providers": set(),
            "fixtures": 0,
        }
        for league_id in league_ids
    }
    conn, db_type = storage._connect()
    ph = "%s" if db_type == "postgres" else "?"
    placeholders = ",".join(ph for _ in league_ids) if league_ids else "NULL"
    try:
        if not league_ids:
            return inventory
        if True:
            if sport == "basketball":
                queries = [
                    (
                        f"SELECT league_id, home_team, away_team FROM historical_basketball_games "
                        f"WHERE league_id IN ({placeholders})",
                        tuple(league_ids),
                    )
                ]
            else:
                queries = [
                    (
                        f"SELECT league_id, home_team, away_team, canonical_home_id, canonical_away_id "
                        f"FROM historical_fixtures WHERE league_id IN ({placeholders})",
                        tuple(league_ids),
                    ),
                    (
                        f"SELECT league_id, home_team_id, away_team_id FROM live_match_lifecycle "
                        f"WHERE sport = {ph} AND league_id IN ({placeholders})",
                        tuple([sport] + list(league_ids)),
                    ),
                ]
            for sql, params in queries:
                if db_type == "postgres":
                    with conn.cursor() as cur:
                        cur.execute(sql, params)
                        rows = cur.fetchall()
                else:
                    rows = conn.execute(sql, params).fetchall()
                for row in rows:
                    league_id = row[0]
                    if league_id not in inventory:
                        continue
                    entry = inventory[league_id]
                    entry["fixtures"] += 1
                    for value in row[1:]:
                        if value in (None, ""):
                            continue
                        text = str(value)
                        if text.startswith(f"{sport}_team_"):
                            entry["canonical_ids"].add(text)
                        else:
                            entry["raw_names"].add(text)
            identity_sql = (
                "SELECT league_id, canonical_id, provider FROM team_identities "
                f"WHERE sport = {ph} AND league_id IN ({placeholders})"
            )
            if db_type == "postgres":
                with conn.cursor() as cur:
                    cur.execute(identity_sql, tuple([sport] + list(league_ids)))
                    identity_rows = cur.fetchall()
            else:
                identity_rows = conn.execute(identity_sql, tuple([sport] + list(league_ids))).fetchall()
            for league_id, canonical_id, provider in identity_rows:
                entry = inventory.get(league_id)
                if not entry:
                    continue
                if canonical_id:
                    entry["canonical_ids"].add(canonical_id)
                if provider:
                    entry["providers"].add(provider)
    except Exception as exc:
        # A missing historical table (a fresh local database) is not a coverage
        # claim; the inventory simply stays empty for that source.
        logger.debug("Competition inventory unavailable: %s", exc)
        if db_type == "postgres" and getattr(conn, "closed", False) is False:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        conn.close()
    return inventory


def _identity_index(sport: str) -> Tuple[Dict[Tuple[str, Optional[int]], str], Dict[str, str], Dict[str, set]]:
    """Build the resolver-equivalent in-memory index for bulk name checks.

    Returns ``(by_name_and_league, by_name_global, aliases)`` where ``aliases``
    maps normalized alias -> set of canonical ids per competition scope.
    """
    by_name_league: Dict[Tuple[str, Optional[int]], str] = {}
    by_name_global: Dict[str, str] = {}
    ambiguous_global: set = set()
    aliases: Dict[Tuple[str, Optional[int]], set] = defaultdict(set)

    for identity in storage.list_team_identities(sport):
        name = identity.get("normalized_name") or ""
        canonical_id = identity.get("canonical_id") or ""
        if not name or not canonical_id:
            continue
        league_id = identity.get("league_id")
        by_name_league.setdefault((name, league_id), canonical_id)
        if name in by_name_global and by_name_global[name] != canonical_id:
            ambiguous_global.add(name)
        else:
            by_name_global.setdefault(name, canonical_id)

    for name in ambiguous_global:
        by_name_global.pop(name, None)

    for row in alias_rows(sport):
        aliases[(row["normalized_alias"], None if row["competition_scope"] == GLOBAL_SCOPE else int(row["competition_scope"]))].add(
            row["canonical_id"]
        )
    return by_name_league, by_name_global, aliases


def _resolve_from_index(name, league_id, by_name_league, by_name_global, aliases) -> Optional[str]:
    normalized = _normalize(name)
    if not normalized:
        return None
    if league_id is not None and (normalized, league_id) in by_name_league:
        return by_name_league[(normalized, league_id)]
    if league_id is not None:
        scoped = aliases.get((normalized, league_id)) or set()
        if len(scoped) == 1:
            return next(iter(scoped))
        # A competition-scoped question is never answered by a league-less
        # observation: that name is unresolved for this competition.
        return None
    if normalized in by_name_global:
        return by_name_global[normalized]
    global_aliases = aliases.get((normalized, None)) or set()
    if len(global_aliases) == 1:
        return next(iter(global_aliases))
    return None


def coverage(sport: str) -> Dict[str, Any]:
    """Per-competition identity and alias coverage measured from real data.

    ``total_known_teams`` is the union of teams this deployment has actually
    observed (fixtures, lifecycle rows, identity mappings) for the competition.
    A team counts as covered only when the competition has at least one merged
    mapping row for its canonical id; an alias counts as provider-verified only
    when a provider id backs it.
    """
    sport = str(sport or "football").strip().lower()
    league_ids = _competition_league_ids(sport)
    inventory = _fetch_inventory(sport, league_ids)
    status = schema_status()

    ident_by_league: Dict[int, Dict[str, set]] = defaultdict(
        lambda: {"canonical": set(), "providers": set(), "provider_verified": set()}
    )
    for identity in storage.list_team_identities(sport):
        league_id = identity.get("league_id")
        if league_id is None:
            continue
        entry = ident_by_league[league_id]
        if identity.get("canonical_id"):
            entry["canonical"].add(identity["canonical_id"])
            # A name-only alias is configured knowledge; only a real provider
            # team id makes the mapping provider-verified.
            if str(identity.get("provider_team_id") or "").strip():
                entry["provider_verified"].add(identity["canonical_id"])
        if identity.get("provider"):
            entry["providers"].add(identity["provider"])

    by_name_league, by_name_global, aliases = _identity_index(sport)

    competitions: List[Dict[str, Any]] = []
    totals = {
        "known_teams": 0,
        "with_canonical_identity": 0,
        "with_verified_provider_alias": 0,
        "unresolved_names": 0,
        "ambiguous_names": 0,
        "duplicate_canonical_ids": 0,
        "conflicting_mappings": 0,
    }
    for league_id in league_ids:
        entry = inventory.get(league_id, {"canonical_ids": set(), "raw_names": set(), "providers": set(), "fixtures": 0})
        ident = ident_by_league.get(
            league_id, {"canonical": set(), "providers": set(), "provider_verified": set()}
        )
        canonical_ids = set(entry["canonical_ids"]) | set(ident["canonical"])
        providers = set(entry["providers"]) | set(ident["providers"])

        unresolved: List[str] = []
        ambiguous: List[str] = []
        resolved_from_names: set = set()
        for raw in sorted(entry["raw_names"]):
            canonical = _resolve_from_index(raw, league_id, by_name_league, by_name_global, aliases)
            if canonical:
                resolved_from_names.add(canonical)
            else:
                normalized = _normalize(raw)
                scoped = aliases.get((normalized, league_id)) or set()
                if len(scoped) > 1:
                    ambiguous.append(raw)
                else:
                    unresolved.append(raw)
        canonical_ids |= resolved_from_names
        known = len(canonical_ids)

        covered = len(canonical_ids & ident["canonical"]) if canonical_ids else 0
        verified = len(canonical_ids & ident["provider_verified"]) if canonical_ids else 0

        competition_row = {
            "sport": sport,
            "league_id": league_id,
            "fixtures_observed": entry["fixtures"],
            "known_teams": known,
            "teams_with_canonical_identity": covered,
            "teams_with_verified_provider_alias": verified,
            "providers": sorted(providers),
            "unresolved_names": sorted(unresolved),
            "ambiguous_names": sorted(ambiguous),
            "coverage_pct": round(100.0 * covered / known, 1) if known else None,
            "verified_alias_coverage_pct": round(100.0 * verified / known, 1) if known else None,
        }
        competitions.append(competition_row)
        totals["known_teams"] += known
        totals["with_canonical_identity"] += covered
        totals["with_verified_provider_alias"] += verified
        totals["unresolved_names"] += len(unresolved)
        totals["ambiguous_names"] += len(ambiguous)

    # One canonical team registered in more than one competition is legitimate
    # reuse (a club plays in its league and in Europe), so it is reported as
    # cross-competition coverage, never as a duplicate. A genuine duplicate is
    # two different canonical ids for the same senior club.
    canonical_leagues: Dict[str, set] = defaultdict(set)
    for identity in storage.list_team_identities(sport):
        if identity.get("canonical_id") and identity.get("league_id") is not None:
            canonical_leagues[identity["canonical_id"]].add(identity["league_id"])
    spanning_ids = sorted(cid for cid, leagues in canonical_leagues.items() if len(leagues) > 1)
    totals["canonical_ids_spanning_competitions"] = len(spanning_ids)

    split_groups = split_identity_groups(sport)
    totals["duplicate_identity_groups"] = len(split_groups)

    conflicts = _conflicting_mappings(sport)
    totals["conflicting_mappings"] = len(conflicts)

    totals["coverage_pct"] = (
        round(100.0 * totals["with_canonical_identity"] / totals["known_teams"], 1)
        if totals["known_teams"]
        else None
    )
    totals["verified_alias_coverage_pct"] = (
        round(100.0 * totals["with_verified_provider_alias"] / totals["known_teams"], 1)
        if totals["known_teams"]
        else None
    )

    return {
        "sport": sport,
        "generated_at": _now(),
        "mutated": False,
        "alias_storage": status,
        "alias_rows": len(alias_rows(sport)),
        "alias_rows_by_source": _source_counts(sport),
        "totals": totals,
        "competitions": competitions,
        "canonical_ids_spanning_competitions": spanning_ids,
        "duplicate_identity_groups": split_groups,
        "conflicting_mappings": conflicts,
    }


def _source_counts(sport: str) -> Dict[str, int]:
    counts: Dict[str, int] = defaultdict(int)
    for row in alias_rows(sport):
        counts[row.get("alias_source") or "unknown"] += 1
    return dict(sorted(counts.items()))


def _base_slug(canonical_id: str, sport: str) -> str:
    """Slug without the sport prefix and any league qualifier."""
    prefix = f"{sport}_team_"
    slug = canonical_id[len(prefix):] if canonical_id.startswith(prefix) else canonical_id
    return re.sub(r"^\d+_", "", slug)


# Distinct squads are distinct teams: a women's, youth or reserve side is never
# merged into the senior identity even though its slug starts the same way.
_DISTINCT_SQUAD_SUFFIXES = (
    "_w",
    "_women",
    "_ii",
    "_iii",
    "_b",
    "_u15",
    "_u16",
    "_u17",
    "_u18",
    "_u19",
    "_u20",
    "_u21",
    "_u23",
    "_reserves",
    "_youth",
)


def inventory_team_count(sport: str) -> int:
    """Number of distinct canonical teams known for a sport."""
    return len({row.get("canonical_id") for row in storage.list_team_identities(sport) if row.get("canonical_id")})


def split_identity_groups(sport: str) -> List[Dict[str, Any]]:
    """Clubs holding more than one canonical id for the same senior team.

    ``football_team_2_atalanta`` and ``football_team_atalanta`` are one club in
    two identity spaces: a duplicate that splits its history, form and grading
    evidence. A league-qualified id whose base slug also exists unqualified is
    reported here. Women's, youth and reserve sides are excluded because they
    are genuinely different teams.
    """
    groups: Dict[str, set] = defaultdict(set)
    for identity in storage.list_team_identities(sport):
        canonical_id = identity.get("canonical_id") or ""
        if not canonical_id:
            continue
        base = _base_slug(canonical_id, sport)
        if base.endswith(_DISTINCT_SQUAD_SUFFIXES):
            continue
        groups[base].add(canonical_id)
    duplicates = []
    for base, ids in sorted(groups.items()):
        if len(ids) < 2:
            continue
        duplicates.append(
            {
                "base_slug": base,
                "canonical_ids": sorted(ids),
                "unqualified_present": f"{sport}_team_{base}" in ids,
            }
        )
    return duplicates


def _conflicting_mappings(sport: str) -> List[Dict[str, Any]]:
    """Name + competition bound to more than one canonical id."""
    grouped: Dict[Tuple[str, Any], set] = defaultdict(set)
    for identity in storage.list_team_identities(sport):
        name = identity.get("normalized_name") or ""
        if not name:
            continue
        grouped[(name, identity.get("league_id"))].add(identity.get("canonical_id"))
    return [
        {
            "normalized_name": name,
            "league_id": league_id,
            "canonical_ids": sorted(cid for cid in ids if cid),
        }
        for (name, league_id), ids in sorted(grouped.items(), key=lambda item: (item[0][0], str(item[0][1])))
        if len({cid for cid in ids if cid}) > 1
    ]


# ---------------------------------------------------------------------------
# probes & report
# ---------------------------------------------------------------------------

DEFAULT_PROBES = (
    "Ajax Amsterdam",
    "Académico de Viseu",
    "Hull City",
    "Athletic Bilbao",
    "Atlético Madrid",
    "Manchester United",
    "PSG",
    "Spurs",
    "Wolves",
    "Bayern Munich",
    "Bayer Leverkusen",
    "Inter",
    "AC Milan",
    "Sporting CP",
    "Celta",
    "Real Sociedad",
)

BASKETBALL_PROBES = (
    "LAL",
    "L.A. Lakers",
    "Los Angeles Lakers",
    "BOS",
    "Boston Celtics",
    "GSW",
    "Golden State Warriors",
    "NYK",
    "New York Knicks",
    "PHX",
    "Phoenix Suns",
    "NOP",
    "New Orleans Pelicans",
    "BKN",
    "Brooklyn Nets",
)


def probe(names: Optional[Sequence[str]] = None, sport: str = "football") -> List[Dict[str, Any]]:
    """Resolve real names through the production resolver and report the result.

    This calls ``team_identity.resolve_canonical_team_id`` itself, provider id
    absent, so the outcome is exactly what the pipelines see for a name that
    arrives without a provider id (historical text sources, operator input).
    """
    import team_identity

    sport = str(sport or "football").strip().lower()
    candidates = list(names) if names else list(
        BASKETBALL_PROBES if sport == "basketball" else DEFAULT_PROBES
    )
    results = []
    for name in candidates:
        canonical_id = None
        error = None
        try:
            canonical_id = team_identity.resolve_canonical_team_id(
                raw_name=name,
                provider="sports_knowledge" if sport == "football" else "espn_url",
                provider_team_id=None,
                league_id=None,
                sport=sport,
                auto_register=False,
            )
        except Exception as exc:  # pragma: no cover - defensive
            error = f"{type(exc).__name__}: {exc}"
        if canonical_id is None:
            canonical_id = resolve_alias(sport, name, None)
        results.append(
            {
                "query": name,
                "sport": sport,
                "canonical_id": canonical_id,
                "resolved": canonical_id is not None,
                "error": error,
            }
        )
    return results


def build_report(sport: str = "football", *, write: bool = True) -> Dict[str, Any]:
    """Assemble the alias + coverage report and optionally persist it."""
    sport = str(sport or "football").strip().lower()
    report = coverage(sport)
    report["report_type"] = "team_alias_coverage"
    report["probes"] = probe(sport=sport)
    if write:
        directory = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "historical_runs")
        os.makedirs(directory, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = os.path.join(directory, f"team_alias_coverage_{sport}_{stamp}.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, sort_keys=True, default=str)
        report["report_path"] = path
    return report


def print_report(sport: str = "football") -> Dict[str, Any]:
    """Print the coverage report in the shape the CLI and Telegram use."""
    report = build_report(sport)
    storage_status = report["alias_storage"]
    print(f"\n=== TEAM ALIAS COVERAGE ({sport}) ===")
    print(
        f"  alias storage: {storage_status['mode']} "
        f"(table_present={storage_status['table_present']}, dialect={storage_status['dialect']})"
    )
    if storage_status.get("pending_migration"):
        print(f"  pending migration: {storage_status['pending_migration']}")
    totals = report["totals"]
    print(
        f"  known_teams={totals['known_teams']} canonical={totals['with_canonical_identity']} "
        f"verified_provider_alias={totals['with_verified_provider_alias']} "
        f"coverage={totals['coverage_pct']}% verified={totals['verified_alias_coverage_pct']}%"
    )
    print(
        f"  unresolved_names={totals['unresolved_names']} ambiguous={totals['ambiguous_names']} "
        f"duplicate_identity_groups={totals['duplicate_identity_groups']} "
        f"cross_competition_ids={totals['canonical_ids_spanning_competitions']} "
        f"conflicting_mappings={totals['conflicting_mappings']}"
    )
    for row in report["competitions"]:
        print(
            f"  league {row['league_id']:>4}: known={row['known_teams']:>3} "
            f"canonical={row['teams_with_canonical_identity']:>3} "
            f"verified={row['teams_with_verified_provider_alias']:>3} "
            f"coverage={row['coverage_pct']}% unresolved={len(row['unresolved_names'])}"
        )
    print("  probes:")
    for row in report["probes"]:
        print(f"    {row['query']!r} -> {row['canonical_id']}")
    if report.get("report_path"):
        print(f"  report: {report['report_path']}")
    return report
