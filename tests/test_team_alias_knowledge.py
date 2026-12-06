"""Canonical team alias knowledge and competition coverage."""

import config
import storage
import team_alias_knowledge
import team_identity


def _reset_caches():
    team_alias_knowledge._ALIAS_CACHE.clear()
    team_alias_knowledge._SCHEMA_STATUS_CACHE.clear()
    team_alias_knowledge._SCHEMA_READY_FOR.clear()


def test_alias_registry_round_trip_on_sqlite():
    storage.init_db()
    _reset_caches()
    status = team_alias_knowledge.ensure_schema()
    assert status["mode"] == "table"
    assert status["table_present"] is True

    result = team_alias_knowledge.record_alias(
        "football",
        "football_team_test_united",
        "Test United FC",
        league_id=39,
        alias_source="manual",
        verification_status="verified",
    )
    assert result["recorded"] is True
    assert result["normalized_alias"] == "test united"

    assert (
        team_alias_knowledge.resolve_alias("football", "Test United", 39)
        == "football_team_test_united"
    )
    rows = team_alias_knowledge.alias_rows("football", refresh=True)
    assert any(row["canonical_id"] == "football_team_test_united" for row in rows)


def test_alias_conflict_is_reported_not_overwritten():
    storage.init_db()
    _reset_caches()
    team_alias_knowledge.ensure_schema()
    first = team_alias_knowledge.record_alias(
        "football", "football_team_alpha", "Shared Name", league_id=39
    )
    assert first["recorded"] is True
    second = team_alias_knowledge.record_alias(
        "football", "football_team_beta", "Shared Name", league_id=39
    )
    assert second["recorded"] is False
    assert second["reason"] == "alias_conflict"
    assert second["existing_canonical_id"] == "football_team_alpha"
    # The original binding survives.
    rows = [
        row
        for row in team_alias_knowledge.alias_rows("football", refresh=True)
        if row["normalized_alias"] == "shared name"
    ]
    assert {row["canonical_id"] for row in rows} == {"football_team_alpha"}


def test_ambiguous_alias_fails_closed(monkeypatch):
    storage.init_db()
    _reset_caches()
    team_alias_knowledge.ensure_schema()
    # Two different canonical teams claiming the same name in the same scope but
    # under different providers must not silently pick one.
    team_alias_knowledge.record_alias(
        "football", "football_team_city_a", "City", league_id=39
    )
    team_alias_knowledge.record_alias(
        "football",
        "football_team_city_b",
        "City",
        league_id=39,
        provider="other_provider",
        provider_team_id="999",
    )
    assert team_alias_knowledge.resolve_alias("football", "City", 39) is None

    monkeypatch.setattr(config, "FOOTBALL_CANONICAL_TEAM_ALIASES", {})
    monkeypatch.setattr(
        "sports_knowledge.participant_alias_entries", lambda sport: {}
    )
    assert (
        team_identity.resolve_canonical_team_id(
            raw_name="City",
            provider="api_football",
            provider_team_id=1234,
            league_id=39,
            sport="football",
            auto_register=False,
        )
        is None
    )


def test_resolver_uses_alias_registry_when_config_has_no_entry(monkeypatch):
    storage.init_db()
    _reset_caches()
    team_alias_knowledge.ensure_schema()
    monkeypatch.setattr(config, "FOOTBALL_CANONICAL_TEAM_ALIASES", {})
    monkeypatch.setattr(
        "sports_knowledge.participant_alias_entries", lambda sport: {}
    )
    team_alias_knowledge.record_alias(
        "football",
        "football_team_registry_only",
        "Registry Only Athletic",
        league_id=39,
    )
    resolved = team_identity.resolve_canonical_team_id(
        raw_name="Registry Only Athletic",
        provider="api_football",
        provider_team_id=4201,
        league_id=39,
        sport="football",
        auto_register=False,
    )
    assert resolved == "football_team_registry_only"


def test_basketball_alias_is_sport_scoped(monkeypatch):
    storage.init_db()
    _reset_caches()
    team_alias_knowledge.ensure_schema()
    monkeypatch.setattr(config, "BASKETBALL_CANONICAL_TEAM_ALIASES", {})
    monkeypatch.setattr(
        "sports_knowledge.participant_alias_entries", lambda sport: {}
    )
    team_alias_knowledge.record_alias(
        "basketball",
        "basketball_team_test_hoops",
        "TST",
        league_id=12,
    )
    assert (
        team_alias_knowledge.resolve_alias("basketball", "TST", 12)
        == "basketball_team_test_hoops"
    )
    # The same abbreviation in football must not resolve.
    assert team_alias_knowledge.resolve_alias("football", "TST", 12) is None


def test_coverage_report_is_read_only_and_shaped():
    storage.init_db()
    _reset_caches()
    report = team_alias_knowledge.coverage("football")
    assert report["mutated"] is False
    assert report["sport"] == "football"
    assert report["totals"]["known_teams"] >= 0
    competition_ids = {row["league_id"] for row in report["competitions"]}
    assert competition_ids == set(config.ALLOWED_LEAGUE_IDS)
    for row in report["competitions"]:
        assert "unresolved_names" in row
        assert "teams_with_verified_provider_alias" in row
        assert "coverage_pct" in row


def test_derived_mode_is_used_when_table_is_absent():
    """Without the durable table the registry still holds real knowledge."""
    storage.init_db()
    _reset_caches()
    rows = team_alias_knowledge._derived_rows("football")
    assert rows, "configured and catalogue aliases must still be available"
    assert all(row["alias_source"] in team_alias_knowledge.VALID_SOURCES for row in rows)


def test_probe_reports_unresolved_names_honestly():
    storage.init_db()
    _reset_caches()
    results = team_alias_knowledge.probe(["Completely Unknown Athletic Club 12345"])
    assert len(results) == 1
    assert results[0]["resolved"] is False
    assert results[0]["canonical_id"] is None
