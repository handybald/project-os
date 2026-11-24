---
id: ADR-008
type: adr
status: accepted
project: project-os
decided_at: 2026-11-24
decided_by: founding architect (autonomous session, per user mandate)
supersedes: null
superseded_by: null
---

# ADR-008: Telegram via long polling with a transport-agnostic core

## Context

Remote control from a phone without public endpoints; must be testable without a token.

## Decision

TelegramCore implements commands over the same services as the CLI with numeric allowlists, private-chat restriction, update-id dedupe, idempotent run creation, versioned single-use decision callbacks, and audit. python-telegram-bot provides long polling as an optional extra; notifications use a durable outbox.

## Consequences

Live behavior of PTB is unverified in CI; natural-language input deferred.
