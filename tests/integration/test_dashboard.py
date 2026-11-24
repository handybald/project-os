from __future__ import annotations

import asyncio

from projectos.core.orchestrator import Orchestrator
from projectos.core.task_manager import TaskManager
from projectos.integrations import obsidian
from tests.conftest import Ctx


def test_sync_generates_dashboards_and_symlink(ctx: Ctx) -> None:
    tm = TaskManager(ctx.project)
    tm.create(title="Blocked thing", status="blocked")
    tm.create(title="Ready thing", acceptance_criteria=["c"], status="ready", priority="high")
    obsidian.sync(ctx.app)
    ws = ctx.app.workspace_root
    dash = (ws / "Portfolio" / "Dashboard.md").read_text()
    assert "demo" in dash and "Blocked thing" in dash and "Ready thing" in dash
    assert "%" not in dash  # no invented percentages
    link = ws / "Projects" / "demo" / "management"
    assert link.is_symlink() and (link / "Overview.md").exists()
    assert "Ready thing" in (ctx.project.mgmt / "Tasks.md").read_text()
    assert all(ok for _n, ok, _d in obsidian.doctor(ctx.app))


def test_mirror_fallback_is_read_only_copy(ctx: Ctx) -> None:
    res = obsidian.link_project(ctx.app.workspace_root, ctx.project, "mirror")
    assert res.strategy == "mirror"
    copy = ctx.app.workspace_root / "Projects" / "demo" / "Mirror" / "Overview.md"
    assert "Read-only mirror" in copy.read_text()
    assert not copy.stat().st_mode & 0o222
    # switching back to symlink removes the mirror (no two editable copies)
    assert (
        obsidian.link_project(ctx.app.workspace_root, ctx.project, "symlink").strategy == "symlink"
    )
    assert not copy.exists()


def test_dashboard_reflects_completed_run(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "feature-development", objective="Ship it")
    asyncio.run(orch.execute(rid))
    d = next(x for x in orch.decisions.pending() if x.run_id == rid)
    obsidian.sync(ctx.app)
    assert d.id in (ctx.app.workspace_root / "Portfolio" / "Dashboard.md").read_text()
    orch.resolve_decision(d.id, "approve", actor="t")
    asyncio.run(orch.execute(rid))
    obsidian.sync(ctx.app)
    proj_dash = (ctx.app.workspace_root / "Projects" / "demo" / "Dashboard.md").read_text()
    assert "Recently completed" in proj_dash and "Ship it" in proj_dash
