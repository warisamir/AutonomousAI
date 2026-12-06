# Repo Agent

An autonomous repository-analysis agent. It clones a GitHub repository, indexes it, runs static analysis, and investigates each finding for a root cause. It will not state a cause it cannot point to in the code.

[![CI](https://github.com/warisamir/AutonomousAI/actions/workflows/ci.yml/badge.svg)](https://github.com/warisamir/AutonomousAI/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

## The idea

Language models invent plausible causes. This project treats that as a design problem, not a prompt problem:

- **Evidence rule.** A root cause is `CONCLUSIVE` only if every `file:line` it cites exists in the analysed snapshot. Anything else is `INCONCLUSIVE`, and the unsupported claim is discarded, not stored.
- **Untrusted by default.** Repository text and model replies are both treated as data. Code is only ever analysed, never executed outside a sandbox.
- **Bounded spend.** Every model call reserves its worst-case cost first, against a persistent ledger with a hard ceiling of 5 USD.
- **Durable by construction.** Each stage writes an append-only checkpoint. A crash resumes at the right stage and never repeats finished (paid) work.

## Status

| Phase | Scope | State |
|---|---|---|
| 1 | Domain model, checkpoint store (SQLite and PostgreSQL), resume, API, Docker Compose | Done |
| 2 | GitHub App auth, shallow clone, branch and issue reads, signed webhook receiver | Done (not exercised against live GitHub) |
| 3 | Python indexer, dependency graph, file inventory, ruff / bandit / mypy runners | Done |
| 4 | Finding validation, evidence-checked root cause, impact, edge cases, feasibility, Claude reasoner | Done offline; **no live model run yet** |
| 5 | Sandboxed fixing and tests | In progress: Docker sandbox done |
| 6-7 | Pull-request automation, hardening | Not started |

Honest limits: the model's real-world accuracy is unmeasured, the GitHub integration has only been tested against a local stand-in remote, and only Python repositories are indexed.

## Architecture

```
  GitHub ──webhook──▶  API (FastAPI)          read-only: health, timeline, resume plan, report
                          │
   CLI ─────────────▶  Workflow  ──▶  clone ─▶ index ─▶ scan ─▶ validate ─▶ root cause
                          │                                      │        ─▶ impact
                          │                                      │        ─▶ edge cases
                          ▼                                      ▼        ─▶ feasibility
                  CheckpointStore (port)              Reasoner (port)
                   ├─ SQLite                           ├─ Claude (budget-capped)
                   └─ PostgreSQL                       └─ Null (proposes nothing)

                  SandboxRunner (port) ── Docker: no network, read-only root,
                                          non-root, no capabilities, limits, timeout
```

Ports and adapters throughout: `domain/` has no knowledge of FastAPI, databases, Docker or any model provider. See `PROJECT_ARCHITECTURE.md` for the layers, `docs/LOW_LEVEL_DESIGN.md` for module-level design, `AGENT_WORKFLOW.md` for the stage machine and `SECURITY_MODEL.md` for the threat model.

There is deliberately **no API endpoint that starts an investigation**: the API has no authentication and every run can spend money. Runs start from the CLI.

## Quick start

Requires Python 3.11+ (tested on 3.14) and, optionally, Docker.

```bash
git clone https://github.com/warisamir/AutonomousAI.git
cd AutonomousAI
python -m venv .venv && source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp .env.example .env                                  # then edit .env

# Analyse a local project, without any model (causes stay inconclusive):
python -m repo_agent.workflow --local path/to/project --thread demo-1

# Run the API and Postgres stack:
docker compose up -d
```

To enable the Claude reasoner, put a key in your local `.env` as `REPO_AGENT_ANTHROPIC_API_KEY`. The CLI then prints your spend and requires `--yes` before it proceeds. Keep your Anthropic credit prepaid with auto-reload off: that, not the code, is the real stop.

## Development

```bash
pytest                               # unit and integration tests
ruff check . && ruff format --check .
mypy src
python scripts/check_secrets.py --all
```

Postgres-backed tests run when `REPO_AGENT_TEST_POSTGRES_URL` points at a disposable database. Sandbox tests run when Docker and a Python image are available.

Enable the commit guard that blocks secrets and attribution trailers:

```bash
git config core.hooksPath scripts/hooks
```

## Security

Secrets stay in a git-ignored `.env`. They are `SecretStr` in memory, redacted from logs and model input, withheld from subprocess environments and never written to checkpoints or API responses. A pre-commit scan blocks key-shaped strings and credential files. Details, including known gaps, are in `SECURITY_MODEL.md`.

## License

MIT. See `LICENSE`.
