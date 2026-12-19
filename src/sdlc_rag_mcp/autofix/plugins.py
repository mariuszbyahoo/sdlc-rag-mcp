"""Autofix helpers for diagnostics, RAG context, exact patching, and verification.

Semantic Kernel only supplies the ``kernel_function`` decorators; ``AutoFixRunner`` calls these
methods directly and no kernel is created.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sdlc_rag_mcp.autofix.config import is_protected_path
from sdlc_rag_mcp.redactor import redact_sensitive_text
from sdlc_rag_mcp.runbook import RunbookStore

try:
    from semantic_kernel.functions import kernel_function
except ImportError:  # pragma: no cover - fallback when semantic-kernel is absent in minimal envs

    def kernel_function(*_args: Any, **_kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            return fn

        return _decorator


_FAILED_TEST_RE = re.compile(r"^(?:FAIL|ERROR):\s+(.+)$", re.MULTILINE)
_RAN_TESTS_RE = re.compile(r"^(Ran \d+ tests? in .+)$", re.MULTILINE)


class DiagnosticsPlugin:
    """Exposes log triage and runbook lookup."""

    def __init__(
        self,
        *,
        project_name: str,
        triage_fn: Callable[[str, int], str],
        runbook_store: RunbookStore,
    ) -> None:
        self._project_name = project_name
        self._triage_fn = triage_fn
        self._runbook_store = runbook_store

    @kernel_function(name="triage_recent_logs", description="Summarize and prioritize recent project logs.")
    def triage_recent_logs(self, limit_files: int = 3) -> str:
        return self._triage_fn(self._project_name, limit_files)

    @kernel_function(name="find_runbook_matches", description="Look up known root causes and fixes in the runbook.")
    def find_runbook_matches(self, query_or_signature: str, limit: int = 5) -> str:
        hits = self._runbook_store.find_matching(query_or_signature, limit=limit)
        if not hits:
            return "No matching runbook entries found."
        return "\n".join(
            f"- {h.signature}: cause={h.root_cause} | fix={h.fix_summary}" for h in hits
        )


class CodeContextPlugin:
    """Bounded RAG search and line-sliced file reads."""

    def __init__(
        self,
        *,
        project_name: str,
        project_root: Path,
        search_fn: Callable[[str, str, list[str] | None, int], str],
        max_slice_lines: int = 120,
    ) -> None:
        self._project_name = project_name
        self._project_root = Path(project_root).resolve()
        self._search_fn = search_fn
        self._max_slice_lines = max_slice_lines

    @kernel_function(name="search_project_context", description="Search indexed code, tests, and docs (top_k=3).")
    def search_project_context(self, query: str, top_k: int = 3) -> str:
        bounded_k = min(max(1, int(top_k)), 6)
        return self._search_fn(self._project_name, query, None, bounded_k)

    @kernel_function(name="read_file_slice", description="Read up to 120 lines of a project file.")
    def read_file_slice(self, rel_path: str, line_start: int = 1, line_end: int = 120) -> str:
        target = (self._project_root / rel_path).resolve()
        try:
            rel = target.relative_to(self._project_root).as_posix()
        except ValueError as exc:
            raise ValueError(f"Path escapes project_root: {rel_path}") from exc

        if is_protected_path(rel):
            raise PermissionError(f"Access to protected path is blocked: {rel}")
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {rel}")

        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(line_start))
        capped_end = min(len(lines), int(line_end), start + self._max_slice_lines - 1)
        numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(start, capped_end + 1)]
        return redact_sensitive_text("\n".join(numbered))


class CodePatchPlugin:
    """Exact-match, guarded file patching."""

    def __init__(self, *, project_root: Path) -> None:
        self._project_root = Path(project_root).resolve()

    @kernel_function(name="apply_exact_patch", description="Replace one exact old_text occurrence with new_text.")
    def apply_exact_patch(self, rel_path: str, old_text: str, new_text: str) -> str:
        if not old_text:
            raise ValueError("old_text must be non-empty.")

        target = (self._project_root / rel_path).resolve()
        try:
            rel = target.relative_to(self._project_root).as_posix()
        except ValueError as exc:
            raise ValueError(f"Path escapes project_root: {rel_path}") from exc

        if is_protected_path(rel):
            raise PermissionError(f"Refusing to patch protected path: {rel}")
        if not target.is_file():
            raise FileNotFoundError(f"Target file not found: {rel}")

        content = target.read_text(encoding="utf-8")
        occurrences = content.count(old_text)
        if occurrences == 0:
            raise ValueError(f"old_text not found in {rel}.")
        if occurrences > 1:
            raise ValueError(
                f"old_text matched {occurrences} times in {rel}; provide more surrounding context."
            )

        updated = content.replace(old_text, new_text, 1)
        target.write_text(updated, encoding="utf-8")
        return f"Patched {rel} (1 exact replacement)."


class VerificationPlugin:
    """Compressed offline test runs plus git backup, branch, commit, rollback and restore."""

    def __init__(
        self,
        *,
        project_name: str,
        project_root: Path,
        max_test_output_lines: int = 80,
        python_executable: str | None = None,
        run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self._project_name = project_name
        self._project_root = Path(project_root).resolve()
        self._max_test_output_lines = max_test_output_lines
        self._python_executable = python_executable or sys.executable
        self._run_cmd = run_cmd

    def _exec(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return self._run_cmd(
            args,
            cwd=str(self._project_root),
            capture_output=True,
            text=True,
            check=False,
        )

    def compress_test_output(self, raw_output: str, returncode: int) -> str:
        """Compress verbose unittest output into summary, failed test names, and tail lines."""
        lines = [line.rstrip() for line in raw_output.splitlines() if line.strip()]
        ran_match = _RAN_TESTS_RE.search(raw_output)
        summary = ran_match.group(1) if ran_match else f"exit_code={returncode}"
        failed = _FAILED_TEST_RE.findall(raw_output)
        status = "PASS" if returncode == 0 else "FAIL"

        parts = [f"status={status} | {summary}"]
        if failed:
            parts.append("failed_tests: " + ", ".join(failed[:10]))
        if returncode != 0 and lines:
            tail = lines[-self._max_test_output_lines :]
            parts.append("\n".join(tail))
        return "\n".join(parts)

    @kernel_function(name="run_tests", description="Run offline unittest suite and return compressed results.")
    def run_tests(self) -> tuple[bool, str]:
        proc = self._exec(
            [self._python_executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
        )
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
        return proc.returncode == 0, self.compress_test_output(combined, proc.returncode)

    @kernel_function(name="create_autofix_branch", description="Create an isolated autofix/* git branch.")
    def create_autofix_branch(self, *, now: datetime | None = None) -> str:
        stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", self._project_name.strip().lower()).strip("-")
        branch = f"autofix/{slug or 'project'}-{stamp}"
        proc = self._exec(["git", "checkout", "-b", branch])
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to create branch {branch}: {proc.stderr.strip()}")
        return branch

    @kernel_function(name="commit_changes", description="Stage and commit verified autofix changes.")
    def commit_changes(self, message: str) -> str:
        add_proc = self._exec(["git", "add", "-u"])
        if add_proc.returncode != 0:
            raise RuntimeError(f"git add failed: {add_proc.stderr.strip()}")
        commit_proc = self._exec(["git", "commit", "-m", message])
        if commit_proc.returncode != 0:
            raise RuntimeError(f"git commit failed: {commit_proc.stderr.strip()}")
        return commit_proc.stdout.strip() or f"Committed: {message}"

    @kernel_function(name="rollback_changes", description="Discard tracked changes made by the autofix run.")
    def rollback_changes(self) -> str:
        proc = self._exec(["git", "checkout", "HEAD", "--", "."])
        if proc.returncode != 0:
            raise RuntimeError(f"git rollback failed: {proc.stderr.strip()}")
        return "Rolled back uncommitted changes (git checkout HEAD -- .)."

    def get_current_branch(self) -> str:
        """Return the current branch, the commit SHA when detached, or 'HEAD' if unavailable."""
        proc = self._exec(["git", "rev-parse", "--abbrev-ref", "HEAD"])
        if proc.returncode != 0:
            return "HEAD"
        name = (proc.stdout or "").strip() or "HEAD"
        if name == "HEAD":
            sha_proc = self._exec(["git", "rev-parse", "HEAD"])
            if sha_proc.returncode == 0:
                name = (sha_proc.stdout or "").strip() or "HEAD"
        return name

    def _has_changes(self) -> bool:
        proc = self._exec(["git", "status", "--porcelain", "--untracked-files=normal"])
        if proc.returncode != 0:
            raise RuntimeError(f"git status failed: {proc.stderr.strip()}")
        return bool(proc.stdout.strip())

    def _stash_all(self, label: str) -> str:
        """Stash tracked and untracked changes; return the new stash commit SHA."""

        def _top() -> str:
            return self._exec(["git", "rev-parse", "--verify", "--quiet", "refs/stash"]).stdout.strip()

        previous = _top()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        proc = self._exec(
            ["git", "stash", "push", "--include-untracked", "-m", f"sdlc-rag-mcp {label} {stamp}"]
        )
        created = _top()
        if proc.returncode != 0 or created in ("", previous):
            raise RuntimeError(f"git stash push failed: {(proc.stderr or proc.stdout).strip()}")
        return created

    def backup_changes(self) -> str | None:
        """Stash uncommitted changes before a live run; return the stash SHA, or None if clean."""
        return self._stash_all("autofix backup") if self._has_changes() else None

    def restore_changes(self, stash_sha: str, *, original_branch: str) -> str:
        """Return to ``original_branch`` and pop the backup; on any failure keep the stash."""
        notes: list[str] = []
        try:
            # Files the run left behind would block the pop, so set them aside instead of deleting.
            if self._has_changes():
                self._stash_all("autofix leftovers")
                notes.append("files left by the run were moved to the 'autofix leftovers' stash")
            if self.get_current_branch() != original_branch:
                proc = self._exec(["git", "checkout", original_branch])
                if proc.returncode != 0:
                    raise RuntimeError(f"git checkout failed: {proc.stderr.strip()}")
            # Pop by SHA: other stashes may have been added on top of the backup.
            stashes = self._exec(["git", "stash", "list", "--format=%H"]).stdout.split()
            if stash_sha not in stashes:
                raise RuntimeError("backup stash entry not found")
            proc = self._exec(
                ["git", "stash", "pop", "--index", f"stash@{{{stashes.index(stash_sha)}}}"]
            )
            if proc.returncode != 0:
                raise RuntimeError(f"git stash pop failed: {(proc.stderr or proc.stdout).strip()}")
        except Exception as exc:
            notes.append(
                f"your uncommitted changes were NOT restored ({exc}); they are safe in git stash, "
                f"recover them on {original_branch} with `git stash apply --index {stash_sha}`"
            )
        else:
            notes.append(f"restored your uncommitted changes on {original_branch}")
        return "; ".join(notes)

    def cleanup_autofix_branch(self, branch: str, *, original_branch: str) -> str:
        """Restore ``original_branch`` and delete empty ``autofix/*`` branch after failure."""
        notes: list[str] = []
        if original_branch and original_branch != "HEAD" and original_branch != branch:
            co_proc = self._exec(["git", "checkout", original_branch])
            if co_proc.returncode == 0:
                notes.append(f"restored branch {original_branch}")
        if branch.startswith("autofix/") and branch != original_branch:
            del_proc = self._exec(["git", "branch", "-D", branch])
            if del_proc.returncode == 0:
                notes.append(f"deleted empty branch {branch}")
        return ", ".join(notes) if notes else f"kept branch {branch}"
