# Runbook: preparing a release (owner-only steps marked)

1. Bump `version` in `pyproject.toml` and `__version__` in `src/projectos/__init__.py`.
2. If templates changed, bump `TEMPLATE_VERSION`.
3. `uv run pytest && uv run mypy && uv run ruff check src tests && uv build`.
4. (Owner) choose license, tag `vX.Y.Z`, push. CI never publishes.
