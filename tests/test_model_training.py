"""Underlying-model training: frozen data, out-of-time gating, safe promotion."""

import datetime as _dt
import json

import pytest

import historical_target_policy
import model_activation
import model_training as mt

SPEED = {"min_train_samples": 20, "min_eval_samples": 10, "iterations": 25}

# A promotion needs the production validation minimum (300 samples), so a corpus
# that is used for a status change must produce more than that in one
# chronological validation period. 2600 rows give 390 validation and 390 holdout
# rows at the default 70/15/15 split; basketball drops tie games, so the corpus
# needs the extra headroom. All rows start well before 2026-01-01.
_CORPUS_START = _dt.date(2015, 1, 1)
_PROMOTION_CORPUS = 2600


@pytest.fixture(autouse=True)
def fresh_historical_source(monkeypatch, request):
    """The freshness gate reads current history; keep the suite offline.

    Each test trains from an in-memory corpus, so a rebuild at the candidate's
    cutoff must see that same corpus. The tests that exercise the real database
    loader opt out by name and seed the isolated test database themselves.
    """
    if "database" in request.node.name:
        return

    def load(sport, cutoff):
        if sport == "basketball":
            return _basketball_rows(games=_PROMOTION_CORPUS)
        return _football_rows()

    monkeypatch.setattr(mt, "load_rows", load)


def _football_rows(days=_PROMOTION_CORPUS):
    """Synthetic league with a real attacking *and* defensive ordering.

    Goals are generated from per-team attack and defence factors, so a fit that
    simply reproduces league averages cannot pass the ordering assertions. The
    default corpus is large enough for a production promotion; ``days`` is small
    where a test needs thin evidence.
    """
    teams = ["Strong", "Good", "Mid", "Weak"]
    attack = {"Strong": 1.8, "Good": 1.3, "Mid": 1.0, "Weak": 0.6}
    defence = {"Strong": 0.7, "Good": 0.9, "Mid": 1.0, "Weak": 1.4}
    rows = []
    for day in range(days):
        home = teams[day % len(teams)]
        away = teams[(day + 1 + (day % 2)) % len(teams)]
        if home == away:
            away = teams[(teams.index(away) + 1) % len(teams)]
        home_goals = max(int(round(1.3 * attack[home] * defence[away] * 1.15)), 0)
        away_goals = max(int(round(1.3 * attack[away] * defence[home] * 0.90)), 0)
        kickoff = _CORPUS_START + _dt.timedelta(days=day)
        rows.append(
            {
                "fixture_id": day,
                "source": "synthetic",
                "league_id": 39,
                "season": 2026,
                "kickoff_at": f"{kickoff.isoformat()}T15:00:00+00:00",
                "status_short": "FT",
                "home_team": home,
                "away_team": away,
                # A football training row needs verified canonical identities.
                "canonical_home_id": home,
                "canonical_away_id": away,
                "home_goals": home_goals,
                "away_goals": away_goals,
            }
        )
    return rows


def _basketball_rows(games=60):
    rows = []
    for day in range(games):
        home = "Home" if day % 2 == 0 else "Away"
        away = "Away" if day % 2 == 0 else "Home"
        date = _CORPUS_START + _dt.timedelta(days=day)
        rows.append(
            {
                "game_id": day,
                "source": "synthetic",
                "league_id": 12,
                "season": 2026,
                "game_date": date.isoformat(),
                "status_short": "FT",
                "home_team": home,
                "away_team": away,
                "home_team_id": home,
                "away_team_id": away,
                "canonical_home_id": home,
                "canonical_away_id": away,
                "home_points": 118 if home == "Home" else 104,
                "away_points": 104 if home == "Home" else 118,
                "season_type": "regular_season",
            }
        )
    return rows


def test_dataset_is_point_in_time_and_deduplicated():
    rows = _football_rows()
    cutoff = rows[40]["kickoff_at"]
    dataset = mt.build_dataset("football", rows, cutoff)
    assert dataset["row_count"] == 40
    assert all(row["kickoff"] < cutoff for row in dataset["rows"])
    assert dataset["rejected"]["at_or_after_cutoff"] == len(rows) - 40
    assert dataset["fingerprint"] == mt.build_dataset("football", rows, cutoff)["fingerprint"]

    incomplete = [dict(rows[0], home_goals=None)]
    built = mt.build_dataset("football", incomplete, cutoff)
    assert built["row_count"] == 0
    assert built["rejected"]["incomplete"] == 1


def test_chronological_split_never_mixes_periods():
    dataset = mt.build_dataset("football", _football_rows(), "2026-01-01")
    split = mt.chronological_split(dataset, SPEED)
    boundaries = [row["kickoff"] for row in split["train"]]
    assert boundaries == sorted(boundaries)
    assert max(split["train"], key=lambda r: r["kickoff"])["kickoff"] <= min(
        split["validation"], key=lambda r: r["kickoff"]
    )["kickoff"]
    assert max(split["validation"], key=lambda r: r["kickoff"])["kickoff"] <= min(
        split["holdout"], key=lambda r: r["kickoff"]
    )["kickoff"]


def test_football_fit_learns_strength_and_home_advantage():
    dataset = mt.build_dataset("football", _football_rows(), "2026-01-01")
    params = mt.fit_football_model(dataset["rows"], SPEED)
    assert params["attack"]["Strong"] > params["attack"]["Weak"]
    assert params["defence"]["Weak"] > params["defence"]["Strong"]
    assert params["league_home_goals"] > 0 and params["league_away_goals"] > 0
    prediction = mt.predict(params, "football", "Strong", "Weak")
    assert prediction is not None
    assert prediction["home_win"] > prediction["away_win"]
    assert abs(sum(prediction[k] for k in ("home_win", "draw", "away_win")) - 1.0) < 1e-9
    # An unseen team is refused, never given a fabricated default strength.
    assert mt.predict(params, "football", "Unknown", "Weak") is None


def test_basketball_fit_learns_ratings_and_margin_spread():
    dataset = mt.build_dataset("basketball", _basketball_rows(), "2026-01-01")
    params = mt.fit_basketball_model(dataset["rows"], SPEED)
    prediction = mt.predict(params, "basketball", "Home", "Away")
    assert prediction is not None
    assert prediction["home_win"] > 0.5
    assert prediction["expected_margin"] > 0
    assert params["margin_std_dev"] > 0


def test_evaluation_reports_honest_metrics():
    dataset = mt.build_dataset("football", _football_rows(), "2026-01-01")
    split = mt.chronological_split(dataset, SPEED)
    params = mt.fit_football_model(split["train"], SPEED)
    metrics = mt.evaluate_model(params, "football", split["validation"])
    assert metrics["samples"] > 0
    assert 0.0 <= metrics["accuracy"] <= 1.0
    assert metrics["log_loss"] > 0
    assert metrics["brier"] >= 0
    # A team with no training history cannot be scored and is counted, not guessed.
    metrics_unseen = mt.evaluate_model(
        params,
        "football",
        [
            {
                "home": "Zero",
                "away": "One",
                "canonical_home_id": "Zero",
                "canonical_away_id": "One",
                "home_score": 1,
                "away_score": 0,
                "league_id": 39,
            }
        ],
    )
    assert metrics_unseen["samples"] == 0
    assert metrics_unseen["skipped_unseen_teams"] == 1
    assert metrics_unseen["accuracy"] is None
    # A row without canonical identities is excluded before prediction.
    metrics_ineligible = mt.evaluate_model(
        params,
        "football",
        [{"home": "Zero", "away": "One", "home_score": 1, "away_score": 0}],
    )
    assert metrics_ineligible["samples"] == 0
    assert metrics_ineligible["excluded_ineligible_identity"] == 1


def _competition_block(samples, log_loss, accuracy=0.5, league="39"):
    return {league: {"samples": samples, "log_loss": log_loss, "accuracy": accuracy}}


def test_promotion_gate_requires_evidence_and_no_regression():
    small = {"samples": 5, "log_loss": 0.5, "by_competition": _competition_block(5, 0.5)}
    assert mt.compare_candidate(small, None, SPEED)["decision"] == "insufficient_evidence"

    # A missing incumbent is not a comparison, and an unscored incumbent cannot
    # prove improvement: neither may authorise promotion.
    scored = {"samples": 100, "log_loss": 0.5, "by_competition": _competition_block(100, 0.5)}
    no_incumbent = mt.compare_candidate(scored, None, SPEED)
    assert no_incumbent["promote"] is False
    assert no_incumbent["decision"] == "no_incumbent"
    unscored = mt.compare_candidate(
        scored, {"samples": 100, "by_competition": _competition_block(100, 0.5)}, SPEED
    )
    assert unscored["promote"] is False
    assert unscored["decision"] == "incumbent_unscored"

    candidate = {"samples": 100, "log_loss": 0.9, "by_competition": _competition_block(100, 0.9)}
    incumbent = {"samples": 100, "log_loss": 0.8, "by_competition": _competition_block(100, 0.8)}
    decision = mt.compare_candidate(candidate, incumbent, SPEED)
    assert decision["promote"] is False
    assert decision["decision"] == "retain_incumbent"

    better = {"samples": 100, "log_loss": 0.7, "by_competition": _competition_block(100, 0.7)}
    assert mt.compare_candidate(better, incumbent, SPEED)["promote"] is True

    # A competition regression is not hidden by a better aggregate.
    candidate_comp = {
        "samples": 100,
        "log_loss": 0.7,
        "by_competition": {"140": {"samples": 40, "log_loss": 1.01, "accuracy": 0.4}},
    }
    incumbent_comp = {
        "samples": 100,
        "log_loss": 0.8,
        "by_competition": {"140": {"samples": 40, "log_loss": 0.9, "accuracy": 0.5}},
    }
    blocked = mt.compare_candidate(candidate_comp, incumbent_comp, SPEED)
    assert blocked["promote"] is False
    assert any("140" in reason for reason in blocked["reasons"])


def test_training_promotion_and_rollback_are_versioned_and_reversible():
    football = mt.build_dataset("football", _football_rows(), "2026-01-01")
    first = mt.train_candidate("football", football, settings=SPEED)
    assert first["status"] == "trained"
    assert first["candidate"]["status"] == "candidate"
    assert first["promotion_applied"] is False

    promoted = mt.establish_baseline(first["version"], reason="test baseline")
    assert promoted["promoted"] == first["version"]
    assert mt.active_artifact("football")["version"] == first["version"]

    # A second, deliberately different artefact (new cutoff/fingerprint).
    second_dataset = mt.build_dataset("football", _football_rows(), "2026-01-02")
    second = mt.train_candidate(
        "football",
        second_dataset,
        settings=SPEED,
        incumbent=mt.active_artifact("football"),
    )
    assert second["version"] != first["version"]
    mt.promote(second["version"])
    assert mt.active_artifact("football")["version"] == second["version"]

    rollback = mt.rollback("football", "candidate degraded", expected_active_version=second["version"])
    assert rollback["restored"] == first["version"]
    assert mt.active_artifact("football")["version"] == first["version"]

    with pytest.raises(mt.TrainingError, match="changed"):
        mt.rollback("football", "stale expectation", expected_active_version=second["version"])


def test_promotion_and_rollback_append_activation_history():
    football = mt.build_dataset("football", _football_rows(), "2026-01-01")
    first = mt.train_candidate("football", football, settings=SPEED)
    promoted_first = mt.establish_baseline(first["version"], reason="test baseline")
    first_start = promoted_first["promoted_at"]
    assert first_start is not None

    second_dataset = mt.build_dataset("football", _football_rows(), "2026-01-02")
    second = mt.train_candidate(
        "football",
        second_dataset,
        settings=SPEED,
        incumbent=mt.active_artifact("football"),
    )
    promoted_second = mt.promote(second["version"])

    first_intervals = model_activation.list_activations(
        sport="football", version=first["version"]
    )
    assert len(first_intervals) == 1
    # Replacement closes the interval but never rewrites when it started.
    assert first_intervals[0]["activated_at"] == first_start
    assert first_intervals[0]["deactivated_at"] == promoted_second["promoted_at"]

    second_intervals = model_activation.list_activations(
        sport="football", version=second["version"]
    )
    assert len(second_intervals) == 1
    assert second_intervals[0]["activated_at"] == promoted_second["promoted_at"]
    assert second_intervals[0]["deactivated_at"] is None

    rollback = mt.rollback(
        "football", "candidate degraded", expected_active_version=second["version"]
    )
    second_after = model_activation.list_activations(
        sport="football", version=second["version"]
    )
    assert second_after[0]["deactivated_at"] == rollback["restored_at"]

    first_after = model_activation.list_activations(
        sport="football", version=first["version"]
    )
    assert first_after[0]["activated_at"] == first_start
    assert len(first_after) == 2
    assert first_after[-1]["activated_at"] == rollback["restored_at"]
    assert first_after[-1]["deactivated_at"] is None


def _two_promoted_candidates():
    """First model promoted, second trained and ready to replace it."""
    first = mt.train_candidate(
        "football", mt.build_dataset("football", _football_rows(), "2026-01-01"), settings=SPEED
    )
    mt.establish_baseline(first["version"], reason="test baseline")
    second = mt.train_candidate(
        "football",
        mt.build_dataset("football", _football_rows(), "2026-01-02"),
        settings=SPEED,
        incumbent=mt.active_artifact("football"),
    )
    return first, second


def test_activation_persistence_failure_aborts_promotion(monkeypatch):
    first, second = _two_promoted_candidates()

    def broken(*args, **kwargs):
        raise RuntimeError("activation store offline")

    monkeypatch.setattr(model_activation, "_insert_activation", broken)
    with pytest.raises(RuntimeError, match="activation store offline"):
        mt.promote(second["version"])

    # The failed promotion left no trace: the incumbent is still production and
    # its interval is still open, and the candidate is still a candidate.
    assert mt.active_artifact("football")["version"] == first["version"]
    assert mt.get_artifact(second["version"])["status"] == "candidate"
    intervals = model_activation.list_activations(
        sport="football", version=first["version"]
    )
    assert len(intervals) == 1
    assert intervals[0]["deactivated_at"] is None
    assert model_activation.list_activations(
        sport="football", version=second["version"]
    ) == []


def test_silently_lost_activation_write_aborts_promotion(monkeypatch):
    first, second = _two_promoted_candidates()

    # No exception, but nothing is written: the verification must catch it.
    monkeypatch.setattr(model_activation, "_insert_activation", lambda *a, **k: None)
    with pytest.raises(mt.TrainingError, match="activation history was not persisted"):
        mt.promote(second["version"])

    assert mt.active_artifact("football")["version"] == first["version"]
    assert mt.get_artifact(second["version"])["status"] == "candidate"
    intervals = model_activation.list_activations(
        sport="football", version=first["version"]
    )
    assert intervals[0]["deactivated_at"] is None


def test_deactivation_persistence_failure_aborts_promotion(monkeypatch):
    first, second = _two_promoted_candidates()

    monkeypatch.setattr(model_activation, "_close_open_interval", lambda *a, **k: 0)
    with pytest.raises(mt.TrainingError, match="could not be closed"):
        mt.promote(second["version"])

    assert mt.active_artifact("football")["version"] == first["version"]
    assert mt.get_artifact(second["version"])["status"] == "candidate"
    intervals = model_activation.list_activations(
        sport="football", version=first["version"]
    )
    assert len(intervals) == 1
    assert intervals[0]["deactivated_at"] is None


def test_activation_persistence_failure_aborts_rollback(monkeypatch):
    first, second = _two_promoted_candidates()
    second_promotion = mt.promote(second["version"])

    def broken(*args, **kwargs):
        raise RuntimeError("activation store offline")

    monkeypatch.setattr(model_activation, "_insert_activation", broken)
    with pytest.raises(RuntimeError, match="activation store offline"):
        mt.rollback(
            "football", "candidate degraded", expected_active_version=second["version"]
        )

    assert mt.active_artifact("football")["version"] == second["version"]
    assert mt.get_artifact(second["version"])["status"] == "active"
    assert mt.get_artifact(first["version"])["status"] == "retired"
    second_intervals = model_activation.list_activations(
        sport="football", version=second["version"]
    )
    assert len(second_intervals) == 1
    assert second_intervals[0]["activated_at"] == second_promotion["promoted_at"]
    assert second_intervals[0]["deactivated_at"] is None
    assert len(
        model_activation.list_activations(sport="football", version=first["version"])
    ) == 1


def test_deactivation_persistence_failure_aborts_rollback(monkeypatch):
    first, second = _two_promoted_candidates()
    mt.promote(second["version"])

    monkeypatch.setattr(model_activation, "_close_open_interval", lambda *a, **k: 0)
    with pytest.raises(mt.TrainingError, match="could not be closed"):
        mt.rollback(
            "football", "candidate degraded", expected_active_version=second["version"]
        )

    assert mt.active_artifact("football")["version"] == second["version"]
    assert mt.get_artifact(first["version"])["status"] == "retired"


def test_successful_promotion_and_rollback_keep_status_and_history_consistent():
    first, second = _two_promoted_candidates()
    second_promotion = mt.promote(second["version"])

    assert mt.active_artifact("football")["version"] == second["version"]
    assert mt.get_artifact(first["version"])["status"] == "retired"
    first_intervals = model_activation.list_activations(
        sport="football", version=first["version"]
    )
    assert first_intervals[0]["deactivated_at"] == second_promotion["promoted_at"]

    rollback = mt.rollback(
        "football", "candidate degraded", expected_active_version=second["version"]
    )
    assert mt.active_artifact("football")["version"] == first["version"]
    assert mt.get_artifact(second["version"])["status"] == "retired"

    reopened = model_activation.list_activations(
        sport="football", version=first["version"]
    )
    assert reopened[-1]["activated_at"] == rollback["restored_at"]
    assert reopened[-1]["deactivated_at"] is None
    assert (
        model_activation.list_activations(sport="football", version=second["version"])[0][
            "deactivated_at"
        ]
        == rollback["restored_at"]
    )


def test_postgres_promotion_without_activation_migration_fails_closed(
    disposable_postgres,
):
    """A PostgreSQL promotion cannot claim history its table cannot hold."""
    dataset = mt.build_dataset(
        "basketball", _basketball_rows(games=_PROMOTION_CORPUS), "2026-01-02"
    )
    baseline = mt.train_candidate("basketball", dataset, settings=SPEED)
    with pytest.raises(model_activation.ActivationHistoryUnavailable):
        mt.establish_baseline(baseline["version"], reason="postgres baseline")
    assert mt.get_artifact(baseline["version"])["status"] == "candidate"
    assert mt.active_artifact("basketball") is None


def _apply_activation_migration(dsn):
    """Apply the reviewed activation migration to the disposable PostgreSQL."""
    from pathlib import Path

    import psycopg

    path = (
        Path(__file__).resolve().parent.parent
        / "migrations"
        / "model_artifact_activations_postgres.sql"
    )
    with psycopg.connect(dsn, autocommit=True, connect_timeout=15) as conn:
        with conn.cursor() as cur:
            cur.execute(path.read_text(encoding="utf-8"))


def _postgres_state(dsn, sport="football"):
    """Read the committed statuses and activation rows from PostgreSQL."""
    import psycopg

    with psycopg.connect(dsn, autocommit=True, connect_timeout=15) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT version, status FROM model_artifacts WHERE sport = %s",
                (sport,),
            )
            statuses = dict(cur.fetchall())
            cur.execute(
                "SELECT version, activated_at, deactivated_at"
                " FROM model_artifact_activations WHERE sport = %s"
                " ORDER BY activated_at, version",
                (sport,),
            )
            history = cur.fetchall()
    return statuses, history


def _intervals(history, version):
    return [row for row in history if row[0] == version]


def test_postgres_promotion_writes_status_and_activation_history(
    disposable_postgres,
):
    _apply_activation_migration(disposable_postgres)
    first, second = _two_promoted_candidates()
    first_start = _intervals(_postgres_state(disposable_postgres)[1], first["version"])[0][1]

    promoted = mt.promote(second["version"])

    statuses, history = _postgres_state(disposable_postgres)
    assert statuses[first["version"]] == "retired"
    assert statuses[second["version"]] == "active"
    # The old interval keeps its start and closes at promotion time; the new
    # activation opens at the same instant. Registry and history agree.
    assert _intervals(history, first["version"]) == [
        (first["version"], first_start, promoted["promoted_at"])
    ]
    assert _intervals(history, second["version"]) == [
        (second["version"], promoted["promoted_at"], None)
    ]
    assert mt.active_artifact("football")["version"] == second["version"]


def test_postgres_promotion_activation_failure_rolls_back(
    disposable_postgres, monkeypatch
):
    _apply_activation_migration(disposable_postgres)
    first, second = _two_promoted_candidates()
    before = _postgres_state(disposable_postgres)

    def broken(*args, **kwargs):
        raise RuntimeError("activation store offline")

    monkeypatch.setattr(model_activation, "_insert_activation", broken)
    with pytest.raises(RuntimeError, match="activation store offline"):
        mt.promote(second["version"])

    after = _postgres_state(disposable_postgres)
    assert after == before
    assert after[0][first["version"]] == "active"
    assert after[0][second["version"]] == "candidate"
    assert _intervals(after[1], first["version"])[0][2] is None
    assert _intervals(after[1], second["version"]) == []


def test_postgres_promotion_deactivation_failure_rolls_back(
    disposable_postgres, monkeypatch
):
    _apply_activation_migration(disposable_postgres)
    first, second = _two_promoted_candidates()
    before = _postgres_state(disposable_postgres)

    monkeypatch.setattr(model_activation, "_close_open_interval", lambda *a, **k: 0)
    with pytest.raises(mt.TrainingError, match="could not be closed"):
        mt.promote(second["version"])

    after = _postgres_state(disposable_postgres)
    assert after == before
    assert after[0][first["version"]] == "active"
    assert after[0][second["version"]] == "candidate"
    assert _intervals(after[1], first["version"])[0][2] is None


def test_postgres_rollback_writes_status_and_activation_history(
    disposable_postgres,
):
    _apply_activation_migration(disposable_postgres)
    first, second = _two_promoted_candidates()
    first_start = _intervals(_postgres_state(disposable_postgres)[1], first["version"])[0][1]
    promoted = mt.promote(second["version"])

    rollback = mt.rollback(
        "football", "candidate degraded", expected_active_version=second["version"]
    )

    statuses, history = _postgres_state(disposable_postgres)
    assert statuses[first["version"]] == "active"
    assert statuses[second["version"]] == "retired"
    assert _intervals(history, second["version"]) == [
        (second["version"], promoted["promoted_at"], rollback["restored_at"])
    ]
    # The original activation start is never rewritten; a new interval records
    # the restoration.
    assert _intervals(history, first["version"]) == [
        (first["version"], first_start, promoted["promoted_at"]),
        (first["version"], rollback["restored_at"], None),
    ]
    assert mt.active_artifact("football")["version"] == first["version"]


def test_postgres_rollback_activation_failure_rolls_back(
    disposable_postgres, monkeypatch
):
    _apply_activation_migration(disposable_postgres)
    first, second = _two_promoted_candidates()
    mt.promote(second["version"])
    before = _postgres_state(disposable_postgres)

    def broken(*args, **kwargs):
        raise RuntimeError("activation store offline")

    monkeypatch.setattr(model_activation, "_insert_activation", broken)
    with pytest.raises(RuntimeError, match="activation store offline"):
        mt.rollback(
            "football", "candidate degraded", expected_active_version=second["version"]
        )

    after = _postgres_state(disposable_postgres)
    assert after == before
    assert after[0][second["version"]] == "active"
    assert after[0][first["version"]] == "retired"
    assert _intervals(after[1], second["version"])[0][2] is None
    assert len(_intervals(after[1], first["version"])) == 1


def test_postgres_rollback_deactivation_failure_rolls_back(
    disposable_postgres, monkeypatch
):
    _apply_activation_migration(disposable_postgres)
    first, second = _two_promoted_candidates()
    mt.promote(second["version"])
    before = _postgres_state(disposable_postgres)

    monkeypatch.setattr(model_activation, "_close_open_interval", lambda *a, **k: 0)
    with pytest.raises(mt.TrainingError, match="could not be closed"):
        mt.rollback(
            "football", "candidate degraded", expected_active_version=second["version"]
        )

    after = _postgres_state(disposable_postgres)
    assert after == before
    assert after[0][second["version"]] == "active"
    assert after[0][first["version"]] == "retired"
    assert _intervals(after[1], second["version"])[0][2] is None


def test_artifacts_without_activation_history_are_not_assumed_active():
    # No promotion has happened in this isolated database, so nothing may be
    # reported as having been active.
    assert model_activation.list_activations(sport="basketball") == []


def test_run_training_reports_insufficient_data_without_writing():
    rows = _football_rows(days=4)
    result = mt.run_training("football", "2026-01-01", rows=rows, settings=SPEED)
    assert result["status"] == "insufficient_training_data"
    assert result["decision"]["promote"] is False
    assert mt.active_artifact("football") is None


def test_basketball_run_training_end_to_end():
    # Selection is gated on the validation period alone, so the fixture has to
    # supply enough validation rows (min_eval_samples) independently of the
    # holdout rather than reaching the threshold only when the two are pooled.
    rows = _basketball_rows(games=140)
    settings = dict(SPEED, min_train_samples=20)
    result = mt.run_training(
        "basketball", "2026-01-01", rows=rows, settings=settings, promote_if_better=True
    )
    assert result["status"] == "trained"
    # With no incumbent there is nothing to have beaten, so nothing is promoted.
    assert result["decision"]["decision"] == "no_incumbent"
    assert result["decision"]["promote"] is False
    assert result["promotion_applied"] is False
    assert mt.active_artifact("basketball") is None
    candidate = mt.get_artifact(result["version"])
    assert candidate["status"] == "candidate"
    assert candidate["params"]["kind"] == "basketball_offence_defence"
    assert candidate["metrics"]["dataset_rows"] == len(rows)


def test_primary_pick_report_is_separate_per_sport_context_and_honest():
    dataset = mt.build_dataset("football", _football_rows(), "2026-01-01")
    split = mt.chronological_split(dataset, SPEED)
    params = mt.fit_football_model(split["train"], SPEED)
    rows = split["validation"]

    report = mt.primary_pick_report(params, "football", rows, min_samples=5)
    assert report["primary_market"] == "match_result_1x2"
    assert report["overall"]["samples"] == len(rows)
    assert report["overall"]["correct"] + report["overall"]["incorrect"] == len(rows)
    low, high = report["overall"]["accuracy_ci95"]
    assert 0.0 <= low <= high <= 1.0
    assert report["status"] in ("target_met", "target_not_met")

    # Too small a cohort can never be reported as meeting the target.
    small = mt.primary_pick_report(params, "football", rows[:3], min_samples=500)
    assert small["status"] == "insufficient_sample"
    assert small["target_met"] is False

    # PRE_MATCH and LIVE are reported separately, never pooled into one number.
    tagged = [dict(row, prediction_context="PRE_MATCH") for row in rows]
    tagged += [dict(row, prediction_context="LIVE") for row in rows[:2]]
    split_report = mt.primary_pick_report(params, "football", tagged, min_samples=5)
    assert set(split_report["by_context"]) == {"PRE_MATCH", "LIVE"}
    assert split_report["by_context"]["LIVE"]["samples"] == 2


# ------------------------------------------------- raw-score evidence (A)

_LOADER_SOURCE = "synthetic_loader"


def _seed_fixture(fixture_id, kickoff, home, away, home_goals, away_goals, status, raw):
    """Insert one completed fixture, with its provider payload, into the test DB."""
    conn, _db_type = mt._connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT OR REPLACE INTO historical_fixtures (fixture_id, source, league_id,"
            " season, kickoff_at, status_short, home_team_id, away_team_id,"
            " canonical_home_id, canonical_away_id, home_team, away_team,"
            " home_goals, away_goals, raw_json, fetched_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                fixture_id,
                _LOADER_SOURCE,
                39,
                2025,
                kickoff,
                status,
                None,
                None,
                home,
                away,
                home,
                away,
                home_goals,
                away_goals,
                json.dumps(raw),
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_loader_corpus():
    teams = ["Alpha", "Bravo", "Charlie", "Delta"]
    for index in range(24):
        _seed_fixture(
            index,
            f"2025-01-{1 + index:02d}T15:00:00+00:00",
            teams[index % 4],
            teams[(index + 1) % 4],
            index % 3,
            (index + 1) % 2,
            "FT",
            {
                "goals": {"home": index % 3, "away": (index + 1) % 2},
                "score": {"fulltime": {"home": index % 3, "away": (index + 1) % 2}},
            },
        )
    # An AET fixture: the stored score is the 120-minute result, the payload
    # keeps the 90-minute score and the shootout separately.
    _seed_fixture(
        900,
        "2025-02-10T15:00:00+00:00",
        "Alpha",
        "Bravo",
        2,
        1,
        "AET",
        {
            "goals": {"home": 2, "away": 1},
            "score": {
                "fulltime": {"home": 1, "away": 1},
                "penalty": {"home": 4, "away": 3},
            },
        },
    )


def test_database_loader_recovers_aet_pen_regulation_target():
    _seed_loader_corpus()
    rows = mt.load_rows("football", "2026-01-01")
    assert len(rows) == 25
    assert all("raw_json" in row for row in rows)

    mapping = mt.raw_rows_mapping(rows)
    assert (_LOADER_SOURCE, "900") in mapping

    dataset = mt.build_dataset("football", rows, "2026-01-01", raw_rows=mapping)
    aet = [row for row in dataset["rows"] if row["status_short"] == "AET"]
    assert len(aet) == 1
    # The 90-minute score comes from raw_json.score.fulltime, never from the
    # stored 120-minute score or the shootout.
    assert aet[0]["regulation_home_score"] == 1
    assert aet[0]["regulation_away_score"] == 1
    assert aet[0]["target_match_result"] == "draw"
    assert (aet[0]["home_score"], aet[0]["away_score"]) == (2, 1)
    assert dataset["rejected"]["missing_regulation_target"] == 0


def test_run_training_database_path_uses_raw_score_evidence():
    _seed_loader_corpus()
    result = mt.run_training(
        "football", "2026-01-01", settings=dict(SPEED, min_train_samples=5, min_eval_samples=2)
    )
    assert result["status"] == "trained"
    assert result["dataset"]["rejected"]["missing_regulation_target"] == 0


def test_aet_without_regulation_evidence_stays_out_of_regulation_fit():
    row = {
        "fixture_id": 901,
        "source": "synthetic",
        "league_id": 39,
        "season": 2025,
        "kickoff_at": "2025-05-01T15:00:00+00:00",
        "status_short": "AET",
        "home_team": "Alpha",
        "away_team": "Bravo",
        "canonical_home_id": "Alpha",
        "canonical_away_id": "Bravo",
        "home_goals": 2,
        "away_goals": 1,
    }
    raw = {"goals": {"home": 2, "away": 1}}  # no score.fulltime
    dataset = mt.build_dataset(
        "football", [row], "2026-01-01", raw_rows={("synthetic", "901"): raw}
    )
    assert dataset["row_count"] == 1
    assert dataset["rejected"]["missing_regulation_target"] == 1
    frozen = dataset["rows"][0]
    assert historical_target_policy.fitting_scores(frozen, "regulation", "football") is None
    assert historical_target_policy.fitting_scores(frozen, "full", "football") == (2, 1)


def test_ft_pens_rows_are_never_regulation_targets():
    row = {
        "fixture_id": 902,
        "source": "espn_scoreboard",
        "league_id": 1,
        "season": 2022,
        "kickoff_at": "2022-12-18T15:00:00+00:00",
        "status_short": "FT-Pens",
        "home_team": "Home",
        "away_team": "Away",
        "canonical_home_id": "Home",
        "canonical_away_id": "Away",
        "home_goals": 2,
        "away_goals": 1,
    }
    raw = {
        "goals": {"home": 2, "away": 1},
        "score": {"fulltime": {"home": 1, "away": 1}},
    }
    dataset = mt.build_dataset(
        "football", [row], "2026-01-01", raw_rows={("espn_scoreboard", "902"): raw}
    )
    # The ambiguous status is not a completed training result, even with a
    # recoverable breakdown.
    assert dataset["row_count"] == 0
    assert dataset["rejected"]["incomplete"] == 1


def test_penalty_shootout_scores_never_enter_targets():
    row = {
        "fixture_id": 903,
        "source": "synthetic",
        "league_id": 39,
        "season": 2025,
        "kickoff_at": "2025-05-02T15:00:00+00:00",
        "status_short": "PEN",
        "home_team": "Alpha",
        "away_team": "Bravo",
        "canonical_home_id": "Alpha",
        "canonical_away_id": "Bravo",
        "home_goals": 2,
        "away_goals": 2,
    }
    raw = {
        "goals": {"home": 2, "away": 2},
        "score": {
            "fulltime": {"home": 1, "away": 1},
            "extratime": {"home": 2, "away": 2},
            "penalty": {"home": 5, "away": 4},
        },
    }
    dataset = mt.build_dataset(
        "football", [row], "2026-01-01", raw_rows={("synthetic", "903"): raw}
    )
    assert dataset["row_count"] == 1
    targets = dataset["rows"][0]["targets"]
    assert (targets["regulation_home_score"], targets["regulation_away_score"]) == (1, 1)
    assert (targets["full_home_score"], targets["full_away_score"]) == (2, 2)
    assert targets["total_goals"] == 4
    assert targets["penalty_shootout"] == (5, 4)
    assert targets["match_result"] == "draw"


# ------------------------------------------- freshness and promotion gates (B, D)


def test_late_arriving_fixture_changes_rebuilt_fingerprint(monkeypatch):
    rows = _football_rows()
    early = rows[:40]
    late = dict(rows[45])  # completed late, kicked off before the cutoff
    monkeypatch.setattr(mt, "load_rows", lambda sport, cutoff: [dict(r) for r in early])
    before = mt.rebuild_fingerprint("football", "2026-01-01", "regulation")
    monkeypatch.setattr(
        mt, "load_rows", lambda sport, cutoff: [dict(r) for r in early + [late]]
    )
    after = mt.rebuild_fingerprint("football", "2026-01-01", "regulation")
    assert before != after


def test_stale_candidate_cannot_be_promoted(monkeypatch):
    rows = _football_rows()
    trained_on = rows[:_PROMOTION_CORPUS - 100]
    monkeypatch.setattr(
        mt, "load_rows", lambda sport, cutoff: [dict(r) for r in trained_on]
    )
    first = mt.train_candidate(
        "football", mt.build_dataset("football", trained_on, "2026-01-01"), settings=SPEED
    )
    mt.establish_baseline(first["version"], reason="test baseline")
    second = mt.train_candidate(
        "football",
        mt.build_dataset("football", trained_on, "2026-01-05"),
        settings=SPEED,
        incumbent=mt.active_artifact("football"),
    )
    # The candidate was trained before a fixture that later completed at an
    # earlier kickoff entered the database.
    late = rows[-1]
    monkeypatch.setattr(
        mt, "load_rows", lambda sport, cutoff: [dict(r) for r in trained_on + [late]]
    )
    with pytest.raises(mt.TrainingError, match="stale"):
        mt.promote(second["version"])
    assert mt.active_artifact("football")["version"] == first["version"]
    assert mt.get_artifact(second["version"])["status"] == "candidate"


def test_run_training_does_not_promote_without_an_incumbent():
    result = mt.run_training(
        "football",
        "2026-01-01",
        rows=_football_rows(days=80),
        settings=SPEED,
        promote_if_better=True,
    )
    assert result["status"] == "trained"
    assert result["decision"]["decision"] == "no_incumbent"
    assert result["decision"]["promote"] is False
    assert result["promotion_applied"] is False
    assert mt.active_artifact("football") is None
    assert mt.get_artifact(result["version"])["status"] == "candidate"


def test_direct_promote_cannot_bypass_the_comparison_gate():
    first = mt.train_candidate(
        "football", mt.build_dataset("football", _football_rows(), "2026-01-01"), settings=SPEED
    )
    with pytest.raises(mt.TrainingError, match="no active football baseline"):
        mt.promote(first["version"])
    assert mt.get_artifact(first["version"])["status"] == "candidate"

    mt.establish_baseline(first["version"], reason="test baseline")
    # A hand-written "better" decision with no incumbent evidence is refused.
    forged = dict(first["candidate"])
    forged["version"] = "football-forged-decision"
    forged["metrics"] = {
        "samples": 1000,
        "log_loss": 0.1,
        "primary_evaluation": "validation",
        "by_competition": {},
        "decision": "candidate_better_or_equal",
        "decision_promote": True,
    }
    mt.save_artifact(forged)
    with pytest.raises(mt.TrainingError, match="no valid promotion evidence"):
        mt.promote("football-forged-decision")
    assert mt.get_artifact("football-forged-decision")["status"] == "candidate"
    assert mt.active_artifact("football")["version"] == first["version"]


def test_insufficient_incumbent_evidence_keeps_candidate():
    first = mt.train_candidate(
        "football", mt.build_dataset("football", _football_rows(), "2026-01-01"), settings=SPEED
    )
    mt.establish_baseline(first["version"], reason="test baseline")
    second = mt.train_candidate(
        "football",
        mt.build_dataset("football", _football_rows(), "2026-01-02"),
        settings=SPEED,
        incumbent=mt.active_artifact("football"),
    )
    thin = dict(mt.get_artifact(second["version"]))
    thin["version"] = "football-thin-incumbent"
    thin["metrics"] = dict(thin["metrics"])
    thin["metrics"]["incumbent_on_validation"] = {
        "samples": 1,
        "log_loss": 0.5,
        "by_competition": {},
    }
    mt.save_artifact(thin)
    with pytest.raises(mt.TrainingError, match="INSUFFICIENT_INCUMBENT_EVIDENCE"):
        mt.promote("football-thin-incumbent")
    assert mt.get_artifact("football-thin-incumbent")["status"] == "candidate"
    assert mt.active_artifact("football")["version"] == first["version"]


# ------------------------- production promotion floor and incumbent binding (E)


def test_candidate_with_ten_evaluation_samples_cannot_promote():
    first, _ = _two_promoted_candidates()
    thin = mt.train_candidate(
        "football",
        mt.build_dataset("football", _football_rows(days=80), "2026-01-02"),
        settings=SPEED,
        incumbent=mt.active_artifact("football"),
    )
    assert thin["metrics"]["min_eval_samples"] == 10
    assert thin["metrics"]["samples"] < mt.PRODUCTION_MIN_EVAL_SAMPLES

    with pytest.raises(mt.TrainingError, match="INSUFFICIENT_EVALUATION_SAMPLE"):
        mt.promote(thin["version"])
    assert mt.get_artifact(thin["version"])["status"] == "candidate"
    assert mt.active_artifact("football")["version"] == first["version"]


def test_lowering_promote_settings_cannot_weaken_production_minimum():
    _two_promoted_candidates()
    thin = mt.train_candidate(
        "football",
        mt.build_dataset("football", _football_rows(days=80), "2026-01-03"),
        settings=SPEED,
        incumbent=mt.active_artifact("football"),
    )
    relaxed = {
        "min_eval_samples": 1,
        "log_loss_tolerance": 10.0,
        "competition_log_loss_tolerance": 10.0,
        "train_fraction": 0.7,
        "validation_fraction": 0.15,
    }
    with pytest.raises(mt.TrainingError, match="INSUFFICIENT_EVALUATION_SAMPLE"):
        mt.promote(thin["version"], settings=relaxed)
    assert mt.get_artifact(thin["version"])["status"] == "candidate"


def test_incumbent_change_after_evaluation_blocks_promotion():
    first, candidate = _two_promoted_candidates()
    assert candidate["candidate"]["parent_version"] == first["version"]

    other = mt.train_candidate(
        "football",
        mt.build_dataset("football", _football_rows(), "2026-01-03"),
        settings=SPEED,
        incumbent=mt.active_artifact("football"),
    )
    assert other["version"] not in (first["version"], candidate["version"])
    # Simulate an operator activating a different incumbent out of band, so the
    # registry no longer matches the model the candidate was evaluated against.
    mt._set_status(first["version"], "retired")
    mt._set_status(other["version"], "active")

    with pytest.raises(mt.TrainingError, match="INCUMBENT_CHANGED_SINCE_EVALUATION"):
        mt.promote(candidate["version"])
    assert mt.active_artifact("football")["version"] == other["version"]
    assert mt.get_artifact(candidate["version"])["status"] == "candidate"


def _forged_candidate(source, version, metrics):
    """Store a candidate row whose metric block does not match what was trained."""
    forged = dict(mt.get_artifact(source["version"]))
    forged["version"] = version
    forged["metrics"] = dict(forged["metrics"], **metrics)
    mt.save_artifact(forged)
    return version


def _claiming_metrics(incumbent_version, **overrides):
    metrics = {
        "samples": 320,
        "log_loss": 0.70,
        "by_competition": {"39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}},
        "primary_evaluation": "validation",
        "decision": "candidate_better_or_equal",
        "decision_promote": True,
        "decision_reasons": ["forged"],
        "min_eval_samples": 10,
        "incumbent_evaluation_period": "validation",
        "incumbent_on_validation": {
            "version": incumbent_version,
            "samples": 320,
            "log_loss": 0.80,
            "by_competition": {
                "39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}
            },
        },
        "incumbent_verification": {"verified": True},
    }
    metrics.update(overrides)
    return metrics


def test_worse_log_loss_cannot_promote_on_forged_metadata():
    first, candidate = _two_promoted_candidates()
    version = _forged_candidate(
        candidate,
        "football-forged-worse-loss",
        _claiming_metrics(first["version"], log_loss=0.95),
    )
    with pytest.raises(mt.TrainingError, match="RECOMPUTED_DECISION_RETAIN_INCUMBENT"):
        mt.promote(version)
    assert mt.get_artifact(version)["status"] == "candidate"
    assert mt.active_artifact("football")["version"] == first["version"]


def test_competition_regression_cannot_bypass_the_comparison_gate():
    first, candidate = _two_promoted_candidates()
    version = _forged_candidate(
        candidate,
        "football-forged-competition",
        _claiming_metrics(
            first["version"],
            by_competition={"39": {"samples": 120, "log_loss": 1.10, "accuracy": 0.30}},
            incumbent_on_validation={
                "version": first["version"],
                "samples": 320,
                "log_loss": 0.80,
                "by_competition": {
                    "39": {"samples": 120, "log_loss": 0.90, "accuracy": 0.40}
                },
            },
        ),
    )
    with pytest.raises(mt.TrainingError, match="competition 39 regressed"):
        mt.promote(version)
    assert mt.active_artifact("football")["version"] == first["version"]


def test_baseline_establishment_cannot_bypass_production_minimum():
    thin = mt.train_candidate(
        "football",
        mt.build_dataset("football", _football_rows(days=80), "2026-01-02"),
        settings=SPEED,
    )
    assert thin["metrics"]["samples"] < mt.PRODUCTION_MIN_EVAL_SAMPLES
    with pytest.raises(mt.TrainingError, match="INSUFFICIENT_EVALUATION_SAMPLE"):
        mt.establish_baseline(thin["version"], reason="thin baseline")
    assert mt.get_artifact(thin["version"])["status"] == "candidate"
    assert mt.active_artifact("football") is None


# ------------------------- competition evidence validation (findings 1 and 2)


def _competition_metrics(block, loss=0.70, samples=320):
    return {"samples": samples, "log_loss": loss, "by_competition": block}


def test_empty_competition_evidence_cannot_promote():
    # An empty block on either side is not evidence, so it cannot authorise a
    # promotion even when the overall numbers look better.
    empty = _competition_metrics({}, loss=0.70)
    incumbent_empty = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}}, loss=0.80
    )
    blocked = mt.compare_candidate(empty, incumbent_empty, SPEED)
    assert blocked["promote"] is False
    assert any("COMPETITION_EVIDENCE_EMPTY" in reason for reason in blocked["reasons"])

    valid = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}}, loss=0.70
    )
    blocked = mt.compare_candidate(valid, _competition_metrics({}, loss=0.80), SPEED)
    assert blocked["promote"] is False
    assert any("INCUMBENT_COMPETITION_EVIDENCE_EMPTY" in reason for reason in blocked["reasons"])

    # The stored artefact is refused for the same reason.
    first, candidate = _two_promoted_candidates()
    version = _forged_candidate(
        candidate,
        "football-empty-competition",
        _claiming_metrics(
            first["version"],
            by_competition={},
            incumbent_on_validation={
                "version": first["version"],
                "samples": 320,
                "log_loss": 0.80,
                "by_competition": {},
            },
        ),
    )
    with pytest.raises(mt.TrainingError, match="COMPETITION_EVIDENCE_EMPTY"):
        mt.promote(version)
    assert mt.get_artifact(version)["status"] == "candidate"
    assert mt.active_artifact("football")["version"] == first["version"]


def test_missing_competition_evidence_cannot_silently_pass():
    candidate = _competition_metrics(
        {
            "39": {"samples": 200, "log_loss": 0.70, "accuracy": 0.5},
            "140": {"samples": 120, "log_loss": 0.70, "accuracy": 0.5},
        }
    )
    incumbent_missing_one = _competition_metrics(
        {"39": {"samples": 200, "log_loss": 0.80, "accuracy": 0.5}}, loss=0.80
    )
    blocked = mt.compare_candidate(candidate, incumbent_missing_one, SPEED)
    assert blocked["promote"] is False
    assert any("competition 140" in reason for reason in blocked["reasons"])

    # The reverse direction is refused too: the incumbent was scored where the
    # candidate was not.
    blocked = mt.compare_candidate(incumbent_missing_one, candidate, SPEED)
    assert blocked["promote"] is False
    assert any("competition 140" in reason for reason in blocked["reasons"])

    # The promotion path sees the same missing comparison.
    first, real_candidate = _two_promoted_candidates()
    version = _forged_candidate(
        real_candidate,
        "football-missing-competition",
        _claiming_metrics(
            first["version"],
            by_competition={
                "39": {"samples": 200, "log_loss": 0.70, "accuracy": 0.5},
                "140": {"samples": 120, "log_loss": 0.70, "accuracy": 0.5},
            },
            incumbent_on_validation={
                "version": first["version"],
                "samples": 320,
                "log_loss": 0.80,
                "by_competition": {
                    "39": {"samples": 200, "log_loss": 0.80, "accuracy": 0.5}
                },
            },
        ),
    )
    with pytest.raises(
        mt.TrainingError, match="competition 140 has no incumbent comparison evidence"
    ):
        mt.promote(version)
    assert mt.get_artifact(version)["status"] == "candidate"
    assert mt.active_artifact("football")["version"] == first["version"]


def test_nan_competition_log_loss_is_rejected():
    incumbent = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}}, loss=0.80
    )
    nan_candidate = _competition_metrics(
        {"39": {"samples": 320, "log_loss": float("nan"), "accuracy": 0.5}}
    )
    blocked = mt.compare_candidate(nan_candidate, incumbent, SPEED)
    assert blocked["promote"] is False
    assert any("NON_FINITE_LOG_LOSS" in reason for reason in blocked["reasons"])

    # A stored NaN cannot reach a promotion decision either.
    first, candidate = _two_promoted_candidates()
    version = _forged_candidate(
        candidate,
        "football-nan-competition",
        _claiming_metrics(
            first["version"],
            by_competition={
                "39": {"samples": 320, "log_loss": float("nan"), "accuracy": 0.5}
            },
        ),
    )
    with pytest.raises(mt.TrainingError, match="NON_FINITE_LOG_LOSS"):
        mt.promote(version)
    assert mt.get_artifact(version)["status"] == "candidate"
    assert mt.active_artifact("football")["version"] == first["version"]


def test_infinite_competition_log_loss_is_rejected():
    incumbent = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}}, loss=0.80
    )
    for value in (float("inf"), float("-inf")):
        blocked = mt.compare_candidate(
            _competition_metrics(
                {"39": {"samples": 320, "log_loss": value, "accuracy": 0.5}}
            ),
            incumbent,
            SPEED,
        )
        assert blocked["promote"] is False
        assert any("NON_FINITE_LOG_LOSS" in reason for reason in blocked["reasons"])
        # The incumbent's own metrics are validated the same way.
        blocked = mt.compare_candidate(
            _competition_metrics(
                {"39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}}
            ),
            _competition_metrics(
                {"39": {"samples": 320, "log_loss": value, "accuracy": 0.5}}
            ),
            SPEED,
        )
        assert blocked["promote"] is False
        assert any(
            "INCUMBENT_COMPETITION_39_NON_FINITE_LOG_LOSS" in reason
            for reason in blocked["reasons"]
        )


def test_missing_or_invalid_competition_sample_counts_are_rejected():
    incumbent = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}}, loss=0.80
    )
    malformed = [
        {"log_loss": 0.70, "accuracy": 0.5},  # missing
        {"samples": 0, "log_loss": 0.70, "accuracy": 0.5},
        {"samples": -120, "log_loss": 0.70, "accuracy": 0.5},
        {"samples": "320", "log_loss": 0.70, "accuracy": 0.5},
        {"samples": True, "log_loss": 0.70, "accuracy": 0.5},
        "not-a-block",
    ]
    for entry in malformed:
        blocked = mt.compare_candidate(
            _competition_metrics({"39": entry}), incumbent, SPEED
        )
        assert blocked["promote"] is False
        assert any("COMPETITION_39" in reason for reason in blocked["reasons"])
    # A malformed accuracy is refused as well, since it is a stored metric field.
    blocked = mt.compare_candidate(
        _competition_metrics(
            {"39": {"samples": 320, "log_loss": 0.70, "accuracy": float("nan")}}
        ),
        incumbent,
        SPEED,
    )
    assert blocked["promote"] is False
    assert any("NON_FINITE_ACCURACY" in reason for reason in blocked["reasons"])


def test_valid_candidate_with_complete_competition_evidence_can_pass():
    first, candidate = _two_promoted_candidates()
    artifact = mt.get_artifact(candidate["version"])
    candidate_block = artifact["metrics"]["by_competition"]
    incumbent_block = artifact["metrics"]["incumbent_on_validation"]["by_competition"]
    assert candidate_block and incumbent_block

    decision = mt.compare_candidate(
        {
            "samples": artifact["metrics"]["samples"],
            "log_loss": artifact["metrics"]["log_loss"],
            "by_competition": candidate_block,
        },
        {
            "samples": artifact["metrics"]["incumbent_on_validation"]["samples"],
            "log_loss": artifact["metrics"]["incumbent_on_validation"]["log_loss"],
            "by_competition": incumbent_block,
        },
        mt.production_gate_settings(),
    )
    assert decision["promote"] is True
    assert mt.promotion_evidence(artifact, require_incumbent=True)["ok"] is True
    assert (
        mt.recompute_promotion_decision(artifact, mt.get_artifact(first["version"]))["ok"]
        is True
    )


# ------------------------- metric-domain validation (final round)


def test_negative_overall_log_loss_is_rejected():
    incumbent = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}}, loss=0.80
    )
    negative_candidate = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}}, loss=-0.01
    )
    blocked = mt.compare_candidate(negative_candidate, incumbent, SPEED)
    assert blocked["promote"] is False
    assert blocked["decision"] == "insufficient_evidence"
    assert any("CANDIDATE_NEGATIVE_LOG_LOSS" in r for r in blocked["reasons"])

    positive_candidate = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}}, loss=0.70
    )
    negative_incumbent = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}}, loss=-0.01
    )
    blocked = mt.compare_candidate(positive_candidate, negative_incumbent, SPEED)
    assert blocked["promote"] is False
    assert blocked["decision"] == "incumbent_unscored"
    assert any("INCUMBENT_NEGATIVE_LOG_LOSS" in r for r in blocked["reasons"])


def test_negative_competition_log_loss_is_rejected():
    for value in (-0.01, -1e-9):
        blocked = mt.compare_candidate(
            _competition_metrics(
                {"39": {"samples": 320, "log_loss": value, "accuracy": 0.5}}
            ),
            _competition_metrics(
                {"39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}}, loss=0.80
            ),
            SPEED,
        )
        assert blocked["promote"] is False
        assert any(
            "CANDIDATE_COMPETITION_39_NEGATIVE_LOG_LOSS" in r
            for r in blocked["reasons"]
        )

        blocked = mt.compare_candidate(
            _competition_metrics(
                {"39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}}
            ),
            _competition_metrics(
                {"39": {"samples": 320, "log_loss": value, "accuracy": 0.5}}, loss=0.80
            ),
            SPEED,
        )
        assert blocked["promote"] is False
        assert any(
            "INCUMBENT_COMPETITION_39_NEGATIVE_LOG_LOSS" in r
            for r in blocked["reasons"]
        )


def test_out_of_range_and_non_finite_accuracy_are_rejected():
    valid_incumbent = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}}, loss=0.80
    )
    valid_candidate = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}}, loss=0.70
    )
    for value in (-0.01, 1.01):
        blocked = mt.compare_candidate(
            {
                "samples": 320,
                "log_loss": 0.70,
                "accuracy": value,
                "by_competition": {
                    "39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}
                },
            },
            valid_incumbent,
            SPEED,
        )
        assert blocked["promote"] is False
        assert any("CANDIDATE_ACCURACY_OUT_OF_RANGE" in r for r in blocked["reasons"])

        blocked = mt.compare_candidate(
            valid_candidate,
            {
                "samples": 320,
                "log_loss": 0.80,
                "accuracy": value,
                "by_competition": {
                    "39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}
                },
            },
            SPEED,
        )
        assert blocked["promote"] is False
        assert any("INCUMBENT_ACCURACY_OUT_OF_RANGE" in r for r in blocked["reasons"])

        blocked = mt.compare_candidate(
            _competition_metrics(
                {"39": {"samples": 320, "log_loss": 0.70, "accuracy": value}}
            ),
            valid_incumbent,
            SPEED,
        )
        assert blocked["promote"] is False
        assert any(
            "CANDIDATE_COMPETITION_39_ACCURACY_OUT_OF_RANGE" in r
            for r in blocked["reasons"]
        )

        blocked = mt.compare_candidate(
            valid_candidate,
            _competition_metrics(
                {"39": {"samples": 320, "log_loss": 0.80, "accuracy": value}}, loss=0.80
            ),
            SPEED,
        )
        assert blocked["promote"] is False
        assert any(
            "INCUMBENT_COMPETITION_39_ACCURACY_OUT_OF_RANGE" in r
            for r in blocked["reasons"]
        )

    for value in (float("nan"), float("inf"), float("-inf"), "0.5", None, True):
        blocked = mt.compare_candidate(
            {
                "samples": 320,
                "log_loss": 0.70,
                "accuracy": value,
                "by_competition": {
                    "39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}
                },
            },
            valid_incumbent,
            SPEED,
        )
        assert blocked["promote"] is False
        assert any("CANDIDATE_NON_FINITE_ACCURACY" in r for r in blocked["reasons"])

        blocked = mt.compare_candidate(
            valid_candidate,
            {
                "samples": 320,
                "log_loss": 0.80,
                "accuracy": value,
                "by_competition": {
                    "39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}
                },
            },
            SPEED,
        )
        assert blocked["promote"] is False
        assert any("INCUMBENT_NON_FINITE_ACCURACY" in r for r in blocked["reasons"])

        blocked = mt.compare_candidate(
            _competition_metrics(
                {"39": {"samples": 320, "log_loss": 0.70, "accuracy": value}}
            ),
            valid_incumbent,
            SPEED,
        )
        assert blocked["promote"] is False
        assert any(
            "CANDIDATE_COMPETITION_39_NON_FINITE_ACCURACY" in r
            for r in blocked["reasons"]
        )


def test_competition_samples_exceeding_overall_are_rejected():
    blocked = mt.compare_candidate(
        _competition_metrics(
            {"39": {"samples": 321, "log_loss": 0.70, "accuracy": 0.5}}, samples=320
        ),
        _competition_metrics(
            {"39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}}, loss=0.80
        ),
        SPEED,
    )
    assert blocked["promote"] is False
    assert any(
        "CANDIDATE_COMPETITION_39_SAMPLES_EXCEED_OVERALL" in r
        for r in blocked["reasons"]
    )

    blocked = mt.compare_candidate(
        _competition_metrics(
            {"39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}}, loss=0.70
        ),
        _competition_metrics(
            {"39": {"samples": 321, "log_loss": 0.80, "accuracy": 0.5}},
            loss=0.80,
            samples=320,
        ),
        SPEED,
    )
    assert blocked["promote"] is False
    assert any(
        "INCUMBENT_COMPETITION_39_SAMPLES_EXCEED_OVERALL" in r
        for r in blocked["reasons"]
    )


def test_forged_stored_metric_domains_cannot_pass_promote():
    first, candidate = _two_promoted_candidates()
    incumbent_version = first["version"]
    cases = [
        (
            "football-forged-negative-candidate-loss",
            _claiming_metrics(incumbent_version, log_loss=-0.1),
            "CANDIDATE_NEGATIVE_LOG_LOSS",
        ),
        (
            "football-forged-negative-incumbent-loss",
            _claiming_metrics(
                incumbent_version,
                incumbent_on_validation={
                    "version": incumbent_version,
                    "samples": 320,
                    "log_loss": -0.1,
                    "by_competition": {
                        "39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}
                    },
                },
            ),
            "INCUMBENT_NEGATIVE_LOG_LOSS",
        ),
        (
            "football-forged-negative-competition-loss",
            _claiming_metrics(
                incumbent_version,
                by_competition={
                    "39": {"samples": 320, "log_loss": -0.1, "accuracy": 0.5}
                },
            ),
            "CANDIDATE_COMPETITION_39_NEGATIVE_LOG_LOSS",
        ),
        (
            "football-forged-negative-incumbent-competition-loss",
            _claiming_metrics(
                incumbent_version,
                incumbent_on_validation={
                    "version": incumbent_version,
                    "samples": 320,
                    "log_loss": 0.80,
                    "by_competition": {
                        "39": {"samples": 320, "log_loss": -0.1, "accuracy": 0.5}
                    },
                },
            ),
            "INCUMBENT_COMPETITION_39_NEGATIVE_LOG_LOSS",
        ),
        (
            "football-forged-candidate-accuracy",
            _claiming_metrics(incumbent_version, accuracy=1.5),
            "CANDIDATE_ACCURACY_OUT_OF_RANGE",
        ),
        (
            "football-forged-incumbent-accuracy",
            _claiming_metrics(
                incumbent_version,
                incumbent_on_validation={
                    "version": incumbent_version,
                    "samples": 320,
                    "log_loss": 0.80,
                    "accuracy": -0.01,
                    "by_competition": {
                        "39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}
                    },
                },
            ),
            "INCUMBENT_ACCURACY_OUT_OF_RANGE",
        ),
        (
            "football-forged-candidate-comp-samples",
            _claiming_metrics(
                incumbent_version,
                by_competition={
                    "39": {"samples": 321, "log_loss": 0.70, "accuracy": 0.5}
                },
            ),
            "CANDIDATE_COMPETITION_39_SAMPLES_EXCEED_OVERALL",
        ),
        (
            "football-forged-incumbent-comp-samples",
            _claiming_metrics(
                incumbent_version,
                incumbent_on_validation={
                    "version": incumbent_version,
                    "samples": 320,
                    "log_loss": 0.80,
                    "by_competition": {
                        "39": {"samples": 321, "log_loss": 0.80, "accuracy": 0.5}
                    },
                },
            ),
            "INCUMBENT_COMPETITION_39_SAMPLES_EXCEED_OVERALL",
        ),
    ]
    for version, metrics, expected in cases:
        _forged_candidate(candidate, version, metrics)
        artifact = mt.get_artifact(version)
        evidence = mt.promotion_evidence(artifact, require_incumbent=True)
        assert evidence["ok"] is False
        assert any(expected in r for r in evidence["reasons"])
        recomputed = mt.recompute_promotion_decision(
            artifact, mt.get_artifact(incumbent_version)
        )
        assert recomputed["ok"] is False
        with pytest.raises(mt.TrainingError, match="no valid promotion evidence"):
            mt.promote(version)
        assert mt.get_artifact(version)["status"] == "candidate"
        assert mt.active_artifact("football")["version"] == incumbent_version


def test_extremely_large_integers_are_rejected_as_metrics():
    huge = 10**400
    # The converter itself fails closed for oversized integers and preserves
    # rejection of booleans, strings, non-finite floats and unsupported types.
    assert mt._is_finite_number(huge) is False
    assert mt._is_finite_number(0) is True
    assert mt._is_finite_number(0.0) is True
    for bad in (True, "0.5", None, float("nan"), float("inf"), float("-inf")):
        assert mt._is_finite_number(bad) is False

    valid_incumbent = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}}, loss=0.80
    )
    valid_candidate = _competition_metrics(
        {"39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}}, loss=0.70
    )

    # Overall candidate log loss.
    blocked = mt.compare_candidate(
        {
            "samples": 320,
            "log_loss": huge,
            "accuracy": 0.5,
            "by_competition": {
                "39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}
            },
        },
        valid_incumbent,
        SPEED,
    )
    assert blocked["promote"] is False
    assert blocked["decision"] == "insufficient_evidence"
    assert any("CANDIDATE_NOT_SCORED" in r for r in blocked["reasons"])

    # Overall incumbent log loss.
    blocked = mt.compare_candidate(
        valid_candidate,
        {
            "samples": 320,
            "log_loss": huge,
            "accuracy": 0.5,
            "by_competition": {
                "39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}
            },
        },
        SPEED,
    )
    assert blocked["promote"] is False
    assert blocked["decision"] == "incumbent_unscored"

    # Per-competition log loss.
    blocked = mt.compare_candidate(
        _competition_metrics(
            {"39": {"samples": 320, "log_loss": huge, "accuracy": 0.5}}
        ),
        valid_incumbent,
        SPEED,
    )
    assert blocked["promote"] is False
    assert any(
        "CANDIDATE_COMPETITION_39_NON_FINITE_LOG_LOSS" in r
        for r in blocked["reasons"]
    )

    blocked = mt.compare_candidate(
        valid_candidate,
        _competition_metrics(
            {"39": {"samples": 320, "log_loss": huge, "accuracy": 0.5}}, loss=0.80
        ),
        SPEED,
    )
    assert blocked["promote"] is False
    assert any(
        "INCUMBENT_COMPETITION_39_NON_FINITE_LOG_LOSS" in r
        for r in blocked["reasons"]
    )

    # Overall accuracy.
    for side in ("candidate", "incumbent"):
        candidate = {
            "samples": 320,
            "log_loss": 0.70,
            "by_competition": {
                "39": {"samples": 320, "log_loss": 0.70, "accuracy": 0.5}
            },
        }
        incumbent = {
            "samples": 320,
            "log_loss": 0.80,
            "by_competition": {
                "39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}
            },
        }
        if side == "candidate":
            candidate["accuracy"] = huge
            expected = "CANDIDATE_NON_FINITE_ACCURACY"
        else:
            incumbent["accuracy"] = huge
            expected = "INCUMBENT_NON_FINITE_ACCURACY"
        blocked = mt.compare_candidate(candidate, incumbent, SPEED)
        assert blocked["promote"] is False
        assert any(expected in r for r in blocked["reasons"])

    # Per-competition accuracy.
    blocked = mt.compare_candidate(
        _competition_metrics(
            {"39": {"samples": 320, "log_loss": 0.70, "accuracy": huge}}
        ),
        valid_incumbent,
        SPEED,
    )
    assert blocked["promote"] is False
    assert any(
        "CANDIDATE_COMPETITION_39_NON_FINITE_ACCURACY" in r
        for r in blocked["reasons"]
    )

    blocked = mt.compare_candidate(
        valid_candidate,
        _competition_metrics(
            {"39": {"samples": 320, "log_loss": 0.80, "accuracy": huge}}, loss=0.80
        ),
        SPEED,
    )
    assert blocked["promote"] is False
    assert any(
        "INCUMBENT_COMPETITION_39_NON_FINITE_ACCURACY" in r
        for r in blocked["reasons"]
    )

    # The stored promotion evidence and recomputation paths fail closed too.
    first, candidate = _two_promoted_candidates()
    incumbent_version = first["version"]
    cases = [
        (
            "football-huge-candidate-loss",
            _claiming_metrics(incumbent_version, log_loss=huge),
            "CANDIDATE_NOT_SCORED",
        ),
        (
            "football-huge-candidate-comp-loss",
            _claiming_metrics(
                incumbent_version,
                by_competition={
                    "39": {"samples": 320, "log_loss": huge, "accuracy": 0.5}
                },
            ),
            "CANDIDATE_COMPETITION_39_NON_FINITE_LOG_LOSS",
        ),
        (
            "football-huge-candidate-accuracy",
            _claiming_metrics(incumbent_version, accuracy=huge),
            "CANDIDATE_NON_FINITE_ACCURACY",
        ),
        (
            "football-huge-candidate-comp-accuracy",
            _claiming_metrics(
                incumbent_version,
                by_competition={
                    "39": {"samples": 320, "log_loss": 0.70, "accuracy": huge}
                },
            ),
            "CANDIDATE_COMPETITION_39_NON_FINITE_ACCURACY",
        ),
        (
            "football-huge-incumbent-loss",
            _claiming_metrics(
                incumbent_version,
                incumbent_on_validation={
                    "version": incumbent_version,
                    "samples": 320,
                    "log_loss": huge,
                    "by_competition": {
                        "39": {"samples": 320, "log_loss": 0.80, "accuracy": 0.5}
                    },
                },
            ),
            "INCUMBENT_UNSCORED",
        ),
    ]
    for version, metrics, expected in cases:
        _forged_candidate(candidate, version, metrics)
        artifact = mt.get_artifact(version)
        evidence = mt.promotion_evidence(artifact, require_incumbent=True)
        assert evidence["ok"] is False
        assert any(expected in r for r in evidence["reasons"])
        recomputed = mt.recompute_promotion_decision(
            artifact, mt.get_artifact(incumbent_version)
        )
        assert recomputed["ok"] is False
        with pytest.raises(mt.TrainingError, match="no valid promotion evidence"):
            mt.promote(version)
        assert mt.get_artifact(version)["status"] == "candidate"
        assert mt.active_artifact("football")["version"] == incumbent_version


def test_valid_boundary_values_and_complete_evidence_still_pass(monkeypatch):
    # Zero log loss and the endpoints of the accuracy range are valid values.
    candidate = {
        "samples": 320,
        "log_loss": 0.0,
        "accuracy": 1.0,
        "by_competition": {
            "39": {"samples": 320, "log_loss": 0.0, "accuracy": 0.0}
        },
    }
    incumbent = {
        "samples": 320,
        "log_loss": 0.0,
        "accuracy": 0.0,
        "by_competition": {
            "39": {"samples": 320, "log_loss": 0.0, "accuracy": 1.0}
        },
    }
    decision = mt.compare_candidate(candidate, incumbent, SPEED)
    assert decision["promote"] is True
    assert decision["decision"] == "candidate_better_or_equal"

    first, real_candidate = _two_promoted_candidates()
    version = _forged_candidate(
        real_candidate,
        "football-boundary-valid",
        _claiming_metrics(
            first["version"],
            samples=320,
            log_loss=0.0,
            accuracy=1.0,
            by_competition={
                "39": {"samples": 320, "log_loss": 0.0, "accuracy": 0.0}
            },
            incumbent_on_validation={
                "version": first["version"],
                "samples": 320,
                "log_loss": 0.0,
                "accuracy": 0.0,
                "by_competition": {
                    "39": {"samples": 320, "log_loss": 0.0, "accuracy": 1.0}
                },
            },
        ),
    )
    artifact = mt.get_artifact(version)
    assert mt.promotion_evidence(artifact, require_incumbent=True)["ok"] is True
    assert (
        mt.recompute_promotion_decision(artifact, mt.get_artifact(first["version"]))[
            "ok"
        ]
        is True
    )
    monkeypatch.setattr(
        mt, "load_rows", lambda sport, cutoff: [dict(r) for r in _football_rows()]
    )
    promoted = mt.promote(version)
    assert promoted["promoted"] == version
    assert mt.active_artifact("football")["version"] == version
