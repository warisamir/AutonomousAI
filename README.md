# Repo Agent

An autonomous **GitHub repository-investigation and self-healing agent**. It clones a repository, indexes it, scans it, and investigates each finding for a root cause that must be backed by `file:line` evidence. For Python findings it can then try a fix on a throwaway copy, test it in a Docker sandbox, have a second model review it, and, only with a human's approval, open a **draft** pull request.

[![CI](https://github.com/warisamir/AutonomousAI/actions/workflows/ci.yml/badge.svg)](https://github.com/warisamir/AutonomousAI/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

> **Maturity: alpha.** Everything below marked *Implemented* is covered by tests. Nothing has been proven against live GitHub write access, and the quality of model-written causes and fixes is unmeasured. See [Status](#status).

## Prerequisites

| Need | Version | Required for |
|---|---|---|
| Python | 3.11+ (tested on 3.14) | everything |
| Git | 2.32+ | cloning, fix branches |
| Docker | recent | the fix sandbox and `repair` (optional) |
| PostgreSQL | 15+ (optional) | durable multi-process checkpoints; SQLite is the default |
| Anthropic API key | optional | model reasoning; without it causes stay inconclusive |
| GitHub App | optional | cloning private repos and publishing PRs |

## Install

```bash
git clone https://github.com/warisamir/AutonomousAI.git
cd AutonomousAI
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp .env.example .env                 # then edit .env yourself
git config core.hooksPath scripts/hooks   # secret scan + no-attribution commit guard
```

## Configuration

All settings are environment variables prefixed `REPO_AGENT_`, read from `.env`. Secrets are held as `SecretStr`, redacted from logs, and never written to checkpoints. `.env.example` lists every variable; the main ones:

| Variable | Purpose |
|---|---|
| `REPO_AGENT_DATABASE_URL` | PostgreSQL DSN. Unset or empty means local SQLite. |
| `REPO_AGENT_DATABASE_PATH` | SQLite file (default `data/agent.db`) |
| `REPO_AGENT_API_TOKEN` | Bearer token for `/api/v1` (min 24 chars). **Set it before exposing the API beyond loopback.** |
| `REPO_AGENT_API_REQUIRE_TOKEN` | `true` makes the API refuse to start without a token |
| `REPO_AGENT_ANTHROPIC_API_KEY` | enables Claude reasoning |
| `REPO_AGENT_LLM_BUDGET_USD` | spend cap, hard-limited to 5.00 in code |
| `REPO_AGENT_LLM_CODE_SEARCH` | `true` adds semantic code search and lets the model call read-only code tools (default `false`; see below) |
| `REPO_AGENT_GITHUB_APP_ID`, `_GITHUB_PRIVATE_KEY_PATH`, `_GITHUB_INSTALLATION_ID` | GitHub App auth |
| `REPO_AGENT_GITHUB_WEBHOOK_SECRET` | verifies webhook signatures |
| `REPO_AGENT_INGEST_REPOSITORIES` | comma-separated `owner/name` allow-list for issue ingestion (empty: nothing is queued) |
| `REPO_AGENT_INGEST_LABEL` | label that triggers an investigation (default `agent-investigate`) |

Local data lives under `data/` (git-ignored): `agent.db` (checkpoints), `llm_budget.db` (spend ledger), `workspaces/` (throwaway fix copies), `targets/` (read-only clones), `artifacts/`.

## Run

**API**

```bash
uvicorn --factory repo_agent.api.app:create_app --host 127.0.0.1 --port 8000
# or the full stack with PostgreSQL:
docker compose up -d
```

```bash
curl localhost:8000/health
# {"status":"ok","version":"0.1.0"}

curl localhost:8000/ready                       # checks the checkpoint store
# {"status":"ready","store":"up"}

curl -H "Authorization: Bearer $REPO_AGENT_API_TOKEN" \
     localhost:8000/api/v1/analyses/demo-1/timeline         # ordered checkpoints
curl -H "Authorization: Bearer $REPO_AGENT_API_TOKEN" \
     "localhost:8000/api/v1/analyses/demo-1/resume-plan"    # what resume would do
curl -H "Authorization: Bearer $REPO_AGENT_API_TOKEN" \
     localhost:8000/api/v1/analyses/demo-1/report           # read-only RCA report
```

Every response carries `X-Request-ID`; access logs are one JSON line per request with secrets redacted. The API is read-only by design: there is no endpoint that starts a paid run.

**Investigate** (the vertical slice: clone, index, scan, root cause, checkpoints, report)

```bash
python -m repo_agent.workflow --local path/to/project --thread demo-1
python -m repo_agent.workflow --repo owner/name --thread demo-2        # via GitHub App
python -m repo_agent.workflow --local . --thread demo-3 \
    --symptom "login returns 500 for new users" --yes                  # any language, spends
```

**Semantic code search** (optional). With `REPO_AGENT_LLM_CODE_SEARCH=true`, source files are split into chunks and embedded on your CPU with a small code model ([`potion-code-16M`](https://huggingface.co/minishlab/potion-code-16M), about 60 MB, downloaded once). A reported symptom then retrieves the code closest to it in meaning, and while looking for a cause Claude can call `search_code` and `read_code` for more. Embedding is local and free; each tool round is one more paid request under the same budget.

```bash
pip install -e ".[search]"
```

**Issues as input.** Label an issue `agent-investigate` in a repository listed in `REPO_AGENT_INGEST_REPOSITORIES`; the signed webhook queues it (the API never runs anything). Then run the worker yourself, which fetches the issue, clones, and investigates with the issue text as the symptom:

```bash
python -m repo_agent.ingestion --max 1 --yes
```

**Fix and publish** (Python findings only; needs Docker and a key)

```bash
docker build -f docker/sandbox.Dockerfile -t repo-agent-sandbox:1 .
python -m repo_agent.repair run --thread demo-1 --finding "<key from report>" --source path/to/project --yes
python -m repo_agent.repair publish --thread demo-1 --repo owner/name --base main --approve
```

## Develop

```bash
pytest -q                              # add --cov=repo_agent for coverage
ruff check . && ruff format --check .
mypy src
python scripts/check_secrets.py --all
```

PostgreSQL tests run when `REPO_AGENT_TEST_POSTGRES_URL` points at a disposable database; sandbox tests run when Docker and the sandbox image exist.

CI (`.github/workflows/ci.yml`) runs Ruff, Mypy, the secret scan and Pytest with a coverage summary against a throwaway PostgreSQL service, plus a `pip-audit` dependency scan, on every push and pull request.

## Architecture

```
  GitHub ──webhook──▶ API (FastAPI) ── read-only: health, ready, timeline, resume-plan, report
                         │
  CLI ──▶ Workflow ──▶ clone ─▶ index ─▶ scan ─▶ validate ─▶ root cause ─▶ impact
            │                                               ─▶ edge cases ─▶ feasibility
            │                                                         │
            ▼                                                         ▼
   CheckpointStore (port)                                  Repair loop (Python)
    ├─ SQLite                                   propose ─▶ policy ─▶ apply on agent/fix-* branch
    └─ PostgreSQL                               ─▶ sandbox tests ─▶ independent review ─▶ gates
                                                                       │ human --approve
   Reasoner / Proposer / Reviewer ports                                ▼
    └─ Claude (budget-capped)                          push branch + DRAFT pull request
```

Ports and adapters throughout; `domain/` knows nothing about FastAPI, databases, Docker or a model vendor. Details: [PROJECT_ARCHITECTURE.md](PROJECT_ARCHITECTURE.md) (layers), [AGENT_WORKFLOW.md](AGENT_WORKFLOW.md) (stage machine), [docs/LOW_LEVEL_DESIGN.md](docs/LOW_LEVEL_DESIGN.md) (modules), [SECURITY_MODEL.md](SECURITY_MODEL.md) (threats), [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) (milestones).

## Status

| Component | State | Notes |
|---|---|---|
| Checkpoints, stage allow-list, resume planning | **Implemented** | SQLite and PostgreSQL |
| Workflow engine (`workflow/engine.py`) | **Implemented** | one durable, resumable stage runner used by investigation, RCA, repair and publish |
| FastAPI: health, ready, timeline, resume-plan, report, webhook | **Implemented** | bearer auth, request IDs, JSON logs |
| GitHub App auth, shallow clone, branch/issue reads | **Implemented** | tested against mocks and a local remote, not live GitHub |
| Signed webhook receiver | **Implemented** | verifies, deduplicates, and queues labelled issues from allow-listed repositories |
| Issue ingestion queue and worker | **Implemented** | durable, idempotent per issue; the worker is a CLI, the API never starts a run |
| Python indexing, dependency graph, file inventory | **Implemented** | other languages are inventoried only |
| Scanning | **Implemented** | ruff, bandit, mypy for Python; a rule-based scanner and symptom locator for any language |
| Root-cause analysis with evidence rule | **Implemented** | live Claude runs done on one project; accuracy unmeasured |
| Impact analysis | **Implemented** | exact import graph for Python; an approximate reference scan for other languages |
| Multi-file investigation | **Implemented (offline-tested)** | the model sees the flagged code plus windows from files sharing rare identifiers; evidence may cite only lines it was shown. Not yet re-measured on a live run |
| Semantic code search and code tools (`retrieval/`, `llm/code_tools.py`) | **Implemented** | opt-in; in-memory vector index, bounded tool loop. Tried live on three known problems in this repository; accuracy otherwise unmeasured |
| Docker sandbox and test runner | **Implemented** | Python and pytest only; no network inside |
| Fix loop, patch policy, independent review | **Implemented** | Python only; not yet run live end to end |
| Draft-PR publishing | **Implemented** | tested against a local remote and mock API; not live GitHub |
| Frontend / dashboard | **Not implemented** | |

## Security assumptions

- The API has no user accounts. Run it on loopback, or set `REPO_AGENT_API_TOKEN` and put TLS in front.
- Repository content and model output are untrusted data. Repository code only ever runs in the no-network sandbox.
- Model spend is capped by a persistent ledger. Keep your Anthropic credit prepaid with auto-reload off; that is the real stop.
- Nothing is pushed without `--approve`; only `agent/fix-*` branches are pushed, never forced.

## License

MIT. See [LICENSE](LICENSE).
