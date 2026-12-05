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


async def test_daemon_restarts_itself_when_the_code_changes(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    from projectos.daemon import service

    execs: list[list[str]] = []
    monkeypatch.setattr(service.os, "execv", lambda exe, argv: execs.append(argv))
    d = Daemon(ctx.app, poll_interval=0.05, enable_telegram=False)
    task = asyncio.ensure_future(d.run())
    try:
        await wait_for(lambda: ctx.app.paths.socket_path.exists())
        monkeypatch.setattr(service, "code_fingerprint", lambda: (0, 0))  # "updated"
        d._code_at = 0.0
        await asyncio.wait_for(task, 30)
    finally:
        d.stopping.set()
    assert d.reexec and execs and execs[0][-3:] == ["start", "--foreground", "--no-telegram"]


async def test_run_with_invalid_project_config_is_blocked_not_left_queued(ctx: Ctx) -> None:
    from projectos.core.orchestrator import Orchestrator

    rid = Orchestrator(ctx.app).create_run("demo", "fast", objective="Thing")
    cfg = ctx.repo / ".projectos" / "config.yaml"
    cfg.write_text(cfg.read_text() + "\nnot_a_setting: 1\n")
    d = Daemon(ctx.app, poll_interval=0.05, enable_telegram=False)
    task = asyncio.ensure_future(d.run())
    try:
        await wait_for(lambda: ctx.app.store.get_run(rid)["status"] == "blocked")
    finally:
        d.stopping.set()
        await asyncio.wait_for(task, 30)
    err = ctx.app.store.get_run(rid)["error"]
    assert "not started: invalid configuration" in err and f"pos resume {rid} --from" in err


async def test_rate_limited_run_pauses_with_a_reset_time_and_the_daemon_resumes_it(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    from projectos.adapters import providers as prov
    from projectos.adapters.base import AgentResponse, harness_result
    from projectos.core.orchestrator import Orchestrator
    from projectos.models.result import ResultStatus
    from projectos.models.run import Checkpoint
    from tests.integration.test_routing import set_agents

    async def limited(self, req, cancel=None):  # type: ignore[no-untyped-def]
        return AgentResponse(
            harness_result(
                ResultStatus.RATE_LIMITED, "usage limit; try again at Nov 26th, 2099 1:33 AM"
            )
        )

    monkeypatch.setattr(prov.CodexAdapter, "invoke", limited)
    monkeypatch.setattr("projectos.core.routing.installed", lambda p: True)
    set_agents(ctx, {"developer": {"provider": "codex", "providers": {"codex": 1}}})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Thing")
    assert await orch.execute(rid) == RunStatus.PAUSED
    run = ctx.app.store.get_run(rid)
    cp = Checkpoint.model_validate_json(run["checkpoint"])
    assert cp.resume_at and cp.resume_at.startswith("2099-11-26")
    assert "continues automatically at 2099-11-26" in run["error"]
    d = Daemon(ctx.app, poll_interval=0.05, enable_telegram=False)
    d._auto_resume()
    assert ctx.app.store.get_run(rid)["status"] == "paused"  # not reset yet
    cp.resume_at = "2000-01-01T00:00:00+00:00"  # the reset time has passed
    ctx.app.store.update_run(rid, checkpoint=cp)
    d._resume_at = 0.0
    d._auto_resume()
    assert ctx.app.store.get_run(rid)["status"] == "queued"
    assert ctx.app.store.run_checkpoint(rid).resume_at is None
