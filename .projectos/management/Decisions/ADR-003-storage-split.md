---
id: ADR-003
type: adr
status: accepted
project: project-os
decided_at: 2026-11-24
decided_by: founding architect (autonomous session, per user mandate)
supersedes: null
superseded_by: null
---

# ADR-003: SQLite for runtime state, Markdown+git for knowledge

## Context

Runs, leases, checkpoints, and pending approvals need transactions; tasks and accepted decisions must be inspectable and versioned.

## Decision

SQLite (WAL) in the machine-local state directory holds runs, checkpoints, transitions, invocations, pending decision requests, audit, events, notifications, processed updates. Tasks and accepted decision records are Markdown in project repos and are the source of truth; dashboards are regenerated views.

## Consequences

No runtime state in repos. Pending decisions are not visible in git until resolved (they appear in generated dashboards).
