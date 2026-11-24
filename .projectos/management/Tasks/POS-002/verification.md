---
task: POS-002
---

# Verification — POS-002

## Evidence

- uv build; wheel install smoke in a clean venv; tests/integration/test_init.py::test_templates_are_packaged
- uv run pytest → 120 passed, 3 live deselected; uv run mypy (strict) → no issues in 73 files; ruff check/format → clean (2026-11-24, macOS arm64, Python 3.12).

## Acceptance criteria

- [x] uv build produces a wheel containing templates, prompts and workflows
- [x] pos version works from the installed wheel

Recorded by the founding implementation session (not by a Project OS run).
