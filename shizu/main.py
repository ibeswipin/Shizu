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

import asyncio
import contextlib
import logging
import signal

from pyrogram.methods.utilities.idle import idle

from shizu import auth, database, loader
from shizu.besafe import BeSafe
from shizu.database.frontend import MultiAccountDB
from shizu.egress import EgressGovernor
from shizu.ratelimit import ApiLimiter
from shizu.security import SafeMode


async def main():
    """Main function"""

    try:
        me, app, tapp = await auth.Auth().authorize()
    except (asyncio.CancelledError, KeyboardInterrupt):
        logging.info("Shizu startup interrupted; shutting down.")
        return True

    if auth.args.setup_only:
        if tapp is not None:
            await tapp.disconnect()
        await app.disconnect()
        logging.info("Account authorization completed. Shizu is ready to start.")
        return True

    try:
        await app.initialize()
        db = database.db
        # Wrap the database with multi-account isolation.
        # Every section read/write is prefixed with the current user_id.
        mdb = MultiAccountDB(db)
        mdb.switch(me.id)
        database.mdb = mdb
        ApiLimiter(db).attach(app)
        modules = loader.ModulesManager(app, db, me)
        guard = BeSafe()
        await guard.protect_secrets(app, tapp)
        guard.install()
        guard.attach(app, "invoke", 0)

        # Runtime capability wall for everything that is not core. It is
        # installed after BeSafe so that provenance is already resolvable, and
        # before the modules load so no third-party top-level code runs outside
        # it. Audit hooks cannot be removed afterwards.
        governor = EgressGovernor(db)
        governor.install()
        modules.governor = governor

        if tapp is not None:
            guard.attach(tapp, "_call", 1)
            app.tl = tapp
        else:
            app.tl = "Not enabled"

        await modules.load(app)

        if not db.get("shizu.me", "me", None):
            id_ = (await app.get_me()).id
            db.set("shizu.me", "me", id_)

        logging.info("Shizu is online — accepting commands")

        # Placeholder dispositions so kurigram's idle() installs its own
        # SIGINT/SIGTERM handlers and shuts the process down gracefully.
        # aiogram polling runs with handle_signals=False (see bot/core.py),
        # otherwise it swallows SIGTERM, stops only its own polling and
        # leaves the userbot idling forever.
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(Exception):
                signal.signal(sig, lambda *_: None)

        await idle()
        SafeMode.stopped_cleanly(db)
    finally:
        if getattr(app, "web_panel", None):
            try:
                await app.web_panel.stop()
            except Exception:
                logging.exception("Could not close the web dashboard")
        if tapp is not None:
            await tapp.disconnect()
        if getattr(app, "telethon_connections", None):
            await app.telethon_connections.close()
        if app.is_initialized:
            await app.stop()
        elif app.is_connected:
            await app.disconnect()

    logging.info("Shizu is shutting down...")
    return True
