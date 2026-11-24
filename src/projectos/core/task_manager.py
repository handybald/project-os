"""Task persistence and lifecycle. Task files (Markdown) are the source of truth.

Layout: <mgmt>/Tasks/<ID>/task.md (+ plan.md, review.md, verification.md, handoff.md).
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pydantic import ValidationError as PydValidationError

from projectos.exceptions import InvalidTransitionError, NotFoundError, ValidationError
from projectos.models.task import (
    REQUIRED_SECTIONS,
    TASK_ID_RE,
    Task,
    TaskMeta,
    TaskStatus,
    can_transition,
    utcnow,
)
from projectos.security import safe_join
from projectos.services.workspace_service import ProjectHandle
from projectos.storage.markdown import (
    atomic_write,
    join_frontmatter,
    parse_sections,
    read_document,
    render_sections,
)

DEFAULT_SECTION_TEXT = {
    "Objective": "",
    "Context": "",
    "Scope": "",
    "Out of Scope": "",
    "Requirements": "",
    "Acceptance Criteria": "",
    "Implementation Plan": "_To be produced during planning._",
    "Risks and Constraints": "",
    "Verification": "_Evidence is recorded in verification.md by Project OS._",
    "Execution Summary": "_Not started._",
    "Definition of Done": "- All acceptance criteria have verification evidence.\n"
    "- Changes reviewed and approved by a human.",
}


class TaskManager:
    def __init__(self, project: ProjectHandle) -> None:
        self.project = project
        self.dir = project.tasks_dir

    # ----------------------------------------------------- locking / paths
    @contextmanager
    def _lock(self) -> Iterator[None]:
        self.dir.mkdir(parents=True, exist_ok=True)
        # Lock lives in the git-ignored .projectos/runtime/ so it never shows up in `git status`.
        runtime = self.project.root / ".projectos" / "runtime"
        runtime.mkdir(parents=True, exist_ok=True)
        lock_path = runtime / "tasks.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def task_dir(self, task_id: str) -> Path:
        if not TASK_ID_RE.match(task_id):
            raise ValidationError(f"invalid task id {task_id!r}")
        return safe_join(self.dir, task_id)

    def task_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "task.md"

    # ----------------------------------------------------- read
    def load(self, task_id: str) -> Task:
        path = self.task_path(task_id)
        if not path.exists():
            raise NotFoundError(f"task {task_id} not found in {self.project.id}")
        return self.parse(path)

    def parse(self, path: Path) -> Task:
        meta_raw, body = read_document(path)
        try:
            meta = TaskMeta.model_validate(meta_raw)
        except PydValidationError as exc:
            raise ValidationError(f"{path}: invalid task frontmatter:\n{exc}") from exc
        return Task(meta=meta, sections=parse_sections(body))

    def all(self) -> list[Task]:
        if not self.dir.exists():
            return []
        tasks = []
        for d in sorted(self.dir.iterdir()):
            p = d / "task.md"
            if d.is_dir() and p.exists() and TASK_ID_RE.match(d.name):
                tasks.append(self.parse(p))
        return sorted(tasks, key=lambda t: t.meta.number)

    # ----------------------------------------------------- validate
    def validate(self, task: Task, all_tasks: list[Task] | None = None) -> list[str]:
        problems: list[str] = []
        m = task.meta
        if m.project != self.project.id:
            problems.append(f"project is {m.project!r}, expected {self.project.id!r}")
        if m.prefix != self.project.prefix:
            problems.append(
                f"id prefix {m.prefix} does not match project prefix {self.project.prefix}"
            )
        missing = [s for s in REQUIRED_SECTIONS if s not in task.sections]
        if missing:
            problems.append(f"missing sections: {', '.join(missing)}")
        if (
            m.status in (TaskStatus.READY, TaskStatus.IN_PROGRESS)
            and not task.acceptance_criteria()
        ):
            problems.append("ready/in-progress tasks need at least one acceptance criterion")
        if m.id in m.dependencies:
            problems.append("task depends on itself")
        tasks = all_tasks if all_tasks is not None else self.all()
        known = {t.id for t in tasks} | {m.id}
        for dep in m.dependencies:
            if dep.split("-")[0] == self.project.prefix and dep not in known:
                problems.append(f"unknown dependency {dep}")
        cycle = find_cycle({**{t.id: t.meta.dependencies for t in tasks}, m.id: m.dependencies})
        if cycle:
            problems.append("dependency cycle: " + " -> ".join(cycle))
        if m.status == TaskStatus.DONE and not (self.task_dir(m.id) / "verification.md").exists():
            problems.append("task is done but has no verification evidence (verification.md)")
        return problems

    def validate_all(self) -> dict[str, list[str]]:
        tasks = self.all()
        return {t.id: self.validate(t, tasks) for t in tasks}

    # ----------------------------------------------------- write
    def _next_id(self) -> str:
        nums = [0]
        if self.dir.exists():
            for d in self.dir.iterdir():
                m = TASK_ID_RE.match(d.name)
                if m and m.group("prefix") == self.project.prefix:
                    nums.append(int(m.group("num")))
        return f"{self.project.prefix}-{max(nums) + 1:03d}"

    def create(
        self,
        *,
        title: str,
        objective: str = "",
        task_type: str = "feature",
        priority: str = "medium",
        risk: str = "medium",
        status: str = "backlog",
        acceptance_criteria: list[str] | None = None,
        dependencies: list[str] | None = None,
        sections: dict[str, str] | None = None,
        assigned_role: str = "developer",
        milestone: str | None = None,
    ) -> Task:
        with self._lock():
            task_id = self._next_id()
            try:
                meta = TaskMeta(
                    id=task_id,
                    title=title,
                    project=self.project.id,
                    type=task_type,  # type: ignore[arg-type]
                    priority=priority,  # type: ignore[arg-type]
                    risk=risk,  # type: ignore[arg-type]
                    status=TaskStatus(status),
                    dependencies=dependencies or [],
                    assigned_role=assigned_role,
                    milestone=milestone,
                )
            except (PydValidationError, ValueError) as exc:
                raise ValidationError(f"invalid task: {exc}") from exc
            body = dict(DEFAULT_SECTION_TEXT)
            body["Objective"] = objective or title
            if acceptance_criteria:
                body["Acceptance Criteria"] = "\n".join(f"- [ ] {c}" for c in acceptance_criteria)
            for k, v in (sections or {}).items():
                if k not in body:
                    raise ValidationError(f"unknown section {k!r}")
                body[k] = v
            task = Task(meta=meta, sections=body)
            problems = [p for p in self.validate(task) if not p.startswith("ready/in-progress")]
            if (
                meta.status in (TaskStatus.READY, TaskStatus.IN_PROGRESS)
                and not task.acceptance_criteria()
            ):
                problems.append("ready tasks need at least one acceptance criterion")
            if problems:
                raise ValidationError("; ".join(problems))
            self._write(task)
            return task

    def _write(self, task: Task) -> None:
        meta = task.meta.model_dump(mode="json")
        atomic_write(
            self.task_path(task.id), join_frontmatter(meta, render_sections(task.sections))
        )

    def save(self, task: Task) -> Task:
        task.meta.updated_at = utcnow()
        with self._lock():
            self._write(task)
        return task

    def transition(
        self, task_id: str, status: TaskStatus | str, *, force: bool = False, **fields: Any
    ) -> Task:
        dst = TaskStatus(status)
        with self._lock():
            task = self.load(task_id)
            src = task.meta.status
            if not force and not can_transition(src, dst):
                raise InvalidTransitionError(f"{task_id}: cannot move from {src} to {dst}")
            if dst == TaskStatus.DONE and not (self.task_dir(task_id) / "verification.md").exists():
                raise InvalidTransitionError(
                    f"{task_id}: cannot mark done without verification evidence (verification.md)"
                )
            if dst in (TaskStatus.IN_PROGRESS,) and src in (TaskStatus.BACKLOG, TaskStatus.READY):
                blockers = self._unfinished_dependencies(task)
                if blockers:
                    raise InvalidTransitionError(
                        f"{task_id}: dependencies not done: {', '.join(blockers)}"
                    )
            task.meta.status = dst
            for k, v in fields.items():
                setattr(task.meta, k, v)
            task.meta.updated_at = utcnow()
            self._write(task)
            return task

    def _unfinished_dependencies(self, task: Task) -> list[str]:
        out = []
        for dep in task.meta.dependencies:
            if dep.split("-")[0] != self.project.prefix:
                continue  # cross-project deps are advisory
            try:
                if self.load(dep).meta.status != TaskStatus.DONE:
                    out.append(dep)
            except NotFoundError:
                out.append(dep)
        return out

    def update_section(self, task_id: str, heading: str, content: str) -> Task:
        if heading not in REQUIRED_SECTIONS:
            raise ValidationError(f"unknown section {heading!r}")
        with self._lock():
            task = self.load(task_id)
            task.sections[heading] = content.strip()
            task.meta.updated_at = utcnow()
            self._write(task)
            return task

    def write_artifact(self, task_id: str, name: str, content: str) -> Path:
        if name not in ("plan.md", "review.md", "verification.md", "handoff.md"):
            raise ValidationError(f"unsupported task artifact {name!r}")
        path = safe_join(self.task_dir(task_id), name)
        atomic_write(path, content)
        return path


def find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    """Return one dependency cycle as a path, or None."""
    WHITE, GREY, BLACK = 0, 1, 2
    color = dict.fromkeys(graph, WHITE)
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        color[node] = GREY
        stack.append(node)
        for nxt in graph.get(node, []):
            if nxt not in graph:
                continue
            if color[nxt] == GREY:
                return [*stack[stack.index(nxt) :], nxt]
            if color[nxt] == WHITE:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        color[node] = BLACK
        return None

    for n in list(graph):
        if color[n] == WHITE:
            found = visit(n)
            if found:
                return found
    return None
