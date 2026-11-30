"""Task model: Markdown + validated YAML frontmatter. The file is the source of truth."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

TASK_ID_RE = re.compile(r"^(?P<prefix>[A-Z][A-Z0-9]{1,7})-(?P<num>\d{3,6})$")

REQUIRED_SECTIONS = (
    "Objective",
    "Context",
    "Scope",
    "Out of Scope",
    "Requirements",
    "Acceptance Criteria",
    "Implementation Plan",
    "Risks and Constraints",
    "Verification",
    "Execution Summary",
    "Definition of Done",
)


class TaskStatus(StrEnum):
    BACKLOG = "backlog"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    AWAITING_DECISION = "awaiting_decision"
    IN_REVIEW = "in_review"
    AWAITING_APPROVAL = "awaiting_approval"
    DONE = "done"
    CANCELLED = "cancelled"


S = TaskStatus
_ACTIVE = {S.IN_PROGRESS, S.AWAITING_DECISION, S.IN_REVIEW, S.AWAITING_APPROVAL}
TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    S.BACKLOG: frozenset({S.READY, S.CANCELLED, S.BLOCKED}),
    S.READY: frozenset({S.BACKLOG, S.IN_PROGRESS, S.BLOCKED, S.CANCELLED}),
    S.IN_PROGRESS: frozenset(
        {S.BLOCKED, S.AWAITING_DECISION, S.IN_REVIEW, S.AWAITING_APPROVAL, S.READY, S.CANCELLED}
    ),
    S.AWAITING_DECISION: frozenset({S.IN_PROGRESS, S.BLOCKED, S.CANCELLED}),
    S.IN_REVIEW: frozenset(
        {S.IN_PROGRESS, S.AWAITING_APPROVAL, S.AWAITING_DECISION, S.BLOCKED, S.CANCELLED}
    ),
    S.AWAITING_APPROVAL: frozenset({S.DONE, S.IN_PROGRESS, S.BLOCKED, S.CANCELLED}),
    S.BLOCKED: frozenset({S.READY, S.BACKLOG, S.IN_PROGRESS, S.CANCELLED}),
    S.DONE: frozenset(),
    S.CANCELLED: frozenset({S.BACKLOG}),
}


def can_transition(src: TaskStatus, dst: TaskStatus) -> bool:
    return src == dst or dst in TRANSITIONS[src]


def utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


class TaskMeta(BaseModel):
    model_config = ConfigDict(extra="forbid", use_enum_values=False)

    schema_version: Literal[1] = 1
    id: str
    title: str = Field(min_length=1, max_length=200)
    project: str
    type: Literal["feature", "bug", "refactor", "docs", "research", "chore", "review"] = "feature"
    status: TaskStatus = TaskStatus.BACKLOG
    priority: Literal["low", "medium", "high", "critical"] = "medium"
    risk: Literal["low", "medium", "high"] = "medium"
    assigned_role: str | None = "developer"
    dependencies: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    branch: str | None = None
    run_id: str | None = None
    milestone: str | None = None
    # Integration of the implemented change into the target branch (separate from `status`):
    # pending → approved → merged, or rejected.
    integration: Literal["pending", "approved", "merged", "rejected"] | None = None
    # Human-requested revisions of the implementation: {n, run, of, feedback, by, at}.
    revisions: list[dict[str, Any]] = Field(default_factory=list)
    # role → provider for runs of this task (human override of weighted routing)
    providers: dict[str, str] = Field(default_factory=dict)
    # Task-scoped protected-path grants (core/path_permissions.py).
    path_grants: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not TASK_ID_RE.match(v):
            raise ValueError(f"invalid task id {v!r}; expected e.g. FIN-001")
        return v

    @field_validator("dependencies")
    @classmethod
    def _deps(cls, v: list[str]) -> list[str]:
        for d in v:
            if not TASK_ID_RE.match(d):
                raise ValueError(f"invalid dependency id {d!r}")
        return v

    @property
    def prefix(self) -> str:
        m = TASK_ID_RE.match(self.id)
        assert m
        return m.group("prefix")

    @property
    def number(self) -> int:
        m = TASK_ID_RE.match(self.id)
        assert m
        return int(m.group("num"))


class Task(BaseModel):
    meta: TaskMeta
    sections: dict[str, str]

    @property
    def id(self) -> str:
        return self.meta.id

    def acceptance_criteria(self) -> list[str]:
        text = self.sections.get("Acceptance Criteria", "")
        items = []
        for line in text.splitlines():
            s = line.strip()
            m = re.match(r"^(?:[-*]|\d+\.)\s+(?:\[[ xX]\]\s+)?(.*)$", s)
            if m and m.group(1).strip():
                items.append(m.group(1).strip())
        return items
