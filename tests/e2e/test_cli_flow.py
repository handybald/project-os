"""M7: the README demonstration flow, driven entirely through the `pos` CLI."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from projectos.cli import STATE, app
from tests.conftest import make_repo


@pytest.fixture
def pos(env: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("COLUMNS", "200")
    runner = CliRunner()

    def call(*args: str, ok: bool = True) -> str:
        STATE.clear()
        res = runner.invoke(app, list(args), catch_exceptions=False)
        if ok:
            assert res.exit_code == 0, res.output
        return res.output

    return call


def test_readme_demo_flow(pos, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    ws, repo = tmp_path / "ws", make_repo(tmp_path / "demo")
    pos("workspace", "init", str(ws))
    before = sorted(p.name for p in repo.iterdir())
    assert "create" in pos("init", str(repo), "--dry-run", "--id", "demo", "--prefix", "DEM")
    assert sorted(p.name for p in repo.iterdir()) == before
    pos("init", str(repo), "--id", "demo", "--prefix", "DEM")
    assert "create" not in pos("init", str(repo))  # idempotent
    assert "demo" in pos("projects")
    pos("configure", "demo", "--test-cmd", '["python3", "-c", "print(1)"]')
    (repo / ".projectos" / "mock-scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "roles": {
                    "architecture": [
                        {
                            "status": "decision_required",
                            "summary": "choose",
                            "decision_requests": [
                                {
                                    "question": "Which approach?",
                                    "options": [
                                        {"id": "A", "label": "simple"},
                                        {"id": "B", "label": "complex"},
                                    ],
                                }
                            ],
                        },
                        {"status": "success", "summary": "plan"},
                    ]
                }
            }
        )
    )
    assert "Created DEM-001" in pos(
        "task", "create", "demo", "-t", "Demo feature", "-c", "It works", "--ready"
    )
    pos("task", "validate", "DEM-001")
    out = pos("run", "demo", "--task", "DEM-001", "--profile", "strict")
    assert "awaiting_decision" in out
    dec = re.search(r"(DEC-\d+) \(decision\)", out).group(1)  # type: ignore[union-attr]
    out = pos("decide", dec, "--option", "A")
    assert "awaiting_approval" in out
    appr = re.search(r"(DEC-\d+) \(approval\)", out).group(1)  # type: ignore[union-attr]
    assert "completed" in pos("approve", appr)
    tasks = json.loads(pos("tasks", "demo", "--all", "--json"))
    assert tasks[0]["status"] == "done"
    pos("sync")
    assert "Demo feature" in (ws / "Projects" / "demo" / "Dashboard.md").read_text()
    runs = json.loads(pos("runs", "--all", "--json"))
    assert runs[0]["status"] == "completed"
    assert "decision_gate --resolved--> architecture" in pos("logs", runs[0]["id"])
    pos("run", "status", runs[0]["id"])
    assert "unchanged" in pos("migrate", "--dry-run")


def test_errors_have_nonzero_exit(pos, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    pos("workspace", "init", str(tmp_path / "ws"))
    from projectos.cli import STATE as st

    st.clear()
    res = CliRunner().invoke(app, ["task", "show", "ZZZ-001"])
    assert res.exit_code == 3 and "ZZZ" in res.output
    st.clear()
    res = CliRunner().invoke(app, ["decide", "DEC-999", "--option", "A"])
    assert res.exit_code == 3


def test_task_create_attaches_log_file_safely(pos, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    ws, repo = tmp_path / "ws", make_repo(tmp_path / "demo")
    pos("workspace", "init", str(ws))
    pos("init", str(repo), "--id", "demo", "--prefix", "DEM")
    log = tmp_path / "bug.log"
    log.write_text(
        "W/x( 1): at RuntimeInit$MethodAndArgsCaller.run(RuntimeInit.java:580)\n"
        "W/m( 1): Deleting an ApkAssets object '<empty> and /data/app/x.apk'\n"
        "E/[Purchases] - ERROR( 1): message='not allowed'\n"
        "token=ghp_abcdefghijklmnopqrstuvwxyz0123456789\n"
        "Lost connection to device.\n"
    )
    out = pos(
        "task",
        "create",
        "demo",
        "-t",
        "Guest portfolio crash",
        "--type",
        "bug",
        "--objective",
        "App dies on the guest portfolio",
        "--log",
        str(log),
    )
    tid = re.search(r"DEM-\d+", out).group(0)  # type: ignore[union-attr]
    text = next((repo / ".projectos/management/Tasks").glob(f"{tid}/task.md")).read_text()
    assert "'<empty> and /data/app/x.apk'" in text and "Lost connection to device." in text
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in text
