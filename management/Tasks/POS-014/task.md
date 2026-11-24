---
schema_version: 1
id: POS-014
title: Daemon with job queue, IPC, locks and recovery
project: project-os
type: feature
status: done
priority: high
risk: medium
assigned_role: developer
dependencies: []
created_at: '2026-11-24T20:29:51Z'
updated_at: '2026-11-24T20:29:51Z'
branch: null
run_id: null
milestone: M5
---

# Objective

Daemon with job queue, IPC, locks and recovery

# Context

# Scope

# Out of Scope

# Requirements

# Acceptance Criteria

- [ ] CLI talks to daemon over authenticated Unix socket
- [ ] Per-project lock prevents conflicting runs
- [ ] Cancellation leaves no orphans
- [ ] Interrupted runs reconciled on restart
- [ ] Single daemon per state dir

# Implementation Plan

_To be produced during planning._

# Risks and Constraints

# Verification

_Evidence is recorded in verification.md by Project OS._

# Execution Summary

Implemented in the founding session (2026-11-24). Evidence: tests/integration/test_daemon.py, test_workflow.py::test_recovery_of_interrupted_runs.

# Definition of Done

- All acceptance criteria have verification evidence.
- Changes reviewed and approved by a human.
