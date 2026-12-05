"""Run-specific base: build on another branch, and re-cut a run before any work exists."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from projectos.core.orchestrator import Orchestrator
from projectos.exceptions import ConflictError, ValidationError
from projectos.models.run import RunStatus
from tests.conftest import Ctx, git


def feature_branch(ctx: Ctx) -> str:
    git(ctx.repo, "checkout", "-q", "-b", "feature/sched")
    (ctx.repo / "tests").mkdir(exist_ok=True)
    (ctx.repo / "tests" / "test_sched.py").write_text("def test_x():\n    assert True\n")
    git(ctx.repo, "add", "tests")
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "scheduler")
    git(ctx.repo, "checkout", "-q", "main")
    return "feature/sched"


def go(orch: Orchestrator, rid: str) -> RunStatus:
    return asyncio.run(orch.execute(rid))


def test_run_on_another_base_and_approval_names_extra_commits(ctx: Ctx) -> None:
    ref = feature_branch(ctx)
    ctx.scenario({"implementation": [{"status": "success", "write_files": {"a.py": "x = 1\n"}}]})
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Use the scheduler tests")
    orch.rebase_run(rid, ref, actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    cp = ctx.app.store.run_checkpoint(rid)
    assert (Path(str(cp.worktree)) / "tests/test_sched.py").exists()
    assert cp.base_ref == ref and cp.base_commit == git(ctx.repo, "rev-parse", ref).strip()
    d = orch.decisions.get(str(cp.pending_decision_id))
    assert "merging also brings 1 commit" in d.context and "scheduler" in d.context


def test_blocked_run_is_recut_and_resumed_keeping_decisions(ctx: Ctx) -> None:
    ref = feature_branch(ctx)
    ctx.scenario(
        {
            "plan": [
                {
                    "status": "decision_required",
                    "summary": "base?",
                    "decision_requests": [
                        {
                            "question": "Build on feature/sched?",
                            "options": [{"id": "A", "label": "Yes"}, {"id": "B", "label": "No"}],
                        }
                    ],
                },
                {"status": "blocked", "summary": "tests/ missing in this worktree"},
                {"status": "success", "summary": "plan"},
            ],
            "implementation": [{"status": "success", "write_files": {"a.py": "x = 1\n"}}],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Configure pytest")
    go(orch, rid)
    orch.resolve_decision(
        str(ctx.app.store.run_checkpoint(rid).pending_decision_id), "A", actor="owner"
    )
    assert go(orch, rid) == RunStatus.BLOCKED
    before = ctx.app.store.run_checkpoint(rid)
    assert not (Path(str(before.worktree)) / "tests").exists()
    orch.rebase_run(rid, ref, actor="owner")
    orch.resume_from(rid, "plan", actor="owner")
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    after = ctx.app.store.run_checkpoint(rid)
    assert (Path(str(after.worktree)) / "tests/test_sched.py").exists()
    assert after.branch == before.branch  # same branch name, new base
    assert after.decisions[0]["option"] == "A"
    assert any(a["action"] == "run.rebase" for a in ctx.app.store.audit_log())


def test_recut_refused_once_work_exists_or_ref_unknown(ctx: Ctx) -> None:
    ref = feature_branch(ctx)
    ctx.scenario(
        {
            "implementation": [
                {"status": "blocked", "summary": "stuck", "write_files": {"a.py": "1\n"}}
            ],
            "evaluation": [{"status": "blocked", "summary": "stuck"}],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Something")
    assert go(orch, rid) == RunStatus.BLOCKED
    with pytest.raises(ConflictError, match="uncommitted changes"):
        orch.rebase_run(rid, ref, actor="owner")
    with pytest.raises(ValidationError, match="not a commit"):
        orch.rebase_run(rid, "no-such-branch", actor="owner")


def test_resume_after_cleanup_removed_an_empty_worktree_cuts_a_fresh_one(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "implementation": [
                {"status": "blocked", "summary": "needs a capable provider"},
                {"status": "success", "write_files": {"a.py": "x = 1\n"}},
            ],
            "evaluation": [
                {"status": "blocked", "summary": "stop"},
                {"status": "review_approved", "summary": "ok"},
            ],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Thing")
    assert go(orch, rid) == RunStatus.BLOCKED
    cp = ctx.app.store.run_checkpoint(rid)
    git(ctx.repo, "worktree", "remove", "--force", str(cp.worktree))
    # main moved on meanwhile: the fresh branch starts from it
    (ctx.repo / "new.txt").write_text("n\n")
    git(ctx.repo, "add", "new.txt")
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "later")
    msg = orch.resume_from(rid, "implementation", actor="owner")
    assert "held no work" in msg
    assert go(orch, rid) == RunStatus.AWAITING_APPROVAL
    wt = Path(str(ctx.app.store.run_checkpoint(rid).worktree))
    assert (wt / "a.py").exists() and (wt / "new.txt").exists()


def test_resume_after_cleanup_reattaches_a_branch_with_commits(ctx: Ctx) -> None:
    ctx.scenario(
        {
            "implementation": [{"status": "blocked", "summary": "stop"}],
            "evaluation": [{"status": "blocked", "summary": "stop"}],
        }
    )
    orch = Orchestrator(ctx.app)
    rid = orch.create_run("demo", "fast", objective="Thing")
    assert go(orch, rid) == RunStatus.BLOCKED
    cp = ctx.app.store.run_checkpoint(rid)
    wt = Path(str(cp.worktree))
    (wt / "kept.py").write_text("k = 1\n")
    git(wt, "add", "kept.py")
    git(wt, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "work")
    git(ctx.repo, "worktree", "remove", "--force", str(wt))
    msg = orch.resume_from(rid, "implementation", actor="owner")
    assert "committed work kept" in msg and (wt / "kept.py").exists()
    assert ctx.app.store.run_checkpoint(rid).branch == cp.branch


def test_review_of_a_task_reads_its_unmerged_branch_and_diff(ctx: Ctx) -> None:
    from projectos.core.task_manager import TaskManager

    ctx.scenario(
        {
            "implementation": [
                {"status": "success", "write_files": {"greet.py": "def greet():\n    return 1\n"}}
            ],
            "analysis": [{"status": "review_approved", "summary": "looks fine"}],
        }
    )
    orch = Orchestrator(ctx.app)
    tid = TaskManager(ctx.project).create(title="Greeting", acceptance_criteria=["works"]).meta.id
    impl = orch.create_run("demo", "fast", task_id=tid)
    assert go(orch, impl) == RunStatus.AWAITING_APPROVAL  # approved later; not merged
    rev = orch.create_run("demo", "code-review", objective=f"Independent review of {tid}")
    cp = ctx.app.store.run_checkpoint(rev)
    assert cp.review_target and cp.review_target["run_id"] == impl
    assert (Path(str(cp.worktree)) / "greet.py").exists()  # the branch, not main
    assert not (ctx.repo / "greet.py").exists()
    go(orch, rev)
    prompt = next(orch.run_dir(rev).glob("*-analysis.prompt.md")).read_text()
    assert "+def greet():" in prompt and "No diff available" not in prompt


def test_review_of_an_unknown_or_merged_task_reviews_the_base(ctx: Ctx) -> None:
    orch = Orchestrator(ctx.app)
    rev = orch.create_run("demo", "code-review", objective="Independent review of DEMO-999")
    assert ctx.app.store.run_checkpoint(rev).review_target is None
