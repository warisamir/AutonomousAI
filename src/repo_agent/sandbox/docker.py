"""Docker adapter for the ``SandboxRunner`` port.

Each command runs in a fresh container with:

- no network (``--network none``) and no image pulls (``--pull never``);
- a read-only root filesystem, a small non-executable ``/tmp``, and the
  repository mounted as a *copy* at ``/work``, so the original is never touched;
- all Linux capabilities dropped, ``no-new-privileges``, a non-root user;
- memory (swap disabled), CPU and process-count limits;
- no host environment variables (``docker run`` passes none unless asked, and
  none are asked for), so no secret can reach repository code;
- a hard wall-clock timeout that removes the container, not just the client.

Output is read through bounded buffers (a container that prints gigabytes
cannot exhaust host memory), then decoded and redacted.

If Docker or the image is missing, ``SandboxUnavailableError`` is raised.
There is no fallback to running code on the host.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import IO

from repo_agent.domain.sandbox import (
    SandboxLimits,
    SandboxResult,
    SandboxUnavailableError,
)
from repo_agent.process import base_env
from repo_agent.security.secrets import redact

SANDBOX_UID = 10001
WORKDIR = "/work"
_IMAGE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._/\-]*(:[A-Za-z0-9._\-]+)?$")
_CONTAINER_START_FAILED = 125  # docker's own error, not the command's
_CLEANUP_TIMEOUT_SECONDS = 30
_COPY_IGNORED = shutil.ignore_patterns(".git")


class _BoundedCapture(threading.Thread):
    """Drain a stream, keeping at most ``limit`` bytes and counting the rest."""

    def __init__(self, stream: IO[bytes], limit: int) -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self._limit = limit
        self.data = bytearray()
        self.truncated = False

    def run(self) -> None:
        for chunk in iter(lambda: self._stream.read(8192), b""):
            room = self._limit - len(self.data)
            if room > 0:
                self.data.extend(chunk[:room])
            if len(chunk) > max(room, 0):
                self.truncated = True  # keep draining so the container never blocks


def _decode(captured: _BoundedCapture) -> str:
    return redact(captured.data.decode("utf-8", errors="replace"))


class DockerSandbox:
    def __init__(self, image: str, docker_executable: str = "docker") -> None:
        if not _IMAGE_PATTERN.match(image):
            raise ValueError("sandbox image name is not a plain image reference")
        self._image = image
        self._docker = docker_executable

    def ensure_available(self) -> None:
        """Raise ``SandboxUnavailableError`` unless the daemon and image are usable."""
        for args in (["info"], ["image", "inspect", self._image]):
            try:
                done = subprocess.run(
                    [self._docker, *args],
                    env=base_env(),
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=_CLEANUP_TIMEOUT_SECONDS,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                raise SandboxUnavailableError("docker is not available") from None
            if done.returncode != 0:
                raise SandboxUnavailableError(
                    "docker is not running"
                    if args[0] == "info"
                    else "sandbox image is not present locally"
                )

    def build_command(
        self,
        name: str,
        workspace_copy: Path,
        command: Sequence[str],
        limits: SandboxLimits,
    ) -> list[str]:
        """The exact ``docker run`` argument list (also used by the unit tests)."""
        memory = f"{limits.memory_mb}m"
        return [
            self._docker,
            "run",
            "--rm",
            "--name",
            name,
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            f"{SANDBOX_UID}:{SANDBOX_UID}",
            "--memory",
            memory,
            "--memory-swap",
            memory,
            "--cpus",
            str(limits.cpus),
            "--pids-limit",
            str(limits.max_processes),
            "--init",
            "--mount",
            f"type=bind,source={workspace_copy},target={WORKDIR}",
            "--workdir",
            WORKDIR,
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--env",
            "HOME=/tmp",
            self._image,
            *command,
        ]

    def run(
        self, workspace: Path, command: Sequence[str], limits: SandboxLimits
    ) -> SandboxResult:
        if not command or any("\0" in part for part in command):
            raise ValueError("command must be a non-empty argument list")
        source = workspace.resolve()
        if not source.is_dir():
            raise ValueError("workspace is not a directory")
        self.ensure_available()

        name = f"repo-agent-sbx-{uuid.uuid4().hex[:16]}"
        with tempfile.TemporaryDirectory(prefix="repo-agent-sandbox-") as scratch:
            copy = Path(scratch) / "work"
            shutil.copytree(source, copy, symlinks=True, ignore=_COPY_IGNORED)
            _make_writable_for_sandbox_user(copy)
            argv = self.build_command(name, copy, command, limits)
            return self._execute(argv, name, limits)

    def _execute(
        self, argv: list[str], name: str, limits: SandboxLimits
    ) -> SandboxResult:
        started = time.monotonic()
        try:
            process = subprocess.Popen(
                argv,
                env=base_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError:
            raise SandboxUnavailableError("docker could not be started") from None
        assert process.stdout is not None and process.stderr is not None
        out = _BoundedCapture(process.stdout, limits.max_output_bytes)
        err = _BoundedCapture(process.stderr, limits.max_output_bytes)
        out.start()
        err.start()

        timed_out = False
        try:
            exit_code: int | None = process.wait(timeout=limits.timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = None
            self._remove_container(name)  # killing the client would leave it running
            process.kill()
            process.wait(timeout=_CLEANUP_TIMEOUT_SECONDS)
        finally:
            self._remove_container(name, quiet=True)
            out.join(timeout=_CLEANUP_TIMEOUT_SECONDS)
            err.join(timeout=_CLEANUP_TIMEOUT_SECONDS)

        if exit_code == _CONTAINER_START_FAILED and not timed_out:
            raise SandboxUnavailableError("docker could not start the container")
        return SandboxResult(
            exit_code=exit_code,
            timed_out=timed_out,
            stdout=_decode(out),
            stderr=_decode(err),
            output_truncated=out.truncated or err.truncated,
            duration_seconds=round(time.monotonic() - started, 3),
        )

    def _remove_container(self, name: str, quiet: bool = False) -> None:
        try:
            subprocess.run(
                [self._docker, "rm", "-f", name],
                env=base_env(),
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=_CLEANUP_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            if not quiet:
                raise SandboxUnavailableError("could not remove container") from None


def _make_writable_for_sandbox_user(root: Path) -> None:
    """Let the non-root sandbox user write to its own throwaway copy (POSIX hosts)."""
    for path in [root, *root.rglob("*")]:
        if path.is_symlink():
            continue
        try:
            path.chmod(path.stat().st_mode | 0o777 if path.is_dir() else 0o666)
        except OSError:
            continue
