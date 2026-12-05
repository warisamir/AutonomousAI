"""Read-only GitHub REST client: branches, branch commit SHAs, and issues.

Safety properties:
- Every request uses a token fetched from a ``TokenSource`` and is sent only to
  the configured API host. Pagination links are followed only when they point
  to that same host, so the token never leaves it.
- Pagination is capped. Hitting the cap is an error, never a silently
  truncated result.
- Issue and branch text is returned as data. Nothing in it is interpreted as an
  instruction.
- Errors carry the HTTP status and never the response body.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from urllib.parse import quote, urljoin

import httpx
from pydantic import BaseModel, ConfigDict, Field

from repo_agent.domain.identifiers import (
    COMMIT_SHA_PATTERN,
    is_valid_git_ref,
    parse_full_name,
)
from repo_agent.github.auth import TokenSource
from repo_agent.github.http import DEFAULT_API_BASE_URL, build_api_client

DEFAULT_MAX_PAGES = 20
PER_PAGE = 100


class GitHubAPIError(RuntimeError):
    """A GitHub API request failed. The message never contains response bodies."""


class BranchInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    commit_sha: str = Field(pattern=COMMIT_SHA_PATTERN)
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
        base_url: str = DEFAULT_API_BASE_URL,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        self._tokens = token_source
        self._api_root = build_api_client(
            base_url, timeout=timeout, transport=transport
        )
        self._base = base_url.rstrip("/") + "/"
        self._max_pages = max_pages

    def close(self) -> None:
        self._api_root.close()

    # ----- public API -------------------------------------------------------

    def list_branches(self, full_name: str) -> tuple[BranchInfo, ...]:
        owner, repo = parse_full_name(full_name)
        items = self._get_all_pages(
            f"repos/{owner}/{repo}/branches", params={"per_page": PER_PAGE}
        )
        return tuple(_branch_from_json(item) for item in items)

    def get_branch_sha(self, full_name: str, branch: str) -> str:
        owner, repo = parse_full_name(full_name)
        if not is_valid_git_ref(branch):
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

    def _get_json(self, path: str) -> dict[str, Any]:
        response = self._request(urljoin(self._base, path), params=None)
        response_json = response.json()
        if not isinstance(response_json, dict):
            raise GitHubAPIError("unexpected response shape")
        return response_json

    def _get_all_pages(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Follow ``Link: rel=next`` up to ``max_pages``; error rather than truncate."""
        next_url: str | None = urljoin(self._base, path)
        query: dict[str, Any] | None = params  # follow-up links carry their own query
        results: list[dict[str, Any]] = []
        for _ in range(self._max_pages):
            if next_url is None:
                return results
            response = self._request(next_url, params=query)
            page = response.json()
            if not isinstance(page, list):
                raise GitHubAPIError("unexpected response shape")
            results.extend(item for item in page if isinstance(item, dict))
            query = None
            next_url = self._next_page_url(response)
        if next_url is not None:
            raise GitHubAPIError(
                f"more than {self._max_pages} pages; result would be truncated"
            )
        return results

    def _next_page_url(self, response: httpx.Response) -> str | None:
        url = response.links.get("next", {}).get("url")
        if url is not None and not url.startswith(self._base):
            raise GitHubAPIError("pagination link points outside the API host")
        return url

    def _request(self, url: str, params: dict[str, Any] | None) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {self._tokens.get_token().get_secret_value()}"
        }
        try:
            response = self._api_root.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise GitHubAPIError(f"request failed: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise GitHubAPIError(f"GitHub returned HTTP {response.status_code}")
        return response


def _branch_from_json(item: dict[str, Any]) -> BranchInfo:
    return BranchInfo(
        name=str(item["name"]),
        commit_sha=str(item["commit"]["sha"]),
        protected=bool(item.get("protected", False)),
    )


def _issue_from_json(response_json: dict[str, Any]) -> IssueInfo:
    try:
        author = response_json.get("user")
        body = response_json.get("body")
        return IssueInfo(
            number=int(response_json["number"]),
            title=str(response_json["title"]),
            body=None if body is None else str(body),
            state=str(response_json["state"]),
            author_login=author.get("login") if isinstance(author, dict) else None,
            labels=tuple(
                str(label["name"])
                for label in response_json.get("labels", [])
                if isinstance(label, dict)
            ),
            created_at=datetime.fromisoformat(str(response_json["created_at"])),
            updated_at=datetime.fromisoformat(str(response_json["updated_at"])),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise GitHubAPIError(
            f"unexpected issue payload ({type(exc).__name__})"
        ) from None
