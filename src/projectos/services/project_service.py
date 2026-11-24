"""Managed-project initialization and evidence-based onboarding discovery.

Onboarding discovery only *reads* files. It never installs dependencies or runs build
scripts; discovered commands are recorded as untrusted proposals.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from projectos.config import PREFIX_RE, PROJECT_ID_RE, ProjectConfig, parse_model
from projectos.exceptions import ConfigError
from projectos.integrations import git
from projectos.services import templating
from projectos.services.workspace_service import ProjectHandle
from projectos.storage.markdown import atomic_write

SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    "target",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".next",
    ".tox",
    "vendor",
    ".idea",
}
LANG_EXT = {
    ".py": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin",
    ".swift": "Swift",
    ".rb": "Ruby",
    ".php": "PHP",
    ".cs": "C#",
    ".cpp": "C++",
    ".c": "C",
    ".dart": "Dart",
    ".sql": "SQL",
    ".sh": "Shell",
}


def default_identity(root: Path) -> tuple[str, str]:
    slug = re.sub(r"[^a-z0-9-]+", "-", root.name.lower()).strip("-") or "project"
    if not slug[0].isalpha():
        slug = "p-" + slug
    slug = slug[:40]
    letters = re.sub(r"[^A-Z]", "", slug.upper())
    prefix = (letters[:3] or "PRJ").ljust(2, "X")
    return slug, prefix


def init_project(
    root: Path,
    *,
    project_id: str | None = None,
    name: str | None = None,
    prefix: str | None = None,
    management_dir: str | None = None,
    integrate_agents: bool = False,
    dry_run: bool = False,
) -> templating.Plan:
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise ConfigError(f"{root} is not a directory")
    existing_cfg = root / ".projectos" / "config.yaml"
    if existing_cfg.exists():
        cfg = parse_model(ProjectConfig, existing_cfg)
        pid, pname, pfx, mgmt = (
            cfg.project.id,
            cfg.project.name,
            cfg.project.task_prefix,
            cfg.project.management_dir,
        )
        for given, actual, label in (
            (project_id, pid, "id"),
            (prefix, pfx, "task prefix"),
            (management_dir, mgmt, "management dir"),
        ):
            if given and given != actual:
                raise ConfigError(
                    f"project already initialized with {label} {actual!r}; edit "
                    f".projectos/config.yaml to change it"
                )
    else:
        d_id, d_prefix = default_identity(root)
        pid, pfx = project_id or d_id, prefix or d_prefix
        pname = name or root.name
        mgmt = management_dir or "management"
    if not PROJECT_ID_RE.match(pid):
        raise ConfigError(f"invalid project id {pid!r}")
    if not PREFIX_RE.match(pfx):
        raise ConfigError(f"invalid task prefix {pfx!r}")
    base = git.discover_base_branch(root) if git.is_repo(root) else None
    rendered = templating.render_templates(
        "project", {"id": pid, "name": pname, "prefix": pfx, "mgmt": mgmt, "base_branch": base}
    )
    p = templating.plan(root, rendered, integrate_agents=integrate_agents)
    if not dry_run:
        templating.apply(p, kind="project")
    return p


def migration_plan(root: Path) -> tuple[dict[str, Any], templating.Plan]:
    cfg = parse_model(ProjectConfig, root / ".projectos" / "config.yaml")
    manifest = templating.load_manifest(root)
    base = cfg.git.base_branch
    rendered = templating.render_templates(
        "project",
        {
            "id": cfg.project.id,
            "name": cfg.project.name,
            "prefix": cfg.project.task_prefix,
            "mgmt": cfg.project.management_dir,
            "base_branch": base,
        },
    )
    return manifest, templating.plan(root, rendered)


# ------------------------------------------------------------------ onboarding


@dataclass
class Discovery:
    languages: list[tuple[str, int]] = field(default_factory=list)
    manifests: list[str] = field(default_factory=list)
    frameworks: list[str] = field(default_factory=list)
    candidate_commands: list[tuple[str, list[str], str]] = field(default_factory=list)
    docs: list[str] = field(default_factory=list)
    agent_files: list[str] = field(default_factory=list)
    ci: list[str] = field(default_factory=list)
    top_level: list[str] = field(default_factory=list)
    git: dict[str, Any] = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    file_count: int = 0


def _iter_files(root: Path, limit: int = 20000) -> list[Path]:
    out: list[Path] = []
    stack = [root]
    while stack and len(out) < limit:
        d = stack.pop()
        try:
            entries = sorted(d.iterdir())
        except OSError:
            continue
        for e in entries:
            if e.is_symlink():
                continue  # never follow symlinks during discovery
            if e.is_dir():
                if e.name not in SKIP_DIRS:
                    stack.append(e)
            elif e.is_file():
                out.append(e)
    return out


def discover(root: Path, mgmt_dir: str = "management") -> Discovery:
    d = Discovery()
    files = _iter_files(root)
    d.file_count = len(files)
    d.top_level = sorted(
        p.name + ("/" if p.is_dir() else "") for p in root.iterdir() if p.name != ".git"
    )
    langs: Counter[str] = Counter()
    for f in files:
        lang = LANG_EXT.get(f.suffix.lower())
        if lang:
            langs[lang] += 1
    d.languages = langs.most_common()
    rel = {str(f.relative_to(root)) for f in files}
    for m in (
        "pyproject.toml",
        "setup.py",
        "requirements.txt",
        "package.json",
        "Cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "Gemfile",
        "composer.json",
        "pubspec.yaml",
        "Makefile",
        "justfile",
        "Dockerfile",
        "docker-compose.yml",
        "compose.yaml",
        "uv.lock",
        "poetry.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
    ):
        if m in rel:
            d.manifests.append(m)
    d.docs = sorted(
        r for r in rel if r.lower().endswith((".md", ".rst")) and not r.startswith(mgmt_dir + "/")
    )[:50]
    d.agent_files = [a for a in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", ".cursorrules") if a in rel]
    d.ci = sorted(r for r in rel if r.startswith(".github/workflows/") or r == ".gitlab-ci.yml")
    _python(root, d)
    _node(root, d)
    _make(root, d)
    _dart(root, d)
    if "Cargo.toml" in d.manifests:
        d.candidate_commands.append(("test", ["cargo", "test"], "Cargo.toml present (convention)"))
    if "go.mod" in d.manifests:
        d.candidate_commands.append(
            ("test", ["go", "test", "./..."], "go.mod present (convention)")
        )
    if git.is_repo(root):
        d.git = {
            "branch": git.current_branch(root),
            "base": git.discover_base_branch(root),
            "has_commits": git.has_commits(root),
            "dirty": git.status(root).dirty,
        }
    if not any(x.lower().startswith("readme") for x in rel):
        d.gaps.append("No README found.")
    if not any(c[0] == "test" for c in d.candidate_commands):
        d.gaps.append("No test command could be identified from repository evidence.")
    if not d.ci:
        d.gaps.append("No CI configuration found.")
    if any(r.endswith(".env") or "/.env" in r for r in rel):
        d.risks.append(
            "A .env file exists in the working tree; verify it is git-ignored and "
            "contains no committed secrets."
        )
    if d.git.get("dirty"):
        d.risks.append(
            "Working tree has uncommitted changes; runs use isolated worktrees and "
            "will not include them."
        )
    return d


def _python(root: Path, d: Discovery) -> None:
    pp = root / "pyproject.toml"
    if not pp.exists():
        return
    try:
        data = tomllib.loads(pp.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError):
        d.risks.append("pyproject.toml could not be parsed.")
        return
    deps = [str(x).lower() for x in data.get("project", {}).get("dependencies", [])]
    groups = data.get("dependency-groups", {}) or {}
    opt = data.get("project", {}).get("optional-dependencies", {}) or {}
    all_deps = deps + [
        str(x).lower() for g in [*groups.values(), *opt.values()] for x in g if isinstance(x, str)
    ]
    for fw in (
        "django",
        "fastapi",
        "flask",
        "typer",
        "click",
        "pandas",
        "sqlalchemy",
        "pytest",
        "python-telegram-bot",
        "aiogram",
    ):
        if any(x.startswith(fw) for x in all_deps):
            d.frameworks.append(fw)
    tool = data.get("tool", {})
    runner = ["uv", "run"] if (root / "uv.lock").exists() else []
    if "pytest" in tool or any(x.startswith("pytest") for x in all_deps):
        d.candidate_commands.append(
            ("test", [*runner, "pytest"], "pytest configured in pyproject.toml")
        )
    if "ruff" in tool:
        d.candidate_commands.append(
            ("lint", [*runner, "ruff", "check", "."], "[tool.ruff] in pyproject.toml")
        )
    if "mypy" in tool:
        d.candidate_commands.append(
            ("typecheck", [*runner, "mypy"], "[tool.mypy] in pyproject.toml")
        )


def _node(root: Path, d: Discovery) -> None:
    pj = root / "package.json"
    if not pj.exists():
        return
    try:
        data = json.loads(pj.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        d.risks.append("package.json could not be parsed.")
        return
    deps = {**data.get("dependencies", {}), **data.get("devDependencies", {})}
    for fw in ("react", "next", "vue", "svelte", "express", "nestjs", "vite", "jest", "vitest"):
        if fw in deps or f"@{fw}/core" in deps:
            d.frameworks.append(fw)
    pm = (
        "pnpm"
        if (root / "pnpm-lock.yaml").exists()
        else ("yarn" if (root / "yarn.lock").exists() else "npm")
    )
    for script, kind in (
        ("test", "test"),
        ("lint", "lint"),
        ("typecheck", "typecheck"),
        ("build", "build"),
    ):
        if script in data.get("scripts", {}):
            d.candidate_commands.append(
                (
                    kind,
                    [pm, "run", script],
                    f"package.json script {script!r}: {data['scripts'][script]}",
                )
            )


def _dart(root: Path, d: Discovery) -> None:
    ps = root / "pubspec.yaml"
    if not ps.exists():
        return
    text = ps.read_text(encoding="utf-8", errors="replace")
    tool = "flutter" if re.search(r"^\s+sdk:\s*flutter", text, re.MULTILINE) else "dart"
    if tool == "flutter":
        d.frameworks.append("flutter")
    d.candidate_commands.append(("lint", [tool, "analyze"], "pubspec.yaml (convention)"))
    if (root / "test").is_dir():
        d.candidate_commands.append(("test", [tool, "test"], "pubspec.yaml + test/ directory"))
    for wf in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        for m in re.finditer(
            r"run:\s*((?:flutter|dart) (?:test|analyze)[^\n]*)",
            wf.read_text(encoding="utf-8", errors="replace"),
        ):
            d.candidate_commands.append(
                ("ci", m.group(1).strip().split(), f"CI step in {wf.relative_to(root)}")
            )


def _make(root: Path, d: Discovery) -> None:
    mk = root / "Makefile"
    if not mk.exists():
        return
    targets = re.findall(
        r"^([A-Za-z][\w-]*):", mk.read_text(encoding="utf-8", errors="replace"), re.MULTILINE
    )
    for t in ("test", "lint", "check", "build"):
        if t in targets:
            kind = "test" if t in ("test", "check") else t
            d.candidate_commands.append((kind, ["make", t], f"Makefile target {t!r}"))


def onboarding_report(handle: ProjectHandle, d: Discovery) -> str:
    ts = datetime.now(UTC).replace(microsecond=0).isoformat()
    langs = ", ".join(f"{n} ({c} files)" for n, c in d.languages) or "none detected"
    cmds = (
        "\n".join(
            f"- `{json.dumps(argv)}` ({kind}) — evidence: {why}"
            for kind, argv, why in d.candidate_commands
        )
        or "- none identified"
    )
    lines = [
        "---",
        "type: onboarding-report",
        f"project: {handle.id}",
        f"generated_at: {ts}",
        "generator: pos onboard (deterministic discovery, read-only)",
        "---",
        "",
        f"# Onboarding Report — {handle.name}",
        "",
        "Generated from repository files only. No dependencies were installed and no project "
        "commands were executed.",
        "",
        "## Verified Facts",
        "",
        f"- Files scanned (excluding vendored/build dirs): {d.file_count}",
        f"- Languages by file extension: {langs}",
        f"- Build/dependency manifests: {', '.join(d.manifests) or 'none'}",
        f"- Existing agent instruction files: {', '.join(d.agent_files) or 'none'}",
        f"- CI configuration: {', '.join(d.ci) or 'none'}",
        f"- Git: {json.dumps(d.git) if d.git else 'not a git repository'}",
        f"- Top-level entries: {', '.join(d.top_level[:40])}",
        "",
        "## Inferences",
        "",
        f"- Frameworks/libraries referenced in manifests: {', '.join(d.frameworks) or 'none'}",
        "- Candidate verification commands (UNTRUSTED until you add them to "
        "`.projectos/config.yaml` → `verification`):",
        cmds,
        "",
        "## Existing Documentation",
        "",
        *([f"- `{x}`" for x in d.docs] or ["- none"]),
        "",
        "## Documentation Gaps",
        "",
        *([f"- {g}" for g in d.gaps] or ["- none identified"]),
        "",
        "## Risks",
        "",
        *([f"- {r}" for r in d.risks] or ["- none identified"]),
        "",
        "## Unknowns",
        "",
        "- Runtime architecture, deployment targets, and external integrations are not inferred "
        "from file names; run the onboarding agent workflow (`pos onboard <id> --agent`) or "
        "document them in `Knowledge/`.",
        "",
        "## Recommendations",
        "",
        "1. Review the candidate commands above and add the trusted ones to the project config.",
        "2. Fill in `Overview.md` and `Knowledge/Architecture.md`.",
        "3. Create initial tasks with `pos task create`.",
    ]
    return "\n".join(lines) + "\n"


def write_onboarding_report(handle: ProjectHandle, d: Discovery) -> Path:
    path = handle.mgmt / "Reports" / "Onboarding-Report.md"
    atomic_write(path, onboarding_report(handle, d))
    return path
