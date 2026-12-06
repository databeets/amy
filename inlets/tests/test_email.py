"""Tests for read-only IMAP email inlet (`readonly=True`, `BODY.PEEK[]`)."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from email.message import EmailMessage

from amy_inlets.config import EmailConfig
from amy_inlets.inlets.email_inlet import EmailInlet


class _FakeIMAP4SSL:
    def __init__(self, messages_by_uid: dict[str, bytes]) -> None:
        self.messages_by_uid = messages_by_uid
        self.select_calls: list[tuple[str, bool]] = []
        self.uid_calls: list[tuple[object, ...]] = []
        self.logged_out = False
        self.closed = False

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        _ = (user, password)
        return "OK", [b"Logged in"]

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.select_calls.append((mailbox, readonly))
        return "OK", [b"2"]

    def uid(self, command: str, *args: object) -> tuple[str, list[object]]:
        self.uid_calls.append((command, *args))
        cmd = command.upper()
        if cmd == "SEARCH":
            uid_bytes = " ".join(sorted(self.messages_by_uid)).encode("ascii")
            return "OK", [uid_bytes]
        if cmd == "FETCH":
            uid = str(args[0])
            spec = str(args[1])
            if "BODY.PEEK[]" not in spec:
                raise AssertionError(f"Expected BODY.PEEK[], got {spec}")
            raw = self.messages_by_uid[uid]
            return "OK", [(b"1 (BODY[] ...)", raw)]
        raise AssertionError(f"Unexpected IMAP UID command: {command}")

    def close(self) -> tuple[str, list[bytes]]:
        self.closed = True
        return "OK", [b"Closed"]

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_out = True
        return "BYE", [b"Logout"]


def _make_plain_email() -> bytes:
    msg = EmailMessage()
    msg["From"] = "=?UTF-8?B?QWxpY2UgVMO8cmluZw==?= <alice@example.com>"
    msg["Subject"] = "=?UTF-8?Q?Action_needed:_Q1_budget_sign-off?="
    msg["Date"] = "Tue, 01 Dec 2026 09:00:00 +0000"
    msg["Message-ID"] = "<budget-123@mail.example.com>"
    msg.set_content("Hi,\n\nPlease approve the Q1 compute budget by Thursday.\n\nThanks!")
    return msg.as_bytes()


def _make_html_only_email() -> bytes:
    msg = EmailMessage()
    msg["From"] = "ops@example.com"
    msg["Subject"] = "Certificate renewal notice"
    msg["Date"] = "Tue, 01 Dec 2026 10:00:00 +0000"
    msg.set_content(
        "<html><head><style>body{color:red;}</style></head>"
        "<body><p>TLS cert for <b>api.example.com</b> expires in 14 days.</p>"
        "<script>alert(1)</script></body></html>",
        subtype="html",
    )
    return msg.as_bytes()


class EmailTests(unittest.TestCase):
    def test_imap_readonly_body_peek_and_mime_parsing(self) -> None:
        fake_imap = _FakeIMAP4SSL(
            {
                "101": _make_plain_email(),
                "102": _make_html_only_email(),
            }
        )
        cfg = EmailConfig(
            enabled=True,
            host="imap.example.com",
            port=993,
            username="me@example.com",
            password_env="IMAP_PASSWORD",
            folder="INBOX",
            search_criteria="FLAGGED",
            lookback_days=7,
        )
        inlet = EmailInlet(
            cfg,
            "secret-pw",
            imap_factory=lambda host, port: fake_imap,
        )

        items = inlet.poll(now=datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
        self.assertEqual(len(items), 2)
        self.assertEqual(fake_imap.select_calls, [("INBOX", True)])
        self.assertTrue(fake_imap.closed)
        self.assertTrue(fake_imap.logged_out)

        # Verify search included FLAGGED and SINCE and fetches used BODY.PEEK[]
        search_call = fake_imap.uid_calls[0]
        self.assertEqual(search_call[0], "search")
        self.assertIn("FLAGGED", search_call)
        self.assertIn("SINCE", search_call)

        by_ref = {item.external_ref: item for item in items}
        self.assertIn("mail:budget-123@mail.example.com", by_ref)
        plain_card = by_ref["mail:budget-123@mail.example.com"]
        self.assertEqual(plain_card.board, "amy")
        self.assertEqual(plain_card.lane, "inbox")
        self.assertEqual(plain_card.source, "email://budget-123@mail.example.com")
        self.assertIn("Action needed: Q1 budget sign-off", plain_card.title)
        self.assertIn("Alice Türing", plain_card.body)
        self.assertIn("Please approve the Q1 compute budget by Thursday.", plain_card.body)

        html_cards = [i for k, i in by_ref.items() if k.startswith("mail:sha256-")]
        self.assertEqual(len(html_cards), 1)
        self.assertEqual(
            html_cards[0].source,
            f"email://{html_cards[0].external_ref.removeprefix('mail:')}",
        )
        self.assertIn("TLS cert for api.example.com expires in 14 days.", html_cards[0].body)
        self.assertNotIn("alert(1)", html_cards[0].body)
        self.assertNotIn("color:red", html_cards[0].body)


if __name__ == "__main__":
    unittest.main()
