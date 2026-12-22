import fixture_identity as fi
import team_identity as ti


def test_football_canonical_gap_report_counts():
    rows = [
        {"home_team_id": "1", "away_team_id": "2", "canonical_home_id": "c1", "canonical_away_id": "c2"},
        {"home_team_id": None, "away_team_id": "2", "canonical_home_id": None, "canonical_away_id": "c2"},
        {"home_team_id": "3", "away_team_id": "3", "canonical_home_id": "c3", "canonical_away_id": "c3"},
    ]
    report = fi.football_canonical_gap_report(rows)
    assert report["input_rows"] == 3
    assert report["missing_canonical_home"] == 1
    assert report["missing_provider_home"] == 1
    assert report["missing_provider_away"] == 0


def test_football_canonical_gap_report_empty():
    assert fi.football_canonical_gap_report([]) == {
        "input_rows": 0,
        "missing_canonical_home": 0,
        "missing_canonical_away": 0,
        "missing_provider_home": 0,
        "missing_provider_away": 0,
        "unresolved": 0,
        "quarantined": 0,
    }


def test_basketball_cross_source_duplicates_detects():
    rows = [
        {"source": "espn_url", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
        {"source": "espn_nba", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
    ]
    dups = fi.basketball_cross_source_duplicates(rows)
    assert len(dups) == 1
    assert set(dups[0]["sources"]) == {"espn_url", "espn_nba"}


def test_basketball_cross_source_duplicates_none_for_single_source():
    rows = [
        {"source": "espn_url", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
        {"source": "espn_url", "league_id": 12, "game_date": "2025-01-02T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
    ]
    assert fi.basketball_cross_source_duplicates(rows) == []


def test_verify_basketball_aliases_clean():
    configured = {("a", 12): "Los Angeles Lakers", ("b", 12): "Boston Celtics"}
    verified = {("a", 12), ("b", 12)}
    assert ti.verify_basketball_aliases(configured, verified) == []


def test_verify_basketball_aliases_reports_unverified():
    configured = {("a", 12): "Los Angeles Lakers"}
    verified = set()
    issues = ti.verify_basketball_aliases(configured, verified)
    assert any(i["issue"] == "configured_but_unverified" for i in issues)


def test_verify_basketball_aliases_reports_verified_not_configured():
    configured = {}
    verified = {("x", 12)}
    issues = ti.verify_basketball_aliases(configured, verified)
    assert any(i["issue"] == "verified_alias_not_configured" for i in issues)


def test_verify_basketball_aliases_reports_empty_target():
    configured = {("a", 12): ""}
    verified = {("a", 12)}
    issues = ti.verify_basketball_aliases(configured, verified)
    assert any(i["issue"] == "empty_target" for i in issues)


def test_verify_basketball_aliases_reports_collision():
    configured = {("a", 12): "Lakers", ("b", 12): "Lakers"}
    verified = {("a", 12), ("b", 12)}
    issues = ti.verify_basketball_aliases(configured, verified)
    assert any(i["issue"] == "multiple_aliases_same_canonical" for i in issues)

def test_basketball_cross_source_duplicates_same_orientation():
    rows = [
        {"source": "espn_url", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
        {"source": "espn_nba", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
    ]
    dups = fi.basketball_cross_source_duplicates(rows)
    assert len(dups) == 1


def test_basketball_cross_source_duplicates_reversed_orientation_and_scores():
    rows = [
        {"source": "espn_url", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
        {"source": "espn_nba", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 2, "away_team_id": 1, "home_points": 90, "away_points": 100},
    ]
    dups = fi.basketball_cross_source_duplicates(rows)
    assert len(dups) == 1
    assert set(dups[0]["sources"]) == {"espn_url", "espn_nba"}


def test_basketball_cross_source_duplicates_different_scores_not_duplicate():
    rows = [
        {"source": "espn_url", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
        {"source": "espn_nba", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 101, "away_points": 90},
    ]
    assert fi.basketball_cross_source_duplicates(rows) == []


def test_basketball_cross_source_duplicates_different_competition_not_duplicate():
    rows = [
        {"source": "espn_url", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
        {"source": "espn_nba", "league_id": 13, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
    ]
    assert fi.basketball_cross_source_duplicates(rows) == []


def test_basketball_cross_source_duplicates_different_kickoff_not_duplicate():
    rows = [
        {"source": "espn_url", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
        {"source": "espn_nba", "league_id": 12, "game_date": "2025-01-02T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
    ]
    assert fi.basketball_cross_source_duplicates(rows) == []


def test_basketball_cross_source_duplicates_same_source_not_reported():
    rows = [
        {"source": "espn_url", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
        {"source": "espn_url", "league_id": 12, "game_date": "2025-01-01T00:00:00+00:00",
         "home_team_id": 1, "away_team_id": 2, "home_points": 100, "away_points": 90},
    ]
    assert fi.basketball_cross_source_duplicates(rows) == []
