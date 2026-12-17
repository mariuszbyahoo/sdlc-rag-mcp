"""SQLite-backed SRE runbook store for persisting and matching past error resolutions."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

_TOKEN_RE = re.compile(r"[a-z0-9_.-]+")


@dataclass(frozen=True)
class RunbookEntry:
    """Recorded resolution for a normalized error signature."""

    signature: str
    root_cause: str
    fix_summary: str
    tags: tuple[str, ...]
    recorded_at: str


def _normalize_tags(tags: Sequence[str] | None) -> tuple[str, ...]:
    if not tags:
        return ()
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in tags:
        cleaned = str(raw).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    return tuple(normalized)


def _row_to_entry(row: sqlite3.Row) -> RunbookEntry:
    try:
        parsed_tags = json.loads(row["tags_json"])
        tags = tuple(str(t) for t in parsed_tags) if isinstance(parsed_tags, list) else ()
    except (ValueError, TypeError):
        tags = ()
    return RunbookEntry(
        signature=row["signature"],
        root_cause=row["root_cause"],
        fix_summary=row["fix_summary"],
        tags=tags,
        recorded_at=row["recorded_at"],
    )


class RunbookStore:
    """Persistent SQLite store mapping error signatures to root causes and fixes."""

    def __init__(self, db_path: Path = Path(".cache/runbook.db")) -> None:
        self._db_path = Path(db_path)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path))
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS runbook_entries (
                signature TEXT PRIMARY KEY,
                root_cause TEXT NOT NULL,
                fix_summary TEXT NOT NULL,
                tags_json TEXT NOT NULL DEFAULT '[]',
                recorded_at TEXT NOT NULL
            )
            """
        )
        return conn

    def record_resolution(
        self,
        signature: str,
        root_cause: str,
        fix_summary: str,
        tags: Sequence[str] | None = None,
        *,
        recorded_at: str | None = None,
    ) -> RunbookEntry:
        """Insert or update a resolution entry keyed by ``signature``."""
        clean_sig = signature.strip()
        clean_cause = root_cause.strip()
        clean_fix = fix_summary.strip()
        if not clean_sig:
            raise ValueError("signature must be a non-empty string.")
        if not clean_cause:
            raise ValueError("root_cause must be a non-empty string.")
        if not clean_fix:
            raise ValueError("fix_summary must be a non-empty string.")

        norm_tags = _normalize_tags(tags)
        timestamp = recorded_at or datetime.now(timezone.utc).isoformat()
        tags_json = json.dumps(list(norm_tags))

        with closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO runbook_entries (
                        signature, root_cause, fix_summary, tags_json, recorded_at
                    )
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(signature) DO UPDATE SET
                        root_cause = excluded.root_cause,
                        fix_summary = excluded.fix_summary,
                        tags_json = excluded.tags_json,
                        recorded_at = excluded.recorded_at
                    """,
                    (clean_sig, clean_cause, clean_fix, tags_json, timestamp),
                )

        return RunbookEntry(
            signature=clean_sig,
            root_cause=clean_cause,
            fix_summary=clean_fix,
            tags=norm_tags,
            recorded_at=timestamp,
        )

    def find_matching(self, query_or_signature: str, limit: int = 5) -> list[RunbookEntry]:
        """Find runbook entries matching an exact signature or query keywords."""
        query = query_or_signature.strip()
        if limit <= 0 or not query:
            return []

        if not self._db_path.is_file():
            return []

        query_lower = query.lower()
        tokens = [tok for tok in _TOKEN_RE.findall(query_lower) if len(tok) >= 2]

        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT signature, root_cause, fix_summary, tags_json, recorded_at
                FROM runbook_entries
                """
            ).fetchall()

        scored: list[tuple[int, str, RunbookEntry]] = []
        for row in rows:
            entry = _row_to_entry(row)
            sig_lower = entry.signature.lower()
            haystack = " ".join(
                [
                    sig_lower,
                    entry.root_cause.lower(),
                    entry.fix_summary.lower(),
                    " ".join(t.lower() for t in entry.tags),
                ]
            )

            score = 0
            if sig_lower == query_lower:
                score += 1000
            elif query_lower in sig_lower or sig_lower in query_lower:
                score += 200
            elif query_lower in haystack:
                score += 100

            if tokens:
                token_hits = sum(1 for tok in tokens if tok in haystack)
                if token_hits > 0:
                    score += token_hits * 10

            if score > 0:
                scored.append((score, entry.recorded_at, entry))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored[:limit]]

    def find_for_signatures(
        self,
        signatures: Sequence[str],
        *,
        limit: int = 10,
    ) -> list[RunbookEntry]:
        """Collect unique matching runbook entries across multiple error signatures."""
        if limit <= 0 or not signatures:
            return []

        seen: set[str] = set()
        results: list[RunbookEntry] = []
        for sig in signatures:
            for entry in self.find_matching(sig, limit=limit):
                if entry.signature not in seen:
                    seen.add(entry.signature)
                    results.append(entry)
                    if len(results) >= limit:
                        return results
        return results
