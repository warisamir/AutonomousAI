from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from repo_agent.config import Settings
from repo_agent.github import (
    AppCredentials,
    GitHubAuthError,
    GitHubConfigError,
    InstallationTokenProvider,
    build_app_jwt,
    load_app_credentials,
)

NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
BASE = "https://api.github.com"


@pytest.fixture(scope="module")
def rsa_pem() -> tuple[str, str]:
    """Return (private PEM, public PEM) for a throwaway RSA key."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = (
        key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private, public


@pytest.fixture
def credentials(rsa_pem: tuple[str, str]) -> AppCredentials:
    from pydantic import SecretStr

    return AppCredentials(app_id="12345", private_key=SecretStr(rsa_pem[0]))


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


def _token_response(token: str, expires_at: datetime) -> httpx.Response:
    body = {"token": token, "expires_at": expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")}
    return httpx.Response(201, json=body)


def _provider(
    credentials: AppCredentials,
    handler: Callable[[httpx.Request], httpx.Response],
    clock: FakeClock,
) -> InstallationTokenProvider:
    return InstallationTokenProvider(
        credentials,
        installation_id=99,
        base_url=BASE,
        clock=clock,
        transport=httpx.MockTransport(handler),
    )


def test_app_jwt_is_rs256_signed_with_bounded_lifetime(
    credentials: AppCredentials, rsa_pem: tuple[str, str]
) -> None:
    token = build_app_jwt(credentials, NOW)
    header = jwt.get_unverified_header(token)
    claims = jwt.decode(
        token,
        rsa_pem[1],
        algorithms=["RS256"],
        options={"verify_iat": False, "verify_exp": False},
    )

    assert header["alg"] == "RS256"
    assert claims["iss"] == "12345"
    assert claims["iat"] == int((NOW - timedelta(seconds=60)).timestamp())
    # Total window (back-dating plus lifetime) stays within GitHub's 10-minute limit.
    assert claims["exp"] - claims["iat"] <= 600


def test_token_is_requested_with_app_jwt_and_least_privilege(
    credentials: AppCredentials, rsa_pem: tuple[str, str]
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _token_response("ghs_example", NOW + timedelta(hours=1))

    provider = _provider(credentials, handler, FakeClock(NOW))
    provider.get_token()

    request = seen[0]
    assert request.method == "POST"
    assert request.url.path == "/app/installations/99/access_tokens"
    auth = request.headers["Authorization"]
    assert auth.startswith("Bearer ")
    jwt.decode(
        auth.removeprefix("Bearer "),
        rsa_pem[1],
        algorithms=["RS256"],
        options={"verify_iat": False, "verify_exp": False},
    )
    permissions = json.loads(request.content)["permissions"]
    assert permissions == {"metadata": "read", "contents": "read", "issues": "read"}


def test_token_is_cached_until_near_expiry(credentials: AppCredentials) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _token_response(f"ghs_{calls}", NOW + timedelta(hours=1))

    clock = FakeClock(NOW)
    provider = _provider(credentials, handler, clock)

    assert provider.get_token().get_secret_value() == "ghs_1"
    clock.now = NOW + timedelta(minutes=30)
    assert provider.get_token().get_secret_value() == "ghs_1"
    assert calls == 1


def test_token_is_refreshed_inside_the_margin(credentials: AppCredentials) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _token_response(f"ghs_{calls}", NOW + timedelta(hours=1))

    clock = FakeClock(NOW)
    provider = _provider(credentials, handler, clock)
    provider.get_token()

    # Within the 5-minute refresh margin of expiry, a new token is fetched.
    clock.now = NOW + timedelta(minutes=56)
    assert provider.get_token().get_secret_value() == "ghs_2"
    assert calls == 2


def test_http_error_message_does_not_echo_response_body(
    credentials: AppCredentials,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "SECRET-BODY-TEXT"})

    provider = _provider(credentials, handler, FakeClock(NOW))
    with pytest.raises(GitHubAuthError, match="HTTP 401") as exc_info:
        provider.get_token()
    assert "SECRET-BODY-TEXT" not in str(exc_info.value)


def test_malformed_token_response_is_rejected(credentials: AppCredentials) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"unexpected": True})

    provider = _provider(credentials, handler, FakeClock(NOW))
    with pytest.raises(GitHubAuthError, match="unexpected installation token response"):
        provider.get_token()


def test_network_failure_is_wrapped_without_detail(credentials: AppCredentials) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom at 10.0.0.5")

    provider = _provider(credentials, handler, FakeClock(NOW))
    with pytest.raises(GitHubAuthError, match="ConnectError") as exc_info:
        provider.get_token()
    assert "10.0.0.5" not in str(exc_info.value)


def test_secrets_are_masked_in_reprs(
    credentials: AppCredentials, rsa_pem: tuple[str, str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _token_response("ghs_visible_never", NOW + timedelta(hours=1))

    provider = _provider(credentials, handler, FakeClock(NOW))
    token = provider.get_token()

    text = repr(credentials) + repr(token) + str(token)
    assert "ghs_visible_never" not in text
    assert "BEGIN" not in repr(credentials)
    assert "12345" in repr(credentials)  # the App ID is not secret


def test_non_https_base_url_is_rejected(credentials: AppCredentials) -> None:
    with pytest.raises(ValueError, match="https"):
        InstallationTokenProvider(credentials, 99, base_url="http://api.example.test")


def test_settings_reject_non_https_github_url() -> None:
    with pytest.raises(ValueError, match="https"):
        Settings(github_api_base_url="http://insecure.example.test")


def test_missing_app_configuration_fails_with_clear_message() -> None:
    with pytest.raises(GitHubConfigError, match="REPO_AGENT_GITHUB_APP_ID"):
        load_app_credentials(None, None)


def test_non_numeric_app_id_is_rejected(tmp_path: Path) -> None:
    key = tmp_path / "key.pem"
    key.write_text("unused", encoding="utf-8")
    with pytest.raises(GitHubConfigError, match="numeric"):
        load_app_credentials("abc", key)


def test_missing_key_file_reports_name_only(tmp_path: Path) -> None:
    missing = tmp_path / "gone.pem"
    with pytest.raises(GitHubConfigError, match="gone.pem") as exc_info:
        load_app_credentials("123", missing)
    assert str(tmp_path) not in str(exc_info.value)


def test_invalid_pem_is_reported_generically(tmp_path: Path) -> None:
    key = tmp_path / "bad.pem"
    key.write_text(
        # Assembled at runtime so the secret scanner sees no key block in source.
        "-----BEGIN " + "PRIVATE KEY-----\nnot-a-key\n-----END " + "PRIVATE KEY-----\n",
        encoding="utf-8",
    )
    creds = load_app_credentials("123", key)
    with pytest.raises(GitHubConfigError, match="not a valid RSA PEM key"):
        build_app_jwt(creds, NOW)


def test_load_credentials_reads_key_file(
    tmp_path: Path, rsa_pem: tuple[str, str]
) -> None:
    key = tmp_path / "app.pem"
    key.write_text(rsa_pem[0], encoding="utf-8")
    creds = load_app_credentials("777", key)
    assert creds.app_id == "777"
    assert creds.private_key.get_secret_value() == rsa_pem[0]


def test_invalid_installation_id_is_rejected(credentials: AppCredentials) -> None:
    with pytest.raises(GitHubConfigError, match="installation id"):
        InstallationTokenProvider(credentials, 0)
