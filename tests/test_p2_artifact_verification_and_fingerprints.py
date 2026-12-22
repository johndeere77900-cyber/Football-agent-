"""P1/P2 regression tests: fail-closed artifacts and target-aware fingerprints.

Two defects are pinned here:

1. A football artifact with no explicit ``training_target`` was silently treated
   as regulation-trained. Legacy and unverified rows must now be refused by
   prediction, live loading and promotion.
2. One dataset fingerprint hashed full-match scores only, so a regulation-only
   score change could not move the model identity. Each fitting target now has
   its own fingerprint and artifact version.
"""

from __future__ import annotations

import pytest

import active_model
import fixture_identity
import historical_target_policy
import model_training as mt

SPEED = {"min_train_samples": 20, "min_eval_samples": 10, "iterations": 25}


def _corpus(count: int = 60):
    teams = ["A", "B", "C", "D"]
    rows = []
    for index in range(count):
        home = teams[index % 4]
        away = teams[(index + 1) % 4]
        rows.append(
            {
                "fixture_id": index,
                "source": "synthetic",
                "league_id": 39,
                "season": 2025,
                "kickoff_at": f"2025-{1 + index // 28:02d}-{1 + index % 28:02d}T15:00:00+00:00",
                "status_short": "FT",
                "home_team": home,
                "away_team": away,
                "canonical_home_id": home,
                "canonical_away_id": away,
                "home_goals": index % 3,
                "away_goals": (index + 1) % 2,
            }
        )
    return rows


def _fitted(target: str = "regulation"):
    dataset = mt.build_dataset("football", _corpus(), "2026-01-01")
    return mt.fit_football_model(dataset["rows"], SPEED, target=target)


def _fp_row(fixture_key, home, away, kickoff, full, regulation=None, status="FT"):
    """A dataset-shaped row whose regulation and full scores differ."""
    full_h, full_a = full
    reg_h, reg_a = regulation if regulation is not None else full
    return {
        "fixture_key": fixture_key,
        "kickoff": kickoff,
        "home": home,
        "away": away,
        "canonical_home_id": home,
        "canonical_away_id": away,
        "home_score": full_h,
        "away_score": full_a,
        "status_short": status,
        "targets": {
            "full_home_score": full_h,
            "full_away_score": full_a,
            "regulation_home_score": reg_h,
            "regulation_away_score": reg_a,
        },
    }


# ------------------------------------------------------- artifact verification


def test_legacy_football_model_without_target_is_refused_by_both_paths():
    params = _fitted()
    legacy = {key: value for key, value in params.items() if key != "training_target"}

    assert mt.football_target_provenance(legacy) is None
    assert mt.predict_football(legacy, "A", "B") is None
    assert mt.predict_football_full(legacy, "A", "B") is None
    # Prediction through the sport dispatcher is refused too.
    assert mt.predict(legacy, "football", "A", "B") is None
    assert mt.artifact_verification(
        {"sport": "football", "params": legacy}
    ) == {
        "verified": False,
        "training_target": None,
        "reasons": ["UNVERIFIED_TARGET_PROVENANCE"],
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"target_policy_version": None},
        {"target_policy_version": "historical-targets-v0"},
        {"model_eligibility_policy_version": None},
        {"model_eligibility_policy_version": "model-eligibility-v0"},
        {"training_target": "regulation_and_full"},
        {"kind": "football_unknown_model"},
    ],
)
def test_missing_or_unsupported_provenance_is_refused(overrides):
    params = {**_fitted(), **overrides}
    assert mt.football_target_provenance(params) is None
    assert mt.predict_football(params, "A", "B") is None
    assert mt.predict_football_full(params, "A", "B") is None


def test_verified_regulation_model_is_accepted():
    params = _fitted()
    assert mt.football_target_provenance(params) == "regulation"

    prediction = mt.predict_football(params, "A", "B")
    assert prediction is not None
    assert abs(sum(prediction[k] for k in ("home_win", "draw", "away_win")) - 1.0) < 1e-9
    # A regulation model cannot serve the goal markets.
    assert mt.predict_football_full(params, "A", "B") is None

    artifact = {"sport": "football", "params": params}
    verification = mt.artifact_verification(artifact)
    assert verification["verified"] is True
    assert verification["training_target"] == "regulation"


def test_full_target_model_is_only_accepted_by_the_full_path():
    params = _fitted("full")
    assert mt.football_target_provenance(params) == "full"

    assert mt.predict_football(params, "A", "B") is None
    goals = mt.predict_football_full(params, "A", "B")
    assert goals is not None
    assert set(goals) == {"expected_home_goals", "expected_away_goals"}


def test_live_loader_and_promotion_refuse_legacy_artifact():
    params = _fitted()
    legacy = {key: value for key, value in params.items() if key != "training_target"}
    artifact = {
        "version": "football-legacy-2025-01-01",
        "sport": "football",
        "status": "candidate",
        "training_cutoff": "2025-01-01",
        "dataset_fingerprint": "0" * 64,
        "params": legacy,
        "metrics": {"samples": 0},
    }

    assert active_model.football_features(artifact, ["A"], ["B"]) is None
    assert (
        active_model.football_features(
            {**artifact, "params": params}, ["A"], ["B"]
        )
        is not None
    )

    mt.save_artifact(artifact)
    with pytest.raises(mt.TrainingError, match="not a verified regulation-trained"):
        mt.promote("football-legacy-2025-01-01")


def test_basketball_artifact_contract_is_unchanged():
    params = {
        "kind": "basketball_offence_defence",
        "training_target": "final",
        "league_average_points": 110.0,
        "home_edge": 2.0,
        "offence": {"x": 1.0, "y": 1.0},
        "defence": {"x": 1.0, "y": 1.0},
        "margin_std_dev": 12.0,
    }
    assert mt.predict_basketball(params, "x", "y") is not None
    # No new gate is applied to basketball: its final-score semantics stay.
    legacy_basketball = {k: v for k, v in params.items() if k != "training_target"}
    assert mt.predict_basketball(legacy_basketball, "x", "y") is not None


# ----------------------------------------------------------------- fingerprints


def test_regulation_score_change_moves_only_the_regulation_fingerprint():
    base = [
        _fp_row(
            "f1",
            "a",
            "b",
            "2025-01-01T15:00:00+00:00",
            full=(3, 2),
            regulation=(1, 1),
            status="AET",
        )
    ]
    changed = [
        _fp_row(
            "f1",
            "a",
            "b",
            "2025-01-01T15:00:00+00:00",
            full=(3, 2),
            regulation=(2, 1),
            status="AET",
        )
    ]
    assert mt.target_fingerprint(
        base, "football", "regulation"
    ) != mt.target_fingerprint(changed, "football", "regulation")
    # The full-match target did not change, so its fingerprint must not move.
    assert mt.target_fingerprint(base, "football", "full") == mt.target_fingerprint(
        changed, "football", "full"
    )


def test_full_match_score_change_moves_the_full_fingerprint():
    base = [
        _fp_row(
            "f1",
            "a",
            "b",
            "2025-01-01T15:00:00+00:00",
            full=(3, 2),
            regulation=(1, 1),
            status="AET",
        )
    ]
    changed = [
        _fp_row(
            "f1",
            "a",
            "b",
            "2025-01-01T15:00:00+00:00",
            full=(4, 2),
            regulation=(1, 1),
            status="AET",
        )
    ]
    assert mt.target_fingerprint(base, "football", "full") != mt.target_fingerprint(
        changed, "football", "full"
    )
    assert mt.target_fingerprint(base, "football", "regulation") == (
        mt.target_fingerprint(changed, "football", "regulation")
    )


def test_policy_version_change_moves_the_fingerprint(monkeypatch):
    rows = _corpus(12)
    baseline = mt.target_fingerprint(rows, "football", "regulation")
    original_targets = historical_target_policy.TARGET_POLICY_VERSION
    original_eligibility = fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION

    monkeypatch.setattr(
        historical_target_policy, "TARGET_POLICY_VERSION", "historical-targets-v2"
    )
    assert mt.target_fingerprint(rows, "football", "regulation") != baseline

    monkeypatch.setattr(
        historical_target_policy, "TARGET_POLICY_VERSION", original_targets
    )
    assert mt.target_fingerprint(rows, "football", "regulation") == baseline
    monkeypatch.setattr(
        fixture_identity, "MODEL_ELIGIBILITY_POLICY_VERSION", "model-eligibility-v99"
    )
    assert mt.target_fingerprint(rows, "football", "regulation") != baseline

    monkeypatch.setattr(
        fixture_identity, "MODEL_ELIGIBILITY_POLICY_VERSION", original_eligibility
    )
    assert mt.target_fingerprint(rows, "football", "regulation") == baseline


def test_identical_data_and_policies_produce_identical_fingerprints():
    rows = _corpus()
    first = mt.build_dataset("football", rows, "2026-01-01")
    second = mt.build_dataset("football", [dict(row) for row in rows], "2026-01-01")

    assert first["fingerprints"] == second["fingerprints"]
    assert set(first["fingerprints"]) == {"regulation", "full"}
    assert first["fingerprint"] == first["fingerprints"]["regulation"]
    for target in ("regulation", "full"):
        assert mt.fingerprint_for(first, target) == mt.target_fingerprint(
            first["rows"], "football", target
        )


def test_unresolved_identity_cannot_move_a_fingerprint_or_a_fitted_parameter():
    eligible = _corpus()
    baseline = mt.build_dataset("football", eligible, "2026-01-01")
    baseline_params = mt.fit_football_model(baseline["rows"], SPEED, target="full")

    unresolved = {
        "fixture_id": 999,
        "source": "synthetic",
        "league_id": 39,
        "season": 2025,
        "kickoff_at": "2025-01-10T15:00:00+00:00",
        "status_short": "FT",
        "home_team": "A",
        "away_team": "B",
        "canonical_home_id": None,
        "canonical_away_id": None,
        "home_goals": 12,
        "away_goals": 0,
    }
    polluted = mt.build_dataset("football", eligible + [unresolved], "2026-01-01")
    polluted_params = mt.fit_football_model(polluted["rows"], SPEED, target="full")

    assert polluted["row_count"] == baseline["row_count"] + 1
    assert polluted["fingerprints"] == baseline["fingerprints"]
    assert mt.fingerprint_for(polluted, "full") == mt.fingerprint_for(baseline, "full")
    assert polluted_params["training_rows"] == baseline_params["training_rows"]
    assert polluted_params["attack"] == baseline_params["attack"]
    assert polluted_params["defence"] == baseline_params["defence"]
    assert polluted_params["league_home_goals"] == baseline_params["league_home_goals"]


def test_regulation_and_full_artifact_versions_cannot_collide():
    dataset = mt.build_dataset("football", _corpus(), "2026-01-01")
    regulation = mt.fingerprint_for(dataset, "regulation")
    full = mt.fingerprint_for(dataset, "full")
    assert regulation != full

    regulation_version = mt.artifact_version(
        "football", "regulation", dataset["cutoff"], regulation
    )
    full_version = mt.artifact_version("football", "full", dataset["cutoff"], full)
    assert regulation_version != full_version
    assert "-regulation-" in regulation_version
    assert "-full-" in full_version

    trained = mt.train_candidate("football", dataset, settings=SPEED, persist=False)
    assert trained["version"] == regulation_version
    assert trained["training_target"] == "regulation"


# ----------------------------------------------------------------- basketball
# eligibility-policy consistency (reconstruction vs production)

def _valid_basketball_artifact():
    return {
        "sport": "basketball",
        "params": {
            "kind": "basketball_offence_defence",
            "training_target": "final",
            "model_eligibility_policy_version": (
                fixture_identity.MODEL_ELIGIBILITY_POLICY_VERSION
            ),
            "offence": {"x": 1.0, "y": 1.0},
            "defence": {"x": 1.0, "y": 1.0},
            "league_average_points": 110.0,
            "home_edge": 2.0,
            "margin_std_dev": 12.0,
            "team_matches": {"x": 10, "y": 10},
        },
    }


def test_basketball_policy_consistency_valid_artifact_passes_verification():
    artifact = _valid_basketball_artifact()
    result = mt.artifact_verification(artifact)
    assert result["verified"] is True
    assert result["reasons"] == []


def test_basketball_policy_consistency_valid_artifact_produces_features():
    artifact = _valid_basketball_artifact()
    features = active_model.basketball_points(
        artifact, ["x"], ["y"]
    )
    assert features is not None


def test_basketball_policy_consistency_missing_version_rejected():
    artifact = _valid_basketball_artifact()
    del artifact["params"]["model_eligibility_policy_version"]
    result = mt.artifact_verification(artifact)
    assert result["verified"] is False
    assert result["reasons"] == [
        "UNVERIFIED_MODEL_ELIGIBILITY_POLICY_VERSION"
    ]


def test_basketball_policy_consistency_stale_version_rejected():
    artifact = _valid_basketball_artifact()
    artifact["params"]["model_eligibility_policy_version"] = "model-eligibility-v0"
    result = mt.artifact_verification(artifact)
    assert result["verified"] is False


def test_basketball_policy_consistency_unknown_version_rejected():
    artifact = _valid_basketball_artifact()
    artifact["params"]["model_eligibility_policy_version"] = "model-eligibility-unknown"
    result = mt.artifact_verification(artifact)
    assert result["verified"] is False


def test_basketball_policy_consistency_invalid_artifact_no_features():
    artifact = _valid_basketball_artifact()
    artifact["params"]["model_eligibility_policy_version"] = "model-eligibility-v0"
    assert active_model.basketball_points(artifact, ["x"], ["y"]) is None


def test_basketball_policy_consistency_missing_version_no_features():
    artifact = _valid_basketball_artifact()
    del artifact["params"]["model_eligibility_policy_version"]
    assert active_model.basketball_points(artifact, ["x"], ["y"]) is None


def test_basketball_policy_consistency_rejected_artifact_unchanged():
    artifact = _valid_basketball_artifact()
    artifact["params"]["model_eligibility_policy_version"] = "model-eligibility-v0"
    # verification does not mutate
    mt.artifact_verification(artifact)
    assert artifact["params"]["model_eligibility_policy_version"] == "model-eligibility-v0"
