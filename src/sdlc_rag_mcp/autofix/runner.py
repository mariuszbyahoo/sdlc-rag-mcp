"""Semantic Kernel autofix orchestrator with dry-run planning and isolated branch execution."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import Any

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
    "Use minimal exact-match patches via CodePatchPlugin (never touch protected files), "
    "then run VerificationPlugin.run_tests. Stop once tests pass."
)


class AutoFixRunner:
    """Runs dry-run patch planning or bounded Semantic Kernel autofix iterations."""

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
        kernel_runner: Callable[[str, str], str] | None = None,
    ) -> None:
        self._profile = profile
        self._diagnostics = diagnostics
        self._code_context = code_context
        self._code_patch = code_patch
        self._verification = verification
        self._runbook_store = runbook_store
        self._config = config or AutoFixConfig()
        self._kernel_runner = kernel_runner

    def _run_semantic_kernel(self, system_prompt: str, user_prompt: str) -> str:
        safe_system = redact_sensitive_text(system_prompt)
        safe_user = redact_sensitive_text(user_prompt)

        if self._kernel_runner is not None:
            return self._kernel_runner(safe_system, safe_user)

        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is required for Semantic Kernel autofix.")

        patch_model = (
            os.environ.get("GEMINI_PATCH_MODEL")
            or os.environ.get("GEMINI_MODEL")
            or DEFAULT_PATCH_MODEL
        ).strip()

        from semantic_kernel import Kernel
        from semantic_kernel.connectors.ai.function_choice_behavior import (
            FunctionChoiceBehavior,
        )
        from semantic_kernel.connectors.ai.google.google_ai import (
            GoogleAIChatCompletion,
            GoogleAIChatPromptExecutionSettings,
        )
        from semantic_kernel.contents import ChatHistory

        kernel = Kernel()
        service_id = "gemini-patch"
        kernel.add_service(
            GoogleAIChatCompletion(
                gemini_model_id=patch_model,
                api_key=api_key,
                service_id=service_id,
            )
        )
        kernel.add_plugin(self._diagnostics, plugin_name="diagnostics")
        kernel.add_plugin(self._code_context, plugin_name="context")
        if not self._config.dry_run:
            kernel.add_plugin(self._code_patch, plugin_name="patch")
            kernel.add_plugin(self._verification, plugin_name="verify")

        history = ChatHistory(system_message=safe_system)
        history.add_user_message(safe_user)
        settings = GoogleAIChatPromptExecutionSettings(
            service_id=service_id,
            function_choice_behavior=FunctionChoiceBehavior.Auto(),
        )
        chat_service = kernel.get_service(service_id)

        async def _invoke() -> str:
            result = await chat_service.get_chat_message_contents(
                chat_history=history,
                settings=settings,
                kernel=kernel,
            )
            return str(result[0]) if result else ""

        return _run_coro_sync(_invoke)

    def run(self) -> str:
        """Execute either dry-run planning or a bounded live autofix cycle."""
        triage_summary = self._diagnostics.triage_recent_logs(limit_files=3)
        try:
            rag_hits = self._code_context.search_project_context(triage_summary[:300], top_k=3)
        except Exception as exc:
            rag_hits = f"[RAG CONTEXT UNAVAILABLE] {redact_sensitive_text(str(exc))}"

        if self._config.dry_run:
            return (
                f"## AutoFix Dry-Run Plan ({self._profile.name})\n\n"
                f"### Triage Summary\n{triage_summary}\n\n"
                f"### Relevant Code Context (top_k=3)\n{rag_hits}\n\n"
                "### Next Step\n"
                "Re-run `run_autofix_cycle(project=..., dry_run=False)` to apply minimal patches on an isolated `autofix/*` branch.\n"
                "Include 4-case `subTest` regression tests (happy path, boundary, invalid/empty input, security/guardrail)."
            )

        branch = self._verification.create_autofix_branch()
        last_test_summary = ""
        for attempt in range(1, self._config.max_attempts + 1):
            prompt = (
                f"Project: {self._profile.name}\n"
                f"Branch: {branch}\n"
                f"Attempt: {attempt}/{self._config.max_attempts}\n\n"
                f"Triage:\n{triage_summary}\n\n"
                f"Context:\n{rag_hits}\n\n"
                f"Previous Test Output:\n{last_test_summary or 'Not run yet'}"
            )
            self._run_semantic_kernel(_AUTOFIX_SYSTEM_PROMPT, prompt)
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
                return (
                    f"AutoFix succeeded on branch `{branch}` (attempt {attempt}/{self._config.max_attempts}).\n"
                    f"{last_test_summary}\n{commit_out}"
                )

        rollback_out = self._verification.rollback_changes()
        return (
            f"AutoFix failed after {self._config.max_attempts} attempt(s) on `{branch}`; "
            f"{rollback_out}\n{last_test_summary}"
        )


def _run_coro_sync(coro_fn: Callable[[], Coroutine[Any, Any, str]]) -> str:
    """Run an async coroutine from sync code, using a worker thread if an event loop is active."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_fn())
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coro_fn())).result()
