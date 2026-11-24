# User Guide

## Concepts

- **Workspace**: your central Obsidian vault + global policies + registry. One per person.
- **Managed project**: any git repo with `.projectos/config.yaml` and `.projectos/management/`.
- **Task**: `.projectos/management/Tasks/<ID>/task.md`; ids like `FIN-001`. Status changes follow
  enforced transitions; `done` requires `verification.md` evidence.
- **Run**: one execution of a workflow for a task, in an isolated git worktree.
- **Decision / approval**: a persisted question that pauses a run until you answer it.

## Daily flow

1. `pos status` (or Obsidian `Portfolio/Dashboard.md` after `pos sync`).
2. `pos plan finance "Economic calendar integration"` → review `Tasks/FIN-00N/plan.md`.
3. `pos run finance --task FIN-00N`.
4. Answer decisions: `pos decisions`, `pos decision show DEC-…`, `pos decide DEC-… -o A`.
5. Final approval: inspect the branch/worktree shown in the approval request, `pos approve DEC-…`.
6. Merge the branch yourself. Project OS never merges or pushes.

## Onboarding an existing repository (Walletify, Finance, Shitpost Bot, …)

Nothing is modified until you run these commands yourself:

```bash
pos init ~/Development/finance --dry-run          # inspect the plan
pos init ~/Development/finance --id finance --prefix FIN
pos onboard finance                               # read-only discovery report
# review .projectos/management/Reports/Onboarding-Report.md, then trust commands explicitly:
pos configure finance --test-cmd '["uv","run","pytest","-q"]'
pos onboard finance --agent                       # optional read-only agent draft
git -C ~/Development/finance add AGENTS.md CLAUDE.md .projectos && git commit
```

Existing `AGENTS.md`/`CLAUDE.md` are left untouched; `--integrate-agents` appends a clearly
marked managed section to `AGENTS.md`.

## Running remotely

Start the daemon on the always-on machine (`pos daemon start`, or install the service). With
Telegram enabled: `/status`, `/projects`, `/tasks finance`, `/run finance <objective>` (needs
remote execution enabled at workspace and project level), `/decisions` with buttons (needs
`allow_remote_approval`), `/pause|/resume|/cancel RUN-…`, `/ask finance architect <question>`.
