"""Git operations for one fix attempt on a local clone.

Every fix lives on its own ``agent/fix-<thread>-<n>`` branch, so the default
branch is never touched. A proposed diff is applied with ``--index`` so exactly
the files in the diff, and nothing else, are staged. Hooks that a repository
might carry are disabled for every command: repository content is untrusted.
Nothing here talks to the network.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from repo_agent.domain.identifiers import is_valid_thread_id
from repo_agent.github.git_runner import GitError, build_git_env, run_git

MAX_COMMIT_MESSAGE_CHARS = 2000
_PROTECTED_BRANCHES = frozenset({"main", "master", "develop", "trunk", "HEAD"})
_ATTRIBUTION = re.compile(
    r"^(co-authored-by:|generated with)", re.IGNORECASE | re.MULTILINE
)
_SAFE_CONFIG = ("-c", f"core.hooksPath={os.devnull}", "-c", "commit.gpgsign=false")


class PatchApplyError(RuntimeError):
    """The patch did not apply cleanly. Messages never include git's output."""


class FixWorkspace:
    def __init__(self, repo: Path, author_name: str, author_email: str) -> None:
        if not repo.is_dir():
            raise ValueError("repository path is not a directory")
        if (
            not author_name.strip()
            or "\n" in author_name
            or not _valid_email(author_email)
        ):
            raise ValueError("a valid commit author name and email are required")
        self._repo = repo
        self._identity = (
            "-c",
            f"user.name={author_name}",
            "-c",
            f"user.email={author_email}",
        )

    def _git(self, *args: str) -> str:
        done = run_git(
            [*_SAFE_CONFIG, *self._identity, *args],
            cwd=self._repo,
            env=build_git_env(None, "file"),
        )
        if done.returncode != 0:
            raise GitError(f"git {args[0]} failed")
        return done.stdout.strip()

    def head_sha(self) -> str:
        return self._git("rev-parse", "HEAD")

    def current_branch(self) -> str:
        return self._git("rev-parse", "--abbrev-ref", "HEAD")

    def create_branch(self, thread_id: str, attempt: int = 1) -> str:
        """Create and switch to ``agent/fix-<thread>-<attempt>`` from HEAD."""
        if not is_valid_thread_id(thread_id) or not 1 <= attempt <= 99:
            raise ValueError("invalid thread id or attempt number")
        name = f"agent/fix-{thread_id}-{attempt}"
        if name in _PROTECTED_BRANCHES:
            raise ValueError("refusing to use a protected branch name")
        self._git("switch", "-c", name)
        return name

    def apply(self, diff: str) -> None:
        """Apply ``diff`` to the index and working tree, or raise ``PatchApplyError``."""
        with tempfile.TemporaryDirectory(prefix="repo-agent-patch-") as scratch:
            patch_file = Path(scratch) / "fix.patch"
            patch_file.write_text(diff, encoding="utf-8", newline="\n")
            try:
                self._git("apply", "--check", "--whitespace=nowarn", str(patch_file))
                self._git("apply", "--index", "--whitespace=nowarn", str(patch_file))
            except GitError:
                raise PatchApplyError("patch does not apply cleanly") from None

    def commit(self, message: str) -> str:
        """Commit what is staged and return the new commit SHA."""
        if not message.strip() or len(message) > MAX_COMMIT_MESSAGE_CHARS:
            raise ValueError("commit message is empty or too long")
        if _ATTRIBUTION.search(message):
            raise ValueError("commit messages may not carry attribution trailers")
        if self.current_branch() in _PROTECTED_BRANCHES:
            raise ValueError("refusing to commit on a protected branch")
        self._git("commit", "-q", "-m", message)
        return self.head_sha()

    def discard_changes(self) -> None:
        """Drop uncommitted changes from a failed attempt."""
        self._git("reset", "--hard", "-q", "HEAD")
        self._git("clean", "-fdq")

    def changed_files(self, base: str) -> list[str]:
        out = self._git("diff", "--name-only", f"{base}..HEAD")
        return [line for line in out.splitlines() if line]


def _valid_email(value: str) -> bool:
    return bool(re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", value))
