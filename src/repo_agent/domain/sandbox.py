"""Value objects for sandboxed execution of untrusted repository code."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class SandboxUnavailableError(RuntimeError):
    """The sandbox cannot run (no container runtime, missing image, start failure).

    Callers must treat this as "do not execute": repository code is never run
    outside a sandbox as a fallback.
    """


class SandboxLimits(BaseModel):
    """Resource ceilings for one sandboxed command. Bounds are enforced here."""

    model_config = ConfigDict(frozen=True)

    cpus: float = Field(default=1.0, ge=0.1, le=4.0)
    memory_mb: int = Field(default=512, ge=64, le=2048)
    max_processes: int = Field(default=128, ge=16, le=512)
    timeout_seconds: int = Field(default=120, ge=1, le=600)
    max_output_bytes: int = Field(default=64 * 1024, ge=1024, le=1024 * 1024)


class SandboxResult(BaseModel):
    """Outcome of one command. Output is size-capped and secret-redacted."""

    model_config = ConfigDict(frozen=True)

    exit_code: int | None  # None when the command timed out
    timed_out: bool
    stdout: str
    stderr: str
    output_truncated: bool
    duration_seconds: float

    @property
    def succeeded(self) -> bool:
        return self.exit_code == 0 and not self.timed_out
