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
import time_utils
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


def _selection(football, basketball):
    return {
        "football": {
            "mode": "latest",
            "version": football["version"],
            "available_candidates": 1,
        },
        "basketball": {
            "mode": "latest",
            "version": basketball["version"],
            "available_candidates": 1,
        },
    }


def _bundle(football, basketball, *, selection=None):
    return retrieval.sign_candidate_bundle(
        {
            "schema_version": retrieval.BUNDLE_SCHEMA_VERSION,
            "retrieved_at": "2026-12-20T10:00:00+00:00",
            "source_database": copy.deepcopy(tp.VERIFIED_DATABASE_IDENTITY),
            "selection": selection or _selection(football, basketball),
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
            "selection": _selection(football, basketball),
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
    with pytest.raises(retrieval.CandidateRetrievalError, match="was not found"):
        _run(
            football_dataset=football_export,
            basketball_dataset=basketball_export,
            candidate_bundle=bundle,
            football_candidate_version="not-a-real-version",
        )


def test_shared_candidate_version_input_is_rejected():
    football, basketball = _artifacts()
    football_export, basketball_export = _exports(football, basketball)
    bundle = _bundle(football, basketball)
    with pytest.raises(ValueError, match="football_candidate_version"):
        _run(
            football_dataset=football_export,
            basketball_dataset=basketball_export,
            candidate_bundle=bundle,
            candidate_version=football["version"],
        )


def test_wrong_sport_artifact_is_rejected():
    football, basketball = _artifacts()
    football_export, basketball_export = _exports(football, basketball)
    with pytest.raises(ValueError, match="never applied to another sport"):
        _run(
            football_dataset=football_export,
            basketball_dataset=basketball_export,
            football_artifact=copy.deepcopy(basketball),
            basketball_artifact=copy.deepcopy(basketball),
        )


def test_selected_artifact_ids_are_recorded_per_sport():
    football, basketball = _artifacts()
    football_export, basketball_export = _exports(football, basketball)
    bundle = _bundle(football, basketball)

    report = _run(
        football_dataset=football_export,
        basketball_dataset=basketball_export,
        candidate_bundle=bundle,
        football_candidate_version=football["version"],
        basketball_candidate_version=basketball["version"],
    )

    assert report["candidates"]["football"]["artifact_id"] == football["version"]
    assert report["candidates"]["basketball"]["artifact_id"] == basketball["version"]
    assert (
        report["candidates"]["football"]["requested_version"] == football["version"]
    )
    assert report["candidates"]["football"]["sport"] == "football"
    assert report["candidates"]["basketball"]["sport"] == "basketball"
    assert report["sports"]["football"]["candidate_artifact_id"] == football["version"]
    assert (
        report["sports"]["basketball"]["candidate_artifact_id"]
        == basketball["version"]
    )
    # Automatic selection is independent per sport.
    automatic = _run(
        football_dataset=football_export,
        basketball_dataset=basketball_export,
        candidate_bundle=bundle,
    )
    assert automatic["candidates"]["football"]["artifact_id"] == football["version"]
    assert automatic["candidates"]["basketball"]["artifact_id"] == basketball["version"]
    assert automatic["candidates"]["football"]["requested_version"] is None
    assert automatic["candidates"]["basketball"]["requested_version"] is None


def test_production_sample_threshold_is_unchanged():
    assert mt.PRODUCTION_MIN_EVAL_SAMPLES == 300


# ---------------------------------------------------------------------------
# Complete historical coverage is the default
# ---------------------------------------------------------------------------


def _capture_export(monkeypatch, rows, **kwargs):
    """Run the read-only export steps with a fake fetch that records SQL."""
    statements = []

    identity_rows = tp._football_identity_rows(rows)

    def fetch(sql, params=()):
        statements.append((sql, params))
        if "model_artifacts" in sql:
            return []
        if "team_identities" in sql:
            return [
                tuple(row.get(field) for field in pipeline._IDENTITY_FIELDS)
                for row in identity_rows
            ]
        if "ORDER BY league_id, season" in sql:
            return [
                tuple(row.get(field) for field in pipeline._FOOTBALL_FIELDS)
                for row in rows
            ]
        return []

    monkeypatch.setattr(
        pipeline, "_establish_read_only_transaction", lambda *a, **k: None
    )
    monkeypatch.setattr(
        pipeline, "_assert_read_only_privileges", lambda *a, **k: None
    )
    monkeypatch.setattr(
        pipeline,
        "_verify_connection_identity",
        lambda *a, **k: copy.deepcopy(tp.VERIFIED_DATABASE_IDENTITY),
    )
    export = pipeline._export_with_fetch(
        "football", object(), fetch, expected_role="football_audit_ro", **kwargs
    )
    return export, statements


def _data_statements(statements):
    return [
        (sql, params)
        for sql, params in statements
        if "ORDER BY league_id, season" in sql
    ]


def test_complete_historical_export_is_the_default(monkeypatch):
    rows = list(tp._football_full_rows())
    export, statements = _capture_export(monkeypatch, rows)

    data = _data_statements(statements)
    assert len(data) == 1
    sql, params = data[0]
    # No season and no competition filter unless one is requested.
    assert "season IN" not in sql
    assert "league_id IN" not in sql
    assert params == ()
    assert export["selection"]["seasons"] is None
    assert export["selection"]["competition_ids"] is None
    assert export["counts"]["total_input_records"] == len(rows)


def test_explicit_filters_still_apply(monkeypatch):
    rows = list(tp._football_full_rows())
    export, statements = _capture_export(
        monkeypatch,
        rows,
        seasons=[2025],
        competition_ids=[tp.FOOTBALL_LEAGUE],
    )

    sql, params = _data_statements(statements)[0]
    assert "season IN" in sql
    assert "league_id IN" in sql
    assert 2025 in params
    assert tp.FOOTBALL_LEAGUE in params
    assert export["selection"]["seasons"] == [2025]
    assert export["selection"]["competition_ids"] == [tp.FOOTBALL_LEAGUE]


def test_post_cutoff_events_are_not_excluded_by_a_season_default(monkeypatch):
    alpha, bravo, charlie, delta = tp.FOOTBALL_TEAMS
    rows = list(tp._football_full_rows())
    rows.append(
        tp._football_raw_row(
            9001,
            "2026-12-21T15:00:00+00:00",
            charlie,
            delta,
            1,
            0,
            season=2026,
        )
    )
    export, statements = _capture_export(monkeypatch, rows)

    assert "season IN" not in _data_statements(statements)[0][0]
    cutoff = time_utils.parse_utc_datetime(LATEST_CUTOFF)
    after_cutoff = [
        record
        for record in export["records"]
        if time_utils.parse_utc_datetime(record["kickoff_at"]) >= cutoff
    ]
    assert after_cutoff


def test_workflow_defaults_to_complete_history_and_independent_candidates():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")

    # No restrictive season default remains.
    assert "'2024 2025'" not in text
    assert text.count("--seasons") == 2
    assert text.count('if [ -n "$SEASONS" ]') == 2
    assert text.count("--competition-ids") == 2
    assert text.count('if [ -n "$COMPETITIONS" ]') == 2

    # Independent candidate selection per sport; no shared version input.
    assert "football_candidate_version:" in text
    assert "basketball_candidate_version:" in text
    assert "      candidate_version:" not in text
    assert text.count("--football-version") == 1
    assert text.count("--basketball-version") == 1
    assert "--football-candidate-version" in text
    assert "--basketball-candidate-version" in text
    assert "inputs.candidate_version" not in text

    # One private short-retention input artifact; reports are kept longer.
    assert text.count("retention-days: 1") == 1
    assert text.count("retention-days: 30") == 1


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
