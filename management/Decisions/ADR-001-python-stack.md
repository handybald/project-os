---
id: ADR-001
type: adr
status: accepted
project: project-os
decided_at: 2026-11-24
decided_by: founding architect (autonomous session, per user mandate)
supersedes: null
superseded_by: null
---

# ADR-001: Python 3.12, uv, Typer, Rich, Pydantic, Jinja2, PyYAML

## Context

The spec prefers this stack; the system orchestrates local subprocesses and files, so no web or distributed infrastructure is needed.

## Decision

Use the preferred stack with hatchling as build backend. Runtime dependencies: typer, rich, pydantic, pyyaml, jinja2. python-telegram-bot is an optional extra. mypy --strict and ruff gate CI.

## Consequences

Small dependency surface; installable via uv tool/uvx. Python 3.12 is required (uses PEP 695 generics).
