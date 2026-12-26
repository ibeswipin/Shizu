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
import logging
import sys
from typing import NoReturn

from aiogram import Bot, Dispatcher, exceptions
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from pyrogram import Client

from shizu import database, types, utils
from shizu.bot.events import Events
from shizu.bot.token_manager import TokenManager
from shizu.health import reporter

with contextlib.suppress(Exception):
    bot = Bot(token=database.db.get("shizu.bot", "token", None), default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()


class BotManager(Events, TokenManager):
    """Bot manager"""

    def __init__(
        self, app: Client, db: database.Database, all_modules: types.ModulesManager
    ) -> None:
        """Initializing a class

        Parameters:
            app (``program.Client`):
        Client

                    db (``database.Database`):
        Database

                    all_modules (`loader.Modules"):
        Modules
        """
        super().__init__()
        self._app = app
        self._app._inline = self
        self._db = db
        self._all_modules = all_modules
        self._forms = {}
        self._markup_ttl = 60 * 60 * 24
        self._custom_map = {}
        self._me = self._db.get("shizu.me", "me", None)
        self._token = self._db.get("shizu.bot", "token", None)
        self.init_complete = False

    async def load(self) -> bool | NoReturn:
        """Loads the bot manager"""
        if not self._token:
            self._token = await self._create_bot()
            if self._token is False:
                error_text = "The userbot needs a bot. Fix the bot creation problem and start the userbot again"
                logging.error(error_text)
                return sys.exit(1)

            self._db.set("shizu.bot", "token", self._token)

        try:
            self.bot = Bot(self._token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
            me = await self.bot.get_me()
        except exceptions.TelegramUnauthorizedError:
            if self._db.get("shizu.bot", "manual_token", False):
                logging.error(
                    "The supplied bot token is invalid. Update shizu.bot.token in db.json and restart Shizu."
                )
                reporter.bind(self._app, None)
                await reporter.send(
                    reporter.BOT_TOKEN.format(
                        "Shizu stopped because it cannot start the bot."
                    ),
                    prefer_userbot=True,
                )
            await self.bot.session.close()
            return sys.exit(1)
            logging.error("Invalid token. Trying to recreate it")

            self._token = None
            self._db.set("shizu.bot", "token", None)
            return await self.load()

        self.bot_username = me.username
        self.bot_id = me.id
        self._db.set("shizu.bot", "username", me.username)

        self._dp = Dispatcher()
        self._dp.message.register(
            self._message_handler, lambda _: True
        )
        self._dp.edited_message.register(
            self._edited_message_handler, lambda _: True
        )
        self._dp.chosen_inline_result.register(
            self._chosen_inline_handler, lambda chosen_inline_query: True
        )
        self._dp.inline_query.register(self._inline_handler, lambda _: True)
        self._dp.callback_query.register(
            self._callback_query_handler, lambda _: True
        )

        utils.spawn(self._dp.start_polling(self.bot, handle_signals=False))

        self.bot.manager = self
        self.init_complete = True
        return True
