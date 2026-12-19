"""Offline unit tests for profile-driven RAG tools exposed by server.py."""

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
from sdlc_rag_mcp.rag.indexer import IndexStats
from sdlc_rag_mcp.rag.store import SearchResult
from sdlc_rag_mcp.runbook import RunbookStore
from server import SdlcRagService, create_mcp_server
from tests.fakes import CleanServerEnvMixin, FakeFastMCP, FakeGeminiClient


class _FakeIndexer:
    def __init__(self, stats: IndexStats) -> None:
        self._stats = stats
        self.calls = 0

    def index(self) -> IndexStats:
        self.calls += 1
        return self._stats


class _FakeRetriever:
    def __init__(self, results: list[SearchResult]) -> None:
        self._results = results
        self.calls: list[tuple[str, list[str] | None, int]] = []

    def search(self, query: str, *, source_types=None, top_k: int = 6) -> list[SearchResult]:
        self.calls.append((query, list(source_types) if source_types else None, top_k))
        return list(self._results)


class TestDevRagMcpTools(CleanServerEnvMixin, unittest.TestCase):
    def test_registers_three_rag_tools_per_project_and_isolates_configs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            profiles_dir = root / "profiles"
            profiles_dir.mkdir()

            proj_alpha = root / "alpha-app"
            (proj_alpha / "logs").mkdir(parents=True)
            (proj_alpha / "logs" / "alpha-20261217-043018.log").write_text(
                "2026-12-17 04:30:33 | WARNING | src.runner | Needs verification (expired/missing listing) 'Role' (https://startup.jobs/1): HTTP 404\n",
                encoding="utf-8",
            )
            (profiles_dir / "alpha-app.yaml").write_text(
                f"name: alpha-app\nproject_root: {proj_alpha}\nlogs_dir: logs\n",
                encoding="utf-8",
            )

            proj_beta = root / "beta-app"
            (proj_beta / "logs").mkdir(parents=True)
            (profiles_dir / "beta-app.yaml").write_text(
                f"name: beta-app\nproject_root: {proj_beta}\nlogs_dir: logs\n",
                encoding="utf-8",
            )

            sample_result = SearchResult(
                chunk_id="code:src/runner.py:_safe_close_page",
                source_type="code",
                path="src/runner.py",
                symbol="_safe_close_page",
                line_start=640,
                line_end=648,
                content="def _safe_close_page(page): ...",
                distance=0.10,
            )
            fake_retrievers: dict[str, _FakeRetriever] = {}
            fake_indexers: dict[str, _FakeIndexer] = {}
            observed_configs: dict[str, DevRagConfig] = {}

            def _indexer_factory(cfg: DevRagConfig) -> _FakeIndexer:
                observed_configs[cfg.collection_name] = cfg
                idx = _FakeIndexer(
                    IndexStats(
                        files_scanned=12,
                        chunks_added=5,
                        chunks_updated=2,
                        chunks_deleted=1,
                        chunks_unchanged=40,
                    )
                )
                fake_indexers[cfg.collection_name] = idx
                return idx

            def _retriever_factory(cfg: DevRagConfig) -> _FakeRetriever:
                observed_configs[cfg.collection_name] = cfg
                ret = _FakeRetriever([sample_result])
                fake_retrievers[cfg.collection_name] = ret
                return ret

            service = SdlcRagService(
                profiles_dir=profiles_dir,
                runbook_store=RunbookStore(root / ".cache" / "runbook.db"),
                gemini_client=FakeGeminiClient(),  # type: ignore[arg-type]
                chroma_dir=root / ".cache" / "dev_rag_chroma",
                rag_indexer_factory=_indexer_factory,
                rag_retriever_factory=_retriever_factory,
            )

            server = create_mcp_server(service=service, fastmcp_cls=FakeFastMCP)
            self.assertEqual(server.name, "sdlc-rag-mcp")
            self.assertTrue(
                {"search_project", "summarize_log_issues", "reindex_project"}.issubset(
                    set(server.tools.keys())
                )
            )

            search_out = server.tools["search_project"](
                project="alpha-app",
                query="_safe_close_page",
                source_types=["code"],
                top_k=4,
            )
            self.assertIn("[code] src/runner.py:640-648 (_safe_close_page)", search_out)
            self.assertEqual(
                fake_retrievers["alpha_app_dev"].calls,
                [("_safe_close_page", ["code"], 4)],
            )

            log_out = server.tools["summarize_log_issues"](project="alpha-app", limit_files=3)
            self.assertIn("alpha-app", log_out)
            self.assertIn("startup.jobs", log_out)

            for proj, col in (("alpha-app", "alpha_app_dev"), ("beta-app", "beta_app_dev")):
                with self.subTest(project=proj):
                    out = server.tools["reindex_project"](project=proj)
                    self.assertIn(f"project={proj}", out)
                    self.assertIn(f"collection={col}", out)
                    self.assertEqual(fake_indexers[col].calls, 1)
                    self.assertEqual(
                        observed_configs[col].resolved_chroma_dir(),
                        (root / ".cache" / "dev_rag_chroma").resolve(),
                    )


if __name__ == "__main__":
    unittest.main()
