"""Create pull requests and push fix branches. The only write path to GitHub.

Guards that hold regardless of the caller:
- only ``agent/fix-*`` branches can be pushed, and only to a branch of the same
  name, so the default branch can never be the target of a push;
- a push is never forced and never deletes anything;
- pull requests are created as drafts, and the base branch must be valid;
- the token comes from a ``TokenSource`` and is sent only to the configured API
  host (REST) or inside git's environment (push); it is never put in a URL, an
  argument, a log line or an error message.
"""

from __future__ import annotations

import os
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict

from repo_agent.domain.identifiers import is_valid_git_ref, parse_full_name
from repo_agent.github.auth import TokenSource
from repo_agent.github.client import GitHubAPIError
from repo_agent.github.git_runner import GitError, build_git_env, run_git
from repo_agent.github.http import DEFAULT_API_BASE_URL, build_api_client

FIX_BRANCH_PREFIX = "agent/fix-"
DEFAULT_GIT_BASE_URL = "https://github.com"
PUSH_TIMEOUT_NOTE = "git push failed"


class PullRequestInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    number: int
    url: str


def require_fix_branch(branch: str) -> None:
    if not branch.startswith(FIX_BRANCH_PREFIX) or not is_valid_git_ref(branch):
        raise ValueError("only agent fix branches may be published")


def push_fix_branch(
    repo: Path,
    full_name: str,
    branch: str,
    token_source: TokenSource,
    *,
    git_base_url: str = DEFAULT_GIT_BASE_URL,
    allowed_protocols: str = "https",
) -> None:
    """Push ``branch`` to ``full_name`` under the same name. Never forced."""
    require_fix_branch(branch)
    owner, name = parse_full_name(full_name)
    url = f"{git_base_url.rstrip('/')}/{owner}/{name}.git"
    done = run_git(
        [
            "-c",
            "core.hooksPath=" + os.devnull,
            "push",
            "--no-verify",  # repository hooks are untrusted; ours are disabled above
            url,
            f"refs/heads/{branch}:refs/heads/{branch}",
        ],
        cwd=repo,
        env=build_git_env(token_source.get_token(), allowed_protocols),
    )
    if done.returncode != 0:
        raise GitError(PUSH_TIMEOUT_NOTE)


class PullRequestClient:
    def __init__(
        self,
        token_source: TokenSource,
        *,
        base_url: str = DEFAULT_API_BASE_URL,
        timeout: float = 15.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._tokens = token_source
        self._http = build_api_client(base_url, timeout=timeout, transport=transport)

    def close(self) -> None:
        self._http.close()

    def create_draft(
        self, full_name: str, head: str, base: str, title: str, body: str
    ) -> PullRequestInfo:
        owner, repo = parse_full_name(full_name)
        require_fix_branch(head)
        if not is_valid_git_ref(base) or base == head:
            raise ValueError("invalid base branch")
        try:
            response = self._http.post(
                f"/repos/{owner}/{repo}/pulls",
                json={
                    "title": title,
                    "body": body,
                    "head": head,
                    "base": base,
                    "draft": True,
                },
                headers={
                    "Authorization": f"Bearer {self._tokens.get_token().get_secret_value()}"
                },
            )
        except httpx.HTTPError as exc:
            raise GitHubAPIError(f"pull request failed: {type(exc).__name__}") from None
        if response.status_code != 201:
            raise GitHubAPIError(f"pull request returned HTTP {response.status_code}")
        try:
            data = response.json()
            number = int(data["number"])
            url = str(data["html_url"])
        except (ValueError, KeyError, TypeError):
            raise GitHubAPIError("unexpected pull request response") from None
        if not url.startswith("https://"):
            raise GitHubAPIError("unexpected pull request response")
        return PullRequestInfo(number=number, url=url)
