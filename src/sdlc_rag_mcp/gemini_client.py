"""Gemini-powered SRE triage, fix suggestion, and regression test drafting client."""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from google import genai
from google.genai import types

from sdlc_rag_mcp.log_parser import ParsedErrorGroup
from sdlc_rag_mcp.redactor import redact_sensitive_text
from sdlc_rag_mcp.runbook import RunbookEntry

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FAST_MODEL = "gemini-3.5-flash-lite"
DEFAULT_PATCH_MODEL = "gemini-3.5-flash-lite"

_TRIAGE_SYSTEM_INSTRUCTION = (
    "You are a senior Site Reliability Engineer triaging application runtime logs. "
    "Be concise and direct with zero fluff. Output a prioritized markdown report with three sections: "
    "1) Top Blocker, 2) Quick Wins, and 3) Noise / Expected Guardrails. "
    "Reference normalized error signatures, occurrence counts, affected domains, and matching runbook resolutions."
)

_FIX_SYSTEM_INSTRUCTION = (
    "You are a senior Python/backend SRE diagnosing a runtime failure. "
    "Be concise and direct with zero fluff. Provide: "
    "1) Root Cause Analysis, 2) Minimal Patch Plan (exact minimal diffs, never full-file rewrites), "
    "and 3) Verification Steps. Do not invent unseen code or credentials."
)

_TEST_SYSTEM_INSTRUCTION = (
    "You are a senior Python QA/SRE engineer writing deterministic regression tests. "
    "Draft a compact, 100% offline Python `unittest.TestCase` using mocks, temporary directories, "
    "and table-driven `self.subTest(...)` loops (zero network calls, zero live API keys, zero fluff). "
    "Cover 4 mandatory contract dimensions: "
    "1) Happy path, 2) Boundary / edge case, 3) Invalid / empty input, and 4) Security / guardrail behavior (when applicable)."
)


class GeminiTriageError(RuntimeError):
    """Raised when Gemini triage fails or configuration is missing."""


class GeminiTriageClient:
    """Wrapper around ``google-genai`` enforcing deterministic secret redaction."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        api_key: str | None = None,
        model: str | None = None,
        fast_model: str | None = None,
        patch_model: str | None = None,
        temperature: float = 0.2,
    ) -> None:
        self._client = client
        self._api_key = (
            api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")
        ).strip()
        shared_model = (model or os.environ.get("GEMINI_MODEL") or "").strip()
        self._fast_model = (
            fast_model
            or os.environ.get("GEMINI_FAST_MODEL")
            or shared_model
            or DEFAULT_FAST_MODEL
        ).strip()
        self._patch_model = (
            patch_model
            or os.environ.get("GEMINI_PATCH_MODEL")
            or shared_model
            or DEFAULT_PATCH_MODEL
        ).strip()
        self._model = self._patch_model
        self._temperature = temperature

    @property
    def model(self) -> str:
        return self._model

    @property
    def fast_model(self) -> str:
        return self._fast_model

    @property
    def patch_model(self) -> str:
        return self._patch_model

    def _get_client(self) -> Any:
        if self._client is None:
            if not self._api_key:
                raise GeminiTriageError(
                    "GEMINI_API_KEY is missing. Export GEMINI_API_KEY or configure it in mcp_config.json."
                )
            self._client = genai.Client(api_key=self._api_key)
        return self._client

    def _generate(
        self,
        *,
        system_instruction: str,
        prompt: str,
        model: str | None = None,
    ) -> str:
        safe_system = redact_sensitive_text(system_instruction)
        safe_prompt = redact_sensitive_text(prompt)
        target_model = (model or self._model).strip()

        try:
            response = self._get_client().models.generate_content(
                model=target_model,
                contents=safe_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=safe_system,
                    temperature=self._temperature,
                ),
            )
        except GeminiTriageError:
            raise
        except Exception as exc:
            raise GeminiTriageError(f"Gemini triage request failed: {exc}") from exc

        text = (getattr(response, "text", None) or "").strip()
        if not text:
            raise GeminiTriageError("Gemini returned an empty response.")
        return text

    @staticmethod
    def _format_runbook_hits(runbook_hits: Sequence[RunbookEntry]) -> str:
        if not runbook_hits:
            return "None"
        lines: list[str] = []
        for entry in runbook_hits:
            tags_str = ", ".join(entry.tags) if entry.tags else "none"
            lines.append(
                f"- signature={entry.signature} | tags=[{tags_str}] | "
                f"root_cause={entry.root_cause} | fix_summary={entry.fix_summary}"
            )
        return "\n".join(lines)

    def triage_error_groups(
        self,
        groups: Sequence[ParsedErrorGroup],
        runbook_hits: Sequence[RunbookEntry] = (),
    ) -> str:
        """Prioritize grouped log errors into Top Blocker, Quick Wins, and Noise."""
        if not groups:
            return "No actionable error or warning groups were detected in the inspected logs."

        group_lines = [
            (
                f"- count={g.count} | category={g.category} | signature={g.signature} | "
                f"domains={','.join(g.domains) or 'none'} | sample={g.sample_line}"
            )
            for g in groups
        ]
        prompt = (
            "Analyze the following deduplicated runtime error groups and known runbook entries.\n\n"
            "Error Groups:\n"
            f"{chr(10).join(group_lines)}\n\n"
            "Matching Runbook Entries:\n"
            f"{self._format_runbook_hits(runbook_hits)}\n"
        )
        return self._generate(
            system_instruction=_TRIAGE_SYSTEM_INSTRUCTION,
            prompt=prompt,
            model=self._fast_model,
        )

    def suggest_fix(
        self,
        error_excerpt: str,
        code_context: str = "",
        runbook_hits: Sequence[RunbookEntry] = (),
    ) -> str:
        """Diagnose root cause and propose a minimal patch plan."""
        prompt = (
            "Diagnose the root cause and propose a minimal patch plan.\n\n"
            f"Error Excerpt:\n{error_excerpt.strip()}\n\n"
            f"Code Context:\n{(code_context or 'Not provided').strip()}\n\n"
            f"Matching Runbook Entries:\n{self._format_runbook_hits(runbook_hits)}\n"
        )
        return self._generate(
            system_instruction=_FIX_SYSTEM_INSTRUCTION,
            prompt=prompt,
            model=self._patch_model,
        )

    def draft_regression_test(
        self,
        error_excerpt: str,
        target_test_context: str = "",
    ) -> str:
        """Draft a 100% offline ``unittest`` regression test for the failure."""
        prompt = (
            "Draft a compact, table-driven offline Python `unittest` regression test covering happy path, boundary, invalid/empty input, and security/guardrail.\n\n"
            f"Error Excerpt:\n{error_excerpt.strip()}\n\n"
            f"Target Test / Module Context:\n{(target_test_context or 'Not provided').strip()}\n"
        )
        return self._generate(
            system_instruction=_TEST_SYSTEM_INSTRUCTION,
            prompt=prompt,
            model=self._fast_model,
        )
