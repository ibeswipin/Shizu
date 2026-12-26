#    Sh1t-UB (telegram userbot by sh1tn3t)
#    Copyright (C) 2021-2022 Sh1tN3t

#    This program is free software: you can redistribute it and/or modify
#    it under the terms of the GNU General Public License as published by
#    the Free Software Foundation, either version 3 of the License, or
#    (at your option) any later version.

#    This program is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#    GNU General Public License for more details.

#    You should have received a copy of the GNU General Public License
#    along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
█ █ ▀ █▄▀ ▄▀█ █▀█ ▀    ▄▀█ ▀█▀ ▄▀█ █▀▄▀█ ▄▀█
█▀█ █ █ █ █▀█ █▀▄ █ ▄  █▀█  █  █▀█ █ ▀ █ █▀█

Copyright 2022 t.me/hikariatama
Licensed under the GNU GPLv3
"""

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

import asyncio
import builtins
import contextlib
import functools
import html
import inspect
import logging
import re
import sys
import time
from typing import Any

import aiogram
import pyrogram
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultAudio,
    InlineQueryResultCachedPhoto,
    InlineQueryResultGif,
    InlineQueryResultPhoto,
    InlineQueryResultVideo,
    InputTextMessageContent,
    Message,
)

from shizu import database, utils
from shizu import logger as lo
from shizu.bot.types import Item
from shizu.security import EVERYONE, mask_of
from shizu.telegram.rich import as_dict, needs_bot, send_rich
from shizu.translator import Translator

logger = logging.getLogger(__name__)


def array_sum(array: list) -> Any:
    """Performs basic sum operation on array"""

    result = []
    for item in array:
        result += item

    return result


async def delete(self: Any = None, form: Any = None, form_uid: Any = None) -> bool:
    """
    Params `self`, `form`, `form_uid` are
    for internal use only, do not try to pass them
    """
    try:
        await self._app.delete_messages(
            self._forms[form_uid]["chat"], self._forms[form_uid]["message_id"]
        )

        self._expire(form_uid)

    except Exception:
        return False

    return True


async def edit(
    text: str,
    reply_markup: list[list[dict]] = None,
    force_me: bool | None = True,
    always_allow: list[int] | None = None,
    self: Any = None,
    query: Any = None,
    form: Any = None,
    form_uid: Any = None,
    inline_message_id: str | None = None,
    disable_web_page_preview: bool = True,
    rich_message: Any = None,
) -> None:
    """
    Do not edit or pass `self`, `query`, `form`, `form_uid`
    params, they are for internal use only
    """
    if reply_markup:
        if isinstance(reply_markup, dict):
            reply_markup = [[reply_markup]]
        if isinstance(reply_markup[0], dict):
            reply_markup = [[_] for _ in reply_markup]
    if reply_markup is None:
        reply_markup = []

    if not isinstance(text, str):
        logger.error("Invalid type for `text`")
        return False

    text = Events.sanitise_text(text)

    if form:
        if isinstance(reply_markup, list):
            form["buttons"] = reply_markup
        if isinstance(force_me, bool):
            form["force_me"] = force_me
        if isinstance(always_allow, list):
            form["always_allow"] = always_allow

    inline_message_id = inline_message_id or getattr(query, "inline_message_id", None)
    chat_id = None
    message_id = None
    if not inline_message_id and getattr(query, "message", None):
        chat_id = query.message.chat.id
        message_id = query.message.message_id

    try:
        if rich_message is not None:
            markup = self._generate_markup(reply_markup)
            payload = self._rich_payload(
                {"rich_message": rich_message, "buttons": reply_markup}
            )
            await self.bot(
                aiogram.methods.EditMessageText(
                    inline_message_id=inline_message_id,
                    chat_id=chat_id,
                    message_id=message_id,
                    rich_message=payload,
                    **(
                        {"reply_markup": markup.model_dump(exclude_none=True)}
                        if markup and markup.inline_keyboard
                        else {}
                    ),
                )
            )
        else:
            markup = self._generate_markup(reply_markup) if reply_markup else None
            await self.bot.edit_message_text(
                text=text,
                inline_message_id=inline_message_id,
                chat_id=chat_id,
                message_id=message_id,
                parse_mode="HTML",
                link_preview_options={"is_disabled": bool(disable_web_page_preview)},
                reply_markup=markup,
            )
        with contextlib.suppress(Exception):
            if getattr(query, "answer", None):
                await query.answer()
    except aiogram.exceptions.TelegramBadRequest as _e:
        msg = str(_e).lower()
        if "message is not modified" in msg:
            with contextlib.suppress(aiogram.exceptions.TelegramBadRequest):
                await query.answer()
            return
        if "no text in the message" in msg or "there is no text" in msg:
            if inline_message_id:
                await self.bot.edit_message_caption(
                    inline_message_id=inline_message_id,
                    caption=text,
                    parse_mode="HTML",
                    reply_markup=self._generate_markup(reply_markup)
                    if reply_markup
                    else None,
                )
            elif chat_id and message_id:
                await self.bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=message_id,
                    caption=text,
                    parse_mode="HTML",
                    reply_markup=self._generate_markup(reply_markup)
                    if reply_markup
                    else None,
                )
            with contextlib.suppress(Exception):
                await query.answer()
            return
        with contextlib.suppress(aiogram.exceptions.TelegramBadRequest):
            await query.answer("Couldn't edit the message because it was deleted :(")
        return
    except aiogram.exceptions.TelegramRetryAfter as e:
        logger.info(f"Sleeping {e.retry_after}s on aiogram FloodWait...")
        await asyncio.sleep(e.retry_after)
        return await edit(
            text,
            reply_markup,
            force_me,
            always_allow,
            self,
            query,
            form,
            form_uid,
            inline_message_id,
            disable_web_page_preview,
            rich_message,
        )


async def answer(
    text: str = None,
    app: Any = None,
    message: Message = None,
    parse_mode: str = "HTML",
    disable_web_page_preview: bool = True,
    **kwargs,
) -> bool:
    try:
        await app.bot.send_message(
            message.chat.id,
            text,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
            **kwargs,
        )
    except Exception:
        return False

    return True


class InlineCall:
    """Lightweight call context for inline/input handlers (aiogram 3 compat)."""

    def __init__(self):
        self.inline_message_id = None
        self.message = None
        self.from_user = None
        self.data = None
        self.delete = None
        self.unload = None
        self.form = None
        self.edit = functools.partial(edit, self=self)


class _InlineEditQuery:
    """Query shim carrying only an inline message id for `edit`"""

    def __init__(self, inline_message_id: str | None):
        self.inline_message_id = inline_message_id


class InlineMessage:
    """Handle to a sent inline form (Hikka `..inline.types.InlineMessage`)"""

    def __init__(
        self,
        inline_manager=None,
        unit_id: str | None = None,
        inline_message_id: str | None = None,
        **kwargs,
    ):
        self.inline_manager = (
            inline_manager
            or kwargs.get("manager")
            or kwargs.get("bot_manager")
            or kwargs.get("bot")
        )
        self.manager = self.inline_manager
        self.unit_id = unit_id
        self.inline_message_id = inline_message_id

    @property
    def _unit(self) -> dict | None:
        if self.inline_manager is None or self.unit_id is None:
            return None
        return self.inline_manager._forms.get(self.unit_id)

    async def edit(
        self, text: str = "", reply_markup=None, rich_message=None, **kwargs
    ):
        """Edit the form message, optionally replacing it with a rich message"""
        allowed = {
            key: kwargs[key]
            for key in ("force_me", "always_allow", "disable_web_page_preview")
            if key in kwargs
        }
        inline_message_id = self.inline_message_id or (
            (self._unit or {}).get("inline_message_id")
        )
        return await edit(
            text,
            reply_markup,
            self=self.inline_manager,
            query=_InlineEditQuery(inline_message_id),
            form=self._unit,
            form_uid=self.unit_id,
            inline_message_id=inline_message_id,
            rich_message=rich_message,
            **allowed,
        )

    async def delete(self) -> bool:
        """Delete the form message from the chat"""
        if (
            self.inline_manager is None
            or self.unit_id not in self.inline_manager._forms
        ):
            return False
        return await delete(
            self=self.inline_manager, form=self._unit, form_uid=self.unit_id
        )

    async def unload(self) -> bool:
        """Forget the form without deleting its message"""
        if self.inline_manager is None or self.unit_id is None:
            return False
        unit = self.inline_manager._forms.pop(self.unit_id, None)
        self.inline_manager._error_events.pop(self.unit_id, None)
        hook = (unit or {}).pop("on_unload", None)
        if callable(hook):
            with contextlib.suppress(Exception):
                result = hook()
                if inspect.isawaitable(result):
                    await result
        return unit is not None

    async def answer(self, *args, **kwargs) -> bool:
        """Inline messages have no callback query to answer"""
        return True


class Events(Item):
    """Events handler for inline forms and lists"""

    INLINE_ERRORS = {
        "BOT_INLINE_DISABLED": (
            "🚫 <b>Inline mode is off for @{bot}.</b>\n"
            "Turn it on: @BotFather → /setinline → @{bot} → send any placeholder text. Then try again."
        ),
        "CHAT_SEND_INLINE_FORBIDDEN": (
            "🚫 <b>Inline bots are not allowed in this chat.</b>\n"
            "Ask an admin to allow them, or use the command in another chat."
        ),
        "BOT_RESPONSE_TIMEOUT": "⏳ <b>@{bot} did not answer in time.</b>\nTry the command again.",
        "FLOOD_WAIT_X": "⏳ <b>Telegram asks to slow down.</b>\nTry again in {value} s.",
    }

    CALLBACK_ID_SIZE = 30
    CUSTOM_MAP_LIMIT = 5000

    def __init__(self):
        self._forms = {}
        self._error_events = {}
        self._custom_map = {}
        self._states = {}
        self._me = database.db.get("shizu.me", "me")

    def ss(self, user_id: int, state) -> None:
        """Set a custom state for a user talking to the bot; False clears it"""
        if state is False or state is None:
            self._states.pop(user_id, None)
        else:
            self._states[user_id] = state

    def gs(self, user_id: int):
        """Custom state of a user talking to the bot, False when unset"""
        return self._states.get(user_id, False)

    @property
    def _units(self) -> dict:
        """Hikka name for the forms storage"""
        return self._forms

    def _expire(self, form_uid: str) -> None:
        """Drop a form and its buttons once its ttl has passed"""
        form = self._forms.pop(form_uid, None) or {}
        self._error_events.pop(form_uid, None)
        buttons = form.get("buttons", [])
        if isinstance(buttons, list):
            for button in array_sum(buttons):
                self._custom_map.pop(button.get("_callback_data"), None)
        hook = form.pop("on_unload", None)
        if callable(hook):
            with contextlib.suppress(Exception):
                result = hook()
                if inspect.isawaitable(result):
                    utils.spawn(result)

    def _input_buttons(self, switch_query: str):
        """Input button with this switch query: from a form first, then from refreshed markups"""
        for form in self._forms.copy().values():
            buttons = form.get("buttons", [])
            if isinstance(buttons, list):
                for button in array_sum(buttons):
                    if (
                        button.get("_switch_query") == switch_query
                        and "input" in button
                    ):
                        yield form, button
                        return
        button = self._custom_map.get(switch_query)
        if button and "input" in button:
            yield {}, button

    def _tr(self, key: str, default: str) -> str:
        """Bot text from the language pack, `default` when it is missing"""
        try:
            return Translator(self._app, self._db).getkey(f"shizu.bot.{key}") or default
        except Exception:
            return default

    @staticmethod
    async def _no_answer(*args, **kwargs) -> None:
        """Input results have no callback query to answer"""

    @staticmethod
    def _call_accepted(func, *args):
        """Call `func` with as many of `args` as it accepts: Hikka callbacks often take none"""
        try:
            params = list(inspect.signature(func).parameters.values())
        except (TypeError, ValueError):
            return func(*args)
        if any(p.kind is p.VAR_POSITIONAL for p in params):
            return func(*args)
        positional = [
            p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        return func(*args[: len(positional)])

    @staticmethod
    def sanitise_text(text: str) -> str:
        """Make userbot HTML safe for the Bot API: custom emoji tags become plain emoji"""
        text = re.sub(r"<emoji[^>]*>(.*?)</emoji>", r"\1", str(text or ""), flags=re.S)
        return re.sub(r"</?tg-emoji[^>]*>", "", text)

    async def query_gallery(self, query: InlineQuery, items: list) -> bool:
        """Answer an inline query with a list of photos
        (dicts with `photo_url`/`photo`, `title`, `description`, `caption`)"""
        results = [
            {
                "photo": item.get("photo_url") or item.get("photo"),
                "thumb": item.get("thumb_url") or item.get("thumb"),
                "title": item.get("title"),
                "description": item.get("description"),
                "caption": item.get("caption"),
                "reply_markup": item.get("reply_markup"),
            }
            for item in items
            if item.get("photo_url") or item.get("photo")
        ]
        if not results:
            return False
        await self._answer_results(query, results)
        return True

    def generate_markup(self, markup) -> InlineKeyboardMarkup:
        """Build an inline keyboard from button dicts"""
        if isinstance(markup, dict):
            markup = [[markup]]
        elif markup and isinstance(markup[0], dict):
            markup = [markup]
        return self._generate_markup(markup or [])

    async def _message_handler(self, message: Message) -> Message:
        if utils.is_system_chat(message.chat.id, self._db):
            return message
        # v2 exposed the whole helper surface on every Message. The bot side uses
        # its own `answer` (aiogram send path, not utils.answer's edit-in-place),
        # but `get_args*` must exist too, otherwise message handlers registered
        # by modules crash when reached through the bot.
        bindings = (
            (
                "answer",
                lambda response, **kwargs: answer(
                    text=response, app=self._app, message=message, **kwargs
                ),
            ),
            ("get_args", lambda: utils.get_args(message)),
            ("get_args_raw", lambda: utils.get_args_raw(message) or ""),
            ("get_args_html", lambda: utils.get_args_html(message)),
            ("app", self._app),
            ("client", self._app),
            ("inline", self),
        )
        for name, value in bindings:
            try:
                object.__setattr__(message, name, value)
            except Exception:
                # aiogram 3.x/pydantic v2 models are frozen; best-effort attach.
                with contextlib.suppress(Exception):
                    setattr(message, name, value)

        await self._start_payload_handler(message)

        for func in self._all_modules.message_handlers.values():
            if not await self._check_filters(func, func.__self__, message):
                continue
            try:
                await func(self._app, message)
            except Exception as error:
                logging.exception(error)

        for module in list(self._all_modules.modules):
            watcher = getattr(module, "aiogram_watcher", None)
            if not callable(watcher):
                continue
            try:
                await watcher(message)
            except Exception:
                logger.exception(
                    "aiogram_watcher of %s failed", getattr(module, "name", module)
                )
        return message

    async def _start_payload_handler(self, message: Message) -> None:
        command, _, payload = (message.text or "").partition(" ")
        if command != "/start" or not payload or message.chat.type != "private":
            return
        for module in list(self._all_modules.modules):
            for _, method in inspect.getmembers(
                type(module), lambda m: hasattr(m, "start_prefix")
            ):
                prefix = method.start_prefix
                if payload != prefix and not payload.startswith(prefix + "_"):
                    continue
                try:
                    await getattr(module, method.__name__)(
                        message, payload[len(prefix) + 1 :]
                    )
                except Exception:
                    logger.exception(
                        "Start link handler of %s failed",
                        getattr(module, "name", module),
                    )
                return

    async def _edited_message_handler(self, message: Message) -> None:
        if utils.is_system_chat(message.chat.id, self._db):
            return
        for module in list(self._all_modules.modules):
            watcher = getattr(module, "aiogram_edited_watcher", None)
            if not callable(watcher):
                continue
            try:
                await watcher(message)
            except Exception:
                logger.exception(
                    "aiogram_edited_watcher of %s failed",
                    getattr(module, "name", module),
                )

    async def gallery(
        self,
        message,
        next_handler,
        caption="",
        *,
        force_me: bool = True,
        always_allow: list = None,
        ttl: int = False,
        preload: int = False,
        gif: bool = False,
        manual_security: bool = False,
        disable_security: bool = False,
        silent: bool = False,
        reply_markup: list = None,
        **kwargs,
    ):
        """Photo (or gif) viewer with previous / next buttons; `next_handler`
        is a list of URLs or a (sync or async) callable returning a URL or a list of them"""
        history, pool = [], []

        async def fetch() -> str:
            if isinstance(next_handler, (list, tuple)):
                index = len(history)
                return next_handler[index] if index < len(next_handler) else None
            if not pool:
                result = next_handler()
                if inspect.isawaitable(result):
                    result = await result
                pool.extend(result if isinstance(result, (list, tuple)) else [result])
            return pool.pop(0) if pool else None

        def caption_for(index: int) -> str:
            text = (
                self._call_accepted(caption, history[index])
                if callable(caption)
                else caption
            )
            return self.sanitise_text(text)

        first = await fetch()
        if not first:
            return False
        history.append(first)
        position = {"index": 0}
        lock = asyncio.Lock()

        async def extend() -> bool:
            async with lock:
                url = await fetch()
                if url:
                    history.append(url)
                return bool(url)

        async def warm():
            with contextlib.suppress(Exception):
                while preload and len(history) < position["index"] + 1 + preload:
                    if not await extend():
                        return

        extra = reply_markup or []
        if isinstance(extra, dict):
            extra = [[extra]]
        elif extra and isinstance(extra[0], dict):
            extra = [extra]

        open_to_all = disable_security or manual_security or not force_me

        def keyboard():
            row = []
            if position["index"] > 0:
                row.append(controls["previous"])
            if not isinstance(next_handler, (list, tuple)) or position[
                "index"
            ] + 1 < len(next_handler):
                row.append(controls["next"])
            buttons = ([row] if row else []) + [
                *extra,
                [controls["close"]],
            ]
            for button in (b for r in buttons for b in r):
                button["force_me"] = not open_to_all
            return buttons

        allowed = set(always_allow or [])

        async def guard(call) -> bool:
            if (
                open_to_all
                or self._is_owner(call.from_user.id)
                or call.from_user.id in allowed
            ):
                return True
            await call.answer(
                self._tr("not_allowed", "🚫 You are not allowed to press this button!")
            )
            return False

        async def navigate(step: int, call):
            if not await guard(call):
                return
            target = position["index"] + step
            if target < 0:
                return await call.answer()
            while target >= len(history):
                if not await extend():
                    return await call.answer(
                        self._tr("no_more_items", "No more items"), show_alert=False
                    )
            position["index"] = target
            utils.spawn(warm())
            media_cls = (
                aiogram.types.InputMediaAnimation
                if gif
                else aiogram.types.InputMediaPhoto
            )
            buttons = keyboard()
            self._forms[result]["buttons"] = buttons
            await self.bot.edit_message_media(
                media=media_cls(
                    history[target], caption=caption_for(target), parse_mode="HTML"
                ),
                inline_message_id=call.inline_message_id,
                chat_id=None if call.inline_message_id else call.message.chat.id,
                message_id=None if call.inline_message_id else call.message.message_id,
                reply_markup=self._generate_markup(result),
            )
            await call.answer()

        async def close(call):
            if not await guard(call):
                return
            if not await delete(self=self, form_uid=result):
                return await call.answer("Can't delete this message", show_alert=True)
            for button in controls.values():
                self._custom_map.pop(button.get("_callback_data"), None)
            await call.answer()

        controls = {
            "previous": {"text": "⬅️", "callback": functools.partial(navigate, -1)},
            "next": {"text": "➡️", "callback": functools.partial(navigate, 1)},
            "close": {"text": "🔻 Close", "callback": close},
        }
        result = await self.form(
            caption_for(0),
            message,
            reply_markup=keyboard(),
            force_me=not open_to_all,
            always_allow=list(allowed),
            ttl=ttl,
            silent=silent,
            **({"gif": first} if gif else {"photo": first}),
        )
        if result:
            utils.spawn(warm())
        return result

    def _inline_error_text(self, error: Exception) -> str:
        error_id = getattr(error, "ID", None)
        if template := self.INLINE_ERRORS.get(error_id):
            return self._tr(f"error_{error_id}", template).format(
                bot=getattr(self, "bot_username", "bot"),
                value=getattr(error, "value", ""),
            )
        return (
            self._tr(
                "error_inline_failed",
                "🚫 <b>The inline bot could not show this message.</b>\nDetails are in the logs chat.",
            )
            + f"\n\n<code>{utils.escape_html(str(error))}</code>"
        )

    async def _inline_results(self, query: str):
        username = (await self._app.inline_bot.get_me()).username
        try:
            return await self._app.get_inline_bot_results(username, query)
        except pyrogram.errors.BotInlineDisabled:
            if getattr(self, "_inline_fix_tried", False):
                raise
            self._inline_fix_tried = True
            logger.warning(
                "Inline mode is off for @%s, enabling it via @BotFather", username
            )
            await self.enable_inline(username)
            return await self._app.get_inline_bot_results(username, query)

    async def _invoke_unit(self, unit_id: str, message, reply_to=None):
        """Send a prepared unit through the inline bot and return the sent message

        The unit must already be registered in `_forms`/`_units`; when the
        user picks the result, `_chosen_inline_handler` stores
        `inline_message_id` on it and sets its `future` event.
        """
        unit = self._forms.get(unit_id)
        if unit is None:
            raise ValueError(f"Unknown inline unit: {unit_id}")
        chat_id = message if isinstance(message, int) else utils.get_chat_id(message)
        results = await self._inline_results(unit_id)
        if not getattr(results, "results", None):
            raise RuntimeError("Inline bot returned no results for the unit")
        sent = await self._app.send_inline_bot_result(
            chat_id,
            results.query_id,
            results.results[0].id,
            reply_to_message_id=reply_to,
        )
        unit["chat"] = chat_id
        unit["message_id"] = sent.id
        ttl = unit.get("ttl")
        if isinstance(ttl, int) and ttl > 1_000_000_000:
            delay = ttl - int(time.time())
            if delay > 0:
                asyncio.get_running_loop().call_later(delay, self._expire, unit_id)
        return sent

    async def _edit_rich_inline(
        self,
        inline_message_id: str,
        html: str,
        reply_markup=None,
        form_uid: str | None = None,
        fallback_text: str = "",
    ):
        """Replace an inline message with rich HTML through the Bot API"""
        return await edit(
            fallback_text or html,
            reply_markup,
            self=self,
            form=self._forms.get(form_uid) if form_uid else None,
            form_uid=form_uid,
            inline_message_id=inline_message_id,
            rich_message={"html": html},
        )

    def _resolve_handler(self, handler: str):
        """Resolve a ``ClassName.method`` handler stored by `_generate_markup`"""
        owner_name, _, method_name = handler.partition(".")
        for module in self._all_modules.modules:
            if module.__class__.__name__ == owner_name and hasattr(module, method_name):
                return getattr(module, method_name)
        return None

    def _is_owner(self, user_id: int) -> bool:
        return user_id in (
            self._me,
            database.db.get("shizu.me", "me"),
        ) or user_id in database.db.get("shizu.me", "owners", [])

    async def _inline_handler(self, inline_query: InlineQuery) -> InlineQuery:
        """Handles inline queries"""
        query = inline_query.query.strip()
        cmd, _, args = query.partition(" ")
        func = self._all_modules.inline_handlers.get(cmd.lower()) if query else None
        public = bool(func) and bool(mask_of(func) & EVERYONE)

        if not self._is_owner(inline_query.from_user.id) and not public:
            return await inline_query.answer(
                [
                    InlineQueryResultArticle(
                        id=utils.random_id(),
                        title="Available only to the userbot owner",
                        input_message_content=InputTextMessageContent(
                            message_text="🚸 <b>Unfortunately, this is only available to the userbot owner</b>"
                        ),
                        thumbnail_url="https://cdn-icons-png.flaticon.com/512/7754/7754235.png",
                    )
                ],
                cache_time=0,
            )
        if not query:
            return await self._answer_inline_commands(inline_query)

        if func:
            return await self._run_inline_handler(func, inline_query, args.strip())

        try:
            if self._forms[query].get("type", None) == "form":
                if self._forms[query].get("rich_message") or self._forms[query].get(
                    "rich"
                ):
                    markup = self._generate_markup(query, for_inline_query=True)
                    result = {
                        "type": "article",
                        "id": utils.random_id(),
                        "title": "Shizu",
                        "input_message_content": {
                            "rich_message": self._rich_payload(self._forms[query])
                        },
                    }
                    if markup and markup.inline_keyboard:
                        result["reply_markup"] = markup.model_dump(exclude_none=True)
                    try:
                        return await self.bot(
                            aiogram.methods.AnswerInlineQuery(
                                inline_query_id=inline_query.id,
                                results=[result],
                                cache_time=0,
                                is_personal=True,
                            )
                        )
                    except Exception:
                        logger.warning(
                            "Could not answer inline query with a rich message",
                            exc_info=True,
                        )
                        return await inline_query.answer(
                            [
                                InlineQueryResultArticle(
                                    id=utils.random_id(),
                                    title="Shizu",
                                    input_message_content=InputTextMessageContent(
                                        message_text=self.RICH_BUTTON_RE.sub(
                                            r"\2", self._forms[query]["text"]
                                        ),
                                        parse_mode="HTML",
                                        link_preview_options={"is_disabled": True},
                                    ),
                                    reply_markup=markup,
                                )
                            ],
                            cache_time=0,
                            is_personal=True,
                        )
                photo = self._forms[query].get("photo", None)
                if photo and not str(photo).startswith(("http://", "https://")):
                    return await inline_query.answer(
                        [
                            InlineQueryResultCachedPhoto(
                                id=utils.random_id(),
                                photo_file_id=photo,
                                caption=self._forms[query].get("text", None),
                                parse_mode="HTML",
                                reply_markup=self._generate_markup(
                                    query, for_inline_query=True
                                ),
                            )
                        ],
                        cache_time=0,
                    )
                if photo:
                    return await inline_query.answer(
                        [
                            InlineQueryResultPhoto(
                                id=utils.random_id(),
                                title="Shizu",
                                description="🐙 Shizu Userbot",
                                caption=self._forms[query].get("text", None),
                                parse_mode="HTML",
                                photo_url=self._forms[query].get("photo", None),
                                thumbnail_url=self._forms[query].get("photo", None),
                                reply_markup=self._generate_markup(
                                    query, for_inline_query=True
                                ),
                            )
                        ],
                        cache_time=60,
                    )
                if self._forms[query].get("video", None):
                    return await inline_query.answer(
                        [
                            InlineQueryResultVideo(
                                id=utils.random_id(),
                                title="Shizu",
                                description="🐙 Shizu Userbot",
                                caption=self._forms[query].get("text", None),
                                parse_mode="HTML",
                                video_url=self._forms[query].get("video", None),
                                thumbnail_url=self._forms[query].get("video", None),
                                reply_markup=self._generate_markup(
                                    query, for_inline_query=True
                                ),
                                mime_type="video/mp4",
                            )
                        ],
                        cache_time=60,
                    )
                if self._forms[query].get("gif", None):
                    return await inline_query.answer(
                        [
                            InlineQueryResultGif(
                                id=utils.random_id(),
                                title="Shizu",
                                caption=self._forms[query].get("text", None),
                                parse_mode="HTML",
                                gif_url=self._forms[query].get("gif", None),
                                thumbnail_url=self._forms[query].get("gif", None),
                                reply_markup=self._generate_markup(
                                    query, for_inline_query=True
                                ),
                            )
                        ],
                        cache_time=60,
                    )
                if self._forms[query].get("audio", None):
                    return await inline_query.answer(
                        [
                            InlineQueryResultAudio(
                                id=utils.random_id(),
                                title=self._forms[query].get("audio_title") or "Shizu",
                                performer=self._forms[query].get("audio_performer"),
                                caption=self._forms[query].get("text", None),
                                parse_mode="HTML",
                                audio_url=self._forms[query].get("audio", None),
                                reply_markup=self._generate_markup(
                                    query, for_inline_query=True
                                ),
                            )
                        ],
                        cache_time=60,
                    )

                return await inline_query.answer(
                    [
                        InlineQueryResultArticle(
                            id=utils.random_id(),
                            title="Shizu",
                            input_message_content=InputTextMessageContent(
                                message_text=self._forms[query]["text"],
                                parse_mode="HTML",
                                link_preview_options={"is_disabled": True},
                            ),
                            reply_markup=self._generate_markup(
                                query, for_inline_query=True
                            ),
                        )
                    ],
                    cache_time=60,
                )
            if self._forms[query].get("type", None) == "list":
                return await inline_query.answer(
                    [
                        InlineQueryResultArticle(
                            id=utils.rand(20),
                            title="Shizu",
                            input_message_content=InputTextMessageContent(
                                message_text=self._forms[query].get(
                                    "text",
                                    self._forms[query].get("strings", ["..."])[0],
                                ),
                                parse_mode="HTML",
                                link_preview_options={"is_disabled": True},
                            ),
                            reply_markup=self._generate_markup(
                                query, for_inline_query=True
                            ),
                        )
                    ],
                    cache_time=60,
                )
            if self._forms[query].get("type", None) == "gallery":
                return await inline_query.answer(
                    [
                        InlineQueryResultArticle(
                            id=utils.rand(20),
                            title="Shizu",
                            input_message_content=InputTextMessageContent(
                                message_text=self._forms[query].get("text", None) or "",
                                parse_mode="HTML",
                                link_preview_options={"is_disabled": True},
                            ),
                            reply_markup=self._generate_markup(
                                query, for_inline_query=True
                            ),
                        )
                    ],
                    cache_time=60,
                )
        except KeyError:
            for form, button in self._input_buttons(query.split()[0]):
                if inline_query.from_user.id in [self._me] + form.get(
                    "always_allow", []
                ) + self._db.get("shizu.me", "owners", []):
                    await inline_query.answer(
                        [
                            InlineQueryResultArticle(
                                id=utils.rand(20),
                                title=button["input"],
                                description="⚠️ Please do not remove the identifier!",
                                input_message_content=InputTextMessageContent(
                                    message_text="🔄 <b>Just ignore this message...</b>\n"
                                    "<i>This message will be deleted...</i>",
                                    parse_mode="HTML",
                                    link_preview_options={"is_disabled": True},
                                ),
                            )
                        ],
                        cache_time=60,
                    )

                    return

            return await self._answer_inline_commands(inline_query, cmd)

    async def _run_inline_handler(self, func, inline_query: InlineQuery, args: str):
        inline_query.args = args
        try:
            params = [
                p
                for p in inspect.signature(func).parameters.values()
                if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
            ]
        except (TypeError, ValueError):
            params = []
        try:
            if getattr(func.__self__, "m__telethon", False) or len(params) == 1:
                result = await func(inline_query)
            elif len(params) >= 3 and params[2].name == "args":
                result = await func(self._app, inline_query, args)
            else:
                result = await func(self._app, inline_query)
        except Exception as error:
            logger.exception(
                "Inline handler %s failed", getattr(func, "__name__", func)
            )
            with contextlib.suppress(Exception):
                await inline_query.answer(
                    [
                        InlineQueryResultArticle(
                            id=utils.random_id(),
                            title=self._tr("inline_error_title", "🚫 Error"),
                            description=str(error)[:100],
                            input_message_content=InputTextMessageContent(
                                self._tr(
                                    "inline_command_failed",
                                    "🚫 <b>Inline command failed:</b>",
                                )
                                + f" <code>{utils.escape_html(str(error))}</code>",
                                "HTML",
                            ),
                        )
                    ],
                    cache_time=0,
                    is_personal=True,
                )
            return
        if result:
            await self._answer_results(inline_query, result)

    async def _answer_results(self, inline_query: InlineQuery, result) -> None:
        """Answer an inline query with result dicts returned by a handler"""
        items = [result] if isinstance(result, dict) else list(result)
        answers = []
        for item in items[:50]:
            markup = item.get("reply_markup")
            if isinstance(markup, dict):
                markup = [[markup]]
            elif markup and isinstance(markup[0], dict):
                markup = [markup]
            keyboard = self._generate_markup(markup) if markup else None
            text = self.sanitise_text(
                item.get("message") or item.get("caption") or item.get("title", "")
            )
            common = {"id": utils.random_id(), "reply_markup": keyboard}
            if item.get("photo"):
                answers.append(
                    InlineQueryResultPhoto(
                        photo_url=item["photo"],
                        thumbnail_url=item.get("thumb") or item["photo"],
                        title=item.get("title"),
                        description=item.get("description"),
                        caption=text,
                        parse_mode="HTML",
                        **common,
                    )
                )
            elif item.get("gif"):
                answers.append(
                    InlineQueryResultGif(
                        gif_url=item["gif"],
                        thumbnail_url=item.get("thumb") or item["gif"],
                        title=item.get("title"),
                        caption=text,
                        parse_mode="HTML",
                        **common,
                    )
                )
            else:
                answers.append(
                    InlineQueryResultArticle(
                        title=item.get("title", "Shizu"),
                        description=item.get("description"),
                        input_message_content=InputTextMessageContent(
                            message_text=text,
                            parse_mode="HTML",
                            link_preview_options={"is_disabled": True},
                        ),
                        thumbnail_url=item.get("thumb"),
                        **common,
                    )
                )
        await inline_query.answer(answers, cache_time=0, is_personal=True)

    async def _answer_inline_commands(
        self, inline_query: InlineQuery, prefix: str = ""
    ) -> None:
        """Answers with inline commands starting with prefix"""
        tr = Translator(self._app, self._db).gettext
        username = (await self.bot.me).username
        results = []

        for command, func in self._all_modules.inline_handlers.items():
            if not command.startswith(prefix.lower()) or not await self._check_filters(
                func, func.__self__, inline_query
            ):
                continue

            doc = html.unescape(re.sub(r"<[^>]+>", "", func.__doc__ or "")).strip()
            results.append(
                InlineQueryResultArticle(
                    id=utils.random_id(),
                    title=command,
                    description=doc or tr("shizu.bot.inline_no_description"),
                    input_message_content=InputTextMessageContent(
                        message_text=f"💬 <code>@{username} {command}</code>\n{utils.escape_html(doc)}",
                        parse_mode="HTML",
                    ),
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text=tr("shizu.bot.inline_run"),
                                    switch_inline_query_current_chat=f"{command} ",
                                )
                            ]
                        ]
                    ),
                    thumbnail_url="https://cdn-icons-png.flaticon.com/512/5278/5278692.png",
                )
            )

        if not results:
            results.append(
                InlineQueryResultArticle(
                    id=utils.random_id(),
                    title=tr("shizu.bot.inline_no_commands"),
                    input_message_content=InputTextMessageContent(
                        message_text=tr("shizu.bot.inline_no_commands")
                    ),
                    thumbnail_url="https://cdn-icons-png.flaticon.com/512/2190/2190577.png",
                )
            )

        await inline_query.answer(results[:50], cache_time=0)

    def _generate_markup(
        self, form_uid: str | list, for_inline_query: bool = False
    ) -> InlineKeyboardMarkup:
        """Generate markup for form

        Args:
            form_uid: Form ID or list of buttons
            for_inline_query: If True, filters out buttons that are not allowed in inline query results
        """
        if isinstance(form_uid, str):
            stored = self._forms.get(form_uid, {})
            if isinstance(stored.get("buttons"), InlineKeyboardMarkup):
                return stored["buttons"]
            rows_source = stored.get("buttons") or []
        elif isinstance(form_uid, InlineKeyboardMarkup):
            return form_uid
        else:
            rows_source = form_uid or []

        markup_rows: list[list[InlineKeyboardButton]] = []

        for row in rows_source:
            for button in row:
                if "callback" in button and not isinstance(button["callback"], str):
                    func = button["callback"]
                    button["_callback"] = func

                if "callback" in button and "_callback_data" not in button:
                    button["_callback_data"] = utils.rand(self.CALLBACK_ID_SIZE)
                    self._custom_map[button["_callback_data"]] = button
                    if len(self._custom_map) > self.CUSTOM_MAP_LIMIT:
                        for stale in list(self._custom_map)[
                            : self.CUSTOM_MAP_LIMIT // 2
                        ]:
                            del self._custom_map[stale]

                if "handler" in button and not isinstance(button["handler"], str):
                    func = button["handler"]
                    try:
                        button["handler"] = (
                            f"{func.__self__.__class__.__name__}.{func.__func__.__name__}"
                        )
                    except Exception:
                        logger.exception(
                            "Error while building markup! "
                            "You probably passed a wrong type "
                            "to the `handler` field. Contact "
                            "the module developer."
                        )
                        return None

                if "input" in button and "_switch_query" not in button:
                    button["_switch_query"] = utils.rand(10)
                    self._custom_map[button["_switch_query"]] = button

        for row in rows_source:
            line: list[InlineKeyboardButton] = []
            for button in row:
                if "ref" in button:
                    continue
                try:
                    if "url" in button:
                        line.append(
                            InlineKeyboardButton(
                                text=button["text"],
                                url=button["url"],
                            )
                        )
                    elif "callback" in button:
                        line.append(
                            InlineKeyboardButton(
                                text=button["text"],
                                callback_data=button["_callback_data"],
                            )
                        )
                    elif "input" in button:
                        line.append(
                            InlineKeyboardButton(
                                text=button["text"],
                                switch_inline_query_current_chat=button["_switch_query"]
                                + " ",
                            )
                        )
                    elif "data" in button:
                        line.append(
                            InlineKeyboardButton(
                                text=button["text"], callback_data=button["data"]
                            )
                        )
                    elif for_inline_query:
                        logger.warning(
                            f"Button skipped in inline query result (not allowed): {button}"
                        )
                        continue
                    else:
                        logger.warning(
                            "Button was not added to the "
                            "form because it is not structured "
                            f"properly. {button}"
                        )
                except KeyError:
                    logger.exception(
                        "Error while building markup! You probably "
                        "passed a wrong type combination for a button. "
                        "Contact the module developer."
                    )
                    return None

            if line:
                markup_rows.append(line)

        return InlineKeyboardMarkup(inline_keyboard=markup_rows)

    RICH_BUTTON_RE = re.compile(
        r'<tg-button\s+ref="([^"]+)"\s*>(.*?)</tg-button>', re.DOTALL
    )

    def _rich_payload(self, form: dict) -> dict:
        if form.get("rich_message") is None:
            return {"html": self._rich_html(form)}
        if isinstance(form["rich_message"], str):
            return {"html": form["rich_message"]}
        payload = as_dict(form["rich_message"])
        if "html" in payload:
            payload["html"] = self._rich_html(form, payload["html"])
        return payload

    def _rich_html(self, form: dict, text: str | None = None) -> str:
        refs = {
            button["ref"]: button
            for button in array_sum(form.get("buttons", []))
            if "ref" in button
        }

        def render(match: re.Match) -> str:
            ref, label = match.groups()
            button = refs.get(ref)
            if button is None:
                logger.warning(f"Rich form has no button with ref {ref!r}")
                return label

            if "url" in button:
                attrs = f'type="url" url="{html.escape(button["url"])}"'
            elif "_callback_data" in button or "data" in button:
                data = button.get("_callback_data") or button["data"]
                attrs = f'type="callback_data" data="{html.escape(data)}"'
            elif "_switch_query" in button:
                query = html.escape(button["_switch_query"] + " ")
                attrs = f'type="switch_inline_query_current_chat" query="{query}"'
            else:
                logger.warning(f"Rich button {ref!r} must have url or callback")
                return label

            if button.get("style"):
                attrs += f' style="{html.escape(button["style"])}"'

            return f"<tg-button {attrs}>{label}</tg-button>"

        return self.RICH_BUTTON_RE.sub(render, form["text"] if text is None else text)

    async def _callback_query_handler(
        self, query: CallbackQuery, reply_markup: list[list[dict]] = None
    ) -> None:
        """Callback query handler (button presses)"""
        if reply_markup is None:
            reply_markup = []

        for mod in self._all_modules.modules:
            if (
                not hasattr(mod, "callback_handlers")
                or not isinstance(mod.callback_handlers, dict)
                or not mod.callback_handlers
            ):
                continue

            for query_func in mod.callback_handlers.values():
                try:
                    object.__setattr__(
                        query, "edit", functools.partial(edit, self=self, query=query)
                    )
                    await query_func(query)
                except Exception:
                    logger.exception("Error on running callback watcher!")
                    await query.answer(
                        "An error occurred while processing the request. See the logs for details",
                        show_alert=True,
                    )

        for form_uid, form in self._forms.copy().items():
            if not form.get("buttons", False) or isinstance(
                form["buttons"], InlineKeyboardMarkup
            ):
                continue

            for button in array_sum(form.get("buttons", [])):
                if button.get("_callback_data", None) == query.data:
                    if (
                        form["force_me"]
                        and query.from_user.id != self._me
                        and (
                            query.from_user.id
                            not in (
                                form["always_allow"]
                                + self._db.get("shizu.me", "owners", [])
                                + [self._me]
                            )
                        )
                    ):
                        await query.answer(
                            self._tr(
                                "not_allowed",
                                "🚫 You are not allowed to press this button!",
                            )
                        )
                        return

                    if query.inline_message_id:
                        form["inline_message_id"] = query.inline_message_id

                    for name, value in (
                        (
                            "edit",
                            functools.partial(
                                edit,
                                self=self,
                                query=query,
                                form=form,
                                form_uid=form_uid,
                            ),
                        ),
                        (
                            "delete",
                            functools.partial(
                                delete, self=self, form=form, form_uid=form_uid
                            ),
                        ),
                    ):
                        object.__setattr__(query, name, value)

                    object.__setattr__(query, "form", {"id": form_uid, **form})

                    try:
                        return await button["_callback"](
                            query,
                            *button.get("args", []),
                            **button.get("kwargs", {}),
                        )
                    except Exception:
                        logger.exception("Error on running callback watcher!")
                        await query.answer(
                            "An error occurred while "
                            "processing the request. "
                            "See the logs for details",
                            show_alert=True,
                        )
                        return

                    del self._forms[form_uid]

        if query.data in self._custom_map:
            if (
                self._custom_map[query.data].get("force_me", None)
                and query.from_user.id != self._me
                and query.from_user.id
                not in (self._db.get("shizu.me", "owners", []) + [self._me])
            ):
                await query.answer(
                    self._tr(
                        "not_allowed", "🚫 You are not allowed to press this button!"
                    )
                )
                return

            button = self._custom_map[query.data]
            if "handler" in button:
                handler = button["handler"]
                if isinstance(handler, str):
                    handler = self._resolve_handler(handler)
                if callable(handler):
                    if query.inline_message_id and button.get("form_uid"):
                        stored = self._forms.get(button["form_uid"])
                        if stored is not None:
                            stored["inline_message_id"] = query.inline_message_id
                    return await handler(
                        query,
                        *button.get("args", ()),
                        **button.get("kwargs", {}),
                    )
            object.__setattr__(
                query, "edit", functools.partial(edit, self=self, query=query)
            )
            try:
                await button["_callback"](
                    query,
                    *button.get("args", []),
                    **button.get("kwargs", {}),
                )
            except Exception:
                logger.exception("Error on running callback watcher!")
                await query.answer(
                    "An error occurred while processing the request. See the logs for details",
                    show_alert=True,
                )
            return

        data = query.data or ""
        if len(data) == self.CALLBACK_ID_SIZE and data.isalnum():
            with contextlib.suppress(Exception):
                await query.answer(
                    self._tr("button_expired", "⌛️ This button has expired")
                )

    async def _chosen_inline_handler(
        self, chosen_inline_query: aiogram.types.ChosenInlineResult
    ) -> None:
        unit = (
            self._forms.get(chosen_inline_query.query)
            if chosen_inline_query.query
            else None
        )
        if unit is not None and unit.get("future") is not None:
            unit["inline_message_id"] = chosen_inline_query.inline_message_id
            with contextlib.suppress(Exception):
                unit["future"].set()
            return

        query = chosen_inline_query.query

        for form, button in self._input_buttons(
            query.split()[0] if query.split() else ""
        ):
            if chosen_inline_query.from_user.id in [self._me] + form.get(
                "always_allow", []
            ) + self._db.get("shizu.me", "owners", []):
                query = query.split(maxsplit=1)[1] if len(query.split()) > 1 else ""

                call = InlineCall()
                call.inline_message_id = chosen_inline_query.inline_message_id
                object.__setattr__(call, "answer", self._no_answer)
                object.__setattr__(
                    call,
                    "edit",
                    functools.partial(
                        edit,
                        self=self,
                        query=chosen_inline_query,
                        form=form,
                        form_uid=form.get("uid"),
                    ),
                )

                owner_name, method_name = button["handler"].split(".")
                for module in self._all_modules.modules:
                    if module.__class__.__name__ == owner_name and hasattr(
                        module, method_name
                    ):
                        try:
                            return await getattr(module, method_name)(
                                call,
                                query,
                                *button.get("args", []),
                                **button.get("kwargs", {}),
                            )
                        except Exception:
                            logger.exception(
                                "Input handler %s failed", button["handler"]
                            )
                            with contextlib.suppress(Exception):
                                await call.edit(
                                    self._tr(
                                        "input_failed",
                                        "🚫 <b>Could not process the input.</b> See the logs for details.",
                                    )
                                )
                            return

    async def form(
        self,
        text: str,
        message: Message | int,
        reply_markup: list[list[dict]] = None,
        force_me: bool = True,
        prev: bool = True,
        msg_id: int = None,
        always_allow: list[int] = None,
        ttl: int | bool = False,
        photo: str = None,
        video: str = None,
        gif: str = None,
        audio: str = None,
        rich_message: dict = None,
        rich: bool = False,
        **kwargs,
    ) -> str | bool:
        """Creates inline form with callback

        Args:
                text
                        Content of inline form. HTML markdown supported

                message
                        Where to send inline. Can be either `Message` or `int`

                reply_markup
                        List of buttons to insert in markup. List of dicts with
                        keys: text, callback

                force_me
                        Either this form buttons must be pressed only by owner scope or no

                always_allow
                        Users, that are allowed to press buttons in addition to previous rules
                reply_to_message_id
                        Message to reply to

                rich_message
                        Raw InputRichMessage payload for Telegram Bot API 10.2+

                rich
                        Send `text` as rich HTML. Buttons with a `ref` key are placed
                        inside the text at `<tg-button ref="...">label</tg-button>`
                        instead of the keyboard. Optional `style`: danger, success,
                        primary or link (link is for callback buttons only)

                disable_security, manual_security, silent
                        Hikka options: anyone may press the buttons / no loading message
        """
        disable_security = kwargs.pop("disable_security", False)
        manual_security = kwargs.pop("manual_security", False)
        silent = kwargs.pop("silent", False)
        rich_routed = kwargs.pop("_rich_routed", False)
        if disable_security or manual_security:
            force_me = False

        if reply_markup is None:
            reply_markup = []

        if always_allow is None:
            always_allow = []

        if reply_markup is None:
            reply_markup = []
        elif isinstance(reply_markup, dict):
            reply_markup = [[reply_markup]]
        elif reply_markup and isinstance(reply_markup[0], dict):
            reply_markup = [reply_markup]

        if isinstance(audio, dict):
            kwargs.setdefault("audio_title", audio.get("title"))
            kwargs.setdefault("audio_performer", audio.get("performer"))
            audio = audio.get("url")

        if not isinstance(text, str):
            logger.error("Invalid type for `text`")
            return False

        text = self.sanitise_text(text)

        if not isinstance(reply_markup, list):
            logger.error("Invalid type for `reply_markup`")
            return False

        if not all(
            all(isinstance(button, dict) for button in row) for row in reply_markup
        ):
            logger.error("Invalid type for one of the buttons. It must be `dict`")
            return False

        if not all(
            all(
                "url" in button
                or "callback" in button
                or "input" in button
                or "data" in button
                for button in row
            )
            for row in reply_markup
        ):
            logger.error(
                "Invalid button specified. "
                "Button must contain one of the following fields:\n"
                "  - `url`\n"
                "  - `callback`\n"
                "  - `input`\n"
                "  - `data`"
            )
            return False

        if not isinstance(force_me, bool):
            logger.error("Invalid type for `force_me`")
            return False

        if not isinstance(always_allow, list):
            logger.error("Invalid type for `always_allow`")
            return False

        if not isinstance(ttl, int) and ttl:
            logger.error("Invalid type for `ttl`")
            return False

        chat_id = (
            message if isinstance(message, int) else getattr(message, "chat_id", None)
        )
        if chat_id is None:
            chat_id = getattr(getattr(message, "chat", None), "id", None)
        if chat_id is None:
            logger.error("Cannot determine chat for inline form")
            return False

        if (rich or rich_message) and not rich_routed and not needs_bot(reply_markup):
            payload = rich_message or {
                "html": self._rich_html({"text": text, "buttons": reply_markup})
            }
            result = await send_rich(
                message,
                payload,
                text,
                app=self._app,
                inline=self,
                reply_markup=[
                    [button for button in row if "ref" not in button]
                    for row in reply_markup
                ],
                reply_to_message_id=msg_id,
                prev=prev,
                force_me=force_me,
                always_allow=always_allow,
                ttl=ttl,
                silent=silent,
            )
            if isinstance(result, str):
                return result
            if result is None:
                return False
            form_uid = utils.rand(30)
            self._forms[form_uid] = {
                "type": "form",
                "uid": form_uid,
                "text": text,
                "buttons": reply_markup,
                "force_me": force_me,
                "always_allow": always_allow,
                "chat": chat_id,
                "message_id": result.id,
            }
            if ttl:
                asyncio.get_running_loop().call_later(ttl, self._expire, form_uid)
            return form_uid

        form_uid = utils.rand(30)

        self._forms[form_uid] = {
            "type": "form",
            "text": text,
            "buttons": reply_markup,
            "force_me": force_me,
            "always_allow": always_allow,
            "chat": None,
            "message_id": None,
            "uid": form_uid,
            **({"photo": photo} if photo else {}),
            **({"video": video} if video else {}),
            **({"gif": gif} if gif else {}),
            **({"audio": audio} if audio else {}),
            **(
                {"audio_title": kwargs["audio_title"]}
                if kwargs.get("audio_title")
                else {}
            ),
            **(
                {"audio_performer": kwargs["audio_performer"]}
                if kwargs.get("audio_performer")
                else {}
            ),
            **({"rich_message": rich_message} if rich_message else {}),
            **({"rich": True} if rich else {}),
        }

        if isinstance(message, pyrogram.types.Message) and prev and not silent:
            sender_id = getattr(message.from_user, "id", None)
            if sender_id is None and getattr(message, "outgoing", False):
                sender_id = self._me
            if sender_id != self._me:
                soo = await message.reply("🐙 Loading inline form...")
            else:
                soo = await message.edit("🐙")
        else:
            soo = None
        anchor = None
        try:
            if (
                (rich or rich_message)
                and not msg_id
                and str(chat_id).startswith("-100")
            ):
                anchor = soo or await self._app.send_message(chat_id, "🐙")
            results = await self._inline_results(form_uid)
            q = await self._app.send_inline_bot_result(
                chat_id,
                results.query_id,
                results.results[0].id,
                reply_to_message_id=msg_id or (anchor.id if anchor else None),
            )
            if anchor is not None and anchor is not soo:
                await self._app.delete_messages(anchor.chat.id, anchor.id)
            if soo:
                await self._app.delete_messages(soo.chat.id, soo.id)
            elif (
                prev and hasattr(message, "chat_id") and getattr(message, "out", False)
            ):
                with contextlib.suppress(Exception):
                    await message.delete()
        except Exception as erro:
            msg = self._inline_error_text(erro)
            if getattr(erro, "ID", None) in self.INLINE_ERRORS:
                logger.warning("Inline form failed: %s", erro)
            else:
                item = lo.CustomException.from_exc_info(*sys.exc_info())
                exc = item.message + "\n\n" + item.full_stack

                log_message = "🚫 <b>Inline bot invoke failed!</b>\n\n" + f"{(exc)}"

                with contextlib.suppress(Exception):
                    await self._app.bot.send_message(
                        self._db.get("shizu.chat", "logs", None), log_message
                    )

            del self._forms[form_uid]
            if anchor is not None and anchor is not soo:
                with contextlib.suppress(Exception):
                    await self._app.delete_messages(anchor.chat.id, anchor.id)
            if soo:
                await soo.edit(msg)
            elif hasattr(message, "chat_id") and hasattr(message, "respond"):
                await (message.edit if message.out else message.respond)(msg)
            else:
                await self._app.send_message(chat_id, msg)

            return False
        self._forms[form_uid]["chat"] = chat_id
        self._forms[form_uid]["message_id"] = q.id
        if ttl:
            asyncio.get_running_loop().call_later(ttl, self._expire, form_uid)

        if isinstance(message, Message):
            await message.delete()

        return form_uid

    def build_pagination(
        self,
        callback,
        total_pages: int,
        unit_id: str | None = None,
        current_page: int | None = None,
        args: tuple = (),
    ) -> list[list[dict]]:
        if current_page is None:
            current_page = self._forms[unit_id]["current_index"] + 1

        n, c = total_pages, current_page

        if n <= 1:
            return []

        if n <= 5:
            pages = [(str(p), p) for p in range(1, n + 1)]
        elif c <= 3:
            pages = [(str(p), p) for p in range(1, 4)] + [("4 ›", 4), (f"{n} »", n)]
        elif c > n - 3:
            pages = [("« 1", 1), (f"‹ {n - 3}", n - 3)] + [
                (str(p), p) for p in range(n - 2, n + 1)
            ]
        else:
            pages = [
                ("« 1", 1),
                (f"‹ {c - 1}", c - 1),
                (str(c), c),
                (f"{c + 1} ›", c + 1),
                (f"{n} »", n),
            ]

        return [
            [
                {
                    "text": f"· {p} ·" if p == c else text,
                    "callback": callback,
                    "args": (*args, p - 1),
                }
                for text, p in pages
            ]
        ]

    async def list(
        self,
        message: Message | int,
        strings: list[str],
        prev: bool = True,
        *,
        force_me: bool | None = True,
        always_allow: list | None = None,
        custom_buttons: list[list[dict]] | None = None,
        silent: bool = False,
        disable_security: bool = False,
        **kwargs,
    ) -> str | bool:
        """
        Send inline list to chat
        :param message: Where to send list. Can be either `Message` or chat id
        :param strings: List of strings, which should become inline list
        :param force_me: Either this list buttons must be pressed only by owner scope or no
        :param always_allow: Users, that are allowed to press buttons in addition to previous rules
        :param custom_buttons: Buttons to add above the pagination
        :param silent: Don't show "Loading inline list..." message
        :param disable_security: Allow anyone to press the buttons
        :return: List id if sent, otherwise `False`
        """
        if not isinstance(strings, list) or not strings:
            logger.error("Invalid type for `strings`")
            return False

        if always_allow and not isinstance(always_allow, list):
            logger.error("Invalid type for `always_allow`")
            return False

        unit_id = utils.rand(16)
        self._forms[unit_id] = {
            "type": "list",
            "uid": unit_id,
            "chat": None,
            "message_id": None,
            "strings": [self.sanitise_text(string) for string in strings],
            "current_index": 0,
            "custom_buttons": custom_buttons or [],
            "force_me": bool(force_me) and not disable_security,
            "always_allow": always_allow or [],
        }
        self._forms[unit_id]["buttons"] = self._list_buttons(unit_id)

        chat_id = (
            message if isinstance(message, int) else getattr(message, "chat_id", None)
        )
        if chat_id is None:
            chat_id = message.chat.id
        is_pyrogram = isinstance(message, pyrogram.types.Message)

        if is_pyrogram and prev and not silent:
            with contextlib.suppress(Exception):
                await message.edit("🐙 Loading inline list...")

        try:
            results = await self._inline_results(unit_id)
            q = await self._app.send_inline_bot_result(
                chat_id, results.query_id, results.results[0].id
            )
        except Exception as e:
            if getattr(e, "ID", None) in self.INLINE_ERRORS:
                logger.warning("Inline list failed: %s", e)
            else:
                logger.exception("Can't send list")
            msg = self._inline_error_text(e)

            del self._forms[unit_id]
            if is_pyrogram:
                await (message.edit if message.outgoing else message.reply)(msg)
            elif hasattr(message, "respond"):
                await (message.edit if message.out else message.respond)(msg)
            else:
                await self._app.send_message(chat_id, msg)

            return False

        self._forms[unit_id]["chat"] = chat_id
        self._forms[unit_id]["message_id"] = q.id

        if (is_pyrogram and message.outgoing) or getattr(message, "out", False):
            with contextlib.suppress(Exception):
                await message.delete()

        return unit_id

    def _list_buttons(self, unit_id: str) -> builtins.list[builtins.list[dict]]:
        form = self._forms[unit_id]
        return (
            form["custom_buttons"]
            + self.build_pagination(
                self._list_page, len(form["strings"]), unit_id, args=(unit_id,)
            )
            + [
                [
                    {
                        "text": "🔻 Close",
                        "callback": self._list_page,
                        "args": (unit_id, "close"),
                    }
                ]
            ]
        )

    async def _list_page(self, call: CallbackQuery, unit_id: str, page: int | str):
        form = self._forms.get(unit_id)
        if not form:
            return await call.answer("⌛️ Expired", show_alert=True)

        if page == "close":
            if not await call.delete():
                await call.answer("Can't delete this message", show_alert=True)
            return

        if page == form["current_index"]:
            return await call.answer()

        form["current_index"] = page
        form["buttons"] = self._list_buttons(unit_id)

        try:
            await self.bot.edit_message_text(
                inline_message_id=call.inline_message_id,
                text=form["strings"][page],
                reply_markup=self._generate_markup(unit_id),
                link_preview_options={"is_disabled": True},
            )
            await call.answer()
        except aiogram.exceptions.TelegramRetryAfter as e:
            await call.answer(
                f"Got FloodWait. Wait for {e.retry_after} seconds", show_alert=True
            )
        except Exception:
            logger.exception("Exception while trying to edit list")
            await call.answer("Error occurred", show_alert=True)
