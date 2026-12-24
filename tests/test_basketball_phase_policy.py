"""Tests for the basketball phase eligibility policy."""
import fixture_identity as fi


def test_phase_allow_list():
    assert fi.basketball_phase_eligible_for_primary("regular_season") is True
    assert fi.basketball_phase_eligible_for_primary("postseason") is True
    assert fi.basketball_phase_eligible_for_primary("play_in") is False
    assert fi.basketball_phase_eligible_for_primary("preseason") is False
    assert fi.basketball_phase_eligible_for_primary("all_star") is False
    assert fi.basketball_phase_eligible_for_primary(None) is False


def test_phase_fail_closed_missing():
    assert fi.basketball_phase_of({}) is None
    assert fi.basketball_phase_reason(None) == "phase_missing"


def test_phase_reason_codes():
    assert fi.basketball_phase_reason("play_in") == "phase_play_in_excluded_pending_evaluation"
    assert fi.basketball_phase_reason("preseason") == "phase_preseason_excluded"
    assert fi.basketball_phase_reason("all_star") == "phase_all_star_excluded"
    assert fi.basketball_phase_reason("regular_season") is None


def test_phase_from_provider_provenance():
    rec = {"provider_provenance": {"season_type": "play_in"}}
    assert fi.basketball_phase_of(rec) == "play_in"


def test_phase_from_raw_payload():
    rec = {}
    raw = {"provider_provenance": {"season_type_id": 2}}
    assert fi.basketball_phase_of(rec, raw) == "regular_season"


def test_phase_no_inference_from_date():
    # Date alone must never determine phase.
    rec = {"game_date": "2025-01-01", "season": 2025}
    assert fi.basketball_phase_of(rec) is None