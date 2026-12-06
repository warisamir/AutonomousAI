"""``python -m repo_agent.repair``: fix a finding, then (separately) publish it.

  run      fix one FEASIBLE finding on a throwaway copy; spends model budget
  publish  push the validated branch and open a DRAFT pull request; needs --approve

``run`` prints the spend plan and needs ``--yes``. ``publish`` writes to GitHub
and does nothing without ``--approve``. GitHub credentials come from the local
.env (an App id, a key file path and an installation id); they are never
arguments.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from repo_agent.config import Settings
from repo_agent.domain.identifiers import is_valid_thread_id
from repo_agent.domain.ports import CheckpointStore
from repo_agent.domain.sandbox import SandboxLimits, SandboxUnavailableError
from repo_agent.github.auth import (
    GitHubAuthError,
    GitHubConfigError,
    InstallationTokenProvider,
    load_app_credentials,
)
from repo_agent.github.client import GitHubAPIError
from repo_agent.github.git_runner import GitError
from repo_agent.github.pull_requests import PullRequestClient
from repo_agent.llm.anthropic_fixer import AnthropicFixProposer, AnthropicPatchReviewer
from repo_agent.llm.budget import BudgetLedger, nano_to_usd
from repo_agent.llm.guarded_client import GuardedClaude
from repo_agent.repair.publish import PublishError, publish_fix
from repo_agent.repair.service import RepairPreconditionError, run_repair
from repo_agent.sandbox.docker import DockerSandbox
from repo_agent.security.secrets import install_log_redaction
from repo_agent.workflow.__main__ import open_store

# Write access, requested only for publishing.
WRITE_PERMISSIONS = {"metadata": "read", "contents": "write", "pull_requests": "write"}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_agent.repair")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="fix one finding")
    run.add_argument("--thread", required=True)
    run.add_argument("--finding", required=True, help="finding key from the report")
    run.add_argument("--source", required=True, type=Path, help="the analysed project")
    run.add_argument("--yes", action="store_true", help="confirm spending")
    publish = sub.add_parser("publish", help="push and open a draft pull request")
    publish.add_argument("--thread", required=True)
    publish.add_argument("--repo", required=True, help="owner/name")
    publish.add_argument("--base", required=True, help="branch the PR targets")
    publish.add_argument("--workspace", type=Path, help="override the fix workspace")
    publish.add_argument(
        "--approve", action="store_true", help="a human approves publishing"
    )
    return parser


def main(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    if not is_valid_thread_id(args.thread):
        print("invalid thread id", file=sys.stderr)
        return 2
    install_log_redaction()
    settings = Settings()
    store = open_store(settings)
    try:
        if args.command == "run":
            return _run(settings, store, args)
        return _publish(settings, store, args)
    except (RepairPreconditionError, PublishError, SandboxUnavailableError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 3
    except (GitError, GitHubAPIError, GitHubAuthError, GitHubConfigError) as error:
        print(f"failed: {error}", file=sys.stderr)
        return 1


def _run(settings: Settings, store: CheckpointStore, args: argparse.Namespace) -> int:
    if settings.anthropic_api_key is None:
        print(
            "repair needs REPO_AGENT_ANTHROPIC_API_KEY in your local .env",
            file=sys.stderr,
        )
        return 2
    ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
    print(
        f"Plan: up to 3 attempts, each one author call ({settings.anthropic_model}) and "
        f"one review call ({settings.anthropic_review_model}). Spent "
        f"${nano_to_usd(ledger.spent_nano())} of ${settings.llm_budget_usd}; "
        "this run cannot exceed the cap."
    )
    if not args.yes:
        print("re-run with --yes to proceed", file=sys.stderr)
        return 3
    sandbox = DockerSandbox(settings.sandbox_image)
    sandbox.ensure_available()
    guard = GuardedClaude(settings, ledger)
    root = args.source.resolve()
    record = run_repair(
        store,
        args.thread,
        args.finding,
        root,
        settings.repair_workspace_dir,
        AnthropicFixProposer(settings, guard, root),
        AnthropicPatchReviewer(settings, guard),
        sandbox,
        SandboxLimits(),
        (settings.git_author_name, settings.git_author_email),
    )
    print(f"spent so far: ${nano_to_usd(ledger.spent_nano())}")
    if record.ready:
        print(f"READY: branch {record.branch} at {record.commit}")
        print(f"inspect it in {settings.repair_workspace_dir / args.thread}")
        return 0
    print("BLOCKED: " + "; ".join(record.reasons))
    return 4


def _publish(
    settings: Settings, store: CheckpointStore, args: argparse.Namespace
) -> int:
    if not args.approve:
        print("publishing needs --approve (it writes to GitHub)", file=sys.stderr)
        return 3
    if settings.github_installation_id is None:
        raise GitHubConfigError("github installation id is not configured")
    credentials = load_app_credentials(
        settings.github_app_id, settings.github_private_key_path
    )
    provider = InstallationTokenProvider(
        credentials,
        settings.github_installation_id,
        base_url=settings.github_api_base_url,
        permissions=WRITE_PERMISSIONS,
    )
    pull_requests = PullRequestClient(provider, base_url=settings.github_api_base_url)
    workspace = args.workspace or settings.repair_workspace_dir / args.thread
    try:
        info = publish_fix(
            store, args.thread, workspace, args.repo, args.base, provider, pull_requests,
            approved=True,
        )  # fmt: skip
    finally:
        pull_requests.close()
        provider.close()
    print(f"draft pull request #{info.number}: {info.url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
