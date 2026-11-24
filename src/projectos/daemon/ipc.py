"""Local IPC over a Unix domain socket (newline-delimited JSON).

Security: the socket lives in the 0700 state directory with 0600 permissions, and every request
must carry the daemon token stored in a 0600 file. Nothing is exposed over TCP.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import socket
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from projectos.exceptions import DaemonError
from projectos.paths import RuntimePaths

MAX_LINE = 64 * 1024


class IPCRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str
    cmd: Literal["ping", "status", "wake", "cancel", "pause", "shutdown"]
    args: dict[str, str] = Field(default_factory=dict)


def ensure_token(paths: RuntimePaths) -> str:
    paths.ensure()
    p = paths.daemon_token
    if p.exists():
        return p.read_text(encoding="utf-8").strip()
    token = secrets.token_urlsafe(32)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(token)
    return token


def read_token(paths: RuntimePaths) -> str | None:
    try:
        return paths.daemon_token.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None


def check_token(expected: str, given: str) -> bool:
    return hmac.compare_digest(expected.encode(), given.encode())


def request(
    paths: RuntimePaths, cmd: str, args: dict[str, str] | None = None, timeout: float = 5.0
) -> dict[str, Any]:
    """Synchronous client call. Raises DaemonError if the daemon is unreachable."""
    token = read_token(paths)
    sock_path = paths.socket_path
    if token is None or not sock_path.exists():
        raise DaemonError("daemon is not running")
    payload = json.dumps({"token": token, "cmd": cmd, "args": args or {}}) + "\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock_path))
            s.sendall(payload.encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_LINE * 16:
                    raise DaemonError("daemon response too large")
    except (ConnectionRefusedError, FileNotFoundError, TimeoutError, OSError) as exc:
        raise DaemonError(f"daemon is not reachable: {exc}") from exc
    try:
        data = json.loads(buf.decode() or "{}")
    except json.JSONDecodeError as exc:
        raise DaemonError("invalid daemon response") from exc
    if not data.get("ok"):
        raise DaemonError(str(data.get("error", "daemon error")))
    return dict(data)


def is_running(paths: RuntimePaths) -> bool:
    try:
        request(paths, "ping", timeout=2)
        return True
    except DaemonError:
        return False


async def serve(path: Path, handler: Any) -> asyncio.AbstractServer:
    """Start the Unix socket server; `handler(IPCRequest) -> dict` performs authorized work."""
    if path.exists():
        path.unlink()
    old = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(
            lambda r, w: _client(r, w, handler), str(path), limit=MAX_LINE
        )
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    return server


async def _client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, handler: Any) -> None:
    try:
        line = await asyncio.wait_for(reader.readline(), timeout=10)
        try:
            req = IPCRequest.model_validate_json(line)
        except ValueError:
            resp: dict[str, Any] = {"ok": False, "error": "invalid request"}
        else:
            resp = await handler(req)
        writer.write((json.dumps(resp, default=str) + "\n").encode())
        await writer.drain()
    except (TimeoutError, ConnectionError, asyncio.LimitOverrunError, ValueError):
        pass
    finally:
        writer.close()
