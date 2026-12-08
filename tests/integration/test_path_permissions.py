"""Protected-path policy: preflight, scoped grants, recoverable permission gates, hard limits."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from projectos.core import path_permissions as pperm
from projectos.core.orchestrator import Orchestrator
from projectos.core.policy_engine import path_policy
from projectos.exceptions import ValidationError
from projectos.models.run import Checkpoint, RunStatus
from projectos.services import path_grant_service as pg
from tests.conftest import Ctx
from tests.integration.test_telegram import ME, core, enable, texts

CI = ".github/workflows/ci.yml"
MGMT = ".projectos/management"


def plan(*paths: str, decision: bool = False) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if decision:
        out.append(
            {
                "status": "decision_required",
                "summary": "choose",
                "decision_requests": [
                    {
                        "question": "Proxy or keep keys?",
                        "options": [{"id": "A", "label": "Keep"}, {"id": "B", "label": "Proxy"}],
                    }
                ],
            }
        )
    out.append(
        {
            "status": "success",
            "summary": "plan",
            "required_path_permissions": [
                {"path": p, "reason": "CI must stop injecting removed keys"} for p in paths
            ],
        }
    )
    return out


def dev(files: dict[str, str]) -> list[dict[str, Any]]:
    return [{"status": "success", "summary": "implemented", "write_files": files}]


def go(orch: Orchestrator, rid: str) -> RunStatus:
    return asyncio.run(orch.execute(rid))


def cp_of(ctx: Ctx, rid: str) -> Checkpoint:
    return ctx.app.store.run_checkpoint(rid)


def dev_calls(ctx: Ctx, rid: str) -> int:
    return sum(1 for i in ctx.app.store.invocations(rid) if i["role"] == "developer")


def pending_id(ctx: Ctx, rid: str) -> str:
    return str(cp_of(ctx, rid).pending_decision_id)


def wt(ctx: Ctx, rid: str) -> Path:
    return Path(str(cp_of(ctx, rid).worktree))


# ------------------------------------------------------------ policy categories


@pytest.mark.parametrize(
    ("path", "policy"),
    [
        ("lib/main.dart", "writable"),
        (f"{MGMT}/Knowledge/A.md", "writable"),
        (CI, "protected"),
        (".git/config", "prohibited"),
        (".projectos/config.yaml", "prohibited"),
        (f"{MGMT}/Tasks/X-001/task.md", "prohibited"),
        (".env", "prohibited"),
        ("android/app/upload.jks", "prohibited"),
        (".env.example", "writable"),
    ],
)
def test_path_categories(path: str, policy: str) -> None:
    assert path_policy(path, MGMT) == policy


@pytest.mark.parametrize("path", [".git/config", ".projectos/config.yaml", ".env", "a.pem"])
def test_prohibited_paths_cannot_be_granted(path: str) -> None:
    with pytest.raises(ValidationError, match="prohibited"):
        pperm.check_grantable(path, MGMT)


@pytest.mark.parametrize("path", [".github/workflows/*", "../x.yml", "/etc/passwd"])
def test_grants_are_exact_relative_paths(path: str) -> None:
    with pytest.raises(ValidationError):
        pperm.check_grantable(path, MGMT)


# ------------------------------------------------------------ preflight


def test_preflight_asks_before_the_developer_and_grant_is_scoped(ctx: Ctx) -> None:
    ctx.scenario({"plan": plan(CI), "implementation": dev({CI: "ci\n", "a.py": "x = 1\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Remove keys from CI")
    assert go(orch, rid) == RunStatus.AWAITING_DECISION
    assert dev_calls(ctx, rid) == 0  # asked before any implementation
    d = orch.decisions.get(pending_id(ctx, rid))
    assert CI in d.question and "CI must stop injecting removed keys" in d.context
    assert f"run {rid}" in d.context  # scope shown
    orch.resolve_decision(d.id, "A", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    assert dev_calls(ctx, rid) == 1
    cp = cp_of(ctx, rid)
    assert [(g["path"], g["scope"], g["decision"]) for g in cp.path_grants] == [
        (CI, f"run:{rid}", d.id)
    ]
    prompt = next(Path(orch.run_dir(rid)).glob("*-implementation.prompt.md")).read_text()
    assert f"You MAY change `{CI}`" in prompt
    actions = [a["action"] for a in ctx.app.store.audit_log()]
    assert "path.authorize" in actions
    # The grant belongs to this run only: a new run of the same plan asks again.
    rid2 = orch.create_run("demo", "fast", objective="Another CI change")
    assert go(orch, rid2) == RunStatus.AWAITING_DECISION


def test_permission_request_follows_the_plans_own_decision(ctx: Ctx) -> None:
    ctx.scenario({"plan": plan(CI, decision=True), "implementation": dev({CI: "ci\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Protect keys")
    assert go(orch, rid) == RunStatus.AWAITING_DECISION
    orch.resolve_decision(pending_id(ctx, rid), "B", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_DECISION  # the path request, once
    orch.resolve_decision(pending_id(ctx, rid), "A", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    cp = cp_of(ctx, rid)
    assert [d["option"] for d in cp.decisions if d["kind"] == "decision"] == ["B", "A"]
    assert sum(1 for i in ctx.app.store.invocations(rid) if i["role"] == "manager") == 3


def test_preflight_deny_keeps_the_path_off_limits(ctx: Ctx) -> None:
    ctx.scenario({"plan": plan(CI), "implementation": dev({"a.py": "x = 1\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Try CI change")
    go(orch, rid)
    orch.resolve_decision(pending_id(ctx, rid), "B", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    assert cp_of(ctx, rid).path_denied == [CI] and not cp_of(ctx, rid).path_grants
    prompt = next(Path(orch.run_dir(rid)).glob("*-implementation.prompt.md")).read_text()
    assert f"You must NOT change `{CI}`" in prompt


def test_plan_requesting_prohibited_path_blocks_without_developer(ctx: Ctx) -> None:
    ctx.scenario({"plan": plan(".env"), "implementation": dev({"a.py": "x\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Put the key in .env")
    assert go(orch, rid) == RunStatus.BLOCKED
    assert "prohibited" in ctx.app.store.get_run(rid)["error"]
    assert dev_calls(ctx, rid) == 0


def test_human_resume_drops_ungrantable_request_instead_of_blocking_again(ctx: Ctx) -> None:
    ctx.scenario({"plan": plan("/abs/repo/.git", CI), "implementation": dev({"a.py": "x = 1\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Needs git history")
    assert go(orch, rid) == RunStatus.BLOCKED
    assert "not a relative repository path" in ctx.app.store.get_run(rid)["error"]
    orch.resume_from(rid, "implementation", actor="owner")
    # The ungrantable request is gone; the grantable one is still asked for.
    assert go(orch, rid) == RunStatus.AWAITING_DECISION
    d = orch.decisions.get(pending_id(ctx, rid))
    assert CI in d.question and "/abs/repo" not in d.question
    resumed = [a for a in ctx.app.store.audit_log() if a["action"] == "run.resume_from"]
    assert "/abs/repo/.git" in str(resumed[-1]["detail"])


# ------------------------------------------------------------ detected changes


def test_unauthorized_change_pauses_at_gate_and_continues_without_repeat(ctx: Ctx) -> None:
    ctx.scenario({"implementation": dev({CI: "jobs: {}\n", "a.py": "x = 1\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Change CI")
    assert go(orch, rid) == RunStatus.AWAITING_DECISION
    assert (wt(ctx, rid) / CI).read_text() == "jobs: {}\n"  # work preserved
    d = orch.decisions.get(pending_id(ctx, rid))
    assert "jobs: {}" in d.context and [o.id for o in d.options] == ["A", "B", "stop"]
    orch.resolve_decision(d.id, "A", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    assert dev_calls(ctx, rid) == 1  # the implementation was not repeated
    cp = cp_of(ctx, rid)
    assert cp.permission_gate is None and cp.repair_iterations == 0
    assert any(t["from_state"] == "verification" for t in ctx.app.store.transitions(rid))


def test_undo_option_reverts_only_the_protected_file(ctx: Ctx) -> None:
    ctx.scenario({"implementation": dev({CI: "jobs: {}\n", "a.py": "x = 1\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Change CI")
    go(orch, rid)
    orch.resolve_decision(pending_id(ctx, rid), "B", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    assert not (wt(ctx, rid) / CI).exists()
    assert (wt(ctx, rid) / "a.py").exists()
    assert (orch.run_dir(rid) / "quarantine" / CI).exists()  # evidence kept


def test_stop_keeps_worktree_and_resume_asks_again(ctx: Ctx) -> None:
    ctx.scenario({"implementation": dev({CI: "jobs: {}\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Change CI")
    go(orch, rid)
    orch.resolve_decision(pending_id(ctx, rid), "stop", actor="owner")
    assert go(orch, rid) == RunStatus.BLOCKED
    assert (wt(ctx, rid) / CI).exists()
    orch.resume_from(rid, "implementation", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_DECISION
    assert dev_calls(ctx, rid) == 1


def test_hard_violations_still_block(ctx: Ctx) -> None:
    ctx.scenario({"implementation": dev({".env": "KEY=1\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add key")
    assert go(orch, rid) == RunStatus.BLOCKED
    assert "credential file .env" in ctx.app.store.get_run(rid)["error"]
    with pytest.raises(ValidationError, match="prohibited"):
        pg.grant(ctx.app, rid, [".env"], reason="x", actor="owner", channel="cli")


# ------------------------------------------------------------ explicit grants, expiry


def test_task_grant_applies_and_expires(ctx: Ctx) -> None:
    ctx.scenario({"implementation": dev({CI: "jobs: {}\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Change CI")
    tid = ctx.app.store.get_run(rid)["task_id"]
    pg.grant(ctx.app, tid, [CI], reason="CI update", actor="owner", channel="cli")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL  # no gate
    # An expired grant no longer authorizes anything.
    expired = pperm.make_grant(CI, reason="r", scope="run:x", by="o", channel="cli", ttl_hours=-1)
    assert not pperm.is_active(expired) and pperm.active_paths([expired]) == set()
    rows = pg.listing(ctx.app, tid)
    assert rows[0]["active"] and rows[0]["scope"] == f"task:{tid}"
    assert pg.revoke(ctx.app, tid, [CI], actor="owner", channel="cli") == 1


def test_run_grant_via_cli_service_before_execution(ctx: Ctx) -> None:
    ctx.scenario({"implementation": dev({CI: "jobs: {}\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Change CI")
    pg.grant(ctx.app, rid, [CI], reason="CI update", actor="owner", channel="cli")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL


# ------------------------------------------------------------ legacy recovery, Telegram


def test_legacy_block_recovers_into_gate_keeping_work_and_decisions(ctx: Ctx) -> None:
    ctx.scenario({"plan": plan(decision=True), "implementation": dev({CI: "jobs: {}\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Protect keys")
    go(orch, rid)
    orch.resolve_decision(pending_id(ctx, rid), "B", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_DECISION  # the new permission gate
    # Simulate a run blocked by the old behaviour (no gate, terminal block).
    cp = cp_of(ctx, rid)
    orch.decisions.cancel_for_run(rid)
    cp.permission_gate, cp.pending_decision_id = None, None
    cp.state = "implementation"
    ctx.app.store.update_run(
        rid,
        status=RunStatus.BLOCKED,
        checkpoint=cp,
        error=f"policy violation: developer modified protected path {CI}",
    )
    msg = orch.resume_from(rid, "implementation", actor="owner")
    assert "permission request" in msg
    assert go(orch, rid) == RunStatus.AWAITING_DECISION
    orch.resolve_decision(pending_id(ctx, rid), "A", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    assert dev_calls(ctx, rid) == 1
    assert cp_of(ctx, rid).decisions[0]["option"] == "B"  # earlier decision kept


def test_telegram_grants_need_remote_approval(ctx: Ctx) -> None:
    ctx.scenario({"implementation": dev({CI: "jobs: {}\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Change CI")
    go(orch, rid)
    did = pending_id(ctx, rid)
    enable(ctx)
    out = texts(asyncio.run(core(ctx).handle_callback(1, ME, f"dec:{did}:A:1")))
    assert "Remote approval is disabled" in out and not cp_of(ctx, rid).path_grants
    enable(ctx, allow_remote_approval=True)
    out = texts(asyncio.run(core(ctx).handle_callback(2, ME, f"dec:{did}:A:1")))
    assert "resolved" in out
    assert go(Orchestrator(ctx.app), rid) == RunStatus.AWAITING_APPROVAL
    assert cp_of(ctx, rid).path_grants[0]["path"] == CI
