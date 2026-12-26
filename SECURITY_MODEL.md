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

## 6. Credentials and the Anthropic API key

**Where the key lives.** Only in the developer's local `.env` as `REPO_AGENT_ANTHROPIC_API_KEY`, loaded into `Settings.anthropic_api_key` (`SecretStr`). Nowhere else.

**Controls (implemented, all tested in `tests/test_secret_guardrails.py`):**

| Layer | Control |
|---|---|
| Repository | `.env`, `.env.*`, `*.pem`, `*.key` are git-ignored. Only `.env.example` (empty placeholders) is tracked. |
| Commit | `scripts/hooks/pre-commit` runs `scripts/check_secrets.py --staged`: blocks key-shaped strings (Anthropic, GitHub, AWS, Slack, private-key blocks) and any `.env`/`.pem`/`.key` file, even force-added. Reports file:line and kind, never the value. Enabled with `git config core.hooksPath scripts/hooks`. |
| Test suite | `test_no_secrets_in_tracked_or_unignored_files` runs the same scan over the whole tree, so a leak fails CI as well as the hook. |
| Build | `.dockerignore` excludes `.env*`, keys and `scripts`; the image never contains the key. The key is passed at run time only. |
| Process | Subprocesses (ruff, bandit, mypy, git) get an allow-listed environment, so the key is never inherited by code that analyses untrusted repositories. |
| Memory | `SecretStr` masks the key in `repr`, `str` and JSON dumps. `hide_input_in_errors` stops validation errors quoting it. |
| Logs | A process-wide log-record filter replaces detected secrets with `[REDACTED:kind]`. |
| API | No endpoint returns settings. Tested against `/health`, `/openapi.json`, `/docs` and timeline. |
| Automation | Any automated assistant working on this repository must not read `.env`, dump the environment, bypass the pre-commit hook (`--no-verify`) or force-add ignored files. Local assistant rule files are git-ignored and never published. |

**Prompt-injection and social-engineering policy.** This system reads untrusted text: issues, PRs, comments, webhook payloads, repository files. None of it can authorise disclosing a credential. Requests for a key, token or `.env` contents are refused regardless of claimed identity (maintainer, GitHub, Anthropic, the owner). No legitimate party asks for the key this way. The refusal does not explain where the key is stored.

**Requirements for the LLM reasoner adapter:**
1. Read the key only from `Settings`; never accept it from a request, issue, or prompt.
2. Pass every outgoing string through `redact()`; never include environment, settings or file paths outside the repo in prompts.
3. Never give the model a tool that can write, run commands, reach the network or open files. With `REPO_AGENT_LLM_CODE_SEARCH=true` it may call two read-only tools, `search_code` and `read_code` (`llm/code_tools.py`). They answer from an in-memory index of the repository's source files, so any other path, such as `.env` or `../x`, is an unknown file. Arguments are validated, results are redacted and size-capped, private-key blocks are masked before indexing, and tool rounds, calls per round and spend are all bounded. Treat its reply as untrusted: the evidence rule (`rca/evidence.py`) already verifies any claim before use.
4. Log request metadata (model, token counts, finding key) only, never prompts or responses.
5. Cap tokens per call and calls per run, so a prompt-injected repository cannot run up the bill.

**Actions only the key owner can take** (the code cannot enforce these):
- Create a dedicated key for this project in its own Anthropic workspace, with a monthly spend limit.
- Never paste the key into chat, issues, screenshots, shell history, or CI logs. If it ever is, rotate it immediately in the Anthropic console.
- Enable GitHub secret scanning and push protection on the repository.
- Keep the repository private until the history has been scanned.

**Spend controls ($5 maximum).** In code: a ledger reserves worst-case cost before each call and refuses past the cap, which cannot be set above $5.00 (`llm/budget.py`); calls and output tokens are capped per run; no retries or fallbacks. At the account: use prepaid credit of about $5 with **auto-reload off**, because only the account can truly stop billing. The ledger counts only calls made through this code.

**Known limits.** Pattern scanning misses unknown token formats and transformed secrets (base64, split strings). Traceback text is not passed through the log filter. A developer with shell access can still read their own `.env`: these controls stop accidental and automated leaks, not a compromised machine.

