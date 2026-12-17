"""Deterministic secret and PII redactor applied before LLM calls."""

from __future__ import annotations

import re

_REDACTED_AUTH = "[REDACTED_AUTH]"
_REDACTED_TOKEN = "[REDACTED_TOKEN]"
_REDACTED_API_KEY = "[REDACTED_API_KEY]"
_REDACTED_COOKIE = "[REDACTED_COOKIE]"
_REDACTED_SECRET = "[REDACTED_SECRET]"
_REDACTED_EMAIL = "[REDACTED_EMAIL]"

_AUTHORIZATION_HEADER_RE = re.compile(
    r"(?im)\b(Authorization\s*[:=]\s*)(?:(?:Bearer|Basic|Token|ApiKey)\s+)?([^\r\n,;\"'}]+)"
)
_JSON_AUTH_RE = re.compile(
    r"(?i)([\"']authorization[\"']\s*:\s*[\"'])([^\"']+)([\"'])"
)
_BEARER_TOKEN_RE = re.compile(r"\b(Bearer\s+)(?!\[REDACTED_)[A-Za-z0-9._~+/=-]{8,}\b")
_COOKIE_HEADER_RE = re.compile(r"(?im)\b((?:Set-)?Cookie\s*[:=]\s*)([^\r\n]+)")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")
_SK_KEY_RE = re.compile(r"\bsk-(?:proj-|live-|test-)?[0-9A-Za-z_-]{16,}\b")
_PROVIDER_KEY_RE = re.compile(
    r"\b(?:tvly-[0-9A-Za-z_-]{16,}|gh[pousr]_[0-9A-Za-z]{20,}|AKIA[0-9A-Z]{16})\b"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"client[_-]?secret|password|passwd|secret|token|cookie|session[_-]?id)"
    r"(\s*[:=]\s*['\"]?)(?!\[REDACTED_)([^'\"\s&;,}\r\n]+)"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def redact_sensitive_text(text: str) -> str:
    """Deterministically mask API keys, auth headers, cookies, tokens, and emails."""
    if not text:
        return ""

    redacted = _AUTHORIZATION_HEADER_RE.sub(
        lambda m: (
            m.group(0)
            if m.group(2).lstrip().startswith("[REDACTED_")
            else f"{m.group(1)}{_REDACTED_AUTH}"
        ),
        text,
    )
    redacted = _JSON_AUTH_RE.sub(
        lambda m: (
            m.group(0)
            if m.group(2).startswith("[REDACTED_")
            else f"{m.group(1)}{_REDACTED_AUTH}{m.group(3)}"
        ),
        redacted,
    )
    redacted = _COOKIE_HEADER_RE.sub(
        lambda m: (
            m.group(0)
            if m.group(2).lstrip().startswith("[REDACTED_")
            else f"{m.group(1)}{_REDACTED_COOKIE}"
        ),
        redacted,
    )
    redacted = _BEARER_TOKEN_RE.sub(rf"\1{_REDACTED_TOKEN}", redacted)
    redacted = _JWT_RE.sub(_REDACTED_TOKEN, redacted)
    redacted = _GOOGLE_API_KEY_RE.sub(_REDACTED_API_KEY, redacted)
    redacted = _SK_KEY_RE.sub(_REDACTED_API_KEY, redacted)
    redacted = _PROVIDER_KEY_RE.sub(_REDACTED_API_KEY, redacted)
    redacted = _KV_SECRET_RE.sub(rf"\1\2{_REDACTED_SECRET}", redacted)
    redacted = _EMAIL_RE.sub(_REDACTED_EMAIL, redacted)
    return redacted
