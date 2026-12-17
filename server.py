"""FastMCP stdio server exposing AI SRE log-triage, SQLite audit, and runbook tools."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from error_triage.config import ProjectProfile, load_project_profile
from error_triage.db_auditor import run_readonly_audit
from error_triage.gemini_client import GeminiTriageClient
from error_triage.log_parser import ParsedErrorGroup, parse_and_group_logs
from error_triage.redactor import redact_sensitive_text
from error_triage.runbook import RunbookStore

MCP_SERVER_NAME = "error-triage-mcp"
DEFAULT_PROFILES_DIR = _REPO_ROOT / "profiles"
DEFAULT_RUNBOOK_DB_PATH = _REPO_ROOT / ".cache" / "runbook.db"


def _load_local_env(env_path: Path) -> None:
    """Load simple KEY=VALUE pairs from a local .env file without overriding os.environ."""
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        clean_key = key.strip()
        clean_val = value.strip().strip('"').strip("'")
        if clean_key and clean_key not in os.environ:
            os.environ[clean_key] = clean_val


def _format_groups_summary(project_name: str, groups: Sequence[ParsedErrorGroup]) -> str:
    if not groups:
        return f"Project: {project_name}\nDetected error groups: 0"
    lines = [f"Project: {project_name}", f"Detected error groups: {len(groups)}"]
    for group in groups[:10]:
        domains = ", ".join(group.domains) if group.domains else "none"
        lines.append(
            f"- [{group.category}] count={group.count} | {group.signature} | domains={domains}"
        )
    return "\n".join(lines)


class ErrorTriageService:
    """Application facade orchestrating profiles, logs, SQLite audits, runbook, and Gemini."""

    def __init__(
        self,
        *,
        profiles_dir: Path = DEFAULT_PROFILES_DIR,
        runbook_store: RunbookStore | None = None,
        gemini_client: GeminiTriageClient | None = None,
    ) -> None:
        self._profiles_dir = Path(profiles_dir)
        self._runbook_store = runbook_store or RunbookStore(DEFAULT_RUNBOOK_DB_PATH)
        self._gemini_client = gemini_client or GeminiTriageClient()

    def _load_profile(self, project: str) -> ProjectProfile:
        return load_project_profile(self._profiles_dir, project)

    def triage_logs(self, project: str, limit_files: int = 3) -> str:
        """Parse recent logs for ``project``, match runbook entries, and triage via Gemini."""
        profile = self._load_profile(project)
        effective_limit = min(max(1, int(limit_files)), profile.max_log_files)
        groups = parse_and_group_logs(profile.logs_dir, limit_files=effective_limit)
        header = _format_groups_summary(profile.name, groups)
        if not groups:
            return f"{header}\n\nNo actionable error or warning groups found."

        runbook_hits = self._runbook_store.find_for_signatures(
            [g.signature for g in groups],
            limit=10,
        )
        triage_report = self._gemini_client.triage_error_groups(groups, runbook_hits)
        return f"{header}\n\n{triage_report}"

    def query_project_state(self, project: str, preset_or_sql: str) -> str:
        """Run a read-only SQL preset or SELECT query against the project's state DB."""
        profile = self._load_profile(project)
        if profile.state_db_path is None:
            raise ValueError(f"Project '{profile.name}' does not configure a state_db_path.")

        key_or_sql = preset_or_sql.strip()
        is_preset = key_or_sql in profile.allowed_sql_presets
        sql = profile.allowed_sql_presets.get(key_or_sql, key_or_sql)
        rows = run_readonly_audit(profile.state_db_path, sql)
        payload = {
            "project": profile.name,
            "preset": key_or_sql if is_preset else None,
            "row_count": len(rows),
            "rows": rows,
        }
        return json.dumps(payload, indent=2, default=str)

    def suggest_fix_with_context(
        self,
        project: str,
        error_excerpt: str,
        code_context: str = "",
    ) -> str:
        """Diagnose an error excerpt with optional code context and runbook hits."""
        profile = self._load_profile(project)
        safe_excerpt = redact_sensitive_text(error_excerpt)
        safe_code = redact_sensitive_text(code_context)
        runbook_hits = self._runbook_store.find_matching(safe_excerpt, limit=5)

        context_parts: list[str] = []
        if profile.docs_path is not None:
            context_parts.append(f"Project docs reference: {profile.docs_path}")
        if safe_code.strip():
            context_parts.append(safe_code.strip())
        combined_context = "\n\n".join(context_parts)

        return self._gemini_client.suggest_fix(
            safe_excerpt,
            combined_context,
            runbook_hits,
        )

    def generate_regression_test(
        self,
        project: str,
        error_excerpt: str,
        target_test_context: str = "",
    ) -> str:
        """Generate an offline Python ``unittest`` regression test for ``error_excerpt``."""
        profile = self._load_profile(project)
        safe_excerpt = redact_sensitive_text(error_excerpt)
        safe_target_context = redact_sensitive_text(target_test_context)
        enriched_context = f"Project: {profile.name}\n{safe_target_context}".strip()
        return self._gemini_client.draft_regression_test(safe_excerpt, enriched_context)

    def record_resolution(
        self,
        signature: str,
        root_cause: str,
        fix_summary: str,
        tags: list[str] | None = None,
    ) -> str:
        """Persist a redacted root-cause resolution into the local SQLite runbook."""
        entry = self._runbook_store.record_resolution(
            signature=redact_sensitive_text(signature),
            root_cause=redact_sensitive_text(root_cause),
            fix_summary=redact_sensitive_text(fix_summary),
            tags=tags,
        )
        tags_text = ", ".join(entry.tags) if entry.tags else "none"
        return (
            f"Recorded runbook resolution for '{entry.signature}' "
            f"(tags=[{tags_text}], recorded_at={entry.recorded_at})."
        )


def _resolve_mcp_server_class() -> type[Any]:
    """Import ``MCPServer`` (mcp >= 2.x) with fallback to ``FastMCP`` (mcp 1.x)."""
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:
        pass

    try:
        from mcp.server.fastmcp import FastMCP

        return FastMCP
    except ImportError as exc:
        raise RuntimeError(
            "The 'mcp' package is required to run server.py. "
            "Install dependencies with: pip install -r requirements.txt"
        ) from exc


def create_mcp_server(
    *,
    service: ErrorTriageService | None = None,
    fastmcp_cls: type[Any] | None = None,
) -> Any:
    """Create and configure the ``error-triage-mcp`` server with 5 SRE tools."""
    active_service = service or ErrorTriageService()
    server_cls = fastmcp_cls if fastmcp_cls is not None else _resolve_mcp_server_class()
    mcp = server_cls(MCP_SERVER_NAME)

    @mcp.tool()
    def triage_logs(project: str, limit_files: int = 3) -> str:
        """Parse recent project logs, match runbook resolutions, and prioritize issues via Gemini."""
        return active_service.triage_logs(project=project, limit_files=limit_files)

    @mcp.tool()
    def query_project_state(project: str, preset_or_sql: str) -> str:
        """Run a named SQL preset or read-only SELECT query on the project's SQLite state DB."""
        return active_service.query_project_state(
            project=project,
            preset_or_sql=preset_or_sql,
        )

    @mcp.tool()
    def suggest_fix_with_context(
        project: str,
        error_excerpt: str,
        code_context: str = "",
    ) -> str:
        """Analyze an error excerpt and code context (redacted) to propose a minimal fix."""
        return active_service.suggest_fix_with_context(
            project=project,
            error_excerpt=error_excerpt,
            code_context=code_context,
        )

    @mcp.tool()
    def generate_regression_test(
        project: str,
        error_excerpt: str,
        target_test_context: str = "",
    ) -> str:
        """Draft a 100% offline unittest regression test guarding against the error."""
        return active_service.generate_regression_test(
            project=project,
            error_excerpt=error_excerpt,
            target_test_context=target_test_context,
        )

    @mcp.tool()
    def record_resolution(
        signature: str,
        root_cause: str,
        fix_summary: str,
        tags: list[str] | None = None,
    ) -> str:
        """Record a root cause and fix summary in the local SQLite runbook store."""
        return active_service.record_resolution(
            signature=signature,
            root_cause=root_cause,
            fix_summary=fix_summary,
            tags=tags,
        )

    return mcp


def main(
    *,
    service: ErrorTriageService | None = None,
    server_factory: Callable[..., Any] = create_mcp_server,
) -> int:
    """Start the ``error-triage-mcp`` FastMCP server over stdio."""
    _load_local_env(_REPO_ROOT / ".env")
    server = server_factory(service=service or ErrorTriageService())
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
