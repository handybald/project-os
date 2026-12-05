# CLI Reference

Global: `pos [--workspace PATH] <command>`. Most listing commands accept `--json`.
Exit codes: 0 ok · 1 generic · 2 config · 3 not found · 4 validation · 5 policy · 6 conflict ·
7 git · 8 provider · 9 daemon.

| Command | Purpose |
|---|---|
| `pos version` / `pos doctor [--json]` | versions; environment, workspace, task validity, providers, daemon |
| `pos workspace init PATH [--dry-run] [--no-default]` | create/complete workspace (non-destructive) |
| `pos workspace status\|configure\|doctor` | summary; `--provider role=prov --autonomy N`; alias of doctor |
| `pos init [PATH] [--id --name --prefix --management-dir --integrate-agents --dry-run --no-register]` | add management layer to a repo |
| `pos register PATH [--init]` / `pos unregister ID` / `pos projects` | registry |
| `pos status [PROJECT]` / `pos report [PROJECT] [--write]` | evidence-based status/report |
| `pos onboard PROJECT [--agent]` | read-only discovery → `Reports/Onboarding-Report.md` |
| `pos configure PROJECT --test-cmd '["pytest","-q"]' --provider role=prov --autonomy N [--allow-remote-merge]` | edit project config (`--allow-remote-merge`: Telegram merge for this project) |
| `pos tasks [PROJECT] [--status S] [--all]` | list tasks |
| `pos task show\|create\|validate\|status` | task operations |
| `pos task create P -t T --type bug --objective O --log FILE` / `pos revise RUN "feedback" --log FILE` | attach a log file (or `-` for stdin, e.g. `pbpaste \| pos … --log -`); redacted, long logs reduced to error lines + tail |
| `pos plan PROJECT "objective"` | planning workflow (read-only) |
| `pos run PROJECT "objective" [--workflow W] [--detach] [--independent]` / `pos run PROJECT --task ID` | start a run (asks to revise instead when the request refers to another run's implementation) |
| `pos run status RUN` / `pos runs [--all]` / `pos logs RUN [--full]` | inspect runs (`pos runs` lists only active, awaiting and stopped runs; `--all` is the full history) |
| `pos run PROJECT --task ID --base REF` / `pos resume RUN --from STATE --base REF` | build a run on another branch/commit; an existing run is re-cut only while it has no commits or changes. The approval request lists base commits a merge would also bring |
| `pos resume RUN --from integration --accept-secrets` | the secret scan blocked a commit and lists `file:line (pattern)`; confirm those exact lines are not secrets (e.g. test fixture passwords). Any other or changed matching line blocks again; the acceptance is audited |
| `pos pause\|resume\|cancel RUN` | run control (via daemon if running) |
| `pos review PROJECT [TASK]` | read-only code-review workflow |
| `pos ask PROJECT ROLE "question"` | read-only consultation |
| `pos decisions [--all]` / `pos decision show DEC` | decisions |
| `pos decide DEC --option ID [--note] [--no-continue]` / `pos approve DEC` | resolve; the run continues |
| `pos changes [RUN] [--diff]` / `pos merge RUN` / `pos reject RUN` | integration: inspect, merge (never pushes), reject |
| `pos revise RUN\|TASK "feedback" [--direct\|--manager] [--replaces TASK] [--detach]` | revise an existing implementation on its branch; fresh verification and approval |
| `pos sync` / `pos dashboard` / `pos obsidian doctor` | vault |
| `pos daemon start [--foreground] [--no-telegram]\|status\|stop\|logs\|install-service [--dry-run]\|uninstall-service` | daemon |
| `pos telegram configure [--user-id N] [--store-token] [--allow-remote-execution] [--allow-remote-approval]\|enable\|disable\|status\|doctor` | Telegram |
| `pos providers list` / `pos providers smoke NAME --yes` | adapters; explicit live smoke test |
| `pos autopilot on\|off\|status PROJECT [--include-backlog] [--max-per-day N] [--profile P]` | daemon starts eligible to-do tasks one at a time; humans answer decisions and approve |
| `pos configure PROJECT --profile tested` / `--merge-gate [--merge-cmd J]` | independent QA acceptance step; verify the merge result before every merge |
| `pos backlog generate PROJECT [--guidance T] [--apply]` / `pos backlog apply PROJECT [--proposal F]` / `pos backlog show PROJECT` | read-only Manager proposal from onboarding results; Project OS keeps only evidence-backed, non-duplicate items as backlog tasks; ideas and product questions go to `Reports/Backlog-DATE.md` |
| `pos components add PROJECT NAME [--path DIR] [--detect] [--network none\|prepare] [--lock-cmd J --lock-file F --lock-manifest M] [--prepare J] [--lint J] [--typecheck J] [--test J] [--artifact P] [--trigger G] [--timeout S] [--allow-build-scripts]` / `pos components list\|remove` | component-aware verification run by Project OS in the component's directory. Executables: allow-listed names, `python3.N`, or tools of a virtualenv the component creates (`.venv/bin/python`). `pip install` must pass `--only-binary=:all:` (as npm needs `--ignore-scripts`) unless `--allow-build-scripts` |
| `pos workspace configure --agent-access full\|sandboxed` / `pos configure PROJECT --agent-access full\|sandboxed\|inherit` | write steps run providers without sandboxes/permission prompts (`full`) or in their sandboxes (default) |
| `pos update RUN [NOTE]` | bring a run's branch up to date with the target: Project OS merges the target in (Knowledge-doc conflicts keep both sides); with no code conflicts it only re-verifies (no agent call), otherwise the Developer resolves just the conflicting files; ends at a new approval. `pos merge` / Telegram merge start it automatically on a code conflict |
| `pos configure PROJECT --clear-checks` | remove project-level test/lint/typecheck commands, e.g. when a component with its own environment replaces them |
| `pos paths grant RUN\|TASK PATH… --reason R [--hours N]` / `pos paths revoke\|list RUN\|TASK` | scoped, expiring authorization for exact protected paths (CI workflows); prohibited paths are refused |
| `pos migrate [PROJECT] [--dry-run]` | safe template migrations |
| `pos hooks install\|uninstall [PROJECT]` / `pos hooks run --repo PATH` | validation hook |
| `pos policies` / `pos workflows` | enforcement catalog; available workflows |

## Deviations from the original target interface

- `pos task FIN-001` → `pos task show FIN-001` (a Typer group cannot also take a positional id).
- `pos run status RUN` is supported by treating `status` as a reserved project name.
- Added: `pos providers`, `pos policies`, `pos workflows`, `pos approve`, `pos task status`,
  `pos hooks run`.
