"""Run lifecycle states and persisted checkpoint."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    AWAITING_DECISION = "awaiting_decision"
    AWAITING_APPROVAL = "awaiting_approval"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    FAILED = "failed"
    BLOCKED = "blocked"
    COMPLETED = "completed"


TERMINAL_RUN_STATUSES = {
    RunStatus.CANCELLED,
    RunStatus.FAILED,
    RunStatus.BLOCKED,
    RunStatus.COMPLETED,
}
RESUMABLE_RUN_STATUSES = {RunStatus.PAUSED, RunStatus.INTERRUPTED, RunStatus.QUEUED}


class Checkpoint(BaseModel):
    """Everything needed to continue a run deterministically."""

    state: str
    gate_return_state: str | None = None
    pending_decision_id: str | None = None
    agent_calls: int = 0
    state_visits: dict[str, int] = Field(default_factory=dict)
    repair_iterations: int = 0
    review_iterations: int = 0
    failure_fingerprints: dict[str, int] = Field(default_factory=dict)
    last_results: dict[str, dict[str, Any]] = Field(default_factory=dict)
    decisions: list[dict[str, Any]] = Field(default_factory=list)
    elapsed_seconds: float = 0.0
    worktree: str | None = None
    branch: str | None = None
    base_commit: str | None = None
    verification: list[dict[str, Any]] = Field(default_factory=list)
    unverified: bool = False
    in_flight: str | None = None  # state being executed when the checkpoint was written
    block_reason: str | None = None  # human-readable cause + recovery for blocked runs
    providers: dict[str, str] = Field(default_factory=dict)  # role → provider (affinity)
    context_version: int = 0  # management context snapshot version given to agents
    # Revision of an earlier run's implementation: {of, number, feedback, by, channel, at,
    # external_changes, mode}. The revision continues that run's branch and worktree.
    revision: dict[str, Any] | None = None
    superseded_by: str | None = None  # later revision run that replaces this implementation
    # role → provider chosen by a human for this run (overrides weighted routing)
    provider_overrides: dict[str, str] = Field(default_factory=dict)
    # role → capabilities learned for this run (plan declaration, provider failures)
    capability_needs: dict[str, list[str]] = Field(default_factory=dict)
    # Protected-path grants for this run: [{path, reason, scope, by, channel, decision, at,
    # expires}] (core/path_permissions.py); paths a human refused for this run.
    path_grants: list[dict[str, Any]] = Field(default_factory=list)
    path_denied: list[str] = Field(default_factory=list)
    # Open permission gate: {kind: preflight|detected, state, paths: [{path, reason}],
    # decision, result: {status, summary}} — the run waits for a human grant.
    permission_gate: dict[str, Any] | None = None
    # Component checks a human authorized for this run only (ComponentSettings dicts), an
    # open authorization request, and manifest digests at the last lockfile generation.
    run_components: list[dict[str, Any]] = Field(default_factory=list)
    component_gate: dict[str, Any] | None = None
    lock_hashes: dict[str, str] = Field(default_factory=dict)
    # Commit-ish this run is based on instead of the project's base branch (human choice,
    # e.g. a decision to build on an unmerged feature branch), and its name as given.
    base_ref: str | None = None
    # Rejections per review state (each reviewer has its own budget), and the agent-call
    # count when a human last resumed the run (limits restart from there).
    state_reviews: dict[str, int] = Field(default_factory=dict)
    calls_base: int = 0
    elapsed_base: float = 0.0  # duration limit counts from the last human resume
    # paused for a provider rate limit: the daemon resumes the run at this time (ISO UTC)
    resume_at: str | None = None
    # code review of another run's unmerged work: {task, run_id, branch, base_commit, head}
    review_target: dict[str, Any] | None = None
    # fingerprint of secret-scan findings a human confirmed are not secrets (exact lines)
    accepted_secrets: str | None = None
    last_rejection: str | None = None  # review state whose rejection the Developer must address
