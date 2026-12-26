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


import inspect
import sys
from importlib.machinery import ModuleSpec

from shizu import utils
from shizu.dbproxy import ModuleDB
from shizu.loader.compat import TelethonCompatibility
from shizu.loader.compiler import ModuleCompiler
from shizu.loader.handlers import HandlerRegistry
from shizu.loader.models import Module
from shizu.loader.provenance import is_core_source
from shizu.translator import Strings, Translator


class ModuleRegistrar:
    """Create module instances while preserving collision checks and injected API."""

    def __init__(self, manager):
        self.manager = manager

    def register(
        self,
        module_name: str,
        file_path: str = "",
        spec: ModuleSpec = None,
        is_telethon: bool = False,
    ) -> Module:
        previous = sys.modules.get(module_name)
        if any(
            type(core).__module__ == module_name
            for core in getattr(self.manager, "_core_modules", ())
        ):
            raise ValueError(f"{module_name} clashes with a core module")
        trusted = is_core_source(module_name, file_path, spec)
        try:
            module = ModuleCompiler.execute_module(module_name, file_path, spec)
            return self._register(module, is_telethon, trusted)
        except Exception:
            if previous is None:
                sys.modules.pop(module_name, None)
            else:
                sys.modules[module_name] = previous
            raise

    def _register(self, module, is_telethon, trusted):
        if not utils.owner_premium(self.manager) and any(
            inspect.isclass(value)
            and issubclass(value, Module)
            and utils.requires_premium(value)
            for value in vars(module).values()
        ):
            raise utils.PremiumRequired("This module requires Telegram Premium")
        instance = None
        handlers = HandlerRegistry(self.manager)
        for value in vars(module).values():
            if (
                not inspect.isclass(value)
                or not issubclass(value, Module)
                or value is Module
                or value.__module__ != module.__name__
            ):
                continue
            self.replace_clashing(module, value)
            self.bind_class(value, trusted)
            instance = value()
            self.bind_instance(instance, is_telethon)
            handlers.collect(instance)
            if trusted:
                self.manager._core_modules.append(instance)
            try:
                TelethonCompatibility(self.manager).configure_instance(instance)
                self.manager.modules.append(instance)
                handlers.register(instance)
            except Exception:
                if trusted:
                    self.manager._core_modules[:] = [
                        core
                        for core in self.manager._core_modules
                        if core is not instance
                    ]
                handlers.remove(instance)
                raise
        handlers.add_hidden(instance)
        return instance

    def replace_clashing(self, module, value):
        manager = self.manager
        clashing = [
            m
            for m in manager.modules
            if m.__class__.__name__ == value.__name__
            or getattr(m, "name", None) == getattr(value, "name", None)
        ]
        if any(manager.is_core(m) for m in clashing):
            raise ValueError(f"{value.__name__} clashes with a core module")
        for existing in clashing:
            manager.unload_module(existing, True)
        # Replacement teardown must not remove the new module's namespace.
        sys.modules[module.__name__] = module

    def bind_class(self, value, trusted: bool = False):
        manager = self.manager
        # A core module owns the bot's state, so it keeps the raw database. A
        # third-party module gets a scoped view: the bot token, the account
        # section, the Telethon session material and the BeSafe journal are not
        # readable from a plugin, and neither is another plugin's data.
        value.db = (
            manager._db
            if trusted
            else ModuleDB(manager._db, getattr(value, "name", None) or value.__name__)
        )
        value.all_modules = manager
        value.bot = manager.bot_manager
        value._bot = manager.bot_manager.bot
        value.inline_bot = manager.bot_manager.bot
        value.inline = manager.bot_manager
        value.me = manager.me
        value.tg_id = manager.me.id
        value._tg_id = manager.me.id
        value.app = manager._app
        value._app = manager._app
        value.strings = Strings(
            value, Translator(manager._app, manager._db), manager._db
        )
        value.userbot = "Shizu"
        value.get_mod = manager.get_module
        value.prefix = manager._db.get("shizu.loader", "prefixes", ["."])
        value.lookup = manager._lookup

        if utils.is_tl_enabled(manager._app):
            value.client = manager._app.tl
            value._client = manager._app.tl
            value.tl = manager._app.tl

    def bind_instance(self, instance, is_telethon):
        manager = self.manager
        if is_telethon:
            instance.m__telethon = True

        instance.reconfmod = manager.config_reconfigure
        instance.shizu = True
        instance.hidden = manager.hidden
        instance.inline = manager.bot_manager

        if utils.is_tl_enabled(manager._app):
            instance.client = manager._app.tl
            instance._client = manager._app.tl
            instance.tl = manager._app.tl
