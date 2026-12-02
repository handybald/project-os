"""`pos backlog generate|apply`: evidence-checked, deduplicated, dependency-ordered backlog."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from projectos.core.task_manager import TaskManager
from projectos.exceptions import ValidationError
from projectos.models.task import TaskStatus
from projectos.services import backlog_service as bs
from tests.conftest import Ctx


def task(key: str, title: str, **over: Any) -> dict[str, Any]:
    return {
        "key": key,
        "title": title,
        "type": "bug",
        "category": "bug",
        "confidence": "confirmed",
        "priority": "high",
        "risk": "low",
        "objective": f"Fix: {title}.",
        "acceptance_criteria": ["pytest passes"],
        "evidence": ["app.py:1 — prints instead of logging"],
        **over,
    }


PROPOSAL = {
    "tasks": [
        task(
            "T2",
            "Add a test command Project OS can run",
            type="chore",
            category="tech_debt",
            priority="critical",
            depends_on=[],
        ),
        task("T1", "Replace print with logging in app.py", depends_on=["T2", "T9"]),
        task("T3", "Add dark mode", confidence="speculative", category="improvement"),
        task("T4", "Fix crash in scheduler", evidence=["src/missing.py:3 — crash"]),
        task("T5", "Replace print with logging in app.py!"),  # duplicate of T1
        task(
            "T6",
            "Document the existing setup",
            type="docs",
            category="incomplete",
            evidence=["README.md — only a title"],
        ),
    ],
    "ideas": [{"title": "Schedule posts by audience time zone", "rationale": "maybe"}],
    "product_decisions": [
        {
            "question": "Which platforms besides Instagram?",
            "options": ["None", "TikTok"],
            "blocks": ["T1"],
        }
    ],
    "recommended_first": "T2",
    "recommendation_reason": "makes every later task verifiable",
}


def scenario(ctx: Ctx, proposal: dict[str, Any] | str) -> None:
    details = (
        proposal if isinstance(proposal, str) else "```json\n" + json.dumps(proposal) + "\n```"
    )
    ctx.scenario({"backlog": [{"status": "success", "summary": "backlog", "details": details}]})


def test_generate_validates_and_apply_creates_backlog_tasks(ctx: Ctx) -> None:
    TaskManager(ctx.project).create(title="Document the existing setup", acceptance_criteria=["x"])
    scenario(ctx, PROPOSAL)
    proposal, path = asyncio.run(bs.generate(ctx.app, "demo"))
    assert [t.key for t in proposal.tasks] == ["T2", "T1"]  # dependency order
    notes = "\n".join(proposal.notes)
    assert "T3: speculative → idea" in notes
    assert "T4: no evidence file" in notes
    assert "T5: duplicate" in notes and "T6: duplicate" in notes
    assert "dropped dependencies on T9" in notes
    assert {i.title for i in proposal.ideas} >= {"Add dark mode", "Fix crash in scheduler"}
    # Nothing is created before apply.
    assert len(TaskManager(ctx.project).all()) == 1

    out = bs.apply(ctx.app, path, actor="owner")
    tm = TaskManager(ctx.project)
    t2, t1 = (tm.load(out["created"][k]) for k in ("T2", "T1"))
    assert t2.meta.status == TaskStatus.BACKLOG and t1.meta.status == TaskStatus.BACKLOG
    assert t2.meta.priority == "critical" and t2.meta.type == "chore"
    assert t1.meta.dependencies == [t2.meta.id]
    assert (
        "app.py:1" in t1.sections["Context"]
        and "pytest passes" in t1.sections["Acceptance Criteria"]
    )
    assert "Which platforms besides Instagram?" in t1.sections["Context"]
    report = (ctx.project.mgmt / out["report"]).read_text()
    assert "Which platforms besides Instagram?" in report
    assert f"Recommended first:** {t2.meta.id}" in report
    assert "Schedule posts by audience time zone" in report
    # Applying twice is refused; a new proposal deduplicates against the created tasks.
    with pytest.raises(ValidationError, match="already applied"):
        bs.apply(ctx.app, path, actor="owner")
    again = bs.validate(ctx.project, bs.Proposal.model_validate(PROPOSAL))
    assert again.tasks == []


def test_invalid_proposal_is_rejected(ctx: Ctx) -> None:
    scenario(ctx, "Here are some ideas: fix things.")
    with pytest.raises(ValidationError, match="not valid JSON"):
        asyncio.run(bs.generate(ctx.app, "demo"))


def test_dependency_cycle_is_broken(ctx: Ctx) -> None:
    p = bs.Proposal.model_validate(
        {
            "tasks": [
                task("A", "First distinct task here", depends_on=["B"]),
                task("B", "Second unrelated change", depends_on=["A"]),
            ]
        }
    )
    v = bs.validate(ctx.project, p)
    assert any("cycle" in n for n in v.notes)
    keys = [t.key for t in v.tasks]
    for t in v.tasks:
        assert all(keys.index(d) < keys.index(t.key) for d in t.depends_on)


def test_dotfile_evidence_counts_and_questions_become_answerable_decisions(ctx: Ctx) -> None:
    from projectos.core.orchestrator import Orchestrator

    (ctx.repo / ".gitignore").write_text("lib/\n")
    p = {
        "tasks": [
            task("A", "Anchor the lib ignore pattern", evidence=[".gitignore:1 — unanchored lib/"]),
            task(
                "B",
                "Fill the project overview document",
                type="docs",
                evidence=[".projectos/management/Overview.md:1-5 — placeholder"],
            ),
        ],
        "product_decisions": [
            {
                "question": "Which overview audience?",
                "options": ["Owners", "Agents"],
                "blocks": ["B"],
            }
        ],
    }
    scenario(ctx, p)
    proposal, path = asyncio.run(bs.generate(ctx.app, "demo"))
    assert [t.key for t in proposal.tasks] == ["A", "B"]  # dot-paths are real evidence
    out = bs.apply(ctx.app, path, actor="owner")
    ((did, blocked),) = out["decisions"].items()
    assert blocked == [out["created"]["B"]]
    orch = Orchestrator(ctx.app)
    d = orch.decisions.get(did)
    assert [o.id for o in d.options] == ["A", "B", "other"] and d.scope.startswith("backlog:")
    orch.resolve_decision(did, "other", actor="owner", note="Both, owners first")
    t = TaskManager(ctx.project).load(blocked[0])
    assert "Which overview audience? → **Both, owners first**" in t.sections["Requirements"]
    assert f"(answered in {did})" in t.sections["Context"]
    # Asking again for the same proposal creates nothing new.
    assert bs.decisions_for(ctx.app, path) == {}
