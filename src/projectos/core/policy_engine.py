"""Deterministic policy evaluation, enforced by Project OS outside of any prompt.

Each policy is labelled by how it is enforced:
- ENFORCED: Project OS checks it in code and refuses or stops the run.
- DELEGATED: Project OS selects a provider-native sandbox/permission mode; the provider enforces it.
- ADVISORY: stated in prompts only; cannot be technically guaranteed.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from typing import Literal

from projectos.config import (
    ApprovalSettings,
    ExecutionSettings,
    ProjectConfig,
    WorkspaceConfig,
    remote_execution_allowed,
)
from projectos.models.result import AgentResult

Enforcement = Literal["enforced", "delegated", "advisory"]

POLICY_CATALOG: list[tuple[str, Enforcement, str]] = [
    (
        "autonomy level gates",
        "enforced",
        "Level 0 forbids autonomous runs; Level 1 requires "
        "human authorization before implementation.",
    ),
    (
        "human approval before completion",
        "enforced",
        "Runs end in an approval gate; tasks become done only with verification evidence.",
    ),
    (
        "protected paths",
        "enforced",
        "Agents may edit code and <mgmt>/Knowledge only. Changes to .git, CI workflows, "
        ".projectos/ configuration/policies/workflows/agents, or engine-owned management "
        "records stop the run.",
    ),
    (
        "new dependencies need approval",
        "enforced",
        "Plans declaring new dependencies open a "
        "decision gate when approval.new_dependencies is true.",
    ),
    (
        "no commit/push/merge by agents",
        "enforced",
        "Project OS never runs push/merge; local "
        "commits only when allow_local_commits is true. Agents running git themselves is "
        "delegated to provider permissions.",
    ),
    ("call/repair/review/duration limits", "enforced", "Bounded loops terminate runs."),
    ("project concurrency locks", "enforced", "One active run per project by default."),
    (
        "remote execution/approval",
        "enforced",
        "Telegram actions require allowlisted numeric "
        "user ids, private chats, and explicit remote permissions.",
    ),
    (
        "verification commands",
        "enforced",
        "Only argv arrays from project config run; "
        "never via a shell; discovered commands are not trusted automatically.",
    ),
    (
        "secret exposure",
        "enforced",
        "Tokens are stripped from agent environments and "
        "redacted from logs/notifications (best effort).",
    ),
    (
        "read-only analysis",
        "delegated",
        "ask/plan/review use provider read-only modes "
        "(codex --sandbox read-only, claude --permission-mode plan, agy --mode plan).",
    ),
    (
        "filesystem scope of agents",
        "delegated",
        "Writes are scoped by provider sandboxes "
        "(e.g. codex workspace-write). A git worktree is NOT a security boundary.",
    ),
    ("network access", "delegated", "Only as restricted by the provider sandbox."),
    ("follow conventions / no prompt injection", "advisory", "Prompt instructions only."),
]

PROTECTED_PATTERNS = [
    ".git",
    ".git/*",
    ".github/workflows/*",
]


def classify_project_path(path: str, mgmt_dir: str) -> str:
    """Who may change a repository path during an agent state.

    - "knowledge": agent-editable project knowledge (`<mgmt>/Knowledge/**`).
    - "engine": management records Project OS writes itself through controlled operations
      (tasks, decisions, reports, indexes, other management documents).
    - "trusted": configuration, policies, workflows, prompts, agent definitions, manifest, and
      anything else under `.projectos/`; never agent-writable.
    - "protected": Git metadata and CI definitions.
    - "code": everything else.
    """
    mgmt = mgmt_dir.rstrip("/")
    if any(fnmatch.fnmatch(path, pat) for pat in PROTECTED_PATTERNS):
        return "protected"
    if path.startswith(f"{mgmt}/Knowledge/"):
        return "knowledge"
    if path == mgmt or path.startswith(f"{mgmt}/"):
        return "engine"
    if path == ".projectos" or path.startswith(".projectos/"):
        return "trusted"
    return "code"


@dataclass
class PolicyDecision:
    outcome: Literal["approved", "decision_required", "rejected"]
    reasons: list[str] = field(default_factory=list)


class PolicyEngine:
    def __init__(
        self,
        ws: WorkspaceConfig,
        project: ProjectConfig | None,
        execution: ExecutionSettings,
        approval: ApprovalSettings,
    ) -> None:
        self.ws = ws
        self.project = project
        self.execution = execution
        self.approval = approval

    def can_start_run(self, origin: str, *, writes: bool) -> PolicyDecision:
        if writes and self.execution.autonomy_level == 0:
            return PolicyDecision(
                "rejected",
                ["autonomy level 0 (manual): autonomous runs are disabled for this project"],
            )
        if origin == "telegram" and writes and not remote_execution_allowed(self.ws, self.project):
            return PolicyDecision(
                "rejected", ["remote execution is disabled (telegram.allow_remote_execution)"]
            )
        return PolicyDecision("approved")

    def evaluate_plan(self, plan: AgentResult | None) -> PolicyDecision:
        reasons: list[str] = []
        if self.execution.autonomy_level <= 1:
            reasons.append(
                "autonomy level 1 (assisted): implementation requires human authorization"
            )
        if plan is not None:
            if plan.new_dependencies and self.approval.new_dependencies:
                reasons.append(
                    "plan introduces new dependencies: " + ", ".join(plan.new_dependencies)
                )
            for d in plan.decision_requests:
                if d.category == "product" and self.approval.product_decisions:
                    reasons.append(f"product decision: {d.question}")
                elif d.category == "architecture" and self.approval.major_architecture_changes:
                    reasons.append(f"architecture decision: {d.question}")
                elif d.category in ("security", "dependency", "other"):
                    reasons.append(f"{d.category} decision: {d.question}")
        return PolicyDecision("decision_required" if reasons else "approved", reasons)

    def check_changes(self, role: str, changed: list[str], mgmt_dir: str) -> list[str]:
        """Return violations for files an agent changed (from git, not from the agent).

        Agents may edit code and `<mgmt>/Knowledge/**`. Management records (tasks,
        decisions, reports) are written only by Project OS itself; trusted `.projectos/`
        configuration, policies, workflows and agent definitions are never agent-writable.
        """
        violations = []
        for path in changed:
            kind = classify_project_path(path, mgmt_dir)
            if kind in ("protected", "trusted"):
                violations.append(f"{role} modified protected path {path}")
            elif kind == "engine":
                violations.append(
                    f"{role} modified Project OS management record {path} "
                    "(only Project OS may write it)"
                )
            elif role == "knowledge_curator" and kind != "knowledge":
                violations.append(f"knowledge curator modified non-knowledge file {path}")
        return violations

    def can_commit(self) -> bool:
        return self.execution.allow_local_commits

    @staticmethod
    def can_push_or_merge() -> bool:
        return False  # never automated in this release
