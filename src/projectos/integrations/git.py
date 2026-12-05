"""Git CLI integration. All commands use argv lists; nothing goes through a shell."""

from __future__ import annotations

import contextlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from projectos.exceptions import GitError

_SLUG_RE = re.compile(r"[^a-z0-9]+")
BRANCH_PREFIX = {
    "feature": "feature",
    "bug": "fix",
    "refactor": "refactor",
    "docs": "docs",
    "chore": "chore",
    "research": "research",
    "review": "review",
}


def git(cwd: Path, *args: str, check: bool = True, timeout: int = 60) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_env(),
        )
    except FileNotFoundError as exc:
        raise GitError("git executable not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {' '.join(args)} timed out") from exc
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _env() -> dict[str, str]:
    import os

    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    return env


def is_repo(path: Path) -> bool:
    try:
        return git(path, "rev-parse", "--is-inside-work-tree", check=False).strip() == "true"
    except GitError:
        return False


def toplevel(path: Path) -> Path:
    return Path(git(path, "rev-parse", "--show-toplevel").strip())


def has_commits(path: Path) -> bool:
    return bool(git(path, "rev-parse", "--verify", "-q", "HEAD", check=False).strip())


def current_branch(path: Path) -> str | None:
    out = git(path, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip()
    return out or None


def discover_base_branch(path: Path) -> str | None:
    out = git(
        path, "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD", check=False
    ).strip()
    if out:
        return out.split("/", 1)[1]
    for name in ("main", "master", "trunk", "develop"):
        if git(path, "rev-parse", "--verify", "-q", f"refs/heads/{name}", check=False).strip():
            return name
    return current_branch(path)


@dataclass
class Status:
    dirty: bool
    entries: list[str]


def status(path: Path) -> Status:
    out = git(path, "status", "--porcelain=v1", "--untracked-files=all")
    entries = [line for line in out.splitlines() if line.strip()]
    return Status(dirty=bool(entries), entries=entries)


def head(path: Path) -> str:
    return git(path, "rev-parse", "HEAD").strip()


def branch_name(task_id: str, title: str, task_type: str = "feature") -> str:
    slug = _SLUG_RE.sub("-", title.lower()).strip("-")
    if len(slug) > 40:
        slug = slug[:41].rsplit("-", 1)[0]
    slug = slug.strip("-") or "work"
    return f"{BRANCH_PREFIX.get(task_type, 'feature')}/{task_id}-{slug}"


def branch_exists(path: Path, branch: str) -> bool:
    return bool(
        git(path, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).strip()
    )


def create_worktree(repo: Path, worktree: Path, branch: str, base: str) -> str:
    """Create an isolated worktree on a new branch from `base`. Never touches the user tree."""
    if worktree.exists():
        raise GitError(f"worktree path already exists: {worktree}")
    if not has_commits(repo):
        raise GitError("repository has no commits; cannot create an isolated worktree")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    if branch_exists(repo, branch):
        raise GitError(f"branch {branch} already exists; refusing to reuse it")
    git(repo, "worktree", "add", "-b", branch, str(worktree), base)
    return head(worktree)


def attach_worktree(repo: Path, worktree: Path, branch: str) -> None:
    """Check out an existing branch (e.g. a preserved run branch) in a new worktree."""
    if worktree.exists():
        raise GitError(f"worktree path already exists: {worktree}")
    if not branch_exists(repo, branch):
        raise GitError(f"branch {branch} does not exist")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "prune")
    git(repo, "worktree", "add", str(worktree), branch)


def remove_worktree(repo: Path, worktree: Path, *, force: bool = False) -> None:
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    git(repo, *args, str(worktree))


def changed_files(worktree: Path, base_commit: str) -> list[str]:
    tracked = git(worktree, "diff", "--name-only", base_commit).splitlines()
    untracked = git(worktree, "ls-files", "--others", "--exclude-standard").splitlines()
    return sorted({f for f in [*tracked, *untracked] if f})


def diff(worktree: Path, base_commit: str, max_bytes: int = 200_000) -> str:
    git(worktree, "add", "-N", ".")  # intent-to-add so untracked files show in the diff
    out = git(worktree, "diff", base_commit)
    return out if len(out) <= max_bytes else out[:max_bytes] + "\n[diff truncated]\n"


def _blob(worktree: Path, rel: str) -> str | None:
    p = worktree / rel
    if not p.exists() and not p.is_symlink():
        return None
    return git(worktree, "hash-object", "--no-filters", "--", rel).strip()


def _head_mode(worktree: Path, rel: str) -> str | None:
    out = git(worktree, "ls-tree", "HEAD", "--", rel, check=False).split()
    return out[0] if out else None


def uncommitted_changes(worktree: Path) -> list[dict[str, Any]]:
    """Uncommitted changes with enough state to recognise them later unchanged:
    {path, status, mode_only, head_mode, blob}. Ignored files are not included."""
    out: list[dict[str, Any]] = []
    raw = git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    entries = raw.split("\0")
    i = 0
    while i < len(entries):
        e = entries[i]
        i += 1
        if not e:
            continue
        xy, rel = e[:2], e[3:]
        if "R" in xy or "C" in xy:
            i += 1  # skip the rename source
        mode_only = False
        if xy.strip() == "M":
            numstat = git(worktree, "diff", "HEAD", "--numstat", "--", rel, check=False).split()
            mode_only = bool(numstat) and numstat[0] == "0" and numstat[1] == "0"
        out.append(
            {
                "path": rel,
                "status": xy.strip() or xy,
                "mode_only": mode_only,
                "head_mode": _head_mode(worktree, rel),
                "blob": _blob(worktree, rel),
            }
        )
    return out


def commit_all(
    worktree: Path, message: str, keep: list[dict[str, Any]] | None = None
) -> str | None:
    """Commit every change except the `keep` entries (changes made outside Project OS) that are
    still exactly as recorded; those stay uncommitted in the worktree for the human. A kept
    mode-only change on a file that was edited since keeps its old mode in the commit."""
    git(worktree, "add", "-A")
    for k in keep or []:
        rel = k["path"]
        if _blob(worktree, rel) == k.get("blob"):
            git(worktree, "reset", "-q", "--", rel, check=False)
        elif k.get("mode_only") and k.get("head_mode") in ("100644", "100755"):
            flag = "+x" if k["head_mode"] == "100755" else "-x"
            git(worktree, "update-index", f"--chmod={flag}", "--", rel, check=False)
    if not git(worktree, "diff", "--cached", "--name-only").strip() and not merging(worktree):
        return None
    git(
        worktree,
        "-c",
        "user.name=Project OS",
        "-c",
        "user.email=projectos@localhost",
        "commit",
        "-q",
        "-m",
        message,
    )
    return head(worktree)


def tree_fingerprint(worktree: Path) -> str:
    """Tree id of the worktree's full content (tracked + untracked, honoring .gitignore),
    computed with a temporary index so the real index is untouched."""
    import os
    import tempfile

    fd, idx = tempfile.mkstemp(prefix="pos-index-")
    os.close(fd)
    os.unlink(idx)
    env = _env()
    env["GIT_INDEX_FILE"] = idx
    try:
        for args in (["read-tree", "HEAD"], ["add", "-A"], ["write-tree"]):
            proc = subprocess.run(
                ["git", *args], cwd=worktree, capture_output=True, text=True, env=env, timeout=120
            )
            if proc.returncode != 0:
                raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout.strip()
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(idx)


def is_clean(path: Path) -> bool:
    return not status(path).dirty


def tracked_changes(path: Path) -> list[str]:
    """Modified/staged tracked files (untracked files excluded)."""
    out = git(path, "status", "--porcelain=v1", "--untracked-files=no")
    return [ln[3:] for ln in out.splitlines() if ln.strip()]


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    proc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=repo,
        capture_output=True,
        text=True,
        env=_env(),
    )
    return proc.returncode == 0


def merge_conflicts(repo: Path, target: str, branch: str) -> list[str]:
    """Conflicting paths of merging `branch` into `target`, computed without touching any
    working tree (git merge-tree --write-tree)."""
    proc = subprocess.run(
        ["git", "merge-tree", "--write-tree", "--name-only", target, branch],
        cwd=repo,
        capture_output=True,
        text=True,
        env=_env(),
        timeout=120,
    )
    if proc.returncode == 0:
        return []
    if proc.returncode == 1:
        lines = proc.stdout.splitlines()[1:]
        files = []
        for ln in lines:
            if not ln.strip():
                break
            files.append(ln.strip())
        return files or ["(conflict)"]
    raise GitError(f"merge-tree failed: {proc.stderr.strip()}")


# Append-mostly documents many tasks add to: a conflict there means "keep both sides".
UNION_DOC_PREFIXES = (".projectos/management/Knowledge/",)


def union_doc(path: str) -> bool:
    return path.startswith(UNION_DOC_PREFIXES) and path.endswith(".md")


def conflicted_files(worktree: Path) -> list[str]:
    out = git(worktree, "diff", "--name-only", "--diff-filter=U", check=False)
    return [f for f in out.splitlines() if f.strip()]


def resolve_union_docs(worktree: Path) -> list[str]:
    """During a conflicted merge, resolve Knowledge documents by keeping both sides (git's
    union merge) and stage them. Returns the paths still in conflict."""
    import tempfile

    remaining = []
    for rel in conflicted_files(worktree):
        if not union_doc(rel):
            remaining.append(rel)
            continue
        with tempfile.TemporaryDirectory(prefix="pos-union-") as tmp:
            stages = []
            for n in (2, 1, 3):  # ours, base, theirs (base empty when both added the file)
                f = Path(tmp) / f"stage{n}"
                f.write_text(git(worktree, "show", f":{n}:{rel}", check=False))
                stages.append(str(f))
            proc = subprocess.run(
                ["git", "merge-file", "-p", "--union", *stages],
                cwd=worktree,
                capture_output=True,
                text=True,
                env=_env(),
                timeout=60,
            )
            if proc.returncode < 0 or proc.returncode > 127:
                remaining.append(rel)
                continue
        (worktree / rel).write_text(proc.stdout)
        git(worktree, "add", "--", rel)
    return remaining


def merge_in(worktree: Path, ref: str, message: str) -> list[str]:
    """Merge `ref` into the worktree's branch as Project OS. Knowledge-doc conflicts are
    resolved by union; when nothing else conflicts the merge is committed and [] returned.
    Otherwise the merge stays in progress (conflict markers in the files) and the paths
    still in conflict are returned."""
    ident = ["-c", "user.name=Project OS", "-c", "user.email=projectos@localhost"]
    proc = subprocess.run(
        ["git", *ident, "merge", "--no-ff", "--no-commit", ref],
        cwd=worktree,
        capture_output=True,
        text=True,
        env=_env(),
        timeout=300,
    )
    if proc.returncode != 0 and not conflicted_files(worktree):
        raise GitError(f"merge of {ref} failed: {(proc.stderr or proc.stdout).strip()[:500]}")
    remaining = resolve_union_docs(worktree)
    if remaining:
        return remaining
    if git(worktree, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).strip():
        git(worktree, *ident, "commit", "-q", "--no-edit", "-m", message)
    return []


def merging(worktree: Path) -> bool:
    return bool(git(worktree, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).strip())


_MARKER = re.compile(r"^(<<<<<<< |>>>>>>> |=======$)", re.MULTILINE)


def conflict_markers(worktree: Path, files: list[str]) -> list[str]:
    """Files that still contain merge conflict markers."""
    out = []
    for rel in files:
        f = worktree / rel
        try:
            text = f.read_text(encoding="utf-8", errors="replace") if f.is_file() else ""
        except OSError:
            continue
        if re.search(r"^<<<<<<< ", text, re.MULTILINE) and _MARKER.search(text):
            out.append(rel)
    return out


def rev(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", ref).strip()


def worktree_list(repo: Path) -> list[dict[str, str]]:
    out = git(repo, "worktree", "list", "--porcelain")
    items: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for ln in out.splitlines():
        if not ln.strip():
            if cur:
                items.append(cur)
            cur = {}
            continue
        key, _, val = ln.partition(" ")
        cur[key] = val
    if cur:
        items.append(cur)
    return items
