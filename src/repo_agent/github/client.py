"""Read-only GitHub REST client: branches, branch commit SHAs, and issues.

Safety properties:
- Every request uses a token fetched from a ``TokenSource`` and is sent only to
  the configured API host. Pagination links are followed only when they point
  to that same host, so the token never leaves it.
- Pagination is capped. Hitting the cap is an error, never a silently
  truncated result.
- Issue and branch text is returned as response_json. Nothing in it is interpreted as an
  instruction.
- Errors carry the HTTP status and never the response body.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from urllib.parse import quote, urljoin

import httpx
from pydantic import BaseModel, ConfigDict, Field

from repo_agent.config import require_https_url
from repo_agent.github.auth import API_VERSION, TokenSource
from repo_agent.github.clone import parse_full_name

DEFAULT_MAX_PAGES = 20
PER_PAGE = 100
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


class GitHubAPIError(RuntimeError):
    """A GitHub API request failed. The message never contains response bodies."""


class BranchInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    commit_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    protected: bool = False


class IssueInfo(BaseModel):
    """An issue (never a pull request). ``body`` is untrusted repository text."""

    model_config = ConfigDict(frozen=True)

    number: int = Field(ge=1)
    title: str
    body: str | None
    state: str
    author_login: str | None
    labels: tuple[str, ...] = ()
    created_at: datetime
    updated_at: datetime


class GitHubClient:
    def __init__(
        self,
        token_source: TokenSource,
        *,
        base_url: str = "https://api.github.com",
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        self._tokens = token_source
        self._base = require_https_url(base_url).rstrip("/") + "/"
        self._max_pages = max_pages
        self._client = httpx.Client(
            timeout=timeout,
            transport=transport,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": "repo-agent",
            },
        )

    def close(self) -> None:
        self._client.close()

    # ----- public API -------------------------------------------------------

    def list_branches(self, full_name: str) -> tuple[BranchInfo, ...]:
        owner, repo = parse_full_name(full_name)
        path = f"repos/{owner}/{repo}/branches"
        items = self._get_all_pages(path, params={"per_page": PER_PAGE})
        branches: list[BranchInfo] = []
        for raw_item in items:
            branches.append(
                BranchInfo(
                    name=str(raw_item["name"]),
                    commit_sha=str(raw_item["commit"]["sha"]),
                    protected=bool(raw_item.get("protected", False)),
                )
            )
        return tuple(branches)

    def get_branch_sha(self, full_name: str, branch: str) -> str:
        owner, repo = parse_full_name(full_name)
        if _BRANCH_RE.match(branch) is None or ".." in branch:
            raise ValueError("invalid branch name")
        encoded = quote(branch, safe="")
        response_json = self._get_json(f"repos/{owner}/{repo}/branches/{encoded}")
        return str(response_json["commit"]["sha"])

    def get_issue(self, full_name: str, number: int) -> IssueInfo:
        owner, repo = parse_full_name(full_name)
        if number < 1:
            raise ValueError("issue number must be positive")
        response_json = self._get_json(f"repos/{owner}/{repo}/issues/{number}")
        if "pull_request" in response_json:
            raise GitHubAPIError("number refers to a pull request, not an issue")
        return _issue_from_json(response_json)

    # ----- internals --------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._tokens.get_token().get_secret_value()}"
        }

    def _get_json(self, path: str) -> dict[str, Any]:
        response = self._request(urljoin(self._base, path), params=None)
        response_json = response.json()
        if not isinstance(response_json, dict):
            raise GitHubAPIError("unexpected response shape")
        return response_json

    def _get_all_pages(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        url: str | None = urljoin(self._base, path)
        query_params: dict[str, Any] | None = params
        results: list[dict[str, Any]] = []
        for _ in range(self._max_pages):
            if url is None:
                return results
            response = self._request(url, params=query_params)
            page_items = response.json()
            if not isinstance(page_items, list):
                raise GitHubAPIError("unexpected response shape")
            results.extend(
                raw_item for raw_item in page_items if isinstance(raw_item, dict)
            )
            # Follow-up pages carry their query_params inside the link itself.
            query_params = None
            url = response.links.get("next", {}).get("url")
            if url is not None and not url.startswith(self._base):
                raise GitHubAPIError("pagination link points outside the API host")
        if url is not None:
            raise GitHubAPIError(
                f"more than {self._max_pages} pages; result would be truncated"
            )
        return results

    def _request(self, url: str, params: dict[str, Any] | None) -> httpx.Response:
        try:
            response = self._client.get(url, params=params, headers=self._headers())
        except httpx.HTTPError as exc:
            raise GitHubAPIError(f"request failed: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise GitHubAPIError(f"GitHub returned HTTP {response.status_code}")
        return response


def _issue_from_json(response_json: dict[str, Any]) -> IssueInfo:
    try:
        author = response_json.get("user")
        return IssueInfo(
            number=int(response_json["number"]),
            title=str(response_json["title"]),
            body=None
            if response_json.get("body") is None
            else str(response_json["body"]),
            state=str(response_json["state"]),
            author_login=None if not isinstance(author, dict) else author.get("login"),
            labels=tuple(
                str(label_json["name"])
                for label_json in response_json.get("labels", [])
                if isinstance(label_json, dict)
            ),
            created_at=datetime.fromisoformat(str(response_json["created_at"])),
            updated_at=datetime.fromisoformat(str(response_json["updated_at"])),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise GitHubAPIError(
            f"unexpected issue payload ({type(exc).__name__})"
        ) from None
