"""Focused regression tests for the offline baseline reconstruction workflow."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import historical_dataset_pipeline as pipeline
import model_training as mt
import offline_baseline_reconstruction as obr
import offline_candidate_retrieval as retrieval
import tests.test_baseline_reconstruction as tbr
import tests.test_historical_dataset_pipeline as tp

# The latest frozen candidate training cutoff used by the real scenario.
LATEST_CUTOFF = "2026-12-20T09:28:43Z"
# An early cutoff that leaves a small (non-zero) evaluation sample.
SMALL_CUTOFF = "2025-01-01T00:00:00+00:00"
WORKFLOW_PATH = Path(".github/workflows/offline_baseline_reconstruction.yml")


@pytest.fixture(autouse=True)
def _signing_env(monkeypatch):
    monkeypatch.setenv(pipeline.MANIFEST_KEY_ENV, tp.TEST_MANIFEST_KEY)
    monkeypatch.setenv(pipeline.MANIFEST_KEY_ID_ENV, tp.TEST_MANIFEST_KEY_ID)
    monkeypatch.delenv(pipeline.MANIFEST_TRUSTED_KEYS_ENV, raising=False)


def _artifact_row(artifact):
    return pipeline.normalize_candidate_artifact_row(
        {
            "version": artifact["version"],
            "sport": artifact["sport"],
            "status": artifact["status"],
            "training_cutoff": artifact["training_cutoff"],
            "dataset_fingerprint": artifact["dataset_fingerprint"],
            "feature_version": artifact["feature_version"],
            "created_at": "2026-12-20T09:28:43+00:00",
        }
    )


def _artifacts(cutoff=LATEST_CUTOFF):
    football = copy.deepcopy(tbr._football_artifact())
    basketball = copy.deepcopy(tbr._basketball_artifact())
    football["training_cutoff"] = cutoff
    basketball["training_cutoff"] = cutoff
    return football, basketball


def _exports(football, basketball, *, include_artifacts=True):
    artifact_rows_f = [_artifact_row(football)] if include_artifacts else []
    artifact_rows_b = [_artifact_row(basketball)] if include_artifacts else []
    kwargs = {"database_identity": tp.VERIFIED_DATABASE_IDENTITY}
    return (
        tp._export_football(artifact_rows=artifact_rows_f, **kwargs),
        tp._export_basketball(artifact_rows=artifact_rows_b, **kwargs),
    )


def _bundle_artifact(artifact):
    return {
        "version": artifact["version"],
        "sport": artifact["sport"],
        "status": artifact["status"],
        "created_at": "2026-12-20T09:28:43+00:00",
        "training_cutoff": artifact["training_cutoff"],
        "dataset_fingerprint": artifact["dataset_fingerprint"],
        "params": copy.deepcopy(artifact["params"]),
        "params_sha256": pipeline._sha256(artifact["params"]),
        "parent_version": None,
        "feature_version": artifact["feature_version"],
    }


def _bundle(football, basketball):
    return retrieval.sign_candidate_bundle(
        {
            "schema_version": retrieval.BUNDLE_SCHEMA_VERSION,
            "retrieved_at": "2026-12-20T10:00:00+00:00",
            "source_database": copy.deepcopy(tp.VERIFIED_DATABASE_IDENTITY),
            "artifacts": [_bundle_artifact(football), _bundle_artifact(basketball)],
        }
    )


def _run(**kwargs):
    defaults = dict(
        evaluation_cutoff="2026-12-31T00:00:00+00:00",
        window_start="2025-01-01T00:00:00+00:00",
        resamples=50,
        repository_commit="test-commit-sha",
    )
    defaults.update(kwargs)
    return obr.run_offline_reconstruction(**defaults)


# ---------------------------------------------------------------------------
# Real scenario: no post-cutoff evidence
# ---------------------------------------------------------------------------


def test_insufficient_post_cutoff_evidence_status():
    football, basketball = _artifacts()
    football_export, basketball_export = _exports(football, basketball)
    bundle = _bundle(football, basketball)

    report = _run(
        football_dataset=football_export,
        basketball_dataset=basketball_export,
        candidate_bundle=bundle,
    )

    assert report["final_decision"] == obr.INSUFFICIENT_STATUS
    assert report["evaluation_executed"] is False
    assert report["sufficient_evidence"] is False
    assert report["comparison_completed"] is False
    for sport in ("football", "basketball"):
        sport_report = report["sports"][sport]
        assert sport_report["final_decision"] == obr.INSUFFICIENT_STATUS
        assert sport_report["eligible_events"] == 0
        assert sport_report["scored_events"] == 0
        reasons = sport_report["provenance"]["exclusion_reasons"]
        assert reasons.get("BEFORE_CANDIDATE_TRAINING_CUTOFF", 0) > 0
        # The signed export supplied the trusted candidate identity.
        identity = sport_report["provenance"]["candidate_identity_verification"]
        assert identity["status"] == obr.IDENTITY_VERIFIED


def test_non_zero_but_insufficient_sample_is_not_evaluated():
    football, basketball = _artifacts(SMALL_CUTOFF)
    football_export, basketball_export = _exports(football, basketball)
    bundle = _bundle(football, basketball)

    report = _run(
        football_dataset=football_export,
        basketball_dataset=basketball_export,
        candidate_bundle=bundle,
        evaluation_cutoff="2025-01-09T00:00:00+00:00",
        window_start="2025-01-06T00:00:00+00:00",
    )

    football_report = report["sports"]["football"]
    assert football_report["scored_events"] > 0
    assert football_report["scored_events"] < mt.PRODUCTION_MIN_EVAL_SAMPLES
    assert football_report["final_decision"] == obr.INSUFFICIENT_SAMPLE_STATUS
    assert football_report["sufficient_evidence"] is False
    assert report["final_decision"] != obr.EVALUATED_STATUS
    assert report["final_decision"] == obr.INSUFFICIENT_SAMPLE_STATUS
    # The unchanged production threshold is still reported.
    assert report["production_min_eval_samples"] == mt.PRODUCTION_MIN_EVAL_SAMPLES


def test_evaluated_requires_the_unchanged_sample_threshold(monkeypatch):
    # A test-only override proves the decision branch; no production threshold
    # constant is edited.
    monkeypatch.setattr(mt, "PRODUCTION_MIN_EVAL_SAMPLES", 1)
    football, basketball = _artifacts(SMALL_CUTOFF)
    football_export, basketball_export = _exports(football, basketball)
    bundle = _bundle(football, basketball)

    report = _run(
        football_dataset=football_export,
        basketball_dataset=basketball_export,
        candidate_bundle=bundle,
        evaluation_cutoff="2025-01-09T00:00:00+00:00",
        window_start="2025-01-06T00:00:00+00:00",
    )

    football_report = report["sports"]["football"]
    assert football_report["scored_events"] > 0
    assert football_report["final_decision"] == obr.EVALUATED_STATUS
    assert football_report["evaluation_executed"] is True
    assert football_report["comparison_completed"] is True


# ---------------------------------------------------------------------------
# Candidate artifact identity against real authenticated dataset type
# ---------------------------------------------------------------------------


def test_real_verified_dataset_rows_artifact_verification():
    football, basketball = _artifacts()
    football_export, _ = _exports(football, basketball)
    envelope = pipeline.comparator_rows("football", football_export)
    assert isinstance(envelope, pipeline.VerifiedDatasetRows)

    identity = obr._verify_artifact_against_export(football, envelope, "football")
    assert identity["status"] == obr.IDENTITY_VERIFIED
    assert identity["verified"] is True
    assert identity["candidate_version"] == football["version"]

    tampered = copy.deepcopy(football)
    tampered["version"] = "tampered-version"
    with pytest.raises(ValueError, match="not present in the trusted export"):
        obr._verify_artifact_against_export(tampered, envelope, "football")


def test_envelope_without_export_metadata_fails_closed():
    football, _ = _artifacts()
    envelope = pipeline.VerifiedDatasetRows([], source_dataset=None)
    with pytest.raises(ValueError, match="no source export metadata"):
        obr._verify_artifact_against_export(football, envelope, "football")


def test_missing_candidate_metadata_in_export_fails_closed():
    football, basketball = _artifacts()
    football_export, _ = _exports(football, basketball, include_artifacts=False)
    with pytest.raises(ValueError, match="no candidate artifact metadata"):
        obr._verify_artifact_against_export(football, football_export, "football")


def test_missing_fingerprint_fails_closed():
    football, basketball = _artifacts()
    football_export, _ = _exports(football, basketball)
    tampered = copy.deepcopy(football)
    tampered["dataset_fingerprint"] = "other-fingerprint"
    with pytest.raises(ValueError, match="dataset_fingerprint"):
        obr._verify_artifact_against_export(tampered, football_export, "football")


def test_wrong_feature_version_fails_closed():
    football, basketball = _artifacts()
    football_export, _ = _exports(football, basketball)
    tampered = copy.deepcopy(football)
    tampered["feature_version"] = "legacy-feature-version"
    with pytest.raises(ValueError, match="feature_version"):
        obr._verify_artifact_against_export(tampered, football_export, "football")


def test_training_cutoff_mismatch_fails_closed():
    football, basketball = _artifacts()
    football_export, _ = _exports(football, basketball)
    tampered = copy.deepcopy(football)
    tampered["training_cutoff"] = "2025-01-01T00:00:00+00:00"
    with pytest.raises(ValueError, match="training_cutoff"):
        obr._verify_artifact_against_export(tampered, football_export, "football")


def test_wrong_sport_fails_closed():
    football, basketball = _artifacts()
    football_export, _ = _exports(football, basketball)
    # A football export must never list the basketball artifact for football.
    source = copy.deepcopy(football_export)
    entry = _artifact_row(basketball)
    source["candidate_artifacts"] = [entry]
    with pytest.raises(ValueError, match="sport"):
        obr._verify_artifact_against_export(basketball, source, "football")
    # The same comparison also refuses a mismatched export sport.
    other_sport_export = copy.deepcopy(football_export)
    other_sport_export["sport"] = "basketball"
    with pytest.raises(ValueError, match="trusted export sport"):
        obr._verify_artifact_against_export(football, other_sport_export, "football")


def test_unverified_raw_rows_without_allowance_fail_closed():
    football, _ = _artifacts()
    with pytest.raises(ValueError, match="trusted export metadata is unavailable"):
        obr._verify_artifact_against_export(football, tbr._football_rows(), "football")


# ---------------------------------------------------------------------------
# Bundle and workflow failure paths
# ---------------------------------------------------------------------------


def test_tampered_bundle_fails_closed():
    football, basketball = _artifacts()
    bundle = _bundle(football, basketball)
    retrieval.verify_candidate_bundle(bundle)
    bundle["artifacts"][0]["params"]["league_home_goals"] = 9.9
    with pytest.raises(retrieval.CandidateRetrievalError):
        retrieval.verify_candidate_bundle(bundle)


def test_bundle_from_another_database_fails_closed():
    football, basketball = _artifacts()
    football_export, basketball_export = _exports(football, basketball)
    other_identity = copy.deepcopy(tp.VERIFIED_DATABASE_IDENTITY)
    other_identity["project_id"] = "other-project"
    bundle = retrieval.sign_candidate_bundle(
        {
            "schema_version": retrieval.BUNDLE_SCHEMA_VERSION,
            "retrieved_at": "2026-12-20T10:00:00+00:00",
            "source_database": other_identity,
            "artifacts": [_bundle_artifact(football), _bundle_artifact(basketball)],
        }
    )
    with pytest.raises(ValueError, match="verified production database"):
        _run(
            football_dataset=football_export,
            basketball_dataset=basketball_export,
            candidate_bundle=bundle,
        )


def test_candidate_version_not_in_export_fails_closed():
    football, basketball = _artifacts()
    football_export, basketball_export = _exports(football, basketball)
    other_football = copy.deepcopy(football)
    other_football["version"] = "unlisted-candidate"
    bundle = _bundle(other_football, basketball)
    with pytest.raises(ValueError, match="not present in the trusted export"):
        _run(
            football_dataset=football_export,
            basketball_dataset=basketball_export,
            candidate_bundle=bundle,
        )


def test_tampered_manifest_fails_closed():
    football, basketball = _artifacts()
    football_export, basketball_export = _exports(football, basketball)
    football_export["records"][0]["home_score"] = 999
    bundle = _bundle(football, basketball)
    with pytest.raises(Exception):
        _run(
            football_dataset=football_export,
            basketball_dataset=basketball_export,
            candidate_bundle=bundle,
        )


def test_missing_artifact_and_bundle_fails_closed():
    football, basketball = _artifacts()
    football_export, basketball_export = _exports(football, basketball)
    with pytest.raises(ValueError, match="candidate artifact is required"):
        _run(
            football_dataset=football_export,
            basketball_dataset=basketball_export,
        )


def test_football_basketball_isolation():
    football, basketball = _artifacts()
    football_export, basketball_export = _exports(football, basketball)
    bundle = _bundle(football, basketball)
    with pytest.raises(retrieval.CandidateRetrievalError):
        _run(
            football_dataset=football_export,
            basketball_dataset=basketball_export,
            candidate_bundle=bundle,
            candidate_version="not-a-real-version",
        )


# ---------------------------------------------------------------------------
# No activation or production writes
# ---------------------------------------------------------------------------


def test_no_activation_or_production_writes(monkeypatch):
    def _forbidden(*_args, **_kwargs):
        raise AssertionError("offline reconstruction must not change production state")

    monkeypatch.setattr(mt, "save_artifact", _forbidden)
    monkeypatch.setattr(mt, "_set_status", _forbidden)
    football, basketball = _artifacts(SMALL_CUTOFF)
    football_export, basketball_export = _exports(football, basketball)
    bundle = _bundle(football, basketball)

    report = _run(
        football_dataset=football_export,
        basketball_dataset=basketball_export,
        candidate_bundle=bundle,
        evaluation_cutoff="2025-01-09T00:00:00+00:00",
        window_start="2025-01-06T00:00:00+00:00",
    )
    assert report["final_decision"] != obr.EVALUATED_STATUS
    assert report["sports"]["football"]["provenance"]["candidate_artifact_unchanged"] is True


# ---------------------------------------------------------------------------
# Workflow-level static assertions
# ---------------------------------------------------------------------------


def test_workflow_contract_is_least_privilege_and_environment_scoped():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")

    assert "permissions:\n  contents: read" in text
    assert "contents: write" not in text
    assert "pull-requests: write" not in text

    # Each environment is used by exactly the job that owns its secrets.
    assert text.count("\n    environment: read-only-export\n") == 1
    assert text.count("\n    environment: dataset-verification\n") == 1
    assert "NEON_DATABASE_URL" not in text
    assert "FOOTBALL_AUDIT_RO_DSN" in text

    # Fail-closed production ref guard, not driven by a workflow input.
    assert "APPROVED_REF: refs/heads/main" in text
    assert "APPROVED_REPOSITORY: johndeere77900-cyber/Football-agent-" in text
    assert "REQUESTED_REF: ${{ github.ref }}" in text
    assert "REQUESTED_REPOSITORY: ${{ github.repository }}" in text

    # Short retention for the signed input transfer, longer for reports.
    assert "retention-days: 1" in text
    assert "retention-days: 30" in text

    # No activation, promotion, retraining or write paths.
    for forbidden in (
        "model_activation",
        "activate",
        "--promote",
        "save_artifact",
        "INSERT INTO",
        "UPDATE ",
    ):
        assert forbidden not in text
    assert "concurrency:" in text
