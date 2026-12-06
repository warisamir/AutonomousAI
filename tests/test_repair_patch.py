from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from repo_agent.github.git_runner import GitError
from repo_agent.repair.patch_policy import (
    MAX_CHANGED_LINES,
    MAX_FILES,
    PatchVerdict,
    assess_patch,
)
from repo_agent.repair.workspace import FixWorkspace, PatchApplyError

FAKE_KEY = "sk-" + "ant-" + "api03-" + "Mn4Op5Qr" * 4


def _diff(path: str = "app.py", old: str = "x = 1", new: str = "x = 2") -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n+++ b/{path}\n"
        f"@@ -1 +1 @@\n-{old}\n+{new}\n"
    )


def test_a_plain_small_patch_is_accepted() -> None:
    result = assess_patch(_diff())

    assert result.verdict is PatchVerdict.ACCEPTED and result.applicable
    assert result.files == ("app.py",) and result.changed_lines == 2


@pytest.mark.parametrize(
    "path",
    [
        "../outside.py",
        "/etc/passwd",
        "C:/Windows/x.py",
        "a\\b.py",
        ".git/config",
        ".github/workflows/ci.yml",
        "scripts/hooks/pre-commit",
        ".env",
        ".env.local",
        "deploy/key.pem",
        "a/../b.py",
    ],
)
def test_unsafe_or_protected_paths_are_rejected(path: str) -> None:
    result = assess_patch(_diff(path))

    assert result.verdict is PatchVerdict.REJECTED and not result.applicable


@pytest.mark.parametrize(
    "path",
    [
        "migrations/versions/0003_x.py",
        "pyproject.toml",
        "requirements.txt",
        "Dockerfile",
        "docker-compose.yml",
        "src/app/auth/login.py",
        "src/security/crypto.py",
        "poetry.lock",
    ],
)
def test_sensitive_areas_need_human_approval(path: str) -> None:
    result = assess_patch(_diff(path))

    assert result.verdict is PatchVerdict.NEEDS_APPROVAL and result.applicable


@pytest.mark.parametrize(
    "extra",
    [
        "rename from a.py\nrename to b.py\n",
        "old mode 100644\nnew mode 100755\n",
        "GIT binary patch\nliteral 3\n",
        "Binary files a/x and b/x differ\n",
        "new file mode 120000\n",
        "similarity index 90%\n",
    ],
)
def test_binary_mode_rename_and_symlink_changes_are_rejected(extra: str) -> None:
    diff = (
        "diff --git a/a.py b/a.py\n"
        + extra
        + "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"
    )

    assert assess_patch(diff).verdict is PatchVerdict.REJECTED


def test_a_rename_by_header_mismatch_is_rejected() -> None:
    diff = "diff --git a/a.py b/b.py\n--- a/a.py\n+++ b/b.py\n@@ -1 +1 @@\n-x\n+y\n"

    assert assess_patch(diff).verdict is PatchVerdict.REJECTED


def test_deleting_a_file_needs_approval() -> None:
    diff = (
        "diff --git a/old.py b/old.py\ndeleted file mode 100644\n"
        "--- a/old.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
    )

    assert assess_patch(diff).verdict is PatchVerdict.NEEDS_APPROVAL


def test_a_patch_adding_a_credential_is_rejected_without_quoting_it() -> None:
    result = assess_patch(_diff(new=f'KEY = "{FAKE_KEY}"'))

    assert result.verdict is PatchVerdict.REJECTED
    assert FAKE_KEY not in result.model_dump_json()


def test_size_limits() -> None:
    many_files = "".join(_diff(f"f{n}.py") for n in range(MAX_FILES + 1))
    many_lines = _diff().replace("+x = 2\n", "+x\n" * (MAX_CHANGED_LINES + 1))

    assert assess_patch(many_files).verdict is PatchVerdict.REJECTED
    assert assess_patch(many_lines).verdict is PatchVerdict.REJECTED
    assert assess_patch("").verdict is PatchVerdict.REJECTED
    assert assess_patch("not a diff at all\n").verdict is PatchVerdict.REJECTED
    assert assess_patch(_diff() + "\0").verdict is PatchVerdict.REJECTED


def test_reasons_never_quote_patch_content() -> None:
    result = assess_patch(_diff("../SECRET_PATH_MARKER.py"))

    assert "SECRET_PATH_MARKER" not in result.model_dump_json()


# --- git workspace (real git) --------------------------------------------------------

pytestmark_git = pytest.mark.skipif(shutil.which("git") is None, reason="git missing")


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    # Bytes, not write_text: text mode would write CRLF on Windows.
    (root / "app.py").write_bytes(b"x = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def workspace(repo: Path) -> FixWorkspace:
    return FixWorkspace(repo, "Dev Person", "dev@example.invalid")


@pytestmark_git
def test_fix_lands_on_an_agent_branch_and_not_on_main(
    repo: Path, workspace: FixWorkspace
) -> None:
    base = workspace.head_sha()

    branch = workspace.create_branch("t1")
    workspace.apply(_diff())
    sha = workspace.commit("Fix x")

    assert branch == "agent/fix-t1-1" and workspace.current_branch() == branch
    assert (repo / "app.py").read_text() == "x = 2\n"
    assert _git(repo, "rev-parse", "main") == base  # main untouched
    assert sha != base and workspace.changed_files(base) == ["app.py"]
    assert (
        _git(repo, "log", "-1", "--format=%an <%ae>")
        == "Dev Person <dev@example.invalid>"
    )


@pytestmark_git
def test_a_patch_that_does_not_apply_is_refused_and_changes_nothing(
    repo: Path, workspace: FixWorkspace
) -> None:
    workspace.create_branch("t1")

    with pytest.raises(PatchApplyError) as caught:
        workspace.apply(_diff(old="x = 999"))

    assert (repo / "app.py").read_text() == "x = 1\n"
    assert "x = 999" not in str(caught.value)


@pytestmark_git
def test_discard_restores_a_clean_tree(repo: Path, workspace: FixWorkspace) -> None:
    workspace.create_branch("t1")
    workspace.apply(_diff())
    (repo / "junk.txt").write_text("junk")

    workspace.discard_changes()

    assert (repo / "app.py").read_text() == "x = 1\n"
    assert not (repo / "junk.txt").exists()


@pytestmark_git
def test_only_files_in_the_diff_are_committed(
    repo: Path, workspace: FixWorkspace
) -> None:
    workspace.create_branch("t1")
    (repo / "stray.txt").write_text("not part of the fix")
    workspace.apply(_diff())
    base = _git(repo, "rev-parse", "main")

    workspace.commit("Fix x")

    assert workspace.changed_files(base) == ["app.py"]


@pytestmark_git
def test_commit_refuses_attribution_trailers_and_protected_branches(
    repo: Path, workspace: FixWorkspace
) -> None:
    with pytest.raises(ValueError):
        workspace.commit("Fix")  # on main
    workspace.create_branch("t1")
    workspace.apply(_diff())
    for bad in (
        "Fix\n\nCo-Authored-By: A <a@b.c>",
        "Fix\n\nGenerated with tool",
        "",
        "x" * 3000,
    ):
        with pytest.raises(ValueError):
            workspace.commit(bad)


@pytestmark_git
def test_repository_hooks_never_run(repo: Path, workspace: FixWorkspace) -> None:
    marker = repo.parent / "hook-ran"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\nexit 1\n")
    hook.chmod(0o755)
    workspace.create_branch("t1")
    workspace.apply(_diff())

    workspace.commit("Fix x")

    assert not marker.exists()


@pytest.mark.parametrize("thread", ["bad id", "../x", "", "a" * 200])
def test_branch_names_are_validated(
    repo: Path, workspace: FixWorkspace, thread: str
) -> None:
    with pytest.raises(ValueError):
        workspace.create_branch(thread)


def test_identity_is_validated(repo: Path) -> None:
    for name, email in (
        ("", "a@b.co"),
        ("A", "not-an-email"),
        ("A\nB", "a@b.co"),
        ("A", "a@b.co>"),
    ):
        with pytest.raises(ValueError):
            FixWorkspace(repo, name, email)
    with pytest.raises(ValueError):
        FixWorkspace(repo / "missing", "A", "a@b.co")


@pytestmark_git
def test_git_failure_is_a_generic_error(repo: Path, workspace: FixWorkspace) -> None:
    workspace.create_branch("t1")

    with pytest.raises(GitError):
        workspace.create_branch("t1")  # branch already exists
