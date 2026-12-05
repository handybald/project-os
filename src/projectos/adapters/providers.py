"""Real CLI adapters. Flags were verified against the installed CLIs' --help output:

- codex-cli 0.163: `codex exec [OPTIONS] -` (prompt on stdin),
  `--sandbox read-only|workspace-write`,
  `-C <dir>`, `--output-schema <file>`, `-o <file>` (last message), `--json` (JSONL events), `-m`.
- Claude Code 2.1: `claude -p` (prompt on stdin), `--output-format json`, `--json-schema <json>`,
  `--permission-mode plan|acceptEdits`, `--permission-prompts none`, `--allowedTools`, `--model`,
  `--resume <id>`, `--settings <json>` (sandbox), `--setting-sources`.
- Antigravity (agy) 1.5: `agy -p <prompt>` (prompt is an argv element, no shell), `--output-format
  json`, `--json-schema <json>`, `--mode plan|accept-edits`, `--sandbox`, `--model`,
  `--print-timeout`. Its JSON output shape is not documented in --help; parsing is defensive and
  the adapter is marked experimental.

Bypass flags (no sandbox, no permission prompts) are passed only for write steps when the
owner set `execution.agent_access: full`; otherwise never.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

from projectos.adapters.base import (
    AgentRequest,
    AgentResponse,
    ProviderAdapter,
    harness_result,
    parse_or_invalid,
)
from projectos.daemon.process_manager import ProcessResult
from projectos.models.result import AgentResult, ResultStatus

FORBIDDEN_FLAGS = (
    "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "bypassPermissions",
    "danger-full-access",
    "--dangerously-bypass-hook-trust",
)


_MCP_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


def classify_message(msg: str) -> ResultStatus:
    low = msg.lower()
    if any(
        k in low
        for k in ("usage limit", "rate limit", "rate_limit", "429", "quota", "too many requests")
    ):
        return ResultStatus.RATE_LIMITED
    if any(k in low for k in ("not logged in", "log in", "login", "unauthorized", "401")):
        return ResultStatus.AUTHENTICATION_REQUIRED
    return ResultStatus.FAILURE


def codex_isolation_args(options: dict[str, Any]) -> list[str]:
    """Keep the user's ~/.codex/config.toml (model, auth) but switch off unrelated
    integrations for Project OS runs. Verified against codex-cli 0.163:
    `--disable <feature>` and `-c mcp_servers.<name>.enabled=false`.
    Plugin-provided MCP servers (e.g. curated remote apps) disappear with `plugins`."""
    if options.get("isolate", True) is False:
        return []
    allow = set(options.get("mcp_allow", []) or [])
    args: list[str] = []
    for feature in ("plugins", "remote_plugin", "apps", "hooks"):
        args += ["--disable", feature]
    args += ["-c", "notify=[]"]
    for name in sorted(_user_codex_mcp_servers()):
        if name not in allow and _MCP_NAME.match(name):
            args += ["-c", f"mcp_servers.{name}.enabled=false"]
    return args


def _user_codex_mcp_servers() -> list[str]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        data = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    servers = data.get("mcp_servers", {})
    return [str(k) for k in servers] if isinstance(servers, dict) else []


def claude_isolation_args(options: dict[str, Any]) -> list[str]:
    """Claude Code 2.1: `--strict-mcp-config` loads only MCP servers given via `--mcp-config`
    (here: allow-listed servers copied from ~/.claude.json), and `--setting-sources
    project,local` skips user-level settings (hooks, enabled plugins). Auth is unaffected."""
    if options.get("isolate", True) is False:
        return []
    args = ["--strict-mcp-config", "--setting-sources", "project,local"]
    allow = list(options.get("mcp_allow", []) or [])
    if allow:
        try:
            cfg = json.loads((Path.home() / ".claude.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cfg = {}
        servers = {k: v for k, v in (cfg.get("mcpServers") or {}).items() if k in allow}
        if servers:
            args += ["--mcp-config", json.dumps({"mcpServers": servers})]
    return args


def _git_dirs(cwd: Path) -> list[Path]:
    """The repository's git directories (a worktree's common dir lives in the main checkout)."""
    import subprocess

    out: list[Path] = []
    for arg in ("--git-common-dir", "--git-dir"):
        try:
            res = subprocess.run(
                ["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", arg],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if res.returncode == 0 and res.stdout.strip():
            out.append(Path(res.stdout.strip()))
    return out


def claude_sandbox_settings(cwd: Path, project_root: str | None = None) -> dict[str, Any]:
    """Claude Code's OS sandbox (macOS Seatbelt / Linux bubblewrap) for steps that need a
    shell. Verified with Claude Code 2.1.332 in a git worktree: commands, git reads and file
    deletes work inside the worktree; writes elsewhere (home, main checkout), every outbound
    connection (proxy, ssh, raw sockets) and edits of `.claude/settings*.json` are denied.
    The sandbox allows writes to the repository's `.git` on its own, so it is denied here:
    the agent never moves branches or installs hooks (Project OS commits)."""
    deny = {str(d) for d in _git_dirs(cwd)} | {str(cwd / ".git")}
    if project_root:
        root = Path(project_root)
        if root != cwd and not cwd.is_relative_to(root):
            deny.add(str(root))  # the user's own checkout, when the run uses a worktree
    return {
        "sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,  # no dangerouslyDisableSandbox escape hatch
            "network": {"allowedDomains": []},
            "filesystem": {"denyWrite": sorted(deny)},
        }
    }


def full_access(req: AgentRequest) -> bool:
    """Owner opted in (`agent_access: full`) and this is a write step. Read-only roles keep
    their read-only modes: they run in the user's own checkout."""
    return req.access == "write" and bool(req.options.get("full_access"))


def assert_safe(argv: list[str], *, full: bool = False) -> None:
    if full:
        return  # the owner's explicit choice for write steps
    for a in argv[1:]:
        if a in FORBIDDEN_FLAGS:
            raise AssertionError(f"refusing to pass dangerous flag {a}")


def denial_result(provider: str, actions: list[str], names: str) -> AgentResult:
    """A provider ended its turn because its permissions denied an action. Denials that map
    to a capability (shell, delete, git) are recoverable by a capable provider; others (e.g.
    reading outside the working directory) are boundary violations and stay failures."""
    from projectos.core.capabilities import capability_for_denial

    caps = sorted({c for a in actions if (c := capability_for_denial(a))})
    if caps:
        r = harness_result(
            ResultStatus.CAPABILITY_UNAVAILABLE,
            f"{provider} cannot use {', '.join(caps)} here (denied: {names}); no result",
        )
        r.missing_capabilities = caps
        return r
    return harness_result(
        ResultStatus.FAILURE, f"{provider} stopped after a denied action ({names}) without a result"
    )


class CodexAdapter(ProviderAdapter):
    name = "codex"
    executable = "codex"

    def capabilities(self) -> dict[str, bool]:
        return {
            "structured_output": True,
            "read_only_mode": True,
            "workspace_write": True,
            "session_id": True,
            "session_continuation": False,
            "usage_reporting": True,
            "cost_reporting": False,
            "streaming_logs": True,
            "config_isolation": True,
        }

    def sandbox(self) -> str:
        return "provider-native (codex --sandbox read-only|workspace-write)"

    def build(self, req: AgentRequest, exe: str) -> tuple[list[str], str | None]:
        schema = self.write_schema(req)
        last = req.run_dir / f"{req.invocation_key}.last.json"
        argv = [
            exe,
            "exec",
            "--sandbox",
            "read-only"
            if req.access == "read"
            else "danger-full-access"
            if full_access(req)
            else "workspace-write",
            "-C",
            str(req.cwd),
            "--json",
            "--color",
            "never",
            "-o",
            str(last),
        ]
        if schema:
            argv += ["--output-schema", str(schema)]
        if req.model:
            argv += ["-m", req.model]
        argv += codex_isolation_args(req.options)
        argv.append("-")
        assert_safe(argv, full=full_access(req))
        return argv, req.prompt

    def normalize(self, req: AgentRequest, proc: ProcessResult) -> AgentResponse:
        session = None
        usage: dict[str, Any] | None = None
        error_msg = ""
        for line in proc.stdout.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            session = ev.get("thread_id") or ev.get("session_id") or session
            if isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
            if ev.get("type") in ("error", "turn.failed"):
                raw = ev.get("error")
                err: dict[str, Any] = raw if isinstance(raw, dict) else ev
                error_msg = str(err.get("message", ""))[:500]
        last = req.run_dir / f"{req.invocation_key}.last.json"
        text = last.read_text(encoding="utf-8") if last.exists() else ""
        if error_msg and not text.strip():
            # Codex reported a turn error on stdout: that is the authoritative cause.
            return AgentResponse(
                harness_result(classify_message(error_msg), f"codex: {error_msg}"),
                proc.exit_code,
                session,
                None,
                usage,
                proc.stdout,
                proc.stderr,
            )
        result = (
            parse_or_invalid(text)
            if text.strip()
            else harness_result(ResultStatus.INVALID_OUTPUT, "codex produced no final message")
        )
        return AgentResponse(result, proc.exit_code, session, None, usage, proc.stdout, proc.stderr)


class ClaudeAdapter(ProviderAdapter):
    name = "claude"
    executable = "claude"

    def capabilities(self) -> dict[str, bool]:
        return {
            "structured_output": True,
            "read_only_mode": True,
            "workspace_write": True,
            "session_id": True,
            "session_continuation": True,
            "usage_reporting": True,
            "cost_reporting": True,
            "streaming_logs": False,
            "config_isolation": True,
        }

    def sandbox(self) -> str:
        return (
            "provider permission modes (plan = read-only, acceptEdits = file edits plus "
            "allow-listed verification commands); steps that need shell/git/delete run in "
            "Claude Code's OS sandbox (writes confined to the worktree, no network)"
        )

    @staticmethod
    def shell_mode(req: AgentRequest) -> bool:
        """Sandboxed general shell: only for write steps that need shell, git or deletes.
        Other steps keep acceptEdits with verification commands outside the sandbox (their
        tool caches, e.g. Flutter's, live outside the worktree)."""
        return (
            req.access == "write"
            and bool(req.options.get("shell"))
            and req.options.get("sandbox_shell", True) is not False
        )

    def build(self, req: AgentRequest, exe: str) -> tuple[list[str], str | None]:
        argv = [exe, "-p", "--output-format", "json", "--permission-prompts", "none"]
        if req.schema:
            argv += ["--json-schema", json.dumps(req.schema)]
        shell = self.shell_mode(req) and not full_access(req)
        if req.access == "read":
            argv += ["--permission-mode", "plan"]
        elif full_access(req):
            argv += ["--dangerously-skip-permissions"]
        elif shell:
            settings = claude_sandbox_settings(req.cwd, req.options.get("project_root"))
            argv += ["--permission-mode", "acceptEdits", "--settings", json.dumps(settings)]
        else:
            argv += ["--permission-mode", "acceptEdits"]
            tools = [f"Bash({shlex.join(cmd)}:*)" for cmd in req.allowed_commands]
            if tools:
                argv += ["--allowedTools", ",".join(tools)]
        if req.model:
            argv += ["--model", req.model]
        if req.session_id:
            argv += ["--resume", req.session_id]
        iso = claude_isolation_args(req.options)
        if shell:
            # No project/local settings: a trusted repository's .claude/settings.json could
            # otherwise widen the sandbox (allowWrite) or pre-approve tools.
            iso = [a for a in iso if a not in ("--setting-sources", "project,local")]
            iso += ["--setting-sources", ""]
        argv += iso
        for d in req.options.get("read_dirs", []) or []:
            argv += ["--add-dir", str(d)]  # current management context snapshot
        assert_safe(argv, full=full_access(req))
        return argv, req.prompt

    def normalize(self, req: AgentRequest, proc: ProcessResult) -> AgentResponse:
        try:
            data = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
        except (json.JSONDecodeError, IndexError):
            data = {}
        if not isinstance(data, dict) or not data:
            return AgentResponse(
                parse_or_invalid(proc.stdout),
                proc.exit_code,
                raw_stdout=proc.stdout,
                raw_stderr=proc.stderr,
            )
        session = data.get("session_id")
        cost = data.get("total_cost_usd")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
        if data.get("is_error"):
            msg = str(data.get("result") or data.get("subtype") or "error")
            low = msg.lower()
            if data.get("api_error_status") == 429 or "limit" in low:
                status = ResultStatus.RATE_LIMITED
            elif data.get("api_error_status") in (401, 403) or ("log" in low and "in" in low):
                status = ResultStatus.AUTHENTICATION_REQUIRED
            else:
                status = ResultStatus.FAILURE
            result = harness_result(status, f"claude reported an error: {msg[:500]}")
        elif not isinstance(data.get("structured_output"), dict) and data.get("permission_denials"):
            denials = [d for d in data["permission_denials"] if isinstance(d, dict)]
            tools = [str(d.get("tool_name", "")) for d in denials]
            result = denial_result("claude", tools, ", ".join(tools))
        elif isinstance(data.get("structured_output"), dict):
            result = parse_or_invalid(data["structured_output"])
        else:
            result = parse_or_invalid(str(data.get("result", "")))
        return AgentResponse(
            result,
            proc.exit_code,
            session,
            float(cost) if isinstance(cost, (int, float)) else None,
            usage,
            proc.stdout,
            proc.stderr,
        )


class AntigravityAdapter(ProviderAdapter):
    name = "antigravity"
    executable = "agy"

    def capabilities(self) -> dict[str, bool]:
        return {
            "structured_output": True,
            "read_only_mode": True,
            "workspace_write": True,
            "session_id": True,
            "session_continuation": False,
            "usage_reporting": True,
            "cost_reporting": False,
            "streaming_logs": False,
            "experimental": True,
            "config_isolation": False,  # no verified agy flag for MCP/plugin isolation
        }

    def sandbox(self) -> str:
        return "provider modes (--mode plan|accept-edits) plus --sandbox terminal restrictions"

    # With --sandbox, agy denies shell commands and ends the turn when the model tries one
    # (verified with agy 1.5.16). Tell the model up front; Project OS runs verification itself.
    PROMPT_PREFIX = (
        "Environment note: shell/terminal commands are NOT available in this session. Use only "
        "your file read, search and edit tools. Do not try to run tests or builds; Project OS "
        "runs the project's verification commands after you.\n\n"
    )

    def build(self, req: AgentRequest, exe: str) -> tuple[list[str], str | None]:
        full = full_access(req)
        argv = [exe, "--output-format", "json"]
        if not full:
            # Full access: agy's default mode, no sandbox (shell, network, deletes; verified
            # with agy 1.5.23). Otherwise plan / accept-edits in its sandbox (no shell).
            argv += ["--sandbox", "--mode", "plan" if req.access == "read" else "accept-edits"]
        argv += ["--print-timeout", f"{int(req.timeout)}s"]
        if req.schema:
            argv += ["--json-schema", json.dumps(req.schema)]
        if req.model:
            argv += ["--model", req.model]
        for d in req.options.get("read_dirs", []) or []:
            argv += ["--add-dir", str(d)]  # current management context snapshot
        prefix = "" if full else self.PROMPT_PREFIX
        argv += ["-p", prefix + req.prompt]  # argv element; never shell-interpreted
        assert_safe(argv, full=full)
        return argv, None

    def normalize(self, req: AgentRequest, proc: ProcessResult) -> AgentResponse:
        """agy 1.5.16 JSON: {conversation_id, status: SUCCESS|…, response, structured_output,
        usage{input_tokens,…}, denied_actions[], duration_seconds}."""
        text = proc.stdout.strip()
        try:
            data = json.loads(text) if text else None
        except json.JSONDecodeError:
            data = None
        if not isinstance(data, dict):
            return AgentResponse(
                parse_or_invalid(text),
                proc.exit_code,
                raw_stdout=proc.stdout,
                raw_stderr=proc.stderr,
            )
        session = data.get("conversation_id")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else None

        def resp(result: Any) -> AgentResponse:
            return AgentResponse(
                result, proc.exit_code, session, None, usage, proc.stdout, proc.stderr
            )

        status = str(data.get("status", "")).upper()
        if isinstance(data.get("structured_output"), dict):
            return resp(parse_or_invalid(data["structured_output"]))
        if status and status != "SUCCESS":
            msg = str(data.get("error") or data.get("response") or status)[:500]
            return resp(harness_result(classify_message(msg), f"antigravity: {msg}"))
        denied = data.get("denied_actions") or []
        if denied:
            actions = [
                str(d.get("action") or d.get("display_name")) for d in denied if isinstance(d, dict)
            ]
            names = ", ".join(
                str(d.get("display_name") or d.get("action")) for d in denied if isinstance(d, dict)
            )
            return resp(denial_result("antigravity", actions, names))
        reply = data.get("response")
        return resp(parse_or_invalid(reply if isinstance(reply, str) else data))
