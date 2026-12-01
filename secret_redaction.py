"""Redact credentials from any text that can reach a log or a reply.

A production connection string must never appear in command output, a stored
error message, a workflow log or a Telegram reply. Everything that formats an
exception or a configuration value for humans goes through this module.
"""

from __future__ import annotations

import re

# ``scheme://user:password@host`` - keep the scheme and the user, drop the
# password. Covers postgres/postgresql (with or without a driver suffix),
# mysql, redis and amqp URLs.
_URI_USERINFO = re.compile(
    r"(?i)\b((?:postgres(?:ql)?|mysql|rediss?|amqps?)(?:\+[\w]+)?://)"
    r"([^:/@\s]+):([^@\s/]+)@"
)

# ``password=...``, ``api_key: ...``, ``token=...`` and the provider-specific
# header names used by the retired and active adapters.
_KEYED_SECRETS = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|apikey|key|auth|"
    r"authorization|x-apisports-key|x-rapidapi-key)\b"
    r"(\s*[=:]\s*)"
    r"([\"']?)"
    r"([^\s&,;\"']+)"
    r"([\"']?)"
)

_BEARER = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-]+")

# Provider-issued passwords that appear standalone, with no ``password=`` label
# to anchor on (Neon role passwords start with ``npg_``). A bare token pasted
# into a diagnostic or an error string must not survive either.
_STANDALONE_TOKEN = re.compile(r"(?i)\b(npg_[A-Za-z0-9]{6,})\b")


def _uri_userinfo(match: "re.Match[str]") -> str:
    return f"{match.group(1)}{match.group(2)}:***@"


def _keyed(match: "re.Match[str]") -> str:
    return f"{match.group(1)}{match.group(2)}{match.group(3)}REDACTED{match.group(5)}"


def redact_secrets(text, limit=None):
    """Return ``text`` with credentials replaced, optionally truncated.

    Redaction happens before truncation so a cut can never leave a fragment of
    a password visible.
    """
    value = "" if text is None else str(text)
    value = _URI_USERINFO.sub(_uri_userinfo, value)
    value = _STANDALONE_TOKEN.sub("npg_REDACTED", value)
    value = _BEARER.sub(r"\1REDACTED", value)
    value = _KEYED_SECRETS.sub(_keyed, value)
    if limit is not None:
        value = value[: int(limit)]
    return value


__all__ = ["redact_secrets"]
