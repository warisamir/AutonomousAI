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
from repo_agent.llm.budget import BudgetLedger, nano_to_usd
from repo_agent.persistence.postgres_checkpoints import PostgresCheckpointStore
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.rca.report import build_report
from repo_agent.security.secrets import install_log_redaction
from repo_agent.workflow.investigate import (
    build_reasoner,
    run_investigation,
    start_local_thread,
)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="repo_agent.workflow")
    parser.add_argument(
        "--local", type=Path, required=True, help="directory to analyse"
    )
    parser.add_argument("--thread", required=True, help="new thread id")
    parser.add_argument("--yes", action="store_true", help="confirm spending")
    args = parser.parse_args(argv)

    install_log_redaction()
    settings = Settings()
    if not is_valid_thread_id(args.thread):
        print("invalid thread id")
        return 2
    root = args.local.resolve()
    if not root.is_dir():
        print("--local is not a directory")
        return 2

    store = (
        PostgresCheckpointStore(settings.database_url.get_secret_value())
        if settings.database_url is not None
        else SQLiteCheckpointStore(settings.database_path)
    )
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

    start_local_thread(store, args.thread, root)
    run_investigation(store, args.thread, root, build_reasoner(settings, root))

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
