"""Offline unit tests for vault/key RAG ignore rules, Domain Playbook, and CDP snapshot diff."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from sdlc_rag_mcp.domain_playbook import learn_from_open_tab, record_domain_hint
from sdlc_rag_mcp.rag.config import DevRagConfig


class TestDomainPlaybookAndRagIgnore(unittest.TestCase):
    def test_rag_config_ignores_vault_key_and_enc_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            cfg = DevRagConfig(project_root=root, chroma_dir=root / ".cache" / "chroma")
            cases = [
                ("vault.key", root / "vault.key", True),
                ("nested_key", root / "secrets" / "prod.key", True),
                ("credentials.enc", root / "credentials.enc", True),
                ("nested_enc", root / "data" / "backup.enc", True),
                ("normal_py", root / "src" / "app.py", False),
            ]
            for label, path, expected in cases:
                with self.subTest(case=label):
                    self.assertEqual(cfg.is_ignored_path(path), expected)

    def test_domain_playbook_and_learn_from_open_tab_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            playbook_path = root / ".cache" / "domain_playbooks.json"

            with self.subTest(case="happy_path_record_and_redaction"):
                entry = record_domain_hint(
                    "https://www.Workday.com/en-US/apply",
                    requires_login=True,
                    note="Use vault login for ops@example.com with AIzaSySecretKey12345678901234567890",
                    playbook_path=playbook_path,
                )
                self.assertEqual(entry["domain"], "workday.com")
                self.assertTrue(entry["requires_login"])
                raw_saved = playbook_path.read_text(encoding="utf-8")
                self.assertNotIn("AIzaSySecretKey12345678901234567890", raw_saved)
                self.assertNotIn("ops@example.com", raw_saved)

            with self.subTest(case="boundary_dedupes_identical_notes"):
                record_domain_hint(
                    "workday.com",
                    note="Multi-step form",
                    playbook_path=playbook_path,
                )
                entry2 = record_domain_hint(
                    "workday.com",
                    note="Multi-step form",
                    playbook_path=playbook_path,
                )
                self.assertEqual(entry2["notes"].count("Multi-step form"), 1)

            with self.subTest(case="invalid_empty_domain_raises"):
                with self.assertRaises(ValueError):
                    record_domain_hint("", note="test", playbook_path=playbook_path)

            with self.subTest(case="happy_path_learn_from_open_tab_excludes_passwords"):
                secret_pw = "DoNotReadThisPassword!99"
                fake_snapshot = {
                    "has_password": True,
                    "controls": [
                        {"tag": "input", "type": "email", "label": "Work Email", "required": True},
                        {"tag": "input", "type": "password", "label": "Password", "required": True},
                    ],
                }
                fake_page = SimpleNamespace(
                    url="https://jobs.lever.co/acme/apply?token=secret_tok",
                    title=lambda: "Acme Login for alice@example.com",
                    evaluate=lambda _js: fake_snapshot,
                )
                browser_closed = {"value": False}
                fake_ctx = SimpleNamespace(pages=[fake_page])
                fake_browser = SimpleNamespace(
                    contexts=[fake_ctx],
                    close=lambda: browser_closed.__setitem__("value", True),
                )

                class _FakePWCM:
                    def __enter__(self):
                        return SimpleNamespace(
                            chromium=SimpleNamespace(connect_over_cdp=lambda _url: fake_browser)
                        )

                    def __exit__(self, *_a):
                        return False

                learned = learn_from_open_tab(
                    cdp_url="http://127.0.0.1:9222",
                    domain="jobs.lever.co",
                    playbook_path=playbook_path,
                    sync_playwright_fn=lambda: _FakePWCM(),
                )
                self.assertEqual(learned["domain"], "jobs.lever.co")
                self.assertTrue(learned["requires_login"])
                self.assertEqual(learned["controls_count"], 2)
                self.assertFalse(browser_closed["value"])
                serialized = json.dumps(learned)
                self.assertNotIn(secret_pw, serialized)
                self.assertNotIn("alice@example.com", serialized)

            with self.subTest(case="two_step_auth_signin_detection"):
                auth_cases = [
                    ("url_auth", "https://secure.indeed.com/auth?hl=en", "Accounts", True),
                    ("url_signin", "https://example.com/signin", "Portal", True),
                    ("url_login", "https://example.com/login", "Portal", True),
                    ("title_sign_in", "https://example.com/step1", "Sign In | Indeed Accounts", True),
                    ("normal_job_page", "https://example.com/jobs/123", "Senior Python Dev", False),
                ]
                for label, url, title, expected_login in auth_cases:
                    with self.subTest(auth_case=label):
                        pb_file = root / f"pb_{label}.json"
                        fake_page = SimpleNamespace(
                            url=url,
                            title=lambda t=title: t,
                            evaluate=lambda _js: {
                                "has_password": False,
                                "controls": [{"tag": "input", "type": "email", "label": "Email", "required": True}],
                            },
                        )
                        fake_browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[fake_page])])

                        class _PWCMAuth:
                            def __enter__(self):
                                return SimpleNamespace(
                                    chromium=SimpleNamespace(connect_over_cdp=lambda _u: fake_browser)
                                )

                            def __exit__(self, *_a):
                                return False

                        res = learn_from_open_tab(
                            cdp_url="http://127.0.0.1:9222",
                            domain="example.com",
                            playbook_path=pb_file,
                            sync_playwright_fn=lambda: _PWCMAuth(),
                        )
                        self.assertEqual(res["requires_login"], expected_login, label)

            with self.subTest(case="runs_in_worker_thread_when_asyncio_loop_active"):
                import asyncio
                import threading

                caller_thread = threading.get_ident()
                pw_thread = {"id": None}

                class _PWCMThread:
                    def __enter__(self):
                        pw_thread["id"] = threading.get_ident()
                        fake_page = SimpleNamespace(
                            url="https://example.com/jobs/1",
                            title=lambda: "Job",
                            evaluate=lambda _js: {"has_password": False, "controls": []},
                        )
                        return SimpleNamespace(
                            chromium=SimpleNamespace(
                                connect_over_cdp=lambda _u: SimpleNamespace(
                                    contexts=[SimpleNamespace(pages=[fake_page])]
                                )
                            )
                        )

                    def __exit__(self, *_a):
                        return False

                async def _invoke_in_loop():
                    return learn_from_open_tab(
                        cdp_url="http://127.0.0.1:9222",
                        domain="example.com",
                        playbook_path=root / "pb_thread.json",
                        sync_playwright_fn=lambda: _PWCMThread(),
                    )

                thread_res = asyncio.run(_invoke_in_loop())
                self.assertEqual(thread_res["domain"], "example.com")
                self.assertIsNotNone(pw_thread["id"])
                self.assertNotEqual(pw_thread["id"], caller_thread)


if __name__ == "__main__":
    unittest.main()
