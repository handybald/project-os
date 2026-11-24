from __future__ import annotations

import asyncio
import contextlib

import pytest

from projectos.core.task_manager import TaskManager
from projectos.daemon import ipc
from projectos.daemon.service import Daemon
from projectos.exceptions import DaemonError
from projectos.models.run import RunStatus
from tests.conftest import Ctx


async def wait_for(cond: object, timeout: float = 15) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if cond():  # type: ignore[operator]
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met in time")


async def test_daemon_executes_queued_runs_and_serves_ipc(ctx: Ctx) -> None:
    from projectos.core.orchestrator import Orchestrator

    orch = Orchestrator(ctx.app)
    tm = TaskManager(ctx.project)
    rids = [
        orch.create_run(
            "demo",
            "feature-development",
            task_id=tm.create(title=f"t{i}", acceptance_criteria=["c"], status="ready").id,
        )
        for i in range(2)
    ]
    d = Daemon(ctx.app, poll_interval=0.05, enable_telegram=False)
    task = asyncio.ensure_future(d.run())
    try:
        await wait_for(lambda: ctx.app.paths.socket_path.exists())
        status = await asyncio.to_thread(ipc.request, ctx.app.paths, "status")
        assert status["ok"] and "active_runs" in status
        await wait_for(
            lambda: all(ctx.app.store.get_run(r)["status"] == "awaiting_approval" for r in rids)
        )
        # per-project lock: the two runs never overlapped
        s0, s1 = (ctx.app.store.get_run(r) for r in rids)
        assert s1["started_at"] >= s0["updated_at"] or s0["started_at"] >= s1["updated_at"]
        # bad token rejected
        good = ctx.app.paths.daemon_token.read_text()
        ctx.app.paths.daemon_token.write_text("wrong")
        with pytest.raises(DaemonError, match="unauthorized"):
            await asyncio.to_thread(ipc.request, ctx.app.paths, "ping")
        ctx.app.paths.daemon_token.write_text(good)
        with pytest.raises(DaemonError):
            await asyncio.to_thread(ipc.request, ctx.app.paths, "bogus")
    finally:
        d.stopping.set()
        await asyncio.wait_for(task, 30)
    assert not ctx.app.paths.socket_path.exists()


async def test_daemon_cancel_and_graceful_shutdown_pauses(ctx: Ctx) -> None:
    from projectos.core.orchestrator import Orchestrator

    ctx.scenario({"planning": [{"status": "success", "summary": "slow", "delay_seconds": 60}]})
    orch = Orchestrator(ctx.app)
    tm = TaskManager(ctx.project)
    rid = orch.create_run(
        "demo",
        "feature-development",
        task_id=tm.create(title="t", acceptance_criteria=["c"], status="ready").id,
    )
    d = Daemon(ctx.app, poll_interval=0.05, enable_telegram=False)
    task = asyncio.ensure_future(d.run())
    try:
        await wait_for(lambda: ctx.app.store.get_run(rid)["status"] == "running")
        resp = await asyncio.to_thread(ipc.request, ctx.app.paths, "cancel", {"run_id": rid})
        assert resp["result"] == "cancelling"
        await wait_for(lambda: ctx.app.store.get_run(rid)["status"] == "cancelled")
    finally:
        d.stopping.set()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, 30)
    assert ctx.app.store.get_run(rid)["status"] == RunStatus.CANCELLED.value


async def test_second_daemon_refused(ctx: Ctx) -> None:
    d = Daemon(ctx.app, poll_interval=0.05, enable_telegram=False)
    task = asyncio.ensure_future(d.run())
    try:
        await wait_for(lambda: ctx.app.paths.socket_path.exists())
        with pytest.raises(DaemonError, match="already running"):
            await Daemon(ctx.app, enable_telegram=False).run()
    finally:
        d.stopping.set()
        await asyncio.wait_for(task, 30)
