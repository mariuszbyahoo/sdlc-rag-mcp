"""FastMCP stdio server exposing multi-project SDLC RAG and AI SRE triage tools."""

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

from sdlc_rag_mcp.autofix import (
    AutoFixConfig,
    AutoFixRunner,
    CodeContextPlugin,
    CodePatchPlugin,
    DiagnosticsPlugin,
    VerificationPlugin,
)
from sdlc_rag_mcp.config import ProjectProfile, load_project_profile
from sdlc_rag_mcp.db_auditor import run_readonly_audit
from sdlc_rag_mcp.domain_playbook import (
    DEFAULT_PLAYBOOK_PATH,
    learn_from_open_tab as learn_tab_playbook,
    record_domain_hint as save_domain_hint,
)
from sdlc_rag_mcp.gemini_client import GeminiTriageClient, GeminiTriageError
from sdlc_rag_mcp.job_runner import parse_run_report, run_job_hunter_process
from sdlc_rag_mcp.log_parser import ParsedErrorGroup, parse_and_group_logs
from sdlc_rag_mcp.rag.config import DevRagConfig
from sdlc_rag_mcp.rag.indexer import ProjectIndexer
from sdlc_rag_mcp.rag.log_analyzer import format_log_summary, summarize_log_issues as analyze_log_issues
from sdlc_rag_mcp.rag.retriever import DevRetriever, format_results
from sdlc_rag_mcp.rag.store import ChromaDevStore
from sdlc_rag_mcp.redactor import redact_sensitive_text
from sdlc_rag_mcp.runbook import RunbookStore
from sdlc_rag_mcp.tab_recorder import TabActionRecorder

MCP_SERVER_NAME = "sdlc-rag-mcp"
DEFAULT_PROFILES_DIR = _REPO_ROOT / "profiles"
DEFAULT_RUNBOOK_DB_PATH = _REPO_ROOT / ".cache" / "runbook.db"
DEFAULT_CHROMA_DIR = _REPO_ROOT / ".cache" / "dev_rag_chroma"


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


class SdlcRagService:
    """Application facade orchestrating project profiles, RAG indexing/search, logs, SQLite audits, runbook, and Gemini."""

    def __init__(
        self,
        *,
        profiles_dir: Path = DEFAULT_PROFILES_DIR,
        runbook_store: RunbookStore | None = None,
        gemini_client: GeminiTriageClient | None = None,
        chroma_dir: Path = DEFAULT_CHROMA_DIR,
        rag_store_factory: Callable[[DevRagConfig], ChromaDevStore] | None = None,
        rag_indexer_factory: Callable[[DevRagConfig], Any] | None = None,
        rag_retriever_factory: Callable[[DevRagConfig], Any] | None = None,
    ) -> None:
        self._profiles_dir = Path(profiles_dir)
        if gemini_client is None:
            _load_local_env(_REPO_ROOT / ".env")
        self._runbook_store = runbook_store or RunbookStore(DEFAULT_RUNBOOK_DB_PATH)
        self._gemini_client = gemini_client or GeminiTriageClient()
        self._chroma_dir = Path(chroma_dir)
        self._rag_store_factory = rag_store_factory
        self._rag_indexer_factory = rag_indexer_factory
        self._rag_retriever_factory = rag_retriever_factory
        self._rag_stores: dict[str, ChromaDevStore] = {}
        self._tab_recorder = TabActionRecorder()

    def _load_profile(self, project: str) -> ProjectProfile:
        return load_project_profile(self._profiles_dir, project)

    def _build_rag_config(self, profile: ProjectProfile) -> DevRagConfig:
        return DevRagConfig.from_profile(profile, chroma_dir=self._chroma_dir)

    def _get_rag_store(self, rag_config: DevRagConfig) -> ChromaDevStore:
        collection_key = rag_config.collection_name
        if collection_key not in self._rag_stores:
            if self._rag_store_factory is not None:
                self._rag_stores[collection_key] = self._rag_store_factory(rag_config)
            else:
                self._rag_stores[collection_key] = ChromaDevStore(
                    chroma_dir=rag_config.resolved_chroma_dir(),
                    collection_name=rag_config.collection_name,
                )
        return self._rag_stores[collection_key]

    def _get_rag_indexer(self, rag_config: DevRagConfig) -> Any:
        if self._rag_indexer_factory is not None:
            return self._rag_indexer_factory(rag_config)
        return ProjectIndexer(config=rag_config, store=self._get_rag_store(rag_config))

    def _get_rag_retriever(self, rag_config: DevRagConfig) -> Any:
        if self._rag_retriever_factory is not None:
            return self._rag_retriever_factory(rag_config)
        return DevRetriever(store=self._get_rag_store(rag_config))

    def search_project(
        self,
        project: str,
        query: str,
        source_types: list[str] | None = None,
        top_k: int = 6,
    ) -> str:
        """Search indexed code, tests, docs, and logs for ``project`` with symbol-aware reranking."""
        profile = self._load_profile(project)
        rag_config = self._build_rag_config(profile)
        results = self._get_rag_retriever(rag_config).search(
            query,
            source_types=source_types,
            top_k=top_k,
        )
        return format_results(results)

    def summarize_log_issues(self, project: str, limit_files: int = 5) -> str:
        """Deterministically summarize dead domains, Cloudflare hits, API errors, and totals for ``project``."""
        profile = self._load_profile(project)
        effective_limit = min(max(1, int(limit_files)), profile.max_log_files)
        summary = analyze_log_issues(profile.logs_dir, limit_files=effective_limit)
        return format_log_summary(summary, project_name=profile.name)

    def reindex_project(self, project: str) -> str:
        """Run incremental SHA-256 sync into the isolated ChromaDB collection for ``project``."""
        profile = self._load_profile(project)
        rag_config = self._build_rag_config(profile)
        stats = self._get_rag_indexer(rag_config).index()
        return (
            f"Reindex complete (project={profile.name}, collection={rag_config.collection_name}): "
            f"files_scanned={stats.files_scanned}, "
            f"added={stats.chunks_added}, "
            f"updated={stats.chunks_updated}, "
            f"deleted={stats.chunks_deleted}, "
            f"unchanged={stats.chunks_unchanged}"
        )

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
        try:
            triage_report = self._gemini_client.triage_error_groups(groups, runbook_hits)
            return f"{header}\n\n{triage_report}"
        except GeminiTriageError as exc:
            safe_error = redact_sensitive_text(str(exc))
            lines = [header]
            if runbook_hits:
                lines.append("\nMatched Runbook Resolutions:")
                for hit in runbook_hits:
                    lines.append(f"- {hit.signature}: {hit.fix_summary}")
            lines.append(f"\n[GEMINI TRIAGE UNAVAILABLE] {safe_error}")
            return "\n".join(lines)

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

    def run_autofix_cycle(
        self,
        project: str,
        dry_run: bool = True,
        max_attempts: int = 2,
    ) -> str:
        """Run a dry-run patch plan or bounded Semantic Kernel autofix cycle on an isolated branch."""
        profile = self._load_profile(project)
        config = AutoFixConfig(max_attempts=max_attempts, dry_run=dry_run)
        runner = AutoFixRunner(
            profile=profile,
            diagnostics=DiagnosticsPlugin(
                project_name=profile.name,
                triage_fn=self.triage_logs,
                runbook_store=self._runbook_store,
            ),
            code_context=CodeContextPlugin(
                project_name=profile.name,
                project_root=profile.project_root,
                search_fn=self.search_project,
                max_slice_lines=config.max_file_slice_lines,
            ),
            code_patch=CodePatchPlugin(project_root=profile.project_root),
            verification=VerificationPlugin(
                project_name=profile.name,
                project_root=profile.project_root,
                max_test_output_lines=config.max_test_output_lines,
            ),
            runbook_store=self._runbook_store,
            config=config,
        )
        return runner.run()

    def get_run_report(self, project: str = "job-hunter", log_file: str = "latest") -> str:
        """Deterministically parse a project run log into a compact JSON report."""
        profile = self._load_profile(project)
        report = parse_run_report(profile.logs_dir, log_file=log_file)
        return json.dumps(report, indent=2)

    def run_job_hunter(
        self,
        project: str = "job-hunter",
        discover: bool = True,
        target_matches: int = 10,
        max_evaluations: int = 50,
        evaluate_only: bool = False,
    ) -> str:
        """Run job-hunter synchronously with suppressed output and return a compact JSON report."""
        profile = self._load_profile(project)
        result = run_job_hunter_process(
            profile,
            discover=discover,
            target_matches=target_matches,
            max_evaluations=max_evaluations,
            evaluate_only=evaluate_only,
        )
        return json.dumps(result, indent=2)

    def record_domain_hint(
        self,
        domain: str,
        requires_login: bool | None = None,
        note: str = "",
        project: str = "job-hunter",
    ) -> str:
        """Persist a redacted per-domain playbook hint into ``.cache/domain_playbooks.json``."""
        profile = self._load_profile(project)
        playbook_path = profile.project_root / DEFAULT_PLAYBOOK_PATH
        entry = save_domain_hint(
            domain,
            requires_login=requires_login,
            note=note,
            playbook_path=playbook_path,
        )
        return json.dumps(entry, indent=2)

    def learn_from_open_tab(
        self,
        cdp_url: str = "http://127.0.0.1:9222",
        domain: str = "",
        project: str = "job-hunter",
    ) -> str:
        """Inspect an open CDP Chrome tab's structure and record non-sensitive domain hints."""
        profile = self._load_profile(project)
        playbook_path = profile.project_root / DEFAULT_PLAYBOOK_PATH
        result = learn_tab_playbook(
            cdp_url=cdp_url,
            domain=domain,
            playbook_path=playbook_path,
        )
        return json.dumps(result, indent=2)

    def start_recording_flow(
        self,
        cdp_url: str = "http://127.0.0.1:9222",
        domain: str = "",
        project: str = "job-hunter",
    ) -> str:
        """Attach to open CDP tabs and start recording structural user actions."""
        profile = self._load_profile(project)
        playbook_path = profile.project_root / DEFAULT_PLAYBOOK_PATH
        result = self._tab_recorder.start_recording_flow(
            cdp_url=cdp_url,
            domain=domain,
            playbook_path=playbook_path,
        )
        return json.dumps(result, indent=2)

    def stop_recording_flow(
        self,
        save: bool = True,
        project: str = "job-hunter",
    ) -> str:
        """Stop CDP action recording without closing Chrome and optionally save playbook."""
        profile = self._load_profile(project)
        playbook_path = profile.project_root / DEFAULT_PLAYBOOK_PATH
        result = self._tab_recorder.stop_recording_flow(
            save=save,
            playbook_path=playbook_path,
        )
        return json.dumps(result, indent=2)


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
    service: SdlcRagService | None = None,
    fastmcp_cls: type[Any] | None = None,
) -> Any:
    """Create and configure the ``sdlc-rag-mcp`` server with 15 SDLC RAG & SRE tools."""
    active_service = service or SdlcRagService()
    server_cls = fastmcp_cls if fastmcp_cls is not None else _resolve_mcp_server_class()
    mcp = server_cls(MCP_SERVER_NAME)

    @mcp.tool()
    def search_project(
        project: str,
        query: str,
        source_types: list[str] | None = None,
        top_k: int = 6,
    ) -> str:
        """Search indexed code, tests, docs, and logs for a configured project."""
        return active_service.search_project(
            project=project,
            query=query,
            source_types=source_types,
            top_k=top_k,
        )

    @mcp.tool()
    def summarize_log_issues(project: str, limit_files: int = 5) -> str:
        """Deterministically summarize dead domains, Cloudflare hits, API errors, and run totals."""
        return active_service.summarize_log_issues(project=project, limit_files=limit_files)

    @mcp.tool()
    def reindex_project(project: str) -> str:
        """Incrementally re-index a configured project's code, tests, docs, and logs into ChromaDB."""
        return active_service.reindex_project(project=project)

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

    @mcp.tool()
    def run_autofix_cycle(
        project: str,
        dry_run: bool = True,
        max_attempts: int = 2,
    ) -> str:
        """Run a dry-run patch plan or bounded Semantic Kernel autofix cycle on an isolated branch."""
        return active_service.run_autofix_cycle(
            project=project,
            dry_run=dry_run,
            max_attempts=max_attempts,
        )

    @mcp.tool()
    def get_run_report(project: str = "job-hunter", log_file: str = "latest") -> str:
        """Deterministically parse a project run log into a compact JSON report."""
        return active_service.get_run_report(project=project, log_file=log_file)

    @mcp.tool()
    def run_job_hunter(
        project: str = "job-hunter",
        discover: bool = True,
        target_matches: int = 10,
        max_evaluations: int = 50,
        evaluate_only: bool = False,
    ) -> str:
        """Run job-hunter synchronously with suppressed output and return a compact JSON report."""
        return active_service.run_job_hunter(
            project=project,
            discover=discover,
            target_matches=target_matches,
            max_evaluations=max_evaluations,
            evaluate_only=evaluate_only,
        )

    @mcp.tool()
    def record_domain_hint(
        domain: str,
        requires_login: bool | None = None,
        note: str = "",
        project: str = "job-hunter",
    ) -> str:
        """Record a redacted per-domain application hint in the local domain playbook."""
        return active_service.record_domain_hint(
            domain=domain,
            requires_login=requires_login,
            note=note,
            project=project,
        )

    @mcp.tool()
    def learn_from_open_tab(
        cdp_url: str = "http://127.0.0.1:9222",
        domain: str = "",
        project: str = "job-hunter",
    ) -> str:
        """Inspect an open CDP Chrome tab's structure and record non-sensitive domain hints."""
        return active_service.learn_from_open_tab(
            cdp_url=cdp_url,
            domain=domain,
            project=project,
        )

    @mcp.tool()
    def start_recording_flow(
        cdp_url: str = "http://127.0.0.1:9222",
        domain: str = "",
        project: str = "job-hunter",
    ) -> str:
        """Attach to open CDP Chrome tabs and start recording structural user actions."""
        return active_service.start_recording_flow(
            cdp_url=cdp_url,
            domain=domain,
            project=project,
        )

    @mcp.tool()
    def stop_recording_flow(
        save: bool = True,
        project: str = "job-hunter",
    ) -> str:
        """Stop CDP action recording without closing Chrome and save distilled playbook steps."""
        return active_service.stop_recording_flow(save=save, project=project)

    return mcp


def main(
    *,
    service: SdlcRagService | None = None,
    server_factory: Callable[..., Any] = create_mcp_server,
) -> int:
    """Start the ``sdlc-rag-mcp`` FastMCP server over stdio."""
    _load_local_env(_REPO_ROOT / ".env")
    server = server_factory(service=service or SdlcRagService())
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
