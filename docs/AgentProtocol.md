# Agent Protocol Specification (schema_version 1)

Every invocation receives a rendered prompt (role template + context documents + output
contract + non-overridable execution rules) and must answer with **one JSON object**:

```json
{
  "schema_version": 1,
  "status": "success | failure | blocked | decision_required | review_approved | review_rejected",
  "summary": "≤ 4000 chars",
  "task_id": "FIN-001 or null",
  "details": "Markdown: plan, answer, notes",
  "findings": [{"severity": "info|low|medium|high|critical", "summary": "…", "file": null}],
  "modified_files": ["…"],
  "verification": [{"criterion": "…", "passed": true, "evidence": "…"}],
  "risks": ["…"],
  "new_dependencies": ["…"],
  "decision_requests": [{
    "question": "…", "context": "…", "recommendation": "A", "risk": "medium",
    "category": "product|architecture|dependency|security|other",
    "options": [{"id": "A", "label": "…", "consequences": "…", "tradeoffs": "…"}]}],
  "recommended_next_action": "proposal only"
}
```

Harness-only statuses (never accepted from an agent): `authentication_required`, `rate_limited`,
`interrupted`, `unsupported`, `timeout`, `invalid_output`.

Rules enforced by the engine:

- Output is taken from native structured output where available (`codex --output-schema` + `-o`,
  `claude --json-schema` → `structured_output`), otherwise the last fenced/balanced JSON object.
  Invalid output ⇒ `invalid_output` ⇒ treated as **failure**.
- The status must be a transition declared for the current state, otherwise ⇒ failure.
- `decision_required` without `decision_requests` ⇒ failure.
- `modified_files` and `verification` are recorded as *agent claims*; the engine computes changed
  files from git and runs verification commands itself.
- `recommended_next_action` is never executed.
- Raw stdout/stderr are kept per invocation in the run directory; the normalized result and the
  context manifest (sources + sha256) are stored in SQLite.
- Cost/tokens are recorded when the provider reports them; otherwise stored as NULL (unknown).

Provider mapping (verified against installed CLI help, Nov 2026):

| | read access | write access | prompt | structured output | session |
|---|---|---|---|---|---|
| codex 0.163 | `exec --sandbox read-only` | `--sandbox workspace-write` | stdin (`-`) | `--output-schema`, `-o` | `thread_id` from `--json` events |
| claude 2.1 | `-p --permission-mode plan` | `--permission-mode acceptEdits` + `--allowedTools` for configured verification commands | stdin | `--json-schema` | `session_id`, `--resume` |
| agy 1.5 (experimental) | `--mode plan --sandbox` | `--mode accept-edits --sandbox` | `-p <prompt>` argv | `--json-schema` | not used |
