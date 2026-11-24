# Installation Guide

Prerequisites: Python ≥ 3.12, git, uv (`brew install uv` or see astral.sh/uv). Optional: the
agent CLIs you want to use (`codex`, `claude`, `agy`), already logged in.

```bash
uv tool install "git+https://github.com/OWNER/project-os.git@v0.1.0"          # core
uv tool install "projectos[telegram] @ git+https://github.com/OWNER/project-os.git@v0.1.0"
pos doctor
```

From a checkout: `uv sync` (dev env, includes test tools) then `uv run pos …`, or
`uv tool install .`.

Upgrading the framework (`uv tool upgrade projectos`) is separate from upgrading managed project
templates (`pos migrate --dry-run`, then `pos migrate`).

Optional daemon service (per user, no root): `pos daemon install-service --dry-run` to inspect,
then `pos daemon install-service`. macOS: `~/Library/LaunchAgents/dev.projectos.daemon.plist`;
Linux: `~/.config/systemd/user/projectos.service`.

Telegram: create a bot with @BotFather, then
`pos telegram configure --user-id <your numeric id> --store-token` (the OS keychain prompts for
the token), `pos telegram enable`, restart the daemon.
