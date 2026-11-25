"""Run-specific snapshot of the current (possibly uncommitted) management context.

Run worktrees contain the committed application source. Project OS management files change
continuously and are often uncommitted, so agents get a read-only copy of the *current*
relevant management documents in the run directory (outside every repository):

    <runs>/<RUN>/context/current/   AGENTS.md, <mgmt>/{Overview,…}.md, Knowledge/**, Decisions/*,
                                    Risks/*, Tasks/<current task>/*
    <runs>/<RUN>/context/manifest.json   version, content hash, files with sha256

Only Markdown is copied, never symlinks, never files with possible secrets, never application
source, archives, other tasks, or Reports. The copy is regenerated before each agent invocation;
the version only increases when content changed. Agents cannot affect the authoritative records
through it.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from projectos.security import find_secrets
from projectos.services.workspace_service import ProjectHandle
from projectos.storage.markdown import atomic_write

MAX_FILE_BYTES = 200_000
MAX_TOTAL_BYTES = 2_000_000


@dataclass
class Snapshot:
    path: Path
    version: int
    digest: str
    files: list[dict[str, object]]
    skipped: list[str]


def _candidates(proj: ProjectHandle, task_id: str | None) -> list[tuple[Path, str]]:
    """(source path, snapshot-relative path) pairs, in a stable order."""
    mgmt_rel = proj.config.project.management_dir
    out: list[tuple[Path, str]] = []
    agents = proj.root / "AGENTS.md"
    if agents.exists():
        out.append((agents, "AGENTS.md"))
    mgmt = proj.mgmt
    for p in sorted(mgmt.glob("*.md")):
        out.append((p, f"{mgmt_rel}/{p.name}"))
    for sub in ("Knowledge", "Decisions", "Risks"):
        base = mgmt / sub
        if base.is_dir():
            for p in sorted(base.rglob("*.md")):
                out.append((p, f"{mgmt_rel}/{p.relative_to(mgmt)}"))
    if task_id:
        tdir = mgmt / "Tasks" / task_id
        if tdir.is_dir():
            for p in sorted(tdir.glob("*.md")):
                out.append((p, f"{mgmt_rel}/Tasks/{task_id}/{p.name}"))
    return out


def refresh(proj: ProjectHandle, run_dir: Path, task_id: str | None) -> Snapshot:
    root = run_dir / "context"
    manifest_path = root / "manifest.json"
    previous = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    files: list[dict[str, object]] = []
    skipped: list[str] = []
    blobs: dict[str, bytes] = {}
    total = 0
    for src, rel in _candidates(proj, task_id):
        try:
            st = src.lstat()
        except OSError:
            continue
        if src.is_symlink() or not src.is_file():
            skipped.append(f"{rel}: not a regular file")
            continue
        if st.st_size > MAX_FILE_BYTES or total + st.st_size > MAX_TOTAL_BYTES:
            skipped.append(f"{rel}: size limit")
            continue
        data = src.read_bytes()
        if find_secrets(data.decode("utf-8", "replace")):
            skipped.append(f"{rel}: possible secret, not copied")
            continue
        total += len(data)
        blobs[rel] = data
        files.append(
            {
                "path": rel,
                "source": str(src),
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
            }
        )
    digest = hashlib.sha256(
        json.dumps([(f["path"], f["sha256"]) for f in files]).encode()
    ).hexdigest()
    current = root / "current"
    if previous.get("digest") == digest and current.is_dir():
        version = int(previous.get("version", 1))
    else:
        version = int(previous.get("version", 0)) + 1
        staging = root / f".staging-{version}"
        if staging.exists():
            shutil.rmtree(staging)
        for rel, data in blobs.items():
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        if current.exists():
            shutil.rmtree(current)
        staging.mkdir(parents=True, exist_ok=True)
        staging.rename(current)
    atomic_write(
        manifest_path,
        json.dumps(
            {
                "version": version,
                "digest": digest,
                "task": task_id,
                "refreshed_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
                "files": files,
                "skipped": skipped,
            },
            indent=1,
        ),
    )
    return Snapshot(current, version, digest, files, skipped)
