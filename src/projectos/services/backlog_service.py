"""Initial backlog from onboarding results (`pos backlog generate|apply`).

The Manager proposes (read-only); Project OS decides what becomes a task:

- only `confirmed` items whose evidence names at least one file that exists become tasks;
  everything else is kept as an idea, never silently dropped;
- duplicates (of existing tasks or within the proposal) are removed by title similarity;
- dependencies are mapped to the new task ids in dependency order (unknown keys and cycles are
  dropped with a warning);
- tasks are created in the backlog (never ready, never run); product questions and ideas go to
  a report for the owner, not into tasks.
"""

from __future__ import annotations

import difflib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from projectos.core.task_manager import TaskManager
from projectos.exceptions import ProjectOSError
from projectos.exceptions import ValidationError as POSValidationError
from projectos.integrations import obsidian
from projectos.models.task import TaskStatus
from projectos.security import redact
from projectos.services.workspace_service import App, ProjectHandle
from projectos.storage.markdown import atomic_write

MAX_TASKS = 20
SIMILAR = 0.82
TYPE_FOR_CATEGORY = {"security": "bug", "tech_debt": "refactor"}


class ProposedTask(BaseModel):
    key: str = Field(min_length=1, max_length=20)
    title: str = Field(min_length=3, max_length=200)
    type: Literal["feature", "bug", "refactor", "docs", "research", "chore"] = "feature"
    category: Literal["bug", "incomplete", "tech_debt", "security", "improvement"]
    confidence: Literal["confirmed", "speculative"] = "speculative"
    priority: Literal["low", "medium", "high", "critical"] = "medium"
    risk: Literal["low", "medium", "high"] = "medium"
    objective: str = Field(min_length=10)
    context: str = ""
    scope: str = ""
    out_of_scope: str = ""
    acceptance_criteria: list[str] = Field(min_length=1, max_length=10)
    evidence: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def _one_line(cls, v: str) -> str:
        return " ".join(v.split())


class Idea(BaseModel):
    title: str
    rationale: str = ""
    evidence: list[str] = Field(default_factory=list)


class ProductDecision(BaseModel):
    question: str
    context: str = ""
    options: list[str] = Field(default_factory=list)
    blocks: list[str] = Field(default_factory=list)


class Proposal(BaseModel):
    tasks: list[ProposedTask] = Field(default_factory=list)
    ideas: list[Idea] = Field(default_factory=list)
    product_decisions: list[ProductDecision] = Field(default_factory=list)
    recommended_first: str | None = None
    recommendation_reason: str = ""
    # Filled by Project OS validation:
    notes: list[str] = Field(default_factory=list)


_JSON = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)


def parse(details: str) -> Proposal:
    m = _JSON.search(details)
    raw = m.group(1) if m else details.strip()
    try:
        return Proposal.model_validate(json.loads(raw))
    except (ValueError, ValidationError) as exc:
        raise POSValidationError(
            f"backlog proposal is not valid JSON of the expected shape: {exc}"
        ) from exc


def _norm(title: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", title.lower()).strip()


def _similar(a: str, b: str) -> bool:
    return difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio() >= SIMILAR


def _evidence_exists(root: Path, evidence: list[str]) -> bool:
    for item in evidence:
        token = (item.strip().split() or [""])[0].strip("`'\"(),")
        path = token.split(":", 1)[0]
        while path.startswith("./"):
            path = path[2:]
        if path and ".." not in path.split("/") and (root / path).exists():
            return True
    return False


def validate(proj: ProjectHandle, proposal: Proposal) -> Proposal:
    """Apply Project OS's rules (see module docstring) to a raw proposal."""
    existing = [t.meta.title for t in TaskManager(proj).all()]
    kept: list[ProposedTask] = []
    ideas = list(proposal.ideas)
    notes: list[str] = []
    for t in proposal.tasks:
        if t.confidence != "confirmed":
            ideas.append(Idea(title=t.title, rationale=t.objective, evidence=t.evidence))
            notes.append(f"{t.key}: speculative → idea")
            continue
        if not _evidence_exists(proj.root, t.evidence):
            ideas.append(Idea(title=t.title, rationale=t.objective, evidence=t.evidence))
            notes.append(f"{t.key}: no evidence file found in the repository → idea")
            continue
        dup = next((e for e in existing if _similar(e, t.title)), None) or next(
            (k.title for k in kept if _similar(k.title, t.title)), None
        )
        if dup:
            notes.append(f"{t.key}: duplicate of {dup!r} → skipped")
            continue
        if t.category in TYPE_FOR_CATEGORY and t.type == "feature":
            t.type = TYPE_FOR_CATEGORY[t.category]  # type: ignore[assignment]
        kept.append(t)
    if len(kept) > MAX_TASKS:
        order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        kept.sort(key=lambda t: order[t.priority])
        for t in kept[MAX_TASKS:]:
            notes.append(f"{t.key}: over the {MAX_TASKS}-task limit → idea")
            ideas.append(Idea(title=t.title, rationale=t.objective, evidence=t.evidence))
        kept = kept[:MAX_TASKS]
    keys = {t.key for t in kept}
    for t in kept:
        unknown = [d for d in t.depends_on if d not in keys]
        if unknown:
            notes.append(f"{t.key}: dropped dependencies on {', '.join(unknown)} (not created)")
        t.depends_on = [d for d in t.depends_on if d in keys and d != t.key]
    ordered = _topological(kept, notes)
    first = proposal.recommended_first if proposal.recommended_first in keys else None
    if proposal.recommended_first and not first:
        notes.append(f"recommended first task {proposal.recommended_first} is not being created")
    return proposal.model_copy(
        update={"tasks": ordered, "ideas": ideas, "recommended_first": first, "notes": notes}
    )


def _topological(tasks: list[ProposedTask], notes: list[str]) -> list[ProposedTask]:
    by_key = {t.key: t for t in tasks}
    done: list[ProposedTask] = []
    placed: set[str] = set()
    visiting: set[str] = set()

    def visit(t: ProposedTask) -> None:
        if t.key in placed:
            return
        visiting.add(t.key)
        for d in list(t.depends_on):
            if d in visiting:
                t.depends_on.remove(d)
                notes.append(f"{t.key}: dependency cycle via {d} → dependency dropped")
                continue
            visit(by_key[d])
        visiting.discard(t.key)
        placed.add(t.key)
        done.append(t)

    for t in tasks:
        visit(t)
    return done


def proposals_dir(app: App) -> Path:
    d = app.paths.runs_dir / "backlog"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save(app: App, project: str, proposal: Proposal, meta: dict[str, Any]) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = proposals_dir(app) / f"{project}-{stamp}.json"
    path.write_text(
        json.dumps({"project": project, "meta": meta, **proposal.model_dump()}, indent=2),
        encoding="utf-8",
    )
    return path


def latest(app: App, project: str) -> Path | None:
    files = sorted(proposals_dir(app).glob(f"{project}-*.json"))
    return files[-1] if files else None


def load(path: Path) -> tuple[str, Proposal, dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["project"], Proposal.model_validate(data), data.get("meta", {})


async def generate(app: App, project: str, guidance: str = "") -> tuple[Proposal, Path]:
    """Ask the Manager (read-only) for a proposal, validate it, and save it for `apply`."""
    from projectos.core.orchestrator import Orchestrator

    proj = app.project(project)
    report = proj.mgmt / "Reports" / "Onboarding-Report.md"
    existing = [
        f"{t.meta.id} [{t.meta.status.value}] {t.meta.title}" for t in TaskManager(proj).all()
    ]
    result = await Orchestrator(app).ask(
        project,
        "manager",
        guidance or "Use the onboarding results and repository evidence.",
        template="backlog",
        extra={
            "onboarding_report": report.read_text(encoding="utf-8")[:20_000]
            if report.is_file()
            else "",
            "existing_tasks": existing,
        },
    )
    if result.status.value != "success":
        raise POSValidationError(f"backlog generation: {result.status.value}: {result.summary}")
    raw = parse(result.details)
    proposal = validate(proj, raw)
    path = save(
        app,
        project,
        proposal,
        {"summary": result.summary, "generated_at": _now(), "raw": raw.model_dump()},
    )
    return proposal, path


def apply(app: App, path: Path, *, actor: str) -> dict[str, Any]:
    """Create the proposal's tasks in the backlog, write the report, refresh dashboards."""
    project, proposal, meta = load(path)
    if meta.get("applied_at"):
        raise POSValidationError(f"{path.name} was already applied at {meta['applied_at']}")
    proj = app.project(project)
    if meta.get("raw"):  # validate the Manager's original proposal again (rules may improve)
        proposal = Proposal.model_validate(meta["raw"])
    proposal = validate(proj, proposal)  # again: tasks may have been created since
    tm = TaskManager(proj)
    ids: dict[str, str] = {}
    for t in proposal.tasks:
        evidence = "\n".join(f"- {redact(e)}" for e in t.evidence)
        blockers = [d.question for d in proposal.product_decisions if t.key in d.blocks]
        if blockers:
            evidence += "\n\nOpen product decision(s) to settle before implementation:\n" + (
                "\n".join(f"- {q}" for q in blockers)
            )
        task = tm.create(
            title=t.title,
            objective=t.objective,
            task_type=t.type,
            priority=t.priority,
            risk=t.risk,
            status=TaskStatus.BACKLOG.value,
            acceptance_criteria=t.acceptance_criteria,
            dependencies=[ids[d] for d in t.depends_on],
            sections={
                "Context": (
                    f"{t.context}\n\nCategory: {t.category} (confirmed)\n\n"
                    f"Evidence:\n{evidence}\n\n"
                    f"_Source: `pos backlog` proposal {path.name}._"
                ).strip(),
                "Scope": t.scope,
                "Out of Scope": t.out_of_scope,
            },
        )
        ids[t.key] = task.meta.id
    decisions = open_decisions(app, project, proposal, ids)
    meta["decisions"] = decisions
    report = _report(proj, proposal, ids, path.name)
    atomic_write(proj.mgmt / "Reports" / f"Backlog-{_now()[:10]}.md", report)
    meta["applied_at"] = _now()
    meta["created"] = ids
    data = json.loads(path.read_text(encoding="utf-8"))
    data["meta"] = meta
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    app.store.audit(
        actor=actor,
        channel="cli",
        action="backlog.apply",
        target=project,
        allowed=True,
        detail={"proposal": path.name, "created": ids},
    )
    synced = obsidian.sync(app)
    return {
        "created": ids,
        "decisions": decisions,
        "report": f"Reports/Backlog-{_now()[:10]}.md",
        "synced": synced,
        "proposal": proposal,
    }


def _report(proj: ProjectHandle, p: Proposal, ids: dict[str, str], source: str) -> str:
    def ref(key: str) -> str:
        return ids.get(key, key)

    lines = [
        "---",
        "type: backlog-report",
        f"project: {proj.id}",
        f"generated_at: {_now()}",
        f"source: {source}",
        "---",
        "",
        f"# Initial backlog — {proj.config.project.name}",
        "",
        "## Tasks created (backlog)",
        "",
        "| Task | Priority | Risk | Category | Depends on | Title |",
        "|---|---|---|---|---|---|",
    ]
    for t in p.tasks:
        deps = ", ".join(ref(d) for d in t.depends_on) or "—"
        lines.append(
            f"| {ref(t.key)} | {t.priority} | {t.risk} | {t.category} | {deps} | {t.title} |"
        )
    if p.recommended_first:
        lines += [
            "",
            f"**Recommended first:** {ref(p.recommended_first)} — {p.recommendation_reason}",
        ]
    lines += ["", "## Open product decisions (owner)", ""]
    for d in p.product_decisions:
        blocks = ", ".join(ref(b) for b in d.blocks)
        lines.append(f"- **{d.question}**" + (f" (blocks {blocks})" if blocks else ""))
        if d.context:
            lines.append(f"  {d.context}")
        for o in d.options:
            lines.append(f"  - {o}")
    if not p.product_decisions:
        lines.append("- none")
    lines += ["", "## Ideas (not confirmed; not tasks)", ""]
    for i in p.ideas:
        ev = f" — evidence: {'; '.join(i.evidence)}" if i.evidence else ""
        lines.append(f"- {i.title}: {i.rationale}{ev}")
    if not p.ideas:
        lines.append("- none")
    if p.notes:
        lines += ["", "## Validation notes", ""] + [f"- {n}" for n in p.notes]
    return redact("\n".join(lines) + "\n")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ------------------------------------------------------------ product decisions

LETTERS = "ABCDEFGH"


def open_decisions(
    app: App, project: str, proposal: Proposal, ids: dict[str, str]
) -> dict[str, list[str]]:
    """Create a pending decision per open product question (skipping ones that already
    exist). Answering it (CLI `pos decide`, Telegram) writes the answer into the blocked
    tasks' Requirements. Returns {decision id: [blocked task ids]}."""
    from projectos.core.decision_manager import DecisionManager
    from projectos.models.decision import DecisionOption

    dm = DecisionManager(app.store)
    asked = {d.question for d in app.store.list_decisions(status=None, project=project)}
    out: dict[str, list[str]] = {}
    for q in proposal.product_decisions:
        if q.question in asked:
            continue
        tasks = [
            ids.get(k, k) for k in q.blocks if ids.get(k, k).startswith(proj_prefix(app, project))
        ]
        options = [
            DecisionOption(id=LETTERS[i], label=o[:300]) for i, o in enumerate(q.options[:7])
        ]
        options.append(DecisionOption(id="other", label="Other: give your answer with --note"))
        d = dm.create(
            project=project,
            question=q.question,
            context=(q.context + ("\n\nBlocks: " + ", ".join(tasks) if tasks else "")).strip(),
            options=options,
            task_id=tasks[0] if tasks else None,
            risk="low",
            scope="backlog:" + ",".join(tasks),
            ttl_hours=24 * 60,
        )
        out[d.id] = tasks
    return out


def proj_prefix(app: App, project: str) -> str:
    return app.project(project).config.project.task_prefix + "-"


def record_answer(app: App, decision: Any) -> list[str]:
    """Write a resolved backlog product decision into the tasks it blocks."""
    tasks = [t for t in decision.scope.removeprefix("backlog:").split(",") if t]
    opt = decision.option(decision.resolved_option or "")
    answer = opt.label if opt and opt.id != "other" else ""
    if decision.resolution_note:
        answer = f"{answer} — {decision.resolution_note}" if answer else decision.resolution_note
    proj = app.project(decision.project)
    tm = TaskManager(proj)
    updated = []
    for tid in tasks:
        try:
            task = tm.load(tid)
        except ProjectOSError:  # a task removed since; nothing to update
            continue
        line = f"- {decision.question} → **{answer or decision.resolved_option}** ({decision.id})"
        req = task.sections.get("Requirements", "").rstrip()
        task.sections["Requirements"] = f"{req}\n{line}".strip()
        ctx = task.sections.get("Context", "")
        task.sections["Context"] = ctx.replace(
            f"- {decision.question}", f"- (answered in {decision.id}) {decision.question}"
        )
        tm.save(task)
        updated.append(tid)
    return updated


def decisions_for(app: App, path: Path) -> dict[str, list[str]]:
    """Create decisions for an already-applied proposal's open product questions."""
    project, proposal, meta = load(path)
    if not meta.get("applied_at"):
        raise POSValidationError(f"{path.name} is not applied yet; `pos backlog apply` asks them")
    if meta.get("raw"):
        proposal = Proposal.model_validate(meta["raw"]).model_copy(
            update={"product_decisions": proposal.product_decisions}
        )
    out = open_decisions(app, project, proposal, meta.get("created", {}))
    meta["decisions"] = {**meta.get("decisions", {}), **out}
    data = json.loads(path.read_text(encoding="utf-8"))
    data["meta"] = meta
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    obsidian.sync(app)
    return out
