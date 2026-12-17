"""Deterministic runtime log parser, classifier, and signature fingerprinter."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from sdlc_rag_mcp.redactor import redact_sensitive_text

ErrorCategory = Literal[
    "http_4xx",
    "http_5xx",
    "rate_limit_429",
    "timeout",
    "cloudflare",
    "guardrail",
    "exception",
    "warning",
]

VALID_CATEGORIES: frozenset[str] = frozenset(
    {
        "http_4xx",
        "http_5xx",
        "rate_limit_429",
        "timeout",
        "cloudflare",
        "guardrail",
        "exception",
        "warning",
    }
)

_SEVERITY_ORDER: dict[str, int] = {
    "exception": 0,
    "http_5xx": 1,
    "rate_limit_429": 2,
    "timeout": 3,
    "cloudflare": 4,
    "http_4xx": 5,
    "guardrail": 6,
    "warning": 7,
}

# Matches standard pipe-delimited logs: `2026-12-17 05:24:25 | WARNING  | src.runner | ...`
_PIPE_LOG_RE = re.compile(
    r"^\s*\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s*\|\s*"
    r"(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL|EXCEPTION)\s*\|\s*"
    r"([^|]+?)\s*\|\s*(.*)$"
)
# Matches bracketed/colon logs: `2026-12-17 05:24:25 WARNING [src.runner] ...` or `ERROR:logger:msg`
_ALT_LOG_RE = re.compile(
    r"^\s*(?:\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s+)?"
    r"(?:\[)?(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL|EXCEPTION)(?:\])?"
    r"[\s:]+(?:\[?([A-Za-z0-9_.-]+)\]?[\s:]+)?(.*)$"
)
_HTTPX_FAILURE_RE = re.compile(r'"HTTP/\d(?:\.\d)?\s+(429|5\d\d)\b')
_TRACEBACK_START_RE = re.compile(r"^\s*Traceback \(most recent call last\):")
_RAW_EXCEPTION_RE = re.compile(r"^\s*[A-Z][A-Za-z0-9_]*(?:Error|Exception):\s+")

_URL_RE = re.compile(r"https?://[^\s)\]'\"<>]+")
_CLOUDFLARE_RE = re.compile(
    r"\b(?:cloudflare|cf-turnstile|turnstile|bot challenge|attention required|just a moment|captcha)\b",
    re.IGNORECASE,
)
_GUARDRAIL_RE = re.compile(
    r"\b(?:guardrail|blocked click|submission blocked|safety policy)\b",
    re.IGNORECASE,
)
_RATE_LIMIT_429_RE = re.compile(
    r"\b429\b|resource_exhausted|too many requests|rate[-_\s]?limit",
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(
    r"\b(?:timeout|timed out|deadline exceeded|TimeoutError)\b",
    re.IGNORECASE,
)
_HTTP_5XX_RE = re.compile(
    r'\bHTTP(?:/\d(?:\.\d)?)?\s+5\d\d\b|"HTTP/\d(?:\.\d)?\s+5\d\d\b|'
    r"\bstatus(?:_code)?[=:\s]+5\d\d\b|\b50[0234]\b|"
    r"\b(?:service unavailable|bad gateway|gateway timeout|UNAVAILABLE)\b",
    re.IGNORECASE,
)
_HTTP_4XX_RE = re.compile(
    r'\bHTTP(?:/\d(?:\.\d)?)?\s+4\d\d\b|"HTTP/\d(?:\.\d)?\s+4\d\d\b|'
    r"\bstatus(?:_code)?[=:\s]+4\d\d\b|\b40[0134]\b|\b410\b|"
    r"\b(?:page not found|no longer accepting applications|no longer available|"
    r"listing removed|expired/missing listing)\b",
    re.IGNORECASE,
)
_EXCEPTION_RE = re.compile(
    r"Traceback \(most recent call last\)|\b[A-Z][A-Za-z0-9_]*(?:Error|Exception)\b:"
)

_SINGLE_QUOTED_RE = re.compile(r"'[^']*'")
_DOUBLE_QUOTED_RE = re.compile(r'"[^"]*"')
_FIELD_ID_RE = re.compile(r"\bf_\d+\b")
_UUID_HEX_RE = re.compile(r"\b[0-9a-f]{8,}\b", re.IGNORECASE)
_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?(?:ms|s)\b", re.IGNORECASE)
_LINE_NUM_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_LARGE_NUM_RE = re.compile(r"\b\d{4,}\b")
_ACTION_PARENS_RE = re.compile(r"(Action\s+\w+\s+on\s+f_<id>\s*)\([^)]*\)")
_WS_RE = re.compile(r"\s+")

_ACTIONABLE_LEVELS = frozenset({"WARNING", "WARN", "ERROR", "CRITICAL", "FATAL", "EXCEPTION"})


@dataclass(frozen=True)
class ParsedErrorGroup:
    """Aggregated error/warning group keyed by normalized signature."""

    signature: str
    category: str
    count: int
    sample_line: str
    domains: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.category not in VALID_CATEGORIES:
            raise ValueError(f"Unsupported error category: {self.category!r}")
        if self.count < 1:
            raise ValueError(f"ParsedErrorGroup.count must be >= 1, got {self.count}")


@dataclass
class _LogEntry:
    level: str
    logger_name: str
    first_line: str
    body_lines: list[str]

    @property
    def full_text(self) -> str:
        return "\n".join(self.body_lines)


def _extract_domains(text: str) -> set[str]:
    domains: set[str] = set()
    for raw_url in _URL_RE.findall(text):
        cleaned_url = raw_url.rstrip(".,;:!?")
        host = (urlparse(cleaned_url).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host:
            domains.add(host)
    return domains


def _classify_entry(entry: _LogEntry) -> str:
    text = entry.full_text
    if _CLOUDFLARE_RE.search(text):
        return "cloudflare"
    if _GUARDRAIL_RE.search(text):
        return "guardrail"
    if _RATE_LIMIT_429_RE.search(text):
        return "rate_limit_429"
    if _TIMEOUT_RE.search(text):
        return "timeout"
    if _HTTP_5XX_RE.search(text):
        return "http_5xx"
    if _HTTP_4XX_RE.search(text):
        return "http_4xx"
    if entry.level in {"ERROR", "CRITICAL", "FATAL", "EXCEPTION"} or _EXCEPTION_RE.search(text):
        return "exception"
    return "warning"


def _normalize_signature(entry: _LogEntry, category: str) -> str:
    text = redact_sensitive_text(entry.first_line)
    text = _URL_RE.sub("<url>", text)
    text = _FIELD_ID_RE.sub("f_<id>", text)
    text = _ACTION_PARENS_RE.sub(r"\1(<target>)", text)
    text = _SINGLE_QUOTED_RE.sub("'<str>'", text)
    text = _DOUBLE_QUOTED_RE.sub('"<str>"', text)
    text = _UUID_HEX_RE.sub("<hex>", text)
    text = _DURATION_RE.sub("<dur>", text)
    text = _LINE_NUM_RE.sub("line <num>", text)
    text = _LARGE_NUM_RE.sub("<num>", text)
    text = _WS_RE.sub(" ", text).strip().lower()

    if len(text) > 160:
        text = text[:157].rstrip() + "..."

    logger_part = entry.logger_name.strip().lower() if entry.logger_name else "root"
    return f"{category}:{logger_part}:{text}"


def _parse_header_line(line: str) -> tuple[str, str, str] | None:
    pipe_match = _PIPE_LOG_RE.match(line)
    if pipe_match:
        level, logger_name, message = pipe_match.groups()
        return level.upper(), logger_name.strip(), message.strip()

    alt_match = _ALT_LOG_RE.match(line)
    if alt_match:
        level, logger_name, message = alt_match.groups()
        return level.upper(), (logger_name or "root").strip(), message.strip()

    return None


def _is_actionable(level: str, message: str) -> bool:
    if level in _ACTIONABLE_LEVELS:
        return True
    if _HTTPX_FAILURE_RE.search(message):
        return True
    return False


def _iter_actionable_entries(lines: list[str]) -> list[_LogEntry]:
    entries: list[_LogEntry] = []
    active_entry: _LogEntry | None = None

    for raw_line in lines:
        stripped = raw_line.rstrip("\r\n")
        header = _parse_header_line(stripped)
        if header is not None:
            if active_entry is not None:
                entries.append(active_entry)
                active_entry = None

            level, logger_name, message = header
            if _is_actionable(level, message):
                active_entry = _LogEntry(
                    level=level,
                    logger_name=logger_name,
                    first_line=message,
                    body_lines=[message],
                )
            continue

        if active_entry is not None:
            if stripped.strip():
                active_entry.body_lines.append(stripped)
            else:
                entries.append(active_entry)
                active_entry = None
            continue

        if _TRACEBACK_START_RE.match(stripped) or _RAW_EXCEPTION_RE.match(stripped):
            active_entry = _LogEntry(
                level="EXCEPTION",
                logger_name="root",
                first_line=stripped.strip(),
                body_lines=[stripped.strip()],
            )

    if active_entry is not None:
        entries.append(active_entry)

    return entries


def parse_and_group_logs(logs_dir: Path, *, limit_files: int = 5) -> list[ParsedErrorGroup]:
    """Parse the newest ``limit_files`` log files and group repeated errors by signature."""
    resolved_dir = Path(logs_dir)
    if limit_files <= 0 or not resolved_dir.is_dir():
        return []

    log_files = sorted(
        resolved_dir.glob("*.log"),
        key=lambda p: (p.name, p.stat().st_mtime),
        reverse=True,
    )[:limit_files]

    counts: dict[str, int] = defaultdict(int)
    categories: dict[str, str] = {}
    samples: dict[str, str] = {}
    domains_map: dict[str, set[str]] = defaultdict(set)

    for log_path in log_files:
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue

        for entry in _iter_actionable_entries(lines):
            category = _classify_entry(entry)
            signature = _normalize_signature(entry, category)
            counts[signature] += 1
            categories.setdefault(signature, category)
            if signature not in samples:
                samples[signature] = redact_sensitive_text(entry.first_line)
            domains_map[signature].update(_extract_domains(entry.full_text))

    groups = [
        ParsedErrorGroup(
            signature=signature,
            category=categories[signature],
            count=count,
            sample_line=samples[signature],
            domains=tuple(sorted(domains_map[signature])),
        )
        for signature, count in counts.items()
    ]

    groups.sort(
        key=lambda g: (-g.count, _SEVERITY_ORDER.get(g.category, 99), g.signature)
    )
    return groups
