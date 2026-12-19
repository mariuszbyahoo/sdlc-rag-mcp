"""Offline unit tests for the autofix plugins, guardrails, and runner."""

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
                        if args[:2] == ["git", "status"]:
                            return subprocess.CompletedProcess(args, returncode=0, stdout="", stderr="")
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
                        patch_runner=lambda _sys, _usr: "patched",
                    )
                    out = runner.run()
                    if should_pass:
                        self.assertIn("AutoFix succeeded on branch", out)
                        self.assertTrue(any(c[:2] == ["git", "commit"] for c in cmds))
                    else:
                        self.assertIn("AutoFix failed after 2 attempt(s)", out)
                        self.assertTrue(any(c[:4] == ["git", "checkout", "HEAD", "--"] for c in cmds))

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

    def test_direct_genai_loop_no_function_role_escalation_and_branch_cleanup(self) -> None:
        import json
        import os
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("def bug():\n    return 1\n", encoding="utf-8")
            (root / ".env").write_text("GEMINI_API_KEY=secret\n", encoding="utf-8")

            profile = ProjectProfile(
                name="demo",
                project_root=root,
                logs_dir=root / "logs",
                max_log_files=3,
            )
            runbook = RunbookStore(root / ".cache" / "rb_direct.db")
            runbook.record_resolution(
                signature="bug:return_one",
                root_cause="Returned 1 instead of 2",
                fix_summary="Return 2",
                tags=["bug"],
            )

            with self.subTest(case="direct_genai_uses_user_role_only_and_enforces_protected_paths"):
                captured_calls: list[dict[str, object]] = []
                plan_json = json.dumps(
                    {
                        "root_cause_hypothesis": "bug() returns 1 instead of 2",
                        "additional_search_queries": ["def bug"],
                        "patches": [
                            {"rel_path": ".env", "old_text": "secret", "new_text": "hacked"},
                            {"rel_path": "src/app.py", "old_text": "return 1", "new_text": "return 2"},
                        ],
                        "regression_test_draft": "def test_bug(self): pass",
                    }
                )

                class _FakeGenAI:
                    class _Models:
                        def generate_content(self, **kwargs):
                            captured_calls.append(kwargs)
                            return SimpleNamespace(text=plan_json)

                    models = _Models()

                cmds: list[list[str]] = []

                def _fake_run(args, **_kw):
                    cmds.append(args)
                    if args[:2] == ["git", "rev-parse"]:
                        return SimpleNamespace(returncode=0, stdout="main\n", stderr="")
                    if args[:2] == ["git", "status"]:
                        return SimpleNamespace(returncode=0, stdout="", stderr="")
                    if "-m" in args and "unittest" in args:
                        return SimpleNamespace(returncode=0, stdout="Ran 1 test in 0.01s\nOK\n", stderr="")
                    return SimpleNamespace(returncode=0, stdout="", stderr="")

                old_key = os.environ.get("GEMINI_API_KEY")
                os.environ["GEMINI_API_KEY"] = "test-key"
                try:
                    runner = AutoFixRunner(
                        profile=profile,
                        diagnostics=DiagnosticsPlugin(
                            project_name="demo",
                            triage_fn=lambda p, l: "bug:return_one",
                            runbook_store=runbook,
                        ),
                        code_context=CodeContextPlugin(
                            project_name="demo",
                            project_root=root,
                            search_fn=lambda p, q, st, k: "src/app.py:1",
                        ),
                        code_patch=CodePatchPlugin(project_root=root),
                        verification=VerificationPlugin(
                            project_name="demo",
                            project_root=root,
                            run_cmd=_fake_run,
                        ),
                        runbook_store=runbook,
                        config=AutoFixConfig(dry_run=False, max_attempts=1),
                        genai_client=_FakeGenAI(),
                    )
                    out = runner.run()
                finally:
                    if old_key is None:
                        os.environ.pop("GEMINI_API_KEY", None)
                    else:
                        os.environ["GEMINI_API_KEY"] = old_key

                self.assertIn("AutoFix succeeded on branch", out)
                self.assertIn("return 2", (root / "src" / "app.py").read_text(encoding="utf-8"))
                self.assertIn("GEMINI_API_KEY=secret", (root / ".env").read_text(encoding="utf-8"))
                self.assertTrue(captured_calls)
                serialized = json.dumps(captured_calls, default=str)
                self.assertNotIn("role='function'", serialized)
                self.assertNotIn('"role": "function"', serialized)

            with self.subTest(case="unexpected_error_escalation_and_branch_cleanup"):
                cmds_fail: list[list[str]] = []

                def _fake_run_fail(args, **_kw):
                    cmds_fail.append(args)
                    if args[:2] == ["git", "rev-parse"]:
                        return SimpleNamespace(returncode=0, stdout="main\n", stderr="")
                    return SimpleNamespace(returncode=0, stdout="", stderr="")

                escalation_prompts: list[str] = []

                class _FakeEscalationGenAI:
                    class _Models:
                        def generate_content(self, **kwargs):
                            escalation_prompts.append(str(kwargs.get("contents", "")))
                            return SimpleNamespace(
                                text=json.dumps(
                                    {
                                        "root_cause_hypothesis": "Timeout due to selector mismatch",
                                        "additional_search_queries": ["locator.click"],
                                        "patches": [],
                                        "regression_test_draft": "with self.subTest(): pass",
                                    }
                                )
                            )

                    models = _Models()

                def _boom_runner(_sys, _usr):
                    raise RuntimeError("Unexpected crash with AIzaSySecretKey12345678901234567890")

                runner_fail = AutoFixRunner(
                    profile=profile,
                    diagnostics=DiagnosticsPlugin(
                        project_name="demo",
                        triage_fn=lambda p, l: "bug:return_one",
                        runbook_store=runbook,
                    ),
                    code_context=CodeContextPlugin(
                        project_name="demo",
                        project_root=root,
                        search_fn=lambda p, q, st, k: "src/app.py:1",
                    ),
                    code_patch=CodePatchPlugin(project_root=root),
                    verification=VerificationPlugin(
                        project_name="demo",
                        project_root=root,
                        run_cmd=_fake_run_fail,
                    ),
                    runbook_store=runbook,
                    config=AutoFixConfig(dry_run=False, max_attempts=1),
                    patch_runner=_boom_runner,
                    genai_client=_FakeEscalationGenAI(),
                )
                fail_out = runner_fail.run()
                self.assertNotIn("AIzaSySecretKey12345678901234567890", fail_out)
                self.assertIn("Timeout due to selector mismatch", fail_out)
                self.assertTrue(any(c[:2] == ["git", "checkout"] and c[2] == "main" for c in cmds_fail))
                self.assertTrue(any(c[:3] == ["git", "branch", "-D"] for c in cmds_fail))
                if escalation_prompts:
                    self.assertNotIn("AIzaSySecretKey12345678901234567890", escalation_prompts[0])


if __name__ == "__main__":
    unittest.main()
