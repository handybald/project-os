"""Deterministic mock provider for tests and demonstrations.

Behaviour comes from a scenario file (YAML), selected by the role assignment option
`scenario` (path relative to the project root) or `<project>/.projectos/mock-scenario.yaml`.
Each role has an ordered list of responses; the n-th call of a role in a run gets entry n
(the last entry repeats). Without a scenario every role succeeds (reviewer approves).

Entries may contain `write_files` (applied only with write access, contained to cwd),
`delay_seconds` (to exercise cancellation/timeouts), and `raw` (emit raw text instead of a
result, to exercise invalid-output handling).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import yaml

from projectos.adapters.base import (
    AgentRequest,
    AgentResponse,
    ProviderAdapter,
    ProviderInfo,
    harness_result,
    parse_or_invalid,
)
from projectos.daemon.process_manager import ProcessResult
from projectos.models.result import ResultStatus
from projectos.security import safe_join

DEFAULTS: dict[str, dict[str, Any]] = {
    "reviewer": {"status": "review_approved", "summary": "Mock review: no issues found."},
    "architect": {
        "status": "success",
        "summary": "Mock implementation plan.",
        "details": "1. Implement the change.\n2. Add tests.\n3. Update docs.",
    },
    "manager": {"status": "success", "summary": "Mock task refinement."},
}


class MockAdapter(ProviderAdapter):
    name = "mock"
    executable = ""

    def detect(self) -> ProviderInfo:
        return ProviderInfo("mock", True, "builtin", "1", self.capabilities(), "n/a (no execution)")

    def capabilities(self) -> dict[str, bool]:
        return {
            "structured_output": True,
            "read_only_mode": True,
            "workspace_write": True,
            "session_id": True,
            "session_continuation": False,
            "deterministic": True,
        }

    def build(self, req: AgentRequest, exe: str) -> tuple[list[str], str | None]:
        raise NotImplementedError("mock provider does not spawn processes")

    def normalize(self, req: AgentRequest, proc: ProcessResult) -> AgentResponse:
        raise NotImplementedError

    def _scenario(self, req: AgentRequest) -> dict[str, Any]:
        root = Path(req.options.get("project_root", req.cwd))
        rel = req.options.get("scenario")
        path = safe_join(root, rel) if rel else root / ".projectos" / "mock-scenario.yaml"
        if not path.exists():
            return {}
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return data if isinstance(data, dict) else {}

    def entry(self, req: AgentRequest) -> dict[str, Any]:
        roles = self._scenario(req).get("roles", {}) or {}
        key = req.options.get("scenario_key") or req.role
        seq = roles.get(key) or roles.get(req.role)
        idx = int(req.options.get("call_index", 0))
        if isinstance(seq, list) and seq:
            return dict(seq[min(idx, len(seq) - 1)])
        if req.options.get("review"):
            return {"status": "review_approved", "summary": f"Mock {req.role} approval."}
        return dict(
            DEFAULTS.get(req.role, {"status": "success", "summary": f"Mock {req.role} completed."})
        )

    async def invoke(self, req: AgentRequest, cancel: asyncio.Event | None = None) -> AgentResponse:
        req.run_dir.mkdir(parents=True, exist_ok=True)
        entry = self.entry(req)
        delay = float(entry.pop("delay_seconds", 0) or 0)
        if delay:
            waiter = asyncio.ensure_future(cancel.wait()) if cancel else None
            try:
                if waiter:
                    done, _ = await asyncio.wait({waiter}, timeout=min(delay, req.timeout))
                    if waiter in done:
                        return AgentResponse(
                            harness_result(ResultStatus.INTERRUPTED, "invocation cancelled")
                        )
                else:
                    await asyncio.sleep(min(delay, req.timeout))
            finally:
                if waiter:
                    waiter.cancel()
            if delay > req.timeout:
                return AgentResponse(
                    harness_result(ResultStatus.TIMEOUT, f"invocation exceeded {req.timeout}s")
                )
        deny = entry.pop("deny", None)
        if deny:  # simulate a provider whose permissions denied these actions
            from projectos.adapters.providers import denial_result

            return AgentResponse(denial_result("mock", list(deny), ", ".join(deny)))
        writes = entry.pop("write_files", None) or {}
        written: list[str] = []
        if writes and req.access == "write":
            for rel, content in writes.items():
                target = safe_join(req.cwd, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(content), encoding="utf-8")
                written.append(rel)
            for rel in entry.pop("delete_files", None) or []:
                safe_join(req.cwd, rel).unlink(missing_ok=True)
                written.append(rel)
        raw = entry.pop("raw", None)
        entry.setdefault("schema_version", 1)
        entry.setdefault("summary", f"Mock {req.role} result.")
        if written:
            entry.setdefault("modified_files", written)
        text = raw if raw is not None else json.dumps(entry)
        out = req.run_dir / f"{req.invocation_key}.stdout.log"
        out.write_text(text, encoding="utf-8")
        result = parse_or_invalid(text)
        return AgentResponse(
            result, 0, session_id=f"mock-{req.invocation_key}", raw_stdout=text, stdout_path=out
        )
