"""Explicit protected-path grants for one run or one task (global configuration unchanged).

Grants name exact paths that the policy classifies as protected (never prohibited ones), are
audited, and expire with their run/task or after a fixed time (core/path_permissions.py).
"""

from __future__ import annotations

from typing import Any

from projectos.core import path_permissions as pperm
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ConflictError
from projectos.models.run import Checkpoint, RunStatus
from projectos.services.override_service import MUTABLE_RUN_STATUSES
from projectos.services.workspace_service import App


def _paths(app: App, project: str, paths: list[str]) -> list[str]:
    mgmt = app.project(project).config.project.management_dir
    return [pperm.check_grantable(p, mgmt) for p in paths]


def grant(
    app: App,
    target: str,
    paths: list[str],
    *,
    reason: str,
    actor: str,
    channel: str,
    ttl_hours: int = pperm.DEFAULT_TTL_HOURS,
) -> list[dict[str, Any]]:
    target = target.upper()
    if target.startswith("RUN-"):
        run = app.store.get_run(target)
        clean = _paths(app, run["project"], paths)
        if RunStatus(run["status"]) not in MUTABLE_RUN_STATUSES:
            raise ConflictError(f"{target} is {run['status']}; grants apply to unfinished runs")
        cp = Checkpoint.model_validate_json(run["checkpoint"])
        new = [
            pperm.make_grant(
                p,
                reason=reason,
                scope=f"run:{target}",
                by=actor,
                channel=channel,
                ttl_hours=ttl_hours,
            )
            for p in clean
        ]
        cp.path_grants = [g for g in cp.path_grants if g["path"] not in clean] + new
        cp.path_denied = [p for p in cp.path_denied if p not in clean]
        app.store.update_run(target, checkpoint=cp)
    else:
        proj = app.project_for_task(target)
        clean = _paths(app, proj.id, paths)
        tm = TaskManager(proj)
        task = tm.load(target)
        new = [
            pperm.make_grant(
                p,
                reason=reason,
                scope=f"task:{target}",
                by=actor,
                channel=channel,
                ttl_hours=ttl_hours,
            )
            for p in clean
        ]
        task.meta.path_grants = [g for g in task.meta.path_grants if g["path"] not in clean] + new
        tm.save(task)
    _audit(app, "path.authorize", actor, channel, target, {"paths": clean, "reason": reason})
    return new


def revoke(app: App, target: str, paths: list[str], *, actor: str, channel: str) -> int:
    target = target.upper()
    drop = {pperm.normalize(p) for p in paths}
    if target.startswith("RUN-"):
        run = app.store.get_run(target)
        cp = Checkpoint.model_validate_json(run["checkpoint"])
        before = len(cp.path_grants)
        cp.path_grants = [g for g in cp.path_grants if g["path"] not in drop]
        app.store.update_run(target, checkpoint=cp)
        removed = before - len(cp.path_grants)
    else:
        tm = TaskManager(app.project_for_task(target))
        task = tm.load(target)
        before = len(task.meta.path_grants)
        task.meta.path_grants = [g for g in task.meta.path_grants if g["path"] not in drop]
        tm.save(task)
        removed = before - len(task.meta.path_grants)
    _audit(app, "path.revoke", actor, channel, target, {"paths": sorted(drop)})
    return removed


def listing(app: App, target: str) -> list[dict[str, Any]]:
    target = target.upper()
    if target.startswith("RUN-"):
        cp = app.store.run_checkpoint(target)
        grants = list(cp.path_grants)
    else:
        grants = list(TaskManager(app.project_for_task(target)).load(target).meta.path_grants)
    return [{**g, "active": pperm.is_active(g)} for g in grants]


def _audit(
    app: App, action: str, actor: str, channel: str, target: str, detail: dict[str, Any]
) -> None:
    app.store.audit(
        actor=actor, channel=channel, action=action, target=target, allowed=True, detail=detail
    )
