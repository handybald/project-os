# Workflow Specification

Workflows are YAML files validated by `projectos.models.workflow.WorkflowDef`. Lookup order:
`<repo>/.projectos/workflows/<name>.yaml` → `<workspace>/Workflows/<name>.yaml` → built-in.

## State types

| type | fields | outcomes |
|---|---|---|
| `agent` | `role`, `access: read\|write`, `prompt` (template), `repair_target`, `review`, `task_status` | success, failure, blocked, decision_required, review_approved, review_rejected |
| `deterministic` | `commands_from: [lint, typecheck, test]` (from project config) | success, failure, skipped (no commands ⇒ run flagged *unverified*) |
| `policy` | — | approved, decision_required, rejected |
| `action` | `action: prepare_integration\|write_report` | success, failure |
| `human_gate` | `gate: decision\|approval` | resolved/approved, rejected; target `$return` = back to the state that requested the decision |
| `terminal` | `result: completed\|blocked\|failed\|cancelled` | — |

Validation: initial state exists; every target exists; agent states handle `failure` and have a
success path; deterministic/policy/action/gate states handle their required outcomes;
`decision_required` must lead to a gate; `$return` only in gates; all states reachable; at least
one terminal state. Top-level flags: `creates_task`, `completes_task` (false ⇒ task returns to
`ready`), `requires_worktree`, `limits` (min-combined with configuration).

## Gate semantics

Entering a decision gate requires the previous state to have created decision request(s); their
ids and the return state are persisted in the checkpoint. Resolution validates: the request is
pending, not expired, version matches, the option exists, and the run is currently waiting on
exactly that request in the expected status. Any option with `outcome: reject` (e.g. `stop`)
takes the `rejected` transition. Each gate creates new requests, so approving one gate can never
satisfy another.

## Built-in workflows

- `feature-development`: planning → architecture → policy_check → implementation → testing →
  review → documentation → final_verification → integration → awaiting_approval.
- `bug-fix`, `refactoring`: same without manager planning.
- `documentation`: knowledge curator → review → integration → approval.
- `planning`: manager → architect (read-only), task returns to `ready`.
- `research`, `code-review`, `project-health`: one read-only agent → report → approval.
- `onboarding`: read-only architect with onboarding prompt → `Reports/Onboarding-Agent-Draft.md`.
- `revision` (started by `pos revise`): developer applies human feedback on the original run's
  branch/worktree → verification (repairs ≤ 2) → integration → approval.
  `revision-managed`: manager plan → developer → verification → manager evaluation → approval,
  for feedback that needs interpretation. A revision run links to the run it supersedes
  (`checkpoint.revision.of`, `superseded_by`); the superseded run can no longer be merged.

Every agent state accepts `blocked`: it stops the run with the agent's reason and recommended
recovery, and is never retried or relabelled as a failure (the engine also applies this to
custom workflows that omit the transition).

## Limits

`max_agent_calls`, `max_repair_iterations` (re-entries of `repair_target` states),
`max_review_iterations` (review rejections), `max_identical_failures` (same failing command +
output fingerprint), `max_duration_minutes` (active execution time), `timeout_seconds` per
invocation. Exceeding any limit ends the run `blocked` with the reason.
