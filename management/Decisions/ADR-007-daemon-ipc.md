---
id: ADR-007
type: adr
status: accepted
project: project-os
decided_at: 2026-11-24
decided_by: founding architect (autonomous session, per user mandate)
supersedes: null
superseded_by: null
---

# ADR-007: Daemon with SQLite job queue and token-authenticated Unix socket

## Context

Remote control needs a long-running executor without network exposure or extra infrastructure.

## Decision

Queued runs in SQLite are the job queue; the daemon polls (1 s) and can be woken over IPC. IPC is newline-delimited JSON over a 0600 Unix socket in a 0700 directory, authenticated by a 0600 token file, with typed requests. A lifetime flock enforces a single daemon. When the daemon runs it is the only executor; the CLI queues and wakes it.

## Consequences

No HTTP server; same-user processes are trusted. Long state paths fall back to a private /tmp socket directory (macOS AF_UNIX limit).
