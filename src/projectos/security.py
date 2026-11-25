"""Path containment and secret redaction helpers.

Redaction is best effort: it removes registered secret values and common token
patterns, but cannot guarantee that every secret is removed.
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path

from projectos.exceptions import PathSecurityError


def safe_join(root: Path, relative: str | Path) -> Path:
    """Resolve `relative` under `root`, rejecting traversal and symlink escapes."""
    rel = Path(relative)
    if rel.is_absolute():
        raise PathSecurityError(f"absolute path not allowed: {relative}")
    if any(part == ".." for part in rel.parts):
        raise PathSecurityError(f"path traversal not allowed: {relative}")
    root_r = root.resolve()
    target = (root_r / rel).resolve()
    if target != root_r and root_r not in target.parents:
        raise PathSecurityError(f"path escapes {root}: {relative}")
    return target


def ensure_within(root: Path, path: Path) -> Path:
    root_r = root.resolve()
    target = path.resolve()
    if target != root_r and root_r not in target.parents:
        raise PathSecurityError(f"{path} is outside {root}")
    return target


_PATTERNS = [
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),  # Telegram bot tokens
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),  # OpenAI/Anthropic-style API keys
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),  # GitHub tokens
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key ids
    re.compile(r"(?i)(authorization:\s*bearer\s+)[A-Za-z0-9._~+/-]+=*"),
]


class Redactor:
    def __init__(self) -> None:
        self._values: set[str] = set()
        self._lock = threading.Lock()

    def register(self, value: str | None) -> None:
        if value and len(value) >= 6:
            with self._lock:
                self._values.add(value)

    def __call__(self, text: str) -> str:
        with self._lock:
            values = sorted(self._values, key=len, reverse=True)
        for v in values:
            text = text.replace(v, "[REDACTED]")
        for pat in _PATTERNS:
            if pat.groups:
                text = pat.sub(lambda m: m.group(1) + "[REDACTED]", text)
            else:
                text = pat.sub("[REDACTED]", text)
        return text


redact = Redactor()

_BOT_URL = re.compile(r"/bot\d+:[A-Za-z0-9_-]+")


class RedactingFilter(logging.Filter):
    """Redacts registered secrets and token-bearing URLs from every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        record.msg = _BOT_URL.sub("/bot[REDACTED]", redact(msg))
        record.args = None
        return True


def configure_safe_logging(level: int = logging.INFO) -> None:
    """Root logging with redaction on all handlers; HTTP client URL logging silenced."""
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for h in logging.getLogger().handlers:
        h.addFilter(RedactingFilter())
    # httpx/httpcore log full request URLs, which contain the Telegram bot token.
    for name in ("httpx", "httpcore", "telegram.request"):
        logging.getLogger(name).setLevel(logging.WARNING)


SECRET_PATTERNS = [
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


def find_secrets(text: str) -> list[str]:
    """Names of secret patterns found (never the matched values)."""
    return [p.pattern[:40] for p in SECRET_PATTERNS if p.search(text)]
