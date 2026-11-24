"""Decision requests (runtime, pending) and decision records (durable, Markdown)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DecisionStatus(StrEnum):
    PENDING = "pending"
    RESOLVED = "resolved"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class DecisionOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,16}$")
    label: str = Field(min_length=1, max_length=300)
    consequences: str = ""
    tradeoffs: str = ""
    # Outcome handed to the workflow engine. 'reject' stops the run (blocked).
    outcome: Literal["continue", "reject"] = "continue"


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    project: str
    kind: Literal["decision", "approval"] = "decision"
    task_id: str | None = None
    run_id: str | None = None
    question: str = Field(min_length=1, max_length=2000)
    context: str = ""
    options: list[DecisionOption] = Field(min_length=1)
    risk: Literal["low", "medium", "high"] = "medium"
    recommendation: str | None = None
    approval_requirements: str = "Any authorized user"
    scope: str = ""  # e.g. "run:RUN-0001:state:human_decision"
    status: DecisionStatus = DecisionStatus.PENDING
    version: int = 1
    created_at: datetime
    expires_at: datetime | None = None
    resolved_at: datetime | None = None
    resolved_option: str | None = None
    resolved_by: str | None = None
    resolution_note: str | None = None
    record_as_adr: bool = False

    @field_validator("options")
    @classmethod
    def _unique(cls, v: list[DecisionOption]) -> list[DecisionOption]:
        ids = [o.id for o in v]
        if len(set(ids)) != len(ids):
            raise ValueError("decision option ids must be unique")
        return v

    def option(self, option_id: str) -> DecisionOption | None:
        return next((o for o in self.options if o.id == option_id), None)
