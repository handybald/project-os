---
id: ADR-009
type: adr
status: accepted
project: project-os
decided_at: 2026-11-24
decided_by: founding architect (autonomous session, per user mandate)
supersedes: null
superseded_by: null
---

# ADR-009: One central vault; symlink project management dirs, mirror as fallback

## Context

Users want one vault; project docs must stay owned by their repos without duplicate editable copies.

## Decision

pos sync creates Projects/<id>/management as a symlink (git-ignored in the workspace) or, if symlinks fail or are configured off, a read-only mirror with a banner. Dashboards are generated, plugin-free Markdown.

## Consequences

Symlinks are machine-specific and regenerated per machine; mirrors are rebuilt on each sync.
