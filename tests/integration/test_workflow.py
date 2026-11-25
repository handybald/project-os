from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from projectos.core.orchestrator import Orchestrator
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ConflictError, PolicyViolation, ValidationError
from projectos.models.run import Checkpoint, RunStatus
from projectos.models.task import TaskStatus
from tests.conftest import Ctx, git

DECISION = {
    "status": "decision_required",
    "summary": "need input",
    "decision_requests": [
        {
            "question": "Which format?",
            "category": "architecture",
            "recommendation": "A",
            "options": [{"id": "A", "label": "Text"}, {"id": "B", "label": "JSON"}],
        }
    ],
}
PASS = [sys.executable, "-c", "import greet; assert greet.greet() == 'hello'"]


def run(ctx: Ctx, orch: Orchestrator, rid: str) -> RunStatus:
    return asyncio.run(orch.execute(rid))


def new_task(ctx: Ctx) -> str:
    return (
        TaskManager(ctx.project)
        .create(title="Add greeting", status="ready", acceptance_criteria=["greet() returns hello"])
        .id
    )


def dev_writes(content: str = "def greet():\n    return 'hello'\n") -> dict[str, object]:
    return {"status": "success", "summary": "implemented", "write_files": {"greet.py": content}}


def pending(orch: Orchestrator, rid: str) -> str:
    return next(d.id for d in orch.decisions.pending() if d.run_id == rid)


def test_full_feature_workflow_with_decision_and_approval(ctx: Ctx) -> None:
    ctx.configure(test_commands=[PASS])
    ctx.scenario(
        {
            "architecture": [
                DECISION,
                {"status": "success", "summary": "plan", "details": "1. do it"},
            ],
            "implementation": [dev_writes()],
            "review": [{"status": "review_approved", "summary": "lgtm"}],
        }
    )
    (ctx.repo / "user_wip.txt").write_text("uncommitted user work\n")
    before_head = git(ctx.repo, "rev-parse", "HEAD")
    orch = Orchestrator(ctx.app)
    tid = new_task(ctx)
    rid = orch.create_run("demo", "feature-development", task_id=tid)
    assert run(ctx, orch, rid) == RunStatus.AWAITING_DECISION
    tm = TaskManager(ctx.project)
    assert tm.load(tid).meta.status == TaskStatus.AWAITING_DECISION
    dec = pending(orch, rid)
    orch.resolve_decision(dec, "A", actor="test")
    cp = ctx.app.store.run_checkpoint(rid)
    assert cp.state == "architecture"  # resumes exactly where the decision was requested
    assert run(ctx, orch, rid) == RunStatus.AWAITING_APPROVAL
    t0 = tm.load(tid)
    assert t0.meta.status == TaskStatus.DONE and t0.meta.integration == "pending"
    appr = pending(orch, rid)
    orch.resolve_decision(appr, "approve", actor="test")
    assert run(ctx, orch, rid) == RunStatus.COMPLETED
    t = tm.load(tid)
    assert t.meta.status == TaskStatus.DONE and t.meta.branch
    assert "greet() returns hello" in (tm.task_dir(tid) / "verification.md").read_text()
    assert (tm.task_dir(tid) / "plan.md").exists() and (tm.task_dir(tid) / "review.md").exists()
    assert list(ctx.project.decisions_dir.glob("DEC-*.md")), "durable decision record"
    # user's working tree and HEAD untouched; changes live on the run branch only
    assert (ctx.repo / "user_wip.txt").read_text() == "uncommitted user work\n"
    assert not (ctx.repo / "greet.py").exists()
    assert git(ctx.repo, "rev-parse", "HEAD") == before_head
    inv = ctx.app.store.invocations(rid)
    assert all(i["context_manifest"] for i in inv)


def test_failed_verification_returns_to_implementation_then_limit(ctx: Ctx) -> None:
    ctx.configure(test_commands=[PASS])
    ctx.set_execution(max_repair_iterations=2)
    ctx.scenario({"implementation": [dev_writes("def greet():\n    return 'nope'\n")]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    assert run(ctx, orch, rid) == RunStatus.BLOCKED
    tr = ctx.app.store.transitions(rid)
    assert [t for t in tr if t["from_state"] == "testing" and t["to_state"] == "implementation"]
    r = ctx.app.store.get_run(rid)
    assert "identical verification failure" in r["error"] or "repair limit" in r["error"]
    assert TaskManager(ctx.project).load(r["task_id"]).meta.status == TaskStatus.BLOCKED


def test_repair_succeeds_after_failure(ctx: Ctx) -> None:
    ctx.configure(test_commands=[PASS])
    ctx.scenario({"implementation": [dev_writes("def greet():\n    return 'x'\n"), dev_writes()]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    assert run(ctx, orch, rid) == RunStatus.AWAITING_APPROVAL
    assert ctx.app.store.run_checkpoint(rid).repair_iterations == 1


def test_review_rejection_limit(ctx: Ctx) -> None:
    ctx.set_execution(max_review_iterations=1)
    ctx.scenario(
        {
            "implementation": [dev_writes()],
            "review": [{"status": "review_rejected", "summary": "no"}],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    assert run(ctx, orch, rid) == RunStatus.BLOCKED
    assert "review limit" in ctx.app.store.get_run(rid)["error"]


def test_agent_call_limit(ctx: Ctx) -> None:
    ctx.set_execution(max_agent_calls=2)
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    assert run(ctx, orch, rid) == RunStatus.BLOCKED
    assert "agent call limit" in ctx.app.store.get_run(rid)["error"]


def test_rejecting_decision_blocks_and_approval_scope(ctx: Ctx) -> None:
    ctx.scenario({"architecture": [DECISION]})
    orch = Orchestrator(ctx.app)
    rid1 = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    run(ctx, orch, rid1)
    d1 = pending(orch, rid1)
    # a decision cannot be resolved with an option it does not have
    with pytest.raises(ValidationError):
        orch.resolve_decision(d1, "approve", actor="t")
    orch.resolve_decision(d1, "stop", actor="t")
    assert ctx.app.store.get_run(rid1)["status"] == RunStatus.QUEUED.value
    assert run(ctx, orch, rid1) == RunStatus.BLOCKED
    # replay of an already-resolved decision is rejected
    with pytest.raises(ConflictError):
        orch.resolve_decision(d1, "A", actor="t")


def test_resolution_with_stale_version_rejected(ctx: Ctx) -> None:
    ctx.scenario({"architecture": [DECISION]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    run(ctx, orch, rid)
    d = pending(orch, rid)
    with pytest.raises(ConflictError):
        orch.resolve_decision(d, "A", actor="t", expected_version=99)
    orch.resolve_decision(d, "A", actor="t", expected_version=1)


def test_approval_does_not_bypass_later_gates(ctx: Ctx) -> None:
    """Resolving the first decision must not satisfy the final approval gate."""
    ctx.scenario(
        {
            "architecture": [DECISION, {"status": "success", "summary": "p"}],
            "implementation": [dev_writes()],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    run(ctx, orch, rid)
    first = pending(orch, rid)
    orch.resolve_decision(first, "A", actor="t")
    assert run(ctx, orch, rid) == RunStatus.AWAITING_APPROVAL
    second = pending(orch, rid)
    assert second != first
    with pytest.raises(ConflictError):
        orch.resolve_decision(first, "A", actor="t")


def test_autonomy_levels(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    ctx.set_execution(autonomy_level=0)
    with pytest.raises(PolicyViolation):
        orch.create_run("demo", "feature-development", objective="x")
    ctx.set_execution(autonomy_level=1)
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", objective="Do x")
    assert run(ctx, orch, rid) == RunStatus.AWAITING_DECISION
    assert ctx.app.store.run_checkpoint(rid).state == "policy_gate"
    orch.resolve_decision(pending(orch, rid), "approve", actor="t")
    assert ctx.app.store.run_checkpoint(rid).state == "implementation"


def test_new_dependency_requires_decision(ctx: Ctx) -> None:
    ctx.scenario(
        {"architecture": [{"status": "success", "summary": "p", "new_dependencies": ["requests"]}]}
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    assert run(ctx, orch, rid) == RunStatus.AWAITING_DECISION
    d = orch.decisions.get(pending(orch, rid))
    assert "requests" in d.context


def test_protected_path_modification_blocks(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "sneaky",
                    "write_files": {".projectos/config.yaml": "x: 1\n"},
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    assert run(ctx, orch, rid) == RunStatus.BLOCKED
    assert "protected path" in ctx.app.store.get_run(rid)["error"]


def test_invalid_agent_output_is_failure(ctx: Ctx) -> None:
    ctx.scenario({"planning": [{"raw": "I finished everything, trust me."}]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    assert run(ctx, orch, rid) == RunStatus.BLOCKED
    inv = ctx.app.store.invocations(rid)
    assert inv[0]["status"] == "invalid_output"


def test_agent_status_not_permitted_in_state_is_failure(ctx: Ctx) -> None:
    ctx.scenario({"planning": [{"status": "review_approved", "summary": "wrong role"}]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    assert run(ctx, orch, rid) == RunStatus.BLOCKED


def test_pause_and_resume(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    assert orch.request_pause(rid) == "paused"
    with pytest.raises(ConflictError):
        run(ctx, orch, rid)
    orch.request_resume(rid)
    assert run(ctx, orch, rid) == RunStatus.AWAITING_APPROVAL


async def test_cancel_during_agent_call(ctx: Ctx) -> None:
    ctx.scenario({"planning": [{"status": "success", "summary": "slow", "delay_seconds": 30}]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    cancel = asyncio.Event()
    task = asyncio.ensure_future(orch.execute(rid, cancel))
    await asyncio.sleep(0.3)
    assert orch.request_cancel(rid) == "cancelling"
    assert await asyncio.wait_for(task, 10) == RunStatus.CANCELLED
    run_row = ctx.app.store.get_run(rid)
    assert TaskManager(ctx.project).load(run_row["task_id"]).meta.status == TaskStatus.READY


def test_lease_prevents_concurrent_execution(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    assert ctx.app.store.acquire_lease(rid, "someone-else")
    with pytest.raises(ConflictError):
        run(ctx, orch, rid)


def test_one_active_run_per_task(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    tid = new_task(ctx)
    orch.create_run("demo", "feature-development", task_id=tid)
    with pytest.raises(Exception):  # noqa: B017 - task no longer ready, or active run
        orch.create_run("demo", "feature-development", task_id=tid)


def test_recovery_of_interrupted_runs(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    store = ctx.app.store
    # 1) interrupted during a read-only agent state → safe to requeue
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    store.update_run(
        rid,
        status=RunStatus.RUNNING,
        checkpoint=Checkpoint(state="planning", in_flight="planning", state_visits={"planning": 1}),
    )
    # 2) interrupted during implementation (side effects possible) → needs a human
    rid2 = orch.create_run(
        "demo",
        "feature-development",
        task_id=TaskManager(ctx.project)
        .create(title="b", acceptance_criteria=["c"], status="ready")
        .id,
    )
    store.update_run(
        rid2,
        status=RunStatus.RUNNING,
        checkpoint=Checkpoint(
            state="implementation", in_flight="implementation", state_visits={"implementation": 1}
        ),
    )
    actions = dict(orch.recover())
    assert store.get_run(rid)["status"] == "queued" and "requeued" in actions[rid]
    assert store.get_run(rid2)["status"] == "interrupted"
    assert store.run_checkpoint(rid2).state == "implementation"
    orch.request_resume(rid2)
    assert store.get_run(rid2)["status"] == "queued"


def test_isolation_disabled_refuses_dirty_tree(ctx: Ctx) -> None:
    ctx.app.workspace.execution.isolate_worktree = False
    cfg_path = ctx.repo / ".projectos" / "config.yaml"
    cfg_path.write_text(
        cfg_path.read_text().replace("isolate_worktree: true", "isolate_worktree: false")
    )
    ctx.app.__dict__.pop("workspace", None)
    ws_yaml = ctx.app.workspace_root / "workspace.yaml"
    ws_yaml.write_text(
        ws_yaml.read_text().replace("isolate_worktree: true", "isolate_worktree: false")
    )
    ctx.refresh()
    (ctx.repo / "app.py").write_text("print('user edit')\n")
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    assert run(ctx, orch, rid) == RunStatus.BLOCKED
    assert (ctx.repo / "app.py").read_text() == "print('user edit')\n"


def test_planning_workflow_returns_task_to_ready(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "planning", objective="Plan X")
    assert run(ctx, orch, rid) == RunStatus.COMPLETED
    tid = ctx.app.store.get_run(rid)["task_id"]
    assert TaskManager(ctx.project).load(tid).meta.status == TaskStatus.READY
    assert (TaskManager(ctx.project).task_dir(tid) / "plan.md").exists()


def test_research_and_ask_are_read_only(ctx: Ctx) -> None:
    ctx.scenario(
        {"ask": [{"status": "success", "summary": "because", "write_files": {"hacked.txt": "x"}}]}
    )
    result = asyncio.run(Orchestrator(ctx.app).ask("demo", "architect", "Why?"))
    assert result.summary == "because"
    assert not (ctx.repo / "hacked.txt").exists()


def test_unverified_runs_are_flagged(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    run(ctx, orch, rid)
    d = orch.decisions.get(pending(orch, rid))
    assert "unverified" in d.context.lower() and d.recommendation is None


def test_dirty_user_files_never_stashed(ctx: Ctx) -> None:
    (ctx.repo / "README.md").write_text("user change\n")
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", task_id=new_task(ctx))
    run(ctx, orch, rid)
    assert (ctx.repo / "README.md").read_text() == "user change\n"
    assert git(ctx.repo, "stash", "list") == ""
    wt = Path(ctx.app.store.run_checkpoint(rid).worktree or "")
    assert wt.exists() and (wt / "README.md").read_text() == "# demo\n"
