"""Run entry points shared by the CLI and Telegram.

When the daemon is running it is the sole executor: runs are queued in SQLite and the
daemon is woken over IPC. Otherwise the CLI executes the run in the foreground, holding the
run lease so no other process can execute it concurrently.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Callable
from pathlib import Path

from projectos.core.orchestrator import Orchestrator
from projectos.daemon import ipc
from projectos.exceptions import DaemonError
from projectos.models.run import RunStatus
from projectos.services.workspace_service import App


def uncommitted_management(root: Path) -> list[str]:
    """Project OS files that agents in a run worktree will not see (not committed)."""
    from projectos.integrations import git

    if not git.is_repo(root):
        return []
    out = git.git(
        root, "status", "--porcelain", "--", ".projectos", "AGENTS.md", "CLAUDE.md", check=False
    )
    return [ln[3:] for ln in out.splitlines() if ln.strip()]


def daemon_running(app: App) -> bool:
    return ipc.is_running(app.paths)


def wake_daemon(app: App) -> bool:
    try:
        ipc.request(app.paths, "wake")
        return True
    except DaemonError:
        return False


def execute_foreground(
    app: App,
    run_id: str,
    orch: Orchestrator | None = None,
    on_signal: Callable[[], None] | None = None,
) -> RunStatus:
    orch = orch or Orchestrator(app)

    async def main() -> RunStatus:
        cancel = asyncio.Event()
        loop = asyncio.get_running_loop()

        def interrupt() -> None:
            if on_signal:
                on_signal()
            with contextlib.suppress(Exception):
                orch.request_cancel(run_id, actor="cli-interrupt")
            cancel.set()

        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(signal.SIGINT, interrupt)
        try:
            return await orch.execute(run_id, cancel)
        finally:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(signal.SIGINT)

    return asyncio.run(main())


def dispatch(
    app: App, run_id: str, *, detach: bool, orch: Orchestrator | None = None
) -> tuple[str, RunStatus | None]:
    """Hand a queued run to the daemon, or execute it here. Returns (mode, final status)."""
    if daemon_running(app):
        wake_daemon(app)
        return "daemon", None
    if detach:
        return "queued", None
    return "foreground", execute_foreground(app, run_id, orch)


def cancel(app: App, run_id: str, actor: str = "cli") -> str:
    try:
        return str(ipc.request(app.paths, "cancel", {"run_id": run_id, "actor": actor})["result"])
    except DaemonError as exc:
        if "not running" in str(exc) or "not reachable" in str(exc):
            return Orchestrator(app).request_cancel(run_id, actor=actor)
        raise


def pause(app: App, run_id: str, actor: str = "cli") -> str:
    try:
        return str(ipc.request(app.paths, "pause", {"run_id": run_id, "actor": actor})["result"])
    except DaemonError as exc:
        if "not running" in str(exc) or "not reachable" in str(exc):
            return Orchestrator(app).request_pause(run_id, actor=actor)
        raise
