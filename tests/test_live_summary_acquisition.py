"""Live soccer statistics/events come from the summary feed, behind its own gate."""

import pytest

import live_lifecycle
import live_providers
import provider_registry

SUMMARY = {
    "boxscore": {
        "teams": [
            {
                "homeAway": "home",
                "statistics": [
                    {"name": "possessionPct", "displayValue": "36.1"},
                    {"name": "totalShots", "displayValue": "14"},
                    {"name": "shotsOnTarget", "displayValue": "4"},
                    {"name": "wonCorners", "displayValue": "5"},
                    {"name": "yellowCards", "displayValue": "2"},
                    {"name": "expectedGoals", "displayValue": None},
                ],
            },
            {
                "homeAway": "away",
                "statistics": [
                    {"name": "possessionPct", "displayValue": "63.9"},
                    {"name": "totalShots", "displayValue": "21"},
                ],
            },
        ]
    },
    "commentary": [
        {"id": "1", "sequence": 1, "time": {"period": 1, "displayValue": "12'"}, "text": "Kick off"},
        {"id": "2", "sequence": 2, "time": {"period": 1, "displayValue": "45'"}, "text": None},
    ],
}


@pytest.fixture(autouse=True)
def _reset_registry():
    provider_registry.reset_capability_state()
    yield
    provider_registry.reset_capability_state()


def test_statistics_keep_provider_values_and_never_invent_missing_ones():
    statistics = live_providers._summary_statistics(SUMMARY)
    assert statistics["home"]["possessionPct"] == "36.1"
    assert statistics["away"]["totalShots"] == "21"
    # A statistic with no display value stays absent; it is never coerced to 0.
    assert "expectedGoals" not in statistics["home"]


def test_events_skip_items_without_text():
    events = live_providers._summary_events(SUMMARY)
    assert len(events) == 1
    assert events[0]["clock"] == "12'"
    assert events[0]["period"] == 1


def test_summary_returns_none_when_the_payload_has_nothing_verified(monkeypatch):
    monkeypatch.setattr(live_providers, "_get_json", lambda url: {"boxscore": {"teams": []}})
    assert live_providers.espn_soccer_live_summary(39, 123) is None
    # An unknown competition is refused rather than requested blindly.
    assert live_providers.espn_soccer_live_summary(9999, 123) is None


def test_summary_provenance_is_attached_to_parsed_fields(monkeypatch):
    monkeypatch.setattr(live_providers, "_get_json", lambda url: SUMMARY)
    summary = live_providers.espn_soccer_live_summary(39, 123)
    assert summary["provider"] == "espn_soccer"
    assert summary["has_statistics"] is True
    assert summary["has_events"] is True
    assert summary["parser_version"] == live_providers.ESPN_SUMMARY_PARSER_VERSION


def test_live_cycle_does_not_request_summary_until_the_capability_is_verified(monkeypatch):
    monkeypatch.setattr(
        live_providers,
        "espn_soccer_fixture",
        lambda league_id, fixture_id, kickoff: {"fixture": {"id": fixture_id}, "retrieved_at": "now"},
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("summary must not be requested before verification")

    monkeypatch.setattr(live_providers, "espn_soccer_live_summary", forbidden)
    payload = live_lifecycle._fetch_result("football", "espn_soccer", 123, 39, "2026-12-02T19:30:00+00:00")
    assert payload is not None
    assert "statistics" not in payload


def test_verified_live_statistics_are_merged_with_their_own_provenance(monkeypatch):
    monkeypatch.setattr(
        live_providers,
        "espn_soccer_fixture",
        lambda league_id, fixture_id, kickoff: {"fixture": {"id": fixture_id}, "retrieved_at": "now"},
    )
    provider_registry.record_capability_verification(
        "espn_soccer",
        "live",
        ok=True,
        verified_fields=["statistics"],
        evidence={"provider": "espn_soccer", "context": "live", "ref": "test summary boxscore"},
    )
    monkeypatch.setattr(live_providers, "espn_soccer_live_summary", lambda league_id, fixture_id: {
        "provider": "espn_soccer",
        "statistics": {"home": {"totalShots": "14"}},
        "events": [{"clock": "12'", "text": "Kick off"}],
        "retrieved_at": "2026-12-02T20:00:00+00:00",
        "parser_version": live_providers.ESPN_SUMMARY_PARSER_VERSION,
    })
    payload = live_lifecycle._fetch_result("football", "espn_soccer", 123, 39, "2026-12-02T19:30:00+00:00")
    assert payload["statistics"]["home"]["totalShots"] == "14"
    assert payload["events"][0]["text"] == "Kick off"
    assert payload["statistics_provenance"]["endpoint"] == "summary"
    # The scoreboard fields are untouched by the enrichment.
    assert payload["fixture"]["id"] == 123


def test_summary_failure_never_breaks_the_scoreboard_poll(monkeypatch):
    monkeypatch.setattr(
        live_providers,
        "espn_soccer_fixture",
        lambda league_id, fixture_id, kickoff: {"fixture": {"id": fixture_id}, "retrieved_at": "now"},
    )
    provider_registry.record_capability_verification(
        "espn_soccer",
        "live",
        ok=True,
        verified_fields=["statistics"],
        evidence={"provider": "espn_soccer", "context": "live", "ref": "test summary boxscore"},
    )

    def boom(*args, **kwargs):
        raise OSError("summary endpoint timed out")

    monkeypatch.setattr(live_providers, "espn_soccer_live_summary", boom)
    payload = live_lifecycle._fetch_result("football", "espn_soccer", 123, 39, "2026-12-02T19:30:00+00:00")
    assert payload is not None
    assert "statistics" not in payload
