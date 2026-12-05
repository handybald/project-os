"""Merge gate: verify the exact merge result before it lands on the target branch.

With `quality.merge_gate: true`, `pos merge` (CLI or Telegram) first merges the run branch
into a temporary, detached worktree of the target branch and runs, there:

- the project's base lint/typecheck/test commands;
- every configured component, in full (not only the ones the change touched): prepare,
  lint, typecheck, test, required artifacts — lockfiles must already exist (none generated);
- the project's `quality.merge_commands` (e.g. a debug build).

Only when everything passes does the real merge happen. The temporary worktree is always
removed; the user's checkout is untouched while the gate runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import shutil
import time
from pathlib import Path
from typing import Any

from projectos.core import components
from projectos.core.orchestrator import Orchestrator, digest_output
from projectos.daemon.process_manager import run_process, scrubbed_env
from projectos.exceptions import ConflictError, GitError
from projectos.integrations import git
from projectos.security import redact, safe_join
from projectos.services.workspace_service import App, ProjectHandle


def _steps(proj: ProjectHandle, wt: Path) -> list[dict[str, Any]]:
    v = proj.config.verification
    q = proj.config.quality
    out: list[dict[str, Any]] = []
    for group in (v.lint_commands, v.typecheck_commands, v.test_commands):
        for argv in group:
            out.append({"argv": argv, "cwd": wt, "label": "project", "network": True})
    for comp in v.components:
        wd = wt if comp.path == "." else safe_join(wt, comp.path)
        if comp.lock:
            out.append({"check_lock": wd / comp.lock.lockfile, "label": comp.name})
        for phase, cmds in comp.phases():
            for argv in cmds:
                net = phase == "prepare" and comp.network == "prepare"
                out.append(
                    {"argv": argv, "cwd": wd, "label": comp.name, "network": net, "comp": True}
                )
        for art in comp.artifacts:
            out.append({"artifact": safe_join(wd, art), "label": comp.name})
    for argv in q.merge_commands:
        out.append({"argv": argv, "cwd": wt, "label": "merge", "network": True})
    return out


async def _run_steps(
    steps: list[dict[str, Any]], timeout: int, log_dir: Path
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for i, step in enumerate(steps):
        if "check_lock" in step:
            ok = Path(step["check_lock"]).exists()
            results.append(
                {
                    "label": step["label"],
                    "command": f"(lockfile {Path(step['check_lock']).name})",
                    "exit_code": 0 if ok else 1,
                    "output_tail": "" if ok else "missing",
                }
            )
            if not ok:
                break
            continue
        if "artifact" in step:
            ok = Path(step["artifact"]).exists()
            results.append(
                {
                    "label": step["label"],
                    "command": f"(artifact {Path(step['artifact']).name})",
                    "exit_code": 0 if ok else 1,
                    "output_tail": "" if ok else "missing",
                }
            )
            if not ok:
                break
            continue
        env = (
            components.environment(log_dir, network=step["network"])
            if step.get("comp")
            else scrubbed_env()
        )
        res = await run_process(
            step["argv"],
            cwd=step["cwd"],
            timeout=timeout,
            env=env,
            stdout_path=log_dir / f"merge-gate-{i}.stdout.log",
            stderr_path=log_dir / f"merge-gate-{i}.stderr.log",
        )
        code = res.exit_code if res.started and not res.timed_out else 1
        results.append(
            {
                "label": step["label"],
                "command": " ".join(step["argv"]),
                "exit_code": code,
                "duration": round(res.duration, 1),
                "output_tail": redact(digest_output(res.stdout + "\n" + res.stderr, 2500))
                if code != 0
                else "",
            }
        )
        if code != 0:
            break  # the first failure is the evidence; later steps would not be
    return results


def run(
    app: App, proj: ProjectHandle, run_id: str, branch: str, target: str
) -> list[dict[str, Any]]:
    """Run the gate; raise ConflictError (nothing merged) unless every step passes."""
    root = proj.root
    v = proj.config.verification
    files = [
        f for f in git.git(root, "diff", "--name-only", f"{target}...{branch}").split("\n") if f
    ]
    if (
        v.skip_for_docs_only
        and files
        and not proj.config.quality.merge_commands
        and all(any(fnmatch.fnmatch(f, pat) for pat in v.docs_patterns) for f in files)
    ):
        # Same rule as run verification: documentation-only changes run no code checks.
        app.store.audit(
            actor="engine",
            channel="engine",
            action="merge.gate",
            target=run_id,
            allowed=True,
            detail={"skipped": "documentation-only", "files": files[:20]},
        )
        return [{"label": "gate", "command": "(skipped: documentation-only)", "exit_code": 0}]
    if not (v.all_commands() or v.components or proj.config.quality.merge_commands):
        raise ConflictError(
            f"merge gate is on for {proj.id} but it has no checks to run. Either add them, "
            f'e.g. `pos configure {proj.id} --test-cmd \'["python3","-m","pytest","-q"]\'` '
            f"(or `pos components add {proj.id} NAME --path DIR --test '[…]'`), or turn the "
            f"gate off: `pos configure {proj.id} --no-merge-gate`. Nothing was merged."
        )
    tmp = app.paths.worktrees_dir / proj.id / f"merge-gate-{run_id}-{int(time.time())}"
    log_dir = app.paths.runs_dir / run_id / "merge-gate"
    log_dir.mkdir(parents=True, exist_ok=True)
    tmp.parent.mkdir(parents=True, exist_ok=True)
    git.git(root, "worktree", "add", "--detach", str(tmp), target)
    try:
        try:
            git.git(tmp, "merge", "--no-ff", "--no-commit", branch, timeout=300)
        except GitError as exc:
            # Same rule as the real merge: Knowledge documents keep both sides.
            if not git.conflicted_files(tmp) or git.resolve_union_docs(tmp):
                raise ConflictError(f"merge gate: {branch} does not merge cleanly: {exc}") from exc
        Orchestrator._install_worktree_files(proj, tmp)
        steps = _steps(proj, tmp)
        if not steps:
            raise ConflictError(
                "merge gate is on but no verification is configured; add commands "
                "(pos configure / pos components add) or turn the gate off"
            )
        results = asyncio.run(_run_steps(steps, proj.config.quality.merge_timeout_seconds, log_dir))
    finally:
        with contextlib.suppress(GitError):
            git.git(tmp, "merge", "--abort", check=False)
        with contextlib.suppress(GitError):
            git.remove_worktree(root, tmp, force=True)
        shutil.rmtree(tmp, ignore_errors=True)
    app.store.audit(
        actor="engine",
        channel="engine",
        action="merge.gate",
        target=run_id,
        allowed=all(r["exit_code"] == 0 for r in results),
        detail={"steps": [(r["label"], r["command"], r["exit_code"]) for r in results]},
    )
    failed = [r for r in results if r["exit_code"] != 0]
    if failed or len(results) < len(steps):
        f = failed[0]
        raise ConflictError(
            f"merge gate failed — nothing merged. [{f['label']}] `{f['command']}` → "
            f"exit {f['exit_code']}\n{f['output_tail']}\n"
            f'Fix it with `pos revise {run_id} "<what failed>"` (keeps the branch), then merge '
            f"again. Logs: {log_dir}"
        )
    return results
