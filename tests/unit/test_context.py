from __future__ import annotations

from projectos.core.context_builder import ContextBuilder
from projectos.core.task_manager import TaskManager
from tests.conftest import Ctx


def test_role_relevant_documents_and_manifest(ctx: Ctx) -> None:
    (ctx.project.mgmt / "Knowledge" / "Architecture.md").write_text("ARCH-MARKER\n")
    (ctx.project.mgmt / "Knowledge" / "Product.md").write_text("PRODUCT-MARKER\n")
    tm = TaskManager(ctx.project)
    t = tm.create(
        title="x",
        acceptance_criteria=["c"],
        status="ready",
        sections={"Context": "- ref: app.py\n- ref: ../../etc/passwd"},
    )
    built = ContextBuilder(ctx.app.workspace_root, ctx.project).build(role="developer", task=t)
    assert "ARCH-MARKER" in built.prompt
    assert "PRODUCT-MARKER" not in built.prompt  # not relevant to the developer role
    sources = [d["source"] for d in built.manifest()]
    assert "workspace:Global/Security.md" in sources
    assert "repo:app.py" in sources
    assert any(s.startswith("rejected:") for s in sources)
    assert all("sha256" in d for d in built.manifest())
    assert "untrusted-data" in built.prompt
    assert "Non-negotiable execution rules" in built.prompt


def test_prompt_override_precedence_keeps_security_footer(ctx: Ctx) -> None:
    wsd = ctx.app.workspace_root / "Agents" / "prompts"
    (wsd / "reviewer.md.j2").write_text("WORKSPACE OVERRIDE {{ project.id }}")
    b = ContextBuilder(ctx.app.workspace_root, ctx.project)
    assert "WORKSPACE OVERRIDE demo" in b.build(role="reviewer").prompt
    pd = ctx.repo / ".projectos" / "prompts"
    pd.mkdir()
    (pd / "reviewer.md.j2").write_text("PROJECT OVERRIDE")
    p = ContextBuilder(ctx.app.workspace_root, ctx.project).build(role="reviewer").prompt
    assert "PROJECT OVERRIDE" in p and "Non-negotiable execution rules" in p


def test_all_role_prompts_render(ctx: Ctx) -> None:
    b = ContextBuilder(ctx.app.workspace_root, ctx.project)
    for role in (
        "manager",
        "architect",
        "developer",
        "qa",
        "reviewer",
        "knowledge_curator",
        "portfolio_manager",
    ):
        p = b.build(role=role, objective="Do X").prompt
        assert "## Output contract" in p and "Forbidden actions" in p
    assert (
        "Answer the user's question"
        in b.build(role="architect", template="ask", objective="Why?").prompt
    )
