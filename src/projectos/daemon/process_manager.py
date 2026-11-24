"""Async subprocess supervision: argv only, process groups, deadlines, bounded output, cancel.

Every child runs in its own session (process group) so that cancellation terminates the
whole tree: SIGTERM first, SIGKILL after a grace period.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from projectos.security import redact

ENV_DENYLIST_PREFIXES = ("POS_TELEGRAM", "TELEGRAM_BOT_TOKEN", "PROJECTOS_DAEMON")


@dataclass
class ProcessResult:
    argv0: str
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    cancelled: bool
    duration: float
    truncated: bool
    pid: int | None = None
    started: bool = True
    error: str | None = None


def scrubbed_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(ENV_DENYLIST_PREFIXES)}
    env.update(extra or {})
    return env


class _Sink:
    """Collects a stream into a log file (always) and memory (bounded)."""

    def __init__(self, path: Path | None, limit: int) -> None:
        self.path = path
        self.limit = limit
        self.chunks: list[bytes] = []
        self.size = 0
        self.truncated = False
        self.fh = path.open("wb") if path else None
        if path:
            os.chmod(path, 0o600)

    def write(self, data: bytes) -> None:
        if self.fh:
            self.fh.write(redact(data.decode("utf-8", "replace")).encode())
            self.fh.flush()
        if self.size < self.limit:
            room = self.limit - self.size
            self.chunks.append(data[:room])
            if len(data) > room:
                self.truncated = True
        else:
            self.truncated = True
        self.size += len(data)

    def text(self) -> str:
        return b"".join(self.chunks).decode("utf-8", "replace")

    def close(self) -> None:
        if self.fh:
            self.fh.close()


async def _pump(stream: asyncio.StreamReader | None, sink: _Sink) -> None:
    if stream is None:
        return
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        sink.write(chunk)


def _signal_group(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


async def run_process(
    argv: list[str],
    *,
    cwd: Path,
    stdin_text: str | None = None,
    timeout: float = 1800,
    env: dict[str, str] | None = None,
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
    max_output_bytes: int = 5_000_000,
    grace_seconds: float = 5.0,
    cancel_event: asyncio.Event | None = None,
    on_start: Callable[[int], None] | None = None,
) -> ProcessResult:
    if not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError("argv must be a non-empty list of strings")
    start = time.monotonic()
    out = _Sink(stdout_path, max_output_bytes)
    err = _Sink(stderr_path, max_output_bytes)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=env if env is not None else scrubbed_env(),
            stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except (FileNotFoundError, PermissionError, NotADirectoryError) as exc:
        out.close()
        err.close()
        return ProcessResult(
            argv[0],
            None,
            "",
            "",
            False,
            False,
            0.0,
            False,
            started=False,
            error=f"{type(exc).__name__}: {exc}",
        )

    if on_start is not None:
        on_start(proc.pid)

    async def feed() -> None:
        if stdin_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(stdin_text.encode("utf-8"))
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with contextlib.suppress(Exception):
                    proc.stdin.close()

    pumps = asyncio.gather(feed(), _pump(proc.stdout, out), _pump(proc.stderr, err))
    waiter = asyncio.ensure_future(proc.wait())
    cancel_waiter = asyncio.ensure_future(cancel_event.wait()) if cancel_event else None
    timed_out = cancelled = False
    try:
        waits: set[asyncio.Future[object]] = {waiter}  # type: ignore[arg-type]
        if cancel_waiter:
            waits.add(cancel_waiter)  # type: ignore[arg-type]
        done, _ = await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if waiter not in done:
            if cancel_waiter is not None and cancel_waiter in done:
                cancelled = True
            else:
                timed_out = True
            await _terminate(proc, grace_seconds)
        else:
            # Leader exited: terminate any background children it left in its group.
            _signal_group(proc.pid, signal.SIGKILL)
    except asyncio.CancelledError:
        cancelled = True
        await _terminate(proc, grace_seconds)
        raise
    finally:
        if cancel_waiter:
            cancel_waiter.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(pumps, timeout=grace_seconds + 5)
        out.close()
        err.close()
    return ProcessResult(
        argv0=argv[0],
        exit_code=proc.returncode,
        stdout=out.text(),
        stderr=err.text(),
        timed_out=timed_out,
        cancelled=cancelled,
        duration=time.monotonic() - start,
        truncated=out.truncated or err.truncated,
        pid=proc.pid,
    )


async def _terminate(proc: asyncio.subprocess.Process, grace: float) -> None:
    if proc.returncode is not None:
        _signal_group(proc.pid, signal.SIGKILL)  # reap any leftover children
        return
    _signal_group(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
    except TimeoutError:
        pass
    # Kill the entire group even if the leader exited, so no orphans survive.
    _signal_group(proc.pid, signal.SIGKILL)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=grace)
