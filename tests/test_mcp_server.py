"""Offline unit tests for FastMCP server tools and the bundled example profile."""

from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _REPO_ROOT / "src"
for _p in (str(_REPO_ROOT), str(_SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from sdlc_rag_mcp.config import load_project_profile
from sdlc_rag_mcp.db_auditor import ReadOnlyViolationError
from sdlc_rag_mcp.runbook import RunbookStore
from server import SdlcRagService, create_mcp_server, main
from tests.fakes import CleanServerEnvMixin, FakeFastMCP, FakeGeminiClient, seed_seen_opportunities_db


class TestExampleProfileAndMcpServer(CleanServerEnvMixin, unittest.TestCase):
    def _build_demo_workspace(self, root: Path) -> tuple[Path, FakeGeminiClient]:
        profiles_dir = root / "profiles"
        project_dir = root / "demo-project"
        logs_dir = project_dir / "logs"
        docs_dir = project_dir / "docs"
        profiles_dir.mkdir()
        logs_dir.mkdir(parents=True)
        docs_dir.mkdir(parents=True)

        seed_seen_opportunities_db(project_dir / "state.db")
        (docs_dir / "SYSTEM_REFERENCE.md").write_text("# Demo Docs\n", encoding="utf-8")
        (logs_dir / "demo-20261217-050000.log").write_text(
            "\n".join(
                [
                    "2026-12-17 05:00:01 | WARNING | src.runner | Cloudflare/bot challenge detected for 'Role A' (https://startup.jobs/1): Cloudflare / bot challenge detected",
                    "2026-12-17 05:00:02 | WARNING | src.runner | Cloudflare/bot challenge detected for 'Role B' (https://himalayas.app/2): Cloudflare / bot challenge detected",
                ]
            ),
            encoding="utf-8",
        )
        (profiles_dir / "demo.yaml").write_text(
            "\n".join(
                [
                    "name: demo",
                    f"project_root: {project_dir}",
                    "logs_dir: logs",
                    "state_db_path: state.db",
                    "docs_path: docs/SYSTEM_REFERENCE.md",
                    "max_log_files: 3",
                    "allowed_sql_presets:",
                    "  borderline_scores: SELECT opportunity_id, last_fit_score FROM seen_opportunities WHERE last_fit_score BETWEEN 60 AND 75",
                ]
            ),
            encoding="utf-8",
        )
        return profiles_dir, FakeGeminiClient()

    def test_example_profile_runs_standalone_with_tool_defaults(self) -> None:
        profile = load_project_profile(_REPO_ROOT / "profiles", "example")
        self.assertTrue(profile.project_root.is_relative_to(_REPO_ROOT))
        for name in profile.rag_include_dirs + profile.rag_include_files:
            with self.subTest(path=name):
                self.assertTrue((profile.project_root / name).exists())

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            shutil.copytree(_REPO_ROOT / "profiles", root / "profiles")
            shutil.copytree(profile.project_root, root / profile.project_root.relative_to(_REPO_ROOT))
            service = SdlcRagService(
                profiles_dir=root / "profiles",
                runbook_store=RunbookStore(root / "runbook.db"),
                gemini_client=FakeGeminiClient(),  # type: ignore[arg-type]
            )
            server = create_mcp_server(service=service, fastmcp_cls=FakeFastMCP)
            report = json.loads(server.tools["get_run_report"]())
            self.assertEqual((report["evaluated"], report["errors"]), (3, 1))
            hint = json.loads(server.tools["record_domain_hint"](domain="example.com", note="n"))
            self.assertEqual(hint["domain"], "example.com")
            self.assertIn("Detected error groups: 1", server.tools["triage_logs"](project="example"))

    def test_registers_exactly_the_documented_mcp_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            profiles_dir, fake_gemini = self._build_demo_workspace(root)
            service = SdlcRagService(
                profiles_dir=profiles_dir,
                runbook_store=RunbookStore(root / ".cache" / "runbook.db"),
                gemini_client=fake_gemini,  # type: ignore[arg-type]
            )
            server = create_mcp_server(service=service, fastmcp_cls=FakeFastMCP)
            self.assertEqual(server.name, "sdlc-rag-mcp")
            self.assertEqual(
                set(server.tools.keys()),
                {
                    "triage_logs",
                    "query_project_state",
                    "suggest_fix_with_context",
                    "generate_regression_test",
                    "record_resolution",
                    "search_project",
                    "summarize_log_issues",
                    "reindex_project",
                    "run_autofix_cycle",
                    "get_run_report",
                    "record_domain_hint",
                },
            )
            readme = (_REPO_ROOT / "README.md").read_text(encoding="utf-8")
            documented = re.findall(r"^\| `(\w+)` \|", readme, re.MULTILINE)
            self.assertEqual(sorted(documented), sorted(server.tools))

    def test_triage_runbook_and_fix_tools_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            profiles_dir, fake_gemini = self._build_demo_workspace(root)
            service = SdlcRagService(
                profiles_dir=profiles_dir,
                runbook_store=RunbookStore(root / ".cache" / "runbook.db"),
                gemini_client=fake_gemini,  # type: ignore[arg-type]
            )
            server = create_mcp_server(service=service, fastmcp_cls=FakeFastMCP)

            rec_out = server.tools["record_resolution"](
                signature="cloudflare:src.runner:cloudflare/bot challenge detected for '<str>' (<url>): cloudflare / bot challenge detected",
                root_cause="Turnstile page blocked automated inspection for ops@example.com",
                fix_summary="Leave tab open for manual human verification",
                tags=["cloudflare", "playwright"],
            )
            self.assertIn("Recorded runbook resolution", rec_out)

            triage_out = server.tools["triage_logs"](project="demo", limit_files=2)
            self.assertIn("Detected error groups: 1", triage_out)
            self.assertIn("Top Blocker", triage_out)
            self.assertIn("[REDACTED_EMAIL]", fake_gemini.triage_calls[0][1][0].root_cause)

            fix_out = server.tools["suggest_fix_with_context"](
                project="demo",
                error_excerpt="Cloudflare / bot challenge detected with key AIzaSy1234567890abcdefghij12345",
                code_context="def check_page(): pass",
            )
            self.assertIn("Missing retry guard", fix_out)
            self.assertNotIn("AIzaSy", fake_gemini.fix_calls[0][0])

            test_out = server.tools["generate_regression_test"](
                project="demo",
                error_excerpt="HTTP 429 RESOURCE_EXHAUSTED",
                target_test_context="tests/test_evaluator.py",
            )
            self.assertIn("TestRegression", test_out)

    def test_query_project_state_presets_adhoc_and_readonly_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            profiles_dir, fake_gemini = self._build_demo_workspace(root)
            service = SdlcRagService(
                profiles_dir=profiles_dir,
                runbook_store=RunbookStore(root / ".cache" / "runbook.db"),
                gemini_client=fake_gemini,  # type: ignore[arg-type]
            )
            server = create_mcp_server(service=service, fastmcp_cls=FakeFastMCP)

            cases = [
                ("borderline_scores", "borderline_scores", 1),
                ("SELECT COUNT(*) AS total FROM seen_opportunities", None, 1),
            ]
            for query, expected_preset, expected_rows in cases:
                with self.subTest(query=query):
                    payload = json.loads(
                        server.tools["query_project_state"](project="demo", preset_or_sql=query)
                    )
                    self.assertEqual(payload["preset"], expected_preset)
                    self.assertEqual(payload["row_count"], expected_rows)

            with self.assertRaises(ReadOnlyViolationError):
                server.tools["query_project_state"](
                    project="demo",
                    preset_or_sql="DELETE FROM seen_opportunities",
                )

    def test_create_mcp_server_with_installed_sdk_and_main_stdio(self) -> None:
        service = SdlcRagService(
            profiles_dir=_REPO_ROOT / "profiles",
            runbook_store=RunbookStore(Path("/tmp/unused-runbook.db")),
            gemini_client=FakeGeminiClient(),  # type: ignore[arg-type]
        )
        sdk_server = create_mcp_server(service=service)
        self.assertEqual(sdk_server.name, "sdlc-rag-mcp")

        fake_server = FakeFastMCP("sdlc-rag-mcp")
        rc = main(service=service, server_factory=lambda **_kw: fake_server)
        self.assertEqual(rc, 0)
        self.assertEqual(fake_server.run_transports, ["stdio"])

    def test_triage_logs_and_autofix_handle_gemini_triage_error_gracefully(self) -> None:
        from sdlc_rag_mcp.gemini_client import GeminiTriageError

        class _FailingGeminiClient:
            def triage_error_groups(self, *_args, **_kwargs) -> str:
                raise GeminiTriageError("API key AIzaSySecretKey12345678901234567890 is invalid")

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            profiles_dir, _ = self._build_demo_workspace(root)
            service = SdlcRagService(
                profiles_dir=profiles_dir,
                runbook_store=RunbookStore(root / ".cache" / "runbook.db"),
                gemini_client=_FailingGeminiClient(),  # type: ignore[arg-type]
                chroma_dir=root / ".cache" / "chroma",
            )
            triage_out = service.triage_logs("demo", limit_files=1)
            with self.subTest(case="triage_fallback_header"):
                self.assertIn("Detected error groups:", triage_out)
                self.assertIn("[GEMINI TRIAGE UNAVAILABLE]", triage_out)
            with self.subTest(case="triage_redacts_secret_in_error"):
                self.assertNotIn("AIzaSySecretKey12345678901234567890", triage_out)

            autofix_out = service.run_autofix_cycle("demo", dry_run=True)
            with self.subTest(case="autofix_dry_run_succeeds_with_fallback"):
                self.assertIn("## AutoFix Dry-Run Plan (demo)", autofix_out)
                self.assertIn("[GEMINI TRIAGE UNAVAILABLE]", autofix_out)


if __name__ == "__main__":
    unittest.main()
