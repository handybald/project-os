# Known Limitations (v0.1.0)

Verified = exercised by the automated test suite. Everything else is stated explicitly.

- **Real providers not live-tested.** Codex/Claude/Antigravity adapters are built from the
  installed CLIs' `--help` and tested with fake executables. Exact JSON output shapes of real
  runs (especially Antigravity, marked experimental) may need adjustment. Run
  `pos providers smoke <name> --yes` to verify on your machine.
- **Telegram not live-tested.** The PTB transport is untested against Telegram; command handling,
  auth, dedupe, approvals and notifications are tested with an in-memory transport.
- **Service installation not exercised** (`launchctl`/`systemctl --user` calls).
- **Isolation**: the git worktree is not a security boundary. Filesystem/network limits for agents
  depend on provider sandboxes. Protected-path enforcement detects changes after a state and
  blocks the run; it does not prevent the write.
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
