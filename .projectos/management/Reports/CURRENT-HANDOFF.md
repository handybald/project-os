---
type: handoff
project: project-os
updated_at: 2026-11-24
---

# Current Handoff — Project OS

## State

- Branch `dev/operationalize` (local, not pushed), based on baseline commit `bc80a9f` on `main`.
- Installed for real: `uv tool install --editable` → `~/.local/bin/pos` (code changes apply
  immediately). Workspace/vault: `~/workspace/Development/workspace` (machine default).
- Registered projects: `walletify` (~/workspace/Repos/portfolioManager), `project-os`.
- Roles: manager/architect/reviewer → claude; developer/qa/curator → codex. Default profile: fast.
- Daemon running (`pos daemon status`) with Telegram polling enabled (remote execution and
  remote approval still disabled).
- Layout: all Project OS files live in `.projectos/` (management in `.projectos/management/`);
  this handoff is `.projectos/management/Reports/CURRENT-HANDOFF.md`.

## Verified this session

| What | Result |
|---|---|
| `pos providers smoke claude/codex/antigravity --yes` | all success |
| Real fast run, disposable repo (claude → codex → unittest → claude → approve) | completed, task done |
| Walletify: init (only new files), onboarding (deterministic + claude read-only), knowledge base | done; repo changes uncommitted |
| Walletify consolidation CON-20261124-212629 (owner approved batch) | 9 files archived (checksums ok), staged `git rm`, 26 knowledge items, 3 tasks |
| `uv run pytest` | 135 passed, 3 live deselected |
| mypy --strict, ruff | clean |

## Open / blocked

- Flutter 3.50.1 is installed at `~/flutter` (CI pins 3.44.0). The daemon must be started with
  `~/flutter/bin` on PATH (see README) or verification stops with "could not start".
- Walletify management layer is uncommitted in that repo; agents in run worktrees only see
  committed files (e.g. AGENTS.md) until it is committed.

## Next action

Commit Walletify's management layer and cleanup, install Flutter, then start real Walletify work:
`pos run walletify --task WAL-004` (README rewrite, low risk) as the first real task.
- Walletify local verification needs `lib/firebase_options.dart` (gitignored; CI writes a dummy) — without it `flutter analyze` reports 2 errors. Flutter 3.50 also adds ~45 deprecation infos vs CI 3.44.

## 2026-11-25 — Walletify operational fixes

- Root causes found from runtime evidence: (1) `flutter analyze` failed on a missing gitignored
  `lib/firebase_options.dart`, hidden by a 2,000-char output tail full of infos; (2) verification
  tools rewrote tracked files in the worktree, blamed on the developer; (3) the manager planned
  against uncommitted files the developer's worktree did not contain; (4) task ids typed as
  objectives created duplicate tasks; (5) Claude usage limit (429) surfaced without its reset time.
- Fixed (commits 94f2d6c..HEAD): task-id routing, duplicate-run guard, error-first output digest,
  side-effect restore, docs-only skip, pre-existing failure baseline, `worktree_files`,
  `extra_path`, provider fallback, specific block reasons, richer `pos logs`, short decision ids,
  same-worktree planning, uncommitted-management warning. 165 tests pass.
- WAL-004: RUN-0005 awaiting the owner's approval (DEC-002); branch
  `chore/WAL-004-replace-template-readme-with-real-setup-run-0005`. WAL-010/011 cancelled; their
  runs (RUN-0003/0004) and worktrees kept. Walletify management layer still uncommitted.

## 2026-11-25 — Integration flow and daily use

- Task done = implemented + verified + accepted by the Manager; integration is separate
  (`task.integration`: pending/approved/merged/rejected). Fast/standard commit on the run
  branch automatically (secret check first). `pos changes`, `pos merge`, `pos reject`,
  `pos worktrees`, `pos cleanup` added; Telegram run buttons, `/changes`, `/merge`, `/reject`.
- Walletify: fast profile, claude manager (fallback codex), codex developer (fallback claude),
  local commits on run branches, integration approval required, remote run/approve/merge off.
- WAL-004 (RUN-0005): approved by the owner (DEC-002, old-style approval); README change
  verified-snapshot recorded; awaiting the owner's `pos merge RUN-0005`.
- 178 tests pass.

## 2026-11-26 — Provider isolation (RUN-0009)

- RUN-0009 was paused as `authentication_required`, but the real cause was a Codex usage limit
  (stdout `turn.failed`); a user-level Todoist MCP OAuth error in stderr matched the auth regex.
- Codex/Claude invocations now isolate user integrations via verified CLI flags (see
  `adapters/providers.py`); allow-list per role with `agents.<role>.options.mcp_allow`.
  Antigravity has no verified isolation flag (capability `config_isolation: false`).
- Machine `extra_path` now points at Flutter 3.44.0 (`~/fvm/versions/3.44.0/bin`, CI pin).
- WAL-012 (RUN-0009): done, awaiting integration (DEC-004); analyze + tests pass on 3.44.0.

## 2026-11-26 — Balanced provider routing

- Weighted pools + fallbacks per role, WRR with persisted state, per-run affinity, rate-limit
  exclusion with parsed reset times. Workspace: manager claude 70/antigravity 30, developer
  codex 50/antigravity 50, architect/reviewer/curator antigravity, qa codex, portfolio claude.
- Antigravity validated live (agy 1.5.16): read-only and write calls, and a full fast run
  (manager + developer on agy) on a disposable repo — structured output under --sandbox.

## 2026-11-26 — Management context snapshot

- Worktree runs get a per-run snapshot of the current management context (run dir
  `context/current`, manifest with version/digest), refreshed before every agent call;
  Claude/Antigravity get `--add-dir`, Codex reads it in place. No management commit needed.
- Optional `management.checkpoint_commits` (project config, off by default).
- Validated live on a disposable repo (claude manager + codex developer, nothing committed).
- RUN-0010 (WAL-013 planning) completed undisturbed; daemon restarted afterwards.

## 2026-11-26 — Revisions from human feedback

- `pos revise RUN|TASK "feedback"` (+ Telegram `/revise`, ✏️ Revise button): linked revision run
  (`revision` / `revision-managed` workflows) on the original task/branch/worktree; previous
  verification + approval invalidated; superseded runs cannot be merged; task `revisions:`.
- Human edits found in a worktree are kept uncommitted and listed (never committed/merged).
- Requests referring to another run (`RUN-NNNN`) raise `RevisionSuggested` before any agent.
- Every agent state accepts `blocked` (RUN-0013 failed because evaluation did not).
- Walletify: WAL-014 cancelled as a workaround; RUN-0011 revised by RUN-0014.

## 2026-11-30 — Capability-aware routing

- Capability matrix (`core/capabilities.py`): observed table + live probes per installed version
  (`pos providers probe NAME --yes`). Probed: codex write = all 8 capabilities; agy 1.5.16 write
  = read/edit/create/structured only (no shell/delete/git/search).
- Plan `required_capabilities` filter the pool before WRR; adapter denials →
  `capability_unavailable` → in-step switch to a capable provider (no Manager call), else block
  with a `pos resume … --provider` hint. Overrides: `--provider ROLE=PROV` (run/resume),
  `pos providers override RUN|TASK`, Telegram `/provider`.
- RUN-0015 (WAL-001) resumed at implementation with developer=codex; Codex stopped at the plan's
  reference check and raised DEC-013 (export subtitle `transactions.csv` in
  lib/screens/account_screen.dart:1130; management records) — awaiting the owner.

## 2026-12-01 — Protected-path authorization

- Path policy (`policy_engine.path_policy`): writable / protected (`.github/workflows/*`, needs
  a scoped human grant) / prohibited (`.git`, `.projectos/` config, engine records, credential
  files). Grants (`core/path_permissions.py`): exact paths, run- or task-scoped, audited,
  expire with the run/task or after 7 days; `pos paths grant|revoke|list`.
- Plan `required_path_permissions` → one permission decision before the Developer starts.
  Undeclared protected change → permission gate (authorize / undo file / stop) that keeps the
  worktree and result; continuing does not re-invoke the Developer.
- Legacy blocks reopen as a gate via `pos resume RUN --from <state>`.

## 2026-12-01 — Component-aware verification

- `verification.components` (config.ComponentSettings): path, triggers, lock {manifest,
  lockfile, command}, prepare/lint/typecheck/test, artifacts, network none|prepare, timeout.
  Run by the verification state in `<worktree>/<path>` for affected components only.
- Safety (`core/components.py`): executable allowlist, no deploy/publish/login/exec,
  `--ignore-scripts` on installs, credential-free env, package managers offline outside
  lock/prepare, non-registry deps → incomplete. Generated lockfiles are kept and committed.
- New manifest dir without checks → decision (npm template or Manager `verification_components`)
  or incomplete block. `pos resume RUN --from verification` re-verifies before evaluation.
- Project-level `telegram.allow_remote_merge` (`pos configure P --allow-remote-merge`).

- Walletify: `functions` component configured; RUN-0016 resumed `--from verification` (lockfile
  generated, lint error returned to Codex and fixed, all checks green), evaluation approved,
  integration commit ccd3d80 on the run branch, DEC-017 awaiting the owner. Integration secret
  scan now ignores removed lines (false positive on deleted client key config).

## 2026-12-02 — Backlog generation

- `pos backlog generate PROJECT` (read-only Manager, `backlog` prompt) → proposal JSON in the
  state dir; Project OS keeps only confirmed items whose evidence file exists, dedupes against
  existing tasks, orders dependencies, caps at 20. `pos backlog apply` creates backlog tasks,
  `Reports/Backlog-DATE.md` (product decisions, ideas, notes) and syncs dashboards.
- Shitpost Bot: BOT-001…BOT-012 created (backlog). Runs base on `main`, which lacks the
  feature/issue-2-reliable-scheduler commit (tests + scheduler) the evidence comes from.
- Run-level base (`--base REF` on run/resume, `Orchestrator.rebase_run`): re-cut only before
  any work; approval lists extra base commits. RUN-0025 (BOT-001) re-cut onto
  feature/issue-2-reliable-scheduler per DEC-030 A.

## 2026-12-03 — Autopilot, QA tester, merge gate

- `services/autopilot_service.py` + daemon `_autopilot` (30 s): per-project `autopilot`
  config; one task at a time; deps done+merged; open backlog questions wait; daily cap.
  CLI `pos autopilot`, Telegram `/autopilot`, event `autopilot.started`.
- `tested` profile/workflow: QA acceptance state (role qa, review) between verification and
  evaluation; manual test steps copied into the approval request.
- `quality.merge_gate` + `merge_commands` (`services/merge_gate.py`): merge result verified in
  a temporary worktree before `pos merge` lands anything.
- `--log FILE` for task create/revise; failure digest keeps assertion messages.

