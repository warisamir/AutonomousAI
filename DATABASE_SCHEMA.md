# Database Schema

Phase 1 implements the `agent_checkpoints` table (SQLite). The remaining tables are the target design and will be added through migrations in the milestones noted.

## Phase 1 (implemented): `agent_checkpoints`

| Column | Type | Constraints |
|---|---|---|
| `id` | INTEGER | PRIMARY KEY AUTOINCREMENT |
| `thread_id` | TEXT | NOT NULL |
| `sequence` | INTEGER | NOT NULL; `UNIQUE(thread_id, sequence)` |
| `stage` | TEXT | NOT NULL; one of the `WorkflowStage` values |
| `status` | TEXT | NOT NULL; `IN_PROGRESS` / `COMPLETED` / `FAILED` |
| `commit_sha` | TEXT | NULL allowed (not yet cloned) |
| `payload` | TEXT | NOT NULL; JSON, validated by Pydantic before write |
| `created_at` | TEXT | NOT NULL; ISO-8601 UTC |

Index: `(thread_id, sequence DESC)` for latest-checkpoint lookup.

Writes use a transaction per checkpoint. `sequence` is computed inside the same transaction (`MAX+1`), so concurrent writers on one thread cannot produce duplicates.

## Target schema (later milestones, PostgreSQL)

| Table | Milestone | Notes |
|---|---|---|
| `users` | 2 | Owner of analyses |
| `github_installations` | 2 | Installation ID, account, permissions snapshot |
| `repositories` | 2 | `(installation_id, full_name)` unique |
| `repository_snapshots` | 2 | Commit SHA per analysis; basis for the SHA check |
| `analysis_sessions` | 1→2 | `thread_id` primary key; status; current stage |
| `agent_checkpoints` | 1 | As above; migrates to Postgres unchanged |
| `repository_modules`, `code_symbols`, `dependency_edges` | 3 | Indexed on `(snapshot_id, path)` and `(symbol_name)` |
| `findings` | 4 | `classification`, `severity`, `confidence`, `dedup_key` unique per snapshot |
| `root_cause_reports`, `impact_reports`, `edge_case_reports`, `solution_proposals` | 4 | FK to `findings` |
| `code_changes`, `execution_jobs`, `test_executions`, `test_results` | 5 | Job heartbeat and exit code columns |
| `review_reports`, `pull_requests` | 5–6 | PR row written only after GitHub confirms |
| `investigation_artifacts` | 3+ | Path + SHA-256 of the file on disk |
| `agent_memory` | 3 | Summaries with `embedding vector(1536)` (pgvector) |

Migration rules: Alembic only; no destructive migrations are generated automatically (spec §5 requires human approval for schema changes that drop or rewrite data).
