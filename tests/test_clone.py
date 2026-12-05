from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from pydantic import SecretStr

from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.github.clone import (
    CloneError,
    build_git_env,
    clone_and_checkpoint,
    clone_repository,
)
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore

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
    """A file-based stand-in for GitHub: remotes/acme/widgets.git with one commit."""
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    (source / "README.md").write_text("hello\n", encoding="utf-8")
    (source / "pkg").mkdir()
    (source / "pkg" / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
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


def _source_head(tmp_path: Path) -> str:
    return _git(tmp_path / "source", "rev-parse", "HEAD")


def _clone(remotes: Path, workspace: Path, **overrides: object) -> object:
    kwargs: dict[str, object] = {
        "full_name": "acme/widgets",
        "thread_id": "t1",
        "workspace_root": workspace,
        "git_base_url": remotes.as_uri(),
        "allowed_protocols": "file",
    }
    kwargs.update(overrides)
    return clone_repository(**kwargs)  # type: ignore[arg-type]


def test_clone_is_shallow_and_reports_head(remotes: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    result = _clone(remotes, workspace)

    assert result.commit_sha == _source_head(tmp_path)  # type: ignore[attr-defined]
    assert result.workspace == (workspace / "t1" / "repo").resolve()  # type: ignore[attr-defined]
    assert (result.workspace / "README.md").read_text(encoding="utf-8") == "hello\n"  # type: ignore[attr-defined]
    assert (result.workspace / ".git" / "shallow").exists()  # type: ignore[attr-defined]


def test_clone_at_named_ref(remotes: Path, tmp_path: Path) -> None:
    result = _clone(remotes, tmp_path / "ws", ref="main")
    assert result.ref == "main"  # type: ignore[attr-defined]


def test_token_is_not_persisted_to_disk(remotes: Path, tmp_path: Path) -> None:
    marker = "ghs_TOKEN_MARKER_123"
    result = _clone(remotes, tmp_path / "ws", token=SecretStr(marker))

    for path in result.workspace.rglob("*"):  # type: ignore[attr-defined]
        if path.is_file():
            assert marker.encode() not in path.read_bytes(), path.name


def test_token_travels_only_in_an_environment_header() -> None:
    env = build_git_env(SecretStr("ghs_abc"), "https")

    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ")
    assert "REPO_AGENT" not in " ".join(env)  # app secrets are withheld from git
    assert env["GIT_CONFIG_GLOBAL"] != ""


def test_failed_clone_removes_partial_workspace(remotes: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    with pytest.raises(CloneError, match="exit code"):
        _clone(remotes, workspace, full_name="acme/missing")

    assert not (workspace / "t1" / "repo").exists()


def test_unknown_ref_is_a_clone_error(remotes: Path, tmp_path: Path) -> None:
    with pytest.raises(CloneError):
        _clone(remotes, tmp_path / "ws", ref="no-such-branch")


def test_stale_workspace_is_replaced(remotes: Path, tmp_path: Path) -> None:
    stale = tmp_path / "ws" / "t1" / "repo"
    stale.mkdir(parents=True)
    (stale / "stale.txt").write_text("left over from a crash", encoding="utf-8")

    result = _clone(remotes, tmp_path / "ws")
    assert not (result.workspace / "stale.txt").exists()  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "full_name",
    [
        "../etc",
        "acme",
        "acme/widgets/extra",
        "acme/..",
        "acme/.",
        "acme/widgets.git",
        "acme/wid gets",
    ],
)
def test_unsafe_repository_names_are_rejected(
    remotes: Path, tmp_path: Path, full_name: str
) -> None:
    with pytest.raises(ValueError):
        _clone(remotes, tmp_path / "ws", full_name=full_name)


@pytest.mark.parametrize("thread_id", ["../escape", "a/b", "", "x" * 129])
def test_unsafe_thread_ids_are_rejected(
    remotes: Path, tmp_path: Path, thread_id: str
) -> None:
    with pytest.raises(ValueError, match="thread id"):
        _clone(remotes, tmp_path / "ws", thread_id=thread_id)


@pytest.mark.parametrize("ref", ["-rf", "../main", "main..x"])
def test_unsafe_refs_are_rejected(remotes: Path, tmp_path: Path, ref: str) -> None:
    with pytest.raises(ValueError, match="ref"):
        _clone(remotes, tmp_path / "ws", ref=ref)


def test_default_mode_refuses_non_https_base_url(remotes: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="https"):
        clone_repository(
            full_name="acme/widgets",
            thread_id="t1",
            workspace_root=tmp_path / "ws",
            git_base_url=remotes.as_uri(),
        )


def test_https_policy_rejects_file_base_url_before_running_git(
    remotes: Path, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="https"):
        clone_repository(
            full_name="acme/widgets",
            thread_id="t1",
            workspace_root=tmp_path / "ws",
            git_base_url=remotes.as_uri(),
            allowed_protocols="https",
        )


def test_git_itself_refuses_file_transport_under_https_policy(
    remotes: Path, tmp_path: Path
) -> None:
    # Second layer: even if validation were bypassed, git enforces GIT_ALLOW_PROTOCOL.
    target = tmp_path / "direct"
    done = subprocess.run(
        ["git", "clone", "--", f"{remotes.as_uri()}/acme/widgets.git", str(target)],
        env=build_git_env(None, "https"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode != 0
    assert not target.exists()


def test_successful_clone_writes_started_then_completed(
    remotes: Path, tmp_path: Path
) -> None:
    store = SQLiteCheckpointStore(tmp_path / "agent.db")
    result = clone_and_checkpoint(
        store,
        thread_id="t1",
        full_name="acme/widgets",
        workspace_root=tmp_path / "ws",
        git_base_url=remotes.as_uri(),
        allowed_protocols="file",
    )

    history = store.history("t1")
    assert [(checkpoint.stage, checkpoint.status) for checkpoint in history] == [
        (WorkflowStage.REPOSITORY_CLONE, ExecutionStatus.IN_PROGRESS),
        (WorkflowStage.REPOSITORY_CLONE, ExecutionStatus.COMPLETED),
    ]
    assert history[-1].commit_sha == result.commit_sha
    assert history[-1].commit_sha == _source_head(tmp_path)


def test_checkpoint_payloads_hold_no_local_paths(remotes: Path, tmp_path: Path) -> None:
    store = SQLiteCheckpointStore(tmp_path / "agent.db")
    clone_and_checkpoint(
        store,
        thread_id="t1",
        full_name="acme/widgets",
        workspace_root=tmp_path / "ws",
        git_base_url=remotes.as_uri(),
        allowed_protocols="file",
    )

    for checkpoint in store.history("t1"):
        assert str(tmp_path) not in json.dumps(checkpoint.payload)


def test_failed_clone_writes_failed_checkpoint(remotes: Path, tmp_path: Path) -> None:
    store = SQLiteCheckpointStore(tmp_path / "agent.db")
    with pytest.raises(CloneError):
        clone_and_checkpoint(
            store,
            thread_id="t1",
            full_name="acme/missing",
            workspace_root=tmp_path / "ws",
            git_base_url=remotes.as_uri(),
            allowed_protocols="file",
        )

    last = store.latest("t1")
    assert last is not None
    assert last.status is ExecutionStatus.FAILED
    assert last.payload["reason"] == "clone_failed"


def test_invalid_request_leaves_no_checkpoint(remotes: Path, tmp_path: Path) -> None:
    store = SQLiteCheckpointStore(tmp_path / "agent.db")
    with pytest.raises(ValueError):
        clone_and_checkpoint(
            store,
            thread_id="t1",
            full_name="../etc",
            workspace_root=tmp_path / "ws",
        )

    assert store.history("t1") == []
