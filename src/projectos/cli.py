"""`pos` command-line interface. Thin layer over the application services."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import typer
from pydantic import ValidationError as PydanticValidationError
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from typer.core import TyperGroup

from projectos import TEMPLATE_VERSION, __version__
from projectos.adapters import ADAPTERS, get_adapter
from projectos.config import (
    ROLES,
    AgentAssignment,
    ComponentSettings,
    ProjectConfig,
    dump_yaml,
    parse_model,
    resolve_workflow,
)
from projectos.core.decision_manager import DecisionManager
from projectos.core.orchestrator import Orchestrator, builtin_workflows, load_workflow
from projectos.core.policy_engine import POLICY_CATALOG
from projectos.core.task_manager import TaskManager
from projectos.exceptions import (
    ConfigError,
    DaemonError,
    ProjectOSError,
    RevisionSuggested,
    ValidationError,
)
from projectos.integrations import git, hooks, obsidian, secrets
from projectos.models.run import Checkpoint, RunStatus
from projectos.models.task import TaskStatus
from projectos.paths import RuntimePaths
from projectos.security import redact
from projectos.services import project_service, run_service, templating
from projectos.services import reporting_service as rs
from projectos.services.workspace_service import (
    App,
    init_workspace,
    load_machine,
    save_machine,
)
from projectos.storage.markdown import atomic_write

console = Console()
err = Console(stderr=True)


class _Group(TyperGroup):
    """Turns expected ProjectOSErrors into a clean message and a typed exit code."""

    def invoke(self, ctx: Any) -> Any:
        try:
            return super().invoke(ctx)
        except ProjectOSError as exc:
            err.print(f"[red]error:[/red] {escape(redact(str(exc)))}")
            raise typer.Exit(exc.exit_code) from exc


app = typer.Typer(
    cls=_Group,
    help="Project OS — local-first AI development control plane.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)
workspace_app = typer.Typer(help="Workspace management.", no_args_is_help=True)
task_app = typer.Typer(help="Task management.", no_args_is_help=True)
decision_app = typer.Typer(help="Inspect decisions.", no_args_is_help=True)
daemon_app = typer.Typer(help="Background daemon.", no_args_is_help=True)
telegram_app = typer.Typer(help="Telegram remote control.", no_args_is_help=True)
obsidian_app = typer.Typer(help="Obsidian vault integration.", no_args_is_help=True)
hooks_app = typer.Typer(
    help="Optional git hooks (deterministic validation only).", no_args_is_help=True
)
for name, sub in (
    ("workspace", workspace_app),
    ("task", task_app),
    ("decision", decision_app),
    ("daemon", daemon_app),
    ("telegram", telegram_app),
    ("obsidian", obsidian_app),
    ("hooks", hooks_app),
):
    app.add_typer(sub, name=name)

STATE: dict[str, Any] = {}


@app.callback()
def _root(
    workspace: Path | None = typer.Option(
        None, "--workspace", "-w", envvar="POS_WORKSPACE", help="Workspace directory."
    ),
) -> None:
    STATE["workspace"] = workspace


def get_app() -> App:
    if "app" not in STATE:
        STATE["app"] = App(RuntimePaths.default(), STATE.get("workspace"))
    a: App = STATE["app"]
    return a


def out_json(data: Any) -> None:
    console.print_json(json.dumps(data, default=str))


def fail(msg: str, code: int = 1) -> None:
    err.print(f"[red]error:[/red] {escape(redact(msg))}")
    raise typer.Exit(code)


def _plan_table(plan: templating.Plan, title: str) -> None:
    t = Table(title=title)
    t.add_column("Action")
    t.add_column("Path")
    t.add_column("Reason")
    colors = {
        "create": "green",
        "update": "cyan",
        "integrate": "cyan",
        "conflict": "red",
        "preserve": "yellow",
        "skip": "yellow",
        "unchanged": "dim",
    }
    for f in plan.files:
        c = colors.get(f.action, "white")
        t.add_row(f"[{c}]{f.action}[/{c}]", f.path, f.reason)
    console.print(t)


# =============================================================== version / doctor
@app.command()
def version() -> None:
    """Show framework and template versions."""
    console.print(f"projectos {__version__} (template version {TEMPLATE_VERSION})")


def _provider_rows() -> list[dict[str, Any]]:
    rows = []
    for name in ADAPTERS:
        info = get_adapter(name).detect()
        rows.append(
            {
                "provider": name,
                "available": info.available,
                "version": info.version,
                "sandbox": info.sandbox,
                "capabilities": info.capabilities,
                "notes": info.notes,
            }
        )
    return rows


@app.command()
def doctor(as_json: bool = typer.Option(False, "--json")) -> None:
    """Check environment, workspace, providers, and integrations."""
    checks: list[tuple[str, bool, str]] = []
    checks.append(("python >= 3.12", sys.version_info >= (3, 12), sys.version.split()[0]))
    checks.append(("git available", shutil.which("git") is not None, shutil.which("git") or ""))
    checks.append(
        (
            "uv available",
            shutil.which("uv") is not None,
            shutil.which("uv") or "optional; needed for uvx/uv tool install",
        )
    )
    a = get_app()
    try:
        ws = a.workspace
        checks.append(("workspace", True, str(a.workspace_root)))
        for pid in a.project_ids():
            try:
                p = a.project(pid)
                problems = {k: v for k, v in TaskManager(p).validate_all().items() if v}
                checks.append(
                    (
                        f"project {pid}",
                        not problems,
                        f"{p.root}"
                        + (f"; invalid tasks: {', '.join(problems)}" if problems else ""),
                    )
                )
            except ProjectOSError as exc:
                checks.append((f"project {pid}", False, str(exc)))
        used = {r: a_.provider for r, a_ in ws.agents.items()}
    except ProjectOSError as exc:
        checks.append(("workspace", False, str(exc)))
        used = {}
    providers = _provider_rows()
    for role, prov in used.items():
        ok = next(p for p in providers if p["provider"] == prov)["available"]
        checks.append((f"role {role} → {prov}", ok, "" if ok else "provider not installed"))
    checks.append(("daemon", True, "running" if run_service.daemon_running(a) else "not running"))
    if as_json:
        out_json(
            {
                "checks": [{"name": n, "ok": o, "detail": d} for n, o, d in checks],
                "providers": providers,
            }
        )
        return
    t = Table(title="pos doctor")
    for c in ("Check", "OK", "Detail"):
        t.add_column(c)
    for n, o, d in checks:
        t.add_row(n, "[green]yes[/green]" if o else "[red]no[/red]", escape(d))
    console.print(t)
    pt = Table(title="Providers")
    for c in ("Provider", "Installed", "Version", "Sandbox / enforcement"):
        pt.add_column(c)
    for prow in providers:
        pt.add_row(
            str(prow["provider"]),
            "yes" if prow["available"] else "no",
            str(prow["version"] or "—"),
            str(prow["sandbox"] if prow["available"] else "; ".join(prow["notes"])),
        )
    console.print(pt)
    if not all(o for _n, o, _d in checks):
        raise typer.Exit(1)


# =============================================================== workspace
@workspace_app.command("init")
def workspace_init(
    path: Path = typer.Argument(..., help="Workspace directory to create/use."),
    name: str | None = typer.Option(None),
    dry_run: bool = typer.Option(False, "--dry-run"),
    no_default: bool = typer.Option(
        False, "--no-default", help="Do not record as this machine's default workspace."
    ),
) -> None:
    """Create (or safely complete) a workspace. Existing files are preserved."""
    paths = RuntimePaths.default()
    plan = init_workspace(paths, path, name=name, dry_run=dry_run, set_default=not no_default)
    _plan_table(plan, f"Workspace {'plan (dry run)' if dry_run else 'initialized'}: {path}")
    if not dry_run and not no_default:
        console.print(f"Default workspace for this machine: {path.resolve()}")


@workspace_app.command("status")
def workspace_status(as_json: bool = typer.Option(False, "--json")) -> None:
    """Workspace summary."""
    a = get_app()
    snaps = [rs.snapshot(a, pid) for pid in a.project_ids()]
    data = {
        "workspace": str(a.workspace_root),
        "name": a.workspace.workspace.name,
        "projects": [
            {
                "id": s.project_id,
                "tasks": dict(s.counts()),
                "pending_decisions": len(s.decisions),
                "health": s.health(),
            }
            for s in snaps
        ],
        "daemon": run_service.daemon_running(a),
    }
    if as_json:
        out_json(data)
        return
    console.print(f"[bold]{data['name']}[/bold] — {data['workspace']}")
    console.print(f"daemon: {'running' if data['daemon'] else 'not running'}")
    _status_table(snaps)


@workspace_app.command("configure")
def workspace_configure(
    provider: list[str] = typer.Option(
        [], "--provider", help="role=provider, e.g. developer=codex (repeatable)"
    ),
    fallback: list[str] = typer.Option(
        [], "--fallback", help="role=provider used once when the role's provider is rate limited"
    ),
    autonomy: int | None = typer.Option(None, min=0, max=3),
    max_concurrent_runs: int | None = typer.Option(None, min=1),
    pool: list[str] = typer.Option(
        [],
        "--pool",
        help="role=provider:weight,... e.g. manager=claude:70,antigravity:30 (repeatable)",
    ),
    path_add: list[str] = typer.Option(
        [], "--path-add", help="Machine-local dir prepended to PATH for agents/verification."
    ),
    agent_access: str | None = typer.Option(
        None,
        "--agent-access",
        help="full: write steps run providers without sandboxes/permission prompts; "
        "sandboxed: provider sandboxes (default).",
    ),
) -> None:
    """Update workspace.yaml settings (validated before writing)."""
    a = get_app()
    if path_add:
        machine = load_machine(a.paths)
        for d in path_add:
            full = str(Path(d).expanduser().resolve())
            if not Path(full).is_dir():
                fail(f"{full} is not a directory")
            if full not in machine.extra_path:
                machine.extra_path.append(full)
        save_machine(a.paths, machine)
        console.print(f"machine extra_path: {machine.extra_path} (restart the daemon)")
    cfg = a.workspace.model_copy(deep=True)
    for spec in provider:
        role, _, prov = spec.partition("=")
        if role not in ROLES or prov not in ADAPTERS:
            fail(
                f"invalid --provider {spec!r}; roles: {', '.join(ROLES)}; providers: "
                f"{', '.join(ADAPTERS)}"
            )
        current = cfg.agents.get(role)  # type: ignore[call-overload]
        cfg.agents[role] = AgentAssignment(  # type: ignore[index]
            provider=prov,  # type: ignore[arg-type]
            fallback=current.fallback if current else None,
        )
    for spec in pool:
        role, _, rest = spec.partition("=")
        weights: dict[str, int] = {}
        for item in rest.split(","):
            prov, _, w = item.partition(":")
            if prov not in ADAPTERS or not w.isdigit():
                fail(f"invalid --pool {spec!r}")
            weights[prov] = int(w)
        if role not in ROLES:
            fail(f"invalid role in --pool {spec!r}")
        current = cfg.agents.get(role) or AgentAssignment()  # type: ignore[call-overload]
        primary = max(weights, key=lambda k: weights[k])
        cfg.agents[role] = current.model_copy(  # type: ignore[index]
            update={"providers": weights, "provider": primary}
        )
    for spec in fallback:
        role, _, prov = spec.partition("=")
        if role not in ROLES or prov not in ADAPTERS:
            fail(f"invalid --fallback {spec!r}")
        current = cfg.agents.get(role) or AgentAssignment()  # type: ignore[call-overload]
        cfg.agents[role] = current.model_copy(update={"fallback": prov})  # type: ignore[index]
    if autonomy is not None:
        cfg.workspace.default_autonomy_level = autonomy
    if max_concurrent_runs is not None:
        cfg.daemon.max_concurrent_runs = max_concurrent_runs
    if agent_access is not None:
        if agent_access not in ("full", "sandboxed"):
            fail("--agent-access must be full or sandboxed")
        cfg.execution.agent_access = agent_access  # type: ignore[assignment]
    atomic_write(a.workspace_root / "workspace.yaml", dump_yaml(cfg))
    console.print("workspace.yaml updated")


@workspace_app.command("doctor")
def workspace_doctor() -> None:
    """Alias of `pos doctor`."""
    doctor(as_json=False)


# =============================================================== projects
@app.command("init")
def init_cmd(
    path: Path = typer.Argument(Path("."), help="Repository root."),
    project_id: str | None = typer.Option(None, "--id"),
    name: str | None = typer.Option(None),
    prefix: str | None = typer.Option(None, "--prefix", help="Task prefix, e.g. FIN."),
    management_dir: str | None = typer.Option(None, "--management-dir"),
    integrate_agents: bool = typer.Option(
        False,
        "--integrate-agents",
        help="Append a marked managed section to an existing AGENTS.md.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run"),
    register: bool = typer.Option(True, "--register/--no-register"),
) -> None:
    """Add the Project OS management layer to a repository (idempotent, non-destructive)."""
    plan = project_service.init_project(
        path,
        project_id=project_id,
        name=name,
        prefix=prefix,
        management_dir=management_dir,
        integrate_agents=integrate_agents,
        dry_run=dry_run,
    )
    _plan_table(plan, f"Project {'plan (dry run)' if dry_run else 'initialized'}: {path.resolve()}")
    if plan.conflicts():
        err.print(
            "[yellow]Some generated files were modified locally and were not overwritten.[/yellow]"
        )
    if dry_run or not register:
        return
    try:
        _register(path)
    except ConfigError as exc:
        err.print(f"[yellow]not registered:[/yellow] {exc}")


def _register(path: Path) -> None:
    a = get_app()
    root = path.expanduser().resolve()
    cfg = parse_model(ProjectConfig, root / ".projectos" / "config.yaml")
    from projectos.services.workspace_service import ProjectHandle

    a.register(ProjectHandle(cfg.project.id, root, cfg))
    console.print(f"Registered [bold]{cfg.project.id}[/bold] ({cfg.project.task_prefix}) → {root}")


@app.command()
def register(
    path: Path = typer.Argument(...),
    init: bool = typer.Option(False, "--init", help="Initialize first if needed."),
) -> None:
    """Register an initialized repository in the workspace."""
    if not (path / ".projectos" / "config.yaml").exists():
        if not init:
            fail(f"{path} is not initialized; run `pos init {path}` or pass --init")
        project_service.init_project(path)
    _register(path)


@app.command()
def unregister(project: str) -> None:
    """Remove a project from the registry (repository files are untouched)."""
    get_app().unregister(project)
    console.print(f"Unregistered {project}. Repository files were not modified.")


@app.command()
def projects(as_json: bool = typer.Option(False, "--json")) -> None:
    """List registered projects."""
    a = get_app()
    rows = []
    for p in a.registry().projects:
        path = a.machine.project_paths.get(p.id)
        rows.append(
            {
                "id": p.id,
                "name": p.name,
                "prefix": p.task_prefix,
                "path": path,
                "available": bool(path and Path(path).exists()),
            }
        )
    if as_json:
        out_json(rows)
        return
    t = Table(title="Projects")
    for c in ("ID", "Name", "Prefix", "Path"):
        t.add_column(c)
    for r in rows:
        t.add_row(
            str(r["id"]),
            str(r["name"]),
            str(r["prefix"]),
            str(r["path"] or "[red]not on this machine[/red]"),
        )
    console.print(t)


def _status_table(snaps: list[rs.ProjectSnapshot]) -> None:
    t = Table()
    for c in ("Project", "Tasks", "Pending decisions", "Active runs", "Health"):
        t.add_column(c)
    for s in snaps:
        counts = s.counts()
        active = sum(1 for r in s.runs if r["status"] in rs.ACTIVE_RUNS)
        t.add_row(
            s.project_id,
            ", ".join(f"{k}:{v}" for k, v in sorted(counts.items())) or "—",
            str(len(s.decisions)),
            str(active),
            "; ".join(s.health()),
        )
    console.print(t)


@app.command()
def status(
    project: str | None = typer.Argument(None), as_json: bool = typer.Option(False, "--json")
) -> None:
    """Status of all projects, or a detailed report for one."""
    a = get_app()
    if project:
        s = rs.snapshot(a, project)
        if as_json:
            out_json(
                {
                    "project": project,
                    "tasks": dict(s.counts()),
                    "health": s.health(),
                    "pending_decisions": [d.id for d in s.decisions],
                    "runs": [
                        {k: r[k] for k in ("id", "workflow", "status", "task_id")}
                        for r in s.runs[:10]
                    ],
                }
            )
            return
        console.print(rs.project_report(s), markup=False)
        return
    snaps = [rs.snapshot(a, pid) for pid in a.project_ids()]
    if as_json:
        out_json(
            [{"id": s.project_id, "tasks": dict(s.counts()), "health": s.health()} for s in snaps]
        )
        return
    _status_table(snaps)


@app.command()
def report(
    project: str | None = typer.Argument(None),
    write: bool = typer.Option(
        False, "--write", help="Also write to the project's management Reports/."
    ),
) -> None:
    """Evidence-based project report (Markdown)."""
    a = get_app()
    for pid in [project] if project else a.project_ids():
        s = rs.snapshot(a, pid)
        text = rs.project_report(s)
        console.print(text, markup=False)
        if write and s.project:
            p = s.project.mgmt / "Reports" / "Status-Report.md"
            atomic_write(p, text)
            console.print(f"written: {p}")


@app.command()
def onboard(
    project: str,
    agent: bool = typer.Option(
        False, "--agent", help="Also run the read-only onboarding agent workflow."
    ),
) -> None:
    """Read-only repository discovery; writes Reports/Onboarding-Report.md."""
    a = get_app()
    proj = a.project(project)
    d = project_service.discover(proj.root, proj.config.project.management_dir)
    path = project_service.write_onboarding_report(proj, d)
    console.print(f"Onboarding report: {path}")
    if d.candidate_commands:
        console.print("Candidate verification commands (untrusted until you add them):")
        for kind, argv, why in d.candidate_commands:
            console.print(f"  {kind}: {json.dumps(argv)}  ({why})", markup=False)
    if agent:
        orch = Orchestrator(a)
        rid = orch.create_run(project, "onboarding", objective="Repository onboarding")
        mode, st = run_service.dispatch(a, rid, detach=False, orch=orch)
        console.print(f"{rid}: {mode} {st.value if st else ''}")


@app.command()
def configure(
    project: str,
    test_cmd: list[str] = typer.Option(
        [], "--test-cmd", help='JSON argv, e.g. \'["pytest","-q"]\''
    ),
    lint_cmd: list[str] = typer.Option([], "--lint-cmd"),
    typecheck_cmd: list[str] = typer.Option([], "--typecheck-cmd"),
    provider: list[str] = typer.Option([], "--provider", help="role=provider"),
    autonomy: int | None = typer.Option(None, min=0, max=3),
    allow_local_commits: bool | None = typer.Option(
        None, "--allow-local-commits/--no-local-commits"
    ),
    allow_remote_merge: bool | None = typer.Option(
        None,
        "--allow-remote-merge/--no-remote-merge",
        help="Telegram merge for this project (also needs workspace allow_remote_approval).",
    ),
    profile: str | None = typer.Option(
        None, "--profile", help="Default workflow profile: fast | tested | standard | strict."
    ),
    merge_gate: bool | None = typer.Option(
        None,
        "--merge-gate/--no-merge-gate",
        help="Verify the merge result (all checks, all components) before every merge.",
    ),
    merge_cmd: list[str] = typer.Option(
        [], "--merge-cmd", help="Extra JSON argv the merge gate runs (e.g. a build)."
    ),
    agent_access: str | None = typer.Option(
        None,
        "--agent-access",
        help="full | sandboxed | inherit: how freely this project's write steps run agents.",
    ),
    clear_checks: bool = typer.Option(
        False,
        "--clear-checks",
        help="Remove the project-level test/lint/typecheck commands (e.g. when a component "
        "with its own environment replaces them).",
    ),
) -> None:
    """Update a project's .projectos/config.yaml (validated; commands are argv arrays)."""
    a = get_app()
    proj = a.project(project)
    cfg = proj.config.model_copy(deep=True)

    def parse(items: list[str]) -> list[list[str]]:
        out = []
        for i in items:
            try:
                argv = json.loads(i)
            except json.JSONDecodeError:
                fail(f"{i!r} is not a JSON argv array")
            if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
                fail(f"{i!r} must be a non-empty JSON array of strings")
            out.append(argv)
        return out

    if agent_access is not None:
        if agent_access not in ("full", "sandboxed", "inherit"):
            fail("--agent-access must be full, sandboxed or inherit")
        cfg.execution.agent_access = (
            None if agent_access == "inherit" else agent_access  # type: ignore[assignment]
        )
    if clear_checks:
        v = cfg.verification
        v.test_commands, v.lint_commands, v.typecheck_commands = [], [], []
    if test_cmd:
        cfg.verification.test_commands = parse(test_cmd)
    if lint_cmd:
        cfg.verification.lint_commands = parse(lint_cmd)
    if typecheck_cmd:
        cfg.verification.typecheck_commands = parse(typecheck_cmd)
    for spec in provider:
        role, _, prov = spec.partition("=")
        if role not in ROLES or prov not in ADAPTERS:
            fail(f"invalid --provider {spec!r}")
        cfg.agents[role] = AgentAssignment(provider=prov)  # type: ignore[index,arg-type]
    if autonomy is not None:
        cfg.execution.autonomy_level = autonomy
    if allow_local_commits is not None:
        cfg.execution.allow_local_commits = allow_local_commits
    if profile is not None:
        cfg.workflow_profile = profile  # type: ignore[assignment]
    if merge_gate is not None:
        cfg.quality.merge_gate = merge_gate
    if merge_cmd:
        cfg.quality.merge_commands = parse(merge_cmd)
    if allow_remote_merge is not None:
        cfg.telegram.allow_remote_merge = allow_remote_merge
        a.store.audit(
            actor=_actor(),
            channel="cli",
            action="telegram.remote_merge",
            target=project,
            allowed=True,
            detail={"enabled": allow_remote_merge},
        )
    ProjectConfig.model_validate(cfg.model_dump())
    atomic_write(proj.root / ".projectos" / "config.yaml", dump_yaml(cfg))
    console.print(f"{project}: configuration updated")


# =============================================================== tasks
@app.command("tasks")
def tasks_cmd(
    project: str | None = typer.Argument(None),
    status_filter: str | None = typer.Option(None, "--status"),
    all_: bool = typer.Option(False, "--all", help="Include done/cancelled."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List tasks for one or all projects."""
    a = get_app()
    rows = []
    for pid in [project] if project else a.project_ids():
        for t in TaskManager(a.project(pid)).all():
            if status_filter and t.meta.status.value != status_filter:
                continue
            if (
                not all_
                and not status_filter
                and t.meta.status in (TaskStatus.DONE, TaskStatus.CANCELLED)
            ):
                continue
            rows.append(
                {
                    "id": t.id,
                    "project": pid,
                    "title": t.meta.title,
                    "status": t.meta.status.value,
                    "priority": t.meta.priority,
                    "type": t.meta.type,
                }
            )
    if as_json:
        out_json(rows)
        return
    tb = Table(title="Tasks")
    for c in ("ID", "Project", "Status", "Priority", "Title"):
        tb.add_column(c)
    for r in rows:
        tb.add_row(r["id"], r["project"], r["status"], r["priority"], escape(r["title"]))
    console.print(tb)


@task_app.command("show")
def task_show(task_id: str, as_json: bool = typer.Option(False, "--json")) -> None:
    """Show a task."""
    a = get_app()
    proj = a.project_for_task(task_id)
    tm = TaskManager(proj)
    t = tm.load(task_id)
    if as_json:
        out_json({"meta": t.meta.model_dump(mode="json"), "sections": t.sections})
        return
    console.print(tm.task_path(task_id).read_text(encoding="utf-8"), markup=False)


LOG_LIMIT = 12_000


def _read_logs(paths: list[str]) -> str:
    """Log files (or '-' for stdin) as a redacted Markdown block for a task or revision.
    Long logs keep their error lines with context plus the tail (same digest the agents get
    for verification output)."""
    from projectos.core.orchestrator import digest_output

    blocks = []
    for path in paths:
        if path == "-":
            text, name = sys.stdin.read(), "stdin"
        else:
            f = Path(path).expanduser()
            if not f.is_file():
                fail(f"log file not found: {path}")
            text, name = f.read_text(encoding="utf-8", errors="replace"), f.name
        text = redact(text)
        note = ""
        if len(text) > LOG_LIMIT:
            note = f" (long log: error lines and the end, from {len(text):,} characters)"
            text = digest_output(text, LOG_LIMIT)
        blocks.append(f"Log `{name}`{note}, secrets redacted:\n\n```text\n{text.strip()}\n```")
    return "\n\n".join(blocks)


@task_app.command("create")
def task_create(
    project: str,
    title: str = typer.Option(..., "--title", "-t"),
    objective: str = typer.Option("", "--objective"),
    criterion: list[str] = typer.Option(
        [], "--criterion", "-c", help="Acceptance criterion (repeatable)."
    ),
    task_type: str = typer.Option("feature", "--type"),
    priority: str = typer.Option("medium"),
    risk: str = typer.Option("medium"),
    depends: list[str] = typer.Option([], "--depends"),
    ready: bool = typer.Option(False, "--ready", help="Create in 'ready' state (needs criteria)."),
    milestone: str | None = typer.Option(None),
    log: list[str] = typer.Option(
        [], "--log", help="Attach a log file to the task's Context ('-' = stdin). Repeatable."
    ),
) -> None:
    """Create a task file with validated frontmatter."""
    a = get_app()
    t = TaskManager(a.project(project)).create(
        title=title,
        objective=objective,
        task_type=task_type,
        priority=priority,
        risk=risk,
        status="ready" if ready else "backlog",
        acceptance_criteria=criterion,
        dependencies=depends,
        milestone=milestone,
        sections={"Context": _read_logs(log)} if log else None,
    )
    console.print(f"Created {t.id}: {t.meta.title} [{t.meta.status.value}]")


@task_app.command("validate")
def task_validate(
    task_id: str | None = typer.Argument(None),
    project: str | None = typer.Option(None, "--project"),
) -> None:
    """Validate one task, a project's tasks, or all tasks."""
    a = get_app()
    results: dict[str, list[str]] = {}
    if task_id:
        tm = TaskManager(a.project_for_task(task_id))
        results[task_id] = tm.validate(tm.load(task_id))
    else:
        for pid in [project] if project else a.project_ids():
            results.update(TaskManager(a.project(pid)).validate_all())
    bad = {k: v for k, v in results.items() if v}
    for k, v in results.items():
        console.print(f"[{'red' if v else 'green'}]{k}[/] " + ("; ".join(v) if v else "ok"))
    if bad:
        raise typer.Exit(4)


@task_app.command("status")
def task_set_status(task_id: str, new_status: str) -> None:
    """Change a task's status (transition rules enforced)."""
    a = get_app()
    t = TaskManager(a.project_for_task(task_id)).transition(task_id, TaskStatus(new_status))
    console.print(f"{t.id} → {t.meta.status.value}")


# =============================================================== runs
def _start(
    project: str,
    workflow: str,
    objective: str,
    task: str | None,
    detach: bool,
    independent: bool = False,
    providers: list[str] | None = None,
    base: str | None = None,
) -> None:
    a = get_app()
    orch = Orchestrator(a)
    from projectos.services import override_service as ov

    overrides = ov.parse(providers)
    ov.validate(a, a.project(project), overrides)
    if (
        base
        and not git.git(
            a.project(project).root,
            "rev-parse",
            "--verify",
            "-q",
            f"{base}^{{commit}}",
            check=False,
        ).strip()
    ):
        fail(f"{base!r} is not a commit, branch or tag in {project}")
    try:
        rid = orch.create_run(
            project,
            workflow,
            objective=objective,
            task_id=task,
            origin="cli",
            independent=independent,
        )
    except RevisionSuggested as exc:
        # One question before any agent starts: revise the referenced implementation?
        if not sys.stdin.isatty():
            fail(str(exc))
        console.print(escape(str(exc)))
        extra = f" and cancel {exc.task_id} (kept, with a reference)" if exc.task_id else ""
        if not typer.confirm(
            f'Revise {exc.run_id} with "{exc.feedback[:200]}"{extra}?', default=True
        ):
            raise typer.Exit(1) from None
        _revise(exc.run_id, exc.feedback, "auto", exc.task_id, detach)
        return
    if overrides:
        ov.set_for_run(a, rid, overrides, actor=_actor(), channel="cli")
    if base:
        commit = orch.rebase_run(rid, base, actor=_actor())
        console.print(f"{rid}: based on {base} ({commit[:10]}) instead of the project base")
    run = a.store.get_run(rid)
    console.print(
        f"Run [bold]{rid}[/bold] ({workflow}) for {project}"
        + (f", task {run['task_id']}" if run.get("task_id") else "")
    )
    mode, _final = run_service.dispatch(a, rid, detach=detach, orch=orch)
    if mode == "daemon":
        console.print("Submitted to the daemon. Follow with `pos run status " + rid + "`.")
    elif mode == "queued":
        console.print("Queued. Start the daemon (`pos daemon start`) or `pos resume` later.")
    else:
        _print_outcome(a, rid)


def _print_outcome(a: App, rid: str) -> None:
    run = a.store.get_run(rid)
    color = {
        "completed": "green",
        "awaiting_decision": "yellow",
        "awaiting_approval": "yellow",
        "paused": "yellow",
    }.get(run["status"], "red")
    console.print(
        f"{rid}: [{color}]{run['status']}[/{color}]"
        + (f" — {escape(run['error'])}" if run.get("error") else "")
    )
    for d in DecisionManager(a.store).pending():
        if d.run_id == rid:
            console.print(f"  ↳ {d.id} ({d.kind}): {escape(d.question)}")
            for o in d.options:
                console.print(f"      {o.id}: {escape(o.label)}")
            console.print(f"    resolve: pos decide {d.id} --option <id>")


@app.command("run")
def run_cmd(
    project: str = typer.Argument(..., help="Project id (or 'status' RUN-ID)."),
    objective: str | None = typer.Argument(None),
    task: str | None = typer.Option(None, "--task"),
    profile: str | None = typer.Option(
        None, "--profile", "-p", help="fast (default) | tested (+QA) | standard | strict"
    ),
    workflow: str | None = typer.Option(None, "--workflow", help="Explicit workflow name."),
    detach: bool = typer.Option(
        False, "--detach", help="Queue only; do not execute in the foreground."
    ),
    independent: bool = typer.Option(
        False,
        "--independent",
        help="Run even though the task refers to another run's implementation.",
    ),
    provider: list[str] = typer.Option(
        [], "--provider", help="ROLE=PROVIDER for this run only (e.g. developer=codex)."
    ),
    base: str | None = typer.Option(
        None, "--base", help="Branch/commit to build on instead of the project base branch."
    ),
) -> None:
    """Start a run: `pos run <project> "<objective>"` or `pos run <project> --task ID`.

    `pos run status <RUN-ID>` shows a run."""
    if project == "status":
        if not objective:
            fail("usage: pos run status RUN-ID")
        return run_status(objective)  # type: ignore[arg-type]
    if not objective and not task:
        fail("provide an objective or --task")
    a = get_app()
    wf = resolve_workflow(a.workspace, a.project(project).config, profile, workflow)
    _start(project, wf, objective or "", task, detach, independent, provider, base)


@app.command()
def plan(
    project: str,
    objective: str,
    detach: bool = typer.Option(False, "--detach"),
    independent: bool = typer.Option(False, "--independent"),
) -> None:
    """Planning-only workflow (manager + architect, read-only); the task stays ready."""
    _start(project, "planning", objective, None, detach, independent)


def _revise(ref: str, feedback: str, mode: str, replaces: str | None, detach: bool) -> None:
    from projectos.services import revision_service

    a = get_app()
    orch = Orchestrator(a)
    rid = revision_service.revise(
        a, ref, feedback, actor=_actor(), channel="cli", mode=mode, replaces_task=replaces
    )
    run = a.store.get_run(rid)
    cp = Checkpoint.model_validate_json(run["checkpoint"])
    rev = cp.revision or {}
    who = "Developer directly" if rev.get("mode") == "direct" else "via Manager"
    console.print(
        f"Revision {rev.get('number')} of {rev.get('of')} → run [bold]{rid}[/bold] "
        f"({run['workflow']}; {who})"
        f" · task {run.get('task_id') or '—'} · branch {cp.branch}"
    )
    console.print(
        f"worktree {cp.worktree}" + (" (re-attached)" if rev.get("reattached_worktree") else ""),
        markup=False,
    )
    from projectos.services.revision_service import describe

    for e in rev.get("external_changes") or []:
        console.print(f"  kept, not made by Project OS: {describe(e)}", markup=False)
    if replaces:
        console.print(f"{replaces} cancelled (superseded by {rid})")
    mode_, _ = run_service.dispatch(a, rid, detach=detach, orch=orch)
    if mode_ == "daemon":
        console.print("Submitted to the daemon. Follow with `pos run status " + rid + "`.")
    elif mode_ == "queued":
        console.print("Queued. Start the daemon (`pos daemon start`) or `pos resume` later.")
    else:
        _print_outcome(a, rid)


@app.command()
def revise(
    ref: str = typer.Argument(..., help="Run id (or task id) of the implementation to revise."),
    feedback: str = typer.Argument(..., help="The correction you want."),
    manager: bool = typer.Option(
        False, "--manager", help="Let the Manager interpret the feedback first."
    ),
    direct: bool = typer.Option(
        False, "--direct", help="Send the feedback straight to the Developer."
    ),
    replaces: str | None = typer.Option(
        None, "--replaces", help="Cancel this task: it only asked for this correction."
    ),
    detach: bool = typer.Option(False, "--detach"),
    log: list[str] = typer.Option(
        [], "--log", help="Attach a log file to the feedback ('-' = stdin). Repeatable."
    ),
) -> None:
    """Request corrections to an existing implementation (same task, branch and worktree).

    Previous verification and approval are invalidated; the revision is verified again and
    ends at a new integration request. Works for runs awaiting approval, completed, or rejected
    (while the branch exists)."""
    if manager and direct:
        fail("use either --manager or --direct")
    if log:
        feedback = f"{feedback}\n\n{_read_logs(log)}"
    _revise(
        ref, feedback, "manager" if manager else "direct" if direct else "auto", replaces, detach
    )


@app.command()
def review(
    project: str,
    task: str | None = typer.Argument(None),
    detach: bool = typer.Option(False, "--detach"),
) -> None:
    """Independent read-only code review (optionally focused on a task)."""
    obj = f"Independent review of {task}" if task else "Independent review of the repository"
    _start(project, "code-review", obj, None, detach)


@app.command()
def ask(
    project: str, role: str, question: str, as_json: bool = typer.Option(False, "--json")
) -> None:
    """Read-only consultation with a role (never modifies files)."""
    if role not in ROLES:
        fail(f"unknown role {role!r}; roles: {', '.join(ROLES)}")
    a = get_app()
    result = asyncio.run(Orchestrator(a).ask(project, role, question))
    if as_json:
        out_json(result.model_dump(mode="json"))
        return
    console.print(f"[bold]{role}[/bold] → {result.status.value}: {escape(result.summary)}")
    if result.details:
        console.print(result.details, markup=False)
    if result.status.value not in ("success",):
        raise typer.Exit(1)


def _needs_attention(a: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Runs still worth looking at: active or awaiting a human, plus stopped runs (blocked,
    failed, interrupted) that are the latest attempt of a task that is not done."""
    from projectos.core.task_manager import TaskManager

    latest: dict[tuple[str, str], str] = {}
    for r in rows:  # newest first
        if r.get("task_id"):
            latest.setdefault((r["project"], r["task_id"]), r["id"])
    done: dict[str, set[str]] = {}

    def task_closed(project: str, task_id: str) -> bool:
        if project not in done:
            try:
                done[project] = {
                    t.meta.id
                    for t in TaskManager(a.project(project)).all()
                    if t.meta.status.value in ("done", "cancelled")
                }
            except Exception:  # an unreadable project still lists its runs
                done[project] = set()
        return task_id in done[project]

    out = []
    for r in rows:
        if r["status"] in ("completed", "cancelled"):
            continue
        if r["status"] in ("blocked", "failed") and r.get("task_id"):
            key = (r["project"], r["task_id"])
            if latest.get(key) != r["id"] or task_closed(*key):
                continue  # superseded by a newer run, or the task is finished
        out.append(r)
    return out


@app.command()
def runs(
    project: str | None = typer.Option(None, "--project"),
    limit: int = typer.Option(20),
    show_all: bool = typer.Option(
        False, "--all", help="Full history, including completed, cancelled and superseded runs."
    ),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List runs that need attention (active, awaiting you, or stopped). --all: full history."""
    a = get_app()
    if show_all:
        rows = a.store.list_runs(project=project, limit=limit)
        hidden = 0
    else:
        everything = a.store.list_runs(project=project, limit=5000)
        shown = _needs_attention(a, everything)
        hidden = len(everything) - len(shown)
        rows = shown[:limit]
    if as_json:
        out_json(
            [
                {
                    k: r[k]
                    for k in (
                        "id",
                        "project",
                        "workflow",
                        "task_id",
                        "status",
                        "updated_at",
                        "error",
                    )
                }
                for r in rows
            ]
        )
        return
    t = Table(title="Runs")
    for c in ("Run", "Project", "Workflow", "Task", "Status", "Updated", "Note"):
        t.add_column(c)
    for r in rows:
        t.add_row(
            r["id"],
            r["project"],
            r["workflow"],
            r.get("task_id") or "—",
            r["status"],
            r["updated_at"],
            escape((r.get("error") or "")[:60]),
        )
    console.print(t)
    if hidden:
        console.print(f"[dim]{hidden} finished or superseded runs hidden — pos runs --all[/dim]")


def run_status(run_id: str, as_json: bool = False) -> None:
    a = get_app()
    run = a.store.get_run(run_id)
    cp = Checkpoint.model_validate_json(run["checkpoint"])
    if as_json:
        out_json(
            {
                **{k: v for k, v in run.items() if k != "checkpoint"},
                "checkpoint": cp.model_dump(mode="json"),
            }
        )
        return
    console.print(
        f"[bold]{run_id}[/bold] {run['project']} · {run['workflow']} · task "
        f"{run.get('task_id') or '—'}"
    )
    console.print(
        f"status: {run['status']} · state: {cp.state} · agent calls: "
        f"{cp.agent_calls} · repairs: {cp.repair_iterations} · review rejections: "
        f"{cp.review_iterations}"
    )
    if cp.providers:
        console.print("providers: " + ", ".join(f"{r}={p}" for r, p in cp.providers.items()))
    if cp.branch:
        console.print(f"branch: {cp.branch} · worktree: {cp.worktree}")
    if run.get("error"):
        console.print(f"note: {escape(run['error'])}")
    _print_outcome(a, run_id)


@app.command()
def logs(
    run_id: str, full: bool = typer.Option(False, "--full", help="Print agent stdout logs too.")
) -> None:
    """What happened in a run: outcome, steps, agent results, verification, diagnostics."""
    a = get_app()
    run = a.store.get_run(run_id)
    cp = Checkpoint.model_validate_json(run["checkpoint"])
    console.print(
        f"[bold]{run_id}[/bold] {run['project']} · {run['workflow']} · task "
        f"{run.get('task_id') or '—'} · [bold]{run['status']}[/bold] at {cp.state}"
        + (" · " + ", ".join(f"{r}={p}" for r, p in cp.providers.items()) if cp.providers else "")
    )
    if run.get("error"):
        console.print(f"[yellow]reason:[/yellow] {escape(run['error'])}")
    console.print("\n[bold]Steps[/bold]")
    for t in a.store.transitions(run_id):
        console.print(f"  {t['at'][11:19]}  {t['from_state']} --{t['outcome']}--> {t['to_state']}")
    console.print("\n[bold]Agent invocations[/bold]")
    results = {k: v for k, v in cp.last_results.items() if not k.startswith("__")}
    for inv in a.store.invocations(run_id):
        cost = "unknown" if inv["cost_usd"] is None else f"${inv['cost_usd']:.4f}"
        console.print(
            f"  #{inv['id']} {inv['state']} · {inv['role']} via {inv['provider']} → "
            f"{inv['status']} (cost {cost})"
            + (f" — {escape(inv['error'])}" if inv.get("error") else "")
        )
        if full and inv.get("stdout_path") and Path(inv["stdout_path"]).exists():
            console.print(
                Path(inv["stdout_path"]).read_text(encoding="utf-8")[-5000:], markup=False
            )
    for name, r in results.items():
        console.print(f"  [dim]{name} (latest): {escape(str(r.get('summary', ''))[:300])}[/dim]")
        for q in r.get("quarantined", []):
            console.print(
                f"  [yellow]agent-written record reverted, kept as evidence:[/yellow] {q}"
            )
    if cp.verification:
        console.print("\n[bold]Verification (executed by Project OS)[/bold]")
        for v in cp.verification:
            if v.get("skipped"):
                state = f"SKIPPED — {v['skipped']}"
            elif v.get("preexisting"):
                state = f"exit {v.get('exit_code')} — {v['preexisting']}"
            elif v.get("restored"):
                state = "restored tool side effects: " + ", ".join(v["restored"])
            else:
                state = f"exit {v.get('exit_code')}"
            console.print(f"  [{v.get('batch')}] {escape(str(v.get('command')))} → {state}")
            if v.get("exit_code") not in (0, None) and v.get("output_tail"):
                console.print(
                    "\n".join("      " + ln for ln in str(v["output_tail"]).splitlines()[:25]),
                    markup=False,
                )
    if cp.branch:
        console.print(f"\nbranch {cp.branch} · worktree {cp.worktree}")
    console.print(f"raw logs: {a.paths.runs_dir / run_id}")


@app.command()
def pause(run_id: str) -> None:
    """Pause a run at the next safe checkpoint."""
    console.print(f"{run_id}: {run_service.pause(get_app(), run_id)}")


@app.command()
def cancel(run_id: str) -> None:
    """Cancel a run (terminates its subprocesses)."""
    console.print(f"{run_id}: {run_service.cancel(get_app(), run_id)}")


@app.command()
def resume(
    run_id: str,
    detach: bool = typer.Option(False, "--detach"),
    from_state: str | None = typer.Option(
        None, "--from", help="Blocked runs: continue at this state (where it stopped or next)."
    ),
    provider: list[str] = typer.Option(
        [], "--provider", help="ROLE=PROVIDER for this run only (e.g. developer=codex)."
    ),
    base: str | None = typer.Option(
        None,
        "--base",
        help="Re-cut the run's branch from this branch/commit first (only before any work).",
    ),
    accept_secrets: bool = typer.Option(
        False,
        "--accept-secrets",
        help="With --from: confirm the lines the secret scan flagged are not secrets "
        "(e.g. test fixtures). Bound to those exact lines.",
    ),
) -> None:
    """Resume a paused/interrupted run, or continue a blocked run with --from STATE."""
    a = get_app()
    orch = Orchestrator(a)
    if base:
        commit = orch.rebase_run(run_id, base, actor=_actor())
        console.print(f"{run_id}: branch re-cut from {base} ({commit[:10]})")
    if provider:
        from projectos.services import override_service as ov

        ov.set_for_run(a, run_id, ov.parse(provider), actor=_actor(), channel="cli")
        console.print(f"{run_id}: providers for this run: {', '.join(provider)}")
    if from_state:
        msg = orch.resume_from(run_id, from_state, actor=_actor(), accept_secrets=accept_secrets)
        console.print(f"{run_id}: {msg}")
    elif accept_secrets:
        raise typer.BadParameter("--accept-secrets needs --from (e.g. --from integration)")
    elif a.store.get_run(run_id)["status"] != RunStatus.QUEUED.value:
        orch.request_resume(run_id)
    mode, _ = run_service.dispatch(a, run_id, detach=detach, orch=orch)
    if mode == "foreground":
        _print_outcome(a, run_id)
    else:
        console.print(f"{run_id}: {mode}")


# =============================================================== decisions
@app.command()
def decisions(
    project: str | None = typer.Option(None, "--project"),
    all_: bool = typer.Option(False, "--all"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List pending decisions and approvals."""
    a = get_app()
    dm = DecisionManager(a.store)
    items = a.store.list_decisions(status=None, project=project) if all_ else dm.pending(project)
    if as_json:
        out_json([d.model_dump(mode="json") for d in items])
        return
    t = Table(title="Decisions")
    for c in ("ID", "Kind", "Project", "Run", "Status", "Question", "Options"):
        t.add_column(c)
    for d in items:
        t.add_row(
            d.id,
            d.kind,
            d.project,
            d.run_id or "—",
            d.status.value,
            escape(d.question),
            ", ".join(o.id for o in d.options),
        )
    console.print(t)


@decision_app.command("show")
def decision_show(decision_id: str, as_json: bool = typer.Option(False, "--json")) -> None:
    """Show a decision request."""
    d = DecisionManager(get_app().store).get(decision_id)
    if as_json:
        out_json(d.model_dump(mode="json"))
        return
    console.print(
        f"[bold]{d.id}[/bold] ({d.kind}, {d.status.value}) — {d.project} "
        f"{d.task_id or ''} {d.run_id or ''}"
    )
    console.print(escape(d.question))
    if d.context:
        console.print(d.context, markup=False)
    for o in d.options:
        console.print(
            f"  [bold]{o.id}[/bold]: {escape(o.label)}"
            + (f" — {escape(o.consequences)}" if o.consequences else "")
            + (f" (trade-offs: {escape(o.tradeoffs)})" if o.tradeoffs else "")
        )
    if d.recommendation:
        console.print(f"recommendation: {escape(d.recommendation)}")
    if d.resolved_option:
        console.print(f"resolved: {d.resolved_option} by {d.resolved_by} at {d.resolved_at}")


def _actor() -> str:
    return f"local:{os.environ.get('USER', '?')}"


@app.command()
def decide(
    decision_id: str,
    option: str = typer.Option(..., "--option", "-o"),
    note: str | None = typer.Option(None, "--note"),
    no_continue: bool = typer.Option(
        False, "--no-continue", help="Record only; do not continue the run here."
    ),
) -> None:
    """Resolve a decision or integration approval; the run continues from the recorded state.

    For integration approvals: `merge` (approve + merge now), `approve` (merge later), `reject`."""
    from projectos.services import integration_service as integ

    a = get_app()
    d = Orchestrator(a).decisions.get(decision_id)
    if d.kind == "approval" and d.run_id and option == "merge":
        try:
            console.print(integ.merge(a, d.run_id, actor=_actor()))
        except integ.NeedsSync as exc:
            console.print(escape(str(exc)))
            console.print("Starting the update now (no merge happened).")
            _sync(d.run_id, "", detach=True)
        return
    if d.kind == "approval" and d.run_id and option == "reject":
        console.print(integ.reject(a, d.run_id, actor=_actor(), note=note))
        return
    orch = Orchestrator(a)
    d = orch.resolve_decision(decision_id, option, actor=_actor(), channel="cli", note=note)
    console.print(f"{d.id} resolved: {option}")
    if d.run_id and not no_continue:
        run = a.store.get_run(d.run_id)
        if run["status"] == RunStatus.QUEUED.value:
            mode, _ = run_service.dispatch(a, d.run_id, detach=False, orch=orch)
            if mode == "foreground":
                _print_outcome(a, d.run_id)
            else:
                console.print(f"{d.run_id}: {mode}")


@app.command()
def approve(decision_id: str, note: str | None = typer.Option(None, "--note")) -> None:
    """Approve a decision/integration without merging (`pos merge RUN` merges later).
    Accepts the DEC id or the run id (its pending integration approval)."""
    if decision_id.upper().startswith("RUN-"):
        cp = get_app().store.run_checkpoint(decision_id.upper())
        if not cp.pending_decision_id:
            fail(f"{decision_id.upper()} has no pending approval")
        decision_id = str(cp.pending_decision_id).split(",")[0]
    decide(decision_id, option="approve", note=note, no_continue=False)


# =============================================================== integration
@app.command()
def changes(
    run_id: str | None = typer.Argument(None, help="Run id; omit to list runs to integrate."),
    show_diff: bool = typer.Option(False, "--diff", help="Print the full diff."),
) -> None:
    """Inspect completed changes: files, diff summary, commits, verification, integration."""
    from projectos.services import integration_service as integ

    a = get_app()
    if run_id is None:
        rows = [
            r
            for r in a.store.list_runs(limit=200)
            if r["status"] == RunStatus.AWAITING_APPROVAL.value
            or (r["status"] == RunStatus.COMPLETED.value and r.get("task_id"))
        ]
        shown = 0
        for r in rows:
            ch = integ.changes(a, r["id"])
            if ch.merged or not ch.files:
                continue
            shown += 1
            console.print(
                f"{ch.run_id} {ch.project} {ch.task_id or ''} · {len(ch.files)} file(s) · "
                f"integration: {ch.integration or ch.status} · branch {ch.branch}"
            )
        if not shown:
            console.print("no unmerged completed changes")
        return
    ch = integ.changes(a, run_id)
    console.print(
        f"[bold]{ch.run_id}[/bold] {ch.project} · task {ch.task_id or '—'} · run {ch.status} · "
        f"integration [bold]{ch.integration or '—'}[/bold]"
        + (" · [green]merged[/green]" if ch.merged else "")
    )
    console.print(f"branch {ch.branch} → target {ch.target}")
    if ch.revision:
        console.print(
            f"revision {ch.revision.get('number')} of {ch.revision.get('of')}: "
            f"{ch.revision.get('feedback', '')[:300]}",
            markup=False,
        )
    if ch.superseded_by:
        console.print(f"[yellow]superseded by revision {ch.superseded_by}[/yellow]")
    for e in ch.external:
        console.print(f"  not made by Project OS (uncommitted, not merged): {e}", markup=False)
    if ch.modified_since_verification:
        console.print("[red]worktree changed after verification — merge will be refused[/red]")
    console.print("\n[bold]Commits[/bold]")
    console.print("\n".join("  " + c for c in ch.commits) or "  (uncommitted)", markup=False)
    console.print("\n[bold]Diff summary[/bold]")
    console.print(ch.stat or "  (no changes)", markup=False)
    console.print("\n[bold]Verification[/bold]")
    console.print("\n".join("  " + v for v in ch.verification) or "  none", markup=False)
    if ch.pending_decision:
        console.print(
            f"\nmerge: pos merge {run_id} · approve only: pos approve {ch.pending_decision} · "
            f'revise: pos revise {run_id} "<feedback>" · reject: pos reject {run_id}'
        )
    elif ch.integration == "approved" and not ch.merged:
        console.print(f"\nmerge: pos merge {run_id}")
    if show_diff:
        console.print(integ.diff(a, run_id), markup=False)


@app.command()
def merge(run_id: str) -> None:
    """Merge an approved (or awaiting) run branch into the target branch. Never pushes.

    Refuses on conflicts, a dirty main checkout, a checkout on another branch, or changes made
    after verification."""
    from projectos.services import integration_service as integ

    try:
        console.print(integ.merge(get_app(), run_id, actor=_actor()))
    except integ.NeedsSync as exc:
        console.print(escape(str(exc)))
        console.print("Starting the sync now (no merge happened).")
        _sync(run_id.upper(), "", detach=True)


def _sync(run_id: str, note: str, detach: bool) -> None:
    from projectos.services import revision_service

    a = get_app()
    rid = revision_service.revise(a, run_id, note, actor=_actor(), channel="cli", sync=True)
    cp = Checkpoint.model_validate_json(a.store.get_run(rid)["checkpoint"])
    info = (cp.revision or {}).get("sync") or {}
    if info.get("conflicts"):
        console.print(
            f"{rid}: merged {info['target']} into {cp.branch}; the Developer resolves "
            f"{', '.join(info['conflicts'])}",
            markup=False,
        )
    else:
        console.print(
            f"{rid}: merged {info.get('target')} into {cp.branch} without code conflicts; "
            "re-verifying (no agent call)",
            markup=False,
        )
    mode_, _ = run_service.dispatch(a, rid, detach=detach, orch=Orchestrator(a))
    if mode_ == "daemon":
        console.print(f"Submitted to the daemon. You approve again when {rid} is verified.")
    elif mode_ != "queued":
        _print_outcome(a, rid)


@app.command("update")
def update_branch(
    run_id: str = typer.Argument(..., help="Run whose branch is behind the target branch."),
    note: str = typer.Argument("", help="Optional extra instruction for the Developer."),
    detach: bool = typer.Option(False, "--detach"),
) -> None:
    """Bring a run's branch up to date with the target branch. Project OS merges it in itself
    (Knowledge-doc conflicts keep both sides); with no code conflicts it only re-verifies,
    otherwise the Developer resolves just the conflicting files. Ends at a new approval."""
    _sync(run_id.upper(), note, detach)


@app.command()
def reject(run_id: str, note: str | None = typer.Option(None, "--note")) -> None:
    """Reject a run's changes (not integrated; task returns to ready; branch kept)."""
    from projectos.services import integration_service as integ

    console.print(integ.reject(get_app(), run_id, actor=_actor(), note=note))


@app.command("worktrees")
def worktrees_cmd(as_json: bool = typer.Option(False, "--json")) -> None:
    """Run worktrees with their state and whether cleanup may remove them."""
    from dataclasses import asdict

    from projectos.services import integration_service as integ

    items = integ.worktrees(get_app())
    if as_json:
        out_json([asdict(w) for w in items])
        return
    t = Table(title="Run worktrees")
    for c in ("Run", "Project", "Run status", "Branch", "Dirty", "Commits", "Merged", "Cleanup"):
        t.add_column(c)
    for w in items:
        t.add_row(
            w.run_id,
            w.project,
            w.run_status,
            w.branch or "—",
            "yes" if w.dirty else "no",
            str(w.commits),
            "yes" if w.merged else "no",
            ("[green]removable[/green] " if w.removable else "[yellow]keep[/yellow] ")
            + escape(w.reason),
        )
    console.print(t)


@app.command()
def cleanup(
    completed: bool = typer.Option(
        False, "--completed", help="Remove removable worktrees of finished runs."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Only show what would happen."),
    include_uncommitted: bool = typer.Option(
        False,
        "--include-uncommitted",
        help="Also remove finished runs' worktrees with uncommitted changes (explicit).",
    ),
) -> None:
    """Remove worktrees of finished runs. Dry run unless --completed is given.

    Active/paused/awaiting runs and uncommitted work are always kept (unless
    --include-uncommitted). Committed work stays on its branch; only fully merged branches are
    deleted (git branch -d)."""
    from projectos.services import integration_service as integ

    apply = completed and not dry_run
    for line in integ.cleanup(get_app(), apply=apply, include_uncommitted=include_uncommitted):
        console.print(line)
    if not apply:
        console.print("(dry run — use `pos cleanup --completed` to apply)")


# =============================================================== obsidian / sync
@app.command()
def sync() -> None:
    """Regenerate task indexes, dashboards, and vault project links."""
    for line in obsidian.sync(get_app()):
        console.print(f"• {line}")


@app.command()
def dashboard() -> None:
    """Regenerate and print the portfolio dashboard."""
    a = get_app()
    obsidian.sync(a)
    console.print(
        (a.workspace_root / "Portfolio" / "Dashboard.md").read_text(encoding="utf-8"), markup=False
    )


@obsidian_app.command("doctor")
def obsidian_doctor() -> None:
    """Check vault structure and project links."""
    bad = False
    for name, ok, detail in obsidian.doctor(get_app()):
        bad |= not ok
        console.print(
            f"[{'green' if ok else 'red'}]{'ok ' if ok else 'BAD'}[/] {name} "
            f"[dim]{escape(detail)}[/dim]"
        )
    if bad:
        raise typer.Exit(1)


# =============================================================== maintenance
@app.command()
def migrate(
    project: str | None = typer.Argument(None),
    dry_run: bool = typer.Option(False, "--dry-run"),
    move_management: bool = typer.Option(
        False,
        "--move-management",
        help="Relocate the management directory to the default .projectos/management/.",
    ),
    to: str = typer.Option(".projectos/management", "--to", help="Target for --move-management."),
    ref: list[str] = typer.Option(
        [], "--ref", help="Extra repo files whose path references to update (repeatable)."
    ),
) -> None:
    """Template migrations; with --move-management, relocate the management directory."""
    a = get_app()
    for pid in [project] if project else a.project_ids():
        proj = a.project(pid)
        if move_management:
            active = [
                r["id"] for r in a.store.list_runs(project=pid, statuses=list(rs.ACTIVE_RUNS))
            ]
            if active:
                fail(f"{pid} has active runs ({', '.join(active)}); finish or cancel them first")
            for line in project_service.move_management(
                proj.root, to, reference_files=ref, dry_run=dry_run
            ):
                console.print(f"{pid}: {'would ' if dry_run else ''}{line}")
            if not dry_run:
                a.reload()
                obsidian.sync(a)
                console.print(f"{pid}: vault links refreshed")
            continue
        manifest, plan_ = project_service.migration_plan(proj.root)
        console.print(
            f"{pid}: template v{manifest.get('template_version', '?')} → v{TEMPLATE_VERSION}"
        )
        _plan_table(plan_, f"{pid} migration {'(dry run)' if dry_run else ''}")
        if not dry_run:
            templating.apply(plan_, kind="project")


@hooks_app.command("install")
def hooks_install(project: str | None = typer.Argument(None)) -> None:
    """Install the validation pre-commit hook (refuses to overwrite foreign hooks)."""
    root = get_app().project(project).root if project else Path.cwd()
    console.print(f"installed {hooks.install(root)}")


@hooks_app.command("uninstall")
def hooks_uninstall(project: str | None = typer.Argument(None)) -> None:
    """Remove the Project OS pre-commit hook (only if it is ours)."""
    root = get_app().project(project).root if project else Path.cwd()
    console.print("removed" if hooks.uninstall(root) else "no Project OS hook installed")


@hooks_app.command("run")
def hooks_run(repo: Path = typer.Option(Path("."), "--repo")) -> None:
    """Validate config and task files of a repository (used by the hook)."""
    from projectos.services.workspace_service import ProjectHandle

    root = repo.resolve()
    cfg_path = root / ".projectos" / "config.yaml"
    if not cfg_path.exists():
        return
    cfg = parse_model(ProjectConfig, cfg_path)
    problems = {
        k: v
        for k, v in TaskManager(ProjectHandle(cfg.project.id, root, cfg)).validate_all().items()
        if v
    }
    for k, v in problems.items():
        err.print(f"{k}: {'; '.join(v)}")
    if problems:
        raise typer.Exit(4)


@app.command()
def policies() -> None:
    """Show which policies are enforced, delegated, or advisory."""
    t = Table(title="Policies")
    for c in ("Policy", "Enforcement", "Detail"):
        t.add_column(c)
    for name, kind, detail in POLICY_CATALOG:
        t.add_row(name, kind, detail)
    console.print(t)


@app.command()
def workflows() -> None:
    """List available workflows."""
    a = get_app()
    for name in builtin_workflows():
        wf = load_workflow(name, None, a.workspace_root)
        console.print(f"[bold]{name}[/bold] v{wf.version} — {wf.description}")


# =============================================================== knowledge
knowledge_app = typer.Typer(
    help="Consolidate legacy/AI-generated docs into project knowledge (dry-run by default).",
    no_args_is_help=True,
)
app.add_typer(knowledge_app, name="knowledge")


@knowledge_app.command("scan")
def knowledge_scan(
    project: str,
    exclude: list[str] = typer.Option([], "--exclude", help="Glob to skip (repeatable)."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Read-only deterministic scan and classification of documentation files."""
    from dataclasses import asdict

    from projectos.services import knowledge_service as ks

    docs = ks.scan(get_app().project(project), exclude)
    if as_json:
        out_json([asdict(d) for d in docs])
        return
    t = Table(title=f"{project}: {len(docs)} documentation files")
    for c in ("Class", "Path", "Reason"):
        t.add_column(c)
    for d in sorted(docs, key=lambda d: (d.classification, d.path)):
        t.add_row(d.classification, d.path, escape(d.reason))
    console.print(t)


@knowledge_app.command("consolidate")
def knowledge_consolidate(
    project: str,
    apply: bool = typer.Option(
        False, "--apply", help="Execute the proposal (one batch approval). Default: dry run."
    ),
    proposal: str | None = typer.Option(None, "--proposal", help="Proposal id (default latest)."),
    no_agent: bool = typer.Option(
        False, "--no-agent", help="Deterministic rules only (no model call)."
    ),
    exclude: list[str] = typer.Option([], "--exclude"),
    keep: list[str] = typer.Option(
        [], "--keep", help="With --apply: keep this proposed file (repeatable)."
    ),
) -> None:
    """Dry run: build a proposal. --apply: archive, extract knowledge, remove originals."""
    from projectos.services import knowledge_service as ks

    a = get_app()
    proj = a.project(project)
    if apply:
        p = ks.apply_proposal(a, proj, proposal, keep)
        r = p["result"]
        console.print(
            f"{p['id']} applied: {len(r['removed'])} archived+removed, {len(r['skipped'])} "
            f"skipped, {len(r['broken_links'])} broken link(s)."
        )
        for k in r["knowledge"]:
            console.print(f"  knowledge: {escape(k)}")
        report = ks.archive_root(a, project) / "Consolidation-Reports" / f"{p['id']}-report.md"
        console.print(
            f"report: {report}\nreview staged removals with `git status`; restore "
            f"with `pos knowledge restore {project} {p['id']}`"
        )
        return
    p = ks.create_proposal(a, proj, use_agent=not no_agent, excludes=exclude)
    console.print(ks.proposal_markdown(p), markup=False)
    console.print(
        f"Proposal saved: "
        f"{ks.archive_root(a, project) / 'Consolidation-Reports' / (p['id'] + '.md')}"
    )


@knowledge_app.command("archive")
def knowledge_archive(
    project: str,
    paths: list[str] = typer.Argument(..., help="Repository-relative paths."),
    reason: str = typer.Option("manually archived", "--reason"),
    remove: bool = typer.Option(False, "--remove", help="Remove originals after verification."),
) -> None:
    """Archive specific files into the workspace Archive (copy; --remove to also delete)."""
    from projectos.services import knowledge_service as ks

    a = get_app()
    for e in ks.archive_paths(a, a.project(project), paths, reason, remove=remove):
        console.print(
            f"{e['id']}: {e['original_path']} → {e['archive_path']}"
            + (" (removed)" if e["removed"] else "")
        )


@knowledge_app.command("restore")
def knowledge_restore(project: str, ident: str) -> None:
    """Restore an archived file (ARC-…) or a whole batch (CON-…/MAN-…)."""
    from projectos.services import knowledge_service as ks

    a = get_app()
    restored = ks.restore(a, a.project(project), ident)
    console.print(f"restored {len(restored)} file(s)")
    for r in restored:
        console.print(f"  {r}")


@knowledge_app.command("list")
def knowledge_list(project: str) -> None:
    """List archive manifest entries."""
    from projectos.services import knowledge_service as ks

    for e in ks.load_manifest(get_app(), project):
        state = "restored" if e.get("restored_at") else ("removed" if e["removed"] else "copied")
        console.print(
            f"{e['id']} [{e['batch']}] {e['original_path']} ({e['classification']}, {state})"
        )


# =============================================================== providers
providers_app = typer.Typer(help="Agent provider adapters.", no_args_is_help=True)
app.add_typer(providers_app, name="providers")


@providers_app.command("list")
def providers_list(as_json: bool = typer.Option(False, "--json")) -> None:
    """Show installed providers, versions, capabilities, and sandbox model."""
    rows = _provider_rows()
    if as_json:
        out_json(rows)
        return
    for r in rows:
        caps = ", ".join(k for k, v in r["capabilities"].items() if v) or "—"
        console.print(
            f"{r['provider']}: {'installed' if r['available'] else 'missing'} "
            f"{r['version'] or ''}\n  sandbox: {r['sandbox']}\n  capabilities: {caps}"
            + (f"\n  notes: {'; '.join(r['notes'])}" if r["notes"] else ""),
            markup=False,
        )


@providers_app.command("status")
def providers_status(as_json: bool = typer.Option(False, "--json")) -> None:
    """Usage per provider from Project OS's own invocation records, plus availability and
    known rate-limit resets. Remaining subscription quota is never estimated."""
    from projectos.core.routing import ProviderRouter, installed

    a = get_app()
    router = ProviderRouter(a.store)
    rows = a.store._conn.execute(
        "SELECT provider, COUNT(*) n, "
        "SUM(CASE WHEN status IN ('success','review_approved','review_rejected',"
        "'decision_required') THEN 1 ELSE 0 END) ok, "
        "SUM(CASE WHEN status IN ('rate_limited') THEN 1 ELSE 0 END) limited, "
        "SUM(CASE WHEN finished_at IS NOT NULL THEN "
        "(julianday(finished_at)-julianday(started_at))*86400 ELSE 0 END) secs, "
        "SUM(cost_usd) cost, MAX(started_at) last, "
        "GROUP_CONCAT(usage, '\x1f') usages FROM invocations GROUP BY provider"
    ).fetchall()
    stats = {r["provider"]: dict(r) for r in rows}
    out: list[dict[str, Any]] = []
    for name in ADAPTERS:
        r = stats.get(name, {})
        tokens_in = tokens_out = reported = 0
        for u in (r.get("usages") or "").split("\x1f"):
            try:
                d = json.loads(u) if u else None
            except json.JSONDecodeError:
                d = None
            if isinstance(d, dict):
                reported += 1
                tokens_in += int(d.get("input_tokens") or 0)
                tokens_out += int(d.get("output_tokens") or 0)
        lim = router.limit(name)
        n = int(r.get("n") or 0)
        out.append(
            {
                "provider": name,
                "installed": installed(name),
                "available": installed(name) and lim is None,
                "rate_limited_until": lim["until"] if lim else None,
                "limit_message": lim["message"] if lim else None,
                "invocations": n,
                "succeeded": int(r.get("ok") or 0),
                "failed": n - int(r.get("ok") or 0),
                "rate_limited_calls": int(r.get("limited") or 0),
                "duration_seconds": round(float(r.get("secs") or 0)),
                "reported_cost_usd": round(r["cost"], 4) if r.get("cost") is not None else None,
                "reported_tokens": {
                    "input": tokens_in,
                    "output": tokens_out,
                    "calls_reporting": reported,
                }
                if reported
                else None,
                "last_used": r.get("last"),
            }
        )
    if as_json:
        out_json(out)
        return
    t = Table(title="Providers (Project OS invocations)")
    for col in (
        "Provider",
        "Available",
        "Calls",
        "OK",
        "Failed",
        "Time",
        "Tokens in/out",
        "Reported cost",
        "Rate limit",
    ):
        t.add_column(col)
    for o in out:
        if o["provider"] == "mock" and not o["invocations"]:
            continue
        tok = o["reported_tokens"]
        t.add_row(
            o["provider"],
            "yes" if o["available"] else ("not installed" if not o["installed"] else "no"),
            str(o["invocations"]),
            str(o["succeeded"]),
            str(o["failed"]),
            f"{o['duration_seconds'] // 60}m{o['duration_seconds'] % 60:02d}s",
            f"{tok['input']:,}/{tok['output']:,}" if tok else "unknown",
            f"${o['reported_cost_usd']}" if o["reported_cost_usd"] is not None else "unknown",
            f"until {o['rate_limited_until']}" if o["rate_limited_until"] else "—",
        )
    console.print(t)
    ws = a.workspace
    console.print("[bold]Routing[/bold] (workspace; projects may override)")
    for role, asg in ws.agents.items():
        pool = ", ".join(f"{p} {w}" for p, w in asg.pool().items())
        fb = ", ".join(asg.fallbacks()) or "—"
        console.print(f"  {role}: {pool}  · fallback: {fb}")
    console.print(
        "[dim]Remaining subscription quota is not reported by the CLIs and is not "
        "estimated. Reported cost is the provider's figure (notional on "
        "subscriptions).[/dim]"
    )


@providers_app.command("override")
def providers_override(
    target: str = typer.Argument(..., help="RUN-id (this run) or task id (its future runs)."),
    specs: list[str] = typer.Argument(..., help="ROLE=PROVIDER … (PROVIDER 'auto' clears)."),
) -> None:
    """Choose a provider for one run or task without changing global configuration."""
    from projectos.services import override_service as ov

    a = get_app()
    overrides = ov.parse(specs)
    if target.upper().startswith("RUN-"):
        cp = ov.set_for_run(a, target.upper(), overrides, actor=_actor(), channel="cli")
        console.print(f"{target.upper()}: {cp.provider_overrides or 'weighted routing'}")
    else:
        prov = ov.set_for_task(a, target.upper(), overrides, actor=_actor(), channel="cli")
        console.print(f"{target.upper()}: {prov or 'weighted routing'} (applies to its runs)")


autopilot_app = typer.Typer(
    help="Autopilot: the daemon starts eligible to-do tasks itself; you answer decisions "
    "and approve.",
    no_args_is_help=True,
)
app.add_typer(autopilot_app, name="autopilot")


def _set_autopilot(project: str, **changes: Any) -> None:
    a = get_app()
    proj = a.project(project)
    cfg = proj.config.model_copy(deep=True)
    for k, v in changes.items():
        if v is not None:
            setattr(cfg.autopilot, k, v)
    ProjectConfig.model_validate(cfg.model_dump())
    atomic_write(proj.root / ".projectos" / "config.yaml", dump_yaml(cfg))
    a.store.audit(
        actor=_actor(),
        channel="cli",
        action="autopilot.configure",
        target=project,
        allowed=True,
        detail={k: v for k, v in changes.items() if v is not None},
    )


@autopilot_app.command("on")
def autopilot_on(
    project: str = typer.Argument(...),
    include_backlog: bool | None = typer.Option(
        None, "--include-backlog/--ready-only", help="Also start tasks still in backlog."
    ),
    max_per_day: int | None = typer.Option(None, "--max-per-day", min=1, max=50),
    profile: str | None = typer.Option(None, "--profile", help="fast | tested | standard"),
) -> None:
    """Enable the autopilot for a project (the daemon must be running)."""
    _set_autopilot(
        project,
        enabled=True,
        include_backlog=include_backlog,
        max_runs_per_day=max_per_day,
        profile=profile,
    )
    autopilot_status(project)


@autopilot_app.command("off")
def autopilot_off(project: str = typer.Argument(...)) -> None:
    """Disable the autopilot (running tasks continue; nothing new starts)."""
    _set_autopilot(project, enabled=False)
    console.print(f"{project}: autopilot off")


@autopilot_app.command("status")
def autopilot_status(project: str = typer.Argument(...)) -> None:
    """What the autopilot would start next, and why other tasks wait."""
    from projectos.services import autopilot_service as ap

    st = ap.status(get_app(), project)
    console.print(
        f"{project}: autopilot {'ON' if st['enabled'] else 'off'} · "
        f"{'ready + backlog' if st['include_backlog'] else 'ready only'} · "
        f"{st['started_today']}/{st['max_runs_per_day']} started today"
        + (f" · busy: {', '.join(st['busy'])}" if st["busy"] else "")
    )
    console.print("next: " + (", ".join(st["next"]) or "—"))
    for tid, why in sorted(st["skipped"].items()):
        console.print(f"  {tid}: {why}")


backlog_app = typer.Typer(
    help="Initial backlog from onboarding results (proposal → review → backlog tasks).",
    no_args_is_help=True,
)
app.add_typer(backlog_app, name="backlog")


def _show_proposal(p: Any, created: dict[str, str] | None = None) -> None:
    t = Table(title=f"Backlog proposal: {len(p.tasks)} task(s)")
    for col in ("Key", "Priority", "Risk", "Type", "Category", "Depends", "Title"):
        t.add_column(col)
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    for x in sorted(p.tasks, key=lambda x: order[x.priority]):
        key = (created or {}).get(x.key, x.key)
        deps = ", ".join((created or {}).get(d, d) for d in x.depends_on)
        t.add_row(key, x.priority, x.risk, x.type, x.category, deps or "—", x.title)
    console.print(t)
    if p.recommended_first:
        first = (created or {}).get(p.recommended_first, p.recommended_first)
        console.print(f"Recommended first: {first} — {p.recommendation_reason}")
    for d in p.product_decisions:
        console.print(f"Open product decision: {d.question}")
    console.print(f"Ideas (not tasks): {len(p.ideas)} · validation notes: {len(p.notes)}")
    for n in p.notes:
        console.print(f"  · {n}")


@backlog_app.command("generate")
def backlog_generate(
    project: str = typer.Argument(...),
    guidance: str = typer.Option("", "--guidance", help="Extra focus for the Manager."),
    apply_now: bool = typer.Option(False, "--apply", help="Create the tasks immediately."),
) -> None:
    """Ask the Manager (read-only) for an evidence-based backlog proposal; review, then apply."""
    from projectos.services import backlog_service as bs

    a = get_app()
    proposal, path = asyncio.run(bs.generate(a, project, guidance))
    _show_proposal(proposal)
    console.print(f"proposal saved: {path}")
    if apply_now:
        out = bs.apply(a, path, actor=_actor())
        console.print(f"created {len(out['created'])} backlog task(s); report {out['report']}")
    else:
        console.print(f"create the tasks: pos backlog apply {project}")


@backlog_app.command("apply")
def backlog_apply(
    project: str = typer.Argument(...),
    proposal: Path | None = typer.Option(None, "--proposal", help="Default: the latest."),
) -> None:
    """Create a saved proposal's tasks in the backlog and refresh dashboards."""
    from projectos.services import backlog_service as bs

    a = get_app()
    path = proposal or bs.latest(a, project)
    if path is None:
        fail(f"no saved proposal for {project}; run `pos backlog generate {project}` first")
        return
    out = bs.apply(a, path, actor=_actor())
    _show_proposal(out["proposal"], out["created"])
    console.print(f"created {len(out['created'])} backlog task(s); report {out['report']}")
    _show_backlog_decisions(out["decisions"])


def _show_backlog_decisions(decisions: dict[str, list[str]]) -> None:
    if not decisions:
        return
    console.print(
        "Open product questions (answer: pos decide DEC --option X [--note '…'], "
        "or Telegram; the answer is written into the blocked tasks):"
    )
    for did, tasks in decisions.items():
        console.print(f"  {did} → blocks {', '.join(tasks) or '—'}")


@backlog_app.command("decisions")
def backlog_decisions(
    project: str = typer.Argument(...),
    proposal: Path | None = typer.Option(None, "--proposal", help="Default: the latest."),
) -> None:
    """Turn an applied proposal's open product questions into answerable decisions."""
    from projectos.services import backlog_service as bs

    a = get_app()
    path = proposal or bs.latest(a, project)
    if path is None:
        fail(f"no saved proposal for {project}")
        return
    out = bs.decisions_for(a, path)
    if not out:
        console.print("no new questions (already asked, or none in this proposal)")
    _show_backlog_decisions(out)


@backlog_app.command("show")
def backlog_show(project: str = typer.Argument(...)) -> None:
    """Show the latest saved proposal for a project."""
    from projectos.services import backlog_service as bs

    path = bs.latest(get_app(), project)
    if path is None:
        fail(f"no saved proposal for {project}")
        return
    _, p, meta = bs.load(path)
    _show_proposal(p, meta.get("created"))
    console.print(f"{path} · applied: {meta.get('applied_at') or 'no'}")


components_app = typer.Typer(
    help="Component-aware verification (e.g. functions/ next to an app).", no_args_is_help=True
)
app.add_typer(components_app, name="components")


def _argvs(items: list[str]) -> list[list[str]]:
    out = []
    for i in items:
        try:
            argv = json.loads(i)
        except json.JSONDecodeError:
            fail(f"{i!r} is not a JSON argv array")
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
            fail(f"{i!r} must be a non-empty JSON array of strings")
        out.append(argv)
    return out


@components_app.command("add")
def components_add(
    project: str = typer.Argument(...),
    name: str = typer.Argument(..., help="Component name, e.g. functions."),
    path: str = typer.Option(None, "--path", help="Directory (default: the name)."),
    detect: bool = typer.Option(
        False, "--detect", help="Derive commands from the directory's package.json."
    ),
    prepare: list[str] = typer.Option([], "--prepare", help="JSON argv (repeatable)."),
    lint: list[str] = typer.Option([], "--lint"),
    typecheck: list[str] = typer.Option([], "--typecheck"),
    test: list[str] = typer.Option([], "--test"),
    lock_manifest: str | None = typer.Option(None, "--lock-manifest"),
    lock_file: str | None = typer.Option(None, "--lock-file"),
    lock_cmd: str | None = typer.Option(None, "--lock-cmd", help="JSON argv."),
    artifact: list[str] = typer.Option([], "--artifact"),
    trigger: list[str] = typer.Option([], "--trigger", help="Glob of files that trigger it."),
    network: str = typer.Option("none", "--network", help="none | prepare"),
    timeout: int = typer.Option(900, "--timeout"),
    allow_build_scripts: bool = typer.Option(
        False,
        "--allow-build-scripts",
        help="Let installs run dependency scripts (npm lifecycle scripts, pip source builds).",
    ),
) -> None:
    """Add (or replace) a component's preparation and verification commands."""
    from projectos.core import components as comps

    a = get_app()
    proj = a.project(project)
    directory = (path or name).strip("/")
    data: dict[str, Any] = {}
    if detect:
        found = comps.npm_template(proj.root, directory)
        if found is None:
            fail(f"cannot derive checks from {directory}/package.json (scripts lint/build/test)")
        data = dict(found or {})
    data.update({"name": name, "path": directory, "timeout_seconds": timeout})
    if allow_build_scripts:
        data["allow_lifecycle_scripts"] = True
    for key, items in (
        ("prepare", prepare),
        ("lint", lint),
        ("typecheck", typecheck),
        ("test", test),
    ):
        if items:
            data[key] = _argvs(items)
    if lock_cmd:
        data["lock"] = {
            "manifest": lock_manifest or "package.json",
            "lockfile": lock_file or "package-lock.json",
            "command": _argvs([lock_cmd])[0],
        }
    if artifact:
        data["artifacts"] = artifact
    if trigger:
        data["triggers"] = trigger
    if not detect or network != "none":
        data["network"] = network
    try:
        comp = ComponentSettings.model_validate(data)
    except PydanticValidationError as exc:
        fail(str(exc))
        return
    cfg = proj.config.model_copy(deep=True)
    cfg.verification.components = [c for c in cfg.verification.components if c.name != name]
    cfg.verification.components.append(comp)
    ProjectConfig.model_validate(cfg.model_dump())
    atomic_write(proj.root / ".projectos" / "config.yaml", dump_yaml(cfg))
    a.store.audit(
        actor=_actor(),
        channel="cli",
        action="verification.component_add",
        target=project,
        allowed=True,
        detail=comp.model_dump(mode="json"),
    )
    console.print(comps.describe(comp.model_dump(mode="json")))


@components_app.command("list")
def components_list(project: str = typer.Argument(...)) -> None:
    """Configured components of a project."""
    from projectos.core import components as comps

    cfg = get_app().project(project).config
    if not cfg.verification.components:
        console.print(f"{project}: no components (base verification commands only)")
    for c in cfg.verification.components:
        console.print(comps.describe(c.model_dump(mode="json")) + "\n")


@components_app.command("remove")
def components_remove(project: str = typer.Argument(...), name: str = typer.Argument(...)) -> None:
    """Remove a component's checks."""
    a = get_app()
    proj = a.project(project)
    cfg = proj.config.model_copy(deep=True)
    before = len(cfg.verification.components)
    cfg.verification.components = [c for c in cfg.verification.components if c.name != name]
    if len(cfg.verification.components) == before:
        fail(f"{project} has no component {name!r}")
    atomic_write(proj.root / ".projectos" / "config.yaml", dump_yaml(cfg))
    a.store.audit(
        actor=_actor(),
        channel="cli",
        action="verification.component_remove",
        target=project,
        allowed=True,
        detail={"name": name},
    )
    console.print(f"{project}: component {name} removed")


paths_app = typer.Typer(
    help="Scoped authorization for protected paths (e.g. CI workflows).", no_args_is_help=True
)
app.add_typer(paths_app, name="paths")


@paths_app.command("grant")
def paths_grant(
    target: str = typer.Argument(..., help="RUN-id (this run) or task id (its runs)."),
    paths: list[str] = typer.Argument(..., help="Exact repository paths (no patterns)."),
    reason: str = typer.Option(..., "--reason", "-r", help="Why the change is needed."),
    hours: int = typer.Option(168, "--hours", help="Expiry (also ends with the run/task)."),
) -> None:
    """Allow agents to change specific protected paths for one run or task."""
    from projectos.services import path_grant_service as pg

    granted = pg.grant(
        get_app(), target, paths, reason=reason, actor=_actor(), channel="cli", ttl_hours=hours
    )
    for g in granted:
        console.print(f"granted {g['path']} ({g['scope']}, until {g['expires'][:16]})")


@paths_app.command("revoke")
def paths_revoke(
    target: str = typer.Argument(...),
    paths: list[str] = typer.Argument(...),
) -> None:
    """Remove protected-path grants from a run or task."""
    from projectos.services import path_grant_service as pg

    n = pg.revoke(get_app(), target, paths, actor=_actor(), channel="cli")
    console.print(f"{n} grant(s) removed from {target.upper()}")


@paths_app.command("list")
def paths_list(target: str = typer.Argument(...)) -> None:
    """Protected-path grants of a run or task."""
    from projectos.services import path_grant_service as pg

    rows = pg.listing(get_app(), target)
    if not rows:
        console.print(f"{target.upper()}: no protected-path grants")
    for g in rows:
        state = "active" if g["active"] else "expired"
        console.print(
            f"{g['path']} · {g['scope']} · {state} until {g['expires'][:16]} · by {g['by']}"
            f"{' via ' + g['decision'] if g.get('decision') else ''} — {g['reason']}"
        )


@providers_app.command("capabilities")
def providers_capabilities(as_json: bool = typer.Option(False, "--json")) -> None:
    """Capability matrix per provider and access mode (verified probe or observed table)."""
    from projectos.core import capabilities as capmod

    a = get_app()
    rows: list[dict[str, Any]] = []
    for name in ADAPTERS:
        if name == "mock":
            continue
        for access in ("read", "write"):
            caps, source = capmod.capabilities(a.store, name, access)
            rows.append(
                {
                    "provider": name,
                    "version": capmod.installed_version(name),
                    "access": access,
                    "capabilities": sorted(caps),
                    "source": source,
                }
            )
    if as_json:
        out_json(rows)
        return
    t = Table(title="Provider capabilities (unknown = unavailable)")
    for col in ("Provider", "Version", "Mode", *capmod.CAPABILITIES, "Source"):
        t.add_column(col)
    for r in rows:
        t.add_row(
            r["provider"],
            r["version"] or "not installed",
            r["access"],
            *("✓" if c in r["capabilities"] else "·" for c in capmod.CAPABILITIES),
            r["source"],
        )
    console.print(t)


@providers_app.command("probe")
def providers_probe(
    provider: str,
    access: str = typer.Option("write", "--access", help="write | read"),
    yes: bool = typer.Option(False, "--yes", help="Confirm a real (possibly billed) call."),
    timeout: int = typer.Option(600),
) -> None:
    """Verify a provider's capabilities live in a disposable repository (one real call)."""
    from projectos.core import capabilities as capmod

    if provider not in ADAPTERS or provider == "mock":
        fail(f"unknown provider {provider!r}")
    if access not in ("read", "write"):
        fail("--access must be read or write")
    if not yes:
        fail("this makes a real call to the provider CLI (it may consume quota); rerun with --yes")
    res = capmod.run_probe(get_app().store, provider, access, timeout=timeout)
    console.print(
        f"{provider} ({access}): {res['status']}; verified: "
        f"{', '.join(res.get('caps', [])) or 'none'}; "
        f"not verified: {', '.join(res['missing']) or 'none'}"
        + ("" if res["recorded"] else " — NOT recorded (provider unavailable)"),
        markup=False,
    )


@providers_app.command("clear-limit")
def providers_clear_limit(provider: str) -> None:
    """Make a rate-limited provider selectable again before its recorded reset time."""
    from projectos.core.routing import ProviderRouter

    if provider not in ADAPTERS:
        fail(f"unknown provider {provider!r}")
    ProviderRouter(get_app().store).clear_limit(provider)
    console.print(f"{provider}: limit cleared")


@providers_app.command("smoke")
def providers_smoke(
    provider: str,
    yes: bool = typer.Option(False, "--yes", help="Confirm a real (possibly billed) call."),
    timeout: int = typer.Option(300),
) -> None:
    """Explicit live smoke test: one read-only invocation in an empty temp directory."""
    import tempfile

    from projectos.adapters.base import AgentRequest
    from projectos.integrations import git
    from projectos.models.result import result_json_schema

    if provider == "mock":
        fail("the mock provider is covered by the test suite")
    if not yes:
        fail("this makes a real call to the provider CLI (it may consume quota); rerun with --yes")
    adapter = get_adapter(provider)
    info = adapter.detect()
    if not info.available:
        fail(f"{provider} not installed: {'; '.join(info.notes)}")
    with tempfile.TemporaryDirectory(prefix="pos-smoke-") as tmp:
        git.git(Path(tmp), "init", "-q")
        prompt = (
            "This is a connectivity test from Project OS. Do not read or modify files. "
            "Reply with one JSON object: status 'success', summary 'pong', schema_version 1, "
            "and empty values for every other required field."
        )
        resp = asyncio.run(
            adapter.invoke(
                AgentRequest(
                    role="architect",
                    prompt=prompt,
                    cwd=Path(tmp),
                    access="read",
                    run_dir=Path(tmp) / ".run",
                    timeout=timeout,
                    schema=result_json_schema(),
                    invocation_key="smoke",
                )
            )
        )
    cost = "unknown" if resp.cost_usd is None else f"${resp.cost_usd:.4f}"
    console.print(
        f"{provider}: {resp.result.status.value} — {escape(resp.result.summary)} "
        f"(exit {resp.exit_code}, session {resp.session_id or 'unknown'}, cost {cost})"
    )
    if resp.result.status.value != "success":
        raise typer.Exit(1)


# =============================================================== daemon
@daemon_app.command("start")
def daemon_start(
    foreground: bool = typer.Option(False, "--foreground", "-f"),
    no_telegram: bool = typer.Option(False, "--no-telegram"),
) -> None:
    """Start the daemon (background by default; --foreground for debugging/services)."""
    a = get_app()
    if run_service.daemon_running(a):
        fail("daemon already running", 9)
    if foreground:
        from projectos.security import configure_safe_logging

        configure_safe_logging()

        from projectos.daemon.service import Daemon

        asyncio.run(Daemon(a, enable_telegram=not no_telegram).run())
        return
    a.paths.ensure()
    log_path = a.paths.logs_dir / "daemon.log"
    env = dict(os.environ)
    env["POS_WORKSPACE"] = str(a.workspace_root)
    with log_path.open("ab") as fh:
        args = [sys.executable, "-m", "projectos", "daemon", "start", "--foreground"]
        if no_telegram:
            args.append("--no-telegram")
        proc = subprocess.Popen(
            args, stdout=fh, stderr=fh, stdin=subprocess.DEVNULL, start_new_session=True, env=env
        )
    import time

    for _ in range(50):
        if run_service.daemon_running(a):
            console.print(f"daemon started (pid {proc.pid}); logs: {log_path}")
            return
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    fail(f"daemon failed to start; see {log_path}", 9)


@daemon_app.command("status")
def daemon_status(as_json: bool = typer.Option(False, "--json")) -> None:
    """Daemon health."""
    from projectos.daemon import ipc

    try:
        data = ipc.request(get_app().paths, "status")
    except DaemonError as exc:
        if as_json:
            out_json({"running": False, "error": str(exc)})
        else:
            console.print(f"daemon: not running ({exc})")
        raise typer.Exit(1) from exc
    if as_json:
        out_json(data)
        return
    for k, v in data.items():
        if k != "ok":
            console.print(f"{k}: {v}")


@daemon_app.command("stop")
def daemon_stop() -> None:
    """Gracefully stop the daemon (active runs pause at a safe checkpoint)."""
    from projectos.daemon import ipc

    a = get_app()
    ipc.request(a.paths, "shutdown")
    import time

    for _ in range(300):
        if not run_service.daemon_running(a):
            console.print("daemon stopped")
            return
        time.sleep(0.1)
    fail("daemon did not stop within 30s", 9)


@daemon_app.command("logs")
def daemon_logs(lines: int = typer.Option(50, "--lines", "-n")) -> None:
    """Show the tail of the daemon log."""
    p = get_app().paths.logs_dir / "daemon.log"
    if not p.exists():
        fail(f"no daemon log at {p}")
    console.print(
        "\n".join(p.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]),
        markup=False,
    )


@daemon_app.command("install-service")
def daemon_install_service(dry_run: bool = typer.Option(False, "--dry-run")) -> None:
    """Install a per-user launchd agent (macOS) or systemd user unit (Linux). No root needed."""
    from projectos.daemon.service import LAUNCHD_LABEL, service_definition

    a = get_app()
    path, content = service_definition(a)
    if dry_run:
        console.print(f"would write {path}:\n", markup=False)
        console.print(content, markup=False)
        return
    if path.exists():
        fail(f"{path} already exists; run `pos daemon uninstall-service` first")
    atomic_write(path, content)
    console.print(f"wrote {path}")
    if platform.system() == "Darwin":
        subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], check=False)
        console.print(f"loaded {LAUNCHD_LABEL} (launchctl bootstrap)")
    else:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        subprocess.run(["systemctl", "--user", "enable", "--now", "projectos.service"], check=False)
        console.print("enabled projectos.service (systemctl --user)")


@daemon_app.command("uninstall-service")
def daemon_uninstall_service() -> None:
    """Remove the per-user service definition."""
    from projectos.daemon.service import service_definition

    a = get_app()
    path, _ = service_definition(a)
    if not path.exists():
        console.print("no service installed")
        return
    if platform.system() == "Darwin":
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(path)], check=False)
    else:
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", "projectos.service"], check=False
        )
    path.unlink()
    console.print(f"removed {path}")


# =============================================================== telegram
def _update_telegram(mutate: Callable[[Any], None]) -> None:
    a = get_app()
    cfg = a.workspace.model_copy(deep=True)
    mutate(cfg.telegram)
    atomic_write(a.workspace_root / "workspace.yaml", dump_yaml(cfg))
    a.reload()


@telegram_app.command("configure")
def telegram_configure(
    user_id: list[int] = typer.Option([], "--user-id", help="Allowed numeric Telegram user id."),
    token_source: str | None = typer.Option(
        None, "--token-source", help="keychain (recommended) or env"
    ),
    store_token: bool = typer.Option(
        False, "--store-token", help="Prompt for the bot token and store it in the OS keychain."
    ),
    allow_remote_execution: bool | None = typer.Option(
        None, "--allow-remote-execution/--deny-remote-execution"
    ),
    allow_remote_approval: bool | None = typer.Option(
        None, "--allow-remote-approval/--deny-remote-approval"
    ),
    allow_remote_merge: bool | None = typer.Option(
        None,
        "--allow-remote-merge/--deny-remote-merge",
        help="Merge approved runs from Telegram, for every project (needs remote approval).",
    ),
) -> None:
    """Configure the bot. The token never goes into config files."""
    if store_token:
        from projectos.interfaces.telegram.bot import TOKEN_ACCOUNT

        console.print("Enter the bot token when prompted by the OS credential tool.")
        secrets.store_secret_interactive(TOKEN_ACCOUNT)
        console.print("token stored in the OS credential store")

    def mutate(tg: Any) -> None:
        if user_id:
            tg.allowed_user_ids = sorted(set(user_id))
        if token_source:
            if token_source not in ("keychain", "env"):
                fail("--token-source must be keychain or env")
            tg.token_source = token_source
        if allow_remote_execution is not None:
            tg.allow_remote_execution = allow_remote_execution
        if allow_remote_approval is not None:
            tg.allow_remote_approval = allow_remote_approval
        if allow_remote_merge is not None:
            tg.allow_remote_merge = allow_remote_merge

    _update_telegram(mutate)
    telegram_status()


@telegram_app.command("enable")
def telegram_enable() -> None:
    """Enable the Telegram interface (requires allowed user ids)."""
    if not get_app().workspace.telegram.allowed_user_ids:
        fail("configure allowed user ids first: pos telegram configure --user-id <id>")
    _update_telegram(lambda tg: setattr(tg, "enabled", True))
    console.print("telegram enabled; restart the daemon to start polling")


@telegram_app.command("disable")
def telegram_disable() -> None:
    """Disable the Telegram interface."""
    _update_telegram(lambda tg: setattr(tg, "enabled", False))
    console.print("telegram disabled; restart the daemon to stop polling")


@telegram_app.command("status")
def telegram_status() -> None:
    """Show Telegram configuration (never the token)."""
    tg = get_app().workspace.telegram
    console.print(
        f"enabled: {tg.enabled} · transport: {tg.transport} · token source: {tg.token_source}"
    )
    console.print(
        f"allowed user ids: {tg.allowed_user_ids or 'none'} · private chats only: "
        f"{tg.private_chats_only}"
    )
    console.print(
        f"remote execution: {tg.allow_remote_execution} · remote approval: "
        f"{tg.allow_remote_approval} · remote merge: {tg.allow_remote_merge} "
        f"(merge is never automated)"
    )


@telegram_app.command("test")
def telegram_test() -> None:
    """Send one test message to each allowlisted user through the real bot."""
    from projectos.interfaces.telegram.bot import load_token

    a = get_app()
    tg = a.workspace.telegram
    if not tg.allowed_user_ids:
        fail("no allowed user ids configured")
    token = load_token(a)

    async def send() -> str:
        from telegram import Bot

        async with Bot(token) as bot:
            me = await bot.get_me()
            for uid in tg.allowed_user_ids:
                await bot.send_message(
                    chat_id=uid,
                    text=f"✅ Project OS connected on {a.host_id}. Send /help for commands.",
                )
            return str(me.username)

    try:
        username = asyncio.run(send())
    except Exception as exc:  # network/auth errors from Telegram
        # Telegram error texts can echo the token; never print them verbatim.
        hint = {
            "Forbidden": "open the bot in Telegram and press Start, then retry",
            "InvalidToken": "store the full token (123456:ABC...) with --store-token",
            "BadRequest": "check that the user id is your numeric Telegram id",
        }.get(type(exc).__name__, "check network and token")
        fail(f"telegram test failed: {type(exc).__name__} ({hint})")
    console.print(f"sent test message via @{username} to {len(tg.allowed_user_ids)} user(s)")


@telegram_app.command("doctor")
def telegram_doctor() -> None:
    """Check Telegram prerequisites without contacting Telegram."""
    from projectos.interfaces.telegram.bot import TOKEN_ACCOUNT, TOKEN_ENV

    a = get_app()
    tg = a.workspace.telegram
    try:
        import telegram  # noqa: F401

        ptb = True
    except ImportError:
        ptb = False
    token = secrets.get_secret(TOKEN_ACCOUNT, tg.token_source, TOKEN_ENV)
    checks = [
        ("python-telegram-bot installed", ptb, "install projectos[telegram]"),
        ("token available", bool(token), f"source: {tg.token_source}"),
        ("allowed user ids configured", bool(tg.allowed_user_ids), ""),
        ("private chats only", tg.private_chats_only, ""),
        ("enabled", tg.enabled, "pos telegram enable"),
        ("daemon running", run_service.daemon_running(a), "pos daemon start"),
    ]
    for name, ok, hint in checks:
        console.print(
            f"[{'green' if ok else 'yellow'}]{'ok  ' if ok else 'todo'}[/] {name} [dim]{hint}[/dim]"
        )


# =============================================================== entry point
def main() -> None:
    try:
        app()
    except ProjectOSError as exc:
        err.print(f"[red]error:[/red] {escape(str(exc))}")
        sys.exit(exc.exit_code)
    except ValidationError as exc:  # pragma: no cover - subclass of ProjectOSError
        err.print(f"[red]error:[/red] {exc}")
        sys.exit(4)


if __name__ == "__main__":
    main()
