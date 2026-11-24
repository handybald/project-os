---
schema_version: 1
id: POS-020
title: Live validation of the Telegram bot
project: project-os
type: feature
status: blocked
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

Live validation of the Telegram bot

# Context

# Scope

# Out of Scope

# Requirements

# Acceptance Criteria

- [ ] Bot polls via python-telegram-bot
- [ ] Decision buttons work end to end
- [ ] Unauthorized users rejected live

# Implementation Plan

_To be produced during planning._

# Risks and Constraints

Bot polling verified under the daemon (getMe OK). Blocked: the configured allowed id is the bot's own id and the token secret appeared in a session log; owner must revoke the token, store the new one and set their personal numeric id.

# Verification

_Evidence is recorded in verification.md by Project OS._

# Execution Summary

_Not started._

# Definition of Done

- All acceptance criteria have verification evidence.
- Changes reviewed and approved by a human.
