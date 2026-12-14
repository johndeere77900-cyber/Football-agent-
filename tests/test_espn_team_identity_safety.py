from __future__ import annotations

import pytest

import config
import storage
import team_identity


@pytest.fixture(autouse=True)
def init_test_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_espn_identity.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_file))
    monkeypatch.setattr(config, "NEON_DATABASE_URL", None)
    monkeypatch.setattr(config, "ENVIRONMENT", "development")
    storage.init_db()


def test_espn_known_alias_resolves_to_existing_canonical():
    team_identity.register_canonical_team_identity(
        "football_team_arsenal", "Arsenal", "api_football", 1, league_id=39
    )
    cid = team_identity.bootstrap_historical_team_identity(
        "Arsenal", "espn", 999, league_id=39
    )
    assert cid == "football_team_arsenal"
    mapping = storage.get_team_identity_by_provider("football", "espn", "999")
    assert mapping is not None
    assert mapping["canonical_id"] == "football_team_arsenal"


def test_espn_unknown_team_remains_unresolved_and_creates_no_mapping():
    cid = team_identity.bootstrap_historical_team_identity(
        "Unknown ESPN Team XYZ", "espn", 12345, league_id=39
    )
    assert cid is None
    mapping = storage.get_team_identity_by_provider("football", "espn", "12345")
    assert mapping is None
    rows = storage.get_team_identities_by_normalized_name(
        "football", team_identity.normalize_team_name("Unknown ESPN Team XYZ"), 39
    )
    assert rows == [] or all(r.get("provider") != "espn" for r in rows)


def test_espn_ambiguous_name_fails_closed():
    storage.save_team_identity(
        "football", "football_team_a", "api_football", "1", "ambiguous", "Ambiguous", 39
    )
    storage.save_team_identity(
        "football", "football_team_b", "api_football", "2", "ambiguous", "Ambiguous", 39
    )
    cid = team_identity.bootstrap_historical_team_identity(
        "Ambiguous", "espn", 777, league_id=39
    )
    assert cid is None
    mapping = storage.get_team_identity_by_provider("football", "espn", "777")
    assert mapping is None


def test_espn_provider_variants_do_not_create_identity():
    for provider in ("espn_scoreboard", "espn_soccer", "espn_url"):
        cid = team_identity.bootstrap_historical_team_identity(
            "Totally Unknown FC", provider, 555, league_id=39
        )
        assert cid is None


def test_existing_trusted_provider_bootstrap_unchanged():
    cid = team_identity.bootstrap_historical_team_identity(
        "New Trusted Team", "football_data_csv", None, league_id=39
    )
    assert cid == "football_team_new_trusted_team"


def test_cross_league_isolation_still_holds():
    cid94 = team_identity.bootstrap_historical_team_identity(
        "Nacional", "football_data_csv", None, league_id=94
    )
    cid140 = team_identity.bootstrap_historical_team_identity(
        "Nacional", "espn", None, league_id=140
    )
    assert cid94 == "football_team_nacional"
    assert cid140 is None or cid140 != cid94