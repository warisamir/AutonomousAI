# Refactor review: efficiency and design (2026-12-06)

Scope: review of M1.x through M3.2 for efficiency and design quality, with
behaviour-preserving refactors and a low-level design document. No new features.

## Changes

- `domain/identifiers.py` (new): single home for thread id, commit SHA, repo
  segment, and git ref rules, plus `parse_full_name` and `require_https_url`.
  Removes duplicate regexes from `client.py`, `clone.py`, `models.py`, and `config.py`.
- `github/http.py` (new): `build_api_client()` sets API version, media type,
  User-Agent, and the HTTPS check. Used by `auth.py` and `client.py`.
- `github/git_runner.py` (new): the only module that starts git. Environment
  allow-list, token header, subprocess call, `remove_tree` for read-only files.
- `github/clone.py`: `CloneRequest` validates once in `__post_init__`. Clone
  flow no longer builds env or runs git directly.
- `github/client.py`: uses the shared helpers. Pagination is split into page
  fetch and link check. Branch-name check uses `is_valid_git_ref`.
- `persistence/sqlite.py` (new): `connect()` and `initialise()`. WAL is set once,
  not on every connection. The unused `foreign_keys` pragma is removed.
- `persistence/sqlite_checkpoints.py`: `Checkpoint` is built inside the
  `BEGIN IMMEDIATE` transaction, so validation failures roll back.
- `persistence/webhook_deliveries.py`: uses `initialise`/`connect`; `INSERT OR IGNORE`.
- `indexing/indexer.py`: `_record_definition` takes a typed node and a
  `SymbolKind`. Removes three `type: ignore` comments and one `getattr`.
  `indexing/models.py` adds the `SymbolKind` alias.
- `api/app.py`: body-size logic moved to `_read_limited_body`, with the same
  check order (Content-Length, then streamed total). Imports the identifier
  patterns from `domain/identifiers.py`.
- `config.py`: removed the unused `get_settings` singleton and the
  `require_https_url` definition (moved to identifiers).
- Docs: `docs/LOW_LEVEL_DESIGN.md` (new); `PROJECT_ARCHITECTURE.md` §4 corrected
  about transition enforcement.

## Gates

```
python -m ruff format src tests     -> 37 files, 1 reformatted (indexer.py)
python -m ruff check src tests      -> All checks passed
python -m mypy src                  -> Success: no issues found in 26 source files
python -m pytest -q                 -> 156 passed, 1 skipped
```

The skipped test is the Windows symlink test (`tests/test_indexing.py:133`,
symlink creation not permitted without developer mode). Expected.

## Benchmark (`bench_store.py`, 1000 operations, Windows, NTFS)

| Operation | Baseline | After refactor | Change |
|---|---|---|---|
| `append` | 6664 µs | 5809 µs | -13% |
| `record` | 6350 µs | 5642 µs | -11% |
| `history` (1000 rows) | 17.4 ms | 13.5 ms | -22% |

Writes are dominated by one `fsync` per commit (WAL, `synchronous=FULL`). Changing
that setting would trade durability for speed, so it is not changed here.

## Not verified

- No live GitHub calls (App tokens, webhook deliveries) were made. Tests use mocks.
- Docker-dependent milestones (M1.6, M1.7) were not run.
