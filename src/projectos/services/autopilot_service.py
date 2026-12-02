"""Autopilot: the daemon starts the next eligible task of a project by itself.

Humans are only asked what the workflow already asks them: decisions (raised by the Manager
or Project OS) and integration approvals. Rules, per project with `autopilot.enabled`:

- one task at a time: nothing starts while a run of the project is queued, running, paused,
  interrupted or awaiting a decision (a run awaiting integration approval does not block);
- a task is eligible when it is `ready` (or `backlog` with `include_backlog`), every
  dependency is done AND merged (runs start from the target branch), it has no pending
  backlog product question (a stopped run moves its task to `blocked`, so it is never retried
  automatically; setting it back to `ready` is the human's go-ahead);
- highest priority first, then lowest id; at most `max_runs_per_day` starts per project;
- the project's policies still apply (autonomy level 0 forbids it; budgets, gates, path and
  capability rules are unchanged).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from projectos.config import resolve_workflow
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ProjectOSError
from projectos.models.task import Task, TaskStatus
from projectos.services.workspace_service import App, ProjectHandle

BUSY = {"queued", "running", "pausing", "paused", "interrupted", "awaiting_decision", "cancelling"}
ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}
ORIGIN = "autopilot"


def _runs(app: App, project: str) -> list[dict[str, Any]]:
    return app.store.list_runs(project=project, limit=500)


def _pending_question_tasks(app: App, project: str) -> set[str]:
    out: set[str] = set()
    for d in app.store.list_decisions(status="pending", project=project):
        if d.scope.startswith("backlog:"):
            out |= {t for t in d.scope.removeprefix("backlog:").split(",") if t}
    return out


def candidates(app: App, proj: ProjectHandle) -> tuple[list[Task], dict[str, str]]:
    """Eligible tasks in start order, and {task id: why it is skipped} for the rest."""
    cfg = proj.config.autopilot
    tasks = {t.meta.id: t for t in TaskManager(proj).all()}
    questions = _pending_question_tasks(app, proj.id)
    wanted = {TaskStatus.READY} | ({TaskStatus.BACKLOG} if cfg.include_backlog else set())
    ok: list[Task] = []
    skipped: dict[str, str] = {}
    for tid, t in tasks.items():
        if t.meta.status not in wanted:
            continue
        unmet = [
            d
            for d in t.meta.dependencies
            if d not in tasks
            or tasks[d].meta.status != TaskStatus.DONE
            # done but its branch not merged yet: the next run would not contain it
            or tasks[d].meta.integration in ("pending", "approved", "rejected")
        ]
        if unmet:
            skipped[tid] = "waits for " + ", ".join(unmet) + " (done and merged)"
        elif tid in questions:
            skipped[tid] = "open product question (pos decisions)"
        elif not t.sections.get("Acceptance Criteria", "").strip():
            skipped[tid] = "no acceptance criteria"
        else:
            ok.append(t)
    ok.sort(key=lambda t: (ORDER.get(t.meta.priority, 9), t.meta.id))
    return ok, skipped


def started_today(app: App, project: str) -> int:
    today = datetime.now(UTC).date().isoformat()
    return sum(
        1
        for r in _runs(app, project)
        if r.get("origin") == ORIGIN and str(r.get("created_at", "")).startswith(today)
    )


def status(app: App, project: str) -> dict[str, Any]:
    proj = app.project(project)
    ok, skipped = candidates(app, proj)
    busy = [r["id"] for r in _runs(app, project) if r["status"] in BUSY]
    return {
        "enabled": proj.config.autopilot.enabled,
        "include_backlog": proj.config.autopilot.include_backlog,
        "max_runs_per_day": proj.config.autopilot.max_runs_per_day,
        "started_today": started_today(app, project),
        "busy": busy,
        "next": [t.meta.id for t in ok],
        "skipped": skipped,
    }


def tick(app: App, orch: Any) -> list[str]:
    """Start at most one run per enabled project. Returns the started run ids."""
    started: list[str] = []
    for pid in app.project_ids():
        try:
            proj = app.project(pid)
        except ProjectOSError:
            continue
        cfg = proj.config.autopilot
        if not cfg.enabled:
            continue
        if any(r["status"] in BUSY for r in _runs(app, pid)):
            continue
        if started_today(app, pid) >= cfg.max_runs_per_day:
            continue
        ok, _ = candidates(app, proj)
        if not ok:
            continue
        task = ok[0]
        try:
            workflow = resolve_workflow(app.workspace, proj.config, cfg.profile)
            rid = orch.create_run(pid, workflow, task_id=task.meta.id, origin=ORIGIN)
        except ProjectOSError as exc:
            app.store.audit(
                actor=ORIGIN,
                channel=ORIGIN,
                action="autopilot.skip",
                target=task.meta.id,
                allowed=False,
                detail={"reason": str(exc)[:300]},
            )
            continue
        app.store.audit(
            actor=ORIGIN,
            channel=ORIGIN,
            action="autopilot.start",
            target=rid,
            allowed=True,
            detail={"task": task.meta.id, "workflow": workflow},
        )
        orch._emit(
            "autopilot.started",
            app.store.get_run(rid),
            f"autopilot started {rid}: {task.meta.id} {task.meta.title[:120]} "
            f"(pos autopilot off {pid} to stop)",
        )
        started.append(rid)
    return started
