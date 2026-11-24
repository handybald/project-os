from __future__ import annotations

import pytest

from projectos.core.task_manager import TaskManager, find_cycle
from projectos.exceptions import InvalidTransitionError, ValidationError
from projectos.models.task import REQUIRED_SECTIONS, TaskStatus
from projectos.storage.markdown import read_document
from tests.conftest import Ctx


def test_create_writes_valid_markdown(ctx: Ctx) -> None:
    tm = TaskManager(ctx.project)
    t = tm.create(title="Add calendar", acceptance_criteria=["Events load"], status="ready")
    assert t.id == "DEM-001"
    meta, body = read_document(tm.task_path("DEM-001"))
    assert meta["status"] == "ready" and meta["schema_version"] == 1
    for s in REQUIRED_SECTIONS:
        assert f"# {s}" in body
    assert tm.validate(tm.load("DEM-001")) == []
    assert tm.create(title="Second").id == "DEM-002"


def test_ready_requires_acceptance_criteria(ctx: Ctx) -> None:
    with pytest.raises(ValidationError):
        TaskManager(ctx.project).create(title="x", status="ready")


def test_invalid_transitions_rejected(ctx: Ctx) -> None:
    tm = TaskManager(ctx.project)
    tm.create(title="x", acceptance_criteria=["c"], status="ready")
    with pytest.raises(InvalidTransitionError):
        tm.transition("DEM-001", TaskStatus.DONE)
    tm.transition("DEM-001", TaskStatus.IN_PROGRESS)
    tm.transition("DEM-001", TaskStatus.AWAITING_APPROVAL)
    with pytest.raises(InvalidTransitionError, match="verification"):
        tm.transition("DEM-001", TaskStatus.DONE)
    tm.write_artifact("DEM-001", "verification.md", "# evidence\n")
    assert tm.transition("DEM-001", TaskStatus.DONE).meta.status == TaskStatus.DONE
    with pytest.raises(InvalidTransitionError):
        tm.transition("DEM-001", TaskStatus.IN_PROGRESS)


def test_dependencies_must_be_done_before_start(ctx: Ctx) -> None:
    tm = TaskManager(ctx.project)
    tm.create(title="a", acceptance_criteria=["c"], status="ready")
    tm.create(title="b", acceptance_criteria=["c"], status="ready", dependencies=["DEM-001"])
    with pytest.raises(InvalidTransitionError, match="DEM-001"):
        tm.transition("DEM-002", TaskStatus.IN_PROGRESS)


def test_unknown_dependency_and_cycles(ctx: Ctx) -> None:
    tm = TaskManager(ctx.project)
    with pytest.raises(ValidationError, match="unknown dependency"):
        tm.create(title="a", dependencies=["DEM-009"])
    tm.create(title="a")
    tm.create(title="b", dependencies=["DEM-001"])
    t1 = tm.load("DEM-001")
    t1.meta.dependencies = ["DEM-002"]
    tm.save(t1)
    problems = tm.validate(tm.load("DEM-001"))
    assert any("cycle" in p for p in problems)


def test_find_cycle() -> None:
    assert find_cycle({"A": ["B"], "B": ["C"], "C": ["A"]}) == ["A", "B", "C", "A"]
    assert find_cycle({"A": ["B"], "B": []}) is None


def test_invalid_frontmatter_reported(ctx: Ctx) -> None:
    tm = TaskManager(ctx.project)
    tm.create(title="a")
    p = tm.task_path("DEM-001")
    p.write_text(p.read_text().replace("status: backlog", "status: nonsense"))
    with pytest.raises(ValidationError):
        tm.load("DEM-001")


def test_task_id_path_traversal_rejected(ctx: Ctx) -> None:
    with pytest.raises(ValidationError):
        TaskManager(ctx.project).load("../../etc")
