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

"""Per-message helper surface, restored for Kurigram.

v2 installed the helpers on the ``pyrogram.types.Message`` *class*
(``extrapatchs.MessageMagic`` invoked from ``loader/manager.py``), so every
message object carried ``answer`` / ``get_args`` / ``get_args_raw`` /
``get_args_html`` / ``app`` / ``client`` / ``inline``: the inbound message, the
messages watchers received, and every message returned by ``answer``.

Kurigram has no ``get_args*``, and an instance attribute is a plain value, not a
descriptor, so a helper must be a closure over one concrete message. ``bind``
installs exactly that and never touches the class. It runs before watchers and
again on every message ``utils.answer`` returns, which keeps the v2 chaining
idiom intact::

    message = await message.answer("working…")   # returned message is bound
    message = await message.answer(final_output)  # edits the same message

Binding is skipped for Telethon messages: v2 patched only the Pyrogram class,
and ``utils.answer`` resolves the Telethon client from ``message._client``, so
``client`` must keep pointing at the Telethon client there.
"""

import logging

_BOUND = "__shizu_helpers_bound"


def _set(message, name, value) -> bool:
    try:
        object.__setattr__(message, name, value)
        return True
    except (AttributeError, TypeError):
        try:
            setattr(message, name, value)
            return True
        except (AttributeError, TypeError):
            logging.debug("Cannot bind %s on %s", name, type(message).__name__)
            return False


def bind(message, app=None, *, force: bool = False):
    """Install the v2 helper surface on `message` and return `message`."""
    if message is None:
        return None

    from shizu import utils

    if utils.is_telethon_message(message):
        return message

    if getattr(message, _BOUND, False) and not force:
        return message

    client = (
        app or getattr(message, "_client", None) or getattr(message, "client", None)
    )

    def answer(response, *args, **kwargs):
        return utils.answer(message, response, *args, **kwargs)

    def get_args():
        return utils.get_args(message)

    def get_args_raw():
        return utils.get_args_raw(message) or ""

    def get_args_html():
        return utils.get_args_html(message)

    _set(message, "answer", answer)
    _set(message, "get_args", get_args)
    _set(message, "get_args_raw", get_args_raw)
    _set(message, "get_args_html", get_args_html)

    if client is not None:
        _set(message, "app", client)
        _set(message, "client", client)
        _set(message, "inline", getattr(client, "_inline", None))

    _set(message, _BOUND, True)
    return message


def bind_all(result, app=None):
    """Bind every message inside an ``utils.answer`` result (single or list)."""
    if result is None:
        return None
    if isinstance(result, (list, tuple)):
        for item in result:
            bind(item, app)
        return result
    return bind(result, app)


def is_bound(message) -> bool:
    """True when `message` already carries the helper surface."""
    return bool(getattr(message, _BOUND, False))
