"""Ports: interfaces the application depends on. Adapters implement these."""

from __future__ import annotations

from typing import Any, Protocol

from repo_agent.domain.models import Checkpoint
from repo_agent.domain.stages import ExecutionStatus, WorkflowStage


class CheckpointStore(Protocol):
    def append(
        self,
        thread_id: str,
        stage: WorkflowStage,
        status: ExecutionStatus,
        payload: dict[str, Any] | None = None,
        commit_sha: str | None = None,
    ) -> Checkpoint:
        """Append a checkpoint with the next sequence number for ``thread_id``."""
        ...

    def latest(self, thread_id: str) -> Checkpoint | None:
        """Return the highest-sequence checkpoint for ``thread_id``, if any."""
        ...

    def history(self, thread_id: str) -> list[Checkpoint]:
        """Return all checkpoints for ``thread_id`` in ascending sequence order."""
        ...


class DeliveryRecorder(Protocol):
    def record(self, delivery_id: str, event: str) -> bool:
        """Store a webhook delivery ID once. True if new, False if already seen."""
        ...
