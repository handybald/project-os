# Known Limitations (v0.1.0)

Verified = exercised by the automated test suite. Everything else is stated explicitly.

- **Real providers**: smoke-tested live (claude, codex, antigravity) and one full fast run
  (claude manager + codex developer) on 2026-11-24. Antigravity has only a smoke test. The
  automated suite uses fakes; CLI updates can change output shapes.
- **Telegram**: polling under the daemon verified live (getMe, polling start); a live
  command/approval exchange has not happened yet (configuration pending).
- **Approved work is not merged or committed** unless `allow_local_commits` is enabled; changes
  then sit uncommitted in the run worktree (path shown in the approval request).
- **Knowledge consolidation**: agent classification quality depends on the model; protected and
  secret-bearing files are enforced in code. Removals of tracked files are staged, never
  committed. Archive category choice is the agent's.
- **Service installation not exercised** (`launchctl`/`systemctl --user` calls).
- **Isolation**: the git worktree is not a security boundary. Filesystem/network limits for agents
  depend on provider sandboxes. Protected-path enforcement detects changes after a state and
  blocks the run; it does not prevent the write.
- **`agent_access: full`** removes the agents' own sandboxes for write steps: an agent can then
  write anywhere your user can, use the network and your git credentials (including `git
  push`). Project OS's checks run on the result, after the step; they do not prevent actions.
- **Claude sandboxed shell** (steps needing shell/git/delete): verified on macOS with Claude
  Code 2.1.332 (worktree writes only; `.git`, checkout and home read-only; no network). The
  sandbox can still *read* files outside the worktree (as Codex's can); with no network and the
  integration secret scan, they cannot leave except as visible changes. Tools that write caches
  outside the worktree (Flutter, Gradle, pub) fail inside it; Project OS runs verification
  itself. Linux needs bubblewrap; the probe withholds the capability if containment fails.
- **Repo content is sent to the configured provider** in prompts. No secret scanning of prompts.
- **Natural-language Telegram requests** are not implemented (structured commands only).
- **Autonomy Level 3** is not implemented (treated as Level 2). No PR creation (`github.py` not
  implemented); no push; merging is always manual.
- **Session continuation** is not used by the engine (each state is a fresh invocation).
- **Invalid output recovery** does not re-prompt the agent; invalid output is a failure.
- **Decision files** (validated local decision files) are not implemented; use CLI/Telegram.
- **Single host** only; no multi-worker coordination.
- **Duration limit** counts active execution time, not wall-clock time spent waiting at gates.
- **Obsidian**: symlinked folders work in Obsidian desktop; mirrors are rebuilt on every `pos sync`.
  Bases/Dataview enhancements are not generated.
- **Log retention** is not automated; run logs accumulate under the state directory.
- **Windows** is not supported (Unix sockets, process groups, flock).
- **License** not chosen.
- **Pre-existing failure detection** compares normalized diagnostic lines with the base commit;
  tools whose output is not line-oriented may be misjudged (then the failure counts as new).
- **Docs-only skip** relies on `docs_patterns`; adjust it if a project generates code from docs.
- **Component verification network scope**: Project OS has no OS-level network sandbox for
  verification commands. Network is scoped through package-manager settings (offline for every
  phase except lock/prepare of components declared `network: prepare`); a project's own
  scripts could still open connections. Credentials are stripped from the environment.
- **QA tester**: the `tested` profile's QA agent reads code, diffs and test output and may run
  configured verification commands; it cannot operate an emulator or device. UI behaviour it
  cannot verify is returned as manual test steps for a human.
- **Autopilot** starts tasks only while the daemon runs, one per project at a time, within
  `max_runs_per_day`; agent cost is not budgeted beyond that limit.

