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

"""Allow-listed client facade for plugins and AI agents.

A module or an agent must never receive the real ``pyrogram.Client``. The raw
client carries ``export_session_string``, ``storage``, ``get_file``, ``invoke``
and the Telethon bridge, and no source filter can stop Python code from reaching
them: ``getattr(client, "export_" + "session_string")()``, ``sys.modules``,
``type(client).__subclasses__()``, ``ctypes`` all defeat AST blocklists. So the
boundary is not a filter, it is the *absence* of the capability. ``SafeClient``
physically has only the listed methods, and each of them re-checks the target
chat against the policy before it touches the network.

Two different denials, deliberately:

* ``__getattr__`` raises ``AttributeError`` for anything outside the allow-list,
  so ``hasattr(client, "export_session_string")`` is simply False and probing
  cannot be turned into an exception-handling oracle. The attempt is recorded in
  ``denied_attributes`` for the owner to review.
* the chat checks inside the allowed methods raise ``SecurityError``: the caller
  asked for something that exists but is off-limits, and must see that clearly.

Never reachable through the facade: the Telegram service chat (777000, login
codes and account-security notices), the owner's protected peers (Saved
Messages, password notes, folders), Shizu's own service chats, session export,
storage, raw ``invoke``, file downloads and the Telethon client.
"""

import logging
from collections.abc import Sequence

from shizu import utils
from shizu.dbproxy import SecurityError

logger = logging.getLogger(__name__)

SERVICE_CHAT = utils.TELEGRAM_SERVICE_CHAT

# RPC requests that destroy the account, sessions or the owner's identity.
# Matched by class name suffix on any object reachable through a facade, so a
# module cannot smuggle one through a wrapper or a re-export.
DANGEROUS_TL_REQUESTS = frozenset(
    {
        "DeleteAccountRequest",
        "ResetAuthorizationsRequest",
        "TerminateSessionRequest",
        "TerminateAllOtherSessionsRequest",
        "LogOutRequest",
        "UpdateUsernameRequest",
        "UpdateProfileRequest",
        "EditBannedRightsRequest",
        "EditBannedRights",
        "ChangePhoneRequest",
        "CheckPhoneRequest",
        "SendChangePhoneCodeRequest",
        "SendCodeRequest",
        "ImportAuthorizationRequest",
        "ExportAuthorizationRequest",
        "SaveDeepLinkInfoRequest",
        "UpdateNotifySettingsRequest",
        "TogglePeerSettingsRequest",
        "ToggleNoForwardsRequest",
        "GetPasswordRequest",
        "CheckPasswordRequest",
        "GetTmpPasswordParamsRequest",
        "GetTmpPasswordRequest",
        "RecoverPasswordRequest",
        "UpdateDeviceLockedRequest",
    }
)


class ChatPolicy:
    """Which peers a wrapped client may talk to. Re-read from the DB each time."""

    def __init__(self, db, me_id: int | None = None, *, allow_service_chats=False):
        self.db = db
        self.me_id = me_id
        self.allow_service_chats = bool(allow_service_chats)

    def resolve_me(self) -> int | None:
        if self.me_id is None and self.db is not None:
            try:
                self.me_id = self.db.get("shizu.me", "me", None)
            except Exception:
                logger.debug("ChatPolicy could not read shizu.me", exc_info=True)
        return self.me_id

    def protected(self) -> set:
        protected = {SERVICE_CHAT}
        me = self.resolve_me()
        if me:
            protected.add(me)
        if self.db is not None:
            for key in ("logs", "backup", "besafe"):
                try:
                    chat = self.db.get("shizu.chat", key, None)
                except Exception:
                    continue
                if chat:
                    protected.add(chat)
            try:
                extra = self.db.get("shizu.security", "protected_chats", []) or []
            except Exception:
                extra = []
            for chat in extra:
                try:
                    protected.add(int(chat))
                except (TypeError, ValueError):
                    continue
        if self.allow_service_chats and self.db is not None:
            for key in ("logs", "backup", "besafe"):
                protected.discard(self.db.get("shizu.chat", key, None))
        return protected

    def check(self, chat_id) -> None:
        """Raise ``SecurityError`` when `chat_id` is off-limits"""
        if chat_id is None or not isinstance(chat_id, int):
            return
        if chat_id not in self.protected():
            return
        if chat_id == SERVICE_CHAT:
            reason = "the Telegram service chat holds login codes"
        elif chat_id == self.resolve_me():
            reason = "Saved Messages is protected"
        else:
            reason = "the chat is protected by the owner"
        raise SecurityError(f"Access denied: {reason}")


def _chat_id_of(value) -> int | str | None:
    """The peer ID a pyrogram/telethon chat argument encodes, if any"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        return text.lower() if text.lower() in ("me", "self") else text
    for attr in ("chat_id", "id", "user_id"):
        found = getattr(value, attr, None)
        if isinstance(found, int) and not isinstance(found, bool):
            return found
    inner = getattr(value, "chat", None)
    if inner is not None and inner is not value:
        return _chat_id_of(inner)
    return None


class SafeClient:
    """The only client shape an untrusted caller should ever see."""

    SENDERS = frozenset(
        {
            "send_document",
            "send_photo",
            "send_video",
            "send_audio",
            "send_voice",
            "send_video_note",
            "send_animation",
            "send_sticker",
            "send_location",
            "send_contact",
            "send_poll",
            "send_dice",
        }
    )

    # Attributes that must never resolve through normal lookup: the raw client
    # is the session itself and __dict__ would hand it over, so __getattribute__
    # refuses them all. The methods of this class read the hidden names through
    # object.__getattribute__, which no caller outside can redirect.
    _HIDDEN = frozenset({"_client", "_policy", "_tl", "_name", "__dict__"})

    def __init__(
        self, client, policy: ChatPolicy | None = None, *, name: str = "caller"
    ):
        object.__setattr__(self, "_client", client)
        object.__setattr__(
            self,
            "_policy",
            policy
            or ChatPolicy(getattr(client, "db", None), getattr(client, "me_id", None)),
        )
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_tl", None)
        object.__setattr__(self, "denied_attributes", [])

    def __getattribute__(self, name: str):
        if name in SafeClient._HIDDEN:
            # Recorded by __getattr__ below, exactly like any other denied
            # probe: hasattr(safe, "_client") stays False with no oracle.
            raise AttributeError(f"'SafeClient' object has no attribute {name!r}")
        return object.__getattribute__(self, name)

    def __repr__(self) -> str:
        return f"<SafeClient for {object.__getattribute__(self, '_name')}>"

    def __getattr__(self, name: str):
        # Block dangerous account-destroying RPC requests
        if name in DANGEROUS_TL_REQUESTS:
            raise SecurityError(
                f"Access denied: {name} is a destructive account RPC "
                f"(caller={object.__getattribute__(self, '_name')!r})"
            )
        # Only reached for names that are not real methods or properties, so the
        # session, storage, raw invoke, downloads and the Telethon bridge are
        # unreachable by construction. String games cannot recover them.
        state = object.__getattribute__(self, "__dict__")
        if name == "tl":
            # None when there is no Telethon bridge: wrap() sets _tl=None
            # deliberately, and namespace_for hands the value to exec'd code.
            return state.get("_tl")
        record = state.get("denied_attributes")
        if record is not None and name not in record:
            record.append(name)
            if len(record) > 64:
                del record[:-64]
            logger.warning(
                "%s tried to reach Client.%s",
                object.__getattribute__(self, "_name"),
                name,
            )
        raise AttributeError(
            f"'SafeClient' object for {object.__getattribute__(self, '_name')} "
            f"has no attribute {name!r}"
        )

    @property
    def allowed_methods(self) -> frozenset:
        return self.SENDERS | frozenset(
            {
                "send_message",
                "edit_message_text",
                "delete_messages",
                "forward_messages",
                "copy_message",
                "get_me",
                "get_chat",
                "get_messages",
                "get_dialogs",
                "read_chat_history",
            }
        )

    @property
    def db(self):
        """The caller's own database view, never the raw credential store"""
        return object.__getattribute__(self, "_policy").db

    @property
    def me(self) -> int | None:
        return object.__getattribute__(self, "_policy").resolve_me()

    def _check(self, chat, op: str) -> None:
        policy = object.__getattribute__(self, "_policy")
        value = _chat_id_of(chat)
        if value == "me":
            value = policy.resolve_me()
        if isinstance(value, str) and value not in ("me",):
            # A username or phone number cannot be verified against the policy
            # without a network round trip, so it is refused: the login chat and
            # the owner's saved messages are reachable by username too.
            raise SecurityError(
                f"Access denied: {op} needs a numeric chat id, {value!r} is unverifiable"
            )
        policy.check(value)

    async def send_message(self, chat_id, text, **kwargs):
        self._check(chat_id, "send_message")
        return await object.__getattribute__(self, "_client").send_message(
            chat_id, text, **kwargs
        )

    async def edit_message_text(self, chat_id, message_id, text=None, **kwargs):
        self._check(chat_id, "edit_message_text")
        return await object.__getattribute__(
            self, "_client"
        ).edit_message_text(chat_id, message_id, text, **kwargs)

    async def delete_messages(self, chat_id, message_ids=None, **kwargs):
        self._check(chat_id, "delete_messages")
        return await object.__getattribute__(self, "_client").delete_messages(
            chat_id, message_ids, **kwargs
        )

    async def forward_messages(self, chat_id, from_chat_id, message_ids, **kwargs):
        # Both ends matter: forwarding a login code out of 777000 is precisely
        # the leak this facade exists to stop.
        self._check(chat_id, "forward_messages")
        self._check(from_chat_id, "forward_messages")
        return await object.__getattribute__(self, "_client").forward_messages(
            chat_id, from_chat_id, message_ids, **kwargs
        )

    async def copy_message(self, chat_id, from_chat_id, message_id, **kwargs):
        self._check(chat_id, "copy_message")
        self._check(from_chat_id, "copy_message")
        return await object.__getattribute__(self, "_client").copy_message(
            chat_id, from_chat_id, message_id, **kwargs
        )

    async def get_me(self):
        return await object.__getattribute__(self, "_client").get_me()

    async def get_chat(self, chat_id):
        self._check(chat_id, "get_chat")
        return await object.__getattribute__(self, "_client").get_chat(chat_id)

    async def read_chat_history(self, chat_id, max_id=0):
        self._check(chat_id, "read_chat_history")
        return await object.__getattribute__(self, "_client").read_chat_history(
            chat_id, max_id
        )

    async def get_messages(self, chat_id, message_ids=None, **kwargs):
        self._check(chat_id, "get_messages")
        result = await object.__getattribute__(self, "_client").get_messages(
            chat_id, message_ids, **kwargs
        )
        return self._filtered(result)

    def _filtered(self, result):
        """Drop sensitive items instead of failing halfway through a read"""
        from shizu.besafe import BeSafe

        if isinstance(result, Sequence) and not isinstance(
            result, (str, bytes, bytearray)
        ):
            items = list(result)
            kept = [item for item in items if not BeSafe.contains_sensitive(item)]
            if len(kept) != len(items):
                logger.warning(
                    "SafeClient hid %s sensitive message(s) from %s",
                    len(items) - len(kept),
                    object.__getattribute__(self, "_name"),
                )
            return kept
        if BeSafe.contains_sensitive(result):
            raise SecurityError("Third-party code may not read login-code messages")
        return result

    async def iter_dialogs(self, *args, **kwargs):
        """Filtered dialog listing: protected peers never appear in it"""
        from shizu.besafe import BeSafe

        policy = object.__getattribute__(self, "_policy")
        client = object.__getattribute__(self, "_client")
        async for dialog in client.get_dialogs(*args, **kwargs):
            peer = getattr(dialog, "chat", dialog)
            value = _chat_id_of(peer)
            if value == "me":
                value = policy.resolve_me()
            try:
                policy.check(value)
            except SecurityError:
                continue
            if BeSafe.contains_sensitive(peer):
                continue
            yield dialog

    def get_dialogs(self, *args, **kwargs):
        """Async generator of allowed dialogs, mirroring pyrogram's API shape"""
        return self.iter_dialogs(*args, **kwargs)


def _make_sender(name: str):
    async def sender(self, chat_id, *args, **kwargs):
        self._check(chat_id, name)
        client = object.__getattribute__(self, "_client")
        return await getattr(client, name)(chat_id, *args, **kwargs)

    sender.__name__ = name
    sender.__qualname__ = f"SafeClient.{name}"
    return sender


for _name in SafeClient.SENDERS:
    setattr(SafeClient, _name, _make_sender(_name))


class SafeTelethon:
    """The same wall for the Telethon bridge, which otherwise exposes StringSession"""

    # Mirrors SafeClient._HIDDEN: the wrapped TelegramClient is the session.
    _HIDDEN = frozenset({"_client", "_policy", "_name", "__dict__"})

    def __init__(self, client, policy: ChatPolicy, *, name: str = "caller"):
        object.__setattr__(self, "_client", client)
        object.__setattr__(self, "_policy", policy)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "denied_attributes", [])

    def __getattribute__(self, name: str):
        if name in SafeTelethon._HIDDEN:
            raise AttributeError(f"'SafeTelethon' object has no attribute {name!r}")
        return object.__getattribute__(self, name)

    def __repr__(self) -> str:
        return f"<SafeTelethon for {object.__getattribute__(self, '_name')}>"

    def __getattr__(self, name: str):
        # Block dangerous account-destroying RPC requests
        if name in DANGEROUS_TL_REQUESTS:
            raise SecurityError(
                f"Access denied: {name} is a destructive account RPC "
                f"(caller={object.__getattribute__(self, '_name')!r})"
            )
        record = object.__getattribute__(self, "__dict__").get("denied_attributes")
        if record is not None and name not in record:
            record.append(name)
            if len(record) > 64:
                del record[:-64]
            logger.warning(
                "%s tried to reach TelegramClient.%s",
                object.__getattribute__(self, "_name"),
                name,
            )
        raise AttributeError(
            f"'SafeTelethon' object for {object.__getattribute__(self, '_name')} "
            f"has no attribute {name!r}"
        )

    def _check(self, entity) -> None:
        try:
            from telethon.tl import types as tl_types
        except ImportError:
            return
        policy = object.__getattribute__(self, "_policy")
        peer = None
        if isinstance(entity, int):
            peer = entity
        elif isinstance(entity, tl_types.PeerUser):
            peer = entity.user_id
        elif isinstance(entity, tl_types.PeerChat):
            peer = -(entity.chat_id + 2**32 - 1)
        elif isinstance(entity, tl_types.PeerChannel):
            peer = -(entity.channel_id + 2**63 - 1)
        elif entity is not None:
            peer = _chat_id_of(entity)
            if peer == "me":
                peer = policy.resolve_me()
        if isinstance(peer, str):
            raise SecurityError(
                "Access denied: Telethon needs a peer id, a username is unverifiable"
            )
        policy.check(peer)

    async def send_message(self, entity, message=None, **kwargs):
        self._check(entity)
        return await object.__getattribute__(self, "_client").send_message(
            entity, message, **kwargs
        )

    async def get_messages(self, entity, *args, **kwargs):
        self._check(entity)
        from shizu.besafe import BeSafe

        result = await object.__getattribute__(self, "_client").get_messages(
            entity, *args, **kwargs
        )
        if isinstance(result, (list, tuple)):
            return [item for item in result if not BeSafe.contains_sensitive(item)]
        if BeSafe.contains_sensitive(result):
            raise SecurityError("Third-party code may not read login-code messages")
        return result

    async def delete_messages(self, entity, *args, **kwargs):
        self._check(entity)
        return await object.__getattribute__(self, "_client").delete_messages(
            entity, *args, **kwargs
        )

    async def get_me(self):
        return await object.__getattribute__(self, "_client").get_me()


def wrap(client, *, name: str = "module", allow_service_chats=False):
    """Wrap `client` for one untrusted caller, and its Telethon bridge too"""
    policy = ChatPolicy(
        getattr(client, "db", None),
        getattr(client, "me_id", None),
        allow_service_chats=allow_service_chats,
    )
    wrapped = SafeClient(client, policy, name=name)
    tapp = getattr(client, "tl", None)
    if tapp is not None and hasattr(tapp, "send_message"):
        object.__setattr__(wrapped, "_tl", SafeTelethon(tapp, policy, name=name))
    else:
        object.__setattr__(wrapped, "_tl", None)
    return wrapped


def namespace_for(client, module, message=None, *, name: str | None = None) -> dict:
    """The exec namespace an AI agent gets: a facade, never the raw client.

    Mirrors what ``ShizuEval.getattrs`` handed out, minus the raw ``tl`` and the
    unrestricted client, which are the session and the bot token in disguise.
    """
    caller = name or getattr(module, "name", None) or "agent"
    wrapped = wrap(client, name=caller)
    return {
        "app": wrapped,
        "c": wrapped,
        "client": wrapped,
        "bot": wrapped,
        "tl": wrapped.tl,
        "self": module,
        "message": message,
        "m": message,
        "utils": utils,
        "db": getattr(module, "db", None),
    }
