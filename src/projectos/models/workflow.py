"""Declarative workflow schema with completeness validation."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Outcomes each state type can produce. Transition maps are validated against these.
AGENT_OUTCOMES = {
    "success",
    "failure",
    "decision_required",
    "review_approved",
    "review_rejected",
    "blocked",
}
DETERMINISTIC_OUTCOMES = {"success", "failure", "skipped"}
POLICY_OUTCOMES = {"approved", "decision_required", "rejected"}
ACTION_OUTCOMES = {"success", "failure"}
ACTIONS = ("prepare_integration", "write_report")
GATE_OUTCOMES = {"resolved", "approved", "rejected"}
TERMINAL_RESULTS = ("completed", "blocked", "failed", "cancelled")
RETURN = "$return"  # gate transition target meaning "back to the state that opened the gate"


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_agent_calls: int | None = Field(default=None, ge=1)
    max_repair_iterations: int | None = Field(default=None, ge=0)
    max_review_iterations: int | None = Field(default=None, ge=0)
    max_duration_minutes: int | None = Field(default=None, ge=1)


class StateDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["agent", "deterministic", "policy", "action", "human_gate", "terminal"]
    role: str | None = None
    prompt: str | None = None  # prompt template name (defaults to the role)
    action: Literal["prepare_integration", "write_report"] | None = None
    # agent: write access requested ("read" never modifies files)
    access: Literal["read", "write"] = "read"
    # deterministic: which configured command groups to run
    commands_from: list[Literal["test", "lint", "typecheck"]] = Field(default_factory=list)
    # human_gate
    gate: Literal["decision", "approval"] | None = None
    # terminal
    result: Literal["completed", "blocked", "failed", "cancelled"] | None = None
    # counts as a repair (re-)entry when entered more than once
    repair_target: bool = False
    review: bool = False
    task_status: str | None = None  # task status to set while in this state
    transitions: dict[str, str] = Field(default_factory=dict)
    description: str = ""

    @model_validator(mode="after")
    def _shape(self) -> StateDef:
        if self.type == "agent" and not self.role:
            raise ValueError("agent states require a role")
        if self.type == "action" and not self.action:
            raise ValueError("action states require action")
        if self.type == "human_gate" and not self.gate:
            raise ValueError("human_gate states require gate: decision|approval")
        if self.type == "terminal":
            if not self.result:
                raise ValueError("terminal states require result")
            if self.transitions:
                raise ValueError("terminal states cannot have transitions")
        allowed = {
            "agent": AGENT_OUTCOMES,
            "deterministic": DETERMINISTIC_OUTCOMES,
            "policy": POLICY_OUTCOMES,
            "action": ACTION_OUTCOMES,
            "human_gate": GATE_OUTCOMES,
            "terminal": set(),
        }[self.type]
        unknown = set(self.transitions) - allowed
        if unknown:
            raise ValueError(f"unknown outcomes for {self.type} state: {sorted(unknown)}")
        return self


class WorkflowDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    name: str
    version: int = 1
    description: str = ""
    initial_state: str
    states: dict[str, StateDef]
    limits: Limits = Field(default_factory=Limits)
    creates_task: bool = True
    # When false, reaching `completed` returns the task to `ready` instead of `done`
    # (e.g. planning-only workflows).
    completes_task: bool = True
    requires_worktree: bool = False
    # Commit accepted changes on the isolated run branch by default (project config may
    # explicitly disable it with execution.allow_local_commits: false).
    local_commits: bool = False

    @model_validator(mode="after")
    def _complete(self) -> WorkflowDef:
        if self.initial_state not in self.states:
            raise ValueError(f"initial_state {self.initial_state!r} is not defined")
        if not any(s.type == "terminal" for s in self.states.values()):
            raise ValueError("workflow must define at least one terminal state")
        for name, st in self.states.items():
            for outcome, target in st.transitions.items():
                if target == RETURN:
                    if st.type != "human_gate":
                        raise ValueError(f"{name}: '$return' is only valid in human gates")
                    continue
                if target not in self.states:
                    raise ValueError(f"{name}.{outcome} -> undefined state {target!r}")
            if st.type == "agent":
                for required in ("failure",):
                    if required not in st.transitions:
                        raise ValueError(f"agent state {name!r} must handle outcome {required!r}")
                if not ({"success", "review_approved"} & set(st.transitions)):
                    raise ValueError(f"agent state {name!r} has no success path")
            if st.type == "deterministic" and not {"success", "failure"} <= set(st.transitions):
                raise ValueError(f"deterministic state {name!r} must handle success and failure")
            if st.type == "action" and not {"success", "failure"} <= set(st.transitions):
                raise ValueError(f"action state {name!r} must handle success and failure")
            if st.type == "policy" and not {"approved", "rejected"} <= set(st.transitions):
                raise ValueError(f"policy state {name!r} must handle approved and rejected")
            if st.type == "human_gate":
                ok = "approved" if st.gate == "approval" else "resolved"
                if ok not in st.transitions or "rejected" not in st.transitions:
                    raise ValueError(f"gate {name!r} must handle {ok!r} and 'rejected'")
            if "decision_required" in st.transitions:
                gate_state = self.states[st.transitions["decision_required"]]
                if gate_state.type != "human_gate":
                    raise ValueError(f"{name}: decision_required must lead to a human_gate")
        # reachability
        seen: set[str] = set()
        stack = [self.initial_state]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(t for t in self.states[cur].transitions.values() if t != RETURN)
        unreachable = set(self.states) - seen
        if unreachable:
            raise ValueError(f"unreachable states: {sorted(unreachable)}")
        return self
