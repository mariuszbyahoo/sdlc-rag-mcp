"""Offline unit tests for core config, secret redactor, and log parser."""

from __future__ import annotations

import sys
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from sdlc_rag_mcp.config import ProfileConfigError, ProjectProfile, load_project_profile
from sdlc_rag_mcp.log_parser import ParsedErrorGroup, parse_and_group_logs
from sdlc_rag_mcp.redactor import redact_sensitive_text


class TestProjectProfileConfig(unittest.TestCase):
    def test_load_project_profile_resolves_relative_and_optional_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir).resolve()
            profiles_dir = root / "profiles"
            profiles_dir.mkdir()
            target_project = root.parent / "sample-app"

            (profiles_dir / "sample-app.yaml").write_text(
                "\n".join(
                    [
                        "name: sample-app",
                        "project_root: ../sample-app",
                        "logs_dir: logs",
                        "state_db_path: .cache/state.db",
                        "docs_path: docs/README.md",
                        "max_log_files: 4",
                        "allowed_sql_presets:",
                        "  counts: SELECT COUNT(*) AS total FROM items",
                    ]
                ),
                encoding="utf-8",
            )

            profile = load_project_profile(profiles_dir, "sample-app")
            self.assertIsInstance(profile, ProjectProfile)
            self.assertEqual(profile.name, "sample-app")
            self.assertEqual(profile.project_root, target_project)
            self.assertEqual(profile.logs_dir, (target_project / "logs").resolve())
            self.assertEqual(profile.state_db_path, (target_project / ".cache/state.db").resolve())
            self.assertEqual(profile.docs_path, (target_project / "docs/README.md").resolve())
            self.assertEqual(profile.max_log_files, 4)
            self.assertEqual(
                profile.allowed_sql_presets,
                {"counts": "SELECT COUNT(*) AS total FROM items"},
            )

            with self.assertRaises(FrozenInstanceError):
                profile.max_log_files = 10  # type: ignore[misc]

    def test_load_project_profile_defaults_and_validation_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            profiles_dir = root / "profiles"
            profiles_dir.mkdir()

            (profiles_dir / "minimal.yaml").write_text(
                "project_root: .\n",
                encoding="utf-8",
            )
            minimal = load_project_profile(profiles_dir, "minimal")
            self.assertEqual(minimal.name, "minimal")
            self.assertEqual(minimal.max_log_files, 5)
            self.assertIsNone(minimal.state_db_path)
            self.assertIsNone(minimal.docs_path)
            self.assertEqual(minimal.allowed_sql_presets, {})

            with self.assertRaises(FileNotFoundError):
                load_project_profile(profiles_dir, "missing")

            with self.assertRaises(ProfileConfigError):
                load_project_profile(profiles_dir, "../escape")

            (profiles_dir / "bad.yaml").write_text(
                "project_root: .\nmax_log_files: 0\n",
                encoding="utf-8",
            )
            with self.assertRaises(ProfileConfigError):
                load_project_profile(profiles_dir, "bad")


class TestRedactor(unittest.TestCase):
    def test_redacts_keys_headers_cookies_tokens_and_emails(self) -> None:
        raw = (
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U\n"
            "Cookie: session_id=abc123xyz; theme=dark\n"
            "GEMINI_API_KEY=AIzaSyD1234567890abcdefghij1234567890\n"
            "OPENAI=sk-proj-1234567890abcdefghij1234567890\n"
            "Bearer my_secret_bearer_token_987654\n"
            "url=https://api.example.com/v1?api_key=secret_query_val&ok=1\n"
            "user=dev.alert@example.org failed with HTTP 429\n"
        )
        cleaned = redact_sensitive_text(raw)

        self.assertNotIn("AIzaSy", cleaned)
        self.assertNotIn("sk-proj-", cleaned)
        self.assertNotIn("eyJhbGci", cleaned)
        self.assertNotIn("abc123xyz", cleaned)
        self.assertNotIn("my_secret_bearer_token_987654", cleaned)
        self.assertNotIn("secret_query_val", cleaned)
        self.assertNotIn("dev.alert@example.org", cleaned)

        self.assertIn("[REDACTED_AUTH]", cleaned)
        self.assertIn("[REDACTED_COOKIE]", cleaned)
        self.assertIn("[REDACTED_API_KEY]", cleaned)
        self.assertIn("[REDACTED_TOKEN]", cleaned)
        self.assertIn("[REDACTED_SECRET]", cleaned)
        self.assertIn("[REDACTED_EMAIL]", cleaned)
        self.assertIn("failed with HTTP 429", cleaned)

        # Idempotent
        self.assertEqual(redact_sensitive_text(cleaned), cleaned)


class TestLogParser(unittest.TestCase):
    def test_parses_groups_domains_and_respects_limit_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            logs_dir = Path(tmp_dir)

            # Older file should be ignored when limit_files=2
            (logs_dir / "app-20261215-010000.log").write_text(
                "2026-12-15 01:00:00 | ERROR | src.old | Legacy crash ValueError: old\n",
                encoding="utf-8",
            )

            (logs_dir / "app-20261216-010000.log").write_text(
                "\n".join(
                    [
                        "2026-12-16 01:00:01 | INFO | httpx2 | HTTP Request: POST https://generativelanguage.googleapis.com/v1/models/gemini:generateContent \"HTTP/1.1 200 OK\"",
                        "2026-12-16 01:00:02 | INFO | httpx2 | HTTP Request: POST https://generativelanguage.googleapis.com/v1/models/gemini:generateContent \"HTTP/1.1 429 Too Many Requests\"",
                        "2026-12-16 01:00:03 | WARNING | src.runner | Needs verification (expired/missing listing) 'Role A' (https://www.linkedin.com/jobs/1): HTTP 404 (page not found)",
                        "2026-12-16 01:00:04 | WARNING | src.runner | Needs verification (expired/missing listing) 'Role B' (https://justjoin.it/offer/2): HTTP 404 (page not found)",
                    ]
                ),
                encoding="utf-8",
            )

            (logs_dir / "app-20261217-010000.log").write_text(
                "\n".join(
                    [
                        "2026-12-17 01:00:01 | WARNING | src.runner | Cloudflare/bot challenge detected for 'Role C' (https://startup.jobs/1): Cloudflare / bot challenge detected (page title matched 'just a moment'); leaving tab open.",
                        "2026-12-17 01:00:02 | WARNING | src.runner | Cloudflare/bot challenge detected for 'Role D' (https://himalayas.app/2): Cloudflare / bot challenge detected (page title matched 'attention required'); leaving tab open.",
                        "2026-12-17 01:00:03 | WARNING | src.browser.form_executor | Action click on f_1 (Consent checkbox) failed: Locator.click: Timeout 30000ms exceeded.",
                        "Call log:",
                        "  - waiting for locator('[data-ai-field-id=\"f_1\"]')",
                        "2026-12-17 01:00:04 | WARNING | src.browser.form_executor | Action click on f_9 (Submit consent) failed: Locator.click: Timeout 15000ms exceeded.",
                        "2026-12-17 01:00:05 | WARNING | src.browser.form_executor | Submission guardrail blocked click on f_0 (label='APPLY', value='APPLY', filled=0).",
                        "2026-12-17 01:00:06 | ERROR | src.api | Upstream failed with HTTP 503 Service Unavailable for contact admin@secret.io",
                        "2026-12-17 01:00:07 | ERROR | src.worker | Unhandled failure",
                        "Traceback (most recent call last):",
                        "  File \"worker.py\", line 42, in run",
                        "    raise RuntimeError('boom')",
                        "RuntimeError: boom",
                        "2026-12-17 01:00:08 | WARNING | src.runner | Minor cache miss observed",
                    ]
                ),
                encoding="utf-8",
            )

            groups = parse_and_group_logs(logs_dir, limit_files=2)
            self.assertTrue(all(isinstance(g, ParsedErrorGroup) for g in groups))

            by_category = {g.category: g for g in groups}
            self.assertNotIn("src.old", "\n".join(g.signature for g in groups))
            self.assertEqual(by_category["http_4xx"].count, 2)
            self.assertEqual(by_category["http_4xx"].domains, ("justjoin.it", "linkedin.com"))
            self.assertEqual(by_category["cloudflare"].count, 2)
            self.assertEqual(by_category["cloudflare"].domains, ("himalayas.app", "startup.jobs"))
            self.assertEqual(by_category["timeout"].count, 2)
            self.assertEqual(by_category["rate_limit_429"].count, 1)
            self.assertEqual(by_category["guardrail"].count, 1)
            self.assertEqual(by_category["http_5xx"].count, 1)
            self.assertIn("[REDACTED_EMAIL]", by_category["http_5xx"].sample_line)
            self.assertEqual(by_category["exception"].count, 1)
            self.assertEqual(by_category["warning"].count, 1)

    def test_empty_or_missing_logs_dir_returns_empty_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            missing = Path(tmp_dir) / "does-not-exist"
            self.assertEqual(parse_and_group_logs(missing), [])
            self.assertEqual(parse_and_group_logs(Path(tmp_dir), limit_files=0), [])


if __name__ == "__main__":
    unittest.main()
