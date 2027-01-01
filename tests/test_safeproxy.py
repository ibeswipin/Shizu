# Shizu Copyright (C) 2023-2026  Ibeswipin
# Tests for the SafeClient facade: dangerous-RPC guard and bypass closure.
#
# Run: python -m unittest discover -s tests -v

import unittest

from shizu.dbproxy import SecurityError
from shizu.safeproxy import (
    DANGEROUS_TL_REQUESTS,
    ChatPolicy,
    SafeClient,
    SafeTelethon,
    wrap,
)


class _FakePolicy:
    """Policy that allows everything; used so only the danger guard is tested."""

    def check(self, chat_id):
        return None


class _FakeClient:
    """Stand-in for pyrogram.Client exposing the capabilities the facade hides."""

    db = None
    me_id = None
    tl = None

    async def send_message(self, chat_id, text, **kwargs):
        return (chat_id, text)

    def export_session_string(self):
        return "session-string-leak"


class SafeClientDangerTests(unittest.TestCase):
    def make(self, name="mod"):
        return SafeClient(_FakeClient(), _FakePolicy(), name=name)

    def test_dangerous_rpc_blocked_by_direct_name(self):
        """DeleteAccountRequest must be refused by name on the facade."""
        with self.assertRaises(SecurityError) as ctx:
            _ = self.make().DeleteAccountRequest
        self.assertIn("DeleteAccountRequest", str(ctx.exception))

    def test_dangerous_rpc_blocked_by_string_game_getattr(self):
        """getattr with a concatenated name must still be refused."""
        with self.assertRaises(SecurityError):
            getattr(self.make(), "Delete" + "AccountRequest")

    def test_all_denylisted_requests_refused(self):
        for name in DANGEROUS_TL_REQUESTS:
            with self.assertRaises(SecurityError):
                getattr(self.make(), name)

    def test_session_export_unreachable(self):
        """export_session_string must not leak, even spelled around."""
        safe = self.make()
        with self.assertRaises(AttributeError):
            _ = safe.export_session_string
        with self.assertRaises(AttributeError):
            getattr(safe, "export_" + "session_string")
        self.assertFalse(hasattr(safe, "export_session_string"))

    def test_raw_client_hidden(self):
        """_client, _policy, _tl, _name and the instance dict must not resolve."""
        safe = self.make()
        for name in ("_client", "_policy", "_tl", "_name"):
            with self.assertRaises(AttributeError):
                getattr(safe, name)
            self.assertFalse(hasattr(safe, name))
        with self.assertRaises(AttributeError):
            _ = safe.__dict__
        with self.assertRaises((AttributeError, TypeError)):
            vars(safe)

    def test_bypass_via_private_name_raises(self):
        """The documented bypass attempt safe._client must fail closed."""
        safe = self.make()
        with self.assertRaises(AttributeError):
            safe._client.export_session_string()

    def test_class_dict_does_not_carry_the_client(self):
        """The class dict is inspectable but must not expose the raw client."""
        safe = self.make()
        self.assertNotIn("_client", type(safe).__dict__)

    def test_probe_records_denied_attributes(self):
        safe = self.make()
        with self.assertRaises(AttributeError):
            safe.storage  # noqa: B018
        self.assertIn("storage", safe.denied_attributes)

    def test_allowed_methods_still_work(self):
        safe = self.make()
        self.assertTrue(callable(safe.send_message))
        self.assertFalse(hasattr(safe, "invoke"))
        self.assertFalse(hasattr(safe, "get_file"))


class SafeTelethonDangerTests(unittest.TestCase):
    def make(self):
        return SafeTelethon(_FakeClient(), ChatPolicy(None, None), name="mod")

    def test_dangerous_rpc_blocked(self):
        with self.assertRaises(SecurityError):
            self.make().DeleteAccountRequest  # noqa: B018
        with self.assertRaises(SecurityError):
            self.make().ResetAuthorizationsRequest  # noqa: B018

    def test_raw_client_hidden(self):
        safe = self.make()
        for name in ("_client", "_policy", "__dict__"):
            with self.assertRaises(AttributeError):
                getattr(safe, name)
        self.assertFalse(hasattr(safe, "_client"))
        self.assertFalse(hasattr(safe, "export_session_string"))


class WrapTests(unittest.TestCase):
    def test_wrap_guards_facade(self):
        """wrap() must refuse dangerous names on the pyrogram facade."""
        wrapped = wrap(_FakeClient(), name="mod")
        with self.assertRaises(SecurityError):
            wrapped.DeleteAccountRequest  # noqa: B018
        # The fake client has no Telethon bridge, so tl stays None.
        self.assertIsNone(wrapped.tl)


if __name__ == "__main__":
    unittest.main()
