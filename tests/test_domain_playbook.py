"""Offline unit tests for vault/key RAG ignore rules and the domain playbook."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sdlc_rag_mcp.domain_playbook import record_domain_hint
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

    def test_domain_playbook_contract(self) -> None:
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


if __name__ == "__main__":
    unittest.main()
