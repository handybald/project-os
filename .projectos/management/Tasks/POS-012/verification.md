---
task: POS-012
---

# Verification — POS-012

## Evidence

- tests/integration/test_workflow.py
- uv run pytest → 120 passed, 3 live deselected; uv run mypy (strict) → no issues in 73 files; ruff check/format → clean (2026-11-24, macOS arm64, Python 3.12).

## Acceptance criteria

- [x] User working tree and HEAD untouched
- [x] No stash
- [x] Agent edits to protected paths block the run

Recorded by the founding implementation session (not by a Project OS run).
