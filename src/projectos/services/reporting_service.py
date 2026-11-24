"""Reports and dashboards derived only from actual tasks, runs, and decisions.

No percentages, deadlines, or costs are invented. Unknown values are shown as unknown.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from projectos.core.decision_manager import DecisionManager
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ProjectOSError
from projectos.models.decision import DecisionRequest
from projectos.models.task import Task, TaskStatus
from projectos.services.workspace_service import App, ProjectHandle

OPEN = {
    TaskStatus.BACKLOG,
    TaskStatus.READY,
    TaskStatus.IN_PROGRESS,
    TaskStatus.BLOCKED,
    TaskStatus.AWAITING_DECISION,
    TaskStatus.IN_REVIEW,
    TaskStatus.AWAITING_APPROVAL,
}
ACTIVE_RUNS = (
    "queued",
    "running",
    "pausing",
    "paused",
    "awaiting_decision",
    "awaiting_approval",
    "cancelling",
    "interrupted",
)


@dataclass
class ProjectSnapshot:
    project: ProjectHandle | None
    project_id: str
    name: str
    error: str | None = None
    tasks: list[Task] = field(default_factory=list)
    invalid_tasks: dict[str, list[str]] = field(default_factory=dict)
    runs: list[dict[str, Any]] = field(default_factory=list)
    decisions: list[DecisionRequest] = field(default_factory=list)
    accepted_decisions: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)

    def counts(self) -> Counter[str]:
        return Counter(t.meta.status.value for t in self.tasks)

    def by_status(self, *statuses: TaskStatus) -> list[Task]:
        return [t for t in self.tasks if t.meta.status in statuses]

    def health(self) -> list[str]:
        """Evidence-based indicators (not a score)."""
        out = []
        if self.error:
            return [f"configuration problem: {self.error}"]
        blocked = self.by_status(TaskStatus.BLOCKED)
        if blocked:
            out.append(f"{len(blocked)} blocked task(s)")
        if self.decisions:
            out.append(f"{len(self.decisions)} pending human decision(s)")
        if self.invalid_tasks:
            out.append(f"{len(self.invalid_tasks)} task file(s) fail validation")
        failed = [r for r in self.runs[:10] if r["status"] in ("failed", "blocked")]
        if failed:
            out.append(f"{len(failed)} of the last {min(10, len(self.runs))} runs failed/blocked")
        interrupted = [r for r in self.runs if r["status"] == "interrupted"]
        if interrupted:
            out.append(f"{len(interrupted)} interrupted run(s) need attention")
        return out or ["no issues detected from available evidence"]


def snapshot(app: App, project_id: str) -> ProjectSnapshot:
    reg = {p.id: p for p in app.registry().projects}
    name = reg[project_id].name if project_id in reg else project_id
    try:
        proj = app.project(project_id)
    except ProjectOSError as exc:
        return ProjectSnapshot(None, project_id, name, error=str(exc))
    tm = TaskManager(proj)
    snap = ProjectSnapshot(proj, project_id, proj.name)
    try:
        snap.tasks = tm.all()
        snap.invalid_tasks = {k: v for k, v in tm.validate_all().items() if v}
    except ProjectOSError as exc:
        snap.error = str(exc)
    snap.runs = app.store.list_runs(project=project_id, limit=50)
    snap.decisions = DecisionManager(app.store).pending(project_id)
    if proj.decisions_dir.exists():
        snap.accepted_decisions = sorted(p.stem for p in proj.decisions_dir.glob("DEC-*.md"))
    risks_dir = proj.mgmt / "Risks"
    if risks_dir.exists():
        snap.risks = sorted(p.stem for p in risks_dir.glob("*.md") if p.name != "README.md")
    return snap


def _task_rows(tasks: list[Task]) -> str:
    if not tasks:
        return "_none_\n"
    rows = ["| Task | Title | Status | Priority | Risk |", "|---|---|---|---|---|"]
    for t in tasks:
        title = t.meta.title.replace("|", "\\|")
        rows.append(
            f"| {t.id} | {title} | {t.meta.status.value} | {t.meta.priority} | {t.meta.risk} |"
        )
    return "\n".join(rows) + "\n"


def _run_rows(runs: list[dict[str, Any]]) -> str:
    if not runs:
        return "_none_\n"
    rows = ["| Run | Workflow | Task | Status | Updated |", "|---|---|---|---|---|"]
    for r in runs:
        rows.append(
            f"| {r['id']} | {r['workflow']} | {r.get('task_id') or '—'} | {r['status']} "
            f"| {r['updated_at']} |"
        )
    return "\n".join(rows) + "\n"


def _decision_rows(ds: list[DecisionRequest]) -> str:
    if not ds:
        return "_none_\n"
    return (
        "\n".join(
            f"- **{d.id}** ({d.project}{', ' + d.task_id if d.task_id else ''}, {d.kind}): "
            f"{d.question} — options: {', '.join(o.id for o in d.options)} · resolve with "
            f"`pos decide {d.id} --option <id>`"
            for d in ds
        )
        + "\n"
    )


def project_report(s: ProjectSnapshot, task_link: str = "") -> str:
    """Markdown report for one project. `task_link` prefixes task file links."""
    if s.error:
        return f"# {s.name}\n\n> {s.error}\n"
    c = s.counts()
    counts = ", ".join(f"{k}: {v}" for k, v in sorted(c.items())) or "no tasks"
    active = s.by_status(
        TaskStatus.IN_PROGRESS,
        TaskStatus.IN_REVIEW,
        TaskStatus.AWAITING_DECISION,
        TaskStatus.AWAITING_APPROVAL,
    )
    upcoming = s.by_status(TaskStatus.READY)
    prio = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    upcoming.sort(key=lambda t: (prio.get(t.meta.priority, 9), t.meta.number))
    done = sorted(s.by_status(TaskStatus.DONE), key=lambda t: t.meta.updated_at, reverse=True)
    parts = [
        f"# {s.name} (`{s.project_id}`)",
        "",
        "<!-- Generated by Project OS from task files and runtime state. Do not edit. -->",
        "",
        f"**Task counts:** {counts}",
        "",
        "## Health indicators",
        "",
        *[f"- {h}" for h in s.health()],
        "",
        "## Pending decisions",
        "",
        _decision_rows(s.decisions),
        "## Active tasks",
        "",
        _task_rows(active),
        "## Blocked tasks",
        "",
        _task_rows(s.by_status(TaskStatus.BLOCKED)),
        "## Upcoming (ready)",
        "",
        _task_rows(upcoming[:15]),
        "## Recently completed",
        "",
        _task_rows(done[:10]),
        "## Recent runs",
        "",
        _run_rows(s.runs[:10]),
        "## Accepted decisions",
        "",
        "\n".join(f"- {d}" for d in s.accepted_decisions) or "_none_",
        "",
        "## Risks",
        "",
        "\n".join(f"- {r}" for r in s.risks) or "_none recorded_",
        "",
    ]
    if s.invalid_tasks:
        parts += ["## Task validation problems", ""]
        parts += [f"- {k}: {'; '.join(v)}" for k, v in s.invalid_tasks.items()]
        parts.append("")
    return "\n".join(parts)


def tasks_index(s: ProjectSnapshot) -> str:
    lines = [
        "<!-- Generated by Project OS (`pos sync`). Do not edit: task files in Tasks/ are "
        "the source of truth. -->",
        f"# Tasks — {s.name}",
        "",
    ]
    groups = [
        TaskStatus.IN_PROGRESS,
        TaskStatus.AWAITING_DECISION,
        TaskStatus.IN_REVIEW,
        TaskStatus.AWAITING_APPROVAL,
        TaskStatus.BLOCKED,
        TaskStatus.READY,
        TaskStatus.BACKLOG,
        TaskStatus.DONE,
        TaskStatus.CANCELLED,
    ]
    for st in groups:
        ts = s.by_status(st)
        if not ts:
            continue
        lines += [f"## {st.value.replace('_', ' ').title()} ({len(ts)})", ""]
        lines += [
            f"- [{t.id}](Tasks/{t.id}/task.md) — {t.meta.title} ({t.meta.priority})" for t in ts
        ]
        lines.append("")
    if len(lines) == 3:
        lines.append("_No tasks yet. Create one with `pos task create`._")
    return "\n".join(lines) + "\n"


def portfolio_dashboard(app: App, snaps: list[ProjectSnapshot]) -> str:
    rows = [
        "| Project | Open tasks | Blocked | Awaiting decision/approval | Done | Active runs |"
        " Health |",
        "|---|---|---|---|---|---|---|",
    ]
    for s in snaps:
        c = s.counts()
        open_n = sum(v for k, v in c.items() if TaskStatus(k) in OPEN)
        waiting = c.get("awaiting_decision", 0) + c.get("awaiting_approval", 0)
        active = sum(1 for r in s.runs if r["status"] in ACTIVE_RUNS)
        health = "; ".join(s.health())
        rows.append(
            f"| [[Projects/{s.project_id}/Dashboard\\|{s.name}]] | {open_n} | "
            f"{c.get('blocked', 0)} | {waiting} | {c.get('done', 0)} | {active} | "
            f"{health} |"
        )
    decisions = [d for s in snaps for d in s.decisions]
    runs = sorted((r for s in snaps for r in s.runs), key=lambda r: r["updated_at"], reverse=True)[
        :15
    ]
    blocked = [t for s in snaps for t in s.by_status(TaskStatus.BLOCKED)]
    prio = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    ready = sorted(
        (t for s in snaps for t in s.by_status(TaskStatus.READY)),
        key=lambda t: (prio.get(t.meta.priority, 9), t.meta.created_at),
    )[:15]
    return (
        "\n".join(
            [
                "<!-- Generated by Project OS (`pos sync`). Regenerable; do not edit. -->",
                f"# Portfolio Dashboard — {app.workspace.workspace.name}",
                "",
                "Metrics are counts derived from task files and runtime records only.",
                "",
                "## Projects",
                "",
                *rows,
                "",
                "## Pending human decisions",
                "",
                _decision_rows(decisions),
                "## Blocked tasks",
                "",
                _task_rows(blocked),
                "## Cross-project priorities (ready tasks by priority)",
                "",
                _task_rows(ready),
                "## Recent runs",
                "",
                _run_rows(runs),
            ]
        )
        + "\n"
    )
