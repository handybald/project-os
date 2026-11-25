"""Transport-independent Telegram command handling.

All commands go through the same application services as the CLI. Every update is
authorized (numeric user id allowlist, private chat), de-duplicated by update id, and
audited. Write operations require an explicit project argument and remote permissions.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable
from typing import Any

from projectos.config import remote_execution_allowed, resolve_workflow
from projectos.core.decision_manager import DecisionManager
from projectos.core.orchestrator import Orchestrator
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ProjectOSError
from projectos.interfaces.telegram.auth import Identity, authorize
from projectos.interfaces.telegram.formatter import Reply, decision_reply
from projectos.models.task import TaskStatus
from projectos.services import reporting_service as rs
from projectos.services.workspace_service import App

HELP = """Project OS remote control
/status — workspace overview
/projects — list projects (tap to select)
/select <project> — default project for read-only queries
/tasks [project] — open tasks
/task <TASK-ID> — task details
/run <project> <objective> — start a feature workflow (needs remote execution)
/plan <project> <objective> — planning-only workflow (needs remote execution)
/runs — recent runs · /logs <run-id> — run transitions
/pause|/resume|/cancel <run-id>
/decisions — pending decisions · /decide <DEC-id> — show with buttons
/approve <DEC-id> — approve an approval request
/report [project] · /health
/ask <project> <role> <question> — read-only consultation"""

ACTIVE = (
    "queued",
    "running",
    "pausing",
    "paused",
    "awaiting_decision",
    "awaiting_approval",
    "interrupted",
    "cancelling",
)


class TelegramCore:
    def __init__(
        self,
        app: App,
        orch: Orchestrator,
        wake: Callable[[], None] | None = None,
        health: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.app = app
        self.orch = orch
        self.wake = wake or (lambda: None)
        self.health_fn = health
        self.settings = app.workspace.telegram

    # ------------------------------------------------------------ entry points
    def _admit(self, ident: Identity, update_key: str, action: str) -> tuple[bool, list[Reply]]:
        """Authorize, then de-duplicate. Returns (proceed, replies-if-not)."""
        ok, reason = authorize(ident, self.settings)
        if not ok:
            self.app.store.audit(
                actor=f"tg:{ident.user_id}",
                channel="telegram",
                action=action,
                target=None,
                allowed=False,
                detail={"reason": reason},
            )
            return False, (
                [Reply("Not authorized.")]
                if ident.user_id is not None and self.settings.enabled
                else []
            )
        if not self.app.store.claim_update("telegram", update_key):
            return False, []  # duplicate delivery: already handled
        return True, []

    async def handle_message(self, update_id: int, ident: Identity, text: str) -> list[Reply]:
        proceed, replies = self._admit(ident, f"u{update_id}", "message")
        if not proceed:
            return replies
        text = text.strip()
        if not text.startswith("/"):
            return [
                Reply("Natural-language requests are not supported yet. Use /help for commands.")
            ]
        try:
            parts = shlex.split(text)
        except ValueError:
            parts = text.split()
        cmd = parts[0][1:].split("@", 1)[0].lower()
        args = parts[1:]
        self.app.store.audit(
            actor=f"tg:{ident.user_id}",
            channel="telegram",
            action=f"/{cmd}",
            target=" ".join(args)[:200],
            allowed=True,
        )
        handler = getattr(self, f"cmd_{cmd}", None)
        if handler is None:
            return [Reply(f"Unknown command /{cmd}. See /help.")]
        try:
            result: list[Reply] = await handler(ident, args, update_id)
            return result
        except ProjectOSError as exc:
            return [Reply(f"⚠️ {exc}")]

    async def handle_callback(self, update_id: int, ident: Identity, data: str) -> list[Reply]:
        proceed, replies = self._admit(ident, f"u{update_id}", "callback")
        if not proceed:
            return replies
        try:
            kind, *rest = data.split(":")
            if kind == "dec" and len(rest) == 3:
                return self._decide(ident, rest[0], rest[1], int(rest[2]))
            if kind == "sel" and len(rest) == 1:
                return await self.cmd_select(ident, rest, update_id)
            if kind == "ctl" and len(rest) == 2 and rest[0] in ("pause", "cancel", "resume"):
                fn = {
                    "pause": self.cmd_pause,
                    "cancel": self.cmd_cancel,
                    "resume": self.cmd_resume,
                }[rest[0]]
                return await fn(ident, [rest[1]], update_id)
        except (ValueError, ProjectOSError) as exc:
            return [Reply(f"⚠️ {exc}")]
        return [Reply("Unknown action.")]

    # ------------------------------------------------------------ helpers
    def _selected(self, ident: Identity) -> str | None:
        return self.app.store.kv_get(f"telegram:selected:{ident.chat_id}")

    def _project_arg(self, ident: Identity, args: list[str]) -> str:
        if args and args[0] in self.app.project_ids():
            return args[0]
        sel = self._selected(ident)
        if sel:
            return sel
        raise ProjectOSError("specify a project (see /projects)")

    def _require_exec(self, project: str) -> None:
        proj = self.app.project(project)
        if not remote_execution_allowed(self.app.workspace, proj.config):
            raise ProjectOSError(
                "remote execution is disabled (telegram.allow_remote_execution "
                "in workspace and project config)"
            )

    # ------------------------------------------------------------ read commands
    async def cmd_start(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        return [Reply(HELP)]

    cmd_help = cmd_start

    async def cmd_status(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        lines = ["Workspace: " + self.app.workspace.workspace.name]
        for pid in self.app.project_ids():
            s = rs.snapshot(self.app, pid)
            c = s.counts()
            active = sum(1 for r in s.runs if r["status"] in ACTIVE)
            lines.append(
                f"• {pid}: {sum(c.values())} tasks ({c.get('in_progress', 0)} in "
                f"progress, {c.get('blocked', 0)} blocked), {active} active run(s), "
                f"{len(s.decisions)} pending decision(s)"
            )
        return [Reply("\n".join(lines))]

    async def cmd_projects(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        reg = self.app.registry().projects
        if not reg:
            return [Reply("No projects registered.")]
        return [
            Reply(
                "Projects:\n" + "\n".join(f"• {p.id} — {p.name} ({p.task_prefix})" for p in reg),
                [[(p.name[:30], f"sel:{p.id}")] for p in reg],
            )
        ]

    async def cmd_select(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        if not args or args[0] not in self.app.project_ids():
            return [Reply("Usage: /select <project>")]
        self.app.store.kv_set(f"telegram:selected:{ident.chat_id}", args[0])
        return [
            Reply(
                f"Selected {args[0]} for read-only queries. Write commands still require "
                f"an explicit project."
            )
        ]

    async def cmd_tasks(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        pid = self._project_arg(ident, args)
        tasks = [
            t
            for t in TaskManager(self.app.project(pid)).all()
            if t.meta.status not in (TaskStatus.DONE, TaskStatus.CANCELLED)
        ]
        if not tasks:
            return [Reply(f"{pid}: no open tasks.")]
        return [
            Reply(
                f"{pid} open tasks:\n"
                + "\n".join(f"• {t.id} [{t.meta.status.value}] {t.meta.title}" for t in tasks[:40])
            )
        ]

    async def cmd_task(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        if not args:
            return [Reply("Usage: /task <TASK-ID>")]
        proj = self.app.project_for_task(args[0])
        t = TaskManager(proj).load(args[0])
        crit = "\n".join(f"  - {c}" for c in t.acceptance_criteria()) or "  - none"
        return [
            Reply(
                f"{t.id} — {t.meta.title}\nStatus: {t.meta.status.value} · Priority: "
                f"{t.meta.priority} · Risk: {t.meta.risk}\nRun: {t.meta.run_id or '—'}\n"
                f"Acceptance criteria:\n{crit}"
            )
        ]

    async def cmd_runs(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        runs = self.app.store.list_runs(limit=15)
        if not runs:
            return [Reply("No runs yet.")]
        return [
            Reply(
                "Recent runs:\n"
                + "\n".join(
                    f"• {r['id']} {r['project']} {r['workflow']} [{r['status']}] "
                    f"{r.get('task_id') or ''}"
                    for r in runs
                )
            )
        ]

    async def cmd_logs(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        if not args:
            return [Reply("Usage: /logs <run-id>")]
        run = self.app.store.get_run(args[0])
        tr = self.app.store.transitions(args[0])
        lines = [f"{run['id']} [{run['status']}] {run['workflow']}"]
        lines += [
            f"{t['at'][11:19]} {t['from_state']} --{t['outcome']}--> {t['to_state']}"
            for t in tr[-25:]
        ]
        if run.get("error"):
            lines.append(f"Note: {run['error'][:300]}")
        buttons = []
        if run["status"] in ("running", "queued"):
            buttons = [[("Pause", f"ctl:pause:{run['id']}"), ("Cancel", f"ctl:cancel:{run['id']}")]]
        elif run["status"] in ("paused", "interrupted"):
            buttons = [
                [("Resume", f"ctl:resume:{run['id']}"), ("Cancel", f"ctl:cancel:{run['id']}")]
            ]
        return [Reply("\n".join(lines), buttons)]

    async def cmd_decisions(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        pending = DecisionManager(self.app.store).pending()
        if not pending:
            return [Reply("No pending decisions.")]
        return [decision_reply(d, self.settings.allow_remote_approval) for d in pending[:10]]

    async def cmd_decide(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        if not args:
            return await self.cmd_decisions(ident, args, uid)
        d = DecisionManager(self.app.store).get(args[0])
        if len(args) >= 2:
            return self._decide(ident, d.id, args[1], d.version)
        return [decision_reply(d, self.settings.allow_remote_approval)]

    async def cmd_approve(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        if not args:
            return [Reply("Usage: /approve <DEC-id>")]
        d = DecisionManager(self.app.store).get(args[0])
        if d.option("approve") is None:
            return [Reply(f"{d.id} has no 'approve' option; use /decide {d.id}")]
        return self._decide(ident, d.id, "approve", d.version)

    async def cmd_report(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        pid = self._project_arg(ident, args)
        s = rs.snapshot(self.app, pid)
        c = s.counts()
        return [
            Reply(
                f"{s.name} report\nTasks: "
                + (", ".join(f"{k} {v}" for k, v in sorted(c.items())) or "none")
                + "\nHealth: "
                + "; ".join(s.health())
                + f"\nPending decisions: {len(s.decisions)}"
                + "\nRecent runs: "
                + ", ".join(f"{r['id']}={r['status']}" for r in s.runs[:5])
            )
        ]

    async def cmd_health(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        h = self.health_fn() if self.health_fn else {"daemon": "unknown"}
        return [Reply("Health:\n" + "\n".join(f"• {k}: {v}" for k, v in h.items()))]

    async def cmd_ask(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        if len(args) < 3:
            return [Reply("Usage: /ask <project> <role> <question>")]
        pid, role, question = args[0], args[1], " ".join(args[2:])
        self.app.project(pid)
        result = await self.orch.ask(pid, role, question)
        return [
            Reply(
                f"{role} ({pid}) → {result.status.value}\n{result.summary}\n\n"
                f"{result.details[:2500]}"
            )
        ]

    # ------------------------------------------------------------ write commands
    async def _start(
        self, ident: Identity, args: list[str], uid: int, workflow: str
    ) -> list[Reply]:
        if len(args) < 2 or args[0] not in self.app.project_ids():
            return [
                Reply(
                    f"Usage: /{'run' if workflow != 'planning' else 'plan'} <project> "
                    f"<objective> (explicit project required)"
                )
            ]
        pid, objective = args[0], " ".join(args[1:])
        self._require_exec(pid)
        rid = self.orch.create_run(
            pid, workflow, objective=objective, origin="telegram", idempotency_key=f"telegram:{uid}"
        )
        self.wake()
        return [
            Reply(
                f"Queued {rid} ({workflow}) for {pid}.",
                [[("Pause", f"ctl:pause:{rid}"), ("Cancel", f"ctl:cancel:{rid}")]],
            )
        ]

    async def cmd_run(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        wf = "fast"
        if args and args[0] in self.app.project_ids():
            wf = resolve_workflow(self.app.workspace, self.app.project(args[0]).config)
        return await self._start(ident, args, uid, wf)

    async def cmd_plan(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        return await self._start(ident, args, uid, "planning")

    async def cmd_pause(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        if not args:
            return [Reply("Usage: /pause <run-id>")]
        return [Reply(f"{args[0]}: {self.orch.request_pause(args[0], actor='telegram')}")]

    async def cmd_cancel(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        if not args:
            return [Reply("Usage: /cancel <run-id>")]
        result = self.orch.request_cancel(args[0], actor="telegram")
        self.wake()
        return [Reply(f"{args[0]}: {result}")]

    async def cmd_resume(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        if not args:
            return [Reply("Usage: /resume <run-id>")]
        run = self.app.store.get_run(args[0])
        self._require_exec(run["project"])
        result = self.orch.request_resume(args[0], actor="telegram")
        self.wake()
        return [Reply(f"{args[0]}: {result}")]

    def _decide(self, ident: Identity, decision_id: str, option: str, version: int) -> list[Reply]:
        if not self.settings.allow_remote_approval:
            self.app.store.audit(
                actor=f"tg:{ident.user_id}",
                channel="telegram",
                action="decision.resolve",
                target=decision_id,
                allowed=False,
                detail={"reason": "remote approval disabled"},
            )
            return [
                Reply(
                    "Remote approval is disabled (telegram.allow_remote_approval). "
                    f"Resolve locally: pos decide {decision_id} --option {option}"
                )
            ]
        d = self.orch.resolve_decision(
            decision_id,
            option,
            actor=f"tg:{ident.user_id}",
            channel="telegram",
            expected_version=version,
        )
        self.wake()
        return [Reply(f"✅ {d.id} resolved: {option}. The run will continue.")]
