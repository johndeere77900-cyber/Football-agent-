"""Capability promotion must be evidence-backed, field-scoped and auditable."""

import pytest

import capability_audit
import provider_registry


@pytest.fixture(autouse=True)
def _reset_registry():
    provider_registry.reset_capability_state()
    yield
    provider_registry.reset_capability_state()


def test_promotion_requires_evidence():
    with pytest.raises(ValueError, match="evidence"):
        provider_registry.record_capability_verification(
            "espn_nba", "live", ok=True, verified_fields=["score"]
        )


def test_promotion_requires_explicit_fields():
    with pytest.raises(ValueError, match="verified_fields"):
        provider_registry.record_capability_verification(
            "espn_nba", "live", ok=True, evidence="probe"
        )
    with pytest.raises(ValueError, match="at least one"):
        provider_registry.record_capability_verification(
            "espn_nba", "live", ok=True, verified_fields=[], evidence="probe"
        )


def test_promotion_refuses_a_field_the_context_does_not_declare():
    with pytest.raises(ValueError, match="does not declare"):
        provider_registry.record_capability_verification(
            "espn_nba", "live", ok=True, verified_fields=["events"], evidence="probe"
        )
    # Nothing was promoted by the refused call.
    assert not provider_registry.supports("espn_nba", "live", "score", 12)


def test_promotion_rejects_evidence_for_another_provider_or_context():
    with pytest.raises(ValueError, match="provider"):
        provider_registry.record_capability_verification(
            "espn_nba",
            "live",
            ok=True,
            verified_fields=["score"],
            evidence={"provider": "espn_soccer", "context": "live", "ref": "x"},
        )
    with pytest.raises(ValueError, match="context"):
        provider_registry.record_capability_verification(
            "espn_nba",
            "live",
            ok=True,
            verified_fields=["score"],
            evidence={"provider": "espn_nba", "context": "prematch", "ref": "x"},
        )
    with pytest.raises(ValueError, match="ref"):
        provider_registry.record_capability_verification(
            "espn_nba",
            "live",
            ok=True,
            verified_fields=["score"],
            evidence={"provider": "espn_nba", "context": "live"},
        )


def test_only_listed_fields_are_promoted():
    provider_registry.record_capability_verification(
        "espn_nba",
        "live",
        ok=True,
        verified_fields=["score"],
        evidence="in-play scoreboard score observed",
    )
    entry = provider_registry.get_provider("espn_nba")
    details = entry["capability_detail"]
    assert details["live_scoreboard_score"] == provider_registry.VERIFIED
    # The same response did not prove the clock or status parsing.
    assert details["live_period_and_clock"] == provider_registry.PARTIALLY_VERIFIED
    assert details["live_scoreboard_status"] == provider_registry.PARTIALLY_VERIFIED
    assert provider_registry.supports("espn_nba", "live", "score", 12)
    assert not provider_registry.supports("espn_nba", "live", "clock", 12)
    assert not provider_registry.supports("espn_nba", "live", "statistics", 12)


def test_cross_cutting_capabilities_need_an_explicit_route():
    provider_registry.record_capability_verification(
        "espn_nba",
        "live",
        ok=True,
        verified_fields=["score", "status", "clock"],
        verified_capabilities=[
            "repeated_live_polling",
            "live_prediction_inputs",
            "live_snapshot_persistence",
        ],
        evidence="three polling cycles and two persisted LIVE snapshots",
    )
    details = provider_registry.get_provider("espn_nba")["capability_detail"]
    for capability in (
        "repeated_live_polling",
        "live_prediction_inputs",
        "live_snapshot_persistence",
    ):
        assert details[capability] == provider_registry.VERIFIED
    # An event timeline has no route in the live context and stays unverified.
    assert details["live_event_timeline"] == provider_registry.UNVERIFIED
    with pytest.raises(ValueError, match="no route"):
        provider_registry.record_capability_verification(
            "espn_nba",
            "prematch",
            ok=True,
            verified_fields=["statistics"],
            verified_capabilities=["live_detailed_statistics"],
            evidence="misfiled evidence",
        )


def test_every_decision_is_appended_to_the_audit_trail():
    provider_registry.record_capability_verification(
        "fotmob",
        "discovery",
        ok=True,
        verified_fields=["fixtures"],
        evidence="independent probe: HTTP 200",
        evidence_source="manual probe 2026-12-02",
    )
    provider_registry.record_capability_verification(
        "fotmob",
        "discovery",
        ok=False,
        failure_category="http_401",
        evidence="probe: HTTP 401 again",
    )
    events = capability_audit.list_verification_events("fotmob", limit=10)
    assert len(events) == 2
    assert {event["ok"] for event in events} == {True, False}
    success = [event for event in events if event["ok"]][0]
    assert success["verified_fields"] == ["fixtures"]
    assert success["evidence_source"] == "manual probe 2026-12-02"

    # Replaying the identical decision is idempotent, not a duplicate row.
    provider_registry.record_capability_verification(
        "fotmob",
        "discovery",
        ok=True,
        verified_fields=["fixtures"],
        evidence="independent probe: HTTP 200",
        evidence_source="manual probe 2026-12-02",
    )
    assert len(capability_audit.list_verification_events("fotmob", limit=10)) == 2
    assert provider_registry.get_provider("fotmob")["verification_audit_persisted"] is True


def test_reset_restores_granular_capability_state():
    provider_registry.record_capability_verification(
        "espn_nba", "live", ok=True, verified_fields=["score"], evidence="probe"
    )
    assert (
        provider_registry.get_provider("espn_nba")["capability_detail"]["live_scoreboard_score"]
        == provider_registry.VERIFIED
    )
    provider_registry.reset_capability_state()
    assert (
        provider_registry.get_provider("espn_nba")["capability_detail"]["live_scoreboard_score"]
        == provider_registry.PARTIALLY_VERIFIED
    )
    assert not provider_registry.supports("espn_nba", "live", "score", 12)
