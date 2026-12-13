"""Acceptance tests for the Milestone 2 historical evaluation contract."""

from __future__ import annotations

import pytest

import candidate_comparison
import config
import fixture_identity
import historical_evaluation
import historical_match_policy
import historical_simulation_ledger
import historical_target_policy
import lifecycle_storage
import market_intelligence
import model_training as mt
import multi_market_backtest as mmb
import storage
import walk_forward_backtest as wfb

SPEED = {"min_train_samples": 20, "min_eval_samples": 10, "iterations": 25}


def _row(
    index: int,
    *,
    home="A",
    away="B",
    kickoff="2025-01-01T15:00:00+00:00",
    status="FT",
    home_goals=1,
    away_goals=0,
    canonical_home=None,
    canonical_away=None,
    source="synthetic",
    league_id=39,
    season=2025,
):
    return {
        "fixture_id": index,
        "source": source,
        "league_id": league_id,
        "season": season,
        "kickoff_at": kickoff,
        "status_short": status,
        "home_team": home,
        "away_team": away,
        "home_goals": home_goals,
        "away_goals": away_goals,
        "canonical_home_id": canonical_home if canonical_home is not None else f"team_{home}",
        "canonical_away_id": canonical_away if canonical_away is not None else f"team_{away}",
    }


def test_reversed_home_away_duplicates_are_collapsed():
    rows = [
        _row(1, home="A", away="B", canonical_home="team_A", canonical_away="team_B"),
        _row(2, home="B", away="A", home_goals=0, away_goals=1, canonical_home="team_B", canonical_away="team_A", source="other"),
    ]
    dataset = mt.build_dataset("football", rows, "2026-01-01")
    assert dataset["row_count"] == 1
    assert dataset["rejected"]["duplicate_fixture"] == 1
    assert len(dataset["rows"][0]["source_records"]) == 2
    assert dataset["rows"][0]["identity_status"] == "RESOLVED"


def test_ambiguous_same_instant_fixtures_are_quarantined_not_merged():
    rows = [
        _row(1, home="A", away="B", kickoff="2025-01-01T15:00:00Z"),
        _row(2, home="A", away="C", kickoff="2025-01-01T15:00:00+00:00"),
    ]
    dataset = mt.build_dataset("football", rows, "2026-01-01")
    assert dataset["row_count"] == 0
    assert dataset["rejected"]["quarantined_identity"] == 2


def test_same_day_name_similarity_is_not_identity():
    rows = [
        _row(1, home="A", away="B", kickoff="2025-01-01T15:00:00+00:00"),
        _row(2, home="A", away="B", kickoff="2025-01-01T18:00:00+00:00"),
    ]
    dataset = mt.build_dataset("football", rows, "2026-01-01")
    assert dataset["row_count"] == 2


def test_missing_canonical_ids_stay_unresolved():
    rows = [
        dict(
            _row(1, home="A", away="B"),
            canonical_home_id=None,
            canonical_away_id=None,
        ),
        dict(
            _row(2, home="C", away="D", kickoff="2025-01-02T15:00:00+00:00"),
            canonical_home_id=None,
            canonical_away_id=None,
        ),
    ]
    dataset = mt.build_dataset("football", rows, "2026-01-01")
    assert dataset["row_count"] == 2
    assert dataset["rejected"]["unresolved_identity"] == 2
    assert all(row["identity_status"] == "UNRESOLVED" for row in dataset["rows"])


def test_source_provenance_survives_deduplication():
    rows = [
        _row(1, source="provider_a"),
        _row(2, home="B", away="A", home_goals=0, away_goals=1, source="provider_b", canonical_home="team_B", canonical_away="team_A"),
    ]
    dataset = mt.build_dataset("football", rows, "2026-01-01")
    row = dataset["rows"][0]
    sources = {record["source"] for record in row["source_records"]}
    assert sources == {"provider_a", "provider_b"}
    assert row["source_provenance"]["source_records"] == row["source_records"]


def test_identity_policy_is_deterministic_and_idempotent():
    rows = [
        _row(1, source="a"),
        _row(2, home="B", away="A", home_goals=0, away_goals=1, source="b", canonical_home="team_B", canonical_away="team_A"),
    ]
    first = fixture_identity.deduplicate_logical_fixtures(rows, "football")
    second = fixture_identity.deduplicate_logical_fixtures(first["accepted"], "football")
    assert first["counts"]["accepted"] == 1
    assert first["counts"]["collapsed"] == 1
    assert second["counts"]["accepted"] == 1
    assert second["counts"]["collapsed"] == 0


def test_dataset_records_the_target_policy_for_aet_pen():
    row = _row(1, status="PEN", home_goals=2, away_goals=1)
    raw = {
        "goals": {"home": 2, "away": 1},
        "score": {
            "fulltime": {"home": 1, "away": 1},
            "penalty": {"home": 4, "away": 3},
        },
    }
    dataset = mt.build_dataset(
        "football", [row], "2026-01-01", raw_rows={("synthetic", "1"): raw}
    )
    assert dataset["row_count"] == 1
    frozen = dataset["rows"][0]
    assert frozen["targets"]["match_result"] == "draw"
    assert frozen["target_match_result"] == "draw"
    assert frozen["targets"]["total_goals"] == 3
    assert frozen["target_policy_version"] == historical_target_policy.TARGET_POLICY_VERSION


def test_same_kickoff_fixtures_cannot_use_each_others_outcomes(monkeypatch):
    monkeypatch.setattr(mmb.mi, "confidence_grade", lambda metrics, min_samples=None: "HIGH")
    monkeypatch.setattr(mmb.mi, "ELIGIBLE_GRADES", ("MODERATE", "HIGH"))
    fixtures = [
        mmb_fixture("prior", "2026-01-01T12:00:00+00:00", True),
        mmb_fixture("b", "2026-01-01T15:00:00+00:00", True),
        mmb_fixture("c", "2026-01-01T15:00:00+00:00", False),
    ]
    summary = mmb.evaluate_sequence(fixtures, min_samples=2, probability_floor=0.0)
    decisions = {key: status for key, status, _ in summary["decisions"]}
    assert decisions == {"prior": "ABSTAINED", "b": "ABSTAINED", "c": "ABSTAINED"}
    assert summary["same_kickoff_fixtures"] == 2


def mmb_fixture(key, kickoff, won):
    return {
        "kickoff": kickoff,
        "fixture_key": key,
        "competition": "39",
        "season": 2025,
        "candidates": [
            {"market": "match_result", "selection": "home_win", "line": None, "probability": 0.6}
        ],
        "outcome": {("match_result", "home_win", None): won},
        "primary": None,
    }


def _training_rows(count=120):
    rows = []
    teams = ["A", "B", "C", "D"]
    for index in range(count):
        home = teams[index % 4]
        away = teams[(index + 1) % 4]
        rows.append(
            _row(
                index,
                home=home,
                away=away,
                kickoff=f"2025-{1 + index // 28:02d}-{1 + index % 28:02d}T15:00:00+00:00",
                home_goals=(index % 3),
                away_goals=((index + 1) % 2),
            )
        )
    return rows


def test_walk_forward_never_trains_at_or_after_the_fold_boundary(monkeypatch):
    rows = _training_rows()
    monkeypatch.setattr(wfb.vr, "load_rows", lambda sport, cutoff: rows)
    monkeypatch.setattr(wfb.vr, "load_raw_rows", lambda sport, cutoff: {})
    report = wfb.walk_forward(
        "football", cutoff="2026-01-01", folds=3, eval_fraction=0.3, settings=SPEED
    )
    assert report["status"] == "EVALUATED"
    assert report["folds"]
    assert all(fold.get("leak_free", True) for fold in report["folds"])


def test_aet_pen_regulation_targets_are_explicit_or_unavailable():
    base = _row(1, status="PEN", home_goals=2, away_goals=1)
    raw = {
        "goals": {"home": 2, "away": 1},
        "score": {
            "fulltime": {"home": 1, "away": 1},
            "penalty": {"home": 4, "away": 3},
        },
    }
    targets = historical_target_policy.build_targets(base, "football", raw)
    assert targets["match_result"] == "draw"
    assert targets["double_chance"]["home_or_draw"] is True
    assert targets["total_goals"] == 3
    assert targets["full_time_result"] == "home_win"

    missing = historical_target_policy.build_targets(base, "football", {"goals": {"home": 2, "away": 1}})
    assert missing["match_result"] is None
    assert missing["target_status"] == "REGULATION_UNAVAILABLE"
    assert missing["total_goals"] == 3


def test_penalty_shootout_goals_never_enter_full_match_targets():
    base = _row(1, status="PEN", home_goals=1, away_goals=1)
    raw = {
        "goals": {"home": 1, "away": 1},
        "score": {
            "fulltime": {"home": 1, "away": 1},
            "penalty": {"home": 5, "away": 4},
        },
    }
    targets = historical_target_policy.build_targets(base, "football", raw)
    assert targets["full_home_score"] == 1
    assert targets["full_away_score"] == 1
    assert targets["total_goals"] == 2
    assert targets["penalty_shootout"] == (5, 4)


def test_targets_and_market_settlement_agree():
    raw = {
        "goals": {"home": 2, "away": 1},
        "score": {"fulltime": {"home": 1, "away": 1}, "penalty": {"home": 4, "away": 3}},
    }
    row = _row(1, status="PEN", home_goals=2, away_goals=1)
    targets = historical_target_policy.build_targets(row, "football", raw)
    graded = mmb.graded_for_fixture(2, 1, (targets["regulation_home_score"], targets["regulation_away_score"]))
    assert mmb.settle("match_result", targets["match_result"], None, graded) is True
    assert mmb.settle("double_chance", "home_or_draw", None, graded) is True
    assert mmb.settle("over_under", "over", 2.5, graded) is True
    assert mmb.settle("btts", "yes", None, graded) is True


def test_basketball_target_semantics_include_overtime_only():
    row = {
        "game_id": 1,
        "source": "synthetic",
        "league_id": 12,
        "season": 2025,
        "game_date": "2025-01-01T00:00:00+00:00",
        "status_short": "AOT",
        "home_team": "Home",
        "away_team": "Away",
        "home_points": 110,
        "away_points": 105,
    }
    targets = historical_target_policy.build_targets(row, "basketball")
    assert targets["moneyline"] == "home_win"
    assert targets["total_points"] == 215
    assert targets["overtime"] is True


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "milestone2.db"))
    monkeypatch.setattr(config, "NEON_DATABASE_URL", None)
    storage.init_db()
    lifecycle_storage.ensure_schema()
    yield


def _ledger_record(key="fixture-1", market="match_result", status="SETTLED", won=True, run="run-1"):
    return {
        "simulation_run_id": run,
        "logical_fixture_key": key,
        "sport": "football",
        "competition": "39",
        "kickoff_at": "2025-01-01T15:00:00+00:00",
        "decision_timestamp": "2025-01-01T15:00:00+00:00",
        "fold_id": 1,
        "training_cutoff": "2025-01-01T15:00:00+00:00",
        "market": market,
        "selection": "home_win",
        "line": None,
        "probabilities": {"home_win": 0.6},
        "actual_outcome": {"won": won},
        "settlement_status": status,
    }


def test_historical_simulations_persist_separately_from_live_grading(temp_db):
    historical_simulation_ledger.persist_records([_ledger_record()])
    conn, db_type = storage._connect()
    try:
        live = conn.execute("SELECT COUNT(*) FROM prediction_grading_ledger").fetchone()[0]
        simulation = conn.execute(
            "SELECT COUNT(*) FROM historical_simulation_ledger"
        ).fetchone()[0]
    finally:
        conn.close()
    assert live == 0
    assert simulation == 1


def test_simulation_retries_are_idempotent(temp_db):
    first = historical_simulation_ledger.persist_records([_ledger_record()])
    second = historical_simulation_ledger.persist_records([_ledger_record()])
    rows = historical_simulation_ledger.get_records("run-1")
    assert first == {"submitted": 1, "inserted": 1, "existing": 0}
    assert second == {"submitted": 1, "inserted": 0, "existing": 1}
    assert len(rows) == 1


def test_fixture_records_reconcile_with_aggregate_report(temp_db):
    historical_simulation_ledger.persist_records(
        [
            _ledger_record(key="fixture-1", market="match_result", won=True),
            _ledger_record(key="fixture-2", market="match_result", won=False),
            _ledger_record(key="fixture-3", market="selector", status="ABSTAINED"),
        ]
    )
    report = historical_simulation_ledger.aggregate_report("run-1")
    assert report["records"] == 3
    assert report["fixtures"] == 3
    assert report["by_market"]["match_result"]["settled"] == 2
    assert report["by_market"]["match_result"]["accuracy"] == 0.5
    assert report["by_market"]["selector"]["abstained"] == 1


def test_incumbent_and_candidate_share_every_scored_fixture():
    records = [
        {
            "outcome": "home",
            "candidate": {"home": 0.6, "draw": 0.2, "away": 0.2},
            "incumbent": {"home": 0.5, "draw": 0.3, "away": 0.2},
        },
        {
            "outcome": "away",
            "candidate": {"home": 0.3, "draw": 0.2, "away": 0.5},
            "incumbent": {"home": 0.4, "draw": 0.3, "away": 0.3},
        },
    ]
    report = candidate_comparison.summarise(records)
    assert report["candidate"]["evaluated"] == 2
    assert report["incumbent"]["evaluated"] == 2
    assert report["candidate"]["samples"] == 2
    assert report["incumbent"]["samples"] == 2
    assert report["paired"]["pairs"] == 2


def test_candidate_and_incumbent_are_reported_on_the_same_fixture_population(monkeypatch):
    fake_multi = {
        "status": "EVALUATED",
        "selector": {"selected": 2, "abstained": 0, "accuracy": 0.5},
        "by_market": {"match_result": {"samples": 2}},
        "evaluated_fixtures": 2,
        "folds": [{"fold": 1, "status": "EVALUATED", "evaluated": 2}],
        "folds_requested": 1,
        "rows_read": 2,
        "settled_rows": 2,
        "dataset_rows": 2,
        "uncertainty": {},
    }
    fake_incumbent = {
        "pooled": {"fixtures": 2, "candidate": {"samples": 2}, "incumbent": {"samples": 2}}
    }
    monkeypatch.setattr(
        historical_evaluation.multi_market_backtest,
        "walk_forward_markets",
        lambda *args, **kwargs: dict(fake_multi),
    )
    monkeypatch.setattr(
        historical_evaluation.walk_forward_backtest,
        "walk_forward",
        lambda *args, **kwargs: {"status": "INSUFFICIENT_DATA"},
    )
    monkeypatch.setattr(
        historical_evaluation.candidate_comparison,
        "compare",
        lambda *args, **kwargs: fake_incumbent,
    )
    report = historical_evaluation.evaluate_football("2026-01-01")
    assert report["incumbent_vs_candidate"]["fixtures"] == 2
    assert report["samples"]["evaluated_fixtures"] == 2


def test_multi_market_decisions_are_fixture_level_and_reproducible(monkeypatch):
    rows = _training_rows(120)
    monkeypatch.setattr(mmb.vr, "load_rows", lambda sport, cutoff: rows)
    monkeypatch.setattr(mmb.vr, "load_raw_rows", lambda sport, cutoff: {})
    report = mmb.walk_forward_markets(
        "football",
        cutoff="2026-01-01",
        folds=2,
        eval_fraction=0.2,
        settings=SPEED,
        min_samples=1,
        include_decision_records=True,
    )
    records = report.get("decision_records") or []
    assert records
    assert all(record.get("logical_fixture_key") for record in records)
    assert all(record.get("market") for record in records)
    assert all(record.get("settlement_status") for record in records)
    assert report["target_policy_version"] == historical_target_policy.TARGET_POLICY_VERSION


def test_basketball_path_returns_fixture_level_decision_records(monkeypatch):
    monkeypatch.setattr(
        historical_evaluation.walk_forward_backtest,
        "walk_forward",
        lambda *args, **kwargs: {
            "status": "EVALUATED",
            "rows_read": 1,
            "settled_rows": 1,
            "dataset_rows": 1,
            "candidate": {"samples": 1, "accuracy": 1.0},
            "by_competition": {},
        },
    )
    monkeypatch.setattr(
        historical_evaluation.candidate_comparison,
        "compare",
        lambda *args, **kwargs: {
            "pooled": {"fixtures": 1},
            "records": [
                {
                    "fixture_key": "basketball|12|2025-01-01T00:00:00+00:00|a|b",
                    "kickoff": "2025-01-01T00:00:00+00:00",
                    "competition": "12",
                    "season": 2025,
                    "outcome": "home",
                    "candidate": {"home": 0.7, "away": 0.3},
                }
            ],
        },
    )
    report = historical_evaluation.evaluate_basketball(
        "2026-01-01", include_decision_records=True
    )
    assert report["status"] == "INSUFFICIENT_DATA"  # below the 300-game minimum
    assert report["decision_records"][0]["market"] == "moneyline"
    assert report["decision_records"][0]["selection"] == "home"
    assert report["decision_records"][0]["settlement_status"] == "SETTLED"


def test_no_selected_decision_is_reported_as_insufficient(monkeypatch):
    monkeypatch.setattr(
        historical_evaluation.multi_market_backtest,
        "walk_forward_markets",
        lambda *args, **kwargs: {
            "status": "EVALUATED",
            "selector": {"selected": 0, "abstained": 5},
            "by_market": {},
            "folds": [],
            "folds_requested": 1,
        },
    )
    monkeypatch.setattr(
        historical_evaluation.walk_forward_backtest,
        "walk_forward",
        lambda *args, **kwargs: {"status": "INSUFFICIENT_DATA"},
    )
    monkeypatch.setattr(
        historical_evaluation.candidate_comparison,
        "compare",
        lambda *args, **kwargs: {"status": "INSUFFICIENT_DATA"},
    )
    report = historical_evaluation.evaluate_football("2026-01-01")
    assert report["status"] == "INSUFFICIENT_DATA"
    assert "selector made no selected decision" in report["insufficient_reasons"]


def test_ledger_rejects_changed_material_fields(temp_db):
    base = _ledger_record()
    base["model_version"] = "model-v1"
    base["feature_version"] = "feature-v1"
    base["source_provenance"] = {"model_family": "production"}
    base["record_key"] = historical_simulation_ledger.record_key(base)
    historical_simulation_ledger.persist_records([base])

    variants = [
        ("probabilities", {"home_win": 0.9}),
        ("actual_outcome", {"won": False}),
        ("model_version", "model-v2"),
        ("feature_version", "feature-v2"),
        ("source_provenance", {"model_family": "candidate_training"}),
        ("training_cutoff", "2025-01-02T15:00:00+00:00"),
        ("market", "over_under"),
        ("selection", "away_win"),
        ("line", 2.5),
        ("settlement_status", "LOST"),
    ]
    for field, value in variants:
        changed = dict(base)
        changed[field] = value
        # Keep record key stable for market/selection/line changes by overriding record_key? record_key includes market/selection/line, so those changes create a new key and would insert. To force a conflict, set record_key to base's key.
        if field in ("market", "selection", "line"):
            continue
        with pytest.raises(historical_simulation_ledger.HistoricalSimulationConflict):
            historical_simulation_ledger.persist_records([changed])


def test_ledger_created_at_difference_alone_is_not_a_conflict(temp_db):
    first = _ledger_record()
    second = _ledger_record()
    second["created_at"] = "2099-01-01T00:00:00+00:00"
    historical_simulation_ledger.persist_records([first])
    result = historical_simulation_ledger.persist_records([second])
    assert result == {"submitted": 1, "inserted": 0, "existing": 1}


def test_ledger_concurrent_conflicting_record_raises(temp_db):
    historical_simulation_ledger.persist_records([_ledger_record()])
    conflicting = _ledger_record()
    conflicting["probabilities"] = {"home_win": 0.1}
    conflicting["record_key"] = historical_simulation_ledger.record_key(conflicting)
    # Force same key as the stored row by monkeypatching? record_key includes run/fixture/market/selection/line/decision; probabilities not included, so keys already match.
    with pytest.raises(historical_simulation_ledger.HistoricalSimulationConflict):
        historical_simulation_ledger.persist_records([conflicting])


def test_ledger_record_matches_detects_all_material_fields():
    base = _ledger_record()
    base["model_version"] = "model-v1"
    base["feature_version"] = "feature-v1"
    base["source_provenance"] = {"model_family": "production"}
    base["record_key"] = historical_simulation_ledger.record_key(base)
    normalised = historical_simulation_ledger._normalise(base)
    base = normalised
    # Simulate a persisted row using the same material values.
    row = {
        "record_key": normalised["record_key"],
        "simulation_run_id": base["simulation_run_id"],
        "logical_fixture_key": base["logical_fixture_key"],
        "sport": base["sport"],
        "competition": base["competition"],
        "season": None if base.get("season") is None else str(base.get("season")),
        "kickoff_at": base["kickoff_at"],
        "decision_timestamp": base["decision_timestamp"],
        "fold_id": base["fold_id"],
        "training_cutoff": base["training_cutoff"],
        "model_version": base["model_version"],
        "feature_version": base["feature_version"],
        "settlement_policy_version": base.get("settlement_policy_version", historical_simulation_ledger.SETTLEMENT_POLICY_VERSION),
        "evaluator_version": normalised["evaluator_version"],
        "prediction_kind": normalised["prediction_kind"],
        "market": base["market"],
        "selection": base["selection"],
        "line": base["line"],
        "probabilities_json": historical_simulation_ledger._json(base["probabilities"]),
        "actual_outcome_json": historical_simulation_ledger._json(base["actual_outcome"]),
        "settlement_status": base["settlement_status"],
        "exclusion_reason": base.get("exclusion_reason"),
        "abstention_reason": base.get("abstention_reason"),
        "source_provenance_json": historical_simulation_ledger._json(base["source_provenance"]),
    }
    assert historical_simulation_ledger._record_matches(base, row) is True

    for field, value in [
        ("probabilities", {"home_win": 0.9}),
        ("actual_outcome", {"won": False}),
        ("model_version", "model-v2"),
        ("feature_version", "feature-v2"),
        ("source_provenance", {"model_family": "candidate_training"}),
        ("training_cutoff", "2025-01-02T15:00:00+00:00"),
        ("market", "over_under"),
        ("selection", "away_win"),
        ("line", 2.5),
        ("settlement_status", "LOST"),
    ]:
        changed = dict(base)
        changed[field] = value
        assert historical_simulation_ledger._record_matches(changed, row) is False


def test_ledger_rejects_changed_material_payload_under_existing_identity(temp_db):
    base = _ledger_record()
    base["model_version"] = "model-v1"
    base["feature_version"] = "feature-v1"
    base["source_provenance"] = {"model_family": "production"}
    base["exclusion_reason"] = "none"
    base["abstention_reason"] = "none"
    base["season"] = "2025"
    base["record_key"] = historical_simulation_ledger.record_key(base)
    historical_simulation_ledger.persist_records([base])

    variants = [
        ("sport", "basketball"),
        ("competition", "40"),
        ("season", "2026"),
        ("kickoff_at", "2025-01-02T15:00:00+00:00"),
        ("decision_timestamp", "2025-01-02T15:00:00+00:00"),
        ("fold_id", 2),
        ("training_cutoff", "2025-01-02T15:00:00+00:00"),
        ("model_version", "model-v2"),
        ("feature_version", "feature-v2"),
        ("settlement_policy_version", "other-policy"),
        ("evaluator_version", "other-evaluator"),
        ("prediction_kind", "OTHER"),
        ("settlement_status", "LOST"),
        ("exclusion_reason", "changed"),
        ("abstention_reason", "changed"),
        ("probabilities", {"home_win": 0.9}),
        ("actual_outcome", {"won": False}),
        ("source_provenance", {"model_family": "candidate_training"}),
    ]
    for field, value in variants:
        changed = dict(base)
        changed[field] = value
        changed["record_key"] = base["record_key"]
        with pytest.raises(historical_simulation_ledger.HistoricalSimulationConflict):
            historical_simulation_ledger.persist_records([changed])


def test_ledger_market_selection_line_identity_creates_distinct_rows(temp_db):
    base = _ledger_record()
    base["model_version"] = "model-v1"
    base["feature_version"] = "feature-v1"
    base["source_provenance"] = {"model_family": "production"}
    base["record_key"] = historical_simulation_ledger.record_key(base)
    historical_simulation_ledger.persist_records([base])

    for field, value in [
        ("market", "over_under"),
        ("selection", "away_win"),
        ("line", 2.5),
    ]:
        changed = dict(base)
        changed[field] = value
        changed["record_key"] = historical_simulation_ledger.record_key(changed)
        result = historical_simulation_ledger.persist_records([changed])
        assert result["inserted"] == 1

    rows = historical_simulation_ledger.get_records("run-1")
    assert len(rows) == 4


def test_get_records_before_bound_is_strict(temp_db):
    early = _ledger_record(key="early")
    early["kickoff_at"] = "2025-01-01T10:00:00+00:00"
    early["decision_timestamp"] = "2025-01-01T10:00:00+00:00"
    early["training_cutoff"] = "2025-01-01T10:00:00+00:00"
    early["record_key"] = historical_simulation_ledger.record_key(early)

    late = _ledger_record(key="late")
    late["kickoff_at"] = "2025-01-01T16:00:00+00:00"
    late["decision_timestamp"] = "2025-01-01T16:00:00+00:00"
    late["training_cutoff"] = "2025-01-01T16:00:00+00:00"
    late["record_key"] = historical_simulation_ledger.record_key(late)

    historical_simulation_ledger.persist_records([early, late])
    rows = historical_simulation_ledger.get_records(
        "run-1", before="2025-01-01T15:00:00+00:00"
    )
    assert {row["logical_fixture_key"] for row in rows} == {"early"}


def test_load_historical_simulation_evidence_forwards_before_for_run_id(temp_db, monkeypatch):
    calls = []

    def fake_get_records(*args, **kwargs):
        calls.append((args, dict(kwargs)))
        return []

    monkeypatch.setattr(historical_simulation_ledger, "get_records", fake_get_records)

    market_intelligence.load_historical_simulation_evidence(
        simulation_run_id="run-1",
        before="2025-01-01T15:00:00+00:00",
    )

    assert calls
    _args, kwargs = calls[-1]
    assert kwargs.get("before") == "2025-01-01T15:00:00+00:00"


def test_load_historical_simulation_evidence_forwards_before_for_sport(temp_db, monkeypatch):
    calls = []

    def fake_get_records(*args, **kwargs):
        calls.append((args, dict(kwargs)))
        return []

    monkeypatch.setattr(historical_simulation_ledger, "get_records", fake_get_records)

    market_intelligence.load_historical_simulation_evidence(
        sport="football",
        before="2025-01-01T15:00:00+00:00",
    )

    assert calls
    _args, kwargs = calls[-1]
    assert kwargs.get("before") == "2025-01-01T15:00:00+00:00"


def test_load_historical_simulation_evidence_forwards_competition_and_limit(temp_db, monkeypatch):
    calls = []

    def fake_get_records(*args, **kwargs):
        calls.append((args, dict(kwargs)))
        return []

    monkeypatch.setattr(historical_simulation_ledger, "get_records", fake_get_records)

    market_intelligence.load_historical_simulation_evidence(
        sport="football",
        before="2025-01-01T15:00:00+00:00",
        competition="39",
        limit=3,
    )

    assert calls
    _args, kwargs = calls[-1]
    assert kwargs.get("competition") == "39"
    assert kwargs.get("limit") == 3


def test_get_records_before_excludes_exact_cutoff(temp_db):
    early = _ledger_record(key="early")
    early["decision_timestamp"] = "2025-01-01T14:59:00+00:00"
    early["record_key"] = historical_simulation_ledger.record_key(early)

    exact = _ledger_record(key="exact")
    exact["decision_timestamp"] = "2025-01-01T15:00:00+00:00"
    exact["record_key"] = historical_simulation_ledger.record_key(exact)

    historical_simulation_ledger.persist_records([early, exact])

    rows = historical_simulation_ledger.get_records(
        "run-1", before="2025-01-01T15:00:00+00:00"
    )
    assert {row["logical_fixture_key"] for row in rows} == {"early"}


def test_get_records_competition_and_limit_do_not_bypass_cutoff(temp_db):
    early = _ledger_record(key="early")
    early["decision_timestamp"] = "2025-01-01T10:00:00+00:00"
    early["competition"] = "39"
    early["record_key"] = historical_simulation_ledger.record_key(early)

    late = _ledger_record(key="late")
    late["decision_timestamp"] = "2025-01-01T16:00:00+00:00"
    late["competition"] = "39"
    late["record_key"] = historical_simulation_ledger.record_key(late)

    historical_simulation_ledger.persist_records([early, late])

    rows = historical_simulation_ledger.get_records(
        sport="football",
        before="2025-01-01T15:00:00+00:00",
        competition="39",
        limit=10,
    )
    assert {row["logical_fixture_key"] for row in rows} == {"early"}


def test_get_records_applies_before_in_sql(temp_db, monkeypatch):
    import storage

    historical_simulation_ledger.get_records()

    real_connect = storage._connect
    captured = {}

    class CursorWrapper:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            captured["sql"] = sql
            captured["params"] = params
            return self._inner.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    def connect_wrapper():
        real_conn, real_db_type = real_connect()
        class ConnectionWrapper:
            def cursor(self):
                return CursorWrapper(real_conn.cursor())

            def close(self):
                real_conn.close()
        return ConnectionWrapper(), real_db_type

    monkeypatch.setattr(storage, "_connect", connect_wrapper)

    before = "2025-01-01T15:00:00+00:00"
    historical_simulation_ledger.get_records(
        sport="football",
        before=before,
        competition="39",
        limit=2,
    )

    assert "decision_timestamp <" in captured["sql"]
    assert before in captured["params"]
    assert "competition = ?" in captured["sql"] or "competition = %s" in captured["sql"]
    assert "LIMIT 2" in captured["sql"]
