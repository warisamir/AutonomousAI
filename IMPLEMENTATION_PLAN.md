# Implementation Plan

Each milestone ends with: passing tests, a recorded checkpoint, and an updated status below. A phase is not "complete" until its tests pass.

## 1. Milestones

### Phase 1 — Foundation (current)

| ID | Milestone | Acceptance | Status |
|---|---|---|---|
| M1.1 | Project skeleton, pinned deps, `.env.example`, `.gitignore` | `pip install -e .` works; config loads from env | Done |
| M1.2 | Domain model: stages, statuses, checkpoint schema, transition rules | Unit tests for legal/illegal transitions | Done |
| M1.3 | Durable checkpoint store (SQLite adapter) | Save/load/latest per `thread_id`; survives process restart (tested by reopening the DB file) | Done |
| M1.4 | Resume service: pick last safe checkpoint, report pending work | Tests: resume after simulated crash mid-stage returns the last completed stage | Done |
| M1.5 | FastAPI app factory, `/health`, timeline endpoint over checkpoints | HTTP tests via `httpx` ASGI transport | Done |
| M1.6 | PostgreSQL adapter + Alembic migrations | Requires Docker Compose running | Done (pending review): 13 adapter tests pass against the real pgvector Postgres; migration `0001` applied |
| M1.7 | Docker Compose (api, postgres+pgvector, redis) | `docker compose up` healthy | Done (pending review): postgres, redis, migrate (exit 0) and api all healthy |

### Milestone M3.1 — Python repository indexer (done, pending review)
- `src/repo_agent/indexing/`: stdlib `ast` based indexer for `.py` files. Records functions, async functions, classes (with enclosing scope), imports, and syntax-error flags.
- Excluded directories are pruned; symlinks are never followed; oversized files are skipped with a reason; paths are repo-relative POSIX; only the root folder name is stored.
- Parallel parsing via `ProcessPoolExecutor` above 200 files.
- Tests: 43 passed, 1 skipped (symlink test; Windows needs developer mode for symlinks).
- Benchmark (3000 files, 120k symbols, this machine): sequential 4.13 s, parallel 2.28 s, identical output.
- Not yet: `.gitignore` honouring (planned with the Phase 2 clone step), tree-sitter for non-Python languages.
- Rust: explicitly deferred until profiling justifies it (see discussion; not built).

#### Milestone M3.2 — Dependency graph (done, pending review)
- `src/repo_agent/indexing/dependencies.py`: pure function `build_dependency_graph(RepoIndex) -> DependencyGraph`. Reads no files and runs no code.
- Resolves absolute and relative imports to repo-relative files, including package `__init__.py` and `from pkg import submodule`. Unresolved absolute imports are reported as external top-level names. Imports that climb above the root are dropped.
- Import root is the repository root, or `src/` when present. Assumptions are stated in the module docstring.
- `Import.names` added; `INDEX_SCHEMA_VERSION` bumped to 2. Nothing is persisted yet.
- Tests: `tests/test_dependencies.py`. Full suite 156 passed, 1 skipped (Windows symlink test). Ruff, format, and mypy clean.
- Not yet: `.gitignore` honouring, non-Python languages, and resolution for `src/`-less layouts with several roots.

#### Milestone M3.3 — File inventory and RepositoryContext (done, pending review)
- `src/repo_agent/indexing/walk.py`: one directory walk shared by the inventory and the indexer. Prunes excluded directories, never follows symlinks, reuses each file's size (no second `stat`).
- `src/repo_agent/indexing/inventory.py`: `FileInventory` lists every file with its size and a language tag inferred from the suffix (`None` if unknown). No file contents are read.
- `src/repo_agent/indexing/context.py`: `RepositoryContext(index, graph, inventory)` built by `build_repository_context(root)` in one walk. `find_symbol(name)` is exact, case-sensitive, and returns matches in path and line order (Phase 3 retrieval step 1).
- Refactor carried in: `indexer.py` now indexes from walk output (`index_python_files`), and `_record_definition` is typed (no `type: ignore`).
- Tests: `tests/test_repository_context.py` (11 tests; symlink test skipped on Windows without developer mode). Full run: 166 passed, 2 skipped. Ruff, format, mypy clean.
- Not yet: dependency-graph retrieval (step 2), `.gitignore` honouring, non-Python languages.

#### Milestone M3.4 — Ruff / Bandit / mypy runners with normalised findings (done, pending review)
- `src/repo_agent/analysis/findings.py`: frozen `Finding(tool, rule_id, severity, path, line, message)`. Paths are repo-relative POSIX; absolute paths and anything resolving outside the repo are refused. Messages are capped at 500 characters.
- `src/repo_agent/analysis/parsers.py`: pure parsers for ruff JSON, bandit JSON and mypy JSON-lines. Unexpected shapes raise `ParseError`, so a format change fails the run instead of producing zero findings. Out-of-tree paths are dropped and counted.
- `src/repo_agent/analysis/runner.py`: `run_analysis(tool, root)`. Each tool runs as `python -P -m <tool>` through the shared `repo_agent.process` boundary (argument list, allow-listed environment, closed stdin, 300 s timeout).
- Untrusted-repo rules: repository config is not read (ruff `--isolated`, mypy with a neutral config file, so repo plugins cannot load); caches go to a scratch directory; the repo is analysed, never executed. `-P` (not `-I`) keeps a planted `ruff.py` off `sys.path` while leaving user site-packages available.
- `src/repo_agent/process.py` (new): the generic process boundary and environment allow-list. `github/git_runner.py` now builds on it; its behaviour is unchanged.
- Dependency: `bandit==1.9.2` added to the `dev` extras (not used at runtime).
- Severity mapping: ruff → `medium` for all rules (its JSON has no severity); bandit HIGH/MEDIUM/LOW → high/medium/low; mypy error → medium, note → info.
- Tests: `tests/test_analysis_parsers.py` (parsers from canned tool output) and `tests/test_analysis_runner.py` (real ruff, bandit and mypy on temp repos; skipped if a tool is missing). Covers repo config ignored, planted module not imported, no cache written into the repo, and excluded directories.
- Full run: 193 passed, 2 skipped (Windows symlink tests). Ruff, format, and mypy clean.
- Not yet: stdout size cap, a timeout test, output from tools on non-Python repositories, and Semgrep or other tools.

#### Follow-up after M3.4 — Stage transitions enforced at write time
- `domain/stages.py`: `validate_append(previous, target)`. First checkpoint must be `START`; same-stage re-record allowed only to finish an `IN_PROGRESS` step; other stages must follow `ALLOWED_TRANSITIONS`.
- `persistence/sqlite_checkpoints.py`: `append` checks the latest checkpoint inside its `BEGIN IMMEDIATE` transaction. Violations raise `InvalidTransitionError` and write nothing.
- Fixtures updated to write a legal prefix (`START`, `REPOSITORY_CONNECT`, ...). Sequence numbers in tests shifted accordingly.
- New tests: wrong first stage, illegal jump, finished step re-recorded, IN_PROGRESS completed, nothing after a terminal stage.
- Full run: 198 passed, 2 skipped. Ruff, format, and mypy clean.

### Phase 2 — GitHub Integration

#### Milestone M2.1 — GitHub App authentication (done, reviewed and approved)
- `src/repo_agent/github/auth.py`: RS256 app JWT (9-min lifetime, 60 s back-dated), exchanged for an installation token at `POST /app/installations/{id}/access_tokens`. Token cached until 5 min before expiry; lock-protected.
- Least privilege: `metadata`, `contents`, `issues` read only. Write scopes are requested in Phase 6.
- Secrets: private key is read from a file path (not an env value); keys and tokens are `SecretStr`; errors carry HTTP status only, never response bodies.
- HTTPS enforced for the API base URL (config and client).
- Config: `REPO_AGENT_GITHUB_APP_ID`, `_PRIVATE_KEY_PATH`, `_INSTALLATION_ID`, `_API_BASE_URL`.
- Tests: `tests/test_github_auth.py` (16 tests, MockTransport, generated RSA key). Full run: 59 passed, 1 skipped.
- Gates: `ruff check` and `mypy src` clean. Run record: `docs/test-runs/2026-12-06-m2.1-github-auth.md`.
- Also fixed existing lint/type issues in Phase 1 code (`RepoIndex.schema_version`, `ResumePlan` kwargs typing, one `zip` → `pairwise`).

#### Milestone M2.2 — Shallow clone and checkpoint (done, pending review)
- `src/repo_agent/github/clone.py`: `git clone --depth 1 --single-branch --no-tags --no-recurse-submodules --template=` into `<workspace>/<thread_id>/repo`. Workspace is recreated on each run and checked to be inside the root.
- Token sent only as an HTTP header via environment config (never in `.git/config` or the URL). Git runs with a minimal environment, global/system config ignored, and HTTPS-only protocol policy.
- Checkpoints on `REPOSITORY_CLONE`: `IN_PROGRESS` before, then `COMPLETED` with the HEAD SHA, or `FAILED`. Inputs are validated before the first checkpoint, so a rejected request writes nothing. A crash mid-clone is recovered by the resume planner.
- Bug found by tests and fixed: a failed clone that never created its directory made cleanup raise and hide the real error.
- Tests: `tests/test_clone.py` (local bare repo over `file://`, opt-in only in tests). Full run: 87 passed, 1 skipped.
- Gates: `ruff check` and `mypy src` clean. Run record: `docs/test-runs/2026-12-06-m2.2-clone.md`.
- Requires git 2.32+.
- Not tested against real GitHub: needs a real App installation.

#### Milestone M2.3 — Branch listing, branch SHA, issue read (done, pending review)
- `src/repo_agent/github/client.py`: read-only REST client. `list_branches` (paginated), `get_branch_sha`, `get_issue` (rejects pull requests).
- Token sent only to the configured API host. Pagination links to any other host are refused, so the token never leaves it.
- Pagination is capped at 20 pages. Exceeding the cap is an error, never a silent truncation.
- Branch names are validated and URL-encoded. Issue bodies are stored verbatim as untrusted data.
- Errors carry HTTP status only.
- Tests: `tests/test_github_client.py` (17 tests, MockTransport). Full run: 104 passed, 1 skipped.
- Gates: `ruff check` and `mypy src` clean. Run record: `docs/test-runs/2026-12-06-m2.3-github-client.md`.
- Not tested against real GitHub.

#### Milestone M2.4 — Webhook receiver (done, pending review)
- `POST /api/v1/webhooks/github` in `src/repo_agent/api/app.py`. Verifies `X-Hub-Signature-256` (HMAC-SHA256, constant-time) before reading headers or recording anything.
- Fails closed: with no `REPO_AGENT_GITHUB_WEBHOOK_SECRET`, every delivery gets 503.
- Deduplication: `X-GitHub-Delivery` IDs are recorded in `webhook_deliveries` (same SQLite file, primary key with `INSERT OR IGNORE`). Redeliveries return 200 `duplicate`; the store holds one row per delivery, including under concurrent duplicates.
- Payload is size-capped at 1 MiB (checked on Content-Length and while streaming). The body is never stored or acted on yet; only delivery ID, event name, and time are persisted.
- Responses: 202 accepted, 200 duplicate, 400 malformed headers, 401 bad signature, 413 too large, 503 not configured. No response echoes the body, signature, or secret.
- Tests: `tests/test_webhook.py` (30 tests). Includes restart persistence, 32-thread race, and a check that payload text never reaches disk (scans all DB files, including WAL).
- Gates: `ruff check` and `mypy src` clean. Full run recorded in `docs/test-runs/2026-12-06-m2.4-webhook.md`.
- Not tested against a real GitHub webhook delivery.

#### Remaining Phase 2 work
- Event handlers that act on deliveries (later phases). Nothing is triggered by a webhook yet.

### Phase 3 — Repository Intelligence
- Tree-sitter indexing (Python first), file inventory, dependency edges, `RepositoryContext`.
- Ruff / Bandit / mypy runners with normalized findings.
- Hybrid retrieval: exact symbol → dependency graph → pgvector (later).

### Phase 4 — RCA Engine
- Finding validation with classification (confirmed / probable / potential / quality / human).
- RCA requires file:line evidence or is marked inconclusive.
- Impact, edge-case, and feasibility reports persisted.

### Phase 5 — Autonomous Fixing
- Isolated branch per investigation, sandboxed test execution, repair loop with a hard iteration cap.
- Independent review step that can reject the change.

### Phase 6 — PR Automation
- Push branch (never the default branch), open PR, store PR URL only after GitHub confirms.

### Phase 7 — Recovery and Hardening
- Worker supervision, heartbeat-based job recovery, fault-injection suite, security review.

## 2. Testing gates per milestone

1. Unit tests for new domain/adapter code.
2. Fault-injection test when the milestone touches durability (kill-and-resume).
3. `ruff` and `mypy` clean on `src/`.

## 3. Current test results

Recorded in `docs/test-runs/` as they are executed (command, working directory, exit code, counts). Summary is updated after each run.

## 4. Architectural decisions (ADR summary)

| # | Decision | Alternatives considered | Reason |
|---|---|---|---|
| ADR-1 | Own domain model for stages and checkpoints; LangGraph later as an adapter | Adopt LangGraph checkpointer as source of truth now | LangGraph is not installed/validated yet; our contract must not depend on its internals. |
| ADR-2 | SQLite adapter for Phase 1 behind a port | Require Postgres now | Docker engine not running; Phase 1 must be runnable and testable immediately. |
| ADR-3 | Append-only checkpoints | Single mutable JSON document per session | Crash safety, timeline view, auditability. |
| ADR-4 | Explicit stage-transition allow-list | Free-form `next_action` strings | Prevents silent illegal jumps on resume. |
| ADR-5 | Config from env via pydantic-settings, no secret defaults | Hardcoded/JSON config | Spec rule: never hardcode credentials. |

## 5. Next task

Phase 1 foundation is complete pending your review of M1.6 and M1.7. Open items, in order:
1. Wire `PostgresCheckpointStore` and a Postgres delivery log into `create_app`, behind `REPO_AGENT_DATABASE_URL`. Not done: it would move the webhook log off SQLite too.
2. Persist analysis findings and call `run_analysis` from a workflow stage. The plan has no milestone ID for this yet, so it needs scope.
3. Phases 4 to 7 (RCA, autonomous fixing in a sandbox, PR automation, hardening) have no milestone-level scope. Each needs design decisions before work starts, such as the LLM provider and the sandbox runtime.
