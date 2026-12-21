"""Deterministic, read-only historical evaluation dataset export/import pipeline.

This module builds an auditable, point-in-time historical evaluation dataset for
football or basketball from the existing historical tables. It is deliberately
separate from model training and from model comparison:

* the exporter reads only with SELECT statements inside a transaction that is
  verified read-only before any identity or data query, using a dedicated
  read-only role with no write privilege, ownership or role membership;
* the authenticated local verification stage verifies the schema, checksum,
  dataset fingerprint and every record before the dataset may be used, and
  opens no database connection at all;
* the quality report describes the dataset and every exclusion;
* no model is trained, activated, promoted, calibrated, or compared here.

Point-in-time rule
------------------
A historical result may enter the feature history of an evaluation event only
when BOTH are true:

    historical kickoff < evaluation kickoff
    historical fetched_at/availability timestamp < evaluation kickoff

Event-time ordering alone is not sufficient. Rows with missing, malformed or
timezone-naive kickoff or availability timestamps are rejected. No timestamp is
guessed and no record is silently repaired or deleted: every rejected or
excluded input row is kept in ``excluded_records`` with a reason.

The exported ``records`` can be converted to the in-memory row format expected
by ``baseline_reconstruction.py`` with ``comparator_rows()``. That adapter
attaches the validated availability timestamp and does not change the model
eligibility, competition, or candidate training-cutoff rules of the comparator.

Authenticated trust model
-------------------------
Every export carries an ``export_manifest`` signed with HMAC-SHA256 over a
deterministic canonical binding of the complete records checksum, excluded and
identity/artifact checksums, dataset fingerprint, content checksum, schema
version, sport, export identity, counts and source database metadata. The
signing key and trusted verification keys are read only from external
environment configuration (``FOOTBALL_DATASET_MANIFEST_KEY`` and
``FOOTBALL_DATASET_MANIFEST_KEY_ID``, or a rotation key ring in
``FOOTBALL_DATASET_MANIFEST_TRUSTED_KEYS``). JSON flags and checksums alone are
not authentication. Verification fails closed when keys, manifest fields or the
signature are missing, invalid or untrusted, and the comparator re-verifies the
authenticated envelope at its boundary. Raw legacy rows are rejected by default;
the separate explicit test-only allowances never bypass signature checks.

HMAC trust limit
----------------
The scheme is symmetric: signing and verification use one shared secret. The
optional trusted key ring (``FOOTBALL_DATASET_MANIFEST_TRUSTED_KEYS``) is a
rotation convenience, not a verification-only credential. A holder of a trusted
key can sign a manifest, so protecting a verification secret is equivalent to
protecting signing authority. Asymmetric signatures are a possible future
enhancement only; they are not implemented here.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import config
import historical_match_policy
import historical_target_policy
import time_utils

DATASET_SCHEMA_VERSION = "historical-evaluation-dataset-v1"
SUPPORTED_SPORTS = ("football", "basketball")

# Required objects are matched by their schema-qualified identity so a table of
# the same name in another schema can never stand in for the exported object.
REQUIRED_SCHEMA = "public"
REQUIRED_TABLES = (
    "historical_fixtures",
    "historical_basketball_games",
    "team_identities",
    "model_artifacts",
)
REQUIRED_TABLE_IDENTITIES = tuple(
    f"{REQUIRED_SCHEMA}.{name}" for name in REQUIRED_TABLES
)

DEFAULT_DATABASE_IDENTITY = {
    "project_id": "dark-hall-82163232",
    "branch_id": "br-long-mountain-b5zwly7k",
    "database": "neondb",
    "role": "football_audit_ro",
    "tables": list(REQUIRED_TABLE_IDENTITIES),
}

FOOTBALL_FINISHED = frozenset(historical_match_policy.FOOTBALL_FINISHED_STATUSES)
BASKETBALL_FINISHED = frozenset(historical_match_policy.BASKETBALL_FINISHED_STATUSES)

_TARGET_POLICY_VERSION = historical_target_policy.TARGET_POLICY_VERSION

# Authenticated export manifest (see BASELINE_EQUIVALENCE_2026-12.md).
EXPORT_MANIFEST_VERSION = "historical-dataset-export-manifest-v1"
EXPORT_MANIFEST_SIGNATURE_ALGORITHM = "HMAC-SHA256"
MANIFEST_KEY_ENV = "FOOTBALL_DATASET_MANIFEST_KEY"
MANIFEST_KEY_ID_ENV = "FOOTBALL_DATASET_MANIFEST_KEY_ID"
MANIFEST_TRUSTED_KEYS_ENV = "FOOTBALL_DATASET_MANIFEST_TRUSTED_KEYS"
MIN_MANIFEST_KEY_BYTES = 32
_DATASET_IDENTITY_REQUIRED_FIELDS = (
    "project_id",
    "branch_id",
    "database",
    "role",
)
_MANIFEST_BINDING_FIELDS = (
    "manifest_version",
    "signature_algorithm",
    "schema_version",
    "sport",
    "exported_at",
    "dataset_fingerprint",
    "content_checksum",
    "records_checksum",
    "excluded_records_checksum",
    "identity_snapshot_checksum",
    "candidate_artifacts_checksum",
    "counts",
    "source_database",
    "selection",
)

# Stable exclusion reason codes.
REASON_INVALID_ROW = "INVALID_ROW"
REASON_MISSING_RAW_PAYLOAD = "MISSING_RAW_PAYLOAD"
REASON_MISSING_EVENT_ID = "MISSING_EVENT_ID"
REASON_MISSING_SOURCE = "MISSING_SOURCE"
REASON_MISSING_COMPETITION = "MISSING_COMPETITION"
REASON_MISSING_SEASON = "MISSING_SEASON"
REASON_MISSING_KICKOFF = "MISSING_KICKOFF_TIMESTAMP"
REASON_INVALID_KICKOFF = "INVALID_KICKOFF_TIMESTAMP"
REASON_MISSING_AVAILABILITY = "MISSING_AVAILABILITY_TIMESTAMP"
REASON_INVALID_AVAILABILITY = "INVALID_AVAILABILITY_TIMESTAMP"
REASON_MISSING_TEAM_IDENTITY = "MISSING_TEAM_IDENTITY"
REASON_INVALID_TEAM_IDENTITY = "INVALID_TEAM_IDENTITY"
REASON_UNRESOLVED_CANONICAL = "UNRESOLVED_CANONICAL_IDENTITY"
REASON_UNKNOWN_CANONICAL = "UNKNOWN_CANONICAL_IDENTITY"
REASON_IDENTITY_MAPPING_CONFLICT = "CONFLICTING_IDENTITY_MAPPING"
REASON_IDENTITY_CANONICAL_MISMATCH = "CANONICAL_IDENTITY_MAPPING_MISMATCH"
REASON_MISSING_IDENTITY_MAPPING = "MISSING_IDENTITY_SNAPSHOT_ENTRY"
REASON_INVALID_CANONICAL = "INVALID_CANONICAL_IDENTITY"
REASON_NOT_SETTLED = "NOT_SETTLED"
REASON_AMBIGUOUS_TARGET = "AMBIGUOUS_OR_MISSING_TARGET"
REASON_DUPLICATE_EVENT = "DUPLICATE_EVENT_KEY"
REASON_INSUFFICIENT_HISTORY = "INSUFFICIENT_POINT_IN_TIME_HISTORY"
REASON_BEFORE_TRAINING_CUTOFF = "BEFORE_CANDIDATE_TRAINING_CUTOFF"

# SQL is kept here so the exporter has one auditable SELECT-only surface.
_FOOTBALL_SELECT = (
    "SELECT fixture_id, source, league_id, season, kickoff_at, status_short, "
    "home_team_id, away_team_id, canonical_home_id, canonical_away_id, "
    "home_team, away_team, home_goals, away_goals, raw_json, fetched_at "
    "FROM public.historical_fixtures"
)
_BASKETBALL_SELECT = (
    "SELECT game_id, source, league_id, season, game_date, status_short, "
    "home_team_id, away_team_id, home_team, away_team, home_points, away_points, "
    "raw_json, fetched_at "
    "FROM public.historical_basketball_games"
)
_IDENTITY_SELECT = (
    "SELECT sport, canonical_id, provider, provider_team_id, normalized_name, "
    "display_name, league_id FROM public.team_identities WHERE sport = %s "
    "ORDER BY canonical_id, provider, provider_team_id"
)
_ARTIFACT_SELECT = (
    "SELECT version, sport, status, training_cutoff, dataset_fingerprint, "
    "feature_version, created_at FROM public.model_artifacts WHERE sport = %s "
    "ORDER BY version"
)
_FOOTBALL_FIELDS = (
    "fixture_id", "source", "league_id", "season", "kickoff_at", "status_short",
    "home_team_id", "away_team_id", "canonical_home_id", "canonical_away_id",
    "home_team", "away_team", "home_goals", "away_goals", "raw_json", "fetched_at",
)
_BASKETBALL_FIELDS = (
    "game_id", "source", "league_id", "season", "game_date", "status_short",
    "home_team_id", "away_team_id", "home_team", "away_team", "home_points",
    "away_points", "raw_json", "fetched_at",
)
_IDENTITY_FIELDS = (
    "sport", "canonical_id", "provider", "provider_team_id", "normalized_name",
    "display_name", "league_id",
)
_ARTIFACT_FIELDS = (
    "version", "sport", "status", "training_cutoff", "dataset_fingerprint",
    "feature_version", "created_at",
)


class DatasetValidationError(ValueError):
    """Raised when an export is incomplete, corrupted or schema-invalid."""


# ---------------------------------------------------------------------------
# Small deterministic helpers
# ---------------------------------------------------------------------------


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "isoformat") and not isinstance(value, str):
        try:
            return value.isoformat()
        except Exception:
            return str(value)
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(
        _jsonable(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _text(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _positive_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    parsed = historical_match_policy.parse_strict_int(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _score_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    parsed = historical_match_policy.parse_strict_int(value)
    if parsed is None or parsed < 0:
        return None
    return parsed


def _timestamp(value: Any, *, missing_reason: str, invalid_reason: str) -> Tuple[Optional[str], Optional[str]]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, missing_reason
    parsed = time_utils.parse_utc_datetime(value)
    if parsed is None:
        return None, invalid_reason
    return time_utils.format_utc_iso(parsed), None


def _parse_raw_payload(value: Any) -> Tuple[Any, Optional[str]]:
    if value is None:
        return None, REASON_MISSING_RAW_PAYLOAD
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return None, REASON_MISSING_RAW_PAYLOAD
    if isinstance(value, str):
        if not value.strip():
            return None, REASON_MISSING_RAW_PAYLOAD
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None, REASON_MISSING_RAW_PAYLOAD
    if isinstance(value, dict):
        payload = _jsonable(value)
        return payload, None if payload else REASON_MISSING_RAW_PAYLOAD
    if isinstance(value, list):
        payload = _jsonable(value)
        return payload, None if payload else REASON_MISSING_RAW_PAYLOAD
    return None, REASON_MISSING_RAW_PAYLOAD


def _normalize_identity_row(row: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(row, Mapping):
        return None
    sport = str(row.get("sport") or "").strip().lower()
    canonical = _text(row.get("canonical_id"))
    provider = str(row.get("provider") or "").strip().lower()
    provider_id = _text(row.get("provider_team_id"))
    if not (sport and canonical and provider and provider_id):
        return None
    return _jsonable(
        {
            "sport": sport,
            "canonical_id": canonical,
            "provider": provider,
            "provider_team_id": provider_id,
            "normalized_name": row.get("normalized_name"),
            "display_name": row.get("display_name"),
            "league_id": row.get("league_id"),
        }
    )


def _build_identity_snapshot(
    sport: str, identity_rows: Iterable[Any]
) -> Dict[str, Any]:
    """Build a strict, sport-isolated identity index from the exported snapshot.

    Duplicate identical mappings are recorded. Conflicting mappings (one
    provider key mapped to different canonical IDs) are never overwritten.
    """
    rows: List[Dict[str, Any]] = []
    malformed = 0
    ignored_other_sport = 0
    occurrences: Dict[Tuple[str, str, str], Dict[str, int]] = {}
    known_canonicals: set = set()
    for raw in identity_rows:
        normalized = _normalize_identity_row(raw)
        if normalized is None:
            malformed += 1
            continue
        if normalized["sport"] != sport:
            ignored_other_sport += 1
            continue
        rows.append(normalized)
        known_canonicals.add(normalized["canonical_id"])
        key = (
            sport,
            normalized["provider"],
            normalized["provider_team_id"],
        )
        counts = occurrences.setdefault(key, {})
        counts[normalized["canonical_id"]] = (
            counts.get(normalized["canonical_id"], 0) + 1
        )
    rows.sort(
        key=lambda item: (
            str(item.get("sport") or ""),
            str(item.get("provider") or ""),
            str(item.get("provider_team_id") or ""),
            str(item.get("canonical_id") or ""),
        )
    )
    index: Dict[Tuple[str, str, str], str] = {}
    conflicts: set = set()
    duplicate_identical: set = set()
    for key, counts in occurrences.items():
        if len(counts) > 1:
            conflicts.add(key)
        elif next(iter(counts.values())) > 1:
            duplicate_identical.add(key)
            index[key] = next(iter(counts))
        else:
            index[key] = next(iter(counts))

    def _issue(key: Tuple[str, str, str]) -> Dict[str, Any]:
        return {
            "sport": key[0],
            "provider": key[1],
            "provider_team_id": key[2],
            "canonical_ids": sorted(occurrences[key]),
        }

    issues = {
        "duplicate_identical_mappings": [_issue(key) for key in sorted(duplicate_identical)],
        "conflicting_mappings": [_issue(key) for key in sorted(conflicts)],
        "malformed_rows": malformed,
        "ignored_other_sport_rows": ignored_other_sport,
    }
    return {
        "sport": sport,
        "rows": rows,
        "index": index,
        "canonical_ids": frozenset(known_canonicals),
        "conflicts": frozenset(conflicts),
        "duplicate_identical": frozenset(duplicate_identical),
        "issues": issues,
    }


def _identity_index(identity_rows: Iterable[Mapping[str, Any]]) -> Dict[Tuple[str, str, str], str]:
    """Compatibility helper returning only non-conflicting mappings."""
    grouped: Dict[str, List[Mapping[str, Any]]] = {}
    for row in identity_rows:
        if isinstance(row, Mapping):
            grouped.setdefault(str(row.get("sport") or "").strip().lower(), []).append(row)
    index: Dict[Tuple[str, str, str], str] = {}
    for sport in grouped:
        snapshot = _build_identity_snapshot(sport, grouped[sport])
        index.update(snapshot["index"])
    return index


def _provider_candidates(raw_payload: Any, source: str, record: Mapping[str, Any]) -> List[str]:
    candidates: List[str] = []
    for value in (
        source,
        record.get("_storage_source"),
        record.get("provider"),
    ):
        text = _text(value)
        if text:
            candidates.append(text.lower())
    if isinstance(raw_payload, dict):
        provenance = raw_payload.get("provider_provenance")
        if isinstance(provenance, dict):
            provider = _text(provenance.get("provider"))
            if provider:
                candidates.append(provider.lower())
        raw_source = _text(raw_payload.get("source"))
        if raw_source:
            candidates.append(raw_source.lower())
    deduped: List[str] = []
    for candidate in candidates:
        if candidate not in deduped:
            deduped.append(candidate)
    return deduped


def _normalize_identity_name(value: Any) -> str:
    """Normalize a team name using the established normalization procedure."""
    text = _text(value)
    if text is None:
        return ""
    try:
        import team_identity

        return str(team_identity.normalize_team_name(text)).strip().lower()
    except Exception:
        return text.strip().lower()


def _names_match_helper(incoming: Any, stored_normalized: Any) -> bool:
    """Compare an incoming team name with a stored normalized identity name."""
    incoming_text = _text(incoming)
    stored_text = _text(stored_normalized)
    if incoming_text is None or stored_text is None:
        return False
    incoming_norm = _normalize_identity_name(incoming_text)
    stored_norm = _normalize_identity_name(stored_text)
    if not incoming_norm or not stored_norm:
        return False
    if incoming_norm == stored_norm:
        return True
    if incoming_text.strip().lower() == stored_text.strip().lower():
        return True
    return False


def _incoming_team_name(
    record: Mapping[str, Any], raw_payload: Any, team_id_text: str
) -> Optional[str]:
    """Find the incoming team name that corresponds to one provider team id."""
    names: Dict[str, str] = {}

    def _add(mapping: Any) -> None:
        if not isinstance(mapping, Mapping):
            return
        for side in ("home", "away"):
            tid = _text(mapping.get(f"{side}_team_id"))
            name = _text(
                mapping.get(f"{side}_team")
                or mapping.get(f"{side}_team_name")
                or mapping.get(f"{side}_name")
            )
            if tid is not None and name is not None:
                names.setdefault(str(tid), name)
        teams = mapping.get("teams")
        if isinstance(teams, Mapping):
            for side in ("home", "away"):
                entry = teams.get(side)
                if isinstance(entry, Mapping):
                    tid = _text(entry.get("id") or entry.get("team_id"))
                    name = _text(entry.get("name") or entry.get("team_name"))
                    if tid is not None and name is not None:
                        names.setdefault(str(tid), name)

    _add(record)
    if isinstance(raw_payload, Mapping):
        _add(raw_payload)
    return names.get(str(team_id_text))


def _competition_id(record: Mapping[str, Any], raw_payload: Any) -> Optional[str]:
    """Resolve the competition/league id for a record."""
    for source in (record, raw_payload if isinstance(raw_payload, Mapping) else None):
        if not isinstance(source, Mapping):
            continue
        value = source.get("league_id")
        if value is None:
            value = source.get("competition")
        if value is None:
            league = source.get("league")
            if isinstance(league, Mapping):
                value = league.get("id")
        text = _text(value)
        if text is not None:
            return text
    return None


def _resolve_canonical(
    sport: str,
    snapshot: Mapping[str, Any],
    raw_payload: Any,
    source: str,
    team_id: Any,
    stored_canonical: Any,
    record: Mapping[str, Any],
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve one team identity against the verified snapshot only.

    A stored canonical ID is never trusted on its own. It must be present in
    the snapshot and must agree with the unique provider mapping.

    Scoped alias: an ``espn_nba`` provider may reuse an existing verified
    ``espn_url`` mapping, but only for basketball competition 12, only when the
    provider team id matches exactly, only when the incoming team name matches
    the stored identity name, and only when a single canonical is resolved.
    """
    stored = _text(stored_canonical)
    known = snapshot["canonical_ids"]
    if stored and stored not in known:
        return None, REASON_UNKNOWN_CANONICAL
    team_id_text = _text(team_id)
    if not team_id_text:
        return None, REASON_MISSING_TEAM_IDENTITY
    providers = _provider_candidates(raw_payload, source, record)
    resolved_values: set = set()
    conflicts = snapshot["conflicts"]
    index = snapshot["index"]
    incoming_name = _incoming_team_name(record, raw_payload, team_id_text)
    competition = _competition_id(record, raw_payload)
    for provider in providers:
        key = (sport, provider, team_id_text)
        if key in conflicts:
            return None, REASON_IDENTITY_MAPPING_CONFLICT
        canonical = index.get(key)
        if canonical is not None:
            if canonical not in known:
                return None, REASON_UNKNOWN_CANONICAL
            resolved_values.add(canonical)

        # Scoped espn_nba -> espn_url alias (basketball, competition 12 only).
        if (
            provider == "espn_nba"
            and str(sport).strip().lower() == "basketball"
            and competition == "12"
        ):
            alias_key = (sport, "espn_url", team_id_text)
            if alias_key in conflicts:
                return None, REASON_IDENTITY_MAPPING_CONFLICT
            duplicate_identical = snapshot.get("duplicate_identical") or ()
            if alias_key in duplicate_identical:
                return None, REASON_IDENTITY_MAPPING_CONFLICT
            alias_canonical = index.get(alias_key)
            if alias_canonical is not None:
                if alias_canonical not in known:
                    return None, REASON_UNKNOWN_CANONICAL
                alias_rows = [
                    row
                    for row in (snapshot.get("rows") or [])
                    if str(row.get("sport") or "").strip().lower()
                    == str(sport).strip().lower()
                    and str(row.get("provider") or "").strip().lower() == "espn_url"
                    and _text(row.get("provider_team_id")) == team_id_text
                ]
                if not alias_rows:
                    continue
                # Name must match the stored identity name.
                name_matched_rows = [
                    row
                    for row in alias_rows
                    if _names_match_helper(incoming_name, row.get("normalized_name"))
                ]
                if not name_matched_rows:
                    # Fail closed: do not reuse the mapping on a name mismatch.
                    continue
                # Ambiguous normalized-name match: more than one canonical.
                global_name_rows = [
                    row
                    for row in (snapshot.get("rows") or [])
                    if str(row.get("sport") or "").strip().lower()
                    == str(sport).strip().lower()
                    and str(row.get("provider") or "").strip().lower() == "espn_url"
                    and _normalize_identity_name(row.get("normalized_name"))
                    == _normalize_identity_name(incoming_name)
                    and bool(_normalize_identity_name(row.get("normalized_name")))
                    and bool(_normalize_identity_name(incoming_name))
                ]
                if len({row.get("canonical_id") for row in global_name_rows}) > 1:
                    return None, REASON_IDENTITY_MAPPING_CONFLICT
                alias_canonicals = {
                    row.get("canonical_id") for row in name_matched_rows
                }
                if len(alias_canonicals) != 1:
                    return None, REASON_IDENTITY_MAPPING_CONFLICT
                resolved_values.add(next(iter(alias_canonicals)))
    if not resolved_values:
        if stored:
            return None, REASON_MISSING_IDENTITY_MAPPING
        return None, REASON_UNRESOLVED_CANONICAL
    if len(resolved_values) > 1:
        return None, REASON_IDENTITY_MAPPING_CONFLICT
    resolved = next(iter(resolved_values))
    if stored and stored != resolved:
        return None, REASON_IDENTITY_CANONICAL_MISMATCH
    return resolved, None


def _event_key(
    sport: str,
    competition: str,
    kickoff_at: str,
    home_canonical: str,
    away_canonical: str,
) -> str:
    teams = "|".join(sorted((home_canonical, away_canonical)))
    return f"{sport}|{competition}|{kickoff_at}|{teams}"


# ---------------------------------------------------------------------------
# Normalization of one database row
# ---------------------------------------------------------------------------


def _base_excluded_record(raw_row: Any) -> Dict[str, Any]:
    if isinstance(raw_row, Mapping):
        record = _jsonable(dict(raw_row))
    else:
        record = {"raw_row": _jsonable(raw_row)}
    return record


def _normalize_row(
    sport: str,
    raw_row: Any,
    identities: Mapping[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Return (valid_record, excluded_entry). Exactly one result is non-None."""
    if not isinstance(raw_row, Mapping):
        return None, {
            "reason": REASON_INVALID_ROW,
            "event_key": None,
            "record": _base_excluded_record(raw_row),
        }

    if sport == "football":
        event_id_value = raw_row.get("fixture_id")
        kickoff_column = "kickoff_at"
        home_score_value = raw_row.get("home_goals")
        away_score_value = raw_row.get("away_goals")
        stored_canonical_home = raw_row.get("canonical_home_id")
        stored_canonical_away = raw_row.get("canonical_away_id")
    else:
        event_id_value = raw_row.get("game_id")
        kickoff_column = "game_date"
        home_score_value = raw_row.get("home_points")
        away_score_value = raw_row.get("away_points")
        stored_canonical_home = None
        stored_canonical_away = None

    base = _base_excluded_record(raw_row)

    def _exclude(reason: str, provisional_key: Optional[str] = None) -> Tuple[None, Dict[str, Any]]:
        return None, {
            "reason": reason,
            "event_key": provisional_key,
            "record": base,
        }

    event_id = _text(event_id_value)
    if event_id is None:
        return _exclude(REASON_MISSING_EVENT_ID)

    source = _text(raw_row.get("source"))
    if source is None:
        return _exclude(REASON_MISSING_SOURCE)

    league_id = _positive_int(raw_row.get("league_id"))
    if league_id is None:
        return _exclude(REASON_MISSING_COMPETITION)
    season = _positive_int(raw_row.get("season"))
    if season is None:
        return _exclude(REASON_MISSING_SEASON)

    kickoff_at, kickoff_reason = _timestamp(
        raw_row.get(kickoff_column),
        missing_reason=REASON_MISSING_KICKOFF,
        invalid_reason=REASON_INVALID_KICKOFF,
    )
    if kickoff_reason is not None:
        return _exclude(kickoff_reason)
    fetched_at, fetched_reason = _timestamp(
        raw_row.get("fetched_at"),
        missing_reason=REASON_MISSING_AVAILABILITY,
        invalid_reason=REASON_INVALID_AVAILABILITY,
    )
    if fetched_reason is not None:
        return _exclude(fetched_reason)

    raw_payload, raw_reason = _parse_raw_payload(raw_row.get("raw_json"))
    if raw_reason is not None:
        return _exclude(raw_reason)

    home_team_id_value = _text(raw_row.get("home_team_id"))
    away_team_id_value = _text(raw_row.get("away_team_id"))
    if home_team_id_value is None or away_team_id_value is None:
        return _exclude(REASON_MISSING_TEAM_IDENTITY)
    home_team_id = _positive_int(home_team_id_value) or home_team_id_value
    away_team_id = _positive_int(away_team_id_value) or away_team_id_value
    if str(home_team_id) == str(away_team_id):
        return _exclude(REASON_INVALID_TEAM_IDENTITY)

    canonical_home, home_identity_reason = _resolve_canonical(
        sport,
        identities,
        raw_payload,
        source,
        home_team_id_value,
        stored_canonical_home,
        raw_row,
    )
    if home_identity_reason is not None:
        return _exclude(home_identity_reason)
    canonical_away, away_identity_reason = _resolve_canonical(
        sport,
        identities,
        raw_payload,
        source,
        away_team_id_value,
        stored_canonical_away,
        raw_row,
    )
    if away_identity_reason is not None:
        return _exclude(away_identity_reason)
    if canonical_home is None or canonical_away is None:
        return _exclude(REASON_UNRESOLVED_CANONICAL)
    if canonical_home == canonical_away:
        return _exclude(REASON_INVALID_CANONICAL)

    competition = str(league_id)
    event_key = _event_key(
        sport, competition, kickoff_at, canonical_home, canonical_away
    )

    status_short = _text(raw_row.get("status_short"))
    status_upper = (status_short or "").upper()
    finished_statuses = FOOTBALL_FINISHED if sport == "football" else BASKETBALL_FINISHED
    if status_upper not in finished_statuses:
        return _exclude(REASON_NOT_SETTLED, event_key)

    home_score = _score_int(home_score_value)
    away_score = _score_int(away_score_value)
    target_row: Dict[str, Any] = {
        "status_short": status_short,
        "home_goals": home_score,
        "away_goals": away_score,
        "home_points": home_score,
        "away_points": away_score,
        "home_score": home_score,
        "away_score": away_score,
    }
    targets = _jsonable(
        historical_target_policy.build_targets(
            target_row,
            sport=sport,
            raw_fixture=raw_payload if isinstance(raw_payload, dict) else None,
        )
    )
    if (
        targets.get("target_status") != "COMPLETE"
        or targets.get("result_targets_available") is not True
    ):
        return _exclude(REASON_AMBIGUOUS_TARGET, event_key)

    record: Dict[str, Any] = {
        "event_key": event_key,
        "sport": sport,
        "event_id": event_id_value if isinstance(event_id_value, int) and not isinstance(event_id_value, bool) else event_id,
        "source": source,
        "league_id": league_id,
        "season": season,
        "competition": competition,
        "kickoff_at": kickoff_at,
        "fetched_at": fetched_at,
        "status_short": status_upper,
        "settled": True,
        "home_team_id": home_team_id,
        "away_team_id": away_team_id,
        "canonical_home_id": canonical_home,
        "canonical_away_id": canonical_away,
        "home_team": _text(raw_row.get("home_team")),
        "away_team": _text(raw_row.get("away_team")),
        "home_score": home_score,
        "away_score": away_score,
        "targets": targets,
        "target_policy_version": targets.get("target_policy_version", _TARGET_POLICY_VERSION),
        "raw_json": raw_payload,
    }
    return record, None


# ---------------------------------------------------------------------------
# Export payload construction
# ---------------------------------------------------------------------------


def _record_sort_key(record: Mapping[str, Any]) -> Tuple[str, ...]:
    return (
        str(record.get("kickoff_at") or ""),
        str(record.get("competition") or ""),
        str(record.get("event_key") or ""),
        str(record.get("source") or ""),
        str(record.get("event_id") or ""),
    )


def _excluded_sort_key(entry: Mapping[str, Any]) -> Tuple[str, ...]:
    record = entry.get("record") if isinstance(entry.get("record"), Mapping) else {}
    return (
        str(entry.get("reason") or ""),
        str(entry.get("event_key") or ""),
        str(record.get("league_id") or ""),
        str(record.get("season") or ""),
        str(record.get("source") or ""),
        str(record.get("fixture_id") or record.get("game_id") or ""),
    )


def dataset_fingerprint_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "schema_version": payload.get("schema_version"),
        "sport": payload.get("sport"),
        "selection": payload.get("selection"),
        "records": payload.get("records"),
        "excluded_records": payload.get("excluded_records"),
    }


def dataset_fingerprint(payload: Mapping[str, Any]) -> str:
    return _sha256(dataset_fingerprint_payload(payload))


def content_checksum(payload: Mapping[str, Any]) -> str:
    # The manifest signs content_checksum, so the manifest itself is excluded
    # from the checksum to avoid a circular dependency. Tampering the manifest
    # is caught by its own HMAC and by the binding checks in verify_export_manifest.
    body = {
        k: v
        for k, v in payload.items()
        if k not in ("content_checksum", "export_manifest")
    }
    return _sha256(body)


class VerifiedDatasetRows(list):
    """Comparator rows carrying an authenticated export-manifest trust result.

    ``source_dataset`` retains the authenticated export payload so the exact
    comparator representation can be regenerated and checked at the trust
    boundary. The mutable ``rows_checksum`` is only diagnostic; it is never
    treated as proof of row integrity.
    """

    def __init__(
        self,
        rows=(),
        *,
        trust_result=None,
        rows_checksum=None,
        source_dataset=None,
        allow_unverified=False,
    ):
        super().__init__(rows)
        self.trust_result = trust_result
        self.rows_checksum = rows_checksum
        self.source_dataset = source_dataset
        self.allow_unverified = bool(allow_unverified)


def _rows_checksum(rows: Sequence[Any]) -> str:
    return _sha256([_jsonable(dict(row)) if isinstance(row, Mapping) else _jsonable(row) for row in rows])


def _require_manifest_secret(secret: Any, *, label: str) -> str:
    if not isinstance(secret, str) or len(secret.encode("utf-8")) < MIN_MANIFEST_KEY_BYTES:
        raise DatasetValidationError(
            f"{label} is missing or shorter than {MIN_MANIFEST_KEY_BYTES} UTF-8 bytes."
        )
    return secret


def _manifest_signing_config() -> Tuple[str, str]:
    secret = os.environ.get(MANIFEST_KEY_ENV)
    key_id = _text(os.environ.get(MANIFEST_KEY_ID_ENV))
    if not secret or key_id is None:
        raise DatasetValidationError(
            "dataset export manifest signing key is not configured; set "
            f"{MANIFEST_KEY_ENV} and {MANIFEST_KEY_ID_ENV} from the external secret store."
        )
    return key_id, _require_manifest_secret(secret, label="dataset manifest signing key")


def _trusted_manifest_keys() -> Dict[str, str]:
    if MANIFEST_TRUSTED_KEYS_ENV in os.environ:
        raw = os.environ.get(MANIFEST_TRUSTED_KEYS_ENV) or ""
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise DatasetValidationError(
                f"{MANIFEST_TRUSTED_KEYS_ENV} is not valid JSON."
            ) from exc
        if not isinstance(parsed, dict) or not parsed:
            raise DatasetValidationError(
                f"{MANIFEST_TRUSTED_KEYS_ENV} must be a non-empty JSON object of key_id to secret."
            )
        trusted: Dict[str, str] = {}
        for raw_id, secret in parsed.items():
            key_id = _text(raw_id)
            if key_id is None:
                raise DatasetValidationError(
                    f"{MANIFEST_TRUSTED_KEYS_ENV} contains an empty key id."
                )
            trusted[key_id] = _require_manifest_secret(
                secret, label=f"trusted manifest key {key_id!r}"
            )
        return trusted
    secret = os.environ.get(MANIFEST_KEY_ENV)
    key_id = _text(os.environ.get(MANIFEST_KEY_ID_ENV))
    if not secret or key_id is None:
        raise DatasetValidationError(
            "trusted dataset manifest verification key is not configured; set "
            f"{MANIFEST_KEY_ENV} and {MANIFEST_KEY_ID_ENV} or {MANIFEST_TRUSTED_KEYS_ENV}."
        )
    return {key_id: _require_manifest_secret(secret, label="trusted dataset manifest key")}


def _manifest_binding(payload: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "manifest_version": EXPORT_MANIFEST_VERSION,
        "signature_algorithm": EXPORT_MANIFEST_SIGNATURE_ALGORITHM,
        "schema_version": payload.get("schema_version"),
        "sport": payload.get("sport"),
        "exported_at": payload.get("exported_at"),
        "dataset_fingerprint": payload.get("dataset_fingerprint"),
        "content_checksum": payload.get("content_checksum"),
        "records_checksum": _sha256(payload.get("records")),
        "excluded_records_checksum": _sha256(payload.get("excluded_records")),
        "identity_snapshot_checksum": _sha256(payload.get("identity_snapshot")),
        "candidate_artifacts_checksum": _sha256(payload.get("candidate_artifacts")),
        "counts": _jsonable(payload.get("counts")),
        "source_database": _jsonable(payload.get("source_database")),
        "selection": _jsonable(payload.get("selection")),
    }


def _manifest_signature(unsigned_manifest: Mapping[str, Any], secret: str) -> str:
    message = _canonical_json(unsigned_manifest).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def build_export_manifest(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Sign a deterministic manifest binding the complete export content."""
    key_id, secret = _manifest_signing_config()
    binding = _manifest_binding(payload)
    export_id = "exp_" + _sha256(binding)
    manifest = {
        **binding,
        "export_id": export_id,
        "key_id": key_id,
    }
    manifest["signature"] = _manifest_signature(manifest, secret)
    return manifest


def _source_identity_verified(source: Any) -> bool:
    if not isinstance(source, Mapping):
        return False
    if source.get("verification_status") != "VERIFIED":
        return False
    if source.get("verification_method") != "server_metadata":
        return False
    return all(
        _text(source.get(key)) is not None
        for key in _DATASET_IDENTITY_REQUIRED_FIELDS
    )


def _verify_manifest_core(manifest: Any) -> Dict[str, Any]:
    if not isinstance(manifest, Mapping):
        raise DatasetValidationError(
            "EXPORT_MANIFEST_MISSING: dataset export_manifest is missing or not an object."
        )
    required = set(_MANIFEST_BINDING_FIELDS) | {"export_id", "key_id", "signature"}
    if set(manifest) != required:
        raise DatasetValidationError(
            "EXPORT_MANIFEST_INVALID: export manifest fields are missing or unexpected."
        )
    if manifest.get("manifest_version") != EXPORT_MANIFEST_VERSION:
        raise DatasetValidationError(
            "EXPORT_MANIFEST_INVALID: export manifest_version is missing or unsupported."
        )
    if manifest.get("signature_algorithm") != EXPORT_MANIFEST_SIGNATURE_ALGORITHM:
        raise DatasetValidationError(
            "EXPORT_MANIFEST_INVALID: export manifest signature_algorithm is missing or unsupported."
        )
    if not isinstance(manifest.get("source_database"), Mapping):
        raise DatasetValidationError(
            "EXPORT_MANIFEST_INVALID: export manifest source_database metadata is invalid."
        )
    export_id = manifest.get("export_id")
    key_id = manifest.get("key_id")
    if not isinstance(export_id, str) or not export_id.startswith("exp_"):
        raise DatasetValidationError(
            "EXPORT_MANIFEST_INVALID: export manifest export_id is invalid."
        )
    if not isinstance(key_id, str) or not key_id.strip():
        raise DatasetValidationError(
            "EXPORT_MANIFEST_INVALID: export manifest key_id is invalid."
        )
    core = {field: manifest.get(field) for field in _MANIFEST_BINDING_FIELDS}
    expected_export_id = "exp_" + _sha256(core)
    if export_id != expected_export_id:
        raise DatasetValidationError(
            "EXPORT_MANIFEST_INVALID: export_id does not match the manifest binding."
        )
    trusted = _trusted_manifest_keys()
    secret = trusted.get(key_id)
    if secret is None:
        raise DatasetValidationError(
            f"EXPORT_MANIFEST_UNTRUSTED_KEY: key id {key_id!r} is not trusted."
        )
    signature = manifest.get("signature")
    if not isinstance(signature, str) or len(signature) != 64:
        raise DatasetValidationError(
            "EXPORT_MANIFEST_SIGNATURE_INVALID: export manifest signature is missing or malformed."
        )
    unsigned = {key: value for key, value in manifest.items() if key != "signature"}
    expected_signature = _manifest_signature(unsigned, secret)
    if not hmac.compare_digest(signature, expected_signature):
        raise DatasetValidationError(
            "EXPORT_MANIFEST_SIGNATURE_INVALID: export manifest signature is invalid."
        )
    return {
        "manifest_version": manifest["manifest_version"],
        "signature_algorithm": manifest["signature_algorithm"],
        "key_id": key_id,
        "export_id": export_id,
        "schema_version": manifest["schema_version"],
        "sport": manifest["sport"],
        "exported_at": manifest["exported_at"],
        "dataset_fingerprint": manifest["dataset_fingerprint"],
        "content_checksum": manifest["content_checksum"],
        "records_checksum": manifest["records_checksum"],
        "counts": copy.deepcopy(manifest["counts"]),
        "source_database": copy.deepcopy(manifest["source_database"]),
        "source_identity_verified": _source_identity_verified(manifest["source_database"]),
        "manifest": copy.deepcopy(dict(manifest)),
    }


def verify_export_manifest(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Verify the manifest HMAC and that it binds this exact dataset content.

    Trusted keys come only from the external environment configuration, never
    from the exported JSON. Missing or invalid configuration fails closed.
    """
    if not isinstance(payload, Mapping):
        raise DatasetValidationError("dataset payload must be an object")
    manifest = payload.get("export_manifest")
    trust = _verify_manifest_core(manifest)
    expected_binding = _manifest_binding(payload)
    manifest_core = {
        field: manifest.get(field) for field in _MANIFEST_BINDING_FIELDS
    }
    if _canonical_json(manifest_core) != _canonical_json(expected_binding):
        raise DatasetValidationError(
            "EXPORT_MANIFEST_BINDING_MISMATCH: export manifest does not match dataset content."
        )
    return trust


def verify_verified_dataset_rows(rows: Any, *, sport: Optional[str] = None) -> Dict[str, Any]:
    """Re-verify an authenticated comparator envelope at the trust boundary.

    The supplied rows are never trusted directly. The authenticated source
    payload is revalidated, its manifest is checked against externally trusted
    keys, and the comparator representation is regenerated from that payload.
    The caller's rows must exactly match the regenerated representation.
    """
    if not isinstance(rows, VerifiedDatasetRows):
        raise DatasetValidationError("verified dataset envelope is missing.")
    trust = getattr(rows, "trust_result", None)
    if not isinstance(trust, Mapping) or not isinstance(trust.get("manifest"), Mapping):
        raise DatasetValidationError("verified dataset trust result is malformed.")
    manifest = trust["manifest"]
    verified_trust = _verify_manifest_core(manifest)
    if sport is not None and manifest.get("sport") != sport:
        raise DatasetValidationError(
            f"verified dataset sport {manifest.get('sport')!r} does not match requested sport {sport!r}."
        )

    source_dataset = getattr(rows, "source_dataset", None)
    if not isinstance(source_dataset, Mapping):
        raise DatasetValidationError(
            "verified dataset source payload is missing or invalid."
        )
    allow_unverified = getattr(rows, "allow_unverified", False)
    if not isinstance(allow_unverified, bool):
        raise DatasetValidationError(
            "verified dataset allowance flag is invalid."
        )

    # The manifest in the envelope must be the manifest of the retained source.
    try:
        source_trust = verify_export_manifest(source_dataset)
    except DatasetValidationError as exc:
        raise DatasetValidationError(
            f"verified dataset source payload failed manifest verification: {exc}"
        ) from exc
    if source_trust.get("export_id") != verified_trust.get("export_id"):
        raise DatasetValidationError(
            "verified dataset source payload does not match the authenticated manifest."
        )
    if source_trust.get("key_id") != verified_trust.get("key_id"):
        raise DatasetValidationError(
            "verified dataset source payload does not match the authenticated manifest."
        )
    if source_trust.get("manifest", {}).get("signature") != manifest.get("signature"):
        raise DatasetValidationError(
            "verified dataset source payload does not match the authenticated manifest."
        )

    # Regenerate the exact comparator representation from authenticated data.
    try:
        canonical_rows = comparator_rows(
            sport if sport is not None else str(manifest.get("sport")),
            source_dataset,
            test_only_allow_unverified_dataset=allow_unverified,
        )
    except Exception as exc:
        raise DatasetValidationError(
            f"verified dataset source payload could not be converted: {exc}"
        ) from exc
    if list(canonical_rows) != list(rows):
        raise DatasetValidationError(
            "verified dataset rows do not match the authenticated source data."
        )

    counts = manifest.get("counts")
    if not isinstance(counts, Mapping) or counts.get("records") != len(rows):
        raise DatasetValidationError(
            "verified dataset row count does not match the authenticated manifest."
        )
    verified_trust["rows_checksum"] = _rows_checksum(rows)
    return verified_trust


def normalize_candidate_artifact_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    cutoff = time_utils.parse_utc_datetime(row.get("training_cutoff"))
    return {
        "version": _text(row.get("version")),
        "sport": _text(row.get("sport")),
        "status": _text(row.get("status")),
        "training_cutoff": time_utils.format_utc_iso(cutoff) if cutoff is not None else row.get("training_cutoff"),
        "dataset_fingerprint": row.get("dataset_fingerprint"),
        "feature_version": row.get("feature_version"),
        "created_at": _text(row.get("created_at")),
    }


def build_dataset_export(
    sport: str,
    rows: Sequence[Mapping[str, Any]],
    identity_rows: Sequence[Mapping[str, Any]] = (),
    artifact_rows: Sequence[Mapping[str, Any]] = (),
    *,
    exported_at: Optional[str] = None,
    database_identity: Optional[Mapping[str, Any]] = None,
    selection: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a deterministic export payload from already-read database rows."""
    if sport not in SUPPORTED_SPORTS:
        raise ValueError(f"unsupported sport: {sport!r}")
    exported_dt = time_utils.parse_utc_datetime(exported_at) if exported_at is not None else None
    if exported_at is None:
        from datetime import datetime, timezone

        exported_dt = datetime.now(timezone.utc)
    elif exported_dt is None:
        raise ValueError("exported_at must be a valid timezone-aware timestamp.")
    exported_text = time_utils.format_utc_iso(exported_dt)

    identity_snapshot_data = _build_identity_snapshot(sport, identity_rows)
    valid_records: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []

    for raw_row in rows:
        record, excluded_entry = _normalize_row(sport, raw_row, identity_snapshot_data)
        if record is not None:
            valid_records.append(record)
        else:
            excluded.append(excluded_entry)

    # Duplicate event keys: exclude every candidate in the duplicate group.
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for record in valid_records:
        grouped.setdefault(record["event_key"], []).append(record)
    records: List[Dict[str, Any]] = []
    for event_key, group in grouped.items():
        if len(group) == 1:
            records.append(group[0])
            continue
        for record in group:
            excluded.append(
                {
                    "reason": REASON_DUPLICATE_EVENT,
                    "event_key": event_key,
                    "duplicate_group_size": len(group),
                    "record": _base_excluded_record(
                        {
                            "event_id": record["event_id"],
                            "source": record["source"],
                            "league_id": record["league_id"],
                            "season": record["season"],
                            "kickoff_at": record["kickoff_at"],
                            "fetched_at": record["fetched_at"],
                            "status_short": record["status_short"],
                            "home_team_id": record["home_team_id"],
                            "away_team_id": record["away_team_id"],
                            "canonical_home_id": record["canonical_home_id"],
                            "canonical_away_id": record["canonical_away_id"],
                            "home_team": record["home_team"],
                            "away_team": record["away_team"],
                            "home_score": record["home_score"],
                            "away_score": record["away_score"],
                            "raw_json": record["raw_json"],
                        }
                    ),
                }
            )

    records.sort(key=_record_sort_key)
    excluded.sort(key=_excluded_sort_key)
    candidate_artifacts = sorted(
        (normalize_candidate_artifact_row(row) for row in artifact_rows),
        key=lambda item: (str(item.get("version") or ""), str(item.get("sport") or "")),
    )
    identity_snapshot = identity_snapshot_data["rows"]
    if database_identity is None:
        database: Dict[str, Any] = {
            "tables": list(DEFAULT_DATABASE_IDENTITY["tables"]),
            "verification_status": "UNVERIFIED",
            "verification_method": None,
        }
    else:
        database = _jsonable(dict(database_identity))
        database.setdefault("verification_status", "UNVERIFIED")
        database.setdefault("verification_method", None)
    resolved_selection = _jsonable(dict(selection)) if selection else {
        "sport": sport,
        "competition_ids": None,
        "seasons": None,
    }

    content: Dict[str, Any] = {
        "schema_version": DATASET_SCHEMA_VERSION,
        "sport": sport,
        "exported_at": exported_text,
        "source_database": database,
        "selection": resolved_selection,
        "contract": {
            "event_key": "sport|competition|kickoff_utc|sorted_canonical_team_ids",
            "competition_isolation": "features use only rows from the event competition",
            "point_in_time_rule": (
                "a historical result enters feature history only when its kickoff and "
                "its fetched_at availability timestamp are both strictly before the "
                "evaluation event kickoff"
            ),
            "target_policy_version": _TARGET_POLICY_VERSION,
            "training_cutoff_rule": (
                "evaluation events at or after the candidate training cutoff are allowed; "
                "events strictly before it are excluded"
            ),
            "no_silent_repair": True,
        },
        "records": records,
        "excluded_records": excluded,
        "identity_snapshot": identity_snapshot,
        "identity_snapshot_issues": identity_snapshot_data["issues"],
        "candidate_artifacts": candidate_artifacts,
        "counts": {
            "total_input_records": len(records) + len(excluded),
            "records": len(records),
            "excluded_records": len(excluded),
            "unique_event_keys": len({record["event_key"] for record in records}),
        },
    }
    content["dataset_fingerprint"] = dataset_fingerprint(content)
    content["content_checksum"] = content_checksum(content)
    content["export_manifest"] = build_export_manifest(content)
    return content


# ---------------------------------------------------------------------------
# Read-only Neon export (SELECT only)
# ---------------------------------------------------------------------------


def _validate_dsn(dsn: Optional[str]) -> str:
    if not isinstance(dsn, str) or not dsn.strip():
        raise DatasetValidationError(
            "A database connection is required from a read-only environment variable."
        )
    return dsn


# Read-only enforcement. The session is set read-only, then the transaction is
# set read-only, then that state is verified before any identity or data query.
# Every probe below fails closed: a missing value, an unexpected value or an
# unreadable probe refuses the export.
READ_ONLY_CONNECTION_OPTIONS = "-c default_transaction_read_only=on"
_SET_TRANSACTION_READ_ONLY_SQL = "SET TRANSACTION READ ONLY"
_TRANSACTION_READ_ONLY_SELECT = (
    "SELECT coalesce(current_setting('transaction_read_only', true), ''), "
    "coalesce(current_setting('default_transaction_read_only', true), '')"
)
_READ_ONLY_WRITE_PRIVILEGES = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "TRUNCATE",
    "REFERENCES",
    "TRIGGER",
)
_READ_ONLY_SCHEMA_PRIVILEGES = ("CREATE",)
_READ_ONLY_SEQUENCE_PRIVILEGES = ("USAGE", "UPDATE")

# Object sweeps skip the PostgreSQL system and internal schemas only.
_SYSTEM_SCHEMA_FILTER = (
    "n.nspname NOT IN ('pg_catalog', 'information_schema') "
    "AND left(n.nspname, 3) <> 'pg_'"
)

# One auditable statement that returns one row per detected write capability.
# The role closure follows role membership recursively, so nested memberships
# and privileges inherited through them are detected. The sweep covers every
# relation, schema and sequence in every non-system schema, ownership by the
# session role or by any role it inherits, the required tables by their
# schema-qualified identity, and database-level TEMP privilege. TEMP comes from
# has_database_privilege, so direct grants, grants inherited through role
# membership and grants to PUBLIC are all detected.
_READ_ONLY_PRIVILEGE_SELECT = (
    "WITH RECURSIVE role_closure AS ("
    "  SELECT r.oid AS role_oid, r.rolname, 0 AS depth"
    "  FROM pg_roles r WHERE r.rolname = current_user"
    "  UNION"
    "  SELECT g.oid, g.rolname, c.depth + 1"
    "  FROM role_closure c"
    "  JOIN pg_auth_members m ON m.member = c.role_oid"
    "  JOIN pg_roles g ON g.oid = m.roleid"
    "  WHERE c.depth < 32"
    "),"
    "required_tables AS ("
    "  SELECT t.identity, to_regclass(t.identity) AS relid,"
    "    position('.' in t.identity) > 0 AS qualified"
    "  FROM unnest(%s::text[]) AS t(identity)"
    "),"
    "required_table_violations AS ("
    "  SELECT 'unqualified required table ' || identity AS violation"
    "  FROM required_tables WHERE NOT qualified"
    "  UNION ALL SELECT 'missing required table ' || identity AS violation"
    "  FROM required_tables WHERE qualified AND relid IS NULL"
    "),"
    "table_write_privileges AS ("
    "  SELECT 'table ' || n.nspname || '.' || c.relname || ' ' || p.privilege"
    "    AS violation"
    "  FROM pg_class c"
    "  JOIN pg_namespace n ON n.oid = c.relnamespace"
    "  CROSS JOIN unnest(%s::text[]) AS p(privilege)"
    "  WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')"
    "    AND " + _SYSTEM_SCHEMA_FILTER + ""
    "    AND has_table_privilege(c.oid, p.privilege)"
    "),"
    "schema_write_privileges AS ("
    "  SELECT 'schema ' || n.nspname || ' ' || p.privilege AS violation"
    "  FROM pg_namespace n"
    "  CROSS JOIN unnest(%s::text[]) AS p(privilege)"
    "  WHERE " + _SYSTEM_SCHEMA_FILTER + ""
    "    AND has_schema_privilege(current_user, n.oid, p.privilege)"
    "),"
    "sequence_write_privileges AS ("
    "  SELECT 'sequence ' || n.nspname || '.' || c.relname || ' ' || p.privilege"
    "    AS violation"
    "  FROM pg_class c"
    "  JOIN pg_namespace n ON n.oid = c.relnamespace"
    "  CROSS JOIN unnest(%s::text[]) AS p(privilege)"
    "  WHERE c.relkind = 'S'"
    "    AND " + _SYSTEM_SCHEMA_FILTER + ""
    "    AND has_sequence_privilege(c.oid, p.privilege)"
    "),"
    "database_temp_privileges AS ("
    "  SELECT 'database ' || d.datname || ' TEMP' AS violation"
    "  FROM pg_database d"
    "  WHERE d.datname = current_database()"
    "    AND has_database_privilege(current_user, d.oid, 'TEMP')"
    "),"
    "role_attribute_violations AS ("
    "  SELECT (CASE WHEN c.depth = 0 THEN 'role ' ELSE 'inherited role ' END)"
    "    || c.rolname || ' ' || a.name AS violation"
    "  FROM role_closure c"
    "  JOIN pg_roles r ON r.oid = c.role_oid"
    "  CROSS JOIN (VALUES ('SUPERUSER'), ('CREATEROLE'), ('CREATEDB'),"
    "    ('REPLICATION'), ('BYPASSRLS')) AS a(name)"
    "  WHERE CASE a.name"
    "    WHEN 'SUPERUSER' THEN r.rolsuper"
    "    WHEN 'CREATEROLE' THEN r.rolcreaterole"
    "    WHEN 'CREATEDB' THEN r.rolcreatedb"
    "    WHEN 'REPLICATION' THEN r.rolreplication"
    "    ELSE r.rolbypassrls END"
    "),"
    "role_membership_violations AS ("
    "  SELECT (CASE WHEN c.depth = 1 THEN 'membership '"
    "    ELSE 'inherited membership level ' || c.depth || ' ' END) || c.rolname"
    "    AS violation"
    "  FROM role_closure c"
    "  WHERE c.depth > 0"
    "),"
    "ownership_violations AS ("
    "  SELECT 'owner table ' || n.nspname || '.' || c.relname AS violation"
    "  FROM pg_class c"
    "  JOIN pg_namespace n ON n.oid = c.relnamespace"
    "  WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')"
    "    AND " + _SYSTEM_SCHEMA_FILTER + ""
    "    AND c.relowner IN (SELECT role_oid FROM role_closure)"
    "  UNION ALL SELECT 'owner schema ' || n.nspname"
    "  FROM pg_namespace n"
    "  WHERE " + _SYSTEM_SCHEMA_FILTER + ""
    "    AND n.nspowner IN (SELECT role_oid FROM role_closure)"
    ")"
    "SELECT violation FROM required_table_violations"
    " UNION ALL SELECT violation FROM table_write_privileges"
    " UNION ALL SELECT violation FROM schema_write_privileges"
    " UNION ALL SELECT violation FROM sequence_write_privileges"
    " UNION ALL SELECT violation FROM database_temp_privileges"
    " UNION ALL SELECT violation FROM role_attribute_violations"
    " UNION ALL SELECT violation FROM role_membership_violations"
    " UNION ALL SELECT violation FROM ownership_violations"
    " ORDER BY 1"
)


_IDENTITY_METADATA_SELECT = (
    "SELECT current_database(), current_user, "
    "coalesce(inet_server_addr()::text, ''), "
    "coalesce(current_setting('neon.project_id', true), ''), "
    "coalesce(current_setting('neon.branch_id', true), ''), "
    "coalesce(current_setting('neon.endpoint_id', true), '')"
)


def _verify_connection_identity(
    fetch: Any,
    expected_identity: Mapping[str, Any],
) -> Dict[str, Any]:
    """Verify database, role, project and branch from server metadata.

    Expected values are checks, not proof. If Neon project/branch metadata is
    absent from the server session, the export fails closed.
    """
    rows = fetch(_IDENTITY_METADATA_SELECT)
    if not rows or not isinstance(rows[0], (list, tuple)) or len(rows[0]) != 6:
        raise DatasetValidationError(
            "database identity metadata could not be read from the server."
        )
    row = rows[0]
    observed = {
        "database": _text(row[0]),
        "role": _text(row[1]),
        "server_address": _text(row[2]),
        "project_id": _text(row[3]),
        "branch_id": _text(row[4]),
        "endpoint_id": _text(row[5]),
    }
    expected = {
        "database": _text(expected_identity.get("database")),
        "role": _text(expected_identity.get("role")),
        "project_id": _text(expected_identity.get("project_id")),
        "branch_id": _text(expected_identity.get("branch_id")),
        "endpoint_id": _text(expected_identity.get("endpoint_id")),
    }
    if expected["database"] and observed["database"] != expected["database"]:
        raise DatasetValidationError(
            f"database {observed['database']!r} does not match required database {expected['database']!r}."
        )
    if expected["role"] and observed["role"] != expected["role"]:
        raise DatasetValidationError(
            f"database session role {observed['role']!r} does not match required read-only role {expected['role']!r}."
        )
    if not observed["project_id"] or not observed["branch_id"]:
        raise DatasetValidationError(
            "Neon project/branch identity could not be verified from server metadata."
        )
    if expected["project_id"] and observed["project_id"] != expected["project_id"]:
        raise DatasetValidationError(
            "Neon project identity from server metadata does not match the expected production project."
        )
    if expected["branch_id"] and observed["branch_id"] != expected["branch_id"]:
        raise DatasetValidationError(
            "Neon branch identity from server metadata does not match the expected production branch."
        )
    if expected["endpoint_id"] and observed["endpoint_id"] != expected["endpoint_id"]:
        raise DatasetValidationError(
            "Neon endpoint identity from server metadata does not match the expected endpoint."
        )
    return {
        "project_id": observed["project_id"],
        "branch_id": observed["branch_id"],
        "database": observed["database"],
        "role": observed["role"],
        "endpoint_id": observed["endpoint_id"] or None,
        "server_address": observed["server_address"] or None,
        "tables": list(DEFAULT_DATABASE_IDENTITY["tables"]),
        "verification_status": "VERIFIED",
        "verification_method": "server_metadata",
    }


def _establish_read_only_transaction(connection: Any, fetch: Any) -> None:
    """Set and verify read-only mode before any identity or data query.

    Both the driver session and the open transaction must report read-only
    state. Any failure refuses the export; there is no fallback read-write path.
    """
    try:
        connection.read_only = True
    except Exception:
        raise DatasetValidationError(
            "read-only session could not be established; export refused."
        ) from None
    if getattr(connection, "read_only", False) is not True:
        raise DatasetValidationError(
            "read-only session could not be established; export refused."
        )
    try:
        fetch(_SET_TRANSACTION_READ_ONLY_SQL)
    except DatasetValidationError:
        raise
    except Exception:
        raise DatasetValidationError(
            "read-only transaction could not be established; export refused."
        ) from None
    rows = fetch(_TRANSACTION_READ_ONLY_SELECT)
    if not rows or not isinstance(rows[0], (list, tuple)) or len(rows[0]) != 2:
        raise DatasetValidationError(
            "transaction read-only state could not be verified; export refused."
        )
    transaction_state = _text(rows[0][0])
    default_state = _text(rows[0][1])
    if transaction_state != "on" or default_state != "on":
        raise DatasetValidationError(
            "transaction is not read-only "
            f"(transaction_read_only={transaction_state!r}, "
            f"default_transaction_read_only={default_state!r}); export refused."
        )


def _assert_read_only_privileges(fetch: Any, tables: Sequence[str]) -> None:
    """Refuse the export when the session role can write or owns any object.

    Role membership is followed recursively, so an elevated privilege inherited
    through a nested membership refuses the export too. Database-level TEMP is
    checked with ``has_database_privilege``, so a direct grant, an inherited
    grant and a grant to PUBLIC all refuse the export. Required tables must be
    given and resolved by schema-qualified identity.
    """
    table_identities = list(tables)
    rows = fetch(
        _READ_ONLY_PRIVILEGE_SELECT,
        (
            table_identities,
            list(_READ_ONLY_WRITE_PRIVILEGES),
            list(_READ_ONLY_SCHEMA_PRIVILEGES),
            list(_READ_ONLY_SEQUENCE_PRIVILEGES),
        ),
    )
    violations = sorted(str(row[0]) for row in rows if row and row[0])
    if violations:
        raise DatasetValidationError(
            "read-only role can write or owns required objects: "
            + ", ".join(violations)
            + "; export refused."
        )


def _export_with_fetch(
    sport: str,
    connection: Any,
    fetch: Any,
    *,
    expected_role: str = "football_audit_ro",
    expected_identity: Optional[Mapping[str, Any]] = None,
    competition_ids: Optional[Sequence[int]] = None,
    seasons: Optional[Sequence[int]] = None,
    exported_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the read-only export steps; the caller owns the rollback."""
    _establish_read_only_transaction(connection, fetch)
    _assert_read_only_privileges(fetch, REQUIRED_TABLE_IDENTITIES)

    expected = {
        "project_id": DEFAULT_DATABASE_IDENTITY["project_id"],
        "branch_id": DEFAULT_DATABASE_IDENTITY["branch_id"],
        "database": DEFAULT_DATABASE_IDENTITY["database"],
        "role": expected_role or DEFAULT_DATABASE_IDENTITY["role"],
    }
    if expected_identity:
        expected.update(_jsonable(dict(expected_identity)))
    identity = _verify_connection_identity(fetch, expected)
    current_role = identity["role"]

    if sport == "football":
        base_sql = _FOOTBALL_SELECT
        order_sql = " ORDER BY league_id, season, kickoff_at, fixture_id, source"
        fields = _FOOTBALL_FIELDS
    else:
        base_sql = _BASKETBALL_SELECT
        order_sql = " ORDER BY league_id, season, game_date, game_id, source"
        fields = _BASKETBALL_FIELDS

    predicates: List[str] = []
    params: List[Any] = []
    if competition_ids:
        clean = [int(value) for value in competition_ids]
        placeholders = ", ".join(["%s"] * len(clean))
        predicates.append(f"league_id IN ({placeholders})")
        params.extend(clean)
    if seasons:
        clean_seasons = [int(value) for value in seasons]
        placeholders = ", ".join(["%s"] * len(clean_seasons))
        predicates.append(f"season IN ({placeholders})")
        params.extend(clean_seasons)
    sql = base_sql + (" WHERE " + " AND ".join(predicates) if predicates else "") + order_sql
    rows = [dict(zip(fields, row)) for row in fetch(sql, tuple(params))]

    identity_rows = [
        dict(zip(_IDENTITY_FIELDS, row))
        for row in fetch(_IDENTITY_SELECT, (sport,))
    ]
    artifact_rows = [
        dict(zip(_ARTIFACT_FIELDS, row))
        for row in fetch(_ARTIFACT_SELECT, (sport,))
    ]
    selection = {
        "sport": sport,
        "competition_ids": [int(v) for v in competition_ids] if competition_ids else None,
        "seasons": [int(v) for v in seasons] if seasons else None,
    }
    # The caller rolls back in a finally block, so no path commits.
    return build_dataset_export(
        sport,
        rows,
        identity_rows,
        artifact_rows,
        exported_at=exported_at,
        database_identity=identity,
        selection=selection,
    )


def export_from_connection(
    sport: str,
    connection: Any,
    *,
    expected_role: str = "football_audit_ro",
    expected_identity: Optional[Mapping[str, Any]] = None,
    competition_ids: Optional[Sequence[int]] = None,
    seasons: Optional[Sequence[int]] = None,
    exported_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Export one sport through an already-open read-only connection.

    Read-only mode is established and verified before any query that reads
    identity or data. Nothing is ever committed. Every path - read-only setup,
    privilege check, identity check, any SELECT and payload construction -
    attempts a rollback. Rollback failure fails closed: a completed export is
    refused when its rollback fails, and a failed export keeps its original
    exception, with the rollback failure attached as an exception note.
    """
    if sport not in SUPPORTED_SPORTS:
        raise ValueError(f"unsupported sport: {sport!r}")

    def _fetch(sql: str, params: Tuple[Any, ...] = ()) -> List[Tuple[Any, ...]]:
        with connection.cursor() as cur:
            cur.execute(sql, params)
            # A SET statement returns no records; psycopg raises on fetchall().
            if getattr(cur, "description", ()) is None:
                return []
            return list(cur.fetchall())

    try:
        result = _export_with_fetch(
            sport,
            connection,
            _fetch,
            expected_role=expected_role,
            expected_identity=expected_identity,
            competition_ids=competition_ids,
            seasons=seasons,
            exported_at=exported_at,
        )
    except BaseException as export_error:
        try:
            connection.rollback()
        except BaseException as rollback_error:
            # Keep the original export exception and type, surface the rollback
            # failure as a note and as the exception context, and never report
            # success. There is no commit and no read-write fallback.
            export_error.add_note(
                "read-only export rollback failed; export refused: "
                f"{rollback_error!r}"
            )
            raise export_error
        raise
    try:
        connection.rollback()
    except BaseException as rollback_error:
        raise DatasetValidationError(
            "read-only export rollback failed; export refused: "
            f"{rollback_error!r}"
        ) from rollback_error
    return result


def export_from_dsn(
    sport: str,
    dsn: Optional[str],
    *,
    expected_role: str = "football_audit_ro",
    expected_identity: Optional[Mapping[str, Any]] = None,
    competition_ids: Optional[Sequence[int]] = None,
    seasons: Optional[Sequence[int]] = None,
    exported_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Connect with psycopg in read-only mode and export one sport."""
    if sport not in SUPPORTED_SPORTS:
        raise ValueError(f"unsupported sport: {sport!r}")
    url = _validate_dsn(dsn)
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - dependency is in requirements
        raise DatasetValidationError("psycopg is required for Neon export.") from exc
    try:
        connection = psycopg.connect(
            url, autocommit=False, options=READ_ONLY_CONNECTION_OPTIONS
        )
    except Exception:
        # Never echo a connection string or chained driver message.
        raise DatasetValidationError("Read-only database connection failed.") from None
    try:
        return export_from_connection(
            sport,
            connection,
            expected_role=expected_role,
            expected_identity=expected_identity,
            competition_ids=competition_ids,
            seasons=seasons,
            exported_at=exported_at,
        )
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Authenticated local dataset verification (no database connection)
# ---------------------------------------------------------------------------


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DatasetValidationError(message)


def _validate_record(
    sport: str, record: Any, seen_keys: set, snapshot: Mapping[str, Any]
) -> None:
    _require(isinstance(record, dict), "record is not an object")
    required = (
        "event_key", "sport", "event_id", "source", "league_id", "season",
        "competition", "kickoff_at", "fetched_at", "status_short", "settled",
        "home_team_id", "away_team_id", "canonical_home_id", "canonical_away_id",
        "home_team", "away_team", "home_score", "away_score", "targets",
        "target_policy_version", "raw_json",
    )
    for key in required:
        _require(key in record, f"record is missing required field {key!r}")
    _require(record["sport"] == sport, "record sport does not match dataset sport")
    for key in ("event_key", "source", "canonical_home_id", "canonical_away_id"):
        _require(isinstance(record.get(key), str) and bool(record[key].strip()), f"record field {key!r} is invalid")
    _require(_positive_int(record.get("league_id")) is not None, "record league_id is invalid")
    _require(_positive_int(record.get("season")) is not None, "record season is invalid")
    kickoff = time_utils.parse_utc_datetime(record.get("kickoff_at"))
    fetched = time_utils.parse_utc_datetime(record.get("fetched_at"))
    _require(kickoff is not None, "record kickoff_at is invalid or timezone-naive")
    _require(fetched is not None, "record fetched_at is invalid or timezone-naive")
    _require(
        record["kickoff_at"] == time_utils.format_utc_iso(kickoff),
        "record kickoff_at is not normalized UTC",
    )
    _require(
        record["fetched_at"] == time_utils.format_utc_iso(fetched),
        "record fetched_at is not normalized UTC",
    )
    _require(record.get("settled") is True, "record is not settled")
    _require(record.get("home_score") is not None and record.get("away_score") is not None, "record score is missing")
    home_canonical = record["canonical_home_id"]
    away_canonical = record["canonical_away_id"]
    _require(home_canonical != away_canonical, "record canonical identities are not distinct")
    expected_key = _event_key(
        sport,
        str(record["league_id"]),
        record["kickoff_at"],
        home_canonical,
        away_canonical,
    )
    _require(record["event_key"] == expected_key, "record event_key does not match its fields")
    _require(record["event_key"] not in seen_keys, "duplicate event key in records")
    seen_keys.add(record["event_key"])
    targets = record.get("targets")
    _require(isinstance(targets, dict), "record targets are missing")
    _require(targets.get("target_status") == "COMPLETE", "record target is not COMPLETE")
    _require(targets.get("result_targets_available") is True, "record result target is unavailable")
    _require(
        targets.get("target_policy_version") == record.get("target_policy_version")
        == _TARGET_POLICY_VERSION,
        "record target policy version is inconsistent",
    )
    raw_payload = record.get("raw_json")
    _require(isinstance(raw_payload, (dict, list)) and bool(raw_payload), "record raw_json payload is missing")
    resolved_home, home_reason = _resolve_canonical(
        sport,
        snapshot,
        raw_payload,
        record["source"],
        record["home_team_id"],
        home_canonical,
        record,
    )
    _require(
        home_reason is None and resolved_home == home_canonical,
        f"record canonical_home_id is not verified by the identity snapshot ({home_reason or 'MISMATCH'})",
    )
    resolved_away, away_reason = _resolve_canonical(
        sport,
        snapshot,
        raw_payload,
        record["source"],
        record["away_team_id"],
        away_canonical,
        record,
    )
    _require(
        away_reason is None and resolved_away == away_canonical,
        f"record canonical_away_id is not verified by the identity snapshot ({away_reason or 'MISMATCH'})",
    )


def _validate_excluded(entry: Any) -> None:
    _require(isinstance(entry, dict), "excluded record entry is not an object")
    _require(isinstance(entry.get("reason"), str) and bool(entry["reason"].strip()), "excluded entry reason is missing")
    _require(isinstance(entry.get("record"), dict), "excluded entry record is missing")


def validate_dataset(payload: Any) -> Dict[str, Any]:
    """Validate an exported dataset; raise DatasetValidationError if unsafe."""
    _require(isinstance(payload, dict), "dataset payload must be an object")
    _require(
        payload.get("schema_version") == DATASET_SCHEMA_VERSION,
        "dataset schema_version is missing or unsupported",
    )
    sport = payload.get("sport")
    _require(sport in SUPPORTED_SPORTS, "dataset sport is missing or unsupported")
    for key in (
        "exported_at", "source_database", "selection", "contract", "records",
        "excluded_records", "identity_snapshot", "counts", "dataset_fingerprint",
        "content_checksum", "export_manifest",
    ):
        _require(key in payload, f"dataset is missing required field {key!r}")
    _require(
        time_utils.parse_utc_datetime(payload.get("exported_at")) is not None,
        "dataset exported_at is invalid or timezone-naive",
    )
    _require(isinstance(payload.get("source_database"), dict), "dataset source_database is invalid")
    _require(isinstance(payload.get("records"), list), "dataset records must be a list")
    _require(isinstance(payload.get("excluded_records"), list), "dataset excluded_records must be a list")
    _require(isinstance(payload.get("identity_snapshot"), list), "dataset identity_snapshot must be a list")
    snapshot = _build_identity_snapshot(sport, payload["identity_snapshot"])
    _require(isinstance(payload.get("dataset_fingerprint"), str), "dataset fingerprint is missing")
    _require(isinstance(payload.get("content_checksum"), str), "dataset checksum is missing")

    expected_checksum = content_checksum(payload)
    _require(
        payload["content_checksum"] == expected_checksum,
        "CHECKSUM_MISMATCH: dataset content checksum does not match",
    )
    expected_fingerprint = dataset_fingerprint(payload)
    _require(
        payload["dataset_fingerprint"] == expected_fingerprint,
        "FINGERPRINT_MISMATCH: dataset fingerprint does not match",
    )

    seen_keys: set = set()
    for record in payload["records"]:
        _validate_record(sport, record, seen_keys, snapshot)
    for entry in payload["excluded_records"]:
        _validate_excluded(entry)

    counts = payload.get("counts")
    _require(isinstance(counts, dict), "dataset counts are missing")
    _require(counts.get("records") == len(payload["records"]), "dataset record count mismatch")
    _require(
        counts.get("excluded_records") == len(payload["excluded_records"]),
        "dataset excluded record count mismatch",
    )
    _require(
        counts.get("total_input_records")
        == len(payload["records"]) + len(payload["excluded_records"]),
        "dataset total input record count mismatch",
    )
    _require(
        counts.get("unique_event_keys") == len(seen_keys),
        "dataset unique event key count mismatch",
    )
    # Verify the authenticated manifest only after structural and content
    # checks so corrupted content still reports its specific checksum/fingerprint
    # or record failure, while any forged/missing signature always fails closed.
    verify_export_manifest(payload)
    return payload


def verify_dataset_file(path: str | Path) -> Dict[str, Any]:
    """Run authenticated local verification on an exported dataset file.

    This stage reads one local file only. It never opens a database connection,
    imports rows or persists anything.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise DatasetValidationError("dataset file could not be read") from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise DatasetValidationError("dataset file is not valid JSON") from exc
    return validate_dataset(payload)


def import_dataset_file(path: str | Path) -> Dict[str, Any]:
    """Compatibility alias for :func:`verify_dataset_file`.

    The old name suggested a database import. This function never imports into
    a database; it only verifies a local file. Use ``verify_dataset_file``.
    """
    return verify_dataset_file(path)


def write_dataset_file(payload: Mapping[str, Any], path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(_jsonable(payload), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Dataset-quality report (no model comparison)
# ---------------------------------------------------------------------------


def _select_candidate_cutoff(
    payload: Mapping[str, Any],
    *,
    candidate_version: Optional[str],
    candidate_training_cutoff: Optional[str],
) -> Tuple[Optional[str], Optional[str], str]:
    """Require an explicit candidate version or explicit training cutoff.

    Ambiguous, missing, wrong-sport or invalid selections fail closed. The
    newest candidate is never selected automatically.
    """
    sport = payload.get("sport")
    artifacts = payload.get("candidate_artifacts") or []
    if not isinstance(artifacts, list):
        raise DatasetValidationError("candidate_artifacts must be a list.")
    version_text = _text(candidate_version)
    if candidate_version is not None and version_text is None:
        raise DatasetValidationError("candidate version must be a non-empty string.")
    if version_text is not None:
        matches = [
            item for item in artifacts
            if isinstance(item, Mapping) and _text(item.get("version")) == version_text
        ]
        if len(matches) == 0:
            raise DatasetValidationError(
                f"candidate version {version_text!r} was not found in the dataset artifacts."
            )
        if len(matches) > 1:
            raise DatasetValidationError(
                f"candidate version {version_text!r} appears more than once; selection is ambiguous."
            )
        selected = matches[0]
        selected_status = _text(selected.get("status"))
        if selected_status != "candidate":
            raise DatasetValidationError(
                f"candidate version {version_text!r} has status {selected_status!r}; "
                "only artifacts with status 'candidate' may be selected."
            )
        selected_sport = _text(selected.get("sport"))
        if selected_sport != sport:
            raise DatasetValidationError(
                f"candidate version {version_text!r} belongs to sport {selected_sport!r}, not {sport!r}."
            )
        artifact_cutoff = time_utils.parse_utc_datetime(selected.get("training_cutoff"))
        if artifact_cutoff is None:
            raise DatasetValidationError(
                f"candidate version {version_text!r} has a missing, invalid or timezone-naive training cutoff."
            )
        artifact_cutoff_text = time_utils.format_utc_iso(artifact_cutoff)
        if candidate_training_cutoff is not None:
            provided = time_utils.parse_utc_datetime(candidate_training_cutoff)
            if provided is None:
                raise DatasetValidationError(
                    "candidate training cutoff is invalid or timezone-naive."
                )
            if time_utils.format_utc_iso(provided) != artifact_cutoff_text:
                raise DatasetValidationError(
                    f"explicit candidate training cutoff does not match candidate version {version_text!r}."
                )
        return version_text, artifact_cutoff_text, "APPLIED"

    if candidate_training_cutoff is None:
        raise DatasetValidationError(
            "candidate selection is missing; provide --candidate-version or "
            "--candidate-training-cutoff explicitly."
        )
    parsed = time_utils.parse_utc_datetime(candidate_training_cutoff)
    if parsed is None:
        raise DatasetValidationError(
            "candidate training cutoff is invalid or timezone-naive."
        )
    return None, time_utils.format_utc_iso(parsed), "APPLIED"


def _history_available_at(record: Mapping[str, Any], evaluation_kickoff: Any) -> bool:
    fetched = time_utils.parse_utc_datetime(record.get("fetched_at"))
    kickoff = time_utils.parse_utc_datetime(record.get("kickoff_at"))
    cutoff = time_utils.parse_utc_datetime(evaluation_kickoff)
    if fetched is None or kickoff is None or cutoff is None:
        return False
    return kickoff < cutoff and fetched < cutoff


def build_quality_report(
    payload: Mapping[str, Any],
    *,
    candidate_version: Optional[str] = None,
    candidate_training_cutoff: Optional[str] = None,
    min_prior_matches: Optional[int] = None,
) -> Dict[str, Any]:
    """Build the required dataset-quality report. No model is scored here."""
    dataset = validate_dataset(payload)
    manifest_trust = verify_export_manifest(dataset)
    sport = dataset["sport"]
    if min_prior_matches is None:
        min_prior_matches = int(getattr(config, "MIN_HISTORICAL_SAMPLE", 5))
    if (
        isinstance(min_prior_matches, bool)
        or not isinstance(min_prior_matches, int)
        or min_prior_matches < 0
    ):
        raise ValueError("min_prior_matches must be a non-negative integer.")

    records: List[Mapping[str, Any]] = list(dataset["records"])
    excluded: List[Mapping[str, Any]] = list(dataset["excluded_records"])
    identity_snapshot_data = _build_identity_snapshot(sport, dataset["identity_snapshot"])

    exclusion_counts: Dict[str, int] = {}
    for entry in excluded:
        reason = str(entry["reason"])
        exclusion_counts[reason] = exclusion_counts.get(reason, 0) + 1

    def _reason_count(*reasons: str) -> int:
        return sum(exclusion_counts.get(reason, 0) for reason in reasons)

    kickoffs = [
        time_utils.parse_utc_datetime(record["kickoff_at"])
        for record in records
    ]
    kickoffs = [value for value in kickoffs if value is not None]
    date_coverage = {
        "start": time_utils.format_utc_iso(min(kickoffs)) if kickoffs else None,
        "end": time_utils.format_utc_iso(max(kickoffs)) if kickoffs else None,
    }

    source_distribution: Dict[str, int] = {}
    for record in records:
        source = str(record.get("source") or "")
        source_distribution[source] = source_distribution.get(source, 0) + 1
    for entry in excluded:
        record = entry.get("record") if isinstance(entry.get("record"), Mapping) else {}
        source = _text(record.get("source"))
        if source is not None:
            source_distribution[source] = source_distribution.get(source, 0) + 1

    all_event_keys = {record["event_key"] for record in records}
    for entry in excluded:
        key = entry.get("event_key")
        if isinstance(key, str) and key:
            all_event_keys.add(key)
    duplicate_groups = {
        entry.get("event_key")
        for entry in excluded
        if entry.get("reason") == REASON_DUPLICATE_EVENT and entry.get("event_key")
    }

    version, cutoff_text, cutoff_status = _select_candidate_cutoff(
        dataset,
        candidate_version=candidate_version,
        candidate_training_cutoff=candidate_training_cutoff,
    )
    selection_source = "candidate_version" if version is not None else "explicit_training_cutoff"
    cutoff_dt = time_utils.parse_utc_datetime(cutoff_text) if cutoff_text else None

    # Point-in-time and minimum-history evaluation per competition.
    by_competition: Dict[str, List[Mapping[str, Any]]] = {}
    for record in records:
        by_competition.setdefault(str(record["league_id"]), []).append(record)
    for cohort in by_competition.values():
        cohort.sort(key=_record_sort_key)

    pit_by_competition: Dict[str, Dict[str, int]] = {}
    pit_pair_exclusions = 0
    pit_events_with_exclusions = 0
    insufficient_history_excluded = 0
    candidate_cutoff_excluded = 0
    eligible_by_competition: Dict[str, int] = {}
    insufficient_by_competition: Dict[str, int] = {}
    cutoff_excluded_by_competition: Dict[str, int] = {}

    for competition, cohort in sorted(by_competition.items()):
        pit_by_competition[competition] = {
            "history_row_exclusions": 0,
            "events_with_excluded_history": 0,
        }
        eligible_here = 0
        insufficient_here = 0
        cutoff_excluded_here = 0
        for index, event in enumerate(cohort):
            event_kickoff = event["kickoff_at"]
            event_kickoff_dt = time_utils.parse_utc_datetime(event_kickoff)
            prior = [
                earlier for earlier in cohort[:index]
                if time_utils.parse_utc_datetime(earlier["kickoff_at"]) is not None
                and time_utils.parse_utc_datetime(earlier["kickoff_at"]) < event_kickoff_dt
            ]
            available = [
                earlier for earlier in prior
                if _history_available_at(earlier, event_kickoff)
            ]
            removed = len(prior) - len(available)
            if removed:
                pit_pair_exclusions += removed
                pit_events_with_exclusions += 1
                pit_by_competition[competition]["history_row_exclusions"] += removed
                pit_by_competition[competition]["events_with_excluded_history"] += 1

            if sport == "football":
                home_key = event["canonical_home_id"]
                away_key = event["canonical_away_id"]
                home_count = sum(
                    1 for earlier in available
                    if home_key in (earlier["canonical_home_id"], earlier["canonical_away_id"])
                )
                away_count = sum(
                    1 for earlier in available
                    if away_key in (earlier["canonical_home_id"], earlier["canonical_away_id"])
                )
            else:
                home_count = sum(
                    1 for earlier in available
                    if str(event["home_team_id"]) in (
                        str(earlier["home_team_id"]), str(earlier["away_team_id"])
                    )
                )
                away_count = sum(
                    1 for earlier in available
                    if str(event["away_team_id"]) in (
                        str(earlier["home_team_id"]), str(earlier["away_team_id"])
                    )
                )
            sufficient_history = (
                home_count >= min_prior_matches and away_count >= min_prior_matches
            )
            if not sufficient_history:
                insufficient_here += 1
                insufficient_history_excluded += 1

            before_cutoff = cutoff_dt is not None and event_kickoff_dt < cutoff_dt
            if before_cutoff:
                cutoff_excluded_here += 1
                candidate_cutoff_excluded += 1

            if sufficient_history and not before_cutoff:
                eligible_here += 1

        eligible_by_competition[competition] = eligible_here
        insufficient_by_competition[competition] = insufficient_here
        cutoff_excluded_by_competition[competition] = cutoff_excluded_here

    final_sample = sum(eligible_by_competition.values())

    report: Dict[str, Any] = {
        "schema_version": "historical-dataset-quality-report-v1",
        "sport": sport,
        "status": "DATASET_QUALITY_ONLY",
        "model_comparison_performed": False,
        "total_records": len(records) + len(excluded),
        "valid_records": len(records),
        "excluded_records": len(excluded),
        "unique_event_keys": len(all_event_keys),
        "date_coverage": date_coverage,
        "source_distribution": dict(sorted(source_distribution.items())),
        "missing_timestamps": {
            "kickoff": exclusion_counts.get(REASON_MISSING_KICKOFF, 0),
            "availability": exclusion_counts.get(REASON_MISSING_AVAILABILITY, 0),
            "total": _reason_count(REASON_MISSING_KICKOFF, REASON_MISSING_AVAILABILITY),
        },
        "invalid_timestamps": {
            "kickoff": exclusion_counts.get(REASON_INVALID_KICKOFF, 0),
            "availability": exclusion_counts.get(REASON_INVALID_AVAILABILITY, 0),
            "total": _reason_count(REASON_INVALID_KICKOFF, REASON_INVALID_AVAILABILITY),
        },
        "missing_raw_payloads": exclusion_counts.get(REASON_MISSING_RAW_PAYLOAD, 0),
        "unresolved_canonical_identities": _reason_count(
            REASON_UNRESOLVED_CANONICAL,
            REASON_UNKNOWN_CANONICAL,
            REASON_MISSING_IDENTITY_MAPPING,
            REASON_IDENTITY_CANONICAL_MISMATCH,
            REASON_IDENTITY_MAPPING_CONFLICT,
        ),
        "unknown_canonical_identities": exclusion_counts.get(REASON_UNKNOWN_CANONICAL, 0),
        "conflicting_identity_mappings": exclusion_counts.get(
            REASON_IDENTITY_MAPPING_CONFLICT, 0
        ),
        "identity_snapshot_issues": identity_snapshot_data["issues"],
        "identity_snapshot_duplicate_mappings": len(
            identity_snapshot_data["duplicate_identical"]
        ),
        "identity_snapshot_conflicting_mappings": len(
            identity_snapshot_data["conflicts"]
        ),
        "ambiguous_or_missing_targets": exclusion_counts.get(REASON_AMBIGUOUS_TARGET, 0),
        "not_settled_exclusions": exclusion_counts.get(REASON_NOT_SETTLED, 0),
        "duplicate_candidates": exclusion_counts.get(REASON_DUPLICATE_EVENT, 0),
        "duplicate_event_groups": len(duplicate_groups),
        "point_in_time_availability_exclusions": {
            "rule": (
                "historical kickoff and fetched_at must both be strictly before the "
                "evaluation event kickoff within the same competition"
            ),
            "history_row_exclusions": pit_pair_exclusions,
            "events_with_excluded_history": pit_events_with_exclusions,
            "by_competition": pit_by_competition,
        },
        "insufficient_point_in_time_history_exclusions": insufficient_history_excluded,
        "insufficient_history_by_competition": insufficient_by_competition,
        "candidate_training_cutoff_exclusions": {
            "status": cutoff_status,
            "selection_source": selection_source,
            "candidate_version": version,
            "candidate_training_cutoff": cutoff_text,
            "rule": (
                "exclude evaluation events strictly before the candidate training "
                "cutoff; equality is allowed because build_dataset rejects rows at "
                "or after the cutoff"
            ),
            "excluded_events": candidate_cutoff_excluded,
            "by_competition": cutoff_excluded_by_competition,
        },
        "eligible_events_by_competition": dict(sorted(eligible_by_competition.items())),
        "final_usable_evaluation_sample_size": final_sample,
        "minimum_prior_matches_per_team": min_prior_matches,
        "exclusion_reasons": dict(sorted(exclusion_counts.items())),
        "dataset_sha256_fingerprint": dataset["dataset_fingerprint"],
        "export_timestamp": dataset["exported_at"],
        "source_database_identity": dataset["source_database"],
        "source_database_identity_verification_status": (
            dataset["source_database"].get("verification_status", "UNVERIFIED")
            if isinstance(dataset["source_database"], Mapping)
            else "UNVERIFIED"
        ),
        "export_manifest_verification": {
            "manifest_version": manifest_trust["manifest_version"],
            "signature_algorithm": manifest_trust["signature_algorithm"],
            "key_id": manifest_trust["key_id"],
            "export_id": manifest_trust["export_id"],
            "verified": True,
            "source_identity_verified": manifest_trust["source_identity_verified"],
        },
    }
    return report


# ---------------------------------------------------------------------------
# Comparator adapter
# ---------------------------------------------------------------------------


def dataset_identity_verified(dataset: Mapping[str, Any]) -> bool:
    """True only for a dataset with a valid trusted manifest and VERIFIED identity.

    JSON verification flags alone are not authentication: the export manifest
    HMAC must verify against externally configured trusted keys and bind this
    exact dataset content.
    """
    try:
        trust = verify_export_manifest(dataset)
    except DatasetValidationError:
        return False
    return bool(trust["source_identity_verified"])


def comparator_rows(
    sport: str,
    dataset: Mapping[str, Any],
    *,
    test_only_allow_unverified_dataset: bool = False,
) -> List[Dict[str, Any]]:
    """Convert validated export records to baseline_reconstruction input rows.

    The adapter attaches ``_available_at`` from the validated ``fetched_at``.
    ``baseline_reconstruction`` filters optional ``_available_at`` rows out of
    feature history when that timestamp is not strictly before the evaluation
    kickoff. Model eligibility and training-cutoff rules stay unchanged.

    Production comparison requires a dataset whose source identity is VERIFIED
    from server metadata. Synthetic test fixtures may set
    ``test_only_allow_unverified_dataset=True`` explicitly; this allowance is
    never enabled by default and never inferred from missing metadata.
    """
    if not isinstance(test_only_allow_unverified_dataset, bool):
        raise ValueError(
            "test_only_allow_unverified_dataset must be a boolean when provided."
        )
    validated = validate_dataset(dataset)
    if validated["sport"] != sport:
        raise ValueError(
            f"dataset sport {validated['sport']!r} does not match requested sport {sport!r}."
        )
    manifest_trust = verify_export_manifest(validated)
    verified = bool(manifest_trust["source_identity_verified"])
    if not verified and not test_only_allow_unverified_dataset:
        raise DatasetValidationError(
            "dataset source identity is not VERIFIED; production comparison requires "
            "a verified source identity from server metadata. Use only an explicit "
            "test-only allowance for synthetic fixtures."
        )
    verification_metadata = {
        "_dataset_identity_verified": verified,
        "_dataset_identity_verification_status": "VERIFIED" if verified else "UNVERIFIED",
        "_dataset_test_only_allowance": bool(
            test_only_allow_unverified_dataset and not verified
        ),
    }
    rows: List[Dict[str, Any]] = []
    for record in validated["records"]:
        raw_payload = record.get("raw_json")
        score_breakdown = (
            raw_payload.get("score")
            if isinstance(raw_payload, dict) and sport == "football"
            else None
        )
        if sport == "football":
            row: Dict[str, Any] = {
                "fixture": {
                    "id": record["event_id"],
                    "date": record["kickoff_at"],
                    "status": {"short": record["status_short"]},
                },
                "league": {
                    "id": int(record["league_id"]),
                    "season": int(record["season"]),
                },
                "teams": {
                    "home": {
                        "id": record["home_team_id"],
                        "name": record.get("home_team"),
                    },
                    "away": {
                        "id": record["away_team_id"],
                        "name": record.get("away_team"),
                    },
                },
                "goals": {
                    "home": record["home_score"],
                    "away": record["away_score"],
                },
                "canonical_home_id": record["canonical_home_id"],
                "canonical_away_id": record["canonical_away_id"],
                "source": record["source"],
                "fetched_at": record["fetched_at"],
                "_available_at": record["fetched_at"],
                "_dataset_event_key": record["event_key"],
                "_requires_availability": True,
                **verification_metadata,
            }
            if isinstance(score_breakdown, dict):
                row["score"] = copy.deepcopy(score_breakdown)
        else:
            row = {
                "id": record["event_id"],
                "date": record["kickoff_at"],
                "status": {"short": record["status_short"]},
                "league": {
                    "id": int(record["league_id"]),
                    "season": int(record["season"]),
                },
                "teams": {
                    "home": {
                        "id": record["home_team_id"],
                        "name": record.get("home_team"),
                    },
                    "away": {
                        "id": record["away_team_id"],
                        "name": record.get("away_team"),
                    },
                },
                "scores": {
                    "home": {"total": record["home_score"]},
                    "away": {"total": record["away_score"]},
                },
                "canonical_home_id": record["canonical_home_id"],
                "canonical_away_id": record["canonical_away_id"],
                "source": record["source"],
                "fetched_at": record["fetched_at"],
                "_available_at": record["fetched_at"],
                "_dataset_event_key": record["event_key"],
                "_requires_availability": True,
                **verification_metadata,
            }
        rows.append(row)
    return VerifiedDatasetRows(
        rows,
        trust_result=manifest_trust,
        rows_checksum=_rows_checksum(rows),
        source_dataset=copy.deepcopy(validated),
        allow_unverified=bool(test_only_allow_unverified_dataset),
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

DEFAULT_DSN_ENV = "FOOTBALL_AUDIT_RO_DSN"


def _parse_int_list(value: Optional[str]) -> Optional[List[int]]:
    if value is None or not value.strip():
        return None
    return [int(part.strip()) for part in value.split(",") if part.strip()]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only historical evaluation dataset exporter, authenticated "
            "local verifier and dataset-quality reporter. This tool never runs "
            "model comparisons and never imports into a database. "
            "Exports are signed with HMAC-SHA256 using external manifest keys "
            f"({MANIFEST_KEY_ENV}, {MANIFEST_KEY_ID_ENV}); trusted verification "
            f"keys may be configured as a rotation ring in {MANIFEST_TRUSTED_KEYS_ENV}."
        )
    )
    sub = parser.add_subparsers(dest="command", required=True)

    export_parser = sub.add_parser("export", help="Export one sport with SELECT only.")
    export_parser.add_argument("--sport", choices=SUPPORTED_SPORTS, required=True)
    export_parser.add_argument(
        "--dsn-env",
        default=DEFAULT_DSN_ENV,
        help="Environment variable that holds the read-only connection string.",
    )
    export_parser.add_argument("--out", required=True)
    export_parser.add_argument("--competition-ids", default=None)
    export_parser.add_argument("--seasons", default=None)
    export_parser.add_argument("--expected-role", default="football_audit_ro")

    verify_parser = sub.add_parser(
        "verify",
        aliases=["import"],
        help=(
            "Authenticated local verification of an export file plus a quality "
            "report. No database connection is made."
        ),
    )
    verify_parser.add_argument("--path", required=True)
    verify_parser.add_argument("--out", required=True)
    verify_parser.add_argument("--candidate-version", default=None)
    verify_parser.add_argument("--candidate-training-cutoff", default=None)
    verify_parser.add_argument("--min-prior-matches", type=int, default=None)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "export":
        dsn = os.environ.get(args.dsn_env)
        try:
            payload = export_from_dsn(
                args.sport,
                dsn,
                expected_role=args.expected_role,
                competition_ids=_parse_int_list(args.competition_ids),
                seasons=_parse_int_list(args.seasons),
            )
        except DatasetValidationError as exc:
            print(f"EXPORT_REJECTED: {exc}", file=sys.stderr)
            return 2
        write_dataset_file(payload, args.out)
        print(
            _canonical_json(
                {
                    "status": "EXPORTED",
                    "sport": args.sport,
                    "records": payload["counts"]["records"],
                    "excluded_records": payload["counts"]["excluded_records"],
                    "dataset_fingerprint": payload["dataset_fingerprint"],
                }
            )
        )
        return 0

    try:
        dataset = verify_dataset_file(args.path)
        report = build_quality_report(
            dataset,
            candidate_version=args.candidate_version,
            candidate_training_cutoff=args.candidate_training_cutoff,
            min_prior_matches=args.min_prior_matches,
        )
    except DatasetValidationError as exc:
        print(f"VERIFICATION_REJECTED: {exc}", file=sys.stderr)
        return 3
    Path(args.out).write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        _canonical_json(
            {
                "status": "DATASET_QUALITY_ONLY",
                "sport": report["sport"],
                "final_usable_evaluation_sample_size": report[
                    "final_usable_evaluation_sample_size"
                ],
                "dataset_sha256_fingerprint": report["dataset_sha256_fingerprint"],
            }
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
