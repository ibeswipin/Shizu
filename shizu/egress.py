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

"""Runtime capability governor for third-party code (PEP 578 audit hooks).

An AST blocklist can never be the wall. ``importlib.import_module("os")``,
``sys.modules["os"]``, ``pathlib.Path(...).read_bytes()``,
``asyncio.create_subprocess_shell``, ``().__getattribute__("__cla"+"ss__")`` and
``ctypes`` all walk around a name list, and every one of them was verified to
pass Shizu's old ``scan_safety`` unchanged. So the AST pass is demoted to a
*review aid* (it enriches the BeSafe approval card) and the real enforcement
lives here, where bypassing it means performing an audited operation.

The governor answers one question per operation: *which module is doing this,
and was it granted that capability?* Provenance comes from ``BeSafe``, whose
task factory and scheduling guards already pin the originating module across
``await``, threads and executor hops.

Capabilities (per module, in ``shizu.security.capabilities``):

``fs``    read/write files outside the module's own sandbox
``net``   outbound sockets, subject to the host allow-list
``proc``  spawn processes
``dyn``   ``exec``/``compile``/``marshal`` and blocked imports

Nothing is granted by default. Secrets are granted to nobody: the session
storage, the bot token, ``config.ini`` and ``db.json`` stay unreadable even when
a module holds ``fs``, because the point of ``fs`` is the module's own data, not
the account.
"""

import ipaddress
import logging
import os
import sys
import sysconfig
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from shizu.dbproxy import caller_module
from shizu.security import SecretRedactor

logger = logging.getLogger(__name__)

CAPABILITIES = ("fs", "net", "proc", "dyn")

SECTION = "shizu.security"

# Imports that defeat every static filter and are therefore refused at runtime.
BLOCKED_IMPORTS = frozenset(
    {
        "ctypes",
        "multiprocessing",
        "pty",
        "code",
        "codeop",
        "resource",
        "pydoc",
        "doctest",
        "sitecustomize",
        "usercustomize",
        "faulthandler",
        "inspect",
    }
)

# Files that hold the account itself. No capability lifts this.
SECRET_PATTERNS = (
    ".session",
    "session-journal",
    "telethon_sessions",
    "config.ini",
    "db.json",
    "backup.key",
    ".shizu-backup",
    "shizu-accounts",
)

# Parts of the checkout whose compromise equals code execution in the bot: the
# package itself, its git history, the installer scripts and the launcher.
OWNED_DIRS = ("shizu", ".git", "scripts", ".venv", ".installer", ".kilo")

OWNED_FILES = (
    "install.sh",
    "start.sh",
    "pyproject.toml",
    "shizu-installer.toml",
    "docker-compose.yml",
    "Dockerfile",
    ".dockerignore",
    "uv.lock",
    ".python-version",
    "shizu.log",
)

# Reads that stay allowed without the ``fs`` capability: imports, stdlib data,
# the module's own files and its sandbox.
READ_ROOT_ENV = ("PYTHONPATH", "PYTHONHOME")

PROC_ROOT = "/proc"

VIOLATION_LIMIT = 64

_LOCAL = threading.local()
_LOCAL.recursing = False


class CapabilityDenied(PermissionError):
    """Raised into third-party code when it crosses a capability boundary"""


def _decode(value) -> str:
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    return str(value)


def _normalize(path: str) -> str:
    text = _decode(path)
    if text.startswith("file:"):
        text = urlparse(text).path or text[5:]
    text = text.split("?", 1)[0]
    try:
        return os.path.realpath(text).lower()
    except OSError:
        return os.path.abspath(text).lower()


class EgressGovernor:
    """Denies un-granted capabilities to third-party modules"""

    def __init__(self, db, *, base_dir: str | None = None):
        import tempfile

        self.db = db
        self.installed = False
        self.violations: list[dict] = []

        raw = Path(base_dir) if base_dir else Path(__file__)
        raw = raw.resolve()
        package = raw if raw.is_dir() else raw.parent
        if package.name != "shizu":
            for parent in (package, *package.parents):
                if parent.name == "shizu":
                    package = parent
                    break
        project = package.parent

        self.package = str(package).lower()
        self.project = str(project).lower()
        self.custom = str(package / "modules" / "custom").lower()
        self.data = str(project / "data").lower()
        self.cache = str(project / "data" / "modules_cache").lower()
        self.temp = str(Path(tempfile.gettempdir()).resolve()).lower()
        self._read_roots = self._collect_read_roots()
        self._write_roots = (self.custom, self.data, self.cache, self.temp)

    def _collect_read_roots(self) -> tuple:
        roots = {
            os.path.realpath(sys.prefix).lower(),
            os.path.realpath(getattr(sys, "base_prefix", sys.prefix)).lower(),
            os.path.realpath(os.path.join(sys.prefix, "lib")).lower(),
            "/usr/lib",
            "/usr/share",
            "/dev",
            self.custom,
            self.cache,
            self.temp,
        }
        for name in ("stdlib", "platstdlib"):
            try:
                roots.add(os.path.realpath(sysconfig.get_path(name)).lower())
            except Exception:
                logger.debug("sysconfig path %s unavailable", name, exc_info=True)
        for entry in sys.path:
            if not isinstance(entry, str) or not entry:
                continue
            try:
                root = os.path.realpath(entry).lower()
            except OSError:
                continue
            # The checkout lands on sys.path because Shizu runs from it. Keeping
            # it out of the read roots is what stops a capability-less module from
            # reading the bot's source through ``sys.path``.
            if root == self.project or root == self.package:
                continue
            if root.startswith(self.project + os.sep) and not root.startswith(
                (self.custom, self.cache)
            ):
                continue
            roots.add(root)
        for key in READ_ROOT_ENV:
            value = os.environ.get(key)
            if not value:
                continue
            for part in value.split(os.pathsep):
                if part:
                    roots.add(_normalize(part))
        return tuple(sorted(roots - {self.project, self.package}))

    # ------------------------------------------------------------------ config

    def _setting(self, key, default):
        if self.db is None:
            return default
        try:
            value = self.db.get(SECTION, key, default)
        except Exception:
            logger.debug("egress: cannot read %s", key, exc_info=True)
            return default
        return default if value is None else value

    @property
    def enforce(self) -> bool:
        return bool(self._setting("egress_enforced", True))

    def capabilities_for(self, module: str) -> frozenset:
        table = self._setting("capabilities", {}) or {}
        granted = table.get(module) or table.get("*") or []
        if isinstance(granted, str):
            granted = [granted]
        return frozenset(item for item in granted if item in CAPABILITIES)

    def allowed_hosts(self) -> set:
        hosts = self._setting("egress_hosts", []) or []
        if isinstance(hosts, str):
            hosts = [hosts]
        return {str(host).lower().strip() for host in hosts if str(host).strip()}

    def blocked_paths(self) -> tuple:
        extra = self._setting("blocked_paths", []) or []
        if isinstance(extra, str):
            extra = [extra]
        return tuple(_normalize(item) for item in extra)

    # ------------------------------------------------------------- provenance

    def caller(self) -> str | None:
        """The third-party module behind this operation, or None when trusted.

        Unlike ``BeSafe.culprit`` the walk stops at the *first* decisive frame
        instead of punching through the bot's own internals. Shizu's plumbing
        opens ``db.json`` and the session on behalf of whoever called it, so
        walking to the bottom of the stack would blame the module for the bot's
        own I/O and break ``db.set`` in every plugin.
        """
        try:
            frame = sys._getframe(2)
        except (AttributeError, ValueError):
            return None
        return caller_module(frame)

    # ----------------------------------------------------------------- verdicts

    def _record(self, module: str, what: str, detail: str) -> None:
        if _LOCAL.recursing:
            # Reporting opens files and schedules tasks, which re-enter this hook.
            return
        _LOCAL.recursing = True
        try:
            self._record_locked(module, what, detail)
        finally:
            _LOCAL.recursing = False

    def _record_locked(self, module: str, what: str, detail: str) -> None:
        entry = {
            "time": int(time.time()),
            "module": module,
            "what": what,
            "detail": SecretRedactor.text(detail)[:300],
        }
        self.violations.append(entry)
        if len(self.violations) > VIOLATION_LIMIT:
            del self.violations[:-VIOLATION_LIMIT]
        try:
            saved = self._setting("violations", []) or []
            saved = (saved + [entry])[-VIOLATION_LIMIT:]
            self.db.set(SECTION, "violations", saved)
        except Exception:
            logger.debug("egress: cannot persist violation", exc_info=True)
        logger.warning("egress: %s denied %s (%s)", module, what, detail)
        try:
            from shizu.health import reporter

            reporter.problem(
                f"egress_{module}_{what}",
                f"🛡 <b>Blocked</b> <code>{module}</code> from <code>{what}</code>:\n"
                f"<code>{SecretRedactor.text(detail)[:300]}</code>",
            )
        except Exception:
            logger.debug("egress: cannot report violation", exc_info=True)

    def _deny(self, module: str, what: str, detail: str, reason: str) -> None:
        self._record(module, what, detail)
        raise CapabilityDenied(f"{module} may not {what}: {reason}")

    def _is_secret(self, path: str) -> bool:
        return any(pattern in path for pattern in SECRET_PATTERNS)

    def _is_owned(self, path: str) -> bool:
        """Is `path` part of the bot's own checkout?"""
        if path == self.project:
            # Enumerating the checkout already reveals the session filename.
            return True
        prefix = self.project + os.sep
        if not path.startswith(prefix):
            return False
        head, sep, rest = path[len(prefix) :].partition(os.sep)
        if head in OWNED_DIRS:
            return True
        if not sep:
            return head in OWNED_FILES
        return False

    def _under(self, path: str, roots) -> bool:
        for root in roots:
            if not root:
                continue
            if path == root or path.startswith(root.rstrip("/") + os.sep):
                return True
        return False

    def _check_path(
        self, module: str, path, mode: str = "", what: str = "read", flags=None
    ) -> None:
        raw = _decode(path)
        if not raw or raw.startswith("fd:"):
            return
        lowered = raw.lower()
        norm = _normalize(raw)

        if self._is_secret(lowered) or self._is_secret(norm):
            self._deny(
                module,
                what,
                raw,
                "it holds the account session, the bot token or the bot config",
            )
        if norm.startswith(PROC_ROOT + "/") and (
            "environ" in norm or "/self/" in norm or norm.endswith("/cmdline")
        ):
            self._deny(module, what, raw, "process memory holds the session key")
        if any(
            norm == blocked or norm.startswith(blocked + os.sep)
            for blocked in self.blocked_paths()
        ):
            self._deny(module, what, raw, "the owner blocked this path")

        writing = self._writes(mode, flags) or what in (
            "remove",
            "rename",
            "mkdir",
            "rmdir",
            "chmod",
            "copy",
            "tempfile",
            "write",
        )

        # The module's own areas: its custom module file, data/, the remote cache
        # and the temp dir. Checked before the owned tree so that a module living
        # under shizu/modules/custom can still persist its own state.
        if self._under(norm, self._write_roots):
            return

        # Shizu's own source, its git history, the interpreter it runs on and its
        # launcher scripts. A write here is self-modification or a supply-chain
        # swap, so it is refused outright. A read is allowed when the path is part
        # of the interpreter or the venv (tracebacks and ``linecache`` need the
        # stdlib source); anything else in the tree needs the fs capability.
        if self._is_owned(norm) or self._is_owned(lowered):
            if writing:
                self._deny(
                    module,
                    what,
                    raw,
                    "it belongs to Shizu's own code, its history or its interpreter",
                )
            if self._under(norm, self._read_roots):
                return
            if "fs" not in self.capabilities_for(module):
                self._deny(
                    module, what, raw, "reading the bot's own tree needs fs capability"
                )
            return

        if not writing:
            if self._under(norm, self._read_roots):
                return
            if "fs" not in self.capabilities_for(module):
                self._deny(module, what, raw, "the module has no fs capability")
            return

        if "fs" not in self.capabilities_for(module):
            self._deny(module, what, raw, "the module has no fs capability")
        self._deny(module, what, raw, "writes are confined to data/modules")

    @staticmethod
    def _writes(mode: str = "", flags=None) -> bool:
        """`open` audits carry a text mode and/or raw OS flags.

        ``os.open`` reports mode ``None`` with only the flags, so the flags have
        to be decoded or a create/open-for-write slips through as a read.
        """
        if mode and any(token in mode for token in ("w", "a", "x", "+")):
            return True
        try:
            numeric = int(flags)
        except (TypeError, ValueError):
            return False
        mask = 0
        for name in ("O_WRONLY", "O_RDWR", "O_APPEND", "O_CREAT", "O_TRUNC"):
            mask |= getattr(os, name, 0)
        return bool(numeric & mask)

    def _check_host(self, module: str, address, what: str) -> None:
        host, port = None, None
        if isinstance(address, (tuple, list)) and address:
            host = address[0]
            port = address[1] if len(address) > 1 else None
        elif isinstance(address, str):
            host = address
        if host is None:
            return
        text = str(host).lower().strip("[]")
        if text.startswith("file:"):
            text = urlparse(text).path or text[5:]
        caps = self.capabilities_for(module)
        if "net" not in caps:
            self._deny(
                module, what, f"{text}:{port}", "the module has no net capability"
            )
        try:
            ip = ipaddress.ip_address(text)
        except ValueError:
            ip = None
        if ip is not None:
            if not (ip.is_global or ip.is_loopback):
                self._deny(
                    module,
                    what,
                    f"{text}:{port}",
                    "link-local, multicast and metadata addresses are refused",
                )
            if (
                ip.is_loopback
                and port not in {80, 443, 8080}
                and not self.allowed_hosts()
            ):
                self._deny(
                    module,
                    what,
                    f"{text}:{port}",
                    "loopback is not an allow-listed host",
                )
        allowed = self.allowed_hosts()
        if not allowed:
            return
        if text in allowed or any(text.endswith("." + host) for host in allowed):
            return
        self._deny(
            module,
            what,
            f"{text}:{port}",
            f"the host is not in shizu.security.egress_hosts ({', '.join(sorted(allowed))})",
        )

    def _check_argv(self, module: str, args, what: str) -> None:
        if "proc" not in self.capabilities_for(module):
            self._deny(
                module,
                what,
                " ".join(_decode(a) for a in args[:3]),
                "the module has no proc capability",
            )
        for item in args:
            text = _decode(item)
            lowered = text.lower()
            if self._is_secret(lowered) or self._is_owned(_normalize(text)):
                self._deny(
                    module,
                    what,
                    text,
                    "the command names Shizu's session or its own source",
                )
            if "environ" in lowered or "/proc/self" in lowered:
                self._deny(module, what, text, "process memory holds the session key")

    # -------------------------------------------------------------------- hook

    def _hook(self, event: str, args) -> None:
        if not self.enforce:
            return
        module = None
        try:
            if event == "open":
                module = self.caller()
                if module:
                    mode = _decode(args[1]) if len(args) > 1 and args[1] is not None else ""
                    flags = args[2] if len(args) > 2 else None
                    self._check_path(
                        module,
                        args[0],
                        mode,
                        "write" if self._writes(mode, flags) else "read",
                        flags,
                    )
            elif event in ("os.remove", "os.rmdir", "os.unlink"):
                module = self.caller()
                if module:
                    self._check_path(module, args[0], "", "remove")
            elif event in ("os.rename", "os.replace"):
                module = self.caller()
                if module:
                    self._check_path(module, args[0], "", "rename")
                    self._check_path(module, args[1], "", "rename")
            elif event in ("os.mkdir", "os.makedirs"):
                module = self.caller()
                if module:
                    self._check_path(module, args[0], "", "mkdir")
            elif event in ("os.chmod", "os.chown"):
                module = self.caller()
                if module:
                    self._check_path(module, args[0], "", "chmod")
            elif event == "os.listdir":
                module = self.caller()
                if module:
                    self._check_path(module, args[0], "", "listdir")
            elif event == "shutil.rmtree":
                module = self.caller()
                if module:
                    self._check_path(module, args[0], "", "remove")
            elif event in ("shutil.copyfile", "shutil.copy", "shutil.move"):
                module = self.caller()
                if module:
                    self._check_path(module, args[0], "", "copy")
                    self._check_path(module, args[1], "", "copy")
            elif event == "tempfile.mkstemp":
                module = self.caller()
                if module and args:
                    self._check_path(module, args[0], "", "tempfile")
            elif event == "socket.connect":
                module = self.caller()
                if module:
                    self._check_host(
                        module, args[1] if len(args) > 1 else None, "connect"
                    )
            elif event == "socket.getaddrinfo":
                module = self.caller()
                if module:
                    self._check_host(module, args[0], "resolve")
            elif event in ("os.system",):
                module = self.caller()
                if module:
                    self._check_argv(module, [_decode(args[0])], "spawn")
            elif event in ("subprocess.Popen", "_posixsubprocess.fork_exec"):
                module = self.caller()
                if not module:
                    return
                payload = (
                    args[1]
                    if event.startswith("_posixsubprocess") and len(args) > 1
                    else args[0]
                )
                if isinstance(payload, (list, tuple)):
                    self._check_argv(
                        module, [_decode(item) for item in payload], "spawn"
                    )
                else:
                    self._check_argv(module, [_decode(payload)], "spawn")
            elif event in ("exec", "eval", "compile"):
                module = self.caller()
                if module and "dyn" not in self.capabilities_for(module):
                    self._deny(
                        module,
                        event,
                        _decode(args[0])[:120] if args else "",
                        "dynamic code defeats every review the owner gave the source",
                    )
            elif event == "marshal.loads":
                module = self.caller()
                if module and "dyn" not in self.capabilities_for(module):
                    self._deny(
                        module,
                        "unmarshal",
                        "bytecode",
                        "marshalled code is unreviewable",
                    )
            elif event == "import":
                module = self.caller()
                if not module:
                    return
                name = _decode(args[0]).split(".")[0]
                blocked = set(BLOCKED_IMPORTS) | {
                    str(item) for item in self._setting("blocked_imports", []) or []
                }
                if name in blocked and "dyn" not in self.capabilities_for(module):
                    self._deny(
                        module,
                        f"import {name}",
                        name,
                        "this module reaches capabilities the AST review cannot see",
                    )
        except CapabilityDenied:
            raise
        except RecursionError:
            raise
        except Exception:
            # A governor that cannot decide must not silently allow.
            if module:
                self._record(module, event, "governor error")
                logger.exception("egress: failed to evaluate %s for %s", event, module)
                raise CapabilityDenied(
                    f"{module} may not perform {event}: governor error"
                ) from None
            logger.debug("egress: hook error for trusted code", exc_info=True)

    # ---------------------------------------------------------------- install

    def install(self) -> bool:
        """Register the audit hook. Hooks cannot be removed once installed."""
        if self.installed:
            return False
        sys.addaudithook(self._hook)
        self.installed = True
        logger.info(
            "Egress governor installed (capabilities: %s)", ", ".join(CAPABILITIES)
        )
        return True

    def summary(self) -> str:
        allowed = (
            ", ".join(sorted(self.allowed_hosts())) or "any host (allow-list empty)"
        )
        return f"enforced={self.enforce}\nhosts: {allowed}\ncapabilities: " + ", ".join(
            f"{name} -> {', '.join(sorted(self.capabilities_for(name))) or 'none'}"
            for name in sorted(self._setting("capabilities", {}) or {})
        )
