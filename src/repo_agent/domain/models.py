"""Domain models for durable workflow state."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from repo_agent.domain.stages import ExecutionStatus, WorkflowStage

THREAD_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"


class Checkpoint(BaseModel):
    """One immutable, append-only record of workflow progress."""

    model_config = ConfigDict(frozen=True)

    thread_id: str = Field(pattern=THREAD_ID_PATTERN)
    sequence: int = Field(ge=1)
    stage: WorkflowStage
    status: ExecutionStatus
    commit_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime

    @field_validator("payload")
    @classmethod
    def _payload_must_be_json_serialisable(
        cls, value: dict[str, Any]
    ) -> dict[str, Any]:
        import json

        try:
            json.dumps(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"checkpoint payload is not JSON-serialisable: {exc}"
            ) from exc
        return value
