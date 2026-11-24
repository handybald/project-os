---
schema_version: 1
id: POS-002
title: Installable package with pos entry point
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

Installable package with pos entry point

# Context

# Scope

# Out of Scope

# Requirements

# Acceptance Criteria

- [ ] uv build produces a wheel containing templates, prompts and workflows
- [ ] pos version works from the installed wheel

# Implementation Plan

_To be produced during planning._

# Risks and Constraints

# Verification

_Evidence is recorded in verification.md by Project OS._

# Execution Summary

Implemented in the founding session (2026-11-24). Evidence: uv build; wheel install smoke in a clean venv; tests/integration/test_init.py::test_templates_are_packaged.

# Definition of Done

- All acceptance criteria have verification evidence.
- Changes reviewed and approved by a human.
