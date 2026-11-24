---
task: POS-007
---

# Verification — POS-007

## Evidence

- tests/unit/test_context.py
- uv run pytest → 120 passed, 3 live deselected; uv run mypy (strict) → no issues in 73 files; ruff check/format → clean (2026-11-24, macOS arm64, Python 3.12).

## Acceptance criteria

- [x] Role-relevant docs only
- [x] Manifest with sha256 per document
- [x] Override precedence project > workspace > builtin
- [x] Security footer not overridable

Recorded by the founding implementation session (not by a Project OS run).
