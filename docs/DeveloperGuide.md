# Developer Guide

```bash
uv sync                       # Python 3.12+, installs dev group
uv run pytest                 # deterministic suite; no network, no AI CLIs needed
uv run pytest -m live         # optional real-provider smoke tests (consume quota)
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy                   # strict
uv build
```

Layout: `src/projectos/{core,services,adapters,daemon,interfaces/telegram,integrations,storage,models,resources}`.
Resources (prompts, workflows, templates) are package data loaded via `importlib.resources`.

Conventions: no shell execution (argv lists only), atomic writes (`storage.markdown.atomic_write`),
all expected errors are `ProjectOSError` subclasses with exit codes, no silent exception
swallowing except around notification/subscriber side channels (logged).

Adding a provider: subclass `adapters.base.ProviderAdapter`, implement `build` (argv, stdin) and
`normalize`, register in `adapters/__init__.py`, verify flags against the CLI's `--help`, add
fake-CLI tests in `tests/unit/test_adapters.py`.

Adding a workflow: drop a YAML file in `resources/workflows/`; `test_builtin_workflows_valid`
picks it up.

Project OS manages itself: tasks live in `.projectos/management/Tasks/POS-*`. Update task status and the
handoff (`.projectos/management/Reports/CURRENT-HANDOFF.md`) with evidence.
