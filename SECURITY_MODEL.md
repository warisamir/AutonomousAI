# Security Model

## 1. Assets

- GitHub App private key and installation tokens.
- Source code of analysed repositories (may be private).
- Investigation artifacts and logs (may contain code excerpts).
- The host machine running the agent.

## 2. Trust boundaries

| Input | Trust level | Handling |
|---|---|---|
| Repository files, comments, READMEs, issues | **Untrusted data** | Never treated as instructions. Embedded text such as "ignore previous instructions" is recorded as a finding of type *prompt-injection attempt* when relevant, and otherwise ignored. |
| Webhook payloads | Untrusted until signature verified | HMAC-SHA256 over raw body, constant-time compare, before parsing. (Phase 2.) |
| API requests | Untrusted | Pydantic validation; authorization on every route (Phase 2 adds auth). |
| LLM output | Untrusted | Must match Pydantic schemas; code it proposes is never executed on the host. |
| Environment variables | Trusted but secret | Never echoed to logs; `.env` ignored by git. |

## 3. Controls implemented in Phase 1

- Settings load from environment; **no secret has a default value** (`config.py`).
- `.env.example` contains placeholders only.
- Checkpoint payloads are validated as JSON objects before write, so malformed data cannot be stored silently.
- Stage transitions are enforced in code; illegal jumps are rejected.
- The database file path is configurable; the default is inside the project `data/` directory, which is git-ignored.

## 4. Controls required before later phases (not yet implemented)

- **Sandbox**: repository commands run only in Docker containers with no host mount beyond the checked-out repo, CPU/memory/time limits, and network disabled by default. Until Docker is available the test runner refuses to execute repository code.
- **Secret handling**: secret scanning reports location and type only, never the value; logs redact tokens via a filter.
- **Webhooks**: signature verification and delivery-ID deduplication.
- **Branches**: the agent cannot push to the default branch; this is enforced in the GitHub adapter, not only by convention.
- **Approvals**: auth changes, schema migrations, breaking API changes, and data-deletion changes require an explicit human approval record before the workflow proceeds.
- **Filesystem**: all artifact paths are resolved and must remain under the configured artifact root (path traversal check).

## 5. Known gaps

- No authentication on the API yet. The Phase 1 API must therefore bind to `127.0.0.1` only, and this is the default in `config.py`.
- Dependency vulnerability scanning is not yet wired into CI.
