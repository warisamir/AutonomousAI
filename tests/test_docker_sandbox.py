"""DockerSandbox: argument construction (always run) and real isolation (needs Docker).

The isolation tests run attacker-style probes inside a real container and assert
the sandbox held. They are skipped when Docker or the test image is missing.
Set REPO_AGENT_TEST_SANDBOX_IMAGE to choose the image (any image with python).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pydantic
import pytest

from repo_agent.domain.sandbox import (
    SandboxLimits,
    SandboxResult,
    SandboxUnavailableError,
)
from repo_agent.sandbox.docker import SANDBOX_UID, DockerSandbox

IMAGE = os.environ.get("REPO_AGENT_TEST_SANDBOX_IMAGE", "repo-agent-api:latest")
FAKE_KEY = "sk-" + "ant-" + "api03-" + "Pq1Rs2Tu" * 4
FAST = SandboxLimits(timeout_seconds=60)


def _docker_ready() -> bool:
    try:
        DockerSandbox(IMAGE).ensure_available()
    except SandboxUnavailableError:
        return False
    return True


needs_docker = pytest.mark.skipif(
    not _docker_ready(), reason=f"Docker or image {IMAGE} is not available"
)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("VALUE = 1\n")
    return root


def _py(code: str) -> list[str]:
    return ["python", "-c", code]


@pytest.fixture
def sandbox() -> DockerSandbox:
    return DockerSandbox(IMAGE)


# --- argument construction (no Docker needed) ----------------------------------


def test_command_applies_every_isolation_flag(tmp_path: Path) -> None:
    argv = DockerSandbox("img:1").build_command(
        "name1", tmp_path, ["pytest", "-q"], SandboxLimits(memory_mb=256, cpus=0.5)
    )
    joined = " ".join(argv)

    for flag in (
        "--network none",
        "--read-only",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--pull never",
        f"--user {SANDBOX_UID}:{SANDBOX_UID}",
        "--memory 256m",
        "--memory-swap 256m",  # equal to memory: swap disabled
        "--cpus 0.5",
        "--pids-limit 128",
        "--rm",
    ):
        assert flag in joined, flag
    assert argv[-3:] == ["img:1", "pytest", "-q"]  # image, then the command


def test_command_passes_no_host_environment_and_no_privileges(tmp_path: Path) -> None:
    argv = DockerSandbox("img:1").build_command("n", tmp_path, ["true"], FAST)

    assert "--privileged" not in argv
    assert "--env-file" not in argv
    assert "--publish" not in argv and "-p" not in argv
    assert "--volume" not in argv and "-v" not in argv
    assert "--pid" not in argv and "--network host" not in " ".join(argv)
    envs = [argv[i + 1] for i, a in enumerate(argv) if a == "--env"]
    assert all("=" in value and "KEY" not in value for value in envs)


@pytest.mark.parametrize(
    "image", ["--privileged", "-v/:/x", "img with space", "", "IMG;rm -rf", "a" * 0]
)
def test_image_name_cannot_inject_options(image: str) -> None:
    with pytest.raises(ValueError):
        DockerSandbox(image)


@pytest.mark.parametrize("command", [[], ["python", "-c", "x\0y"]])
def test_bad_command_is_rejected(
    sandbox: DockerSandbox, workspace: Path, command: list[str]
) -> None:
    with pytest.raises(ValueError):
        sandbox.run(workspace, command, FAST)


def test_workspace_must_be_a_directory(sandbox: DockerSandbox, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        sandbox.run(tmp_path / "missing", ["true"], FAST)


@pytest.mark.parametrize(
    "overrides",
    [
        {"memory_mb": 1},
        {"memory_mb": 99999},
        {"timeout_seconds": 0},
        {"timeout_seconds": 100000},
        {"cpus": 64},
        {"max_processes": 100000},
    ],
)
def test_limits_are_bounded(overrides: dict[str, int]) -> None:
    with pytest.raises(pydantic.ValidationError):
        SandboxLimits(**overrides)  # type: ignore[arg-type]


def test_missing_docker_fails_closed_and_never_runs_on_the_host(
    workspace: Path,
) -> None:
    sandbox = DockerSandbox(IMAGE, docker_executable="docker-that-does-not-exist")

    with pytest.raises(SandboxUnavailableError):
        sandbox.run(workspace, ["python", "-c", "print('ran')"], FAST)


# --- real isolation ----------------------------------------------------------------


@needs_docker
def test_command_output_and_exit_code(sandbox: DockerSandbox, workspace: Path) -> None:
    result = sandbox.run(
        workspace, _py("import sys; print('hello'); sys.exit(3)"), FAST
    )

    assert result.stdout.strip() == "hello"
    assert result.exit_code == 3 and not result.succeeded and not result.timed_out


@needs_docker
def test_repository_is_visible_inside(sandbox: DockerSandbox, workspace: Path) -> None:
    result = sandbox.run(workspace, _py("print(open('/work/app.py').read())"), FAST)

    assert result.succeeded and "VALUE = 1" in result.stdout


@needs_docker
def test_network_is_blocked(sandbox: DockerSandbox, workspace: Path) -> None:
    code = (
        "import socket\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 53), timeout=3)\n"
        "    print('REACHED')\n"
        "except OSError:\n"
        "    print('blocked')\n"
    )

    result = sandbox.run(workspace, _py(code), FAST)

    assert result.stdout.strip() == "blocked"


@needs_docker
def test_root_filesystem_is_read_only(sandbox: DockerSandbox, workspace: Path) -> None:
    code = (
        "try:\n"
        "    open('/etc/planted', 'w').write('x'); print('WROTE')\n"
        "except OSError:\n"
        "    print('readonly')\n"
    )

    assert sandbox.run(workspace, _py(code), FAST).stdout.strip() == "readonly"


@needs_docker
def test_runs_as_unprivileged_user_without_capabilities(
    sandbox: DockerSandbox, workspace: Path
) -> None:
    code = (
        "import os\n"
        "print(os.getuid())\n"
        "caps = [l for l in open('/proc/self/status') if l.startswith('CapEff')]\n"
        "print(caps[0].split()[1])\n"
    )

    lines = sandbox.run(workspace, _py(code), FAST).stdout.split()

    assert lines[0] == str(SANDBOX_UID)
    assert int(lines[1], 16) == 0  # no effective capabilities


@needs_docker
def test_writes_go_to_a_copy_and_never_reach_the_original(
    sandbox: DockerSandbox, workspace: Path
) -> None:
    code = "open('/work/created.txt','w').write('x'); open('/work/app.py','w').write('PWNED')"

    result = sandbox.run(workspace, _py(code), FAST)

    assert result.succeeded
    assert not (workspace / "created.txt").exists()
    assert (workspace / "app.py").read_text() == "VALUE = 1\n"


@needs_docker
def test_git_directory_is_not_copied_in(
    sandbox: DockerSandbox, workspace: Path
) -> None:
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("[core]\n")

    result = sandbox.run(
        workspace, _py("import os; print(os.path.exists('/work/.git'))"), FAST
    )

    assert result.stdout.strip() == "False"


@needs_docker
def test_host_environment_never_reaches_the_container(
    sandbox: DockerSandbox, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPO_AGENT_PROBE", "leak-me")
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    code = "import os; print([k for k in os.environ if 'PROBE' in k or 'KEY' in k])"

    assert sandbox.run(workspace, _py(code), FAST).stdout.strip() == "[]"


@needs_docker
def test_timeout_kills_the_container_not_just_the_client(
    sandbox: DockerSandbox, workspace: Path
) -> None:
    limits = SandboxLimits(timeout_seconds=2)

    result = sandbox.run(workspace, _py("import time; time.sleep(120)"), limits)

    assert result.timed_out and result.exit_code is None and not result.succeeded
    assert result.duration_seconds < 30
    leftovers = subprocess.run(
        ["docker", "ps", "-a", "--filter", "name=repo-agent-sbx-", "-q"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    assert leftovers == ""


@needs_docker
def test_output_is_capped_without_stalling_the_command(
    sandbox: DockerSandbox, workspace: Path
) -> None:
    limits = SandboxLimits(timeout_seconds=60, max_output_bytes=2048)

    result = sandbox.run(
        workspace, _py("import sys; sys.stdout.write('A' * 5_000_000)"), limits
    )

    assert result.succeeded and result.output_truncated
    assert len(result.stdout) <= 2048


@needs_docker
def test_secrets_in_output_are_redacted(
    sandbox: DockerSandbox, workspace: Path
) -> None:
    result = sandbox.run(workspace, _py(f"print('{FAKE_KEY}')"), FAST)

    assert FAKE_KEY not in result.stdout
    assert "[REDACTED:anthropic-api-key]" in result.stdout


@needs_docker
def test_memory_limit_kills_a_runaway_allocation(
    sandbox: DockerSandbox, workspace: Path
) -> None:
    limits = SandboxLimits(memory_mb=64, timeout_seconds=60)

    result = sandbox.run(
        workspace, _py("x = bytearray(600 * 1024 * 1024); print('ok')"), limits
    )

    assert not result.succeeded and "ok" not in result.stdout


@needs_docker
def test_missing_image_fails_closed(workspace: Path) -> None:
    sandbox = DockerSandbox("repo-agent-image-that-does-not-exist:0")

    with pytest.raises(SandboxUnavailableError):
        sandbox.run(workspace, ["true"], FAST)


def test_result_model_is_immutable() -> None:
    result = SandboxResult(
        exit_code=0,
        timed_out=False,
        stdout="",
        stderr="",
        output_truncated=False,
        duration_seconds=0.1,
    )
    with pytest.raises(pydantic.ValidationError):
        result.exit_code = 1  # type: ignore[misc]
