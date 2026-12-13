"""Regression tests for same-kickoff leakage, cup settlement and uncertainty.

The headline result of the multi-market backtest has to be earned: a fixture's
selection may only use outcomes from strictly earlier kickoff timestamps, 1X2 and
double chance must settle on the 90-minute score, and the reported interval must
acknowledge correlated fixtures.
"""

from __future__ import annotations

import pytest

import multi_market_backtest as mmb


def _candidate(selection: str = "home_win", probability: float = 0.60):
    return {
        "market": "match_result",
        "selection": selection,
        "line": None,
        "probability": probability,
    }


def _fixture(key: str, kickoff: str, *, selection: str = "home_win", won: bool = True, probability: float = 0.60):
    return {
        "kickoff": kickoff,
        "fixture_key": key,
        "competition": "39",
        "season": 2025,
        "candidates": [_candidate(selection, probability)],
        "outcome": {("match_result", selection, None): won},
        "primary": None,
    }


def _decisions(summary):
    return {key: (status, selection) for key, status, selection in summary["decisions"]}


@pytest.fixture
def confident_gate(monkeypatch):
    """Evidence grade is not under test here; sample count is."""
    monkeypatch.setattr(mmb.mi, "confidence_grade", lambda metrics, min_samples=None: "HIGH")
    monkeypatch.setattr(mmb.mi, "ELIGIBLE_GRADES", ("MODERATE", "HIGH"))


# --------------------------------------------------------------------------- #
# Same-kickoff information leakage
# --------------------------------------------------------------------------- #

def test_same_kickoff_group_does_not_feed_its_own_evidence_pool(confident_gate):
    """Two fixtures at one timestamp must both miss evidence the other creates."""
    fixtures = [
        _fixture("prior", "2026-01-01T12:00:00+00:00", won=True),
        _fixture("b", "2026-01-01T15:00:00+00:00", won=True),
        # "c" would reach two samples if "b" (same kickoff) entered the pool first.
        _fixture("c", "2026-01-01T15:00:00+00:00", won=False),
    ]
    summary = mmb.evaluate_sequence(fixtures, min_samples=2, probability_floor=0.0)

    decisions = _decisions(summary)
    assert decisions["prior"][0] == "ABSTAINED"
    assert decisions["b"][0] == "ABSTAINED"
    assert decisions["c"][0] == "ABSTAINED"
    assert summary["selected"] == 0
    assert summary["abstained"] == 3
    assert summary["same_kickoff_groups"] == 1
    assert summary["same_kickoff_fixtures"] == 2


def test_flipping_one_same_kickoff_outcome_cannot_change_the_others_selection(confident_gate):
    def run(b_won: bool):
        return mmb.evaluate_sequence(
            [
                _fixture("prior", "2026-01-01T12:00:00+00:00", won=True),
                _fixture("b", "2026-01-01T15:00:00+00:00", won=b_won),
                _fixture("c", "2026-01-01T15:00:00+00:00", won=False),
            ],
            min_samples=2,
            probability_floor=0.0,
        )

    won_summary = run(True)
    lost_summary = run(False)
    assert _decisions(won_summary)["c"] == _decisions(lost_summary)["c"]
    assert _decisions(won_summary)["b"] == _decisions(lost_summary)["b"]
    # And the pair is unaffected by the order they are supplied in.
    reordered = mmb.evaluate_sequence(
        [
            _fixture("c", "2026-01-01T15:00:00+00:00", won=False),
            _fixture("b", "2026-01-01T15:00:00+00:00", won=True),
            _fixture("prior", "2026-01-01T12:00:00+00:00", won=True),
        ],
        min_samples=2,
        probability_floor=0.0,
    )
    assert _decisions(reordered) == _decisions(won_summary)


def test_evidence_from_an_earlier_kickoff_does_reach_later_fixtures(confident_gate):
    """The guard must not block legitimate evidence from strictly earlier kickoffs."""
    without_prior = mmb.evaluate_sequence(
        [_fixture("a", "2026-01-01T15:00:00+00:00")], min_samples=1, probability_floor=0.0
    )
    with_prior = mmb.evaluate_sequence(
        [
            _fixture("prior", "2026-01-01T12:00:00+00:00", won=True),
            _fixture("a", "2026-01-01T15:00:00+00:00"),
        ],
        min_samples=1,
        probability_floor=0.0,
    )
    assert _decisions(without_prior)["a"][0] == "ABSTAINED"
    assert _decisions(with_prior)["a"] == ("SELECTED", ("match_result", "home_win", None))


def test_kickoff_group_normalises_equivalent_timestamps():
    assert mmb.kickoff_group("2026-01-01T15:00:00Z") == mmb.kickoff_group("2026-01-01T16:00:00+01:00")
    assert mmb.kickoff_group("2026-01-01T15:00:00+00:00") != mmb.kickoff_group("2026-01-01T15:00:01+00:00")
    assert mmb.kickoff_group("not-a-timestamp") == "not-a-timestamp"


def test_whole_group_is_scored_before_any_outcome_enters_the_pool(confident_gate):
    """Three simultaneous fixtures: none may see another's result, all see the prior."""
    fixtures = [_fixture("prior", "2026-01-01T12:00:00+00:00", won=True)]
    for key in ("b", "c", "d"):
        fixtures.append(_fixture(key, "2026-01-01T15:00:00+00:00", won=True))
    summary = mmb.evaluate_sequence(fixtures, min_samples=2, probability_floor=0.0)
    assert summary["selected"] == 0
    assert summary["abstained"] == 4
    assert summary["same_kickoff_fixtures"] == 3
    # The pool only gained the selection after the group was fully scored.
    assert summary["evidence_pool_keys"] == 1


# --------------------------------------------------------------------------- #
# Regulation-time (90') settlement for 1X2 and double chance
# --------------------------------------------------------------------------- #

def test_extra_time_result_is_settled_on_the_regulation_score():
    graded = mmb.graded_for_fixture(2, 1, (1, 1))
    assert graded["match_result"]["outcome"] == "draw"
    assert mmb.settle("match_result", "home_win", None, graded) is False
    assert mmb.settle("match_result", "draw", None, graded) is True
    # Double chance follows the 90-minute result, not the 120-minute one.
    assert mmb.settle("double_chance", "home_or_draw", None, graded) is True
    assert mmb.settle("double_chance", "home_or_away", None, graded) is False
    # Goal markets stay on the full match score (3 goals).
    assert mmb.settle("over_under", "over", 2.5, graded) is True
    assert mmb.settle("btts", "yes", None, graded) is True
    assert mmb.settle("team_goals", "home_over_1_5", 1.5, graded) is True


def test_unrecoverable_regulation_score_excludes_result_markets_only():
    graded = mmb.graded_for_fixture(2, 1, None)
    assert graded["match_result"] is None
    assert graded["double_chance"] is None
    assert mmb.settle("match_result", "draw", None, graded) is None
    assert mmb.settle("double_chance", "home_or_draw", None, graded) is None
    assert mmb.settle("over_under", "over", 2.5, graded) is True


def test_regulation_scores_are_recovered_from_raw_payloads(monkeypatch):
    settled = [
        {"source": "api_football", "fixture_id": 1, "status_short": "AET"},
        {"source": "api_football", "fixture_id": 2, "status_short": "PEN"},
        {"source": "espn_scoreboard", "fixture_id": 3, "status_short": "AET"},
        {"source": "api_football", "fixture_id": 4, "status_short": "FT"},
    ]
    payloads = {
        ("api_football", "1"): {
            "fixture": {"status": {"short": "AET"}},
            "goals": {"home": 2, "away": 1},
            "score": {"fulltime": {"home": 1, "away": 1}, "extratime": {"home": 1, "away": 0}},
        },
        ("api_football", "2"): {
            "fixture": {"status": {"short": "PEN"}},
            "goals": {"home": 1, "away": 1},
            "score": {
                "fulltime": {"home": 1, "away": 1},
                "penalty": {"home": 4, "away": 3},
            },
        },
        ("espn_scoreboard", "3"): {"event_id": "x"},
    }
    monkeypatch.setattr(mmb.vr, "load_raw_rows", lambda sport, cutoff: payloads)

    report = mmb.regulation_score_index("football", "2026-01-01T00:00:00+00:00", settled)

    assert report["extra_time_fixtures"] == 3
    assert report["recovered"] == 2
    assert report["unrecoverable"] == 1
    assert report["regulation_goals"][("api_football", "1")] == (1, 1)
    assert report["regulation_goals"][("api_football", "2")] == (1, 1)
    assert report["regulation_goals"][("espn_scoreboard", "3")] is None
    # A 90-minute fixture is never treated as an extra-time fixture.
    assert ("api_football", "4") not in report["regulation_goals"]
    assert report["by_source"]["api_football"] == {
        "extra_time_fixtures": 2,
        "recovered": 2,
        "unrecoverable": 0,
    }
    assert report["by_source"]["espn_scoreboard"]["unrecoverable"] == 1


def test_regulation_index_does_no_extra_read_without_extra_time(monkeypatch):
    calls = []
    monkeypatch.setattr(mmb.vr, "load_raw_rows", lambda sport, cutoff: calls.append(sport) or {})

    report = mmb.regulation_score_index(
        "football",
        "2026-01-01T00:00:00+00:00",
        [{"source": "api_football", "fixture_id": 1, "status_short": "FT"}],
    )

    assert report["extra_time_fixtures"] == 0
    assert calls == []


# --------------------------------------------------------------------------- #
# Block-bootstrap uncertainty
# --------------------------------------------------------------------------- #

def test_block_bootstrap_widens_the_interval_when_blocks_are_pure():
    # 10 matchdays, each internally unanimous: 5 all-wins, 5 all-losses.
    records = []
    for index in range(10):
        won = index < 5
        for _ in range(20):
            records.append({"date": f"2026-01-{index + 1:02d}", "competition": "39", "season": 2025, "won": won})

    report = mmb.uncertainty_report(records, wins=100, samples=200)
    wilson_width = report["wilson_ci95"][1] - report["wilson_ci95"][0]
    block = report["date_block_bootstrap"]
    assert block["blocks"] == 10
    assert block["resamples"] == 2000
    assert block["point_estimate"] == pytest.approx(0.5)
    block_width = block["ci95"][1] - block["ci95"][0]
    assert block_width > wilson_width
    assert 0.0 <= block["ci95"][0] <= block["point_estimate"] <= block["ci95"][1] <= 1.0
    # One competition-season only: a block bootstrap is not estimable.
    assert report["competition_season_block_bootstrap"] is None
    assert "limitations" in report and report["limitations"]


def test_block_bootstrap_is_deterministic_for_a_fixed_seed():
    records = [
        {"date": f"2026-01-{index + 1:02d}", "competition": str(index % 3), "season": 2025, "won": index % 2 == 0}
        for index in range(12)
    ]
    first = mmb.block_bootstrap_interval(records, lambda record: record["date"])
    second = mmb.block_bootstrap_interval(records, lambda record: record["date"])
    assert first == second


def test_uncertainty_requires_at_least_two_blocks():
    records = [{"date": "2026-01-01", "competition": "39", "season": 2025, "won": True}] * 5
    assert mmb.block_bootstrap_interval(records, lambda record: record["date"]) is None
    report = mmb.uncertainty_report(records, wins=5, samples=5)
    assert report["date_block_bootstrap"] is None
    assert report["wilson_ci95"][0] > 0.0


# --------------------------------------------------------------------------- #
# End-to-end report fields
# --------------------------------------------------------------------------- #

def test_walk_forward_reports_leakage_and_settlement_accounting(monkeypatch):
    import datetime

    start = datetime.datetime(2025, 1, 1)
    teams = [f"T{index}" for index in range(8)]
    rows = []
    for index in range(500):
        rows.append(
            {
                "fixture_key": f"f{index}",
                "kickoff": (start + datetime.timedelta(hours=6 * index)).isoformat(),
                "home": teams[index % 8],
                "away": teams[(index + 1) % 8],
                "canonical_home_id": f"team_{teams[index % 8]}",
                "canonical_away_id": f"team_{teams[(index + 1) % 8]}",
                "home_score": (index * 7 + 3) % 4,
                "away_score": (index * 5 + 1) % 3,
                "league_id": "39" if index % 2 else "78",
                "season": 2025,
                "source": "test",
            }
        )
    monkeypatch.setattr(mmb.vr, "load_rows", lambda sport, cutoff: [])
    monkeypatch.setattr(mmb.vr, "terminal_only", lambda sport, loaded: [])
    monkeypatch.setattr(mmb.vr, "load_raw_rows", lambda sport, cutoff: {})
    monkeypatch.setattr(
        mmb.mt,
        "build_dataset",
        lambda sport, settled, cutoff: {"rows": rows, "fingerprint": "synthetic", "rejected": {"duplicate": 0}},
    )

    report = mmb.walk_forward_markets(
        "football", cutoff="2026-12-04T00:00:00+00:00", folds=3, eval_fraction=0.4, min_samples=5
    )

    assert report["status"] == "EVALUATED"
    assert report["settlement_rules"]["match_result"] == "regulation (90 minutes)"
    assert report["settlement_rules"]["over_under"].startswith("full match")
    assert "same_kickoff_groups_processed" in report
    assert "kickoff_groups_processed" in report
    assert report["same_kickoff_groups_processed"] <= report["kickoff_groups_processed"]
    assert report["fixtures_excluded_from_result_markets"] == 0
    assert report["regulation_scores"]["extra_time_fixtures"] == 0
    assert report["uncertainty"]["wilson_ci95"]
    assert report["uncertainty"]["date_block_bootstrap"] is not None
    assert report["selector"]["selected"] + report["selector"]["abstained"] == report["evaluated_fixtures"]
    assert report["date_range"][0] < report["date_range"][1]
    for fold in report["folds"]:
        assert "same_kickoff_groups" in fold
