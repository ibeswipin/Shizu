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

# meta banner: https://github.com/ibeswipin/Shizu/raw/refs/heads/beta/assets/banners/ShizuEval.png

"""Python evaluator.

``meval`` runs with the module's own globals, which are a *trusted* namespace, so
the egress governor cannot see the code as third-party. That is why the command
is owner-gated by default: anything else is a full account compromise handed to
another user. When the owner does grant it, the caller receives
:class:`shizu.safeproxy.SafeClient` instead of the real client, so it can answer
in the chats it is allowed to reach but cannot export the session, read the
storage or touch the login chat, and the output is redacted before it leaves.
"""

import contextlib
import re
import sys

from meval import meval
from pyrogram import Client, types
from pyrogram.types.messages_and_media.message import Str
from telethon.sessions import StringSession

from shizu import loader, logger, utils
from shizu.besafe import BeSafe
from shizu.safeproxy import SafeClient, wrap
from shizu.security import SecretRedactor


def _eval_gate(client, message) -> bool:
    """Owner-only unless the owner opened eval to the permission system"""
    db = getattr(loader, "_db", None)
    if db is None:
        return True
    user = getattr(message, "from_user", None) or getattr(message, "sender_chat", None)
    if getattr(message, "outgoing", False) or getattr(user, "is_self", False):
        return True
    if not db.get("shizu.security", "eval_owner_only", True):
        return True
    me = db.get("shizu.me", "me", None)
    owners = {me, *(db.get("shizu.me", "owners", []) or [])} - {None}
    return getattr(user, "id", None) in owners


@loader.module(name="ShizuEval", author="hikamoru")
class EvaluatorMod(loader.Module):
    """Execute Python code"""

    strings = {
        "name": "ShizuEval",
        "owner_only": "🛡 <b>Only the owner may run code.</b>\nGrant it per command in the permissions module, or set <code>shizu.security.eval_owner_only</code> to false if you mean it.",
        "denied": "🛡 <b>Refused:</b> <code>{}</code>",
    }

    @loader.command(aliases=["e"])
    async def eval(self, app: Client, message: types.Message):
        """Execute Python code. Usage: e [--lang python|html|curl|...] <code>"""
        # The owner wall is enforced here rather than with @loader.on so a
        # granted non-owner gets the documented refusal instead of silence.
        if not _eval_gate(app, message):
            return await message.answer(self.strings("owner_only"))

        args = message.get_args_raw()

        owner = self._is_owner(message)
        # Owner code runs in this module's trusted namespace with full rights.
        # Granted non-owner code runs in a namespace registered as untrusted, so
        # the egress governor attributes its file/net/proc access and denies it
        # unless the owner granted the module capabilities explicitly.
        base = globals() if owner else self._sandbox_namespace()

        try:
            language = None
            if args.split(maxsplit=1)[:1] == ["--lang"]:
                parts = args.split(maxsplit=2)
                if len(parts) != 3 or not re.fullmatch(
                    r"[A-Za-z][A-Za-z0-9_+.-]{0,31}", parts[1]
                ):
                    raise ValueError("Usage: e --lang <language> <code>")
                _, language, args = parts

            result = await meval(args, base, **self.getattrs(app, message, owner))
            if isinstance(result, Str):
                result = result.html
                language = language or "html"
            language = language or "python"

            return await message.answer(
                "<b>🖥 Code:</b>\n"
                f"<pre language='python'>{utils.escape_html(args)}</pre>\n\n"
                f"✅ <b>Result:</b>\n"
                f"<pre language='{language}'>"
                f"{utils.escape_html(await self.censor(app, str(result)))}</pre>",
            )
        except Exception:
            item = logger.CustomException.from_exc_info(*sys.exc_info())
            lines = item.full_stack.splitlines()
            exc = (
                "\n\n"
                + "\n".join(lines[:-1])
                + "\n\n"
                + "😵 "
                + (lines[-1] if lines else item.message)
            )
            exc = await self.censor(app, exc)
            return await message.answer(
                "<b>🖥 Code:</b>\n"
                f"<pre language='python'>{utils.escape_html(args)}</pre>\n\n"
                "🚫 <b>Result:</b>\n"
                f"<pre language='error'>{utils.escape_html(exc)}</pre>",
            )

    async def _sessions(self, app: Client) -> list:
        if getattr(self, "_session_strings", None) is None:
            sessions = []
            with contextlib.suppress(Exception):
                sessions.append(await app.export_session_string())
            with contextlib.suppress(Exception):
                client = getattr(app, "tl", None)
                # Mask credentials even when the connection is temporarily down.
                if getattr(client, "connection_state", None) is not None:
                    sessions.append(StringSession.save(client.session))
            self._session_strings = [s for s in sessions if s]
        return self._session_strings

    async def censor(self, app: Client, text: str) -> str:
        """Redact every credential the run could have printed.

        The old version replaced only the two session strings and the bot token,
        so ``api_hash``, the raw ``auth_key`` and anything the secret redactor
        already knew escaped. ``SecretRedactor`` is the same filter the logs use,
        so output and journal cannot disagree about what is sensitive.
        """
        for session in await self._sessions(app):
            text = text.replace(session, "StringSession(**************************)")

        if token := self.db.get("shizu.bot", "token", None):
            text = text.replace(token, f"{token.split(':')[0]}:{'*' * 26}")

        return SecretRedactor.text(text)

    def _is_owner(self, message: types.Message) -> bool:
        me = self.db.get("shizu.me", "me", None)
        user = getattr(message, "from_user", None) or getattr(message, "sender_chat", None)
        if getattr(message, "outgoing", False) or getattr(user, "is_self", False):
            return True
        owners = {me, *(self.db.get("shizu.me", "owners", []) or [])} - {None}
        return getattr(user, "id", None) in owners

    def _sandbox_namespace(self) -> dict:
        """An untrusted globals dict for granted non-owner code.

        Registered with BeSafe under a pseudo-module name so the egress governor
        can attribute — and therefore deny — the file, network and process access
        the code performs. Built-ins stay intact; the wall is the governor, not a
        castrated ``__builtins__`` (which ``__import__``/``globals()`` escapes).
        """
        import types as _types

        name = "shizu.modules.EvalSandbox"
        existing = sys.modules.get(name)
        if existing is not None:
            return existing.__dict__
        sandbox = _types.ModuleType(name)
        sandbox.__name__ = name
        sandbox.__package__ = "shizu.modules"
        sandbox.__builtins__ = sys.modules["builtins"]
        sys.modules[name] = sandbox
        BeSafe.register_namespace(sandbox, trusted=False)
        return sandbox.__dict__

    def getattrs(self, app: Client, message: types.Message, owner: bool | None = None):
        reply = message.reply_to_message
        if isinstance(reply, types.Message):
            reply.text = utils.get_message_text(reply)
            reply.caption = utils.get_message_text(reply, caption=True)

        if owner is None:
            owner = self._is_owner(message)
        # A granted non-owner runs against the facade: it can answer in the chats
        # the policy allows, and the session, storage, raw invoke and the login
        # chat are physically absent rather than filtered.
        client = app if owner else wrap(app, name="eval")
        # SECURITY: self is NEVER exposed to non-owners. Through self, code can
        # access self.db (full database), self.app (real client), self.bot, etc.
        attributes = {
            "self": self if owner else None,
            "db": self.db if owner else None,
            "app": client,
            "c": client,
            "client": client,
            "bot": client,
            "message": message,
            "m": message,
            "chat": message.chat,
            "user": message.from_user,
            "reply": reply,
            "r": reply,
            "utils": utils,
            "safe": SafeClient,
            "ruser": getattr(reply, "from_user", None),
        }
        if owner:
            attributes["tl"] = app.tl
        else:
            attributes["tl"] = getattr(client, "tl", None)
        return attributes
