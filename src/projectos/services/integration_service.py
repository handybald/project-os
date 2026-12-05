"""Integration of finished run branches, and safe worktree cleanup.

Merging is always an explicit human action. Safety checks before any merge:
- the run's changes are unchanged since verification (worktree fingerprint + branch head),
- the main checkout is on the target branch with no modified tracked files,
- the merge has no conflicts (computed with `git merge-tree`, touching nothing),
- the merge is a normal `git merge --no-ff` (never forced); on failure it is aborted.
"""

from __future__ import annotations

import contextlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from projectos.core.orchestrator import Orchestrator
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ConflictError, GitError, NotFoundError, ValidationError
from projectos.integrations import git
from projectos.models.run import TERMINAL_RUN_STATUSES, Checkpoint, RunStatus
from projectos.services.workspace_service import App, ProjectHandle


def _run(app: App, run_id: str) -> tuple[dict[str, Any], Checkpoint, ProjectHandle]:
    run = app.store.get_run(run_id)
    return run, Checkpoint.model_validate_json(run["checkpoint"]), app.project(run["project"])


def target_branch(proj: ProjectHandle) -> str:
    return proj.config.git.base_branch or git.discover_base_branch(proj.root) or "main"


@dataclass
class Changes:
    run_id: str
    project: str
    task_id: str | None
    status: str
    branch: str | None
    target: str
    worktree: str | None
    files: list[str] = field(default_factory=list)
    stat: str = ""
    commits: list[str] = field(default_factory=list)
    verification: list[str] = field(default_factory=list)
    integration: str | None = None
    pending_decision: str | None = None
    modified_since_verification: bool = False
    merged: bool = False
    revision: dict[str, Any] | None = None
    superseded_by: str | None = None
    external: list[str] = field(default_factory=list)  # uncommitted, not made by Project OS


def changes(app: App, run_id: str) -> Changes:
    run, cp, proj = _run(app, run_id)
    target = target_branch(proj)
    ch = Changes(run_id, proj.id, run.get("task_id"), run["status"], cp.branch, target, cp.worktree)
    if run.get("task_id"):
        with contextlib.suppress(Exception):
            ch.integration = TaskManager(proj).load(run["task_id"]).meta.integration
    ch.pending_decision = cp.pending_decision_id
    ch.superseded_by = cp.superseded_by
    if cp.revision:
        from projectos.services.revision_service import describe

        ch.revision = {k: cp.revision.get(k) for k in ("of", "number", "feedback", "by", "at")}
        ch.external = [describe(e) for e in cp.revision.get("external_changes") or []]
    for v in cp.verification:
        if v.get("skipped"):
            ch.verification.append(f"SKIPPED: {v['skipped']}")
        elif v.get("preexisting"):
            ch.verification.append(f"{v['command']} → exit {v['exit_code']} (pre-existing)")
        elif v.get("restored"):
            continue
        else:
            ch.verification.append(f"{v['command']} → exit {v.get('exit_code')}")
    if cp.worktree and cp.base_commit and Path(cp.worktree).exists():
        wt = Path(cp.worktree)
        # Human edits kept uncommitted are listed separately; they are not part of a merge,
        # so with such edits present the summary shows what is committed on the branch.
        kept = {e["path"] for e in (cp.revision or {}).get("external_changes") or []}
        committed = git.git(wt, "diff", "--name-only", cp.base_commit, "HEAD", check=False)
        ch.files = sorted(
            set(committed.split())
            | {f for f in git.changed_files(wt, cp.base_commit) if f not in kept}
        )
        stat_args = [cp.base_commit, "HEAD"] if kept else [cp.base_commit]
        ch.stat = git.git(wt, "diff", "--stat", *stat_args, check=False).strip()
        ch.commits = git.git(
            wt, "log", "--oneline", f"{cp.base_commit}..HEAD", check=False
        ).splitlines()
        info = cp.last_results.get("__integration__", {})
        if info.get("fingerprint"):
            ch.modified_since_verification = git.tree_fingerprint(wt) != info[
                "fingerprint"
            ] or git.head(wt) != info.get("head")
    elif cp.branch and cp.base_commit and git.branch_exists(proj.root, cp.branch):
        # Worktree removed (e.g. `pos cleanup`): the committed branch is the change.
        rng = f"{cp.base_commit}..{cp.branch}"
        ch.files = sorted(
            f for f in git.git(proj.root, "diff", "--name-only", rng, check=False).split("\n") if f
        )
        ch.stat = git.git(proj.root, "diff", "--stat", rng, check=False).strip()
        ch.commits = [
            c for c in git.git(proj.root, "log", "--oneline", rng, check=False).split("\n") if c
        ]
    if cp.branch and git.branch_exists(proj.root, cp.branch):
        ch.merged = git.is_ancestor(proj.root, cp.branch, target) and bool(ch.commits)
    return ch


def diff(app: App, run_id: str) -> str:
    _, cp, _ = _run(app, run_id)
    if not cp.worktree or not cp.base_commit or not Path(cp.worktree).exists():
        raise NotFoundError(f"{run_id} has no worktree")
    return git.diff(Path(cp.worktree), cp.base_commit, max_bytes=500_000)


class NeedsSync(ConflictError):
    """The run branch conflicts with the target in code: `sync` resolves it."""

    def __init__(self, message: str, files: list[str]) -> None:
        super().__init__(message)
        self.files = files


def merge(app: App, run_id: str, *, actor: str, channel: str = "cli", finish: bool = True) -> str:
    """Merge the run branch into its target branch after all safety checks."""
    run, cp, proj = _run(app, run_id)
    orch = Orchestrator(app)
    if not cp.branch or not cp.base_commit:
        if RunStatus(run["status"]) == RunStatus.AWAITING_APPROVAL and cp.pending_decision_id:
            gate = orch.decisions.get(cp.pending_decision_id)
            option = "merge" if gate.option("merge") else "approve"
            orch.resolve_decision(cp.pending_decision_id, option, actor=actor, channel=channel)
            if finish:
                _finish_run(app, run_id, orch)
            return f"{run_id} approved; a {run['workflow']} run changes no code, nothing to merge"
        raise ValidationError(f"{run_id} has no run branch to merge")
    if cp.superseded_by:
        raise ConflictError(
            f"{run_id} was superseded by revision {cp.superseded_by}; its approval no longer "
            f"applies (`pos changes {cp.superseded_by}`)"
        )
    status = RunStatus(run["status"])
    if status == RunStatus.AWAITING_APPROVAL and cp.pending_decision_id:
        # `pos merge` is the explicit authorization: resolve the integration gate with it.
        gate = orch.decisions.get(cp.pending_decision_id)
        option = "merge" if gate.option("merge") else "approve"  # older approval requests
        orch.resolve_decision(cp.pending_decision_id, option, actor=actor, channel=channel)
        if run.get("task_id"):
            _mark(app, proj, run, "approved")
        if finish:
            _finish_run(app, run_id, orch)
        run, cp, proj = _run(app, run_id)
        status = RunStatus(run["status"])
    task = TaskManager(proj).load(run["task_id"]) if run.get("task_id") else None
    # After the gate the run only has its terminal step left (QUEUED until the executor runs it).
    human_approved = any(
        d.get("kind") == "approval" and d.get("option") in ("approve", "merge")
        for d in cp.decisions
    )
    approved = human_approved or (task is not None and task.meta.integration == "approved")
    if status not in (RunStatus.COMPLETED, RunStatus.QUEUED) or not approved:
        raise ConflictError(
            f"{run_id} is {status.value} (integration: "
            f"{task.meta.integration if task else 'n/a'}); only approved runs can be merged"
        )
    if not cp.branch:
        raise ValidationError(f"{run_id} has no run branch to merge")
    branch = cp.branch
    info = cp.last_results.get("__integration__", {})
    if not info.get("fingerprint"):
        raise ValidationError(f"{run_id} has no verified snapshot; re-run the task")
    wt = Path(cp.worktree) if cp.worktree else Path("/nonexistent")
    if not wt.exists():
        # Worktree removed: merge only the exact verified commit and tree on the branch.
        if not git.branch_exists(proj.root, branch):
            raise ValidationError(f"{run_id}: branch {branch} no longer exists")
        tip = git.rev(proj.root, branch)
        tip_tree = git.git(proj.root, "rev-parse", f"{branch}^{{tree}}").strip()
        if tip != info.get("head") or tip_tree != info["fingerprint"]:
            raise ConflictError(
                f"{run_id}: {branch} is not the commit Project OS verified (worktree already "
                f'removed). Nothing was merged; `pos revise {run_id} "…"` re-verifies it'
            )
        tree = tip_tree
    else:
        tree = git.tree_fingerprint(wt)
    if wt.exists() and (tree != info["fingerprint"] or git.head(wt) != info.get("head")):
        names = git.git(wt, "diff", "--name-status", info["fingerprint"], tree, check=False).split(
            "\n"
        )
        files = (
            ", ".join(" ".join(n.split()) for n in names if n.strip()) or "commits on the branch"
        )
        raise ConflictError(
            f"{run_id}: the worktree changed after verification ({files}) in {wt}. "
            f"Nothing was merged. Either undo those edits there (e.g. `git -C {wt} checkout -- "
            f"<file>`) and run `pos merge {run_id}` again, or start a revision "
            f'(`pos revise {run_id} "<what to change>"`); edits made outside Project OS '
            f"stay out of the merge"
        )
    # Commit verified-but-uncommitted changes (merge authorization covers the run branch).
    if wt.exists() and not git.is_clean(wt):
        sha = git.commit_all(
            wt,
            f"{run.get('task_id') or run_id}: {run['objective'][:60]}"
            f"\n\nPrepared by Project OS run {run_id}.",
            keep=(cp.revision or {}).get("external_changes"),
        )
        app.store.audit(
            actor=actor,
            channel=channel,
            action="git.commit",
            target=cp.branch,
            allowed=True,
            detail={"sha": sha},
        )
        info["head"] = git.head(wt)  # same verified tree, now committed
        cp.last_results["__integration__"] = info
        app.store.update_run(run_id, checkpoint=cp)
    target = target_branch(proj)
    root = proj.root
    current = git.current_branch(root)
    if current != target:
        raise ConflictError(
            f"{proj.root} is on {current!r}, not {target!r}; check out {target} "
            f"yourself (Project OS does not switch your branches)"
        )
    # git merge never overwrites local modifications; still refuse up front if any locally
    # modified tracked file is one the branch changes, and report unrelated local edits.
    dirty = set(git.tracked_changes(root))
    branch_files = set(git.git(root, "diff", "--name-only", f"{target}...{branch}").split())
    untracked = set(git.git(root, "ls-files", "--others", "--exclude-standard").split())
    overlap = sorted((dirty | untracked) & branch_files)
    # Untracked files exactly as `pos init` created them (manifest hash) are Project OS
    # placeholders, not user edits: the run's version may replace them (a copy is kept).
    placeholders = _untouched_placeholders(root, [f for f in overlap if f in untracked])
    overlap = [f for f in overlap if f not in placeholders]
    if overlap:
        # Say exactly what the local change is, so keeping it is one obvious command.
        modes = {e["path"]: e for e in git.uncommitted_changes(root)}
        described = []
        for f in overlap[:8]:
            e = modes.get(f, {})
            if e.get("mode_only"):
                described.append(f"{f} (only the executable bit; content unchanged)")
            elif f in untracked:
                described.append(f"{f} (untracked)")
            else:
                described.append(f)
        files = " ".join(overlap[:8])
        tracked = " ".join(f for f in overlap[:8] if f not in untracked)
        raise ConflictError(
            "uncommitted local changes in files this merge would change: "
            + ", ".join(described)
            + ". Project OS never commits, stashes or discards your edits. Keep them: "
            f'`git -C {root} add {files} && git -C {root} commit -m "…"`, then '
            f"`pos merge {run_id}` (your change stays, the run's change merges on top); or "
            + (f"drop them: `git -C {root} checkout -- {tracked}`" if tracked else "remove them")
        )
    if git.is_ancestor(root, branch, target):
        _mark(app, proj, run, "merged")
        return f"{branch} is already merged into {target}"
    conflicts = git.merge_conflicts(root, target, branch)
    code_conflicts = [f for f in conflicts if not git.union_doc(f)]
    if code_conflicts:
        raise NeedsSync(
            f"merging {branch} into {target} would conflict in code: "
            + ", ".join(code_conflicts[:10])
            + f". `pos update {run_id}` brings the branch up to date: Project OS merges {target} "
            "in, the Developer resolves only the conflicting code, then you approve again.",
            code_conflicts,
        )
    gate_note = ""
    if proj.config.quality.merge_gate:
        from projectos.services import merge_gate

        results = merge_gate.run(app, proj, run_id, branch, target)
        gate_note = (
            "; merge gate skipped (documentation-only change)"
            if results and "documentation-only" in results[0]["command"]
            else f"; merge gate passed ({len(results)} checks on the merge result)"
        )
    msg = (
        f"Merge {branch} ({run.get('task_id') or run_id})\n\n"
        f"Approved by {actor}; Project OS run {run_id}."
    )
    backup = app.paths.runs_dir / run_id / "replaced-placeholders"
    for f in placeholders:
        dest = backup / f
        dest.parent.mkdir(parents=True, exist_ok=True)
        (root / f).replace(dest)
    try:
        try:
            git.git(root, "merge", "--no-ff", "--no-edit", "-m", msg, branch, timeout=300)
        except GitError:
            # Knowledge documents both sides added to: keep both (union), then commit.
            if not git.conflicted_files(root) or git.resolve_union_docs(root):
                raise
            git.git(root, "commit", "-q", "--no-edit", "-m", msg)
            gate_note += "; Knowledge-doc conflicts resolved by keeping both sides"
    except GitError as exc:
        with contextlib.suppress(GitError):
            git.git(root, "merge", "--abort")
        for f in placeholders:  # put the placeholders back exactly as they were
            with contextlib.suppress(OSError):
                (backup / f).replace(root / f)
        raise ConflictError(f"merge failed and was aborted: {exc}") from exc
    if placeholders:
        gate_note += (
            f"; replaced untouched Project OS placeholder(s) {', '.join(placeholders)} "
            f"(copies in {backup})"
        )
    sha = git.head(root)
    app.store.audit(
        actor=actor,
        channel=channel,
        action="git.merge",
        target=f"{branch}->{target}",
        allowed=True,
        detail={"sha": sha, "run": run_id},
    )
    _mark(app, proj, run, "merged")
    with contextlib.suppress(GitError):
        management_checkpoint(app, proj, f"Project OS: {run.get('task_id') or run_id} merged")
    note = (
        f"; left your uncommitted edits untouched: {', '.join(sorted(dirty)[:5])}" if dirty else ""
    )
    return f"merged {branch} into {target} ({sha[:10]}); not pushed{gate_note}{note}"


def reject(
    app: App,
    run_id: str,
    *,
    actor: str,
    channel: str = "cli",
    note: str | None = None,
    finish: bool = True,
) -> str:
    run, cp, _proj = _run(app, run_id)
    if run["status"] != RunStatus.AWAITING_APPROVAL.value or not cp.pending_decision_id:
        raise ConflictError(f"{run_id} is {run['status']}; nothing to reject")
    Orchestrator(app).resolve_decision(
        cp.pending_decision_id, "reject", actor=actor, channel=channel, note=note
    )
    if finish:
        _finish_run(app, run_id, Orchestrator(app))
    return f"{run_id}: integration rejected; branch {cp.branch} kept"


def _finish_run(app: App, run_id: str, orch: Orchestrator, timeout: float = 60) -> None:
    """Let the run reach its terminal state after a gate (daemon or in-process)."""
    import time

    from projectos.services import run_service

    mode, _ = run_service.dispatch(app, run_id, detach=False, orch=orch)
    if mode == "foreground":
        return
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if RunStatus(app.store.get_run(run_id)["status"]) in TERMINAL_RUN_STATUSES:
            return
        time.sleep(0.5)


def _mark(app: App, proj: ProjectHandle, run: dict[str, Any], state: str) -> None:
    if run.get("task_id"):
        tm = TaskManager(proj)
        t = tm.load(run["task_id"])
        t.meta.integration = state  # type: ignore[assignment]
        tm.save(t)


# ------------------------------------------------------------------ worktrees


@dataclass
class WorktreeInfo:
    run_id: str
    project: str
    path: str
    branch: str | None
    run_status: str
    exists: bool
    dirty: bool = False
    commits: int = 0
    merged: bool = False
    removable: bool = False
    reason: str = ""


def worktrees(app: App) -> list[WorktreeInfo]:
    out: list[WorktreeInfo] = []
    for run in app.store.list_runs(limit=1000):
        cp = Checkpoint.model_validate_json(run["checkpoint"])
        if not cp.worktree:
            continue
        wt = Path(cp.worktree)
        info = WorktreeInfo(
            run["id"], run["project"], str(wt), cp.branch, run["status"], wt.exists()
        )
        if not info.exists:
            info.reason = "already removed"
            out.append(info)
            continue
        try:
            proj = app.project(run["project"])
            info.dirty = not git.is_clean(wt)
            if cp.base_commit:
                info.commits = len(
                    git.git(
                        wt, "log", "--oneline", f"{cp.base_commit}..HEAD", check=False
                    ).splitlines()
                )
            if cp.branch and info.commits:
                info.merged = git.is_ancestor(proj.root, cp.branch, target_branch(proj))
        except Exception as exc:  # unreadable worktree: never removable automatically
            info.reason = f"cannot inspect: {exc}"
            out.append(info)
            continue
        terminal = RunStatus(run["status"]) in TERMINAL_RUN_STATUSES
        if not terminal:
            info.reason = "run is active/paused/awaiting a decision"
        elif info.dirty:
            info.reason = "uncommitted changes (use --include-uncommitted to remove)"
        else:
            info.removable = True
            info.reason = (
                "merged"
                if info.merged
                else "committed work stays on its branch"
                if info.commits
                else "no changes"
            )
        out.append(info)
    return out


def cleanup(
    app: App, *, apply: bool, include_uncommitted: bool = False, delete_merged_branches: bool = True
) -> list[str]:
    actions: list[str] = []
    seen: set[str] = set()
    for w in worktrees(app):
        # A revision run reuses its original run's worktree: handle each path once.
        if not w.exists or w.path in seen:
            continue
        seen.add(w.path)
        allowed = w.removable or (
            include_uncommitted
            and RunStatus(w.run_status) in TERMINAL_RUN_STATUSES
            and w.reason.startswith("uncommitted")
        )
        if not allowed:
            actions.append(f"keep {w.run_id}: {w.reason}")
            continue
        verb = "remove" if apply else "would remove"
        actions.append(f"{verb} {w.run_id} worktree ({w.reason})")
        if w.merged and w.branch and delete_merged_branches:
            actions.append(f"{'delete' if apply else 'would delete'} merged branch {w.branch}")
        if not apply:
            continue
        proj = app.project(w.project)
        try:
            git.remove_worktree(proj.root, Path(w.path), force=include_uncommitted and w.dirty)
        except GitError as exc:
            actions.append(f"  failed: {exc}")
            continue
        if w.merged and w.branch and delete_merged_branches:
            # -d (not -D): git refuses unless the branch is fully merged.
            with contextlib.suppress(GitError):
                git.git(proj.root, "branch", "-d", w.branch)
    if apply:
        for pid in app.project_ids():
            with contextlib.suppress(Exception):
                git.git(app.project(pid).root, "worktree", "prune")
        base = app.paths.worktrees_dir
        for d in base.glob("*/baseline-*") if base.exists() else []:
            shutil.rmtree(d, ignore_errors=True)
    return actions


def management_checkpoint(app: App, proj: ProjectHandle, message: str) -> str | None:
    """Optional commit of Project OS-owned management files only (never pushes).

    `git commit --only -- <mgmt>` commits exactly the management directory; anything else the
    user has staged or modified stays as it is. Returns the commit sha or None."""
    if not proj.config.management.checkpoint_commits or not git.is_repo(proj.root):
        return None
    mgmt = proj.config.project.management_dir
    if not git.git(proj.root, "status", "--porcelain", "--", mgmt).strip():
        return None
    git.git(proj.root, "add", "--", mgmt)
    git.git(
        proj.root,
        "-c",
        "user.name=Project OS",
        "-c",
        "user.email=projectos@localhost",
        "commit",
        "-q",
        "--only",
        "-m",
        message,
        "--",
        mgmt,
    )
    sha = git.head(proj.root)
    app.store.audit(
        actor="engine",
        channel="engine",
        action="git.commit.management",
        target=proj.id,
        allowed=True,
        detail={"sha": sha, "paths": [mgmt]},
    )
    return sha


def _untouched_placeholders(root: Path, files: list[str]) -> list[str]:
    from projectos.services import templating

    recorded = templating.load_manifest(root).get("files", {}) or {}
    out = []
    for f in files:
        entry = recorded.get(f)
        p = root / f
        if not entry or not p.is_file() or p.is_symlink():
            continue
        try:
            same = templating.sha256(p.read_text(encoding="utf-8")) == entry.get("sha256")
        except (OSError, UnicodeDecodeError):
            same = False
        if same:
            out.append(f)
    return out
