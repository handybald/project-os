from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
import yaml

from projectos.core.orchestrator import Orchestrator
from projectos.core.task_manager import TaskManager
from projectos.interfaces.telegram.auth import Identity
from projectos.interfaces.telegram.bot import TelegramService
from projectos.interfaces.telegram.formatter import Reply
from projectos.interfaces.telegram.handlers import TelegramCore
from projectos.storage.sqlite import now
from tests.conftest import Ctx

USER = 4242
ME = Identity(USER, USER, "private")


def enable(ctx: Ctx, **tg: Any) -> None:
    p = ctx.app.workspace_root / "workspace.yaml"
    data = yaml.safe_load(p.read_text())
    data["telegram"].update({"enabled": True, "allowed_user_ids": [USER], **tg})
    p.write_text(yaml.safe_dump(data))
    ctx.app.reload()


def allow_project_exec(ctx: Ctx) -> None:
    p = ctx.repo / ".projectos" / "config.yaml"
    data = yaml.safe_load(p.read_text())
    data["telegram"]["allow_remote_execution"] = True
    p.write_text(yaml.safe_dump(data))
    ctx.refresh()


def core(ctx: Ctx) -> TelegramCore:
    return TelegramCore(ctx.app, Orchestrator(ctx.app))


def texts(replies: list[Reply]) -> str:
    return "\n".join(r.text for r in replies)


async def test_unauthorized_users_and_group_chats_rejected(ctx: Ctx) -> None:
    enable(ctx)
    c = core(ctx)
    assert "Not authorized" in texts(
        await c.handle_message(1, Identity(999, 999, "private"), "/status")
    )
    assert "Not authorized" in texts(
        await c.handle_message(2, Identity(USER, -100, "group"), "/status")
    )
    assert "Workspace" in texts(await c.handle_message(3, ME, "/status"))
    denied = [a for a in ctx.app.store.audit_log() if not a["allowed"]]
    assert len(denied) == 2


async def test_disabled_interface_silently_ignores(ctx: Ctx) -> None:
    assert await core(ctx).handle_message(1, ME, "/status") == []


async def test_remote_execution_denied_by_default(ctx: Ctx) -> None:
    enable(ctx)
    out = texts(await core(ctx).handle_message(1, ME, "/run demo Build a thing"))
    assert "remote execution is disabled" in out
    assert ctx.app.store.list_runs() == []


async def test_run_requires_explicit_project_and_is_idempotent(ctx: Ctx) -> None:
    enable(ctx, allow_remote_execution=True)
    allow_project_exec(ctx)
    c = core(ctx)
    await c.handle_message(1, ME, "/select demo")
    assert "explicit project" in texts(await c.handle_message(2, ME, "/run Build a thing"))
    r1 = texts(await c.handle_message(3, ME, "/run demo Build a thing"))
    assert "Queued RUN-" in r1
    # Telegram re-delivers the same update: no duplicate run
    assert await c.handle_message(3, ME, "/run demo Build a thing") == []
    assert len(ctx.app.store.list_runs()) == 1


async def test_decision_buttons_validate_and_are_single_use(ctx: Ctx) -> None:
    enable(ctx, allow_remote_approval=True)
    ctx.scenario(
        {
            "architecture": [
                {
                    "status": "decision_required",
                    "summary": "?",
                    "decision_requests": [
                        {
                            "question": "Q?",
                            "options": [{"id": "A", "label": "a"}, {"id": "B", "label": "b"}],
                        }
                    ],
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    tid = TaskManager(ctx.project).create(title="t", acceptance_criteria=["c"], status="ready").id
    rid = orch.create_run("demo", "feature-development", task_id=tid)
    await orch.execute(rid)
    c = core(ctx)
    replies = await c.handle_message(10, ME, "/decisions")
    dec = next(d for d in orch.decisions.pending())
    data = replies[0].buttons[0][0][1]
    assert data == f"dec:{dec.id}:A:1" and len(data.encode()) <= 64
    # stale version rejected
    assert "⚠️" in texts(await c.handle_callback(11, ME, f"dec:{dec.id}:A:7"))
    assert "resolved" in texts(await c.handle_callback(12, ME, data))
    assert ctx.app.store.get_run(rid)["status"] == "queued"
    # replay (new update id, same button) is rejected
    assert "already" in texts(await c.handle_callback(13, ME, data))
    # duplicate delivery of the same update is ignored entirely
    assert await c.handle_callback(12, ME, data) == []


async def test_remote_approval_disabled(ctx: Ctx) -> None:
    enable(ctx)
    dm = Orchestrator(ctx.app).decisions
    from projectos.models.decision import DecisionOption

    d = dm.create(project="demo", question="Q", options=[DecisionOption(id="a", label="a")])
    out = texts(await core(ctx).handle_callback(1, ME, f"dec:{d.id}:a:1"))
    assert "Remote approval is disabled" in out
    assert dm.get(d.id).status.value == "pending"


async def test_expired_decision_rejected(ctx: Ctx) -> None:
    enable(ctx, allow_remote_approval=True)
    from projectos.models.decision import DecisionOption

    dm = Orchestrator(ctx.app).decisions
    d = dm.create(
        project="demo", question="Q", options=[DecisionOption(id="a", label="a")], ttl_hours=1
    )
    expired = d.model_copy(update={"expires_at": now() - timedelta(minutes=1)})
    ctx.app.store._conn.execute(
        "UPDATE decisions SET payload=? WHERE id=?", (expired.model_dump_json(), d.id)
    )
    out = texts(await core(ctx).handle_callback(1, ME, f"dec:{d.id}:a:1"))
    assert "expired" in out


class FakeTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[int, Reply]] = []
        self.started = False

    async def start(self, on_message: Any, on_callback: Any) -> None:
        self.started = True

    async def stop(self) -> None:
        self.started = False

    async def send(self, chat_id: int, reply: Reply) -> None:
        self.sent.append((chat_id, reply))


async def test_notifications_are_durable_and_delivered_once(ctx: Ctx) -> None:
    enable(ctx)
    from projectos.core.event_bus import EventBus
    from projectos.models.event import Event

    bus = EventBus(ctx.app.store, ctx.app.workspace)
    bus.publish(Event(type="run.failed", project="demo", run_id="RUN-1", message="boom"))
    bus.publish(Event(type="agent.started", project="demo", message="noisy"))  # off by default
    t = FakeTransport()
    svc = TelegramService(ctx.app, Orchestrator(ctx.app), transport=t)
    await svc.start()
    try:
        assert await svc.deliver_notifications() == 1
        assert await svc.deliver_notifications() == 0
        assert t.sent[0][0] == USER and "boom" in t.sent[0][1].text
        # single poller per host
        with pytest.raises(Exception, match="already running"):
            await TelegramService(ctx.app, Orchestrator(ctx.app), transport=FakeTransport()).start()
    finally:
        await svc.stop()


def test_service_refuses_without_allowlist(ctx: Ctx) -> None:
    p = ctx.app.workspace_root / "workspace.yaml"
    data = yaml.safe_load(p.read_text())
    data["telegram"]["enabled"] = True
    p.write_text(yaml.safe_dump(data))
    ctx.app.reload()
    with pytest.raises(Exception, match="allowed_user_ids"):
        TelegramService(ctx.app, Orchestrator(ctx.app), transport=FakeTransport())


def test_reply_redacts_tokens() -> None:
    r = Reply("leak 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawq")
    assert "AAHdq" not in r.text
    asyncio.get_event_loop_policy()


async def test_tasks_run_button_and_integration_permissions(ctx: Ctx) -> None:
    enable(ctx, allow_remote_execution=True, allow_remote_approval=True)
    allow_project_exec(ctx)
    tid = TaskManager(ctx.project).create(title="Rewrite README").id
    c = core(ctx)
    replies = await c.handle_message(1, ME, "/tasks demo")
    assert ("▶ " + tid, f"run:{tid}") in [b for row in replies[0].buttons for b in row]
    out = texts(await c.handle_callback(2, ME, f"run:{tid}"))
    assert "Queued RUN-" in out
    rid = ctx.app.store.list_runs()[0]["id"]
    assert ctx.app.store.get_run(rid)["task_id"] == tid
    await Orchestrator(ctx.app).execute(rid)  # mock run → awaiting integration
    ch = await c.handle_message(3, ME, f"/changes {rid}")
    labels = [b[0] for row in ch[0].buttons for b in row]
    assert "❌ Reject" in labels and "✅ Merge" not in labels  # remote merge still off
    assert "Remote merge is disabled" in texts(await c.handle_message(4, ME, f"/merge {rid}"))
    assert "rejected" in texts(await c.handle_callback(5, ME, f"rej:{rid}"))
    assert TaskManager(ctx.project).load(tid).meta.integration == "rejected"


async def test_run_button_requires_remote_execution(ctx: Ctx) -> None:
    enable(ctx)
    tid = TaskManager(ctx.project).create(title="x").id
    replies = await core(ctx).handle_message(1, ME, "/tasks demo")
    assert replies[0].buttons == [] and "remote execution" in replies[0].text
    out = texts(await core(ctx).handle_callback(2, ME, f"run:{tid}"))
    assert "remote execution is disabled" in out
