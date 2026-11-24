---
schema_version: 1
id: POS-012
title: Git worktree isolation and protected paths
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
milestone: M4
---

# Objective

Git worktree isolation and protected paths

# Context

# Scope

# Out of Scope

# Requirements

# Acceptance Criteria

- [ ] User working tree and HEAD untouched
- [ ] No stash
- [ ] Agent edits to protected paths block the run

# Implementation Plan

_To be produced during planning._

# Risks and Constraints

# Verification

_Evidence is recorded in verification.md by Project OS._

# Execution Summary

Implemented in the founding session (2026-11-24). Evidence: tests/integration/test_workflow.py.

# Definition of Done

- All acceptance criteria have verification evidence.
- Changes reviewed and approved by a human.
