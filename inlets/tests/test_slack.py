"""Tests for read-only Slack inlet and Socket Mode event normalizer."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from amy_inlets.config import SlackConfig
from amy_inlets.inlets.slack import (
    ALLOWED_SLACK_METHODS,
    SlackApiClient,
    SlackInlet,
    handle_socket_event,
)


class _FakeSlackTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str], timeout: float) -> Any:
        _ = (headers, timeout)
        parsed = urlsplit(url)
        method = parsed.path.rsplit("/", 1)[-1]
        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        self.calls.append((method, params))

        if method == "auth.test":
            return {"ok": True, "user_id": "U_ME"}
        if method == "stars.list":
            return {
                "ok": True,
                "items": [
                    {
                        "type": "message",
                        "channel": "C_GEN",
                        "message": {
                            "ts": "1700000001.000100",
                            "user": "U_ALICE",
                            "text": "Please review Q1 staffing doc",
                            "permalink": "https://slack.example.com/archives/C_GEN/p1700000001000100",
                        },
                    }
                ],
                "paging": {"pages": 1},
            }
        if method == "conversations.list":
            return {
                "ok": True,
                "channels": [
                    {"id": "D_DM1", "name": "U_BOB", "is_im": True},
                    {"id": "C_ARCH", "name": "architecture"},
                    {"id": "C_INC", "name": "inc-204-cache-storm"},
                    {"id": "C_GEN", "name": "general"},
                ],
                "response_metadata": {"next_cursor": ""},
            }
        if method == "conversations.info":
            cid = params["channel"]
            names = {
                "C_GEN": {"id": "C_GEN", "name": "general"},
                "C_ARCH": {"id": "C_ARCH", "name": "architecture"},
                "C_INC": {"id": "C_INC", "name": "inc-204-cache-storm"},
                "D_DM1": {"id": "D_DM1", "name": "U_BOB", "is_im": True},
            }
            return {"ok": True, "channel": names[cid]}
        if method == "conversations.history":
            cid = params["channel"]
            if cid == "D_DM1":
                return {
                    "ok": True,
                    "messages": [
                        {"ts": "1700000002.000200", "user": "U_BOB", "text": "Got 5m to sync?"},
                        {"ts": "1700000002.000300", "user": "U_ME", "text": "Sure, after 2pm"},
                    ],
                }
            if cid == "C_ARCH":
                return {
                    "ok": True,
                    "messages": [
                        {
                            "ts": "1700000003.000100",
                            "thread_ts": "1700000003.000100",
                            "reply_count": 1,
                            "user": "U_CAROL",
                            "text": "RFC-019: Event bus partitioning",
                        }
                    ],
                }
            if cid == "C_INC":
                return {
                    "ok": True,
                    "messages": [
                        {
                            "ts": "1700000004.000100",
                            "user": "U_ONCALL",
                            "text": "Sev-2 Redis failover in progress",
                        }
                    ],
                }
            if cid == "C_GEN":
                return {
                    "ok": True,
                    "messages": [
                        {
                            "ts": "1700000005.000100",
                            "user": "U_DAVE",
                            "text": "Hey <@U_ME> thoughts?",
                        },
                        {"ts": "1700000005.000200", "user": "U_DAVE", "text": "Unrelated chatter"},
                    ],
                }
        if method == "conversations.replies":
            return {
                "ok": True,
                "messages": [
                    {
                        "ts": "1700000003.000100",
                        "user": "U_CAROL",
                        "text": "RFC-019: Event bus partitioning",
                    },
                    {
                        "ts": "1700000003.000200",
                        "user": "U_DAN",
                        "text": "What about ordering guarantees?",
                    },
                ],
            }
        if method == "chat.getPermalink":
            ts_slug = params["message_ts"].replace(".", "")
            return {
                "ok": True,
                "permalink": f"https://slack.example.com/archives/{params['channel']}/p{ts_slug}",
            }
        raise AssertionError(f"Unexpected Slack method: {method}")


class SlackTests(unittest.TestCase):
    def test_strict_readonly_blocks_write_methods(self) -> None:
        client = SlackApiClient("xoxb-test")
        with self.assertRaises(ValueError):
            client.call("chat.postMessage", {"channel": "C1", "text": "nope"})

    def test_poller_routing_threads_and_readonly_audit(self) -> None:
        transport = _FakeSlackTransport()
        cfg = SlackConfig(
            enabled=True,
            channels=("architecture", "inc-*", "general"),
            poll_saved=True,
            poll_dms=True,
        )
        client = SlackApiClient("xoxb-test", getter=transport)
        inlet = SlackInlet(cfg, "xoxb-test", client=client)

        items = inlet.poll(now=datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
        by_ref = {item.external_ref: item for item in items}

        self.assertEqual(len(by_ref), 5)
        self.assertEqual(by_ref["slack:C_GEN:1700000001.000100"].board, "amy")
        self.assertEqual(by_ref["slack:C_GEN:1700000001.000100"].lane, "inbox")
        self.assertEqual(
            by_ref["slack:C_GEN:1700000001.000100"].source,
            "https://slack.example.com/archives/C_GEN/p1700000001000100",
        )
        self.assertEqual(by_ref["slack:D_DM1:1700000002.000200"].board, "amy")
        self.assertEqual(by_ref["slack:D_DM1:1700000002.000200"].lane, "inbox")
        self.assertNotIn("slack:D_DM1:1700000002.000300", by_ref)  # skipped self DM
        self.assertEqual(by_ref["slack:C_ARCH:1700000003.000100"].board, "reviews")
        self.assertEqual(by_ref["slack:C_ARCH:1700000003.000100"].lane, "inbox")
        self.assertIn(
            "What about ordering guarantees?", by_ref["slack:C_ARCH:1700000003.000100"].body
        )
        self.assertEqual(by_ref["slack:C_INC:1700000004.000100"].board, "incidents")
        self.assertEqual(by_ref["slack:C_INC:1700000004.000100"].lane, "active")
        self.assertEqual(by_ref["slack:C_GEN:1700000005.000100"].board, "amy")  # mention
        self.assertEqual(by_ref["slack:C_GEN:1700000005.000100"].lane, "inbox")
        self.assertNotIn("slack:C_GEN:1700000005.000200", by_ref)  # unmentioned chatter ignored

        # Verify every Slack call was in the read-only allowlist
        for method, _ in transport.calls:
            self.assertIn(method, ALLOWED_SLACK_METHODS)

    def test_socket_mode_event_normalizer(self) -> None:
        cfg = SlackConfig(enabled=True, user_id="U_ME")

        star_envelope = {
            "envelope_id": "env-1",
            "type": "events_api",
            "payload": {
                "event": {
                    "type": "star_added",
                    "item": {
                        "type": "message",
                        "channel": "C_TEAM",
                        "channel_name": "team",
                        "message": {
                            "ts": "1700100000.000100",
                            "user": "U_BOB",
                            "text": "Follow up on migration timeline",
                            "permalink": "https://slack.example.com/archives/C_TEAM/p1700100000000100",
                        },
                    },
                }
            },
        }
        star_items = handle_socket_event(star_envelope, cfg)
        self.assertEqual(len(star_items), 1)
        self.assertEqual(star_items[0].external_ref, "slack:C_TEAM:1700100000.000100")
        self.assertEqual(star_items[0].board, "amy")

        mention_envelope = {
            "payload": {
                "event": {
                    "type": "app_mention",
                    "channel": "C_RFCS",
                    "channel_name": "rfcs",
                    "user": "U_ALICE",
                    "ts": "1700200000.000100",
                    "text": "<@U_ME> please review RFC-22",
                }
            }
        }
        mention_items = handle_socket_event(mention_envelope, cfg)
        self.assertEqual(len(mention_items), 1)
        self.assertEqual(mention_items[0].board, "reviews")
        self.assertEqual(mention_items[0].lane, "inbox")

        dm_envelope = {
            "payload": {
                "event": {
                    "type": "message",
                    "channel_type": "im",
                    "channel": "D99",
                    "user": "U_CAROL",
                    "ts": "1700300000.000100",
                    "text": "Quick question about SLOs",
                }
            }
        }
        dm_items = handle_socket_event(dm_envelope, cfg)
        self.assertEqual(len(dm_items), 1)
        self.assertEqual(dm_items[0].board, "amy")
        self.assertEqual(dm_items[0].external_ref, "slack:D99:1700300000.000100")

        deleted_msg = {
            "payload": {
                "event": {
                    "type": "message",
                    "subtype": "message_deleted",
                    "channel_type": "im",
                    "channel": "D99",
                    "ts": "1700300000.000200",
                }
            }
        }
        self.assertEqual(handle_socket_event(deleted_msg, cfg), [])


if __name__ == "__main__":
    unittest.main()
