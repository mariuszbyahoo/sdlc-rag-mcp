"""Deterministic job-hunter runner and compact log-report parser (zero LLM calls)."""

from __future__ import annotations

import re
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sdlc_rag_mcp.config import ProjectProfile
from sdlc_rag_mcp.rag.log_analyzer import (
    _CLOUDFLARE_RE,
    _NEEDS_VERIFICATION_RE,
    _PREFILTER_RE,
    _RATE_LIMIT_429_RE,
    _UNAVAILABLE_503_RE,
    _extract_domain,
)
from sdlc_rag_mcp.redactor import redact_sensitive_text

_LOCATION_SKIP_RE = re.compile(r"Location/work-authorization skip\b", re.IGNORECASE)
_RUN_SUMMARY_KV_RE = re.compile(
    r"\b(evaluated|qualified|rejected|needs_verification|prefiltered|duplicates|failed)=(\d+)\b"
)


def resolve_log_path(logs_dir: Path, log_file: str = "latest") -> Path:
    """Resolve a log path strictly inside ``logs_dir`` while blocking path traversal."""
    if not logs_dir.is_dir():
        raise FileNotFoundError(f"Logs directory does not exist: {logs_dir}")

    requested = (log_file or "latest").strip()
    if requested == "latest":
        candidates = sorted(
            logs_dir.glob("*.log"),
            key=lambda p: (p.name, p.stat().st_mtime),
            reverse=True,
        )
        if not candidates:
            raise FileNotFoundError(f"No .log files found in {logs_dir}")
        return candidates[0]

    if "/" in requested or "\\" in requested or ".." in requested or Path(requested).name != requested:
        raise ValueError(f"Invalid log_file path (traversal not allowed): {log_file!r}")

    logs_root = logs_dir.resolve()
    target = (logs_root / requested).resolve()
    if target.parent != logs_root:
        raise ValueError(f"Invalid log_file path (outside logs_dir): {log_file!r}")
    if not target.is_file():
        raise FileNotFoundError(f"Log file not found: {target}")
    return target


def parse_run_report(logs_dir: Path, *, log_file: str = "latest") -> dict[str, Any]:
    """Deterministically parse a single run log into a compact JSON-serializable summary."""
    log_path = resolve_log_path(logs_dir, log_file)
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()

    dead_domains: Counter[str] = Counter()
    cloudflare_domains: Counter[str] = Counter()
    prefilter_reasons: Counter[str] = Counter()
    rate_limit_429 = 0
    unavailable_503 = 0
    location_skips = 0
    summary_counts: dict[str, int] = {}

    for line in lines:
        if _NEEDS_VERIFICATION_RE.search(line):
            domain = _extract_domain(line)
            if domain:
                dead_domains[domain] += 1
        if _CLOUDFLARE_RE.search(line):
            domain = _extract_domain(line)
            if domain:
                cloudflare_domains[domain] += 1
        if _LOCATION_SKIP_RE.search(line):
            location_skips += 1
        if _RATE_LIMIT_429_RE.search(line):
            rate_limit_429 += 1
        if _UNAVAILABLE_503_RE.search(line):
            unavailable_503 += 1
        prefilter_match = _PREFILTER_RE.search(line)
        if prefilter_match:
            reason = redact_sensitive_text(prefilter_match.group(1).strip())
            prefilter_reasons[reason] += 1
        if "Run summary:" in line:
            for key, val in _RUN_SUMMARY_KV_RE.findall(line):
                summary_counts[key] = int(val)

    return {
        "log_file": log_path.name,
        "evaluated": summary_counts.get("evaluated", 0),
        "qualified": summary_counts.get("qualified", 0),
        "rejected": summary_counts.get("rejected", 0),
        "prefiltered": summary_counts.get("prefiltered", 0),
        "duplicates": summary_counts.get("duplicates", 0),
        "needs_verification": summary_counts.get("needs_verification", 0),
        "location_skips": location_skips,
        "errors": summary_counts.get("failed", 0),
        "http_429": rate_limit_429,
        "http_503": unavailable_503,
        "cloudflare_challenges": {
            redact_sensitive_text(dom): count
            for dom, count in cloudflare_domains.most_common(10)
        },
        "top_dead_domains": [
            {"domain": redact_sensitive_text(dom), "count": count}
            for dom, count in dead_domains.most_common(10)
        ],
        "top_prefilter_reasons": [
            {"reason": reason, "count": count}
            for reason, count in prefilter_reasons.most_common(10)
        ],
    }


def run_job_hunter_process(
    profile: ProjectProfile,
    *,
    discover: bool = True,
    target_matches: int = 10,
    max_evaluations: int = 50,
    evaluate_only: bool = False,
    subprocess_run: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Run ``job-hunter.py`` synchronously with suppressed stdout/stderr and return compact stats."""
    if int(target_matches) < 1:
        raise ValueError("target_matches must be >= 1.")
    if int(max_evaluations) < 1:
        raise ValueError("max_evaluations must be >= 1.")

    python_bin = profile.project_root / ".venv" / "bin" / "python"
    script_path = profile.project_root / "job-hunter.py"
    if not python_bin.is_file():
        raise FileNotFoundError(f"Project Python interpreter not found: {python_bin}")
    if not script_path.is_file():
        raise FileNotFoundError(f"job-hunter.py not found: {script_path}")

    cmd: list[str] = [str(python_bin), str(script_path)]
    if discover:
        cmd.append("--discover")
    cmd.extend(["--target-matches", str(int(target_matches)), "--max-evaluations", str(int(max_evaluations))])
    if evaluate_only:
        cmd.append("--evaluate-only")

    started = time.monotonic()
    completed = subprocess_run(
        cmd,
        cwd=str(profile.project_root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False,
        check=False,
    )
    duration_seconds = round(time.monotonic() - started, 2)

    report: dict[str, Any]
    try:
        report = parse_run_report(profile.logs_dir, log_file="latest")
    except FileNotFoundError:
        report = {"log_file": None}

    return {
        "exit_code": int(getattr(completed, "returncode", 0)),
        "duration_seconds": duration_seconds,
        **report,
    }
