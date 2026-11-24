"""Secret retrieval: OS credential store first, environment variable as explicit fallback.

Secrets are registered with the redactor as soon as they are read.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess

from projectos.exceptions import ConfigError
from projectos.security import redact

SERVICE = "projectos"


def _keychain_get(account: str) -> str | None:
    system = platform.system()
    if system == "Darwin" and shutil.which("security"):
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", SERVICE, "-a", account, "-w"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None
    if system == "Linux" and shutil.which("secret-tool"):
        proc = subprocess.run(
            ["secret-tool", "lookup", "service", SERVICE, "account", account],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None
    return None


def keychain_available() -> bool:
    system = platform.system()
    return (system == "Darwin" and bool(shutil.which("security"))) or (
        system == "Linux" and bool(shutil.which("secret-tool"))
    )


def store_secret_interactive(account: str) -> None:
    """Store a secret in the OS keychain; the credential tool prompts for the value itself,
    so the secret never appears in argv, shell history, or Project OS memory."""
    system = platform.system()
    if system == "Darwin" and shutil.which("security"):
        # A trailing -w with no value makes `security` prompt on the terminal.
        cmd = ["security", "add-generic-password", "-U", "-s", SERVICE, "-a", account, "-w"]
    elif system == "Linux" and shutil.which("secret-tool"):
        cmd = [
            "secret-tool",
            "store",
            "--label",
            f"{SERVICE} {account}",
            "service",
            SERVICE,
            "account",
            account,
        ]
    else:
        raise ConfigError("no supported OS credential store found; use token_source: env")
    proc = subprocess.run(cmd, timeout=300)
    if proc.returncode != 0:
        raise ConfigError("failed to store secret in the OS credential store")


def get_secret(account: str, source: str, env_var: str) -> str | None:
    value: str | None
    if source == "keychain":
        value = _keychain_get(account)
    elif source == "env":
        value = os.environ.get(env_var) or None
    else:
        raise ConfigError(f"unknown secret source {source!r}")
    redact.register(value)
    if value and ":" in value:
        redact.register(value.split(":", 1)[1])  # libraries may echo only the secret half
    return value
