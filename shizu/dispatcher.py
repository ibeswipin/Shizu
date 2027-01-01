# Shizu Copyright (C) 2023-2026  Ibeswipin

# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.

# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

import contextlib
import inspect
import logging
import random
import re
import sys
import traceback
from types import FunctionType

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from pyrogram import Client, filters, types
from pyrogram.handlers import EditedMessageHandler, MessageHandler
from telethon import events

from shizu import database, loader, magics, utils
from shizu import logger as lo
from shizu.besafe import BeSafe
from shizu.diagnostics import profiler, reports
from shizu.health import reporter
from shizu.security import SecurityManager

logger = logging.getLogger(__name__)


class BaseDispatcherManager:
    """Shared access control and handler metadata for both Telegram clients."""

    _security: SecurityManager | None = None

    def __init__(self, client, modules: "loader.ModulesManager") -> None:
        self.client = client
        self.modules = modules
        self.security = self.security_manager()

    @classmethod
    def security_manager(cls) -> SecurityManager:
        """Return the same permissions and rate limits for both dispatchers."""
        if BaseDispatcherManager._security is None:
            BaseDispatcherManager._security = SecurityManager(database.db)
        return BaseDispatcherManager._security

    @classmethod
    def has_access(cls, user_id: int, command_name: str | None = None) -> bool:
        return cls.security_manager().has_command_access(user_id, command_name)

    @property
    def prefixes(self) -> list[str]:
        return self.modules._db.get("shizu.loader", "prefixes", ["."])

    @staticmethod
    def _flag(handler, name: str, default=None):
        function = getattr(handler, "__func__", handler)
        return getattr(function, name, getattr(handler, name, default))

    @staticmethod
    def _is_telethon_handler(handler) -> bool:
        module = getattr(handler, "__self__", None)
        return bool(getattr(module, "m__telethon", False))

    async def _protect_service_chat(self, message) -> bool:
        chat_id = getattr(message, "chat_id", None)
        if chat_id is None:
            chat_id = getattr(getattr(message, "chat", None), "id", None)
        db = getattr(self.modules, "_db", None)
        if not utils.is_protected_chat(chat_id, db):
            return False
        if getattr(message, "service", None) or getattr(message, "action", None):
            return True

        # The login chat and the owner's protected peers are hidden from every
        # plugin path but never modified: login codes and saved passwords are
        # the owner's, and deleting them would break the account. Only Shizu's
        # own service chats quarantine foreign messages.
        if not utils.is_system_chat(chat_id, db):
            return True

        sender = getattr(message, "from_user", None) or getattr(message, "sender", None)
        sender_id = getattr(message, "sender_id", None) or getattr(sender, "id", None)
        bot_id = getattr(getattr(self.modules, "bot_manager", None), "bot_id", None)
        if (bot_id is not None and sender_id == bot_id) or (
            getattr(sender, "is_bot", False) or getattr(sender, "bot", False)
        ):
            return True

        message_id = getattr(message, "id", None)
        if message_id is None:
            return True
        deleted = getattr(self.modules, "_system_chat_deleted", None)
        if deleted is None:
            deleted = self.modules._system_chat_deleted = {}
        key = (chat_id, message_id)
        if key in deleted:
            return True
        if len(deleted) >= 256:
            deleted.pop(next(iter(deleted)))
        deleted[key] = True
        app = getattr(self.modules, "_app", None) or self.client
        try:
            await app.delete_messages(chat_id, message_id)
        except Exception:
            deleted.pop(key, None)
            logger.warning(
                "Could not remove user message %s from service chat %s",
                message_id,
                chat_id,
                exc_info=True,
            )
        return True

    def _is_owner_message(self, message) -> bool:
        """The owner's own message, on either client"""
        if getattr(message, "outgoing", False) or getattr(message, "out", False):
            return True
        sender = getattr(message, "from_user", None) or getattr(message, "sender", None)
        return bool(getattr(sender, "is_self", False))

    def _is_saved_command(self, message) -> bool:
        """The owner's own message in their Saved Messages.

        Saved Messages is protected, but it is also where the owner types
        commands to the bot, so such a message must reach command dispatch.
        Everything else in protected chats stays blocked, and even a saved
        command never reaches the watchers: plugin code must not see the
        content of protected peers.
        """
        db = getattr(self.modules, "_db", None)
        chat_id = getattr(message, "chat_id", None)
        if chat_id is None:
            chat_id = getattr(getattr(message, "chat", None), "id", None)
        if chat_id is None:
            return False
        me = None
        with contextlib.suppress(Exception):
            me = db.get("shizu.me", "me", None) if db is not None else None
        if not me or chat_id != me or utils.is_system_chat(chat_id, db):
            return False
        return self._is_owner_message(message)

    @staticmethod
    def _report_watcher_error(watcher, error: Exception) -> None:
        module = getattr(watcher, "__self__", None)
        name = getattr(module, "name", None)
        logger.exception("Watcher of module %s failed", name or "Shizu")
        reporter.failure(f"{name or 'Shizu'} · watcher", error, name)

    REPORT_PREFIX = "shizu_report:"

    async def _log_failure(self, bot, handler, label: str, text: str) -> None:
        """Send a failed command to the logs chat with a button to report it"""
        markup = None
        if report_id := reports.create(handler, label):
            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="📨 Send to the developer",
                            callback_data=self.REPORT_PREFIX + report_id,
                        )
                    ]
                ]
            )
        with contextlib.suppress(Exception):
            await bot.send_animation(
                database.db.get("shizu.chat", "logs", None),
                "https://i.gifer.com/LRP3.gif",
                caption=text,
                parse_mode="HTML",
                reply_markup=markup,
            )

    @staticmethod
    def _tag_rules(
        *,
        out: bool,
        private: bool,
        group: bool,
        channel: bool,
        media: bool,
        photo: bool,
        video: bool,
        audio: bool,
        document: bool,
        sticker: bool,
        forward: bool,
        reply: bool,
        inline: bool,
        mentioned: bool,
        command: bool,
    ) -> dict:
        return {
            "out": out,
            "in": not out,
            "only_pm": private,
            "no_pm": not private,
            "only_groups": group,
            "no_groups": not group,
            "only_channels": channel,
            "no_channels": not channel,
            "only_media": media,
            "no_media": not media,
            "only_photos": photo,
            "no_photos": not photo,
            "only_videos": video,
            "no_videos": not video,
            "only_audios": audio,
            "no_audios": not audio,
            "only_docs": document,
            "no_docs": not document,
            "only_stickers": sticker,
            "no_stickers": not sticker,
            "only_forwards": forward,
            "no_forwards": not forward,
            "only_reply": reply,
            "no_reply": not reply,
            "only_inline": inline,
            "no_inline": not inline,
            "mention": mentioned,
            "no_mention": not mentioned,
            "only_messages": True,
            "editable": out and not forward,
            "only_commands": command,
            "no_commands": not command,
        }

    def _rules(self, message, prefixes) -> dict:
        raise NotImplementedError

    def _identity(self, message) -> tuple:
        """Text, sender ID and chat ID of `message`"""
        raise NotImplementedError

    def _values_accept(self, values: dict, message) -> bool:
        """Check text patterns, sender/chat restrictions and custom predicates."""
        if not values:
            return True
        text, sender_id, chat_id = self._identity(message)
        checks = {
            "startswith": lambda v: text.startswith(v),
            "endswith": lambda v: text.endswith(v),
            "contains": lambda v: v in text,
            "regex": lambda v: re.search(v, text) is not None,
            "from_id": lambda v: sender_id == v,
            "chat_id": lambda v: chat_id == v,
            "filter": lambda v: bool(v(message)),
        }
        return all(checks[key](value) for key, value in values.items() if key in checks)

    def _filters_accept(
        self, func, message, tags_attr: str, values_attr: str, prefixes=None
    ) -> bool:
        """Require every declared tag and value filter to match."""
        tags = self._flag(func, tags_attr) or ()
        if (
            utils.requires_premium(func) or "is_premium" in tags
        ) and not utils.owner_premium(self.modules):
            return False
        if tags:
            rules = self._rules(
                message, self.prefixes if prefixes is None else prefixes
            )
            if not all(rules[tag] for tag in tags if tag in rules):
                return False
        return self._values_accept(self._flag(func, values_attr) or {}, message)


class DispatcherManager(BaseDispatcherManager):
    """Dispatch Pyrogram messages to commands and watchers."""

    _WATCHER_MEDIA_FIELDS = {
        "watcher_no_stickers": ("sticker",),
        "watcher_no_docs": ("document",),
        "watcher_no_audios": ("audio",),
        "watcher_no_videos": ("video",),
        "watcher_no_photos": ("photo",),
        "watcher_no_forwards": ("forward_origin", "forward_from", "forward_from_chat"),
    }

    def __init__(self, app: Client, modules: "loader.ModulesManager") -> None:
        super().__init__(app, modules)
        self.app = app

    def _identity(self, message: types.Message) -> tuple:
        sender = message.from_user or message.sender_chat
        return (
            message.text or message.caption or "",
            getattr(sender, "id", None),
            getattr(message.chat, "id", None),
        )

    def _rules(self, message: types.Message, prefixes) -> dict:
        """Translate Pyrogram message properties into supported filter tags."""
        text = message.text or message.caption or ""
        chat_type = getattr(getattr(message.chat, "type", None), "name", "")
        return self._tag_rules(
            out=bool(message.outgoing or getattr(message.from_user, "is_self", False)),
            private=chat_type in ("PRIVATE", "BOT"),
            group=chat_type in ("GROUP", "SUPERGROUP"),
            channel=chat_type == "CHANNEL",
            media=bool(message.media),
            photo=bool(message.photo),
            video=bool(message.video),
            audio=bool(message.audio or message.voice),
            document=bool(message.document),
            sticker=bool(message.sticker),
            forward=any(
                getattr(message, field, None)
                for field in self._WATCHER_MEDIA_FIELDS["watcher_no_forwards"]
            ),
            reply=bool(message.reply_to_message_id or message.reply_to_message),
            inline=bool(message.via_bot),
            mentioned=bool(message.mentioned),
            command=any(text.startswith(prefix) for prefix in prefixes),
        )

    async def _check_filters(
        self,
        handler: FunctionType,
        app: Client,
        message: types.Message,
        command_name: str | None = None,
    ) -> bool:
        """Apply custom filters, permissions and incoming-command rate limits."""
        if not await self._custom_filter_accept(handler, app, message):
            return False

        if not await self.security.check(message, handler, command_name, app):
            return False
        user = message.from_user or message.sender_chat
        if (
            self._flag(handler, "ratelimit")
            and user
            and not (message.outgoing or getattr(message.from_user, "is_self", False))
            and self.security.rate_limited(user.id, command_name)
        ):
            return False
        return True

    async def _custom_filter_accept(self, func, client, message) -> bool:
        """Run a ``@loader.on`` gate; the filter protocol may raise, and a
        raising gate must never silence the command"""
        custom_filter = self._flag(func, "_filters")
        if not custom_filter:
            return True
        accepted = custom_filter(client, message)
        if inspect.isawaitable(accepted):
            accepted = await accepted
        return bool(accepted)

    def _failure_texts(self, prefix, command) -> tuple[str, str]:
        """(log-chat text, chat text) for the exception being handled.

        The traceback is HTML-escaped and stripped of custom emoji: a raw
        traceback may contain ``<``/``>`` (generics, comparisons) that break
        Telegram's HTML parser, and an ``<emoji>`` tag the account cannot use
        fails the whole answer with ``DOCUMENT_INVALID``.
        """
        item = lo.CustomException.from_exc_info(*sys.exc_info())
        exc = item.message + "\n\n" + item.full_stack
        trace = utils.escape_html(
            traceback.format_exc().replace(
                "Traceback (most recent call last):\n", ""
            )
        )
        label = utils.escape_html(f"{prefix}{command}")
        return (
            f"⛳️ <b>Command <code>{label}</code> failed with error:</b>\n\n{exc}\n",
            f"🥶 <b>Command <code>{label}</code> failed with error:</b>\n\n<code>{trace}</code>\n",
        )

    async def load(self) -> bool:
        """Loads dispatcher"""
        self.app.add_handler(handler=MessageHandler(self._handle_message, filters.all))
        self.app.add_handler(
            handler=EditedMessageHandler(self._handle_message, filters.all),
            group=random.randint(1, 1000),
        )

        return True

    async def _handle_message(
        self, app: Client, message: types.Message
    ) -> types.Message:
        """Handle message"""
        if await self._protect_service_chat(message):
            # Saved Messages is protected, but it is also the owner's command
            # line: their own messages still dispatch, while watchers and
            # plugins never see the content of protected peers.
            if not self._is_saved_command(message):
                return
            magics.bind(message, app)
            return await self._dispatch_command(app, message)

        # Bind the v2 helper surface before watchers run: in v2 watchers and
        # command handlers received the same class-patched Message, so a watcher
        # calling message.get_args() / message.answer() must keep working.
        # magics.bind also re-binds every message utils.answer returns, which is
        # what makes `message = await message.answer(...)` chains edit in place.
        magics.bind(message, app)
        await self._handle_watchers(app, message)
        return await self._dispatch_command(app, message)

    async def _dispatch_command(
        self, app: Client, message: types.Message
    ) -> types.Message:
        """Run the command a message names, after every permission gate"""
        prefix, command, args = utils.get_full_command(message)
        if not (command or args):
            return

        command = self.modules.aliases.get(command, command)
        command_lower = command.lower()
        func = self.modules.command_handlers.get(command_lower)

        if not func or self._is_telethon_handler(func):
            return

        # Every gate below may raise (a broken custom filter, a failing
        # permission lookup, BeSafe internals). An exception escaping this
        # coroutine is swallowed by Pyrogram's handler loop, so the user sees
        # nothing. Keep the gates inside the guarded block and report to chat.
        try:
            if not BeSafe.allow_handler(func, message):
                return message

            if utils.requires_premium(func) and not await utils.refresh_premium(
                self.modules
            ):
                return message

            if not self._filters_accept(func, message, "tags", "tag_values"):
                return message

            if not await self._check_filters(func, app, message, command_lower):
                return message

            with profiler.measure(func, "command"):
                await func(app, message)
        except Exception:
            log_message, answer_message = self._failure_texts(prefix, command)
            with contextlib.suppress(Exception):
                await self._log_failure(
                    app.inline_bot, func, f"{prefix}{command}", log_message
                )
            with contextlib.suppress(Exception):
                await message.answer(answer_message)
            return message

        # A failed read receipt must not turn a successful command into a
        # reported error, so it is kept out of the guarded block.
        with contextlib.suppress(Exception):
            await app.read_chat_history(message.chat.id)

        return message

    def _resolve_watcher(self, entry):
        """Unwrap legacy registrations and select Pyrogram handlers."""
        watcher = entry
        if isinstance(entry, tuple):
            watcher, is_telethon = entry
            if is_telethon:
                return None
        if not watcher or self._is_telethon_handler(watcher):
            return None
        module = getattr(watcher, "__self__", None)
        if module is not None and not hasattr(module, "name"):
            return None
        return watcher

    def _watcher_accepts(self, watcher, message: types.Message) -> bool:
        """Apply legacy Pyrogram watcher flags without invoking the handler."""
        if self._flag(watcher, "watcher_only_messages"):
            if not message.text and not message.caption:
                return False
        if self._flag(watcher, "watcher_no_commands"):
            text = message.text or ""
            if any(text.startswith(prefix) for prefix in self.prefixes):
                return False
        for flag, fields in self._WATCHER_MEDIA_FIELDS.items():
            if self._flag(watcher, flag) and any(
                getattr(message, field, None) for field in fields
            ):
                return False
        return self._filters_accept(watcher, message, "watcher_tags", "watcher_values")

    @staticmethod
    async def _invoke_watcher(watcher, app: Client, message: types.Message) -> None:
        """Support both signatures without retrying a failing handler."""
        arguments = (app, message)
        try:
            signature = inspect.signature(watcher)
        except (TypeError, ValueError):
            signature = None
        if signature is not None:
            try:
                signature.bind(*arguments)
            except TypeError:
                signature.bind(message)
                arguments = (message,)
        with profiler.measure(watcher, "watcher"):
            await watcher(*arguments)

    async def _handle_watchers(
        self, app: Client, message: types.Message
    ) -> types.Message:
        """Run matching watchers independently so one failure cannot stop others."""
        watchers = getattr(self.modules, "watcher_handlers", None) or ()
        for entry in list(watchers):
            watcher = None
            try:
                watcher = self._resolve_watcher(entry)
                if watcher is None or not BeSafe.allow_handler(watcher, message):
                    continue
                if self._watcher_accepts(watcher, message):
                    await self._invoke_watcher(watcher, app, message)
            except Exception as error:
                self._report_watcher_error(watcher, error)
        return message


class TelethonDispatcherManager(BaseDispatcherManager):
    """Dispatch Telethon commands, watchers and raw updates."""

    def __init__(self, client, modules: "loader.ModulesManager") -> None:
        super().__init__(client, modules)
        self._loaded = False

    def _identity(self, message) -> tuple:
        return message.raw_text or "", message.sender_id, message.chat_id

    def _rules(self, message, prefixes) -> dict:
        """Translate Telethon message properties into supported filter tags."""
        text = message.raw_text or ""
        audio = bool(message.audio or message.voice)
        rules = self._tag_rules(
            out=bool(message.out),
            private=bool(message.is_private),
            group=bool(message.is_group),
            channel=bool(message.is_channel and not message.is_group),
            media=bool(message.media),
            photo=bool(message.photo),
            video=bool(message.video),
            audio=audio,
            document=bool(message.document)
            and not any((message.sticker, message.video, audio, message.gif)),
            sticker=bool(message.sticker),
            forward=bool(message.fwd_from),
            reply=bool(message.is_reply),
            inline=bool(message.via_bot_id),
            mentioned=bool(getattr(message, "mentioned", False)),
            command=any(text.startswith(prefix) for prefix in prefixes),
        )
        rules["no_docs"] = not message.document
        return rules

    def _watcher_accepts(self, watcher, message, prefixes) -> bool:
        """Combine legacy watcher flags with tag and value filters."""
        legacy = {
            "watcher_no_commands": "no_commands",
            "watcher_no_stickers": "no_stickers",
            "watcher_no_docs": "no_docs",
            "watcher_no_audios": "no_audios",
            "watcher_no_videos": "no_videos",
            "watcher_no_photos": "no_photos",
            "watcher_no_forwards": "no_forwards",
        }
        enabled = [tag for attr, tag in legacy.items() if self._flag(watcher, attr)]
        if enabled:
            rules = self._rules(message, prefixes)
            if not all(rules[tag] for tag in enabled):
                return False
        return self._filters_accept(
            watcher, message, "watcher_tags", "watcher_values", prefixes
        )

    async def load(self) -> bool:
        if self._loaded:
            return True
        if not self.client.is_connected():
            try:
                await self.client.connect()
            except Exception:
                logger.exception("Telethon client failed to connect")
                return False

        self.client.dispatcher = self
        self.client.add_event_handler(self._on_new, events.NewMessage())
        self.client.add_event_handler(self._handle_command, events.MessageEdited())
        self._loaded = True
        return True

    def register_raw(self, module) -> None:
        registered = []
        for handler in getattr(module, "raw_handlers", None) or ():
            updates = handler.__func__.raw_handler_updates

            async def callback(update, handler=handler):
                try:
                    if BeSafe.allow_handler(handler, update):
                        await handler(update)
                except Exception:
                    logger.exception("Raw handler %s failed", handler.__name__)

            self.client.add_event_handler(
                callback, events.Raw(types=list(updates) or None)
            )
            registered.append(callback)
        module._raw_callbacks = registered

    def unregister_raw(self, module) -> None:
        for callback in getattr(module, "_raw_callbacks", None) or ():
            self.client.remove_event_handler(callback)
        module._raw_callbacks = []

    async def _on_new(self, event):
        if await self._protect_service_chat(event.message):
            # Same exception as the Pyrogram side: the owner's own commands in
            # Saved Messages dispatch, everything else in protected chats is
            # dropped and no watcher ever runs on it.
            if not self._is_saved_command(event.message):
                return
            await self._handle_command(event)
            return
        await self._handle_watchers(event.message)
        await self._handle_command(event)

    def _parse(self, text: str):
        for prefix in sorted(self.prefixes, key=len, reverse=True):
            if text.startswith(prefix):
                command, *_ = text[len(prefix) :].split(maxsplit=1) or [""]
                return prefix, command.lower()
        return None, None

    async def _handle_command(self, event):
        message = event.message
        if await self._protect_service_chat(message) and not self._is_saved_command(
            message
        ):
            return
        prefix, command = self._parse(message.raw_text or "")
        if not command:
            return

        command = self.modules.aliases.get(command, command).lower()
        func = self.modules.command_handlers.get(command)
        module = getattr(func, "__self__", None)
        if (
            not func
            or not BeSafe.allow_handler(func, message)
            or not getattr(module, "m__telethon", False)
        ):
            return

        if utils.requires_premium(func) and not await utils.refresh_premium(
            self.modules
        ):
            return
        if not self._filters_accept(func, message, "tags", "tag_values"):
            return
        try:
            if not await self._custom_filter_accept(func, self.client, message):
                return
        except Exception:
            logger.exception("Custom filter for %s%s failed", prefix, command)
            trace = utils.escape_html(traceback.format_exc(limit=-5))
            with contextlib.suppress(Exception):
                await utils.answer(
                    message,
                    f"🥶 <b>Command <code>{utils.escape_html(prefix + command)}</code>"
                    f" failed with error:</b>\n\n<code>{trace}</code>",
                )
            return
        if not await self.security.check(message, func, command, self.client):
            return
        if (
            self._flag(func, "ratelimit")
            and not message.out
            and self.security.rate_limited(message.sender_id, command)
        ):
            return

        self.modules.last_commands[message.chat_id] = (command, message)
        try:
            with profiler.measure(func, "command"):
                await func(message)
        except Exception:
            logger.exception("Command %s%s failed", prefix, command)
            trace = utils.escape_html(traceback.format_exc(limit=-5))
            await self._log_failure(
                self.modules.bot_manager.bot,
                func,
                prefix + command,
                f"⛳️ <b>Command <code>{utils.escape_html(prefix + command)}</code>"
                f" failed with error:</b>\n\n<code>{trace}</code>",
            )
            try:
                await utils.answer(
                    message,
                    f"🥶 <b>Command <code>{utils.escape_html(prefix + command)}</code>"
                    f" failed with error:</b>\n\n<code>{trace}</code>",
                )
            except Exception:
                pass

    async def _handle_watchers(self, message):
        prefixes = self.prefixes
        for module in list(self.modules.modules):
            if not getattr(module, "m__telethon", False):
                continue
            for watcher in getattr(module, "watcher_handlers", None) or ():
                if not BeSafe.allow_handler(watcher, message):
                    continue
                if not self._watcher_accepts(watcher, message, prefixes):
                    continue
                try:
                    with profiler.measure(watcher, "watcher"):
                        await watcher(message)
                except Exception as error:
                    self._report_watcher_error(watcher, error)
