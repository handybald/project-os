"""Optional live smoke tests (real provider CLIs, may consume quota).

Run explicitly: pytest -m live tests/e2e/test_live_providers.py
"""

from __future__ import annotations

import shutil

import pytest
from typer.testing import CliRunner

from projectos.cli import app

pytestmark = pytest.mark.live


@pytest.mark.parametrize(
    "provider,exe", [("codex", "codex"), ("claude", "claude"), ("antigravity", "agy")]
)
def test_provider_smoke(provider: str, exe: str) -> None:
    if not shutil.which(exe):
        pytest.skip(f"{exe} not installed")
    result = CliRunner().invoke(app, ["providers", "smoke", provider, "--yes"])
    assert result.exit_code == 0, result.output
