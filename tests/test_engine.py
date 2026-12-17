"""Offline unit tests for runbook store, read-only SQLite auditor, and Gemini client."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from sdlc_rag_mcp.db_auditor import ReadOnlyViolationError, run_readonly_audit
from sdlc_rag_mcp.gemini_client import GeminiTriageClient, GeminiTriageError
from sdlc_rag_mcp.log_parser import ParsedErrorGroup
from sdlc_rag_mcp.runbook import RunbookEntry, RunbookStore


class TestRunbookStore(unittest.TestCase):
    def test_record_upsert_and_find_matching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / ".cache" / "runbook.db"
            store = RunbookStore(db_path=db_path)

            entry = store.record_resolution(
                signature="rate_limit_429:httpx2:http request 429",
                root_cause="Exceeded 15 RPM free-tier quota",
                fix_summary="Increase min_request_interval_seconds to 4.5s",
                tags=["gemini", "quota", "gemini"],
            )
            self.assertIsInstance(entry, RunbookEntry)
            self.assertEqual(entry.tags, ("gemini", "quota"))

            # Upsert updates existing signature cleanly
            updated = store.record_resolution(
                signature="rate_limit_429:httpx2:http request 429",
                root_cause="Exceeded 15 RPM free-tier quota during burst",
                fix_summary="Enforce 4.5s pacing and honor retryDelay",
                tags=["gemini", "429"],
            )
            self.assertEqual(updated.fix_summary, "Enforce 4.5s pacing and honor retryDelay")

            store.record_resolution(
                signature="cloudflare:src.runner:bot challenge",
                root_cause="Turnstile anti-bot page returned",
                fix_summary="Leave browser tab open for manual human verification",
                tags=["playwright", "cloudflare"],
            )

            exact_hits = store.find_matching("rate_limit_429:httpx2:http request 429", limit=5)
            self.assertGreaterEqual(len(exact_hits), 1)
            self.assertEqual(exact_hits[0].signature, "rate_limit_429:httpx2:http request 429")
            self.assertEqual(exact_hits[0].fix_summary, "Enforce 4.5s pacing and honor retryDelay")

            keyword_hits = store.find_matching("turnstile", limit=5)
            self.assertEqual(len(keyword_hits), 1)
            self.assertEqual(keyword_hits[0].signature, "cloudflare:src.runner:bot challenge")

            self.assertEqual(store.find_matching("   "), [])


class TestReadOnlyAuditor(unittest.TestCase):
    def _create_sample_db(self, db_path: Path) -> None:
        conn = sqlite3.connect(str(db_path))
        with conn:
            conn.execute(
                "CREATE TABLE seen_opportunities (id INTEGER PRIMARY KEY, status TEXT, score INTEGER)"
            )
            for idx in range(1, 11):
                status = "needs_verification" if idx % 2 == 0 else "delete_pending"
                conn.execute(
                    "INSERT INTO seen_opportunities (id, status, score) VALUES (?, ?, ?)",
                    (idx, status, 60 + idx),
                )
        conn.close()

    def test_allows_select_with_capping_and_rejects_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "state.db"
            self._create_sample_db(db_path)

            rows = run_readonly_audit(
                db_path,
                "SELECT id, status, score FROM seen_opportunities ORDER BY id ASC",
                max_rows=3,
            )
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0], {"id": 1, "status": "delete_pending", "score": 61})

            # String literal containing 'delete_pending' should be allowed
            literal_rows = run_readonly_audit(
                db_path,
                "SELECT id FROM seen_opportunities WHERE status = 'delete_pending'",
                max_rows=10,
            )
            self.assertEqual(len(literal_rows), 5)

            # CTE WITH ... SELECT is allowed
            cte_rows = run_readonly_audit(
                db_path,
                "WITH filtered AS (SELECT id FROM seen_opportunities WHERE score >= 68) SELECT COUNT(*) AS cnt FROM filtered",
            )
            self.assertEqual(cte_rows, [{"cnt": 3}])

            dangerous_queries = [
                "DELETE FROM seen_opportunities",
                "INSERT INTO seen_opportunities VALUES (99, 'x', 100)",
                "UPDATE seen_opportunities SET score = 0",
                "DROP TABLE seen_opportunities",
                "ALTER TABLE seen_opportunities ADD COLUMN extra TEXT",
                "PRAGMA writable_schema = ON",
                "SELECT 1; DELETE FROM seen_opportunities",
                "/* harmless */ DROP TABLE seen_opportunities",
            ]
            for bad_sql in dangerous_queries:
                with self.subTest(sql=bad_sql):
                    with self.assertRaises(ReadOnlyViolationError):
                        run_readonly_audit(db_path, bad_sql)

    def test_missing_db_raises_without_creating_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            missing_db = Path(tmp_dir) / "missing.db"
            with self.assertRaises(FileNotFoundError):
                run_readonly_audit(missing_db, "SELECT 1")
            self.assertFalse(missing_db.exists())


class TestGeminiTriageClient(unittest.TestCase):
    def test_redacts_secrets_across_all_methods_with_mocked_genai_client(self) -> None:
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = SimpleNamespace(
            text="## Top Blocker\nRate limit hit."
        )

        with patch("sdlc_rag_mcp.gemini_client.genai.Client", return_value=mock_client) as client_cls:
            triage_client = GeminiTriageClient(
                api_key="test-key-not-used-over-network",
                model="gemini-2.5-flash",
            )

            groups = [
                ParsedErrorGroup(
                    signature="rate_limit_429:httpx2:http 429",
                    category="rate_limit_429",
                    count=4,
                    sample_line=(
                        "POST https://api.example.com?api_key=AIzaSySecretKey1234567890abcdefgh "
                        "Authorization: Bearer tok_secret_value_12345 user=ops@example.com"
                    ),
                    domains=("api.example.com",),
                )
            ]
            runbook_hits = [
                RunbookEntry(
                    signature="rate_limit_429:httpx2:http 429",
                    root_cause="Burst exceeded quota for owner@example.com",
                    fix_summary="Add 4.5s request pacing",
                    tags=("quota",),
                    recorded_at="2026-12-17T00:00:00+00:00",
                )
            ]

            report = triage_client.triage_error_groups(groups, runbook_hits)
            self.assertIn("Top Blocker", report)
            client_cls.assert_called_once_with(api_key="test-key-not-used-over-network")

            triage_contents = mock_client.models.generate_content.call_args.kwargs["contents"]
            self.assertNotIn("AIzaSySecretKey", triage_contents)
            self.assertNotIn("tok_secret_value_12345", triage_contents)
            self.assertNotIn("ops@example.com", triage_contents)
            self.assertNotIn("owner@example.com", triage_contents)
            self.assertIn("[REDACTED_EMAIL]", triage_contents)

            fix = triage_client.suggest_fix(
                "Error with key sk-proj-1234567890abcdefghijklmnop",
                code_context="headers = {'Authorization': 'Bearer abcdefgh123456'}",
                runbook_hits=runbook_hits,
            )
            self.assertIn("Top Blocker", fix)
            fix_contents = mock_client.models.generate_content.call_args.kwargs["contents"]
            self.assertNotIn("sk-proj-1234567890abcdefghijklmnop", fix_contents)
            self.assertNotIn("abcdefgh123456", fix_contents)

            test_draft = triage_client.draft_regression_test(
                "Cookie: session=supersecret999 failed",
                target_test_context="def call(): api_key='AIzaSy1234567890abcdefghij12345'",
            )
            self.assertIn("Top Blocker", test_draft)
            draft_contents = mock_client.models.generate_content.call_args.kwargs["contents"]
            self.assertNotIn("supersecret999", draft_contents)
            self.assertNotIn("AIzaSy1234567890abcdefghij12345", draft_contents)

    def test_empty_groups_skips_llm_call_and_missing_key_raises(self) -> None:
        mock_client = MagicMock()
        triage_client = GeminiTriageClient(client=mock_client)
        self.assertIn(
            "No actionable error or warning groups",
            triage_client.triage_error_groups([]),
        )
        mock_client.models.generate_content.assert_not_called()

        with patch.dict("os.environ", {"GEMINI_API_KEY": ""}, clear=False):
            unconfigured = GeminiTriageClient(api_key="")
            with self.assertRaises(GeminiTriageError):
                unconfigured.suggest_fix("TimeoutError: exceeded 30s")

    def test_model_tiering_and_four_case_contract_test_prompt(self) -> None:
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = SimpleNamespace(text="ok")

        with patch.dict(
            "os.environ",
            {
                "GEMINI_FAST_MODEL": "gemini-fast-tier",
                "GEMINI_PATCH_MODEL": "gemini-patch-tier",
            },
            clear=False,
        ):
            tiered = GeminiTriageClient(client=mock_client)
            self.assertEqual(tiered.fast_model, "gemini-fast-tier")
            self.assertEqual(tiered.patch_model, "gemini-patch-tier")

            tiered.triage_error_groups(
                [
                    ParsedErrorGroup(
                        signature="timeout:src.runner:timeout",
                        category="timeout",
                        count=1,
                        sample_line="TimeoutError",
                        domains=(),
                    )
                ]
            )
            self.assertEqual(
                mock_client.models.generate_content.call_args.kwargs["model"],
                "gemini-fast-tier",
            )

            tiered.suggest_fix("TimeoutError: 30s")
            self.assertEqual(
                mock_client.models.generate_content.call_args.kwargs["model"],
                "gemini-patch-tier",
            )

            tiered.draft_regression_test("TimeoutError: 30s")
            draft_call = mock_client.models.generate_content.call_args.kwargs
            self.assertEqual(draft_call["model"], "gemini-fast-tier")
            sys_inst = draft_call["config"].system_instruction
            for expected in ("subTest", "Happy path", "Boundary", "Invalid", "Security"):
                self.assertIn(expected, sys_inst)


if __name__ == "__main__":
    unittest.main()
