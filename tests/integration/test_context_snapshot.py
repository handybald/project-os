"""Current (uncommitted) management context reaches agents in worktree runs."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import yaml

from projectos.adapters import get_adapter
from projectos.adapters.base import AgentRequest
from projectos.core import context_snapshot
from projectos.core.orchestrator import Orchestrator
from projectos.core.task_manager import TaskManager
from projectos.models.result import result_json_schema
from projectos.models.run import RunStatus
from projectos.services import integration_service as integ
from tests.conftest import Ctx, git

DECISION = {
    "status": "decision_required",
    "summary": "need choice",
    "decision_requests": [
        {
            "question": "Which store?",
            "category": "architecture",
            "options": [{"id": "A", "label": "SQLite"}, {"id": "B", "label": "JSON"}],
        }
    ],
}


def prompts(ctx: Ctx, rid: str, state: str) -> list[str]:
    return [
        p.read_text()
        for p in sorted(ctx.app.paths.runs_dir.joinpath(rid).glob(f"*-{state}.prompt.md"))
    ]


def test_uncommitted_management_context_reaches_agents_without_commits(ctx: Ctx) -> None:
    mg = ctx.project.config.project.management_dir
    # Nothing under .projectos/ or AGENTS.md is committed in this repo (fixture state).
    assert "AGENTS.md" not in git(ctx.repo, "ls-files")
    (ctx.project.mgmt / "Knowledge" / "Architecture.md").write_text(
        "# Architecture\nUNCOMMITTED-KNOWLEDGE-MARKER\n"
    )
    (ctx.repo / "app.py").write_text("print('uncommitted user source')\n")  # must not travel
    tid = (
        TaskManager(ctx.project)
        .create(title="Add exporter", objective="UNCOMMITTED-TASK-MARKER")
        .id
    )
    ctx.scenario(
        {
            "plan": [{"status": "success", "summary": "p", "details": "LATEST-PLAN-MARKER"}],
            "implementation": [
                DECISION,
                {"status": "success", "summary": "done", "write_files": {"exporter.py": "x = 1\n"}},
            ],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", task_id=tid)
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_DECISION
    d = next(x for x in orch.decisions.pending() if x.run_id == rid)
    orch.resolve_decision(d.id, "A", actor="t")  # writes Decisions/DEC-…md (uncommitted)
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL

    snap = ctx.app.paths.runs_dir / rid / "context" / "current"
    manifest = json.loads((snap.parent / "manifest.json").read_text())
    files = {f["path"] for f in manifest["files"]}
    # Manager sees the current task (inline and in the snapshot)
    plan_prompt = prompts(ctx, rid, "plan")[0]
    assert "UNCOMMITTED-TASK-MARKER" in plan_prompt and str(snap) in plan_prompt
    assert f"{mg}/Tasks/{tid}/task.md" in files and "AGENTS.md" in files
    # Developer receives the latest plan and the knowledge document
    dev = prompts(ctx, rid, "implementation")
    assert "LATEST-PLAN-MARKER" in dev[0] and "UNCOMMITTED-KNOWLEDGE-MARKER" in dev[0]
    # The new decision reaches the next step (second developer call, newer snapshot)
    assert "Which store?" in dev[1] and "SQLite" in dev[1]
    assert any(f.startswith(f"{mg}/Decisions/{d.id}") for f in files)
    assert manifest["version"] >= 2
    # Original working tree untouched; uncommitted source not transferred
    assert (ctx.repo / "app.py").read_text() == "print('uncommitted user source')\n"
    wt = Path(ctx.app.store.run_checkpoint(rid).worktree or "")
    assert (wt / "app.py").read_text() == "print('hi')\n"
    assert not (snap / "app.py").exists()
    assert integ.changes(ctx.app, rid).files == ["exporter.py"]
    # Invocation manifests record the snapshot version and digest
    inv = ctx.app.store.invocations(rid)[-1]
    assert any(e.get("layer") == "snapshot" for e in json.loads(inv["context_manifest"]))


def test_snapshot_scope_and_validation(ctx: Ctx, tmp_path: Path) -> None:
    tm = TaskManager(ctx.project)
    t1 = tm.create(title="one").id
    t2 = tm.create(title="two").id
    mgmt = ctx.project.mgmt
    (mgmt / "Reports" / "Big-Report.md").write_text("report\n")
    (mgmt / "Knowledge" / "Leak.md").write_text("api_key = sk-abcdefghijklmnopqrstuvwxyz123\n")
    outside = tmp_path / "secret.md"
    outside.write_text("outside\n")
    (mgmt / "Knowledge" / "Link.md").symlink_to(outside)
    (mgmt / "Knowledge" / "data.json").write_text("{}")
    snap = context_snapshot.refresh(ctx.project, tmp_path / "run", t1)
    paths = {f["path"] for f in snap.files}
    mg = ctx.project.config.project.management_dir
    assert f"{mg}/Tasks/{t1}/task.md" in paths
    assert not any(t2 in p for p in paths)  # other tasks excluded
    assert not any("Reports" in p for p in paths)  # reports excluded
    assert not any(p.endswith(".json") for p in paths)
    assert f"{mg}/Knowledge/Leak.md" not in paths and f"{mg}/Knowledge/Link.md" not in paths
    assert any("possible secret" in s for s in snap.skipped)
    again = context_snapshot.refresh(ctx.project, tmp_path / "run", t1)
    assert again.version == snap.version  # unchanged content → same version
    (mgmt / "Overview.md").write_text("# changed\n")
    assert context_snapshot.refresh(ctx.project, tmp_path / "run", t1).version == snap.version + 1


@pytest.mark.parametrize("provider", ["claude", "antigravity"])
def test_snapshot_dir_granted_to_providers(tmp_path: Path, provider: str) -> None:
    (tmp_path / "run").mkdir()
    req = AgentRequest(
        role="developer",
        prompt="P",
        cwd=tmp_path,
        access="write",
        run_dir=tmp_path / "run",
        schema=result_json_schema(),
        options={"read_dirs": ["/state/runs/RUN-1/context/current"]},
    )
    argv, _ = get_adapter(provider).build(req, "/bin/x")
    i = argv.index("--add-dir")
    assert argv[i + 1] == "/state/runs/RUN-1/context/current"


def test_management_checkpoint_commits_only_management(ctx: Ctx) -> None:
    mg = ctx.project.config.project.management_dir
    git(ctx.repo, "add", "-A", "--", ".projectos")
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "mgmt base")
    TaskManager(ctx.project).create(title="new task")
    (ctx.repo / "README.md").write_text("user staged change\n")
    git(ctx.repo, "add", "README.md")
    (ctx.repo / "app.py").write_text("print('user unstaged')\n")
    assert integ.management_checkpoint(ctx.app, ctx.project, "x") is None  # off by default
    cfg = ctx.repo / ".projectos" / "config.yaml"
    data = yaml.safe_load(cfg.read_text())
    data["management"] = {"checkpoint_commits": True}
    cfg.write_text(yaml.safe_dump(data))
    ctx.refresh()
    sha = integ.management_checkpoint(ctx.app, ctx.project, "Project OS: checkpoint")
    assert sha
    committed = git(ctx.repo, "show", "--name-only", "--format=", "HEAD").split()
    assert committed and all(p.startswith(mg + "/") for p in committed)
    status = git(ctx.repo, "status", "--porcelain")
    assert "M  README.md" in status and " M app.py" in status  # user changes untouched
    assert (ctx.repo / "app.py").read_text() == "print('user unstaged')\n"
