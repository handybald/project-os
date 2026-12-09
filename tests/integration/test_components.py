"""Component-aware verification: working directories, lockfiles, preparation, network and
credential scoping, command safety, newly introduced components, and recovery."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError as PydValidationError

from projectos.config import (
    ComponentSettings,
    ProjectConfig,
    WorkspaceConfig,
    parse_model,
    remote_merge_allowed,
)
from projectos.core import components
from projectos.core.orchestrator import Orchestrator
from projectos.models.run import Checkpoint, RunStatus
from tests.conftest import Ctx, git

PY = "python3"


def set_components(ctx: Ctx, *comps: dict[str, Any]) -> None:
    ctx.configure(components=[ComponentSettings.model_validate(c) for c in comps])


def backend(**over: Any) -> dict[str, Any]:
    return {
        "name": "backend",
        "path": "backend",
        "test": [[PY, "-c", "import os; assert os.path.basename(os.getcwd()) == 'backend'"]],
        **over,
    }


def dev(files: dict[str, str], *more: dict[str, str]) -> list[dict[str, Any]]:
    return [
        {"status": "success", "summary": "implemented", "write_files": f} for f in (files, *more)
    ]


def go(orch: Orchestrator, rid: str) -> RunStatus:
    return asyncio.run(orch.execute(rid))


def cp_of(ctx: Ctx, rid: str) -> Checkpoint:
    return ctx.app.store.run_checkpoint(rid)


def entries(ctx: Ctx, rid: str, component: str | None = None) -> list[dict[str, Any]]:
    return [
        v
        for v in cp_of(ctx, rid).verification
        if component is None or v.get("component") == component
    ]


def calls(ctx: Ctx, rid: str, role: str) -> int:
    return sum(1 for i in ctx.app.store.invocations(rid) if i["role"] == role)


# ------------------------------------------------------------ command safety


@pytest.mark.parametrize(
    "argv",
    [
        ["firebase", "deploy"],
        ["npm", "publish"],
        ["npm", "install"],  # lifecycle scripts not disabled
        ["npm", "ci"],
        ["npx", "something"],
        ["npm", "exec", "pkg"],
        ["bash", "-c", "rm -rf /"],
        ["/bin/sh", "-c", "x"],
        ["curl", "https://example.com"],
        ["git", "push"],
        ["/opt/homebrew/bin/python3.12", "-V"],  # absolute paths: never
        ["../venv/bin/python", "-V"],
        ["venv/bin/bash", "-c", "x"],
        ["python3.12", "-m", "pip", "install", "-r", "requirements.txt"],  # source builds
        [".venv/bin/pip", "install", "requests"],
    ],
)
def test_unsafe_commands_are_refused(argv: list[str]) -> None:
    with pytest.raises(ValueError):
        components.check_command(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["npm", "ci", "--ignore-scripts"],
        ["npm", "install", "--package-lock-only", "--ignore-scripts"],
        ["npm", "run", "lint"],
        ["bash", "-n", "scripts/x.sh"],
        ["flutter", "test"],
        ["python3.12", "-m", "venv", ".venv312"],
        [".venv312/bin/python", "-m", "pip", "install", "--only-binary=:all:", "-r", "r.txt"],
        [".venv/bin/pip", "install", "--only-binary", ":all:", "pytest"],
        [".venv312/bin/python", "-m", "pytest", "-q"],
        ["venv/bin/pytest", "-q"],
        [".venv/bin/python", "-m", "pip", "check"],
    ],
)
def test_safe_commands_are_accepted(argv: list[str]) -> None:
    components.check_command(argv)


def test_pip_source_builds_need_the_explicit_component_opt_in() -> None:
    components.check_command(
        ["python3", "-m", "pip", "install", "-r", "requirements.txt"],
        allow_lifecycle_scripts=True,
    )


def test_config_with_unsafe_component_command_is_rejected() -> None:
    with pytest.raises(PydValidationError):
        ComponentSettings.model_validate(backend(prepare=[["npm", "install"]]))
    with pytest.raises(PydValidationError):
        ComponentSettings.model_validate(backend(path="../outside"))


def test_npm_template_and_manifest_review(tmp_path: Path) -> None:
    d = tmp_path / "functions"
    d.mkdir()
    (d / "package.json").write_text(
        json.dumps(
            {
                "main": "lib/index.js",
                "scripts": {"lint": "eslint", "build": "tsc", "test": "vitest", "prepare": "x"},
                "dependencies": {"firebase-admin": "^12", "evil": "git+https://e.com/e.git"},
            }
        )
    )
    t = components.npm_template(tmp_path, "functions")
    assert t is not None
    assert t["prepare"] == [["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"]]
    assert t["lint"] == [["npm", "run", "lint"]] and t["test"] == [["npm", "test"]]
    assert t["artifacts"] == ["lib/index.js"] and t["network"] == "prepare"
    ComponentSettings.model_validate(t)
    r = components.review_manifest(d)
    assert r["lifecycle_scripts"] == ["prepare"]
    assert r["non_registry"] == ["evil@git+https://e.com/e.git"]


# ------------------------------------------------------------ multiple components


def test_components_run_in_their_directory_only_when_affected(ctx: Ctx) -> None:
    set_components(ctx, backend())
    ctx.scenario({"implementation": dev({"backend/app.py": "x = 1\n", "a.py": "y = 2\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Change backend")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    e = entries(ctx, rid, "backend")
    assert [(x["phase"], x["exit_code"], x["cwd"]) for x in e] == [("test", 0, "backend")]
    # Unrelated change: the component is not run (and not claimed as verified).
    ctx.scenario({"implementation": dev({"b.py": "z = 3\n"})})
    rid2 = orch.create_run("demo", "fast", objective="Unrelated")
    go(orch, rid2)
    assert entries(ctx, rid2, "backend") == []


def test_component_failure_goes_back_to_developer_with_its_errors(ctx: Ctx) -> None:
    check = [PY, "-c", "import app; assert app.x == 2, 'backend value wrong'"]
    set_components(ctx, backend(test=[check]))
    ctx.scenario(
        {"implementation": dev({"backend/app.py": "x = 1\n"}, {"backend/app.py": "x = 2\n"})}
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Backend value")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    assert calls(ctx, rid, "developer") == 2
    first = next(x for x in entries(ctx, rid, "backend") if x["exit_code"] != 0)
    assert "backend value wrong" in first["output_tail"]
    prompts = sorted(Path(orch.run_dir(rid)).glob("*-implementation.prompt.md"))
    assert "backend value wrong" in prompts[-1].read_text()


# ------------------------------------------------------------ lockfiles, network, credentials


def test_missing_lockfile_is_generated_kept_and_committed(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FIREBASE_TOKEN", "should-not-leak")
    set_components(
        ctx,
        backend(
            network="prepare",
            lock={
                "manifest": "pyproject.toml",
                "lockfile": "app.lock",
                "command": [PY, "-c", "open('app.lock', 'w').write('locked\\n')"],
            },
            prepare=[[PY, "-c", "import os; assert 'npm_config_offline' not in os.environ"]],
            test=[
                [
                    PY,
                    "-c",
                    "import os; assert os.environ['npm_config_offline'] == 'true'; "
                    "assert 'FIREBASE_TOKEN' not in os.environ; "
                    "assert open('app.lock').read() == 'locked\\n'",
                ]
            ],
        ),
    )
    ctx.scenario({"implementation": dev({"backend/pyproject.toml": "[project]\nname='b'\n"})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="New backend")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    e = entries(ctx, rid, "backend")
    phases = [(x.get("phase"), x["exit_code"], x.get("network")) for x in e]
    assert phases == [("lock", 0, True), ("prepare", 0, True), ("test", 0, False)]
    assert e[0]["reason"] == "lockfile missing"
    cp = cp_of(ctx, rid)
    wt = Path(str(cp.worktree))
    assert (wt / "backend/app.lock").read_text() == "locked\n"  # not restored away
    committed = git(wt, "show", "--name-only", "--format=", "HEAD").split()
    assert "backend/app.lock" in committed  # part of the implementation diff
    # No regeneration while the manifest is unchanged since the lock was generated.
    assert "backend" in cp.lock_hashes


def test_non_registry_dependencies_need_human_review(ctx: Ctx) -> None:
    set_components(ctx, backend(path="web", name="web", test=[[PY, "-c", "pass"]]))
    pkg = json.dumps({"dependencies": {"x": "github:someone/x"}})
    ctx.scenario({"implementation": dev({"web/package.json": pkg})})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Web deps")
    assert go(orch, rid) == RunStatus.BLOCKED
    err = ctx.app.store.get_run(rid)["error"]
    assert "verification incomplete" in err and "x@github:someone/x" in err


def test_missing_required_artifact_fails(ctx: Ctx) -> None:
    set_components(ctx, backend(artifacts=["dist/out.js"], test=[[PY, "-c", "pass"]]))
    ctx.scenario({"implementation": dev({"backend/app.py": "x = 1\n"})})
    ctx.set_execution(max_repair_iterations=0)
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Build output")
    go(orch, rid)
    art = [x for x in entries(ctx, rid, "backend") if x.get("phase") == "artifact"]
    assert art and art[0]["exit_code"] == 1 and "dist/out.js" in art[0]["command"]


# ------------------------------------------------------------ newly introduced components


def proposal(test: list[list[str]]) -> dict[str, Any]:
    return {
        "status": "success",
        "summary": "plan",
        "verification_components": [
            {
                "name": "svc",
                "path": "svc",
                "network": "none",
                "prepare": [],
                "lint": [],
                "typecheck": [],
                "test": test,
            }
        ],
    }


def test_new_component_is_authorized_then_verified(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "plan": [proposal([[PY, "-c", "import m"]])],
            "implementation": dev({"svc/pyproject.toml": "[project]\n", "svc/m.py": "v = 1\n"}),
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add svc")
    assert go(orch, rid) == RunStatus.AWAITING_DECISION
    d = orch.decisions.get(str(cp_of(ctx, rid).pending_decision_id))
    assert "svc/" in d.question and "test: python3 -c import m" in d.context
    assert entries(ctx, rid, "svc") == []  # nothing ran before authorization
    orch.resolve_decision(d.id, "A", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    assert [x["exit_code"] for x in entries(ctx, rid, "svc")] == [0]
    cfg = parse_model(ProjectConfig, ctx.repo / ".projectos/config.yaml")
    assert [c.name for c in cfg.verification.components] == ["svc"]
    assert calls(ctx, rid, "developer") == 1


def test_unsafe_proposal_and_underivable_component_are_incomplete(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "plan": [proposal([["curl", "https://x"]])],
            "implementation": dev({"svc/pyproject.toml": "[project]\n"}),
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add svc")
    assert go(orch, rid) == RunStatus.BLOCKED
    err = ctx.app.store.get_run(rid)["error"]
    assert "verification incomplete" in err and "rejected" in err
    assert "'curl' is not an allowed component executable" in err  # the reason, not a help URL
    assert "pos components add demo" in err
    assert any(v.get("incomplete") for v in cp_of(ctx, rid).verification)


def test_rejected_proposal_falls_back_to_package_scripts(ctx: Ctx) -> None:
    pkg = json.dumps({"scripts": {"typecheck": "tsc --noEmit", "test": "node --test"}})
    ctx.scenario(
        {
            "plan": [proposal([["npm", "exec", "tsc"]])],
            "implementation": dev({"svc/package.json": pkg}),
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add svc")
    assert go(orch, rid) == RunStatus.AWAITING_DECISION
    d = orch.decisions.get(str(cp_of(ctx, rid).pending_decision_id))
    assert "npm run typecheck" in d.context
    assert "proposed checks were rejected (npm exec runs downloaded packages" in d.context


# ------------------------------------------------------------ recovery


def test_recovery_reruns_verification_without_replanning(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "plan": [
                {
                    "status": "decision_required",
                    "summary": "choose",
                    "decision_requests": [
                        {
                            "question": "Q?",
                            "options": [{"id": "A", "label": "a"}, {"id": "B", "label": "b"}],
                        }
                    ],
                },
                {"status": "success", "summary": "plan"},
            ],
            "implementation": dev({"backend/app.py": "x = 1\n"}),
            "evaluation": [
                {"status": "blocked", "summary": "backend never verified"},
                {"status": "review_approved", "summary": "ok"},
            ],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Backend")
    go(orch, rid)
    orch.resolve_decision(str(cp_of(ctx, rid).pending_decision_id), "B", actor="owner")
    assert go(orch, rid) == RunStatus.BLOCKED
    before = cp_of(ctx, rid)
    set_components(ctx, backend())  # the human configures the missing checks
    orch.resume_from(rid, "verification", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    after = cp_of(ctx, rid)
    assert (after.worktree, after.branch) == (before.worktree, before.branch)
    assert after.decisions[0]["option"] == "B"
    assert calls(ctx, rid, "developer") == 1
    assert calls(ctx, rid, "manager") == 2 + 2  # 2 plans (decision), 2 evaluations; no replan
    assert [x["exit_code"] for x in entries(ctx, rid, "backend")] == [0]


# ------------------------------------------------------------ remote merge per project


def test_remote_merge_can_be_enabled_per_project() -> None:
    ws = WorkspaceConfig.model_validate(
        {"telegram": {"enabled": True, "allow_remote_approval": True}}
    )
    proj = ProjectConfig.model_validate({"project": {"id": "p", "name": "p", "task_prefix": "PP"}})
    assert not remote_merge_allowed(ws, proj)
    proj.telegram.allow_remote_merge = True
    assert remote_merge_allowed(ws, proj)
    ws.telegram.allow_remote_approval = False
    assert not remote_merge_allowed(ws, proj)  # approval switch still required
