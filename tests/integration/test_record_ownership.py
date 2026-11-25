"""RUN-0007 regression: a Developer writing Project OS task records."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from projectos.core.context_builder import ContextBuilder
from projectos.core.orchestrator import Orchestrator
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ValidationError
from projectos.models.run import RunStatus
from tests.conftest import Ctx, git

GOOD = "def greet():\n    return 'hello'\n"
EVIDENCE = "# my evidence\nflutter could not run\n"


def test_agent_written_task_record_is_reverted_kept_and_work_preserved(ctx: Ctx) -> None:
    mg = ctx.project.config.project.management_dir
    tm = TaskManager(ctx.project)
    tid = tm.create(title="Add greet", acceptance_criteria=["greet works"], status="ready").id
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "done",
                    "write_files": {
                        "greet.py": GOOD,
                        f"{mg}/Tasks/{tid}/verification.md": EVIDENCE,
                        f"{mg}/Knowledge/Integrations.md": "# Integrations\nupdated\n",
                    },
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", task_id=tid)
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    cp = ctx.app.store.run_checkpoint(rid)
    wt = Path(cp.worktree or "")
    assert not (wt / mg / "Tasks" / tid).exists()  # the record never landed on the branch
    files = git(wt, "show", "--name-only", "--format=", "HEAD").split()
    assert sorted(files) == sorted(["greet.py", f"{mg}/Knowledge/Integrations.md"])
    kept = cp.last_results["implementation"]["quarantined"]
    assert len(kept) == 1 and Path(kept[0]).read_text() == EVIDENCE
    assert any(
        a["action"] == "write.management_record" and not a["allowed"]
        for a in ctx.app.store.audit_log()
    )
    # Project OS's own record exists in the main checkout, written by the engine
    assert (tm.task_dir(tid) / "verification.md").exists()


def test_trusted_config_write_still_blocks(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "x",
                    "write_files": {".projectos/config.yaml": "x: 1\n", "greet.py": GOOD},
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet")
    assert asyncio.run(orch.execute(rid)) == RunStatus.BLOCKED
    assert "protected path .projectos/config.yaml" in ctx.app.store.get_run(rid)["error"]


def test_prompts_state_record_ownership(ctx: Ctx) -> None:
    b = ContextBuilder(ctx.app.workspace_root, ctx.project)
    for role, tmpl in (("developer", None), ("manager", "manager_plan")):
        p = b.build(role=role, template=tmpl, objective="x").prompt
        assert "Project OS alone writes task records" in p
    plan = b.build(role="manager", template="manager_plan", objective="x").prompt
    assert "Never instruct the Developer to write task records" in plan
    agents = (ctx.repo / "AGENTS.md").read_text()
    assert "never" in agents and "create or edit files there" in agents


def test_lockfile_kept_when_manifest_changed(ctx: Ctx) -> None:
    (ctx.repo / "pyproject.toml").write_text("[project]\nname='x'\nversion='1'\n")
    (ctx.repo / "uv.lock").write_text("old lock\n")
    git(ctx.repo, "add", "-A")
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "deps")
    tool = "import pathlib; pathlib.Path('uv.lock').write_text('new lock\\n')"
    ctx.configure(test_commands=[[sys.executable, "-c", tool]])
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "bump",
                    "write_files": {"pyproject.toml": "[project]\nname='x'\nversion='2'\n"},
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Bump version")
    asyncio.run(orch.execute(rid))
    wt = Path(ctx.app.store.run_checkpoint(rid).worktree or "")
    assert (wt / "uv.lock").read_text() == "new lock\n"


def test_resume_blocked_run_from_next_state_keeps_work(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "x",
                    "write_files": {".projectos/config.yaml": "x: 1\n", "greet.py": GOOD},
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet")
    assert asyncio.run(orch.execute(rid)) == RunStatus.BLOCKED
    with pytest.raises(ValidationError, match="resume from one of"):
        orch.resume_from(rid, "awaiting_approval")
    wt = Path(ctx.app.store.run_checkpoint(rid).worktree or "")
    (wt / ".projectos" / "config.yaml").unlink()  # human fixes the cause
    orch.resume_from(rid, "verification", actor="t")
    calls_before = len(ctx.app.store.invocations(rid))
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    roles = [i["role"] for i in ctx.app.store.invocations(rid)[calls_before:]]
    assert roles == ["manager"]  # only evaluation ran; implementation was not repeated
    assert (wt / "greet.py").read_text() == GOOD
