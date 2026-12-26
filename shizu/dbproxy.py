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

"""Scoped database view for third-party modules.

``registration.bind_class`` used to hand every module the raw ``Database``. The
bot token lives in ``shizu.bot``, the account id and language in ``shizu.me``,
the Telethon session material in ``shizu.telethon``, the BeSafe approval journal
in ``ShizuBeSafe`` and the service-chat ids in ``shizu.chat`` — so
``self.db.get("shizu.bot", "token")`` was a one-line token theft, and it needed
no file access at all, which put it completely outside the audit-hook governor.

A module therefore gets this view instead: it can read and write its own section
and a short list of public keys, and everything else raises. The view is a real
mapping, so ``db["shizu.bot"]``, ``db.items()``, ``len(db)`` and iteration are
scoped the same way — a leak through the dict interface would be as good as a
leak through ``get``.
"""

import collections.abc
import logging

logger = logging.getLogger(__name__)


class SecurityError(PermissionError):
    """Raised when a caller crosses the chat, session or database wall.

    Defined here rather than in ``safeproxy`` because this module is a leaf: the
    database resolves it during ``shizu.utils`` import, and importing the proxy
    back would close that cycle.
    """

# Keys a third-party module may read outside its own section. These are the
# values the base ``loader.Module`` and the translator need.
PUBLIC_READ = {
    "shizu.loader": frozenset({"prefixes", "aliases"}),
    "shizu.me": frozenset({"lang"}),
}

# Sections a module may write, beyond its own.
OWN_PREFIX = "shizu."


class ModuleDB(collections.abc.MutableMapping):
    """One module's view of the bot database"""

    def __init__(self, db, module_name: str, *, extra_read=None, extra_write=None):
        self._db = db
        self._module = module_name
        self._read = dict(PUBLIC_READ)
        for section, keys in (extra_read or {}).items():
            self._read[section] = frozenset(set(self._read.get(section, ())) | set(keys))
        self._write = frozenset(extra_write or ())

    # ------------------------------------------------------------- policy

    def _own(self, section) -> bool:
        return section == self._module or str(section).startswith(f"{self._module}.")

    def _can_read(self, section) -> bool:
        if self._own(section):
            return True
        allowed = self._read.get(section)
        return allowed is not None

    def _can_read_key(self, section, key) -> bool:
        if self._own(section):
            return True
        allowed = self._read.get(section)
        return allowed is not None and key in allowed

    def _can_write(self, section) -> bool:
        return self._own(section) or section in self._write

    def _deny(self, action: str, section) -> None:
        logger.warning("%s denied %s of section %s", self._module, action, section)
        raise SecurityError(
            f"{self._module} may not {action} section {section!r}: it holds the "
            "account credentials, the bot token or another module's data"
        )

    @property
    def readable_sections(self) -> frozenset:
        return frozenset({self._module}) | frozenset(self._read)

    # -------------------------------------------------------------- mapping

    def get(self, section: str, key, default=None):
        if not self._can_read_key(section, key):
            if not self._can_read(section):
                self._deny("read", section)
            return default
        return self._db.get(section, key, default)

    def set(self, section: str, key, value):
        if not self._can_write(section):
            self._deny("write", section)
        return self._db.set(section, key, value)

    def pop(self, section: str, key=None, default=None):
        if not self._can_write(section):
            self._deny("write", section)
        return self._db.pop(section, key, default)

    def __getitem__(self, section):
        if not self._own(section):
            self._deny("read", section)
        return self._db[section]

    def __setitem__(self, section, value):
        if not self._can_write(section):
            self._deny("write", section)
        self._db[section] = value

    def __delitem__(self, section):
        if not self._can_write(section):
            self._deny("delete", section)
        del self._db[section]

    def __contains__(self, section) -> bool:
        return self._own(section) or (section in self._read and section in self._db)

    def __iter__(self):
        yield self._module

    def __len__(self) -> int:
        return 1

    def keys(self):
        return [self._module]

    def values(self):
        return [self._db[self._module]] if self._module in self._db else []

    def items(self):
        return [(self._module, self._db[self._module])] if self._module in self._db else []

    def copy(self) -> dict:
        return {self._module: dict(self._db.get(self._module, {}) or {})}

    def setdefault(self, section, default=None):
        if not self._can_write(section):
            self._deny("write", section)
        return self._db.setdefault(section, default)

    def update(self, data=None, **kwargs):
        for section in list(dict(data or {}).keys()) + list(kwargs.keys()):
            if not self._can_write(section):
                self._deny("write", section)
        if data:
            self._db.update(data)
        if kwargs:
            self._db.update(**kwargs)

    def clear(self):
        self._deny("delete", "the whole database")

    def save(self) -> None:
        self._db.save()

    def __repr__(self) -> str:
        return f"<ModuleDB for {self._module}>"

    def __getattr__(self, name: str):
        # ``location``, ``replace``, ``_write`` and every LightDB internal stay
        # unreachable: the file path and bulk-replace are how the account is read.
        raise AttributeError(
            f"'ModuleDB' for {self._module} has no attribute {name!r}"
        )


def caller_module(frame) -> str | None:
    """The third-party module behind `frame`, or None when the caller is trusted.

    Same rule as the egress governor: the first decisive frame wins, and the
    bot's own internals own the operation instead of blaming the module that
    triggered them. The caller passes its own frame explicitly, because the
    ``__getattr__`` machinery lives in a ``shizu.*`` module and would otherwise
    be mistaken for the bot's plumbing.
    """
    from shizu.besafe import BeSafe

    origin = BeSafe.origin.get()
    if origin is not None:
        return origin
    while frame is not None:
        registered = BeSafe._namespaces.get(id(frame.f_globals))
        if registered is not None:
            return registered[1]
        name = frame.f_globals.get("__name__", "")
        if isinstance(name, str) and name.startswith("shizu."):
            return None
        frame = frame.f_back
    return None


def view_for(db, frame, *, extra_read=None, extra_write=None):
    """The raw store for trusted callers, a scoped view for everyone else"""
    module = caller_module(frame)
    if module is None:
        return db
    return ModuleDB(db, module, extra_read=extra_read, extra_write=extra_write)
