"""Real-git tests (temporary repositories) for the live autofix stash safeguard."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _REPO_ROOT / "src"
for _p in (str(_REPO_ROOT), str(_SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from sdlc_rag_mcp.autofix import (
    AutoFixConfig,
    AutoFixRunner,
    CodeContextPlugin,
    CodePatchPlugin,
    DiagnosticsPlugin,
    VerificationPlugin,
)
from sdlc_rag_mcp.config import ProjectProfile
from sdlc_rag_mcp.runbook import RunbookStore

_STASH_LABEL = "sdlc-rag-mcp autofix backup"


class TestAutoFixStashSafeguard(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / "target"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.repo / "notes.txt").write_text("committed\n", encoding="utf-8")
        (self.repo / "staged.txt").write_text("committed\n", encoding="utf-8")
        self._git("init", "-q", "-b", "main")
        for key, value in (
            ("user.name", "Test"),
            ("user.email", "test@example.com"),
            ("commit.gpgsign", "false"),
            ("core.hooksPath", str(self.base / "hooks")),
        ):
            self._git("config", key, value)
        self._git("add", ".")
        self._git("commit", "-q", "-m", "init")

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.repo, capture_output=True, text=True, check=True
        ).stdout

    def _make_dirty(self) -> str:
        (self.repo / "src" / "app.py").write_text("VALUE = 1\nWIP = True\n", encoding="utf-8")
        (self.repo / "notes.txt").unlink()
        (self.repo / "staged.txt").write_text("staged edit\n", encoding="utf-8")
        self._git("add", "staged.txt")
        (self.repo / "draft.txt").write_text("untracked draft\n", encoding="utf-8")
        return self._git("status", "--porcelain")

    def _assert_intact(self, status_before: str) -> None:
        self.assertEqual(self._git("status", "--porcelain"), status_before)
        self.assertEqual(
            (self.repo / "src" / "app.py").read_text(encoding="utf-8"), "VALUE = 1\nWIP = True\n"
        )
        self.assertFalse((self.repo / "notes.txt").exists())
        self.assertEqual((self.repo / "staged.txt").read_text(encoding="utf-8"), "staged edit\n")
        self.assertEqual((self.repo / "draft.txt").read_text(encoding="utf-8"), "untracked draft\n")

    def _run(
        self,
        *,
        tests_pass: bool = False,
        on_tests: Callable[[], None] = lambda: None,
        failing_git: tuple[str, ...] | None = None,
    ) -> tuple[str, list[list[str]]]:
        cmds: list[list[str]] = []

        def _run_cmd(args, **kwargs):
            cmds.append(list(args))
            if "unittest" in args:
                on_tests()
                return subprocess.CompletedProcess(args, 0 if tests_pass else 1, "Ran 1 test in 0.01s", "")
            if failing_git and tuple(args[1 : 1 + len(failing_git)]) == failing_git:
                return subprocess.CompletedProcess(args, 1, "", "simulated git failure")
            return subprocess.run(args, **kwargs)

        runbook = RunbookStore(self.base / "runbook.db")
        patcher = CodePatchPlugin(project_root=self.repo)

        def _patch_once(_system: str, _user: str) -> str:
            app = self.repo / "src" / "app.py"
            if "VALUE = 1" in app.read_text(encoding="utf-8"):
                patcher.apply_exact_patch("src/app.py", "VALUE = 1", "VALUE = 2")
            return "patched"

        runner = AutoFixRunner(
            profile=ProjectProfile(name="demo", project_root=self.repo, logs_dir=self.repo / "logs"),
            diagnostics=DiagnosticsPlugin(
                project_name="demo", triage_fn=lambda _p, _l: "1 blocker", runbook_store=runbook
            ),
            code_context=CodeContextPlugin(
                project_name="demo", project_root=self.repo, search_fn=lambda *_a: "ctx"
            ),
            code_patch=patcher,
            verification=VerificationPlugin(
                project_name="demo", project_root=self.repo, run_cmd=_run_cmd
            ),
            runbook_store=runbook,
            config=AutoFixConfig(dry_run=False, max_attempts=2),
            patch_runner=_patch_once,
            genai_client=object(),
        )
        return runner.run(), cmds

    def test_failed_run_on_dirty_tree_keeps_changes_intact(self) -> None:
        before = self._make_dirty()
        out, cmds = self._run()

        self.assertIn("AutoFix failed after 2 attempt(s)", out)
        self._assert_intact(before)
        self.assertEqual(self._git("branch", "--show-current").strip(), "main")
        self.assertEqual(self._git("branch", "--list", "autofix/*"), "")
        self.assertEqual(self._git("stash", "list"), "")

        push = next(c for c in cmds if c[:3] == ["git", "stash", "push"])
        self.assertIn("--include-untracked", push)
        self.assertRegex(push[-1], rf"^{_STASH_LABEL} \d{{8}}-\d{{6}}$")
        self.assertLess(cmds.index(push), next(i for i, c in enumerate(cmds) if c[1] == "checkout"))

    def test_dirty_tree_is_untouched_when_backup_cannot_be_made(self) -> None:
        for failing in (("stash", "push"), ("status",)):
            with self.subTest(failing=failing):
                self._git("reset", "-q", "--hard")
                before = self._make_dirty()
                out, cmds = self._run(failing_git=failing)
                self.assertIn("AutoFix aborted", out)
                self._assert_intact(before)
                self.assertFalse(any(c[1] == "checkout" or "unittest" in c for c in cmds))

    def test_changes_return_when_git_steps_fail_after_the_backup(self) -> None:
        before = self._make_dirty()
        for failing in (("checkout", "-b"), ("checkout", "HEAD"), ("commit",)):
            with self.subTest(failing=failing):
                out, _ = self._run(failing_git=failing, tests_pass=failing == ("commit",))
                self.assertIn("AutoFix failed", out)
                self._assert_intact(before)
                self.assertEqual(self._git("branch", "--show-current").strip(), "main")

    def test_files_left_by_the_run_do_not_block_restore(self) -> None:
        before = self._make_dirty()
        out, _ = self._run(
            on_tests=lambda: (self.repo / "draft.txt").write_text("from tests\n", encoding="utf-8")
        )
        self._assert_intact(before)
        self.assertIn("autofix leftovers", out)
        self.assertIn("autofix leftovers", self._git("stash", "list"))

    def test_failed_restore_keeps_stash_and_reports_it(self) -> None:
        self._make_dirty()
        out, _ = self._run(failing_git=("stash", "pop"))
        self.assertIn("NOT restored", out)
        self.assertIn(_STASH_LABEL, self._git("stash", "list"))

    def test_older_user_stash_is_left_alone(self) -> None:
        (self.repo / "notes.txt").write_text("older work\n", encoding="utf-8")
        self._git("stash", "push", "-m", "mine")
        before = self._make_dirty()
        self._run()
        self._assert_intact(before)
        self.assertIn("mine", self._git("stash", "list"))

    def test_successful_run_commits_only_the_fix(self) -> None:
        for detached in (False, True):
            with self.subTest(detached=detached):
                if detached:
                    self._git("reset", "-q", "--hard")
                    self._git("branch", "-D", self._git("branch", "--list", "autofix/*").strip())
                    self._git("checkout", "-q", "--detach")
                    (self.repo / "draft.txt").unlink()
                head = self._git("rev-parse", "HEAD")
                before = self._make_dirty()
                out, _ = self._run(tests_pass=True)

                self.assertIn("AutoFix succeeded", out)
                self._assert_intact(before)
                self.assertEqual(self._git("rev-parse", "HEAD"), head)
                branch = self._git("for-each-ref", "--format=%(refname:short)", "refs/heads/autofix").strip()
                self.assertEqual(self._git("show", f"{branch}:src/app.py"), "VALUE = 2\n")
                self.assertEqual(
                    self._git("diff", "--name-only", "main", branch).split(), ["src/app.py"]
                )

    def test_clean_tree_creates_no_stash(self) -> None:
        _, cmds = self._run()
        self.assertFalse(any(c[:3] == ["git", "stash", "push"] for c in cmds))
        self.assertEqual(self._git("status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
