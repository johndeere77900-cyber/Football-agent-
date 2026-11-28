"""Autonomous stage exit-code contract and PostgreSQL readiness validation.

Scheduled workflows must fail when a stage could not do its job, and stay green
when a single fixture is simply ineligible. These tests pin both halves of that
rule, plus the column-level readiness check for ``provider_health``.
"""

import datetime as dt
import sys

import pytest

import lifecycle_storage as lstore
import live_lifecycle
import main as app_main
import provider_health


def _kickoff(days=1):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)).replace(microsecond=0)


def _seed_football_lifecycle(stage="TRACKED"):
    kickoff = _kickoff()
    return lstore.upsert_lifecycle(
        {
            "sport": "football",
            "canonical_fixture_key": "test-fixture-exit-code",
            "provider": "api_football",
            "provider_fixture_id": "1",
            "league_id": 39,
            "season": 2026,
            "home_team_id": "10",
            "away_team_id": "20",
            "kickoff_at": kickoff.isoformat(),
            "stage": stage,
        }
    )


def test_prematch_unexpected_exception_is_a_stage_failure(monkeypatch):
    row = _seed_football_lifecycle()

    def explode(_row):
        raise RuntimeError("snapshot persistence exploded")

    monkeypatch.setattr(live_lifecycle, "_prematch_football", explode)

    result = live_lifecycle.prematch(limit=10)

    assert result["eligible"] == 1
    assert result["snapshots_saved"] == 0
    assert len(result["stage_failures"]) == 1
    failure = result["stage_failures"][0]
    assert failure["error_class"] == "RuntimeError"
    assert failure["lifecycle_id"] == row["lifecycle_id"]
    assert app_main._autonomous_stage_failures(result) == result["stage_failures"]

    stored = lstore.get_lifecycle(row["lifecycle_id"])
    assert stored["retry_count"] == 1
    assert "snapshot persistence exploded" in stored["error_state"]


def test_prematch_ineligibility_is_reported_but_does_not_fail_the_run(monkeypatch):
    _seed_football_lifecycle()

    def insufficient(_row):
        return live_lifecycle._fail(
            _row,
            RuntimeError("insufficient historical sample"),
            "model_error",
            max_retries=live_lifecycle.MAX_PREMATCH_RETRIES,
        )

    monkeypatch.setattr(live_lifecycle, "_prematch_football", insufficient)

    result = live_lifecycle.prematch(limit=10)

    assert result["processed"] == 1
    assert result["snapshots_saved"] == 0
    assert result["error_classes"] == {"model_error": 1}
    assert result["stage_failures"] == []
    assert app_main._autonomous_stage_failures(result) == []


def test_learn_reports_stage_failure_when_evaluation_raises(monkeypatch):
    import calibration

    def unavailable(**_kwargs):
        raise RuntimeError("calibration dataset unavailable")

    monkeypatch.setattr(calibration, "evaluate_and_promote", unavailable)

    result = live_lifecycle.learn(limit=0)

    assert {failure["sport"] for failure in result["stage_failures"]} == {"football", "basketball"}
    assert all(failure["error_class"] == "RuntimeError" for failure in result["stage_failures"])
    assert app_main._autonomous_stage_failures(result)
    assert result["evaluations"]["football"]["status"] == "error"


def _empty_day(errors):
    return {
        "errors": list(errors),
        "attempts": [],
        "providers_used": [],
        "merged": 0,
        "unmatched": 0,
        "conflicts": [],
    }


def test_discover_total_outage_fails_the_stage(monkeypatch):
    monkeypatch.setattr(
        live_lifecycle,
        "_football_fixtures_for_date",
        lambda day: {**_empty_day(["espn_football: timeout"]), "fixtures": []},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "_basketball_games_for_date",
        lambda day: {**_empty_day(["espn_nba: timeout"]), "games": []},
    )

    result = live_lifecycle.discover(horizon_days=1)

    assert result["discovered"] == 0
    assert len(result["stage_failures"]) == 1
    assert result["stage_failures"][0]["error_class"] == "discovery_failed"
    assert app_main._autonomous_stage_failures(result)


def test_discover_partial_provider_error_keeps_the_stage_green(monkeypatch):
    identity = {
        "sport": "football",
        "canonical_fixture_key": "test-discovery-partial",
        "provider": "api_football",
        "provider_fixture_id": "77",
        "league_id": 39,
        "season": 2026,
        "home_team_id": "1",
        "away_team_id": "2",
        "kickoff_at": _kickoff().isoformat(),
        "stage": "TRACKED",
    }
    stored_row = {"lifecycle_id": "football:test-discovery-partial", "stage": "TRACKED"}

    monkeypatch.setattr(
        live_lifecycle,
        "_football_fixtures_for_date",
        lambda day: {**_empty_day(["openligadb: unreachable"]), "fixtures": [{"fixture": {"id": 77}}]},
    )
    monkeypatch.setattr(
        live_lifecycle,
        "_basketball_games_for_date",
        lambda day: {**_empty_day([]), "games": []},
    )
    monkeypatch.setattr(live_lifecycle, "_football_identity", lambda _fixture: dict(identity))
    monkeypatch.setattr(live_lifecycle, "_persist_identity", lambda _identity: dict(stored_row))
    monkeypatch.setattr(live_lifecycle, "_record_identity_event", lambda *a, **k: None)

    result = live_lifecycle.discover(horizon_days=1)

    assert result["discovered"] == 1
    # The horizon is walked day by day, so the same provider error can repeat.
    assert set(result["errors"]) == {"openligadb: unreachable"}
    assert result["stage_failures"] == []
    assert app_main._autonomous_stage_failures(result) == []


def test_cycle_result_collects_failures_from_every_stage():
    cycle = {
        "discover": {"stage": "discover", "stage_failures": []},
        "prematch": {"stage": "prematch", "stage_failures": [{"error": "boom"}]},
        "learn": {"stage": "learn", "stage_failures": [{"error": "nope"}]},
    }

    failures = app_main._autonomous_stage_failures(cycle)

    assert [failure["lifecycle_stage"] for failure in failures] == ["prematch", "learn"]
    assert app_main._autonomous_stage_failures({"stage": "live", "considered": 0}) == []


def _seed_verified(final_payload=None, stage="FINAL_RESULT_VERIFIED"):
    row = _seed_football_lifecycle(stage=stage)
    lstore.record_observation(
        row["lifecycle_id"],
        "espn_football",
        "final_result",
        "2026-11-28T20:00:00+00:00",
        provider_status="FT",
        observed_fields={"home_goals": 2, "away_goals": 1},
        payload=final_payload or {"fixture": {"status": {"short": "FT"}}, "goals": {"home": 2, "away": 1}},
    )
    return lstore.get_lifecycle(row["lifecycle_id"])


def test_grade_stage_advances_a_verified_row_without_refetching(monkeypatch):
    row = _seed_verified()
    calls = []
    monkeypatch.setattr(live_lifecycle, "_grade_row", lambda r, payload: calls.append(payload) or 0)

    result = live_lifecycle.grade(limit=10)

    assert result["stage"] == "grade"
    assert result["graded"] == 1
    assert result["stage_failures"] == []
    assert calls, "grading must run on the durable observation payload"
    assert lstore.get_lifecycle(row["lifecycle_id"])["stage"] == "PREDICTION_GRADED"
    assert app_main._autonomous_stage_failures(result) == []


def test_grade_stage_reports_a_missing_durable_observation(monkeypatch):
    row = _seed_football_lifecycle(stage="FINAL_RESULT_VERIFIED")

    result = live_lifecycle.grade(limit=10)

    assert result["graded"] == 0
    assert result["missing_evidence"] == 1
    stored = lstore.get_lifecycle(row["lifecycle_id"])
    assert stored["stage"] == "FINAL_RESULT_VERIFIED"
    assert stored["error_class"] == "recovery"


def test_grade_stage_records_a_grading_failure(monkeypatch):
    _seed_verified()

    def explode(_row, _payload):
        raise RuntimeError("grading ledger unavailable")

    monkeypatch.setattr(live_lifecycle, "_grade_row", explode)

    result = live_lifecycle.grade(limit=10)

    assert result["graded"] == 0
    assert len(result["stage_failures"]) == 1
    assert app_main._autonomous_stage_failures(result)


def test_every_documented_autonomous_stage_exists():
    for name in ("discover", "prematch", "monitor", "verify_results", "grade", "learn"):
        assert callable(getattr(live_lifecycle, name)) is True, name


def test_autonomous_cli_returns_non_zero_when_a_stage_fails(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["main.py", "--autonomous", "prematch"])
    monkeypatch.setattr(
        live_lifecycle,
        "prematch",
        lambda **_kwargs: {"stage": "prematch", "stage_failures": [{"error": "boom"}]},
    )

    assert app_main.main() == 1


def test_autonomous_cli_returns_zero_for_a_clean_stage(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["main.py", "--autonomous", "prematch"])
    monkeypatch.setattr(
        live_lifecycle,
        "prematch",
        lambda **_kwargs: {"stage": "prematch", "stage_failures": [], "snapshots_saved": 0},
    )

    assert app_main.main() == 0


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, params=None):
        if "to_regclass" in sql:
            self._rows = [("provider_health",)] if self.conn.table_present else [(None,)]
        elif "information_schema.columns" in sql:
            self._rows = [(column,) for column in self.conn.columns]
        else:
            self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, columns, table_present=True):
        self.columns = set(columns)
        self.table_present = table_present
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    def close(self):
        self.closed = True


_PROVIDER_HEALTH_COLUMNS = {
    "provider",
    "state",
    "consecutive_failures",
    "consecutive_successes",
    "last_success_at",
    "last_failure_at",
    "last_failure_category",
    "last_error",
    "isolation_until",
    "updated_at",
}


def test_provider_health_postgres_readiness_requires_every_column(monkeypatch):
    monkeypatch.setattr(provider_health, "_SCHEMA_READY_FOR", set())
    fake = _FakeConn({"provider", "state", "updated_at"})
    monkeypatch.setattr(provider_health.storage, "_connect", lambda: (fake, "postgres"))

    with pytest.raises(RuntimeError) as error:
        provider_health.ensure_schema()

    message = str(error.value)
    assert "isolation_until" in message
    assert "phase2_lifecycle_postgres.sql" in message
    assert fake.closed is True


def test_provider_health_postgres_readiness_accepts_the_reviewed_schema(monkeypatch):
    monkeypatch.setattr(provider_health, "_SCHEMA_READY_FOR", set())
    fake = _FakeConn(_PROVIDER_HEALTH_COLUMNS)
    monkeypatch.setattr(provider_health.storage, "_connect", lambda: (fake, "postgres"))

    provider_health.ensure_schema()

    assert provider_health._SCHEMA_READY_FOR
    assert fake.closed is True


def test_provider_health_postgres_readiness_reports_a_missing_table(monkeypatch):
    monkeypatch.setattr(provider_health, "_SCHEMA_READY_FOR", set())
    fake = _FakeConn(_PROVIDER_HEALTH_COLUMNS, table_present=False)
    monkeypatch.setattr(provider_health.storage, "_connect", lambda: (fake, "postgres"))

    with pytest.raises(RuntimeError) as error:
        provider_health.ensure_schema()

    assert "provider_health table is missing" in str(error.value)
