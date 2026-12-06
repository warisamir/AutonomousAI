"""Chaining a GitHub clone into an investigation, against a file-based stand-in remote."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.github.clone import CloneError, CloneRequest
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.rca.reasoning import NullReasoner
from repo_agent.workflow import __main__ as cli
from repo_agent.workflow.investigate import run_investigation, start_github_thread

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is not installed"
)

GIT_IDENTITY = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *GIT_IDENTITY, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def remotes(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    (source / "app.py").write_text("def f():\n    return missing_name\n")
    _git(source, "add", ".")
    _git(source, "commit", "-q", "-m", "init")
    bare = tmp_path / "remotes" / "acme" / "widgets.git"
    bare.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(source), str(bare)],
        check=True,
        capture_output=True,
    )
    return tmp_path / "remotes"


def _request(remotes: Path, tmp_path: Path, **overrides: object) -> CloneRequest:
    fields: dict[str, object] = {
        "full_name": "acme/widgets",
        "thread_id": "gh1",
        "workspace_root": tmp_path / "ws",
        "git_base_url": remotes.as_uri(),
        "allowed_protocols": "file",
    }
    fields.update(overrides)
    return CloneRequest(**fields)  # type: ignore[arg-type]


def test_clone_then_investigate_records_the_cloned_commit(
    store: SQLiteCheckpointStore, remotes: Path, tmp_path: Path
) -> None:
    result = start_github_thread(store, _request(remotes, tmp_path))

    final = run_investigation(store, "gh1", result.workspace, NullReasoner())

    head = _git(tmp_path / "source", "rev-parse", "HEAD")
    assert result.commit_sha == head
    assert final.stage is WorkflowStage.SOLUTION_FEASIBILITY
    assert final.commit_sha == head  # every stage carries the analysed snapshot
    clone = next(
        c
        for c in store.history("gh1")
        if c.stage is WorkflowStage.REPOSITORY_CLONE
        and c.status is ExecutionStatus.COMPLETED
    )
    assert clone.payload == {"repository": "acme/widgets", "ref": None}


def test_failed_clone_is_recorded_and_halts_the_thread(
    store: SQLiteCheckpointStore, remotes: Path, tmp_path: Path
) -> None:
    request = _request(remotes, tmp_path, full_name="acme/missing")

    with pytest.raises(CloneError):
        start_github_thread(store, request)

    last = store.latest("gh1")
    assert last is not None
    assert (last.stage, last.status) == (
        WorkflowStage.REPOSITORY_CLONE,
        ExecutionStatus.FAILED,
    )


def test_invalid_request_writes_nothing(
    store: SQLiteCheckpointStore, remotes: Path, tmp_path: Path
) -> None:
    with pytest.raises(ValueError):
        _request(remotes, tmp_path, full_name="../etc")

    assert store.latest("gh1") is None


def test_cli_repo_without_github_configuration_fails_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)  # never load the real .env
    for name in list(__import__("os").environ):
        if name.startswith("REPO_AGENT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("REPO_AGENT_DATABASE_PATH", str(tmp_path / "cli.db"))

    code = cli.main(["--repo", "acme/widgets", "--thread", "gh2"])

    assert code == 2
    assert "cannot clone: GitHubConfigError" in capsys.readouterr().out
    assert SQLiteCheckpointStore(tmp_path / "cli.db").latest("gh2") is None


def test_cli_requires_exactly_one_source(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--thread", "x"])
    with pytest.raises(SystemExit):
        cli.main(["--local", str(tmp_path), "--repo", "a/b", "--thread", "x"])
