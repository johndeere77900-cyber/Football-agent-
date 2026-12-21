"""Dedicated, reproducible, offline baseline reconstruction workflow.

This module orchestrates the existing read-only reconstruction harness for both
supported sports. It consumes authenticated historical dataset exports and a
signed frozen-candidate bundle, verifies candidate identity against trusted
export evidence, runs candidate-versus-incumbent reconstruction independently
for football and basketball, and writes machine-readable plus human-readable
reports.

Fail-closed rules:

* the candidate artifact identity is always compared with the signed export
  metadata; a missing or mismatched identity refuses the run. The comparison
  handles the real authenticated ``VerifiedDatasetRows`` envelope, not only a
  plain mapping;
* the candidate bundle must verify against the trusted-key ring and must come
  from the same verified production database as the dataset export;
* a non-zero evaluation sample is not a final decision. ``final_decision`` is
  ``EVALUATED`` only when the sample meets the unchanged production evidence
  threshold, otherwise it is an explicit insufficient-evidence status.

It performs no database writes, no retraining, no activation and no promotion.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

import baseline_reconstruction as br
import historical_dataset_pipeline as pipeline
import model_training as mt
import offline_candidate_retrieval as retrieval
import time_utils

SCHEMA_VERSION = "offline-baseline-reconstruction-v1"
INSUFFICIENT_STATUS = "INSUFFICIENT_POST_CUTOFF_EVIDENCE"
INSUFFICIENT_SAMPLE_STATUS = "INSUFFICIENT_EVALUATION_SAMPLE"
EVALUATED_STATUS = "EVALUATED"
NO_SCORED_STATUS = "NO_SCORED_EVENTS"
NO_ELIGIBLE_STATUS = "NO_ELIGIBLE_EVENTS"
IDENTITY_VERIFIED = "VERIFIED"
IDENTITY_TEST_ONLY = "TEST_ONLY_UNVERIFIED"

PathLike = Union[str, Path, os.PathLike]


def _load_json(value: Any) -> Any:
    if isinstance(value, (str, Path, os.PathLike)):
        return json.loads(Path(value).read_text(encoding="utf-8"))
    return value


def _load_artifact(value: Any) -> Dict[str, Any]:
    loaded = _load_json(value)
    if not isinstance(loaded, dict):
        raise ValueError("candidate artifact must be a JSON object.")
    return loaded


def _load_dataset(value: Any) -> Any:
    """Load a dataset path through authenticated local verification."""
    if isinstance(value, (str, Path, os.PathLike)):
        return pipeline.verify_dataset_file(value)
    return value


def _source_dataset(payload: Any) -> Optional[Mapping[str, Any]]:
    """Return the authenticated export metadata for a dataset input.

    ``VerifiedDatasetRows`` inherits from ``list``, so a plain ``Mapping`` test
    silently loses the payload. The retained source export is the trusted
    evidence and must be read from the envelope itself.
    """
    if isinstance(payload, pipeline.VerifiedDatasetRows):
        source = getattr(payload, "source_dataset", None)
        if not isinstance(source, Mapping):
            raise ValueError(
                "authenticated dataset envelope has no source export metadata."
            )
        return source
    if isinstance(payload, Mapping):
        return payload
    return None


def _verify_artifact_against_export(
    artifact: Mapping[str, Any],
    dataset_payload: Any,
    sport: str,
    *,
    allow_legacy: bool = False,
) -> Dict[str, Any]:
    """Compare frozen candidate identity with the signed export metadata.

    The dataset argument may be the real authenticated ``VerifiedDatasetRows``
    envelope or a plain export mapping. There is no quiet success path: missing
    trusted evidence, a missing export entry, an ambiguous entry or any
    mismatched field raises.
    """
    source = _source_dataset(dataset_payload)
    if source is None:
        if allow_legacy:
            return {
                "status": IDENTITY_TEST_ONLY,
                "verified": None,
                "reason": "no signed export metadata; explicit test-only legacy allowance",
                "candidate_version": artifact.get("version"),
            }
        raise ValueError(
            "trusted export metadata is unavailable; candidate artifact identity "
            "cannot be verified."
        )
    export_sport = source.get("sport")
    if export_sport != sport:
        raise ValueError(
            f"trusted export sport {export_sport!r} does not match requested sport {sport!r}."
        )
    entries = source.get("candidate_artifacts")
    if not isinstance(entries, list) or not entries:
        raise ValueError(
            f"trusted export for {sport!r} carries no candidate artifact metadata; "
            "candidate identity cannot be verified."
        )
    version = artifact.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("candidate artifact version is missing or invalid.")
    matches = [
        entry
        for entry in entries
        if isinstance(entry, Mapping) and entry.get("version") == version
    ]
    if not matches:
        raise ValueError(
            f"candidate artifact {version!r} is not present in the trusted export "
            f"for {sport!r}."
        )
    if len(matches) > 1:
        raise ValueError(
            f"candidate artifact {version!r} appears more than once in the trusted "
            "export; identity is ambiguous."
        )
    match = matches[0]
    for field in ("sport", "status", "dataset_fingerprint", "feature_version"):
        if artifact.get(field) != match.get(field):
            raise ValueError(
                f"candidate artifact {field} {artifact.get(field)!r} does not match "
                f"the trusted export value {match.get(field)!r}."
            )
    artifact_cutoff = time_utils.parse_utc_datetime(artifact.get("training_cutoff"))
    export_cutoff = time_utils.parse_utc_datetime(match.get("training_cutoff"))
    if (
        artifact_cutoff is None
        or export_cutoff is None
        or artifact_cutoff != export_cutoff
    ):
        raise ValueError(
            f"candidate artifact training_cutoff {artifact.get('training_cutoff')!r} "
            f"does not match the trusted export value {match.get('training_cutoff')!r}."
        )
    if artifact.get("sport") != sport:
        raise ValueError(
            f"candidate artifact sport {artifact.get('sport')!r} does not match "
            f"requested sport {sport!r}."
        )
    manifest = source.get("export_manifest")
    manifest = manifest if isinstance(manifest, Mapping) else {}
    return {
        "status": IDENTITY_VERIFIED,
        "verified": True,
        "candidate_version": version,
        "candidate_fingerprint": match.get("dataset_fingerprint"),
        "candidate_feature_version": match.get("feature_version"),
        "candidate_training_cutoff": time_utils.format_utc_iso(export_cutoff),
        "export_id": manifest.get("export_id"),
        "export_key_id": manifest.get("key_id"),
    }


def _verify_bundle_database(
    bundle_trust: Mapping[str, Any], source: Optional[Mapping[str, Any]]
) -> Dict[str, Any]:
    """Require the candidate bundle and the export to share one database."""
    bundle_db = bundle_trust.get("source_database") or {}
    if source is None:
        return {"status": IDENTITY_TEST_ONLY, "verified": None}
    export_db = source.get("source_database")
    if not isinstance(export_db, Mapping):
        raise ValueError("trusted export source database metadata is missing.")
    for field in retrieval._IDENTITY_FIELDS:
        if bundle_db.get(field) != export_db.get(field):
            raise ValueError(
                f"candidate bundle source database {field} does not match the "
                "trusted export; candidate parameters did not come from the "
                "verified production database."
            )
    return {
        "status": IDENTITY_VERIFIED,
        "verified": True,
        "project_id": bundle_db.get("project_id"),
        "branch_id": bundle_db.get("branch_id"),
        "database": bundle_db.get("database"),
        "role": bundle_db.get("role"),
        "verification_method": bundle_db.get("verification_method"),
        "bundle_id": bundle_trust.get("bundle_id"),
        "bundle_key_id": bundle_trust.get("key_id"),
    }


def _sport_decision(
    report: Mapping[str, Any],
    *,
    production_min: int,
) -> Dict[str, Any]:
    """Derive explicit decision fields from the harness report.

    A non-zero sample is never treated as a final decision on its own.
    """
    coverage = report.get("coverage") or {}
    metrics = report.get("metrics") or {}
    provenance = report.get("provenance") or {}
    eligible = int(coverage.get("eligible_events") or 0)
    scored = int(coverage.get("paired_scored_events") or 0)
    pairs = int((metrics.get("paired_log_loss") or {}).get("pairs") or 0)
    exclusions = provenance.get("exclusion_reasons") or {}
    evaluation_executed = eligible > 0 and scored > 0
    sufficient_evidence = scored >= production_min
    comparison_completed = pairs > 0
    if scored > 0 and sufficient_evidence:
        decision = EVALUATED_STATUS
    elif scored > 0:
        decision = INSUFFICIENT_SAMPLE_STATUS
    elif int(exclusions.get("BEFORE_CANDIDATE_TRAINING_CUTOFF") or 0) > 0:
        decision = INSUFFICIENT_STATUS
    elif eligible > 0:
        decision = NO_SCORED_STATUS
    else:
        decision = NO_ELIGIBLE_STATUS
    return {
        "harness_status": report.get("status"),
        "final_decision": decision,
        "evaluation_executed": evaluation_executed,
        "sufficient_evidence": sufficient_evidence,
        "comparison_completed": comparison_completed,
        "scored_events": scored,
        "eligible_events": eligible,
        "production_min_eval_samples": production_min,
    }


def _overall_decision(sport_decisions: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    if not sport_decisions:
        return {
            "final_decision": NO_ELIGIBLE_STATUS,
            "evaluation_executed": False,
            "sufficient_evidence": False,
            "comparison_completed": False,
        }
    decisions = list(sport_decisions.values())
    evaluated = [item for item in decisions if item["final_decision"] == EVALUATED_STATUS]
    insufficient_sample = [
        item for item in decisions if item["final_decision"] == INSUFFICIENT_SAMPLE_STATUS
    ]
    if evaluated and len(evaluated) == len(decisions):
        final = EVALUATED_STATUS
    elif evaluated or insufficient_sample:
        final = INSUFFICIENT_SAMPLE_STATUS
    elif any(item["final_decision"] == INSUFFICIENT_STATUS for item in decisions):
        final = INSUFFICIENT_STATUS
    elif any(item["final_decision"] == NO_SCORED_STATUS for item in decisions):
        final = NO_SCORED_STATUS
    else:
        final = NO_ELIGIBLE_STATUS
    return {
        "final_decision": final,
        "evaluation_executed": any(item["evaluation_executed"] for item in decisions),
        "sufficient_evidence": all(item["sufficient_evidence"] for item in decisions)
        and final == EVALUATED_STATUS,
        "comparison_completed": all(
            item["comparison_completed"] for item in decisions
        ),
    }


def _comparator_input(
    payload: Any,
    sport: str,
    *,
    test_only_allow_unverified_dataset: bool,
) -> Any:
    source = _source_dataset(payload)
    if source is None:
        if not isinstance(payload, (list, tuple)):
            raise ValueError(
                "dataset input is neither an authenticated export nor explicit rows."
            )
        return list(payload)
    return pipeline.comparator_rows(
        sport,
        source,
        test_only_allow_unverified_dataset=test_only_allow_unverified_dataset,
    )


def _run_one_sport(
    sport: str,
    dataset: Any,
    artifact: Dict[str, Any],
    *,
    evaluation_cutoff: str,
    window_start: Optional[str],
    min_prior_matches: Optional[int],
    resamples: int,
    seed: int,
    include_records: bool,
    repository_commit: Optional[str],
    strict_availability: Optional[bool],
    test_only_allow_unverified_dataset: bool,
    test_only_allow_legacy_rows: bool,
    bundle_trust: Optional[Mapping[str, Any]],
    production_min: int,
) -> Dict[str, Any]:
    if sport not in br.SUPPORTED_SPORTS:
        raise ValueError(f"unsupported sport: {sport!r}")

    payload = _load_dataset(dataset)
    source = _source_dataset(payload)
    identity = _verify_artifact_against_export(
        artifact, payload, sport, allow_legacy=test_only_allow_legacy_rows
    )
    database = _verify_bundle_database(bundle_trust or {}, source)

    rows = _comparator_input(
        payload,
        sport,
        test_only_allow_unverified_dataset=test_only_allow_unverified_dataset,
    )
    reconstruct = br.reconstruct_football if sport == br.FOOTBALL else br.reconstruct_basketball
    harness_report = reconstruct(
        rows,
        artifact,
        evaluation_cutoff=evaluation_cutoff,
        window_start=window_start,
        min_prior_matches=min_prior_matches,
        resamples=resamples,
        seed=seed,
        include_records=include_records,
        repository_commit=repository_commit,
        strict_availability=strict_availability,
        test_only_allow_unverified_dataset=test_only_allow_unverified_dataset,
        test_only_allow_legacy_rows=test_only_allow_legacy_rows,
    )
    report = copy.deepcopy(harness_report)
    decision = _sport_decision(report, production_min=production_min)
    report.update(decision)
    report["status"] = decision["final_decision"]
    provenance = report.setdefault("provenance", {})
    provenance["candidate_identity_verification"] = identity
    provenance["candidate_source_database_verification"] = database
    provenance["candidate_artifact_unchanged"] = True
    # The selected artifact ID and the dataset selection are always recorded,
    # per sport, so the report shows exactly what was evaluated.
    report["candidate_artifact_id"] = identity.get("candidate_version") or artifact.get(
        "version"
    )
    report["dataset_selection"] = (
        copy.deepcopy(source.get("selection")) if source is not None else None
    )
    return report


def _resolve_artifact(
    sport: str,
    explicit: Any,
    bundle_trust: Optional[Mapping[str, Any]],
    version: Optional[str],
) -> Dict[str, Any]:
    """Resolve one sport's candidate and refuse any other sport's artifact."""
    if explicit is not None:
        artifact = _load_artifact(explicit)
    elif bundle_trust is None:
        raise ValueError(
            f"{sport} candidate artifact is required; provide a signed candidate "
            "bundle or an explicit artifact."
        )
    else:
        artifact = retrieval.select_candidate(bundle_trust, sport, version=version)
    selected_sport = artifact.get("sport")
    if selected_sport != sport:
        raise ValueError(
            f"{sport} reconstruction refused a candidate artifact whose sport is "
            f"{selected_sport!r}; a candidate is never applied to another sport."
        )
    return artifact


def run_offline_reconstruction(
    *,
    football_dataset: Any = None,
    basketball_dataset: Any = None,
    candidate_bundle: Any = None,
    football_artifact: Any = None,
    basketball_artifact: Any = None,
    football_candidate_version: Optional[str] = None,
    basketball_candidate_version: Optional[str] = None,
    candidate_version: Optional[str] = None,
    evaluation_cutoff: Optional[str] = None,
    window_start: Optional[str] = None,
    candidate_training_cutoff: Optional[str] = None,
    out_dir: Optional[PathLike] = None,
    output_dir: Optional[PathLike] = None,
    repository_commit: Optional[str] = None,
    min_prior_matches: Optional[int] = None,
    resamples: int = 2000,
    seed: int = 20260101,
    include_records: bool = False,
    test_only_allow_unverified_dataset: bool = False,
    test_only_allow_legacy_rows: bool = False,
    strict_availability: Optional[bool] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Run the offline reconstruction workflow for both sports."""
    if evaluation_cutoff is None:
        evaluation_cutoff = (
            kwargs.get("evaluation_end")
            or kwargs.get("end")
            or kwargs.get("cutoff")
        )
    if window_start is None:
        window_start = kwargs.get("evaluation_start") or kwargs.get("start")
    if out_dir is None:
        out_dir = output_dir or kwargs.get("output") or kwargs.get("outdir")
    if candidate_version is not None:
        raise ValueError(
            "candidate_version applied to both sports is not supported; use "
            "football_candidate_version and basketball_candidate_version."
        )
    if candidate_training_cutoff is None:
        candidate_training_cutoff = kwargs.get("candidate_cutoff")

    if evaluation_cutoff is None:
        evaluation_cutoff = time_utils.format_utc_iso(datetime.now(timezone.utc))
    cutoff_dt = time_utils.parse_utc_datetime(evaluation_cutoff)
    if cutoff_dt is None:
        raise ValueError("evaluation_cutoff must be a valid timezone-aware timestamp.")
    evaluation_cutoff = time_utils.format_utc_iso(cutoff_dt)

    if window_start is not None:
        start_dt = time_utils.parse_utc_datetime(window_start)
        if start_dt is None:
            raise ValueError("window_start must be a valid timezone-aware timestamp.")
        window_start = time_utils.format_utc_iso(start_dt)

    bundle_trust: Optional[Dict[str, Any]] = None
    if candidate_bundle is not None:
        bundle_trust = retrieval.verify_candidate_bundle(_load_json(candidate_bundle))

    # Each sport selects its own candidate. A football artifact is never used
    # for basketball and the reverse is also refused.
    requested_versions = {
        "football": football_candidate_version,
        "basketball": basketball_candidate_version,
    }
    artifacts = {
        "football": _resolve_artifact(
            "football", football_artifact, bundle_trust, requested_versions["football"]
        ),
        "basketball": _resolve_artifact(
            "basketball",
            basketball_artifact,
            bundle_trust,
            requested_versions["basketball"],
        ),
    }

    production_min = int(mt.PRODUCTION_MIN_EVAL_SAMPLES)
    sports_reports: Dict[str, Any] = {}
    for sport, dataset in (
        ("football", football_dataset),
        ("basketball", basketball_dataset),
    ):
        if dataset is None:
            continue
        sports_reports[sport] = _run_one_sport(
            sport,
            dataset,
            artifacts[sport],
            evaluation_cutoff=evaluation_cutoff,
            window_start=window_start,
            min_prior_matches=min_prior_matches,
            resamples=resamples,
            seed=seed,
            include_records=include_records,
            repository_commit=repository_commit,
            strict_availability=strict_availability,
            test_only_allow_unverified_dataset=test_only_allow_unverified_dataset,
            test_only_allow_legacy_rows=test_only_allow_legacy_rows,
            bundle_trust=bundle_trust,
            production_min=production_min,
        )

    decisions = {
        sport: {
            "final_decision": report["final_decision"],
            "evaluation_executed": report["evaluation_executed"],
            "sufficient_evidence": report["sufficient_evidence"],
            "comparison_completed": report["comparison_completed"],
            "scored_events": report["scored_events"],
            "eligible_events": report["eligible_events"],
        }
        for sport, report in sports_reports.items()
    }
    overall = _overall_decision(decisions)

    resolved_cutoffs = [
        report.get("provenance", {}).get("candidate_training_cutoff")
        for report in sports_reports.values()
    ]
    report_cutoff = candidate_training_cutoff or next(
        (value for value in resolved_cutoffs if value), None
    )

    commit = repository_commit if repository_commit is not None else br._repository_commit()
    final_decision = overall["final_decision"]

    combined: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": final_decision,
        "final_decision": final_decision,
        "final_status": final_decision,
        "evaluation_executed": overall["evaluation_executed"],
        "sufficient_evidence": overall["sufficient_evidence"],
        "comparison_completed": overall["comparison_completed"],
        "insufficient_post_cutoff_evidence": final_decision == INSUFFICIENT_STATUS,
        "production_min_eval_samples": production_min,
        "generated_at": time_utils.format_utc_iso(datetime.now(timezone.utc)),
        "repository_commit": commit,
        "candidate_training_cutoff": report_cutoff,
        "candidate_bundle": (
            {
                "bundle_id": bundle_trust.get("bundle_id"),
                "key_id": bundle_trust.get("key_id"),
                "retrieved_at": bundle_trust.get("retrieved_at"),
                "source_database": bundle_trust.get("source_database"),
                "versions": sorted(
                    f"{item['sport']}:{item['version']}"
                    for item in bundle_trust.get("artifacts") or []
                ),
            }
            if bundle_trust is not None
            else None
        ),
        "evaluation_window": {"start": window_start, "end": evaluation_cutoff},
        "evaluation_date_range": {"start": window_start, "end": evaluation_cutoff},
        "candidates": {
            sport: {
                "artifact_id": artifacts[sport].get("version"),
                "sport": artifacts[sport].get("sport"),
                "feature_version": artifacts[sport].get("feature_version"),
                "training_cutoff": artifacts[sport].get("training_cutoff"),
                "dataset_fingerprint": artifacts[sport].get("dataset_fingerprint"),
                "requested_version": requested_versions.get(sport),
            }
            for sport in sports_reports
        },
        "dataset_selection": {
            sport: report.get("dataset_selection")
            for sport, report in sports_reports.items()
        },
        "decisions": decisions,
        "sports": sports_reports,
        "summary": {
            sport: {
                "status": report.get("status"),
                "final_decision": report.get("final_decision"),
                "eligible_events": report.get("eligible_events"),
                "scored_events": report.get("scored_events"),
                "sufficient_evidence": report.get("sufficient_evidence"),
            }
            for sport, report in sports_reports.items()
        },
    }

    if out_dir is not None:
        out_path = Path(out_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        (out_path / "offline_reconstruction_report.json").write_text(
            json.dumps(combined, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (out_path / "offline_reconstruction_report.md").write_text(
            _render_markdown(combined), encoding="utf-8"
        )

    return combined


def _render_markdown(report: Mapping[str, Any]) -> str:
    lines: List[str] = []
    lines.append("# Offline Baseline Reconstruction Report")
    lines.append("")
    lines.append(f"- Final decision: **{report.get('final_decision')}**")
    lines.append(f"- Evaluation executed: {report.get('evaluation_executed')}")
    lines.append(f"- Sufficient evidence: {report.get('sufficient_evidence')}")
    lines.append(f"- Comparison completed: {report.get('comparison_completed')}")
    lines.append(f"- Repository commit: `{report.get('repository_commit')}`")
    lines.append(f"- Candidate training cutoff: `{report.get('candidate_training_cutoff')}`")
    lines.append(
        f"- Production minimum evaluation samples: {report.get('production_min_eval_samples')}"
    )
    window = report.get("evaluation_date_range", {})
    lines.append(f"- Evaluation date range: `{window.get('start')}` to `{window.get('end')}`")
    lines.append("")
    for sport, rep in (report.get("sports") or {}).items():
        lines.append(f"## {sport.title()}")
        lines.append("")
        lines.append(f"- Final decision: `{rep.get('final_decision')}`")
        lines.append(f"- Harness status: `{rep.get('harness_status')}`")
        lines.append(f"- Evaluation executed: {rep.get('evaluation_executed')}")
        lines.append(f"- Sufficient evidence: {rep.get('sufficient_evidence')}")
        lines.append(f"- Comparison completed: {rep.get('comparison_completed')}")
        prov = rep.get("provenance", {}) or {}
        identity = prov.get("candidate_identity_verification", {}) or {}
        cand = prov.get("candidate_artifact", {}) or {}
        lines.append(
            f"- Candidate artifact ID: `{rep.get('candidate_artifact_id') or cand.get('version')}`"
        )
        selection = rep.get("dataset_selection") or {}
        lines.append(
            "- Dataset selection: seasons "
            f"`{selection.get('seasons')}`, competitions `{selection.get('competition_ids')}`"
        )
        lines.append(f"- Candidate fingerprint: `{cand.get('dataset_fingerprint')}`")
        lines.append(f"- Candidate identity: `{identity.get('status')}`")
        lines.append(f"- Training cutoff: `{prov.get('candidate_training_cutoff')}`")
        counts = prov.get("counts", {}) or {}
        lines.append(f"- Eligible events: {counts.get('eligible_events')}")
        lines.append(f"- Excluded events: {counts.get('excluded_rows')}")
        lines.append(f"- Scored events: {counts.get('scored_events')}")
        lines.append(f"- Scored sample: {rep.get('scored_events')}")
        lines.append("- Exclusion reasons:")
        for reason, count in (prov.get("exclusion_reasons") or {}).items():
            lines.append(f"  - {reason}: {count}")
        metrics = rep.get("metrics", {}) or {}
        lines.append(f"- Candidate metrics: {metrics.get('candidate')}")
        lines.append(f"- Incumbent metrics: {metrics.get('incumbent')}")
        lines.append(f"- Paired comparison: {metrics.get('paired_log_loss')}")
        lines.append(f"- Brier improvement: {metrics.get('paired_brier_improvement')}")
        lines.append("")
    lines.append(f"## Final decision: {report.get('final_decision')}")
    lines.append("")
    return "\n".join(lines)


# Aliases for flexible callers / tests.
run = run_offline_reconstruction
reconstruct_offline = run_offline_reconstruction
offline_reconstruct = run_offline_reconstruction
run_workflow = run_offline_reconstruction


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Offline baseline reconstruction workflow")
    parser.add_argument("--football-dataset", default=None)
    parser.add_argument("--basketball-dataset", default=None)
    parser.add_argument("--candidate-bundle", default=None)
    parser.add_argument("--football-artifact", default=None)
    parser.add_argument("--basketball-artifact", default=None)
    parser.add_argument("--football-candidate-version", default=None)
    parser.add_argument("--basketball-candidate-version", default=None)
    parser.add_argument("--evaluation-cutoff", default=None)
    parser.add_argument("--window-start", default=None)
    parser.add_argument("--candidate-training-cutoff", default=None)
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--repository-commit", default=None)
    parser.add_argument("--resamples", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=20260101)
    parser.add_argument("--min-prior-matches", type=int, default=None)
    parser.add_argument("--include-records", action="store_true")
    parser.add_argument("--test-only-allow-unverified-dataset", action="store_true")
    parser.add_argument("--test-only-allow-legacy-rows", action="store_true")
    args = parser.parse_args(argv)

    try:
        report = run_offline_reconstruction(
            football_dataset=args.football_dataset,
            basketball_dataset=args.basketball_dataset,
            candidate_bundle=args.candidate_bundle,
            football_artifact=args.football_artifact,
            basketball_artifact=args.basketball_artifact,
            football_candidate_version=args.football_candidate_version,
            basketball_candidate_version=args.basketball_candidate_version,
            evaluation_cutoff=args.evaluation_cutoff,
            window_start=args.window_start,
            candidate_training_cutoff=args.candidate_training_cutoff,
            out_dir=args.out_dir,
            repository_commit=args.repository_commit,
            resamples=args.resamples,
            seed=args.seed,
            min_prior_matches=args.min_prior_matches,
            include_records=args.include_records,
            test_only_allow_unverified_dataset=args.test_only_allow_unverified_dataset,
            test_only_allow_legacy_rows=args.test_only_allow_legacy_rows,
        )
    except Exception as exc:
        print(f"OFFLINE_RECONSTRUCTION_FAILED: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "status": report.get("status"),
                "final_decision": report.get("final_decision"),
                "evaluation_executed": report.get("evaluation_executed"),
                "sufficient_evidence": report.get("sufficient_evidence"),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
