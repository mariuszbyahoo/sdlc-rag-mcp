"""Offline unit tests for Semantic Kernel autofix plugins, guardrails, and runner."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _REPO_ROOT / "src"
for _p in (str(_REPO_ROOT), str(_SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from sdlc_rag_mcp.autofix.config import AutoFixConfig
from sdlc_rag_mcp.autofix.plugins import (
    CodeContextPlugin,
    CodePatchPlugin,
    DiagnosticsPlugin,
    VerificationPlugin,
)
from sdlc_rag_mcp.autofix.runner import AutoFixRunner
from sdlc_rag_mcp.config import ProjectProfile
from sdlc_rag_mcp.runbook import RunbookStore


class TestAutoFixPluginsAndRunner(unittest.TestCase):
    def _make_profile(self, root: Path) -> ProjectProfile:
        (root / "logs").mkdir(exist_ok=True)
        return ProjectProfile(
            name="demo",
            project_root=root,
            logs_dir=root / "logs",
        )

    def test_code_patch_plugin_blocks_protected_paths_and_enforces_exact_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "src" / "browser").mkdir(parents=True)
            (root / ".env").write_text("GEMINI_API_KEY=secret\n", encoding="utf-8")
            (root / "candidate.json").write_text("{}\n", encoding="utf-8")
            (root / "src" / "browser" / "safety.py").write_text("SAFE = True\n", encoding="utf-8")
            target = root / "src" / "app.py"
            target.write_text("x = 1\ny = 2\n", encoding="utf-8")

            patcher = CodePatchPlugin(project_root=root)

            for protected in (".env", "candidate.json", "src/browser/safety.py"):
                with self.subTest(protected=protected):
                    with self.assertRaises(PermissionError):
                        patcher.apply_exact_patch(protected, "a", "b")

            out = patcher.apply_exact_patch("src/app.py", "x = 1", "x = 42")
            self.assertIn("Patched src/app.py", out)
            self.assertEqual(target.read_text(encoding="utf-8"), "x = 42\ny = 2\n")

            with self.assertRaises(ValueError):
                patcher.apply_exact_patch("src/app.py", "not_present", "z")

            target.write_text("dup = 1\ndup = 1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                patcher.apply_exact_patch("src/app.py", "dup = 1", "dup = 2")

    def test_verification_plugin_compresses_verbose_failing_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            verbose_lines = [f"trace line {i}" for i in range(150)]
            verbose_lines.append("FAIL: test_broken (test_mod.TestDemo)")
            verbose_lines.append("Ran 12 tests in 0.05s")
            raw_output = "\n".join(verbose_lines)

            def _fake_run(args, **_kwargs):
                return subprocess.CompletedProcess(args, returncode=1, stdout=raw_output, stderr="")

            verifier = VerificationPlugin(
                project_name="demo",
                project_root=root,
                max_test_output_lines=20,
                run_cmd=_fake_run,
            )
            passed, compressed = verifier.run_tests()
            self.assertFalse(passed)
            self.assertIn("status=FAIL", compressed)
            self.assertIn("failed_tests: test_broken", compressed)
            self.assertLessEqual(len(compressed.splitlines()), 25)

    def test_dry_run_leaves_workspace_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            profile = self._make_profile(root)
            calls: list[list[str]] = []

            def _fake_run(args, **_kwargs):
                calls.append(list(args))
                return subprocess.CompletedProcess(args, returncode=0, stdout="ok", stderr="")

            runner = AutoFixRunner(
                profile=profile,
                diagnostics=DiagnosticsPlugin(
                    project_name="demo",
                    triage_fn=lambda p, l: f"Triage {p} ({l} files)",
                    runbook_store=RunbookStore(root / ".cache" / "runbook.db"),
                ),
                code_context=CodeContextPlugin(
                    project_name="demo",
                    project_root=root,
                    search_fn=lambda p, q, st, k: f"Search {p} k={k}",
                ),
                code_patch=CodePatchPlugin(project_root=root),
                verification=VerificationPlugin(
                    project_name="demo",
                    project_root=root,
                    run_cmd=_fake_run,
                ),
                runbook_store=RunbookStore(root / ".cache" / "runbook.db"),
                config=AutoFixConfig(dry_run=True),
            )
            report = runner.run()
            self.assertIn("AutoFix Dry-Run Plan (demo)", report)
            self.assertEqual(calls, [])

    def test_live_autofix_commits_on_green_and_rolls_back_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            profile = self._make_profile(root)

            for should_pass in (True, False):
                with self.subTest(should_pass=should_pass):
                    cmds: list[list[str]] = []

                    def _fake_run(args, **_kwargs):
                        cmds.append(list(args))
                        if "unittest" in args:
                            rc = 0 if should_pass else 1
                            out = "Ran 3 tests in 0.01s\nOK" if should_pass else "FAIL: test_x\nRan 3 tests in 0.01s"
                            return subprocess.CompletedProcess(args, returncode=rc, stdout=out, stderr="")
                        return subprocess.CompletedProcess(args, returncode=0, stdout="ok", stderr="")

                    runbook = RunbookStore(root / ".cache" / f"rb_{should_pass}.db")
                    runner = AutoFixRunner(
                        profile=profile,
                        diagnostics=DiagnosticsPlugin(
                            project_name="demo",
                            triage_fn=lambda p, l: "1 blocker",
                            runbook_store=runbook,
                        ),
                        code_context=CodeContextPlugin(
                            project_name="demo",
                            project_root=root,
                            search_fn=lambda p, q, st, k: "ctx",
                        ),
                        code_patch=CodePatchPlugin(project_root=root),
                        verification=VerificationPlugin(
                            project_name="demo",
                            project_root=root,
                            run_cmd=_fake_run,
                        ),
                        runbook_store=runbook,
                        config=AutoFixConfig(dry_run=False, max_attempts=2),
                        kernel_runner=lambda _sys, _usr: "patched",
                    )
                    out = runner.run()
                    if should_pass:
                        self.assertIn("AutoFix succeeded on branch", out)
                        self.assertTrue(any(c[:2] == ["git", "commit"] for c in cmds))
                    else:
                        self.assertIn("AutoFix failed after 2 attempt(s)", out)
                        self.assertTrue(any(c[:3] == ["git", "checkout", "--"] for c in cmds))

    def test_run_coro_sync_works_inside_and_outside_event_loop(self) -> None:
        import asyncio
        from sdlc_rag_mcp.autofix.runner import _run_coro_sync

        async def _sample() -> str:
            await asyncio.sleep(0)
            return "ok"

        with self.subTest(case="no_running_loop"):
            self.assertEqual(_run_coro_sync(_sample), "ok")

        with self.subTest(case="active_running_loop_uses_worker_thread"):
            async def _outer() -> str:
                return _run_coro_sync(_sample)

            self.assertEqual(asyncio.run(_outer()), "ok")


if __name__ == "__main__":
    unittest.main()
