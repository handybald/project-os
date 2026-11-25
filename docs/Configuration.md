# Configuration Reference

All files are YAML, validated with Pydantic (`extra="forbid"`: unknown keys are errors).

## `workspace.yaml` (workspace root, portable)

| Key | Default | Notes |
|---|---|---|
| `workspace.name` | dir name | |
| `workspace.default_autonomy_level` | 2 | 0 manual · 1 assisted (implementation needs approval) · 2 autonomous development · 3 treated as 2 (not implemented) |
| `daemon.max_concurrent_runs` / `max_runs_per_project` | 3 / 1 | |
| `daemon.recover_interrupted_runs` | true | only side-effect-free states are re-queued automatically |
| `agents.<role>.provider` | mock | roles: portfolio_manager, manager, architect, developer, qa, reviewer, knowledge_curator; providers: mock, codex, claude, antigravity |
| `agents.<role>.model` / `options` | — | `options.scenario` (mock only): scenario file relative to the project |
| `execution.*` | see file | `max_agent_calls` 20, `max_repair_iterations` 5, `max_review_iterations` 3, `max_identical_failures` 2, `max_duration_minutes` 120, `timeout_seconds` 1800, `isolate_worktree` true, `allow_local_commits` false, `allow_push` false, `auto_merge` false |
| `approval.*` | all true | product_decisions, major_architecture_changes, new_dependencies, production_deployment, destructive_operations, merge |
| `obsidian.linking_strategy` | auto | auto · symlink · mirror · reference |
| `telegram.*` | disabled | `allowed_user_ids` (numeric), `private_chats_only`, `allow_remote_execution`, `allow_remote_approval`, `allow_remote_merge` (merge is never automated), `token_source` keychain\|env (`POS_TELEGRAM_TOKEN`), `decision_ttl_hours` 72, `notifications.*` |

## `projects.yaml` (workspace, portable registry)

`projects: [{id, name, task_prefix}]` — ids and prefixes must be unique. Machine paths are in
`machine.yaml`.

## `.projectos/config.yaml` (project repo)

`project.{id, name, task_prefix, management_dir}` (default `management_dir`:
`.projectos/management`; any other relative path, e.g. a legacy `management`, keeps working;
move it with `pos migrate <project> --move-management`), `git.{base_branch, isolate_worktree}`,
`agents` (per-role override), `execution` (overrides), `verification.{test,lint,typecheck}_commands`
(**argv arrays**, e.g. `[["uv","run","pytest","-q"]]`; strings are rejected),
`verification.command_timeout_seconds`, `approval`, `telegram.{enabled, allow_remote_execution}`,
`context` (extra documents always included).

### Merge rules (restrictive)

- Numeric limits: minimum of workspace and project. Autonomy: minimum.
- Approval requirements: logical OR (a project can add, not remove).
- `allow_push`: requires workspace *and* project; `auto_merge`: always false.
- `allow_local_commits`: project may opt in (commits only touch the isolated run branch).
- Remote execution: workspace `telegram.enabled` + `allow_remote_execution` *and* project
  `telegram.enabled` + `allow_remote_execution`.

## `machine.yaml` (`$POS_CONFIG_DIR`, default `~/.config/projectos`)

`workspace_path`, `host_id`, `project_paths: {id: path}`. Never commit it.

## Environment

`POS_WORKSPACE`, `POS_CONFIG_DIR`, `POS_STATE_DIR`, `POS_TELEGRAM_TOKEN` (only with
`token_source: env`). Variables starting with `POS_TELEGRAM` are stripped from agent environments.

## Repository layout and Git

Everything Project OS adds lives in `.projectos/` (plus `AGENTS.md`/`CLAUDE.md` entry points):
`config.yaml`, `manifest.yaml`, optional `workflows/`, `prompts/`, `agents/`, and
`management/` (tasks, knowledge, decisions, reports). All of it is meant to be committed except
`.projectos/runtime/` (locks), which `.projectos/.gitignore` excludes. Run logs, the SQLite
database, worktrees and credentials live in the machine-local state directory, never in the repo.

Agent write policy (enforced from git diffs): agents may change code and
`<management_dir>/Knowledge/**`; tasks, decisions and reports are written only by Project OS;
`.projectos/` configuration, workflows, prompts and agent definitions, `.git` and CI workflows
are never agent-writable.

## Running real projects: environment and verification

| Setting | Where | Purpose |
|---|---|---|
| `extra_path` | `machine.yaml` (`pos workspace configure --path-add ~/flutter/bin`) | Tool directories prepended to PATH for agents and verification (daemon included). |
| `git.worktree_files` | project config | `{target: source}` gitignored files a run worktree needs (e.g. a placeholder `lib/firebase_options.dart`). Targets must be gitignored; never put real secrets in a committed source. |
| `agents.<role>.fallback` | workspace/project (`pos workspace configure --fallback manager=codex`) | One retry with another provider when the role's provider reports a rate/usage limit. Without it the run pauses with the provider's message (e.g. reset time). |
| `verification.skip_for_docs_only`, `docs_patterns` | project config | Documentation-only diffs skip lint/test commands; recorded as SKIPPED (never as passed). |

Verification failures are compared with the base commit (once per command and base commit, cached in the state directory). A failure that also occurs on the base commit with no new diagnostics is recorded as **pre-existing** and does not block the run; new diagnostics do. Files modified by verification tools (lockfiles, generated code) are restored so only the agent's changes form the diff.

Running an existing task: `pos run <project> --task WAL-004` or `pos run <project> WAL-004`. An unknown task id is rejected before anything is created or invoked.

## Provider routing

```yaml
agents:
  manager:   {provider: claude, providers: {claude: 70, antigravity: 30}, fallback: codex}
  developer: {provider: codex,  providers: {codex: 50, antigravity: 50},  fallback: [claude]}
  reviewer:  {provider: antigravity, fallback: claude}      # single provider still works
```

Selection is deterministic smooth weighted round-robin per role (state in the runtime DB). A run
keeps the provider it picked for a role (affinity) for repairs and evaluation. A provider that
reports a usage/rate limit is skipped until its stated reset time (default cooldown 60 min when
none is stated); the run switches once to the next usable pool member or fallback. Nothing is
invoked twice to balance usage. Project config `agents:` overrides the workspace per role.
`pos providers status` shows calls, outcomes, time, reported tokens/cost and limits;
`pos providers clear-limit <name>` re-enables a provider early.
