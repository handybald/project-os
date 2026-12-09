"""Provider-independent agent result protocol (schema_version 1)."""

from __future__ import annotations

import json
import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydValidationError


class ResultStatus(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    BLOCKED = "blocked"
    DECISION_REQUIRED = "decision_required"
    REVIEW_APPROVED = "review_approved"
    REVIEW_REJECTED = "review_rejected"
    AUTHENTICATION_REQUIRED = "authentication_required"
    RATE_LIMITED = "rate_limited"
    INTERRUPTED = "interrupted"
    UNSUPPORTED = "unsupported"
    TIMEOUT = "timeout"
    INVALID_OUTPUT = "invalid_output"
    # The provider could not perform a required kind of operation (e.g. its sandbox denies
    # shell or file deletion). Recoverable by another capable provider; not a code failure.
    CAPABILITY_UNAVAILABLE = "capability_unavailable"


# Statuses an agent may legitimately report. The rest are produced by the harness.
AGENT_STATUSES = (
    "success",
    "failure",
    "blocked",
    "decision_required",
    "review_approved",
    "review_rejected",
)


class Finding(BaseModel):
    model_config = ConfigDict(extra="ignore")
    severity: Literal["info", "low", "medium", "high", "critical"] = "info"
    summary: str
    file: str | None = None


class VerificationItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    criterion: str
    passed: bool
    evidence: str = ""


class ProposedOption(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    label: str
    consequences: str = ""
    tradeoffs: str = ""


class ProposedDecision(BaseModel):
    model_config = ConfigDict(extra="ignore")
    question: str
    context: str = ""
    options: list[ProposedOption] = Field(min_length=1)
    recommendation: str | None = None
    risk: Literal["low", "medium", "high"] = "medium"
    category: Literal["product", "architecture", "dependency", "security", "other"] = "other"


class PathPermission(BaseModel):
    """A protected path the plan needs to change, and why (see core/path_permissions.py)."""

    path: str
    reason: str = ""


class AgentResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: Literal[1] = 1
    status: ResultStatus
    summary: str = Field(max_length=4000)
    task_id: str | None = None
    details: str = ""  # Markdown body: plan, answer, review notes
    findings: list[Finding] = Field(default_factory=list)
    modified_files: list[str] = Field(default_factory=list)
    verification: list[VerificationItem] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    new_dependencies: list[str] = Field(default_factory=list)
    decision_requests: list[ProposedDecision] = Field(default_factory=list)
    recommended_next_action: str | None = None
    # Planner's declaration of what the implementation needs (see core/capabilities.py).
    required_capabilities: list[str] = Field(default_factory=list)
    # Planner's declaration of protected paths the implementation must change.
    required_path_permissions: list[PathPermission] = Field(default_factory=list)
    # Planner's proposal of checks for a component the change introduces; Project OS
    # validates them (core/components.py) and asks a human before running them.
    verification_components: list[dict[str, Any]] = Field(default_factory=list)
    # Harness-only: capabilities a provider reported as unavailable.
    missing_capabilities: list[str] = Field(default_factory=list)


def result_json_schema() -> dict[str, Any]:
    """A provider-friendly JSON schema (strict, explicit required fields)."""
    str_list = {"type": "array", "items": {"type": "string"}}
    option = {
        "type": "object",
        "additionalProperties": False,
        "required": ["id", "label", "consequences", "tradeoffs"],
        "properties": {k: {"type": "string"} for k in ("id", "label", "consequences", "tradeoffs")},
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "schema_version",
            "status",
            "summary",
            "task_id",
            "details",
            "findings",
            "modified_files",
            "verification",
            "risks",
            "new_dependencies",
            "decision_requests",
            "recommended_next_action",
            "required_capabilities",
            "required_path_permissions",
            "verification_components",
        ],
        "properties": {
            "schema_version": {"type": "integer", "enum": [1]},
            "status": {"type": "string", "enum": list(AGENT_STATUSES)},
            "summary": {"type": "string"},
            "task_id": {"type": ["string", "null"]},
            "details": {"type": "string"},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["severity", "summary", "file"],
                    "properties": {
                        "severity": {
                            "type": "string",
                            "enum": ["info", "low", "medium", "high", "critical"],
                        },
                        "summary": {"type": "string"},
                        "file": {"type": ["string", "null"]},
                    },
                },
            },
            "modified_files": str_list,
            "verification": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["criterion", "passed", "evidence"],
                    "properties": {
                        "criterion": {"type": "string"},
                        "passed": {"type": "boolean"},
                        "evidence": {"type": "string"},
                    },
                },
            },
            "risks": str_list,
            "new_dependencies": str_list,
            "decision_requests": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "question",
                        "context",
                        "options",
                        "recommendation",
                        "risk",
                        "category",
                    ],
                    "properties": {
                        "question": {"type": "string"},
                        "context": {"type": "string"},
                        "options": {"type": "array", "items": option},
                        "recommendation": {"type": ["string", "null"]},
                        "risk": {"type": "string", "enum": ["low", "medium", "high"]},
                        "category": {
                            "type": "string",
                            "enum": ["product", "architecture", "dependency", "security", "other"],
                        },
                    },
                },
            },
            "recommended_next_action": {"type": ["string", "null"]},
            "required_capabilities": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": ["read", "edit", "create", "delete", "search", "shell", "git"],
                },
            },
            "verification_components": {
                "type": "array",
                "description": (
                    "Checks for a new separately built part: argv arrays; run tools through "
                    "package scripts (npm run X) or node <file>; npx/npm exec are refused."
                ),
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["name", "path", "network", "prepare", "lint", "typecheck", "test"],
                    "properties": {
                        "name": {"type": "string"},
                        "path": {"type": "string"},
                        "network": {"type": "string", "enum": ["none", "prepare"]},
                        **{
                            k: {"type": "array", "items": str_list}
                            for k in ("prepare", "lint", "typecheck", "test")
                        },
                    },
                },
            },
            "required_path_permissions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["path", "reason"],
                    "properties": {"path": {"type": "string"}, "reason": {"type": "string"}},
                },
            },
        },
    }


_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def _candidates(text: str) -> list[str]:
    out = [m.group(1) for m in _FENCE_RE.finditer(text)]
    out.reverse()  # prefer the last fenced block
    stripped = text.strip()
    if stripped.startswith("{"):
        out.append(stripped)
    # last balanced top-level object in free text
    end = stripped.rfind("}")
    if end != -1:
        depth = 0
        for i in range(end, -1, -1):
            c = stripped[i]
            if c == "}":
                depth += 1
            elif c == "{":
                depth -= 1
                if depth == 0:
                    out.append(stripped[i : end + 1])
                    break
    return out


def parse_agent_result(payload: str | dict[str, Any]) -> AgentResult:
    """Validate structured output. Raises ValueError; never defaults to success."""
    if isinstance(payload, dict):
        return _validate(payload)
    errors: list[str] = []
    for cand in _candidates(payload):
        try:
            data = json.loads(cand)
        except json.JSONDecodeError as exc:
            errors.append(f"json: {exc}")
            continue
        if not isinstance(data, dict):
            continue
        try:
            return _validate(data)
        except ValueError as exc:
            errors.append(str(exc))
    raise ValueError(
        "no valid agent result found in output" + (f": {errors[-1]}" if errors else "")
    )


def _validate(data: dict[str, Any]) -> AgentResult:
    status = data.get("status")
    if status not in AGENT_STATUSES:
        raise ValueError(f"agent reported non-agent status {status!r}")
    try:
        return AgentResult.model_validate(data)
    except PydValidationError as exc:
        raise ValueError(f"result schema validation failed: {exc}") from exc
