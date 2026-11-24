from __future__ import annotations

from typing import Any

import pytest

from projectos.core.orchestrator import builtin_workflows, load_workflow
from projectos.models.workflow import WorkflowDef


def base() -> dict[str, Any]:
    return {
        "name": "x",
        "initial_state": "a",
        "states": {
            "a": {
                "type": "agent",
                "role": "developer",
                "transitions": {"success": "done", "failure": "blocked"},
            },
            "done": {"type": "terminal", "result": "completed"},
            "blocked": {"type": "terminal", "result": "blocked"},
        },
    }


@pytest.mark.parametrize("name", builtin_workflows())
def test_builtin_workflows_valid(name: str) -> None:
    assert load_workflow(name, None, None).name == name


def test_valid_minimal() -> None:
    WorkflowDef.model_validate(base())


@pytest.mark.parametrize(
    "mutate,msg",
    [
        (lambda d: d["states"]["a"]["transitions"].pop("failure"), "failure"),
        (lambda d: d["states"]["a"]["transitions"].update(success="nowhere"), "undefined"),
        (
            lambda d: d["states"].update(orphan={"type": "terminal", "result": "completed"}),
            "unreachable",
        ),
        (lambda d: d["states"]["a"]["transitions"].update(approved="done"), "unknown outcomes"),
        (lambda d: d["states"]["a"]["transitions"].update(decision_required="done"), "human_gate"),
        (lambda d: d.update(initial_state="zzz"), "initial_state"),
    ],
)
def test_invalid_workflows(mutate: Any, msg: str) -> None:
    d = base()
    mutate(d)
    with pytest.raises(ValueError, match=msg):
        WorkflowDef.model_validate(d)


def test_return_only_in_gates() -> None:
    d = base()
    d["states"]["a"]["transitions"]["success"] = "$return"
    with pytest.raises(ValueError, match="return"):
        WorkflowDef.model_validate(d)
