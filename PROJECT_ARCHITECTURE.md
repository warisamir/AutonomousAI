# Project Architecture — Autonomous GitHub Repository Intelligence & Self-Healing Agent

Status: **Phase 1 (Foundation) in progress.** This document describes the target architecture and marks what is implemented today.

## 1. Scope and honest starting point

The workspace `C:\Users\Asus\Downloads\Autonomous` contained only a `.qodo` directory when work began. There was no existing application to extend, so the project is greenfield.

The full product in the specification (GitHub App, PostgreSQL + pgvector, Redis, LangGraph, Docker sandboxes, React dashboard, webhooks, PR automation) is a multi-phase program. It is delivered in milestones (see `IMPLEMENTATION_PLAN.md`). Nothing is marked complete until its tests pass.

Environment constraints observed at the time of writing:

| Requirement | Status |
|---|---|
| Python 3.11+ | Python 3.14.5 available |
| Docker | Installed, but the Docker Desktop engine was **not running**, so Compose-based services cannot start yet |
| PostgreSQL / pgvector / Redis | Not provisioned locally |
| Git | Repository root is `C:\Users\Asus\Downloads` (a parent repo, not this folder). Commits from this folder land in that repo. |

Because of the Docker constraint, Phase 1 uses SQLite (stdlib `sqlite3`) behind a storage port so that durable checkpointing and resume logic can be built and tested now. The PostgreSQL adapter is a later milestone, not a silent substitute.

## 2. Layered (clean) architecture

```
┌──────────────────────────────────────────────────────────────┐
│ API layer        FastAPI routers, Pydantic request/response  │  src/repo_agent/api
├──────────────────────────────────────────────────────────────┤
│ Application      Use cases / orchestration (workflow engine) │  src/repo_agent/workflow  (planned)
├──────────────────────────────────────────────────────────────┤
│ Domain           Pure models: checkpoints, stages, findings  │  src/repo_agent/domain
├──────────────────────────────────────────────────────────────┤
│ Ports            Abstract interfaces (CheckpointStore, ...)  │  src/repo_agent/domain/ports.py
├──────────────────────────────────────────────────────────────┤
│ Adapters         SQLite store (now); Postgres, GitHub, Docker│  src/repo_agent/persistence
└──────────────────────────────────────────────────────────────┘
```

Rules:
- Domain code imports nothing from adapters or FastAPI.
- Adapters are injected through constructors (dependency injection); no module-level singletons hold live connections.
- Config is loaded once from environment variables via `pydantic-settings`; secrets are never given defaults.

## 3. Components

| Component | Responsibility | Phase |
|---|---|---|
| Config | Typed settings, `.env.example` documents every variable | 1 (done) |
| Domain models | `Checkpoint`, `WorkflowStage`, `ExecutionStatus` | 1 (done) |
| Checkpoint store | Durable, append-only checkpoints per `thread_id`, latest-load for resume | 1 (done) |
| HTTP API | `/health`, `/api/v1/...` skeleton | 1 (done: health only) |
| Workflow engine | State machine + conditional transitions | 1 (planned, LangGraph later) |
| Repository intelligence | Clone, index, AST, dependency graph | 3 |
| RCA / impact / edge cases | Structured reasoning agents with evidence rules | 4 |
| Code change + test runner | Isolated branches, sandboxed commands, job supervisor | 5 |
| GitHub integration | App auth, clone, PR creation, webhooks | 2, 6 |
| Memory / retrieval | Exact lookup, dependency traversal, pgvector semantic search | 3 |
| Frontend | Dashboard, investigation workspace | 7+ |

## 4. Key architectural decisions

See the decision summary in `IMPLEMENTATION_PLAN.md` §4 and the threat model in `SECURITY_MODEL.md`. Summary:

1. **Checkpoints are append-only rows**, not a mutable blob. Resume reads the latest row for a `thread_id`. This keeps the full history for the timeline view and makes crash recovery safe (a torn write cannot corrupt earlier state).
2. **Stage transitions are enforced at write time.** `domain/stages.py` holds the allow-list (`ALLOWED_TRANSITIONS`) and `validate_append`. `SQLiteCheckpointStore.append` checks each checkpoint against the thread's latest one inside its write transaction. A thread starts with `START`, a stage may be re-recorded only to finish an `IN_PROGRESS` step, and any other stage must be a legal successor. Illegal writes raise `InvalidTransitionError` and write nothing.
3. **Stdlib SQLite for Phase 1** keeps the foundation runnable with no services. The port is designed so a PostgreSQL adapter is a drop-in replacement.
4. **No LangGraph yet.** The orchestration contract (stages, checkpoints, resume) is defined by our own domain model first, so LangGraph's checkpointer can later be an adapter of that port rather than the source of truth.

## 5. Open technical risks

- **Docker is required for the sandbox** (repository commands must run isolated). Until it runs, test execution cannot be enabled; the agent must refuse to execute repository code on the host.
- **Solution quality depends on the LLM**; the RCA engine must mark findings *inconclusive* rather than invent causes (spec §3C).
- **Tree-sitter / Semgrep / SpotBugs** each carry toolchain requirements; they are added per milestone with pinned versions.
- **Polyglot repositories**: language support is added one analyzer at a time; unsupported files are reported as coverage gaps, not silently skipped.
