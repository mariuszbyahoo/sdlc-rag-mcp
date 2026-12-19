"""Shared offline test doubles and SQLite fixtures for sdlc-rag-mcp tests."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import patch

from sdlc_rag_mcp.log_parser import ParsedErrorGroup
from sdlc_rag_mcp.runbook import RunbookEntry


class CleanServerEnvMixin:
    """Hide the developer's plugin settings from a test and undo any ``.env`` loading it triggers."""

    def setUp(self) -> None:
        super().setUp()  # type: ignore[misc]
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)  # type: ignore[attr-defined]
        for name in ("SDLC_RAG_PLUGINS", "SDLC_RAG_PROFILE"):
            os.environ.pop(name, None)


class FakeFastMCP:
    """Minimal FastMCP double capturing server name, registered tools, and run transports."""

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


class FakeGeminiClient:
    """Deterministic offline double for GeminiTriageClient."""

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


class InMemoryChromaCollection:
    """Minimal in-memory Chroma collection double for fast deterministic offline tests."""

    def __init__(self) -> None:
        self._records: dict[str, dict[str, Any]] = {}
        self.upsert_calls: list[list[str]] = []
        self.delete_calls: list[dict[str, Any]] = []

    def upsert(
        self,
        *,
        ids: list[str],
        documents: list[str],
        metadatas: list[dict[str, Any]],
    ) -> None:
        self.upsert_calls.append(list(ids))
        for cid, doc, meta in zip(ids, documents, metadatas):
            self._records[cid] = {"document": doc, "metadata": dict(meta)}

    def delete(
        self,
        *,
        ids: list[str] | None = None,
        where: dict[str, Any] | None = None,
    ) -> None:
        self.delete_calls.append({"ids": ids, "where": where})
        if ids is not None:
            for cid in ids:
                self._records.pop(cid, None)
        elif where is not None:
            to_remove = [
                cid
                for cid, rec in self._records.items()
                if self._matches_where(rec["metadata"], where)
            ]
            for cid in to_remove:
                self._records.pop(cid, None)

    def get(
        self,
        *,
        include: list[str] | None = None,
        where: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del include
        ids: list[str] = []
        metadatas: list[dict[str, Any]] = []
        documents: list[str] = []
        for cid, rec in self._records.items():
            if where is not None and not self._matches_where(rec["metadata"], where):
                continue
            ids.append(cid)
            metadatas.append(dict(rec["metadata"]))
            documents.append(rec["document"])
        return {"ids": ids, "metadatas": metadatas, "documents": documents}

    def query(
        self,
        *,
        query_texts: list[str],
        n_results: int = 6,
        where: dict[str, Any] | None = None,
        include: list[str] | None = None,
    ) -> dict[str, Any]:
        del include
        q_tokens = set(query_texts[0].lower().split())
        scored: list[tuple[float, str, dict[str, Any]]] = []
        for cid, rec in self._records.items():
            if where is not None and not self._matches_where(rec["metadata"], where):
                continue
            blob = f"{rec['metadata'].get('symbol', '')} {rec['document']}".lower()
            hits = sum(1 for tok in q_tokens if tok in blob)
            distance = 1.0 / (1.0 + hits)
            scored.append((distance, cid, rec))
        scored.sort(key=lambda item: (item[0], item[1]))
        top = scored[:n_results]
        return {
            "ids": [[item[1] for item in top]],
            "documents": [[item[2]["document"] for item in top]],
            "metadatas": [[dict(item[2]["metadata"]) for item in top]],
            "distances": [[item[0] for item in top]],
        }

    def count(self) -> int:
        return len(self._records)

    @staticmethod
    def _matches_where(meta: dict[str, Any], where: dict[str, Any]) -> bool:
        for key, cond in where.items():
            val = meta.get(key)
            if isinstance(cond, dict) and "$in" in cond:
                if val not in cond["$in"]:
                    return False
            elif val != cond:
                return False
        return True


def seed_seen_opportunities_db(db_path: Path) -> None:
    """Create and seed a temporary ``seen_opportunities`` SQLite database."""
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
