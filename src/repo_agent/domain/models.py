"""Domain models for durable workflow state."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from repo_agent.domain.identifiers import COMMIT_SHA_PATTERN, THREAD_ID_PATTERN
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage


class Checkpoint(BaseModel):
    """One immutable, append-only record of workflow progress."""

    model_config = ConfigDict(frozen=True)

    thread_id: str = Field(pattern=THREAD_ID_PATTERN)
    sequence: int = Field(ge=1)
    stage: WorkflowStage
    status: ExecutionStatus
    commit_sha: str | None = Field(default=None, pattern=COMMIT_SHA_PATTERN)
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime

    @field_validator("payload")
    @classmethod
    def _payload_must_be_json_serialisable(
        cls, value: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            json.dumps(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"checkpoint payload is not JSON-serialisable: {exc}"
            ) from exc
        return value
