"""Scoped human authorization for protected paths (e.g. CI workflow files).

A grant names one exact repository path, a reason, who granted it, and its scope:

- run scope: stored in the run checkpoint; void once the run ends (or at `expires`).
- task scope: stored in the task's metadata; void when the task is done/cancelled or at
  `expires`.

Grants never cover prohibited paths (`.git`, `.projectos/` configuration, Project OS records,
credential files) and never use patterns: there is no blanket access.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from projectos.core.policy_engine import path_policy
from projectos.exceptions import ValidationError
from projectos.storage.sqlite import iso, now

DEFAULT_TTL_HOURS = 168  # one week


def normalize(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if not p or p.startswith("/") or any(part in ("", "..") for part in p.split("/")):
        raise ValidationError(f"{path!r} is not a relative repository path")
    if any(ch in p for ch in "*?[]"):
        raise ValidationError(f"{path!r}: grants name exact paths; patterns are not allowed")
    return p


def check_grantable(path: str, mgmt_dir: str) -> str:
    p = normalize(path)
    policy = path_policy(p, mgmt_dir)
    if policy == "prohibited":
        raise ValidationError(f"{p} is a prohibited path; it cannot be authorized")
    if policy == "writable":
        raise ValidationError(f"{p} is not protected; no authorization is needed")
    return p


def make_grant(
    path: str,
    *,
    reason: str,
    scope: str,
    by: str,
    channel: str,
    decision: str | None = None,
    ttl_hours: int = DEFAULT_TTL_HOURS,
) -> dict[str, Any]:
    at = now()
    return {
        "path": path,
        "reason": reason[:500],
        "scope": scope,
        "by": by,
        "channel": channel,
        "decision": decision,
        "at": iso(at),
        "expires": iso(at + timedelta(hours=ttl_hours)),
    }


def is_active(grant: dict[str, Any]) -> bool:
    return str(grant.get("expires", "")) > (iso(now()) or "")


def active_paths(
    run_grants: list[dict[str, Any]],
    task_grants: list[dict[str, Any]] | None = None,
    task_open: bool = True,
) -> set[str]:
    grants = list(run_grants) + (list(task_grants or []) if task_open else [])
    return {g["path"] for g in grants if is_active(g)}


def drop_ungrantable(last_results: dict[str, dict[str, Any]], mgmt_dir: str) -> list[str]:
    """Remove declared path requests that can never be granted (absolute, outside the
    repository, patterns, prohibited). Used when a human resumes a run that was blocked by
    them: the stale request must not block every later attempt. Changes the agent actually
    makes to such paths are still caught after the step. Returns the dropped paths."""
    dropped: list[str] = []
    for r in last_results.values():
        if r.get("role") not in ("manager", "architect"):
            continue
        keep = []
        for item in r.get("required_path_permissions") or []:
            try:
                ok = path_policy(normalize(str(item.get("path", ""))), mgmt_dir) != "prohibited"
            except ValidationError:
                ok = False
            if ok:
                keep.append(item)
            else:
                dropped.append(str(item.get("path", "")))
        if r.get("required_path_permissions"):
            r["required_path_permissions"] = keep
    return dropped


def requested(last_results: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    """Protected-path permissions declared by the plan (manager/architect results)."""
    out: dict[str, dict[str, str]] = {}
    for r in last_results.values():
        if r.get("role") not in ("manager", "architect"):
            continue
        for item in r.get("required_path_permissions") or []:
            path = str(item.get("path", "")).strip()
            if path:
                out[path] = {"path": path, "reason": str(item.get("reason", ""))[:500]}
    return list(out.values())
