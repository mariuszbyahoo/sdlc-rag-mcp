# sdlc-rag-mcp

An [MCP](https://modelcontextprotocol.io) server that gives coding agents searchable project memory and log triage. It indexes a project's docs, runtime logs, Python code and tests into a local vector store, and keeps a runbook of past root causes and fixes. An agent can then fetch the few chunks it needs instead of re-reading whole files and raw logs. The goal is to spend fewer tokens on rediscovery and to reduce context drift between sessions.

Python 3.12 · FastMCP over stdio · ChromaDB with local embeddings · SQLite · Gemini for triage and fix suggestions

## Architecture

```mermaid
flowchart LR
    Agent["Coding agent<br/>(Claude Code or any MCP client)"] <-->|stdio| Server["MCP server<br/>server.py"]
    Server --> Retriever["Retriever<br/>vector search + symbol boost"]
    Retriever --> Store[("ChromaDB<br/>one collection per project")]
    Indexer["Incremental indexer<br/>SHA-256 per chunk"] --> Store
    Server --> Indexer
    Sources["Docs, logs,<br/>Python code and tests"] --> Indexer
    Server --> Runbook[("Runbook<br/>SQLite")]
    Server --> Audit["Read-only SQL audit"] --> State[("Project state DB<br/>SQLite")]
    Server --> Redactor["Secret redactor"] --> Gemini["Gemini API"]
```

Each project is described by a YAML file in `profiles/`, which sets its root, log folder, docs, optional state database and named SQL presets.

## Tools

| Tool | What it does | Gemini |
|---|---|:---:|
| `reindex_project` | Incrementally indexes code, tests, docs and logs | |
| `search_project` | Searches the index, optionally by source type (`code`, `test`, `doc`, `log`) | |
| `summarize_log_issues` | Summarizes log errors with fixed rules, no LLM | |
| `triage_logs` | Groups log errors, matches runbook entries and prioritizes them | yes |
| `query_project_state` | Runs a named preset or a read-only `SELECT` on the project's SQLite DB | |
| `suggest_fix_with_context` | Proposes a minimal fix for an error excerpt | yes |
| `generate_regression_test` | Drafts an offline `unittest` for an error | yes |
| `record_resolution` | Saves a root cause and fix to the runbook | |
| `run_autofix_cycle` | Dry run: gathers triage and context. Live: patches, tests and commits on an `autofix/*` branch | yes |
| `get_run_report` | Turns a run log into a compact JSON report | |
| `record_domain_hint` | Saves a note about a website to the project's playbook | |

`get_run_report` and `record_domain_hint` use the bundled `example` profile unless you pass `project` or [change the default](#extending-with-plugins). The other project tools always need it.

`get_run_report` reads a `Run summary:` line with counts such as `evaluated=3 failed=1`, and counts known messages such as HTTP 429 and 503 errors. Logs in another format give mostly zeros.

### Autofix

`run_autofix_cycle` is a dry run by default: it returns log triage, runbook matches and related code, and changes nothing. With `dry_run=False` it works on the target project's git repository:

1. If there are uncommitted changes, it runs `git stash push --include-untracked` with the label `sdlc-rag-mcp autofix backup <timestamp>`. If the stash fails, the run stops before touching anything.
2. It creates an `autofix/*` branch, applies exact-match patches proposed by Gemini and runs the project's `unittest` suite, for up to `max_attempts` rounds.
3. If the tests pass, it commits the fix on that branch. If not, it rolls back and deletes the branch.
4. If it made a stash, it returns to your original branch and restores your changes with `git stash pop`, whether the run passed or failed. If the restore fails, the stash is kept and the report gives the command to recover it.

## Quick start

Requires Python 3.12 and, for the last step, Claude Code. Run from the repository root:

```sh
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
.venv/bin/python -m unittest discover -s tests
claude mcp add sdlc-rag-mcp -- "$PWD/.venv/bin/python" "$PWD/server.py"
```

Put your `GEMINI_API_KEY` in `.env` to enable the tools marked "yes". The others work without it.

Claude Code starts the server itself. To run it by hand, use `.venv/bin/python server.py`; it waits for MCP messages on stdin.

The repository includes two profiles, so you can try it straight away: `example`, a toy project in `examples/toy-app`, and `sdlc-rag-mcp`, this repository itself. Ask your agent:

> Reindex the project sdlc-rag-mcp, then search it for how read-only SQL is enforced.

The first index downloads ChromaDB's embedding model (about 80 MB). After that, indexing and search run locally.

### Add your own project

Create `profiles/my-app.yaml`. `project_root` is relative to this repository; the other paths are relative to `project_root`.

```yaml
name: my-app
project_root: ../my-app
logs_dir: logs
rag_include_dirs: [src, tests]
rag_include_files: [README.md, docs/adr/0001-use-postgres.md]
```

### Extending with plugins

A plugin is an importable Python module with a `register(mcp)` function, installed in the server's virtual environment:

```python
# my_plugin.py
from sdlc_rag_mcp.config import resolve_project_profile


def register(mcp):
    @mcp.tool()
    def count_logs(project: str = "") -> str:
        """Count a project's log files."""
        logs_dir = resolve_project_profile(project).logs_dir
        return str(len(list(logs_dir.glob("*.log"))))
```

Both settings go in `.env`:

- `SDLC_RAG_PLUGINS=my_plugin` loads plugins at startup; separate several modules with commas. A plugin that fails is logged and skipped.
- `SDLC_RAG_PROFILE=/path/to/my-app/profiles/my-app.yaml` replaces `example` as the default project. The profile can live outside this repository, and tools also accept its file name (`my-app`) as `project`.

Plugins run with the server's full permissions, so load only code you trust.

## Design decisions

- **Local retrieval.** Embeddings and the vector store run on the machine, so indexing and search send no code to a cloud API.
- **Hybrid ranking.** Vector results are re-ranked with a boost for matching symbols, paths and keywords, because agents often search for exact identifiers.
- **Redaction before Gemini.** API keys, tokens, cookies, auth headers and emails are masked by pattern in every Gemini prompt and before anything is written to the runbook.
- **Read-only SQL in layers.** A statement check, SQLite `mode=ro`, `PRAGMA query_only` and a 50-row cap.
- **Guarded autofix.** It is a dry run by default. Live mode accepts only exact, single-match replacements, blocks protected files, stashes uncommitted changes first and commits only if the tests pass.

## Limitations

- **No ticket integration.** There is no Jira, GitHub Issues or Confluence connector. ADRs and other docs must be Markdown or text files listed one by one in the profile.
- **Python only for code.** Other languages are not indexed.
- **Redaction does not cover tool output.** Search results and SQL rows go to the agent as they are, so do not index logs that contain secrets.
- **Live autofix works from the last commit.** Uncommitted changes are stashed during the run, so the fix is tested without them. Files ignored by git are not backed up.
- **Gemini is the only LLM provider**, and its calls have no timeout or retry yet.
- **Semantic Kernel is barely used.** It only supplies the decorators on the autofix plugins; the loop calls Gemini directly.
- **Token savings have not been benchmarked.**

## Roadmap

- Add a timeout and bounded retry to Gemini calls.
- Redact search results and indexed logs, not only Gemini prompts.
- Accept folders and glob patterns for docs, so a whole ADR directory can be indexed.

## License

[MIT](LICENSE)
