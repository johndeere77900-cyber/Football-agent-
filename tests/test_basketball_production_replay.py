"""Regression tests for the genuine production basketball replay.

Every test is offline and deterministic. Replay is given its games and artefact
registry directly, except the persistence tests, which use the isolated SQLite
database from the shared fixture.
"""

from __future__ import annotations

import pytest

import basketball_model
import basketball_production_replay as replay_mod
import historical_basketball_features
import historical_simulation_ledger
import market_intelligence

LEAGUE = 12
SEASON = 2024
TARGET_KICKOFF = "2025-01-13T00:00:00+00:00"


def _game(
    game_id: int,
    kickoff: str,
    home: int,
    away: int,
    home_points: int,
    away_points: int,
    *,
    status: str = "FT",
    season: int = SEASON,
):
    _names = {1: "Lakers", 2: "Celtics", 3: "Bucks", 4: "Heat"}
    return {
        "id": game_id,
        "date": kickoff,
        "league": {"id": LEAGUE, "season": season, "name": "NBA"},
        "teams": {
            "home": {"id": home, "name": _names.get(home, f"Team {home}")},
            "away": {"id": away, "name": _names.get(away, f"Team {away}")},
        },
        "scores": {"home": {"total": home_points}, "away": {"total": away_points}},
        "status": {"short": status},
    }


def _history():
    return [
        _game(1001, "2025-01-01T00:00:00+00:00", 1, 3, 101, 90),
        _game(1002, "2025-01-02T00:00:00+00:00", 2, 3, 99, 95),
        _game(1003, "2025-01-03T00:00:00+00:00", 3, 1, 88, 102),
        _game(1004, "2025-01-04T00:00:00+00:00", 3, 2, 91, 97),
        _game(1005, "2025-01-05T00:00:00+00:00", 1, 4, 110, 100),
        _game(1006, "2025-01-06T00:00:00+00:00", 2, 4, 105, 98),
        _game(1007, "2025-01-07T00:00:00+00:00", 4, 1, 95, 99),
        _game(1008, "2025-01-08T00:00:00+00:00", 4, 2, 100, 101),
        _game(1009, "2025-01-09T00:00:00+00:00", 1, 2, 108, 104),
        _game(1010, "2025-01-10T00:00:00+00:00", 2, 1, 99, 111),
        _game(1011, "2025-01-11T00:00:00+00:00", 1, 3, 115, 100),
        _game(1012, "2025-01-12T00:00:00+00:00", 2, 4, 102, 96),
    ]


def _target(**overrides):
    game = _game(2001, TARGET_KICKOFF, 1, 2, 112, 105, status="AOT")
    game.update(overrides)
    return game


def _artifact(
    version: str,
    created_at: str,
    training_cutoff: str,
    *,
    status: str = "active",
    sport: str = "basketball",
    activated_at: str | None = None,
    deactivated_at: str | None = None,
):
    return {
        "version": version,
        "sport": sport,
        "status": status,
        "created_at": created_at,
        "training_cutoff": training_cutoff,
        # Activation history is stored separately in production; the tests keep
        # it beside the row so each case states the interval it means.
        "activated_at": activated_at or created_at,
        "deactivated_at": deactivated_at,
        "dataset_fingerprint": f"fp-{version}",
        "feature_version": "basketball-features-v1",
        "params": {
            "kind": "basketball_offence_defence",
            "model_eligibility_policy_version": "model-eligibility-v2",
            "offence": {"1": 1.01, "2": 0.99},
            "defence": {"1": 0.99, "2": 1.01},
            "league_average_points": 220.0,
            "home_edge": 2.0,
            "margin_std_dev": 12.0,
            "team_matches": {"1": 10, "2": 10},
        },
        "metrics": {},
    }


def _activation(artifact, *, activated_at=None, deactivated_at=None):
    return {
        "version": artifact["version"],
        "sport": artifact["sport"],
        "activated_at": activated_at or artifact.get("activated_at"),
        "deactivated_at": (
            deactivated_at if deactivated_at is not None else artifact.get("deactivated_at")
        ),
    }


def _activations(*artifacts):
    return [_activation(artifact) for artifact in artifacts]


def _target_records(report, market=None):
    key = replay_mod.logical_fixture_key(_target(), str(LEAGUE))
    records = [
        record
        for record in report.get("records") or []
        if record["logical_fixture_key"] == key
        and (market is None or record["market"] == market)
    ]
    return records


# --------------------------------------------------------------- point in time


def test_same_kickoff_and_future_games_never_enter_historical_features():
    base = _history() + [_target()]
    same_kickoff = _game(3001, TARGET_KICKOFF, 1, 3, 200, 50)
    future = _game(3002, "2025-01-13T01:00:00+00:00", 1, 4, 210, 60)
    polluted = _history() + [same_kickoff, future, _target()]

    clean_report = replay_mod.replay(
        LEAGUE, [SEASON], games=base, artifacts=[], include_records=True
    )
    polluted_report = replay_mod.replay(
        LEAGUE, [SEASON], games=polluted, artifacts=[], include_records=True
    )

    clean = {r["market"]: r["probabilities"] for r in _target_records(clean_report)}
    dirty = {r["market"]: r["probabilities"] for r in _target_records(polluted_report)}
    assert clean == dirty

    stats = historical_basketball_features.reconstruct_basketball_team_stats(
        polluted, 1, TARGET_KICKOFF
    )
    assert stats["matches"] == 7  # the same-kickoff and future games are excluded


# ------------------------------------------------------------------- settlement


def test_final_scores_including_overtime_settle_correctly():
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[],
        total_line=240.0,
        include_records=True,
    )
    moneyline = _target_records(report, "moneyline")[0]
    total = _target_records(report, "total_points")[0]

    # 112 + 105 is the final score after overtime.
    assert total["actual_outcome"]["total_points"] == 217
    assert total["actual_outcome"]["over_under"] == "under"
    assert total["actual_outcome"]["won"] == (total["selection"] == "under")
    assert moneyline["actual_outcome"]["outcome"] == "home"
    assert moneyline["actual_outcome"]["home_points"] == 112
    assert moneyline["actual_outcome"]["won"] == (moneyline["selection"] == "home")


def test_ot_final_total_above_line_settles_over():
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[],
        total_line=210.0,
        include_records=True,
    )
    total = _target_records(report, "total_points")[0]
    assert total["actual_outcome"]["over_under"] == "over"
    assert total["actual_outcome"]["won"] == (total["selection"] == "over")


# ------------------------------------------------------------ artefact resolver


def test_future_created_artifact_is_rejected():
    artifact = _artifact(
        "future",
        "2025-02-01T00:00:00+00:00",
        "2025-01-01T00:00:00+00:00",
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF, artifacts=[artifact], activations=_activations(artifact)
    )
    assert result["artifact"] is None
    # A non-empty registry cannot be replaced by the built-in model.
    assert result["resolution_status"] == "activation_unresolved"
    assert result["model_source"] == "unresolved"
    assert result["resolution_reason"] == "NO_ELIGIBLE_ARTIFACT"
    assert result["rejections"]["future_created_at"] == 1


def test_future_training_cutoff_artifact_is_rejected():
    artifact = _artifact(
        "future-cutoff",
        "2025-01-01T00:00:00+00:00",
        "2025-02-01T00:00:00+00:00",
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF, artifacts=[artifact], activations=_activations(artifact)
    )
    assert result["artifact"] is None
    assert result["rejections"]["future_training_cutoff"] == 1


def test_artifact_promoted_before_the_decision_is_eligible():
    artifact = _artifact(
        "v-active",
        "2024-12-01T00:00:00+00:00",
        "2024-11-15T00:00:00+00:00",
        activated_at="2024-12-02T00:00:00+00:00",
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF, artifacts=[artifact], activations=_activations(artifact)
    )
    assert result["artifact"]["version"] == "v-active"
    assert result["model_source"] == "trained_artifact"
    assert result["resolution_status"] == "resolved"
    assert result["activation_interval"]["activated_at"] == "2024-12-02T00:00:00+00:00"


def test_artifact_promoted_after_the_decision_is_rejected():
    artifact = _artifact(
        "v-late",
        "2024-12-01T00:00:00+00:00",
        "2024-11-15T00:00:00+00:00",
        activated_at="2025-01-14T00:00:00+00:00",
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF, artifacts=[artifact], activations=_activations(artifact)
    )
    assert result["artifact"] is None
    assert result["model_source"] == "unresolved"
    assert result["resolution_status"] == "activation_unresolved"
    assert result["resolution_reason"] == "ACTIVATION_HISTORY_UNESTABLISHED"
    assert result["rejections"]["not_active_at_decision"] == 1


def test_retired_artifact_is_eligible_only_inside_its_activation_interval():
    retired = _artifact(
        "v-retired",
        "2024-12-01T00:00:00+00:00",
        "2024-11-15T00:00:00+00:00",
        status="retired",
        activated_at="2024-12-02T00:00:00+00:00",
        deactivated_at="2025-02-01T00:00:00+00:00",
    )
    inside = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF, artifacts=[retired], activations=_activations(retired)
    )
    # A currently retired row is still the model that was in production then.
    assert inside["artifact"]["version"] == "v-retired"

    after = replay_mod.resolve_as_of_artifact(
        "2025-02-02T00:00:00+00:00",
        artifacts=[retired],
        activations=_activations(retired),
    )
    assert after["artifact"] is None
    assert after["rejections"]["not_active_at_decision"] == 1


def test_replaced_artifacts_resolve_to_their_own_activation_interval():
    first = _artifact(
        "v-first",
        "2024-11-01T00:00:00+00:00",
        "2024-10-15T00:00:00+00:00",
        status="retired",
        activated_at="2024-11-02T00:00:00+00:00",
        deactivated_at="2024-12-15T00:00:00+00:00",
    )
    second = _artifact(
        "v-second",
        "2024-12-14T00:00:00+00:00",
        "2024-12-01T00:00:00+00:00",
        activated_at="2024-12-15T00:00:00+00:00",
    )
    before = replay_mod.resolve_as_of_artifact(
        "2024-12-10T00:00:00+00:00",
        artifacts=[first, second],
        activations=_activations(first, second),
    )
    assert before["artifact"]["version"] == "v-first"

    after = replay_mod.resolve_as_of_artifact(
        "2025-01-13T00:00:00+00:00",
        artifacts=[first, second],
        activations=_activations(first, second),
    )
    assert after["artifact"]["version"] == "v-second"
    assert after["activation_interval"]["activated_at"] == "2024-12-15T00:00:00+00:00"


def test_missing_activation_history_fails_closed():
    artifact = _artifact(
        "v-unknown", "2024-12-01T00:00:00+00:00", "2024-11-15T00:00:00+00:00"
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF, artifacts=[artifact], activations=[]
    )
    assert result["artifact"] is None
    assert result["rejections"]["missing_activation_history"] == 1
    # The registry is not empty, so the built-in model is not a valid
    # substitute for the unknown historical production model.
    assert result["model_source"] == "unresolved"
    assert result["resolution_status"] == "activation_unresolved"
    assert result["resolution_reason"] == "ACTIVATION_HISTORY_UNESTABLISHED"


def test_ambiguous_activation_history_fails_closed():
    artifact = _artifact(
        "v-double", "2024-12-01T00:00:00+00:00", "2024-11-15T00:00:00+00:00"
    )
    activations = [
        _activation(artifact, activated_at="2024-12-02T00:00:00+00:00"),
        _activation(artifact, activated_at="2025-01-01T00:00:00+00:00"),
    ]
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF, artifacts=[artifact], activations=activations
    )
    assert result["artifact"] is None
    assert result["rejections"]["ambiguous_activation_history"] == 1
    assert result["resolution_status"] == "activation_unresolved"
    assert result["model_source"] == "unresolved"


def test_two_artifacts_active_at_one_instant_are_not_used_as_evidence():
    first = _artifact(
        "v-a", "2024-12-01T00:00:00+00:00", "2024-11-15T00:00:00+00:00"
    )
    second = _artifact(
        "v-b", "2024-12-02T00:00:00+00:00", "2024-11-15T00:00:00+00:00"
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF,
        artifacts=[first, second],
        activations=_activations(first, second),
    )
    assert result["artifact"] is None
    assert result["resolution_status"] == "inconsistent"
    assert result["model_source"] == "unresolved"
    assert result["rejections"]["multiple_active_artifacts"] == 2


def test_unverified_or_wrong_sport_artifact_is_rejected():
    wrong_sport = _artifact(
        "football", "2024-12-01T00:00:00+00:00", "2024-11-01T00:00:00+00:00", sport="football"
    )
    bad_kind = _artifact("bad-kind", "2024-12-01T00:00:00+00:00", "2024-11-01T00:00:00+00:00")
    bad_kind["params"] = {"kind": "something_else"}
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF,
        artifacts=[wrong_sport, bad_kind],
        activations=_activations(wrong_sport, bad_kind),
    )
    assert result["artifact"] is None
    assert result["rejections"]["sport_mismatch"] == 1
    assert result["rejections"]["unverified_integrity"] == 1


def test_candidate_artifacts_are_never_used_for_production_replay():
    candidate = _artifact(
        "v-candidate",
        "2024-12-10T00:00:00+00:00",
        "2024-12-01T00:00:00+00:00",
        status="candidate",
        activated_at="2024-12-11T00:00:00+00:00",
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF, artifacts=[candidate], activations=_activations(candidate)
    )
    assert result["artifact"] is None
    assert result["rejections"]["not_promoted"] == 1


def test_builtin_fallback_is_explicitly_identified():
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[],
        include_records=True,
    )
    assert report["model_source_counts"]["trained_artifact"] == 0
    assert report["model_source_counts"]["builtin_fallback"] >= 1
    # A successfully read, genuinely empty registry is the documented fallback,
    # not an incomplete replay.
    assert report["evidence_status"] == "COMPLETE"
    assert report["artifact_registry"] == {"status": "ok", "error": None}
    assert report["activation_history"] == {"status": "ok", "error": None}
    record = _target_records(report, "moneyline")[0]
    provenance = record["source_provenance"]
    assert provenance["model_family"] == "production"
    assert provenance["model_source"] == "builtin_fallback"
    assert provenance["implementation"] == replay_mod.IMPLEMENTATION
    assert provenance["artifact_version"] is None
    assert provenance["training_cutoff"] == TARGET_KICKOFF


def test_replay_uses_predict_game_and_the_resolved_artifact(monkeypatch):
    calls = []

    def spy(*args, **kwargs):
        calls.append(kwargs)
        return {
            "raw_probabilities": {
                "moneyline": {"home_win": 0.8, "away_win": 0.2},
                "total_points": {
                    "over": 0.25,
                    "under": 0.75,
                    "line": kwargs.get("total_line"),
                },
            },
            "model_version": "artifact-version-7",
            "feature_version": "basketball-features-v1",
            "model_inputs": {
                "model_source": "trained_artifact",
                "training_cutoff": "2024-11-15T00:00:00+00:00",
            },
        }

    monkeypatch.setattr(basketball_model, "predict_game", spy)
    artifact = _artifact(
        "artifact-version-7",
        "2024-12-01T00:00:00+00:00",
        "2024-11-15T00:00:00+00:00",
    )
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[artifact],
        activations=_activations(artifact),
        include_records=True,
    )
    moneyline = _target_records(report, "moneyline")[0]
    total = _target_records(report, "total_points")[0]

    assert calls and calls[-1]["model_artifact"]["version"] == "artifact-version-7"
    assert calls[-1]["data_cutoff_timestamp"] == TARGET_KICKOFF
    assert moneyline["probabilities"] == {"home": 0.8, "away": 0.2}
    assert total["probabilities"] == {"over": 0.25, "under": 0.75}
    assert moneyline["selection"] == "home"
    assert total["selection"] == "under"
    assert moneyline["training_cutoff"] == "2024-11-15T00:00:00+00:00"
    assert moneyline["source_provenance"]["artifact_version"] == "artifact-version-7"


# -------------------------------------------------------- provenance rejection


def _record_for_market(report, market="moneyline"):
    return dict(_target_records(report, market)[0])


def test_candidate_training_records_remain_rejected_by_market_intelligence():
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[],
        include_records=True,
    )
    record = _record_for_market(report)
    candidate = dict(record)
    candidate["source_provenance"] = dict(
        record["source_provenance"], model_family="candidate_training"
    )
    assert market_intelligence.historical_simulation_records_to_market_rows(
        [candidate], sport="basketball"
    ) == []
    rows = market_intelligence.historical_simulation_records_to_market_rows(
        [record], sport="basketball"
    )
    assert len(rows) == 1
    assert rows[0]["evidence_source"] == "historical_simulation"


@pytest.mark.parametrize("provenance", [None, {}, {"model_family": ""}, {"model_family": "unknown"}])
def test_missing_or_unknown_provenance_remains_rejected(provenance):
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[],
        include_records=True,
    )
    record = _record_for_market(report)
    record["source_provenance"] = provenance
    assert market_intelligence.historical_simulation_records_to_market_rows(
        [record], sport="basketball"
    ) == []


# ------------------------------------------------------------- target integrity


def test_push_produces_no_total_row_and_missing_scores_are_excluded():
    push_line = 217.0
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[],
        total_line=push_line,
        include_records=True,
    )
    assert report["pushes"] == 1
    assert _target_records(report, "total_points") == []
    assert len(_target_records(report, "moneyline")) == 1

    missing = _target(scores={})
    excluded = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [missing],
        artifacts=[],
        include_records=True,
    )
    assert excluded["exclusions"]["missing_target"] == 1
    assert _target_records(excluded) == []


# ------------------------------------------------------- ledger idempotency


def test_duplicate_replay_is_idempotent_and_conflicts_are_rejected():
    games = _history() + [_target()]
    first = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=games,
        artifacts=[],
        simulation_run_id="test-run",
        dry_run=False,
        include_records=True,
    )
    assert first["ledger"]["inserted"] == first["expected_ledger_rows"] > 0

    second = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=games,
        artifacts=[],
        simulation_run_id="test-run",
        dry_run=False,
        include_records=True,
    )
    assert second["ledger"]["inserted"] == 0
    assert second["ledger"]["existing"] == second["expected_ledger_rows"]

    conflicting = dict(second["records"][0])
    probabilities = dict(conflicting["probabilities"])
    probabilities[next(iter(probabilities))] = 0.0001
    conflicting["probabilities"] = probabilities
    with pytest.raises(historical_simulation_ledger.HistoricalSimulationConflict):
        historical_simulation_ledger.persist_records([conflicting])


def test_dry_run_performs_no_ledger_writes(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("dry run must not write to the ledger")

    monkeypatch.setattr(
        replay_mod.historical_simulation_ledger, "persist_records", forbidden
    )
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[],
        simulation_run_id="dry-run",
        dry_run=True,
    )
    assert report["dry_run"] is True
    assert report["ledger"] is None
    assert report["expected_ledger_rows"] > 0


def test_write_requires_a_run_id():
    with pytest.raises(ValueError):
        replay_mod.replay(
            LEAGUE,
            [SEASON],
            games=_history() + [_target()],
            artifacts=[],
            dry_run=False,
        )


def test_registry_with_artifacts_but_no_activation_history_is_incomplete():
    artifact = _artifact(
        "v-unknown", "2024-12-01T00:00:00+00:00", "2024-11-15T00:00:00+00:00"
    )
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[artifact],
        activations=[],
        include_records=True,
    )
    assert report["evidence_status"] == "INCOMPLETE"
    assert report["activation_history"]["status"] == "insufficient"
    assert report["artifact_registry"]["status"] == "ok"
    assert report["model_source_counts"] == {"trained_artifact": 0, "builtin_fallback": 0}
    assert report["exclusions"]["artifact_activation_unresolved"] >= 1
    assert report["artifact_rejections"]["missing_activation_history"] >= 1
    assert report["expected_ledger_rows"] == 0
    assert report.get("records") == []


def test_ambiguous_activation_history_is_incomplete_evidence():
    artifact = _artifact(
        "v-double", "2024-12-01T00:00:00+00:00", "2024-11-15T00:00:00+00:00"
    )
    activations = [
        _activation(artifact, activated_at="2024-12-02T00:00:00+00:00"),
        _activation(artifact, activated_at="2025-01-01T00:00:00+00:00"),
    ]
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[artifact],
        activations=activations,
        include_records=True,
    )
    assert report["evidence_status"] == "INCOMPLETE"
    assert report["exclusions"]["artifact_activation_unresolved"] >= 1
    assert report["expected_ledger_rows"] == 0


def test_unresolved_activation_fixture_cannot_be_written_to_the_ledger():
    artifact = _artifact(
        "v-unknown", "2024-12-01T00:00:00+00:00", "2024-11-15T00:00:00+00:00"
    )
    with pytest.raises(replay_mod.ArtifactRegistryError):
        replay_mod.replay(
            LEAGUE,
            [SEASON],
            games=_history() + [_target()],
            artifacts=[artifact],
            activations=[],
            simulation_run_id="incomplete-activation-run",
            dry_run=False,
        )


def _established_artifact():
    return _artifact(
        "v-established",
        "2024-12-01T00:00:00+00:00",
        "2024-11-15T00:00:00+00:00",
        activated_at="2024-12-02T00:00:00+00:00",
    )


def test_competing_artifact_with_missing_history_blocks_resolution():
    established = _established_artifact()
    unknown = _artifact(
        "v-unknown", "2024-12-03T00:00:00+00:00", "2024-11-20T00:00:00+00:00"
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF,
        artifacts=[established, unknown],
        activations=[_activation(established)],
    )
    # A valid interval on one artefact cannot prove it was the *only* model in
    # production while a competing artefact has no recorded history at all.
    assert result["artifact"] is None
    assert result["model_source"] == "unresolved"
    assert result["resolution_status"] == "activation_unresolved"
    assert result["resolution_reason"] == "ACTIVATION_HISTORY_UNESTABLISHED"
    assert result["rejections"]["missing_activation_history"] == 1
    assert result["unresolved_artifact_versions"] == ["v-unknown"]


def test_competing_artifact_with_ambiguous_history_blocks_resolution():
    established = _established_artifact()
    ambiguous = _artifact(
        "v-ambiguous", "2024-12-03T00:00:00+00:00", "2024-11-20T00:00:00+00:00"
    )
    activations = [
        _activation(established),
        _activation(ambiguous, activated_at="2024-12-04T00:00:00+00:00"),
        _activation(ambiguous, activated_at="2024-12-20T00:00:00+00:00"),
    ]
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF, artifacts=[established, ambiguous], activations=activations
    )
    assert result["artifact"] is None
    assert result["resolution_status"] == "activation_unresolved"
    assert result["resolution_reason"] == "ACTIVATION_HISTORY_UNESTABLISHED"
    assert result["rejections"]["ambiguous_activation_history"] == 1
    assert result["unresolved_artifact_versions"] == ["v-ambiguous"]


def test_active_artifact_without_an_open_interval_blocks_resolution():
    established = _established_artifact()
    # Currently active, but the interval that made it active now is unrecorded.
    gap = _artifact(
        "v-gap",
        "2024-12-03T00:00:00+00:00",
        "2024-11-20T00:00:00+00:00",
        status="active",
        activated_at="2024-12-04T00:00:00+00:00",
        deactivated_at="2024-12-20T00:00:00+00:00",
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF,
        artifacts=[established, gap],
        activations=[_activation(established), _activation(gap)],
    )
    assert result["artifact"] is None
    assert result["rejections"]["insufficient_activation_history"] == 1
    assert result["unresolved_artifact_versions"] == ["v-gap"]


def test_artifact_created_after_the_decision_does_not_block_resolution():
    established = _established_artifact()
    future = _artifact(
        "v-future", "2025-02-01T00:00:00+00:00", "2025-01-20T00:00:00+00:00"
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF,
        artifacts=[established, future],
        activations=[_activation(established)],
    )
    assert result["resolution_status"] == "resolved"
    assert result["artifact"]["version"] == "v-established"
    assert result["rejections"]["future_created_at"] == 1


def test_candidate_only_artifact_does_not_block_resolution():
    established = _established_artifact()
    candidate = _artifact(
        "v-candidate",
        "2024-12-03T00:00:00+00:00",
        "2024-11-20T00:00:00+00:00",
        status="candidate",
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF,
        artifacts=[established, candidate],
        activations=[_activation(established)],
    )
    assert result["resolution_status"] == "resolved"
    assert result["artifact"]["version"] == "v-established"
    assert result["rejections"]["not_promoted"] == 1


def test_mixed_activation_evidence_replay_is_incomplete_and_cannot_be_written():
    established = _established_artifact()
    unknown = _artifact(
        "v-unknown", "2024-12-03T00:00:00+00:00", "2024-11-20T00:00:00+00:00"
    )
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[established, unknown],
        activations=[_activation(established)],
        include_records=True,
    )
    assert report["evidence_status"] == "INCOMPLETE"
    assert report["activation_history"]["status"] == "insufficient"
    assert report["exclusions"]["artifact_activation_unresolved"] >= 1
    assert report["model_source_counts"] == {"trained_artifact": 0, "builtin_fallback": 0}
    assert report["expected_ledger_rows"] == 0
    assert report.get("records") == []

    with pytest.raises(replay_mod.ArtifactRegistryError):
        replay_mod.replay(
            LEAGUE,
            [SEASON],
            games=_history() + [_target()],
            artifacts=[established, unknown],
            activations=[_activation(established)],
            simulation_run_id="mixed-activation-run",
            dry_run=False,
        )


# ------------------------------------------------ unreadable artifact timeline


def _without(artifact, field):
    item = dict(artifact)
    item.pop(field, None)
    return item


def _deployed_then_still_open(artifact):
    """History that proves the artefact was deployed at the decision instant."""
    return [_activation(artifact, activated_at="2024-12-05T00:00:00+00:00", deactivated_at=None)]


def test_competing_artifact_with_missing_created_at_blocks_resolution():
    established = _established_artifact()
    unknown = _without(
        _artifact(
            "v-legacy",
            "2024-12-03T00:00:00+00:00",
            "2024-11-20T00:00:00+00:00",
            deactivated_at=None,
        ),
        "created_at",
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF,
        artifacts=[established, unknown],
        activations=[_activation(established)] + _deployed_then_still_open(unknown),
    )
    # A missing creation time does not prove the row was absent at the decision
    # instant, and a recorded interval says it was deployed. Its eligibility is
    # unknown, so no other artefact may be called the unique production model.
    assert result["artifact"] is None
    assert result["model_source"] == "unresolved"
    assert result["resolution_status"] == "activation_unresolved"
    assert result["resolution_reason"] == "ACTIVATION_HISTORY_UNESTABLISHED"
    assert result["rejections"]["missing_created_at"] == 1
    assert result["unresolved_artifact_versions"] == ["v-legacy"]


def test_competing_artifact_with_missing_training_cutoff_blocks_resolution():
    established = _established_artifact()
    unknown = _without(
        _artifact(
            "v-legacy-cutoff",
            "2024-12-03T00:00:00+00:00",
            "2024-11-20T00:00:00+00:00",
            deactivated_at=None,
        ),
        "training_cutoff",
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF,
        artifacts=[established, unknown],
        activations=[_activation(established)] + _deployed_then_still_open(unknown),
    )
    assert result["artifact"] is None
    assert result["resolution_status"] == "activation_unresolved"
    assert result["rejections"]["missing_training_cutoff"] == 1
    assert result["unresolved_artifact_versions"] == ["v-legacy-cutoff"]


def test_competing_artifact_with_malformed_timestamp_blocks_resolution():
    established = _established_artifact()
    malformed = _artifact(
        "v-corrupt",
        "not-a-timestamp",
        "2024-11-20T00:00:00+00:00",
        deactivated_at=None,
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF,
        artifacts=[established, malformed],
        activations=[_activation(established)] + _deployed_then_still_open(malformed),
    )
    assert result["artifact"] is None
    assert result["resolution_status"] == "activation_unresolved"
    assert result["rejections"]["malformed_created_at"] == 1
    assert result["unresolved_artifact_versions"] == ["v-corrupt"]


def test_competing_artifact_trained_after_the_decision_does_not_block_resolution():
    established = _established_artifact()
    future = _artifact(
        "v-future-fit",
        "2024-12-03T00:00:00+00:00",
        "2025-01-20T00:00:00+00:00",
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF,
        artifacts=[established, future],
        activations=[_activation(established)],
    )
    assert result["resolution_status"] == "resolved"
    assert result["artifact"]["version"] == "v-established"
    assert result["rejections"]["future_training_cutoff"] == 1


def test_missing_timestamp_does_not_outrank_proven_inactivity():
    established = _established_artifact()
    # Promoted only after the decision, so its own history proves it was not the
    # production model then. The missing creation time is then irrelevant.
    later = _without(
        _artifact(
            "v-later",
            "2024-12-03T00:00:00+00:00",
            "2024-11-20T00:00:00+00:00",
            activated_at="2025-01-14T00:00:00+00:00",
        ),
        "created_at",
    )
    result = replay_mod.resolve_as_of_artifact(
        TARGET_KICKOFF,
        artifacts=[established, later],
        activations=[_activation(established), _activation(later)],
    )
    assert result["resolution_status"] == "resolved"
    assert result["artifact"]["version"] == "v-established"
    assert result["rejections"]["not_active_at_decision"] == 1
    assert result["unresolved_artifact_versions"] == []


def test_unreadable_timeline_replay_is_incomplete_and_cannot_be_written():
    established = _established_artifact()
    unknown = _without(
        _artifact(
            "v-legacy",
            "2024-12-03T00:00:00+00:00",
            "2024-11-20T00:00:00+00:00",
            deactivated_at=None,
        ),
        "created_at",
    )
    activations = [_activation(established)] + _deployed_then_still_open(unknown)
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[established, unknown],
        activations=activations,
        include_records=True,
    )
    assert report["evidence_status"] == "INCOMPLETE"
    assert report["activation_history"]["status"] == "insufficient"
    assert report["artifact_rejections"]["missing_created_at"] >= 1
    assert report["model_source_counts"] == {"trained_artifact": 0, "builtin_fallback": 0}
    assert report["expected_ledger_rows"] == 0
    assert report.get("records") == []

    with pytest.raises(replay_mod.ArtifactRegistryError):
        replay_mod.replay(
            LEAGUE,
            [SEASON],
            games=_history() + [_target()],
            artifacts=[established, unknown],
            activations=activations,
            simulation_run_id="unreadable-timeline-run",
            dry_run=False,
        )


# --------------------------------------------------- registry failure handling


def _broken_registry(*args, **kwargs):
    raise RuntimeError("registry offline")


def test_registry_failure_is_reported_and_is_not_a_builtin_fallback(monkeypatch):
    monkeypatch.setattr(replay_mod.model_training, "list_artifacts", _broken_registry)
    report = replay_mod.replay(
        LEAGUE, [SEASON], games=_history() + [_target()], include_records=True
    )
    assert report["evidence_status"] == "INCOMPLETE"
    assert report["artifact_registry"]["status"] == "unavailable"
    assert "registry offline" in report["artifact_registry"]["error"]
    assert report["model_source_counts"] == {"trained_artifact": 0, "builtin_fallback": 0}
    assert report["expected_ledger_rows"] == 0
    assert report.get("records") == []
    assert report["exclusions"]["artifact_resolution_unavailable"] == len(_history()) + 1


def test_resolver_reports_registry_failure_instead_of_falling_back(monkeypatch):
    monkeypatch.setattr(replay_mod.model_training, "list_artifacts", _broken_registry)
    result = replay_mod.resolve_as_of_artifact(TARGET_KICKOFF)
    assert result["artifact"] is None
    assert result["model_source"] == "registry_unavailable"
    assert result["resolution_status"] == "registry_unavailable"
    assert "registry offline" in result["registry_error"]


def test_activation_history_failure_is_reported_as_incomplete(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("activation store offline")

    monkeypatch.setattr(replay_mod.model_activation, "list_activations", broken)
    report = replay_mod.replay(
        LEAGUE, [SEASON], games=_history() + [_target()], include_records=True
    )
    assert report["evidence_status"] == "INCOMPLETE"
    assert report["activation_history"]["status"] == "unavailable"
    assert "activation store offline" in report["activation_history"]["error"]
    assert report["expected_ledger_rows"] == 0


def test_invalid_registry_response_fails_closed(monkeypatch):
    monkeypatch.setattr(replay_mod.model_training, "list_artifacts", lambda sport: {"a": 1})
    with pytest.raises(replay_mod.ArtifactRegistryError):
        replay_mod.replay(LEAGUE, [SEASON], games=_history() + [_target()])

    monkeypatch.setattr(replay_mod.model_training, "list_artifacts", lambda sport: [1, 2])
    with pytest.raises(replay_mod.ArtifactRegistryError):
        replay_mod.replay(LEAGUE, [SEASON], games=_history() + [_target()])


def test_registry_unavailable_replay_cannot_be_written_as_evidence(monkeypatch):
    monkeypatch.setattr(replay_mod.model_training, "list_artifacts", _broken_registry)
    with pytest.raises(replay_mod.ArtifactRegistryError):
        replay_mod.replay(
            LEAGUE,
            [SEASON],
            games=_history() + [_target()],
            simulation_run_id="incomplete-run",
            dry_run=False,
        )


# ------------------------------------------------------------ total line unity


def test_replay_predicts_and_settles_on_the_same_custom_line():
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[],
        total_line=150.0,
        include_records=True,
    )
    total = _target_records(report, "total_points")[0]
    assert report["total_line"] == 150.0
    assert total["line"] == 150.0
    assert total["source_provenance"]["total_line"] == 150.0
    assert total["actual_outcome"]["total_points"] == 217
    assert total["actual_outcome"]["over_under"] == "over"
    # Against a 150.5-style global line of 224.5 the predictor would have
    # selected under and this fixture would be recorded as a loss.
    assert total["selection"] == "over"
    assert total["actual_outcome"]["won"] is True


def test_a_prediction_made_on_another_line_is_rejected(monkeypatch):
    def wrong_line(*args, **kwargs):
        return {
            "raw_probabilities": {
                "moneyline": {"home_win": 0.8, "away_win": 0.2},
                "total_points": {
                    "over": 0.2,
                    "under": 0.8,
                    "line": basketball_model.TOTAL_LINE,
                },
            },
            "model_inputs": {"model_source": "builtin_fallback"},
        }

    monkeypatch.setattr(basketball_model, "predict_game", wrong_line)
    report = replay_mod.replay(
        LEAGUE,
        [SEASON],
        games=_history() + [_target()],
        artifacts=[],
        total_line=150.0,
        include_records=True,
    )
    assert report["exclusions"]["total_line_mismatch"] >= 1
    assert _target_records(report) == []
    assert report["expected_ledger_rows"] == 0


def test_unresolved_provider_ids_cannot_pass_replay_canonical_eligibility():
    game = _game(2001, TARGET_KICKOFF, 1, 2, 112, 105, status="FT")
    game["teams"]["home"]["name"] = "Team 1"
    game["teams"]["away"]["name"] = "Team 2"
    outcome = replay_mod._replay_fixture(
        game,
        _history(),
        competition="NBA",
        season=SEASON,
        minimum_matches=1,
        total_line=215.5,
        simulation_run_id=None,
        registry=[],
        activations=[],
    )
    assert outcome["status"] == "EXCLUDED"
    assert outcome["reason"] == "UNRESOLVED_IDENTITY"
