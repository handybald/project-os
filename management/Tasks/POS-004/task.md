---
schema_version: 1
id: POS-004
title: Safe workspace and project initialization with dry-run and manifest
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
milestone: M1
---

# Objective

Safe workspace and project initialization with dry-run and manifest

# Context

# Scope

# Out of Scope

# Requirements

# Acceptance Criteria

- [ ] Dry run changes nothing
- [ ] Re-running init is a no-op
- [ ] Existing files preserved; symlinks never followed
- [ ] AGENTS.md integration is opt-in and marked

# Implementation Plan

_To be produced during planning._

# Risks and Constraints

# Verification

_Evidence is recorded in verification.md by Project OS._

# Execution Summary

Implemented in the founding session (2026-11-24). Evidence: tests/integration/test_init.py; self-init of this repo preserved all hand-written files.

# Definition of Done

- All acceptance criteria have verification evidence.
- Changes reviewed and approved by a human.
