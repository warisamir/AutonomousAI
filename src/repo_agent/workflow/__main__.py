"""``python -m repo_agent.workflow --local PATH --thread ID``: run an investigation.

Uses the configured store (Postgres when REPO_AGENT_DATABASE_URL is set, else
SQLite). With an Anthropic key configured this spends money, up to the ledger
cap; the plan is printed first and ``--yes`` is required to proceed.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from repo_agent.config import Settings
from repo_agent.domain.identifiers import is_valid_thread_id
from repo_agent.domain.ports import CheckpointStore
from repo_agent.github.auth import (
    GitHubAuthError,
    GitHubConfigError,
    InstallationTokenProvider,
    load_app_credentials,
)
from repo_agent.github.clone import CloneError, CloneRequest
from repo_agent.llm.budget import BudgetLedger, nano_to_usd
from repo_agent.persistence.postgres_checkpoints import PostgresCheckpointStore
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.rca.report import build_report
from repo_agent.security.secrets import install_log_redaction
from repo_agent.workflow.investigate import (
    build_reasoner,
    run_investigation,
    start_github_thread,
    start_local_thread,
)


def open_store(settings: Settings) -> CheckpointStore:
    """PostgreSQL when a database URL is configured, otherwise the local SQLite file."""
    if settings.database_url is not None:
        return PostgresCheckpointStore(settings.database_url.get_secret_value())
    return SQLiteCheckpointStore(settings.database_path)


def _clone_from_github(
    settings: Settings, store: CheckpointStore, args: argparse.Namespace
) -> Path:
    if settings.github_installation_id is None:
        raise GitHubConfigError("github installation id is not configured")
    credentials = load_app_credentials(
        settings.github_app_id, settings.github_private_key_path
    )
    provider = InstallationTokenProvider(
        credentials,
        settings.github_installation_id,
        base_url=settings.github_api_base_url,
    )
    try:
        request = CloneRequest(
            full_name=args.repo,
            thread_id=args.thread,
            workspace_root=settings.artifact_root / "workspaces",
            token=provider.get_token(),
            ref=args.ref,
        )
        return start_github_thread(store, request).workspace
    finally:
        provider.close()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="repo_agent.workflow")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--local", type=Path, help="directory already on disk")
    source.add_argument(
        "--repo", help="GitHub repository, owner/name (needs a GitHub App)"
    )
    parser.add_argument("--ref", help="branch or tag for --repo")
    parser.add_argument("--thread", required=True, help="new thread id")
    parser.add_argument(
        "--symptom",
        help="a problem to find the root cause of, in plain words (any language)",
    )
    parser.add_argument("--yes", action="store_true", help="confirm spending")
    args = parser.parse_args(argv)

    install_log_redaction()
    settings = Settings()
    if not is_valid_thread_id(args.thread):
        print("invalid thread id")
        return 2
    if args.local is not None:
        root = args.local.resolve()
        if not root.is_dir():
            print("--local is not a directory")
            return 2

    store = open_store(settings)
    if store.latest(args.thread) is not None:
        print("thread already exists; choose a new id")
        return 2

    live = settings.anthropic_api_key is not None
    if live:
        ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
        print(
            f"Claude reasoning is ON ({settings.anthropic_model}). "
            f"Spent ${nano_to_usd(ledger.spent_nano()):.4f} of "
            f"${settings.llm_budget_usd:.2f}; this run cannot exceed the cap."
        )
        if not args.yes:
            print("Re-run with --yes to proceed.")
            return 3
    else:
        print("No API key configured: running without Claude (causes inconclusive).")

    if args.local is not None:
        start_local_thread(store, args.thread, root)
    else:
        try:
            root = _clone_from_github(settings, store, args)
        except (GitHubConfigError, GitHubAuthError, CloneError, ValueError) as error:
            # Messages here describe the condition only; they never carry tokens.
            print(f"cannot clone: {type(error).__name__}")
            return 2
    run_investigation(
        store,
        args.thread,
        root,
        build_reasoner(settings, root),
        symptom=(args.symptom or "")[:500] or None,
    )

    report = build_report(store.history(args.thread))
    assert report is not None
    print(
        f"thread {report.thread_id}: complete={report.complete} counts={report.counts}"
    )
    for item in report.findings:
        verdict = (item.root_cause or {}).get("verdict", "-")
        feasible = (item.feasibility or {}).get("verdict", "-")
        print(
            f"  {item.finding}  {item.classification}  cause={verdict}  fix={feasible}"
        )
    if live:
        print(f"Total LLM spend: ${nano_to_usd(ledger.spent_nano()):.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
