"""Regression tests for the genuine production football replay.

Every test is offline and deterministic. Replay is given its fixtures and
artefact registry directly, except persistence tests, which use the isolated
SQLite database from the shared fixture.
"""

from __future__ import annotations

import pytest

import football_production_replay as replay_mod
import historical_simulation_ledger


LEAGUE = 39
SEASON = 2024
TARGET_KICKOFF = "2025-01-13T00:00:00+00:00"


def _fixture(
    fixture_id: int,
    kickoff: str,
    home: int,
    away: int,
    home_goals: int,
    away_goals: int,
    *,
    status: str = "FT",
    season: int = SEASON,
):
    return {
        "fixture": {"id": fixture_id, "date": kickoff, "status": {"short": status}},
        "league": {"id": LEAGUE, "season": season, "name": "EPL"},
        "teams": {
            "home": {"id": home, "name": f"Team {home}"},
            "away": {"id": away, "name": f"Team {away}"},
        },
        "goals": {"home": home_goals, "away": away_goals},
    }


def _history():
    games = []
    gid = 1000
    for i in range(6):
        games.append(_fixture(gid + i, f"2025-01-0{i+1}T00:00:00+00:00", 1, 3, 1, 0))
    for i in range(6):
        games.append(_fixture(gid + 10 + i, f"2025-01-0{i+1}T01:00:00+00:00", 2, 3, 1, 0))
    return games


def _target(**overrides):
    game = _fixture(2001, TARGET_KICKOFF, 1, 2, 2, 1, status="FT")
    game.update(overrides)
    return game


def _artifact(
    version: str,
    created_at: str,
    training_cutoff: str,
    *,
    status: str = "active",
    sport: str = "football",
    activated_at: str | None = None,
    deactivated_at: str | None = None,
):
    return {
        "version": version,
        "sport": sport,
        "status": status,
        "created_at": created_at,
        "training_cutoff": training_cutoff,
        "dataset_fingerprint": f"fp-{version}",
        "feature_version": "football-features-v1",
        "params": {
            "kind": "football_poisson_strengths",
            "training_target": "regulation",
            "target_policy_version": "historical-targets-v1",
            "model_eligibility_policy_version": "model-eligibility-v1",
            "training_rows": 10,
            "league_home_goals": 1.5,
            "league_away_goals": 1.2,
            "attack": {"1": 1.0, "2": 1.0},
            "defence": {"1": 1.0, "2": 1.0},
            "team_matches": {"1": 10, "2": 10},
            "competitions": {"39": {"rows": 10, "teams": 2, "median_matches_per_team": 5, "eligible": True}},
        },
        "metrics": {},
        "_activated_at": activated_at or created_at,
        "_deactivated_at": deactivated_at,
    }


def _activation(artifact, *, activated_at=None, deactivated_at=None):
    return {
        "version": artifact["version"],
        "sport": artifact["sport"],
        "activated_at": activated_at or artifact["_activated_at"],
        "deactivated_at": deactivated_at if deactivated_at is not None else artifact["_deactivated_at"],
    }


def _activations(*artifacts):
    return [_activation(a) for a in artifacts]


def _base_report(**kwargs):
    fixtures = kwargs.pop("fixtures", _history() + [_target()])
    artifacts = kwargs.pop("artifacts", None)
    activations = kwargs.pop("activations", None)
    return replay_mod.replay(
        LEAGUE,
        [SEASON],
        fixtures=fixtures,
        artifacts=artifacts,
        activations=activations,
        minimum_matches=0,
        total_line=kwargs.pop("total_line", 2.5),
        include_records=kwargs.pop("include_records", True),
        **kwargs,
    )


# --------------------------------------------------------------- settlement

def test_match_result_settles_on_final_score():
    report = _base_report(dry_run=True)
    key = replay_mod.logical_fixture_key(_target(), str(LEAGUE))
    records = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "match_result"]
    assert len(records) == 1
    assert records[0]["actual_outcome"]["outcome"] == "home"
    assert records[0]["settlement_status"] == "SETTLED"


def test_push_skips_total_row():
    fixtures = _history() + [_fixture(2001, TARGET_KICKOFF, 1, 2, 2, 0)]  # total 2 != 2.5, not push
    # make total equal line 2.5 impossible with ints; use line 3.0 and total 3
    fixtures = _history() + [_fixture(2001, TARGET_KICKOFF, 1, 2, 2, 1)]  # total 3
    report = _base_report(fixtures=fixtures, total_line=3.0, dry_run=True)
    assert report["pushes"] == 1
    key = replay_mod.logical_fixture_key(_target(), str(LEAGUE))
    totals = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "total_goals"]
    assert totals == []


def test_invalid_scores_excluded():
    fixtures = _history() + [_fixture(2001, TARGET_KICKOFF, 1, 2, None, 1)]
    # set goals None not allowed by fixture helper? override
    fx = _fixture(2001, TARGET_KICKOFF, 1, 2, 1, 1)
    fx["goals"] = {"home": None, "away": 1}
    fixtures = _history() + [fx]
    report = _base_report(fixtures=fixtures, dry_run=True)
    assert report["exclusions"]["missing_target"] >= 1


# --------------------------------------------------------------- activation

def test_future_artifact_rejected():
    art = _artifact("v-future", "2025-02-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00")
    act = _activation(art, activated_at="2025-02-01T00:00:00+00:00")
    report = _base_report(artifacts=[art], activations=[act], dry_run=True)
    assert report["eligible_fixtures"] == 0


def test_artifact_created_before_kickoff_but_not_active_rejected():
    art = _artifact("v-created", "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00", status="candidate")
    report = _base_report(artifacts=[art], activations=[], dry_run=True)
    assert report["eligible_fixtures"] == 0


def test_missing_activation_history_fails_closed():
    art = _artifact("v-noact", "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00")
    report = _base_report(artifacts=[art], activations=[], dry_run=True)
    assert report["eligible_fixtures"] == 0
    assert report["evidence_status"] == "INCOMPLETE" or report["exclusions"].get("artifact_activation_unresolved", 0) >= 1


def test_ambiguous_activation_history_fails_closed():
    art = _artifact("v-amb", "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00")
    a1 = _activation(art, activated_at="2025-01-01T00:00:00+00:00", deactivated_at=None)
    a2 = _activation(art, activated_at="2025-01-02T00:00:00+00:00", deactivated_at=None)
    report = _base_report(artifacts=[art], activations=[a1, a2], dry_run=True)
    assert report["eligible_fixtures"] == 0


def test_multiple_artifacts_overlapping_blocks():
    a1 = _artifact("v1", "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00")
    a2 = _artifact("v2", "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00")
    act1 = _activation(a1)
    act2 = _activation(a2)
    # both active at decision -> ambiguous
    report = _base_report(artifacts=[a1, a2], activations=[act1, act2], dry_run=True)
    assert report["eligible_fixtures"] == 0


def test_empty_registry_uses_builtin_fallback():
    report = _base_report(artifacts=[], activations=[], dry_run=True)
    assert report["model_source_counts"].get("builtin_fallback", 0) >= 1


# --------------------------------------------------------------- leakage

def test_same_kickoff_excluded_from_features():
    fixtures = _history() + [_fixture(3001, TARGET_KICKOFF, 1, 3, 5, 0), _target()]
    report = _base_report(fixtures=fixtures, dry_run=True)
    # should still settle target
    assert report["eligible_fixtures"] >= 1


def test_feature_reconstruction_boundary_strictly_before_kickoff():
    import historical_features

    target = _target()
    home_id = 1
    away_id = 2
    polluted = _history() + [
        _fixture(3001, TARGET_KICKOFF, home_id, 3, 9, 0),
        _fixture(3002, "2025-01-13T01:00:00+00:00", home_id, 4, 9, 0),
        target,
    ]
    snapshot = historical_features.historical_feature_snapshot(
        polluted, home_id, away_id, TARGET_KICKOFF, minimum_matches=0,
    )
    assert snapshot is not None


# --------------------------------------------------------------- persistence

def test_dry_run_no_writes():
    report = _base_report(dry_run=True)
    assert report["ledger"] is None


def test_write_requires_run_id():
    with pytest.raises(ValueError):
        replay_mod.replay(LEAGUE, [SEASON], fixtures=_history() + [_target()], dry_run=False)


def test_incomplete_refuses_write():
    art = _artifact("v-noact", "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00")
    with pytest.raises(replay_mod.ArtifactRegistryError):
        replay_mod.replay(
            LEAGUE,
            [SEASON],
            fixtures=_history() + [_target()],
            artifacts=[art],
            activations=[],
            dry_run=False,
            simulation_run_id="run-1",
            minimum_matches=0,
        )


def test_duplicate_replay_idempotent(tmp_path, monkeypatch):
    import storage

    db_path = tmp_path / "test.db"
    monkeypatch.setattr("config.DB_PATH", str(db_path), raising=False)
    monkeypatch.setattr("config.NEON_DATABASE_URL", None, raising=False)
    # ensure sqlite schema
    import model_training

    historical_simulation_ledger.ensure_schema()
    report1 = replay_mod.replay(
        LEAGUE,
        [SEASON],
        fixtures=_history() + [_target()],
        artifacts=[],
        activations=[],
        dry_run=False,
        simulation_run_id="run-dup",
        minimum_matches=0,
    )
    report2 = replay_mod.replay(
        LEAGUE,
        [SEASON],
        fixtures=_history() + [_target()],
        artifacts=[],
        activations=[],
        dry_run=False,
        simulation_run_id="run-dup",
        minimum_matches=0,
    )
    assert report1["ledger"]["inserted"] >= 1
    assert report2["ledger"]["inserted"] == 0
    assert report2["ledger"]["existing"] >= 1


def test_conflicting_payload_rejected(tmp_path, monkeypatch):
    import storage

    db_path = tmp_path / "test2.db"
    monkeypatch.setattr("config.DB_PATH", str(db_path), raising=False)
    monkeypatch.setattr("config.NEON_DATABASE_URL", None, raising=False)
    historical_simulation_ledger.ensure_schema()
    replay_mod.replay(
        LEAGUE,
        [SEASON],
        fixtures=_history() + [_target()],
        artifacts=[],
        activations=[],
        dry_run=False,
        simulation_run_id="run-cfg",
        minimum_matches=0,
    )
    # second run with different total_line changes payload -> conflict
    with pytest.raises(historical_simulation_ledger.HistoricalSimulationConflict):
        replay_mod.replay(
            LEAGUE,
            [SEASON],
            fixtures=_history() + [_target()],
            artifacts=[],
            activations=[],
            dry_run=False,
            simulation_run_id="run-cfg",
            minimum_matches=0,
            total_line=3.0,
        )


def test_registry_unavailable_reported(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr("model_training.list_artifacts", boom)
    report = _base_report(dry_run=True)
    assert report["evidence_status"] == "INCOMPLETE"
    assert report["artifact_registry"]["status"] == "unavailable"


def test_activation_unavailable_reported(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr("model_activation.list_activations", boom)
    report = _base_report(dry_run=True)
    assert report["evidence_status"] == "INCOMPLETE"
    assert report["activation_history"]["status"] == "unavailable"


# --------------------------------------------------------------- score semantics

def _scored_fixture(fixture_id, kickoff, home, away, home_goals, away_goals, *, status="FT", score=None, goals=None):
    fx = _fixture(fixture_id, kickoff, home, away, home_goals, away_goals, status=status)
    if score is not None:
        fx["score"] = score
    if goals is not None:
        fx["goals"] = goals
    return fx


def test_aet_regulation_and_final_differ():
    fx = _scored_fixture(
        2001, TARGET_KICKOFF, 1, 2, 2, 1, status="AET",
        score={"fulltime": {"home": 1, "away": 1}},
        goals={"home": 2, "away": 1},
    )
    report = _base_report(fixtures=_history() + [fx], dry_run=True, include_records=True)
    key = replay_mod.logical_fixture_key(fx, str(LEAGUE))
    mr = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "match_result"]
    tot = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "total_goals"]
    assert len(mr) == 1
    assert mr[0]["actual_outcome"]["outcome"] == "draw"
    assert mr[0]["actual_outcome"]["home_goals"] == 1
    assert mr[0]["actual_outcome"]["away_goals"] == 1
    assert len(tot) == 1
    assert tot[0]["actual_outcome"]["total_goals"] == 3


def test_pen_penalty_scores_do_not_affect():
    fx = _scored_fixture(
        2001, TARGET_KICKOFF, 1, 2, 1, 1, status="PEN",
        score={"fulltime": {"home": 1, "away": 1}, "penalty": {"home": 4, "away": 3}},
        goals={"home": 1, "away": 1},
    )
    report = _base_report(fixtures=_history() + [fx], dry_run=True, include_records=True)
    key = replay_mod.logical_fixture_key(fx, str(LEAGUE))
    mr = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "match_result"]
    tot = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "total_goals"]
    assert len(mr) == 1
    assert mr[0]["actual_outcome"]["outcome"] == "draw"
    assert mr[0]["actual_outcome"]["home_goals"] == 1
    assert len(tot) == 1
    assert tot[0]["actual_outcome"]["total_goals"] == 2


def test_missing_regulation_score_skips_match_result_only():
    fx = _scored_fixture(
        2001, TARGET_KICKOFF, 1, 2, 2, 1, status="AET",
        score={"fulltime": {"home": None, "away": None}},
        goals={"home": 2, "away": 1},
    )
    # force invalid regulation via None goals in fulltime
    fx["score"] = {"fulltime": {"home": None, "away": None}}
    report = _base_report(fixtures=_history() + [fx], dry_run=True, include_records=True)
    key = replay_mod.logical_fixture_key(fx, str(LEAGUE))
    mr = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "match_result"]
    tot = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "total_goals"]
    assert mr == []
    assert len(tot) == 1


def test_invalid_total_score_skips_total_only():
    fx = _scored_fixture(
        2001, TARGET_KICKOFF, 1, 2, 2, 1, status="FT",
        score={"fulltime": {"home": 2, "away": 1}},
        goals={"home": None, "away": 1},
    )
    art = _artifact("v-art3", "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00")
    act = _activation(art)
    report = _base_report(fixtures=_history() + [fx], artifacts=[art], activations=[act], dry_run=True, include_records=True)
    key = replay_mod.logical_fixture_key(fx, str(LEAGUE))
    mr = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "match_result"]
    tot = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "total_goals"]
    assert len(mr) == 1
    assert tot == []


# --------------------------------------------------------------- trained artifact fail-closed

def test_trained_artifact_features_none_fails_closed(monkeypatch):
    art = _artifact("v-art", "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00")
    act = _activation(art)
    monkeypatch.setattr("active_model.football_features", lambda *a, **k: None)
    report = _base_report(artifacts=[art], activations=[act], dry_run=True, include_records=True)
    assert report["eligible_fixtures"] == 0
    assert report["exclusions"]["prediction_unavailable"] >= 1


def test_trained_artifact_prediction_failure_fails_closed(monkeypatch):
    art = _artifact("v-art2", "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00")
    act = _activation(art)

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr("prediction_engine.predict_from_features", boom)
    report = _base_report(artifacts=[art], activations=[act], dry_run=True, include_records=True)
    assert report["eligible_fixtures"] == 0
    assert report["exclusions"]["prediction_unavailable"] >= 1


def test_empty_registry_complete_evidence_permits_fallback():
    report = _base_report(artifacts=[], activations=[], dry_run=True, include_records=True)
    assert report["model_source_counts"].get("builtin_fallback", 0) >= 1


def test_registry_lookup_failure_no_fallback(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr("model_training.list_artifacts", boom)
    report = _base_report(dry_run=True, include_records=True)
    assert report["evidence_status"] == "INCOMPLETE"
    assert report["model_source_counts"].get("builtin_fallback", 0) == 0


def test_activation_lookup_failure_no_fallback(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr("model_activation.list_activations", boom)
    report = _base_report(dry_run=True, include_records=True)
    assert report["evidence_status"] == "INCOMPLETE"
    assert report["model_source_counts"].get("builtin_fallback", 0) == 0


# --------------------------------------------------------------- total line attribution

def test_requested_1_5_with_only_2_5_available_skips_total(monkeypatch):
    import backtest

    original = backtest._historical_prediction_for_fixture

    def fake_hist(fixtures, fixture, *a, **k):
        base = original(fixtures, fixture, *a, **k)
        if base and isinstance(base.get("prediction"), dict):
            pred = base["prediction"]
            markets = pred.get("markets") or {}
            markets["over_under"] = {"over_2_5": 0.45, "under_2_5": 0.55}
            pred["markets"] = markets
            base["prediction"] = pred
        return base

    monkeypatch.setattr("backtest._historical_prediction_for_fixture", fake_hist)
    report = _base_report(total_line=1.5, dry_run=True, include_records=True)
    key = replay_mod.logical_fixture_key(_target(), str(LEAGUE))
    totals = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "total_goals"]
    assert totals == []


def test_requested_3_5_with_only_2_5_available_skips_total(monkeypatch):
    import backtest

    original = backtest._historical_prediction_for_fixture

    def fake_hist(fixtures, fixture, *a, **k):
        base = original(fixtures, fixture, *a, **k)
        if base and isinstance(base.get("prediction"), dict):
            pred = base["prediction"]
            markets = pred.get("markets") or {}
            markets["over_under"] = {"over_2_5": 0.45, "under_2_5": 0.55}
            pred["markets"] = markets
            base["prediction"] = pred
        return base

    monkeypatch.setattr("backtest._historical_prediction_for_fixture", fake_hist)
    report = _base_report(total_line=3.5, dry_run=True, include_records=True)
    key = replay_mod.logical_fixture_key(_target(), str(LEAGUE))
    totals = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "total_goals"]
    assert totals == []


def test_exact_requested_line_available():
    report = _base_report(total_line=2.5, dry_run=True, include_records=True)
    key = replay_mod.logical_fixture_key(_target(), str(LEAGUE))
    totals = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "total_goals"]
    assert len(totals) == 1
    assert totals[0]["line"] == 2.5


def test_invalid_total_probabilities_skip_total(monkeypatch):
    import backtest

    original = backtest._historical_prediction_for_fixture

    def fake_hist(fixtures, fixture, *a, **k):
        base = original(fixtures, fixture, *a, **k)
        if base and isinstance(base.get("prediction"), dict):
            pred = base["prediction"]
            markets = pred.get("markets") or {}
            ou = dict(markets.get("over_under") or {})
            ou["over_2_5"] = float("nan")
            ou["under_2_5"] = 0.5
            markets["over_under"] = ou
            pred["markets"] = markets
            base["prediction"] = pred
        return base

    monkeypatch.setattr("backtest._historical_prediction_for_fixture", fake_hist)
    report = _base_report(total_line=2.5, dry_run=True, include_records=True)
    key = replay_mod.logical_fixture_key(_target(), str(LEAGUE))
    totals = [r for r in report["records"] if r["logical_fixture_key"] == key and r["market"] == "total_goals"]
    assert totals == []


# --------------------------------------------------------------- leakage

def test_leakage_invariance_feature_inputs_and_predictions():
    import backtest

    base = _history() + [_target()]
    polluted = _history() + [
        _fixture(3001, TARGET_KICKOFF, 1, 3, 9, 0),
        _fixture(3002, "2025-01-13T01:00:00+00:00", 1, 4, 9, 0),
        _target(),
    ]

    captured = {"clean": {}, "polluted": {}}

    def make_wrapper(bucket):
        original = backtest._historical_prediction_for_fixture

        def wrapper(fixtures, fixture, *a, **k):
            result = original(fixtures, fixture, *a, **k)
            if result is not None and fixture.get("fixture", {}).get("id") == 2001:
                bucket["snapshot"] = result.get("historical_snapshot")
                bucket["recent"] = result.get("recent_snapshot")
                bucket["prediction"] = result.get("prediction")
            return result

        return wrapper, original

    w_clean, orig = make_wrapper(captured["clean"])
    monkeypatch_clean = None
    import pytest

    # Run clean scenario with capture.
    import unittest.mock as mock

    with mock.patch("backtest._historical_prediction_for_fixture", side_effect=w_clean):
        clean_report = replay_mod.replay(
            LEAGUE, [SEASON], fixtures=base, artifacts=[], activations=[],
            minimum_matches=0, total_line=2.5, include_records=True, dry_run=True,
        )

    w_polluted, _ = make_wrapper(captured["polluted"])
    with mock.patch("backtest._historical_prediction_for_fixture", side_effect=w_polluted):
        polluted_report = replay_mod.replay(
            LEAGUE, [SEASON], fixtures=polluted, artifacts=[], activations=[],
            minimum_matches=0, total_line=2.5, include_records=True, dry_run=True,
        )

    # Feature inputs must be identical across clean and polluted scenarios.
    assert captured["clean"]["snapshot"] == captured["polluted"]["snapshot"]
    assert captured["clean"]["recent"] == captured["polluted"]["recent"]

    key = replay_mod.logical_fixture_key(_target(), str(LEAGUE))
    clean_mr = [r for r in clean_report["records"] if r["logical_fixture_key"] == key and r["market"] == "match_result"][0]
    poll_mr = [r for r in polluted_report["records"] if r["logical_fixture_key"] == key and r["market"] == "match_result"][0]
    assert clean_mr["probabilities"] == poll_mr["probabilities"]

    # Prediction probabilities from captured predictions must also match.
    clean_pred = captured["clean"]["prediction"]
    poll_pred = captured["polluted"]["prediction"]
    assert clean_pred is not None and poll_pred is not None
    clean_probs = clean_pred.get("markets", {}).get("match_result", {}) or clean_pred.get("raw_markets", {}).get("match_result", {})
    poll_probs = poll_pred.get("markets", {}).get("match_result", {}) or poll_pred.get("raw_markets", {}).get("match_result", {})
    assert clean_probs == poll_probs


def test_leakage_future_and_simultaneous_never_affect_target():
    # Direct boundary: same-kickoff and future fixtures are filtered before kickoff.
    import historical_features

    target = _target()
    base = _history() + [target]
    polluted = _history() + [
        _fixture(3001, TARGET_KICKOFF, 1, 3, 9, 0),
        _fixture(3002, "2025-01-13T01:00:00+00:00", 1, 4, 9, 0),
        target,
    ]
    clean_snap = historical_features.historical_feature_snapshot(
        base, 1, 2, TARGET_KICKOFF, minimum_matches=0,
    )
    polluted_snap = historical_features.historical_feature_snapshot(
        polluted, 1, 2, TARGET_KICKOFF, minimum_matches=0,
    )
    assert clean_snap == polluted_snap
