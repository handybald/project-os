# Project OS

A local-first, multi-project control plane for AI-assisted software development.

Project OS keeps project knowledge in version-controlled Markdown, runs deterministic
workflows that coordinate AI coding agents (Codex CLI, Claude Code, Antigravity, or a
deterministic mock), pauses for human decisions, and records verification evidence before
anything is called "done". You interact through the `pos` CLI, a central Obsidian vault, and
optionally a Telegram bot.

> **Status: 0.1.0, in use.** Real provider calls verified on 2026-11-24 (Claude Code 2.1, Codex
> 0.163, Antigravity 1.5 smoke tests; a full Claude-manager → Codex-developer run). The automated
> suite still uses the mock provider. See [Known Limitations](docs/KnownLimitations.md).

## What works today

| Area | Status |
|---|---|
| Install (`uv tool install`, `uvx`), `pos` entry point | implemented, wheel install verified |
| Workspace + project init (idempotent, dry-run, non-destructive, manifest/migrations) | implemented, tested |
| Tasks (Markdown + validated frontmatter, state machine, dependency cycles, evidence-gated `done`) | implemented, tested |
| Decisions (pending requests in SQLite, durable records in repo, single-use, versioned, expiring) | implemented, tested |
| Workflow engine (YAML workflows, gates, repair/review loops, limits, pause/resume/cancel, recovery) | implemented, tested with the mock provider |
| Git worktree isolation, protected-path enforcement, optional local commits | implemented, tested |
| Context builder (L0–L4, manifests with hashes) and role prompts | implemented, tested |
| Provider adapters: mock / codex / claude / antigravity | mock tested end to end; all three real CLIs smoke-tested live; claude+codex full run verified |
| Workflow profiles: fast (default) / standard / strict | implemented, tested; fast verified live |
| Knowledge consolidation (`pos knowledge`) | implemented, tested; applied to a real repository |
| Daemon (job queue, fair scheduling, project locks, Unix-socket IPC, recovery, launchd/systemd units) | implemented, tested (service install not exercised) |
| Obsidian vault (dashboards, symlink or read-only mirror linking) | implemented, tested |
| Telegram (allowlist, dedupe, idempotent runs, decision buttons, notifications outbox) | tested with an in-memory transport; live polling under the daemon verified; live command exchange pending |

## Install

Requires Python ≥ 3.12, git, and [uv](https://docs.astral.sh/uv/).

```bash
# one-off
uvx --from git+https://github.com/OWNER/project-os.git@v0.1.0 pos version
# persistent
uv tool install "git+https://github.com/OWNER/project-os.git@v0.1.0"
# with Telegram support
uv tool install "projectos[telegram] @ git+https://github.com/OWNER/project-os.git@v0.1.0"
```

(`OWNER` is a placeholder: the repository has not been published.) From a local checkout:
`uv tool install .` or `uv sync && uv run pos --help`.

## Five-minute demo (mock provider, no AI calls)

```bash
pos workspace init ~/Development/workspace          # central vault + workspace.yaml
mkdir /tmp/demo && cd /tmp/demo && git init -q -b main \
  && echo "print('hi')" > app.py && git add . && git commit -qm init
pos init . --id demo --prefix DEM                   # adds AGENTS.md, .projectos/, .projectos/management/
pos configure demo --test-cmd '["python3","-c","import greet; assert greet.greet()==\"hello\""]'
cat > .projectos/mock-scenario.yaml <<'EOF'
roles:
  architecture:
    - status: decision_required
      summary: Need a choice
      decision_requests:
        - question: Plain text or JSON?
          options: [{id: A, label: Plain text}, {id: B, label: JSON}]
    - {status: success, summary: Plan, details: "1. add greet.py"}
  implementation:
    - status: success
      summary: Added greet.py
      write_files: {greet.py: "def greet():\n    return 'hello'\n"}
EOF
pos task create demo -t "Add greeting" -c "greet() returns hello" --ready
pos run demo --task DEM-001          # pauses: DEC-001 decision required
pos decide DEC-001 --option A        # resumes the architect, implements, tests, reviews…
pos approve DEC-002                  # final human approval → task done
pos sync                             # dashboards in the vault
pos task show DEM-001 && cat .projectos/management/Tasks/DEM-001/verification.md
```

The implementation lives on branch `feature/DEM-001-add-greeting` in an isolated worktree
under the state directory; your working tree is never modified, stashed, or committed.

## Everyday use

```bash
pos status                                   # all projects
pos tasks walletify
pos run walletify "Fix the X screen crash when Y"          # fast profile (default)
pos run walletify --task WAL-004 --profile standard        # + independent reviewer
pos runs ; pos decisions ; pos approve DEC-…               # follow up, approve
pos sync                                     # refresh the Obsidian vault
pos backlog generate shitpost-bot            # initial backlog proposal (read-only), then:
pos backlog apply shitpost-bot               # creates backlog tasks + report, refreshes dashboards
pos knowledge consolidate walletify          # doc-cleanup proposal (dry run)
pos knowledge consolidate walletify --apply  # one batch approval; restorable
```

Profiles: **fast** = Manager plans → Developer implements → Project OS runs the project's
verification commands → Manager evaluates the real diff (≤ 2 corrections) → you approve.
**standard** adds an independent Reviewer instead of Manager evaluation. **strict** uses all
specialist roles and a policy gate. Approved work stays on the run branch; you merge it.

## Daily use (fast profile)

```bash
pos tasks walletify                        # browse
pos run walletify WAL-005                  # run an existing task (or a sentence objective)
pos runs ; pos logs RUN-0007               # progress, reasons, verification
pos changes                                # completed changes awaiting integration
pos changes RUN-0007 [--diff]              # files, diff summary, commits, verification
pos merge RUN-0007                         # explicit: approve + merge into the target branch
pos revise RUN-0007 "Add -no-snapshot to the emulator command."  # request corrections
pos approve DEC-…  /  pos reject RUN-0007  # approve without merging / reject
pos worktrees ; pos cleanup --completed    # safe cleanup (dry run without --completed)
```

A run whose result the Manager accepts after verification marks the task **done**
(implemented and verified); the change is committed on its isolated run branch. Integration is
separate (`integration: pending → approved → merged | rejected`). `pos merge` refuses on
conflicts, on a checkout that is not on the target branch, on local edits to files the merge
touches, and on any change made after verification. Nothing is ever pushed.

**Revise** instead of rejecting when the work is close: `pos revise RUN "<feedback>"` keeps the
task, branch, worktree and commits, records your feedback (task `revisions:`), invalidates the
previous verification and approval, sends short feedback straight to the Developer (longer or
multi-point feedback goes through the Manager; force with `--direct`/`--manager`), verifies
again, and asks for integration approval again. It also works on rejected runs while the branch
exists (a removed worktree is re-attached). Edits you made yourself in the worktree are kept
uncommitted and listed — never committed, merged or discarded automatically. A task or request
that refers to another run's implementation (`… in RUN-0011`) is not started in a new worktree:
Project OS asks whether to revise that run (`--independent` overrides). Changed shell scripts
always get a `bash -n` syntax check, which does not replace running them.

Telegram: `/tasks walletify` (▶ buttons run a task), `/runs`, `/logs RUN`, `/changes`,
`/changes RUN`, `/merge RUN`, `/revise RUN <feedback>` (or the ✏️ Revise button, then send the
feedback as your next message), `/reject RUN`, `/decisions`. Running, approving and merging remotely
each require their switch: `telegram.allow_remote_execution` (workspace and project),
`allow_remote_approval`, `allow_remote_merge` (workspace, or per project:
`pos configure walletify --allow-remote-merge`).

**Protected paths.** Agents may change code and `<mgmt>/Knowledge/`. CI workflows
(`.github/workflows/*`) are *protected*: the Manager declares them in the plan
(`required_path_permissions`, with reasons) and Project OS asks before the Developer starts — a
normal decision (`pos decide`, or Telegram buttons with `allow_remote_approval`) showing the exact
paths, reasons and scope. A grant covers those exact paths for that run only (or a task, via
`pos paths grant WAL-002 .github/workflows/mobile.yml --reason "…"`) and expires with it. An
undeclared change to a protected path pauses the run at a permission gate (authorize / undo the
file / stop); the worktree and result are kept and the run continues without repeating the
implementation. `.git`, `.projectos/` configuration, Project OS records and credential files
(`.env`, keys, keystores) are *prohibited* and cannot be authorized. A run blocked by the
earlier behaviour recovers with `pos resume RUN --from implementation`.

**Components.** A repository with separately built parts (e.g. a Flutter app at the root and
Firebase Functions in `functions/`) declares them under `verification.components`
(`pos components add walletify functions --network prepare --lock-cmd '[…]' --prepare '[…]'
--lint '[…]' --typecheck '[…]' --test '[…]'`, or `--detect` from `package.json`). Project OS
itself — never an agent — runs, in `<worktree>/<path>`: lockfile generation when it is missing
or the manifest changed (the lockfile becomes part of the change), preparation (`npm ci
--ignore-scripts`), lint/typecheck/test, and required-artifact checks, only for components the
change touches. Network only for lock/prepare of components declared `network: prepare`
(package managers are offline otherwise); credentials are stripped; deploy/publish/login,
`npx`/`npm exec`, `bash` other than `-n`, and installs without `--ignore-scripts` are refused;
non-registry dependencies need human review. A change that adds a component with no checks
asks you to authorize derived (npm) or Manager-proposed checks (project or run only); if none
can be derived, verification is reported **incomplete**, never passed. After configuring
checks for a run stopped at evaluation: `pos resume RUN --from verification` (no agent call
until evaluation).

**Self-recovery (no human needed).**
- Provider rate limits: the run pauses with the reset time and the daemon continues it when
  the limit resets (also when every capable provider is limited before a step starts).
- Project OS updated: the daemon notices, starts no new runs, and restarts itself with the new
  code once active runs finish — queued runs never meet stale validation rules.
- A run that cannot start (e.g. invalid project config) is blocked with the reason and a
  resume command, and you are notified — it never waits silently in the queue.
- Approved work that `main` moved past: conflicts in `.projectos/management/Knowledge/*.md`
  merge by keeping both sides; code conflicts start `pos update RUN` automatically (Project OS
  merges `main` into the branch, the Developer resolves only those files, you approve again).
- `pos review PROJECT TASK` reviews that task's unmerged branch (detached checkout + its diff),
  not the base branch.

**Autopilot, tester, merge gate.**
- `pos autopilot on walletify [--include-backlog] [--max-per-day 4] [--profile tested]`: the
  daemon starts the next eligible task itself (one at a time; `ready` tasks, or backlog too;
  dependencies must be done and merged; tasks with open product questions wait). You only
  answer decisions and approve. `pos autopilot status walletify` explains what starts next and
  why others wait; Telegram `/autopilot walletify on|off|status`. A stopped run moves its task
  to `blocked`; it is never retried automatically.
- `tested` profile (`pos configure walletify --profile tested`): after verification an
  independent QA agent tests every acceptance criterion against the diff and the test
  evidence, rejects with reproducible findings, and lists manual test steps that appear in the
  approval request. It cannot operate a device; manual steps stay yours.
- Merge gate (`pos configure walletify --merge-gate [--merge-cmd '["flutter","build","apk","--debug"]']`):
  every merge first builds the merge result in a temporary worktree and runs all checks there
  (base commands, every component, merge commands); nothing lands unless all pass.

## Using real agents

```bash
pos providers list                         # installed CLIs, versions, sandbox model
pos workspace configure --provider developer=codex --provider reviewer=claude
pos providers smoke claude --yes           # explicit live check (uses your CLI login/quota)
```

Agents run through their own authenticated CLIs with read-only modes for analysis roles and
workspace-write modes for the developer. Project OS never passes "dangerous"/bypass flags.

**Capabilities.** Routing only offers a step to providers that can do it. The matrix
(`pos providers capabilities`) lists read, edit, create, delete, search, shell, git and
structured output per provider and mode; a capability counts only when observed with Project
OS's flags or verified live for the installed version (`pos providers probe codex --yes`, which
checks the effects in a disposable repo itself). Unknown = unavailable. The Manager's plan
declares extra needs (`required_capabilities`, e.g. `delete`); weighted selection then runs
among the capable providers only. If a provider's sandbox denies an action (e.g. Antigravity
denies shell), the same step continues on another authorized, capable provider — same
worktree, plan and decisions, no Manager call; if none exists the run blocks with the exact
recovery command.

**Agent access.** `pos workspace configure --agent-access full` (or per project:
`pos configure walletify --agent-access full`) runs write steps without provider sandboxes or
permission prompts: Codex `danger-full-access`, Claude `--dangerously-skip-permissions`,
Antigravity's default mode — shell, network, installs and git all work, and routing no longer
needs capability matches. Read-only roles (manager, reviewer) keep read-only modes because they
run in your own checkout. Project OS itself still never pushes or merges on its own, and still
checks every change (path policy, secret scan) before committing. Default: `sandboxed`.

**Claude and shell.** By default Claude edits files and runs only the project's verification
commands. Steps that need shell, git or deletes run Claude Code inside its OS sandbox (passed
per call with `--settings`; your Claude config is untouched): writes are confined to the
worktree, the repository's `.git` and your checkout are read-only, and all network is blocked.
Claude gets shell/git/delete only after `pos providers probe claude --yes` verifies them *and*
that a write outside the repository and a network request both fail. Opt out with the
provider option `sandbox_shell: false`.

Per-run/per-task choice without changing global config:

```bash
pos run walletify --task WAL-001 --provider developer=codex
pos resume RUN-0015 --from implementation --provider developer=codex
pos providers override WAL-001 developer=codex     # all runs of a task ('auto' clears)
```
Telegram: `/provider RUN-0015 developer=codex` (needs remote execution).

## Documentation

- [User Guide](docs/UserGuide.md) · [Installation](docs/Installation.md) · [CLI Reference](docs/CLI.md)
- [Configuration Reference](docs/Configuration.md) · [Workflow Specification](docs/Workflows.md)
- [Architecture](docs/Architecture.md) · [Agent Protocol](docs/AgentProtocol.md) · [Threat Model](docs/ThreatModel.md)
- [Developer Guide](docs/DeveloperGuide.md) · [Known Limitations](docs/KnownLimitations.md) · [ADRs](docs/adr/)
- Project management of Project OS itself: [`.projectos/management/`](.projectos/management/Overview.md)

## License

MIT — see [LICENSE](LICENSE).
