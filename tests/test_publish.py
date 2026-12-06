from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from repo_agent.domain.stages import ExecutionStatus, WorkflowStage
from repo_agent.github.client import GitHubAPIError
from repo_agent.github.git_runner import GitError
from repo_agent.github.pull_requests import PullRequestClient, push_fix_branch
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.rca.evidence import Evidence
from repo_agent.repair.pr_body import MAX_BODY_CHARS, render_pull_request
from repo_agent.repair.publish import ApprovalRequired, PublishError, publish_fix
from repo_agent.repair.records import FixRecord

TOKEN = "ghs_" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx2"
KEY = "sk-" + "ant-" + "api03-" + "Hh5Jj6Kk" * 4
S = WorkflowStage
CHAIN = [
    S.START, S.REPOSITORY_CONNECT, S.REPOSITORY_CLONE, S.REPOSITORY_UNDERSTANDING,
    S.INDEX_CODEBASE, S.SCAN_REPOSITORY, S.FINDING_VALIDATION, S.ROOT_CAUSE_ANALYSIS,
    S.IMPACT_ANALYSIS, S.EDGE_CASE_INVESTIGATION, S.SOLUTION_FEASIBILITY,
    S.CREATE_BRANCH, S.IMPLEMENT_FIX, S.WRITE_TESTS, S.EXECUTE_UNIT_TESTS,
    S.EXECUTE_INTEGRATION_TESTS, S.EXECUTE_REGRESSION_TESTS, S.INDEPENDENT_REVIEW,
]  # fmt: skip


class Token:
    def get_token(self) -> SecretStr:
        return SecretStr(TOKEN)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class World:
    def __init__(self, tmp: Path) -> None:
        self.work = tmp / "work"
        self.work.mkdir()
        _git(self.work, "init", "-q", "-b", "main")
        (self.work / "a.py").write_bytes(b"x = 1\n")
        _git(self.work, "add", ".")
        _git(self.work, "commit", "-q", "-m", "init")
        _git(self.work, "switch", "-q", "-c", "agent/fix-t1-1")
        (self.work / "a.py").write_bytes(b"x = 2\n")
        _git(self.work, "commit", "-q", "-am", "fix")
        self.commit = _git(self.work, "rev-parse", "HEAD")
        self.remote = tmp / "remotes" / "acme" / "widget.git"
        self.remote.mkdir(parents=True)
        _git(self.remote, "init", "-q", "--bare")
        self.base_url = (tmp / "remotes").as_uri()
        self.store = SQLiteCheckpointStore(tmp / "c.db")
        self.requests: list[httpx.Request] = []
        self.status = 201
        self.client = PullRequestClient(
            Token(),
            base_url="https://api.github.com",
            transport=httpx.MockTransport(self._handle),
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 201:
            return httpx.Response(self.status, json={"message": "SECRET-BODY " + TOKEN})
        return httpx.Response(
            201, json={"number": 7, "html_url": "https://github.com/acme/widget/pull/7"}
        )

    def validated_thread(self, record: FixRecord | None = None) -> None:
        for stage in CHAIN:
            self.store.append("t1", stage, ExecutionStatus.COMPLETED)
        record = record or FixRecord(
            ready=True, finding="ruff:F401:a.py:1", cause="unused import",
            evidence=(Evidence(path="a.py", line=1),), branch="agent/fix-t1-1",
            commit=self.commit, files=("a.py",), tests_summary="2 passed",
        )  # fmt: skip
        self.store.append(
            "t1",
            S.VALIDATION_GATES,
            ExecutionStatus.COMPLETED,
            payload=record.model_dump(mode="json"),
        )

    def publish(self, approved: bool = True):  # type: ignore[no-untyped-def]
        return publish_fix(
            self.store, "t1", self.work, "acme/widget", "main", Token(), self.client,
            approved=approved, git_base_url=self.base_url, allowed_protocols="file",
        )  # fmt: skip

    def remote_branches(self) -> list[str]:
        return _git(self.remote, "branch", "--format=%(refname:short)").split()


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_without_approval_nothing_happens(world: World) -> None:
    world.validated_thread()

    with pytest.raises(ApprovalRequired):
        world.publish(approved=False)

    assert world.remote_branches() == [] and world.requests == []
    assert world.store.latest("t1").stage is S.VALIDATION_GATES  # type: ignore[union-attr]


def test_approved_fix_is_pushed_and_opened_as_a_draft(world: World) -> None:
    world.validated_thread()

    info = world.publish()

    assert info.number == 7 and info.url.endswith("/pull/7")
    assert world.remote_branches() == ["agent/fix-t1-1"]
    sent = json.loads(world.requests[0].content)
    assert (
        sent["draft"] is True
        and sent["head"] == "agent/fix-t1-1"
        and sent["base"] == "main"
    )
    assert world.requests[0].url.path == "/repos/acme/widget/pulls"
    assert world.requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert world.store.latest("t1").stage is S.COMPLETED  # type: ignore[union-attr]


def test_publishing_again_does_not_open_a_second_pull_request(world: World) -> None:
    world.validated_thread()
    first = world.publish()

    second = world.publish()

    assert second == first and len(world.requests) == 1


def test_resume_finishes_a_thread_that_stopped_after_the_pull_request(
    world: World,
) -> None:
    world.validated_thread()
    for stage in (S.PUSH_BRANCH, S.CREATE_PR):
        world.store.append("t1", stage, ExecutionStatus.IN_PROGRESS)
        payload = (
            {"number": 7, "url": "https://github.com/acme/widget/pull/7"}
            if stage is S.CREATE_PR
            else {"branch": "agent/fix-t1-1"}
        )
        world.store.append("t1", stage, ExecutionStatus.COMPLETED, payload=payload)

    info = world.publish()

    assert info.number == 7 and world.requests == []  # no second PR, no new push needed
    assert world.store.latest("t1").stage is S.COMPLETED  # type: ignore[union-attr]


def test_a_thread_that_did_not_pass_its_gates_is_refused(world: World) -> None:
    world.validated_thread(
        FixRecord(ready=False, finding="k", reasons=("tests failed",))
    )

    with pytest.raises(PublishError):
        world.publish()

    assert world.remote_branches() == [] and world.requests == []


def test_default_branches_can_never_be_published(world: World) -> None:
    record = FixRecord(ready=True, finding="k", branch="main", commit=world.commit)
    world.validated_thread(record)

    with pytest.raises(ValueError):
        world.publish()

    assert world.remote_branches() == [] and world.requests == []


def test_a_branch_changed_after_validation_is_not_published(world: World) -> None:
    world.validated_thread()
    (world.work / "a.py").write_bytes(b"x = 3\n")
    _git(world.work, "commit", "-q", "-am", "sneaky")

    with pytest.raises(PublishError):
        world.publish()

    assert world.remote_branches() == [] and world.requests == []


def test_a_thread_with_no_validation_is_refused(world: World) -> None:
    world.store.append("t1", S.START, ExecutionStatus.COMPLETED)

    with pytest.raises(PublishError):
        world.publish()


def test_api_failure_is_recorded_without_leaking_the_response(world: World) -> None:
    world.validated_thread()
    world.status = 422

    with pytest.raises(GitHubAPIError) as caught:
        world.publish()

    assert "422" in str(caught.value)
    assert "SECRET-BODY" not in str(caught.value) and TOKEN not in str(caught.value)
    last = world.store.latest("t1")
    assert (
        last is not None
        and last.stage is S.CREATE_PR
        and last.status is ExecutionStatus.FAILED
    )
    assert last.payload == {"error": "GitHubAPIError"}


def test_push_is_never_forced(world: World) -> None:
    world.validated_thread()
    world.publish()
    # Someone else moves the remote branch; a diverged push must fail, not overwrite.
    clone = world.work.parent / "other"
    _git(world.work.parent, "clone", "-q", str(world.remote), str(clone))
    _git(clone, "switch", "-q", "agent/fix-t1-1")
    (clone / "b.txt").write_text("remote work")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "remote")
    _git(clone, "push", "-q", "origin", "agent/fix-t1-1")
    _git(world.work, "reset", "-q", "--hard", "HEAD~1")
    (world.work / "a.py").write_bytes(b"x = 9\n")
    _git(world.work, "commit", "-q", "-am", "diverge")

    with pytest.raises(GitError):
        push_fix_branch(world.work, "acme/widget", "agent/fix-t1-1", Token(),
                        git_base_url=world.base_url, allowed_protocols="file")  # fmt: skip

    assert (clone / "b.txt").exists()
    assert "remote" in _git(world.remote, "log", "-1", "--format=%s", "agent/fix-t1-1")


@pytest.mark.parametrize(
    "branch", ["main", "develop", "feature/x", "agent/fix-../x", "agent/other-1"]
)
def test_only_agent_fix_branches_can_be_pushed_or_opened(
    world: World, branch: str
) -> None:
    with pytest.raises(ValueError):
        push_fix_branch(world.work, "acme/widget", branch, Token())
    with pytest.raises(ValueError):
        world.client.create_draft("acme/widget", branch, "main", "t", "b")


def test_pull_request_client_validates_responses_and_bases(world: World) -> None:
    with pytest.raises(ValueError):
        world.client.create_draft(
            "acme/widget", "agent/fix-t1-1", "agent/fix-t1-1", "t", "b"
        )
    with pytest.raises(ValueError):
        world.client.create_draft(
            "acme/widget", "agent/fix-t1-1", "bad..base", "t", "b"
        )
    with pytest.raises(ValueError):
        world.client.create_draft("../evil", "agent/fix-t1-1", "main", "t", "b")
    assert world.requests == []


def test_pr_text_is_redacted_capped_and_carries_no_attribution() -> None:
    record = FixRecord(
        ready=True, finding="ruff:F401:src/a.py:3", cause=f"leaked {KEY} " + "x" * 20000,
        evidence=tuple(Evidence(path="a.py", line=n) for n in range(1, 40)),
        branch="agent/fix-t1-1", commit="a" * 40, files=("src/a.py",), tests_summary="3 passed",
        review_concerns=("check edge",),
    )  # fmt: skip

    draft = render_pull_request(record)

    assert KEY not in draft.title + draft.body
    assert len(draft.body) <= MAX_BODY_CHARS and len(draft.title) <= 100
    assert draft.body.count("- `a.py:") == 10
    lowered = (draft.title + draft.body).lower()
    assert "co-authored-by" not in lowered and "generated with" not in lowered
    assert "claude" not in lowered and "draft" in lowered


def test_pr_text_needs_a_validated_fix() -> None:
    with pytest.raises(ValueError):
        render_pull_request(FixRecord(ready=False, finding="k"))
