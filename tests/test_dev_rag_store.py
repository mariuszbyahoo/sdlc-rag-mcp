"""Offline unit tests for ChromaDevStore and incremental ProjectIndexer."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _REPO_ROOT / "src"
for _p in (str(_REPO_ROOT), str(_SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from sdlc_rag_mcp.rag.config import DevRagConfig
from sdlc_rag_mcp.rag.indexer import IndexStats, ProjectIndexer
from sdlc_rag_mcp.rag.store import ChromaDevStore, SearchResult
from tests.fakes import InMemoryChromaCollection


class TestChromaDevStoreAndIndexer(unittest.TestCase):
    def test_incremental_index_upsert_skip_update_and_orphan_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "docs").mkdir()
            (root / "logs").mkdir()

            runner_py = root / "src" / "runner.py"
            runner_py.write_text(
                "def alpha() -> int:\n    return 1\n\ndef beta() -> int:\n    return 2\n",
                encoding="utf-8",
            )
            test_py = root / "tests" / "test_runner.py"
            test_py.write_text(
                "def test_alpha() -> None:\n    assert True\n",
                encoding="utf-8",
            )
            (root / "docs" / "SYSTEM_REFERENCE.md").write_text(
                "# Ref\n\n## Runner\nHandles sessions.\n",
                encoding="utf-8",
            )
            (root / "AGENTS.md").write_text(
                "# Prefs\n\n## TDD\nWrite tests first.\n",
                encoding="utf-8",
            )
            (root / "logs" / "job-hunter-20261217.log").write_text(
                "2026-12-17 04:30:27 | INFO | root | Discovery summary: 5 selected\n",
                encoding="utf-8",
            )

            collection = InMemoryChromaCollection()
            config = DevRagConfig(project_root=root)
            store = ChromaDevStore(collection=collection)
            indexer = ProjectIndexer(config=config, store=store)

            stats1 = indexer.index()
            self.assertIsInstance(stats1, IndexStats)
            self.assertEqual(stats1.files_scanned, 5)
            self.assertGreaterEqual(stats1.chunks_added, 6)
            self.assertEqual(stats1.chunks_updated, 0)
            self.assertEqual(stats1.chunks_deleted, 0)
            self.assertEqual(stats1.chunks_unchanged, 0)
            initial_count = store.count()
            self.assertEqual(initial_count, stats1.chunks_added)

            collection.upsert_calls.clear()
            collection.delete_calls.clear()
            stats2 = indexer.index()
            self.assertEqual(stats2.chunks_added, 0)
            self.assertEqual(stats2.chunks_updated, 0)
            self.assertEqual(stats2.chunks_deleted, 0)
            self.assertEqual(stats2.chunks_unchanged, initial_count)
            self.assertEqual(collection.upsert_calls, [])
            self.assertEqual(collection.delete_calls, [])

            runner_py.write_text(
                "def alpha() -> int:\n    return 999\n\ndef gamma() -> int:\n    return 3\n",
                encoding="utf-8",
            )
            stats3 = indexer.index()
            self.assertEqual(stats3.chunks_added, 1)
            self.assertEqual(stats3.chunks_updated, 1)
            self.assertEqual(stats3.chunks_deleted, 1)
            self.assertEqual(stats3.chunks_unchanged, initial_count - 2)

            test_py.unlink()
            stats4 = indexer.index()
            self.assertEqual(stats4.chunks_deleted, 1)

    def test_indexer_strictly_ignores_secrets_profiles_pdfs_candidate_json_and_dbs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "src").mkdir()
            (root / "src" / "__pycache__").mkdir()
            (root / "pw_chrome_profile").mkdir()
            (root / ".cache").mkdir()

            (root / "src" / "clean.py").write_text("def ok() -> bool:\n    return True\n", encoding="utf-8")
            (root / "src" / "__pycache__" / "clean.cpython-312.pyc").write_bytes(b"\x00\x01")
            (root / "src" / "secret.pdf").write_bytes(b"%PDF-1.4")
            (root / "src" / "local.db").write_bytes(b"sqlite")
            (root / ".env").write_text("GEMINI_API_KEY=supersecret\n", encoding="utf-8")
            (root / "candidate.json").write_text('{"email":"private@example.com"}', encoding="utf-8")
            (root / "pw_chrome_profile" / "Cookies").write_text("cookie-secret", encoding="utf-8")
            (root / ".cache" / "seen_opportunities.db").write_bytes(b"sqlite")

            collection = InMemoryChromaCollection()
            store = ChromaDevStore(collection=collection)
            config = DevRagConfig(
                project_root=root,
                include_dirs=("src", "pw_chrome_profile", ".cache"),
                include_files=(".env", "candidate.json"),
            )
            stats = ProjectIndexer(config=config, store=store).index()

            self.assertEqual(stats.files_scanned, 1)
            stored_hashes = store.get_existing_hashes()
            self.assertEqual(len(stored_hashes), 1)
            only_id = next(iter(stored_hashes.keys()))
            self.assertIn("src/clean.py", only_id)

    def test_store_query_filters_by_source_type_and_supports_delete_by_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "docs").mkdir()
            (root / "src" / "guard.py").write_text(
                "def check_guardrail() -> bool:\n    return True\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_guard.py").write_text(
                "def test_guardrail() -> None:\n    assert True\n",
                encoding="utf-8",
            )
            (root / "docs" / "SYSTEM_REFERENCE.md").write_text(
                "# Ref\n\n## Guardrail\nBlocks submit clicks.\n",
                encoding="utf-8",
            )

            collection = InMemoryChromaCollection()
            store = ChromaDevStore(collection=collection)
            ProjectIndexer(config=DevRagConfig(project_root=root), store=store).index()

            code_only = store.query("guardrail", source_types=["code"], top_k=5)
            self.assertTrue(len(code_only) >= 1)
            self.assertIsInstance(code_only[0], SearchResult)
            self.assertTrue(all(r.source_type == "code" for r in code_only))

            multi_types = store.query("guardrail", source_types=["code", "doc"], top_k=5)
            self.assertTrue(all(r.source_type in {"code", "doc"} for r in multi_types))

            deleted = store.delete_by_paths(["src/guard.py"])
            self.assertEqual(deleted, 1)
            self.assertEqual(store.query("guardrail", source_types=["code"], top_k=5), [])


if __name__ == "__main__":
    unittest.main()
