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

"""Restricted database wrapper for third-party modules.

Prevents modules from accessing the full database. Only the module's own
namespace (named after the module) is accessible. All other sections are
silently ignored, protecting sensitive data like bot tokens, owner IDs,
session strings, and security settings.
"""

from shizu.database.frontend import Database


class ModuleDB(Database):
    """Database wrapper that scopes access to a single module's namespace.

    Only allows reading/writing to the module's own section named after it.
    Attempts to access any other section silently return defaults or do nothing.
    """

    def __init__(self, db: Database, module_name: str):
        # We cannot subclass Database properly because it requires a location.
        # Instead, we wrap the parent database and delegate all access.
        self._parent = db
        self._module_name = module_name

    def get(self, name: str, key: str, default=None):
        """Get a value, but only from the module's own namespace."""
        if name != self._module_name:
            return default
        try:
            return self._parent.get(name, key, default)
        except Exception:
            return default

    def set(self, name: str, key: str, value):
        """Set a value, but only in the module's own namespace."""
        if name != self._module_name:
            return None  # silently ignore writes to other sections
        try:
            return self._parent.set(name, key, value)
        except Exception:
            pass

    def pop(self, name: str, key: str = None, default=None):
        """Pop a value, but only from the module's own namespace."""
        if name != self._module_name:
            return default
        try:
            return self._parent.pop(name, key, default)
        except Exception:
            return default

    def __getitem__(self, name):
        """Return empty dict for non-module sections, real data for own."""
        if name != self._module_name:
            return {}
        return self._parent[name]

    def __setitem__(self, name, value):
        """Only allow setting own section."""
        if name == self._module_name:
            self._parent[name] = value

    def __contains__(self, name):
        """Only own section is visible."""
        return name == self._module_name

    def __repr__(self):
        return object.__repr__(self)