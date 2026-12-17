"""Strictly read-only SQLite state auditor for project diagnostics."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import quote

_FORBIDDEN_SQL_KEYWORDS: frozenset[str] = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "CREATE",
        "REPLACE",
        "TRUNCATE",
        "ATTACH",
        "DETACH",
        "PRAGMA",
        "VACUUM",
        "REINDEX",
        "BEGIN",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT",
        "RELEASE",
        "GRANT",
        "REVOKE",
    }
)

_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"--[^\r\n]*")
_SINGLE_STR_RE = re.compile(r"'(?:''|[^'])*'")
_DOUBLE_STR_RE = re.compile(r'"(?:""|[^"])*"')
_WORD_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")


class ReadOnlyViolationError(ValueError):
    """Raised when a SQL statement attempts mutation, DDL, or multi-statement execution."""


def validate_readonly_sql(sql: str) -> str:
    """Validate that ``sql`` is a single read-only ``SELECT`` or ``WITH`` query."""
    if not isinstance(sql, str) or not sql.strip():
        raise ReadOnlyViolationError("SQL query must be a non-empty string.")

    stripped_comments = _BLOCK_COMMENT_RE.sub(" ", sql)
    stripped_comments = _LINE_COMMENT_RE.sub(" ", stripped_comments)
    stripped_literals = _SINGLE_STR_RE.sub(" '' ", stripped_comments)
    stripped_literals = _DOUBLE_STR_RE.sub(' "" ', stripped_literals)

    normalized = stripped_literals.strip()
    if normalized.endswith(";"):
        normalized = normalized[:-1].strip()

    if ";" in normalized:
        raise ReadOnlyViolationError("Multiple SQL statements are not allowed in read-only audit.")

    words = [w.upper() for w in _WORD_RE.findall(normalized)]
    if not words or words[0] not in {"SELECT", "WITH"}:
        raise ReadOnlyViolationError(
            "Read-only SQL audit requires a query starting with SELECT or WITH."
        )

    forbidden_found = [w for w in words if w in _FORBIDDEN_SQL_KEYWORDS]
    if forbidden_found:
        raise ReadOnlyViolationError(
            f"Mutating or disallowed SQL keyword(s) rejected: {', '.join(sorted(set(forbidden_found)))}"
        )

    return sql.strip()


def run_readonly_audit(
    db_path: Path,
    sql: str,
    *,
    max_rows: int = 50,
) -> list[dict[str, Any]]:
    """Execute a read-only SQL query against ``db_path`` in URI ``mode=ro`` and cap rows."""
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 1:
        raise ValueError(f"max_rows must be an integer >= 1, got {max_rows!r}.")

    validated_sql = validate_readonly_sql(sql)
    resolved_path = Path(db_path).resolve()
    if not resolved_path.is_file():
        raise FileNotFoundError(f"SQLite state database not found: {resolved_path}")

    uri = f"file:{quote(str(resolved_path))}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        cursor = conn.execute(validated_sql)
        rows = cursor.fetchmany(max_rows)
        return [dict(row) for row in rows]
