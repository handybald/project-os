"""Machine-specific locations. Nothing here is committed to any repository.

Resolution order (first match wins):
- POS_CONFIG_DIR / POS_STATE_DIR environment variables
- XDG_CONFIG_HOME / XDG_STATE_HOME
- ~/.config/projectos and ~/.local/state/projectos
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path


def _xdg(var: str, fallback: str) -> Path:
    value = os.environ.get(var)
    return Path(value).expanduser() if value else Path.home() / fallback


@dataclass(frozen=True)
class RuntimePaths:
    config_dir: Path
    state_dir: Path

    @classmethod
    def default(cls) -> RuntimePaths:
        cfg = os.environ.get("POS_CONFIG_DIR")
        st = os.environ.get("POS_STATE_DIR")
        return cls(
            config_dir=Path(cfg).expanduser()
            if cfg
            else _xdg("XDG_CONFIG_HOME", ".config") / "projectos",
            state_dir=Path(st).expanduser()
            if st
            else _xdg("XDG_STATE_HOME", ".local/state") / "projectos",
        )

    @property
    def machine_config(self) -> Path:
        return self.config_dir / "machine.yaml"

    @property
    def database(self) -> Path:
        return self.state_dir / "projectos.db"

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "logs"

    @property
    def runs_dir(self) -> Path:
        return self.state_dir / "runs"

    @property
    def worktrees_dir(self) -> Path:
        return self.state_dir / "worktrees"

    @property
    def socket_path(self) -> Path:
        """Unix socket path. macOS limits AF_UNIX paths to ~104 bytes, so long state paths
        fall back to a private per-user directory under /tmp (verified 0700 + owner)."""
        path = self.state_dir / "daemon.sock"
        if len(str(path)) <= 100:
            return path
        digest = hashlib.sha256(str(self.state_dir).encode()).hexdigest()[:12]
        return Path("/tmp") / f"projectos-{os.getuid()}" / f"{digest}.sock"  # noqa: S108

    def _ensure_socket_dir(self) -> None:
        d = self.socket_path.parent
        if d == self.state_dir:
            return
        d.mkdir(mode=0o700, exist_ok=True)
        st = d.lstat()
        if stat.S_ISLNK(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise PermissionError(f"refusing insecure socket directory {d}")

    @property
    def daemon_token(self) -> Path:
        return self.state_dir / "daemon.token"

    @property
    def daemon_pid(self) -> Path:
        return self.state_dir / "daemon.pid"

    def ensure(self) -> None:
        for d in (
            self.config_dir,
            self.state_dir,
            self.logs_dir,
            self.runs_dir,
            self.worktrees_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)
        self._ensure_socket_dir()
