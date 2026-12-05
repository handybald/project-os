"""Human-requested revisions of an existing implementation.

`pos revise RUN-0011 "feedback"` continues the original task on the original branch: a linked
revision run reuses the original worktree (or re-attaches the preserved branch), keeps all
previous commits and uncommitted changes, records the feedback, invalidates the previous
verification and integration approval, and ends at a fresh integration request.

Small, unambiguous feedback goes straight to the Developer (`revision` workflow); feedback that
needs interpretation goes through the Manager first (`revision-managed`).
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from projectos.core.orchestrator import Orchestrator, load_workflow
from projectos.core.task_manager import TaskManager
from projectos.exceptions import (
    ConflictError,
    GitError,
    NotFoundError,
    PolicyViolation,
    ValidationError,
)
from projectos.integrations import git
from projectos.models.run import TERMINAL_RUN_STATUSES, Checkpoint, RunStatus
from projectos.models.task import TaskStatus
from projectos.services.workspace_service import App, ProjectHandle

RUN_REF_RE = re.compile(r"\bRUN-\d{4,}\b", re.IGNORECASE)
DIRECT_MAX_CHARS = 600


@dataclass
class Target:
    run: dict[str, Any]
    cp: Checkpoint
    proj: ProjectHandle
    requested: str  # the run the human named (may have been superseded since)


def _load(app: App, run_id: str) -> tuple[dict[str, Any], Checkpoint]:
    run = app.store.get_run(run_id)
    return run, Checkpoint.model_validate_json(run["checkpoint"])


def resolve(app: App, ref: str) -> Target:
    """A run id, or a task id (its latest run with a branch). Follows supersession, so
    revising an already-revised run continues the newest revision."""
    ref = ref.strip().upper()
    if ref.startswith("RUN-"):
        run, cp = _load(app, ref)
    else:
        runs = [
            r
            for r in app.store.list_runs(limit=1000)
            if (r.get("task_id") or "").upper() == ref
            and Checkpoint.model_validate_json(r["checkpoint"]).branch
        ]
        if not runs:
            raise NotFoundError(f"no implementation run found for {ref}")
        run = max(runs, key=lambda r: r["created_at"])
        cp = Checkpoint.model_validate_json(run["checkpoint"])
    requested = run["id"]
    seen = {run["id"]}
    while cp.superseded_by and cp.superseded_by not in seen:
        seen.add(cp.superseded_by)
        run, cp = _load(app, cp.superseded_by)
    return Target(run, cp, app.project(run["project"]), requested)


def _verified_tree(wt: Path, tree: str) -> dict[str, tuple[str, str]] | None:
    out = git.git(wt, "ls-tree", "-r", "--full-tree", tree, check=False)
    if not out.strip():
        return None
    entries: dict[str, tuple[str, str]] = {}
    for line in out.splitlines():
        meta, _, path = line.partition("\t")
        mode, _type, blob = meta.split()
        entries[path] = (mode, blob)
    return entries


def _mode(p: Path) -> str:
    if p.is_symlink():
        return "120000"
    return "100755" if os.access(p, os.X_OK) else "100644"


def external_changes(wt: Path, cp: Checkpoint) -> list[dict[str, Any]]:
    """Uncommitted changes that are not part of what Project OS verified (e.g. edits a human
    made in the worktree while testing). They are kept, reported, and never committed or
    discarded automatically."""
    info = cp.last_results.get("__integration__", {})
    fp = info.get("fingerprint")
    if not fp or git.tree_fingerprint(wt) == fp:
        return []
    entries = git.uncommitted_changes(wt)
    verified = _verified_tree(wt, fp)
    if verified is None:
        return entries
    out = []
    for e in entries:
        p = wt / e["path"]
        current = None if e["blob"] is None else (_mode(p), e["blob"])
        if verified.get(e["path"]) == current:
            continue  # uncommitted but exactly what was verified (local commits disabled)
        out.append(e)
    return out


def describe(e: dict[str, Any]) -> str:
    if e.get("blob") is None:
        return f"deleted {e['path']}"
    if e.get("mode_only"):
        return f"mode change {e['path']} ({e.get('head_mode')} → executable bit changed)"
    if e.get("status") == "??":
        return f"new file {e['path']}"
    return f"modified {e['path']}"


def choose_mode(feedback: str, requested: str = "auto") -> str:
    """direct = straight to the Developer; manager = Manager interprets/plans first."""
    if requested in ("direct", "manager"):
        return requested
    lines = [ln for ln in feedback.splitlines() if ln.strip()]
    items = [ln for ln in lines if re.match(r"\s*([-*•]|\d+[.)])\s", ln)]
    long = len(feedback) > DIRECT_MAX_CHARS or len(lines) > 4 or len(items) >= 3
    return "manager" if long else "direct"


def _merged(proj: ProjectHandle, cp: Checkpoint) -> bool:
    if not cp.branch or not cp.base_commit or not git.branch_exists(proj.root, cp.branch):
        return False
    target = proj.config.git.base_branch or git.discover_base_branch(proj.root) or "main"
    ahead = git.git(proj.root, "rev-list", "--count", f"{cp.base_commit}..{cp.branch}").strip()
    return ahead not in ("", "0") and git.is_ancestor(proj.root, cp.branch, target)


def check(app: App, t: Target) -> None:
    """Raise unless the implementation can be revised safely."""
    run, cp, proj = t.run, t.cp, t.proj
    status = RunStatus(run["status"])
    if status not in TERMINAL_RUN_STATUSES and status != RunStatus.AWAITING_APPROVAL:
        raise ConflictError(
            f"{run['id']} is {status.value}; wait for it to stop (or `pos cancel {run['id']}`) "
            f"before requesting a revision"
        )
    if not cp.branch or not cp.base_commit:
        raise ValidationError(f"{run['id']} has no implementation branch to revise")
    if _merged(proj, cp):
        raise ConflictError(f"{cp.branch} is already merged; request further changes as a new task")
    wt = Path(cp.worktree) if cp.worktree else None
    if wt and wt.exists():
        current = git.current_branch(wt)
        if current != cp.branch:
            raise ConflictError(f"worktree {wt} is on {current!r}, expected {cp.branch!r}")
    elif not git.branch_exists(proj.root, cp.branch):
        raise NotFoundError(
            f"{run['id']}: worktree and branch {cp.branch} are gone; nothing to revise"
        )
    if run.get("task_id"):
        for r in app.store.list_runs(project=proj.id, limit=500):
            if (
                r["id"] != run["id"]
                and r.get("task_id") == run["task_id"]
                and RunStatus(r["status"]) not in TERMINAL_RUN_STATUSES
            ):
                raise ConflictError(f"{run['task_id']} already has an active run {r['id']}")


def revise(
    app: App,
    ref: str,
    feedback: str,
    *,
    actor: str,
    channel: str = "cli",
    mode: str = "auto",
    replaces_task: str | None = None,
    sync: bool = False,
) -> str:
    """Queue a revision run of an existing implementation. Returns the new run id.

    `sync`: bring the branch up to date with the target first. Project OS merges the target
    into the branch itself (Knowledge-doc conflicts keep both sides). Without remaining
    conflicts the revision starts at verification (no agent call); otherwise the Developer
    only resolves the conflict markers it is given."""
    feedback = feedback.strip()
    if sync:
        mode = "direct"
    elif not feedback:
        raise ValidationError("describe the correction you want")
    t = resolve(app, ref)
    check(app, t)
    run, cp, proj = t.run, t.cp, t.proj
    orch = Orchestrator(app)
    _, pe = orch._ctx(proj.id)
    decision = pe.can_start_run(channel, writes=True)
    app.store.audit(
        actor=actor,
        channel=channel,
        action="run.revise",
        target=run["id"],
        allowed=decision.outcome == "approved",
        detail={"reasons": decision.reasons, "feedback": feedback[:500]},
    )
    if decision.outcome != "approved":
        raise PolicyViolation("; ".join(decision.reasons))

    chosen = choose_mode(feedback, mode)
    workflow = "revision" if chosen == "direct" else "revision-managed"
    wf = load_workflow(workflow, proj, app.workspace_root)
    root = (cp.revision or {}).get("root") or run["id"]
    number = int((cp.revision or {}).get("number", 0)) + 1
    wt = Path(cp.worktree) if cp.worktree else None
    reattached = False
    if not (wt and wt.exists()):
        # Preserved branch, worktree removed (e.g. by cleanup): check it out again.
        wt = app.paths.worktrees_dir / proj.id / f"{root}-rev{number}"
        try:
            git.attach_worktree(proj.root, wt, cp.branch or "")
        except GitError as exc:
            raise ConflictError(f"cannot recreate the worktree for {cp.branch}: {exc}") from exc
        orch._install_worktree_files(proj, wt)
        reattached = True
    external = external_changes(wt, cp) if not reattached else []
    dev = next(
        (v for k, v in reversed(cp.last_results.items()) if v.get("role") == "developer"),
        {},
    )
    commits = git.git(wt, "log", "--oneline", f"{cp.base_commit}..HEAD", check=False)
    base_commit, start, synced = cp.base_commit, wf.initial_state, None
    if sync:
        from projectos.services.integration_service import target_branch

        target = target_branch(proj)
        if git.merging(wt):
            raise ConflictError(f"{wt} already has a merge in progress; finish or abort it first")
        if not git.is_clean(wt):
            # The verified, not yet committed implementation goes on the branch first.
            git.commit_all(
                wt,
                f"{run.get('task_id') or run['id']}: {run['objective'][:60]}"
                f"\n\nPrepared by Project OS run {run['id']}.",
                keep=external,
            )
        tip = git.rev(proj.root, target)
        remaining = git.merge_in(
            wt, target, f"Merge {target} into {cp.branch}\n\nProject OS sync of {run['id']}."
        )
        # From now on the run's own changes are measured against the target it was synced to.
        base_commit = tip
        synced = {"target": target, "tip": tip, "conflicts": remaining}
        if remaining:
            feedback = (
                f"Project OS merged the current {target} into this branch to bring it up to "
                f"date. These files have merge conflict markers: {', '.join(remaining)}. "
                "Resolve every conflict (keep both sides' intent: this task's change applied "
                f"on top of {target}'s current code), remove all markers, and make the tests "
                "pass. Change nothing else; do not run git merge, rebase or commit."
                + (f"\nHuman note: {feedback}" if feedback else "")
            )
        else:
            feedback = feedback or f"Branch brought up to date with {target}; re-verify."
            start = "verification" if "verification" in wf.states else start
    revision = {
        "of": run["id"],
        "root": root,
        "number": number,
        "feedback": feedback,
        "by": actor,
        "channel": channel,
        "at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "mode": chosen,
        "external_changes": external,
        "previous": {
            "summary": str(dev.get("summary", ""))[:1500],
            "changed_files": git.changed_files(wt, cp.base_commit or "HEAD"),
            "commits": commits.splitlines()[:20],
        },
        "reattached_worktree": reattached,
        "replaces_task": replaces_task,
        "sync": synced,
    }
    new_cp = Checkpoint(
        state=start,
        worktree=str(wt),
        branch=cp.branch,
        base_commit=base_commit,
        providers=dict(cp.providers),  # same providers where still usable (affinity)
        revision=revision,
    )
    objective = run["objective"] or (run.get("task_id") or "")
    new_id = app.store.create_run(
        project=proj.id,
        workflow=workflow,
        objective=objective,
        task_id=run.get("task_id"),
        checkpoint=new_cp,
        origin=channel,
    )
    # The previous implementation's pending approval (if any) no longer applies.
    orch.supersede(run["id"], new_id, actor=actor)
    if run.get("task_id"):
        tm = TaskManager(proj)
        task = tm.load(run["task_id"])
        history = [
            *task.meta.revisions,
            {
                "n": number,
                "run": new_id,
                "of": run["id"],
                "feedback": feedback[:1000],
                "by": actor,
                "at": revision["at"],
            },
        ]
        tm.transition(
            run["task_id"],
            TaskStatus.IN_PROGRESS,
            force=True,
            run_id=new_id,
            integration=None,
            branch=cp.branch,
            revisions=history,
        )
    if replaces_task:
        cancel_workaround(app, proj, replaces_task, run, new_id, actor=actor)
    orch._emit(
        "run.queued",
        app.store.get_run(new_id),
        f"{new_id} queued: revision {number} of {run['id']} ({run.get('task_id') or ''}): "
        f"{feedback[:200]}",
    )
    return new_id


def cancel_workaround(
    app: App,
    proj: ProjectHandle,
    task_id: str,
    original: dict[str, Any],
    revision_run: str,
    *,
    actor: str,
) -> None:
    """Cancel a task that was created only to correct an existing implementation, with a
    reference to the revision that handles it. Its history is kept."""
    tm = TaskManager(proj)
    task = tm.load(task_id)
    if task.meta.status in (TaskStatus.DONE, TaskStatus.CANCELLED):
        return
    for r in app.store.list_runs(project=proj.id, limit=500):
        if r.get("task_id") == task_id and RunStatus(r["status"]) not in TERMINAL_RUN_STATUSES:
            raise ConflictError(f"{task_id} has an active run {r['id']}; cancel it first")
    note = (
        f"Cancelled by {actor}: this task asked for a correction to "
        f"{original.get('task_id') or original['id']}'s implementation ({original['id']}). "
        f"It is handled as revision {revision_run} on the original branch."
    )
    prev = task.sections.get("Execution Summary", "").strip()
    tm.update_section(task_id, "Execution Summary", (prev + "\n\n" if prev else "") + note)
    tm.transition(task_id, TaskStatus.CANCELLED, force=True)
    app.store.audit(
        actor=actor,
        channel="engine",
        action="task.cancel",
        target=task_id,
        allowed=True,
        detail={"superseded_by": revision_run, "original": original["id"]},
    )


# ------------------------------------------------------------ cross-worktree routing


def referenced_implementation(app: App, proj: ProjectHandle, text: str) -> dict[str, Any] | None:
    """A revisable implementation run of this project that `text` refers to, or None."""
    for ref in dict.fromkeys(m.upper() for m in RUN_REF_RE.findall(text or "")):
        with contextlib.suppress(Exception):
            t = resolve(app, ref)
            if t.proj.id != proj.id:
                continue
            check(app, t)
            return {
                "run": t.run["id"],
                "requested": ref,
                "task": t.run.get("task_id"),
                "branch": t.cp.branch,
            }
    return None
