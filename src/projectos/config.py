"""Typed configuration: workspace (portable), project (in repo), machine (local only).

Precedence for effective settings: framework defaults < workspace < project.
Security-relevant settings are combined *restrictively*: a project can only make
them stricter, never weaker (see `effective_execution` and `effective_telegram`).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from projectos.exceptions import ConfigError

ProviderName = Literal["mock", "codex", "claude", "antigravity"]
ROLES = (
    "portfolio_manager",
    "manager",
    "architect",
    "developer",
    "qa",
    "reviewer",
    "knowledge_curator",
)
Role = Literal[
    "portfolio_manager", "manager", "architect", "developer", "qa", "reviewer", "knowledge_curator"
]
# Project OS files live under .projectos/; management documents are Git-versioned there.
DEFAULT_MANAGEMENT_DIR = ".projectos/management"
PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
PREFIX_RE = re.compile(r"^[A-Z][A-Z0-9]{1,7}$")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentAssignment(Strict):
    provider: ProviderName = "mock"
    model: str | None = None
    # Free-form provider options (e.g. mock scenario path). Never interpreted as shell.
    options: dict[str, Any] = Field(default_factory=dict)
    # Weighted provider pool, e.g. {claude: 70, antigravity: 30}. Empty = just `provider`.
    providers: dict[ProviderName, int] = Field(default_factory=dict)
    # Provider(s) tried, in order, when the selected one is rate limited or unavailable.
    fallback: ProviderName | list[ProviderName] | None = None

    @field_validator("providers")
    @classmethod
    def _weights(cls, v: dict[str, int]) -> dict[str, int]:
        for name, w in v.items():
            if not isinstance(w, int) or w < 0:
                raise ValueError(f"weight for {name} must be a non-negative integer")
        if v and not any(v.values()):
            raise ValueError("at least one provider weight must be positive")
        return v

    def pool(self) -> dict[str, int]:
        return {k: w for k, w in self.providers.items() if w > 0} or {self.provider: 1}

    def fallbacks(self) -> list[str]:
        if self.fallback is None:
            return []
        return [self.fallback] if isinstance(self.fallback, str) else list(self.fallback)


class ExecutionSettings(Strict):
    autonomy_level: int = Field(default=2, ge=0, le=3)
    max_agent_calls: int = Field(default=20, ge=1, le=500)
    max_repair_iterations: int = Field(default=5, ge=0, le=50)
    max_review_iterations: int = Field(default=3, ge=0, le=50)
    max_identical_failures: int = Field(default=2, ge=1, le=20)
    max_duration_minutes: int = Field(default=120, ge=1, le=24 * 60)
    timeout_seconds: int = Field(default=1800, ge=1, le=24 * 3600)
    isolate_worktree: bool = True
    allow_local_commits: bool = False
    allow_push: bool = False
    auto_merge: bool = False
    max_output_bytes: int = Field(default=5_000_000, ge=10_000)
    # "full": write steps run the provider CLIs without their sandboxes or permission prompts
    # (shell, network, git, installs all allowed). "sandboxed": provider sandboxes as verified.
    agent_access: Literal["sandboxed", "full"] = "sandboxed"


class ExecutionOverrides(Strict):
    """Project-level overrides. All optional; merged restrictively."""

    autonomy_level: int | None = Field(default=None, ge=0, le=3)
    max_agent_calls: int | None = Field(default=None, ge=1)
    max_repair_iterations: int | None = Field(default=None, ge=0)
    max_review_iterations: int | None = Field(default=None, ge=0)
    max_duration_minutes: int | None = Field(default=None, ge=1)
    timeout_seconds: int | None = Field(default=None, ge=1)
    isolate_worktree: bool | None = None
    allow_local_commits: bool | None = None
    allow_push: bool | None = None
    auto_merge: bool | None = None
    agent_access: Literal["sandboxed", "full"] | None = None


class DaemonSettings(Strict):
    max_concurrent_runs: int = Field(default=3, ge=1, le=32)
    max_runs_per_project: int = Field(default=1, ge=1, le=8)
    recover_interrupted_runs: bool = True


class ObsidianSettings(Strict):
    enabled: bool = True
    linking_strategy: Literal["auto", "symlink", "mirror", "reference"] = "auto"


class NotificationSettings(Strict):
    decision_required: bool = True
    approval_required: bool = True
    run_completed: bool = True
    run_failed: bool = True
    authentication_required: bool = True
    agent_started: bool = False
    test_failed: bool = False
    autopilot: bool = True  # a task was started by the autopilot


class TelegramSettings(Strict):
    enabled: bool = False
    transport: Literal["polling"] = "polling"
    token_source: Literal["keychain", "env"] = "keychain"
    allowed_user_ids: list[int] = Field(default_factory=list)
    private_chats_only: bool = True
    allow_remote_execution: bool = False
    allow_remote_approval: bool = False
    allow_remote_merge: bool = False
    decision_ttl_hours: int = Field(default=72, ge=1)
    notifications: NotificationSettings = Field(default_factory=NotificationSettings)


class ApprovalSettings(Strict):
    product_decisions: bool = True
    major_architecture_changes: bool = True
    new_dependencies: bool = True
    production_deployment: bool = True
    destructive_operations: bool = True
    merge: bool = True


Profile = Literal["fast", "tested", "standard", "strict"]
PROFILE_WORKFLOWS: dict[str, str] = {
    "fast": "fast",
    "tested": "tested",  # fast + independent QA acceptance test
    "standard": "standard",
    "strict": "feature-development",
}


class WorkspaceInfo(Strict):
    name: str = "personal-development"
    default_profile: Profile = "fast"
    default_autonomy_level: int = Field(default=2, ge=0, le=3)


class WorkspaceConfig(Strict):
    schema_version: Literal[1] = 1
    workspace: WorkspaceInfo = Field(default_factory=WorkspaceInfo)
    daemon: DaemonSettings = Field(default_factory=DaemonSettings)
    agents: dict[Role, AgentAssignment] = Field(default_factory=dict)
    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)
    approval: ApprovalSettings = Field(default_factory=ApprovalSettings)
    obsidian: ObsidianSettings = Field(default_factory=ObsidianSettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)


class ProjectInfo(Strict):
    id: str
    name: str
    task_prefix: str
    management_dir: str = DEFAULT_MANAGEMENT_DIR

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not PROJECT_ID_RE.match(v):
            raise ValueError("project id must match ^[a-z][a-z0-9-]{0,39}$")
        return v

    @field_validator("task_prefix")
    @classmethod
    def _prefix(cls, v: str) -> str:
        if not PREFIX_RE.match(v):
            raise ValueError(
                "task_prefix must be 2-8 uppercase letters/digits, starting with a letter"
            )
        return v

    @field_validator("management_dir")
    @classmethod
    def _mgmt(cls, v: str) -> str:
        p = Path(v)
        if p.is_absolute() or ".." in p.parts or not v.strip():
            raise ValueError("management_dir must be a relative path inside the repository")
        return v


class GitSettings(Strict):
    base_branch: str | None = None  # None = discover
    isolate_worktree: bool = True
    # Gitignored files a run worktree needs (e.g. dummy build config): {target: source}.
    # Source is relative to the main checkout (may be local-only or a committed stub).
    # Targets must be gitignored, so they can never appear in diffs or commits.
    worktree_files: dict[str, str] = Field(default_factory=dict)


class LockSettings(Strict):
    """Controlled lockfile creation/update for a component (paths relative to it)."""

    manifest: str
    lockfile: str
    command: list[str]


class ComponentSettings(Strict):
    """One independently verified part of a repository (e.g. `functions/` next to a Flutter
    app at the root). Commands are argv arrays run by Project OS in `<worktree>/<path>`;
    they are validated by core/components.check_command (no deploy/publish/login, no
    lifecycle scripts unless allowed, bash only as `bash -n`)."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    path: str = "."
    triggers: list[str] = Field(default_factory=list)  # default: <path>/**
    prepare: list[list[str]] = Field(default_factory=list)
    lint: list[list[str]] = Field(default_factory=list)
    typecheck: list[list[str]] = Field(default_factory=list)
    test: list[list[str]] = Field(default_factory=list)
    lock: LockSettings | None = None
    artifacts: list[str] = Field(default_factory=list)  # must exist after the checks
    # "prepare": lock/prepare commands may use the network; every other phase runs with the
    # package managers' offline settings. "none": offline throughout.
    network: Literal["none", "prepare"] = "none"
    timeout_seconds: int = Field(default=900, ge=1, le=7200)
    allow_lifecycle_scripts: bool = False
    allow_non_registry_dependencies: bool = False

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        v = v.strip().strip("/") or "."
        if v.startswith(("/", "~")) or ".." in v.split("/"):
            raise ValueError(f"component path {v!r} must be relative and inside the repository")
        return v

    @model_validator(mode="after")
    def _commands(self) -> ComponentSettings:
        from projectos.core.components import check_command

        for phase in ("prepare", "lint", "typecheck", "test"):
            for argv in getattr(self, phase):
                check_command(argv, self.allow_lifecycle_scripts)
        if self.lock:
            check_command(self.lock.command, self.allow_lifecycle_scripts)
        return self

    def watch(self) -> list[str]:
        return self.triggers or (
            [f"{self.path}/**", f"{self.path}/*"] if self.path != "." else ["*"]
        )

    def phases(self) -> list[tuple[str, list[list[str]]]]:
        return [
            ("prepare", self.prepare),
            ("lint", self.lint),
            ("typecheck", self.typecheck),
            ("test", self.test),
        ]


class VerificationSettings(Strict):
    """Commands are argv arrays, never shell strings."""

    test_commands: list[list[str]] = Field(default_factory=list)
    lint_commands: list[list[str]] = Field(default_factory=list)
    typecheck_commands: list[list[str]] = Field(default_factory=list)
    command_timeout_seconds: int = Field(default=900, ge=1)
    # When a run changed only documentation files, skip lint/typecheck/test commands. The run
    # is then marked "verification skipped (documentation-only)", never "passed".
    skip_for_docs_only: bool = True
    docs_patterns: list[str] = Field(
        default_factory=lambda: ["*.md", "*.markdown", "*.rst", "*.txt", "docs/*", "LICENSE*"]
    )

    @field_validator("test_commands", "lint_commands", "typecheck_commands", mode="before")
    @classmethod
    def _argv(cls, v: Any) -> Any:
        if v is None:
            return []
        if not isinstance(v, list):
            raise ValueError("commands must be a list of argv arrays")
        for cmd in v:
            if isinstance(cmd, str):
                raise ValueError(
                    f"command {cmd!r} is a string; use an argv array such as ['pytest', '-q']"
                )
            if not cmd or not all(isinstance(a, str) and a for a in cmd):
                raise ValueError("each command must be a non-empty list of non-empty strings")
        return v

    # Additional independently verified parts of the repository (see ComponentSettings).
    components: list[ComponentSettings] = Field(default_factory=list)

    def all_commands(self) -> list[list[str]]:
        return [*self.lint_commands, *self.typecheck_commands, *self.test_commands]


class ManagementSettings(Strict):
    # Commit Project OS management files (only the management directory) at task completion
    # and after merges, on whatever branch is checked out. Off unless explicitly enabled.
    checkpoint_commits: bool = False


class ProjectTelegram(Strict):
    enabled: bool = True
    allow_remote_execution: bool = False
    # Remote merge for this project (also needs workspace allow_remote_approval).
    allow_remote_merge: bool = False


class AutopilotSettings(Strict):
    """The daemon starts the next eligible task by itself; humans are asked only for
    decisions and approvals. Off unless enabled per project."""

    enabled: bool = False
    # Also pick tasks still in `backlog` (not only `ready`).
    include_backlog: bool = False
    max_runs_per_day: int = Field(default=4, ge=1, le=50)
    # Profile for autopilot runs (default: the project's profile).
    profile: Profile | None = None


class QualitySettings(Strict):
    """Gates applied when merging into the target branch."""

    # Before `pos merge` lands anything, Project OS builds the merge result in a temporary
    # worktree and runs ALL verification there (base commands, every component, and
    # `merge_commands`). Nothing is merged unless everything passes.
    merge_gate: bool = False
    merge_commands: list[list[str]] = Field(default_factory=list)
    merge_timeout_seconds: int = Field(default=1800, ge=60, le=7200)

    @field_validator("merge_commands", mode="before")
    @classmethod
    def _argv(cls, v: Any) -> Any:
        return VerificationSettings._argv(v)


class ProjectConfig(Strict):
    schema_version: Literal[1] = 1
    project: ProjectInfo
    git: GitSettings = Field(default_factory=GitSettings)
    agents: dict[Role, AgentAssignment] = Field(default_factory=dict)
    execution: ExecutionOverrides = Field(default_factory=ExecutionOverrides)
    verification: VerificationSettings = Field(default_factory=VerificationSettings)
    approval: ApprovalSettings = Field(default_factory=ApprovalSettings)
    telegram: ProjectTelegram = Field(default_factory=ProjectTelegram)
    management: ManagementSettings = Field(default_factory=ManagementSettings)
    autopilot: AutopilotSettings = Field(default_factory=AutopilotSettings)
    quality: QualitySettings = Field(default_factory=QualitySettings)
    # Default workflow profile for this project (overrides the workspace default).
    workflow_profile: Profile | None = None
    # Context references always included for this project (relative to repo root).
    context: list[str] = Field(default_factory=list)


class MachineConfig(Strict):
    """Local-only: maps the portable workspace to this machine's paths."""

    schema_version: Literal[1] = 1
    workspace_path: str | None = None
    host_id: str | None = None
    project_paths: dict[str, str] = Field(default_factory=dict)
    # Directories prepended to PATH for agents and verification (e.g. ~/flutter/bin).
    extra_path: list[str] = Field(default_factory=list)


class RegisteredProject(Strict):
    id: str
    name: str
    task_prefix: str


class ProjectRegistry(Strict):
    """Portable registry stored in the workspace (no machine paths)."""

    schema_version: Literal[1] = 1
    projects: list[RegisteredProject] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self) -> ProjectRegistry:
        ids = [p.id for p in self.projects]
        prefixes = [p.task_prefix for p in self.projects]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate project id in registry")
        if len(set(prefixes)) != len(prefixes):
            raise ValueError("duplicate task prefix in registry")
        return self


# ---------------------------------------------------------------- loading


def load_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a YAML mapping")
    return data


def parse_model[M: BaseModel](model: type[M], path: Path) -> M:
    from pydantic import ValidationError as PydValidationError

    try:
        return model.model_validate(load_yaml(path))
    except PydValidationError as exc:
        raise ConfigError(f"invalid configuration in {path}:\n{exc}") from exc


def dump_yaml(data: BaseModel | dict[str, Any]) -> str:
    raw = data.model_dump(mode="json", exclude_none=True) if isinstance(data, BaseModel) else data
    return yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)


# ---------------------------------------------------------------- merging


def effective_execution(ws: WorkspaceConfig, proj: ProjectConfig | None) -> ExecutionSettings:
    """Merge restrictively. Numeric limits take the minimum, permissions require both."""
    base = ws.execution.model_copy()
    base.autonomy_level = ws.workspace.default_autonomy_level
    if proj is None:
        return base
    o = proj.execution
    out = base.model_copy()
    if o.autonomy_level is not None:
        out.autonomy_level = min(base.autonomy_level, o.autonomy_level)
    for name in (
        "max_agent_calls",
        "max_repair_iterations",
        "max_review_iterations",
        "max_duration_minutes",
        "timeout_seconds",
    ):
        val = getattr(o, name)
        if val is not None:
            setattr(out, name, min(getattr(base, name), val))
    # isolation can only be turned on, permissions can only be turned off
    out.isolate_worktree = (
        base.isolate_worktree or bool(o.isolate_worktree) or proj.git.isolate_worktree
    )
    # Local commits only touch the isolated run branch, so the project may opt in.
    if o.allow_local_commits is not None:
        out.allow_local_commits = o.allow_local_commits
    # The owner chooses how much the agents may do, per workspace or per project.
    if o.agent_access is not None:
        out.agent_access = o.agent_access
    # Pushing and merging are never enabled by a project alone.
    out.allow_push = base.allow_push and bool(o.allow_push)
    out.auto_merge = False  # Level 3 integration is not implemented; never auto-merge.
    return out


def effective_approval(ws: WorkspaceConfig, proj: ProjectConfig | None) -> ApprovalSettings:
    if proj is None:
        return ws.approval
    merged = {k: bool(v or getattr(proj.approval, k)) for k, v in ws.approval.model_dump().items()}
    return ApprovalSettings(**merged)


def effective_agent(ws: WorkspaceConfig, proj: ProjectConfig | None, role: str) -> AgentAssignment:
    if proj is not None and role in proj.agents:
        return proj.agents[role]
    if role in ws.agents:
        return ws.agents[role]
    return AgentAssignment(provider="mock")


def remote_execution_allowed(ws: WorkspaceConfig, proj: ProjectConfig | None) -> bool:
    tg = ws.telegram
    if not (tg.enabled and tg.allow_remote_execution):
        return False
    if proj is None:
        return True
    return proj.telegram.enabled and proj.telegram.allow_remote_execution


def remote_merge_allowed(ws: WorkspaceConfig, proj: ProjectConfig | None) -> bool:
    """Remote merge needs remote approval, plus the workspace-wide merge switch or this
    project's own switch."""
    tg = ws.telegram
    if not (tg.enabled and tg.allow_remote_approval):
        return False
    if tg.allow_remote_merge:
        return proj is None or proj.telegram.enabled
    return proj is not None and proj.telegram.enabled and proj.telegram.allow_remote_merge


def resolve_workflow(
    ws: WorkspaceConfig,
    proj: ProjectConfig | None,
    profile: str | None = None,
    workflow: str | None = None,
) -> str:
    """Explicit workflow > explicit profile > project profile > workspace default (fast)."""
    if workflow:
        return workflow
    chosen = profile or (proj.workflow_profile if proj else None) or ws.workspace.default_profile
    if chosen not in PROFILE_WORKFLOWS:
        raise ConfigError(f"unknown profile {chosen!r}; use fast, tested, standard or strict")
    return PROFILE_WORKFLOWS[chosen]
