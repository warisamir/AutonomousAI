from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from repo_agent.analysis.findings import Finding
from repo_agent.analysis.runner import AnalysisError
from repo_agent.api.app import create_app
from repo_agent.config import Settings
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.rca.evidence import Evidence
from repo_agent.rca.reasoning import Claim, NullReasoner
from repo_agent.rca.report import build_report
from repo_agent.workflow import __main__ as cli
from repo_agent.workflow import investigate as inv
from repo_agent.workflow.investigate import (
    InvestigationPreconditionError,
    build_reasoner,
    run_investigation,
    start_local_thread,
)

FAKE_KEY = "sk-" + "ant-" + "api03-" + "Z9y8X7w6" * 4
SECRET_MESSAGE_WORD = "undefined name"  # appears in ruff's message for F821


class CitingReasoner:
    def root_cause(self, finding: Finding) -> Claim | None:
        return Claim(
            text="name is not defined",
            evidence=(Evidence(path=finding.path, line=finding.line),),
        )

    def edge_cases(self, finding: Finding) -> tuple[Claim, ...]:
        return ()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("def f():\n    return missing_name\n")
    (root / "util.py").write_text("import app\n\nVALUE = app.f\n")
    return root


@pytest.fixture
def thread(store: SQLiteCheckpointStore, repo: Path) -> str:
    start_local_thread(store, "t1", repo)
    return "t1"


def test_end_to_end_on_a_real_repo(
    store: SQLiteCheckpointStore, repo: Path, thread: str
) -> None:
    final = run_investigation(store, thread, repo, CitingReasoner())

    assert final.stage is WorkflowStage.SOLUTION_FEASIBILITY
    stages = [
        c.stage for c in store.history(thread) if c.status is ExecutionStatus.COMPLETED
    ]
    assert stages == [
        WorkflowStage.START,
        WorkflowStage.REPOSITORY_CONNECT,
        WorkflowStage.REPOSITORY_CLONE,
        WorkflowStage.REPOSITORY_UNDERSTANDING,
        WorkflowStage.INDEX_CODEBASE,
        WorkflowStage.SCAN_REPOSITORY,
        WorkflowStage.FINDING_VALIDATION,
        WorkflowStage.ROOT_CAUSE_ANALYSIS,
        WorkflowStage.IMPACT_ANALYSIS,
        WorkflowStage.EDGE_CASE_INVESTIGATION,
        WorkflowStage.SOLUTION_FEASIBILITY,
    ]
    report = build_report(store.history(thread))
    assert report is not None and report.complete
    probable = [f for f in report.findings if f.classification == "PROBABLE"]
    assert probable, "ruff F821 should have produced a PROBABLE finding"
    assert probable[0].root_cause is not None
    assert probable[0].root_cause["verdict"] == "CONCLUSIVE"
    assert probable[0].impact is not None and "util.py" in probable[0].impact["direct"]


def test_scan_findings_are_persisted_without_tool_messages(
    store: SQLiteCheckpointStore, repo: Path, thread: str
) -> None:
    run_investigation(store, thread, repo, NullReasoner())

    scan = next(
        c
        for c in store.history(thread)
        if c.stage is WorkflowStage.SCAN_REPOSITORY
        and c.status is ExecutionStatus.COMPLETED
    )
    assert scan.payload["total"] >= 1
    assert all("message" not in item for item in scan.payload["findings"])
    assert SECRET_MESSAGE_WORD not in json.dumps(
        [c.payload for c in store.history(thread)]
    )


def test_null_reasoner_leaves_everything_for_a_human(
    store: SQLiteCheckpointStore, repo: Path, thread: str
) -> None:
    run_investigation(store, thread, repo, NullReasoner())

    report = build_report(store.history(thread))
    assert report is not None
    verdicts = {
        (f.feasibility or {}).get("verdict") for f in report.findings if f.feasibility
    }
    assert verdicts == {"NEEDS_HUMAN"}


def test_precondition_requires_a_completed_clone(
    store: SQLiteCheckpointStore, repo: Path
) -> None:
    with pytest.raises(InvestigationPreconditionError):
        run_investigation(store, "nope", repo, NullReasoner())
    store.append("t2", WorkflowStage.START, ExecutionStatus.COMPLETED)
    with pytest.raises(InvestigationPreconditionError):
        run_investigation(store, "t2", repo, NullReasoner())


def test_one_failed_tool_is_recorded_and_the_rest_still_count(
    store: SQLiteCheckpointStore,
    repo: Path,
    thread: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = inv.run_analysis

    def flaky(tool: str, root: Path):  # type: ignore[no-untyped-def]
        if tool == "mypy":
            raise AnalysisError("mypy: exploded")
        return real(tool, root)  # type: ignore[arg-type]

    monkeypatch.setattr(inv, "run_analysis", flaky)

    run_investigation(store, thread, repo, NullReasoner())

    scan = next(
        c
        for c in store.history(thread)
        if c.stage is WorkflowStage.SCAN_REPOSITORY
        and c.status is ExecutionStatus.COMPLETED
    )
    assert scan.payload["tools"]["mypy"] == "failed"
    assert scan.payload["tools"]["ruff"] == "ok"


def test_all_tools_failing_fails_the_scan_stage(
    store: SQLiteCheckpointStore,
    repo: Path,
    thread: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(tool: str, root: Path):  # type: ignore[no-untyped-def]
        raise AnalysisError("x")

    monkeypatch.setattr(inv, "run_analysis", boom)

    with pytest.raises(AnalysisError):
        run_investigation(store, thread, repo, NullReasoner())

    last = store.latest(thread)
    assert last is not None
    assert (last.stage, last.status) == (
        WorkflowStage.SCAN_REPOSITORY,
        ExecutionStatus.FAILED,
    )
    assert last.payload == {"error": "AnalysisError"}


def test_build_reasoner_chooses_by_key(tmp_path: Path, repo: Path) -> None:
    without = Settings(anthropic_api_key=None, llm_ledger_path=tmp_path / "l.db")
    with_key = Settings(
        anthropic_api_key=SecretStr(FAKE_KEY), llm_ledger_path=tmp_path / "l.db"
    )

    assert isinstance(build_reasoner(without, repo), NullReasoner)
    assert type(build_reasoner(with_key, repo)).__name__ == "AnthropicReasoner"


# --- API report: read-only ---------------------------------------------------------


def test_report_endpoint_reads_checkpoints_and_cannot_trigger_work(
    store: SQLiteCheckpointStore, repo: Path, thread: str, tmp_path: Path
) -> None:
    run_investigation(store, thread, repo, NullReasoner())
    client = TestClient(
        create_app(settings=Settings(database_path=tmp_path / "x.db"), store=store)
    )

    ok = client.get(f"/api/v1/analyses/{thread}/report")
    missing = client.get("/api/v1/analyses/unknown/report")
    trigger = client.post(f"/api/v1/analyses/{thread}/investigate")

    assert ok.status_code == 200 and ok.json()["complete"] is True
    assert missing.status_code == 404
    assert trigger.status_code in (404, 405)  # no endpoint can start a paid run


# --- CLI ---------------------------------------------------------------------------


@pytest.fixture
def clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # so the real .env is never loaded
    for name in list(__import__("os").environ):
        if name.startswith("REPO_AGENT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("REPO_AGENT_DATABASE_PATH", str(tmp_path / "cli.db"))
    monkeypatch.setenv("REPO_AGENT_LLM_LEDGER_PATH", str(tmp_path / "ledger.db"))


def test_cli_without_a_key_runs_and_prints_no_secrets(
    repo: Path, clean_env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main(["--local", str(repo), "--thread", "cli1"])

    out = capsys.readouterr().out
    assert code == 0 and "No API key configured" in out and "complete=True" in out


def test_cli_with_a_key_refuses_to_spend_without_yes(
    repo: Path,
    clean_env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("REPO_AGENT_ANTHROPIC_API_KEY", FAKE_KEY)

    code = cli.main(["--local", str(repo), "--thread", "cli2"])

    out = capsys.readouterr().out
    assert code == 3 and "--yes" in out and FAKE_KEY not in out
    assert SQLiteCheckpointStore(tmp_path / "cli.db").latest("cli2") is None


def test_cli_rejects_reused_thread_and_bad_input(
    repo: Path, clean_env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--local", str(repo), "--thread", "cli3"]) == 0
    assert cli.main(["--local", str(repo), "--thread", "cli3"]) == 2
    assert cli.main(["--local", str(repo / "missing"), "--thread", "ok"]) == 2
    assert cli.main(["--local", str(repo), "--thread", "bad id!"]) == 2
