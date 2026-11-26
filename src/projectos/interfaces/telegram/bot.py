"""Telegram long-polling service hosted by the daemon.

The transport is injectable: production uses python-telegram-bot (optional extra
`projectos[telegram]`); tests use an in-memory transport. Only one poller per bot token is
allowed on a host (file lock), and Telegram itself rejects concurrent getUpdates callers.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from projectos.core.decision_manager import DecisionManager
from projectos.core.orchestrator import Orchestrator
from projectos.exceptions import ConfigError, ProjectOSError
from projectos.integrations.secrets import get_secret
from projectos.interfaces.telegram.auth import Identity
from projectos.interfaces.telegram.formatter import Reply, decision_reply, event_text
from projectos.interfaces.telegram.handlers import TelegramCore
from projectos.services.workspace_service import App

log = logging.getLogger("projectos.telegram")
TOKEN_ACCOUNT = "telegram-bot-token"
TOKEN_ENV = "POS_TELEGRAM_TOKEN"

MessageCb = Callable[[int, Identity, str], Awaitable[list[Reply]]]


class Transport(Protocol):
    async def start(self, on_message: MessageCb, on_callback: MessageCb) -> None: ...
    async def stop(self) -> None: ...
    async def send(self, chat_id: int, reply: Reply) -> None: ...


def load_token(app: App) -> str:
    tg = app.workspace.telegram
    token = get_secret(TOKEN_ACCOUNT, tg.token_source, TOKEN_ENV)
    if not token:
        where = (
            "the OS keychain (run `pos telegram configure`)"
            if tg.token_source == "keychain"
            else f"the {TOKEN_ENV} environment variable"
        )
        raise ConfigError(f"telegram bot token not found in {where}")
    return token


class PTBTransport:
    """python-telegram-bot based long polling."""

    def __init__(self, token: str) -> None:
        try:
            from telegram.ext import Application
        except ImportError as exc:
            raise ConfigError(
                "python-telegram-bot is not installed; install `projectos[telegram]`"
            ) from exc
        self._app = Application.builder().token(token).build()

    async def start(self, on_message: MessageCb, on_callback: MessageCb) -> None:
        from telegram import Update
        from telegram.ext import CallbackQueryHandler, ContextTypes, MessageHandler, filters

        async def msg(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
            m = update.effective_message
            chat = update.effective_chat
            if m is None or chat is None or not m.text:
                return
            ident = Identity(
                update.effective_user.id if update.effective_user else None, chat.id, chat.type
            )
            for r in await on_message(update.update_id, ident, m.text):
                await self.send(chat.id, r)

        async def cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
            q = update.callback_query
            chat = update.effective_chat
            if q is None or chat is None:
                return
            with contextlib.suppress(Exception):
                await q.answer()
            ident = Identity(q.from_user.id if q.from_user else None, chat.id, chat.type)
            for r in await on_callback(update.update_id, ident, q.data or ""):
                await self.send(chat.id, r)

        self._app.add_handler(MessageHandler(filters.TEXT, msg))
        self._app.add_handler(CallbackQueryHandler(cb))
        await self._app.initialize()
        await self._app.start()
        assert self._app.updater is not None
        await self._app.updater.start_polling(allowed_updates=["message", "callback_query"])

    async def stop(self) -> None:
        if self._app.updater is not None:
            with contextlib.suppress(Exception):
                await self._app.updater.stop()
        await self._app.stop()
        await self._app.shutdown()

    async def send(self, chat_id: int, reply: Reply) -> None:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        markup = (
            InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(label, callback_data=data) for label, data in row]
                    for row in reply.buttons
                ]
            )
            if reply.buttons
            else None
        )
        await self._app.bot.send_message(chat_id=chat_id, text=reply.text, reply_markup=markup)


class TelegramService:
    def __init__(
        self,
        app: App,
        orch: Orchestrator,
        transport: Any = None,
        wake: Callable[[], None] | None = None,
        health: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.app = app
        self.settings = app.workspace.telegram
        if not self.settings.enabled:
            raise ConfigError("telegram is disabled in workspace.yaml")
        if not self.settings.allowed_user_ids:
            raise ConfigError("telegram.allowed_user_ids is empty; refusing to start")
        self.core = TelegramCore(app, orch, wake=wake, health=health)
        self.transport = transport
        self._lock_fd: int | None = None

    async def start(self) -> None:
        lock_path = self.app.paths.state_dir / "telegram.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise ConfigError("another Telegram poller is already running on this host") from exc
        self._lock_fd = fd
        if self.transport is None:
            self.transport = PTBTransport(load_token(self.app))
        await self.transport.start(self.core.handle_message, self.core.handle_callback)
        log.info("telegram polling started")

    async def stop(self) -> None:
        if self.transport is not None:
            await self.transport.stop()
        if self._lock_fd is not None:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            os.close(self._lock_fd)
            self._lock_fd = None

    async def deliver_notifications(self) -> int:
        """Deliver pending outbox notifications (durable, retried up to 5 attempts)."""
        if self.transport is None:
            return 0
        sent = 0
        dm = DecisionManager(self.app.store)
        for nid, event in self.app.store.pending_notifications("telegram"):
            reply = Reply(event_text(event))
            did = event.data.get("decision")
            if event.type in ("decision.required", "approval.required") and did:
                with contextlib.suppress(ProjectOSError):
                    d = dm.get(str(did))
                    reply = decision_reply(
                        d,
                        self.settings.allow_remote_approval,
                        revise=self.core._exec_allowed(d.project),
                    )
            try:
                for uid in self.settings.allowed_user_ids:
                    await self.transport.send(uid, reply)
                self.app.store.mark_notification(nid, delivered=True)
                sent += 1
            except Exception as exc:  # network errors: keep in outbox for retry
                log.warning("telegram delivery failed: %s", exc)
                self.app.store.mark_notification(nid, delivered=False, error=str(exc)[:300])
        return sent
