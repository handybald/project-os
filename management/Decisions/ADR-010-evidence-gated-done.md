---
id: ADR-010
type: adr
status: accepted
project: project-os
decided_at: 2026-11-24
decided_by: founding architect (autonomous session, per user mandate)
supersedes: null
superseded_by: null
---

# ADR-010: Done requires recorded evidence and human approval

## Context

Agents' completion claims are not evidence.

## Decision

The engine writes verification.md from commands it executed itself plus agent-reported checks (labelled as such) and the human approval; TaskManager refuses done without verification.md. Runs without configured verification are flagged UNVERIFIED and get no approval recommendation.

## Consequences

Projects without verification commands still complete, but visibly unverified.
