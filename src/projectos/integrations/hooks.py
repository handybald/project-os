"""Optional git hooks for deterministic validation only (never AI workflows).

Existing hooks are never overwritten: installation refuses if a non-Project-OS hook exists.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

from projectos.exceptions import ConflictError, GitError
from projectos.integrations import git

MARKER = "# projectos-managed-hook"


def hooks_dir(repo: Path) -> Path:
    path = Path(git.git(repo, "rev-parse", "--git-path", "hooks").strip())
    return path if path.is_absolute() else repo / path


def hook_script() -> str:
    exe = shlex.quote(sys.executable)
    return (
        f"#!/bin/sh\n{MARKER}\n# Validates Project OS task files and configuration. "
        f"Remove with `pos hooks uninstall`.\nexec {exe} -m projectos hooks run "
        f'--repo "$(git rev-parse --show-toplevel)"\n'
    )


def install(repo: Path) -> Path:
    if not git.is_repo(repo):
        raise GitError(f"{repo} is not a git repository")
    d = hooks_dir(repo)
    d.mkdir(parents=True, exist_ok=True)
    hook = d / "pre-commit"
    if hook.exists() and MARKER not in hook.read_text(encoding="utf-8", errors="replace"):
        raise ConflictError(
            f"{hook} already exists and is not managed by Project OS; add "
            f"`{sys.executable} -m projectos hooks run --repo .` to it manually"
        )
    hook.write_text(hook_script(), encoding="utf-8")
    os.chmod(hook, 0o755)  # noqa: S103 - git hooks must be executable
    return hook


def uninstall(repo: Path) -> bool:
    hook = hooks_dir(repo) / "pre-commit"
    if hook.exists() and MARKER in hook.read_text(encoding="utf-8", errors="replace"):
        hook.unlink()
        return True
    return False
