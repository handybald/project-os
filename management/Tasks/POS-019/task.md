---
schema_version: 1
id: POS-019
title: Live validation of Codex, Claude and Antigravity adapters
project: project-os
type: feature
status: done
priority: high
risk: medium
assigned_role: developer
dependencies: []
created_at: '2026-11-24T20:29:51Z'
updated_at: '2026-11-24T21:47:42Z'
branch: null
run_id: null
milestone: M9
---

# Objective

Live validation of Codex, Claude and Antigravity adapters

# Context

# Scope

# Out of Scope

# Requirements

# Acceptance Criteria

- [ ] `pos providers smoke <name> --yes` succeeds for each installed CLI
- [ ] A mock-free feature run completes on a disposable repo
- [ ] Adapters adjusted to real output shapes

# Implementation Plan

_To be produced during planning._

# Risks and Constraints

# Verification

_Evidence is recorded in verification.md by Project OS._

# Execution Summary

2026-11-24: `pos providers smoke` succeeded for claude (2.1.331), codex (0.163.0) and antigravity (1.5.14). Real fast run on a disposable repo: Claude manager → Codex developer → unittest (Project OS-executed) → Claude evaluation (approved) → human approval; task done (75 s, 3 invocations). No adapter changes were needed.

# Definition of Done

- All acceptance criteria have verification evidence.
- Changes reviewed and approved by a human.
