"""Component-aware verification support: command safety, environments, manifest review,
detection of components without checks, and a deterministic npm template.

Project OS runs component commands itself (never an agent). Only commands from the project
configuration (human-written, agent-unwritable) or explicitly authorized by a human decision
run, and every command passes `check_command`.

Network: Project OS cannot enforce an OS-level network sandbox for verification commands.
Network is therefore scoped through the package managers: lock/prepare phases of a component
declared `network: prepare` run normally; every other phase runs with offline settings
(npm/pip/uv/cargo/go). Credentials are removed from the environment in all phases and the
user's npm configuration (which may hold registry tokens) is not read.
"""

from __future__ import annotations

import itertools
import json
import os
import re
from pathlib import Path
from typing import Any

from projectos.daemon.process_manager import scrubbed_env

ALLOWED_EXECUTABLES = {
    "npm",
    "pnpm",
    "yarn",
    "node",
    "flutter",
    "dart",
    "python",
    "python3",
    "pytest",
    "uv",
    "go",
    "cargo",
    "bash",
}
FORBIDDEN_ARGS = {
    "publish",
    "unpublish",
    "deploy",
    "login",
    "logout",
    "adduser",
    "token",
    "owner",
    "dist-tag",
    "push",
}
# Package-manager subcommands that run arbitrary downloaded packages.
FORBIDDEN_PM_SUBCOMMANDS = {"exec", "x", "dlx", "create", "init"}
INSTALL_SUBCOMMANDS = {"install", "i", "ci", "add", "update", "up", "upgrade"}
NODE_PMS = {"npm", "pnpm", "yarn"}
LIFECYCLE_SCRIPTS = {"preinstall", "install", "postinstall", "prepare", "prepublish", "prepack"}
MANIFESTS = ("package.json", "pubspec.yaml", "pyproject.toml", "go.mod", "Cargo.toml")

OFFLINE_ENV = {
    "npm_config_offline": "true",
    "PIP_NO_INDEX": "1",
    "UV_OFFLINE": "1",
    "CARGO_NET_OFFLINE": "true",
    "GOPROXY": "off",
}
_CREDENTIAL_ENV = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|CREDENTIALS?|PRIVATE_KEY)"
    r"|^(AWS_|AZURE_|GOOGLE_APPLICATION|GCLOUD|CLOUDSDK_|FIREBASE|NODE_AUTH|NPM_CONFIG__AUTH)",
    re.IGNORECASE,
)
_NON_REGISTRY = re.compile(r"^(git\+|git:|github:|gitlab:|bitbucket:|https?:|file:|link:)")
_GH_SHORTHAND = re.compile(r"^[\w.-]+/[\w.-]+(#.*)?$")


def check_command(argv: list[str], allow_lifecycle_scripts: bool = False) -> None:
    """Raise ValueError unless `argv` is an acceptable verification/preparation command."""
    if not argv or not all(isinstance(a, str) and a for a in argv):
        raise ValueError("a command must be a non-empty argv array of non-empty strings")
    exe = Path(argv[0]).name
    venv_tool = _VENV_TOOL.match(argv[0])
    if not (venv_tool or ("/" not in argv[0] and _allowed_name(exe))):
        raise ValueError(
            f"{argv[0]!r} is not an allowed component executable "
            f"({', '.join(sorted(ALLOWED_EXECUTABLES))}, python3.N, or a tool of a virtualenv "
            "the component creates, e.g. .venv/bin/python)"
        )
    if venv_tool:
        exe = "pip" if exe.startswith("pip") else "pytest" if exe == "pytest" else "python"
    lowered = [a.lower() for a in argv[1:]]
    binary_only = "--only-binary=:all:" in lowered or ("--only-binary", ":all:") in set(
        itertools.pairwise(lowered)
    )
    if _pip_install(exe, lowered) and not allow_lifecycle_scripts and not binary_only:
        raise ValueError(
            f"{' '.join(argv)!r} must pass --only-binary=:all: (building source packages "
            "runs their setup code; allowed only when the component sets "
            "allow_lifecycle_scripts)"
        )
    bad = FORBIDDEN_ARGS.intersection(lowered)
    if bad:
        raise ValueError(f"{' '.join(argv)!r}: {', '.join(sorted(bad))} is never run by Project OS")
    if exe == "bash" and (len(argv) != 3 or argv[1] != "-n"):
        raise ValueError("bash is only allowed as a syntax check: ['bash', '-n', FILE]")
    if exe in NODE_PMS:
        sub = next((a for a in lowered if not a.startswith("-")), "")
        if sub in FORBIDDEN_PM_SUBCOMMANDS:
            raise ValueError(f"{exe} {sub} runs downloaded packages; not allowed")
        if (
            sub in INSTALL_SUBCOMMANDS
            and "--ignore-scripts" not in lowered
            and not allow_lifecycle_scripts
        ):
            raise ValueError(
                f"{' '.join(argv)!r} must pass --ignore-scripts (dependency lifecycle scripts "
                "are not run unless the component sets allow_lifecycle_scripts)"
            )


# A virtualenv's own tools, relative to the component directory (created by its prepare step).
_VENV_TOOL = re.compile(r"^\.?venv[\w.-]*/bin/(python3?(\.\d{1,2})?|pytest|pip3?)$")
_PY_VERSIONED = re.compile(r"^python3\.\d{1,2}$")


def _allowed_name(exe: str) -> bool:
    return exe in ALLOWED_EXECUTABLES or bool(_PY_VERSIONED.match(exe))


def _pip_install(exe: str, args: list[str]) -> bool:
    """`pip install …` or `python -m pip install …`."""
    if exe in ("pip", "pip3"):
        rest = args
    elif exe.startswith("python") and args[:2] == ["-m", "pip"]:
        rest = args[2:]
    else:
        return False
    return next((a for a in rest if not a.startswith("-")), "") == "install"


def environment(run_dir: Path, *, network: bool) -> dict[str, str]:
    env = {k: v for k, v in scrubbed_env().items() if not _CREDENTIAL_ENV.search(k)}
    run_dir.mkdir(parents=True, exist_ok=True)
    npmrc = run_dir / "component.npmrc"
    if not npmrc.exists():
        npmrc.write_text("fund=false\naudit=false\nupdate-notifier=false\n", encoding="utf-8")
    env.update({"npm_config_userconfig": str(npmrc), "CI": "true"})
    if not network:
        env.update(OFFLINE_ENV)
    return env


def review_manifest(directory: Path) -> dict[str, Any]:
    """Facts about a dependency manifest relevant before installing it."""
    pkg = directory / "package.json"
    if not pkg.is_file():
        return {}
    try:
        data = json.loads(pkg.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"manifest": "package.json", "error": f"unreadable package.json: {exc}"}
    scripts = data.get("scripts") or {}
    deps: dict[str, str] = {}
    for key in ("dependencies", "devDependencies", "optionalDependencies"):
        deps.update({str(k): str(v) for k, v in (data.get(key) or {}).items()})
    non_registry = sorted(
        f"{name}@{spec}"
        for name, spec in deps.items()
        if _NON_REGISTRY.match(spec) or _GH_SHORTHAND.match(spec)
    )
    return {
        "manifest": "package.json",
        "dependencies": len(deps),
        "lifecycle_scripts": sorted(k for k in scripts if k in LIFECYCLE_SCRIPTS),
        "non_registry": non_registry,
    }


def _manifest_dir(wt: Path, rel: str) -> str | None:
    """Nearest directory (relative, '' = root) at or above `rel` containing a manifest."""
    parts = rel.split("/")[:-1]
    while True:
        d = "/".join(parts)
        if any((wt / d / m).is_file() for m in MANIFESTS):
            return d
        if not parts:
            return None
        parts.pop()


def uncovered(wt: Path, changed: list[str], component_paths: list[str]) -> list[str]:
    """Directories with their own dependency manifest whose changed files no configured
    component covers (the root is covered by the project's base verification commands)."""
    out: set[str] = set()
    for rel in changed:
        d = _manifest_dir(wt, rel)
        if not d:
            continue
        if any(p == d or (p != "." and d.startswith(p + "/")) for p in component_paths):
            continue
        out.add(d)
    return sorted(out)


def npm_template(wt: Path, directory: str) -> dict[str, Any] | None:
    """A component definition derived only from the component's own package.json."""
    pkg = wt / directory / "package.json"
    try:
        data = json.loads(pkg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    scripts = data.get("scripts") or {}
    comp: dict[str, Any] = {
        "name": re.sub(r"[^a-z0-9_-]", "-", directory.rsplit("/", 1)[-1].lower())[:40] or "node",
        "path": directory,
        "network": "prepare",
        "lock": {
            "manifest": "package.json",
            "lockfile": "package-lock.json",
            "command": [
                "npm",
                "install",
                "--package-lock-only",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
            ],
        },
        "prepare": [["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"]],
        "lint": [["npm", "run", "lint"]] if "lint" in scripts else [],
        "typecheck": [["npm", "run", "build"]] if "build" in scripts else [],
        "test": [["npm", "test"]] if "test" in scripts else [],
    }
    if "typecheck" in scripts and "build" not in scripts:
        comp["typecheck"] = [["npm", "run", "typecheck"]]
    main = data.get("main")
    if comp["typecheck"] and isinstance(main, str) and not main.startswith(("/", "..")):
        comp["artifacts"] = [os.path.normpath(main)]
    if not (comp["lint"] or comp["typecheck"] or comp["test"]):
        return None
    return comp


def describe(comp: dict[str, Any]) -> str:
    lines = [f"Component `{comp['name']}` in `{comp['path']}/` (network: {comp['network']})"]
    if comp.get("lock"):
        lines.append(f"- lockfile {comp['lock']['lockfile']}: {' '.join(comp['lock']['command'])}")
    for phase in ("prepare", "lint", "typecheck", "test"):
        for argv in comp.get(phase) or []:
            lines.append(f"- {phase}: {' '.join(argv)}")
    for a in comp.get("artifacts") or []:
        lines.append(f"- required artifact: {a}")
    return "\n".join(lines)
