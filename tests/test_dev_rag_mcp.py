"""Offline unit tests for profile-driven RAG tools exposed by server.py."""

from __future__ import annotations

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

from sdlc_rag_mcp.rag.config import DevRagConfig
from sdlc_rag_mcp.rag.indexer import IndexStats
from sdlc_rag_mcp.rag.store import SearchResult
from sdlc_rag_mcp.runbook import RunbookStore
from server import SdlcRagService, create_mcp_server


class _FakeFastMCP:
    """Minimal FastMCP double capturing server name and registered tool callables."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.tools: dict[str, Any] = {}

    def tool(self):
        def _decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return _decorator

    def run(self, *, transport: str = "stdio") -> None:
        del transport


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


class _FakeGeminiClient:
    def triage_error_groups(self, groups, runbook_hits=()):
        del groups, runbook_hits
        return "ok"

    def suggest_fix(self, error_excerpt: str, code_context: str = "", runbook_hits=()):
        del error_excerpt, code_context, runbook_hits
        return "ok"

    def draft_regression_test(self, error_excerpt: str, target_test_context: str = ""):
        del error_excerpt, target_test_context
        return "ok"


class TestDevRagMcpTools(unittest.TestCase):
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
                gemini_client=_FakeGeminiClient(),  # type: ignore[arg-type]
                chroma_dir=root / ".cache" / "dev_rag_chroma",
                rag_indexer_factory=_indexer_factory,
                rag_retriever_factory=_retriever_factory,
            )

            server = create_mcp_server(service=service, fastmcp_cls=_FakeFastMCP)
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

            reindex_alpha = server.tools["reindex_project"](project="alpha-app")
            reindex_beta = server.tools["reindex_project"](project="beta-app")
            self.assertIn("project=alpha-app", reindex_alpha)
            self.assertIn("collection=alpha_app_dev", reindex_alpha)
            self.assertIn("files_scanned=12", reindex_alpha)
            self.assertIn("added=5", reindex_alpha)
            self.assertIn("updated=2", reindex_alpha)
            self.assertIn("deleted=1", reindex_alpha)
            self.assertIn("unchanged=40", reindex_alpha)

            self.assertIn("collection=beta_app_dev", reindex_beta)
            self.assertEqual(fake_indexers["alpha_app_dev"].calls, 1)
            self.assertEqual(fake_indexers["beta_app_dev"].calls, 1)
            self.assertEqual(
                observed_configs["alpha_app_dev"].resolved_chroma_dir(),
                (root / ".cache" / "dev_rag_chroma").resolve(),
            )
            self.assertEqual(
                observed_configs["beta_app_dev"].resolved_chroma_dir(),
                (root / ".cache" / "dev_rag_chroma").resolve(),
            )


if __name__ == "__main__":
    unittest.main()
