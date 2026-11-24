# Threat Model

Assets: source code of managed repos, credentials (provider logins, Telegram token), the user's
working trees, git history, project knowledge, the host machine.

Trust boundaries: (1) human ↔ Project OS, (2) Project OS ↔ agent CLIs (agents and their outputs
are **untrusted**), (3) repository content ↔ prompts (untrusted), (4) Telegram ↔ daemon
(external input), (5) local processes ↔ daemon socket.

| Threat | Mitigation | Enforcement |
|---|---|---|
| Prompt injection via repo content / malicious docs | Documents wrapped as `trust="untrusted-data"`; engine — not agents — controls transitions, permissions, approvals | enforced (engine) + advisory (prompt) |
| Compromised agent output | Strict JSON schema validation; invalid/unknown status ⇒ failure, never success; outcome must be permitted by the state | enforced |
| Agent modifying its own privileges | Writes to `.projectos/config.yaml`, prompts, workflows, `.git`, CI workflows detected via git diff per state ⇒ run blocked | enforced (detect-after-the-fact; not prevention) |
| Arbitrary command execution | No shell anywhere; argv arrays only; verification commands only from project config; discovered commands untrusted; no shell over Telegram | enforced |
| Dangerous provider flags | Adapters never pass bypass flags (`assert_safe`) | enforced |
| Agent filesystem/network scope | Provider sandboxes (codex `--sandbox`, claude permission modes, agy `--mode/--sandbox`) | delegated — **a git worktree is not a sandbox** |
| Path traversal / symlink escape | `safe_join` resolves and checks containment; init never follows symlinks; discovery skips symlinks; mirror skips symlinks | enforced |
| Unauthorized git operations | Project OS never pushes/merges/deletes branches; local commits only with `allow_local_commits` | enforced for Project OS; agent-run git delegated to provider permissions |
| User work loss | Isolated worktrees; dirty trees never stashed; isolation-disabled mode refuses dirty trees | enforced |
| Telegram impersonation / stolen account | Numeric user-id allowlist, private chats only, remote execution and approval separately opt-in at workspace and project level | enforced; a stolen Telegram account of an allowlisted user is **not** mitigated beyond these switches |
| Bot token leakage | OS keychain (prompted by `security`/`secret-tool`, never in argv/config); stripped from agent env; redacted in logs/messages | enforced (redaction best effort) |
| Replay / duplicate updates | update-id dedupe table; idempotency key per Telegram run; decisions are versioned compare-and-set, single-use, expiring | enforced |
| Concurrent state corruption | SQLite transactions, leases, task file locks, daemon single-instance flock | enforced |
| Unbounded agent loops | max agent calls, repair/review iterations, identical-failure detection, duration, per-call timeout | enforced |
| Local IPC abuse | Unix socket 0600 in 0700 dir + 256-bit token file (0600); typed requests | enforced (same-user processes can read the token: same-user is trusted) |
| Cross-project access | Agents run with cwd in one project's worktree; context only from that project + workspace | delegated (provider sandbox) |
| Compromised dependencies | Small dependency set; lockfile (`uv.lock`); Telegram optional | partial |
| Secret leakage via prompts | Tokens never read into prompts; repo content may contain secrets and is sent to the configured provider | **not mitigated** — choose providers accordingly |
| Sensitive data in Telegram | Messages carry ids/questions/summaries only, no diffs/logs | enforced by formatter (summaries are agent text) |
