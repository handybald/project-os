"""Human provider overrides for one run or one task (global configuration unchanged).

An override may only name a provider that the configuration already authorizes for some role
(any role's pool or fallback, workspace or project), that is installed, and that has the
capabilities of the role's access mode. Security policies are unchanged: the provider runs with
the same sandbox/permission flags as any other invocation.
"""

from __future__ import annotations

from typing import Any

from projectos.config import effective_agent
from projectos.core.routing import installed
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ConflictError, ValidationError
from projectos.models.run import Checkpoint, RunStatus
from projectos.services.workspace_service import App, ProjectHandle

ROLES = ("manager", "architect", "developer", "qa", "reviewer", "curator", "portfolio")
MUTABLE_RUN_STATUSES = {
    RunStatus.QUEUED,
    RunStatus.PAUSED,
    RunStatus.INTERRUPTED,
    RunStatus.BLOCKED,
    RunStatus.FAILED,
    RunStatus.AWAITING_DECISION,
    RunStatus.AWAITING_APPROVAL,
}


def authorized_providers(app: App, proj: ProjectHandle) -> set[str]:
    out: set[str] = set()
    roles = set(ROLES) | set(app.workspace.agents) | set(proj.config.agents)
    for role in roles:
        a = effective_agent(app.workspace, proj.config, role)
        out |= set(a.pool()) | set(a.fallbacks())
    return out


def parse(specs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for spec in specs or []:
        role, sep, provider = spec.partition("=")
        role, provider = role.strip().lower(), provider.strip().lower()
        if not sep or not role or not provider:
            raise ValidationError(f"expected ROLE=PROVIDER, got {spec!r}")
        out[role] = provider
    return out


def validate(app: App, proj: ProjectHandle, overrides: dict[str, str]) -> None:
    allowed = authorized_providers(app, proj)
    for provider in overrides.values():
        if provider == "auto":
            continue
        if provider not in allowed:
            raise ValidationError(
                f"{provider} is not an authorized provider here (configured: "
                f"{', '.join(sorted(allowed))}); add it with `pos workspace configure` first"
            )
        if not installed(provider):
            raise ValidationError(f"{provider} is not installed")


def set_for_run(
    app: App, run_id: str, overrides: dict[str, str], *, actor: str, channel: str
) -> Checkpoint:
    run = app.store.get_run(run_id)
    proj = app.project(run["project"])
    validate(app, proj, overrides)
    if RunStatus(run["status"]) not in MUTABLE_RUN_STATUSES:
        raise ConflictError(f"{run_id} is {run['status']}; pause it before changing providers")
    cp = Checkpoint.model_validate_json(run["checkpoint"])
    for role, provider in overrides.items():
        if provider == "auto":
            cp.provider_overrides.pop(role, None)
            cp.providers.pop(role, None)
        else:
            cp.provider_overrides[role] = provider
            cp.providers[role] = provider
    app.store.update_run(run_id, checkpoint=cp)
    _audit(app, actor, channel, run_id, overrides)
    return cp


def set_for_task(
    app: App, task_id: str, overrides: dict[str, str], *, actor: str, channel: str
) -> dict[str, Any]:
    proj = app.project_for_task(task_id)
    validate(app, proj, overrides)
    tm = TaskManager(proj)
    task = tm.load(task_id)
    providers = dict(task.meta.providers)
    for role, provider in overrides.items():
        if provider == "auto":
            providers.pop(role, None)
        else:
            providers[role] = provider
    task.meta.providers = providers
    tm.save(task)
    _audit(app, actor, channel, task_id, overrides)
    return providers


def _audit(app: App, actor: str, channel: str, target: str, overrides: dict[str, str]) -> None:
    app.store.audit(
        actor=actor,
        channel=channel,
        action="provider.override",
        target=target,
        allowed=True,
        detail=overrides,
    )
