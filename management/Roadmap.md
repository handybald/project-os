---
type: roadmap
project: project-os
---

# Roadmap

| Milestone | Goal | Status | Evidence |
|---|---|---|---|
| M0 | Product & architecture baseline, ADRs, backlog | done | management/, docs/, ADR-001..010 |
| M1 | Package, CLI, config, workspace/project init, doctor | done | tests/integration/test_init.py, wheel install smoke |
| M2 | Tasks, decisions, registry, dashboards, Obsidian | done | test_tasks.py, test_dashboard.py |
| M3 | Adapters, context builder, prompts, result protocol, subprocess lifecycle | done (real providers mock-tested) | test_adapters.py, test_process.py, test_context.py |
| M4 | Workflow engine, gates, repair/review loops, worktrees | done | test_workflow.py |
| M5 | Daemon, IPC, locks, events, recovery | done (service install untested) | test_daemon.py |
| M6 | Telegram | done (live bot untested) | test_telegram.py |
| M7 | End-to-end validation, README flow | done | tests/e2e/test_cli_flow.py, README demo executed verbatim |
| M8 | Real project pilot (Finance, Walletify, Shitpost Bot) | procedure documented; not executed | docs/UserGuide.md#onboarding |
| M9 | Live provider validation, PR prep, NL Telegram, worktree cleanup, log retention | planned | POS backlog |
