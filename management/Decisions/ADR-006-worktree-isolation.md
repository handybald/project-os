---
id: ADR-006
type: adr
status: accepted
project: project-os
decided_at: 2026-11-24
decided_by: founding architect (autonomous session, per user mandate)
supersedes: null
superseded_by: null
---

# ADR-006: One git worktree and branch per run; never touch the user's tree

## Context

Agents must not disturb uncommitted user work; changes must be reviewable.

## Decision

Write states run in <state>/worktrees/<project>/<run> on branch <type>/<TASK>-<slug> from the base branch. No stash, no reset. Changed files are computed via git per state for policy checks. Local commits only with allow_local_commits. A worktree is explicitly not a security boundary.

## Consequences

Uncommitted user changes are not visible to agents. Worktrees accumulate until removed (cleanup command is a follow-up task).
