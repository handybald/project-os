---
schema_version: 1
id: POS-038
title: Default management directory under .projectos/management
project: project-os
type: feature
status: done
priority: high
risk: medium
assigned_role: developer
dependencies: []
created_at: '2026-11-24T22:28:00Z'
updated_at: '2026-11-24T22:28:00Z'
branch: null
run_id: null
milestone: M9
---

# Objective

Default management directory under .projectos/management

# Context

# Scope

# Out of Scope

# Requirements

# Acceptance Criteria

- [ ] New projects use .projectos/management
- [ ] Custom management_dir keeps working
- [ ] pos migrate --move-management relocates safely
- [ ] Agents cannot write trusted .projectos files or engine records

# Implementation Plan

_To be produced during planning._

# Risks and Constraints

# Verification

_Evidence is recorded in verification.md by Project OS._

# Execution Summary

tests/integration/test_management_layout.py (13 tests); Walletify and Project OS migrated with `pos migrate --move-management`; link check: no broken relative links in either repo; 149 tests pass.

# Definition of Done

- All acceptance criteria have verification evidence.
- Changes reviewed and approved by a human.
