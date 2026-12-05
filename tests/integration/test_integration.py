"""Integration approval, merge safety, auto-commits, cleanup, and verification safety."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from projectos.core.orchestrator import Orchestrator
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ConflictError, ValidationError
from projectos.models.run import RunStatus
from projectos.models.task import TaskStatus
from projectos.services import integration_service as integ
from tests.conftest import Ctx, git

GOOD = "def greet():\n    return 'hello'\n"


def finished_run(ctx: Ctx, files: dict[str, str] | None = None) -> str:
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "summary": "done", "write_files": files or {"greet.py": GOOD}}
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add greet")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    return rid


def task_of(ctx: Ctx, rid: str):  # type: ignore[no-untyped-def]
    return TaskManager(ctx.project).load(ctx.app.store.get_run(rid)["task_id"])


def test_fast_run_commits_on_run_branch_and_task_is_done(ctx: Ctx) -> None:
    (ctx.repo / "user_wip.txt").write_text("mine\n")
    rid = finished_run(ctx)
    t = task_of(ctx, rid)
    assert t.meta.status == TaskStatus.DONE and t.meta.integration == "pending"
    ch = integ.changes(ctx.app, rid)
    assert ch.files == ["greet.py"] and len(ch.commits) == 1
    wt = Path(ch.worktree or "")
    assert git(wt, "status", "--porcelain").strip() == ""
    assert git(wt, "log", "-1", "--name-only", "--format=").split() == ["greet.py"]
    assert git(ctx.repo, "rev-parse", "HEAD") != git(wt, "rev-parse", "HEAD")
    assert (ctx.repo / "user_wip.txt").read_text() == "mine\n"  # user work untouched


def test_merge_happy_path(ctx: Ctx) -> None:
    rid = finished_run(ctx)
    msg = integ.merge(ctx.app, rid, actor="t")
    assert "merged" in msg and (ctx.repo / "greet.py").read_text() == GOOD
    assert task_of(ctx, rid).meta.integration == "merged"
    assert ctx.app.store.get_run(rid)["status"] == "completed"
    assert integ.changes(ctx.app, rid).merged
    assert any(a["action"] == "git.merge" for a in ctx.app.store.audit_log())


def test_merge_refuses_overlapping_local_changes_wrong_branch_and_conflicts(ctx: Ctx) -> None:
    rid = finished_run(ctx, {"app.py": "print('agent change')\n"})
    orch = Orchestrator(ctx.app)
    d = next(x for x in orch.decisions.pending() if x.run_id == rid)
    orch.resolve_decision(d.id, "approve", actor="t")
    asyncio.run(orch.execute(rid))
    (ctx.repo / "app.py").write_text("print('user edit')\n")  # same file the branch changes
    with pytest.raises(ConflictError, match="uncommitted local changes in files this merge"):
        integ.merge(ctx.app, rid, actor="t")
    assert (ctx.repo / "app.py").read_text() == "print('user edit')\n"
    git(ctx.repo, "checkout", "-q", "--", "app.py")
    git(ctx.repo, "checkout", "-q", "-b", "other")
    with pytest.raises(ConflictError, match="not 'main'"):
        integ.merge(ctx.app, rid, actor="t")
    git(ctx.repo, "checkout", "-q", "main")
    (ctx.repo / "app.py").write_text("print('conflicting commit')\n")
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qam", "conflict")
    head = git(ctx.repo, "rev-parse", "HEAD")
    with pytest.raises(ConflictError, match="would conflict"):
        integ.merge(ctx.app, rid, actor="t")
    assert git(ctx.repo, "rev-parse", "HEAD") == head  # nothing merged, tree untouched
    assert git(ctx.repo, "status", "--porcelain", "--untracked-files=no").strip() == ""


def test_mode_only_local_change_is_named_and_commit_then_merge_keeps_it(ctx: Ctx) -> None:
    import os
    import stat

    rid = finished_run(ctx, {"app.py": "print('agent change')\n"})
    app_py = ctx.repo / "app.py"
    os.chmod(app_py, 0o755)  # the user made the script executable; content untouched
    with pytest.raises(ConflictError) as exc:
        integ.merge(ctx.app, rid, actor="t")
    msg = str(exc.value)
    assert "app.py (only the executable bit; content unchanged)" in msg
    assert f"pos merge {rid}" in msg and "commit -m" in msg
    # Following the advice: commit the bit, then merge; both changes survive.
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qam", "exec bit")
    assert "merged" in integ.merge(ctx.app, rid, actor="t")
    assert app_py.read_text() == "print('agent change')\n"
    assert app_py.stat().st_mode & stat.S_IXUSR


def test_merge_keeps_unrelated_local_edits(ctx: Ctx) -> None:
    rid = finished_run(ctx)
    (ctx.repo / "README.md").write_text("user is editing\n")  # unrelated tracked file
    msg = integ.merge(ctx.app, rid, actor="t")
    assert "merged" in msg and "README.md" in msg
    assert (ctx.repo / "README.md").read_text() == "user is editing\n"
    assert (ctx.repo / "greet.py").read_text() == GOOD


def test_merge_refuses_changes_after_verification(ctx: Ctx) -> None:
    rid = finished_run(ctx)
    wt = Path(integ.changes(ctx.app, rid).worktree or "")
    (wt / "greet.py").write_text("tampered\n")
    with pytest.raises(ConflictError, match="changed after verification"):
        integ.merge(ctx.app, rid, actor="t")


def test_reject_returns_task_to_ready_and_keeps_branch(ctx: Ctx) -> None:
    rid = finished_run(ctx)
    integ.reject(ctx.app, rid, actor="t")
    t = task_of(ctx, rid)
    assert t.meta.status == TaskStatus.READY and t.meta.integration == "rejected"
    assert ctx.app.store.get_run(rid)["status"] == "cancelled"
    ch = integ.changes(ctx.app, rid)
    assert git(ctx.repo, "branch", "--list", ch.branch or "").strip()


def test_secret_in_change_blocks_commit(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "x",
                    "write_files": {"cfg.py": "API_KEY = 'sk-abcdefghijklmnopqrstuvwxyz123'\n"},
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Add config")
    assert asyncio.run(orch.execute(rid)) == RunStatus.BLOCKED
    err = ctx.app.store.get_run(rid)["error"]
    assert "possible secret" in err and "sk-abc" not in err


def test_fixture_password_is_listed_and_can_be_accepted_for_those_lines_only(ctx: Ctx) -> None:
    fixture = "def test_login():\n    sign_in(password='ExistingPass123!')\n"
    ctx.scenario({"implementation": [{"status": "success", "write_files": {"t.py": fixture}}]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Login test")
    assert asyncio.run(orch.execute(rid)) == RunStatus.BLOCKED
    err = ctx.app.store.get_run(rid)["error"]
    assert "t.py:2" in err and "ExistingPass" not in err and "--accept-secrets" in err
    with pytest.raises(ValidationError, match="resume from one of"):
        orch.resume_from(rid, "nowhere", accept_secrets=True)
    orch.resume_from(rid, "integration", actor="owner", accept_secrets=True)
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    assert any(a["action"] == "secret_scan.accepted" for a in ctx.app.store.audit_log())


def test_secret_acceptance_does_not_cover_a_new_matching_line(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "write_files": {"t.py": "password = 'FixturePass1234'\n"}}
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Fixture")
    assert asyncio.run(orch.execute(rid)) == RunStatus.BLOCKED
    cp = ctx.app.store.run_checkpoint(rid)
    wt = Path(str(cp.worktree))
    orch.resume_from(rid, "integration", actor="owner", accept_secrets=True)
    (wt / "t.py").write_text("password = 'FixturePass1234'\napi_key = 'ReallyLiveKey9876'\n")
    assert asyncio.run(orch.execute(rid)) == RunStatus.BLOCKED
    assert "t.py:2" in ctx.app.store.get_run(rid)["error"]


def test_removing_key_handling_is_not_a_secret_leak(ctx: Ctx) -> None:
    (ctx.repo / "api_config.dart").write_text(
        "const apiKey = String.fromEnvironment('FINNHUB_API_KEY');\n"
    )
    git(ctx.repo, "add", "-A")
    git(ctx.repo, "commit", "-qm", "client key config")
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "keys moved server-side",
                    "write_files": {"api_config.dart": "// keys live in the backend\n"},
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Remove client keys")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL


def test_cleanup_keeps_active_and_dirty_removes_finished(ctx: Ctx) -> None:
    rid_merged = finished_run(ctx)
    integ.merge(ctx.app, rid_merged, actor="t")
    orch = Orchestrator(ctx.app)
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "summary": "x", "write_files": {"other.py": "x = 1\n"}}
            ]
        }
    )
    rid_waiting = orch.create_run("demo", "fast", objective="Add other")
    asyncio.run(orch.execute(rid_waiting))
    dry = integ.cleanup(ctx.app, apply=False)
    assert any(rid_merged in a and "would remove" in a for a in dry)
    assert any(rid_waiting in a and a.startswith("keep") for a in dry)
    ch = integ.changes(ctx.app, rid_merged)
    assert Path(ch.worktree or "").exists()  # dry run removed nothing
    integ.cleanup(ctx.app, apply=True)
    assert not Path(ch.worktree or "").exists()
    assert not git(ctx.repo, "branch", "--list", ch.branch or "").strip()  # merged → deleted
    assert Path(integ.changes(ctx.app, rid_waiting).worktree or "").exists()


def test_cleanup_never_removes_uncommitted_without_flag(ctx: Ctx) -> None:
    rid = finished_run(ctx)
    integ.reject(ctx.app, rid, actor="t")
    wt = Path(integ.changes(ctx.app, rid).worktree or "")
    (wt / "scratch.py").write_text("unsaved\n")
    integ.cleanup(ctx.app, apply=True)
    assert wt.exists()
    integ.cleanup(ctx.app, apply=True, include_uncommitted=True)
    assert not wt.exists()


def test_restore_keeps_intentional_change_to_tool_touched_file(ctx: Ctx) -> None:
    # Developer intentionally edits app.py; the "tool" rewrites app.py and a lockfile.
    tool = (
        "import pathlib; pathlib.Path('app.py').write_text('tool output\\n');"
        "pathlib.Path('README.md').write_text('regenerated\\n')"
    )
    ctx.configure(test_commands=[[sys.executable, "-c", tool]])
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "x",
                    "write_files": {"app.py": "print('intended')\n"},
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Change app")
    asyncio.run(orch.execute(rid))
    wt = Path(integ.changes(ctx.app, rid).worktree or "")
    assert (wt / "app.py").read_text() == "print('intended')\n"
    assert (wt / "README.md").read_text() == "# demo\n"


def test_worsened_preexisting_failure_is_a_regression(ctx: Ctx) -> None:
    (ctx.repo / "app.py").write_text("print('hi')  # legacy\n")
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qam", "legacy")
    lint = (
        "import pathlib,sys\nbad=['error: legacy marker' for p in pathlib.Path('.')"
        ".glob('*.py') for l in p.read_text().splitlines() if 'legacy' in l]"
        "\nprint('\\n'.join(bad)); sys.exit(1 if bad else 0)"
    )
    ctx.configure(lint_commands=[[sys.executable, "-c", lint]])
    # same message, but now twice: worse than the base
    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "summary": "x", "write_files": {"more.py": "# legacy\n"}}
            ],
            "evaluation": [{"status": "review_approved", "summary": "fine"}],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="More")
    asyncio.run(orch.execute(rid))
    cp = ctx.app.store.run_checkpoint(rid)
    entry = next(v for v in cp.verification if str(v.get("command", "")).startswith(sys.executable))
    assert "preexisting" not in entry
    assert not any(t["outcome"] == "review_approved" for t in ctx.app.store.transitions(rid))


def test_untouched_init_placeholder_is_replaced_but_edited_file_blocks(ctx: Ctx) -> None:
    rel = ".projectos/management/Knowledge/Architecture.md"
    # As in a repo whose .projectos/ was never committed: the placeholder exists untracked.
    if git(ctx.repo, "ls-files", rel).strip():
        git(ctx.repo, "rm", "-q", "--cached", rel)
        git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "untrack")
    placeholder = (ctx.repo / rel).read_text()
    rid = finished_run(ctx, {rel: placeholder + "\n## Verified\n- documented\n"})
    (ctx.repo / rel).write_text(placeholder + "my own note\n")  # edited by the user
    with pytest.raises(ConflictError, match="uncommitted local changes"):
        integ.merge(ctx.app, rid, actor="t")
    (ctx.repo / rel).write_text(placeholder)  # untouched, exactly as `pos init` wrote it
    msg = integ.merge(ctx.app, rid, actor="t")
    assert "replaced untouched Project OS placeholder" in msg
    assert "## Verified" in (ctx.repo / rel).read_text()
    assert (ctx.app.paths.runs_dir / rid / "replaced-placeholders" / rel).read_text() == placeholder


def test_approved_run_merges_after_its_worktree_was_cleaned_up(ctx: Ctx) -> None:
    rid = finished_run(ctx)
    orch = Orchestrator(ctx.app)
    d = next(x for x in orch.decisions.pending() if x.run_id == rid)
    orch.resolve_decision(d.id, "approve", actor="t")  # e.g. a refused remote merge
    asyncio.run(orch.execute(rid))
    cp = ctx.app.store.run_checkpoint(rid)
    git(ctx.repo, "worktree", "remove", "--force", str(cp.worktree))
    ch = integ.changes(ctx.app, rid)
    assert ch.files == ["greet.py"] and not ch.merged  # still listed from the branch
    assert "merged" in integ.merge(ctx.app, rid, actor="t")
    assert (ctx.repo / "greet.py").read_text() == GOOD


def test_branch_changed_after_cleanup_is_not_merged(ctx: Ctx) -> None:
    rid = finished_run(ctx)
    orch = Orchestrator(ctx.app)
    d = next(x for x in orch.decisions.pending() if x.run_id == rid)
    orch.resolve_decision(d.id, "approve", actor="t")
    asyncio.run(orch.execute(rid))
    cp = ctx.app.store.run_checkpoint(rid)
    wt = Path(str(cp.worktree))
    (wt / "extra.py").write_text("x = 1\n")
    git(wt, "add", "extra.py")
    git(wt, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "unverified")
    git(ctx.repo, "worktree", "remove", "--force", str(wt))
    with pytest.raises(ConflictError, match="not the commit Project OS verified"):
        integ.merge(ctx.app, rid, actor="t")


def commit_on_main(ctx: Ctx, files: dict[str, str], msg: str = "main moved") -> None:
    for rel, text in files.items():
        (ctx.repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (ctx.repo / rel).write_text(text)
    git(ctx.repo, "add", *files)
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", msg)


KDOC = ".projectos/management/Knowledge/Testing.md"


def test_knowledge_doc_conflicts_merge_by_keeping_both_sides(ctx: Ctx) -> None:
    commit_on_main(ctx, {KDOC: "# Testing\n"}, "doc")
    rid = finished_run(ctx, {"greet.py": GOOD, KDOC: "# Testing\n\n## Pytest\nUse pytest.\n"})
    commit_on_main(ctx, {KDOC: "# Testing\n\n## Python 3.12\nBaseline is 3.12.\n"})
    msg = integ.merge(ctx.app, rid, actor="t")
    assert "merged" in msg and "keeping both sides" in msg
    text = (ctx.repo / KDOC).read_text()
    assert "Use pytest." in text and "Baseline is 3.12." in text and "<<<<<<<" not in text


def test_code_conflict_updates_the_branch_and_developer_resolves_only_that(ctx: Ctx) -> None:
    from projectos.services import revision_service

    rid = finished_run(ctx)
    commit_on_main(ctx, {"greet.py": "def greet():\n    return 'hi'\n", "other.py": "y = 2\n"})
    head = git(ctx.repo, "rev-parse", "HEAD")
    with pytest.raises(integ.NeedsSync, match=r"greet\.py.*pos update"):
        integ.merge(ctx.app, rid, actor="t")
    assert git(ctx.repo, "rev-parse", "HEAD") == head  # nothing merged
    resolved = "def greet():\n    return 'hello'  # resolved\n"
    ctx.scenario({"implementation": [{"status": "success", "write_files": {"greet.py": resolved}}]})
    new = revision_service.revise(ctx.app, rid, "", actor="t", sync=True)
    cp = ctx.app.store.run_checkpoint(new)
    assert cp.revision and cp.revision["sync"]["conflicts"] == ["greet.py"]
    assert "conflict markers" in cp.revision["feedback"]
    orch = Orchestrator(ctx.app)
    assert asyncio.run(orch.execute(new)) == RunStatus.AWAITING_APPROVAL
    # Only the task's change is reported against the synced base; main's other.py is not.
    assert integ.changes(ctx.app, new).files == ["greet.py"]
    assert "merged" in integ.merge(ctx.app, new, actor="t")
    assert (ctx.repo / "greet.py").read_text() == resolved
    assert (ctx.repo / "other.py").exists()


def test_update_without_code_conflicts_reverifies_without_an_agent(ctx: Ctx) -> None:
    from projectos.services import revision_service

    rid = finished_run(ctx)
    commit_on_main(ctx, {"other.py": "y = 2\n"})
    new = revision_service.revise(ctx.app, rid, "", actor="t", sync=True)
    assert ctx.app.store.run_checkpoint(new).state == "verification"
    orch = Orchestrator(ctx.app)
    assert asyncio.run(orch.execute(new)) == RunStatus.AWAITING_APPROVAL
    assert not ctx.app.store.invocations(new)  # no agent call
    assert "merged" in integ.merge(ctx.app, new, actor="t")


def test_review_run_approval_with_merge_has_nothing_to_merge(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "code-review", objective="Independent review of the repo")
    assert asyncio.run(orch.execute(rid)) == RunStatus.AWAITING_APPROVAL
    assert "nothing to merge" in integ.merge(ctx.app, rid, actor="t")
