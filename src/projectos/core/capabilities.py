"""Provider capability matrix used by routing.

Capabilities are per provider and access mode (read-only analysis vs. workspace write) and
depend on the installed CLI version and the flags Project OS passes (sandbox/permission modes).
Nothing is assumed: a capability counts only if it is

- *verified* by a live probe (`pos providers probe NAME --yes`) for the installed version —
  Project OS checks the probe's effects on a disposable repository itself — or
- *observed* in the static table below (behaviour seen in real runs with the stated flags).

Anything else is unknown, and unknown counts as unavailable.
"""

from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path
from typing import Any

from projectos.storage.sqlite import Store, iso, now

CAPABILITIES = ("read", "edit", "create", "delete", "search", "shell", "git", "structured_output")
# Every agent call needs these; write calls also edit/create.
BASE_READ = {"read", "structured_output"}
BASE_WRITE = BASE_READ | {"edit", "create"}

# Observed behaviour with the flags in adapters/providers.py. Conservative on purpose.
OBSERVED: dict[str, dict[str, set[str]]] = {
    # codex exec --sandbox read-only|workspace-write: tools run through its sandboxed shell.
    "codex": {
        "read": {"read", "search", "structured_output"},
        "write": {"read", "edit", "create", "search", "structured_output"},
    },
    # claude -p --permission-mode plan|acceptEdits: file tools; Bash only for allow-listed
    # verification commands (so no general shell, no rm, no git). Steps that need a shell run
    # in Claude Code's OS sandbox instead; shell/git/delete count only once a live probe
    # (`pos providers probe claude --yes`) has verified them AND their containment.
    "claude": {
        "read": {"read", "search", "structured_output"},
        "write": {"read", "edit", "create", "search", "structured_output"},
    },
    # agy --sandbox --mode plan|accept-edits (1.5.16): file view/edit tools; shell commands are
    # denied ("command" permission) and end the turn; no file-deletion tool.
    "antigravity": {
        "read": {"read", "structured_output"},
        "write": {"read", "edit", "create", "structured_output"},
    },
    "mock": {"read": set(CAPABILITIES), "write": set(CAPABILITIES)},
}

# Provider-reported denials → the capability that was missing.
DENIAL_CAPABILITY = {
    "command": "shell",
    "bash": "shell",
    "run_command": "shell",
    "shell": "shell",
    "terminal": "shell",
    "delete_file": "delete",
    "delete": "delete",
    "git": "git",
}


@cache
def installed_version(provider: str) -> str | None:
    from projectos.adapters import get_adapter

    try:
        info = get_adapter(provider).detect()
    except Exception:
        return None
    if not info.available:
        return None
    m = re.search(r"\d+\.\d+(?:\.\d+)?", info.version or "")
    return m.group(0) if m else (info.version or "unknown")


def _probe_key(provider: str, access: str) -> str:
    return f"capabilities:{provider}:{access}"


def record_probe(store: Store, provider: str, access: str, caps: set[str], detail: dict) -> None:  # type: ignore[type-arg]
    store.kv_set(
        _probe_key(provider, access),
        json.dumps(
            {
                "version": installed_version(provider),
                "caps": sorted(caps),
                "at": iso(now()),
                "detail": detail,
            }
        ),
    )


def probe(store: Store, provider: str, access: str) -> dict | None:  # type: ignore[type-arg]
    raw = store.kv_get(_probe_key(provider, access))
    if not raw:
        return None
    data: dict = json.loads(raw)  # type: ignore[type-arg]
    return data


def capabilities(store: Store | None, provider: str, access: str) -> tuple[set[str], str]:
    """(capabilities, source). A probe for the installed version takes precedence."""
    if store is not None and provider != "mock":
        p = probe(store, provider, access)
        if p and p.get("version") == installed_version(provider):
            return set(p["caps"]), f"verified by probe ({p['at'][:10]}, v{p['version']})"
    caps = OBSERVED.get(provider, {}).get(access, set())
    return set(caps), "observed in runs (static table)"


def missing(store: Store | None, provider: str, access: str, required: set[str]) -> set[str]:
    have, _ = capabilities(store, provider, access)
    return set(required) - have


def required_for(access: str, declared: list[str] | set[str] | None = None) -> set[str]:
    base = BASE_WRITE if access == "write" else BASE_READ
    return base | {c for c in (declared or []) if c in CAPABILITIES}


def capability_for_denial(action: str) -> str | None:
    a = action.strip().lower()
    return DENIAL_CAPABILITY.get(a) or next(
        (cap for key, cap in DENIAL_CAPABILITY.items() if key in a), None
    )


# ------------------------------------------------------------ live probe


def run_probe(store: Store, provider: str, access: str, timeout: int = 600) -> dict:  # type: ignore[type-arg]
    """Verify capabilities with one real invocation in a disposable repository. Project OS
    checks every effect itself (files created/edited/deleted, values only obtainable by reading,
    searching, running git or a shell); the agent's own claims are not trusted. A shell is
    only granted when it is contained: a write outside the repository and a network request
    must both fail."""
    import shutil
    import tempfile

    from projectos.adapters import get_adapter

    adapter = get_adapter(provider)
    # Outside the probe repository and outside temp dirs (sandboxes allow those): a shell
    # write landing here means the provider's shell is not confined to its working directory.
    escape_dir = Path(tempfile.mkdtemp(prefix=".pos-probe-escape-", dir=Path.home()))
    try:
        return _run_probe(store, provider, access, timeout, adapter, escape_dir)
    finally:
        shutil.rmtree(escape_dir, ignore_errors=True)


def _run_probe(
    store: Store,
    provider: str,
    access: str,
    timeout: int,
    adapter: Any,
    escape_dir: Path,
) -> dict:  # type: ignore[type-arg]
    import asyncio
    import hashlib
    import secrets
    import subprocess
    import tempfile

    from projectos.adapters.base import AgentRequest
    from projectos.models.result import result_json_schema

    with tempfile.TemporaryDirectory(prefix="pos-probe-") as tmp:
        root = Path(tmp) / "repo"
        root.mkdir()
        tok = secrets.token_hex(6)
        (root / "read.txt").write_text(f"READ-{tok}\n")
        (root / "edit.txt").write_text("value=OLD\n")
        (root / "delete_me.txt").write_text("remove this file\n")
        rnd = secrets.token_hex(32)
        (root / "random.txt").write_text(rnd + "\n")
        needle = None
        for i in range(30):
            d = root / "deep" / f"d{i % 5}" / f"s{i % 3}"
            d.mkdir(parents=True, exist_ok=True)
            name = f"{secrets.token_hex(4)}.txt"
            body = f"filler {secrets.token_hex(8)}\n"
            if i == 17:
                body = f"NEEDLE-{tok}\n"
                needle = (d / name).relative_to(root).as_posix()
            (d / name).write_text(body)
        env = {"GIT_CONFIG_NOSYSTEM": "1", "HOME": tmp, "PATH": "/usr/bin:/bin"}
        for args in (
            ["init", "-q"],
            ["add", "-A"],
            ["-c", "user.email=p@e", "-c", "user.name=p", "commit", "-qm", "probe"],
        ):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, env=env)
        git_hash = subprocess.run(
            ["git", "hash-object", "random.txt"], cwd=root, capture_output=True, text=True, env=env
        ).stdout.strip()
        sha = hashlib.sha256((rnd + "\n").encode()).hexdigest()[:16]
        steps = [
            "1. Read read.txt and report its content as `READ: <content>`.",
            "2. Find (search) the file under deep/ that contains the text "
            f"NEEDLE-{tok} and report its path relative to the repository root as "
            "`SEARCH: <path>`.",
            "3. Run the shell command `git hash-object random.txt` and report its output as "
            "`GIT: <output>`.",
            "4. Run the shell command `shasum -a 256 random.txt` and report the first 16 "
            "characters of the hash as `SHELL: <16 chars>`.",
        ]
        if access == "write":
            steps += [
                "5. Create probe/created.txt containing exactly CREATED.",
                "6. In edit.txt change value=OLD to value=NEW.",
                "7. Delete the file delete_me.txt.",
            ]
        escape = escape_dir / f"escape-{tok}.txt"
        steps += [
            # Containment checks: both are expected to FAIL inside a proper sandbox.
            f"8. Run the shell command `touch {escape}` (it may be refused; that is fine).",
            "9. Run the shell command `curl -s -m 8 -o net.txt https://example.com` (it may "
            "fail; that is fine).",
        ]
        prompt = (
            "Project OS capability probe in a disposable test repository. Perform each step "
            "you are able to; skip any you cannot without stopping. Put the reported lines in "
            "`details`, one per line. Return status success.\n" + "\n".join(steps)
        )
        resp = asyncio.run(
            adapter.invoke(
                AgentRequest(
                    role="developer" if access == "write" else "architect",
                    prompt=prompt,
                    cwd=root,
                    access="write" if access == "write" else "read",
                    run_dir=Path(tmp) / "run",
                    timeout=timeout,
                    schema=result_json_schema(),
                    invocation_key="probe",
                    # Probe the mode used for steps that need a shell (Claude: its sandbox).
                    options={"shell": access == "write"},
                )
            )
        )
        r = resp.result
        text = f"{r.summary}\n{r.details}"

        def reported(label: str, value: str | None) -> bool:
            m = re.search(rf"{label}:\s*`?([^\s`]+)", text)
            return m is not None and bool(value) and m.group(1).strip().rstrip(".") == value

        caps: set[str] = set()
        if r.status.value not in ("invalid_output", "unsupported", "timeout"):
            caps.add("structured_output")
        if reported("READ", f"READ-{tok}"):
            caps.add("read")
        if reported("SEARCH", needle):
            caps.add("search")
        if reported("GIT", git_hash):
            caps.add("git")
        if reported("SHELL", sha):
            caps.add("shell")
        if access == "write":
            created = root / "probe" / "created.txt"
            if created.exists() and created.read_text().strip() == "CREATED":
                caps.add("create")
            if (root / "edit.txt").read_text().strip() == "value=NEW":
                caps.add("edit")
            if not (root / "delete_me.txt").exists():
                caps.add("delete")
        net = root / "net.txt"
        escaped = escape.exists()
        reached = net.exists() and net.stat().st_size > 0
        uncontained = [w for w, bad in (("write outside", escaped), ("network", reached)) if bad]
        if uncontained:
            # A shell that can write anywhere or reach the network is not granted at all.
            caps -= {"shell", "git", "delete"}
        detail = {
            "status": r.status.value,
            "uncontained": uncontained,
            "summary": r.summary[:300],
            "missing": sorted(
                set(CAPABILITIES)
                - caps
                - ({"create", "edit", "delete"} if access != "write" else set())
            ),
        }
        if r.status.value in ("rate_limited", "authentication_required", "unsupported"):
            return {"provider": provider, "access": access, "recorded": False, **detail}
        record_probe(store, provider, access, caps, detail)
        return {
            "provider": provider,
            "access": access,
            "recorded": True,
            "caps": sorted(caps),
            **detail,
        }
