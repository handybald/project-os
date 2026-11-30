"""Capability-aware routing, capability-failure fallback, overrides, and recovery."""

from __future__ import annotations

import asyncio
from collections import Counter

import pytest

from projectos.adapters.base import AgentResponse
from projectos.adapters.providers import AntigravityAdapter, denial_result
from projectos.config import AgentAssignment
from projectos.core import capabilities as capmod
from projectos.core.orchestrator import Orchestrator
from projectos.core.routing import NoCapableProvider, ProviderRouter
from projectos.exceptions import ValidationError
from projectos.models.run import Checkpoint, RunStatus
from projectos.services import override_service as ov
from tests.conftest import Ctx
from tests.integration.test_routing import set_agents
from tests.integration.test_telegram import ME, allow_project_exec, core, enable, texts


@pytest.fixture(autouse=True)
def _installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("projectos.core.routing.installed", lambda p: True)
    monkeypatch.setattr("projectos.services.override_service.installed", lambda p: True)
    monkeypatch.setattr(capmod, "installed_version", lambda p: "9.9.9")


@pytest.fixture
def agy_denies_shell(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def denied(self, req, cancel=None):  # type: ignore[no-untyped-def]
        calls.append(req.invocation_key)
        return AgentResponse(denial_result("antigravity", ["command"], "Bash"))

    monkeypatch.setattr(AntigravityAdapter, "invoke", denied)
    return calls


def cp_of(ctx: Ctx, rid: str) -> Checkpoint:
    return ctx.app.store.run_checkpoint(rid)


def invocations(ctx: Ctx, rid: str) -> list[tuple[str, str, str]]:
    return [(i["role"], i["provider"], i["status"]) for i in ctx.app.store.invocations(rid)]


# ------------------------------------------------------------ matrix and routing


def test_unverified_capabilities_count_as_unavailable(ctx: Ctx) -> None:
    store = ctx.app.store
    assert capmod.missing(store, "antigravity", "write", {"delete", "shell"}) == {"delete", "shell"}
    assert capmod.missing(store, "codex", "write", {"delete"}) == {"delete"}  # not observed
    capmod.record_probe(store, "codex", "write", {"read", "edit", "create", "delete"}, {})
    assert not capmod.missing(store, "codex", "write", {"delete"})
    caps, source = capmod.capabilities(store, "codex", "write")
    assert "verified by probe" in source and "delete" in caps
    # A probe of another installed version does not count.
    capmod.installed_version = lambda p: "10.0.0"  # type: ignore[assignment]
    assert capmod.missing(store, "codex", "write", {"delete"}) == {"delete"}


def test_pool_is_filtered_by_capability_then_weighted(ctx: Ctx) -> None:
    capmod.record_probe(
        ctx.app.store, "codex", "write", {"read", "edit", "create", "delete", "shell"}, {}
    )
    r = ProviderRouter(ctx.app.store)
    asg = AgentAssignment(provider="codex", providers={"codex": 50, "antigravity": 50})
    # No special needs: Antigravity keeps its share.
    assert Counter(r.choose("developer", asg) for _ in range(4)) == {
        "codex": 2,
        "antigravity": 2,
    }
    # Deleting files: only capable providers are eligible.
    picks = {r.choose("developer", asg, required={"delete"}) for _ in range(4)}
    assert picks == {"codex"}
    # Affinity does not override capability.
    assert r.choose("developer", asg, affinity="antigravity", required={"delete"}) == "codex"
    with pytest.raises(NoCapableProvider, match="no authorized provider"):
        r.choose("developer", asg, required={"git"})


def test_override_is_used_or_refused_never_replaced(ctx: Ctx) -> None:
    r = ProviderRouter(ctx.app.store)
    asg = AgentAssignment(provider="codex", providers={"codex": 1})
    assert r.choose("developer", asg, override="antigravity") == "antigravity"
    with pytest.raises(NoCapableProvider, match="lacks delete"):
        r.choose("developer", asg, override="antigravity", required={"delete"})


def test_override_must_be_authorized(ctx: Ctx) -> None:
    set_agents(ctx, {"developer": {"provider": "mock", "providers": {"mock": 1}}})
    with pytest.raises(ValidationError, match="not an authorized provider"):
        ov.validate(ctx.app, ctx.project, {"developer": "codex"})
    ov.validate(ctx.app, ctx.project, {"developer": "mock"})


# ------------------------------------------------------------ orchestration


def test_capability_failure_switches_provider_without_manager(
    ctx: Ctx, agy_denies_shell: list[str]
) -> None:
    set_agents(
        ctx,
        {
            "developer": {
                "provider": "antigravity",
                "providers": {"antigravity": 1},
                "fallback": ["mock"],
            }
        },
    )
    ctx.scenario({"implementation": [{"status": "success", "write_files": {"a.py": "x = 1\n"}}]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Do it")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    inv = invocations(ctx, rid)
    assert inv[1:3] == [
        ("developer", "antigravity", "capability_unavailable"),
        ("developer", "mock", "success"),
    ]
    assert [i for i in inv if i[0] == "manager"] == [
        ("manager", "mock", "success"),
        ("manager", "mock", "review_approved"),  # normal evaluation of the result only
    ]
    cp = cp_of(ctx, rid)
    assert cp.providers["developer"] == "mock" and cp.capability_needs["developer"] == ["shell"]
    assert any(a["action"] == "provider.switch" for a in ctx.app.store.audit_log())


def test_no_capable_provider_blocks_deterministically(
    ctx: Ctx, agy_denies_shell: list[str]
) -> None:
    set_agents(ctx, {"developer": {"provider": "antigravity", "providers": {"antigravity": 1}}})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Do it")
    assert asyncio.run(orch.execute(rid)) == RunStatus.BLOCKED
    err = ctx.app.store.get_run(rid)["error"]
    assert "shell" in err and "--provider developer=" in err
    assert [i for i in invocations(ctx, rid) if i[0] == "manager"] == [
        ("manager", "mock", "success")
    ]  # no Manager evaluation of a provider-specific failure


def test_plan_declared_capabilities_route_the_developer(
    ctx: Ctx, agy_denies_shell: list[str]
) -> None:
    set_agents(
        ctx,
        {"developer": {"provider": "antigravity", "providers": {"antigravity": 50, "mock": 50}}},
    )
    ctx.scenario(
        {
            "plan": [{"status": "success", "summary": "p", "required_capabilities": ["delete"]}],
            "implementation": [{"status": "success", "delete_files": ["README.md"]}],
        }
    )
    for _ in range(2):
        orch = Orchestrator(ctx.app)
        rid = orch.create_run("demo", "fast", objective="Remove the readme")
        assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
        devs = [i for i in invocations(ctx, rid) if i[0] == "developer"]
        assert devs == [("developer", "mock", "success")]
    assert agy_denies_shell == []  # never offered work it cannot do


def test_recovery_keeps_plan_decisions_and_worktree(ctx: Ctx, agy_denies_shell: list[str]) -> None:
    set_agents(ctx, {"developer": {"provider": "antigravity", "providers": {"antigravity": 1}}})
    ctx.scenario(
        {
            "plan": [
                {
                    "status": "decision_required",
                    "summary": "need a choice",
                    "decision_requests": [
                        {
                            "question": "Delete or keep samples?",
                            "options": [
                                {"id": "A", "label": "Delete"},
                                {"id": "B", "label": "Keep"},
                            ],
                        }
                    ],
                },
                {"status": "success", "summary": "plan: delete samples"},
            ],
            "implementation": [{"status": "success", "write_files": {"b.py": "y = 2\n"}}],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Clean up samples")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_DECISION
    dec = next(d for d in orch.decisions.pending() if d.run_id == rid)
    orch.resolve_decision(dec.id, "A", actor="human")
    assert asyncio.run(orch.execute(rid)) == RunStatus.BLOCKED
    before = cp_of(ctx, rid)
    n_decisions = len(ctx.app.store.list_decisions())
    plan_calls = sum(1 for i in invocations(ctx, rid) if i[0] == "manager")
    # Human picks a capable provider for this run only; global config is unchanged.
    ov.set_for_run(ctx.app, rid, {"developer": "mock"}, actor="human", channel="cli")
    orch.resume_from(rid, "implementation", actor="human")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    after = cp_of(ctx, rid)
    assert (after.worktree, after.branch, after.base_commit) == (
        before.worktree,
        before.branch,
        before.base_commit,
    )
    assert after.decisions == before.decisions and after.decisions[0]["option"] == "A"
    assert after.last_results["plan"]["summary"] == "plan: delete samples"
    assert len(ctx.app.store.list_decisions()) == n_decisions + 1  # only the approval request
    manager_calls = [i for i in invocations(ctx, rid) if i[0] == "manager"]
    assert len(manager_calls) == plan_calls + 1  # no re-planning; one evaluation
    assert ctx.app.workspace.agents["developer"].pool() == {"antigravity": 1}


def test_task_override_applies_to_its_runs(ctx: Ctx, agy_denies_shell: list[str]) -> None:
    set_agents(
        ctx,
        {
            "developer": {
                "provider": "antigravity",
                "providers": {"antigravity": 1},
                "fallback": ["mock"],
            }
        },
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Task with override")
    task_id = ctx.app.store.get_run(rid)["task_id"]
    ov.set_for_task(ctx.app, task_id, {"developer": "mock"}, actor="human", channel="cli")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    assert [i for i in invocations(ctx, rid) if i[0] == "developer"] == [
        ("developer", "mock", "success")
    ]


def test_telegram_provider_override_needs_remote_execution(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="x")
    enable(ctx)
    out = texts(asyncio.run(core(ctx).handle_message(1, ME, f"/provider {rid} developer=mock")))
    assert "remote execution is disabled" in out
    enable(ctx, allow_remote_execution=True)
    allow_project_exec(ctx)
    out = texts(asyncio.run(core(ctx).handle_message(2, ME, f"/provider {rid} developer=mock")))
    assert "developer" in out and cp_of(ctx, rid).provider_overrides == {"developer": "mock"}
