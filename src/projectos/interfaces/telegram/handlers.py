"""Transport-independent Telegram command handling.

All commands go through the same application services as the CLI. Every update is
authorized (numeric user id allowlist, private chat), de-duplicated by update id, and
audited. Write operations require an explicit project argument and remote permissions.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shlex
import time
from collections.abc import Callable
from typing import Any

from projectos.config import remote_execution_allowed, remote_merge_allowed, resolve_workflow
from projectos.core.decision_manager import DecisionManager
from projectos.core.orchestrator import Orchestrator
from projectos.core.task_manager import TaskManager
from projectos.exceptions import ProjectOSError
from projectos.interfaces.telegram.auth import Identity, authorize
from projectos.interfaces.telegram.formatter import Reply, decision_reply
from projectos.models.run import Checkpoint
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
/approve <DEC-id> — approve (integration: merge later)
/changes [run-id] — completed changes awaiting integration, diff summary
/merge <run-id> — merge an approved run branch (needs allow_remote_merge, workspace or project)
/reject <run-id> — reject a run's changes
/revise <run-id> <feedback> — request corrections to an implementation (needs remote execution)
/provider <run-id|task-id> <role>=<provider> — provider for that run/task only ('auto' clears)
/autopilot <project> [on|off|status] — start eligible to-do tasks automatically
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
            pending = self._pending_revision(ident)
            if pending:
                # The reply to a Revise button: feedback for that exact run, never a new task.
                self.app.store.kv_set(self._revise_key(ident), "")
                self.app.store.audit(
                    actor=f"tg:{ident.user_id}",
                    channel="telegram",
                    action="/revise",
                    target=pending,
                    allowed=True,
                )
                try:
                    return await self._revise(ident, pending, text)
                except ProjectOSError as exc:
                    return [Reply(f"⚠️ {exc}")]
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
                d = DecisionManager(self.app.store).get(rest[0])
                if d.kind == "approval" and d.run_id and rest[1] in ("merge", "reject"):
                    if d.version != int(rest[2]):
                        return [Reply(f"⚠️ {d.id} changed; open /changes {d.run_id}")]
                    fn = self.cmd_merge if rest[1] == "merge" else self.cmd_reject
                    return await fn(ident, [d.run_id], update_id)
                return self._decide(ident, rest[0], rest[1], int(rest[2]))
            if kind == "run" and len(rest) == 1:
                proj = self.app.project_for_task(rest[0])
                return await self._start(
                    ident,
                    [proj.id, rest[0]],
                    update_id,
                    resolve_workflow(self.app.workspace, proj.config),
                )
            if kind == "rev" and len(rest) == 1:
                return self._ask_revision(ident, rest[0])
            if kind == "chg" and len(rest) == 1:
                return await self.cmd_changes(ident, rest, update_id)
            if kind == "mrg" and len(rest) == 1:
                return await self.cmd_merge(ident, rest, update_id)
            if kind == "rej" and len(rest) == 1:
                return await self.cmd_reject(ident, rest, update_id)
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

    def _exec_allowed(self, project: str) -> bool:
        try:
            return remote_execution_allowed(self.app.workspace, self.app.project(project).config)
        except ProjectOSError:
            return False

    def _merge_allowed(self, project: str | None) -> bool:
        try:
            cfg = self.app.project(project).config if project else None
        except ProjectOSError:
            return False
        return remote_merge_allowed(self.app.workspace, cfg)

    def _require_exec(self, project: str) -> None:
        proj = self.app.project(project)
        if not remote_execution_allowed(self.app.workspace, proj.config):
            raise ProjectOSError(
                "remote execution is disabled (telegram.allow_remote_execution "
                "in workspace and project config)"
            )

    # ------------------------------------------------------------ revisions
    REVISE_TTL = 15 * 60

    def _revise_key(self, ident: Identity) -> str:
        return f"telegram:revise:{ident.chat_id}:{ident.user_id}"

    def _pending_revision(self, ident: Identity) -> str | None:
        raw = self.app.store.kv_get(self._revise_key(ident))
        if not raw:
            return None
        with contextlib.suppress(ValueError, KeyError, TypeError):
            data = json.loads(raw)
            if time.time() < float(data["expires"]):
                return str(data["run"])
        return None

    def _ask_revision(self, ident: Identity, run_id: str) -> list[Reply]:
        run = self.app.store.get_run(run_id)
        self._require_exec(run["project"])
        self.app.store.kv_set(
            self._revise_key(ident),
            json.dumps({"run": run_id, "expires": time.time() + self.REVISE_TTL}),
        )
        return [
            Reply(
                f"✏️ Revising {run_id} ({run['project']} · {run.get('task_id') or ''}).\n"
                f"Send the correction you want as your next message (within 15 minutes). "
                f"It is applied to this implementation's branch, not treated as a new task. "
                f"/cancelrevise to abort."
            )
        ]

    async def _revise(self, ident: Identity, run_id: str, feedback: str) -> list[Reply]:
        from projectos.services import revision_service

        run = self.app.store.get_run(run_id)
        self._require_exec(run["project"])
        rid = await asyncio.to_thread(
            revision_service.revise,
            self.app,
            run_id,
            feedback,
            actor=f"tg:{ident.user_id}",
            channel="telegram",
        )
        self.wake()
        new = self.app.store.get_run(rid)
        cp = Checkpoint.model_validate_json(new["checkpoint"])
        rev = cp.revision or {}
        ext = rev.get("external_changes") or []
        return [
            Reply(
                f"Queued {rid}: revision {rev.get('number')} of {rev.get('of')} "
                f"({new.get('task_id') or ''}, branch {cp.branch}). "
                + (
                    "Developer applies it directly."
                    if rev.get("mode") == "direct"
                    else "Manager interprets it first."
                )
                + (f"\nKept as is (not made by Project OS): {len(ext)} change(s)." if ext else "")
                + "\nYou'll get the updated integration request when it is verified.",
                [[("Pause", f"ctl:pause:{rid}"), ("Cancel", f"ctl:cancel:{rid}")]],
            )
        ]

    async def cmd_revise(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        if not args:
            return [Reply("Usage: /revise <run-id> <feedback>")]
        if len(args) == 1:
            return self._ask_revision(ident, args[0].upper())
        return await self._revise(ident, args[0].upper(), " ".join(args[1:]))

    async def cmd_provider(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        from projectos.services import override_service as ov

        if len(args) < 2:
            return [Reply("Usage: /provider <RUN-id|TASK-id> <role>=<provider> …")]
        target = args[0].upper()
        overrides = ov.parse(args[1:])
        actor = f"tg:{ident.user_id}"
        if target.startswith("RUN-"):
            self._require_exec(self.app.store.get_run(target)["project"])
            cp = ov.set_for_run(self.app, target, overrides, actor=actor, channel="telegram")
            msg = f"{target}: {cp.provider_overrides or 'weighted routing'}"
            if self.app.store.get_run(target)["status"] in ("blocked", "failed"):
                msg += f"\nContinue locally: pos resume {target} --from <state>"
            return [Reply(msg)]
        self._require_exec(self.app.project_for_task(target).id)
        prov = ov.set_for_task(self.app, target, overrides, actor=actor, channel="telegram")
        return [Reply(f"{target}: {prov or 'weighted routing'} (applies to its runs)")]

    async def cmd_autopilot(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        """/autopilot <project> [on|off|status] — turning it on needs remote execution."""
        from projectos.config import dump_yaml
        from projectos.services import autopilot_service as ap
        from projectos.storage.markdown import atomic_write

        if not args:
            return [Reply("Usage: /autopilot <project> [on|off|status]")]
        project, action = args[0], (args[1].lower() if len(args) > 1 else "status")
        proj = self.app.project(project)
        if action in ("on", "off"):
            if action == "on":
                self._require_exec(project)
            cfg = proj.config.model_copy(deep=True)
            cfg.autopilot.enabled = action == "on"
            atomic_write(proj.root / ".projectos" / "config.yaml", dump_yaml(cfg))
            self.app.store.audit(
                actor=f"tg:{ident.user_id}",
                channel="telegram",
                action="autopilot.configure",
                target=project,
                allowed=True,
                detail={"enabled": action == "on"},
            )
            self.app.reload()
        elif action != "status":
            return [Reply("Usage: /autopilot <project> [on|off|status]")]
        st = ap.status(self.app, project)
        lines = [
            f"🤖 {project}: autopilot {'ON' if st['enabled'] else 'off'} · "
            f"{st['started_today']}/{st['max_runs_per_day']} today",
            "next: " + (", ".join(st["next"][:5]) or "—"),
        ]
        lines += [f"• {t}: {why}" for t, why in sorted(st["skipped"].items())[:10]]
        return [Reply("\n".join(lines))]

    async def cmd_cancelrevise(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        self.app.store.kv_set(self._revise_key(ident), "")
        return [Reply("Revision request discarded.")]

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
        runnable = [
            t
            for t in tasks
            if t.meta.status in (TaskStatus.BACKLOG, TaskStatus.READY, TaskStatus.BLOCKED)
        ]
        buttons = (
            [[(f"▶ {t.id}", f"run:{t.id}")] for t in runnable[:12]]
            if self._exec_allowed(pid)
            else []
        )
        footer = "" if buttons else "\n(Run buttons need remote execution to be enabled.)"
        return [
            Reply(
                f"{pid} open tasks:\n"
                + "\n".join(f"• {t.id} [{t.meta.status.value}] {t.meta.title}" for t in tasks[:40])
                + footer,
                buttons,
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
        for inv in self.app.store.invocations(args[0])[-8:]:
            lines.append(f"· {inv['state']}: {inv['role']} via {inv['provider']} → {inv['status']}")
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
        return [
            decision_reply(d, self.settings.allow_remote_approval, self._exec_allowed(d.project))
            for d in pending[:10]
        ]

    async def cmd_decide(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        if not args:
            return await self.cmd_decisions(ident, args, uid)
        d = DecisionManager(self.app.store).get(args[0])
        if len(args) >= 2:
            return self._decide(ident, d.id, args[1], d.version)
        return [
            decision_reply(d, self.settings.allow_remote_approval, self._exec_allowed(d.project))
        ]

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

    async def cmd_changes(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        from projectos.services import integration_service as integ

        if not args:
            items = []
            for r in self.app.store.list_runs(limit=100):
                if r["status"] != "awaiting_approval":
                    continue
                ch = await asyncio.to_thread(integ.changes, self.app, r["id"])
                items.append(ch)
            if not items:
                return [Reply("No completed changes awaiting integration.")]
            return [
                Reply(
                    "Awaiting integration:\n"
                    + "\n".join(
                        f"• {c.run_id} {c.project} {c.task_id or ''} — {len(c.files)} file(s)"
                        for c in items
                    ),
                    [[(f"🔍 {c.run_id}", f"chg:{c.run_id}")] for c in items[:10]],
                )
            ]
        ch = await asyncio.to_thread(integ.changes, self.app, args[0])
        lines = [
            f"{ch.run_id} · {ch.project} · {ch.task_id or ''}",
            *(
                [
                    f"revision {ch.revision.get('number')} of {ch.revision.get('of')}: "
                    f"{str(ch.revision.get('feedback'))[:200]}"
                ]
                if ch.revision
                else []
            ),
            *([f"superseded by {ch.superseded_by}"] if ch.superseded_by else []),
            *[f"not made by Project OS (uncommitted, not merged): {e}" for e in ch.external[:5]],
            f"integration: {ch.integration or ch.status}" + (" · merged" if ch.merged else ""),
            f"{ch.branch} → {ch.target}",
            "",
            *(ch.commits[:5] or ["(uncommitted)"]),
            "",
            ch.stat.splitlines()[-1] if ch.stat else "no changes",
            *[f"  {f}" for f in ch.files[:15]],
            "",
            "Verification:",
            *[f"  {v}" for v in ch.verification[:6]],
        ]
        if ch.modified_since_verification:
            lines.append("⚠️ changed after verification — merge will be refused")
        buttons: list[list[tuple[str, str]]] = []
        if not ch.merged and (ch.pending_decision or ch.integration == "approved"):
            row = []
            if self._merge_allowed(ch.project):
                row.append(("✅ Merge", f"mrg:{ch.run_id}"))
            if ch.pending_decision and self.settings.allow_remote_approval:
                row.append(("❌ Reject", f"rej:{ch.run_id}"))
            if self._exec_allowed(ch.project) and not ch.superseded_by:
                row.append(("✏️ Revise", f"rev:{ch.run_id}"))
            if row:
                buttons.append(row)
            else:
                lines.append(
                    f'\nLocal: pos merge {ch.run_id} · pos revise {ch.run_id} "<feedback>" '
                    f"· pos reject {ch.run_id}"
                )
        elif not ch.merged and not ch.superseded_by and self._exec_allowed(ch.project):
            buttons.append([("✏️ Revise", f"rev:{ch.run_id}")])
        return [Reply("\n".join(lines), buttons)]

    async def cmd_merge(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        from projectos.services import integration_service as integ

        if not args:
            return [Reply("Usage: /merge <run-id>")]
        project = None
        with contextlib.suppress(ProjectOSError):
            project = self.app.store.get_run(args[0].upper())["project"]
        if not self._merge_allowed(project):
            self.app.store.audit(
                actor=f"tg:{ident.user_id}",
                channel="telegram",
                action="git.merge",
                target=args[0],
                allowed=False,
                detail={"reason": "remote merge disabled"},
            )
            return [
                Reply(
                    "Remote merge is disabled (allow_remote_approval plus workspace or "
                    "project telegram.allow_remote_merge). Locally: "
                    f"pos merge {args[0]}"
                )
            ]
        try:
            msg = await asyncio.to_thread(
                integ.merge,
                self.app,
                args[0],
                actor=f"tg:{ident.user_id}",
                channel="telegram",
                finish=False,
            )
        except integ.NeedsSync as exc:
            if not self.settings.allow_remote_execution:
                raise
            from projectos.services import revision_service

            rid = await asyncio.to_thread(
                revision_service.revise,
                self.app,
                args[0].upper(),
                "",
                actor=f"tg:{ident.user_id}",
                channel="telegram",
                sync=True,
            )
            self.wake()
            return [
                Reply(
                    f"🔀 {args[0]} conflicts with the current base in "
                    f"{', '.join(exc.files[:6])}. Started {rid}: Project OS merged the base into "
                    "its branch; the Developer resolves only those conflicts, then you approve "
                    "again."
                )
            ]
        self.wake()
        return [Reply(f"✅ {msg}")]

    async def cmd_reject(self, ident: Identity, args: list[str], uid: int) -> list[Reply]:
        from projectos.services import integration_service as integ

        if not args:
            return [Reply("Usage: /reject <run-id>")]
        if not self.settings.allow_remote_approval:
            return [Reply(f"Remote approval is disabled. Locally: pos reject {args[0]}")]
        msg = await asyncio.to_thread(
            integ.reject,
            self.app,
            args[0],
            actor=f"tg:{ident.user_id}",
            channel="telegram",
            finish=False,
        )
        self.wake()
        return [Reply(msg)]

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
