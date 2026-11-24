"""Repository knowledge consolidation: clean up legacy/AI-generated docs without losing knowledge.

Pipeline (dry-run by default):
  scan → classify (deterministic rules + one grouped, read-only agent call) → proposal
  → [--apply: one batch approval] archive originals → verify checksums → write manifest
  → update authoritative knowledge/tasks → remove originals → validate remaining links.

Safety rules enforced here (not by prompts):
- Protected files (licenses, READMEs, agent instructions, CI, tooling-referenced docs) are never
  archived or removed, whatever the agent suggests.
- Files with possible secrets are never copied into the workspace archive (manual review).
- Files modified since the proposal, or with uncommitted changes to tracked content, are skipped.
- Nothing is removed until its archive copy is written and its checksum verified.
- Archive files are never overwritten; every removal is restorable from the manifest.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import re
import shutil
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from projectos.adapters import get_adapter
from projectos.adapters.base import AgentRequest
from projectos.config import effective_agent, effective_execution
from projectos.core.context_builder import ContextBuilder
from projectos.core.task_manager import TaskManager
from projectos.exceptions import NotFoundError, PathSecurityError, ValidationError
from projectos.integrations import git
from projectos.models.result import ResultStatus, result_json_schema
from projectos.security import safe_join
from projectos.services.workspace_service import App, ProjectHandle
from projectos.storage.markdown import atomic_write

CLASSES = (
    "keep",
    "update",
    "consolidate",
    "convert_to_task",
    "convert_to_decision",
    "archive",
    "extract_and_archive",
    "protected",
    "manual_review",
)
REMOVING = {
    "archive",
    "extract_and_archive",
    "convert_to_task",
    "convert_to_decision",
    "consolidate",
}
DOC_EXT = {".md", ".markdown", ".txt", ".rst", ".adoc"}
EXCLUDED_DIRS = {
    "node_modules",
    ".git",
    ".venv",
    "venv",
    "build",
    "dist",
    ".dart_tool",
    "Pods",
    ".gradle",
    "vendor",
    "target",
    ".next",
    "__pycache__",
    ".idea",
    ".vscode",
    "DerivedData",
    ".symlinks",
    ".projectos",
    ".pub-cache",
    "coverage",
}
PROTECTED_NAMES = [
    "LICENSE*",
    "LICENCE*",
    "COPYING*",
    "NOTICE*",
    "SECURITY.md",
    "CODE_OF_CONDUCT*",
    "CONTRIBUTING*",
    "CHANGELOG*",
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".cursorrules",
    "PRIVACY*",
    "TERMS*",
    "CMakeLists.txt",
    "requirements*.txt",
    "constraints*.txt",
    "robots.txt",
]
PROTECTED_PATHS = [
    ".github/*",
    ".gitlab/*",
    "fastlane/*",
    "*/fastlane/*",
    "*/metadata/*",
    ".agent/*",
    ".agents/*",
    ".claude/*",
    ".cursor/*",
    ".windsurf/*",
    ".gemini/*",
    ".codex/*",
]
LOG_RE = re.compile(r"(?i)(^|[_.-])(log|logs|logcat|trace|output)([_.-]|$)")
CODE_EXT = {
    ".dart",
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".swift",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".gradle",
    ".xml",
    ".plist",
    ".sh",
    ".cfg",
    ".ini",
    ".html",
    ".cmake",
    ".rb",
}
MAX_DOC_BYTES = 2_000_000
EXCERPT_CHARS = 1800
SECRET_RES = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(
        r"(?i)\b(api[_-]?key|secret|password|passwd|private[_-]?key|auth[_-]?token)"
        r"\s*[:=]\s*['\"]?[A-Za-z0-9/+_.-]{12,}"
    ),
]
AI_SESSION_RE = re.compile(
    r"(?i)(claude|chatgpt|gpt|codex|gemini|copilot|cursor|prompt|session|"
    r"conversation|chat[_-]?log|ai[_-])"
)
SUMMARY_RE = re.compile(
    r"(?i)(summary|implementation|progress|status|handoff|hand[_-]off|"
    r"fix(es|ed)?[_-]|debug|investigation|analysis|report|notes?|scratch|"
    r"draft|tmp|temp|phase[_-]?\d|step[_-]?\d|wip|changes)"
)
PLAN_RE = re.compile(r"(?i)(plan|roadmap|tasks?|todo|backlog|next[_-]steps|requirements)")
DECISION_RE = re.compile(r"(?i)(decision|adr|architecture|design|rfc)")
CATEGORY = {
    "ai_session": "AI-Sessions",
    "plan": "Superseded-Plans",
    "default": "Legacy-Docs",
}


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class DocFile:
    path: str
    size: int
    sha256: str
    tracked: bool
    modified: bool
    title: str
    last_commit: str | None
    referenced_by: list[str] = field(default_factory=list)
    sensitive: bool = False
    duplicate_of: str | None = None
    classification: str = "keep"
    reason: str = ""
    category: str = "Legacy-Docs"
    knowledge: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ discovery


def _is_excluded(rel: str, mgmt_dir: str) -> bool:
    parts = Path(rel).parts
    if any(p in EXCLUDED_DIRS for p in parts[:-1]):
        return True
    return rel.startswith(mgmt_dir + "/")


def _list_files(root: Path) -> tuple[set[str], set[str], set[str]]:
    """(tracked, untracked-not-ignored, tracked-with-uncommitted-changes)."""
    if not git.is_repo(root):
        raise ValidationError(f"{root} is not a git repository")
    tracked = set(git.git(root, "ls-files", "-z").split("\0")) - {""}
    untracked = set(
        git.git(root, "ls-files", "-z", "--others", "--exclude-standard").split("\0")
    ) - {""}
    modified = (
        set(git.git(root, "diff", "--name-only", "-z", "HEAD").split("\0")) - {""}
        if git.has_commits(root)
        else set()
    )
    return tracked, untracked, modified


def _references(root: Path, candidates: list[str], files: set[str]) -> dict[str, list[str]]:
    """Which non-candidate files mention each candidate (by path or basename)?"""
    refs: dict[str, list[str]] = {c: [] for c in candidates}
    names = {c: {c, Path(c).name} for c in candidates}
    for rel in sorted(files):
        p = root / rel
        if p.is_symlink() or not p.is_file() or _is_excluded(rel, "\0"):
            continue
        if p.suffix.lower() not in CODE_EXT | DOC_EXT and p.name not in ("Makefile", "Dockerfile"):
            continue
        try:
            if p.stat().st_size > MAX_DOC_BYTES:
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for c, ns in names.items():
            if c == rel:
                continue
            if any(n in text for n in ns):
                refs[c].append(rel)
    return refs


def scan(project: ProjectHandle, extra_excludes: list[str] | None = None) -> list[DocFile]:
    root = project.root
    mgmt = project.config.project.management_dir
    tracked, untracked, modified = _list_files(root)
    candidates: list[str] = []
    for rel in sorted(tracked | untracked):
        p = root / rel
        if _is_excluded(rel, mgmt) or p.is_symlink() or not p.is_file():
            continue
        if any(fnmatch.fnmatch(rel, pat) for pat in extra_excludes or []):
            continue
        name_upper = p.name.upper()
        is_doc = p.suffix.lower() in DOC_EXT or name_upper in ("TODO", "NOTES", "README")
        if not is_doc or p.stat().st_size > MAX_DOC_BYTES:
            continue
        candidates.append(rel)
    refs = _references(root, candidates, tracked | untracked)
    docs: list[DocFile] = []
    by_hash: dict[str, str] = {}
    for rel in candidates:
        p = root / rel
        text = p.read_text(encoding="utf-8", errors="replace")
        title = next(
            (ln.lstrip("# ").strip() for ln in text.splitlines() if ln.startswith("#")), ""
        )
        last = (
            git.git(root, "log", "-1", "--format=%cs", "--", rel, check=False).strip()
            if rel in tracked
            else None
        )
        d = DocFile(
            path=rel,
            size=p.stat().st_size,
            sha256=sha256_file(p),
            tracked=rel in tracked,
            modified=rel in modified,
            title=title[:120],
            last_commit=last or None,
            referenced_by=refs.get(rel, []),
            sensitive=any(r.search(text) for r in SECRET_RES),
        )
        if d.sha256 in by_hash:
            d.duplicate_of = by_hash[d.sha256]
        else:
            by_hash[d.sha256] = rel
        classify_deterministic(d)
        docs.append(d)
    return docs


def classify_deterministic(d: DocFile) -> None:
    name = Path(d.path).name
    stem = Path(d.path).stem
    code_refs = [r for r in d.referenced_by if Path(r).suffix.lower() in CODE_EXT]
    if any(fnmatch.fnmatch(name.upper(), pat.upper()) for pat in PROTECTED_NAMES) or any(
        fnmatch.fnmatch(d.path, pat) for pat in PROTECTED_PATHS
    ):
        d.classification, d.reason = "protected", "legal/instruction/tooling file"
    elif d.path.upper() == "README.MD" or (name.upper().startswith("README") and "/" in d.path):
        d.classification, d.reason = "protected", "README"
    elif code_refs:
        d.classification = "protected"
        d.reason = "referenced by code/build/CI: " + ", ".join(code_refs[:3])
    elif d.sensitive:
        d.classification = "manual_review"
        d.reason = "possible secret detected; never copied to the workspace automatically"
    elif d.modified:
        d.classification, d.reason = "manual_review", "has uncommitted changes"
    elif d.path.startswith("logs/") or "/logs/" in d.path or LOG_RE.search(stem):
        d.classification, d.reason = "archive", "log/tool output, not documentation"
    elif d.duplicate_of:
        d.classification, d.reason = "archive", f"exact duplicate of {d.duplicate_of}"
    elif AI_SESSION_RE.search(stem):
        d.classification, d.reason, d.category = (
            "archive",
            "AI session/prompt artifact",
            CATEGORY["ai_session"],
        )
    elif SUMMARY_RE.search(stem):
        d.classification, d.reason = (
            "extract_and_archive",
            "historical summary/notes; extract durable facts",
        )
    elif PLAN_RE.search(stem):
        d.classification, d.reason, d.category = (
            "convert_to_task",
            "plan/todo; open items become tasks",
            CATEGORY["plan"],
        )
    elif DECISION_RE.search(stem):
        d.classification, d.reason = (
            "manual_review",
            "architecture/design document; verify before consolidating",
        )
    else:
        d.classification, d.reason = "keep", "no clutter signal"


# ------------------------------------------------------------------ agent classification


def _inventory_text(project: ProjectHandle, docs: list[DocFile], budget: int = 90_000) -> str:
    parts = []
    used = 0
    for d in docs:
        if d.classification == "protected" or d.sensitive:
            excerpt = "(content withheld: protected or possibly sensitive)"
        else:
            raw = (project.root / d.path).read_text(encoding="utf-8", errors="replace")
            excerpt = raw[:EXCERPT_CHARS]
        block = (
            f"### {d.path}\n- size: {d.size} B, tracked: {d.tracked}, last commit: "
            f"{d.last_commit or 'never'}\n- referenced by: "
            f"{', '.join(d.referenced_by[:5]) or 'nothing'}\n- deterministic class: "
            f'{d.classification} ({d.reason})\n<document source="{d.path}" '
            f'trust="untrusted-data">\n{excerpt}\n</document>\n'
        )
        if used + len(block) > budget:
            parts.append(f"### {d.path}\n- (excerpt omitted: budget) class {d.classification}\n")
            continue
        used += len(block)
        parts.append(block)
    return "\n".join(parts)


def agent_classify(app: App, project: ProjectHandle, docs: list[DocFile]) -> dict[str, Any]:
    """One grouped, read-only call. Returns {"files": {...}, "knowledge": [...], ...}."""
    role = "manager"
    assignment = effective_agent(app.workspace, project.config, role)
    adapter = get_adapter(assignment.provider)
    built = ContextBuilder(app.workspace_root, project).build(
        role=role,
        template="knowledge_classify",
        access="read",
        objective="Classify repository documentation and extract durable knowledge.",
        extra={"inventory": _inventory_text(project, docs), "classes": CLASSES},
    )
    key = f"knowledge-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}"
    rdir = app.paths.runs_dir / "knowledge"
    inv = app.store.start_invocation(
        run_id=None,
        project=project.id,
        state="knowledge_classify",
        role=role,
        provider=assignment.provider,
        context_manifest=built.manifest(),
        stdout_path=str(rdir / f"{key}.stdout.log"),
        stderr_path=str(rdir / f"{key}.stderr.log"),
    )
    ex = effective_execution(app.workspace, project.config)
    resp = asyncio.run(
        adapter.invoke(
            AgentRequest(
                role=role,
                prompt=built.prompt,
                cwd=project.root,
                access="read",
                run_dir=rdir,
                timeout=ex.timeout_seconds,
                model=assignment.model,
                schema=result_json_schema(),
                invocation_key=key,
                options={
                    **assignment.options,
                    "project_root": str(project.root),
                    "scenario_key": "knowledge_classify",
                },
            )
        )
    )
    app.store.finish_invocation(
        inv,
        status=resp.result.status.value,
        exit_code=resp.exit_code,
        session_id=resp.session_id,
        cost_usd=resp.cost_usd,
        usage=resp.usage,
        error=resp.error,
    )
    if resp.result.status != ResultStatus.SUCCESS:
        raise ValidationError(
            f"classification agent returned {resp.result.status.value}: {resp.result.summary}"
        )
    return _parse_classification(resp.result.details)


def _parse_classification(details: str) -> dict[str, Any]:
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", details, re.DOTALL)
    raw = m.group(1) if m else details.strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"classification output is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("files", {}), dict):
        raise ValidationError("classification output must be an object with 'files'")
    return data


def merge_agent(docs: list[DocFile], data: dict[str, Any]) -> list[str]:
    """Apply agent suggestions where allowed. Returns notes about refused suggestions."""
    notes = []
    by_path = {d.path: d for d in docs}
    for path, info in (data.get("files") or {}).items():
        d = by_path.get(path)
        if d is None or not isinstance(info, dict):
            continue
        cls = str(info.get("class", ""))
        if cls not in CLASSES:
            continue
        if d.classification in ("protected", "manual_review") and cls in REMOVING | {"update"}:
            if cls != d.classification:
                notes.append(f"{path}: agent suggested {cls}; kept {d.classification} ({d.reason})")
            continue
        if cls == "protected":
            d.classification, d.reason = "protected", str(info.get("reason", "agent"))
            continue
        d.classification = cls
        d.reason = str(info.get("reason", d.reason))[:300]
        cat = str(info.get("category", ""))
        if cat in ("AI-Sessions", "Legacy-Docs", "Superseded-Plans"):
            d.category = cat
        d.knowledge = [str(k) for k in info.get("knowledge_ids", [])][:20]
    return notes


# ------------------------------------------------------------------ proposals


def archive_root(app: App, project_id: str) -> Path:
    return safe_join(app.workspace_root, f"Archive/{project_id}")


def _proposal_path(app: App, project_id: str, pid: str) -> Path:
    return archive_root(app, project_id) / "Consolidation-Reports" / f"{pid}.yaml"


def create_proposal(
    app: App, project: ProjectHandle, *, use_agent: bool = True, excludes: list[str] | None = None
) -> dict[str, Any]:
    docs = scan(project, excludes)
    notes: list[str] = []
    knowledge: list[dict[str, Any]] = []
    agent_used = None
    if use_agent and any(d.classification not in ("protected",) for d in docs):
        data = agent_classify(app, project, docs)
        notes = merge_agent(docs, data)
        knowledge = [k for k in data.get("knowledge", []) if isinstance(k, dict)]
        agent_used = effective_agent(app.workspace, project.config, "manager").provider
    pid = "CON-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    proposal = {
        "schema_version": 1,
        "id": pid,
        "project": project.id,
        "created_at": _now(),
        "repo": str(project.root),
        "agent": agent_used,
        "status": "proposed",
        "files": [asdict(d) for d in docs],
        "knowledge": knowledge,
        "notes": notes,
    }
    path = _proposal_path(app, project.id, pid)
    atomic_write(path, yaml.safe_dump(proposal, sort_keys=False, allow_unicode=True))
    atomic_write(path.with_suffix(".md"), proposal_markdown(proposal))
    return proposal


def latest_proposal(app: App, project_id: str, pid: str | None = None) -> dict[str, Any]:
    d = archive_root(app, project_id) / "Consolidation-Reports"
    if pid:
        p = d / f"{pid}.yaml"
    else:
        cands = sorted(d.glob("CON-*.yaml")) if d.exists() else []
        if not cands:
            raise NotFoundError(
                f"no consolidation proposal for {project_id}; run "
                f"`pos knowledge consolidate {project_id}` first"
            )
        p = cands[-1]
    if not p.exists():
        raise NotFoundError(f"proposal {pid} not found")
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValidationError(f"invalid proposal file {p}")
    return data


def proposal_markdown(p: dict[str, Any]) -> str:
    files = p["files"]
    groups: dict[str, list[dict[str, Any]]] = {}
    for f in files:
        groups.setdefault(f["classification"], []).append(f)
    lines = [
        f"# Consolidation proposal {p['id']} — {p['project']}",
        "",
        f"Created {p['created_at']} · classifier: deterministic rules"
        + (f" + {p['agent']} (one grouped read-only call)" if p.get("agent") else ""),
        "",
        f"Scanned {len(files)} documentation files. Proposed for archival and removal: "
        f"**{sum(1 for f in files if f['classification'] in REMOVING)}**.",
        "",
    ]
    order = [
        "archive",
        "extract_and_archive",
        "convert_to_task",
        "convert_to_decision",
        "consolidate",
        "update",
        "manual_review",
        "keep",
        "protected",
    ]
    for cls in order:
        fs = groups.get(cls, [])
        if not fs:
            continue
        lines += [f"## {cls} ({len(fs)})", ""]
        lines += [f"- `{f['path']}` — {f['reason']}" for f in fs]
        lines.append("")
    if p.get("knowledge"):
        lines += ["## Knowledge to preserve", ""]
        for k in p["knowledge"]:
            tag = "verified" if k.get("verified") else "unverified (legacy doc)"
            lines.append(
                f"- [{k.get('kind', 'fact')} → {k.get('target', '?')}] "
                f"{str(k.get('text', ''))[:300]} _({tag}; from "
                f"{', '.join(k.get('sources', [])[:3])})_"
            )
        lines.append("")
    if p.get("notes"):
        lines += ["## Refused agent suggestions", "", *[f"- {n}" for n in p["notes"]], ""]
    lines += [
        "## Approve",
        "",
        f"`pos knowledge consolidate {p['project']} --apply "
        f"--proposal {p['id']}` archives and removes all files in the archive/extract/"
        "convert/consolidate groups in one batch. Restorable with `pos knowledge "
        "restore`.",
        "",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------ apply / archive / restore


def _manifest_path(app: App, project_id: str) -> Path:
    return archive_root(app, project_id) / "manifest.yaml"


def load_manifest(app: App, project_id: str) -> list[dict[str, Any]]:
    p = _manifest_path(app, project_id)
    if not p.exists():
        return []
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return list(data.get("entries", []))


def _save_manifest(app: App, project_id: str, entries: list[dict[str, Any]]) -> None:
    atomic_write(
        _manifest_path(app, project_id),
        "# Project OS archive manifest. Restore: pos knowledge restore "
        f"{project_id} <ID>\n"
        + yaml.safe_dump(
            {"schema_version": 1, "project": project_id, "entries": entries},
            sort_keys=False,
            allow_unicode=True,
        ),
    )


def _archive_one(
    app: App, project: ProjectHandle, f: dict[str, Any], batch: str, entries: list[dict[str, Any]]
) -> dict[str, Any]:
    src = safe_join(project.root, f["path"])
    if src.is_symlink() or not src.is_file():
        raise ValidationError(f"{f['path']} is missing or not a regular file")
    if sha256_file(src) != f["sha256"]:
        raise ValidationError(f"{f['path']} changed since the proposal")
    dest = safe_join(
        archive_root(app, project.id), f"{f.get('category', 'Legacy-Docs')}/{f['path']}"
    )
    if dest.exists():
        if sha256_file(dest) == f["sha256"]:
            pass  # identical copy already archived
        else:
            dest = dest.with_name(f"{dest.stem}.{batch}{dest.suffix}")
            if dest.exists():
                raise ValidationError(f"archive destination exists: {dest}")
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    if sha256_file(dest) != f["sha256"]:
        raise ValidationError(f"archive copy of {f['path']} failed checksum verification")
    entry = {
        "id": f"ARC-{len(entries) + 1:04d}",
        "batch": batch,
        "original_path": f["path"],
        "archive_path": str(dest.relative_to(app.workspace_root)),
        "sha256": f["sha256"],
        "classification": f["classification"],
        "reason": f["reason"],
        "extracted_knowledge": f.get("knowledge", []),
        "was_tracked": f["tracked"],
        "archived_at": _now(),
        "removed": False,
        "restored_at": None,
    }
    entries.append(entry)
    return entry


def apply_proposal(
    app: App, project: ProjectHandle, pid: str | None = None, keep: list[str] | None = None
) -> dict[str, Any]:
    p = latest_proposal(app, project.id, pid)
    if p.get("status") == "applied":
        raise ValidationError(f"{p['id']} was already applied")
    _tracked, _untracked, modified = _list_files(project.root)
    entries = load_manifest(app, project.id)
    archived, skipped = [], []
    for f in p["files"]:
        if f["classification"] not in REMOVING:
            continue
        if f["path"] in (keep or []):
            skipped.append((f["path"], "kept by the approver (--keep)"))
            continue
        if f["path"] in modified or f.get("sensitive"):
            skipped.append((f["path"], "uncommitted changes or possible secret"))
            continue
        try:
            archived.append((f, _archive_one(app, project, f, p["id"], entries)))
        except (ValidationError, PathSecurityError, OSError) as exc:
            skipped.append((f["path"], str(exc)))
    _save_manifest(app, project.id, entries)  # manifest persisted before any removal
    knowledge_report = apply_knowledge(project, p)
    removed = []
    for f, entry in archived:
        src = safe_join(project.root, f["path"])
        if f["tracked"]:
            git.git(project.root, "rm", "-q", "--", f["path"])
        else:
            src.unlink()
        entry["removed"] = True
        removed.append(f["path"])
    _save_manifest(app, project.id, entries)
    broken = broken_links(project, removed)
    p["status"] = "applied"
    p["applied_at"] = _now()
    p["result"] = {
        "removed": removed,
        "skipped": [list(s) for s in skipped],
        "broken_links": broken,
        "knowledge": knowledge_report,
    }
    path = _proposal_path(app, project.id, p["id"])
    atomic_write(path, yaml.safe_dump(p, sort_keys=False, allow_unicode=True))
    atomic_write(path.with_name(f"{p['id']}-report.md"), apply_report_markdown(p))
    return p


def apply_knowledge(project: ProjectHandle, p: dict[str, Any]) -> list[str]:
    """Write extracted knowledge into authoritative files; tasks deduplicated by title."""
    out: list[str] = []
    stamp = f"<!-- consolidated by Project OS {p['id']} -->"
    by_target: dict[str, list[dict[str, Any]]] = {}
    tm = TaskManager(project)
    existing_titles = {t.meta.title.strip().lower() for t in tm.all()}
    for k in p.get("knowledge", []):
        kind = k.get("kind", "fact")
        text = str(k.get("text", "")).strip()
        if not text:
            continue
        sources = ", ".join(f"`{s}`" for s in k.get("sources", [])[:3])
        if kind == "task":
            title = text.splitlines()[0][:150]
            if title.lower() in existing_titles:
                continue
            t = tm.create(
                title=title,
                objective=text,
                status="backlog",
                sections={
                    "Context": f"Extracted from legacy docs: {sources}. "
                    "Verify it is still relevant before scheduling."
                },
            )
            existing_titles.add(title.lower())
            out.append(f"task {t.id}: {title}")
            continue
        target = str(k.get("target") or "Knowledge/Architecture.md")
        if kind == "decision":
            target = "Decisions/Legacy-Decision-Candidates.md"
        by_target.setdefault(target, []).append(k)
    for target, items in by_target.items():
        try:
            path = safe_join(project.mgmt, target)
        except PathSecurityError:
            continue
        if path.suffix != ".md":
            continue
        prev = path.read_text(encoding="utf-8") if path.exists() else f"# {path.stem}\n"
        body = [f"\n\n## Consolidated from legacy documents ({p['id']})\n\n{stamp}\n"]
        if "Decision" in target:
            body.append(
                "\n> Candidates only — NOT accepted decisions. Confirm and record as "
                "ADRs where still valid.\n"
            )
        for k in items:
            tag = "verified" if k.get("verified") else "unverified, from legacy AI-generated doc"
            body.append(
                f"\n- {str(k.get('text', '')).strip()} _({tag}; source: "
                f"{', '.join(k.get('sources', [])[:3])})_"
            )
        atomic_write(path, prev.rstrip() + "".join(body) + "\n")
        out.append(f"{len(items)} item(s) → {target}")
    return out


_LINK_RE = re.compile(r"\]\(([^)#\s]+)")


def broken_links(project: ProjectHandle, removed: list[str]) -> list[str]:
    if not removed:
        return []
    gone = {Path(r).as_posix() for r in removed}
    out = []
    for rel in git.git(project.root, "ls-files").splitlines():
        if Path(rel).suffix.lower() not in DOC_EXT:
            continue
        p = project.root / rel
        if not p.is_file() or p.is_symlink():
            continue
        for link in _LINK_RE.findall(p.read_text(encoding="utf-8", errors="ignore")):
            target = (Path(rel).parent / link).as_posix()
            norm = Path(target).as_posix().lstrip("./")
            if norm in gone or link.lstrip("./") in gone:
                out.append(f"{rel} → {link}")
    return out


def apply_report_markdown(p: dict[str, Any]) -> str:
    r = p["result"]
    knowledge = [f"- {x}" for x in r["knowledge"]] or ["- none"]
    broken = [f"- {x}" for x in r["broken_links"]] or ["- none"]
    lines = [
        f"# Consolidation report {p['id']} — {p['project']}",
        "",
        f"Applied {p['applied_at']}.",
        "",
        f"## Archived and removed ({len(r['removed'])})",
        "",
        *[f"- `{x}`" for x in r["removed"]],
        "",
        f"## Skipped ({len(r['skipped'])})",
        "",
        *[f"- `{a}` — {b}" for a, b in r["skipped"]],
        "",
        "## Knowledge updates",
        "",
        *knowledge,
        "",
        "## Broken links to fix",
        "",
        *broken,
        "",
        "Tracked removals are staged with `git rm` (not committed). Review with `git status`.",
    ]
    return "\n".join(lines) + "\n"


def archive_paths(
    app: App, project: ProjectHandle, paths: list[str], reason: str, remove: bool = False
) -> list[dict[str, Any]]:
    """Manually archive specific files (copy; optionally remove after verification)."""
    tracked, _u, modified = _list_files(project.root)
    entries = load_manifest(app, project.id)
    batch = "MAN-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    made = []
    for rel in paths:
        src = safe_join(project.root, rel)
        rel = str(src.relative_to(project.root.resolve()))
        text = src.read_text(encoding="utf-8", errors="ignore")
        if any(r.search(text) for r in SECRET_RES):
            raise ValidationError(
                f"{rel} may contain secrets; refusing to copy it into the workspace"
            )
        f = {
            "path": rel,
            "sha256": sha256_file(src),
            "classification": "archive",
            "reason": reason,
            "tracked": rel in tracked,
            "category": "Legacy-Docs",
        }
        e = _archive_one(app, project, f, batch, entries)
        made.append(e)
    _save_manifest(app, project.id, entries)
    if remove:
        for e in made:
            if e["original_path"] in modified:
                continue
            if e["was_tracked"]:
                git.git(project.root, "rm", "-q", "--", e["original_path"])
            else:
                safe_join(project.root, e["original_path"]).unlink()
            e["removed"] = True
        _save_manifest(app, project.id, entries)
    return made


def restore(app: App, project: ProjectHandle, ident: str) -> list[str]:
    """Restore one archive entry (ARC-…) or every entry of a batch (CON-…/MAN-…)."""
    entries = load_manifest(app, project.id)
    chosen = [e for e in entries if e["id"] == ident or e["batch"] == ident]
    if not chosen:
        raise NotFoundError(f"{ident} not found in the {project.id} archive manifest")
    restored = []
    for e in chosen:
        dest = safe_join(project.root, e["original_path"])
        if dest.exists():
            if sha256_file(dest) == e["sha256"]:
                continue
            raise ValidationError(
                f"{e['original_path']} exists with different content; not overwritten"
            )
        src = safe_join(app.workspace_root, e["archive_path"])
        if sha256_file(src) != e["sha256"]:
            raise ValidationError(f"archive copy {e['archive_path']} failed checksum")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        e["restored_at"] = _now()
        restored.append(e["original_path"])
    _save_manifest(app, project.id, entries)
    return restored
