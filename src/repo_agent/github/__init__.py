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

__all__ = [
    "AppCredentials",
    "GitHubAuthError",
    "GitHubConfigError",
    "InstallationToken",
    "InstallationTokenProvider",
    "TokenSource",
    "build_app_jwt",
    "load_app_credentials",
]
