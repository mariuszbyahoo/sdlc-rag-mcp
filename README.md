# `error-triage-mcp`

Generic, reusable **AI SRE / Log Triage MCP server** powered by **FastMCP** (`stdio`) and **Gemini** (`google-genai`), with `job-hunter` (`../job-hunter`) configured as the first project profile.

## Architecture

- `src/error_triage/config.py` — `ProjectProfile` frozen dataclass and YAML profile loader (`profiles/<project>.yaml`).
- `src/error_triage/redactor.py` — deterministic secret & PII masker (`AIza...`, `sk-...`, `Bearer ...`, `Authorization` headers, cookies/tokens, and emails) applied before any text is sent to Gemini or saved to the runbook.
- `src/error_triage/log_parser.py` — multi-line log parser, category classifier (`http_4xx`, `http_5xx`, `rate_limit_429`, `timeout`, `cloudflare`, `guardrail`, `exception`, `warning`), and signature fingerprinter so duplicate failures do not flood LLM context.
- `src/error_triage/runbook.py` — SQLite-backed runbook store (`.cache/runbook.db`) recording and matching root causes and fix summaries.
- `src/error_triage/db_auditor.py` — strictly read-only SQLite auditor (`file:...?mode=ro` + `PRAGMA query_only = ON` + AST/keyword guard rejecting mutating SQL).
- `src/error_triage/gemini_client.py` — `GeminiTriageClient` wrapping `google-genai` with mandatory pre-call redaction.
- `server.py` — FastMCP stdio server (`MCPServer` / `FastMCP` fallback) exposing 5 SRE tools.

## Exposed MCP Tools

1. `triage_logs(project: str, limit_files: int = 3) -> str`
2. `query_project_state(project: str, preset_or_sql: str) -> str`
3. `suggest_fix_with_context(project: str, error_excerpt: str, code_context: str = "") -> str`
4. `generate_regression_test(project: str, error_excerpt: str, target_test_context: str = "") -> str`
5. `record_resolution(signature: str, root_cause: str, fix_summary: str, tags: list[str] | None = None) -> str`

## Setup & Offline Tests

Requires **Python 3.11+**.

```zsh
cd error-triage-mcp
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

## Antigravity MCP Configuration (`~/.gemini/config/mcp_config.json`)

Register `error-triage-mcp` alongside `job-hunter-dev-rag`:

```json
{
  "mcpServers": {
    "job-hunter-dev-rag": {
      "command": "/Users/mariuszbudzisz/dev/job-hunter/.venv/bin/python",
      "args": [
        "/Users/mariuszbudzisz/dev/job-hunter/tools/dev_rag_mcp.py"
      ]
    },
    "error-triage-mcp": {
      "command": "/Users/mariuszbudzisz/dev/error-triage-mcp/.venv/bin/python",
      "args": [
        "/Users/mariuszbudzisz/dev/error-triage-mcp/server.py"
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

Create `profiles/<project-name>.yaml` with `project_root`, `logs_dir`, optional `state_db_path`, optional `docs_path`, `max_log_files`, and read-only `allowed_sql_presets`.
