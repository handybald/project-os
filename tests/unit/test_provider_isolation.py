"""Provider configuration isolation and MCP-aware error classification (RUN-0009)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from projectos.adapters import get_adapter
from projectos.adapters.base import AgentRequest
from projectos.adapters.providers import claude_isolation_args, codex_isolation_args
from projectos.models.result import ResultStatus, result_json_schema

TODOIST_NOISE = (
    "ERROR rmcp::transport::worker: worker quit with fatal: Transport channel closed, when "
    'AuthRequired(AuthRequiredError { www_authenticate_header: "Bearer resource_metadata='
    '\\"https://ai.todoist.net/.well-known/oauth-protected-resource\\"" })'
)


def req(tmp_path: Path, **options: object) -> AgentRequest:
    (tmp_path / "run").mkdir(exist_ok=True)
    return AgentRequest(
        role="developer",
        prompt="P",
        cwd=tmp_path,
        access="write",
        run_dir=tmp_path / "run",
        schema=result_json_schema(),
        options=dict(options),
    )


def codex_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "codexhome"
    home.mkdir()
    (home / "config.toml").write_text(
        'model = "x"\n[mcp_servers.node_repl]\ncommand = "n"\n'
        '[mcp_servers.github]\ncommand = "g"\n[mcp_servers."weird name"]\ncommand = "w"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(home))


def test_codex_isolation_disables_integrations_but_keeps_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home(tmp_path, monkeypatch)
    args = codex_isolation_args({"mcp_allow": ["github"]})
    for feature in ("plugins", "remote_plugin", "apps", "hooks"):
        assert ["--disable", feature] == args[args.index(feature) - 1 : args.index(feature) + 1]
    assert "mcp_servers.node_repl.enabled=false" in args
    assert "mcp_servers.github.enabled=false" not in args  # allow-listed
    assert "notify=[]" in args
    assert "--ignore-user-config" not in args  # user's model/auth config is kept
    assert codex_isolation_args({"isolate": False}) == []
    argv, _ = get_adapter("codex").build(req(tmp_path), "/bin/codex")
    assert "--disable" in argv and argv[-1] == "-"


def test_claude_isolation_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude.json").write_text(
        '{"mcpServers": {"todoist": {"url": "x"}, "github": {"command": "g"}}}'
    )
    args = claude_isolation_args({"mcp_allow": ["github"]})
    assert args[:3] == ["--strict-mcp-config", "--setting-sources", "project,local"]
    assert '"github"' in args[-1] and "todoist" not in args[-1]
    assert claude_isolation_args({}) == [
        "--strict-mcp-config",
        "--setting-sources",
        "project,local",
    ]


def test_claude_shell_steps_run_in_its_sandbox_with_git_dirs_denied(tmp_path: Path) -> None:
    import json
    import subprocess

    main = tmp_path / "main"
    main.mkdir()
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(
            ["git", "-c", "user.email=p@e", "-c", "user.name=p", *args], cwd=main, check=True
        )
    wt = tmp_path / "wt"
    subprocess.run(["git", "worktree", "add", "-q", str(wt)], cwd=main, check=True)
    (tmp_path / "run").mkdir()

    def build(**options: object) -> list[str]:
        r = AgentRequest(
            role="developer",
            prompt="P",
            cwd=wt,
            access="write",
            run_dir=tmp_path / "run",
            allowed_commands=[["pytest", "-q"]],
            options={"project_root": str(main), **options},
        )
        return get_adapter("claude").build(r, "/bin/claude")[0]

    plain = build()
    assert "--settings" not in plain and "Bash(pytest -q:*)" in plain
    assert plain[plain.index("--setting-sources") + 1] == "project,local"

    argv = build(shell=True)
    sandbox = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
    assert sandbox["enabled"] and sandbox["autoAllowBashIfSandboxed"]
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["network"]["allowedDomains"] == []
    deny = sandbox["filesystem"]["denyWrite"]
    common = str((main / ".git").resolve())
    assert common in deny and str(main.resolve()) in {str(Path(d).resolve()) for d in deny}
    assert argv[argv.index("--setting-sources") + 1] == ""  # no repo settings can widen it
    assert "--allowedTools" not in argv and "--dangerously-skip-permissions" not in argv
    assert "--settings" not in build(shell=True, sandbox_shell=False)


def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    p = b / "codex"
    p.write_text("#!/bin/sh\ncat >/dev/null\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{b}{os.pathsep}{os.environ['PATH']}")


async def test_run_0009_usage_limit_not_misread_as_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home(tmp_path, monkeypatch)
    fake(
        tmp_path,
        monkeypatch,
        (
            f"echo '{TODOIST_NOISE}' >&2\n"
            'echo \'{"type":"thread.started","thread_id":"t1"}\'\n'
            'echo \'{"type":"turn.failed","error":{"message":"You have hit your usage '
            "limit. Try again at Nov 26th, 2026 1:33 AM.\"}}'\nexit 1\n"
        ),
    )
    resp = await get_adapter("codex").invoke(req(tmp_path))
    assert resp.result.status == ResultStatus.RATE_LIMITED
    assert "1:33 AM" in resp.result.summary


async def test_mcp_noise_is_non_fatal_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home(tmp_path, monkeypatch)
    fake(
        tmp_path,
        monkeypatch,
        (
            f"echo '{TODOIST_NOISE}' >&2\n"
            'while [ $# -gt 0 ]; do if [ "$1" = "-o" ]; then out="$2"; fi; shift; done\n'
            'echo \'{"status":"success","summary":"ok"}\' > "$out"\n'
        ),
    )
    resp = await get_adapter("codex").invoke(req(tmp_path))
    assert resp.result.status == ResultStatus.SUCCESS
    assert resp.error and resp.error.startswith("warning (non-fatal)")


async def test_mcp_auth_noise_with_other_failure_is_failure_not_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home(tmp_path, monkeypatch)
    fake(tmp_path, monkeypatch, f"echo '{TODOIST_NOISE}' >&2\necho 'boom' >&2\nexit 2\n")
    resp = await get_adapter("codex").invoke(req(tmp_path))
    assert resp.result.status == ResultStatus.FAILURE


@pytest.mark.parametrize(
    ("provider", "full_flags", "sandbox_flags"),
    [
        ("codex", ["danger-full-access"], ["workspace-write"]),
        ("claude", ["--dangerously-skip-permissions"], ["acceptEdits"]),
        ("antigravity", [], ["--sandbox", "accept-edits"]),
    ],
)
def test_full_agent_access_runs_write_steps_unrestricted(
    tmp_path: Path, provider: str, full_flags: list[str], sandbox_flags: list[str]
) -> None:
    def argv(access: str, full: bool) -> list[str]:
        r = AgentRequest(
            role="developer",
            prompt="P",
            cwd=tmp_path,
            access=access,  # type: ignore[arg-type]
            run_dir=tmp_path / "run",
            options={"full_access": full},
        )
        return get_adapter(provider).build(r, f"/bin/{provider}")[0]

    full = argv("write", True)
    assert all(f in full for f in full_flags)
    assert not any(f in full for f in sandbox_flags)
    sandboxed = argv("write", False)
    assert all(f in sandboxed for f in sandbox_flags)
    assert not any(f in sandboxed for f in full_flags)
    # Read-only roles run in the user's own checkout: never unrestricted.
    read = argv("read", True)
    assert not any(f in read for f in full_flags)
    if provider == "antigravity":
        assert "--sandbox" in read and "Environment note" not in full[-1]
