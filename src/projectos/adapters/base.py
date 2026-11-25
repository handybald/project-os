"""Provider adapter interface and shared normalization.

Adapters translate an `AgentRequest` into an argv + stdin for a locally installed, already
authenticated CLI, then normalize the outcome into an `AgentResult`. They never use a shell,
never enable "dangerous"/bypass permission flags, and never fake success when the executable
is missing.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from projectos.daemon.process_manager import ProcessResult, run_process, scrubbed_env
from projectos.models.result import AgentResult, ResultStatus, parse_agent_result

Access = Literal["read", "write"]


@dataclass
class ProviderInfo:
    name: str
    available: bool
    executable: str | None = None
    version: str | None = None
    capabilities: dict[str, bool] = field(default_factory=dict)
    sandbox: str = "none"  # what isolation the provider itself enforces
    notes: list[str] = field(default_factory=list)


@dataclass
class AgentRequest:
    role: str
    prompt: str
    cwd: Path
    access: Access
    run_dir: Path
    timeout: float = 1800
    model: str | None = None
    session_id: str | None = None
    schema: dict[str, Any] | None = None
    allowed_commands: list[list[str]] = field(default_factory=list)
    options: dict[str, Any] = field(default_factory=dict)
    max_output_bytes: int = 5_000_000
    invocation_key: str = "agent"
    on_start: Callable[[int], None] | None = None


@dataclass
class AgentResponse:
    result: AgentResult
    exit_code: int | None = None
    session_id: str | None = None
    cost_usd: float | None = None  # None = unknown, never 0 by default
    usage: dict[str, Any] | None = None
    raw_stdout: str = ""
    raw_stderr: str = ""
    error: str | None = None
    stdout_path: Path | None = None
    stderr_path: Path | None = None


_AUTH_RE = re.compile(
    r"(not logged in|please log ?in|unauthori[sz]ed|authenticat|401\b|"
    r"invalid api key|login required)",
    re.IGNORECASE,
)
_RATE_RE = re.compile(r"(rate.?limit|429\b|quota|usage limit|too many requests)", re.IGNORECASE)


MCP_NOISE = re.compile(r"(rmcp::|\bmcp\b|MCP server|mcp_server)", re.IGNORECASE)


def harness_result(status: ResultStatus, summary: str) -> AgentResult:
    return AgentResult(status=status, summary=summary[:4000])


def classify_failure(proc: ProcessResult) -> AgentResult | None:
    """Map process-level failures to normalized statuses; None if the process succeeded."""
    if not proc.started:
        return harness_result(ResultStatus.UNSUPPORTED, f"provider could not start: {proc.error}")
    if proc.cancelled:
        return harness_result(ResultStatus.INTERRUPTED, "invocation cancelled")
    if proc.timed_out:
        return harness_result(ResultStatus.TIMEOUT, f"invocation exceeded {proc.duration:.0f}s")
    if proc.exit_code != 0:
        # MCP server startup/auth noise (e.g. a user's unrelated OAuth server) is not the
        # provider's own failure; exclude it before classifying.
        stderr = "\n".join(ln for ln in proc.stderr.splitlines() if not MCP_NOISE.search(ln))
        text = (stderr + "\n" + proc.stdout)[-4000:]
        if _AUTH_RE.search(text):
            return harness_result(
                ResultStatus.AUTHENTICATION_REQUIRED,
                "provider requires authentication; log in with its CLI",
            )
        if _RATE_RE.search(text):
            return harness_result(ResultStatus.RATE_LIMITED, "provider rate limited the request")
        tail = stderr.strip().splitlines()[-3:] if stderr.strip() else []
        return harness_result(
            ResultStatus.FAILURE, f"provider exited with code {proc.exit_code}: {' | '.join(tail)}"
        )
    return None


def parse_or_invalid(payload: str | dict[str, Any]) -> AgentResult:
    try:
        return parse_agent_result(payload)
    except ValueError as exc:
        return harness_result(ResultStatus.INVALID_OUTPUT, f"invalid structured output: {exc}")


class ProviderAdapter(ABC):
    name: str = "base"
    executable: str = ""

    def which(self) -> str | None:
        return shutil.which(self.executable) if self.executable else None

    def detect(self) -> ProviderInfo:
        exe = self.which()
        if not exe:
            return ProviderInfo(self.name, False, notes=[f"`{self.executable}` not found on PATH"])
        try:
            out = subprocess.run(
                [exe, "--version"], capture_output=True, text=True, timeout=20, env=scrubbed_env()
            )
            version = (
                (out.stdout or out.stderr).strip().splitlines()[0]
                if (out.stdout or out.stderr).strip()
                else None
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ProviderInfo(self.name, False, exe, notes=[f"version check failed: {exc}"])
        return ProviderInfo(self.name, True, exe, version, self.capabilities(), self.sandbox())

    def capabilities(self) -> dict[str, bool]:
        return {}

    def sandbox(self) -> str:
        return "none"

    @abstractmethod
    def build(self, req: AgentRequest, exe: str) -> tuple[list[str], str | None]:
        """Return (argv, stdin_text)."""

    @abstractmethod
    def normalize(self, req: AgentRequest, proc: ProcessResult) -> AgentResponse:
        """Turn a finished process into a normalized response."""

    async def invoke(self, req: AgentRequest, cancel: asyncio.Event | None = None) -> AgentResponse:
        exe = self.which()
        if not exe:
            return AgentResponse(
                harness_result(
                    ResultStatus.UNSUPPORTED,
                    f"provider {self.name!r} is not installed (`{self.executable}` not on PATH)",
                )
            )
        req.run_dir.mkdir(parents=True, exist_ok=True)
        argv, stdin = self.build(req, exe)
        out_p = req.run_dir / f"{req.invocation_key}.stdout.log"
        err_p = req.run_dir / f"{req.invocation_key}.stderr.log"
        proc = await run_process(
            argv,
            cwd=req.cwd,
            stdin_text=stdin,
            timeout=req.timeout,
            stdout_path=out_p,
            stderr_path=err_p,
            max_output_bytes=req.max_output_bytes,
            cancel_event=cancel,
            on_start=req.on_start,
        )
        failure = classify_failure(proc)
        if (
            failure is not None
            and proc.started
            and not (proc.cancelled or proc.timed_out)
            and proc.stdout.strip()
        ):
            # Prefer the provider's own structured error (e.g. usage-limit reset time).
            normalized = self.normalize(req, proc)
            if normalized.result.status not in (ResultStatus.INVALID_OUTPUT, ResultStatus.SUCCESS):
                failure = normalized.result
        if failure is not None:
            resp = AgentResponse(
                failure,
                proc.exit_code,
                raw_stdout=proc.stdout,
                raw_stderr=proc.stderr,
                error=failure.summary,
            )
        else:
            resp = self.normalize(req, proc)
        resp.stdout_path, resp.stderr_path = out_p, err_p
        noise = sum(1 for ln in proc.stderr.splitlines() if MCP_NOISE.search(ln))
        if noise and resp.error is None:
            resp.error = f"warning (non-fatal): {noise} MCP startup error line(s) in stderr"
        return resp

    def write_schema(self, req: AgentRequest) -> Path | None:
        if req.schema is None:
            return None
        path = req.run_dir / f"{req.invocation_key}.schema.json"
        path.write_text(json.dumps(req.schema), encoding="utf-8")
        return path
