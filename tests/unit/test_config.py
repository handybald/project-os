from __future__ import annotations

from pathlib import Path

import pytest

from projectos.config import (
    ProjectConfig,
    VerificationSettings,
    WorkspaceConfig,
    effective_approval,
    effective_execution,
    parse_model,
    remote_execution_allowed,
)
from projectos.exceptions import ConfigError


def proj(**kw: object) -> ProjectConfig:
    data = {"project": {"id": "fin", "name": "Finance", "task_prefix": "FIN"}}
    data.update(kw)  # type: ignore[arg-type]
    return ProjectConfig.model_validate(data)


def test_defaults_are_safe() -> None:
    ws = WorkspaceConfig()
    assert ws.telegram.enabled is False
    assert ws.telegram.allow_remote_execution is False
    assert ws.execution.allow_push is False and ws.execution.auto_merge is False


def test_project_can_only_tighten_limits_and_autonomy() -> None:
    ws = WorkspaceConfig()
    p = proj(execution={"autonomy_level": 3, "max_agent_calls": 999, "max_repair_iterations": 1})
    ex = effective_execution(ws, p)
    assert ex.autonomy_level == 2  # cannot exceed workspace default
    assert ex.max_agent_calls == ws.execution.max_agent_calls
    assert ex.max_repair_iterations == 1


def test_push_and_merge_never_enabled_by_project() -> None:
    ex = effective_execution(
        WorkspaceConfig(), proj(execution={"allow_push": True, "auto_merge": True})
    )
    assert ex.allow_push is False and ex.auto_merge is False


def test_approvals_combined_restrictively() -> None:
    ws = WorkspaceConfig.model_validate({"approval": {"new_dependencies": False}})
    p = proj(approval={"new_dependencies": True})
    assert effective_approval(ws, p).new_dependencies is True


def test_remote_execution_requires_both_levels() -> None:
    ws = WorkspaceConfig.model_validate(
        {"telegram": {"enabled": True, "allow_remote_execution": True}}
    )
    assert remote_execution_allowed(ws, proj()) is False  # project default False
    assert remote_execution_allowed(ws, proj(telegram={"allow_remote_execution": True}))


def test_commands_must_be_argv_arrays() -> None:
    with pytest.raises(ValueError, match="argv"):
        VerificationSettings.model_validate({"test_commands": ["pytest -q"]})
    with pytest.raises(ValueError):
        VerificationSettings.model_validate({"test_commands": [[]]})
    assert VerificationSettings.model_validate({"test_commands": [["pytest", "-q"]]})


@pytest.mark.parametrize(
    "bad",
    [{"id": "Bad"}, {"task_prefix": "f"}, {"management_dir": "../x"}, {"management_dir": "/abs"}],
)
def test_invalid_project_identity(bad: dict[str, str]) -> None:
    data = {"id": "fin", "name": "F", "task_prefix": "FIN", **bad}
    with pytest.raises(ValueError):
        ProjectConfig.model_validate({"project": data})


def test_unknown_keys_rejected(tmp_path: Path) -> None:
    p = tmp_path / "w.yaml"
    p.write_text("schema_version: 1\nworkspace: {name: x}\nsurprise: 1\n")
    with pytest.raises(ConfigError):
        parse_model(WorkspaceConfig, p)


def test_invalid_yaml(tmp_path: Path) -> None:
    p = tmp_path / "w.yaml"
    p.write_text("a: [")
    with pytest.raises(ConfigError):
        parse_model(WorkspaceConfig, p)
