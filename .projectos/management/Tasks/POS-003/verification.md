---
task: POS-003
---

# Verification — POS-003

## Evidence

- tests/unit/test_config.py
- uv run pytest → 120 passed, 3 live deselected; uv run mypy (strict) → no issues in 73 files; ruff check/format → clean (2026-11-24, macOS arm64, Python 3.12).

## Acceptance criteria

- [x] Unknown keys rejected
- [x] Projects cannot weaken workspace security
- [x] Commands must be argv arrays

Recorded by the founding implementation session (not by a Project OS run).
