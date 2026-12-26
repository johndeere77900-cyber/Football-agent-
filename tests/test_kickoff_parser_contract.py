"""Input contract of ``time_utils.parse_kickoff_utc``.

The kickoff parser is the one normalisation boundary used by basketball training
and evaluation, so its accepted input is part of its contract: a *string* that
names an instant. It refuses every non-string value, including a timezone-aware
``datetime``, because a caller that builds a datetime has already chosen a
picture of time and must say so at its own boundary. The same checks pin the
date-only and offset rules, and confirm the general-purpose
``parse_utc_datetime`` was not changed by them.
"""

from __future__ import annotations

import datetime as _dt

import time_utils

UTC = _dt.timezone.utc


def test_aware_datetime_is_rejected():
    aware = _dt.datetime(2025, 1, 1, 0, 0, tzinfo=UTC)
    assert time_utils.parse_kickoff_utc(aware) is None


def test_non_utc_aware_datetime_is_rejected():
    aware = _dt.datetime(2025, 1, 1, 1, 0, tzinfo=_dt.timezone(_dt.timedelta(hours=1)))
    assert time_utils.parse_kickoff_utc(aware) is None


def test_naive_datetime_is_rejected():
    assert time_utils.parse_kickoff_utc(_dt.datetime(2025, 1, 1, 0, 0)) is None


def test_boolean_is_rejected():
    assert time_utils.parse_kickoff_utc(True) is None
    assert time_utils.parse_kickoff_utc(False) is None


def test_numeric_value_is_rejected():
    assert time_utils.parse_kickoff_utc(1735689600) is None
    assert time_utils.parse_kickoff_utc(1735689600.0) is None


def test_missing_and_empty_values_are_rejected():
    assert time_utils.parse_kickoff_utc(None) is None
    assert time_utils.parse_kickoff_utc("") is None
    assert time_utils.parse_kickoff_utc("   ") is None


def test_date_only_string_is_utc_midnight():
    assert time_utils.parse_kickoff_utc("2025-01-13") == _dt.datetime(2025, 1, 13, tzinfo=UTC)


def test_z_and_zero_offset_are_the_same_instant():
    z = time_utils.parse_kickoff_utc("2025-01-01T00:00:00Z")
    zero = time_utils.parse_kickoff_utc("2025-01-01T00:00:00+00:00")
    assert z == zero == _dt.datetime(2025, 1, 1, tzinfo=UTC)


def test_non_zero_offsets_are_normalised_to_utc():
    plus_one = time_utils.parse_kickoff_utc("2025-01-01T01:00:00+01:00")
    minus_five = time_utils.parse_kickoff_utc("2024-12-31T19:00:00-05:00")
    assert plus_one == _dt.datetime(2025, 1, 1, tzinfo=UTC)
    assert minus_five == _dt.datetime(2025, 1, 1, tzinfo=UTC)


def test_naive_timestamp_string_is_rejected():
    assert time_utils.parse_kickoff_utc("2025-01-01T00:00:00") is None
    assert time_utils.parse_kickoff_utc("2025-01-01 00:00:00") is None


def test_malformed_string_is_rejected():
    assert time_utils.parse_kickoff_utc("not-a-timestamp") is None


def test_general_parser_still_accepts_aware_datetime():
    """The specialised kickoff contract must not narrow ``parse_utc_datetime``."""
    aware = _dt.datetime(2025, 1, 1, 1, 0, tzinfo=_dt.timezone(_dt.timedelta(hours=1)))
    assert time_utils.parse_utc_datetime(aware) == _dt.datetime(2025, 1, 1, tzinfo=UTC)
    assert time_utils.parse_utc_datetime(_dt.datetime(2025, 1, 1, 0, 0)) is None
