from __future__ import annotations

from importlib import resources
from pathlib import Path

from projectos.services import templating
from projectos.services.project_service import discover, init_project
from projectos.services.workspace_service import init_workspace
from tests.conftest import make_repo


def snapshot(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): p.read_text(errors="replace")
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.parts
    }


def test_templates_are_packaged() -> None:
    root = resources.files("projectos.resources")
    assert root.joinpath("templates", "project", ".projectos", "config.yaml.j2").is_file()
    assert root.joinpath("prompts", "developer.md.j2").is_file()
    assert root.joinpath("workflows", "feature-development.yaml").is_file()


def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    before = snapshot(repo)
    plan = init_project(repo, dry_run=True)
    assert plan.changes()
    assert snapshot(repo) == before


def test_init_is_idempotent_and_preserves_existing(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path / "r",
        {
            "README.md": "mine\n",
            "AGENTS.md": "my rules\n",
            "CLAUDE.md": "custom claude\n",
            ".projectos/management/Roadmap.md": "existing roadmap\n",
        },
    )
    plan = init_project(repo, project_id="r", prefix="RR")
    actions = {f.path: f.action for f in plan.files}
    assert actions["AGENTS.md"] == "skip"
    assert actions["CLAUDE.md"] == "preserve"
    assert actions[".projectos/management/Roadmap.md"] == "preserve"
    assert (repo / "AGENTS.md").read_text() == "my rules\n"
    assert (repo / "CLAUDE.md").read_text() == "custom claude\n"
    assert (repo / ".projectos/management/Roadmap.md").read_text() == "existing roadmap\n"
    assert (repo / ".projectos/config.yaml").exists()
    first = snapshot(repo)
    plan2 = init_project(repo)
    assert not plan2.changes()
    assert snapshot(repo) == first


def test_agents_md_integration_is_marked_and_idempotent(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r", {"AGENTS.md": "my rules\n"})
    init_project(repo, integrate_agents=True)
    text = (repo / "AGENTS.md").read_text()
    assert text.startswith("my rules\n") and templating.BEGIN in text and templating.END in text
    init_project(repo, integrate_agents=True)
    assert (repo / "AGENTS.md").read_text() == text


def test_modified_generated_file_is_conflict_not_overwritten(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    init_project(repo)
    (repo / "CLAUDE.md").write_text("edited by user\n")
    plan = init_project(repo)
    assert [f.path for f in plan.conflicts()] == ["CLAUDE.md"]
    assert (repo / "CLAUDE.md").read_text() == "edited by user\n"


def test_symlinked_target_never_replaced(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    outside = tmp_path / "outside.md"
    outside.write_text("secret\n")
    (repo / "AGENTS.md").symlink_to(outside)
    init_project(repo, integrate_agents=True)
    assert outside.read_text() == "secret\n"


def test_workspace_init_idempotent(env: object, tmp_path: Path) -> None:
    from projectos.paths import RuntimePaths

    paths = RuntimePaths.default()
    ws = tmp_path / "ws"
    init_workspace(paths, ws)
    (ws / "Global/Constitution.md").write_text("custom\n")
    plan = init_workspace(paths, ws)
    assert not plan.changes()
    assert (ws / "Global/Constitution.md").read_text() == "custom\n"


def test_discovery_reads_evidence_without_executing(tmp_path: Path) -> None:
    marker = tmp_path / "executed"
    repo = make_repo(
        tmp_path / "r",
        {
            "pyproject.toml": '[project]\nname="x"\ndependencies=["fastapi"]\n'
            "[tool.pytest.ini_options]\n[tool.ruff]\n",
            "package.json": '{"scripts": {"test": "touch ' + str(marker) + '"}}',
            "src/main.py": "x = 1\n",
        },
    )
    d = discover(repo)
    assert ("Python", 1) in d.languages
    assert "fastapi" in d.frameworks
    kinds = {k for k, _a, _w in d.candidate_commands}
    assert {"test", "lint"} <= kinds
    assert not marker.exists()
