"""Explicit read-only retrieval of frozen candidate artifacts.

The offline reconstruction workflow must not depend on an undocumented
``NEON_DATABASE_URL`` and must never read production artifacts from SQLite.
This module reads frozen candidate rows - including their parameters - through
the approved read-only role only.

Every read follows the same fail-closed rules as the authenticated dataset
exporter:

* the connection string comes from ``FOOTBALL_AUDIT_RO_DSN``;
* the driver session and the transaction must report read-only state;
* the session role must hold no write privilege, no ownership and no role
  membership that grants write capability;
* the Neon project, branch, database and role are verified from server
  metadata before any artifact row is read;
* there is no SQLite fallback and no write path. Nothing is ever committed.

Only the selected candidate for each sport enters the bundle: the explicitly
requested version, or the newest stored candidate for that sport. Every other
candidate row and its parameter payload is discarded, so unnecessary
historical model payloads never travel between jobs.

The selected artifacts are bound into a small signed bundle. The bundle is
signed with the existing dataset-manifest HMAC key, so a later job that holds
only the trusted verification keys can check it. Secrets and parameters are
never printed.
"""

from __future__ import annotations

import argparse
import copy
import hmac
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import historical_dataset_pipeline as pipeline
import time_utils

BUNDLE_SCHEMA_VERSION = "offline-candidate-bundle-v2"
CANDIDATE_STATUS = "candidate"
DEFAULT_EXPECTED_ROLE = "football_audit_ro"
DSN_ENV = pipeline.DEFAULT_DSN_ENV
SUPPORTED_SPORTS = ("football", "basketball")

# Two auditable SELECT statements. The read-only role may read this table and
# holds no write privilege on it, so these statements cannot change state.
# The index statement carries no parameters, so the parameter payload of an
# unselected candidate is never read at all. Only the selected version is then
# read in full.
CANDIDATE_INDEX_SELECT = (
    "SELECT version, sport, status, created_at FROM public.model_artifacts "
    "WHERE sport = %s ORDER BY created_at DESC, version DESC"
)
CANDIDATE_SELECT = (
    "SELECT version, sport, status, created_at, training_cutoff, "
    "dataset_fingerprint, params_json, parent_version, feature_version "
    "FROM public.model_artifacts WHERE sport = %s AND version = %s "
    "ORDER BY created_at DESC, version DESC"
)

_CANDIDATE_FIELDS = (
    "version",
    "sport",
    "status",
    "created_at",
    "training_cutoff",
    "dataset_fingerprint",
    "params_json",
    "parent_version",
    "feature_version",
)

_BUNDLE_BINDING_FIELDS = (
    "schema_version",
    "retrieved_at",
    "source_database",
    "selection",
    "artifacts",
)

_ARTIFACT_FIELDS = (
    "version",
    "sport",
    "status",
    "created_at",
    "training_cutoff",
    "dataset_fingerprint",
    "params",
    "params_sha256",
    "parent_version",
    "feature_version",
)

_IDENTITY_FIELDS = ("project_id", "branch_id", "database", "role")


class CandidateRetrievalError(ValueError):
    """Raised when read-only candidate retrieval cannot be trusted."""


def _sha256(payload: Any) -> str:
    return pipeline._sha256(payload)


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _read_only_fetch(connection: Any) -> Any:
    """Return a fetch helper over an already-open connection."""

    def _fetch(sql: str, params: Tuple[Any, ...] = ()) -> List[Tuple[Any, ...]]:
        with connection.cursor() as cur:
            cur.execute(sql, params)
            if getattr(cur, "description", ()) is None:
                return []
            return list(cur.fetchall())

    return _fetch


def _expected_identity(
    expected_role: Optional[str],
    expected_identity: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    expected = {
        "project_id": pipeline.DEFAULT_DATABASE_IDENTITY["project_id"],
        "branch_id": pipeline.DEFAULT_DATABASE_IDENTITY["branch_id"],
        "database": pipeline.DEFAULT_DATABASE_IDENTITY["database"],
        "role": expected_role or DEFAULT_EXPECTED_ROLE,
    }
    if expected_identity:
        expected.update(dict(expected_identity))
    return expected


def _artifact_from_row(row: Any) -> Dict[str, Any]:
    if not isinstance(row, (list, tuple)) or len(row) != len(_CANDIDATE_FIELDS):
        raise CandidateRetrievalError("candidate artifact row has an unexpected shape.")
    values = dict(zip(_CANDIDATE_FIELDS, row))
    version = _text(values.get("version"))
    if version is None:
        raise CandidateRetrievalError("candidate artifact row has no version.")
    raw_params = values.get("params_json")
    try:
        params = json.loads(raw_params) if isinstance(raw_params, str) else raw_params
    except ValueError:
        raise CandidateRetrievalError(
            f"candidate artifact {version!r} parameters are not valid JSON."
        ) from None
    if not isinstance(params, dict):
        raise CandidateRetrievalError(
            f"candidate artifact {version!r} parameters are missing."
        )
    cutoff = time_utils.parse_utc_datetime(values.get("training_cutoff"))
    if cutoff is None:
        raise CandidateRetrievalError(
            f"candidate artifact {version!r} training cutoff is missing or invalid."
        )
    return {
        "version": version,
        "sport": values.get("sport"),
        "status": values.get("status"),
        "created_at": values.get("created_at"),
        "training_cutoff": time_utils.format_utc_iso(cutoff),
        "dataset_fingerprint": values.get("dataset_fingerprint"),
        "params": params,
        "params_sha256": _sha256(params),
        "parent_version": values.get("parent_version"),
        "feature_version": values.get("feature_version"),
    }


def _index_entries(rows: Iterable[Any], sport: str) -> List[Dict[str, Any]]:
    """Parse the parameter-free candidate index rows for one sport."""
    entries: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            raise CandidateRetrievalError(
                "candidate artifact index row has an unexpected shape."
            )
        version, row_sport, status, created_at = row
        version = _text(version)
        if version is None:
            raise CandidateRetrievalError("candidate artifact index row has no version.")
        if row_sport != sport:
            raise CandidateRetrievalError(
                f"candidate version {version!r} belongs to sport {row_sport!r}, "
                f"not {sport!r}."
            )
        entries.append(
            {
                "version": version,
                "sport": row_sport,
                "status": status,
                "created_at": created_at,
            }
        )
    return entries


def _select_version(
    index_rows: Iterable[Any], sport: str, version: Optional[str] = None
) -> Tuple[str, Dict[str, Any]]:
    """Choose exactly one frozen candidate version for one sport.

    An explicit version must match exactly one row. Without an explicit version
    the newest candidate is chosen, and a tie on the newest creation time is
    ambiguous and refused. A candidate of another sport is never substituted.
    Only metadata is inspected here; the selected row is read afterwards.
    """
    candidates = [
        entry
        for entry in _index_entries(index_rows, sport)
        if entry["status"] == CANDIDATE_STATUS
    ]
    if not candidates:
        raise CandidateRetrievalError(
            f"no candidate artifact is stored for sport {sport!r}."
        )
    if version is not None:
        matches = [item for item in candidates if item["version"] == version]
        if not matches:
            raise CandidateRetrievalError(
                f"candidate version {version!r} was not found for sport {sport!r}."
            )
        if len(matches) > 1:
            raise CandidateRetrievalError(
                f"candidate version {version!r} appears {len(matches)} times for "
                f"sport {sport!r}; selection is ambiguous."
            )
        selected = matches[0]
        mode = "explicit"
    else:
        newest = max(
            candidates,
            key=lambda item: (str(item.get("created_at") or ""), item["version"]),
        )
        newest_created = str(newest.get("created_at") or "")
        ties = [
            item
            for item in candidates
            if str(item.get("created_at") or "") == newest_created
        ]
        if len(ties) > 1:
            raise CandidateRetrievalError(
                f"candidates for sport {sport!r} share the newest creation time "
                f"{newest_created!r}; selection is ambiguous, request an explicit version."
            )
        selected = newest
        mode = "latest"
    return selected["version"], {
        "mode": mode,
        "version": selected["version"],
        "available_candidates": len(candidates),
    }


def retrieve_candidate_bundle(
    *,
    dsn: Optional[str] = None,
    sports: Sequence[str] = SUPPORTED_SPORTS,
    versions: Optional[Mapping[str, Optional[str]]] = None,
    expected_role: Optional[str] = DEFAULT_EXPECTED_ROLE,
    expected_identity: Optional[Mapping[str, Any]] = None,
    retrieved_at: Optional[str] = None,
    connection: Any = None,
) -> Dict[str, Any]:
    """Read the selected frozen candidate per sport and return a signed bundle.

    ``versions`` maps a sport to an optional explicit candidate version. Only
    the selected artifact for each sport is read into the bundle; every other
    candidate payload stays in the database.

    ``connection`` exists so tests can inject a fake read-only session. A real
    run always opens its own connection from ``FOOTBALL_AUDIT_RO_DSN``.
    """
    for sport in sports:
        if sport not in SUPPORTED_SPORTS:
            raise CandidateRetrievalError(f"unsupported sport: {sport!r}")
    requested = {str(key): value for key, value in (versions or {}).items()}
    unknown = sorted(set(requested) - {str(sport) for sport in sports})
    if unknown:
        raise CandidateRetrievalError(
            f"candidate version requested for a sport that is not retrieved: {unknown}."
        )
    for requested_sport, requested_version in requested.items():
        if requested_version is not None and _text(requested_version) is None:
            raise CandidateRetrievalError(
                f"candidate version for sport {requested_sport!r} is empty."
            )

    owns_connection = connection is None
    if owns_connection:
        value = dsn if dsn is not None else os.environ.get(DSN_ENV)
        if not isinstance(value, str) or not value.strip():
            raise CandidateRetrievalError(
                f"{DSN_ENV} is not set; read-only candidate retrieval is required."
            )
        try:
            import psycopg
        except ImportError:
            raise CandidateRetrievalError(
                "psycopg is required for read-only candidate retrieval; there is "
                "no SQLite fallback."
            ) from None
        try:
            connection = psycopg.connect(
                value,
                autocommit=False,
                options=pipeline.READ_ONLY_CONNECTION_OPTIONS,
            )
        except Exception:
            # Never echo a connection string or a chained driver message.
            raise CandidateRetrievalError(
                "Read-only database connection failed."
            ) from None

    try:
        fetch = _read_only_fetch(connection)
        try:
            pipeline._establish_read_only_transaction(connection, fetch)
            pipeline._assert_read_only_privileges(
                fetch, pipeline.REQUIRED_TABLE_IDENTITIES
            )
            identity = pipeline._verify_connection_identity(
                fetch, _expected_identity(expected_role, expected_identity)
            )
        except pipeline.DatasetValidationError as exc:
            raise CandidateRetrievalError(
                f"read-only candidate retrieval refused: {exc}"
            ) from None
        artifacts: List[Dict[str, Any]] = []
        selection: Dict[str, Dict[str, Any]] = {}
        for sport in sports:
            index_rows = fetch(CANDIDATE_INDEX_SELECT, (sport,))
            selected_version, chosen = _select_version(
                index_rows, sport, requested.get(sport)
            )
            rows = fetch(CANDIDATE_SELECT, (sport, selected_version))
            if not rows:
                raise CandidateRetrievalError(
                    f"candidate version {selected_version!r} could not be read for "
                    f"sport {sport!r}."
                )
            if len(rows) > 1:
                raise CandidateRetrievalError(
                    f"candidate version {selected_version!r} appears {len(rows)} times "
                    f"for sport {sport!r}; selection is ambiguous."
                )
            artifact = _artifact_from_row(rows[0])
            if artifact["sport"] != sport:
                raise CandidateRetrievalError(
                    f"candidate version {selected_version!r} belongs to sport "
                    f"{artifact['sport']!r}, not {sport!r}."
                )
            artifacts.append(artifact)
            selection[sport] = chosen
    finally:
        if owns_connection:
            try:
                connection.rollback()
            finally:
                connection.close()

    if retrieved_at is None:
        retrieved_at = time_utils.format_utc_iso(datetime.now(timezone.utc))
    payload = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "retrieved_at": retrieved_at,
        "source_database": identity,
        "selection": selection,
        "artifacts": artifacts,
    }
    return sign_candidate_bundle(payload)


def _bundle_core(payload: Mapping[str, Any]) -> Dict[str, Any]:
    return {field: payload.get(field) for field in _BUNDLE_BINDING_FIELDS}


def sign_candidate_bundle(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Sign a candidate bundle with the existing dataset-manifest HMAC key."""
    if not isinstance(payload, Mapping):
        raise CandidateRetrievalError("candidate bundle must be an object.")
    key_id, secret = pipeline._manifest_signing_config()
    core = _bundle_core(payload)
    unsigned = {
        **core,
        "key_id": key_id,
        "bundle_id": "cnd_" + _sha256(core),
    }
    signed = dict(unsigned)
    signed["signature"] = pipeline._manifest_signature(unsigned, secret)
    return signed


def _validate_bundle_artifact(entry: Any) -> Dict[str, Any]:
    if not isinstance(entry, Mapping) or set(entry) != set(_ARTIFACT_FIELDS):
        raise CandidateRetrievalError(
            "candidate bundle artifact fields are missing or unexpected."
        )
    for field in ("version", "sport", "status", "feature_version", "dataset_fingerprint"):
        if _text(entry.get(field)) is None:
            raise CandidateRetrievalError(
                f"candidate bundle artifact field {field!r} is missing."
            )
    if entry["sport"] not in SUPPORTED_SPORTS:
        raise CandidateRetrievalError(
            f"candidate bundle artifact sport {entry['sport']!r} is unsupported."
        )
    if entry["status"] != CANDIDATE_STATUS:
        raise CandidateRetrievalError(
            f"candidate bundle artifact {entry['version']!r} has status "
            f"{entry['status']!r}; only frozen candidates are allowed."
        )
    if time_utils.parse_utc_datetime(entry["training_cutoff"]) is None:
        raise CandidateRetrievalError(
            f"candidate bundle artifact {entry['version']!r} training cutoff is invalid."
        )
    if not isinstance(entry["params"], dict):
        raise CandidateRetrievalError(
            f"candidate bundle artifact {entry['version']!r} parameters are missing."
        )
    if entry["params_sha256"] != _sha256(entry["params"]):
        raise CandidateRetrievalError(
            f"candidate bundle artifact {entry['version']!r} parameter digest does not match."
        )
    return copy.deepcopy(dict(entry))


def _validate_bundle_selection(
    selection: Any, artifacts: Sequence[Mapping[str, Any]]
) -> Dict[str, Dict[str, Any]]:
    """Require one documented selection per bundled sport."""
    if not isinstance(selection, Mapping):
        raise CandidateRetrievalError(
            "candidate bundle selection metadata is missing or invalid."
        )
    sports = [artifact["sport"] for artifact in artifacts]
    duplicates = sorted({sport for sport in sports if sports.count(sport) > 1})
    if duplicates:
        raise CandidateRetrievalError(
            f"candidate bundle contains more than one artifact for {duplicates}."
        )
    if set(selection) != set(sports):
        raise CandidateRetrievalError(
            "candidate bundle selection does not match the bundled sports."
        )
    validated: Dict[str, Dict[str, Any]] = {}
    for sport in sports:
        entry = selection[sport]
        if not isinstance(entry, Mapping) or set(entry) != {
            "mode",
            "version",
            "available_candidates",
        }:
            raise CandidateRetrievalError(
                f"candidate bundle selection for sport {sport!r} is invalid."
            )
        if entry["mode"] not in ("explicit", "latest"):
            raise CandidateRetrievalError(
                f"candidate bundle selection mode for sport {sport!r} is invalid."
            )
        if _text(entry["version"]) is None:
            raise CandidateRetrievalError(
                f"candidate bundle selection for sport {sport!r} has no version."
            )
        artifact = next(item for item in artifacts if item["sport"] == sport)
        if artifact["version"] != entry["version"]:
            raise CandidateRetrievalError(
                f"candidate bundle selection for sport {sport!r} does not match the "
                "bundled artifact version."
            )
        count = entry["available_candidates"]
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            raise CandidateRetrievalError(
                f"candidate bundle selection for sport {sport!r} has an invalid "
                "candidate count."
            )
        validated[sport] = dict(entry)
    return validated


def verify_candidate_bundle(bundle: Any) -> Dict[str, Any]:
    """Verify the bundle signature and its source database identity."""
    if not isinstance(bundle, Mapping):
        raise CandidateRetrievalError("candidate bundle is missing.")
    required = set(_BUNDLE_BINDING_FIELDS) | {"bundle_id", "key_id", "signature"}
    if set(bundle) != required:
        raise CandidateRetrievalError(
            "candidate bundle fields are missing or unexpected."
        )
    if bundle.get("schema_version") != BUNDLE_SCHEMA_VERSION:
        raise CandidateRetrievalError(
            "candidate bundle schema version is missing or unsupported."
        )
    artifacts = bundle.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        raise CandidateRetrievalError("candidate bundle has no artifacts.")
    source_database = bundle.get("source_database")
    if not isinstance(source_database, Mapping):
        raise CandidateRetrievalError(
            "candidate bundle source database metadata is invalid."
        )
    if not pipeline._source_identity_verified(source_database):
        raise CandidateRetrievalError(
            "candidate bundle source database identity is not VERIFIED from "
            "server metadata."
        )
    core = _bundle_core(bundle)
    if bundle.get("bundle_id") != "cnd_" + _sha256(core):
        raise CandidateRetrievalError(
            "candidate bundle id does not match the bundle binding."
        )
    key_id = _text(bundle.get("key_id"))
    if key_id is None:
        raise CandidateRetrievalError("candidate bundle key id is invalid.")
    trusted = pipeline._trusted_manifest_keys()
    secret = trusted.get(key_id)
    if secret is None:
        raise CandidateRetrievalError(
            f"CANDIDATE_BUNDLE_UNTRUSTED_KEY: key id {key_id!r} is not trusted."
        )
    signature = bundle.get("signature")
    if not isinstance(signature, str) or len(signature) != 64:
        raise CandidateRetrievalError(
            "CANDIDATE_BUNDLE_SIGNATURE_INVALID: signature is missing or malformed."
        )
    unsigned = {key: value for key, value in bundle.items() if key != "signature"}
    if not hmac.compare_digest(
        signature, pipeline._manifest_signature(unsigned, secret)
    ):
        raise CandidateRetrievalError(
            "CANDIDATE_BUNDLE_SIGNATURE_INVALID: signature is invalid."
        )
    return {
        "key_id": key_id,
        "bundle_id": bundle["bundle_id"],
        "retrieved_at": bundle.get("retrieved_at"),
        "source_database": dict(source_database),
        "selection": _validate_bundle_selection(
            bundle.get("selection"),
            [_validate_bundle_artifact(entry) for entry in artifacts],
        ),
        "artifacts": [_validate_bundle_artifact(entry) for entry in artifacts],
    }


def select_candidate(
    bundle_trust: Mapping[str, Any],
    sport: str,
    version: Optional[str] = None,
) -> Dict[str, Any]:
    """Return the requested frozen candidate, or the newest stored candidate."""
    if sport not in SUPPORTED_SPORTS:
        raise CandidateRetrievalError(f"unsupported sport: {sport!r}")
    candidates = [
        artifact
        for artifact in (bundle_trust.get("artifacts") or [])
        if artifact.get("sport") == sport
    ]
    if not candidates:
        raise CandidateRetrievalError(
            f"candidate bundle has no artifact for sport {sport!r}."
        )
    if version is not None:
        matches = [
            artifact for artifact in candidates if artifact.get("version") == version
        ]
        if not matches:
            raise CandidateRetrievalError(
                f"candidate version {version!r} was not found for sport {sport!r}."
            )
        if len(matches) > 1:
            raise CandidateRetrievalError(
                f"candidate version {version!r} appears {len(matches)} times for "
                f"sport {sport!r}; selection is ambiguous."
            )
        return copy.deepcopy(matches[0])
    if len(candidates) > 1:
        raise CandidateRetrievalError(
            f"candidate bundle carries {len(candidates)} artifacts for sport "
            f"{sport!r}; selection is ambiguous, request an explicit version."
        )
    selected = candidates[0]
    if selected.get("sport") != sport:
        raise CandidateRetrievalError(
            f"candidate artifact sport {selected.get('sport')!r} does not match "
            f"requested sport {sport!r}."
        )
    return copy.deepcopy(selected)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read frozen candidate artifacts through the approved read-only role "
            "and write a signed bundle. No writes, no activation."
        )
    )
    parser.add_argument("--out", required=True)
    parser.add_argument(
        "--sports", default=" ".join(SUPPORTED_SPORTS), help="Space separated sports"
    )
    parser.add_argument(
        "--football-version",
        default=None,
        help="Explicit football candidate version; defaults to the newest.",
    )
    parser.add_argument(
        "--basketball-version",
        default=None,
        help="Explicit basketball candidate version; defaults to the newest.",
    )
    parser.add_argument("--expected-role", default=DEFAULT_EXPECTED_ROLE)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    sports = [item for item in str(args.sports).split() if item]
    versions = {
        "football": _text(args.football_version),
        "basketball": _text(args.basketball_version),
    }
    try:
        bundle = retrieve_candidate_bundle(
            sports=sports,
            versions={
                sport: version
                for sport, version in versions.items()
                if sport in sports and version is not None
            },
            expected_role=args.expected_role,
        )
    except CandidateRetrievalError as exc:
        print(f"CANDIDATE_RETRIEVAL_REJECTED: {exc}", file=sys.stderr)
        return 2
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "CANDIDATES_RETRIEVED",
                "bundle_id": bundle["bundle_id"],
                "key_id": bundle["key_id"],
                "selections": bundle["selection"],
                "versions": sorted(
                    f"{item['sport']}:{item['version']}" for item in bundle["artifacts"]
                ),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
