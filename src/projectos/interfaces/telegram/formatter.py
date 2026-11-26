"""Concise, non-sensitive message formatting (no source code or raw logs)."""

from __future__ import annotations

from dataclasses import dataclass, field

from projectos.models.decision import DecisionRequest
from projectos.models.event import Event
from projectos.security import redact

MAX_LEN = 3500


@dataclass
class Reply:
    text: str
    buttons: list[list[tuple[str, str]]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.text = redact(self.text)
        if len(self.text) > MAX_LEN:
            self.text = self.text[: MAX_LEN - 20] + "\n…(truncated)"
        for row in self.buttons:
            for _label, data in row:
                if len(data.encode()) > 64:
                    raise ValueError("callback data exceeds Telegram's 64-byte limit")


def decision_reply(d: DecisionRequest, buttons: bool = True, revise: bool = False) -> Reply:
    """`revise`: offer a Revise button on integration approvals (needs remote execution)."""
    reply = _decision_reply(d, buttons)
    if d.kind == "approval" and d.run_id:
        if revise:
            reply.buttons.append([("✏️ Revise (request changes)", f"rev:{d.run_id}")])
        else:
            reply.text += f'\nRequest changes locally: pos revise {d.run_id} "<feedback>"'
    return reply


def _decision_reply(d: DecisionRequest, buttons: bool = True) -> Reply:
    lines = [
        f"🔶 {'Approval' if d.kind == 'approval' else 'Decision'} required — {d.id}",
        f"Project: {d.project}"
        + (f" · Task: {d.task_id}" if d.task_id else "")
        + (f" · Run: {d.run_id}" if d.run_id else ""),
        "",
        d.question,
    ]
    if d.context:
        lines += ["", d.context[:1200]]
    lines.append("")
    for o in d.options:
        line = f"• {o.id}: {o.label}"
        if o.consequences:
            line += f" — {o.consequences[:200]}"
        if o.tradeoffs:
            line += f" (trade-offs: {o.tradeoffs[:150]})"
        lines.append(line)
    if d.recommendation:
        lines += ["", f"Recommendation: {d.recommendation[:300]}"]
    if not buttons:
        ids = "|".join(o.id for o in d.options)
        lines += [
            "",
            f"Remote approval is disabled. Resolve locally: pos decide {d.id} --option <{ids}>",
        ]
        return Reply("\n".join(lines))
    rows = [[(f"{o.id}: {o.label[:28]}", f"dec:{d.id}:{o.id}:{d.version}")] for o in d.options]
    return Reply("\n".join(lines), rows)


def event_text(e: Event) -> str:
    icon = {
        "run.completed": "✅",
        "run.failed": "❌",
        "run.blocked": "⛔",
        "run.interrupted": "⚠️",
        "approval.required": "🔶",
        "decision.required": "🔶",
        "authentication.required": "🔑",
        "test.failed": "🧪",
        "agent.started": "🤖",
    }.get(e.type, "ℹ️")
    ids = " · ".join(x for x in (e.project, e.task_id, e.run_id) if x)
    return f"{icon} {e.type} — {ids}\n{e.message}"
