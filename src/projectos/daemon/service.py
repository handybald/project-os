"""The Project OS daemon: deterministic infrastructure, not an agent.

Responsibilities: crash recovery at startup, a persisted job queue (queued runs in SQLite),
fair scheduling with global and per-project concurrency limits, run supervision,
cancellation, local IPC, optional Telegram polling/notifications, health, graceful shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import platform
import signal
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from projectos import __version__
from projectos.core.event_bus import EventBus
from projectos.core.orchestrator import Orchestrator
from projectos.daemon import ipc
from projectos.exceptions import ConfigError, DaemonError, ProjectOSError
from projectos.models.event import Event
from projectos.models.run import Checkpoint, RunStatus
from projectos.security import redact
from projectos.services.workspace_service import App

log = logging.getLogger("projectos.daemon")


class Daemon:
    def __init__(
        self,
        app: App,
        *,
        poll_interval: float = 1.0,
        enable_telegram: bool = True,
        telegram_transport: Any = None,
    ) -> None:
        self.app = app
        self.events = EventBus(app.store, app.workspace)
        self.orch = Orchestrator(app, self.events, owner=f"daemon:{app.host_id}:{os.getpid()}")
        self.poll_interval = poll_interval
        self.active: dict[str, tuple[str, asyncio.Task[RunStatus], asyncio.Event]] = {}
        self.wake = asyncio.Event()
        self.stopping = asyncio.Event()
        self.started_at = time.time()
        self.enable_telegram = enable_telegram
        self.telegram_transport = telegram_transport
        self._server: asyncio.AbstractServer | None = None
        self._telegram: Any = None
        # Installed-code fingerprint: after an update the daemon drains and restarts itself
        # so it never runs (or validates configs with) stale code.
        self._code = code_fingerprint()
        self.reload_pending = False
        self.reexec = False

    # ------------------------------------------------------------ lifecycle
    async def run(self) -> None:
        paths = self.app.paths
        paths.ensure()
        # Exclusive lock held for the daemon's lifetime: one daemon per state directory.
        self._lock_fd = os.open(paths.state_dir / "daemon.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(self._lock_fd)
            raise DaemonError("another daemon is already running") from exc
        self.token = ipc.ensure_token(paths)
        paths.daemon_pid.write_text(str(os.getpid()), encoding="utf-8")
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, self.stopping.set)
        recovered = self.orch.recover(self.app.workspace.daemon.recover_interrupted_runs)
        for rid, action in recovered:
            log.warning("recovery: %s %s", rid, action)
        self._server = await ipc.serve(paths.socket_path, self.handle)
        self.events.publish(
            Event(type="host.started", message=f"daemon {__version__} on {self.app.host_id}")
        )
        if self.enable_telegram and self.app.workspace.telegram.enabled:
            await self._start_telegram()
        log.info("daemon started (pid %s)", os.getpid())
        try:
            await self._loop()
        finally:
            await self._shutdown()
        if self.reexec:
            # Same process id/environment, fresh code (launchd/systemd see no exit).
            log.warning("restarting with the updated Project OS code")
            argv = [sys.executable, "-m", "projectos", "daemon", "start", "--foreground"]
            if not self.enable_telegram:
                argv.append("--no-telegram")
            os.execv(sys.executable, argv)  # noqa: S606 — argv list, no shell

    async def _start_telegram(self) -> None:
        try:
            from projectos.interfaces.telegram.bot import TelegramService

            self._telegram = TelegramService(
                self.app,
                self.orch,
                transport=self.telegram_transport,
                wake=self.wake.set,
                health=self.health,
            )
            await self._telegram.start()
        except ProjectOSError as exc:
            log.error("telegram disabled: %s", redact(str(exc)))
            self._telegram = None
        except Exception as exc:  # e.g. InvalidToken/network: never crash the daemon
            log.error(
                "telegram disabled: %s (details withheld; may contain the token)",
                type(exc).__name__,
            )
            self._telegram = None

    async def _loop(self) -> None:
        while not self.stopping.is_set():
            self._reap()
            self._check_code()
            if self.reload_pending:
                if not self.active:
                    self.reexec = True
                    self.stopping.set()
                    break
            else:
                self._auto_resume()
                self._autopilot()
                self._schedule()
            if self._telegram is not None:
                with contextlib.suppress(Exception):
                    await self._telegram.deliver_notifications()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wait_any(), timeout=self.poll_interval)
            self.wake.clear()

    async def _wait_any(self) -> None:
        waits = [
            asyncio.ensure_future(self.wake.wait()),
            asyncio.ensure_future(self.stopping.wait()),
        ]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waits:
                w.cancel()

    async def _shutdown(self, grace: float = 20.0) -> None:
        log.info("daemon stopping; pausing %d active run(s)", len(self.active))
        for rid in list(self.active):
            with contextlib.suppress(ProjectOSError):
                self.orch.request_pause(rid, actor="daemon-shutdown")
        deadline = time.monotonic() + grace
        while self.active and time.monotonic() < deadline:
            self._reap()
            await asyncio.sleep(0.2)
        for _rid, (_p, task, _ev) in list(self.active.items()):
            task.cancel()  # in-flight subprocess groups are terminated by the runner
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.active.clear()
        if self._telegram is not None:
            with contextlib.suppress(Exception):
                await self._telegram.stop()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        self.app.paths.socket_path.unlink(missing_ok=True)
        self.app.paths.daemon_pid.unlink(missing_ok=True)
        # interrupted runs (lease released mid-state) are reconciled at next start
        self.orch.recover(self.app.workspace.daemon.recover_interrupted_runs)
        self.events.publish(Event(type="host.stopped", message="daemon stopped"))
        fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        os.close(self._lock_fd)

    def _check_code(self, every: float = 15.0) -> None:
        now = time.monotonic()
        if self.reload_pending or now - getattr(self, "_code_at", 0.0) < every:
            return
        self._code_at = now
        current = code_fingerprint()
        if current != self._code:
            self.reload_pending = True
            log.warning(
                "Project OS code changed; starting no new runs and restarting once %d active "
                "run(s) finish",
                len(self.active),
            )
            self.events.publish(
                Event(
                    type="host.started",
                    message="Project OS was updated; the daemon restarts with the new code "
                    + (f"after {len(self.active)} active run(s)" if self.active else "now"),
                )
            )

    # ------------------------------------------------------------ scheduling
    def _autopilot(self, every: float = 30.0) -> None:
        """Queue the next eligible task of autopilot projects (services/autopilot_service)."""
        now = time.monotonic()
        if now - getattr(self, "_autopilot_at", 0.0) < every:
            return
        self._autopilot_at = now
        from projectos.services import autopilot_service

        try:
            for rid in autopilot_service.tick(self.app, self.orch):
                log.info("autopilot queued %s", rid)
        except Exception as exc:  # never let autopilot stop the daemon
            log.error("autopilot tick failed: %r", exc)

    def _auto_resume(self, every: float = 30.0) -> None:
        """Requeue runs paused for a provider rate limit once the limit has reset."""
        now = time.monotonic()
        if now - getattr(self, "_resume_at", 0.0) < every:
            return
        self._resume_at = now
        from datetime import UTC, datetime

        for run in self.app.store.list_runs(statuses=[RunStatus.PAUSED.value], limit=500):
            with contextlib.suppress(Exception):
                cp = Checkpoint.model_validate_json(run["checkpoint"])
                if cp.resume_at and datetime.fromisoformat(cp.resume_at) <= datetime.now(UTC):
                    self.orch.request_resume(run["id"], actor="daemon")
                    log.info("resumed %s after its provider limit reset", run["id"])

    def _reap(self) -> None:
        for rid, (_p, task, _ev) in list(self.active.items()):
            if task.done():
                self.active.pop(rid)
                if not task.cancelled() and task.exception():
                    log.error("run %s crashed: %r", rid, task.exception())
                    with contextlib.suppress(Exception):
                        self.orch._finish(
                            rid, RunStatus.FAILED, f"engine error: {task.exception()!r}"
                        )

    def _schedule(self) -> None:
        cfg = self.app.workspace.daemon
        if len(self.active) >= cfg.max_concurrent_runs:
            return
        per_project = Counter(p for p, _t, _e in self.active.values())
        queued = self.app.store.list_runs(statuses=[RunStatus.QUEUED.value], limit=500)
        # fairness: projects with fewer active runs first, then oldest update first
        queued.sort(key=lambda r: (per_project[r["project"]], r["updated_at"], r["id"]))
        for run in queued:
            if len(self.active) >= cfg.max_concurrent_runs:
                break
            rid, project = run["id"], run["project"]
            if rid in self.active or per_project[project] >= cfg.max_runs_per_project:
                continue
            cancel = asyncio.Event()
            task = asyncio.ensure_future(self._execute(rid, cancel))
            self.active[rid] = (project, task, cancel)
            per_project[project] += 1

    async def _execute(self, run_id: str, cancel: asyncio.Event) -> RunStatus:
        try:
            return await self.orch.execute(run_id, cancel)
        except ConfigError as exc:
            # The run can never start as configured: block it with the reason (notified),
            # instead of leaving it queued and retrying silently.
            log.warning("run %s not started: %s", run_id, exc)
            run = self.app.store.get_run(run_id)
            if run["status"] == RunStatus.QUEUED.value:
                state = Checkpoint.model_validate_json(run["checkpoint"]).state
                with contextlib.suppress(ProjectOSError):
                    self.orch._finish(
                        run_id,
                        RunStatus.BLOCKED,
                        f"not started: {str(exc)[:1200]}\nFix it, then "
                        f"`pos resume {run_id} --from {state}`",
                    )
            return RunStatus(self.app.store.get_run(run_id)["status"])
        except ProjectOSError as exc:
            log.warning("run %s not executed: %s", run_id, exc)
            return RunStatus(self.app.store.get_run(run_id)["status"])

    # ------------------------------------------------------------ IPC
    async def handle(self, req: ipc.IPCRequest) -> dict[str, Any]:
        if not ipc.check_token(self.token, req.token):
            self.app.store.audit(
                actor="ipc",
                channel="ipc",
                action=req.cmd,
                target=None,
                allowed=False,
                detail={"reason": "bad token"},
            )
            return {"ok": False, "error": "unauthorized"}
        try:
            if req.cmd == "ping":
                return {"ok": True, "pid": os.getpid()}
            if req.cmd == "status":
                return {"ok": True, **self.health()}
            if req.cmd == "wake":
                self.wake.set()
                return {"ok": True}
            if req.cmd in ("cancel", "pause"):
                rid = req.args.get("run_id", "")
                fn = self.orch.request_cancel if req.cmd == "cancel" else self.orch.request_pause
                result = fn(rid, actor=req.args.get("actor", "cli"))
                entry = self.active.get(rid)
                if req.cmd == "cancel" and entry:
                    entry[2].set()
                return {"ok": True, "result": result}
            if req.cmd == "shutdown":
                self.stopping.set()
                return {"ok": True}
        except ProjectOSError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": "unknown command"}

    def health(self) -> dict[str, Any]:
        return {
            "version": __version__,
            "pid": os.getpid(),
            "host": self.app.host_id,
            "uptime_seconds": int(time.time() - self.started_at),
            "active_runs": sorted(self.active),
            "queued_runs": len(self.app.store.list_runs(statuses=["queued"], limit=500)),
            "telegram": "running" if self._telegram is not None else "disabled",
            "workspace": str(self.app.workspace_root),
        }


def code_fingerprint() -> tuple[int, int]:
    """(file count, newest mtime in ns) of the installed projectos package: changes when the
    code is updated (editable install, reinstall, git pull)."""
    import projectos

    root = Path(projectos.__file__).parent
    newest, count = 0, 0
    for f in root.rglob("*"):
        if f.suffix in (".py", ".yaml", ".j2") and "__pycache__" not in f.parts:
            with contextlib.suppress(OSError):
                newest = max(newest, f.stat().st_mtime_ns)
                count += 1
    return count, newest


# ---------------------------------------------------------------- service files

LAUNCHD_LABEL = "dev.projectos.daemon"


def service_definition(app: App) -> tuple[Path, str]:
    """Return (path, content) for a per-user service. Never requires root."""
    exe = sys.executable
    logs = app.paths.logs_dir
    env = {
        "POS_WORKSPACE": str(app.workspace_root),
        "POS_STATE_DIR": str(app.paths.state_dir),
        "POS_CONFIG_DIR": str(app.paths.config_dir),
        "PATH": os.environ.get("PATH", ""),
    }
    if platform.system() == "Darwin":
        path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        env_xml = "".join(f"<key>{k}</key><string>{_x(v)}</string>" for k, v in env.items())
        content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{LAUNCHD_LABEL}</string>
<key>ProgramArguments</key><array><string>{_x(exe)}</string><string>-m</string><string>projectos</string><string>daemon</string><string>start</string><string>--foreground</string></array>
<key>EnvironmentVariables</key><dict>{env_xml}</dict>
<key>RunAtLoad</key><true/>
<key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
<key>StandardOutPath</key><string>{_x(str(logs / "daemon.out.log"))}</string>
<key>StandardErrorPath</key><string>{_x(str(logs / "daemon.err.log"))}</string>
</dict></plist>
"""
        return path, content
    path = Path.home() / ".config" / "systemd" / "user" / "projectos.service"
    env_lines = "\n".join(f'Environment="{k}={v}"' for k, v in env.items())
    content = f"""[Unit]
Description=Project OS daemon
After=network-online.target

[Service]
ExecStart={exe} -m projectos daemon start --foreground
{env_lines}
Restart=on-failure
RestartSec=5
NoNewPrivileges=true

[Install]
WantedBy=default.target
"""
    return path, content


def _x(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
