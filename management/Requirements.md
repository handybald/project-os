---
type: requirements
project: project-os
---

# Product Requirements (baseline)

Source: the Project OS master specification (owner-provided, 2026-11-24). This is the condensed
requirements baseline; status reflects verified implementation (see Tasks for evidence).

## Problem

The developer acts as a message bus between AI assistants and coding agents across several
projects. Project OS automates coordination while keeping the human as product owner, decision
maker, approval authority, and exception handler.

## Users

A single developer managing several repositories (initially: Walletify, Finance, Shitpost Bot,
Project OS) from a terminal, an Obsidian vault, and a phone (Telegram), with an always-on host
(e.g. Mac Mini).

## Functional requirements

| ID | Requirement | Status |
|---|---|---|
| R1 | Install via uv/uvx; `pos` entry point | implemented (wheel install verified; git URL install untested: unpublished) |
| R2 | Workspace init with portable config, machine-local paths separated | implemented |
| R3 | Non-destructive, idempotent, dry-runnable project init; template migrations | implemented |
| R4 | Tasks as Markdown + validated frontmatter; enforced transitions; cycles; evidence-gated done | implemented |
| R5 | Decision requests with options/trade-offs/recommendation; durable records; supersession fields | implemented (supersession is manual) |
| R6 | Layered context building with manifests | implemented |
| R7 | Provider-independent roles; adapters for mock, codex, claude, antigravity | implemented (real CLIs untested live) |
| R8 | Deterministic YAML workflows with gates, limits, pause/resume/cancel | implemented |
| R9 | Git worktree isolation; no user-tree modification | implemented |
| R10 | Policy engine distinguishing enforced/delegated/advisory | implemented |
| R11 | Daemon: queue, scheduling, locks, IPC, recovery, health, services | implemented (service install untested) |
| R12 | Obsidian central vault dashboards and linking | implemented |
| R13 | Telegram: allowlist, commands, approvals, notifications | implemented (live bot untested) |
| R14 | Natural-language Telegram intents | planned |
| R15 | PR preparation (GitHub), Level 3 autonomy | planned |
| R16 | Multi-host workers | planned (design notes only) |

## Non-functional

Local-first; no cloud infra; secrets only in OS keychain; auditability (audit table, run logs);
portability (macOS, Linux); bounded execution.

## Assumptions and unknowns

- External project repositories were **not inspected**; their stacks are unknown.
- Real provider output formats may change across CLI versions.
