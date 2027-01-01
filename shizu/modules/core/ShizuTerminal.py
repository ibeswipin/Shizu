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

# meta banner: https://github.com/ibeswipin/Shizu/raw/refs/heads/beta/assets/banners/ShizuTerminal.png

"""Whitelisted terminal with OS isolation.

The command never reaches a shell unless the owner turns ``INSECURE_SHELL`` on.
``shizu.termpolicy`` parses the line into argv, judges it against a whitelist,
path-checks every argument against the account session and the bot's own
checkout, and only then is the binary executed — as an unprivileged user in a
throwaway directory when the OS allows it.

Confirmation is a real await, not a stored command: the original invocation
blocks until the owner answers ``.yes`` or ``.no``, so a pending confirmation
cannot be replayed by a second caller and cannot survive into a later run.
"""

import asyncio
import contextlib
import fcntl
import json
import os
import pty
import re
import secrets
import shlex
import signal
import struct
import termios
import time

from aiohttp import WSMsgType, web
from pyrogram import Client, types

from shizu import loader, termpolicy, utils
from shizu.security import PrivateFiles, SecretRedactor
from shizu.web.core import TunnelManager

ANSI = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07]*\x07|[()][0-9A-Za-z]|[=>])")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

WEB_IDLE = 15 * 60
WEB_MAX_FAILS = 5
CONFIRM_TTL = 60
OUTPUT_CAP = 65536
RENDER_CAP = 3500
SH = "/bin/sh"


def web_page(name: str) -> str:
    path = os.path.join(os.path.dirname(utils.get_base_dir()), "web-resources", name)
    with open(path, encoding="utf-8") as f:
        return f.read()


def clean(raw: str) -> str:
    """Strips ANSI codes and applies carriage returns like a terminal would"""
    text = ANSI.sub("", raw).replace("\r\n", "\n")
    text = "\n".join(line.rsplit("\r", 1)[-1] for line in text.split("\n"))
    return CONTROL.sub("", text)


def _detach_controlling_terminal() -> None:
    with contextlib.suppress(OSError):
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)


async def spawn(argv, *, wrapper=(), env=None, cwd: str = "", term: str = "dumb", shell: str = ""):
    """Runs the judged command in a pseudo-terminal, returns (process, master fd)

    ``argv`` is exactly what the policy approved and is executed with ``exec``, so
    nothing re-interprets it. ``shell`` is only for the insecure path and for the
    interactive web shell, where a real shell is the point; it is then handed to
    ``/bin/sh -c`` as a single argument, still inside the sandbox wrapper.
    """
    master, slave = pty.openpty()
    base_env = dict(env or termpolicy.minimal_env(cwd))
    base_env["TERM"] = term
    inner = [SH, "-c", shell] if shell else [str(item) for item in argv]
    process = await asyncio.create_subprocess_exec(
        *[str(item) for item in wrapper],
        *inner,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=cwd or None,
        env=base_env,
        start_new_session=True,
        preexec_fn=_detach_controlling_terminal,
    )
    os.close(slave)
    return process, master


def _terminal_denial(client, message, owner_only: bool = True) -> str | None:
    """Refusal key for the terminal wall, or None when the command may run.

    Owner-only unless the owner opened the terminal to the permission system.
    Returning the key instead of a bool lets every command answer the reason
    instead of dying silently at a filter.
    """
    db = getattr(loader, "_db", None)
    if db is None:
        return None
    if not db.get("shizu.terminal", "enabled", True):
        return "disabled"
    user = getattr(message, "from_user", None) or getattr(message, "sender_chat", None)
    if getattr(message, "outgoing", False) or getattr(user, "is_self", False):
        return None
    if not db.get("shizu.terminal", "owner_only", True):
        return None
    if not owner_only:
        return None
    me = db.get("shizu.me", "me", None)
    owners = {me, *(db.get("shizu.me", "owners", []) or [])} - {None}
    if getattr(user, "id", None) in owners:
        return None
    return "owner_only"


@loader.module(name="ShizuTerminal", author="shizu")
class TerminalMod(loader.Module):
    """Terminal"""

    strings = {
        "no_args": "❌ No command specified",
        "wait": "⏳ Executing...",
        "running": "⏳ Running...",
        "done": "✅ Done (exit code {})",
        "denied": "🛡 <b>Refused by the terminal policy</b>\n<code>{}</code>",
        "policy_head": "🛡 <b>Command:</b> <code>{}</code>",
        "confirm_title": "🛡 <b>Confirm a mutating command</b>",
        "confirm_prompt": "This command writes to the filesystem:\n<code>{}</code>\n\nReply <code>{}</code> to run it or <code>{}</code> to cancel. It expires in {}s.",
        "confirm_expired": "⏰ Confirmation expired. Command cancelled.",
        "confirm_denied": "❌ Command cancelled.",
        "confirm_executed": "✅ Confirmed. Executing...",
        "no_pending": "❌ Nothing was asked of you.",
        "already_pending": "⏳ A confirmation is already pending. Answer it first.",
        "timeout": "⏱ Killed after {}s.",
        "sandbox": "🔒 Sandbox: {}",
        "insecure_on": "⚠️ Insecure shell is ON: the line runs in a real shell, so the whitelist does not apply.",
        "web_not_running": "❌ Web terminal is not running",
        "web_disabled": "🛡 The web terminal is disabled. Set <code>ALLOW_WEBTERM</code> to expose an interactive login shell through a tunnel.",
        "owner_only": "🛡 <b>Only the owner may use the terminal.</b> Grant it per command in the permissions module, or set <code>shizu.terminal.owner_only</code> to false if you mean it.",
        "disabled": "🛡 <b>The terminal is disabled.</b> Set <code>shizu.terminal.enabled</code> to true to use it.",
    }

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue(
                "SANDBOX_USER",
                "shizu-term",
                lambda m: "Run commands as this unprivileged OS user. The installer "
                "creates shizu-term and a sudoers rule for it; it cannot read the "
                "bot's session, db.json or config.ini. Empty means use a systemd scope.",
                label=lambda m: "Sandbox user",
            ),
            loader.ConfigValue(
                "TIMEOUT",
                60,
                lambda m: "Kill the command after this many seconds",
                label=lambda m: "Timeout, s",
            ),
            loader.ConfigValue(
                "ALLOW_EXTRA",
                [],
                lambda m: "Binaries the whitelist does not know but you trust, by name",
                label=lambda m: "Extra binaries",
            ),
            loader.ConfigValue(
                "ALLOW_INTERPRETERS",
                False,
                lambda m: "Let python/node/perl and friends run. They turn one allowed "
                "argv into arbitrary code, so this is the owner's judgement call.",
                label=lambda m: "Allow interpreters",
            ),
            loader.ConfigValue(
                "ALLOW_DOWNLOADERS",
                False,
                lambda m: "Let curl/wget run. They upload and download arbitrary data.",
                label=lambda m: "Allow downloaders",
            ),
            loader.ConfigValue(
                "INSECURE_SHELL",
                False,
                lambda m: "Run the raw line in a real shell instead of the argv "
                "whitelist. Every bypass of the policy becomes possible. Off by default.",
                label=lambda m: "Insecure shell",
            ),
            loader.ConfigValue(
                "ALLOW_WEBTERM",
                False,
                lambda m: "Permit .webterm, which exposes an interactive login shell "
                "through a tunnel. Off by default.",
                label=lambda m: "Allow webterm",
            ),
            loader.ConfigValue(
                "OWNER_ONLY",
                True,
                lambda m: "Only the owner may use the terminal. Off hands the terminal "
                "to anyone the permission system grants.",
                label=lambda m: "Owner only",
            ),
        )
        self._procs = {}
        self._web = None
        self._pending: dict[str, tuple[str, asyncio.Event]] = {}
        self._decisions: dict[str, str] = {}

    # ------------------------------------------------------------------ helpers

    @property
    def workdir(self) -> str:
        # data/ lives at the repository root, not inside the shizu package.
        path = os.path.join(os.path.dirname(utils.get_base_dir()), "data", "terminal")
        PrivateFiles.directory(path)
        return path

    @staticmethod
    def _confirm_key(message) -> str:
        user = getattr(message, "from_user", None) or getattr(message, "sender_chat", None)
        chat = getattr(message, "chat_id", None) or getattr(
            getattr(message, "chat", None), "id", None
        )
        return f"{chat}:{getattr(user, 'id', None)}"

    def _extras(self) -> tuple:
        raw = self.config.get("ALLOW_EXTRA") or []
        if isinstance(raw, str):
            return tuple(part for part in re.split(r"[\s,]+", raw) if part)
        return tuple(str(item) for item in raw if str(item).strip())

    def _judge(self, command: str):
        return termpolicy.check(
            command,
            allow_extra=self._extras(),
            allow_interpreters=bool(self.config.get("ALLOW_INTERPRETERS")),
            allow_downloaders=bool(self.config.get("ALLOW_DOWNLOADERS")),
            project=utils.get_base_dir(),
        )

    def _wrapper(self):
        return termpolicy.sandbox_prefix(
            user=str(self.config.get("SANDBOX_USER") or ""),
            workdir=self.workdir,
        )

    def _render(self, command: str, output: bytearray, code, note: str = "") -> str:
        out = utils.escape_html(
            clean(SecretRedactor.text(output.decode(errors="replace")).strip())[
                -RENDER_CAP:
            ]
        )
        status = self.strings("running") if code is None else self.strings("done").format(code)
        head = self.strings("policy_head").format(utils.escape_html(command.strip()))
        tail = f"\n{self.strings('sandbox').format(note)}" if note else ""
        return (
            f"{head}\n💾 <b>Output:</b>\n"
            f"<pre language='shell'>{out or '...'}</pre>\n{status}{tail}"
        )

    async def _confirm(self, message, command: str) -> bool:
        key = self._confirm_key(message)
        if key in self._pending:
            await message.answer(self.strings("already_pending"))
            return False
        event = asyncio.Event()
        self._pending[key] = (command, event)
        prefix = self.get_prefix()
        try:
            await message.answer(
                self.strings("confirm_title")
                + "\n\n"
                + self.strings("confirm_prompt").format(
                    utils.escape_html(command),
                    f"{prefix}yes",
                    f"{prefix}no",
                    CONFIRM_TTL,
                )
            )
            try:
                await asyncio.wait_for(event.wait(), CONFIRM_TTL)
            except TimeoutError:
                self._decisions.pop(key, None)
                await message.answer(self.strings("confirm_expired"))
                return False
            if self._decisions.pop(key, "no") != "yes":
                await message.answer(self.strings("confirm_denied"))
                return False
            return True
        finally:
            self._pending.pop(key, None)

    async def _stream(self, message, command: str, process, master, timeout: int):
        """Edits one message until the process ends or the timeout bites"""
        output = bytearray()
        loop = asyncio.get_running_loop()

        def on_read():
            try:
                data = os.read(master, 4096)
            except OSError:
                data = b""
            if not data:
                loop.remove_reader(master)
                return
            output.extend(data)
            del output[:-OUTPUT_CAP]

        loop.add_reader(master, on_read)
        sender = getattr(message.from_user, "id", None) if message.from_user else None
        key = (message.chat.id, message.id)
        self._procs[key] = (master, sender)

        wait = asyncio.create_task(process.wait())
        shown = None
        deadline = time.monotonic() + timeout
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    with contextlib.suppress(Exception):
                        await wait
                    output.extend(self.strings("timeout").format(timeout).encode())
                    break
                done, _ = await asyncio.wait({wait}, timeout=min(3.0, remaining))
                if done:
                    await asyncio.sleep(0.2)
                text = self._render(
                    command, output, process.returncode if done else None
                )
                if text != shown:
                    await message.answer(text)
                    shown = text
                if done:
                    break
        finally:
            self._procs.pop(key, None)
            with contextlib.suppress(ValueError):
                loop.remove_reader(master)
            with contextlib.suppress(OSError):
                os.close(master)
        return output, process.returncode

    # ----------------------------------------------------------------- commands

    @loader.command(aliases=["t"])
    async def terminal(self, app: Client, message: types.Message):
        """<command> — run a whitelisted command in the sandbox"""
        if (denial := _terminal_denial(app, message, self.config.get("OWNER_ONLY", True))) is not None:
            return await message.answer(self.strings(denial))

        command = (message.get_args_raw() or "").strip()
        if not command:
            return await message.answer(self.strings("no_args"))

        insecure = bool(self.config.get("INSECURE_SHELL"))
        wrapper, sandbox_note = self._wrapper()
        argv = ()

        if insecure:
            sandbox_note = f"{self.strings('insecure_on')} ({sandbox_note})"
        else:
            verdict = self._judge(command)
            if not verdict.ok:
                return await message.answer(
                    self.strings("denied").format(utils.escape_html(verdict.reason))
                )
            if verdict.warnings:
                sandbox_note = f"{' '.join(verdict.warnings)} — {sandbox_note}"
            if verdict.needs_confirm and not await self._confirm(message, command):
                return
            argv = verdict.argv

        message = await message.answer(self.strings("wait"))

        process, master = await spawn(
            argv,
            wrapper=wrapper,
            cwd=self.workdir,
            shell=command if insecure else "",
        )
        timeout = int(self.config.get("TIMEOUT") or 60)
        output, code = await self._stream(message, command, process, master, timeout)
        text = self._render(command, output, code if code is not None else -9, sandbox_note)
        with contextlib.suppress(Exception):
            await message.answer(text)

    @loader.command(aliases=["yes"])
    async def confirm_yes(self, app: Client, message: types.Message):
        """Confirm the mutating command you were asked about"""
        if (denial := _terminal_denial(app, message, self.config.get("OWNER_ONLY", True))) is not None:
            return await message.answer(self.strings(denial))

        key = self._confirm_key(message)
        if key not in self._pending:
            return await message.answer(self.strings("no_pending"))
        self._decisions[key] = "yes"
        self._pending[key][1].set()
        return await message.answer(self.strings("confirm_executed"))

    @loader.command(aliases=["no"])
    async def confirm_no(self, app: Client, message: types.Message):
        """Cancel the mutating command you were asked about"""
        if (denial := _terminal_denial(app, message, self.config.get("OWNER_ONLY", True))) is not None:
            return await message.answer(self.strings(denial))

        key = self._confirm_key(message)
        if key not in self._pending:
            return await message.answer(self.strings("no_pending"))
        self._decisions[key] = "no"
        self._pending[key][1].set()
        return await message.answer(self.strings("confirm_denied"))

    @loader.command()
    async def tpolicy(self, app: Client, message: types.Message):
        """[<command>] — show the sandbox, or why a command is allowed or refused"""
        if (denial := _terminal_denial(app, message, self.config.get("OWNER_ONLY", True))) is not None:
            return await message.answer(self.strings(denial))

        command = (message.get_args_raw() or "").strip()
        wrapper, note = self._wrapper()
        if not command:
            return await message.answer(
                "🔒 <b>Sandbox:</b> <code>"
                + utils.escape_html(note)
                + "</code>\n<b>Wrapper:</b> <pre language='shell'>"
                + utils.escape_html(" ".join(str(item) for item in wrapper) or "(none)")
                + f"</pre>\n<b>Workdir:</b> <code>{utils.escape_html(self.workdir)}</code>"
                + f"\n<b>Timeout:</b> {self.config.get('TIMEOUT')}s"
                + f"\n<b>Owner only:</b> {self.config.get('OWNER_ONLY')}"
                + f"\n<b>Insecure shell:</b> {self.config.get('INSECURE_SHELL')}"
                + f"\n<b>Extra binaries:</b> <code>{utils.escape_html(', '.join(self._extras()) or '(none)')}</code>"
            )
        verdict = self._judge(command)
        if verdict.ok:
            return await message.answer(
                f"✅ <b>Allowed</b> ({verdict.tier}"
                f"{', needs confirmation' if verdict.needs_confirm else ''})\n"
                f"<pre language='shell'>{utils.escape_html(repr(list(verdict.argv)))}</pre>"
            )
        return await message.answer(
            self.strings("denied").format(utils.escape_html(verdict.reason))
        )

    @loader.watcher(only_messages=True, no_commands=True)
    async def terminal_input_watcher(self, app: Client, message: types.Message):
        """Replies to a running command message go to its stdin"""
        proc = self._procs.get((message.chat.id, message.reply_to_message_id))
        if not proc or not message.from_user or message.from_user.id != proc[1]:
            return

        text = message.text or ""
        os.write(
            proc[0],
            {"^C": b"\x03", "^D": b"\x04"}.get(text, (text + "\n").encode()),
        )

        with contextlib.suppress(Exception):
            await message.delete()

    # ------------------------------------------------------------------ webterm

    @loader.command()
    async def webterm(self, app: Client, message: types.Message):
        """Web terminal through a tunnel - <code>.webterm [stop]</code>"""
        if (denial := _terminal_denial(app, message, self.config.get("OWNER_ONLY", True))) is not None:
            return await message.answer(self.strings(denial))

        if (message.get_args_raw() or "").strip() == "stop":
            if not self._web:
                return await message.answer(self.strings("web_not_running"))
            await self._web_stop(self.strings("web_closed"))
            return await message.answer(self.strings("web_closed"))

        if not bool(self.config.get("ALLOW_WEBTERM")):
            return await message.answer(self.strings("web_disabled"))

        if self._web:
            return await message.answer(
                self.strings("web_running").format(self._web["url"])
            )

        message = await message.answer(self.strings("web_starting"))
        if not (w := await self._web_start()):
            return await message.answer(self.strings("web_tunnel_error"))

        w["password_msg"] = await app.send_message(
            "me",
            self.strings("web_password").format(w["url"], w["password"]),
            disable_web_page_preview=True,
        )
        self._web = w
        utils.spawn(self._web_watchdog(w))
        await message.answer(self.strings("web_ready").format(w["url"]))

    async def _web_start(self):
        w = {
            "password": secrets.token_urlsafe(12),
            "tokens": set(),
            "sockets": set(),
            "fails": 0,
            "last": time.time(),
            "tunnel": TunnelManager(),
        }

        webapp = web.Application()
        webapp.router.add_get("/", self._web_index)
        webapp.router.add_post("/login", self._web_login)
        webapp.router.add_get("/ws", self._web_ws)

        w["runner"] = web.AppRunner(webapp)
        await w["runner"].setup()
        await web.TCPSite(w["runner"], "127.0.0.1", 0).start()

        with contextlib.suppress(asyncio.TimeoutError):
            w["url"] = await asyncio.wait_for(
                w["tunnel"].open_tunnel(w["runner"].addresses[0][1]), 30
            )

        # open_tunnel never returns None: on a timeout it falls back to the
        # loopback address, which is not reachable from outside and must be
        # treated as a failed tunnel, not a working URL.
        url = w.get("url")
        if not url or url.startswith(("https://localhost", "http://127.0.0.1", "http://localhost")):
            if w["tunnel"].process:
                w["tunnel"].process.kill()
            await w["runner"].cleanup()
            return None

        return w

    async def _web_stop(self, notice: str):
        w, self._web = self._web, None
        if not w:
            return

        w["tunnel"].process.kill()
        for ws in list(w["sockets"]):
            await ws.close()

        await w["runner"].cleanup()

        with contextlib.suppress(Exception):
            await w["password_msg"].edit_text(notice)

    async def _web_watchdog(self, w: dict):
        while self._web is w:
            await asyncio.sleep(60)
            if (
                self._web is w
                and not w["sockets"]
                and time.time() - w["last"] > WEB_IDLE
            ):
                await self._web_stop(self.strings("web_idle"))

    def _web_authed(self, request: web.Request) -> bool:
        return (
            bool(self._web) and request.cookies.get("shizu_term") in self._web["tokens"]
        )

    async def _web_index(self, request: web.Request):
        page = (
            web_page("terminal.html")
            if self._web_authed(request)
            else web_page("terminal_login.html").replace("{error}", "")
        )
        return web.Response(text=page, content_type="text/html")

    async def _web_login(self, request: web.Request):
        if not (w := self._web):
            return web.Response(status=404)

        password = str((await request.post()).get("password", ""))
        if not secrets.compare_digest(password.encode(), w["password"].encode()):
            w["fails"] += 1
            if w["fails"] >= WEB_MAX_FAILS:
                utils.spawn(self._web_stop(self.strings("web_locked")))

            return web.Response(
                text=web_page("terminal_login.html").replace(
                    "{error}", "<p>Wrong password</p>"
                ),
                content_type="text/html",
                status=401,
            )

        token = secrets.token_urlsafe(32)
        w["tokens"].add(token)
        response = web.Response(status=302, headers={"Location": "/"})
        response.set_cookie(
            "shizu_term", token, httponly=True, secure=True, samesite="Strict"
        )
        return response

    async def _web_ws(self, request: web.Request):
        if not self._web_authed(request):
            return web.Response(status=403)

        w = self._web
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        w["sockets"].add(ws)

        wrapper, _ = self._wrapper()
        shell = os.environ.get("SHELL", "/bin/bash")
        process, master = await spawn(
            (),
            wrapper=wrapper,
            cwd=self.workdir,
            term="xterm-256color",
            shell=f"exec {shlex.quote(shell)} -l",
        )
        loop = asyncio.get_running_loop()

        def on_read():
            try:
                data = os.read(master, 65536)
            except OSError:
                data = b""

            if not data:
                with contextlib.suppress(ValueError):
                    loop.remove_reader(master)
                utils.spawn(ws.close())
                return

            utils.spawn(ws.send_bytes(data))

        loop.add_reader(master, on_read)
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue

                data = json.loads(msg.data)
                if "input" in data:
                    os.write(master, str(data["input"]).encode())
                elif "resize" in data:
                    cols, rows = data["resize"]
                    fcntl.ioctl(
                        master,
                        termios.TIOCSWINSZ,
                        struct.pack("HHHH", rows, cols, 0, 0),
                    )
        finally:
            w["sockets"].discard(ws)
            w["last"] = time.time()
            with contextlib.suppress(ValueError):
                loop.remove_reader(master)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGHUP)
            with contextlib.suppress(OSError):
                os.close(master)

        return ws
