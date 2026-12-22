"""Regression tests for basketball model-evaluation team-key normalization.

These cover the JSON serialization boundary: params fitted with integer team
ids are serialized to JSON (keys become strings) and must still score rows
whose team ids are integers or strings.
"""

import json

import pytest

import model_training as mt


def _params(offence_keys, defence_keys=None):
    if defence_keys is None:
        defence_keys = offence_keys
    offence = {k: 1.0 for k in offence_keys}
    defence = {k: 1.0 for k in defence_keys}
    return {
        "kind": "basketball_offence_defence",
        "training_target": "final",
        "league_average_points": 110.0,
        "home_edge": 2.0,
        "offence": offence,
        "defence": defence,
        "margin_std_dev": 12.0,
    }


def test_int_ids_against_int_dict_keys():
    params = _params([1, 2])
    assert mt.predict_basketball(params, 1, 2) is not None


def test_int_ids_against_json_roundtripped_str_keys():
    params = _params([1, 2])
    rt = json.loads(json.dumps(params))
    assert mt.predict_basketball(rt, 1, 2) is not None


def test_str_ids_against_json_roundtripped_str_keys():
    params = _params(["a", "b"])
    rt = json.loads(json.dumps(params))
    assert mt.predict_basketball(rt, "a", "b") is not None


def test_mixed_incoming_int_and_str_representations():
    params = _params([1, 2])
    rt = json.loads(json.dumps(params))
    assert mt.predict_basketball(rt, 1, "2") is not None
    assert mt.predict_basketball(rt, "1", 2) is not None


def test_missing_team_returns_none():
    params = _params([1, 2])
    rt = json.loads(json.dumps(params))
    assert mt.predict_basketball(rt, 1, 999) is None


def test_unknown_team_returns_none():
    params = _params([1, 2])
    rt = json.loads(json.dumps(params))
    assert mt.predict_basketball(rt, 3, 4) is None


def test_null_and_malformed_incoming_keys_return_none():
    params = _params([1, 2])
    rt = json.loads(json.dumps(params))
    assert mt.predict_basketball(rt, None, 2) is None
    assert mt.predict_basketball(rt, True, 2) is None
    assert mt.predict_basketball(rt, "", 2) is None
    assert mt.predict_basketball(rt, 1.5, 2) is None


def test_valid_plus_malformed_param_key_rejects_entire_artifact():
    # A single malformed key must refuse the whole artifact, not be skipped.
    # None, float, empty/whitespace str are malformed keys.
    for bad_key in (None, 1.5, "", "   "):
        bad = _params([1, 2])
        bad["offence"][bad_key] = 1.0
        bad["defence"][bad_key] = 1.0
        assert mt.predict_basketball(bad, 1, 2) is None, bad_key
        assert mt._normalized_basketball_maps(bad) is None, bad_key
    # bool is malformed; use non-colliding base keys so True does not overwrite int 1.
    bad = _params([3, 4])
    bad["offence"][True] = 1.0
    bad["defence"][True] = 1.0
    assert mt.predict_basketball(bad, 3, 4) is None
    assert mt._normalized_basketball_maps(bad) is None


def test_malformed_param_key_does_not_skip_valid_entries():
    # Even when valid entries remain, one malformed key refuses the artifact.
    bad = _params([1, 2])
    bad["offence"][None] = 1.0
    bad["defence"] = {1: 1.0, 2: 1.0}
    assert mt._normalized_basketball_maps(bad) is None
    assert mt.predict_basketball(bad, 1, 2) is None


def test_normalized_key_collision_returns_none():
    params = {
        "kind": "basketball_offence_defence",
        "training_target": "final",
        "league_average_points": 110.0,
        "home_edge": 2.0,
        "offence": {"5": 1.0, 5: 2.0},
        "defence": {"5": 1.0, 5: 2.0},
        "margin_std_dev": 12.0,
    }
    assert mt.predict_basketball(params, 5, "x") is None


def test_missing_offence_entry_returns_none():
    params = _params([1, 2])
    rt = json.loads(json.dumps(params))
    # remove team 1 from offence only
    rt["offence"].pop("1", None)
    assert mt.predict_basketball(rt, 1, 2) is None


def test_missing_defence_entry_returns_none():
    params = _params([1, 2])
    rt = json.loads(json.dumps(params))
    rt["defence"].pop("1", None)
    assert mt.predict_basketball(rt, 1, 2) is None


def test_evaluate_model_scores_basketball_rows_after_json_serialization():
    params = _params([1, 2])
    rt = json.loads(json.dumps(params))
    import fixture_identity
    orig = fixture_identity.is_model_eligible
    fixture_identity.is_model_eligible = lambda row, sport: True
    try:
        rows = [
            {"home": 1, "away": 2, "home_score": 100, "away_score": 90,
             "league_id": 12, "kickoff": "2025-01-01T00:00:00+00:00",
             "status_short": "FT"},
        ]
        result = mt.evaluate_model(rt, "basketball", rows)
        assert result["samples"] == 1
        assert result["skipped_unseen_teams"] == 0
    finally:
        fixture_identity.is_model_eligible = orig


def test_candidate_incumbent_comparison_after_deserialization():
    params = _params([1, 2])
    rt = json.loads(json.dumps(params))
    # Build a minimal scored candidate and incumbent and exercise compare_candidate.
    candidate = {
        "samples": 300,
        "log_loss": 0.68,
        "by_competition": {"12": {"samples": 300, "log_loss": 0.68, "accuracy": 0.55}},
    }
    incumbent = {
        "samples": 300,
        "log_loss": 0.70,
        "by_competition": {"12": {"samples": 300, "log_loss": 0.70, "accuracy": 0.53}},
    }
    # Ensure prediction path still resolves after deserialization.
    assert mt.predict_basketball(rt, 1, 2) is not None
    decision = mt.compare_candidate(candidate, incumbent)
    assert decision["decision"] in ("candidate_better_or_equal", "retain_incumbent")


def test_repeatability_across_two_serialization_cycles():
    params = _params([1, 2])
    rt1 = json.loads(json.dumps(params))
    rt2 = json.loads(json.dumps(rt1))
    r1 = mt.predict_basketball(rt1, 1, 2)
    r2 = mt.predict_basketball(rt2, 1, 2)
    assert r1 is not None and r2 is not None
    assert r1["home_win"] == r2["home_win"]
    assert r1["expected_margin"] == r2["expected_margin"]


def test_full_evaluate_model_scoring_after_json_serialization():
    # Build a minimal eligible row population and verify scoring count.
    params = _params([1, 2])
    rt = json.loads(json.dumps(params))
    # Use model_training.evaluate_model with rows that are model-eligible.
    # fixture_identity.is_model_eligible may reject; bypass by monkeypatching.
    import fixture_identity
    orig = fixture_identity.is_model_eligible
    fixture_identity.is_model_eligible = lambda row, sport: True
    try:
        rows = [
            {"home": 1, "away": 2, "home_score": 100, "away_score": 90,
             "league_id": 12, "kickoff": "2025-01-01T00:00:00+00:00",
             "status_short": "FT"},
        ]
        result = mt.evaluate_model(rt, "basketball", rows)
        assert result["samples"] == 1
        assert result["skipped_unseen_teams"] == 0
    finally:
        fixture_identity.is_model_eligible = orig