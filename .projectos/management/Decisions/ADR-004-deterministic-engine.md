---
id: ADR-004
type: adr
status: accepted
project: project-os
decided_at: 2026-11-24
decided_by: founding architect (autonomous session, per user mandate)
supersedes: null
superseded_by: null
---

# ADR-004: Deterministic state machine; agents only propose

## Context

Agents must not control transitions, permissions, or approvals.

## Decision

Workflows are validated YAML state machines. The engine maps validated agent statuses to declared transitions; unknown/invalid outputs are failures; gates persist decision ids and continuation state; limits bound every loop.

## Consequences

Workflow behavior is predictable and testable with the mock provider; agents cannot skip gates.
