# `sdlc-rag-mcp`

Modular **SDLC RAG & AI Engineering MCP server** powered by **FastMCP** (`stdio`), embedded **ChromaDB** (`.cache/dev_rag_chroma/`), and **Gemini** (`google-genai`), supporting multiple repositories via YAML profiles (`profiles/<project>.yaml`) with `job-hunter` (`../job-hunter`) preconfigured.

## Architecture

- `src/sdlc_rag_mcp/config.py` — `ProjectProfile` frozen dataclass and YAML profile loader (`profiles/<project>.yaml`).
- `src/sdlc_rag_mcp/redactor.py` — deterministic secret & PII masker (`AIza...`, `sk-...`, `Bearer ...`, `Authorization` headers, cookies/tokens, and emails) applied before any text is sent to Gemini or saved to the runbook.
- `src/sdlc_rag_mcp/log_parser.py` — multi-line log parser, category classifier (`http_4xx`, `http_5xx`, `rate_limit_429`, `timeout`, `cloudflare`, `guardrail`, `exception`, `warning`), and signature fingerprinter so duplicate failures do not flood LLM context.
- `src/sdlc_rag_mcp/runbook.py` — SQLite-backed runbook store (`.cache/runbook.db`) recording and matching root causes and fix summaries.
- `src/sdlc_rag_mcp/db_auditor.py` — strictly read-only SQLite auditor (`file:...?mode=ro` + `PRAGMA query_only = ON` + AST/keyword guard rejecting mutating SQL).
- `src/sdlc_rag_mcp/gemini_client.py` — `GeminiTriageClient` wrapping `google-genai` with mandatory pre-call redaction.
- `src/sdlc_rag_mcp/rag/` — profile-driven incremental AST/Markdown/log chunker, embedded ChromaDB persistent store (isolated collection per project under `.cache/dev_rag_chroma/`), symbol-aware hybrid retriever, and deterministic log issue analyzer.
- `src/sdlc_rag_mcp/autofix/` — Semantic Kernel autofix loop (`AutoFixConfig`, `DiagnosticsPlugin`, `CodeContextPlugin`, `CodePatchPlugin`, `VerificationPlugin`, `AutoFixRunner`) with protected-path guardrails, isolated `autofix/*` branches, and compressed test output.
- `server.py` — FastMCP stdio server (`MCPServer` / `FastMCP` fallback) exposing all 15 SDLC RAG & SRE tools.

## Exposed MCP Tools

1. `search_project(project: str, query: str, source_types: list[str] | None = None, top_k: int = 6) -> str`
2. `summarize_log_issues(project: str, limit_files: int = 5) -> str`
3. `reindex_project(project: str) -> str`
4. `triage_logs(project: str, limit_files: int = 3) -> str`
5. `query_project_state(project: str, preset_or_sql: str) -> str`
6. `suggest_fix_with_context(project: str, error_excerpt: str, code_context: str = "") -> str`
7. `generate_regression_test(project: str, error_excerpt: str, target_test_context: str = "") -> str`
8. `record_resolution(signature: str, root_cause: str, fix_summary: str, tags: list[str] | None = None) -> str`
9. `run_autofix_cycle(project: str, dry_run: bool = True, max_attempts: int = 2) -> str`

## Setup & Offline Tests

Requires **Python 3.11+**.

```zsh
cd sdlc-rag-mcp && python3.12 -m venv .venv && source .venv/bin/activate && pip install --upgrade pip && pip install -r requirements.txt && python -m unittest discover -s tests -v
```

## Antigravity MCP Configuration (`~/.gemini/config/mcp_config.json`)

```json
{
  "mcpServers": {
    "sdlc-rag-mcp": {
      "command": "/Users/mariuszbudzisz/dev/AI-dev/sdlc-rag-mcp/.venv/bin/python",
      "args": [
        "/Users/mariuszbudzisz/dev/AI-dev/sdlc-rag-mcp/server.py"
      ],
      "env": {
        "GEMINI_API_KEY": "YOUR_GEMINI_API_KEY",
        "GEMINI_MODEL": "gemini-2.5-flash"
      }
    }
  }
}
```

## Adding Another Project Profile

Create `profiles/<project-name>.yaml` with `project_root`, `logs_dir`, optional `state_db_path`, optional `docs_path`, `max_log_files`, optional `rag_collection_name` / `rag_include_dirs` / `rag_include_files`, and read-only `allowed_sql_presets`.
