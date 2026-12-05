"""Autopilot task selection, the `tested` profile's QA acceptance step, and the merge gate."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from projectos.config import ProjectConfig, dump_yaml, parse_model
from projectos.core.orchestrator import Orchestrator
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ConflictError
from projectos.models.run import RunStatus
from projectos.services import autopilot_service as ap
from projectos.services import integration_service as integ
from tests.conftest import Ctx, git


def configure(ctx: Ctx, **sections: dict[str, Any]) -> None:
    path = ctx.repo / ".projectos" / "config.yaml"
    data = parse_model(ProjectConfig, path).model_dump()
    for key, values in sections.items():
        data[key] = {**data[key], **values}
    path.write_text(dump_yaml(ProjectConfig.model_validate(data)))
    ctx.refresh()


def task(
    ctx: Ctx,
    title: str,
    *,
    priority: str = "medium",
    status: str = "ready",
    depends: list[str] | None = None,
) -> str:
    return (
        TaskManager(ctx.project)
        .create(
            title=title,
            priority=priority,
            status=status,
            acceptance_criteria=["works"],
            dependencies=depends or [],
        )
        .meta.id
    )


# ------------------------------------------------------------ autopilot


def test_autopilot_picks_eligible_tasks_one_at_a_time(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    ctx.scenario({"implementation": [{"status": "success", "write_files": {"f.py": "x = 1\n"}}]})
    a = task(ctx, "First feature", priority="high")
    b = task(ctx, "Depends on first", priority="critical", depends=[a])
    c = task(ctx, "Backlog chore", priority="low", status="backlog")
    assert ap.tick(ctx.app, orch) == []  # disabled by default
    configure(ctx, autopilot={"enabled": True})
    st = ap.status(ctx.app, "demo")
    assert st["next"] == [a] and "waits for" in st["skipped"][b] and c not in st["next"]
    (rid,) = ap.tick(ctx.app, orch)
    assert ctx.app.store.get_run(rid)["task_id"] == a
    assert ctx.app.store.get_run(rid)["origin"] == "autopilot"
    assert ap.tick(ctx.app, orch) == []  # one task at a time
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    # A is done but not merged: B still waits; awaiting approval does not block others.
    assert ap.tick(ctx.app, orch) == []
    configure(ctx, autopilot={"include_backlog": True})
    (rid2,) = ap.tick(ctx.app, orch)
    assert ctx.app.store.get_run(rid2)["task_id"] == c
    assert any(e.type == "autopilot.started" for e in ctx.app.store.events(limit=50))


def test_autopilot_respects_daily_limit_and_stopped_runs(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    configure(ctx, autopilot={"enabled": True, "max_runs_per_day": 1})
    ctx.scenario(
        {
            "implementation": [{"status": "blocked", "summary": "needs a human"}],
            "evaluation": [{"status": "blocked", "summary": "needs a human"}],
        }
    )
    a = task(ctx, "Blocked one", priority="high")
    task(ctx, "Second one")
    (rid,) = ap.tick(ctx.app, orch)
    assert asyncio.run(orch.execute(rid)) == RunStatus.BLOCKED
    assert ap.tick(ctx.app, orch) == []  # daily limit reached
    configure(ctx, autopilot={"max_runs_per_day": 5})
    st = ap.status(ctx.app, "demo")
    assert a not in st["next"]  # the stopped task is blocked: never retried automatically
    assert TaskManager(ctx.project).load(a).meta.status.value == "blocked"
    (rid2,) = ap.tick(ctx.app, orch)
    assert ctx.app.store.get_run(rid2)["task_id"] != a


def test_autopilot_off_at_autonomy_zero(ctx: Ctx) -> None:
    configure(ctx, autopilot={"enabled": True})
    ctx.set_execution(autonomy_level=0)
    task(ctx, "Anything")
    assert ap.tick(ctx.app, Orchestrator(ctx.app)) == []
    assert any(a["action"] == "autopilot.skip" for a in ctx.app.store.audit_log())


# ------------------------------------------------------------ QA tester


def test_tested_profile_qa_rejects_then_approves_with_manual_steps(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "write_files": {"a.py": "x = 1\n"}},
                {"status": "success", "write_files": {"a.py": "x = 2\n"}},
            ],
            "acceptance": [
                {
                    "status": "review_rejected",
                    "summary": "criterion 1 fails",
                    "details": "Set x to 2 in a.py.",
                },
                {
                    "status": "review_approved",
                    "summary": "all criteria pass",
                    "details": "## Manual test steps\n1. Open the app\n2. See x = 2\n",
                },
            ],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "tested", objective="Make x two")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    inv = [(i["role"], i["status"]) for i in ctx.app.store.invocations(rid)]
    assert ("qa", "review_rejected") in inv and ("qa", "review_approved") in inv
    assert sum(1 for r, _ in inv if r == "developer") == 2
    prompts = sorted(orch.run_dir(rid).glob("*-implementation.prompt.md"))
    assert "Set x to 2 in a.py." in prompts[-1].read_text()
    cp = ctx.app.store.run_checkpoint(rid)
    d = orch.decisions.get(str(cp.pending_decision_id))
    assert "QA manual test steps" in d.context and "See x = 2" in d.context


# ------------------------------------------------------------ merge gate


def approved_run(ctx: Ctx) -> str:
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "write_files": {"greet.py": "def greet():\n    return 1\n"}}
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    return rid


def test_merge_gate_verifies_merge_result_before_merging(ctx: Ctx) -> None:
    rid = approved_run(ctx)
    configure(
        ctx,
        quality={
            "merge_gate": True,
            "merge_commands": [["python3", "-c", "import greet; greet.greet()"]],
        },
    )
    msg = integ.merge(ctx.app, rid, actor="owner")
    assert "merge gate passed" in msg
    assert (ctx.repo / "greet.py").exists()


def test_failing_merge_gate_merges_nothing(ctx: Ctx) -> None:
    rid = approved_run(ctx)
    configure(
        ctx,
        quality={
            "merge_gate": True,
            "merge_commands": [["python3", "-c", "raise SystemExit('boom')"]],
        },
    )
    head = git(ctx.repo, "rev-parse", "HEAD")
    with pytest.raises(ConflictError, match="merge gate failed — nothing merged"):
        integ.merge(ctx.app, rid, actor="owner")
    assert git(ctx.repo, "rev-parse", "HEAD") == head and not (ctx.repo / "greet.py").exists()
    leftovers = list((ctx.app.paths.worktrees_dir / "demo").glob("merge-gate-*"))
    assert leftovers == []
    # Fixed gate → the same approved run merges.
    configure(ctx, quality={"merge_commands": [["python3", "-c", "print('ok')"]]})
    assert "merged" in integ.merge(ctx.app, rid, actor="owner")


def test_merge_gate_skips_docs_only_and_explains_missing_checks(ctx: Ctx) -> None:
    ctx.scenario(
        {"implementation": [{"status": "success", "write_files": {"README.md": "# better docs\n"}}]}
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Docs")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    configure(ctx, quality={"merge_gate": True})
    assert "merge gate skipped (documentation-only change)" in integ.merge(
        ctx.app, rid, actor="owner"
    )
    code = approved_run(ctx)
    with pytest.raises(ConflictError, match=r"no checks to run.*--no-merge-gate"):
        integ.merge(ctx.app, code, actor="owner")


def test_each_reviewer_has_its_own_budget_and_resume_restarts_limits(ctx: Ctx) -> None:
    ctx.configure(test_commands=[["python3", "-c", "import a; assert a.x >= 0"]])
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "write_files": {"a.py": f"x = {i}\n"}} for i in range(6)
            ],
            "evaluation": [
                {"status": "review_rejected", "summary": "eval 1", "details": "fix 1"},
                {"status": "review_rejected", "summary": "eval 2", "details": "fix 2"},
                {"status": "review_approved", "summary": "ok"},
                {"status": "review_approved", "summary": "ok"},
            ],
            "acceptance": [
                {"status": "review_approved", "summary": "qa ok"},
                {"status": "review_approved", "summary": "qa ok"},
                {
                    "status": "review_rejected",
                    "summary": "qa 1",
                    "details": "Alerts fire from placeholder prices.",
                },
                {"status": "review_approved", "summary": "qa ok"},
            ],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "tested", objective="Alerts")
    # Two evaluation rejections + one QA rejection: within the per-reviewer budgets.
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    cp = ctx.app.store.run_checkpoint(rid)
    assert cp.state_reviews == {"evaluation": 2, "acceptance": 1}
    prompts = sorted(orch.run_dir(rid).glob("*-implementation.prompt.md"))
    assert "Alerts fire from placeholder prices." in prompts[-1].read_text()  # QA's, not eval's


def test_human_resume_restarts_loop_limits(ctx: Ctx) -> None:
    ctx.configure(test_commands=[["python3", "-c", "import a"]])
    ctx.scenario(
        {
            "implementation": [{"status": "success", "write_files": {"a.py": "x = 1\n"}}] * 6,
            "acceptance": [{"status": "review_rejected", "summary": "qa", "details": "still wrong"}]
            * 3
            + [{"status": "review_approved", "summary": "ok"}],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "tested", objective="Thing")
    assert asyncio.run(orch.execute(rid)) == RunStatus.BLOCKED
    assert "review limit (2) exhausted at acceptance" in ctx.app.store.get_run(rid)["error"]
    orch.resume_from(rid, "implementation", actor="owner")
    cp = ctx.app.store.run_checkpoint(rid)
    assert (cp.repair_iterations, cp.review_iterations, cp.state_reviews) == (0, 0, {})
    assert cp.calls_base == cp.agent_calls
    assert cp.elapsed_base == cp.elapsed_seconds
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
