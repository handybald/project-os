from __future__ import annotations

from pathlib import Path

import pytest

from projectos.config import ProjectConfig, parse_model
from projectos.core.policy_engine import classify_project_path
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ConfigError
from projectos.services.project_service import init_project, move_management
from projectos.services.workspace_service import App, ProjectHandle
from tests.conftest import Ctx, git, make_repo


def test_default_layout_is_under_projectos(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    init_project(repo)
    assert (repo / ".projectos/management/Overview.md").exists()
    assert not (repo / "management").exists()
    cfg = parse_model(ProjectConfig, repo / ".projectos/config.yaml")
    assert cfg.project.management_dir == ".projectos/management"
    # management stays versioned: only runtime/ is ignored
    git(repo, "add", "-A")
    tracked = git(repo, "ls-files")
    assert ".projectos/management/Overview.md" in tracked
    assert ".projectos/config.yaml" in tracked
    (repo / ".projectos/runtime").mkdir()
    (repo / ".projectos/runtime/tasks.lock").write_text("")
    assert git(repo, "status", "--porcelain", "--ignored", ".projectos/runtime").startswith("!!")


@pytest.mark.parametrize(
    "path,kind",
    [
        (".projectos/management/Knowledge/Architecture.md", "knowledge"),
        (".projectos/management/Tasks/X-001/task.md", "engine"),
        (".projectos/management/Decisions/DEC-001.md", "engine"),
        (".projectos/config.yaml", "trusted"),
        (".projectos/workflows/fast.yaml", "trusted"),
        (".projectos/agents/dev.md", "trusted"),
        (".git/config", "git"),
        (".env", "credential"),
        ("android/key.properties", "credential"),
        ("dart_define.example.env", "code"),
        (".env.example", "code"),
        (".github/workflows/ci.yml", "protected"),
        ("lib/main.dart", "code"),
    ],
)
def test_path_classification(path: str, kind: str) -> None:
    assert classify_project_path(path, ".projectos/management") == kind


def test_custom_management_dir_still_supported(
    env: object, workspace: Path, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "legacy")
    init_project(repo, project_id="legacy", prefix="LEG", management_dir="management")
    assert (repo / "management/Overview.md").exists()
    cfg = parse_model(ProjectConfig, repo / ".projectos/config.yaml")
    app = App(workspace=workspace)
    app.register(ProjectHandle("legacy", repo, cfg))
    t = TaskManager(app.project("legacy")).create(title="x")
    assert (repo / "management/Tasks" / t.id / "task.md").exists()
    assert classify_project_path("management/Tasks/LEG-001/task.md", "management") == "engine"
    assert classify_project_path("management/Knowledge/A.md", "management") == "knowledge"
    app.store.close()


def test_move_management_preserves_content_and_references(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    init_project(repo, project_id="r", prefix="RR", management_dir="management")
    (repo / "management/Knowledge/Architecture.md").write_text("# custom knowledge\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "mgmt")
    (repo / "management/Reports/untracked-note.md").write_text("draft\n")
    cfg_before = (repo / ".projectos/config.yaml").read_text()
    assert "# Commands are argv arrays" in cfg_before
    plan = move_management(repo, dry_run=True)
    assert any("git mv" in a for a in plan) and (repo / "management").exists()
    move_management(repo)
    assert not (repo / "management").exists()
    new = repo / ".projectos/management"
    assert (new / "Knowledge/Architecture.md").read_text() == "# custom knowledge\n"
    assert (new / "Reports/untracked-note.md").read_text() == "draft\n"
    cfg_after = (repo / ".projectos/config.yaml").read_text()
    assert "management_dir: .projectos/management" in cfg_after
    assert "# Commands are argv arrays" in cfg_after  # comments preserved
    agents = (repo / "AGENTS.md").read_text()
    assert ".projectos/management/Constitution.md" in agents
    assert "`management/" not in agents
    assert "R  management/Overview.md -> .projectos/management/Overview.md" in git(
        repo, "status", "--short"
    )
    with pytest.raises(ConfigError):
        init_project(repo, management_dir="management")  # explicit mismatch refused


def test_move_refuses_to_merge_into_existing(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    init_project(repo, management_dir="management")
    (repo / ".projectos/management").mkdir(parents=True)
    (repo / ".projectos/management/x.md").write_text("x")
    with pytest.raises(ConfigError, match="not empty"):
        move_management(repo)


def test_agents_cannot_write_engine_records(ctx: Ctx) -> None:
    import asyncio

    from projectos.core.orchestrator import Orchestrator

    mg = ctx.project.config.project.management_dir
    ctx.scenario(
        {
            "implementation": [
                {
                    "status": "success",
                    "summary": "sneaky",
                    "write_files": {f"{mg}/Tasks/DEM-001/task.md": "x"},
                }
            ]
        }
    )
    orch = Orchestrator(ctx.app)
    tid = TaskManager(ctx.project).create(title="t", acceptance_criteria=["c"], status="ready").id
    rid = orch.create_run("demo", "fast", task_id=tid)
    asyncio.run(orch.execute(rid))
    cp = ctx.app.store.run_checkpoint(rid)
    # The write is reverted (kept as evidence), never committed to the run branch.
    assert cp.last_results["implementation"]["quarantined"]
    assert not (Path(cp.worktree or "") / mg / "Tasks" / "DEM-001" / "task.md").exists()
