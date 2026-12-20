"""Focused regression tests for the offline baseline reconstruction workflow."""

from __future__ import annotations

import copy
import json
import os
import tempfile

import pytest

import historical_dataset_pipeline as pipeline
import offline_baseline_reconstruction as obr
import tests.test_baseline_reconstruction as tbr
import tests.test_historical_dataset_pipeline as tp

FOOTBALL_CUTOFF = "2026-12-20T09:28:43Z"


def _artifacts():
    fa = copy.deepcopy(tbr._football_artifact())
    ba = copy.deepcopy(tbr._basketball_artifact())
    fa["training_cutoff"] = FOOTBALL_CUTOFF
    ba["training_cutoff"] = FOOTBALL_CUTOFF
    return fa, ba


def _export_with_artifacts():
    fa, ba = _artifacts()
    os.environ.setdefault("FOOTBALL_DATASET_MANIFEST_KEY", "0123456789abcdef0123456789abcdef")
    os.environ.setdefault("FOOTBALL_DATASET_MANIFEST_KEY_ID", "test-key")

    def norm(a):
        return pipeline.normalize_candidate_artifact_row(
            {
                "version": a["version"],
                "sport": a["sport"],
                "status": a["status"],
                "training_cutoff": a["training_cutoff"],
                "dataset_fingerprint": a["dataset_fingerprint"],
                "feature_version": a["feature_version"],
                "created_at": "2026-01-01T00:00:00+00:00",
            }
        )

    fp = tp._export_football(artifact_rows=[norm(fa)])
    bp = tp._export_basketball(artifact_rows=[norm(ba)])
    return fp, bp, fa, ba


def test_insufficient_post_cutoff_evidence_status():
    fp, bp, fa, ba = _export_with_artifacts()
    tmp = tempfile.mkdtemp()
    fp_path = os.path.join(tmp, "fp.json")
    bp_path = os.path.join(tmp, "bp.json")
    json.dump(fp, open(fp_path, "w"))
    json.dump(bp, open(bp_path, "w"))
    fa_path = os.path.join(tmp, "fa.json")
    ba_path = os.path.join(tmp, "ba.json")
    json.dump(fa, open(fa_path, "w"))
    json.dump(ba, open(ba_path, "w"))

    report = obr.run_offline_reconstruction(
        football_dataset=fp_path,
        basketball_dataset=bp_path,
        football_artifact=fa_path,
        basketball_artifact=ba_path,
        evaluation_cutoff="2026-12-31T00:00:00+00:00",
        window_start="2025-01-01T00:00:00+00:00",
        candidate_training_cutoff=FOOTBALL_CUTOFF,
        test_only_allow_unverified_dataset=True,
    )
    assert report["status"] == obr.INSUFFICIENT_STATUS
    for sport in ("football", "basketball"):
        assert report["sports"][sport]["status"] == obr.INSUFFICIENT_STATUS
        assert report["sports"][sport]["coverage"]["eligible_events"] == 0


def test_tampered_manifest_fails_closed():
    fp, bp, fa, ba = _export_with_artifacts()
    # Tamper with a record.
    fp["records"][0]["home_score"] = 999
    tmp = tempfile.mkdtemp()
    fp_path = os.path.join(tmp, "fp.json")
    bp_path = os.path.join(tmp, "bp.json")
    json.dump(fp, open(fp_path, "w"))
    json.dump(bp, open(bp_path, "w"))
    fa_path = os.path.join(tmp, "fa.json")
    ba_path = os.path.join(tmp, "ba.json")
    json.dump(fa, open(fa_path, "w"))
    json.dump(ba, open(ba_path, "w"))

    with pytest.raises(Exception):
        obr.run_offline_reconstruction(
            football_dataset=fp_path,
            basketball_dataset=bp_path,
            football_artifact=fa_path,
            basketball_artifact=ba_path,
            evaluation_cutoff="2026-12-31T00:00:00+00:00",
            window_start="2025-01-01T00:00:00+00:00",
            test_only_allow_unverified_dataset=True,
        )


def test_mismatched_artifact_fails_closed():
    fp, bp, fa, ba = _export_with_artifacts()
    fa_bad = copy.deepcopy(fa)
    fa_bad["version"] = "tampered-version"
    tmp = tempfile.mkdtemp()
    fp_path = os.path.join(tmp, "fp.json")
    bp_path = os.path.join(tmp, "bp.json")
    json.dump(fp, open(fp_path, "w"))
    json.dump(bp, open(bp_path, "w"))
    fa_path = os.path.join(tmp, "fa.json")
    ba_path = os.path.join(tmp, "ba.json")
    json.dump(fa_bad, open(fa_path, "w"))
    json.dump(ba, open(ba_path, "w"))

    with pytest.raises(ValueError):
        obr.run_offline_reconstruction(
            football_dataset=fp_path,
            basketball_dataset=bp_path,
            football_artifact=fa_path,
            basketball_artifact=ba_path,
            evaluation_cutoff="2026-12-31T00:00:00+00:00",
            window_start="2025-01-01T00:00:00+00:00",
            test_only_allow_unverified_dataset=True,
        )


def test_sport_isolation():
    with pytest.raises(ValueError):
        obr.run_offline_reconstruction(
            football_dataset=tbr._football_rows(),
            basketball_dataset=tbr._basketball_rows(),
            football_artifact=tbr._basketball_artifact(),
            basketball_artifact=tbr._football_artifact(),
            evaluation_cutoff="2026-12-31T00:00:00+00:00",
            test_only_allow_legacy_rows=True,
        )


def test_training_cutoff_leakage_excludes_before():
    fp, bp, fa, ba = _export_with_artifacts()
    # Use a cutoff that allows some events (early) to verify exclusion reason exists in normal reconstruction
    fa2 = copy.deepcopy(fa)
    fa2["training_cutoff"] = "2025-01-07T15:00:00+00:00"
    ba2 = copy.deepcopy(ba)
    ba2["training_cutoff"] = "2025-01-07T23:00:00+00:00"
    # rebuild exports with updated artifacts
    def norm(a):
        return pipeline.normalize_candidate_artifact_row(
            {
                "version": a["version"],
                "sport": a["sport"],
                "status": a["status"],
                "training_cutoff": a["training_cutoff"],
                "dataset_fingerprint": a["dataset_fingerprint"],
                "feature_version": a["feature_version"],
                "created_at": "2026-01-01T00:00:00+00:00",
            }
        )
    os.environ.setdefault("FOOTBALL_DATASET_MANIFEST_KEY", "0123456789abcdef0123456789abcdef")
    os.environ.setdefault("FOOTBALL_DATASET_MANIFEST_KEY_ID", "test-key")
    fp = tp._export_football(artifact_rows=[norm(fa2)])
    bp = tp._export_basketball(artifact_rows=[norm(ba2)])
    tmp = tempfile.mkdtemp()
    fp_path = os.path.join(tmp, "fp.json")
    bp_path = os.path.join(tmp, "bp.json")
    json.dump(fp, open(fp_path, "w"))
    json.dump(bp, open(bp_path, "w"))
    fa_path = os.path.join(tmp, "fa.json")
    ba_path = os.path.join(tmp, "ba.json")
    json.dump(fa2, open(fa_path, "w"))
    json.dump(ba2, open(ba_path, "w"))

    report = obr.run_offline_reconstruction(
        football_dataset=fp_path,
        basketball_dataset=bp_path,
        football_artifact=fa_path,
        basketball_artifact=ba_path,
        evaluation_cutoff="2025-01-09T00:00:00+00:00",
        window_start="2025-01-06T00:00:00+00:00",
        test_only_allow_unverified_dataset=True,
    )
    assert report["sports"]["football"]["provenance"]["exclusion_reasons"].get(
        "BEFORE_CANDIDATE_TRAINING_CUTOFF"
    ) == 1


def test_failure_path_missing_artifact():
    fp, bp, fa, ba = _export_with_artifacts()
    tmp = tempfile.mkdtemp()
    fp_path = os.path.join(tmp, "fp.json")
    json.dump(fp, open(fp_path, "w"))
    bp_path = os.path.join(tmp, "bp.json")
    json.dump(bp, open(bp_path, "w"))
    with pytest.raises(ValueError):
        obr.run_offline_reconstruction(
            football_dataset=fp_path,
            basketball_dataset=bp_path,
            football_artifact=None,
            basketball_artifact=None,
            evaluation_cutoff="2026-12-31T00:00:00+00:00",
        )
