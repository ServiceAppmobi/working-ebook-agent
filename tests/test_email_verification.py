"""Testy weryfikacji adresów + suppression (stdlib unittest, bez sieci).

Uruchomienie: python -m unittest discover -s tests
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import email_verification as ev  # noqa: E402


class FakeSMTP:
    replies = {}

    def __init__(self, host, port, timeout=None):
        self.host = host

    def ehlo(self, helo):
        return 250, b"ok"

    def mail(self, sender):
        return 250, b"ok"

    def rcpt(self, recipient):
        for needle, reply in self.replies.items():
            if needle in recipient:
                return reply
        return 250, b"ok"

    def rset(self):
        return 250, b"ok"

    def quit(self):
        return 221, b"bye"

    def close(self):
        pass


class VerificationTest(unittest.TestCase):
    def setUp(self):
        ev._MX_CACHE.clear()
        ev._PROBE_CACHE.clear()
        ev._CATCH_ALL_CACHE.clear()
        FakeSMTP.replies = {}

    def test_syntax_and_personal(self):
        self.assertTrue(ev.syntax_ok("jan.kowalski@gmail.com"))
        self.assertTrue(ev.is_personal("jan.kowalski@gmail.com"))
        self.assertFalse(ev.syntax_ok("not-an-email"))
        self.assertFalse(ev.syntax_ok("a@b"))

    def test_no_mx_rejected(self):
        with mock.patch.object(ev, "mx_hosts", return_value=[]):
            result = ev.verify_email("klient@brak-mx.example.org")
        self.assertFalse(result["sendable"])
        self.assertEqual(result["reason"], "no_mx")

    def test_mx_failure_unverified_transactional_sends(self):
        with mock.patch.object(ev, "mx_hosts", return_value=None):
            self.assertFalse(ev.verify_email("klient@example.org")["sendable"])
            result = ev.verify_email("klient@example.org",
                                     allow_unverified_mx=True)
        self.assertTrue(result["sendable"])
        self.assertEqual(result["status"], "unverified")

    def test_blocked_port25_is_unverified_not_rejected(self):
        def blocked(host, port, timeout=None):
            raise OSError("port 25 blocked")

        with mock.patch.object(ev, "mx_hosts", return_value=["mx.example.org"]):
            result = ev.verify_email("klient@example.org", smtp_factory=blocked)
        self.assertTrue(result["sendable"])
        self.assertEqual(result["status"], "unverified")

    def test_user_unknown_and_mailbox_full(self):
        with mock.patch.object(ev, "mx_hosts", return_value=["mx.example.org"]):
            FakeSMTP.replies = {"ghost": (550, b"5.1.1 User unknown")}
            result = ev.verify_email("ghost@example.org", smtp_factory=FakeSMTP)
            self.assertFalse(result["sendable"])
            self.assertEqual(result["reason"], "user_unknown")
            ev._PROBE_CACHE.clear()
            FakeSMTP.replies = {"full": (552, b"Mailbox full")}
            result = ev.verify_email("full@example.org", smtp_factory=FakeSMTP)
            self.assertFalse(result["sendable"])
            self.assertEqual(result["reason"], "mailbox_full")

    def test_catch_all_role_lower_confidence_personal_ok(self):
        with mock.patch.object(ev, "mx_hosts", return_value=["mx.example.org"]):
            result = ev.verify_email("info@firma.example.org",
                                     smtp_factory=FakeSMTP)
        self.assertTrue(result["sendable"])
        self.assertEqual(result["status"], "catch_all")
        self.assertTrue(result["role"])
        self.assertLessEqual(result["confidence"], 0.65)
        ev._PROBE_CACHE.clear()
        ev._CATCH_ALL_CACHE.clear()
        FakeSMTP.replies = {"serviceapp-verify": (550, b"User unknown")}
        with mock.patch.object(ev, "mx_hosts", return_value=["mx.gmail.com"]):
            result = ev.verify_email("jan.kowalski@gmail.com",
                                     smtp_factory=FakeSMTP)
        self.assertTrue(result["sendable"])
        self.assertTrue(result["personal"])


class SuppressionTest(unittest.TestCase):
    def test_json_store_permanent_soft_and_bounce_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ev.JsonSuppressionStore(Path(tmp) / "suppression.json")
            self.assertEqual(store.check("klient@example.org"), (False, ""))
            store.record_permanent("klient@example.org", "hard_bounce")
            blocked, reason = store.check("klient@example.org")
            self.assertTrue(blocked)
            self.assertIn("hard_bounce", reason)
            # Soft bounce: pauza, po limicie prób suppression na zawsze.
            self.assertEqual(store.record_soft("soft@example.org", "soft_bounce"),
                             "soft")
            self.assertTrue(store.check("soft@example.org")[0])
            store.record_soft("soft@example.org", "soft_bounce")
            self.assertEqual(store.record_soft("soft@example.org", "soft_bounce"),
                             "permanent")
            store.record_attempt(sent=True)
            store.record_attempt(bounced=True)
            stats = store.stats()
            self.assertEqual(stats["attempted"], 2)
            self.assertEqual(stats["bounce_rate"], 0.5)
            # Stan przeżywa ponowne otwarcie pliku (cache w Actions).
            reopened = ev.JsonSuppressionStore(Path(tmp) / "suppression.json")
            self.assertTrue(reopened.check("klient@example.org")[0])

    def test_pre_send_check_suppresses_definitive_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ev.JsonSuppressionStore(Path(tmp) / "suppression.json")
            with mock.patch.object(ev, "mx_hosts", return_value=[]):
                sendable, reason, _ = ev.pre_send_check(
                    "klient@brak-mx.example.org", store,
                    allow_unverified_mx=True, log=lambda m: None)
            self.assertFalse(sendable)
            self.assertEqual(reason, "no_mx")
            self.assertTrue(store.check("klient@brak-mx.example.org")[0])
            self.assertEqual(store.stats()["skipped"], 1)

    def test_classify_bounce(self):
        self.assertEqual(ev.classify_bounce("complained", None), "permanent")
        self.assertEqual(ev.classify_bounce("suppressed", None), "permanent")
        self.assertEqual(
            ev.classify_bounce("bounced", {"type": "transient",
                                           "message": "try again"}), "soft")
        self.assertIsNone(ev.classify_bounce("delivered", None))


if __name__ == "__main__":
    unittest.main()
