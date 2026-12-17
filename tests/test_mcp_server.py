"""Offline unit tests for FastMCP server tools and job-hunter project profile."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _REPO_ROOT / "src"
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from sdlc_rag_mcp.config import load_project_profile
from sdlc_rag_mcp.db_auditor import ReadOnlyViolationError, run_readonly_audit
from sdlc_rag_mcp.log_parser import ParsedErrorGroup
from sdlc_rag_mcp.runbook import RunbookEntry, RunbookStore
from server import SdlcRagService, create_mcp_server, main


class _FakeFastMCP:
    def __init__(self, name: str) -> None:
        self.name = name
        self.tools: dict[str, Any] = {}
        self.run_transports: list[str] = []

    def tool(self):
        def _decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return _decorator

    def run(self, *, transport: str = "stdio") -> None:
        self.run_transports.append(transport)


class _FakeGeminiClient:
    def __init__(self) -> None:
        self.triage_calls: list[tuple[list[ParsedErrorGroup], list[RunbookEntry]]] = []
        self.fix_calls: list[tuple[str, str, list[RunbookEntry]]] = []
        self.test_calls: list[tuple[str, str]] = []

    def triage_error_groups(self, groups, runbook_hits=()):
        self.triage_calls.append((list(groups), list(runbook_hits)))
        return "## Top Blocker\nCloudflare challenges on job boards."

    def suggest_fix(self, error_excerpt: str, code_context: str = "", runbook_hits=()):
        self.fix_calls.append((error_excerpt, code_context, list(runbook_hits)))
        return "## Root Cause\nMissing retry guard."

    def draft_regression_test(self, error_excerpt: str, target_test_context: str = ""):
        self.test_calls.append((error_excerpt, target_test_context))
        return "class TestRegression(unittest.TestCase):\n    pass"


class TestJobHunterProfileAndMcpServer(unittest.TestCase):
    def _seed_seen_opportunities_db(self, db_path: Path) -> None:
        conn = sqlite3.connect(str(db_path))
        with conn:
            conn.execute(
                """
                CREATE TABLE seen_opportunities (
                    canonical_key TEXT PRIMARY KEY,
                    opportunity_id TEXT NOT NULL,
                    normalized_url TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    last_fit_score INTEGER,
                    last_decision TEXT,
                    organization TEXT NOT NULL DEFAULT '',
                    description_snippet TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.executemany(
                """
                INSERT INTO seen_opportunities (
                    canonical_key, opportunity_id, normalized_url, source_name, title,
                    first_seen_at, last_seen_at, last_fit_score, last_decision, organization
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        "k1",
                        "id_1",
                        "https://example.com/1",
                        "web_search",
                        "Senior .NET Engineer",
                        "2026-12-17T01:00:00Z",
                        "2026-12-17T02:00:00Z",
                        68,
                        "reject",
                        "Acme",
                    ),
                    (
                        "k2",
                        "id_2",
                        "https://example.com/2",
                        "remotive",
                        "Backend C# Engineer",
                        "2026-12-17T01:00:00Z",
                        "2026-12-17T03:00:00Z",
                        85,
                        "needs_verification",
                        "BetaCo",
                    ),
                ],
            )
        conn.close()

    def test_job_hunter_profile_yaml_and_sql_presets_against_temp_db(self) -> None:
        profile = load_project_profile(_REPO_ROOT / "profiles", "job-hunter")
        self.assertEqual(profile.name, "job-hunter")
        self.assertEqual(profile.project_root.name, "job-hunter")
        self.assertEqual(profile.logs_dir.name, "logs")
        self.assertIsNotNone(profile.state_db_path)
        self.assertEqual(profile.state_db_path.name, "seen_opportunities.db")
        self.assertIsNotNone(profile.docs_path)
        self.assertEqual(profile.docs_path.name, "SYSTEM_REFERENCE.md")
        self.assertEqual(
            set(profile.allowed_sql_presets.keys()),
            {"decision_counts", "borderline_scores", "recent_needs_verification"},
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_db = Path(tmp_dir) / "seen.db"
            self._seed_seen_opportunities_db(temp_db)

            counts = run_readonly_audit(temp_db, profile.allowed_sql_presets["decision_counts"])
            self.assertEqual(len(counts), 2)

            borderline = run_readonly_audit(
                temp_db, profile.allowed_sql_presets["borderline_scores"]
            )
            self.assertEqual(len(borderline), 1)
            self.assertEqual(borderline[0]["opportunity_id"], "id_1")

            needs_ver = run_readonly_audit(
                temp_db, profile.allowed_sql_presets["recent_needs_verification"]
            )
            self.assertEqual(len(needs_ver), 1)
            self.assertEqual(needs_ver[0]["opportunity_id"], "id_2")

    def test_registers_five_mcp_tools_and_executes_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            profiles_dir = root / "profiles"
            project_dir = root / "demo-project"
            logs_dir = project_dir / "logs"
            docs_dir = project_dir / "docs"
            profiles_dir.mkdir()
            logs_dir.mkdir(parents=True)
            docs_dir.mkdir(parents=True)

            state_db = project_dir / "state.db"
            self._seed_seen_opportunities_db(state_db)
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

            runbook_store = RunbookStore(root / ".cache" / "runbook.db")
            fake_gemini = _FakeGeminiClient()
            service = SdlcRagService(
                profiles_dir=profiles_dir,
                runbook_store=runbook_store,
                gemini_client=fake_gemini,  # type: ignore[arg-type]
            )
            server = create_mcp_server(service=service, fastmcp_cls=_FakeFastMCP)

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
                },
            )

            # Record a resolution first (verifying secret redaction too)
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
            self.assertEqual(len(fake_gemini.triage_calls), 1)
            _, matched_hits = fake_gemini.triage_calls[0]
            self.assertEqual(len(matched_hits), 1)
            self.assertIn("[REDACTED_EMAIL]", matched_hits[0].root_cause)

            preset_json = json.loads(
                server.tools["query_project_state"](
                    project="demo",
                    preset_or_sql="borderline_scores",
                )
            )
            self.assertEqual(preset_json["preset"], "borderline_scores")
            self.assertEqual(preset_json["row_count"], 1)

            adhoc_json = json.loads(
                server.tools["query_project_state"](
                    project="demo",
                    preset_or_sql="SELECT COUNT(*) AS total FROM seen_opportunities",
                )
            )
            self.assertEqual(adhoc_json["rows"], [{"total": 2}])

            with self.assertRaises(ReadOnlyViolationError):
                server.tools["query_project_state"](
                    project="demo",
                    preset_or_sql="DELETE FROM seen_opportunities",
                )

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

    def test_create_mcp_server_with_installed_sdk_and_main_stdio(self) -> None:
        service = SdlcRagService(
            profiles_dir=_REPO_ROOT / "profiles",
            runbook_store=RunbookStore(Path("/tmp/unused-runbook.db")),
            gemini_client=_FakeGeminiClient(),  # type: ignore[arg-type]
        )
        sdk_server = create_mcp_server(service=service)
        self.assertEqual(sdk_server.name, "sdlc-rag-mcp")

        fake_server = _FakeFastMCP("sdlc-rag-mcp")
        rc = main(service=service, server_factory=lambda **_kw: fake_server)
        self.assertEqual(rc, 0)
        self.assertEqual(fake_server.run_transports, ["stdio"])


if __name__ == "__main__":
    unittest.main()
