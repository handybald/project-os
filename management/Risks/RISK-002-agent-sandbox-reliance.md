# RISK-002: Reliance on provider sandboxes

Filesystem/network containment of agents is delegated to provider sandboxes; a worktree is not a
security boundary. Mitigation: read-only modes for analysis, protected-path detection, no
dangerous flags, future OS-level isolation (POS backlog). Likelihood: medium · Impact: high.
