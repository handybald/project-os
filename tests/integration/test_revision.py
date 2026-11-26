"""Human feedback → revision of an existing implementation (same task, branch, worktree)."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from projectos.core.orchestrator import Orchestrator, builtin_workflows, load_workflow
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ConflictError, RevisionSuggested
from projectos.models.run import Checkpoint, RunStatus
from projectos.models.task import TaskStatus
from projectos.services import integration_service as integ
from projectos.services import revision_service as rev
from tests.conftest import Ctx, git
from tests.integration.test_telegram import ME, Identity, allow_project_exec, core, enable, texts

GOOD = "def greet():\n    return 'hello'\n"
SCRIPT = '#!/usr/bin/env bash\nemulator -avd "$1" &\n'
FIXED = '#!/usr/bin/env bash\nemulator -avd "$1" -no-snapshot &\n'


def cp_of(ctx: Ctx, rid: str) -> Checkpoint:
    return Checkpoint.model_validate_json(ctx.app.store.get_run(rid)["checkpoint"])


def implement(ctx: Ctx, files: dict[str, str] | None = None) -> str:
    ctx.configure(test_commands=[[sys.executable, "-c", "print('ok')"]])
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "summary": "done", "write_files": files or {"greet.py": GOOD}}
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    return rid


def revision_writes(ctx: Ctx, files: dict[str, str], **extra: Any) -> None:
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "summary": "applied feedback", "write_files": files, **extra}
            ]
        }
    )


def run_revision(ctx: Ctx, ref: str, feedback: str, **kw: Any) -> str:
    new = rev.revise(ctx.app, ref, feedback, actor="human", **kw)
    assert asyncio.run(Orchestrator(ctx.app).execute(new)) == RunStatus.AWAITING_APPROVAL
    return new


def prompts(ctx: Ctx, rid: str) -> str:
    rdir = ctx.app.paths.runs_dir / rid
    return "\n".join(p.read_text() for p in sorted(rdir.glob("*.prompt.md")))


def test_completed_implementation_can_be_revised(ctx: Ctx) -> None:
    rid = implement(ctx)
    old = cp_of(ctx, rid)
    task_id = ctx.app.store.get_run(rid)["task_id"]
    pending = next(d for d in Orchestrator(ctx.app).decisions.pending() if d.run_id == rid)
    revision_writes(ctx, {"greet.py": GOOD.replace("hello", "hi")})
    new = run_revision(ctx, rid, "Return 'hi' instead of 'hello'.")
    ncp = cp_of(ctx, new)
    run = ctx.app.store.get_run(new)
    # Same task, branch and worktree; the original commit is kept and a new one added.
    assert run["task_id"] == task_id and run["workflow"] == "revision"
    assert (ncp.branch, ncp.worktree, ncp.base_commit) == (
        old.branch,
        old.worktree,
        old.base_commit,
    )
    log = git(Path(ncp.worktree or ""), "log", "--format=%s", f"{old.base_commit}..HEAD")
    assert len(log.splitlines()) == 2
    assert (Path(ncp.worktree or "") / "greet.py").read_text() == GOOD.replace("hello", "hi")
    # The human's feedback reached the Developer, with the existing implementation context.
    text = prompts(ctx, new)
    assert "Return 'hi' instead of 'hello'." in text and "Revision 1 requested" in text
    assert "greet.py" in text
    # Previous approval invalidated; fresh verification only from the revision run.
    assert ctx.app.store.get_run(rid)["status"] == "cancelled"
    assert cp_of(ctx, rid).superseded_by == new
    assert Orchestrator(ctx.app).decisions.get(pending.id).status.value == "cancelled"
    assert ncp.verification and all(v["state"] == "verification" for v in ncp.verification)
    assert ncp.last_results["__integration__"]["fingerprint"]
    with pytest.raises(ConflictError, match="superseded"):
        integ.merge(ctx.app, rid, actor="human")
    task = TaskManager(ctx.project).load(task_id)
    assert task.meta.integration == "pending" and task.meta.run_id == new
    assert [r["of"] for r in task.meta.revisions] == [rid]
    approval = next(d for d in Orchestrator(ctx.app).decisions.pending() if d.run_id == new)
    assert "Revision 1 of " + rid in (approval.context or "")
    assert "merged" in integ.merge(ctx.app, new, actor="human")
    assert (ctx.repo / "greet.py").read_text() == GOOD.replace("hello", "hi")


def test_rejected_implementation_can_be_revised_even_without_worktree(ctx: Ctx) -> None:
    rid = implement(ctx)
    integ.reject(ctx.app, rid, actor="human")
    old = cp_of(ctx, rid)
    git(ctx.repo, "worktree", "remove", old.worktree or "")
    revision_writes(ctx, {"extra.py": "X = 1\n"})
    new = run_revision(ctx, rid, "Also add extra.py")
    ncp = cp_of(ctx, new)
    wt = Path(ncp.worktree or "")
    assert ncp.revision and ncp.revision["reattached_worktree"]
    assert ncp.branch == old.branch and wt.exists() and (wt / "greet.py").read_text() == GOOD
    assert git(wt, "branch", "--show-current").strip() == old.branch
    # Revising the superseded run again continues the newest revision.
    assert rev.resolve(ctx.app, rid).run["id"] == new


def test_external_human_edits_are_kept_not_committed_or_discarded(ctx: Ctx) -> None:
    rid = implement(ctx, {"run.sh": SCRIPT, "example.env": "KEY=\n"})
    wt = Path(cp_of(ctx, rid).worktree or "")
    # The human tested the script: made it executable and moved the example env file away.
    os.chmod(wt / "run.sh", 0o755)
    (wt / "example.env").unlink()
    revision_writes(ctx, {"run.sh": FIXED})
    new = run_revision(ctx, rid, "Add -no-snapshot to the emulator launch command.")
    ncp = cp_of(ctx, new)
    assert ncp.revision
    described = [rev.describe(e) for e in ncp.revision["external_changes"]]
    assert any("deleted example.env" in d for d in described)
    assert any("mode change run.sh" in d for d in described)
    assert "deleted example.env" in prompts(ctx, new)
    # Committed: the requested fix (with the original mode). Kept uncommitted: human edits.
    assert git(wt, "show", "HEAD:run.sh") == FIXED
    assert git(wt, "ls-tree", "HEAD", "run.sh").split()[0] == "100644"
    assert "example.env" in git(wt, "ls-tree", "--name-only", "HEAD")
    assert git(wt, "log", "-1", "--format=%s").startswith("DEM-001: revision 1: Add -no-snapshot")
    ch = integ.changes(ctx.app, new)
    # Summary = what is committed (example.env was added by the original implementation).
    assert ch.stat == git(wt, "diff", "--stat", ncp.base_commit or "", "HEAD").strip()
    assert any("deleted example.env" in e for e in ch.external)
    status = git(wt, "status", "--porcelain")
    assert " D example.env" in status and " M run.sh" in status
    assert os.access(wt / "run.sh", os.X_OK) and not (wt / "example.env").exists()
    # Shell scripts get a syntax check; it is reported as not replacing human testing.
    assert any(v["command"] == "bash -n run.sh" and v["exit_code"] == 0 for v in ncp.verification)
    approval = next(d for d in Orchestrator(ctx.app).decisions.pending() if d.run_id == new)
    assert "Not made by Project OS" in (approval.context or "")
    assert "syntax check only" in (approval.context or "")
    # Merging integrates only the committed revision, never the kept edits.
    integ.merge(ctx.app, new, actor="human")
    assert (ctx.repo / "example.env").exists()
    assert git(ctx.repo, "ls-tree", "HEAD", "run.sh").split()[0] == "100644"


def test_revision_blocked_by_developer_is_reported_not_retried(ctx: Ctx) -> None:
    rid = implement(ctx)
    ctx.scenario({"implementation": [{"status": "blocked", "summary": "needs device access"}]})
    new = rev.revise(ctx.app, rid, "Fix it", actor="human")
    assert asyncio.run(Orchestrator(ctx.app).execute(new)) == RunStatus.BLOCKED
    run = ctx.app.store.get_run(new)
    assert "needs device access" in run["error"] and "pos revise" in run["error"]
    assert len(ctx.app.store.invocations(new)) == 1


def test_evaluation_blocked_is_a_valid_outcome(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "implementation": [{"status": "blocked", "summary": "target outside worktree"}],
            "evaluation": [
                {
                    "status": "blocked",
                    "summary": "nothing was implemented",
                    "recommended_next_action": "revise the original run",
                }
            ],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Do it")
    assert asyncio.run(orch.execute(rid)) == RunStatus.BLOCKED
    err = ctx.app.store.get_run(rid)["error"]
    assert "not permitted" not in err
    assert "evaluation" in err and "nothing was implemented" in err
    assert "revise the original run" in err


def test_builtin_workflows_accept_blocked_from_every_agent_state(ctx: Ctx) -> None:
    for name in builtin_workflows():
        wf = load_workflow(name, ctx.project, ctx.app.workspace_root)
        for sname, s in wf.states.items():
            if s.type == "agent":
                assert "blocked" in s.transitions, f"{name}.{sname}"


def test_task_referencing_another_run_is_routed_to_revision(ctx: Ctx) -> None:
    rid = implement(ctx)
    tm = TaskManager(ctx.project)
    t = tm.create(
        title=f"Add -no-snapshot in {rid} script",
        objective=f"In the {rid} worktree, add -no-snapshot to the emulator command.",
        status="ready",
        acceptance_criteria=["flag added"],
    )
    orch = Orchestrator(ctx.app)
    with pytest.raises(RevisionSuggested) as exc:
        orch.create_run("demo", "fast", task_id=t.id)
    assert exc.value.run_id == rid and f"pos revise {rid}" in str(exc.value)
    with pytest.raises(RevisionSuggested):
        orch.create_run("demo", "planning", objective=f"Plan a fix for {rid}")
    assert not [r for r in ctx.app.store.list_runs() if r.get("task_id") == t.id]  # no agents
    # Confirmed workaround task: revise the original and cancel the task with a reference.
    new = rev.revise(ctx.app, rid, exc.value.feedback, actor="human", replaces_task=t.id)
    cancelled = tm.load(t.id)
    assert cancelled.meta.status == TaskStatus.CANCELLED
    assert new in cancelled.sections["Execution Summary"]
    assert ctx.app.store.get_run(new)["task_id"] == ctx.app.store.get_run(rid)["task_id"]
    # Explicitly independent work is still possible.
    t2 = tm.create(
        title=f"Write notes about {rid}",
        objective="notes",
        status="ready",
        acceptance_criteria=["n"],
    )
    assert orch.create_run("demo", "fast", task_id=t2.id, independent=True)


def test_revision_developer_cannot_write_outside_its_worktree(ctx: Ctx) -> None:
    rid = implement(ctx)
    revision_writes(ctx, {"../outside.txt": "escape"})
    new = rev.revise(ctx.app, rid, "touch a file elsewhere", actor="human")
    assert asyncio.run(Orchestrator(ctx.app).execute(new)) == RunStatus.BLOCKED
    assert "outside" in ctx.app.store.get_run(new)["error"]
    wt = Path(cp_of(ctx, new).worktree or "")
    assert not (wt.parent / "outside.txt").exists()


def test_revise_refuses_active_and_merged_runs(ctx: Ctx) -> None:
    rid = implement(ctx)
    integ.merge(ctx.app, rid, actor="human")
    with pytest.raises(ConflictError, match="already merged"):
        rev.revise(ctx.app, rid, "more", actor="human")


def test_choose_mode() -> None:
    assert rev.choose_mode("Add -no-snapshot to the emulator command.") == "direct"
    assert rev.choose_mode("- a\n- b\n- c\n") == "manager"
    assert rev.choose_mode("x" * 1000) == "manager"
    assert rev.choose_mode("short", "manager") == "manager"


def test_telegram_revise_button_binds_feedback_to_the_run(ctx: Ctx) -> None:
    rid = implement(ctx)
    enable(ctx, allow_remote_execution=True)
    allow_project_exec(ctx)
    c = core(ctx)
    d = next(x for x in Orchestrator(ctx.app).decisions.pending() if x.run_id == rid)
    from projectos.interfaces.telegram.formatter import decision_reply

    reply = decision_reply(d, buttons=False, revise=True)
    assert ("✏️ Revise (request changes)", f"rev:{rid}") in [b for row in reply.buttons for b in row]
    asked = texts(asyncio.run(c.handle_callback(10, ME, f"rev:{rid}")))
    assert rid in asked and "next message" in asked
    # Another (unauthorized) user's text is not taken as feedback.
    other = Identity(999, 999, "private")
    assert "Not authorized" in texts(asyncio.run(c.handle_message(11, other, "do something")))
    out = texts(asyncio.run(c.handle_message(12, ME, "Add -no-snapshot to the emulator command.")))
    assert "revision 1 of " + rid in out
    new = next(r for r in ctx.app.store.list_runs() if r["workflow"] == "revision")
    ncp = cp_of(ctx, new["id"])
    assert ncp.revision and ncp.revision["of"] == rid and ncp.revision["channel"] == "telegram"
    assert ncp.revision["feedback"] == "Add -no-snapshot to the emulator command."
    # The pending prompt is consumed: the next plain message is not feedback.
    assert "not supported" in texts(asyncio.run(c.handle_message(13, ME, "hello")))


def test_telegram_revise_command_requires_remote_execution(ctx: Ctx) -> None:
    rid = implement(ctx)
    enable(ctx)
    c = core(ctx)
    out = texts(asyncio.run(c.handle_message(20, ME, f"/revise {rid} add a flag")))
    assert "remote execution is disabled" in out
    assert not [r for r in ctx.app.store.list_runs() if r["workflow"] == "revision"]
    enable(ctx, allow_remote_execution=True)
    allow_project_exec(ctx)
    out = texts(asyncio.run(core(ctx).handle_message(21, ME, f"/revise {rid} add a flag")))
    assert "Queued" in out
