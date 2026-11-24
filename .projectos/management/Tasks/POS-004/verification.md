---
task: POS-004
---

# Verification — POS-004

## Evidence

- tests/integration/test_init.py; self-init of this repo preserved all hand-written files
- uv run pytest → 120 passed, 3 live deselected; uv run mypy (strict) → no issues in 73 files; ruff check/format → clean (2026-11-24, macOS arm64, Python 3.12).

## Acceptance criteria

- [x] Dry run changes nothing
- [x] Re-running init is a no-op
- [x] Existing files preserved; symlinks never followed
- [x] AGENTS.md integration is opt-in and marked

Recorded by the founding implementation session (not by a Project OS run).
