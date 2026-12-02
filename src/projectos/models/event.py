"""Typed application events."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

EventType = Literal[
    "run.queued",
    "run.started",
    "run.paused",
    "run.resumed",
    "run.completed",
    "run.failed",
    "run.blocked",
    "run.cancelled",
    "run.interrupted",
    "task.created",
    "task.updated",
    "task.completed",
    "agent.started",
    "agent.completed",
    "agent.failed",
    "decision.required",
    "decision.resolved",
    "review.rejected",
    "review.approved",
    "test.failed",
    "test.passed",
    "approval.required",
    "authentication.required",
    "host.started",
    "host.stopped",
    "autopilot.started",
]


class Event(BaseModel):
    type: EventType
    project: str | None = None
    run_id: str | None = None
    task_id: str | None = None
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(microsecond=0))
