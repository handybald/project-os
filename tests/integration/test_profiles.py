from __future__ import annotations

import asyncio
import sys

import pytest

from projectos.config import resolve_workflow
from projectos.core.orchestrator import Orchestrator
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ConfigError
from projectos.models.run import RunStatus
from projectos.models.task import TaskStatus
from tests.conftest import Ctx

PASS = [sys.executable, "-c", "import greet; assert greet.greet() == 'hello'"]
GOOD = "def greet():\n    return 'hello'\n"
BAD = "def greet():\n    return 'nope'\n"


def dev(content: str) -> dict[str, object]:
    return {"status": "success", "summary": "implemented", "write_files": {"greet.py": content}}


def go(ctx: Ctx, orch: Orchestrator, rid: str) -> RunStatus:
    return asyncio.run(orch.execute(rid))


def test_profile_resolution(ctx: Ctx) -> None:
    ws, pc = ctx.app.workspace, ctx.project.config
    assert resolve_workflow(ws, pc) == "fast"
    assert resolve_workflow(ws, pc, "strict") == "feature-development"
    assert resolve_workflow(ws, pc, None, "bug-fix") == "bug-fix"
    pc.workflow_profile = "standard"
    assert resolve_workflow(ws, pc) == "standard"
    with pytest.raises(ConfigError):
        resolve_workflow(ws, pc, "bogus")


def test_fast_flow_manager_corrects_developer(ctx: Ctx) -> None:
    ctx.configure(test_commands=[[sys.executable, "-c", "import greet"]])  # both pass
    ctx.scenario(
        {
            "plan": [{"status": "success", "summary": "plan", "details": "Create greet.py"}],
            "implementation": [dev(BAD), dev(GOOD)],
            "evaluation": [
                {
                    "status": "review_rejected",
                    "summary": "wrong value",
                    "details": "Return 'hello' from greet().",
                },
                {"status": "review_approved", "summary": "ok"},
            ],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet()")
    assert go(ctx, orch, rid) == RunStatus.AWAITING_APPROVAL
    run = ctx.app.store.get_run(rid)
    tdir = TaskManager(ctx.project).task_dir(run["task_id"])
    assert "Create greet.py" in (tdir / "plan.md").read_text()
    assert "Return 'hello'" in (tdir / "review.md").read_text()
    # developer's second prompt carried the manager's corrective instructions
    prompts = sorted(ctx.app.paths.runs_dir.joinpath(rid).glob("*implementation.prompt.md"))
    assert len(prompts) == 2 and "Return 'hello' from greet()." in prompts[1].read_text()
    calls = [i["role"] for i in ctx.app.store.invocations(rid)]
    assert calls == ["manager", "developer", "manager", "developer", "manager"]
    assert "reviewer" not in calls and "architect" not in calls


def test_failed_tests_go_straight_back_to_the_developer(ctx: Ctx) -> None:
    ctx.configure(test_commands=[PASS])
    ctx.scenario(
        {
            "implementation": [dev(BAD), dev(GOOD)],
            "evaluation": [{"status": "review_approved", "summary": "ok"}],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet()")
    assert go(ctx, orch, rid) == RunStatus.AWAITING_APPROVAL
    # No Manager call just to relay a test failure: one evaluation, after tests pass.
    calls = [i["role"] for i in ctx.app.store.invocations(rid)]
    assert calls == ["manager", "developer", "developer", "manager"]
    prompts = sorted(ctx.app.paths.runs_dir.joinpath(rid).glob("*implementation.prompt.md"))
    assert "AssertionError" in prompts[1].read_text()  # the failure output itself


def test_engine_overrides_manager_approval_of_failed_tests(ctx: Ctx) -> None:
    ctx.configure(test_commands=[PASS])
    ctx.scenario(
        {
            "implementation": [dev(BAD)],
            "evaluation": [{"status": "review_approved", "summary": "looks fine"}],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet()")
    assert go(ctx, orch, rid) == RunStatus.BLOCKED  # never approved; corrections bounded
    tr = ctx.app.store.transitions(rid)
    assert not any(t["outcome"] == "review_approved" for t in tr)
    cp = ctx.app.store.run_checkpoint(rid)
    assert cp.repair_iterations <= 2
    assert (
        TaskManager(ctx.project).load(ctx.app.store.get_run(rid)["task_id"]).meta.status
        == TaskStatus.BLOCKED
    )


def test_standard_uses_reviewer(ctx: Ctx) -> None:
    ctx.scenario({"implementation": [dev(GOOD)]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "standard", objective="Add greet()")
    assert go(ctx, orch, rid) == RunStatus.AWAITING_APPROVAL
    assert [i["role"] for i in ctx.app.store.invocations(rid)] == [
        "manager",
        "developer",
        "reviewer",
    ]


def test_missing_verification_tool_blocks_without_correction_loops(ctx: Ctx) -> None:
    ctx.configure(test_commands=[["definitely-missing-tool-xyz", "test"]])
    ctx.scenario({"implementation": [dev(GOOD)]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet()")
    assert go(ctx, orch, rid) == RunStatus.BLOCKED
    assert "could not start" in ctx.app.store.get_run(rid)["error"]
    assert ctx.app.store.run_checkpoint(rid).repair_iterations == 0


def test_running_a_backlog_task_promotes_it(ctx: Ctx) -> None:
    tm = TaskManager(ctx.project)
    tid = tm.create(title="Rewrite README", objective="Replace the template README").id
    assert tm.load(tid).meta.status == TaskStatus.BACKLOG
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", task_id=tid)
    t = tm.load(tid)
    assert t.meta.status == TaskStatus.READY and t.meta.run_id == rid
    assert t.acceptance_criteria() == ["The objective is achieved: Replace the template README"]
    done = tm.create(title="d")
    tm.transition(done.id, TaskStatus.CANCELLED)
    with pytest.raises(Exception, match="cancelled"):
        orch.create_run("demo", "fast", task_id=done.id)
