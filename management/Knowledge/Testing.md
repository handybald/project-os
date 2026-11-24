---
type: knowledge
topic: testing
project: project-os
---

# Testing

Verified commands (run from the repo root):

- `uv run pytest` — deterministic suite (unit, integration, security, e2e); ~11 s; no network.
- `uv run pytest -m live` — optional live provider smoke tests (real CLIs, consume quota).
- `uv run ruff check src tests`, `uv run ruff format --check src tests`, `uv run mypy` (strict).

Fixtures: `tests/conftest.py` creates temporary git repos, an isolated workspace, and isolated
`POS_CONFIG_DIR`/`POS_STATE_DIR`. The mock provider is driven by `.projectos/mock-scenario.yaml`.
