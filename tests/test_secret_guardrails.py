"""Guardrails that keep API keys and other credentials out of every sink."""

from __future__ import annotations

import importlib.util
import json
import logging
import shutil
import subprocess
from pathlib import Path

import pydantic
import pytest
from fastapi.testclient import TestClient

from repo_agent.api.app import create_app
from repo_agent.config import Settings
from repo_agent.process import base_env
from repo_agent.security.secrets import find_secrets, install_log_redaction, redact

ROOT = Path(__file__).resolve().parent.parent

# Built at runtime so no key-shaped literal exists in the repository.
FAKE_ANTHROPIC = "sk-" + "ant-" + "api03-" + "A1b2C3d4" * 4
FAKE_GITHUB = "gh" + "p_" + "a1B2c3D4" * 5
FAKE_AWS = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
FAKE_PEM = "-----BEGIN " + "PRIVATE KEY-----\nMIIabc\n-----END " + "PRIVATE KEY-----"


# --- detection and redaction ---------------------------------------------------


@pytest.mark.parametrize(
    ("token", "kind"),
    [
        (FAKE_ANTHROPIC, "anthropic-api-key"),
        (FAKE_GITHUB, "github-token"),
        (FAKE_AWS, "aws-access-key-id"),
        (FAKE_PEM, "private-key-block"),
    ],
)
def test_detects_and_redacts_each_kind(token: str, kind: str) -> None:
    text = f"before {token} after"

    assert [hit.kind for hit in find_secrets(text)] == [kind]
    cleaned = redact(text)
    assert token not in cleaned
    assert cleaned == f"before [REDACTED:{kind}] after"


def test_hits_never_contain_the_value() -> None:
    hit = find_secrets(FAKE_ANTHROPIC)[0]

    assert FAKE_ANTHROPIC not in repr(hit)


@pytest.mark.parametrize(
    "text",
    [
        "sk-learn is a library",
        "ask-anthropic docs",
        "task-ant-colony",
        "ghp_ is a prefix",
        "def f(): return 'AKIA'",
        "plain prose with no secrets at all",
    ],
)
def test_ordinary_text_is_not_flagged(text: str) -> None:
    assert find_secrets(text) == []
    assert redact(text) == text


def test_multiple_secrets_in_one_text() -> None:
    cleaned = redact(f"{FAKE_ANTHROPIC} and {FAKE_GITHUB}")

    assert "sk-" + "ant" not in cleaned
    assert cleaned.count("[REDACTED:") == 2


# --- settings never reveal the key -------------------------------------------


def test_key_is_masked_in_repr_str_and_dumps() -> None:
    settings = Settings(anthropic_api_key=FAKE_ANTHROPIC)  # type: ignore[arg-type]

    for rendered in (
        repr(settings),
        str(settings),
        settings.model_dump_json(),
        json.dumps(settings.model_dump(mode="json")),
    ):
        assert FAKE_ANTHROPIC not in rendered
    assert settings.anthropic_api_key is not None
    assert settings.anthropic_api_key.get_secret_value() == FAKE_ANTHROPIC


def test_loads_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPO_AGENT_ANTHROPIC_API_KEY", FAKE_ANTHROPIC)

    settings = Settings()

    assert settings.anthropic_api_key is not None
    assert settings.anthropic_api_key.get_secret_value() == FAKE_ANTHROPIC


def test_empty_value_means_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPO_AGENT_ANTHROPIC_API_KEY", "")

    assert Settings().anthropic_api_key is None


@pytest.mark.parametrize("bad", ["not-a-key", "sk-ant-has space inside-it-xxxx"])
def test_malformed_key_is_rejected_without_echoing_it(bad: str) -> None:
    with pytest.raises(pydantic.ValidationError) as caught:
        Settings(anthropic_api_key=bad)  # type: ignore[arg-type]

    assert bad not in str(caught.value)
    assert bad not in repr(caught.value)


def test_key_is_not_passed_to_subprocesses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPO_AGENT_ANTHROPIC_API_KEY", FAKE_ANTHROPIC)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_ANTHROPIC)

    assert FAKE_ANTHROPIC not in "".join(base_env().values())


# --- logs and API surface ----------------------------------------------------------


def test_logs_are_redacted(caplog: pytest.LogCaptureFixture) -> None:
    install_log_redaction()
    logger = logging.getLogger("guardrail-test")

    with caplog.at_level(logging.INFO):
        logger.info("calling provider with %s", FAKE_ANTHROPIC)
        logger.info(f"token {FAKE_GITHUB}")

    assert FAKE_ANTHROPIC not in caplog.text
    assert FAKE_GITHUB not in caplog.text
    assert "[REDACTED:anthropic-api-key]" in caplog.text


def test_api_responses_never_contain_the_key(tmp_path: Path) -> None:
    settings = Settings(
        database_path=tmp_path / "agent.db",
        anthropic_api_key=FAKE_ANTHROPIC,  # type: ignore[arg-type]
    )
    client = TestClient(create_app(settings=settings))

    for path in ("/health", "/openapi.json", "/api/v1/analyses/x/timeline", "/docs"):
        response = client.get(path)
        assert FAKE_ANTHROPIC not in response.text


# --- repository hygiene ------------------------------------------------------------


def _load_scanner() -> object:
    spec = importlib.util.spec_from_file_location(
        "check_secrets", ROOT / "scripts" / "check_secrets.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("name", "blocked"),
    [
        (".env", True),
        (".env.local", True),
        ("deploy/.env.production", True),
        ("github-app.pem", True),
        ("id.key", True),
        (".env.example", False),
        ("src/app.py", False),
    ],
)
def test_forbidden_file_names(name: str, blocked: bool) -> None:
    scanner = _load_scanner()

    assert scanner.forbidden_name(name) is blocked  # type: ignore[attr-defined]


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_no_secrets_in_tracked_or_unignored_files() -> None:
    result = subprocess.run(
        ["python", "scripts/check_secrets.py", "--all"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_real_env_file_is_git_ignored() -> None:
    for name in (".env", ".env.local", "key.pem"):
        result = subprocess.run(
            ["git", "check-ignore", "-q", name], cwd=ROOT, check=False
        )
        assert result.returncode == 0, f"{name} is not ignored"


def test_example_env_has_no_value_for_the_key() -> None:
    lines = (ROOT / ".env.example").read_text().splitlines()

    assert "REPO_AGENT_ANTHROPIC_API_KEY=" in lines
