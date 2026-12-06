from __future__ import annotations

import hashlib
import hmac
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from repo_agent.api.app import create_app
from repo_agent.config import Settings
from repo_agent.domain.work import WorkItem
from repo_agent.github.client import IssueInfo
from repo_agent.ingestion.events import parse_repository_list, work_from_event
from repo_agent.ingestion.worker import (
    MAX_SYMPTOM_CHARS,
    process_next,
    symptom_from_issue,
)
from repo_agent.persistence.postgres_work_queue import PostgresWorkQueue
from repo_agent.persistence.sqlite_work_queue import SQLiteWorkQueue

ALLOWED = frozenset({"acme/widget"})
SECRET = "whsec-" + "unit-test-secret-value"
KEY = "sk-" + "ant-" + "api03-" + "Ww3Xx4Yy" * 4


def _event(**override: object) -> bytes:
    payload: dict[str, object] = {
        "action": "labeled",
        "label": {"name": "agent-investigate"},
        "repository": {"full_name": "acme/widget"},
        "issue": {"number": 12, "title": "ignored here"},
    }
    payload.update(override)
    return json.dumps(payload).encode()


# --- policy ---------------------------------------------------------------------


def test_a_labelled_issue_in_an_allowed_repository_becomes_work() -> None:
    item = work_from_event("issues", _event(), ALLOWED)

    assert item == WorkItem(
        thread_id="issue-acme_widget-12", repository="acme/widget", issue_number=12
    )


@pytest.mark.parametrize(
    ("event", "body", "allowed"),
    [
        ("push", _event(), ALLOWED),
        ("issues", _event(action="opened"), ALLOWED),
        ("issues", _event(label={"name": "bug"}), ALLOWED),
        ("issues", _event(repository={"full_name": "evil/other"}), ALLOWED),
        ("issues", _event(), frozenset()),  # nothing allow-listed: nothing queued
        ("issues", _event(issue={"number": 0}), ALLOWED),
        ("issues", _event(issue={"number": True}), ALLOWED),
        ("issues", _event(issue={"number": "12"}), ALLOWED),
        ("issues", _event(issue={"number": 3, "pull_request": {"url": "x"}}), ALLOWED),
        ("issues", _event(label="agent-investigate"), ALLOWED),
        (
            "issues",
            _event(repository={"full_name": "acme/../x"}),
            frozenset({"acme/../x"}),
        ),
        ("issues", b"not json", ALLOWED),
        ("issues", b"[1, 2]", ALLOWED),
        ("issues", b"[" * 5000, ALLOWED),
    ],
)
def test_everything_else_is_ignored(
    event: str, body: bytes, allowed: frozenset[str]
) -> None:
    assert work_from_event(event, body, allowed) is None


def test_repository_matching_ignores_case_and_the_list_is_parsed() -> None:
    assert parse_repository_list(" Acme/Widget , ,b/c") == {"acme/widget", "b/c"}
    assert work_from_event(
        "issues", _event(repository={"full_name": "ACME/Widget"}), ALLOWED
    )


def test_thread_ids_are_safe_and_stable() -> None:
    item = WorkItem.for_issue("Acme/my.repo", 5)

    assert item.thread_id == "issue-acme_my_repo-5"
    assert item == WorkItem.for_issue("Acme/my.repo", 5)
    with pytest.raises(ValueError):
        WorkItem.for_issue("../etc", 1)


# --- queue (SQLite always, PostgreSQL when a test database is configured) -------------

POSTGRES_URL = os.environ.get("REPO_AGENT_TEST_POSTGRES_URL")


@pytest.fixture(params=["sqlite", "postgres"])
def queue(request: pytest.FixtureRequest, tmp_path: Path):  # type: ignore[no-untyped-def]
    if request.param == "sqlite":
        return SQLiteWorkQueue(tmp_path / "q.db")
    if not POSTGRES_URL:
        pytest.skip("REPO_AGENT_TEST_POSTGRES_URL is not set")
    return PostgresWorkQueue(POSTGRES_URL)


def _item(n: int) -> WorkItem:
    return WorkItem.for_issue(f"acme/widget{os.getpid()}", n)


def test_enqueue_is_idempotent_and_claims_follow_arrival_order(queue) -> None:  # type: ignore[no-untyped-def]
    first, second = _item(1), _item(2)

    assert queue.enqueue(first) and queue.enqueue(second)
    assert not queue.enqueue(first)
    assert queue.claim_next() == first
    assert queue.claim_next() == second
    assert queue.claim_next() is None


def test_finish_records_done_or_failed_and_never_requeues(queue) -> None:  # type: ignore[no-untyped-def]
    item = _item(30)
    queue.enqueue(item)
    claimed = queue.claim_next()
    assert claimed == item

    queue.finish(item.thread_id, "CloneError")

    assert not queue.enqueue(item)  # a failed issue is not silently retried
    assert queue.claim_next() is None


def test_concurrent_workers_never_claim_the_same_item(tmp_path: Path) -> None:
    queue = SQLiteWorkQueue(tmp_path / "q.db")
    for n in range(1, 21):
        queue.enqueue(_item(n))

    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: queue.claim_next(), range(20)))

    ids = [c.thread_id for c in claims if c is not None]
    assert len(ids) == 20 and len(set(ids)) == 20


# --- worker -----------------------------------------------------------------------


def _issue(
    state: str = "open", title: str = "Login fails", body: str | None = "500 on signup"
) -> IssueInfo:
    now = datetime.now(UTC)
    return IssueInfo(
        number=12, title=title, body=body, state=state, author_login="u",
        created_at=now, updated_at=now,
    )  # fmt: skip


def test_worker_runs_the_investigation_with_the_issue_as_the_symptom(
    tmp_path: Path,
) -> None:
    queue = SQLiteWorkQueue(tmp_path / "q.db")
    item = _item(12)
    queue.enqueue(item)
    seen: list[tuple[str, Path, str]] = []

    result = process_next(
        queue,
        lambda repo, number: _issue(),
        lambda it: tmp_path,
        lambda it, root, symptom: seen.append((it.thread_id, root, symptom)),
    )

    assert result is not None and result.ok
    assert seen == [(item.thread_id, tmp_path, "Login fails. 500 on signup")]
    assert queue.pending_count() == 0 and not queue.enqueue(item)


def test_empty_queue_does_nothing(tmp_path: Path) -> None:
    assert process_next(SQLiteWorkQueue(tmp_path / "q.db"), _fail, _fail, _fail) is None


def _fail(*args: object) -> None:
    raise AssertionError("must not be called")


def test_a_closed_issue_is_not_investigated(tmp_path: Path) -> None:
    queue = SQLiteWorkQueue(tmp_path / "q.db")
    queue.enqueue(_item(12))

    result = process_next(queue, lambda r, n: _issue("closed"), _fail, _fail)  # type: ignore[arg-type]

    assert (
        result is not None and not result.ok and result.error_type == "IssueClosedError"
    )


def test_failures_are_recorded_by_type_and_not_retried(tmp_path: Path) -> None:
    queue = SQLiteWorkQueue(tmp_path / "q.db")
    queue.enqueue(_item(12))

    def boom(*args: object) -> Path:
        raise RuntimeError("detail with " + KEY)

    result = process_next(queue, lambda r, n: _issue(), boom, _fail)  # type: ignore[arg-type]

    assert result is not None and result.error_type == "RuntimeError"
    assert KEY not in repr(result)
    assert process_next(queue, _fail, _fail, _fail) is None  # type: ignore[arg-type]


def test_symptom_is_redacted_collapsed_and_capped() -> None:
    issue = _issue(title="Bug", body=f"key {KEY}\n\n\n" + "word " * 500)

    symptom = symptom_from_issue(issue)

    assert KEY not in symptom and "\n" not in symptom
    assert len(symptom) <= MAX_SYMPTOM_CHARS
    assert symptom_from_issue(_issue(body=None)) == "Login fails."


# --- through the API ----------------------------------------------------------------


def _client(tmp_path: Path, repos: str = "acme/widget") -> TestClient:
    settings = Settings(
        _env_file=None, database_path=tmp_path / "a.db",
        github_webhook_secret=SecretStr(SECRET), ingest_repositories=repos,
    )  # fmt: skip
    return TestClient(create_app(settings))


def _post(client: TestClient, body: bytes, delivery: str, event: str = "issues"):  # type: ignore[no-untyped-def]
    signature = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    return client.post(
        "/api/v1/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "X-GitHub-Delivery": delivery,
            "X-GitHub-Event": event,
        },
    )


def test_a_signed_labelled_issue_is_queued_exactly_once(tmp_path: Path) -> None:
    client = _client(tmp_path)

    first = _post(client, _event(), "d-1")
    redelivery = _post(client, _event(), "d-1")
    relabelled = _post(client, _event(), "d-2")

    assert first.json() == {"status": "accepted"}
    assert redelivery.json() == {"status": "duplicate"}
    assert relabelled.json() == {"status": "accepted"}
    assert client.app.state.queue.pending_count() == 1  # type: ignore[attr-defined]


def test_unlisted_repositories_and_other_events_are_accepted_but_not_queued(
    tmp_path: Path,
) -> None:
    unlisted = _client(tmp_path, repos="")
    (tmp_path / "x").mkdir()
    listed = _client(tmp_path / "x", "acme/widget")

    assert _post(unlisted, _event(), "d-1").status_code == 202
    assert _post(listed, b"{}", "d-3", "ping").status_code == 202

    assert unlisted.app.state.queue.pending_count() == 0  # type: ignore[attr-defined]
    assert listed.app.state.queue.pending_count() == 0  # type: ignore[attr-defined]


def test_an_unsigned_event_queues_nothing(tmp_path: Path) -> None:
    client = _client(tmp_path)

    response = client.post(
        "/api/v1/webhooks/github", content=_event(),
        headers={"X-GitHub-Delivery": "d-9", "X-GitHub-Event": "issues"},
    )  # fmt: skip

    assert response.status_code == 401
    assert client.app.state.queue.pending_count() == 0  # type: ignore[attr-defined]
