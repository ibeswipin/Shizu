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


__all__ = ["Database", "db"]

import sys

from shizu.database.frontend import Database

# The real store is private. ``db`` is resolved per access so that a third-party
# module importing it gets its scoped ``ModuleDB`` while the bot's own internals
# keep the raw store. Nothing in the tree assigns ``database.db``, so the
# module-level ``__getattr__`` is the single door.
_store = Database("./db.json")


def __getattr__(name: str):
    if name == "db":
        from shizu.dbproxy import view_for

        # Never cached: the view belongs to whoever asks, and the first caller
        # must not decide what every later caller receives.
        return view_for(_store, sys._getframe(1))
    if name == "raw_db":
        return _store
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
