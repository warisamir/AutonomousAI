"""GitHub integration: App authentication and (later) clone, branch, and issue access."""

from repo_agent.github.auth import (
    AppCredentials,
    GitHubAuthError,
    GitHubConfigError,
    InstallationToken,
    InstallationTokenProvider,
    TokenSource,
    build_app_jwt,
    load_app_credentials,
)
from repo_agent.github.clone import (
    CloneError,
    CloneResult,
    clone_and_checkpoint,
    clone_repository,
)

__all__ = [
    "AppCredentials",
    "CloneError",
    "CloneResult",
    "GitHubAuthError",
    "GitHubConfigError",
    "InstallationToken",
    "InstallationTokenProvider",
    "TokenSource",
    "build_app_jwt",
    "clone_and_checkpoint",
    "clone_repository",
    "load_app_credentials",
]
