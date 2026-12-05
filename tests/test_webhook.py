from __future__ import annotations

import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from repo_agent.api.app import create_app
from repo_agent.config import Settings
from repo_agent.github.webhook import MAX_WEBHOOK_BYTES, verify_signature
from repo_agent.persistence.sqlite_checkpoints import SQLiteCheckpointStore
from repo_agent.persistence.webhook_deliveries import DeliveryLog

SECRET = "whsec_TEST_SECRET_value"
PATH = "/api/v1/webhooks/github"


def _sign(body: bytes, secret: str = SECRET) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _payload() -> bytes:
    return json.dumps({"action": "opened", "issue": {"number": 7}}).encode()


def _client(
    tmp_path: Path, secret: str | None = SECRET
) -> tuple[TestClient, DeliveryLog]:
    db = tmp_path / "agent.db"
    settings = Settings(
        database_path=db,
        github_webhook_secret=None if secret is None else SecretStr(secret),
    )
    deliveries = DeliveryLog(db)
    store = SQLiteCheckpointStore(db)
    return TestClient(
        create_app(settings=settings, store=store, deliveries=deliveries)
    ), deliveries


def _headers(
    delivery: str = "d-0001",
    event: str = "issues",
    signature: str | None = None,
    body: bytes = b"",
) -> dict[str, str]:
    return {
        "X-GitHub-Delivery": delivery,
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": signature if signature is not None else _sign(body),
        "Content-Type": "application/json",
    }


# ----- signature verification ----------------------------------------------


def test_valid_signature_is_accepted() -> None:
    body = _payload()
    assert verify_signature(SecretStr(SECRET), body, _sign(body))


def test_signature_from_wrong_secret_is_rejected() -> None:
    body = _payload()
    assert not verify_signature(SecretStr(SECRET), body, _sign(body, "other"))


def test_tampered_body_is_rejected() -> None:
    body = _payload()
    assert not verify_signature(SecretStr(SECRET), body + b" ", _sign(body))


@pytest.mark.parametrize(
    "header",
    [None, "", "sha1=" + "a" * 40, "sha256=", "sha256=zz", "sha256=é", "garbage"],
)
def test_malformed_or_missing_signature_header_is_rejected_without_raising(
    header: str | None,
) -> None:
    assert not verify_signature(SecretStr(SECRET), _payload(), header)


# ----- endpoint ------------------------------------------------------------


def test_unconfigured_secret_fails_closed(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, secret=None)
    body = _payload()
    response = client.post(PATH, content=body, headers=_headers(body=body))
    assert response.status_code == 503


def test_empty_secret_fails_closed(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, secret="")
    body = _payload()
    # Signature computed with the empty key must still not be accepted.
    response = client.post(
        PATH, content=body, headers=_headers(signature=_sign(body, ""))
    )
    assert response.status_code == 503


def test_bad_signature_is_401_and_records_nothing(tmp_path: Path) -> None:
    client, log = _client(tmp_path)
    body = _payload()
    response = client.post(
        PATH, content=body, headers=_headers(signature=_sign(body, "wrong"))
    )
    assert response.status_code == 401
    assert log.record("d-0001", "issues") is True  # still unrecorded before this check


def test_valid_delivery_is_accepted_and_recorded(tmp_path: Path) -> None:
    client, log = _client(tmp_path)
    body = _payload()
    response = client.post(PATH, content=body, headers=_headers(body=body))

    assert response.status_code == 202
    assert response.json() == {"status": "accepted"}
    assert log.record("d-0001", "issues") is False  # already recorded by the endpoint


def test_redelivery_is_reported_as_duplicate_and_stored_once(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    body = _payload()
    first = client.post(PATH, content=body, headers=_headers(body=body))
    second = client.post(PATH, content=body, headers=_headers(body=body))

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json() == {"status": "duplicate"}


def test_missing_delivery_header_is_400(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    body = _payload()
    headers = _headers(body=body)
    del headers["X-GitHub-Delivery"]
    assert client.post(PATH, content=body, headers=headers).status_code == 400


@pytest.mark.parametrize("delivery", ["../etc", "a b", "x" * 101, ""])
def test_malformed_delivery_id_is_400(tmp_path: Path, delivery: str) -> None:
    client, _ = _client(tmp_path)
    body = _payload()
    response = client.post(
        PATH, content=body, headers=_headers(delivery=delivery, body=body)
    )
    assert response.status_code == 400


@pytest.mark.parametrize("event", ["Issues", "push;drop", "", "x" * 65])
def test_malformed_event_name_is_400(tmp_path: Path, event: str) -> None:
    client, _ = _client(tmp_path)
    body = _payload()
    response = client.post(PATH, content=body, headers=_headers(event=event, body=body))
    assert response.status_code == 400


def test_oversized_declared_payload_is_413_before_reading(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    body = b"x" * (MAX_WEBHOOK_BYTES + 1)
    response = client.post(PATH, content=body, headers=_headers(signature="sha256=00"))
    assert response.status_code == 413


def test_oversized_streamed_payload_is_413(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)

    def chunks():  # type: ignore[no-untyped-def]
        yield b"x" * (MAX_WEBHOOK_BYTES + 1)

    response = client.post(
        PATH,
        content=chunks(),
        headers={"X-GitHub-Delivery": "d", "X-GitHub-Event": "ping"},
    )
    assert response.status_code == 413


def test_error_responses_do_not_echo_secret_or_body(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    body = b"SENSITIVE-PAYLOAD-MARKER"
    response = client.post(
        PATH, content=body, headers=_headers(signature=_sign(body, "wrong"))
    )
    text = response.text
    assert response.status_code == 401
    assert SECRET not in text
    assert "SENSITIVE-PAYLOAD-MARKER" not in text


# ----- delivery log --------------------------------------------------------


def test_dedup_survives_reopening_the_database(tmp_path: Path) -> None:
    db = tmp_path / "agent.db"
    assert DeliveryLog(db).record("d-42", "push") is True
    assert DeliveryLog(db).record("d-42", "push") is False


def test_concurrent_duplicates_are_recorded_exactly_once(tmp_path: Path) -> None:
    log = DeliveryLog(tmp_path / "agent.db")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: log.record("d-race", "push"), range(32)))
    assert results.count(True) == 1
    assert results.count(False) == 31


def test_payload_content_is_not_stored(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    body = b'{"marker": "PAYLOAD-SHOULD-NOT-PERSIST"}'
    client.post(PATH, content=body, headers=_headers(body=body))
    # WAL mode may keep recent writes in -wal/-shm, so scan every file in the directory.
    for path in tmp_path.iterdir():
        if path.is_file():
            assert b"PAYLOAD-SHOULD-NOT-PERSIST" not in path.read_bytes(), path.name
