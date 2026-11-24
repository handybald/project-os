---
id: ADR-002
type: adr
status: accepted
project: project-os
decided_at: 2026-11-24
decided_by: founding architect (autonomous session, per user mandate)
supersedes: null
superseded_by: null
---

# ADR-002: Native template engine instead of Copier/Cookiecutter

## Context

Initialization must be idempotent, non-destructive, dry-runnable, and support later migrations. Copier supports updates but rewrites via 3-way merges and adds a dependency with its own conventions; Cookiecutter only generates new projects.

## Decision

Implement a ~200-line native engine (services/templating.py): Jinja2 templates as package data, a plan (create/update/unchanged/preserve/conflict/integrate/skip), and a manifest (.projectos/manifest.yaml) with template version and hashes. Only explicitly generated files (CLAUDE.md) are ever updated, and only when unmodified.

## Consequences

Full control over safety rules; no external templating dependency. Three-way merges of user-edited seeds are not supported (by design they are user-owned).
