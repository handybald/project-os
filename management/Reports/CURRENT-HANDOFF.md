---
type: handoff
project: project-os
updated_at: 2026-11-24
---

# Current Handoff — Project OS

## Current milestone

M0–M7 complete (POS-001…POS-017 done with evidence). M8 (real-project pilot) is documented but
blocked on the owner. Next: M9 live validation.

## Repository state

- Branch `main`, **no commits yet**: all work is uncommitted in the working tree (the session
  was not authorized to commit). Suggested first commit: everything except `.venv/`, `dist/`.
- Project OS is self-initialized: `.projectos/config.yaml` (id `project-os`, prefix `POS`,
  verification commands = `uv run ruff check src tests`, `uv run mypy`, `uv run pytest -q`).
  It is **not registered** in any workspace on this machine.
- `uv` was not installed system-wide on the build machine; a scratch copy was used.
  Install uv (`brew install uv`) before running the commands below.

## Verified commands (2026-11-24, macOS arm64, Python 3.12)

| Command | Result |
|---|---|
| `uv run pytest` | 120 passed, 3 deselected (live) in ~11 s |
| `uv run mypy` | Success: no issues found in 73 source files (strict) |
| `uv run ruff check src tests` / `ruff format --check` | clean |
| `uv build` + install wheel in clean venv + `pos version` | ok, all resources packaged |
| README five-minute demo, executed verbatim | ok (task done, branch created, dashboard) |
| `pos init .` on this repo (twice) | hand-written files preserved; second run no-op |

Not executed: live provider calls, live Telegram, `pos daemon install-service`, GitHub CI.

## Known failures

None in the deterministic suite.

## Architectural decisions

ADR-001…ADR-010 in `management/Decisions/`. Pending owner decision: license/publication.

## Blockers

- POS-028 M8 pilot: needs repository paths and explicit authorization to modify those repos.
- POS-029 license/publication: owner decision.

## Recommended next action

**POS-019 — live validation of provider adapters**: `pos providers smoke claude --yes`, then
codex and antigravity; then a real feature run on a disposable repository with
`pos workspace configure --provider developer=codex --provider reviewer=claude`. Adjust
`adapters/providers.py` `normalize()` to the observed output, and add the captured outputs as
fixtures in `tests/unit/test_adapters.py`.

## Orientation for a new agent session

- Read `AGENTS.md`, `docs/Architecture.md`, `docs/KnownLimitations.md`, `management/Tasks.md`.
- Engine: `src/projectos/core/orchestrator.py`; workflows: `src/projectos/resources/workflows/`.
- Tests mirror the structure; `tests/conftest.py` provides `ctx` (workspace + registered repo).
