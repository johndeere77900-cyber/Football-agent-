"""Durable, idempotent fixture-level historical simulation ledger.

This table is deliberately separate from ``prediction_grading_ledger``. A live
grading row is evidence about a real prediction; a historical simulation row is
a replay. Mixing them would contaminate live performance reporting.

Every row identifies one evaluated decision:

``(simulation_run_id, logical_fixture_key, market, selection, line, decision)``

and stores the fold, training cutoff, model and feature versions, the predicted
probability, the actual outcome, the settlement policy and an explicit status.
Retries use the same identity and return the existing row.

PostgreSQL DDL is never executed here. The reviewed migration files are:

* ``migrations/historical_simulation_ledger_postgres.sql``
* ``migrations/historical_simulation_ledger_sqlite.sql``

The SQLite path creates the local table lazily, matching ``lifecycle_storage``.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import sqlite3
from typing import Any, Dict, Iterable, List, Optional

import config
import storage

TABLE = "historical_simulation_ledger"
SIMULATION_PREDICTION_KIND = "HISTORICAL_SIMULATION"
SETTLEMENT_POLICY_VERSION = "historical-settlement-v1"
_SCHEMA_READY_FOR = set()


class HistoricalSimulationSchemaMissing(RuntimeError):
    """PostgreSQL lacks the reviewed historical simulation ledger schema."""


class HistoricalSimulationConflict(ValueError):
    """A conflicting historical simulation record already exists."""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _json(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, default=str)


def _loads(value: Any) -> Any:
    if value is None or isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def record_key(record: Dict[str, Any]) -> str:
    """Stable idempotency key for one run/fixture/market/decision.

    Identity is intentionally limited to simulation run, logical fixture, market,
    selection, line and decision. Probabilities, outcomes, model and feature
    versions, cutoffs, provenance and settlement status are material payload
    fields compared by ``_record_matches()``; changing one of them under an
    existing identity is a conflict rather than an overwrite. Changing market,
    selection or line instead creates a new identity and a new ledger row.
    """
    line = record.get("line")
    line_text = "" if line is None else str(line)
    payload = "|".join(
        str(part)
        for part in (
            record.get("simulation_run_id"),
            record.get("logical_fixture_key") or record.get("fixture_key"),
            record.get("market"),
            record.get("selection") or "",
            line_text,
            record.get("decision") or "EVALUATED",
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def ensure_schema() -> None:
    """Create the local SQLite table, or verify the reviewed PostgreSQL schema."""
    conn, db_type = storage._connect()
    schema_key = (
        db_type,
        str(getattr(config, "NEON_DATABASE_URL", ""))
        if db_type == "postgres"
        else str(getattr(config, "DB_PATH", "")),
    )
    if schema_key in _SCHEMA_READY_FOR:
        conn.close()
        return
    try:
        if db_type == "postgres":
            required = {
                "simulation_run_id",
                "evaluator_version",
                "sport",
                "competition",
                "logical_fixture_key",
                "source_provenance_json",
                "kickoff_at",
                "decision_timestamp",
                "fold_id",
                "training_cutoff",
                "model_version",
                "feature_version",
                "market",
                "selection",
                "line",
                "probabilities_json",
                "actual_outcome_json",
                "settlement_status",
                "settlement_policy_version",
                "exclusion_reason",
                "abstention_reason",
                "prediction_kind",
                "record_key",
                "created_at",
            }
            missing = []
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (f"public.{TABLE}",))
                if cur.fetchone()[0] is None:
                    missing.append(TABLE)
                else:
                    cur.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = %s",
                        (TABLE,),
                    )
                    present = {row[0] for row in cur.fetchall()}
                    missing.extend(sorted(required - present))
            if missing:
                raise HistoricalSimulationSchemaMissing(
                    "Historical simulation ledger schema is missing ("
                    + ", ".join(missing)
                    + "). Apply the reviewed migration "
                    "migrations/historical_simulation_ledger_postgres.sql first."
                )
        else:
            conn.executescript(
                f"""
                CREATE TABLE IF NOT EXISTS {TABLE} (
                    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                    simulation_run_id       TEXT NOT NULL,
                    evaluator_version       TEXT NOT NULL,
                    sport                   TEXT NOT NULL,
                    competition             TEXT,
                    season                  TEXT,
                    logical_fixture_key     TEXT NOT NULL,
                    source_provenance_json  TEXT,
                    kickoff_at              TEXT,
                    decision_timestamp      TEXT NOT NULL,
                    fold_id                 INTEGER,
                    training_cutoff         TEXT,
                    model_version           TEXT,
                    feature_version         TEXT,
                    market                  TEXT NOT NULL,
                    selection               TEXT,
                    line                    REAL,
                    probabilities_json      TEXT,
                    actual_outcome_json     TEXT,
                    settlement_status       TEXT NOT NULL,
                    settlement_policy_version TEXT NOT NULL,
                    exclusion_reason        TEXT,
                    abstention_reason       TEXT,
                    prediction_kind         TEXT NOT NULL,
                    record_key              TEXT NOT NULL UNIQUE,
                    created_at              TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_historical_sim_run
                    ON {TABLE} (simulation_run_id, market);
                CREATE INDEX IF NOT EXISTS idx_historical_sim_fixture
                    ON {TABLE} (logical_fixture_key);
                CREATE INDEX IF NOT EXISTS idx_historical_sim_sport_decision
                    ON {TABLE} (sport, decision_timestamp);
                """
            )
        conn.commit()
        _SCHEMA_READY_FOR.add(schema_key)
    finally:
        conn.close()


def _normalise(record: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(record)
    item.setdefault("evaluator_version", "historical-evaluator-v1")
    item.setdefault("decision_timestamp", item.get("kickoff_at") or record.get("decision_timestamp"))
    item.setdefault(
        "settlement_policy_version",
        item.get("target_policy_version") or SETTLEMENT_POLICY_VERSION,
    )
    item.setdefault("prediction_kind", SIMULATION_PREDICTION_KIND)
    item.setdefault("decision", "EVALUATED")
    item["record_key"] = record_key(item)
    item.setdefault("created_at", _now())
    if not item.get("simulation_run_id"):
        raise ValueError("simulation_run_id is required")
    if not item.get("logical_fixture_key") and not item.get("fixture_key"):
        raise ValueError("logical_fixture_key is required")
    if not item.get("market"):
        raise ValueError("market is required")
    return item


def _insert(conn, db_type: str, item: Dict[str, Any]) -> bool:
    columns = (
        "simulation_run_id",
        "evaluator_version",
        "sport",
        "competition",
        "season",
        "logical_fixture_key",
        "source_provenance_json",
        "kickoff_at",
        "decision_timestamp",
        "fold_id",
        "training_cutoff",
        "model_version",
        "feature_version",
        "market",
        "selection",
        "line",
        "probabilities_json",
        "actual_outcome_json",
        "settlement_status",
        "settlement_policy_version",
        "exclusion_reason",
        "abstention_reason",
        "prediction_kind",
        "record_key",
        "created_at",
    )
    values = (
        item["simulation_run_id"],
        item["evaluator_version"],
        item.get("sport") or "football",
        item.get("competition"),
        None if item.get("season") is None else str(item.get("season")),
        item.get("logical_fixture_key") or item.get("fixture_key"),
        _json(item.get("source_provenance") or item.get("source_provenance_json")),
        item.get("kickoff_at"),
        item["decision_timestamp"],
        item.get("fold_id"),
        item.get("training_cutoff"),
        item.get("model_version"),
        item.get("feature_version"),
        item["market"],
        item.get("selection"),
        item.get("line"),
        _json(item.get("probabilities") or item.get("probabilities_json")),
        _json(item.get("actual_outcome") or item.get("actual_outcome_json")),
        item.get("settlement_status") or "UNSETTLED",
        item["settlement_policy_version"],
        item.get("exclusion_reason"),
        item.get("abstention_reason"),
        item["prediction_kind"],
        item["record_key"],
        item["created_at"],
    )
    if db_type == "postgres":
        sql = (
            f"INSERT INTO {TABLE} ({', '.join(columns)}) VALUES ("
            + ", ".join(["%s"] * len(columns))
            + ") ON CONFLICT (record_key) DO NOTHING"
        )
    else:
        sql = (
            f"INSERT OR IGNORE INTO {TABLE} ({', '.join(columns)}) VALUES ("
            + ", ".join(["?"] * len(columns))
            + ")"
        )
    cur = conn.cursor()
    try:
        cur.execute(sql, values)
        return bool(cur.rowcount)
    finally:
        cur.close()


def _record_matches(item: Dict[str, Any], row: Dict[str, Any]) -> bool:
    """Return True when a stored row carries the same simulation payload."""
    checks = (
        ("simulation_run_id", item.get("simulation_run_id"), row.get("simulation_run_id")),
        ("sport", item.get("sport") or "football", row.get("sport")),
        ("competition", item.get("competition"), row.get("competition")),
        ("season", None if item.get("season") is None else str(item.get("season")), row.get("season")),
        ("logical_fixture_key", item.get("logical_fixture_key") or item.get("fixture_key"), row.get("logical_fixture_key")),
        ("kickoff_at", item.get("kickoff_at"), row.get("kickoff_at")),
        ("decision_timestamp", item.get("decision_timestamp"), row.get("decision_timestamp")),
        ("fold_id", item.get("fold_id"), row.get("fold_id")),
        ("training_cutoff", item.get("training_cutoff"), row.get("training_cutoff")),
        ("model_version", item.get("model_version"), row.get("model_version")),
        ("feature_version", item.get("feature_version"), row.get("feature_version")),
        ("settlement_policy_version", item.get("settlement_policy_version"), row.get("settlement_policy_version")),
        ("evaluator_version", item.get("evaluator_version"), row.get("evaluator_version")),
        ("prediction_kind", item.get("prediction_kind"), row.get("prediction_kind")),
        ("market", item.get("market"), row.get("market")),
        ("selection", item.get("selection"), row.get("selection")),
        ("line", item.get("line"), row.get("line")),
        ("settlement_status", item.get("settlement_status") or "UNSETTLED", row.get("settlement_status")),
        ("exclusion_reason", item.get("exclusion_reason"), row.get("exclusion_reason")),
        ("abstention_reason", item.get("abstention_reason"), row.get("abstention_reason")),
    )
    for _name, left, right in checks:
        if left != right:
            return False
    def _normalised_json(value: Any) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, str):
            parsed = _loads(value)
        else:
            parsed = value
        if parsed is None:
            return None
        try:
            return json.dumps(parsed, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return str(parsed)

    if _normalised_json(item.get("probabilities") or item.get("probabilities_json")) != _normalised_json(row.get("probabilities_json")):
        return False
    if _normalised_json(item.get("actual_outcome") or item.get("actual_outcome_json")) != _normalised_json(row.get("actual_outcome_json")):
        return False
    if _normalised_json(item.get("source_provenance") or item.get("source_provenance_json")) != _normalised_json(row.get("source_provenance_json")):
        return False
    return True


def _read_record(conn, db_type: str, record_key: str) -> Optional[Dict[str, Any]]:
    placeholder = "%s" if db_type == "postgres" else "?"
    cur = conn.cursor()
    try:
        cur.execute(
            f"SELECT * FROM {TABLE} WHERE record_key = {placeholder}",
            (record_key,),
        )
        names = [description[0] for description in cur.description]
        rows = [dict(zip(names, row)) for row in cur.fetchall()]
    finally:
        cur.close()
    return rows[0] if rows else None


def persist_records(records: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Insert records idempotently and return insertion counts.

    A retry with an identical payload is idempotent. A payload that reuses an
    existing record key but changes any auditable field is rejected instead of
    silently overwriting the stored row. A concurrent insert that loses the
    unique-key race is re-read and compared in full before it is treated as an
    identical retry.
    """
    items = [_normalise(record) for record in records if isinstance(record, dict)]
    if not items:
        return {"submitted": 0, "inserted": 0, "existing": 0}
    ensure_schema()
    conn, db_type = storage._connect()
    inserted = 0
    existing = 0
    try:
        for item in items:
            row = _read_record(conn, db_type, item["record_key"])
            if row is not None:
                if not _record_matches(item, row):
                    raise HistoricalSimulationConflict(
                        f"conflicting historical simulation record for key {item['record_key']}"
                    )
                existing += 1
                continue
            try:
                was_inserted = _insert(conn, db_type, item)
            except Exception:
                # A concurrent writer may have committed between the read and
                # the insert. Re-read the winning row and compare it completely
                # before deciding whether this is an identical retry.
                row = _read_record(conn, db_type, item["record_key"])
                if row is not None and _record_matches(item, row):
                    existing += 1
                    continue
                if row is not None:
                    raise HistoricalSimulationConflict(
                        f"conflicting historical simulation record for key {item['record_key']}"
                    )
                raise
            if was_inserted:
                inserted += 1
            else:
                row = _read_record(conn, db_type, item["record_key"])
                if row is None:
                    raise RuntimeError(
                        f"historical simulation insert did not store key {item['record_key']}"
                    )
                if not _record_matches(item, row):
                    raise HistoricalSimulationConflict(
                        f"conflicting historical simulation record for key {item['record_key']}"
                    )
                existing += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "submitted": len(items),
        "inserted": inserted,
        "existing": existing,
    }


def get_records(
    simulation_run_id: Optional[str] = None,
    *,
    sport: Optional[str] = None,
    competition: Optional[str] = None,
    market: Optional[str] = None,
    before: Optional[str] = None,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Read persisted historical simulation rows.

    ``before`` is a strict upper bound on ``decision_timestamp`` and is the
    point-in-time bound used by live evidence retrieval. It is applied in the
    database query so callers do not need to load the whole ledger. The existing
    converter still re-checks every decision-time and training-cutoff rule.
    """
    ensure_schema()
    conn, db_type = storage._connect()
    placeholder = "%s" if db_type == "postgres" else "?"
    conditions: List[str] = []
    params: List[Any] = []
    if simulation_run_id is not None:
        conditions.append(f"simulation_run_id = {placeholder}")
        params.append(simulation_run_id)
    if sport is not None:
        conditions.append(f"sport = {placeholder}")
        params.append(str(sport).lower())
    if market is not None:
        conditions.append(f"market = {placeholder}")
        params.append(market)
    if competition is not None:
        conditions.append(f"competition = {placeholder}")
        params.append(competition)
    if before is not None:
        conditions.append(f"decision_timestamp < {placeholder}")
        params.append(str(before))
    sql = f"SELECT * FROM {TABLE}"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY logical_fixture_key, market, selection"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    try:
        cur = conn.cursor()
        try:
            cur.execute(sql, tuple(params))
            names = [description[0] for description in cur.description]
            rows = [dict(zip(names, row)) for row in cur.fetchall()]
        finally:
            cur.close()
    finally:
        conn.close()
    for row in rows:
        for json_key in (
            "source_provenance_json",
            "probabilities_json",
            "actual_outcome_json",
        ):
            row[json_key.replace("_json", "")] = _loads(row.get(json_key))
    return rows


def aggregate_report(simulation_run_id: str) -> Dict[str, Any]:
    """Run-level and market-level counts rebuilt from fixture-level rows."""
    rows = get_records(simulation_run_id)
    by_market: Dict[str, Dict[str, Any]] = {}
    by_status: Dict[str, int] = {}
    fixtures = set()
    for row in rows:
        fixtures.add(row.get("logical_fixture_key"))
        status = str(row.get("settlement_status") or "UNKNOWN")
        by_status[status] = by_status.get(status, 0) + 1
        market = str(row.get("market") or "unknown")
        entry = by_market.setdefault(
            market,
            {
                "records": 0,
                "settled": 0,
                "wins": 0,
                "abstained": 0,
                "excluded": 0,
            },
        )
        entry["records"] += 1
        if status == "SETTLED":
            entry["settled"] += 1
            outcome = row.get("actual_outcome") or {}
            if isinstance(outcome, dict) and outcome.get("won") is True:
                entry["wins"] += 1
        elif status == "ABSTAINED":
            entry["abstained"] += 1
        elif status in ("EXCLUDED", "UNSETTLED"):
            entry["excluded"] += 1
    for entry in by_market.values():
        entry["accuracy"] = (
            entry["wins"] / entry["settled"] if entry["settled"] else None
        )
    return {
        "simulation_run_id": simulation_run_id,
        "fixtures": len(fixtures),
        "records": len(rows),
        "by_status": dict(sorted(by_status.items())),
        "by_market": dict(sorted(by_market.items())),
    }


__all__ = [
    "TABLE",
    "SIMULATION_PREDICTION_KIND",
    "SETTLEMENT_POLICY_VERSION",
    "HistoricalSimulationSchemaMissing",
    "HistoricalSimulationConflict",
    "record_key",
    "ensure_schema",
    "persist_records",
    "get_records",
    "aggregate_report",
]
