# Project Agent Preferences (`sdlc-rag-mcp`)

## Terminal Command Output Format
- Always provide all required `zsh` / PowerShell commands together in **one single copy-pasteable batch** (one fenced code block), rather than splitting commands across multiple sections or snippets.
- **macOS `zsh` safety:** Do **not** put `#` comment lines inside copy-pasteable `zsh` batches (interactive macOS `zsh` disables `INTERACTIVE_COMMENTS` by default and fails with `zsh: parse error` on parentheses or special characters in comments). Keep command batches pure, directly executable commands (or omit comments completely).

## Engineering Workflow: Test-Driven Development (TDD)
- Work like a disciplined **Test-Driven Development (TDD)** software engineer on every new feature, refactor, or bug fix.
- **Tests first (test sketches before implementation):** Before implementing any new functionality, first write focused tests (test sketches specifying the expected contracts, edge cases, and failure modes) that fail initially and serve as the specification the production code will fulfill.
- Follow the **Red -> Green -> Refactor** cycle:
  1. **Red:** Add or update unit tests defining the intended behavior and verify they fail for the expected reason.
  2. **Green:** Write the minimal, clean production code required to make the tests pass.
  3. **Refactor:** Clean up structure, typing, and readability while keeping the full test suite green.
- Keep unit tests fast, deterministic, and offline (mock `google.genai.Client`, `chromadb`, `MCPServer`/`FastMCP`, and use temporary directories/SQLite databases) and maintain high code coverage (~90%+ across `src/sdlc_rag_mcp/` and `server.py`).

## System Reference Maintenance Policy
- `docs/SYSTEM_REFERENCE.md` (gitignored, local-only) is the single source of truth documenting 100% of modules, classes, methods, functions, MCP tools, SQLite schemas, project profile schemas, and configuration in `sdlc-rag-mcp`.
- **Mandatory sync rule:** Whenever ANY code, function signature, behavior, MCP tool, SQLite schema, project profile YAML schema, or configuration/environment variable in `server.py`, `src/sdlc_rag_mcp/`, or `profiles/` is added, modified, or removed, update `docs/SYSTEM_REFERENCE.md` in the same change so coverage and accuracy remain at 100%.
- **Shared Docs Export Rule (Mandatory):** After completing any task and updating `AGENTS.md` or `docs/SYSTEM_REFERENCE.md` (or `SYSTEM_REFERENCE.md` at repo root if located there), automatically copy the updated file(s) into `~/dev/AI-dev/RootFolderDocs/` using the exact naming convention `"<project_name>|<FILENAME>.md"` (for example: `"job-hunter|AGENTS.md"`, `"job-hunter|SYSTEM_REFERENCE.md"`). Always create `~/dev/AI-dev/RootFolderDocs/` if it does not exist and always double-quote destination paths containing `|` in shell commands.
- **Safe Markdown Edit Guardrail:** Never run global find-and-replace on generic Markdown separators like `---` or `|`. Always anchor edits with unique surrounding context (heading or exact table row), verify that Markdown table separators (`|---|---|`) and horizontal rules (`---`) remain intact after editing, and double-check that updated tool/test counts and symbols stay consistent across sections.

## Unified SDLC RAG & Triage MCP Workflow (`sdlc-rag-mcp`)
- **Non-negotiable safety invariants:**
  - Every text payload sent to Gemini (`GeminiTriageClient`) or persisted to `.cache/runbook.db` (`record_resolution`) MUST pass through `redact_sensitive_text()` first so API keys, auth headers, cookies, tokens, and emails never leave the local machine.
  - Every target state database inspection MUST pass through `run_readonly_audit()` (`validate_readonly_sql` + SQLite URI `mode=ro` + `PRAGMA query_only = ON` + `max_rows` cap) and NEVER mutate target project state.
  - `DevRagConfig.is_ignored_path()` strictly excludes `.env`, `.env.*` (except `.env.example`), `.venv/`, `.cache/`, `__pycache__/`, `pw_chrome_profile/`, `candidate.json`, `cv.txt`, `*.pdf`, and `*.db` from ChromaDB indexing.
- **Using `sdlc-rag-mcp` across configured profiles (`project="<name>"`):**
  - Call `search_project(project, query)` before broad repository edits to locate relevant symbols, tests, and docs instead of scanning all files from scratch.
  - Call `summarize_log_issues(project)` or `triage_logs(project)` when diagnosing recent runtime logs.
  - Call `query_project_state(project, preset_or_sql)` with named presets or read-only `SELECT`/`WITH` queries to inspect target SQLite state.
  - Pair `search_project` with `suggest_fix_with_context` and `generate_regression_test` for grounded fixes and offline `unittest` drafts.
  - After fixing a root cause and verifying tests pass, call `record_resolution` to persist the resolution in `.cache/runbook.db` and `reindex_project(project)` to keep the project's ChromaDB collection current.

## Closed-Loop SDLC Workflow (`sdlc-rag-mcp`)
- **Closed-Loop SDLC Protocol (Mandatory for bugs, runtime issues, and features):**
  1. **Diagnose:** On runtime failures, run `summarize_log_issues(project)` / `triage_logs(project)` (and `query_project_state` when inspecting SQLite state).
  2. **Locate:** Always call `search_project(project, query, top_k=3..6)` before editing instead of scanning whole directories.
  3. **Preview / AutoFix:** For log-driven bugs, run `run_autofix_cycle(project, dry_run=True)` first to propose a minimal exact-match diff and 4-case `subTest` contract test. Run `dry_run=False` on an isolated `autofix/*` branch only after user confirmation (or explicit instruction).
  4. **Verify:** Run the offline test suite (`python -m unittest discover -s tests -v` or PS tests).
  5. **Close the Loop:** After a green fix, call `record_resolution(...)` to store the root cause in `.cache/runbook.db`, sync `docs/SYSTEM_REFERENCE.md` + export to `~/dev/AI-dev/RootFolderDocs/`, and call `reindex_project(project)` so ChromaDB stays current.
