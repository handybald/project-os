# Agent Instructions — Project OS (framework repository)

Project OS is managed with its own methodology. Task prefix: `POS`. Knowledge: `management/`.

Before changing anything:

1. Read `management/Constitution.md`, `docs/Architecture.md`, and the current handoff
   `management/Reports/CURRENT-HANDOFF.md`.
2. Work on one `POS-*` task (files in `management/Tasks/`). Keep changes scoped to it.
3. Verify with: `uv run ruff check src tests`, `uv run ruff format --check src tests`,
   `uv run mypy`, `uv run pytest`. Do not claim success without running them.
4. Never add shell execution (`shell=True`, `os.system`, string commands). Use argv lists.
5. Never commit secrets, machine paths, or personal project data into this repository.
6. Do not publish, push, tag releases, or choose a license — those are owner decisions.
7. Record architectural decisions as `management/Decisions/ADR-NNN-*.md`; update
   `docs/KnownLimitations.md` when behaviour is partial.
8. Do not launch recursive Project OS runs against this repository unless the owner explicitly
   initiated one.
9. Do not create new summary/plan/notes Markdown files. Task notes go in `management/Tasks/<ID>/`,
   knowledge in `management/Knowledge/`, decisions in `management/Decisions/`.
