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
import functools
import inspect
import logging
from collections import defaultdict

from pyrogram.session.session import SessionState

logger = logging.getLogger(__name__)


class MediaSessionGuard:
    """Replaces cached media sessions that got stuck while reconnecting.

    Kurigram caches one media session per DC and reuses it forever. When a restart
    hangs in `STOPPING`, every download through that DC times out until Shizu
    restarts. The guard gives such a session a grace period to come back, then drops
    it from the cache so Kurigram opens a fresh one."""

    GRACE = 10

    def __init__(self):
        self._locks = defaultdict(asyncio.Lock)
        # Stops of evicted sessions can hang, which is why they were evicted, so they
        #  run in the background. The set keeps the tasks referenced until they end.
        self._stopping = set()

    def attach(self, client) -> None:
        original = client.get_session
        signature = inspect.signature(original)

        @functools.wraps(original)
        async def get_session(*args, **kwargs):
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            params = bound.arguments

            if (
                params["is_media"]
                and not params["is_cdn"]
                and not params["temporary"]
                and not params["business_connection_id"]
            ):
                dc_id = params["dc_id"] or await client.storage.dc_id()
                await self._heal(client, dc_id)

            return await original(*args, **kwargs)

        client.get_session = get_session

    async def _heal(self, client, dc_id: int) -> None:
        async with self._locks[dc_id]:
            session = client.media_sessions.get(dc_id)

            if session is None or session.state is SessionState.STARTED:
                return

            try:
                await asyncio.wait_for(session.is_started.wait(), self.GRACE)
            except asyncio.TimeoutError:
                pass
            else:
                return

            if client.media_sessions.get(dc_id) is not session:
                return

            logger.warning(
                "Media session for DC %s stayed %s for %ss, opening a new one",
                dc_id,
                session.state.name,
                self.GRACE,
            )

            del client.media_sessions[dc_id]

            # `stop()` also marks the session to stay stopped, so a restart still in
            #  flight does not bring the evicted session back.
            task = asyncio.create_task(session.stop())
            self._stopping.add(task)
            task.add_done_callback(self._stopped)

    def _stopped(self, task: asyncio.Task) -> None:
        self._stopping.discard(task)

        if not task.cancelled() and task.exception() is not None:
            logger.debug(
                "Evicted media session failed to stop", exc_info=task.exception()
            )
