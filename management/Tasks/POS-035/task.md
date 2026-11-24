---
schema_version: 1
id: POS-035
title: Repository knowledge consolidation (pos knowledge)
project: project-os
type: feature
status: done
priority: high
risk: medium
assigned_role: developer
dependencies: []
created_at: '2026-11-24T21:47:42Z'
updated_at: '2026-11-24T21:47:42Z'
branch: null
run_id: null
milestone: M9
---

# Objective

Repository knowledge consolidation (pos knowledge)

# Context

# Scope

# Out of Scope

# Requirements

# Acceptance Criteria

- [ ] scan/consolidate(dry-run)/apply/archive/restore
- [ ] protected files and secrets never archived/removed
- [ ] manifest with checksums; restorable

# Implementation Plan

_To be produced during planning._

# Risks and Constraints

# Verification

_Evidence is recorded in verification.md by Project OS._

# Execution Summary

tests/integration/test_knowledge.py; applied to Walletify CON-20261124-212629 (9 files archived, 26 knowledge items).

# Definition of Done

- All acceptance criteria have verification evidence.
- Changes reviewed and approved by a human.
