from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from projectos.adapters import get_adapter
from projectos.adapters.base import AgentRequest
from projectos.adapters.providers import FORBIDDEN_FLAGS
from projectos.models.result import ResultStatus, result_json_schema


def req(tmp_path: Path, access: str = "read", **kw: object) -> AgentRequest:
    return AgentRequest(
        role="developer",
        prompt="PROMPT; rm -rf / $(id)",
        cwd=tmp_path,
        access=access,
        run_dir=tmp_path / "run",  # type: ignore[arg-type]
        schema=result_json_schema(),
        timeout=30,
        **kw,
    )  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["codex", "claude", "antigravity"])
@pytest.mark.parametrize("access", ["read", "write"])
def test_commands_never_use_dangerous_flags(tmp_path: Path, name: str, access: str) -> None:
    a = get_adapter(name)
    (tmp_path / "run").mkdir()
    argv, stdin = a.build(req(tmp_path, access, allowed_commands=[["pytest", "-q"]]), "/bin/x")
    assert not set(argv) & set(FORBIDDEN_FLAGS)
    if access == "read":
        assert {"read-only", "plan"} & set(argv), argv
    # prompt never interpolated into another argument
    assert all("PROMPT" not in a_ or a_.endswith("PROMPT; rm -rf / $(id)") for a_ in argv)
    assert sum("PROMPT" in a_ for a_ in argv) <= 1
    if name in ("codex", "claude"):
        assert stdin and stdin.startswith("PROMPT")


async def test_missing_executable_is_unsupported_not_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    for name in ("codex", "claude", "antigravity"):
        resp = await get_adapter(name).invoke(req(tmp_path))
        assert resp.result.status == ResultStatus.UNSUPPORTED
        assert get_adapter(name).detect().available is False


def fake_cli(tmp_path: Path, name: str, body: str) -> None:
    p = tmp_path / "bin" / name
    p.parent.mkdir(exist_ok=True)
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


async def test_claude_json_normalization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "type": "result",
        "is_error": False,
        "session_id": "s-1",
        "total_cost_usd": 0.12,
        "usage": {"input_tokens": 5},
        "structured_output": {"status": "success", "summary": "done"},
    }
    fake_cli(tmp_path, "claude", f"cat >/dev/null; echo '{json.dumps(payload)}'\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    resp = await get_adapter("claude").invoke(req(tmp_path))
    assert resp.result.status == ResultStatus.SUCCESS
    assert resp.session_id == "s-1" and resp.cost_usd == 0.12


async def test_claude_garbage_is_invalid_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_cli(tmp_path, "claude", "cat >/dev/null; echo 'I did it, trust me'\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    resp = await get_adapter("claude").invoke(req(tmp_path))
    assert resp.result.status == ResultStatus.INVALID_OUTPUT


async def test_auth_and_rate_limit_normalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    fake_cli(tmp_path, "codex", "cat >/dev/null; echo 'Error: not logged in' >&2; exit 1\n")
    assert (
        await get_adapter("codex").invoke(req(tmp_path))
    ).result.status == ResultStatus.AUTHENTICATION_REQUIRED
    fake_cli(tmp_path, "codex", "cat >/dev/null; echo 'HTTP 429 rate limit' >&2; exit 1\n")
    assert (
        await get_adapter("codex").invoke(req(tmp_path))
    ).result.status == ResultStatus.RATE_LIMITED


async def test_codex_reads_last_message_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fake codex writes the -o file argument it receives.
    body = (
        'cat >/dev/null\nwhile [ $# -gt 0 ]; do if [ "$1" = "-o" ]; then out="$2"; fi; '
        'shift; done\necho \'{"type":"thread.started","thread_id":"t-9"}\'\n'
        'echo \'{"status":"success","summary":"ok"}\' > "$out"\n'
    )
    fake_cli(tmp_path, "codex", body)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    resp = await get_adapter("codex").invoke(req(tmp_path))
    assert resp.result.status == ResultStatus.SUCCESS and resp.session_id == "t-9"
    assert resp.cost_usd is None  # unknown, not zero


async def test_mock_is_deterministic(tmp_path: Path) -> None:
    a = get_adapter("mock")
    r1 = await a.invoke(req(tmp_path))
    r2 = await a.invoke(req(tmp_path))
    assert r1.result == r2.result


async def test_mock_write_files_contained(tmp_path: Path) -> None:
    (tmp_path / ".projectos").mkdir()
    (tmp_path / ".projectos" / "mock-scenario.yaml").write_text(
        "roles:\n  developer:\n    - status: success\n      summary: x\n"
        "      write_files: {'../escape.txt': 'x'}\n"
    )
    from projectos.exceptions import PathSecurityError

    with pytest.raises(PathSecurityError):
        await get_adapter("mock").invoke(req(tmp_path, "write"))
