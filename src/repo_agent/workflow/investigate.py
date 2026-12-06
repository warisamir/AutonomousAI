"""Run one investigation from a cloned repository to the feasibility verdict.

Starting point: a thread whose latest checkpoint is a COMPLETED
REPOSITORY_CLONE. Stages written, each IN_PROGRESS then COMPLETED:

  REPOSITORY_UNDERSTANDING  build the repository context (index, graph, inventory)
  INDEX_CODEBASE            index statistics
  SCAN_REPOSITORY           ruff, bandit, mypy; findings persisted (no tool messages)
  FINDING_VALIDATION .. SOLUTION_FEASIBILITY   see ``rca/pipeline.py``

Repository code is analysed, never executed. If a scan tool fails to run, that
tool is recorded as failed and the others still count; if all three fail the
scan stage is recorded FAILED. Stage failures record the exception type only.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from repo_agent.analysis.findings import Finding, Tool
from repo_agent.analysis.heuristics import scan_heuristics
from repo_agent.analysis.runner import AnalysisError, run_analysis
from repo_agent.analysis.symptom import locate_symptom
from repo_agent.config import Settings
from repo_agent.domain.models import Checkpoint
from repo_agent.domain.ports import CheckpointStore
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.github.clone import CloneRequest, CloneResult, clone_and_checkpoint
from repo_agent.indexing.context import RepositoryContext, build_repository_context
from repo_agent.rca.pipeline import run_rca
from repo_agent.rca.reasoning import NullReasoner, Reasoner

TOOLS: tuple[Tool, ...] = ("ruff", "bandit", "mypy")
# Findings kept in the SCAN_REPOSITORY payload; the total is always recorded.
MAX_PERSISTED_FINDINGS = 500


class InvestigationPreconditionError(RuntimeError):
    """The thread is not at a completed REPOSITORY_CLONE."""


def build_reasoner(settings: Settings, root: Path) -> Reasoner:
    """Claude when a key is configured, otherwise the reasoner that proposes nothing."""
    if settings.anthropic_api_key is None:
        return NullReasoner()
    # Imported here so a project without a key never loads the SDK or the ledger.
    from repo_agent.llm.anthropic_reasoner import AnthropicReasoner
    from repo_agent.llm.budget import BudgetLedger

    ledger = BudgetLedger(settings.llm_ledger_path, settings.llm_budget_usd)
    return AnthropicReasoner(settings, ledger, root)


def run_investigation(
    store: CheckpointStore,
    thread_id: str,
    root: Path,
    reasoner: Reasoner,
    symptom: str | None = None,
) -> Checkpoint:
    latest = store.latest(thread_id)
    if (
        latest is None
        or latest.stage is not WorkflowStage.REPOSITORY_CLONE
        or latest.status is not ExecutionStatus.COMPLETED
    ):
        raise InvestigationPreconditionError(
            "investigation needs a completed REPOSITORY_CLONE checkpoint"
        )
    sha = latest.commit_sha
    holder: dict[str, Any] = {}

    def understanding() -> dict[str, Any]:
        context = build_repository_context(root)
        holder["context"] = context
        return {
            "files_indexed": context.index.file_count,
            "symbols": context.index.symbol_count,
            "skipped_files": len(context.index.skipped),
            "languages": context.inventory.count_by_language(),
        }

    def indexing() -> dict[str, Any]:
        context: RepositoryContext = holder["context"]
        return {
            "files_with_syntax_errors": sum(
                1 for file in context.index.files if file.has_syntax_errors
            ),
            "dependency_edges": len(context.graph.edges),
            "external_modules": len(context.graph.external_modules),
        }

    def scan() -> dict[str, Any]:
        findings: list[Finding] = []
        tools: dict[str, str] = {}
        dropped = 0
        context: RepositoryContext = holder["context"]
        has_python = context.inventory.count_by_language().get("python", 0) > 0
        # Python scanners only make sense when there is Python to scan. The
        # language-independent scanner and the symptom locator always run.
        for tool in TOOLS if has_python else ():
            try:
                result = run_analysis(tool, root)
            except AnalysisError:
                tools[tool] = "failed"
                continue
            tools[tool] = "ok"
            findings.extend(result.findings)
            dropped += result.dropped_out_of_tree
        # Judged before the language-independent scanner is added: it must not
        # hide a Python repository whose real scanners all failed.
        if tools and all(status == "failed" for status in tools.values()):
            raise AnalysisError("every scan tool failed")
        tools["heuristic"] = "ok"
        findings.extend(scan_heuristics(root))
        if symptom:
            tools["symptom"] = "ok"
            findings = locate_symptom(root, symptom) + findings
        holder["findings"] = findings
        # Tool messages are not persisted: they can quote repository text.
        kept = findings[:MAX_PERSISTED_FINDINGS]
        return {
            "tools": tools,
            "total": len(findings),
            "truncated": len(findings) > len(kept),
            "dropped_out_of_tree": dropped,
            "findings": [
                finding.model_dump(mode="json", exclude={"message"}) for finding in kept
            ],
        }

    steps: list[tuple[WorkflowStage, Callable[[], dict[str, Any]]]] = [
        (WorkflowStage.REPOSITORY_UNDERSTANDING, understanding),
        (WorkflowStage.INDEX_CODEBASE, indexing),
        (WorkflowStage.SCAN_REPOSITORY, scan),
    ]
    for stage, produce in steps:
        store.append(thread_id, stage, ExecutionStatus.IN_PROGRESS, commit_sha=sha)
        try:
            payload = produce()
        except Exception as error:
            store.append(
                thread_id,
                stage,
                ExecutionStatus.FAILED,
                payload={"error": type(error).__name__},
                commit_sha=sha,
            )
            raise
        store.append(
            thread_id, stage, ExecutionStatus.COMPLETED, payload=payload, commit_sha=sha
        )

    context = holder["context"]
    return run_rca(store, thread_id, root, holder["findings"], context.graph, reasoner)


def start_local_thread(
    store: CheckpointStore, thread_id: str, root: Path, source_label: str = "local"
) -> Checkpoint:
    """Record START -> REPOSITORY_CLONE for a directory that is already on disk.

    For development and tests without GitHub. The clone checkpoint says so
    (``source``) and carries the directory's git HEAD when it is a git
    repository, so it is never mistaken for a real GitHub clone.
    """
    store.append(thread_id, WorkflowStage.START, ExecutionStatus.COMPLETED)
    store.append(
        thread_id,
        WorkflowStage.REPOSITORY_CONNECT,
        ExecutionStatus.COMPLETED,
        payload={"source": source_label},
    )
    return store.append(
        thread_id,
        WorkflowStage.REPOSITORY_CLONE,
        ExecutionStatus.COMPLETED,
        payload={"source": source_label},
        commit_sha=_git_head(root),
    )


def start_github_thread(store: CheckpointStore, request: CloneRequest) -> CloneResult:
    """Record START and REPOSITORY_CONNECT, then clone and record REPOSITORY_CLONE.

    The clone checkpoint carries the cloned commit, so every later stage and
    the resume rules know exactly which snapshot was analysed. The request is
    validated before the first checkpoint, so a bad name or ref writes nothing.
    A failed clone is recorded as a FAILED stage and re-raised (``CloneError``).
    """
    store.append(request.thread_id, WorkflowStage.START, ExecutionStatus.COMPLETED)
    store.append(
        request.thread_id,
        WorkflowStage.REPOSITORY_CONNECT,
        ExecutionStatus.COMPLETED,
        payload={"repository": request.full_name},
    )
    return clone_and_checkpoint(store, request)


def _git_head(root: Path) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    sha = completed.stdout.strip()
    return sha if completed.returncode == 0 and len(sha) == 40 else None
