"""In-process typed event bus with durable recording and a notification outbox.

Agents never publish here directly; only the orchestration engine and services do.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from projectos.config import WorkspaceConfig
from projectos.models.event import Event
from projectos.storage.sqlite import Store

log = logging.getLogger(__name__)

NOTIFICATION_KEYS = {
    "decision.required": "decision_required",
    "approval.required": "approval_required",
    "run.completed": "run_completed",
    "run.failed": "run_failed",
    "run.blocked": "run_failed",
    "run.interrupted": "run_failed",
    "authentication.required": "authentication_required",
    "agent.started": "agent_started",
    "test.failed": "test_failed",
    "autopilot.started": "autopilot",
}

Subscriber = Callable[[Event], None]


class EventBus:
    def __init__(self, store: Store, workspace: WorkspaceConfig | None = None) -> None:
        self.store = store
        self.workspace = workspace
        self._subs: list[tuple[str, Subscriber]] = []

    def subscribe(self, prefix: str, fn: Subscriber) -> None:
        self._subs.append((prefix, fn))

    def channels_for(self, event: Event) -> list[str]:
        ws = self.workspace
        if ws is None or not ws.telegram.enabled:
            return []
        key = NOTIFICATION_KEYS.get(event.type)
        if key and getattr(ws.telegram.notifications, key, False):
            return ["telegram"]
        return []

    def publish(self, event: Event) -> None:
        self.store.record_event(event, self.channels_for(event))
        for prefix, fn in list(self._subs):
            if event.type.startswith(prefix):
                try:
                    fn(event)
                except Exception:  # a broken subscriber must not break the workflow
                    log.exception("event subscriber failed for %s", event.type)
