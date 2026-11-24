from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from projectos.config import ProjectConfig, dump_yaml, parse_model
from projectos.paths import RuntimePaths
from projectos.services.project_service import init_project
from projectos.services.workspace_service import App, ProjectHandle, init_workspace


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def make_repo(path: Path, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    for rel, content in (files or {"README.md": "# demo\n", "app.py": "print('hi')\n"}).items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    git(path, "add", "-A")
    git(path, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "init")
    return path


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RuntimePaths:
    monkeypatch.setenv("POS_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("POS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("POS_WORKSPACE", raising=False)
    return RuntimePaths.default()


@pytest.fixture
def workspace(env: RuntimePaths, tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    init_workspace(env, ws, name="test-ws")
    return ws


class Ctx:
    def __init__(self, app: App, project: ProjectHandle, repo: Path) -> None:
        self.app = app
        self.project = project
        self.repo = repo

    def scenario(self, roles: dict[str, list[dict[str, Any]]]) -> None:
        (self.repo / ".projectos" / "mock-scenario.yaml").write_text(
            yaml.safe_dump({"roles": roles})
        )

    def configure(self, **verification: list[list[str]]) -> None:
        cfg_path = self.repo / ".projectos" / "config.yaml"
        cfg = parse_model(ProjectConfig, cfg_path)
        for k, v in verification.items():
            setattr(cfg.verification, k, v)
        cfg_path.write_text(dump_yaml(cfg))
        self.refresh()

    def set_execution(self, **kw: Any) -> None:
        cfg_path = self.repo / ".projectos" / "config.yaml"
        cfg = parse_model(ProjectConfig, cfg_path)
        for k, v in kw.items():
            setattr(cfg.execution, k, v)
        cfg_path.write_text(dump_yaml(cfg))
        self.refresh()

    def refresh(self) -> None:
        self.app.reload()
        self.project = self.app.project(self.project.id)


@pytest.fixture
def ctx(env: RuntimePaths, workspace: Path, tmp_path: Path) -> Iterator[Ctx]:
    repo = make_repo(tmp_path / "demo")
    init_project(repo, project_id="demo", prefix="DEM")
    app = App(env, workspace)
    cfg = parse_model(ProjectConfig, repo / ".projectos" / "config.yaml")
    handle = ProjectHandle("demo", repo, cfg)
    app.register(handle)
    c = Ctx(app, app.project("demo"), repo)
    yield c
    app.store.close()
