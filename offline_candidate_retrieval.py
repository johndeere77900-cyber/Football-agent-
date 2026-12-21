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

Retrieved rows are bound into a small signed bundle. The bundle is signed with
the existing dataset-manifest HMAC key, so a later job that holds only the
trusted verification keys can check it. Secrets and parameters are never
printed.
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

BUNDLE_SCHEMA_VERSION = "offline-candidate-bundle-v1"
CANDIDATE_STATUS = "candidate"
DEFAULT_EXPECTED_ROLE = "football_audit_ro"
DSN_ENV = pipeline.DEFAULT_DSN_ENV
SUPPORTED_SPORTS = ("football", "basketball")

# One auditable SELECT surface. The read-only role may read this table and
# holds no write privilege on it, so this statement cannot change state.
CANDIDATE_SELECT = (
    "SELECT version, sport, status, created_at, training_cutoff, "
    "dataset_fingerprint, params_json, parent_version, feature_version "
    "FROM public.model_artifacts WHERE sport = %s "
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


def retrieve_candidate_bundle(
    *,
    dsn: Optional[str] = None,
    sports: Sequence[str] = SUPPORTED_SPORTS,
    expected_role: Optional[str] = DEFAULT_EXPECTED_ROLE,
    expected_identity: Optional[Mapping[str, Any]] = None,
    retrieved_at: Optional[str] = None,
    connection: Any = None,
) -> Dict[str, Any]:
    """Read frozen candidate artifacts and return a signed bundle.

    ``connection`` exists so tests can inject a fake read-only session. A real
    run always opens its own connection from ``FOOTBALL_AUDIT_RO_DSN``.
    """
    for sport in sports:
        if sport not in SUPPORTED_SPORTS:
            raise CandidateRetrievalError(f"unsupported sport: {sport!r}")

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
        for sport in sports:
            rows = fetch(CANDIDATE_SELECT, (sport,))
            candidates = [
                artifact
                for artifact in (_artifact_from_row(row) for row in rows)
                if artifact["status"] == CANDIDATE_STATUS
            ]
            if not candidates:
                raise CandidateRetrievalError(
                    f"no candidate artifact is stored for sport {sport!r}."
                )
            candidates.sort(
                key=lambda item: (str(item.get("created_at") or ""), item["version"]),
                reverse=True,
            )
            artifacts.extend(candidates)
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
        if len(matches) != 1:
            raise CandidateRetrievalError(
                f"candidate version {version!r} was not found once for sport {sport!r}."
            )
        return copy.deepcopy(matches[0])
    return copy.deepcopy(candidates[0])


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
    parser.add_argument("--expected-role", default=DEFAULT_EXPECTED_ROLE)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    sports = [item for item in str(args.sports).split() if item]
    try:
        bundle = retrieve_candidate_bundle(
            sports=sports, expected_role=args.expected_role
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
