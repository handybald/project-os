"""Workspace discovery, initialization, and the project registry.

`App` is the single application context shared by the CLI, daemon, and Telegram interface.
"""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from projectos.config import (
    MachineConfig,
    ProjectConfig,
    ProjectRegistry,
    RegisteredProject,
    WorkspaceConfig,
    dump_yaml,
    parse_model,
)
from projectos.exceptions import ConfigError, NotFoundError
from projectos.paths import RuntimePaths
from projectos.services import templating
from projectos.storage.markdown import atomic_write
from projectos.storage.sqlite import Store


@dataclass
class ProjectHandle:
    id: str
    root: Path
    config: ProjectConfig

    @property
    def mgmt(self) -> Path:
        return self.root / self.config.project.management_dir

    @property
    def tasks_dir(self) -> Path:
        return self.mgmt / "Tasks"

    @property
    def decisions_dir(self) -> Path:
        return self.mgmt / "Decisions"

    @property
    def name(self) -> str:
        return self.config.project.name

    @property
    def prefix(self) -> str:
        return self.config.project.task_prefix


def load_machine(paths: RuntimePaths) -> MachineConfig:
    if paths.machine_config.exists():
        return parse_model(MachineConfig, paths.machine_config)
    return MachineConfig()


def save_machine(paths: RuntimePaths, machine: MachineConfig) -> None:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    atomic_write(
        paths.machine_config,
        "# Machine-local Project OS configuration. Do not commit.\n" + dump_yaml(machine),
        mode=0o600,
    )


def apply_extra_path(machine: MachineConfig) -> None:
    """Prepend machine-local tool directories to PATH (idempotent) for all subprocesses."""
    current = os.environ.get("PATH", "").split(os.pathsep)
    extra = [str(Path(p).expanduser()) for p in machine.extra_path]
    missing = [p for p in extra if p not in current]
    if missing:
        os.environ["PATH"] = os.pathsep.join([*missing, *current])


def resolve_workspace_path(paths: RuntimePaths, explicit: Path | None = None) -> Path | None:
    if explicit:
        return explicit.expanduser().resolve()
    env = os.environ.get("POS_WORKSPACE")
    if env:
        return Path(env).expanduser().resolve()
    machine = load_machine(paths)
    return Path(machine.workspace_path).expanduser() if machine.workspace_path else None


class App:
    def __init__(self, paths: RuntimePaths | None = None, workspace: Path | None = None) -> None:
        self.paths = paths or RuntimePaths.default()
        self._explicit_ws = workspace
        _ = self.machine  # applies machine extra_path to PATH early

    # -------------------------------------------------- configuration
    @cached_property
    def machine(self) -> MachineConfig:
        machine = load_machine(self.paths)
        apply_extra_path(machine)
        return machine

    @property
    def host_id(self) -> str:
        return self.machine.host_id or socket.gethostname().split(".")[0]

    @cached_property
    def workspace_root(self) -> Path:
        root = resolve_workspace_path(self.paths, self._explicit_ws)
        if root is None:
            raise ConfigError(
                "no workspace configured; run `pos workspace init <path>` or set POS_WORKSPACE"
            )
        if not (root / "workspace.yaml").exists():
            raise ConfigError(f"{root} is not a Project OS workspace (workspace.yaml missing)")
        return root

    @cached_property
    def workspace(self) -> WorkspaceConfig:
        return parse_model(WorkspaceConfig, self.workspace_root / "workspace.yaml")

    @cached_property
    def store(self) -> Store:
        self.paths.ensure()
        return Store(self.paths.database)

    def reload(self) -> None:
        for name in ("machine", "workspace", "workspace_root"):
            self.__dict__.pop(name, None)

    # -------------------------------------------------- registry
    @property
    def registry_path(self) -> Path:
        return self.workspace_root / "projects.yaml"

    def registry(self) -> ProjectRegistry:
        if not self.registry_path.exists():
            return ProjectRegistry()
        return parse_model(ProjectRegistry, self.registry_path)

    def save_registry(self, reg: ProjectRegistry) -> None:
        atomic_write(
            self.registry_path,
            "# Portable project registry. Machine paths are stored "
            "in the local machine config.\n" + dump_yaml(reg),
        )

    def project_ids(self) -> list[str]:
        return [p.id for p in self.registry().projects]

    def project(self, project_id: str) -> ProjectHandle:
        reg = self.registry()
        if project_id not in [p.id for p in reg.projects]:
            raise NotFoundError(
                f"project {project_id!r} is not registered "
                f"(known: {', '.join(self.project_ids()) or 'none'})"
            )
        path = self.machine.project_paths.get(project_id)
        if not path:
            raise ConfigError(
                f"project {project_id!r} has no local path on this machine; "
                f"run `pos register <path>` here"
            )
        root = Path(path).expanduser()
        cfg_path = root / ".projectos" / "config.yaml"
        if not cfg_path.exists():
            raise ConfigError(f"{cfg_path} missing; run `pos init` in {root}")
        cfg = parse_model(ProjectConfig, cfg_path)
        if cfg.project.id != project_id:
            raise ConfigError(
                f"{cfg_path} declares id {cfg.project.id!r}, registered as {project_id!r}"
            )
        return ProjectHandle(project_id, root, cfg)

    def projects(self) -> list[ProjectHandle]:
        out = []
        for pid in self.project_ids():
            try:
                out.append(self.project(pid))
            except (ConfigError, NotFoundError):
                continue
        return out

    def project_for_task(self, task_id: str) -> ProjectHandle:
        prefix = task_id.split("-", 1)[0]
        for p in self.registry().projects:
            if p.task_prefix == prefix:
                return self.project(p.id)
        raise NotFoundError(f"no registered project uses task prefix {prefix!r}")

    def register(self, handle: ProjectHandle) -> None:
        reg = self.registry()
        info = handle.config.project
        existing = next((p for p in reg.projects if p.id == info.id), None)
        clash = next(
            (p for p in reg.projects if p.task_prefix == info.task_prefix and p.id != info.id), None
        )
        if clash:
            raise ConfigError(f"task prefix {info.task_prefix} already used by {clash.id}")
        entry = RegisteredProject(id=info.id, name=info.name, task_prefix=info.task_prefix)
        if existing:
            reg.projects = [entry if p.id == info.id else p for p in reg.projects]
        else:
            reg.projects.append(entry)
        self.save_registry(reg)
        machine = load_machine(self.paths)
        machine.project_paths[info.id] = str(handle.root)
        save_machine(self.paths, machine)
        self.__dict__.pop("machine", None)

    def unregister(self, project_id: str) -> None:
        reg = self.registry()
        if project_id not in [p.id for p in reg.projects]:
            raise NotFoundError(f"project {project_id!r} is not registered")
        reg.projects = [p for p in reg.projects if p.id != project_id]
        self.save_registry(reg)
        machine = load_machine(self.paths)
        machine.project_paths.pop(project_id, None)
        save_machine(self.paths, machine)
        self.__dict__.pop("machine", None)


def init_workspace(
    paths: RuntimePaths,
    root: Path,
    *,
    name: str | None = None,
    dry_run: bool = False,
    set_default: bool = True,
) -> templating.Plan:
    root = root.expanduser().resolve()
    rendered = templating.render_templates("workspace", {"name": name or root.name})
    p = templating.plan(root, rendered)
    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)
        templating.apply(p, kind="workspace")
        if set_default:
            machine = load_machine(paths)
            machine.workspace_path = str(root)
            save_machine(paths, machine)
    return p
