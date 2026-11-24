---
id: ADR-005
type: adr
status: accepted
project: project-os
decided_at: 2026-11-24
decided_by: founding architect (autonomous session, per user mandate)
supersedes: null
superseded_by: null
---

# ADR-005: Integrate agents only through their official CLIs

## Context

No direct LLM API credentials; must respect provider permission models.

## Decision

Adapters build argv lists (prompt via stdin where supported), use read-only modes for analysis and workspace-write modes for implementation, request structured output natively, and never pass bypass/dangerous flags. Flags verified against installed --help (codex 0.163, claude 2.1.331, agy 1.5.14). Missing executables report unsupported.

## Consequences

CLI changes can break adapters; capability reporting and fake-CLI tests localize this. Antigravity is experimental.
