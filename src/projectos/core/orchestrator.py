"""Deterministic workflow engine.

The engine — never an agent — decides transitions, permissions, gates, and limits.
Agents supply structured results; any result that is invalid or not permitted in the
current state is treated as a failure. A checkpoint is persisted before and after every
state, so runs survive restarts and pause/resume at well-defined points.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError as PydValidationError

from projectos.adapters import get_adapter
from projectos.adapters.base import AgentRequest
from projectos.config import (
    ComponentSettings,
    ProjectConfig,
    dump_yaml,
    effective_agent,
    effective_approval,
    effective_execution,
    parse_model,
)
from projectos.core import capabilities, components, context_snapshot
from projectos.core import path_permissions as pperm
from projectos.core.context_builder import ContextBuilder
from projectos.core.decision_manager import DecisionManager
from projectos.core.event_bus import EventBus
from projectos.core.policy_engine import PolicyEngine, classify_project_path, path_policy
from projectos.core.routing import NoCapableProvider, ProviderRouter
from projectos.core.task_manager import TaskManager
from projectos.daemon.process_manager import run_process, scrubbed_env
from projectos.exceptions import (
    ConfigError,
    ConflictError,
    GitError,
    InvalidTransitionError,
    NotFoundError,
    PolicyViolation,
    RevisionSuggested,
    ValidationError,
)
from projectos.integrations import git
from projectos.models.decision import DecisionOption, DecisionRequest
from projectos.models.event import Event
from projectos.models.result import AgentResult, ResultStatus, result_json_schema
from projectos.models.run import TERMINAL_RUN_STATUSES, Checkpoint, RunStatus
from projectos.models.task import Task, TaskStatus
from projectos.models.workflow import RETURN, StateDef, WorkflowDef
from projectos.security import (
    diff_secret_findings,
    findings_fingerprint,
    redact,
    safe_join,
)
from projectos.services.workspace_service import App, ProjectHandle
from projectos.storage.markdown import atomic_write
from projectos.storage.sqlite import iso

log = logging.getLogger(__name__)

HARNESS_PAUSE = {ResultStatus.AUTHENTICATION_REQUIRED, ResultStatus.RATE_LIMITED}
WRITE_SAFE_RECOVERY = {"deterministic", "policy"}


def load_workflow(
    name: str, project: ProjectHandle | None, workspace_root: Path | None
) -> WorkflowDef:
    if not name.replace("-", "").isalnum():
        raise ValidationError(f"invalid workflow name {name!r}")
    candidates: list[tuple[str, str]] = []
    if project:
        p = project.root / ".projectos" / "workflows" / f"{name}.yaml"
        if p.exists():
            candidates.append((str(p), p.read_text(encoding="utf-8")))
    if workspace_root:
        p = workspace_root / "Workflows" / f"{name}.yaml"
        if p.exists():
            candidates.append((str(p), p.read_text(encoding="utf-8")))
    res = resources.files("projectos.resources").joinpath("workflows", f"{name}.yaml")
    if res.is_file():
        candidates.append((f"builtin:{name}", res.read_text(encoding="utf-8")))
    if not candidates:
        raise NotFoundError(f"workflow {name!r} not found")
    source, text = candidates[0]
    try:
        return WorkflowDef.model_validate(yaml.safe_load(text))
    except (PydValidationError, yaml.YAMLError) as exc:
        raise ConfigError(f"invalid workflow {source}:\n{exc}") from exc


def builtin_workflows() -> list[str]:
    root = resources.files("projectos.resources").joinpath("workflows")
    return sorted(p.name[:-5] for p in root.iterdir() if p.name.endswith(".yaml"))


_DIAG_RE = re.compile(
    r"(?i)(\berror\b|\bwarning\b|\bfail(ed|ure)?\b|exception|traceback|assert|"
    r"\bundefined\b|not found|cannot|could not|\bE\d{3,}\b|^\s*E\s)"
)


LOCKFILES = {
    "pubspec.yaml": "pubspec.lock",
    "package.json": "package-lock.json",
    "pyproject.toml": "uv.lock",
    "Cargo.toml": "Cargo.lock",
    "go.mod": "go.sum",
    "Gemfile": "Gemfile.lock",
}


def _ignored(cwd: Path, rel: str) -> bool:
    if _tracked_at(cwd, "HEAD", rel):
        return False
    proc = subprocess.run(
        ["git", "check-ignore", "-q", "--no-index", "--", rel], cwd=cwd, capture_output=True
    )
    return proc.returncode == 0


_LINECOL = re.compile(r":\d+(:\d+)?")
_TEST_PREFIX = re.compile(r"^\d\d:\d\d \+\d+(?: ~\d+)?(?: -\d+)?: ")


def _norm_diags(text: str, root: str) -> list[str]:
    """Diagnostic lines normalized for comparison across checkouts (paths, line numbers,
    test counters removed). Duplicates are kept so a worsened failure is detected."""
    out: list[str] = []
    for ln in text.splitlines():
        if not _DIAG_RE.search(ln) or ln.lstrip().startswith("info"):
            continue
        ln = _TEST_PREFIX.sub("", ln.replace(root + "/", "").replace(root, "")).strip()
        out.append(_LINECOL.sub("", ln))
    return out


def _tracked_at(cwd: Path, commit: str, rel: str) -> bool:
    return bool(git.git(cwd, "ls-tree", "--name-only", commit, "--", rel, check=False).strip())


_PROJECT_FRAME_RE = re.compile(r"(?:file://)?\S*/(?:test|tests|lib|src)/\S+?:\d+")
_FRAMEWORK_FRAME_RE = re.compile(
    r"package:(?:flutter|flutter_test|test_api|stack_trace|async|matcher|mockito)\b|\(dart:|site-packages/"
)
_FAILED_TEST_RE = re.compile(r"\[E\]\s*$|^\s*FAILED\b|^\s*✗|^\s*not ok\b")
# Test-runner progress lines of passing tests (e.g. Flutter "00:14 +3 -6: path: name").
_PROGRESS_RE = re.compile(r"^\d\d:\d\d \+\d+(?: ~\d+)?(?: -\d+)?: ")


def digest_output(text: str, limit: int = 4000) -> str:
    """Diagnostic lines first (errors/failures), then the tail — so a long list of
    infos or passing tests can never hide the actual failure.

    Each diagnostic line keeps the two lines that follow it (frameworks often print the
    actual message on the next line, e.g. Flutter's "The following assertion was thrown…"),
    plus failing-test names and stack frames in the project's own files. Repeated identical
    lines (the same failure in several tests) appear once."""
    lines = text.splitlines()
    failing = _failure_blocks(lines)
    picked: list[int] = []
    for i, ln in enumerate(lines):
        if _FAILED_TEST_RE.search(ln) or (
            _PROJECT_FRAME_RE.search(ln) and not _FRAMEWORK_FRAME_RE.search(ln)
        ):
            picked.append(i)
        elif _DIAG_RE.search(ln):
            picked.append(i)
            picked += [j for j in range(i + 1, min(i + 3, len(lines))) if lines[j].strip()]
    diag: list[str] = []
    seen: set[str] = set(failing)
    for i in sorted(set(picked)):
        ln = lines[i]
        if ln in seen or _FRAMEWORK_FRAME_RE.search(ln):
            continue
        if (
            _PROGRESS_RE.match(ln)
            and not _FAILED_TEST_RE.search(ln)
            and "Some tests failed" not in ln
        ):
            continue
        seen.add(lines[i])
        diag.append(lines[i])
    diag = diag[:60]
    tail = "\n".join(lines[-15:])
    head = "\n".join(diag)
    out = f"[diagnostic lines]\n{head}\n[last lines]\n{tail}" if diag else tail
    if failing:
        # The failing tests come first: app logs printing ERROR/failed (often expected, from
        # passing tests) must never push the real failure past the limit.
        out = "[failing tests]\n" + "\n".join(failing) + "\n" + out
    return out[: limit - 20] + "\n[...truncated]" if len(out) > limit else out


_FAILING_SUMMARY_RE = re.compile(r"^\s*(Failing tests:|=+ short test summary info =+)\s*$")


def _failure_blocks(lines: list[str], max_blocks: int = 5) -> list[str]:
    """Each failed test with its evidence: the lines it printed since it started (e.g. the
    caught exception) and the failure message after the marker, without framework frames;
    plus the runner's closing list of failing tests."""
    out: list[str] = []
    seen: set[str] = set()

    def keep(ln: str) -> None:
        if (
            ln.strip()
            and ln not in seen
            and not _FRAMEWORK_FRAME_RE.search(ln)
            and "<asynchronous suspension>" not in ln
        ):
            seen.add(ln)
            out.append(ln)

    blocks = 0
    for i, ln in enumerate(lines):
        if _FAILING_SUMMARY_RE.match(ln):
            keep(ln)
            for summary_line in lines[i + 1 : i + 11]:
                # Entries are indented (Flutter) or FAILED/ERROR lines (pytest); anything
                # else (a blank line, other output) ends the list.
                if not summary_line.strip() or not (
                    summary_line[0].isspace() or summary_line.startswith(("FAILED", "ERROR"))
                ):
                    break
                keep(summary_line)
            continue
        if not _FAILED_TEST_RE.search(ln) or blocks >= max_blocks:
            continue
        blocks += 1
        start = i
        while start > 0 and i - start < 24 and not _PROGRESS_RE.match(lines[start - 1]):
            start -= 1
        end = i + 1
        while end < len(lines) and end - i <= 14 and not _PROGRESS_RE.match(lines[end]):
            end += 1
        for block_line in lines[start:end]:
            keep(block_line)
    return out


def _head(text: str, limit: int) -> str:
    """The beginning of a text (diffs read top-down), marked when cut."""
    return text if len(text) <= limit else text[:limit].rsplit("\n", 1)[0] + "\n[… truncated]"


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _validation_reason(exc: Exception) -> str:
    """The human-readable reason of a validation error (not pydantic's trailing help URL)."""
    if isinstance(exc, PydValidationError) and exc.errors():
        return str(exc.errors()[0]["msg"]).removeprefix("Value error, ")
    return str(exc)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Orchestrator:
    def __init__(self, app: App, events: EventBus | None = None, owner: str | None = None) -> None:
        self.app = app
        self.store = app.store
        self.events = events or EventBus(app.store, app.workspace)
        self.decisions = DecisionManager(app.store)
        self.owner = owner or f"{app.host_id}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.cancel_events: dict[str, asyncio.Event] = {}

    # ================================================================== helpers
    def _ctx(self, project_id: str) -> tuple[ProjectHandle, PolicyEngine]:
        proj = self.app.project(project_id)
        ws = self.app.workspace
        ex = effective_execution(ws, proj.config)
        pe = PolicyEngine(ws, proj.config, ex, effective_approval(ws, proj.config))
        return proj, pe

    def _emit(
        self, type_: str, run: dict[str, Any] | None = None, message: str = "", **data: Any
    ) -> None:
        self.events.publish(
            Event(
                type=type_,  # type: ignore[arg-type]
                project=run["project"] if run else data.pop("project", None),
                run_id=run["id"] if run else None,
                task_id=run.get("task_id") if run else None,
                message=redact(message),
                data=data,
            )
        )

    def run_dir(self, run_id: str) -> Path:
        d = self.app.paths.runs_dir / run_id
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        return d

    def _set_task(
        self,
        proj: ProjectHandle,
        task_id: str | None,
        status: TaskStatus,
        force: bool = False,
        **fields: Any,
    ) -> None:
        if not task_id:
            return
        tm = TaskManager(proj)
        try:
            tm.transition(task_id, status, force=force, **fields)
        except InvalidTransitionError as exc:
            log.warning("task status not updated: %s", exc)

    # ================================================================== creation
    @staticmethod
    def _task_ref(proj: ProjectHandle, objective: str) -> str | None:
        """An objective that is just a task id resolves to that task; an unknown task-like
        id is rejected before any task is created or provider invoked."""
        text = objective.strip()
        m = re.fullmatch(r"([A-Za-z][A-Za-z0-9]{1,7})-(\d{1,6})", text)
        if not m:
            return None
        prefix, num = m.group(1).upper(), int(m.group(2))
        ref = f"{prefix}-{num:03d}"
        if prefix != proj.prefix or not (proj.tasks_dir / ref / "task.md").exists():
            raise NotFoundError(
                f"{text!r} looks like a task id but no task {ref} exists in {proj.id} "
                f"(prefix {proj.prefix}). Run an existing task with `--task {proj.prefix}-NNN`, "
                f"or describe the objective in words."
            )
        return ref

    def create_run(
        self,
        project_id: str,
        workflow_name: str,
        *,
        objective: str = "",
        task_id: str | None = None,
        origin: str = "cli",
        idempotency_key: str | None = None,
        independent: bool = False,
    ) -> str:
        proj, pe = self._ctx(project_id)
        wf = load_workflow(workflow_name, proj, self.app.workspace_root)
        writes = any(s.access == "write" for s in wf.states.values() if s.type == "agent")
        decision = pe.can_start_run(origin, writes=writes)
        self.store.audit(
            actor=origin,
            channel=origin,
            action="run.create",
            target=f"{project_id}:{workflow_name}",
            allowed=decision.outcome == "approved",
            detail={"reasons": decision.reasons, "task": task_id},
        )
        if decision.outcome != "approved":
            raise PolicyViolation("; ".join(decision.reasons))
        if idempotency_key:
            existing = self.store.run_by_key(idempotency_key)
            if existing:
                return existing
        tm = TaskManager(proj)
        if not task_id:
            task_id = self._task_ref(proj, objective)
            if task_id:
                objective = ""
        if task_id:
            task_id = task_id.strip().upper()
            task = tm.load(task_id)
            active = [
                r
                for r in self.store.list_runs(project=project_id, limit=500)
                if r["task_id"] == task_id and RunStatus(r["status"]) not in TERMINAL_RUN_STATUSES
            ]
            if active:
                r = active[0]
                hint = {
                    "paused": f"`pos resume {r['id']}`",
                    "interrupted": f"`pos resume {r['id']}`",
                    "awaiting_decision": f"`pos decisions` (run {r['id']})",
                    "awaiting_approval": f"`pos decisions` (run {r['id']})",
                }.get(r["status"], f"`pos run status {r['id']}` or `pos cancel {r['id']}`")
                raise ConflictError(
                    f"{task_id} already has an active run {r['id']} ({r['status']}); use {hint}"
                )
            if task.meta.status == TaskStatus.BACKLOG:
                # Explicitly running a backlog task is the human's go-ahead: promote it.
                if not task.acceptance_criteria():
                    goal = task.sections.get("Objective") or task.meta.title
                    tm.update_section(
                        task_id, "Acceptance Criteria", f"- [ ] The objective is achieved: {goal}"
                    )
                task = tm.transition(task_id, TaskStatus.READY)
                self.store.audit(
                    actor=origin,
                    channel=origin,
                    action="task.promote",
                    target=task_id,
                    allowed=True,
                    detail={"from": "backlog"},
                )
            if task.meta.status not in (TaskStatus.READY, TaskStatus.BLOCKED):
                raise InvalidTransitionError(
                    f"{task_id} is {task.meta.status}; only backlog, ready or blocked tasks "
                    f"can be run"
                )
            objective = objective or task.meta.title
        elif wf.creates_task:
            if not objective.strip():
                raise ValidationError("an objective or --task is required")
            ttype = {
                "bug-fix": "bug",
                "refactoring": "refactor",
                "documentation": "docs",
                "research": "research",
                "code-review": "review",
                "project-health": "research",
            }.get(workflow_name, "feature")
            task = tm.create(
                title=objective.strip().splitlines()[0][:200],
                objective=objective,
                task_type=ttype,
                status="ready",
                acceptance_criteria=[f"The objective is achieved: {objective.strip()}"],
            )
            task_id = task.id
            self._emit("task.created", None, f"{task.id} created", project=project_id, task=task.id)
        if not independent:
            self._route_revision(proj, task_id, objective)
        run_id = self.store.create_run(
            project=project_id,
            workflow=workflow_name,
            objective=objective,
            task_id=task_id,
            checkpoint=Checkpoint(state=wf.initial_state),
            origin=origin,
            idempotency_key=idempotency_key,
        )
        if task_id:
            self._set_task(proj, task_id, TaskStatus.READY, run_id=run_id)
        if workflow_name == "code-review":
            self.target_review(run_id)
        self._emit("run.queued", self.store.get_run(run_id), f"{run_id} queued ({workflow_name})")
        return run_id

    def _route_revision(self, proj: ProjectHandle, task_id: str | None, objective: str) -> None:
        """A request that refers to an existing, revisable implementation (e.g. "fix X in
        RUN-0011") must not start agents in a new, unrelated worktree: they cannot (and must
        not) write to the other run's worktree. Ask the human to revise that run instead."""
        from projectos.services.revision_service import referenced_implementation

        text = objective
        feedback = objective
        if task_id:
            task = TaskManager(proj).load(task_id)
            body = " ".join(
                task.sections.get(h, "") for h in ("Objective", "Context", "Requirements", "Scope")
            )
            text = f"{task.meta.title} {body}"
            feedback = (task.sections.get("Objective") or task.meta.title).strip()
        ref = referenced_implementation(self.app, proj, text)
        if not ref or ref["task"] == task_id:
            return
        what = f"{task_id} refers to" if task_id else "This request refers to"
        raise RevisionSuggested(
            f"{what} {ref['requested']}, the implementation of {ref['task'] or ref['run']} "
            f"(branch {ref['branch']}). Agents of a new run cannot change that worktree. "
            f'To correct it: `pos revise {ref["run"]} "<feedback>"`'
            + (f" (add `--replaces {task_id}` to cancel {task_id})" if task_id else "")
            + ". To run it as independent work anyway, add `--independent`.",
            run_id=ref["run"],
            task_id=task_id,
            feedback=feedback,
        )

    # ================================================================== control
    def request_pause(self, run_id: str, actor: str = "cli") -> str:
        run = self.store.get_run(run_id)
        status = RunStatus(run["status"])
        if status == RunStatus.QUEUED:
            self.store.update_run(
                run_id, status=RunStatus.PAUSED, expected_status=[RunStatus.QUEUED]
            )
            result = "paused"
        elif status == RunStatus.RUNNING:
            self.store.update_run(
                run_id,
                status=RunStatus.PAUSING,
                pause_requested=True,
                expected_status=[RunStatus.RUNNING],
            )
            result = "pausing (will stop at the next safe checkpoint)"
        else:
            raise ConflictError(f"{run_id} is {status.value}; cannot pause")
        self.store.audit(
            actor=actor, channel=actor, action="run.pause", target=run_id, allowed=True
        )
        return result

    def resume_from(
        self, run_id: str, state: str, actor: str = "cli", *, accept_secrets: bool = False
    ) -> str:
        """Explicitly continue a blocked/failed run at the state where it stopped or one of
        that state's direct successors. Keeps the worktree and all previous results."""
        run = self.store.get_run(run_id)
        status = RunStatus(run["status"])
        if status not in (RunStatus.BLOCKED, RunStatus.FAILED):
            raise ConflictError(f"{run_id} is {status.value}; --from is for blocked/failed runs")
        if (
            run["workflow"] == "code-review"
            and Checkpoint.model_validate_json(run["checkpoint"]).review_target is None
        ):
            # Reviews created before review targeting: review the task's branch now.
            self.target_review(run_id)
            run = self.store.get_run(run_id)
        cp = Checkpoint.model_validate_json(run["checkpoint"])
        proj, _ = self._ctx(run["project"])
        wf = load_workflow(run["workflow"], proj, self.app.workspace_root)
        stopped = cp.state
        if wf.states[stopped].type == "terminal":
            # Stopped by a transition into a terminal state: resume relative to the state
            # that led there (e.g. evaluation → blocked allows evaluation/implementation).
            last = next(
                (t for t in reversed(self.store.transitions(run_id)) if t["to_state"] == stopped),
                None,
            )
            if last and last["from_state"] in wf.states:
                stopped = last["from_state"]
        allowed = {stopped, *wf.states[stopped].transitions.values()} - {RETURN}
        allowed = {s for s in allowed if wf.states[s].type != "terminal"}
        if cp.permission_gate:  # stopped at a permission gate: continue at its state
            allowed.add(cp.permission_gate["state"])
        # Deterministic predecessors (e.g. re-run verification before evaluation): no agent.
        allowed |= {
            n
            for n, d in wf.states.items()
            if d.type == "deterministic" and stopped in d.transitions.values()
        }
        if state not in allowed:
            raise ValidationError(
                f"{run_id} stopped at {stopped!r}; resume from one of: {', '.join(sorted(allowed))}"
            )
        restored = ""
        if cp.worktree and not Path(cp.worktree).exists():
            restored = self._restore_worktree(run_id, proj, cp)
        if state == stopped and self.reopen_permission_gate(run_id):
            # Blocked on an authorizable protected-path change: ask for a grant and keep the
            # existing implementation instead of repeating it.
            if run.get("task_id"):
                self._set_task(proj, run["task_id"], TaskStatus.IN_PROGRESS, force=True)
            self._emit("run.resumed", self.store.get_run(run_id), f"{run_id} resumed at {state}")
            return f"queued at {state}: permission request for protected paths (work kept)"
        if accept_secrets:
            cp.accepted_secrets = self._accept_secret_findings(run_id, cp, actor)
        # Requests for paths that can never be granted (e.g. the repository's .git) blocked
        # the run; the human resumed it anyway, so they must not block it again.
        dropped = pperm.drop_ungrantable(cp.last_results, proj.config.project.management_dir)
        cp.state, cp.in_flight, cp.block_reason, cp.pending_decision_id = state, None, None, None
        # A human's explicit go-ahead restarts the loop limits (work and history are kept).
        cp.repair_iterations, cp.review_iterations, cp.state_reviews = 0, 0, {}
        cp.calls_base = cp.agent_calls
        cp.elapsed_base = cp.elapsed_seconds
        self.store.add_transition(run_id, stopped, "resumed_by_human", state)
        self.store.update_run(
            run_id, status=RunStatus.QUEUED, checkpoint=cp, error="", expected_status=[status]
        )
        if run.get("task_id"):
            self._set_task(proj, run["task_id"], TaskStatus.IN_PROGRESS, force=True)
        self.store.audit(
            actor=actor,
            channel=actor,
            action="run.resume_from",
            target=run_id,
            allowed=True,
            detail={"from": stopped, "to": state, "dropped_path_requests": dropped},
        )
        self._emit("run.resumed", self.store.get_run(run_id), f"{run_id} resumed at {state}")
        return f"queued at {state}" + (f"; {restored}" if restored else "")

    def rebase_run(self, run_id: str, ref: str, actor: str = "cli") -> str:
        """Re-cut a run's branch and worktree from another base (e.g. an unmerged feature
        branch a human decided to build on). Only while the run has produced nothing: no
        commits on its branch and no uncommitted changes, so no work can be lost."""
        run = self.store.get_run(run_id)
        status = RunStatus(run["status"])
        if status not in (
            RunStatus.BLOCKED,
            RunStatus.FAILED,
            RunStatus.PAUSED,
            RunStatus.QUEUED,
            RunStatus.INTERRUPTED,
        ):
            raise ConflictError(f"{run_id} is {status.value}; stop it before changing its base")
        proj, _ = self._ctx(run["project"])
        commit = git.git(
            proj.root, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False
        ).strip()
        if not commit:
            raise ValidationError(f"{ref!r} is not a commit, branch or tag in {proj.id}")
        cp = Checkpoint.model_validate_json(run["checkpoint"])
        if cp.worktree and Path(cp.worktree).exists():
            wt = Path(cp.worktree)
            if cp.base_commit and git.head(wt) != cp.base_commit:
                raise ConflictError(
                    f"{run_id} already has commits on {cp.branch}; start a new run with "
                    f"--base {ref} instead"
                )
            dirty = [
                e["path"]
                for e in git.uncommitted_changes(wt)
                if not e["path"].startswith(".projectos/")
            ]
            if dirty:
                raise ConflictError(
                    f"{run_id} has uncommitted changes ({', '.join(dirty[:5])}); its base can "
                    "only change before any work exists"
                )
            git.remove_worktree(proj.root, wt, force=True)
        if cp.branch and git.branch_exists(proj.root, cp.branch):
            if cp.base_commit and git.rev(proj.root, cp.branch) != cp.base_commit:
                raise ConflictError(f"{cp.branch} has commits; refusing to re-cut it")
            git.git(proj.root, "branch", "-D", cp.branch)
        old = cp.base_commit
        cp.base_ref, cp.worktree, cp.branch, cp.base_commit = ref, None, None, None
        self.store.update_run(run_id, checkpoint=cp)
        self.store.audit(
            actor=actor,
            channel=actor,
            action="run.rebase",
            target=run_id,
            allowed=True,
            detail={"ref": ref, "commit": commit, "previous_base": old},
        )
        return commit

    def supersede(self, run_id: str, by: str, actor: str = "cli") -> None:
        """Mark an implementation as replaced by a revision run. A pending integration
        approval is withdrawn (the run stops as cancelled); the branch and worktree stay."""
        run = self.store.get_run(run_id)
        cp = Checkpoint.model_validate_json(run["checkpoint"])
        cp.superseded_by = by
        self.store.audit(
            actor=actor,
            channel=actor,
            action="run.supersede",
            target=run_id,
            allowed=True,
            detail={"by": by},
        )
        if RunStatus(run["status"]) == RunStatus.AWAITING_APPROVAL:
            self.store.add_transition(run_id, cp.state, "revision_requested", "superseded")
            cp.pending_decision_id = None
            self.store.update_run(run_id, checkpoint=cp)
            self.decisions.cancel_for_run(run_id)
            self.store.update_run(
                run_id,
                status=RunStatus.CANCELLED,
                checkpoint=cp,
                error=f"superseded by revision {by}; branch and worktree kept",
                expected_status=[RunStatus.AWAITING_APPROVAL],
            )
        else:
            self.store.update_run(run_id, checkpoint=cp)

    def request_resume(self, run_id: str, actor: str = "cli") -> str:
        run = self.store.get_run(run_id)
        status = RunStatus(run["status"])
        if status not in (RunStatus.PAUSED, RunStatus.INTERRUPTED):
            raise ConflictError(
                f"{run_id} is {status.value}; only paused or interrupted runs can be resumed"
            )
        cp = self.store.run_checkpoint(run_id)
        cp.in_flight, cp.resume_at = None, None
        self.store.update_run(
            run_id,
            status=RunStatus.QUEUED,
            checkpoint=cp,
            pause_requested=False,
            expected_status=[status],
        )
        self.store.audit(
            actor=actor, channel=actor, action="run.resume", target=run_id, allowed=True
        )
        self._emit("run.resumed", self.store.get_run(run_id), f"{run_id} resumed")
        return "queued"

    def request_cancel(self, run_id: str, actor: str = "cli") -> str:
        run = self.store.get_run(run_id)
        status = RunStatus(run["status"])
        terminal = (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.BLOCKED)
        if status in terminal:
            raise ConflictError(f"{run_id} is already {status.value}")
        self.store.audit(
            actor=actor, channel=actor, action="run.cancel", target=run_id, allowed=True
        )
        if status in (RunStatus.RUNNING, RunStatus.PAUSING, RunStatus.CANCELLING):
            self.store.update_run(run_id, status=RunStatus.CANCELLING, cancel_requested=True)
            ev = self.cancel_events.get(run_id)
            if ev:
                ev.set()
            return "cancelling"
        self._finish(run_id, RunStatus.CANCELLED, "cancelled by " + actor)
        return "cancelled"

    def resolve_decision(
        self,
        decision_id: str,
        option_id: str,
        *,
        actor: str,
        channel: str = "cli",
        note: str | None = None,
        expected_version: int | None = None,
    ) -> DecisionRequest:
        d = self.decisions.get(decision_id)
        if d.status.value != "pending":
            self.store.audit(
                actor=actor,
                channel=channel,
                action="decision.resolve",
                target=decision_id,
                allowed=False,
                detail={"reason": f"already {d.status.value}"},
            )
            raise ConflictError(f"{decision_id} is already {d.status.value}")
        run = self.store.get_run(d.run_id) if d.run_id else None
        if run:
            cp = Checkpoint.model_validate_json(run["checkpoint"])
            gate_ids = cp.pending_decision_id.split(",") if cp.pending_decision_id else []
            expected = (
                RunStatus.AWAITING_APPROVAL if d.kind == "approval" else RunStatus.AWAITING_DECISION
            )
            if run["status"] != expected.value or decision_id not in gate_ids:
                self.store.audit(
                    actor=actor,
                    channel=channel,
                    action="decision.resolve",
                    target=decision_id,
                    allowed=False,
                    detail={"reason": "run not waiting on this decision"},
                )
                raise ConflictError(
                    f"{decision_id} is not the decision run {run['id']} is "
                    f"waiting for (run is {run['status']})"
                )
        resolved = self.decisions.resolve(
            decision_id, option_id, actor=actor, note=note, expected_version=expected_version
        )
        self.store.audit(
            actor=actor,
            channel=channel,
            action="decision.resolve",
            target=decision_id,
            allowed=True,
            detail={"option": option_id},
        )
        self._emit(
            "decision.resolved",
            run,
            f"{decision_id} resolved: {option_id}",
            project=d.project,
            decision=decision_id,
            option=option_id,
        )
        if resolved.record_as_adr or resolved.kind == "decision":
            with contextlib.suppress(Exception):
                self.decisions.write_record(self.app.project(d.project), resolved)
        if run:
            self._continue_after_gate(run, resolved)
        elif resolved.scope.startswith("backlog:"):
            from projectos.services.backlog_service import record_answer

            with contextlib.suppress(Exception):
                record_answer(self.app, resolved)
        return resolved

    def _continue_after_gate(self, run: dict[str, Any], resolved: DecisionRequest) -> None:
        cp = Checkpoint.model_validate_json(run["checkpoint"])
        ids = [i for i in (cp.pending_decision_id or "").split(",") if i]
        statuses = [self.decisions.get(i) for i in ids]
        if any(s.status.value == "pending" for s in statuses):
            return  # wait for the remaining decisions of this gate
        proj, _ = self._ctx(run["project"])
        wf = load_workflow(run["workflow"], proj, self.app.workspace_root)
        gate = wf.states[cp.state]
        rejected = any(
            (s.option(s.resolved_option or "") or DecisionOption(id="x", label="x")).outcome
            == "reject"
            for s in statuses
        )
        outcome = (
            "rejected" if rejected else ("approved" if gate.gate == "approval" else "resolved")
        )
        target = gate.transitions[outcome]
        if target == RETURN:
            target = cp.gate_return_state or wf.initial_state
        for s in statuses:
            opt = s.option(s.resolved_option or "")
            cp.decisions.append(
                {
                    "id": s.id,
                    "question": s.question,
                    "option": s.resolved_option,
                    "label": opt.label if opt else "",
                    "note": s.resolution_note,
                    "kind": s.kind,
                    "by": s.resolved_by,
                }
            )
        self.store.add_transition(run["id"], cp.state, outcome, target)
        if outcome == "rejected":
            who = ", ".join(f"{s.id} → {s.resolved_option} by {s.resolved_by}" for s in statuses)
            cp.block_reason = f"stopped at {cp.state} by human decision ({who})"
        if gate.gate == "approval" and run.get("task_id"):
            with contextlib.suppress(Exception):
                tm = TaskManager(proj)
                t = tm.load(run["task_id"])
                if t.meta.integration is not None or t.meta.status == TaskStatus.DONE:
                    t.meta.integration = "rejected" if outcome == "rejected" else "approved"
                    tm.save(t)
        cp.state = target
        cp.pending_decision_id = None
        cp.gate_return_state = None
        self.store.update_run(
            run["id"],
            status=RunStatus.QUEUED,
            checkpoint=cp,
            expected_status=[RunStatus.AWAITING_DECISION, RunStatus.AWAITING_APPROVAL],
        )
        if run.get("task_id") and wf.states[target].type != "terminal":
            self._set_task(proj, run["task_id"], TaskStatus.IN_PROGRESS)

    # ================================================================== execution
    async def execute(self, run_id: str, cancel: asyncio.Event | None = None) -> RunStatus:
        if not self.store.acquire_lease(run_id, self.owner):
            raise ConflictError(f"{run_id} is being executed by another process")
        cancel = cancel or asyncio.Event()
        self.cancel_events[run_id] = cancel
        heartbeat = asyncio.ensure_future(self._heartbeat(run_id, cancel))
        try:
            return await self._execute(run_id, cancel)
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            self.cancel_events.pop(run_id, None)
            self.store.release_lease(run_id, self.owner)

    async def _heartbeat(self, run_id: str, cancel: asyncio.Event) -> None:
        while True:
            await asyncio.sleep(2)
            self.store.renew_lease(run_id, self.owner)
            with contextlib.suppress(NotFoundError):
                if self.store.get_run(run_id)["cancel_requested"]:
                    cancel.set()

    async def _execute(self, run_id: str, cancel: asyncio.Event) -> RunStatus:
        run = self.store.get_run(run_id)
        status = RunStatus(run["status"])
        if status != RunStatus.QUEUED:
            raise ConflictError(f"{run_id} is {status.value}; only queued runs can execute")
        proj, pe = self._ctx(run["project"])
        wf = load_workflow(run["workflow"], proj, self.app.workspace_root)
        ex = pe.execution
        limits = wf.limits
        max_calls = min(ex.max_agent_calls, limits.max_agent_calls or ex.max_agent_calls)
        max_repairs = min(
            ex.max_repair_iterations,
            limits.max_repair_iterations
            if limits.max_repair_iterations is not None
            else ex.max_repair_iterations,
        )
        max_reviews = min(
            ex.max_review_iterations,
            limits.max_review_iterations
            if limits.max_review_iterations is not None
            else ex.max_review_iterations,
        )
        max_seconds = 60 * min(
            ex.max_duration_minutes, limits.max_duration_minutes or ex.max_duration_minutes
        )
        self.store.update_run(run_id, status=RunStatus.RUNNING, expected_status=[RunStatus.QUEUED])
        run = self.store.get_run(run_id)
        self._emit(
            "run.started",
            run,
            f"{run_id} started at state {Checkpoint.model_validate_json(run['checkpoint']).state}",
        )
        cp = Checkpoint.model_validate_json(run["checkpoint"])

        while True:
            if cancel.is_set() or self.store.get_run(run_id)["cancel_requested"]:
                return self._finish(run_id, RunStatus.CANCELLED, "cancelled", cp)
            if self.store.get_run(run_id)["pause_requested"]:
                self.store.update_run(
                    run_id, status=RunStatus.PAUSED, checkpoint=cp, pause_requested=False
                )
                self._emit("run.paused", run, f"{run_id} paused at {cp.state}")
                return RunStatus.PAUSED
            if cp.elapsed_seconds - cp.elapsed_base > max_seconds:
                return self._block(
                    run_id, cp, wf, f"duration limit of {max_seconds // 60} minutes exceeded"
                )
            state_name = cp.state
            sdef = wf.states[state_name]
            if sdef.type == "terminal":
                return self._terminal(run_id, cp, sdef, proj, wf)
            if sdef.type == "human_gate":
                return self._enter_gate(run_id, cp, state_name, sdef, proj, wf)

            visits = cp.state_visits.get(state_name, 0)
            gate_continuation = bool(
                cp.permission_gate and cp.permission_gate.get("state") == state_name
            )
            if sdef.repair_target and visits > 0 and not gate_continuation:
                cp.repair_iterations += 1
                if cp.repair_iterations > max_repairs:
                    return self._block(run_id, cp, wf, f"repair limit ({max_repairs}) exhausted")
            cp.state_visits[state_name] = visits + 1
            if sdef.task_status and run.get("task_id"):
                self._set_task(proj, run["task_id"], TaskStatus(sdef.task_status))
            cp.in_flight = state_name
            self.store.update_run(run_id, checkpoint=cp)

            started = time.monotonic()
            try:
                if sdef.type == "agent":
                    if cp.agent_calls - cp.calls_base >= max_calls:
                        return self._block(
                            run_id, cp, wf, f"agent call limit ({max_calls}) exhausted"
                        )
                    outcome, note = await self._agent_state(
                        run, proj, pe, wf, cp, state_name, sdef, cancel
                    )
                elif sdef.type == "deterministic":
                    outcome, note = await self._deterministic_state(
                        run, proj, cp, state_name, sdef, cancel
                    )
                elif sdef.type == "policy":
                    outcome, note = self._policy_state(run, proj, pe, cp, state_name)
                elif sdef.type == "action":
                    outcome, note = self._action_state(run, proj, pe, cp, sdef, wf)
                else:  # pragma: no cover - schema prevents this
                    raise ValidationError(f"unknown state type {sdef.type}")
            except (GitError, PolicyViolation) as exc:
                cp.elapsed_seconds += time.monotonic() - started
                return self._block(run_id, cp, wf, str(exc))
            cp.elapsed_seconds += time.monotonic() - started
            cp.in_flight = None

            if outcome == "__cancelled__":
                return self._finish(run_id, RunStatus.CANCELLED, "cancelled", cp)
            if outcome == "__paused__":
                self.store.update_run(run_id, status=RunStatus.PAUSED, checkpoint=cp, error=note)
                self._emit("run.paused", run, f"{run_id} paused: {note}")
                return RunStatus.PAUSED
            if outcome == "__blocked__":
                return self._block(run_id, cp, wf, note)
            if (
                sdef.review
                and outcome == "review_approved"
                and any(
                    v.get("exit_code") not in (0, None) and not v.get("preexisting")
                    for v in self._latest_batch(cp)
                )
            ):
                outcome = "review_rejected"
                note = "engine override: approval refused because verification failed"
            if sdef.review and outcome == "review_rejected":
                cp.review_iterations += 1
                cp.state_reviews[state_name] = cp.state_reviews.get(state_name, 0) + 1
                cp.last_rejection = state_name
                self._emit("review.rejected", run, note)
                if cp.state_reviews[state_name] > max_reviews:
                    return self._block(
                        run_id,
                        cp,
                        wf,
                        f"review limit ({max_reviews}) exhausted at {state_name}; continue with "
                        f"`pos resume {run_id} --from implementation` (fresh limits, the "
                        f"reviewer's findings go to the Developer)",
                    )
            elif sdef.review and outcome == "review_approved":
                self._emit("review.approved", run, note)
            target = sdef.transitions.get(outcome)
            if (
                target is None
                and outcome == "decision_required"
                and cp.pending_decision_id
                and "decision_gate" in wf.states
            ):
                # A deterministic state asking a human (e.g. authorizing component checks)
                # uses the workflow's decision gate and returns here afterwards.
                target = "decision_gate"
            if target is None and outcome == "blocked":
                # A legitimate block is never relabelled as a failure or retried: stop with
                # the agent's own reason and recovery.
                cp.block_reason = self._block_reason(run, cp, state_name, sdef, outcome, note)
                return self._block(run_id, cp, wf, cp.block_reason)
            if target is None:
                target = sdef.transitions.get("failure")
                note = f"outcome {outcome!r} not permitted in {state_name}; treated as failure"
                outcome = "failure"
                if target is None:
                    return self._block(run_id, cp, wf, note)
            if outcome == "decision_required":
                cp.gate_return_state = state_name
            tdef = wf.states[target]
            if tdef.type == "terminal" and tdef.result != "completed":
                cp.block_reason = self._block_reason(run, cp, state_name, sdef, outcome, note)
            self.store.add_transition(run_id, state_name, outcome, target)
            cp.state = target
            self.store.update_run(run_id, checkpoint=cp)

    # ------------------------------------------------------------------ gates
    def _enter_gate(
        self,
        run_id: str,
        cp: Checkpoint,
        name: str,
        sdef: StateDef,
        proj: ProjectHandle,
        wf: WorkflowDef,
    ) -> RunStatus:
        run = self.store.get_run(run_id)
        ws = self.app.workspace
        if sdef.gate == "approval":
            if not cp.pending_decision_id:
                d = self._approval_request(run, cp, proj)
                cp.pending_decision_id = d.id
            self.store.update_run(run_id, status=RunStatus.AWAITING_APPROVAL, checkpoint=cp)
            task_done = False
            if run.get("task_id"):
                with contextlib.suppress(Exception):
                    task_done = (
                        TaskManager(proj).load(run["task_id"]).meta.status == TaskStatus.DONE
                    )
            if not task_done:
                self._set_task(proj, run.get("task_id"), TaskStatus.AWAITING_APPROVAL)
            self._emit(
                "approval.required",
                run,
                f"{run_id} awaits approval ({cp.pending_decision_id})",
                decision=cp.pending_decision_id,
            )
            return RunStatus.AWAITING_APPROVAL
        if not cp.pending_decision_id:
            # A gate reached without a decision (e.g. a custom workflow) asks to continue.
            d = self.decisions.create(
                project=proj.id,
                run_id=run_id,
                task_id=run.get("task_id"),
                question=f"Continue run {run_id} past '{name}'?",
                options=[
                    DecisionOption(id="continue", label="Continue"),
                    DecisionOption(id="stop", label="Stop the run", outcome="reject"),
                ],
                scope=f"run:{run_id}:state:{name}",
                ttl_hours=ws.telegram.decision_ttl_hours,
            )
            cp.pending_decision_id = d.id
        self.store.update_run(run_id, status=RunStatus.AWAITING_DECISION, checkpoint=cp)
        self._set_task(proj, run.get("task_id"), TaskStatus.AWAITING_DECISION)
        for did in cp.pending_decision_id.split(","):
            d = self.decisions.get(did)
            self._emit("decision.required", run, f"{did}: {d.question}", decision=did)
        return RunStatus.AWAITING_DECISION

    def _approval_request(
        self, run: dict[str, Any], cp: Checkpoint, proj: ProjectHandle
    ) -> DecisionRequest:
        lines = []
        if cp.revision:
            from projectos.services.revision_service import describe

            lines.append(
                f"Revision {cp.revision.get('number')} of {cp.revision.get('of')} — requested: "
                f"{str(cp.revision.get('feedback', ''))[:300]}"
            )
            ext = cp.revision.get("external_changes") or []
            if ext:
                lines.append(
                    "Not made by Project OS (kept uncommitted in the worktree; not merged unless "
                    "you commit them yourself; verification ran with them present): "
                    + "; ".join(describe(e) for e in ext[:10])
                )
        if cp.branch:
            lines.append(f"Branch: {cp.branch} (worktree {cp.worktree})")
        changed = cp.last_results.get("__integration__", {}).get("changed_files", [])
        if changed:
            lines.append("Changed files: " + ", ".join(changed[:30]))
        passed = [v for v in cp.verification if v.get("exit_code") == 0]
        pre = [v for v in cp.verification if v.get("preexisting")]
        failed = [
            v
            for v in cp.verification
            if v.get("exit_code") not in (0, None) and not v.get("preexisting")
        ]
        if pre:
            lines.append(
                "Pre-existing failures (also fail on base; NOT passed): "
                + "; ".join(str(v["command"]) for v in pre)
            )
        lines.append(
            f"Deterministic verification: {len(passed)} passed, {len(failed)} failed"
            + (" — UNVERIFIED" if cp.unverified else "")
        )
        if any(str(v.get("command", "")).startswith("bash -n ") for v in cp.verification):
            lines.append(
                "Shell scripts got a syntax check only (bash -n); it does not run them. "
                "Human testing of the scripts (e.g. on a device/emulator) is still required."
            )
        skipped = {v["skipped"] for v in cp.verification if v.get("skipped")}
        if skipped:
            lines.append("Verification SKIPPED (not passed): " + "; ".join(sorted(skipped)))
        for name, r in cp.last_results.items():
            if not name.startswith("__"):
                lines.append(
                    f"{name} ({r.get('role', '?')} via {r.get('provider', '?')}): "
                    f"{r.get('status')} — {r.get('summary', '')[:200]}"
                )
        target = self._target_branch(proj)
        if cp.base_commit and git.branch_exists(proj.root, target):
            extra = git.git(
                proj.root, "log", "--oneline", f"{target}..{cp.base_commit}", check=False
            ).splitlines()
            if extra:
                lines.append(
                    f"Based on {cp.base_ref or cp.base_commit[:10]}, which is not on {target}: "
                    f"merging also brings {len(extra)} commit(s) not made by this run: "
                    + "; ".join(extra[:5])
                    + (" …" if len(extra) > 5 else "")
                )
        qa = next(
            (r for r in reversed(list(cp.last_results.values())) if r.get("role") == "qa"),
            None,
        )
        if qa and qa.get("details"):
            m = re.search(r"(?is)manual test steps\W*\n(.+?)(?:\n#+ |\Z)", str(qa["details"]))
            if m:
                lines.append("QA manual test steps:\n" + m.group(1).strip()[:1500])
        lines.append(f'Request corrections: pos revise {run["id"]} "<what to change>"')
        return self.decisions.create(
            project=proj.id,
            kind="approval",
            run_id=run["id"],
            task_id=run.get("task_id"),
            question=f"Integrate {run.get('task_id') or run['id']} ({run['id']}) into "
            f"{self._target_branch(proj)}?",
            context="\n".join(lines),
            options=[
                DecisionOption(
                    id="merge",
                    label="Approve and merge now",
                    consequences="Merges the run branch into the target branch (checks: clean "
                    "checkout on the target, no conflicts, no changes since verification).",
                ),
                DecisionOption(
                    id="approve",
                    label="Approve, merge later",
                    consequences="Marks integration approved; merge with `pos merge RUN`.",
                ),
                DecisionOption(
                    id="reject",
                    label="Reject the change",
                    outcome="reject",
                    consequences="Not integrated; task returns to ready; branch kept.",
                ),
            ],
            recommendation="approve" if not cp.unverified else None,
            risk="medium",
            scope=f"run:{run['id']}:approval",
            ttl_hours=self.app.workspace.telegram.decision_ttl_hours,
        )

    @staticmethod
    def _target_branch(proj: ProjectHandle) -> str:
        return proj.config.git.base_branch or git.discover_base_branch(proj.root) or "main"

    # ------------------------------------------------------------------ terminal
    def _terminal(
        self, run_id: str, cp: Checkpoint, sdef: StateDef, proj: ProjectHandle, wf: WorkflowDef
    ) -> RunStatus:
        result = sdef.result or "completed"
        run = self.store.get_run(run_id)
        if result == "completed" and run.get("task_id") and not wf.completes_task:
            self._set_task(proj, run["task_id"], TaskStatus.READY, force=True)
            self._update_summary(run, cp, proj, "planning completed")
        elif result == "completed" and run.get("task_id"):
            self._write_verification(run, cp, proj)
            self._set_task(proj, run["task_id"], TaskStatus.DONE)
            self._update_summary(run, cp, proj, "completed")
            self._emit("task.completed", run, f"{run['task_id']} done")
            from projectos.services.integration_service import management_checkpoint

            with contextlib.suppress(GitError):
                management_checkpoint(
                    self.app, proj, f"Project OS: {run['task_id']} completed ({run_id})"
                )
        status = {
            "completed": RunStatus.COMPLETED,
            "blocked": RunStatus.BLOCKED,
            "failed": RunStatus.FAILED,
            "cancelled": RunStatus.CANCELLED,
        }[result]
        return self._finish(
            run_id,
            status,
            None
            if status == RunStatus.COMPLETED
            else cp.block_reason or "workflow reached terminal state " + result,
            cp,
        )

    @staticmethod
    def _block_reason(
        run: dict[str, Any], cp: Checkpoint, state: str, sdef: StateDef, outcome: str, note: str
    ) -> str:
        last = cp.last_results.get(state, {})
        who = (
            f" ({last.get('role', sdef.role)} via {last.get('provider')})"
            if sdef.type == "agent"
            else ""
        )
        advice = last.get("recommended_next_action") if sdef.type == "agent" else None
        if run.get("workflow") == "revision" and cp.revision:
            retry = f'`pos revise {cp.revision.get("of")} "<feedback>"`'
        else:
            retry = f"`pos run {run['project']} --task {run.get('task_id')}`"
        recovery = f"{advice}; then {retry}" if advice else f"fix the cause, then re-run {retry}"
        return f"{state}{who} → {outcome}: {note}. Recovery: {recovery}"

    def _block(self, run_id: str, cp: Checkpoint, wf: WorkflowDef, reason: str) -> RunStatus:
        cp.in_flight = None
        self.store.add_transition(run_id, cp.state, "blocked", "blocked")
        return self._finish(run_id, RunStatus.BLOCKED, reason, cp)

    def _finish(
        self, run_id: str, status: RunStatus, error: str | None, cp: Checkpoint | None = None
    ) -> RunStatus:
        run = self.store.get_run(run_id)
        cp = cp or Checkpoint.model_validate_json(run["checkpoint"])
        self.store.update_run(
            run_id,
            status=status,
            checkpoint=cp,
            error=error,
            pause_requested=False,
            cancel_requested=False,
        )
        self.decisions.cancel_for_run(run_id)
        try:
            proj = self.app.project(run["project"])
        except (ConfigError, NotFoundError):
            proj = None
        if proj and run.get("task_id") and status != RunStatus.COMPLETED:
            target = TaskStatus.READY if status == RunStatus.CANCELLED else TaskStatus.BLOCKED
            with contextlib.suppress(Exception):
                TaskManager(proj).transition(run["task_id"], target, force=True)
            with contextlib.suppress(Exception):
                self._update_summary(run, cp, proj, f"{status.value}: {error or ''}")
        event = {
            RunStatus.COMPLETED: "run.completed",
            RunStatus.CANCELLED: "run.cancelled",
            RunStatus.BLOCKED: "run.blocked",
            RunStatus.FAILED: "run.failed",
        }.get(status)
        if event:
            self._emit(
                event,
                self.store.get_run(run_id),
                f"{run_id} {status.value}" + (f": {error}" if error else ""),
            )
        return status

    # ------------------------------------------------------------------ agent states
    async def _ensure_worktree(
        self, run: dict[str, Any], proj: ProjectHandle, pe: PolicyEngine, cp: Checkpoint
    ) -> Path:
        if cp.worktree:
            wt = Path(cp.worktree)
            if not wt.exists():
                raise GitError(f"worktree {wt} disappeared; cannot continue safely")
            return wt
        if not pe.execution.isolate_worktree:
            if git.is_repo(proj.root) and git.status(proj.root).dirty:
                raise PolicyViolation(
                    "worktree isolation is disabled and the working tree has "
                    "uncommitted changes; refusing to let an agent modify it"
                )
            return proj.root
        if not git.is_repo(proj.root):
            raise GitError(f"{proj.root} is not a git repository; isolated runs need git")
        base = (
            cp.base_ref
            or proj.config.git.base_branch
            or git.discover_base_branch(proj.root)
            or "HEAD"
        )
        title = run["objective"] or run["id"]
        ttype = "feature"
        if run.get("task_id"):
            task = TaskManager(proj).load(run["task_id"])
            title, ttype = task.meta.title, task.meta.type
        branch = git.branch_name(run.get("task_id") or run["id"], title, ttype)
        if git.branch_exists(proj.root, branch):
            branch = f"{branch}-{run['id'].lower()}"
        wt = self.app.paths.worktrees_dir / proj.id / run["id"]
        cp.base_commit = git.create_worktree(proj.root, wt, branch, base)
        cp.worktree, cp.branch = str(wt), branch
        self._install_worktree_files(proj, wt)
        if run.get("task_id"):
            with contextlib.suppress(Exception):
                tm = TaskManager(proj)
                task = tm.load(run["task_id"])
                task.meta.branch = branch
                tm.save(task)
        self.store.update_run(run["id"], checkpoint=cp)
        return Path(wt)

    async def _agent_state(
        self,
        run: dict[str, Any],
        proj: ProjectHandle,
        pe: PolicyEngine,
        wf: WorkflowDef,
        cp: Checkpoint,
        name: str,
        sdef: StateDef,
        cancel: asyncio.Event,
    ) -> tuple[str, str]:
        role = sdef.role or "developer"
        assignment = effective_agent(self.app.workspace, proj.config, role)
        router = ProviderRouter(self.store)
        task_meta = None
        if run.get("task_id"):
            with contextlib.suppress(Exception):
                task_meta = TaskManager(proj).load(run["task_id"]).meta
        override = cp.provider_overrides.get(role) or (
            task_meta.providers.get(role) if task_meta else None
        )
        if sdef.access == "write":
            gated = self._permission_preflight(run, proj, cp, name, task_meta)
            if gated is not None:
                return gated
        full = pe.execution.agent_access == "full" and sdef.access == "write"
        # Full access: every provider can do everything in a write step; route on the base.
        required = (
            capabilities.required_for(sdef.access)
            if full
            else self._required_capabilities(cp, role, sdef.access)
        )
        try:
            provider = router.choose(
                role,
                assignment,
                affinity=cp.providers.get(role),
                required=required,
                access=sdef.access,
                override=override,
            )
        except NoCapableProvider as exc:
            reset = router.next_reset(assignment, required, sdef.access, override=override)
            if reset is not None:
                # Only rate limits stand in the way: wait for the reset, then continue.
                cp.state_visits[name] = max(0, cp.state_visits.get(name, 1) - 1)
                cp.resume_at = iso(reset)
                return "__paused__", (
                    f"{name} ({role}): {exc}. Continues automatically at "
                    f"{reset:%Y-%m-%d %H:%M} UTC when the limit resets (or now with "
                    f"`pos resume {run['id']} --from {name} --provider {role}=<provider>` "
                    "after cancelling the pause)"
                )
            return "__blocked__", (
                f"{exc}. Recovery: choose a capable provider for this run "
                f"(`pos resume {run['id']} --from {name} --provider {role}=<provider>`)"
            )
        cp.providers[role] = provider
        # Every agent of a worktree workflow sees the same tree (the run branch), so the
        # manager never plans against files the developer cannot see.
        if sdef.access == "write" or wf.requires_worktree:
            cwd = await self._ensure_worktree(run, proj, pe, cp)
        elif cp.review_target and cp.worktree and Path(cp.worktree).exists():
            cwd = Path(cp.worktree)  # the reviewed branch, checked out detached
        else:
            cwd = proj.root
        task = TaskManager(proj).load(run["task_id"]) if run.get("task_id") else None
        extra = self._extra_inputs(cp, role, cwd, sdef)
        snapshot = None
        if cwd != proj.root:
            # The worktree has committed sources; management context comes from the
            # authoritative (possibly uncommitted) files via a refreshed run snapshot.
            snapshot = context_snapshot.refresh(proj, self.run_dir(run["id"]), run.get("task_id"))
            cp.context_version = snapshot.version
            extra["context_snapshot"] = {
                "path": str(snapshot.path),
                "version": snapshot.version,
                "files": [f["path"] for f in snapshot.files],
            }
        built = ContextBuilder(self.app.workspace_root, proj).build(
            role=role,
            template=sdef.prompt,
            task=task,
            objective=run["objective"],
            run_id=run["id"],
            extra=extra,
            access=sdef.access,
        )
        cp.agent_calls += 1
        key = f"{cp.agent_calls:02d}-{name}"
        rdir = self.run_dir(run["id"])
        (rdir / f"{key}.prompt.md").write_text(built.prompt, encoding="utf-8")
        self.store.update_run(run["id"], checkpoint=cp)

        def on_start(pid: int) -> None:
            (rdir / "active.pid").write_text(str(pid), encoding="utf-8")

        req = AgentRequest(
            role=role,
            prompt=built.prompt,
            cwd=cwd,
            access=sdef.access,
            run_dir=rdir,
            timeout=pe.execution.timeout_seconds,
            model=None,
            schema=result_json_schema(),
            invocation_key=key,
            on_start=on_start,
            allowed_commands=proj.config.verification.all_commands(),
            max_output_bytes=pe.execution.max_output_bytes,
            options={
                **assignment.options,
                "project_root": str(proj.root),
                "call_index": cp.state_visits.get(name, 1) - 1,
                "scenario_key": name,
                "review": sdef.review,
                "read_dirs": [str(snapshot.path)] if snapshot else [],
                # The step needs a general shell: adapters with a mode for it use it (Claude
                # Code: its OS sandbox). Without the need they keep the narrower mode.
                "shell": bool(required & {"shell", "git", "delete"}),
                "full_access": full,
            },
        )
        before = self._fingerprint(cwd, cp) if sdef.access == "write" else {}
        tried: set[str] = set()
        while True:
            # One provider performs the work; another is tried only after a rate limit.
            tried.add(provider)
            req.model = assignment.model if provider == assignment.provider else None
            manifest = built.manifest()
            if snapshot:
                manifest.append(
                    {
                        "layer": "snapshot",
                        "source": str(snapshot.path),
                        "version": snapshot.version,
                        "sha256": snapshot.digest,
                        "files": len(snapshot.files),
                    }
                )
            inv = self.store.start_invocation(
                run_id=run["id"],
                project=proj.id,
                state=name,
                role=role,
                provider=provider,
                context_manifest=manifest,
                stdout_path=str(rdir / f"{req.invocation_key}.stdout.log"),
                stderr_path=str(rdir / f"{req.invocation_key}.stderr.log"),
            )
            if self.app.workspace.telegram.notifications.agent_started:
                self._emit(
                    "agent.started",
                    run,
                    f"{role} via {provider} started",
                    role=role,
                    provider=provider,
                )
            resp = await get_adapter(provider).invoke(req, cancel)
            (rdir / "active.pid").unlink(missing_ok=True)
            result = resp.result
            self.store.finish_invocation(
                inv,
                status=result.status.value,
                exit_code=resp.exit_code,
                session_id=resp.session_id,
                cost_usd=resp.cost_usd,
                usage=resp.usage,
                error=resp.error,
            )
            if cancel.is_set() or result.status not in (
                ResultStatus.RATE_LIMITED,
                ResultStatus.CAPABILITY_UNAVAILABLE,
            ):
                break
            if result.status == ResultStatus.CAPABILITY_UNAVAILABLE:
                # Deterministic, provider-specific: no Manager call. Another authorized
                # provider that has the capability continues the same step, same worktree.
                recover = (
                    f"Recovery: `pos resume {run['id']} --from {name} "
                    f"--provider {role}=<capable provider>` (see `pos providers capabilities`)"
                )
                lacking = set(result.missing_capabilities) or {"unknown"}
                needs = set(cp.capability_needs.get(role, [])) | (lacking - {"unknown"})
                cp.capability_needs[role] = sorted(needs)
                required |= needs
                if override:
                    return "__blocked__", (
                        f"{name}: {provider} (chosen for this run) cannot perform this step: "
                        f"{result.summary}. Recovery: `pos resume {run['id']} --from {name} "
                        f"--provider {role}=<capable provider>`"
                    )
                try:
                    nxt = router.choose(
                        role, assignment, exclude=tried, required=required, access=sdef.access
                    )
                except NoCapableProvider as exc:
                    return "__blocked__", f"{result.summary}; {exc}. {recover}"
                if nxt in tried or not router.usable(nxt):
                    return "__blocked__", (
                        f"{result.summary}; no other authorized provider with "
                        f"{', '.join(sorted(required))} is available. {recover}"
                    )
                reason = f"lacks {', '.join(sorted(lacking))}"
            else:
                until = router.mark_limited(provider, result.summary)
                nxt = router.choose(role, assignment, exclude=tried)
                if nxt in tried or not router.usable(nxt):
                    break
                reason = f"rate limited until {until:%Y-%m-%d %H:%M} UTC"
            self.store.audit(
                actor="engine",
                channel="engine",
                action="provider.switch",
                target=run["id"],
                allowed=True,
                detail={"role": role, "from": provider, "to": nxt, "reason": reason},
            )
            self._emit(
                "agent.failed",
                run,
                f"{role}: {provider} {reason}; switching to {nxt}",
                role=role,
                provider=provider,
            )
            cp.agent_calls += 1
            req.invocation_key = f"{cp.agent_calls:02d}-{name}-{nxt}"
            provider = nxt
            cp.providers[role] = provider  # affinity follows the provider doing the work
        provider_used = provider
        if result.status == ResultStatus.INTERRUPTED or cancel.is_set():
            return "__cancelled__", "cancelled"
        if result.status in HARNESS_PAUSE:
            if result.status == ResultStatus.AUTHENTICATION_REQUIRED:
                self._emit(
                    "authentication.required",
                    run,
                    f"{provider_used}: {result.summary}",
                    provider=provider_used,
                )
            cp.state_visits[name] -= 1
            reset = (
                router.next_reset(assignment, required, sdef.access)
                if result.status == ResultStatus.RATE_LIMITED
                else None
            )
            if reset is not None:
                cp.resume_at = iso(reset)
            hint = (
                f"continues automatically at {reset:%Y-%m-%d %H:%M} UTC when the limit "
                f"resets (or `pos resume {run['id']}` earlier; a fallback: `pos workspace "
                f"configure --fallback {role}=<provider>`)"
                if reset is not None
                else f"wait for the limit to reset, or set a fallback (`pos workspace configure "
                f"--fallback {role}=<provider>`), then `pos resume {run['id']}`"
                if result.status == ResultStatus.RATE_LIMITED
                else f"log in with the {provider_used} CLI, then `pos resume {run['id']}`"
            )
            return (
                "__paused__",
                f"{name} ({role} via {provider_used}) {result.status.value}: "
                f"{result.summary} — {hint}",
            )
        self._emit(
            "agent.completed"
            if result.status
            not in (
                ResultStatus.FAILURE,
                ResultStatus.INVALID_OUTPUT,
                ResultStatus.TIMEOUT,
                ResultStatus.UNSUPPORTED,
            )
            else "agent.failed",
            run,
            f"{role} via {provider_used}: {result.status.value} — {result.summary[:200]}",
            role=role,
            provider=provider_used,
        )
        cp.last_results[name] = result.model_dump(mode="json", exclude={"details"}) | {
            "provider": provider_used,
            "role": role,
        }
        if sdef.review or role == "manager":
            # evaluators' details carry corrective instructions for the next developer call
            cp.last_results[name]["details"] = result.details[:8000]

        if sdef.access == "write" and cwd != proj.root and cp.base_commit:
            changed = git.changed_files(cwd, cp.base_commit)
            after = self._fingerprint(cwd, cp)
            touched = sorted(f for f in set(before) | set(after) if before.get(f) != after.get(f))
            mgmt = proj.config.project.management_dir
            records = [f for f in touched if classify_project_path(f, mgmt) == "engine"]
            if records:
                # The agent may not write Project OS records: revert them (the write never
                # lands) but keep the content as evidence instead of discarding useful work.
                kept = self.quarantine(run["id"], cwd, cp.base_commit, records)
                self.store.audit(
                    actor=f"{role}:{provider_used}",
                    channel="engine",
                    action="write.management_record",
                    target=run["id"],
                    allowed=False,
                    detail={"files": records, "kept_as": kept},
                )
                cp.last_results[name]["quarantined"] = kept
                touched = [f for f in touched if f not in records]
                changed = git.changed_files(cwd, cp.base_commit)
            hard, needs_grant = pe.split_changes(
                role, touched, mgmt, self._granted_paths(cp, task_meta)
            )
            cp.last_results[name]["touched_files"] = touched
            cp.last_results[name]["changed_files"] = changed
            if hard:
                return "__blocked__", "policy violation: " + "; ".join(hard)
            if needs_grant:
                # Possibly legitimate (e.g. CI must change with the code): keep the worktree
                # and the result, and ask a human instead of terminating the run.
                self._record_artifacts(run, proj, name, role, result, review=sdef.review)
                cp.permission_gate = {
                    "kind": "detected",
                    "state": name,
                    "paths": [
                        {"path": p, "reason": "changed by the Developer; not declared in the plan"}
                        for p in needs_grant
                    ],
                    "decision": None,
                    "result": {"status": result.status.value, "summary": result.summary},
                }
                self.store.audit(
                    actor=f"{role}:{provider_used}",
                    channel="engine",
                    action="path.protected_change",
                    target=run["id"],
                    allowed=False,
                    detail={"files": needs_grant},
                )
                return self._ask_permission(run, proj, cp)
        self._record_artifacts(run, proj, name, role, result, review=sdef.review)

        if result.status == ResultStatus.DECISION_REQUIRED:
            if not result.decision_requests:
                return "failure", "decision_required without any decision request"
            ids = []
            for prop in result.decision_requests:
                # Short stable ids (A, B, C…) for CLI and Telegram; agent ids kept in labels.
                letters = "ABCDEFGHIJKLMNOP"
                opts = [
                    DecisionOption(
                        id=letters[i],
                        label=(o.label if o.id in (letters[i], "") else f"{o.label} [{o.id}]")[
                            :300
                        ],
                        consequences=o.consequences,
                        tradeoffs=o.tradeoffs,
                    )
                    for i, o in enumerate(prop.options[: len(letters)])
                ]
                opts.append(DecisionOption(id="stop", label="Stop the run", outcome="reject"))
                d = self.decisions.create(
                    project=proj.id,
                    run_id=run["id"],
                    task_id=run.get("task_id"),
                    question=prop.question,
                    context=prop.context,
                    options=opts,
                    recommendation=prop.recommendation,
                    risk=prop.risk,
                    scope=f"run:{run['id']}:state:{name}",
                    record_as_adr=prop.category == "architecture",
                    ttl_hours=self.app.workspace.telegram.decision_ttl_hours,
                )
                ids.append(d.id)
            cp.pending_decision_id = ",".join(ids)
            return "decision_required", result.summary
        if result.status in (
            ResultStatus.INVALID_OUTPUT,
            ResultStatus.TIMEOUT,
            ResultStatus.UNSUPPORTED,
        ):
            return "failure", result.summary
        return result.status.value, result.summary

    # ------------------------------------------------------------------ path permissions
    @staticmethod
    def _granted_paths(cp: Checkpoint, task_meta: Any) -> set[str]:
        task_grants = list(getattr(task_meta, "path_grants", None) or [])
        task_open = task_meta is not None and task_meta.status not in (
            TaskStatus.DONE,
            TaskStatus.CANCELLED,
        )
        return pperm.active_paths(cp.path_grants, task_grants, task_open)

    def _permission_preflight(
        self,
        run: dict[str, Any],
        proj: ProjectHandle,
        cp: Checkpoint,
        name: str,
        task_meta: Any,
    ) -> tuple[str, str] | None:
        """Before a write step: continue past a resolved permission gate, or ask for the
        protected-path permissions the plan declared. None = invoke the agent."""
        mgmt = proj.config.project.management_dir
        gate = cp.permission_gate
        if gate and gate.get("state") == name:
            choice = next((d for d in cp.decisions if d.get("id") == gate.get("decision")), None)
            if choice is None or choice.get("option") not in ("A", "B"):
                gate["decision"] = None  # not answered (or stopped earlier): ask again
                return self._ask_permission(run, proj, cp)
            return self._apply_permission(run, cp, gate, choice)
        hard: list[str] = []
        ask: list[dict[str, str]] = []
        granted = self._granted_paths(cp, task_meta)
        for req in pperm.requested(cp.last_results):
            try:
                path = pperm.normalize(req["path"])
            except ValidationError as exc:
                hard.append(str(exc))
                continue
            policy = path_policy(path, mgmt)
            if policy == "prohibited":
                hard.append(f"{path} is prohibited and cannot be authorized")
            elif policy == "protected" and path not in granted and path not in cp.path_denied:
                ask.append({"path": path, "reason": req["reason"]})
        if hard:
            return "__blocked__", (
                "the plan requires changing prohibited paths: " + "; ".join(hard) + ". Revise "
                f"the plan (`pos resume {run['id']} --from plan`) or do this change manually"
            )
        if ask:
            cp.permission_gate = {"kind": "preflight", "state": name, "paths": ask}
            return self._ask_permission(run, proj, cp)
        return None

    def _ask_permission(
        self, run: dict[str, Any], proj: ProjectHandle, cp: Checkpoint
    ) -> tuple[str, str]:
        gate = cp.permission_gate or {}
        paths = [p["path"] for p in gate.get("paths", [])]
        listing = "\n".join(
            f"- {p['path']} — {p['reason'] or 'no reason given'}" for p in gate["paths"]
        )
        scope = f"run {run['id']}" + (f" (task {run['task_id']})" if run.get("task_id") else "")
        expiry = (
            f"Scope: these exact paths, {scope} only; the grant ends with the run (at most "
            f"{pperm.DEFAULT_TTL_HOURS // 24} days). Other protected paths stay blocked."
        )
        if gate["kind"] == "detected":
            question = (
                f"{run['id']}: the Developer changed protected path(s) "
                f"{', '.join(paths)}. Authorize the change, undo it, or stop?"
            )
            diff = ""
            if cp.worktree and cp.base_commit:
                wt = Path(cp.worktree)
                for p in paths:
                    if _tracked_at(wt, cp.base_commit, p):
                        diff += git.git(wt, "diff", cp.base_commit, "--", p, check=False)
                    else:
                        f = safe_join(wt, p)
                        body = f.read_text(errors="replace")[:1500] if f.is_file() else ""
                        diff += f"new file {p}:\n{body}\n"
            context = (
                f"Paths:\n{listing}\n\nChange (secrets redacted):\n"
                f"{_head(redact(diff), 2500)}\n\n{expiry}"
            )
            options = [
                DecisionOption(
                    id="A",
                    label="Authorize these exact paths for this run",
                    consequences="The change stays; verification and integration approval follow.",
                ),
                DecisionOption(
                    id="B",
                    label="Undo the change to these paths and continue",
                    consequences="The files return to the base version (a copy is kept in the "
                    "run directory); the rest of the implementation continues.",
                ),
            ]
        else:
            question = (
                f"{run['id']}: the approved plan needs to change protected path(s) "
                f"{', '.join(paths)}. Authorize before the Developer starts?"
            )
            context = f"Requested by the plan:\n{listing}\n\n{expiry}"
            options = [
                DecisionOption(
                    id="A",
                    label="Authorize these exact paths for this run",
                    consequences="The Developer may change them; changes are verified and "
                    "shown for integration approval.",
                ),
                DecisionOption(
                    id="B",
                    label="Deny: the Developer must not change them",
                    consequences="Implementation continues without them; a change there stops "
                    "at this gate again.",
                ),
            ]
        options.append(
            DecisionOption(id="stop", label="Stop the run (worktree kept)", outcome="reject")
        )
        d = self.decisions.create(
            project=proj.id,
            run_id=run["id"],
            task_id=run.get("task_id"),
            question=question,
            context=context,
            options=options,
            risk="medium",
            scope=f"run:{run['id']}:paths:{','.join(paths)}",
            ttl_hours=self.app.workspace.telegram.decision_ttl_hours,
        )
        gate["decision"] = d.id
        cp.permission_gate = gate
        cp.pending_decision_id = d.id
        return "decision_required", question

    def _apply_permission(
        self, run: dict[str, Any], cp: Checkpoint, gate: dict[str, Any], choice: dict[str, Any]
    ) -> tuple[str, str] | None:
        paths = [p["path"] for p in gate["paths"]]
        by = choice.get("by") or "human"
        if choice["option"] == "A":
            for p in gate["paths"]:
                cp.path_grants.append(
                    pperm.make_grant(
                        p["path"],
                        reason=p["reason"],
                        scope=f"run:{run['id']}",
                        by=by,
                        channel="decision",
                        decision=gate.get("decision"),
                    )
                )
            action = "path.authorize"
        else:
            if gate["kind"] == "detected" and cp.worktree and cp.base_commit:
                self.quarantine(run["id"], Path(cp.worktree), cp.base_commit, paths)
            else:
                cp.path_denied = sorted(set(cp.path_denied) | set(paths))
            action = "path.deny"
        self.store.audit(
            actor=by,
            channel="decision",
            action=action,
            target=run["id"],
            allowed=choice["option"] == "A",
            detail={"paths": paths, "decision": gate.get("decision"), "kind": gate["kind"]},
        )
        cp.permission_gate = None
        if gate["kind"] == "detected":
            stored = gate.get("result") or {}
            if stored.get("status") not in (None, "decision_required"):
                # Continue with the Developer's existing result: no repeated implementation.
                if cp.worktree and cp.base_commit:
                    cp.last_results.setdefault(gate["state"], {})["changed_files"] = (
                        git.changed_files(Path(cp.worktree), cp.base_commit)
                    )
                return str(stored["status"]), str(stored.get("summary", ""))
        return None

    _REVIEW_OF = re.compile(r"^Independent review of ([A-Z][A-Z0-9]{1,7}-\d+)\s*$")

    def target_review(self, run_id: str) -> dict[str, Any] | None:
        """A review of a task ("Independent review of WAL-027") reviews that task's latest
        unmerged branch: a detached checkout of its tip, with the diff against its base.
        Without one (merged or never run), the review reads the current base as before."""
        run = self.store.get_run(run_id)
        m = self._REVIEW_OF.match(run.get("objective") or "")
        if not m:
            return None
        proj, _ = self._ctx(run["project"])
        cp = Checkpoint.model_validate_json(run["checkpoint"])
        reviewed = m.group(1)
        base = self._target_branch(proj)
        for r in self.store.list_runs(project=proj.id, limit=500):
            if r["task_id"] != reviewed or r["id"] == run_id:
                continue
            rcp = Checkpoint.model_validate_json(r["checkpoint"])
            info = rcp.last_results.get("__integration__", {})
            if not (rcp.branch and rcp.base_commit and git.branch_exists(proj.root, rcp.branch)):
                continue
            head = git.rev(proj.root, rcp.branch)
            if head == rcp.base_commit or self._merged(proj.root, head, base):
                continue  # nothing on it, or already merged: review the base instead
            wt = self.app.paths.worktrees_dir / proj.id / f"{run_id}-review"
            if cp.worktree and Path(cp.worktree).exists():
                git.remove_worktree(proj.root, Path(cp.worktree), force=True)
            wt.parent.mkdir(parents=True, exist_ok=True)
            git.git(proj.root, "worktree", "add", "--detach", str(wt), head)
            target = {
                "task": reviewed,
                "run_id": r["id"],
                "branch": rcp.branch,
                "base_commit": rcp.base_commit,
                "head": head,
                "verified_head": info.get("head"),
            }
            cp.review_target, cp.worktree, cp.base_commit = target, str(wt), rcp.base_commit
            self.store.update_run(run_id, checkpoint=cp)
            self.store.audit(
                actor="engine",
                channel="engine",
                action="review.target",
                target=run_id,
                allowed=True,
                detail=target,
            )
            return target
        return None

    @staticmethod
    def _merged(root: Path, commit: str, base: str) -> bool:
        res = subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit, base], cwd=root, capture_output=True
        )
        return res.returncode == 0

    def _restore_worktree(self, run_id: str, proj: ProjectHandle, cp: Checkpoint) -> str:
        """The run's worktree was removed (e.g. by `pos cleanup`). Committed work lives on the
        branch: re-attach a worktree to it. No work yet (branch at its base or missing): drop
        both so the next step cuts a fresh branch from the run's current base."""
        wt = Path(str(cp.worktree))
        git.git(proj.root, "worktree", "prune", check=False)
        has_branch = bool(cp.branch) and git.branch_exists(proj.root, str(cp.branch))
        if has_branch and cp.base_commit and git.rev(proj.root, str(cp.branch)) != cp.base_commit:
            wt.parent.mkdir(parents=True, exist_ok=True)
            git.git(proj.root, "worktree", "add", str(wt), str(cp.branch))
            self._install_worktree_files(proj, wt)
            note = f"worktree re-created on {cp.branch} (committed work kept)"
        else:
            if has_branch:
                git.git(proj.root, "branch", "-D", str(cp.branch))
            cp.worktree, cp.branch, cp.base_commit = None, None, None
            note = "worktree was gone and held no work; a fresh branch is cut from the base"
        self.store.audit(
            actor="engine",
            channel="engine",
            action="run.worktree_restored",
            target=run_id,
            allowed=True,
            detail={"note": note},
        )
        return note

    def _accept_secret_findings(self, run_id: str, cp: Checkpoint, actor: str) -> str:
        """A human confirms the current secret-scan hits are not secrets. The acceptance is
        bound to those exact added lines: any other or changed matching line blocks again."""
        if not (cp.worktree and cp.base_commit):
            raise ValidationError(f"{run_id} has no worktree to scan")
        findings = diff_secret_findings(
            git.diff(Path(cp.worktree), cp.base_commit, max_bytes=2_000_000)
        )
        if not findings:
            raise ValidationError(f"{run_id}: the secret scan finds nothing to accept")
        self.store.audit(
            actor=actor,
            channel=actor,
            action="secret_scan.accept",
            target=run_id,
            allowed=True,
            detail={"lines": [f"{f['path']}:{f['line']}" for f in findings][:50]},
        )
        return findings_fingerprint(findings)

    def reopen_permission_gate(self, run_id: str) -> bool:
        """For a run blocked (before permission gates existed) because an agent changed a
        protected path: when every such change is authorizable, turn the block into a
        permission gate on the existing worktree and result. Returns True when reopened."""
        run = self.store.get_run(run_id)
        cp = Checkpoint.model_validate_json(run["checkpoint"])
        if RunStatus(run["status"]) not in (RunStatus.BLOCKED, RunStatus.FAILED):
            return False
        if "modified protected path" not in (run.get("error") or cp.block_reason or ""):
            return False
        if not (cp.worktree and cp.base_commit and Path(cp.worktree).exists()):
            return False
        proj, pe = self._ctx(run["project"])
        state = cp.in_flight or cp.state
        last = cp.last_results.get(state)
        if not last or last.get("role") is None:
            return False
        task_meta = None
        if run.get("task_id"):
            with contextlib.suppress(Exception):
                task_meta = TaskManager(proj).load(run["task_id"]).meta
        changed = git.changed_files(Path(cp.worktree), cp.base_commit)
        hard, needs = pe.split_changes(
            last["role"],
            changed,
            proj.config.project.management_dir,
            self._granted_paths(cp, task_meta),
        )
        if hard or not needs:
            return False
        cp.permission_gate = {
            "kind": "detected",
            "state": state,
            "paths": [
                {"path": p, "reason": "changed by the Developer; not declared in the plan"}
                for p in needs
            ],
            "decision": None,
            "result": {"status": last.get("status"), "summary": last.get("summary", "")},
        }
        cp.state, cp.in_flight, cp.block_reason, cp.pending_decision_id = state, None, None, None
        self.store.add_transition(run_id, "blocked", "permission_gate_reopened", state)
        self.store.update_run(
            run_id,
            status=RunStatus.QUEUED,
            checkpoint=cp,
            error="",
            expected_status=[RunStatus(run["status"])],
        )
        self.store.audit(
            actor="engine",
            channel="engine",
            action="path.gate_reopened",
            target=run_id,
            allowed=True,
            detail={"paths": needs},
        )
        return True

    @staticmethod
    def _required_capabilities(cp: Checkpoint, role: str, access: str) -> set[str]:
        """Base needs of the access mode, plus what the plan declared for implementation and
        what this run learned from provider failures."""
        declared: set[str] = set(cp.capability_needs.get(role, []))
        if access == "write":
            for r in cp.last_results.values():
                if r.get("role") in ("manager", "architect"):
                    declared |= set(r.get("required_capabilities") or [])
        return capabilities.required_for(access, declared)

    @staticmethod
    def _dedupe_options(opts: list[DecisionOption]) -> list[DecisionOption]:
        seen: set[str] = set()
        out = []
        for i, o in enumerate(opts):
            oid = o.id if o.id not in seen and o.id != "stop" else f"o{i + 1}"
            seen.add(oid)
            out.append(o.model_copy(update={"id": oid}))
        return out

    def quarantine(self, run_id: str, cwd: Path, base: str, paths: list[str]) -> list[str]:
        """Move agent-written management records out of the worktree into the run directory
        (as evidence) and restore the worktree to the base version of those paths."""
        qdir = self.run_dir(run_id) / "quarantine"
        kept = []
        for rel in paths:
            src = safe_join(cwd, rel)
            if src.is_file() and not src.is_symlink():
                dest = safe_join(qdir, rel)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
                kept.append(str(dest))
            if _tracked_at(cwd, base, rel):
                git.git(cwd, "checkout", base, "--", rel)
            elif src.exists() and not src.is_symlink():
                src.unlink()
        # drop now-empty directories the agent created
        for rel in paths:
            parent = safe_join(cwd, rel).parent
            with contextlib.suppress(OSError):
                while parent != cwd and not any(parent.iterdir()):
                    parent.rmdir()
                    parent = parent.parent
        return kept

    @staticmethod
    def _install_worktree_files(proj: ProjectHandle, wt: Path) -> list[str]:
        """Place configured gitignored support files (e.g. dummy build config) into a worktree.
        Targets must be ignored by git so they never enter diffs or commits."""
        installed = []
        for target, source in proj.config.git.worktree_files.items():
            src = safe_join(proj.root, source)
            dst = safe_join(wt, target)
            if not _ignored(wt, target):
                raise PolicyViolation(
                    f"worktree_files target {target!r} is not gitignored; refusing to place it"
                )
            if not src.is_file():
                log.warning("worktree_files source %s missing; skipped", source)
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            installed.append(target)
        return installed

    @staticmethod
    def _fingerprint(cwd: Path, cp: Checkpoint) -> dict[str, str]:
        """Content hashes of files changed relative to the run's base commit."""
        if not cp.base_commit or not cp.worktree:
            return {}
        out = {}
        for rel in git.changed_files(cwd, cp.base_commit):
            p = cwd / rel
            try:
                out[rel] = (
                    hashlib.sha256(p.read_bytes()).hexdigest()
                    if p.is_file() and not p.is_symlink()
                    else "<non-file>"
                )
            except OSError:
                out[rel] = "<unreadable>"
        return out

    @staticmethod
    def _latest_batch(cp: Checkpoint) -> list[dict[str, Any]]:
        if not cp.verification:
            return []
        batch = cp.verification[-1].get("batch")
        return [v for v in cp.verification if v.get("batch") == batch]

    def _extra_inputs(
        self, cp: Checkpoint, role: str, cwd: Path, sdef: StateDef | None = None
    ) -> dict[str, Any]:
        extra: dict[str, Any] = {
            "previous_results": {
                k: v for k, v in cp.last_results.items() if not k.startswith("__")
            },
            "decisions": [d for d in cp.decisions if d.get("kind") == "decision"],
        }
        if cp.revision:
            from projectos.services.revision_service import describe

            extra["revision"] = {
                **{k: cp.revision.get(k) for k in ("of", "number", "feedback", "by", "mode")},
                "previous": cp.revision.get("previous", {}),
                "external": [describe(e) for e in cp.revision.get("external_changes", [])],
            }
        latest = self._latest_batch(cp)
        if cp.path_grants or cp.path_denied:
            extra["path_permissions"] = {
                "authorized": sorted(pperm.active_paths(cp.path_grants)),
                "denied": list(cp.path_denied),
            }
        if role == "developer":
            extra["verification_failures"] = [
                v
                for v in latest
                if v.get("exit_code") not in (0, None) and not v.get("preexisting")
            ]
            # The most recent rejection (dict order is first-insertion, not recency).
            review = cp.last_results.get(cp.last_rejection or "")
            if not review or review.get("status") != "review_rejected":
                review = next(
                    (
                        v
                        for k, v in reversed(cp.last_results.items())
                        if v.get("status") == "review_rejected"
                    ),
                    None,
                )
            extra["review_findings"] = review.get("findings", []) if review else []
            extra["corrective_instructions"] = review.get("details", "") if review else ""
            prev = next(
                (v for k, v in reversed(cp.last_results.items()) if v.get("role") == "developer"),
                None,
            )
            if prev:
                extra["previous_implementation"] = {
                    "status": prev.get("status"),
                    "summary": prev.get("summary"),
                    "changed_files": prev.get("changed_files", []),
                }
            if cp.worktree and cp.base_commit and Path(cp.worktree).exists():
                extra["worktree_status"] = git.git(
                    Path(cp.worktree), "status", "--short", check=False
                )[:3000]
        if role == "reviewer" or (sdef is not None and sdef.review):
            if cp.base_commit and cp.worktree:
                extra["diff"] = redact(git.diff(Path(cp.worktree), cp.base_commit))
            extra["verification_results"] = latest
            extra["unverified"] = cp.unverified
        return extra

    def _record_artifacts(
        self,
        run: dict[str, Any],
        proj: ProjectHandle,
        name: str,
        role: str,
        result: AgentResult,
        review: bool = False,
    ) -> None:
        if not run.get("task_id"):
            if result.details:
                path = self.run_dir(run["id"]) / f"{name}.details.md"
                path.write_text(result.details, encoding="utf-8")
            return
        tm = TaskManager(proj)
        tdir = tm.task_dir(run["task_id"])
        stamp = f"<!-- {run['id']} · {name} · {role} · {_now()} -->"
        if (
            not review
            and role in ("manager", "architect")
            and result.status
            in (
                ResultStatus.SUCCESS,
                ResultStatus.DECISION_REQUIRED,
            )
        ):
            plan = tdir / "plan.md"
            prev = (
                plan.read_text(encoding="utf-8")
                if plan.exists()
                else f"# Plan — {run['task_id']}\n"
            )
            heading = (
                "Instructions for the developer (manager)"
                if role == "manager"
                else "Implementation plan (architect)"
            )
            body = result.details or result.summary
            atomic_write(plan, f"{prev.rstrip()}\n\n## {heading}\n\n{stamp}\n\n{body}\n")
            if role == "architect" and result.status == ResultStatus.SUCCESS:
                with contextlib.suppress(Exception):
                    tm.update_section(
                        run["task_id"],
                        "Implementation Plan",
                        f"See [plan.md](plan.md). Summary: {result.summary}",
                    )
        elif review or role == "reviewer":
            rev = tdir / "review.md"
            prev = (
                rev.read_text(encoding="utf-8")
                if rev.exists()
                else f"# Reviews — {run['task_id']}\n"
            )
            findings = (
                "\n".join(
                    f"- [{f.severity}] {f.summary}" + (f" (`{f.file}`)" if f.file else "")
                    for f in result.findings
                )
                or "- none"
            )
            crit = (
                "\n".join(
                    f"- {'PASS' if v.passed else 'FAIL'}: {v.criterion} — {v.evidence}"
                    for v in result.verification
                )
                or "- not reported"
            )
            atomic_write(
                rev,
                f"{prev.rstrip()}\n\n## {result.status.value}\n\n{stamp}\n\n"
                f"{result.summary}\n\n"
                + (
                    f"### Corrective instructions\n\n{result.details}\n\n"
                    if result.status == ResultStatus.REVIEW_REJECTED and result.details
                    else ""
                )
                + f"### Findings\n\n{findings}\n\n"
                f"### Acceptance criteria\n\n{crit}\n",
            )

    # ------------------------------------------------------------------ other states
    async def _deterministic_state(
        self,
        run: dict[str, Any],
        proj: ProjectHandle,
        cp: Checkpoint,
        name: str,
        sdef: StateDef,
        cancel: asyncio.Event,
    ) -> tuple[str, str]:
        v = proj.config.verification
        groups = {
            "lint": v.lint_commands,
            "typecheck": v.typecheck_commands,
            "test": v.test_commands,
        }
        commands = [c for g in sdef.commands_from for c in groups[g]]
        batch = f"{name}-{cp.state_visits.get(name, 1)}"
        cwd = Path(cp.worktree) if cp.worktree else proj.root

        def skip(reason: str) -> tuple[str, str]:
            cp.unverified = True
            cp.verification.append(
                {
                    "state": name,
                    "command": f"(skipped: {reason})",
                    "exit_code": None,
                    "at": _now(),
                    "batch": batch,
                    "skipped": reason,
                }
            )
            return "skipped", f"verification skipped: {reason} (NOT a pass)"

        changed: list[str] = []
        if cp.worktree and cp.base_commit:
            changed = git.changed_files(cwd, cp.base_commit)
        # Changed shell scripts always get a syntax check (`bash -n` parses, never executes).
        # It does not replace running the script; that remains a human check.
        commands += [
            ["bash", "-n", f]
            for f in changed
            if f.endswith((".sh", ".bash")) and (cwd / f).is_file() and not (cwd / f).is_symlink()
        ]
        comps = self._components(v, cp)
        if cp.worktree:
            gated = self._component_preflight(run, proj, cp, name, cwd, changed, comps, batch)
            if gated is not None:
                return gated
            comps = self._components(v, cp)  # including ones authorized just now
        affected = [
            c for c in comps if any(fnmatch.fnmatch(f, pat) for f in changed for pat in c.watch())
        ]
        if not commands and not affected:
            return skip("no verification commands configured")
        if (
            v.skip_for_docs_only
            and changed
            and all(any(fnmatch.fnmatch(f, pat) for pat in v.docs_patterns) for f in changed)
        ):
            return skip("documentation-only change (" + ", ".join(changed[:5]) + ")")
        before = self._snapshot(cwd, cp)
        rdir = self.run_dir(run["id"])
        failed: list[dict[str, Any]] = []
        keep: set[str] = set()
        counter = iter(range(10_000))

        async def execute(
            argv: list[str],
            *,
            wd: Path,
            env: dict[str, str],
            timeout: int,
            extra: dict[str, Any] | None = None,
        ) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
            key = f"{batch}-{next(counter)}"
            res = await run_process(
                argv,
                cwd=wd,
                timeout=timeout,
                env=env,
                stdout_path=rdir / f"{key}.stdout.log",
                stderr_path=rdir / f"{key}.stderr.log",
                cancel_event=cancel,
            )
            if res.cancelled:
                return None, ("__cancelled__", "cancelled")
            if not res.started:
                # Environment problem, not a code defect: no correction loops.
                return None, (
                    "__blocked__",
                    f"verification command {argv[0]!r} could not start ({res.error}); "
                    f"install it (or add its directory to extra_path in machine.yaml) or "
                    f"fix verification commands in .projectos/config.yaml",
                )
            entry = {
                "state": name,
                "command": " ".join(argv),
                "argv": argv,
                "exit_code": res.exit_code,
                "timed_out": res.timed_out,
                "duration": round(res.duration, 2),
                "output_tail": redact(digest_output(res.stdout + "\n" + res.stderr)),
                "at": _now(),
                "error": res.error,
                "batch": batch,
                "log": str(rdir / f"{key}.stdout.log"),
                **(extra or {}),
            }
            if (
                entry["exit_code"] != 0
                and not res.timed_out
                and cp.base_commit
                and "component" not in entry
            ):
                pre = await self._preexisting(proj, cp, argv, res.stdout + res.stderr, v, cancel)
                if pre is not None:
                    entry["preexisting"] = pre
            cp.verification.append(entry)
            if (entry["exit_code"] != 0 or res.timed_out) and "preexisting" not in entry:
                failed.append(entry)
            return entry, None

        try:
            for argv in commands:
                _, control = await execute(
                    argv, wd=cwd, env=scrubbed_env(), timeout=v.command_timeout_seconds
                )
                if control:
                    return control
            for comp in affected:
                control = await self._verify_component(
                    comp, cp, cwd, changed, name, batch, execute, failed, keep, rdir
                )
                if control:
                    return control
        finally:
            restored = self._restore_side_effects(cwd, cp, before, keep)
            if restored:
                cp.verification.append(
                    {
                        "state": name,
                        "command": "(restored files changed by verification tools)",
                        "exit_code": None,
                        "at": _now(),
                        "batch": batch,
                        "restored": restored,
                    }
                )
        if failed:
            fp = hashlib.sha256(
                json.dumps(
                    [(f["command"], str(f.get("output_tail", ""))[-500:]) for f in failed]
                ).encode()
            ).hexdigest()[:16]
            cp.failure_fingerprints[fp] = cp.failure_fingerprints.get(fp, 0) + 1
            self._emit("test.failed", run, f"{len(failed)} verification command(s) failed")
            limit = effective_execution(self.app.workspace, proj.config).max_identical_failures
            if cp.failure_fingerprints[fp] > limit:
                return "__blocked__", (
                    f"identical verification failure repeated {cp.failure_fingerprints[fp]} "
                    f"times: {failed[0]['command']}"
                )
            return "failure", "failed: " + ", ".join(str(f["command"]) for f in failed)
        cp.unverified = False
        n = len(commands) + len(affected)
        self._emit("test.passed", run, f"{n} verification command group(s) passed")
        return "success", "verification passed" + (
            f" (components: {', '.join(c.name for c in affected)})" if affected else ""
        )

    @staticmethod
    def _components(v: Any, cp: Checkpoint) -> list[ComponentSettings]:
        """Configured components, plus those a human authorized during this run (for this run
        only, or saved to the configuration that this process loaded before the decision)."""
        out = list(v.components)
        extra = [*cp.run_components, *cp.last_results.get("__components__", {}).get("saved", [])]
        for c in extra:
            if not any(x.name == c["name"] for x in out):
                out.append(ComponentSettings.model_validate(c))
        return out

    async def _verify_component(
        self,
        comp: ComponentSettings,
        cp: Checkpoint,
        wt: Path,
        changed: list[str],
        state: str,
        batch: str,
        execute: Callable[..., Awaitable[tuple[dict[str, Any] | None, tuple[str, str] | None]]],
        failed: list[dict[str, Any]],
        keep: set[str],
        rdir: Path,
    ) -> tuple[str, str] | None:
        """Lockfile → prepare → lint → typecheck → test → artifacts, in the component's own
        directory. A failing step stops the component (later steps would not be evidence)."""
        wd = wt if comp.path == "." else safe_join(wt, comp.path)

        def rel(f: str) -> str:
            return f if comp.path == "." else f"{comp.path}/{f}"

        def note(command: str, ok: bool, **more: Any) -> None:
            entry = {
                "state": state,
                "command": command,
                "exit_code": 0 if ok else 1,
                "at": _now(),
                "batch": batch,
                "component": comp.name,
                **more,
            }
            cp.verification.append(entry)
            if not ok:
                failed.append(entry)

        if not wd.is_dir():
            note(f"({comp.name}: directory {comp.path}/ is missing)", False, phase="setup")
            return None
        review = components.review_manifest(wd)
        if review:
            cp.verification.append(
                {
                    "state": state,
                    "command": f"({comp.name}: dependency manifest review)",
                    "exit_code": None,
                    "at": _now(),
                    "batch": batch,
                    "component": comp.name,
                    "phase": "review",
                    "review": review,
                }
            )
            if review.get("non_registry") and not comp.allow_non_registry_dependencies:
                cp.unverified = True
                return "__blocked__", (
                    f"verification incomplete: {comp.name} depends on non-registry packages "
                    f"({', '.join(review['non_registry'])}); a human must review them and set "
                    f"allow_non_registry_dependencies for the component before installing"
                )
        runnable = [*comp.prepare, *comp.lint, *comp.typecheck, *comp.test]
        if not runnable:
            cp.unverified = True
            return "__blocked__", (
                f"verification incomplete: component {comp.name} has no commands configured"
            )
        base_extra = {"component": comp.name, "cwd": comp.path}
        if comp.lock:
            manifest, lockfile = wd / comp.lock.manifest, wd / comp.lock.lockfile
            keep.add(rel(comp.lock.lockfile))
            if manifest.is_file():
                digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
                stale = (
                    rel(comp.lock.manifest) in changed and cp.lock_hashes.get(comp.name) != digest
                )
                if not lockfile.exists() or stale:
                    entry, control = await execute(
                        comp.lock.command,
                        wd=wd,
                        env=components.environment(rdir, network=comp.network == "prepare"),
                        timeout=comp.timeout_seconds,
                        extra={
                            **base_extra,
                            "phase": "lock",
                            "network": comp.network == "prepare",
                            "reason": "lockfile missing"
                            if not lockfile.exists()
                            else "manifest changed",
                        },
                    )
                    if control:
                        return control
                    if entry is None or entry["exit_code"] != 0 or not lockfile.exists():
                        return None
                    cp.lock_hashes[comp.name] = digest
        for phase, cmds in comp.phases():
            net = phase == "prepare" and comp.network == "prepare"
            for argv in cmds:
                components.check_command(argv, comp.allow_lifecycle_scripts)
                entry, control = await execute(
                    argv,
                    wd=wd,
                    env=components.environment(rdir, network=net),
                    timeout=comp.timeout_seconds,
                    extra={**base_extra, "phase": phase, "network": net},
                )
                if control:
                    return control
                if entry is None or entry["exit_code"] != 0 or entry.get("timed_out"):
                    return None
        for art in comp.artifacts:
            target = safe_join(wd, art)
            note(f"({comp.name}: required artifact {rel(art)})", target.exists(), phase="artifact")
        return None

    def _component_preflight(
        self,
        run: dict[str, Any],
        proj: ProjectHandle,
        cp: Checkpoint,
        state: str,
        wt: Path,
        changed: list[str],
        comps: list[ComponentSettings],
        batch: str,
    ) -> tuple[str, str] | None:
        """Components the change introduces without configured checks: continue past a
        resolved authorization, ask a human to authorize validated checks, or report the
        verification as incomplete. None = verify."""
        gate = cp.component_gate
        if gate:
            choice = next((d for d in cp.decisions if d.get("id") == gate.get("decision")), None)
            if choice is None or choice.get("option") not in ("A", "B"):
                return self._ask_components(run, proj, cp, gate["components"])
            if choice["option"] == "A":
                self._save_components(proj, gate["components"])
                saved = cp.last_results.setdefault("__components__", {}).setdefault("saved", [])
                saved.extend(gate["components"])
            else:
                cp.run_components.extend(gate["components"])
            self.store.audit(
                actor=choice.get("by") or "human",
                channel="decision",
                action="verification.components_authorized",
                target=run["id"],
                allowed=True,
                detail={
                    "scope": "project" if choice["option"] == "A" else f"run:{run['id']}",
                    "components": [c["name"] for c in gate["components"]],
                    "decision": gate.get("decision"),
                },
            )
            cp.component_gate = None
            return None
        known = [c.path for c in comps]
        missing = components.uncovered(wt, changed, known)
        if not missing:
            return None
        proposed: list[dict[str, Any]] = []
        problems: list[str] = []
        notes: list[str] = []
        declared = {
            str(c.get("path", "")).strip("/"): c
            for r in cp.last_results.values()
            if r.get("role") in ("manager", "architect", "developer")
            for c in (r.get("verification_components") or [])
        }
        for d in missing:
            # The agents' proposal first; if it is missing or rejected, the checks derived
            # from the component's own package.json. Either way the human authorizes them.
            rejected: str | None = None
            comp = None
            for cand in (declared.get(d), components.npm_template(wt, d)):
                if cand is None:
                    continue
                try:
                    comp = ComponentSettings.model_validate({**cand, "path": d})
                    break
                except (PydValidationError, ValueError) as exc:
                    rejected = rejected or _validation_reason(exc)
            if comp is None:
                problems.append(
                    f"{d}/: proposed checks rejected ({rejected})"
                    if rejected
                    else f"{d}/: no checks configured and none can be derived"
                )
                continue
            if rejected:
                # Shown to the human so a dropped check (e.g. a render smoke test) is visible.
                notes.append(
                    f"{d}/: the agents' proposed checks were rejected ({rejected}); these are "
                    "derived from package.json instead. Fix the proposal or configure the "
                    f"component with `pos components add {proj.id} ...` to run other checks."
                )
            proposed.append(comp.model_dump(mode="json", exclude_defaults=False))
        if problems:
            cp.unverified = True
            for p in problems:
                cp.verification.append(
                    {
                        "state": state,
                        "command": f"(incomplete: {p})",
                        "exit_code": None,
                        "at": _now(),
                        "batch": batch,
                        "incomplete": p,
                    }
                )
            return "__blocked__", (
                "verification incomplete: " + "; ".join(problems) + ". Configure checks with "
                f"`pos components add {proj.id} <name> --path <dir> --test '[...]'`, then "
                f"`pos resume {run['id']} --from {state}`"
            )
        return self._ask_components(run, proj, cp, proposed, notes)

    def _ask_components(
        self,
        run: dict[str, Any],
        proj: ProjectHandle,
        cp: Checkpoint,
        comps: list[dict[str, Any]],
        notes: list[str] | None = None,
    ) -> tuple[str, str]:
        names = ", ".join(f"{c['path']}/" for c in comps)
        reviews = []
        for c in comps:
            r = components.review_manifest(Path(str(cp.worktree)) / c["path"])
            if r:
                reviews.append(
                    f"{c['path']}/package.json: {r.get('dependencies', 0)} dependencies; "
                    f"lifecycle scripts: {', '.join(r.get('lifecycle_scripts') or []) or 'none'}"
                    f"; non-registry: {', '.join(r.get('non_registry') or []) or 'none'}"
                )
        question = (
            f"{run['id']}: the change adds {names} without verification checks. Let Project OS "
            "prepare dependencies and run these checks?"
        )
        context = (
            "\n\n".join(components.describe(c) for c in comps)
            + ("\n\nManifest review:\n" + "\n".join(reviews) if reviews else "")
            + ("\n\n" + "\n".join(notes) if notes else "")
            + "\n\nProject OS runs these itself in the run's worktree (no agent). Network only "
            "for lockfile/prepare steps; credentials removed; dependency install scripts "
            "disabled (--ignore-scripts); never deploys or publishes. A generated lockfile "
            "becomes part of the change."
        )
        d = self.decisions.create(
            project=proj.id,
            run_id=run["id"],
            task_id=run.get("task_id"),
            question=question,
            context=context,
            options=[
                DecisionOption(
                    id="A",
                    label="Authorize and add to the project's verification config",
                    consequences="Future runs touching these paths are verified the same way.",
                ),
                DecisionOption(id="B", label="Authorize for this run only"),
                DecisionOption(id="stop", label="Stop the run (work kept)", outcome="reject"),
            ],
            risk="medium",
            scope=f"run:{run['id']}:components",
            ttl_hours=self.app.workspace.telegram.decision_ttl_hours,
        )
        cp.component_gate = {"components": comps, "decision": d.id}
        cp.pending_decision_id = d.id
        return "decision_required", question

    def _save_components(self, proj: ProjectHandle, comps: list[dict[str, Any]]) -> None:
        """Add human-authorized components to the project's (trusted) configuration."""
        cfg_path = proj.root / ".projectos" / "config.yaml"
        cfg = parse_model(ProjectConfig, cfg_path)
        existing = {c.name for c in cfg.verification.components}
        for c in comps:
            if c["name"] not in existing:
                cfg.verification.components.append(ComponentSettings.model_validate(c))
        atomic_write(cfg_path, dump_yaml(cfg))

    async def _preexisting(
        self,
        proj: ProjectHandle,
        cp: Checkpoint,
        argv: list[str],
        output: str,
        v: Any,
        cancel: asyncio.Event,
    ) -> str | None:
        """If the same command also fails on the base commit and this run introduced no new
        diagnostics, return a note; otherwise None (a real failure). Base results are cached
        per (base commit, command)."""
        assert cp.base_commit and cp.worktree
        key = hashlib.sha256(json.dumps(argv).encode()).hexdigest()[:12]
        cache = (
            self.app.paths.state_dir / "baselines" / "v2" / proj.id / cp.base_commit / f"{key}.json"
        )
        if cache.exists():
            base = json.loads(cache.read_text(encoding="utf-8"))
        else:
            tmp = self.app.paths.worktrees_dir / proj.id / f"baseline-{cp.base_commit[:12]}"
            if tmp.exists():
                with contextlib.suppress(GitError):
                    git.remove_worktree(proj.root, tmp, force=True)
                shutil.rmtree(tmp, ignore_errors=True)
            git.git(proj.root, "worktree", "add", "--detach", str(tmp), cp.base_commit)
            try:
                self._install_worktree_files(proj, tmp)
                res = await run_process(
                    argv,
                    cwd=tmp,
                    timeout=v.command_timeout_seconds,
                    env=scrubbed_env(),
                    cancel_event=cancel,
                )
                base = {
                    "exit_code": res.exit_code,
                    "diag": sorted(_norm_diags(res.stdout + res.stderr, str(tmp))),
                }
            finally:
                with contextlib.suppress(GitError):
                    git.remove_worktree(proj.root, tmp, force=True)
                shutil.rmtree(tmp, ignore_errors=True)
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(base), encoding="utf-8")
        if base.get("exit_code") in (0, None):
            return None
        new = Counter(_norm_diags(output, str(cp.worktree))) - Counter(base.get("diag", []))
        if new:  # new or more frequent diagnostics: a regression, not pre-existing
            return None
        return (
            f"pre-existing failure: also fails on base {cp.base_commit[:10]} with the same "
            f"diagnostics; no new diagnostics from this run"
        )

    @staticmethod
    def _snapshot(cwd: Path, cp: Checkpoint) -> dict[str, bytes | None]:
        """Contents of files changed vs base before verification (None = absent)."""
        if not cp.worktree or not cp.base_commit:
            return {}
        out: dict[str, bytes | None] = {}
        for rel in git.changed_files(cwd, cp.base_commit):
            p = cwd / rel
            out[rel] = p.read_bytes() if p.is_file() and not p.is_symlink() else None
        return out

    @staticmethod
    def _restore_side_effects(
        cwd: Path,
        cp: Checkpoint,
        before: dict[str, bytes | None],
        keep_extra: set[str] | None = None,
    ) -> list[str]:
        """Undo changes verification tools made (lockfiles, generated files): only the
        agent's changes may form the diff."""
        if not cp.worktree or not cp.base_commit:
            return []
        restored = []
        changed_now = git.changed_files(cwd, cp.base_commit)
        # A lockfile updated by a tool is intended when the agent changed its manifest.
        keep = {lock for manifest, lock in LOCKFILES.items() if manifest in before}
        keep |= keep_extra or set()  # lockfiles Project OS generated for components
        for rel in changed_now:
            if rel in keep or any(rel.endswith("/" + k) for k in keep):
                continue
            p = cwd / rel
            now = p.read_bytes() if p.is_file() and not p.is_symlink() else None
            if rel in before:
                if now == before[rel]:
                    continue
                if before[rel] is None:
                    if now is not None:
                        p.unlink()  # agent had deleted it; a tool recreated it
                else:
                    p.write_bytes(before[rel] or b"")
                restored.append(rel)
            elif _tracked_at(cwd, cp.base_commit, rel):
                git.git(cwd, "checkout", cp.base_commit, "--", rel)
                restored.append(rel)
            elif p.is_file() and not p.is_symlink():
                p.unlink()  # new, untracked, created during verification
                restored.append(rel)
        return restored

    def _policy_state(
        self, run: dict[str, Any], proj: ProjectHandle, pe: PolicyEngine, cp: Checkpoint, name: str
    ) -> tuple[str, str]:
        plan_state = next(
            (
                k
                for k, v in reversed(cp.last_results.items())
                if v.get("provider") is not None and k != name
            ),
            None,
        )
        plan = AgentResult.model_validate(cp.last_results[plan_state]) if plan_state else None
        decision = pe.evaluate_plan(plan)
        self.store.audit(
            actor="policy-engine",
            channel="engine",
            action="policy.evaluate",
            target=run["id"],
            allowed=decision.outcome == "approved",
            detail={"reasons": decision.reasons},
        )
        if decision.outcome == "decision_required":
            d = self.decisions.create(
                project=proj.id,
                run_id=run["id"],
                task_id=run.get("task_id"),
                question="Authorize implementation of the proposed plan?",
                context="Policy requires human authorization:\n- " + "\n- ".join(decision.reasons),
                options=[
                    DecisionOption(id="approve", label="Authorize implementation"),
                    DecisionOption(id="reject", label="Stop the run", outcome="reject"),
                ],
                recommendation=None,
                scope=f"run:{run['id']}:state:{name}",
                ttl_hours=self.app.workspace.telegram.decision_ttl_hours,
            )
            cp.pending_decision_id = d.id
        return decision.outcome, "; ".join(decision.reasons)

    def _action_state(
        self,
        run: dict[str, Any],
        proj: ProjectHandle,
        pe: PolicyEngine,
        cp: Checkpoint,
        sdef: StateDef,
        wf: WorkflowDef | None = None,
    ) -> tuple[str, str]:
        if sdef.action == "write_report":
            details = ""
            for name in reversed(list(cp.last_results)):
                p = self.app.paths.runs_dir / run["id"] / f"{name}.details.md"
                if p.exists():
                    details = p.read_text(encoding="utf-8")
                    break
            last = next(
                (v for k, v in reversed(cp.last_results.items()) if not k.startswith("__")), {}
            )
            report = (
                f"# {run['workflow']} report — {run['id']}\n\n> Generated by Project OS "
                f"from agent output ({last.get('provider', '?')}). Agent statements are "
                f"unverified unless marked as verified facts.\n\n**Summary:** "
                f"{last.get('summary', '')}\n\n{details}\n"
            )
            if run.get("task_id"):
                tm = TaskManager(proj)
                plan = tm.task_dir(run["task_id"]) / "plan.md"
                if plan.exists() and not details:
                    report += "\n" + plan.read_text(encoding="utf-8")
                tm.write_artifact(run["task_id"], "handoff.md", report)
            else:
                name = {"onboarding": "Onboarding-Agent-Draft.md"}.get(
                    run["workflow"], f"{run['workflow']}-{run['id']}.md"
                )
                atomic_write(proj.mgmt / "Reports" / name, report)
            return "success", "report written"
        # prepare_integration
        info: dict[str, Any] = {}
        explicit = proj.config.execution.allow_local_commits
        may_commit = (
            explicit if explicit is not None else (bool(wf and wf.local_commits) or pe.can_commit())
        )
        if cp.worktree and cp.base_commit:
            wt = Path(cp.worktree)
            info["changed_files"] = git.changed_files(wt, cp.base_commit)
            if git.merging(wt):
                left = git.conflict_markers(wt, info["changed_files"])
                if left:
                    return "__blocked__", (
                        "merge conflict markers are still in: "
                        + ", ".join(left[:10])
                        + f". Resolve them in {wt}, then "
                        f"`pos resume {run['id']} --from integration`"
                    )
            if info["changed_files"]:
                diff_text = git.diff(wt, cp.base_commit, max_bytes=2_000_000)
                # Only content being added can leak through a commit; removing a line that
                # mentions a key (e.g. deleting client-side key handling) is not a leak.
                findings = diff_secret_findings(diff_text)
                if findings and findings_fingerprint(findings) == cp.accepted_secrets:
                    self.store.audit(
                        actor="engine",
                        channel="engine",
                        action="secret_scan.accepted",
                        target=run["id"],
                        allowed=True,
                        detail={"lines": [f"{f['path']}:{f['line']}" for f in findings][:50]},
                    )
                elif findings:
                    shown = "\n".join(
                        f"  {f['path']}:{f['line']}  ({f['pattern']})" for f in findings[:15]
                    )
                    more = f"\n  … and {len(findings) - 15} more" if len(findings) > 15 else ""
                    return "__blocked__", (
                        "possible secret in the change set; not committing. Lines:\n"
                        f"{shown}{more}\nInspect them in {wt}. If they are not real secrets "
                        "(e.g. test fixtures), accept exactly these lines: "
                        f"`pos resume {run['id']} --from integration --accept-secrets`. If they "
                        f"are real, remove them: `pos resume {run['id']} --from implementation`."
                    )
            if may_commit and info["changed_files"]:
                sha = git.commit_all(
                    wt,
                    f"{run.get('task_id') or run['id']}: "
                    + (
                        f"revision {cp.revision.get('number')}: "
                        f"{str(cp.revision.get('feedback', '')).splitlines()[0][:60]}"
                        if cp.revision
                        else run["objective"][:60]
                    )
                    + f"\n\nPrepared by Project OS run {run['id']}.",
                    keep=(cp.revision or {}).get("external_changes"),
                )
                info["commit"] = sha
                self.store.audit(
                    actor="engine",
                    channel="engine",
                    action="git.commit",
                    target=cp.branch,
                    allowed=True,
                    detail={"sha": sha},
                )
        if cp.worktree:
            wt = Path(cp.worktree)
            info["fingerprint"] = git.tree_fingerprint(wt)
            info["head"] = git.head(wt)
        cp.last_results["__integration__"] = info
        if run.get("task_id"):
            self._write_verification(run, cp, proj)
            if wf is None or wf.completes_task:
                # Implemented and verified: the task is done; integration is separate.
                tm = TaskManager(proj)
                with contextlib.suppress(Exception):
                    tm.transition(
                        run["task_id"],
                        TaskStatus.DONE,
                        force=True,
                        integration="pending" if info.get("changed_files") else None,
                    )
                    self._emit(
                        "task.completed",
                        run,
                        f"{run['task_id']} implemented and verified; integration pending",
                    )
            handoff = (
                f"# Handoff — {run['task_id']}\n\nRun: {run['id']}\n\nBranch: "
                f"`{cp.branch}`\n\nWorktree: `{cp.worktree}`\n\nChanged files:\n"
                + "\n".join(f"- `{f}`" for f in info.get("changed_files", []))
                + (
                    f"\n\nLocal commit: `{info['commit']}`"
                    if info.get("commit")
                    else "\n\nChanges are uncommitted in the worktree (local commits disabled)."
                )
                + "\n\nIntegration needs explicit approval: `pos changes "
                + run["id"]
                + "`, then `pos merge "
                + run["id"]
                + "`. Project OS never pushes.\n"
            )
            TaskManager(proj).write_artifact(run["task_id"], "handoff.md", handoff)
        return "success", "integration prepared"

    def _write_verification(self, run: dict[str, Any], cp: Checkpoint, proj: ProjectHandle) -> None:
        tm = TaskManager(proj)
        task: Task = tm.load(run["task_id"])
        rows = (
            "\n".join(
                f"| {v.get('state')} | `{v.get('command')}` | {v.get('exit_code')} "
                f"| {v.get('at')} |"
                for v in cp.verification
            )
            or "| — | — | — | — |"
        )
        agent_checks = []
        for name, r in cp.last_results.items():
            for item in r.get("verification", []) or []:
                agent_checks.append(
                    f"- [{'x' if item.get('passed') else ' '}] "
                    f"{item.get('criterion')} — {item.get('evidence', '')} "
                    f"_(reported by {name}, not independently verified)_"
                )
        approvals = [d for d in cp.decisions if d.get("kind") == "approval"]
        criteria = "\n".join(f"- {c}" for c in task.acceptance_criteria()) or "- none listed"
        status = (
            "UNVERIFIED — no deterministic verification commands are configured"
            if cp.unverified
            else "Deterministic verification recorded below"
        )
        content = (
            f"---\ntask: {task.id}\nrun: {run['id']}\ngenerated_at: {_now()}\n---\n\n"
            f"# Verification Evidence — {task.id}\n\n**Status:** {status}\n\n"
            f"## Acceptance criteria\n\n{criteria}\n\n"
            f"## Deterministic verification (executed by Project OS)\n\n"
            f"| State | Command | Exit code | At |\n|---|---|---|---|\n{rows}\n\n"
            f"## Agent-reported checks\n\n" + ("\n".join(agent_checks) or "- none") + "\n\n"
            "## Human approval\n\n"
            + (
                "\n".join(f"- {a['id']}: {a['option']} by {a['by']}" for a in approvals)
                or "- pending"
            )
            + "\n"
        )
        tm.write_artifact(task.id, "verification.md", content)

    def _update_summary(
        self, run: dict[str, Any], cp: Checkpoint, proj: ProjectHandle, outcome: str
    ) -> None:
        lines = [f"Run `{run['id']}` ({run['workflow']}) — **{outcome}** at {_now()}.", ""]
        for name, r in cp.last_results.items():
            if not name.startswith("__"):
                lines.append(
                    f"- {name} ({r.get('provider')}): {r.get('status')} — "
                    f"{(r.get('summary') or '')[:300]}"
                )
        if cp.branch:
            lines.append(f"- Branch: `{cp.branch}`")
        lines.append(
            f"- Agent calls: {cp.agent_calls}; repair iterations: "
            f"{cp.repair_iterations}; review rejections: {cp.review_iterations}"
        )
        TaskManager(proj).update_section(run["task_id"], "Execution Summary", "\n".join(lines))

    # ================================================================== recovery
    def recover(self, auto_resume: bool = True) -> list[tuple[str, str]]:
        """Reconcile runs whose executor died. Returns (run_id, action) pairs."""
        actions: list[tuple[str, str]] = []
        now = datetime.now(UTC)
        for run in self.store.list_runs(
            statuses=[RunStatus.RUNNING.value, RunStatus.PAUSING.value, RunStatus.CANCELLING.value],
            limit=1000,
        ):
            exp = run.get("lease_expires")
            if exp and datetime.fromisoformat(exp) > now:
                continue  # a live executor still holds the lease
            rid = run["id"]
            pid_file = self.app.paths.runs_dir / rid / "active.pid"
            if pid_file.exists():
                with contextlib.suppress(ValueError, OSError):
                    pid = int(pid_file.read_text())
                    if _pid_alive(pid):
                        with contextlib.suppress(ProcessLookupError, PermissionError):
                            os.killpg(pid, signal.SIGKILL)
                        actions.append((rid, f"killed orphaned process group {pid}"))
                pid_file.unlink(missing_ok=True)
            cp = Checkpoint.model_validate_json(run["checkpoint"])
            if run["status"] == RunStatus.CANCELLING.value:
                self._finish(rid, RunStatus.CANCELLED, "cancelled (recovered after restart)", cp)
                actions.append((rid, "cancelled"))
                continue
            if run["status"] == RunStatus.PAUSING.value:
                self.store.update_run(rid, status=RunStatus.PAUSED, pause_requested=False)
                actions.append((rid, "paused"))
                continue
            safe = True
            if cp.in_flight:
                try:
                    proj = self.app.project(run["project"])
                    wf = load_workflow(run["workflow"], proj, self.app.workspace_root)
                    sdef = wf.states[cp.in_flight]
                    safe = sdef.type in WRITE_SAFE_RECOVERY or (
                        sdef.type == "agent" and sdef.access == "read"
                    )
                except Exception:
                    safe = False
            detail = ""
            if cp.worktree and Path(cp.worktree).exists():
                with contextlib.suppress(GitError):
                    st = git.status(Path(cp.worktree))
                    detail = f"; worktree has {len(st.entries)} changed path(s)"
            if safe and auto_resume:
                if cp.in_flight:
                    cp.state = cp.in_flight
                    cp.state_visits[cp.state] = max(0, cp.state_visits.get(cp.state, 1) - 1)
                cp.in_flight = None
                self.store.update_run(
                    rid,
                    status=RunStatus.QUEUED,
                    checkpoint=cp,
                    error="requeued after interruption" + detail,
                )
                actions.append((rid, "requeued (interrupted state had no side effects)"))
            else:
                if cp.in_flight:
                    cp.state = cp.in_flight
                    cp.state_visits[cp.state] = max(0, cp.state_visits.get(cp.state, 1) - 1)
                self.store.update_run(
                    rid,
                    status=RunStatus.INTERRUPTED,
                    checkpoint=cp,
                    error=f"interrupted during '{cp.in_flight}', which may "
                    f"have side effects{detail}; inspect, then `pos resume "
                    f"{rid}` to re-run that state or `pos cancel {rid}`",
                )
                self._emit(
                    "run.interrupted",
                    self.store.get_run(rid),
                    f"{rid} interrupted; human intervention required",
                )
                actions.append((rid, "interrupted (needs human intervention)"))
        return actions

    # ================================================================== ask
    async def ask(
        self,
        project_id: str,
        role: str,
        question: str,
        cancel: asyncio.Event | None = None,
        *,
        template: str = "ask",
        extra: dict[str, Any] | None = None,
    ) -> AgentResult:
        """Read-only consultation. Never modifies files (provider read-only mode)."""
        proj, pe = self._ctx(project_id)
        assignment = effective_agent(self.app.workspace, proj.config, role)
        provider = ProviderRouter(self.store).choose(role, assignment)
        adapter = get_adapter(provider)
        built = ContextBuilder(self.app.workspace_root, proj).build(
            role=role, template=template, objective=question, access="read", extra=extra
        )
        key = f"ask-{uuid.uuid4().hex[:8]}"
        rdir = self.app.paths.runs_dir / "ask"
        inv = self.store.start_invocation(
            run_id=None,
            project=proj.id,
            state=None,
            role=role,
            provider=provider,
            context_manifest=built.manifest(),
            stdout_path=str(rdir / f"{key}.stdout.log"),
            stderr_path=str(rdir / f"{key}.stderr.log"),
        )
        resp = await adapter.invoke(
            AgentRequest(
                role=role,
                prompt=built.prompt,
                cwd=proj.root,
                access="read",
                run_dir=rdir,
                timeout=pe.execution.timeout_seconds,
                model=assignment.model if provider == assignment.provider else None,
                schema=result_json_schema(),
                invocation_key=key,
                options={
                    **assignment.options,
                    "project_root": str(proj.root),
                    "scenario_key": template,
                },
            ),
            cancel,
        )
        self.store.finish_invocation(
            inv,
            status=resp.result.status.value,
            exit_code=resp.exit_code,
            session_id=resp.session_id,
            cost_usd=resp.cost_usd,
            usage=resp.usage,
            error=resp.error,
        )
        return resp.result
