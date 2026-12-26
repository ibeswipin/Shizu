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

# meta banner: https://github.com/ibeswipin/Shizu/raw/refs/heads/beta/assets/banners/ShizuBeSafe.png

import ast
import asyncio
import contextlib
import difflib
import functools
import hashlib
import logging
import os
import re
import time
from urllib.parse import urlparse

from aiogram.types import BufferedInputFile, CallbackQuery
from pyrogram import Client, types

from shizu import loader, transpiler, utils
from shizu.besafe import BeSafe as BeSafeGuard
from shizu.health import reporter
from shizu.remote import RemoteModuleError

URL_RE = re.compile(r"https?://[^\s'\"<>)\]]+")
NAME_RE = re.compile(r"class\s+(\w+)\s*\(")
REQUIRED_RE = re.compile(r"^\s*# ?required:\s*(.+)$", re.MULTILINE)
DEFAULT_TRUSTED = ["https://raw.githubusercontent.com/ibeswipin/ShizuMods/"]
LOG_LIMIT = 50
PENDING_LIMIT = 20


def summarize(source: str) -> dict:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        imports = None
    else:
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.add("." * node.level + (node.module or "").split(".")[0])
    hosts = {urlparse(u).hostname for u in URL_RE.findall(source)} - {None}
    match = NAME_RE.search(source)
    return {
        "name": match.group(1) if match else "?",
        "lines": source.count("\n") + 1,
        "imports": sorted(imports) if imports is not None else None,
        "hosts": sorted(hosts),
        "requires": sorted(
            {pkg for line in REQUIRED_RE.findall(source) for pkg in line.split()}
        ),
    }


def normalize_prefix(url: str) -> str:
    url = url.strip()
    return url if url.endswith("/") else url + "/"


def is_url(origin: str) -> bool:
    return bool(origin) and origin.startswith(("http://", "https://"))


@loader.module(name="ShizuBeSafe", author="shizu")
class BeSafe(loader.Module):
    """Third-party modules load only after the owner reviews and approves them"""

    strings = {}

    SESSION_NAMES = {
        "auth_key",
        "export_session_string",
        "session_string",
        "StringSession",
    }
    DYNAMIC_NAMES = {"exec", "eval", "compile", "__import__"}
    DECODER_NAMES = {
        "b64decode",
        "b32decode",
        "b85decode",
        "a85decode",
        "decompress",
        "marshal",
        "fromhex",
        "unhexlify",
    }
    CODES_CHAT = 777000

    def __init__(self):
        self.pending = {}
        self.bootstrap = False

    async def on_load(self, app: Client):
        if not self.db.get(self.name, "initialized", False):
            self.db.set(self.name, "initialized", True)
            self.bootstrap = True
            asyncio.get_event_loop().call_later(300, setattr, self, "bootstrap", False)
        if self.db.get(self.name, "trusted", None) is None:
            self.db.set(self.name, "trusted", DEFAULT_TRUSTED)
        self.all_modules.load_guard = self.guard
        self.pending = self.db.get(self.name, "pending", {})
        for digest in list(self.pending):
            try:
                await self._send_card(digest)
            except Exception:
                logging.exception("BeSafe could not resend card %s", digest[:16])

    @classmethod
    def risks(cls, source: str) -> dict:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return {}
        names, risks = set(), {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.alias):
                names.update(node.name.split("."))
            elif isinstance(node, ast.Constant):
                if node.value in (cls.CODES_CHAT, str(cls.CODES_CHAT)):
                    risks["codes"] = True
                elif isinstance(node.value, str) and ".session" in node.value:
                    risks["session"] = True
        if names & cls.SESSION_NAMES:
            risks["session"] = True
        takeover = sorted(
            {n.removesuffix("Request") for n in names} & BeSafeGuard.BLOCKED
        )
        if takeover:
            risks["takeover"] = takeover
        if names & cls.DYNAMIC_NAMES:
            risks["obfuscated" if names & cls.DECODER_NAMES else "dynamic"] = True
        return risks

    def _risk_text(self, risks: dict) -> str:
        if not risks:
            return ""
        lines = [
            self.strings("risk_" + key).format(self._code_list(value))
            if key == "takeover"
            else self.strings("risk_" + key)
            for key, value in risks.items()
        ]
        return self.strings("risks").format("\n".join(lines))

    def _caps_text(self, caps) -> str:
        """What the static review says the module is built to do.

        The runtime governor enforces these per operation; the owner sees them
        here so the approval is informed rather than ceremonial.
        """
        if not caps:
            return ""
        from shizu.transpiler import CAPABILITY_LABELS

        lines = ", ".join(
            f"<code>{utils.escape_html(cap)}</code> ({CAPABILITY_LABELS.get(cap, cap)})"
            for cap in caps
        )
        return (
            "\n🧩 <b>Capabilities it will be granted at runtime:</b> "
            f"{lines}\n"
            "<i>Anything outside this list is denied per operation, and the "
            "session, the bot token and the login chat are denied to everybody.</i>\n"
        )

    def _get(self, key: str, default):
        return self.db.get(self.name, key, default)

    def _save_pending(self):
        self.db.set(self.name, "pending", self.pending)

    def _log(self, action: str, digest: str, name: str, origin: str):
        log = self._get("log", [])[-(LOG_LIMIT - 1) :]
        log.append(
            {
                "time": int(time.time()),
                "action": action,
                "digest": digest,
                "name": name,
                "origin": origin,
            }
        )
        self.db.set(self.name, "log", log)

    def _record(self, key: str, digest: str, name: str, origin: str):
        data = self._get(key, {})
        data[digest] = {"name": name, "origin": origin, "time": int(time.time())}
        self.db.set(self.name, key, data)

    def _approve(self, digest: str, source: str, origin: str, name: str, action: str):
        self._record("approved", digest, name, origin)
        self._log(action, digest, name, origin)
        if origin and origin != "<string>":
            sources = self._get("sources", {})
            sources[origin] = source
            self.db.set(self.name, "sources", sources)

    def _trusted(self, origin: str) -> bool:
        if not is_url(origin):
            return False
        # A trusted URL must not grant its trust to a redirect destination.
        origin = self.all_modules.remote_modules.review_origin(origin)
        return any(origin.startswith(prefix) for prefix in self._get("trusted", []))

    def _is_local_file(self, origin: str) -> bool:
        modules_dir = os.path.abspath(self.all_modules._local_modules_path)
        return (
            bool(origin)
            and os.path.isfile(origin)
            and os.path.abspath(origin).startswith(modules_dir + os.sep)
        )

    async def guard(self, source: str, origin: str):
        digest = self.digest(source)
        if digest in self._get("approved", {}):
            return True
        if digest in self._get("denied", {}):
            return "DENIED"
        info = summarize(source)
        review = transpiler.scan_safety(source)
        if review.blocked:
            # Constructs the runtime governor cannot see. The owner is not asked
            # to approve something that would ship unauditable capability.
            reason = "; ".join(review.reasons[:3])
            self._record("denied", digest, info["name"], origin)
            self._log("deny", digest, info["name"], origin)
            logging.warning("BeSafe refused %s (%s): %s", info["name"], origin, reason)
            reporter.problem(
                f"besafe_blocked_{digest[:12]}",
                self.strings("blocked_source").format(utils.escape_html(reason)),
            )
            return "DENIED"
        if self._trusted(origin):
            self._approve(digest, source, origin, info["name"], "trusted")
            return True
        known = origin in self.db.get(
            "shizu.loader", "modules", []
        ) or self._is_local_file(origin)
        if self.bootstrap and known:
            self._approve(digest, source, origin, info["name"], "bootstrap")
            return True
        if digest not in self.pending:
            if len(self.pending) >= PENDING_LIMIT:
                logging.warning(self.strings("too_many").format(info["name"]))
                return "PENDING"
            self.pending[digest] = {
                "source": source,
                "origin": origin,
                "risks": self.risks(source),
                "caps": sorted(review.capabilities),
                **info,
            }
            self._save_pending()
            await self._send_card(digest)
        return "PENDING"

    def _code_list(self, items) -> str:
        return ", ".join(f"<code>{utils.escape_html(i)}</code>" for i in items)

    async def _send_card(self, digest: str):
        item = self.pending[digest]
        previous = self._get("sources", {}).get(item["origin"])
        none = self.strings("none")
        imports = (
            self.strings("unparsable")
            if item["imports"] is None
            else self._code_list(item["imports"]) or none
        )
        text = self.strings("card").format(
            name=utils.escape_html(item["name"]),
            origin=utils.escape_html(
                item["origin"]
                if is_url(item["origin"]) or self._is_local_file(item["origin"])
                else self.strings("file")
            ),
            lines=item["lines"],
            digest=digest[:16],
            imports=imports,
            requires=self._code_list(item.get("requires", [])) or none,
            hosts=self._code_list(item["hosts"]) or none,
            risks=self._risk_text(item.get("risks", {})) + self._caps_text(item.get("caps")),
            changed=self.strings("changed") if previous else "",
        )

        def button(key, handler):
            return {
                "text": self.strings(key),
                "callback": functools.partial(handler, digest),
            }

        row = [button("btn_code", self._code)]
        if previous:
            row.append(button("btn_diff", self._diff))
        markup = self.bot._generate_markup(
            [[button("btn_allow", self._allow), button("btn_deny", self._deny)], row]
        )
        if old := item.get("card"):
            with contextlib.suppress(Exception):
                await self.bot.bot.delete_message(*old)
        sent = await self.bot.bot.send_message(
            self.db.get("shizu.chat", "besafe", None)
            or self.db.get("shizu.chat", "logs", None)
            or self.me.id,
            text,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
        item["card"] = [sent.chat.id, sent.message_id]
        self._save_pending()

    async def _owner_item(self, call: CallbackQuery, digest: str):
        if call.from_user.id != self.me.id:
            await call.answer(self.strings("not_you"), show_alert=True)
            return None
        if digest not in self.pending:
            await call.answer(self.strings("gone"), show_alert=True)
            return None
        return self.pending[digest]

    def _persist(self, name: str, source: str, origin: str):
        if is_url(origin):
            self.all_modules.remote_modules.install(origin, source)
        elif not self._is_local_file(origin):
            self.all_modules.save_local_module(name, source)

    @staticmethod
    def digest(source: str) -> str:
        return hashlib.sha256(source.encode()).hexdigest()

    async def decide(self, digest: str, allow: bool):
        """Approve or deny a pending module, update its card; returns (item, load result)"""
        item = self.pending.pop(digest)
        self._save_pending()
        name = utils.escape_html(item["name"])
        result = None
        if allow:
            try:
                registry = self.all_modules.remote_modules
                remote = registry.is_remote(item["origin"])
                if remote:
                    registry.check_source(item["origin"], item["source"])
                self._approve(
                    digest, item["source"], item["origin"], item["name"], "allow"
                )
                if remote and registry.kind(item["origin"]) == "library":
                    result = await self.all_modules.review_remote_library(
                        item["source"], item["origin"]
                    )
                else:
                    result = await self.all_modules.load_module(
                        item["source"], item["origin"]
                    )
            except (RemoteModuleError, loader.LoadError, OSError) as error:
                item["load_error"] = str(error)
                logging.exception(
                    "BeSafe could not load approved source %s", item["origin"]
                )
                text = self.strings("blocked_source").format(
                    utils.escape_html(str(error))
                )
            else:
                if result is True:
                    text = self.strings("approved_restart").format(name)
                elif result in ("LIBRARY_READY", "LIBRARY_UPDATED"):
                    text = self.strings("library_approved").format(name)
                elif isinstance(result, str) and result not in (
                    "NFA",
                    "OTL",
                    "PENDING",
                    "DENIED",
                    "PREMIUM_REQUIRED",
                ):
                    self._persist(result, item["source"], item["origin"])
                    if module := self.all_modules.find_module_strict(result):
                        await self.all_modules.call_hook(module, "on_dlmod")
                    text = self.strings("loaded").format(utils.escape_html(result))
                else:
                    reason = (
                        getattr(self.all_modules, "get_load_error", lambda *_: "")(
                            item["source"], item["origin"]
                        )
                        if result is False
                        else ""
                    )
                    if reason:
                        item["load_error"] = reason
                    text = self.strings("approved_only").format(
                        name, utils.escape_html(reason or str(result))
                    )
            if (
                result is None
                or result is False
                or result in ("NFA", "OTL", "DENIED", "PREMIUM_REQUIRED")
            ):
                if is_url(item["origin"]):
                    self.all_modules.remote_modules.rollback_update(
                        item["origin"], digest
                    )
        else:
            self._record("denied", digest, item["name"], item["origin"])
            self._log("deny", digest, item["name"], item["origin"])
            modules = self.db.get("shizu.loader", "modules", [])
            registry = self.all_modules.remote_modules
            if is_url(item["origin"]):
                record = registry.record(item["origin"])
                if not record:
                    registry.forget(item["origin"])
                elif record.get("sha256") == digest:
                    if not registry.rollback_update(item["origin"], digest):
                        registry.forget(item["origin"])
            elif item["origin"] in modules:
                self.db.set(
                    "shizu.loader",
                    "modules",
                    [m for m in modules if m != item["origin"]],
                )
            text = self.strings("denied").format(name)
        if card := item.get("card"):
            with contextlib.suppress(Exception):
                await self.bot.bot.edit_message_text(text, *card)
        return item, result

    async def _allow(self, digest: str, call: CallbackQuery):
        if await self._owner_item(call, digest):
            await call.answer()
            await self.decide(digest, True)

    async def _deny(self, digest: str, call: CallbackQuery):
        if await self._owner_item(call, digest):
            await call.answer()
            await self.decide(digest, False)

    async def _send_file(self, call: CallbackQuery, data: str, filename: str):
        await call.answer()
        await self.bot.bot.send_document(
            call.message.chat.id,
            BufferedInputFile(data.encode(), filename=filename),
            reply_to_message_id=call.message.message_id,
        )

    async def _code(self, digest: str, call: CallbackQuery):
        if item := await self._owner_item(call, digest):
            await self._send_file(call, item["source"], f"{item['name']}.py")

    async def _diff(self, digest: str, call: CallbackQuery):
        if not (item := await self._owner_item(call, digest)):
            return
        previous = self._get("sources", {}).get(item["origin"], "")
        diff = "".join(
            difflib.unified_diff(
                previous.splitlines(keepends=True),
                item["source"].splitlines(keepends=True),
                "approved.py",
                "new.py",
            )
        )
        await self._send_file(call, diff, f"{item['name']}.diff")

    @staticmethod
    def _is_self(message: types.Message) -> bool:
        return bool(message.from_user and message.from_user.is_self)

    def _origin_label(self, origin: str) -> str:
        return utils.escape_html(
            origin if origin and origin != "<string>" else self.strings("file")
        )

    @loader.command()
    async def besafe(self, app: Client, message: types.Message):
        """[list | log] — BeSafe status, decisions list or journal"""
        if not self._is_self(message):
            return
        arg = (message.get_args_raw() or "").strip()
        approved, denied = self._get("approved", {}), self._get("denied", {})
        if arg == "list":
            parts = []
            for title, data in (("list_approved", approved), ("list_denied", denied)):
                if data:
                    parts.append(self.strings(title))
                    parts.extend(
                        self.strings("list_line").format(
                            d[:12],
                            utils.escape_html(i["name"]),
                            self._origin_label(i.get("origin")),
                        )
                        for d, i in data.items()
                    )
            return await message.answer("\n".join(parts) or self.strings("none"))
        if arg == "log":
            lines = [
                self.strings("log_line").format(
                    time.strftime("%d.%m %H:%M", time.localtime(e["time"])),
                    self.strings("act_" + e["action"]),
                    e["digest"][:12],
                    utils.escape_html(e["name"]),
                )
                for e in reversed(self._get("log", []))
            ]
            return await message.answer("\n".join(lines) or self.strings("none"))
        trusted = "\n".join(
            f"• <code>{utils.escape_html(p)}</code>" for p in self._get("trusted", [])
        )
        await message.answer(
            self.strings("status").format(
                len(approved),
                len(denied),
                len(self.pending),
                trusted or self.strings("none"),
            )
        )

    @loader.command()
    async def bsforget(self, app: Client, message: types.Message):
        """<hash start> — revoke an approval or a denial"""
        if not self._is_self(message):
            return
        prefix = (message.get_args_raw() or "").strip().lower()
        if len(prefix) < 6:
            return await message.answer(self.strings("forget_usage"))
        for key in ("approved", "denied"):
            data = self._get(key, {})
            matches = [d for d in data if d.startswith(prefix)]
            if len(matches) == 1:
                item = data.pop(matches[0])
                self.db.set(self.name, key, data)
                self._log("forget", matches[0], item["name"], item.get("origin"))
                return await message.answer(
                    self.strings("forgotten").format(utils.escape_html(item["name"]))
                )
        await message.answer(self.strings("not_found"))

    @loader.command()
    async def bstrust(self, app: Client, message: types.Message):
        """<url prefix> [time] — trust a source; its modules load without approval"""
        if not self._is_self(message):
            return
        url, _, duration = (message.get_args_raw() or "").strip().partition(" ")
        seconds = utils.parse_duration(duration)
        if (
            not url.startswith("https://")
            or not urlparse(url).hostname
            or (duration and not seconds)
        ):
            return await message.answer(self.strings("trust_usage"))
        url = normalize_prefix(url)
        trusted = self._get("trusted", [])
        if url not in trusted:
            self.db.set(self.name, "trusted", trusted + [url])
        self.unschedule_all("_expire_trust", url)
        text = self.strings("trusted").format(utils.escape_html(url))
        if seconds:
            self.schedule(seconds, "_expire_trust", url)
            text += self.strings("trusted_for").format(utils.escape_html(duration))
        await message.answer(text)

    async def _expire_trust(self, url: str) -> None:
        self.db.set(
            self.name, "trusted", [t for t in self._get("trusted", []) if t != url]
        )
        with contextlib.suppress(Exception):
            await self._bot.send_message(
                self.me.id,
                self.strings("trust_expired").format(utils.escape_html(url)),
            )

    @loader.command()
    async def bsuntrust(self, app: Client, message: types.Message):
        """<url prefix> — remove a trusted source"""
        if not self._is_self(message):
            return
        url = normalize_prefix(message.get_args_raw() or "")
        trusted = self._get("trusted", [])
        if url not in trusted:
            return await message.answer(self.strings("trust_missing"))
        self.db.set(self.name, "trusted", [t for t in trusted if t != url])
        self.unschedule_all("_expire_trust", url)
        await message.answer(self.strings("untrusted").format(utils.escape_html(url)))
