# Low-Level Design

Status: current as of M3.2 plus the refactor review (2026-12-06). This document
describes the code as it is. Where the code and `PROJECT_ARCHITECTURE.md`
disagree, the code is correct and the architecture document needs updating.

## 1. Module map

```
src/repo_agent/
  config.py                 Settings (pydantic-settings). No module-level singletons.
  domain/                   Pure. Imports nothing from adapters, FastAPI, or httpx.
    identifiers.py          Thread id, commit SHA, repo segment, git ref rules;
                            parse_full_name; require_https_url.
    models.py               Checkpoint (validated record).
    stages.py               WorkflowStage, ExecutionStatus, ALLOWED_TRANSITIONS.
    ports.py                CheckpointStore Protocol.
  workflow/
    resume.py               plan_resume(): pure decision -> ResumePlan.
  persistence/              SQLite adapters.
    sqlite.py               connect(), initialise(): connection and schema setup.
    sqlite_checkpoints.py   SQLiteCheckpointStore (append-only).
    webhook_deliveries.py   DeliveryLog (dedup by X-GitHub-Delivery).
  process.py                Shared process boundary: argument lists only, env allow-list,
                            closed stdin, timeout. Every external program goes here.
  analysis/                 Static analysis (ruff, bandit, mypy).
    findings.py             Finding model; path normalisation (repo-relative only).
    parsers.py              Pure parsers: ruff JSON, bandit JSON, mypy JSON lines.
    runner.py               run_analysis(): tools run with python -P, isolated
                            config, scratch caches, no repository code executed.
  github/                   GitHub adapters.
    http.py                 build_api_client(): API version, media type, User-Agent, HTTPS.
    auth.py                 App JWT, InstallationTokenProvider (TokenSource port).
    client.py               GitHubClient: read-only branches, branch SHA, issues.
    git_runner.py           git-specific rules on top of process.py: token header,
                            git config isolation, read-only-safe rmtree.
    clone.py                CloneRequest (validated once), clone_repository,
                            clone_and_checkpoint (stage adapter).
    webhook.py              HMAC verification, header validation, size cap.
    __init__.py             Public re-exports.
  indexing/                 Repository indexing (stdlib ast).
    walk.py                 walk_repository(): the one directory walk. Prunes
                            excluded dirs, never follows symlinks, returns sizes.
    inventory.py            FileInventory: every file with size and language tag.
                            Reads no contents.
    models.py               FileIndex, Symbol, Import, DependencyEdge, RepoIndex.
    indexer.py              index_python_files(): per-file analysis, process pool.
                            index_repository() = walk + index.
    dependencies.py         build_dependency_graph(): pure, reads no files.
    context.py              RepositoryContext (index + graph + inventory) built in
                            one walk; find_symbol() exact lookup.
  retrieval/                Semantic code search (optional "search" extra).
    embedder.py             Embedder port; StaticEmbedder: local, pinned model.
    vector_index.py         VectorIndex: 40-line chunks, exact cosine search in memory.
  llm/
    guarded_client.py       GuardedClaude: complete() asks once; converse() runs a
                            bounded tool loop. Both reserve and settle every request.
    code_tools.py           CodeToolbox: search_code and read_code over the index;
                            records what was shown so evidence can be checked.
  api/
    app.py                  FastAPI factory: /health, timeline, resume-plan, webhook.
```

Dependency direction: `api -> workflow / persistence / github -> domain`.
`indexing` depends only on the standard library and its own models. Nothing in
`domain` imports from any other package.

## 2. Layering

```
  +-----------------------------------------------+
  | api/app.py  (HTTP, status codes, validation)   |
  +-----------------------+-----------------------+
                          |
  +-----------------------v-----------------------+
  | workflow/  clone_and_checkpoint, plan_resume   |
  +-----+-----------------------------+-----------+
        |                             |
  +-----v------------+       +--------v-----------+
  | github/ adapters |       | persistence/       |
  | (git, HTTP)      |       | (SQLite)           |
  +-----+------------+       +--------+-----------+
        |                             |
  +-----v-----------------------------v-----------+
  | domain/  identifiers, models, stages, ports    |
  +-----------------------------------------------+
```

Ports (Protocols in the domain or next to their consumer):

| Port | Defined in | Implemented by |
|---|---|---|
| `CheckpointStore` | `domain/ports.py` | `SQLiteCheckpointStore` |
| `TokenSource` | `github/auth.py` | `InstallationTokenProvider` |

Test doubles for either port need no network and no database server.

## 3. Key classes

### 3.1 Domain

- `Checkpoint` (frozen Pydantic model): `thread_id` (matches
  `^[A-Za-z0-9_-]{1,128}$`), `sequence`, `stage`, `status`, `commit_sha`
  (40 lowercase hex or absent), `payload` (JSON object), `created_at`.
- `CheckpointStore` (Protocol): `append(thread_id, stage, status, payload=..., commit_sha=...)`,
  `latest(thread_id)`, `history(thread_id)`.

### 3.2 Persistence

- `SQLiteCheckpointStore(path)`: calls `initialise(path, _SCHEMA)` once.
- `DeliveryLog(path)`: same initialisation; `record(delivery_id, event) -> bool`
  returns `True` only for the first delivery.

### 3.3 GitHub

- `GitHubClient(token_source, *, base_url, timeout, transport, max_pages)`:
  `list_branches`, `get_branch_sha`, `get_issue`. Returns frozen Pydantic models
  (`BranchInfo`, `IssueInfo`). Rejects pull requests returned by the issues endpoint.
- `CloneRequest` (frozen dataclass): validated in `__post_init__`. Fields:
  `full_name`, `thread_id`, `workspace_root`, `token` (`SecretStr`, hidden from repr),
  `ref`, `git_base_url`, `allowed_protocols` (default `https`).
- `CloneResult`: `workspace`, `commit_sha`, `ref`.

## 4. Sequence diagrams

### 4.1 Clone and checkpoint

```
caller            clone_and_checkpoint        store           clone_repository     git_runner     git
  | CloneRequest()     |                        |                    |                 |             |
  |  (validation here: raises ValueError, no checkpoint written)      |                 |             |
  |-------------------->|                        |                    |                 |             |
  |                     |-- append IN_PROGRESS -->|                    |                 |             |
  |                     |                        |                    |                 |             |
  |                     |----------------------- clone_repository ->  |                 |             |
  |                     |                        |  remove stale dir  |                 |             |
  |                     |                        |  build_git_env ---------------------> |             |
  |                     |                        |                    |-- clone --depth 1 -------> |
  |                     |                        |                    |-- rev-parse HEAD --------> |
  |                     |                        |                    |  (on failure: remove tree, CloneError)
  |                     |<---------------------- CloneResult -------- |                 |             |
  |                     |-- append COMPLETED(commit_sha) -->|         |                 |             |
  |<--------------------|                        |                    |                 |             |
```

On `CloneError`, the stage appends `FAILED` with `reason=clone_failed` and
re-raises. A crash between `IN_PROGRESS` and the next append leaves
`IN_PROGRESS` as the latest checkpoint. The resume planner reruns that stage.

### 4.2 Webhook delivery

```
GitHub          api (github_webhook)         _read_limited_body     verify_signature     DeliveryLog
  | POST body     |                               |                        |                  |
  |--------------->| secret set? else 503          |                        |                  |
  |                |-- read body (<= 1 MiB) ------>| 413 if too large       |                  |
  |                |-- HMAC-SHA256(raw body) ----------------------------->  | 401 if mismatch  |
  |                |-- validate delivery id, event headers: else 400        |                  |
  |                |-- record(delivery_id, event) ------------------------------------------>  | INSERT OR IGNORE
  |<---------------| 202 accepted  (first delivery)                                          |
  |                | 200 duplicate (redelivery)                                              |
```

The payload is never stored. The signature check runs before header validation
and dedup, so unauthenticated input never reaches the database.

### 4.3 Resume planning

`plan_resume(store, thread_id, current_commit_sha)` reads the latest checkpoint
and returns a `ResumePlan` with the next action. Source-modifying stages are
refused when `current_commit_sha` differs from the base commit recorded at
`REPOSITORY_CLONE`. The function writes nothing.

## 5. Data model

SQLite file: `settings.database_path`. WAL mode.

```sql
CREATE TABLE checkpoints (
  thread_id   TEXT    NOT NULL,
  sequence    INTEGER NOT NULL,
  stage       TEXT    NOT NULL,
  status      TEXT    NOT NULL,
  commit_sha  TEXT,
  payload     TEXT    NOT NULL,          -- JSON, sort_keys=True
  created_at  TEXT    NOT NULL,
  UNIQUE (thread_id, sequence)
);

CREATE TABLE webhook_deliveries (
  delivery_id TEXT PRIMARY KEY,          -- X-GitHub-Delivery
  event       TEXT NOT NULL,
  received_at TEXT NOT NULL
);
```

Exact column definitions live in `persistence/sqlite_checkpoints.py` and
`persistence/webhook_deliveries.py`. Those files are authoritative.

## 6. Invariants

1. **Append-only history.** Checkpoints are never updated or deleted. Sequence
   numbers are contiguous per thread, starting at 1.
2. **Sequence allocation is atomic.** `append` runs `BEGIN IMMEDIATE`, reads
   `MAX(sequence)+1`, builds and validates the `Checkpoint`, inserts, then
   commits. Any `BaseException` rolls back, so a validation failure never leaves
   a gap or a partial row.
3. **Validation before side effects.** `CloneRequest` rejects bad input before
   git runs or any checkpoint is written.
4. **Dedup is idempotent.** A redelivered `X-GitHub-Delivery` returns
   `duplicate` and never creates a second row (primary key plus `INSERT OR IGNORE`).
5. **Workspace containment.** The clone target is resolved and must lie inside
   the resolved workspace root. The `root` itself is rejected.
6. **Repository content is data.** Nothing from a clone is executed. Issue and
   branch text is returned as data and never interpreted.

## 7. Error model

| Layer | Error | Meaning |
|---|---|---|
| Domain / requests | `ValueError` | Invalid identifier, ref, URL, or workspace |
| Auth | `GitHubConfigError` | Missing or malformed App settings |
| Auth | `GitHubAuthError` | GitHub refused the token request |
| GitHub client | `GitHubAPIError` | Non-200, bad payload, pagination limit, PR returned as an issue |
| Git | `GitError` (internal) | git missing or timed out; wrapped as `CloneError` by `clone.py` |
| Clone | `CloneError` | Clone or HEAD read failed; `FAILED` checkpoint written, then re-raised |

No caller in `api/app.py` maps the GitHub errors to HTTP responses yet. Those
mappings belong with the first milestone that exposes GitHub data over HTTP.

Error messages carry a status code or an exception class name at most. They
never include response bodies, git output, keys, or tokens.

## 8. Concurrency

- **Store.** Each call opens its own SQLite connection. WAL allows concurrent
  readers with one writer. `BEGIN IMMEDIATE` serialises writers that allocate
  sequences. The busy timeout is `BUSY_TIMEOUT_SECONDS = 30`.
- **Token cache.** `InstallationTokenProvider.get_token` holds a lock across
  check-and-refresh, so concurrent callers share one fetch.
- **Indexer.** Parsing uses `ProcessPoolExecutor` above 200 files. Results come
  back in job order, so output is identical to the sequential path.
- **Clone.** One clone per thread directory. Two clones for the same thread
  would race on the directory; the caller must not run them concurrently.

## 9. Configuration

`Settings` (pydantic-settings, env prefix `REPO_AGENT_`). Relevant fields:

| Field | Purpose |
|---|---|
| `database_path` | SQLite file for checkpoints and deliveries (default `data/agent.db`). Used only when `database_url` is unset |
| `database_url` | PostgreSQL DSN. When set, `create_app` uses `PostgresCheckpointStore` and `PostgresDeliveryLog` for both stores (never a mix) |
| `artifact_root` | Root for artifacts (default `data/artifacts`) |
| `github_webhook_secret` | HMAC secret. Unset means the webhook returns 503 |
| `github_app_id`, `github_private_key_path`, `github_installation_id` | App auth |
| `github_api_base_url` | Must be HTTPS (`require_https_url`) |

The git base URL is not a setting. `CloneRequest.git_base_url` defaults to
`https://github.com`, and the HTTPS policy applies there too.

There is no module-level settings singleton. Build `Settings()` once in the
composition root (`create_app`) and pass it down.

## 10. Security controls

| Control | Where |
|---|---|
| Least-privilege App permissions (metadata, contents, issues: read) | `github/auth.py` `DEFAULT_PERMISSIONS` |
| Token never in URL, `.git/config`, or logs; sent as an HTTP header | `git_runner.build_git_env` |
| Git runs with no global or system config, no templates, no prompts | `git_runner.build_git_env` |
| Git protocol allow-list (`GIT_ALLOW_PROTOCOL`) | `git_runner`, enforced by git |
| Environment allow-list; `REPO_AGENT_*` secrets withheld from every child process | `process.PASSTHROUGH_ENV` |
| Analysis runs with `python -P`, so a planted module in the repo is not imported | `analysis/runner.py` |
| Analysis ignores repository config (ruff `--isolated`, neutral mypy config, no plugins) | `analysis/runner.py` |
| Analysis writes no caches into the repository | `analysis/runner.py` (scratch dir) |
| Findings keep only repo-relative paths; out-of-tree paths are dropped | `analysis/findings.normalise_path` |
| Clone never executes repository code | `clone.py` (no hooks, no submodules) |
| Constant-time signature comparison over raw bytes | `github/webhook.py` |
| Webhook fails closed without a secret | `api/app.py` |
| 1 MiB body cap, checked on Content-Length and while streaming | `api/app.py` `_read_limited_body` |
| Pagination links only followed on the API host | `github/client.py` |
| Identifier regexes prevent path traversal and option injection | `domain/identifiers.py` |
| Symlinks never followed by the indexer | `indexing/indexer.py` |

## 11. Test strategy

- **Unit tests** for pure logic: identifiers, stage rules, resume planning,
  dependency resolution, indexer analysis.
- **Adapter tests** against real local resources: SQLite files in `tmp_path`;
  git over `file://` against a bare repository built in the fixture; `httpx.MockTransport`
  for GitHub API calls.
- **HTTP tests** through the ASGI app with `httpx`.
- **Security tests** assert negative behaviour: unsafe names rejected, tokens
  absent from disk and reprs, git refuses the file transport under HTTPS policy.
- **Gates:** `ruff format --check`, `ruff check`, `mypy src`, `pytest -q`.
  Current result: 193 passed, 2 skipped (Windows symlink tests).

## 12. Design decisions

| Decision | Reason |
|---|---|
| Ports at the boundary, not inheritance | Stores and token sources swap in tests without network or database |
| Frozen Pydantic models for outputs, frozen dataclasses for requests | Snapshots cannot be mutated after validation |
| Validate in `__post_init__` for requests | One rule set, raised before side effects |
| One process boundary (`process.py`), with git and analysis building on it | Safety rules are written once and cannot drift per tool |
| `python -P` rather than `-I` for analysis | `-I` also disables user site-packages, which is where the tools are installed here |
| Single HTTP client factory (`github/http.py`) | Headers and HTTPS check cannot drift between adapters |
| Per-call SQLite connections, WAL set once | Thread-safe use without shared connection state; no per-connection pragma cost |
| `initialise()` runs schema and WAL once | Removes a pragma round trip from every connection |
| Pure dependency graph, no file reads | Testable with an in-memory `RepoIndex` |
| No `foreign_keys` pragma | No foreign keys exist in the schema, so the pragma did nothing |

## 13. Efficiency notes

Benchmark: `bench_store.py`, 1000 operations, this machine (Windows, NTFS).

| Operation | Before refactor | After refactor |
|---|---|---|
| `append` | 6664 µs | 5809 µs |
| `record` (delivery dedup) | 6350 µs | 5642 µs |
| `history` (1000 rows) | 17.4 ms | 13.5 ms |

Append and record are dominated by one `fsync` per commit under WAL's default
`synchronous=FULL`. Lowering it to `NORMAL` would speed writes but could lose
the last committed transaction on power loss. That is a durability decision,
so it is not changed here.

## 14. Known gaps

1. **Resolved (transition enforcement, after M3.4).** `SQLiteCheckpointStore.append` enforces transitions
   through `validate_append`, inside the `BEGIN IMMEDIATE` transaction. A thread's
   first checkpoint must be `START`. A stage may be re-recorded only as a step
   finishing an `IN_PROGRESS` status. Other stages must be legal successors. Any
   violation raises `InvalidTransitionError` and writes nothing. The workflow
   engine must therefore record `START` and `REPOSITORY_CONNECT` before cloning.
2. **`.gitignore` is not honoured** by the indexer.
3. **Non-Python languages** are not indexed. Tree-sitter is planned.
4. **The API still stores checkpoints and webhook deliveries in SQLite.**
   `PostgresCheckpointStore` (M1.6) exists and is tested against a real database,
   but `create_app` does not select it yet. Switching needs a Postgres delivery
   log too, so the two stores do not split across databases.
   The Compose `api` service (M1.7) therefore uses its SQLite volume.
5. **Live GitHub** App calls and webhook deliveries are verified only with mocks.
6. **git 2.32 or newer** is required (`GIT_CONFIG_GLOBAL`), and is documented
   but not checked at startup.
7. **Origin sync.** `origin/main` has an older commit with an attribution line.
   A force-push needs the user's explicit approval.
8. **Analysis output is unbounded.** `run_analysis` keeps the whole tool stdout in
   memory. A size cap is needed before scanning large or hostile repositories.
9. **Analysis is not yet wired into the workflow.** No checkpoint or API stage
   calls `run_analysis`, and findings are not persisted.
