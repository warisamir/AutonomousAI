"""``python -m repo_agent.ingestion``: investigate queued issues.

Run it yourself, or from a scheduler. It is separate from the API on purpose:
the API only queues, and this command is what spends money. With an Anthropic
key configured it prints the spend plan and needs ``--yes``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from repo_agent.config import Settings
from repo_agent.domain.work import WorkItem
from repo_agent.github.auth import (
    GitHubAuthError,
    GitHubConfigError,
    InstallationTokenProvider,
    load_app_credentials,
)
from repo_agent.github.client import GitHubClient
from repo_agent.github.clone import CloneRequest
from repo_agent.ingestion.worker import process_next
from repo_agent.llm.budget import BudgetLedger, nano_to_usd
from repo_agent.persistence.postgres_work_queue import PostgresWorkQueue
from repo_agent.persistence.sqlite_work_queue import SQLiteWorkQueue
from repo_agent.security.secrets import install_log_redaction
from repo_agent.workflow.__main__ import open_store
from repo_agent.workflow.investigate import (
    build_reasoner,
    run_investigation,
    start_github_thread,
)

MAX_ITEMS_LIMIT = 20


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_agent.ingestion")
    parser.add_argument("--max", type=int, default=1, help="items to process (max 20)")
    parser.add_argument("--yes", action="store_true", help="confirm spending")
    args = parser.parse_args(argv)
    if not 1 <= args.max <= MAX_ITEMS_LIMIT:
        print(f"--max must be between 1 and {MAX_ITEMS_LIMIT}", file=sys.stderr)
        return 2

    install_log_redaction()
    settings = Settings()
    if settings.github_installation_id is None:
        print("GitHub App is not configured", file=sys.stderr)
        return 2
    queue = (
        PostgresWorkQueue(settings.database_url.get_secret_value())
        if settings.database_url is not None
        else SQLiteWorkQueue(settings.database_path)
    )
    print(f"{queue.pending_count()} item(s) pending.")
    if settings.anthropic_api_key is not None:
        ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
        print(
            f"Claude reasoning is ON. Spent ${nano_to_usd(ledger.spent_nano())} of "
            f"${settings.llm_budget_usd}; this run cannot exceed the cap."
        )
        if not args.yes:
            print("re-run with --yes to proceed", file=sys.stderr)
            return 3

    store = open_store(settings)
    try:
        credentials = load_app_credentials(
            settings.github_app_id, settings.github_private_key_path
        )
        provider = InstallationTokenProvider(
            credentials,
            settings.github_installation_id,
            base_url=settings.github_api_base_url,
        )
    except (GitHubConfigError, GitHubAuthError) as error:
        print(f"GitHub setup failed: {type(error).__name__}", file=sys.stderr)
        return 2
    client = GitHubClient(provider, base_url=settings.github_api_base_url)
    roots: dict[str, Path] = {}

    def clone(item: WorkItem) -> Path:
        request = CloneRequest(
            full_name=item.repository,
            thread_id=item.thread_id,
            workspace_root=settings.artifact_root / "workspaces",
            token=provider.get_token(),
        )
        roots[item.thread_id] = start_github_thread(store, request).workspace
        return roots[item.thread_id]

    def investigate(item: WorkItem, root: Path, symptom: str) -> None:
        run_investigation(
            store,
            item.thread_id,
            root,
            build_reasoner(settings, root),
            symptom=symptom,
        )

    failures = 0
    try:
        for _ in range(args.max):
            result = process_next(queue, client.get_issue, clone, investigate)
            if result is None:
                break
            status = "ok" if result.ok else f"failed ({result.error_type})"
            print(f"{result.item.thread_id}: {status}")
            failures += 0 if result.ok else 1
    finally:
        client.close()
        provider.close()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
