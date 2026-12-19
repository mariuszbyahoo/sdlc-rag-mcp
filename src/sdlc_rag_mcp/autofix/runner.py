"""Direct google-genai autofix orchestrator with dry-run planning and isolated branch execution."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from sdlc_rag_mcp.autofix.config import AutoFixConfig
from sdlc_rag_mcp.autofix.plugins import (
    CodeContextPlugin,
    CodePatchPlugin,
    DiagnosticsPlugin,
    VerificationPlugin,
)
from sdlc_rag_mcp.config import ProjectProfile
from sdlc_rag_mcp.gemini_client import DEFAULT_PATCH_MODEL
from sdlc_rag_mcp.redactor import redact_sensitive_text
from sdlc_rag_mcp.runbook import RunbookStore

_AUTOFIX_SYSTEM_PROMPT = (
    "You are an autonomous AI SRE fixing a verified runtime bug. "
    "Propose minimal exact-match patches (never touch protected files like .env, *.key, *.enc, *.db, or safety.py), "
    "a concise root_cause_hypothesis, optional additional_search_queries, and a 4-case subTest regression_test_draft."
)

_ESCALATION_SYSTEM_PROMPT = (
    "You are a senior AI SRE triaging an unexpected autofix failure or test failure. "
    "Return a root_cause_hypothesis, additional_search_queries, any safe minimal exact-match patches, "
    "and a 4-case subTest regression_test_draft."
)


class ExactPatchProposal(BaseModel):
    """Single minimal exact-match replacement proposed by Gemini."""

    rel_path: str
    old_text: str
    new_text: str


class AutoFixPatchPlan(BaseModel):
    """Structured patch and escalation plan returned by Gemini (user/model roles only)."""

    root_cause_hypothesis: str
    additional_search_queries: list[str] = Field(default_factory=list)
    patches: list[ExactPatchProposal] = Field(default_factory=list)
    regression_test_draft: str = ""


class AutoFixRunner:
    """Runs dry-run patch planning or bounded direct google-genai autofix iterations."""

    def __init__(
        self,
        *,
        profile: ProjectProfile,
        diagnostics: DiagnosticsPlugin,
        code_context: CodeContextPlugin,
        code_patch: CodePatchPlugin,
        verification: VerificationPlugin,
        runbook_store: RunbookStore,
        config: AutoFixConfig | None = None,
        patch_runner: Callable[[str, str], str] | None = None,
        genai_client: Any | None = None,
    ) -> None:
        self._profile = profile
        self._diagnostics = diagnostics
        self._code_context = code_context
        self._code_patch = code_patch
        self._verification = verification
        self._runbook_store = runbook_store
        self._config = config or AutoFixConfig()
        self._patch_runner = patch_runner
        self._genai_client = genai_client

    def _resolve_patch_model(self) -> str:
        return (
            os.environ.get("GEMINI_PATCH_MODEL")
            or os.environ.get("GEMINI_MODEL")
            or DEFAULT_PATCH_MODEL
        ).strip()

    def _get_genai_client(self) -> Any:
        if self._genai_client is not None:
            return self._genai_client
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is required for autofix.")
        self._genai_client = genai.Client(api_key=api_key)
        return self._genai_client

    def _call_genai_patch_plan(self, system_prompt: str, user_prompt: str) -> AutoFixPatchPlan:
        safe_system = redact_sensitive_text(system_prompt)
        safe_user = redact_sensitive_text(user_prompt)
        client = self._get_genai_client()
        response = client.models.generate_content(
            model=self._resolve_patch_model(),
            contents=[types.Content(role="user", parts=[types.Part.from_text(text=safe_user)])],
            config=types.GenerateContentConfig(
                system_instruction=safe_system,
                response_mime_type="application/json",
                response_schema=AutoFixPatchPlan,
                temperature=0.2,
            ),
        )
        raw_text = (getattr(response, "text", None) or "").strip()
        if not raw_text:
            raise RuntimeError("Gemini returned an empty AutoFixPatchPlan.")
        return AutoFixPatchPlan.model_validate_json(raw_text)

    def _run_patch_step(self, system_prompt: str, user_prompt: str) -> str:
        """Run a single direct google-genai structured patch step (no role='function')."""
        safe_system = redact_sensitive_text(system_prompt)
        safe_user = redact_sensitive_text(user_prompt)

        if self._patch_runner is not None:
            return self._patch_runner(safe_system, safe_user)

        plan = self._call_genai_patch_plan(safe_system, safe_user)
        for query in plan.additional_search_queries[:2]:
            try:
                self._code_context.search_project_context(redact_sensitive_text(query), top_k=3)
            except Exception:
                pass

        applied: list[str] = []
        rejected: list[str] = []
        for patch in plan.patches:
            try:
                applied.append(
                    self._code_patch.apply_exact_patch(
                        patch.rel_path,
                        patch.old_text,
                        patch.new_text,
                    )
                )
            except Exception as exc:
                rejected.append(f"{patch.rel_path}: {redact_sensitive_text(str(exc))}")

        return (
            f"hypothesis={redact_sensitive_text(plan.root_cause_hypothesis)} | "
            f"applied={len(applied)} | rejected={len(rejected)}"
        )

    def _escalate_failure(
        self,
        *,
        error_text: str,
        triage_summary: str,
        rag_hits: str,
        runbook_hits: str,
    ) -> str:
        safe_error = redact_sensitive_text(error_text)
        extra_context = ""
        try:
            extra_context = redact_sensitive_text(
                self._code_context.search_project_context(safe_error[:200], top_k=3)
            )
        except Exception:
            pass

        if self._genai_client is None and not os.environ.get("GEMINI_API_KEY", "").strip():
            return f"Runbook matches:\n{runbook_hits}"

        try:
            plan = self._call_genai_patch_plan(
                _ESCALATION_SYSTEM_PROMPT,
                (
                    f"Failure:\n{safe_error}\n\n"
                    f"Runbook:\n{redact_sensitive_text(runbook_hits)}\n\n"
                    f"Triage:\n{redact_sensitive_text(triage_summary[:600])}\n\n"
                    f"RAG Context:\n{redact_sensitive_text((extra_context or rag_hits)[:600])}"
                ),
            )
            return (
                f"Escalation Hypothesis: {redact_sensitive_text(plan.root_cause_hypothesis)}\n"
                f"Additional Queries: {', '.join(plan.additional_search_queries)}\n"
                f"4-Case SubTest Draft:\n{redact_sensitive_text(plan.regression_test_draft)}"
            )
        except Exception as exc:
            return f"Escalation unavailable: {redact_sensitive_text(str(exc))}"

    def _restore_backup(self, backup: str | None, original_branch: str) -> str:
        if backup is None:
            return ""
        restored = self._verification.restore_changes(backup, original_branch=original_branch)
        return f"\nBackup: {redact_sensitive_text(restored)}"

    def run(self) -> str:
        """Execute either dry-run planning or a bounded live autofix cycle."""
        triage_summary = self._diagnostics.triage_recent_logs(limit_files=3)
        runbook_hits = self._diagnostics.find_runbook_matches(
            redact_sensitive_text(triage_summary[:240]),
            limit=5,
        )
        try:
            rag_hits = self._code_context.search_project_context(triage_summary[:300], top_k=3)
        except Exception as exc:
            rag_hits = f"[RAG CONTEXT UNAVAILABLE] {redact_sensitive_text(str(exc))}"

        if self._config.dry_run:
            return (
                f"## AutoFix Dry-Run Plan ({self._profile.name})\n\n"
                f"### Triage Summary\n{triage_summary}\n\n"
                f"### Runbook Matches\n{runbook_hits}\n\n"
                f"### Relevant Code Context (top_k=3)\n{rag_hits}\n\n"
                "### Next Step\n"
                "Re-run `run_autofix_cycle(project=..., dry_run=False)` to apply minimal patches on an isolated `autofix/*` branch. Uncommitted changes are stashed first and restored afterwards.\n"
                "Include 4-case `subTest` regression tests (happy path, boundary, invalid/empty input, security/guardrail)."
            )

        original_branch = self._verification.get_current_branch()
        try:
            backup = self._verification.backup_changes()
        except Exception as exc:
            return (
                "AutoFix aborted before changing anything: could not back up the working tree "
                f"({redact_sensitive_text(str(exc))})."
            )
        branch = ""
        last_test_summary = ""
        unexpected_error = ""

        try:
            branch = self._verification.create_autofix_branch()
            for attempt in range(1, self._config.max_attempts + 1):
                prompt = (
                    f"Project: {self._profile.name}\n"
                    f"Branch: {branch}\n"
                    f"Attempt: {attempt}/{self._config.max_attempts}\n\n"
                    f"Runbook:\n{runbook_hits}\n\n"
                    f"Triage:\n{triage_summary}\n\n"
                    f"Context:\n{rag_hits}\n\n"
                    f"Previous Test Output:\n{last_test_summary or 'Not run yet'}"
                )
                self._run_patch_step(_AUTOFIX_SYSTEM_PROMPT, prompt)
                passed, last_test_summary = self._verification.run_tests()
                if passed:
                    commit_msg = f"fix(autofix): resolve {self._profile.name} triage blocker"
                    commit_out = self._verification.commit_changes(commit_msg)
                    self._runbook_store.record_resolution(
                        signature=f"autofix:{self._profile.name}:{branch}",
                        root_cause=redact_sensitive_text(triage_summary[:240]),
                        fix_summary=f"AutoFix committed on {branch}: {commit_out}",
                        tags=["autofix", self._profile.name],
                    )
                    restore_out = self._restore_backup(backup, original_branch)
                    return (
                        f"AutoFix succeeded on branch `{branch}` (attempt {attempt}/{self._config.max_attempts}).\n"
                        f"{last_test_summary}\n{commit_out}{restore_out}"
                    )
        except Exception as exc:
            unexpected_error = redact_sensitive_text(str(exc))

        rollback_out = "nothing to roll back"
        if branch:
            try:
                rollback_out = self._verification.rollback_changes()
            except Exception as exc:
                rollback_out = redact_sensitive_text(str(exc))
        cleanup_out = self._verification.cleanup_autofix_branch(
            branch,
            original_branch=original_branch,
        )
        restore_out = self._restore_backup(backup, original_branch)
        escalation_out = self._escalate_failure(
            error_text=unexpected_error or last_test_summary or triage_summary[:300],
            triage_summary=triage_summary,
            rag_hits=rag_hits,
            runbook_hits=runbook_hits,
        )
        detail = unexpected_error or last_test_summary
        return (
            f"AutoFix failed after {self._config.max_attempts} attempt(s) on `{branch or original_branch}`; "
            f"{rollback_out} ({cleanup_out}){restore_out}\n{detail}\n\n{escalation_out}"
        )


def _run_coro_sync(coro_fn: Callable[[], Coroutine[Any, Any, str]]) -> str:
    """Run an async coroutine from sync code, using a worker thread if an event loop is active."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_fn())
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coro_fn())).result()
