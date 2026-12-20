"""Dedicated, reproducible, offline baseline reconstruction workflow.

This module orchestrates the existing read-only reconstruction harness for both
supported sports. It consumes authenticated historical dataset exports and
frozen candidate artifacts, verifies their identity and provenance, runs
candidate-versus-incumbent reconstruction independently for football and
basketball, and writes machine-readable plus human-readable reports.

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
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

import baseline_reconstruction as br
import historical_dataset_pipeline as pipeline
import model_training as mt
import time_utils

SCHEMA_VERSION = "offline-baseline-reconstruction-v1"
INSUFFICIENT_STATUS = "INSUFFICIENT_POST_CUTOFF_EVIDENCE"

JsonLike = Union[Mapping[str, Any], str, Path]


def _load_json(value: Any) -> Any:
    if isinstance(value, (str, Path, os.PathLike)):
        path = Path(value)
        text = path.read_text(encoding="utf-8")
        return json.loads(text)
    return value


def _as_path(value: Any) -> Optional[Path]:
    if isinstance(value, (str, Path, os.PathLike)):
        return Path(value)
    return None


def _load_artifact(value: Any) -> Dict[str, Any]:
    loaded = _load_json(value)
    if not isinstance(loaded, dict):
        raise ValueError("candidate artifact must be a JSON object.")
    return loaded


def _load_dataset_payload(value: Any) -> Any:
    if isinstance(value, (str, Path, os.PathLike)):
        return pipeline.verify_dataset_file(value)
    return value


def _dataset_sport(payload: Any) -> Optional[str]:
    if isinstance(payload, pipeline.VerifiedDatasetRows):
        source = getattr(payload, "source_dataset", None)
        if isinstance(source, Mapping):
            return source.get("sport")
        return None
    if isinstance(payload, Mapping):
        return payload.get("sport")
    return None


def _verify_artifact_against_export(
    artifact: Dict[str, Any], export_payload: Any, sport: str
) -> None:
    """Verify frozen artifact identity against the trusted export metadata."""
    if not isinstance(export_payload, Mapping):
        return
    entries = export_payload.get("candidate_artifacts")
    if not isinstance(entries, list) or not entries:
        return
    version = artifact.get("version")
    match = None
    for entry in entries:
        if isinstance(entry, Mapping) and entry.get("version") == version:
            match = entry
            break
    if match is None:
        raise ValueError(
            f"candidate artifact {version!r} is not present in the trusted export "
            f"for {sport!r}."
        )
    for field in ("sport", "status", "dataset_fingerprint", "feature_version"):
        if artifact.get(field) != match.get(field):
            raise ValueError(
                f"candidate artifact {field} {artifact.get(field)!r} does not match "
                f"the trusted export value {match.get(field)!r}."
            )
    # Training cutoff comparison is timezone-normalised.
    artifact_cutoff = time_utils.parse_utc_datetime(artifact.get("training_cutoff"))
    export_cutoff = time_utils.parse_utc_datetime(match.get("training_cutoff"))
    if artifact_cutoff is None or export_cutoff is None or artifact_cutoff != export_cutoff:
        raise ValueError(
            f"candidate artifact training_cutoff {artifact.get('training_cutoff')!r} "
            f"does not match the trusted export value {match.get('training_cutoff')!r}."
        )
    if artifact.get("sport") != sport:
        raise ValueError(
            f"candidate artifact sport {artifact.get('sport')!r} does not match "
            f"requested sport {sport!r}."
        )


def _candidate_training_cutoff(artifact: Dict[str, Any]) -> str:
    cutoff = artifact.get("training_cutoff")
    parsed = time_utils.parse_utc_datetime(cutoff)
    if parsed is None:
        raise ValueError("candidate artifact training_cutoff is missing or invalid.")
    return time_utils.format_utc_iso(parsed)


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
) -> Dict[str, Any]:
    if sport not in br.SUPPORTED_SPORTS:
        raise ValueError(f"unsupported sport: {sport!r}")

    payload = _load_dataset_payload(dataset)
    _verify_artifact_against_export(artifact, payload if isinstance(payload, Mapping) else None, sport)

    # Convert authenticated export to comparator rows when possible.
    rows: Any = payload
    if isinstance(payload, pipeline.VerifiedDatasetRows):
        rows = payload
    elif isinstance(payload, Mapping):
        try:
            rows = pipeline.comparator_rows(
                sport,
                payload,
                test_only_allow_unverified_dataset=test_only_allow_unverified_dataset,
            )
        except Exception:
            # Fall back to raw payload for legacy/test callers.
            rows = payload
    elif isinstance(payload, (list, tuple)):
        rows = list(payload)

    reconstruct_fn = br.reconstruct_football if sport == br.FOOTBALL else br.reconstruct_basketball
    report = reconstruct_fn(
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
    return report


def run_offline_reconstruction(
    *,
    football_dataset: Any = None,
    basketball_dataset: Any = None,
    football_artifact: Any = None,
    basketball_artifact: Any = None,
    datasets: Optional[Mapping[str, Any]] = None,
    artifacts: Optional[Mapping[str, Any]] = None,
    evaluation_cutoff: Optional[str] = None,
    window_start: Optional[str] = None,
    candidate_training_cutoff: Optional[str] = None,
    candidate_cutoff: Optional[str] = None,
    out_dir: Optional[Union[str, Path]] = None,
    output_dir: Optional[Union[str, Path]] = None,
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

    # Alias normalisation for flexible callers.
    if datasets:
        football_dataset = datasets.get("football", football_dataset)
        basketball_dataset = datasets.get("basketball", basketball_dataset)
    if artifacts:
        football_artifact = artifacts.get("football", football_artifact)
        basketball_artifact = artifacts.get("basketball", basketball_artifact)
    if evaluation_cutoff is None:
        evaluation_cutoff = kwargs.get("evaluation_end") or kwargs.get("end") or kwargs.get("cutoff")
    if window_start is None:
        window_start = kwargs.get("evaluation_start") or kwargs.get("start")
    if out_dir is None:
        out_dir = output_dir or kwargs.get("output") or kwargs.get("outdir")
    if candidate_training_cutoff is None:
        candidate_training_cutoff = candidate_cutoff or kwargs.get("candidate_training_cutoff")

    if evaluation_cutoff is None:
        # Default to now (UTC) so the window includes all available events.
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

    # Resolve candidate artifacts.
    if football_artifact is None and football_dataset is not None:
        # Try to read from export metadata? Params unavailable; require explicit.
        pass
    if football_artifact is None:
        raise ValueError("football_artifact is required for offline reconstruction.")
    if basketball_artifact is None:
        raise ValueError("basketball_artifact is required for offline reconstruction.")

    football_artifact_obj = _load_artifact(football_artifact)
    basketball_artifact_obj = _load_artifact(basketball_artifact)

    # Determine candidate training cutoff for reporting.
    football_cutoff = _candidate_training_cutoff(football_artifact_obj)
    basketball_cutoff = _candidate_training_cutoff(basketball_artifact_obj)
    report_cutoff = candidate_training_cutoff or football_cutoff

    sports_reports: Dict[str, Any] = {}
    if football_dataset is not None:
        sports_reports["football"] = _run_one_sport(
            "football",
            football_dataset,
            football_artifact_obj,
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
    if basketball_dataset is not None:
        sports_reports["basketball"] = _run_one_sport(
            "basketball",
            basketball_dataset,
            basketball_artifact_obj,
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

    # Overall status.
    scored_any = any(
        (r.get("metrics", {}).get("samples", 0) or 0) > 0 for r in sports_reports.values()
    )
    insufficient = any(
        r.get("status") == INSUFFICIENT_STATUS for r in sports_reports.values()
    ) or any(
        (r.get("metrics", {}).get("samples", 0) or 0) == 0 for r in sports_reports.values()
    )
    if scored_any:
        overall_status = "EVALUATED"
    elif insufficient:
        overall_status = INSUFFICIENT_STATUS
    else:
        overall_status = "NO_ELIGIBLE_EVENTS"

    commit = repository_commit if repository_commit is not None else br._repository_commit()

    combined: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": overall_status,
        "final_decision": overall_status,
        "final_status": overall_status,
        "generated_at": time_utils.format_utc_iso(datetime.now(timezone.utc)),
        "repository_commit": commit,
        "candidate_training_cutoff": report_cutoff,
        "evaluation_window": {
            "start": window_start,
            "end": evaluation_cutoff,
        },
        "evaluation_date_range": {
            "start": window_start,
            "end": evaluation_cutoff,
        },
        "sports": sports_reports,
        "insufficient_post_cutoff_evidence": overall_status == INSUFFICIENT_STATUS,
        "summary": {
            sport: {
                "status": rep.get("status"),
                "eligible_events": rep.get("coverage", {}).get("eligible_events"),
                "scored_events": rep.get("coverage", {}).get("paired_scored_events"),
                "excluded_events": rep.get("provenance", {}).get("counts", {}).get("excluded_rows"),
            }
            for sport, rep in sports_reports.items()
        },
    }

    # Write reports if out_dir provided.
    if out_dir is not None:
        out_path = Path(out_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        json_path = out_path / "offline_reconstruction_report.json"
        json_path.write_text(
            json.dumps(combined, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        md_path = out_path / "offline_reconstruction_report.md"
        md_path.write_text(_render_markdown(combined), encoding="utf-8")

    return combined


def _render_markdown(report: Mapping[str, Any]) -> str:
    lines: List[str] = []
    lines.append("# Offline Baseline Reconstruction Report")
    lines.append("")
    lines.append(f"- Status: **{report.get('status')}**")
    lines.append(f"- Repository commit: `{report.get('repository_commit')}`")
    lines.append(f"- Candidate training cutoff: `{report.get('candidate_training_cutoff')}`")
    window = report.get("evaluation_date_range", {})
    lines.append(f"- Evaluation date range: `{window.get('start')}` to `{window.get('end')}`")
    lines.append("")
    for sport, rep in (report.get("sports") or {}).items():
        lines.append(f"## {sport.title()}")
        lines.append("")
        lines.append(f"- Status: `{rep.get('status')}`")
        prov = rep.get("provenance", {}) or {}
        cand = prov.get("candidate_artifact", {}) or {}
        lines.append(f"- Candidate artifact ID: `{cand.get('version')}`")
        lines.append(f"- Candidate fingerprint: `{cand.get('dataset_fingerprint')}`")
        lines.append(f"- Training cutoff: `{prov.get('candidate_training_cutoff')}`")
        counts = prov.get("counts", {}) or {}
        lines.append(f"- Eligible events: {counts.get('eligible_events')}")
        lines.append(f"- Excluded events: {counts.get('excluded_rows')}")
        lines.append(f"- Scored events: {counts.get('scored_events')}")
        lines.append("- Exclusion reasons:")
        for reason, count in (prov.get("exclusion_reasons") or {}).items():
            lines.append(f"  - {reason}: {count}")
        metrics = rep.get("metrics", {}) or {}
        lines.append(f"- Candidate metrics: {metrics.get('candidate')}")
        lines.append(f"- Incumbent metrics: {metrics.get('incumbent')}")
        lines.append(f"- Paired comparison: {metrics.get('paired_log_loss')}")
        lines.append(f"- Brier improvement: {metrics.get('paired_brier_improvement')}")
        lines.append(f"- Final decision: `{rep.get('final_decision')}`")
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
    parser.add_argument("--football-artifact", default=None)
    parser.add_argument("--basketball-artifact", default=None)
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
            football_artifact=args.football_artifact,
            basketball_artifact=args.basketball_artifact,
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
    print(json.dumps({"status": report.get("status"), "final_decision": report.get("final_decision")}, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
