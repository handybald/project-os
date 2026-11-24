"""Decision requests (pending, runtime) and durable decision records (Markdown ADRs)."""

from __future__ import annotations

import re
from datetime import timedelta

from projectos.exceptions import ConflictError, ValidationError
from projectos.models.decision import DecisionOption, DecisionRequest, DecisionStatus
from projectos.security import safe_join
from projectos.services.workspace_service import ProjectHandle
from projectos.storage.markdown import atomic_write, join_frontmatter
from projectos.storage.sqlite import Store, now

_SLUG = re.compile(r"[^a-z0-9]+")


class DecisionManager:
    def __init__(self, store: Store) -> None:
        self.store = store

    def create(
        self,
        *,
        project: str,
        question: str,
        options: list[DecisionOption],
        kind: str = "decision",
        context: str = "",
        task_id: str | None = None,
        run_id: str | None = None,
        recommendation: str | None = None,
        risk: str = "medium",
        scope: str = "",
        ttl_hours: int | None = 72,
        record_as_adr: bool = False,
        approval_requirements: str = "Any authorized user",
    ) -> DecisionRequest:
        did = self.store.next_id("decision", "DEC", width=3)
        created = now()
        req = DecisionRequest(
            id=did,
            project=project,
            kind=kind,  # type: ignore[arg-type]
            task_id=task_id,
            run_id=run_id,
            question=question,
            context=context,
            options=options,
            recommendation=recommendation,
            risk=risk,  # type: ignore[arg-type]
            scope=scope,
            created_at=created,
            expires_at=created + timedelta(hours=ttl_hours) if ttl_hours else None,
            record_as_adr=record_as_adr,
            approval_requirements=approval_requirements,
        )
        self.store.save_decision(req)
        return req

    def get(self, decision_id: str) -> DecisionRequest:
        return self.store.get_decision(decision_id)

    def pending(self, project: str | None = None) -> list[DecisionRequest]:
        out = []
        for d in self.store.list_decisions(status="pending", project=project):
            if d.expires_at and d.expires_at < now():
                self._expire(d)
                continue
            out.append(d)
        return out

    def _expire(self, d: DecisionRequest) -> None:
        expired = d.model_copy(update={"status": DecisionStatus.EXPIRED, "version": d.version + 1})
        try:
            self.store.resolve_decision(expired, d.version)
        except ConflictError:
            pass

    def resolve(
        self,
        decision_id: str,
        option_id: str,
        *,
        actor: str,
        note: str | None = None,
        expected_version: int | None = None,
        scope: str | None = None,
    ) -> DecisionRequest:
        """Validate and atomically resolve. Raises on expired/resolved/mismatched requests."""
        d = self.get(decision_id)
        if d.status != DecisionStatus.PENDING:
            raise ConflictError(f"{decision_id} is already {d.status.value}")
        if d.expires_at and d.expires_at < now():
            self._expire(d)
            raise ConflictError(f"{decision_id} has expired")
        if expected_version is not None and expected_version != d.version:
            raise ConflictError(f"{decision_id} version mismatch (stale request)")
        if scope is not None and scope != d.scope:
            raise ValidationError(f"{decision_id} does not belong to scope {scope}")
        if d.option(option_id) is None:
            raise ValidationError(
                f"{decision_id} has no option {option_id!r}; valid: "
                f"{', '.join(o.id for o in d.options)}"
            )
        resolved = d.model_copy(
            update={
                "status": DecisionStatus.RESOLVED,
                "version": d.version + 1,
                "resolved_at": now(),
                "resolved_option": option_id,
                "resolved_by": actor,
                "resolution_note": note,
            }
        )
        self.store.resolve_decision(resolved, d.version)
        return resolved

    def cancel_for_run(self, run_id: str) -> None:
        for d in self.store.list_decisions(status="pending"):
            if d.run_id == run_id:
                c = d.model_copy(
                    update={"status": DecisionStatus.CANCELLED, "version": d.version + 1}
                )
                try:
                    self.store.resolve_decision(c, d.version)
                except ConflictError:
                    pass

    def write_record(self, project: ProjectHandle, d: DecisionRequest) -> str:
        """Create the durable record for a resolved decision in the project repository."""
        if d.status != DecisionStatus.RESOLVED or not d.resolved_option:
            raise ValidationError("only resolved decisions can be recorded")
        chosen = d.option(d.resolved_option)
        assert chosen is not None
        slug = _SLUG.sub("-", d.question.lower()).strip("-")[:50] or "decision"
        rel = f"{d.id}-{slug}.md"
        meta = {
            "id": d.id,
            "type": "adr" if d.record_as_adr else "decision",
            "status": "accepted",
            "project": d.project,
            "task": d.task_id,
            "run": d.run_id,
            "decided_at": d.resolved_at.isoformat() if d.resolved_at else None,
            "decided_by": d.resolved_by,
            "supersedes": None,
            "superseded_by": None,
        }
        options = "\n".join(
            f"- **{o.id}: {o.label}**"
            + (f" — consequences: {o.consequences}" if o.consequences else "")
            + (f"; trade-offs: {o.tradeoffs}" if o.tradeoffs else "")
            for o in d.options
        )
        body = (
            f"# {d.id}: {d.question}\n\n## Context\n\n{d.context or '_none recorded_'}\n\n"
            f"## Options\n\n{options}\n\n## Recommendation\n\n"
            f"{d.recommendation or '_none_'}\n\n## Decision\n\n"
            f"**{chosen.id}: {chosen.label}**\n\n{d.resolution_note or ''}\n\n"
            f"## Consequences\n\n{chosen.consequences or '_not stated_'}\n"
        )
        atomic_write(safe_join(project.decisions_dir, rel), join_frontmatter(meta, body))
        return rel
