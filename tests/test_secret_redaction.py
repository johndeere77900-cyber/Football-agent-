"""Credential redaction: a production connection string or API key must never
reach diagnostic output, stored error state or a Telegram reply."""

import types

import pytest

import provider_health
import secret_redaction
import storage
import telegram_bot

DSN = (
    "postgresql://neondb_owner:s3cr3t-Passw0rd@ep-cool-1234.eu-central-1.aws.neon.tech/"
    "neondb?sslmode=require"
)


def test_connection_string_password_is_redacted_but_host_is_kept():
    out = secret_redaction.redact_secrets(DSN)

    assert "s3cr3t-Passw0rd" not in out
    assert "postgresql://neondb_owner:***@" in out
    # The host stays so a failure remains diagnosable without the secret.
    assert "ep-cool-1234.eu-central-1.aws.neon.tech" in out


def test_key_value_and_bearer_secrets_are_redacted():
    text = (
        "password=hunter2 api_key=abc123 Authorization: Bearer eyJhbGciOi "
        "x-apisports-key: deadbeef token=zzz"
    )
    out = secret_redaction.redact_secrets(text)

    for secret in ("hunter2", "abc123", "eyJhbGciOi", "deadbeef", "zzz"):
        assert secret not in out
    assert out.count("REDACTED") >= 5


def test_redaction_runs_before_truncation():
    out = secret_redaction.redact_secrets(DSN, limit=20)

    assert "s3cr3t" not in out
    assert "s3cr" not in out


def test_connection_failure_never_echoes_the_dsn(monkeypatch):
    def _fail(url):
        raise OSError(f"could not connect to server: {url}")

    monkeypatch.setattr(storage, "_check_production_env", lambda: None)
    monkeypatch.setattr(storage, "is_neon", lambda: True)
    monkeypatch.setattr(storage, "psycopg", types.SimpleNamespace(connect=_fail))

    with pytest.raises(RuntimeError) as excinfo:
        storage._connect()

    message = str(excinfo.value)
    assert "s3cr3t-Passw0rd" not in message
    assert "PostgreSQL connection failed" in message


def test_provider_health_and_telegram_apply_the_same_redaction():
    assert "s3cr3t-Passw0rd" not in provider_health.redact(DSN)
    assert "s3cr3t-Passw0rd" not in telegram_bot._redact(DSN)


def test_standalone_provider_token_is_redacted_without_a_label():
    out = secret_redaction.redact_secrets(
        "probe returned npg_AbCdEf123456 while dialing the endpoint"
    )

    assert "npg_AbCdEf123456" not in out
    assert "npg_REDACTED" in out


def test_query_string_password_and_exception_text_are_redacted():
    text = (
        "connect failed for postgresql://owner:pw-1234@host/neondb?password=pw-1234"
        "&sslmode=require"
    )
    out = secret_redaction.redact_secrets(text)

    assert "pw-1234" not in out
    assert "host/neondb" in out


def test_traceback_text_passed_through_redaction_keeps_no_credentials():
    import traceback

    try:
        raise RuntimeError(f"cannot open {DSN}")
    except RuntimeError as exc:
        rendered = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))

    out = secret_redaction.redact_secrets(rendered)

    assert "s3cr3t-Passw0rd" not in out
    assert "Traceback" in out


def test_none_and_empty_values_are_safe():
    assert secret_redaction.redact_secrets(None) == ""
    assert secret_redaction.redact_secrets("") == ""
