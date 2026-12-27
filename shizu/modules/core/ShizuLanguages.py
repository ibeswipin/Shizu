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


# meta banner: https://github.com/ibeswipin/Shizu/raw/refs/heads/beta/assets/banners/ShizuLanguages.png

import os
import shutil

from shizu import loader, translator, utils


@loader.module("ShizuLanguages", "hikamoru", 1.0)
class ShizuLanguages(loader.Module):
    """Change the Shizu language"""

    strings = {}

    async def loadlgpackcmd(self, app, message):
        """Load a language pack (reply to a .json file with the language code)"""
        reply = message.reply_to_message
        args = utils.get_args_raw(message)

        if not reply or not reply.document:
            await utils.answer(message, self.strings("reply_to"))
            return

        if not reply.document.file_name.endswith(".json"):
            await utils.answer(message, self.strings("must_be_json"))
            return

        if not args:
            await utils.answer(message, self.strings("specify_lang"))
            return

        # The code is one token of two letters; the old length check counted
        # the whole raw argument, so "uzb" or "ru " were rejected by mistake.
        codes = args.strip().lower().split()
        if len(codes) != 1 or len(codes[0]) != 2 or not codes[0].isalpha():
            await utils.answer(message, self.strings("incorrect_language"))
            return
        lang = codes[0]

        await message.answer(self.strings("downloading"))
        mm = await app.download_media(reply, f"{lang}.json")
        check_dir = f"{utils.get_base_dir()}/langpacks"
        if not os.path.exists(check_dir):
            os.makedirs(check_dir, exist_ok=True)
        langpack_path = f"{check_dir}/{lang}.json"
        shutil.move(mm, langpack_path)

        # _load_langpack is an lru_cache shared by every Translator instance,
        # including the one behind self.strings. Without clearing it, a
        # replaced pack stayed stale in cache and the bot kept the old strings
        # until a restart.
        translator.Translator._load_langpack.cache_clear()
        tr = translator.Translator(app, self.db)
        await tr.init()
        await message.answer(
            self.strings("language_saved").format(self._flag(lang))
        )

    FLAGS = {"en": "🇬🇧", "ru": "🇷🇺", "uz": "🇺🇿"}

    def _flag(self, lang: str) -> str:
        return self.FLAGS.get(lang) or utils.get_lang_flag(lang)

    @staticmethod
    def _available() -> list:
        folder = f"{utils.get_base_dir()}/langpacks"
        if not os.path.isdir(folder):
            return ["en"]
        return sorted(
            name[:-5] for name in os.listdir(folder) if name.endswith(".json")
        )

    @loader.command(aliases=["setlang", "langs"])
    async def lang(self, app, message):
        """[code] - Choose the language, or set it by its code"""
        args = utils.get_args_raw(message).strip().lower()
        if args:
            if any(len(code) != 2 for code in args.split()):
                return await utils.answer(message, self.strings("incorrect_language"))
            self.db.set("shizu.me", "lang", args)
            return await message.answer(
                self.strings("language_saved").format(self._flag(args.split()[0]))
            )

        langs = self._available()
        await message.answer(
            "🌍 <b>Available languages:</b>\n"
            + "\n".join(f"{self._flag(lang)} <code>{lang}</code>" for lang in langs),
            reply_markup=utils.chunks(
                [
                    {
                        "text": f"{self._flag(lang)} {lang}",
                        "callback": self.setlang_cb,
                        "args": (lang,),
                    }
                    for lang in langs
                ],
                3,
            ),
        )

    async def setlang_cb(self, app, lang):
        self.db.set("shizu.me", "lang", lang)
        await app.edit(self.strings("language_saved").format(self._flag(lang)))
