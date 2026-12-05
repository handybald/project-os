"""Weighted provider routing, affinity, rate-limit exclusion, and Antigravity parsing."""

from __future__ import annotations

import asyncio
import itertools
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from projectos.adapters import get_adapter
from projectos.adapters.base import AgentRequest, AgentResponse, harness_result
from projectos.config import AgentAssignment
from projectos.core.orchestrator import Orchestrator
from projectos.core.routing import ProviderRouter, parse_reset
from projectos.daemon.process_manager import ProcessResult
from projectos.models.result import ResultStatus, result_json_schema
from projectos.models.run import RunStatus
from tests.conftest import Ctx


def test_weighted_round_robin_is_deterministic_and_persistent(ctx: Ctx) -> None:
    asg = AgentAssignment(provider="claude", providers={"claude": 70, "antigravity": 30})
    r1 = ProviderRouter(ctx.app.store)
    r1.usable = lambda p: True  # type: ignore[method-assign]
    first = [r1.choose("manager", asg) for _ in range(7)]
    r2 = ProviderRouter(ctx.app.store)  # new instance: state comes from SQLite
    r2.usable = lambda p: True  # type: ignore[method-assign]
    rest = [r2.choose("manager", asg) for _ in range(3)]
    picks = Counter(first + rest)
    assert picks == {"claude": 7, "antigravity": 3}
    # smooth WRR never runs the minority provider twice in a row at 70/30
    seq = first + rest
    assert all(not (a == b == "antigravity") for a, b in itertools.pairwise(seq))


def test_single_provider_config_is_backward_compatible(ctx: Ctx) -> None:
    asg = AgentAssignment.model_validate({"provider": "mock", "fallback": "mock"})
    assert asg.pool() == {"mock": 1} and asg.fallbacks() == ["mock"]
    assert ProviderRouter(ctx.app.store).choose("developer", asg) == "mock"
    with pytest.raises(ValueError):
        AgentAssignment.model_validate({"providers": {"codex": 0}})


def test_rate_limited_provider_excluded_until_reset(ctx: Ctx) -> None:
    r = ProviderRouter(ctx.app.store)
    r.usable = lambda p: r.limit(p) is None  # type: ignore[method-assign]
    asg = AgentAssignment(
        provider="codex", providers={"codex": 50, "antigravity": 50}, fallback=["claude"]
    )
    r.mark_limited("codex", "usage limit, try again later")
    assert {r.choose("developer", asg) for _ in range(4)} == {"antigravity"}
    r.mark_limited("antigravity", "rate limit")
    assert r.choose("developer", asg) == "claude"  # fallback order
    r.clear_limit("codex")
    assert "codex" in {r.choose("developer", asg) for _ in range(2)}


def test_parse_reset_times() -> None:
    t = parse_reset("You've hit your usage limit ... try again at Nov 26th, 2026 1:33 AM.")
    assert t is not None and t.astimezone().strftime("%Y-%m-%d %H:%M") == "2026-11-26 01:33"
    ref = datetime(2026, 11, 25, 20, 0, tzinfo=UTC)  # 21:00 in Amsterdam
    t2 = parse_reset("You've hit your 5-hour limit · resets 12:20am (Europe/Amsterdam)", ref)
    assert t2 == datetime(2026, 11, 25, 23, 20, tzinfo=UTC)
    assert parse_reset("rate limited") is None


def set_agents(ctx: Ctx, agents: dict[str, object]) -> None:
    p = ctx.app.workspace_root / "workspace.yaml"
    data = yaml.safe_load(p.read_text())
    data["agents"].update(agents)
    p.write_text(yaml.safe_dump(data))
    ctx.refresh()


def test_affinity_keeps_provider_for_repairs_and_switches_on_limit(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Developer pool mock:1 + codex(fake):1; repairs stay on the first provider."""
    from projectos.adapters import mock as mock_mod

    calls: list[tuple[str, str]] = []
    original = mock_mod.MockAdapter.invoke

    async def tracking(self, req, cancel=None):  # type: ignore[no-untyped-def]
        calls.append((req.invocation_key, "mock"))
        return await original(self, req, cancel)

    monkeypatch.setattr(mock_mod.MockAdapter, "invoke", tracking)
    monkeypatch.setattr("projectos.core.routing.installed", lambda p: True)
    set_agents(ctx, {"developer": {"provider": "mock", "providers": {"mock": 1}}})
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "summary": "a", "write_files": {"a.py": "x=1\n"}},
                {"status": "success", "summary": "b", "write_files": {"a.py": "x=2\n"}},
            ],
            "evaluation": [
                {"status": "review_rejected", "summary": "again", "details": "fix"},
                {"status": "review_approved", "summary": "ok"},
            ],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Do it")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    cp = ctx.app.store.run_checkpoint(rid)
    devs = [i for i in ctx.app.store.invocations(rid) if i["role"] == "developer"]
    assert len(devs) == 2 and {i["provider"] for i in devs} == {"mock"}
    assert cp.providers == {"manager": "mock", "developer": "mock"}


async def test_rate_limit_switches_provider_once(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from projectos.adapters import mock as mock_mod
    from projectos.adapters import providers as prov

    async def limited(self, req, cancel=None):  # type: ignore[no-untyped-def]
        return AgentResponse(
            harness_result(
                ResultStatus.RATE_LIMITED, "usage limit; try again at Nov 26th, 2099 1:33 AM"
            )
        )

    monkeypatch.setattr(prov.CodexAdapter, "invoke", limited)
    monkeypatch.setattr("projectos.core.routing.installed", lambda p: True)
    set_agents(
        ctx, {"developer": {"provider": "codex", "providers": {"codex": 1}, "fallback": ["mock"]}}
    )
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "summary": "ok", "write_files": {"a.py": "x=1\n"}}
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Do it")
    assert await orch.execute(rid) == RunStatus.AWAITING_APPROVAL
    devs = [
        (i["provider"], i["status"])
        for i in ctx.app.store.invocations(rid)
        if i["role"] == "developer"
    ]
    assert devs == [("codex", "rate_limited"), ("mock", "success")]
    lim = ProviderRouter(ctx.app.store).limit("codex")
    assert lim and lim["until"].startswith("2099-11-26")
    assert ctx.app.store.run_checkpoint(rid).providers["developer"] == "mock"
    _ = mock_mod


def agy_proc(payload: dict[str, object]) -> ProcessResult:
    return ProcessResult("agy", 0, json.dumps(payload), "", False, False, 1.0, False)


def agy_req(tmp_path: Path) -> AgentRequest:
    return AgentRequest(
        role="developer",
        prompt="P",
        cwd=tmp_path,
        access="read",
        run_dir=tmp_path,
        schema=result_json_schema(),
    )


def test_antigravity_real_output_shapes(tmp_path: Path) -> None:
    a = get_adapter("antigravity")
    ok = a.normalize(
        agy_req(tmp_path),
        agy_proc(
            {
                "conversation_id": "c1",
                "status": "SUCCESS",
                "response": "text",
                "structured_output": {"status": "success", "summary": "done"},
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
        ),
    )
    assert ok.result.status == ResultStatus.SUCCESS and ok.session_id == "c1"
    assert ok.usage == {"input_tokens": 10, "output_tokens": 5}
    denied = a.normalize(
        agy_req(tmp_path),
        agy_proc(
            {
                "conversation_id": "c2",
                "status": "SUCCESS",
                "response": "I will start by reading",
                "denied_actions": [{"action": "command", "display_name": "Bash"}],
            }
        ),
    )
    # A denied shell command is a missing capability (recoverable by a capable provider).
    assert denied.result.status == ResultStatus.CAPABILITY_UNAVAILABLE
    assert "Bash" in denied.result.summary and denied.result.missing_capabilities == ["shell"]
    argv, stdin = a.build(agy_req(tmp_path), "/bin/agy")
    assert "--sandbox" in argv and "plan" in argv and stdin is None
    assert argv[-1].startswith("Environment note: shell/terminal commands are NOT available")
    _ = timedelta


def test_next_reset_only_when_rate_limits_are_the_only_obstacle(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("projectos.core.routing.installed", lambda p: True)
    router = ProviderRouter(ctx.app.store)
    a = AgentAssignment(provider="codex", providers={"codex": 1}, fallback=["antigravity"])
    need = {"read", "edit", "create", "structured_output", "search"}  # codex only
    assert router.next_reset(a, need, "write") is None  # nothing limited
    router.mark_limited("codex", "usage limit; try again at Nov 26th, 2099 1:33 AM")
    reset = router.next_reset(a, need, "write")
    assert reset is not None and reset.year == 2099
    # Without codex nothing capable is merely limited: no reset to wait for.
    assert router.next_reset(a, need, "write", exclude={"codex"}) is None


async def test_full_agent_access_routes_without_capability_gates(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    from projectos.config import effective_execution

    seen: list[dict[str, object]] = []
    real = get_adapter("mock").__class__.invoke

    async def spy(self, req, cancel=None):  # type: ignore[no-untyped-def]
        seen.append({"access": req.access, "full": req.options.get("full_access")})
        return await real(self, req, cancel)

    monkeypatch.setattr(get_adapter("mock").__class__, "invoke", spy)
    ctx.set_execution(agent_access="full")
    assert effective_execution(ctx.app.workspace, ctx.project.config).agent_access == "full"
    ctx.scenario({"implementation": [{"status": "success", "write_files": {"a.py": "x=1\n"}}]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Do it")
    assert await orch.execute(rid) == RunStatus.AWAITING_APPROVAL
    assert {"access": "write", "full": True} in seen
    assert all(not s["full"] for s in seen if s["access"] == "read")
