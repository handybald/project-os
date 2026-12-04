"""Regressions for issues observed in real Walletify runs (RUN-0002..0004)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
import yaml

from projectos.core.orchestrator import Orchestrator, digest_output
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ConflictError, NotFoundError
from projectos.models.run import RunStatus
from projectos.models.task import TaskStatus
from tests.conftest import Ctx, git

GOOD = "def greet():\n    return 'hello'\n"
PASS = [sys.executable, "-c", "import greet; assert greet.greet() == 'hello'"]


def go(orch: Orchestrator, rid: str) -> RunStatus:
    return asyncio.run(orch.execute(rid))


def test_objective_that_is_a_task_id_resolves_to_the_task(ctx: Ctx) -> None:
    tm = TaskManager(ctx.project)
    tid = tm.create(title="Rewrite README").id
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective=" dem-1 ")
    assert ctx.app.store.get_run(rid)["task_id"] == tid
    assert len(tm.all()) == 1  # no duplicate task
    with pytest.raises(ConflictError, match="already has an active run"):
        orch.create_run("demo", "fast", objective=tid)


@pytest.mark.parametrize("ref", ["TASK-004", "DEM-099", "WAL-004"])
def test_unknown_task_like_objective_rejected_before_anything(ctx: Ctx, ref: str) -> None:
    orch = Orchestrator(ctx.app)
    with pytest.raises(NotFoundError, match="looks like a task id"):
        orch.create_run("demo", "fast", objective=ref)
    assert TaskManager(ctx.project).all() == []
    assert ctx.app.store.list_runs() == []


def test_paused_run_blocks_duplicate_with_resume_hint(ctx: Ctx) -> None:
    tid = TaskManager(ctx.project).create(title="x").id
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", task_id=tid)
    orch.request_pause(rid)
    with pytest.raises(ConflictError, match=f"pos resume {rid}"):
        orch.create_run("demo", "fast", task_id=tid)


def test_docs_only_change_skips_verification_and_is_not_reported_passed(ctx: Ctx) -> None:
    ctx.configure(test_commands=[[sys.executable, "-c", "raise SystemExit(1)"]])
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "docs",
                    "write_files": {"README.md": "# New readme\n"},
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Rewrite the README")
    status = go(orch, rid)
    assert status == RunStatus.AWAITING_APPROVAL, ctx.app.store.get_run(rid)["error"]
    cp = ctx.app.store.run_checkpoint(rid)
    assert cp.unverified and any(
        "documentation-only" in (v.get("skipped") or "") for v in cp.verification
    )
    d = next(x for x in orch.decisions.pending() if x.run_id == rid)
    assert "SKIPPED" in d.context and d.recommendation is None


def test_code_change_still_runs_mandatory_verification(ctx: Ctx) -> None:
    ctx.configure(test_commands=[PASS])
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "code",
                    "write_files": {"greet.py": GOOD, "README.md": "x\n"},
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet")
    go(orch, rid)
    cp = ctx.app.store.run_checkpoint(rid)
    assert any(v.get("exit_code") == 0 for v in cp.verification)
    assert not cp.unverified


def test_verification_side_effects_restored(ctx: Ctx) -> None:
    # A "tool" that rewrites a tracked lockfile and creates an untracked file.
    tool = (
        "import pathlib; pathlib.Path('app.py').write_text('changed by tool\\n');"
        "pathlib.Path('generated.txt').write_text('x')"
    )
    ctx.configure(test_commands=[[sys.executable, "-c", tool], PASS])
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "summary": "code", "write_files": {"greet.py": GOOD}}
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet")
    go(orch, rid)
    cp = ctx.app.store.run_checkpoint(rid)
    wt = Path(cp.worktree or "")
    assert (wt / "app.py").read_text() == "print('hi')\n"
    assert not (wt / "generated.txt").exists()
    from projectos.services import integration_service as integ

    assert integ.changes(ctx.app, rid).files == ["greet.py"]
    assert any(v.get("restored") for v in cp.verification)


def test_digest_keeps_errors_hidden_behind_long_info_output() -> None:
    lines = ["  error • Target of URI doesn't exist: 'firebase_options.dart' • lib/main.dart:18"]
    lines += [f"   info • deprecated thing {i}" for i in range(300)]
    out = digest_output("\n".join(lines))
    assert "firebase_options.dart" in out and len(out) <= 3000


def test_digest_keeps_flutter_assertion_message_test_name_and_frame() -> None:
    raw = "\n".join(
        ["INFO noise"] * 50
        + [
            "══╡ EXCEPTION CAUGHT BY FLUTTER TEST FRAMEWORK ╞════",
            "The following assertion was thrown running a test:",
            "pumpAndSettle timed out",
            "",
            "When the exception was thrown, this was the stack:",
            "#0      WidgetTester.pumpAndSettle "
            "(package:flutter_test/src/widget_tester.dart:717:11)",
            "#2      main.<anonymous closure> (file:///wt/test/guest_upgrade_flow_test.dart:58:9)",
            "00:03 +1 -1: /wt/test/guest_upgrade_flow_test.dart: Register guest upgrade: merge [E]",
            "  Test failed. See exception logs above.",
        ]
        + ["00:14 +3 -6: /wt/test/x_test.dart: shows failure banner"]
        + ["00:30 +342 -6: Some tests failed."]
    )
    out = digest_output(raw)
    assert "pumpAndSettle timed out" in out
    assert "guest_upgrade_flow_test.dart:58" in out
    assert "Register guest upgrade: merge [E]" in out
    diag = out.split("[last lines]")[0]
    assert "widget_tester.dart" not in diag  # framework frames are noise
    assert "shows failure banner" not in diag  # a passing test


def test_corrective_developer_gets_failure_details_and_state(ctx: Ctx) -> None:
    ctx.configure(test_commands=[PASS])
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "first try",
                    "write_files": {"greet.py": "def greet():\n    return 'no'\n"},
                },
                {"status": "success", "summary": "fixed", "write_files": {"greet.py": GOOD}},
            ],
            "evaluation": [
                {"status": "review_rejected", "summary": "fix it", "details": "Return hello"},
                {"status": "review_approved", "summary": "ok"},
            ],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    second = sorted(ctx.app.paths.runs_dir.joinpath(rid).glob("*implementation.prompt.md"))[1]
    text = second.read_text()
    assert "AssertionError" in text  # actual failure output, not just a tail of noise
    assert "Your previous attempt" in text and "first try" in text
    assert "greet.py" in text.split("Current worktree state")[1][:200]  # current worktree state


def test_rate_limit_uses_configured_fallback_once(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    from projectos.adapters import mock as mock_mod
    from projectos.models.result import ResultStatus

    original = mock_mod.MockAdapter.invoke
    calls: list[str] = []

    async def limited(self, req, cancel=None):  # type: ignore[no-untyped-def]
        calls.append(req.invocation_key)
        if len(calls) == 1:
            from projectos.adapters.base import AgentResponse, harness_result

            return AgentResponse(harness_result(ResultStatus.RATE_LIMITED, "5-hour limit"))
        return await original(self, req, cancel)

    monkeypatch.setattr(mock_mod.MockAdapter, "invoke", limited)
    ws = ctx.app.workspace_root / "workspace.yaml"
    data = yaml.safe_load(ws.read_text())
    data["agents"]["manager"] = {"provider": "mock", "fallback": "mock"}
    ws.write_text(yaml.safe_dump(data))
    ctx.refresh()
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Do it")
    # fallback == provider is not a fallback → pauses with an actionable message
    assert go(orch, rid) == RunStatus.PAUSED
    err = ctx.app.store.get_run(rid)["error"]
    assert "5-hour limit" in err and "--fallback" in err and "pos resume" in err


def test_block_reason_is_specific(ctx: Ctx) -> None:
    # Developer reports blocked → the Manager evaluates (fast profile) and gives up.
    ctx.scenario(
        {
            "implementation": [{"status": "blocked", "summary": "needs Flutter 3.44"}],
            "evaluation": [{"status": "failure", "summary": "environment needs a human"}],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Do it")
    assert go(orch, rid) == RunStatus.BLOCKED
    tr = [(t["from_state"], t["outcome"]) for t in ctx.app.store.transitions(rid)]
    assert ("implementation", "blocked") in tr and ("evaluation", "failure") in tr
    err = ctx.app.store.get_run(rid)["error"]
    assert "evaluation (manager via mock) → failure: environment needs a human" in err
    assert "pos run demo --task" in err


def test_agent_decision_options_get_short_ids(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "plan": [
                {
                    "status": "decision_required",
                    "summary": "?",
                    "decision_requests": [
                        {
                            "question": "Q?",
                            "options": [
                                {"id": "provide-objective-now", "label": "Provide"},
                                {"id": "duplicate-of-wal-004", "label": "Duplicate"},
                            ],
                        }
                    ],
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Do it")
    go(orch, rid)
    d = next(x for x in orch.decisions.pending() if x.run_id == rid)
    assert [o.id for o in d.options] == ["A", "B", "stop"]
    assert "[provide-objective-now]" in d.options[0].label
    orch.resolve_decision(d.id, "stop", actor="t")
    go(orch, rid)
    assert "stopped at decision_gate by human decision" in ctx.app.store.get_run(rid)["error"]


def test_worktree_files_must_be_gitignored(ctx: Ctx) -> None:
    (ctx.repo / ".gitignore").write_text("local_config.py\n")
    git(ctx.repo, "add", ".gitignore")
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "ignore")
    stub = ctx.repo / ".projectos" / "env" / "local_config.py"
    stub.parent.mkdir(parents=True)
    stub.write_text("DUMMY = True\n")
    cfg = ctx.repo / ".projectos" / "config.yaml"
    data = yaml.safe_load(cfg.read_text())
    data["git"]["worktree_files"] = {"local_config.py": ".projectos/env/local_config.py"}
    cfg.write_text(yaml.safe_dump(data))
    ctx.refresh()
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "summary": "x", "write_files": {"greet.py": GOOD}}
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet")
    go(orch, rid)
    wt = Path(ctx.app.store.run_checkpoint(rid).worktree or "")
    assert (wt / "local_config.py").read_text() == "DUMMY = True\n"
    assert "local_config.py" not in git(wt, "status", "--short")
    # a tracked (non-ignored) target is refused
    data["git"]["worktree_files"] = {"app.py": ".projectos/env/local_config.py"}
    cfg.write_text(yaml.safe_dump(data))
    ctx.refresh()
    rid2 = orch.create_run("demo", "fast", objective="Add greet again")
    assert go(orch, rid2) == RunStatus.BLOCKED
    assert "not gitignored" in ctx.app.store.get_run(rid2)["error"]
    assert (
        TaskManager(ctx.project).load(ctx.app.store.get_run(rid2)["task_id"]).meta.status
        == TaskStatus.BLOCKED
    )


def test_preexisting_failure_does_not_block_but_new_failure_does(ctx: Ctx) -> None:
    # lint fails on the base commit already (app.py contains 'legacy'); flags new 'TODO' lines.
    (ctx.repo / "app.py").write_text("print('hi')  # legacy\n")
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qam", "legacy")
    lint = (
        "import pathlib,sys\nbad=[f'error: {p.name}:1 '+l for p in sorted(pathlib.Path('.')"
        ".glob('*.py')) for l in p.read_text().splitlines() if 'legacy' in l or 'TODO' in l]"
        "\nprint('\\n'.join(bad)); sys.exit(1 if bad else 0)"
    )
    ctx.configure(lint_commands=[[sys.executable, "-c", lint]])
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "summary": "ok", "write_files": {"greet.py": GOOD}}
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL, ctx.app.store.get_run(rid)["error"]
    cp = ctx.app.store.run_checkpoint(rid)
    entry = next(v for v in cp.verification if v.get("command", "").startswith(sys.executable))
    assert entry["exit_code"] == 1 and "pre-existing" in entry["preexisting"]
    d = next(x for x in orch.decisions.pending() if x.run_id == rid)
    assert "Pre-existing failures" in d.context
    # a new diagnostic introduced by the change is a real failure
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "ok",
                    "write_files": {"greet.py": GOOD + "# TODO\n"},
                }
            ],
            "evaluation": [{"status": "review_approved", "summary": "fine"}],
        }
    )
    rid2 = orch.create_run("demo", "fast", objective="Add greet with todo")
    go(orch, rid2)
    tr = ctx.app.store.transitions(rid2)
    assert not any(t["outcome"] == "review_approved" for t in tr)  # engine refused approval


def test_digest_puts_the_failing_test_before_noisy_app_error_logs() -> None:
    noise = [
        f"01:23:33.{i:03d} Walletify ❌ ERROR [App] Onboarding completion failed: StateError"
        for i in range(120)
    ]
    passing = [f"09:31 +{i}: /w/test/a_test.dart: case {i}" for i in range(200)]
    failure = [
        "09:31 +294: /w/test/tx_test.dart: addTransaction inserts to storage and syncs",
        "01:23:44.976 Walletify ❌ ERROR [TransactionController] Failed to add transaction",
        "  └─ Error: type 'Null' is not a subtype of type 'SamplePortfolioController'",
        "#1      TransactionController.addTransaction (package:app/controllers/tx.dart:357:12)",
        "#3      Declarer.test.<fn> (package:test_api/src/backend/declarer.dart:253:15)",
        "<asynchronous suspension>",
        "",
        "09:31 +294 -1: /w/test/tx_test.dart: addTransaction inserts to storage and syncs [E]",
        "  No matching calls (actually, no calls at all).",
        "  test/tx_test.dart 107:13  main.<fn>.<fn>",
        "09:31 +295 -1: /w/test/tx_test.dart: next case",
    ]
    tail = [
        "09:34 +365 -1: Some tests failed.",
        "",
        "Failing tests:",
        "  /w/test/tx_test.dart: addTransaction inserts to storage and syncs",
        "The following plugins do not support Swift Package Manager for ios:",
    ]
    out = digest_output("\n".join(noise + passing + failure + tail))
    first = out.split("[diagnostic lines]")[0]
    assert first.startswith("[failing tests]")
    assert "type 'Null' is not a subtype" in first and "No matching calls" in first
    assert "tx_test.dart 107:13" in first and "declarer.dart" not in first
    assert "Failing tests:" in first and "Swift Package Manager" not in first
    assert len(out) <= 4000
