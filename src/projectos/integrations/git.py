"""Git CLI integration. All commands use argv lists; nothing goes through a shell."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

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


def commit_all(worktree: Path, message: str) -> str | None:
    git(worktree, "add", "-A")
    if not git(worktree, "diff", "--cached", "--name-only").strip():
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
