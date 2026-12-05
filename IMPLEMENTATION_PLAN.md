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
| M1.6 | PostgreSQL adapter + Alembic migrations | Requires Docker Compose running | Not started (blocked by Docker) |
| M1.7 | Docker Compose (api, postgres+pgvector, redis) | `docker compose up` healthy | Not started (blocked by Docker) |

### Milestone M3.1 — Python repository indexer (done, pending review)
- `src/repo_agent/indexing/`: stdlib `ast` based indexer for `.py` files. Records functions, async functions, classes (with enclosing scope), imports, and syntax-error flags.
- Excluded directories are pruned; symlinks are never followed; oversized files are skipped with a reason; paths are repo-relative POSIX; only the root folder name is stored.
- Parallel parsing via `ProcessPoolExecutor` above 200 files.
- Tests: 43 passed, 1 skipped (symlink test; Windows needs developer mode for symlinks).
- Benchmark (3000 files, 120k symbols, this machine): sequential 4.13 s, parallel 2.28 s, identical output.
- Not yet: `.gitignore` honouring (planned with the Phase 2 clone step), tree-sitter for non-Python languages.
- Rust: explicitly deferred until profiling justifies it (see discussion; not built).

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

#### Remaining Phase 2 work
- Shallow clone into an isolated workspace; checkpoint after clone.
- Branch listing, commit SHA capture, issue read.
- Webhook endpoint with HMAC-SHA256 signature verification, delivery-ID deduplication.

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

M1.6 (PostgreSQL adapter + migrations) once Docker Desktop is running. Until then, Phase 2 GitHub work can start on the port layer without Postgres.
