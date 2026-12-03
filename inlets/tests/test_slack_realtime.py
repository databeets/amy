"""Tests for Slack thread snapshot fetcher, real-time action stream, dispatcher, and CLI."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from amy_inlets.cli import main
from amy_inlets.config import (
    ConfigError,
    SlackRealtimeConfig,
    load_config,
    parse_config_dict,
    validate_config,
)
from amy_inlets.dedup import DedupStore
from amy_inlets.inlets.slack import ALLOWED_SLACK_METHODS, SlackApiClient
from amy_inlets.slack_realtime import (
    SlackActionDispatcher,
    SlackActionRecord,
    SlackRealtimePoller,
    build_capture_url,
    build_notify_url,
    handle_realtime_envelope,
    load_vip_user_ids,
    replay_action_log,
)
from amy_inlets.slack_snapshot import (
    extract_linked_urls,
    fetch_thread_snapshot,
    is_google_doc_url,
    parse_slack_permalink,
)
from tests.fake_kaban import FakeKabanServer, FakeKabanState


class _FakeSlackTransport:
    def __init__(self, *, empty_replies_for: set[str] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.empty_replies_for = set(empty_replies_for or ())
        self.users_info_calls: list[str] = []

    def __call__(self, url: str, headers: dict[str, str], timeout: float) -> Any:
        _ = (headers, timeout)
        parsed = urlsplit(url)
        method = parsed.path.rsplit("/", 1)[-1]
        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        self.calls.append((method, params))

        if method == "auth.test":
            return {"ok": True, "user_id": "U_ME"}

        if method == "users.info":
            uid = params["user"]
            self.users_info_calls.append(uid)
            profiles = {
                "U_ALICE": {
                    "id": "U_ALICE",
                    "name": "alice",
                    "profile": {"display_name": "Alice Cooper", "real_name": "Alice C"},
                },
                "U_BOB": {
                    "id": "U_BOB",
                    "name": "bob",
                    "real_name": "Bob Builder",
                    "profile": {"display_name": "", "real_name": "Bob Builder"},
                },
                "U_VIP": {
                    "id": "U_VIP",
                    "name": "vip",
                    "profile": {"display_name": "VIP Lead"},
                },
            }
            if uid not in profiles:
                return {"ok": False, "error": "user_not_found"}
            return {"ok": True, "user": profiles[uid]}

        if method == "conversations.replies":
            ts = params["ts"]
            if ts in self.empty_replies_for:
                return {"ok": False, "error": "thread_not_found"}
            return {
                "ok": True,
                "messages": [
                    {
                        "ts": "1700000000.123456",
                        "user": "U_ALICE",
                        "text": (
                            "Please read "
                            "<https://docs.google.com/document/d/doc123/edit"
                            "?usp=sharing&amp;tab=t.0|RFC Doc> "
                            "and ping <@U_BOB>."
                        ),
                    },
                    {
                        "ts": "1700000001.000100",
                        "thread_ts": "1700000000.123456",
                        "user": "U_BOB",
                        "text": "Also check https://example.com/runbook.",
                    },
                    {
                        "ts": "1700000002.000200",
                        "thread_ts": "1700000000.123456",
                        "user": "U_ALICE",
                        "text": "Updated RFC Doc link above!",
                    },
                ],
                "response_metadata": {"next_cursor": ""},
            }

        if method == "conversations.history":
            cid = params["channel"]
            if cid == "D_VIP1":
                return {
                    "ok": True,
                    "messages": [
                        {
                            "ts": "1700000200.000100",
                            "user": "U_VIP",
                            "text": "Can you take a look at prod latency?",
                        },
                        {
                            "ts": "1700000201.000100",
                            "user": "U_ME",
                            "text": "Looking now",
                        },
                    ],
                }
            if cid == "D_OTHER":
                return {
                    "ok": True,
                    "messages": [
                        {
                            "ts": "1700000250.000100",
                            "user": "U_NONVIP",
                            "text": "Coffee later?",
                        }
                    ],
                }
            return {
                "ok": True,
                "messages": [
                    {
                        "ts": params.get("latest", "1700000999.000100"),
                        "user": "U_BOB",
                        "text": "Standalone message without thread replies",
                    }
                ],
            }

        if method == "reactions.list":
            return {
                "ok": True,
                "items": [
                    {
                        "type": "message",
                        "channel": "C_ENG",
                        "message": {
                            "ts": "1700000000.123456",
                            "user": "U_ALICE",
                            "text": "Please review <https://docs.google.com/document/d/doc123/edit|RFC>",
                            "permalink": "https://acme.slack.com/archives/C_ENG/p1700000000123456",
                            "reactions": [
                                {"name": "zap", "users": ["U_ME"], "count": 1},
                                {"name": "pushpin", "users": ["U_OTHER"], "count": 1},
                            ],
                        },
                    },
                    {
                        "type": "message",
                        "channel": "C_PRI",
                        "message": {
                            "ts": "1700000100.000200",
                            "thread_ts": "1700000090.000100",
                            "user": "U_BOB",
                            "text": "Park this for evening triage",
                            "permalink": "https://acme.slack.com/archives/C_PRI/p1700000100000200?thread_ts=1700000090.000100",
                            "reactions": [
                                {"name": "pushpin", "users": ["U_ME"], "count": 1},
                            ],
                        },
                    },
                    {
                        "type": "message",
                        "channel": "C_NOISE",
                        "message": {
                            "ts": "1700000150.000300",
                            "user": "U_BOB",
                            "text": "Irrelevant emoji",
                            "permalink": "https://acme.slack.com/archives/C_NOISE/p1700000150000300",
                            "reactions": [
                                {"name": "thumbsup", "users": ["U_ME"], "count": 1},
                                {"name": "zap", "users": ["U_OTHER"], "count": 1},
                            ],
                        },
                    },
                ],
                "paging": {"pages": 1},
            }

        if method == "conversations.list":
            return {
                "ok": True,
                "channels": [
                    {"id": "D_VIP1", "name": "U_VIP", "is_im": True},
                    {"id": "D_OTHER", "name": "U_NONVIP", "is_im": True},
                ],
                "response_metadata": {"next_cursor": ""},
            }

        if method == "chat.getPermalink":
            ts_slug = params["message_ts"].replace(".", "")
            return {
                "ok": True,
                "permalink": f"https://acme.slack.com/archives/{params['channel']}/p{ts_slug}",
            }

        raise AssertionError(f"Unexpected Slack method: {method}")


class _FakeSlackHttpServer:
    """In-process HTTP server wrapping a Slack transport callable for CLI integration tests."""

    def __init__(self, transport: _FakeSlackTransport) -> None:
        self.transport = transport
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.base_url = f"http://127.0.0.1:{self._server.server_port}/api"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _FakeSlackHttpServer:
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        transport = self.transport

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                _ = (format, args)

            def do_GET(self) -> None:  # noqa: N802
                payload = transport(self.path, dict(self.headers.items()), 5.0)
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        return Handler


class SlackSnapshotTests(unittest.TestCase):
    def test_parse_slack_permalink_and_errors(self) -> None:
        p1 = parse_slack_permalink("https://acme.slack.com/archives/C01234567/p1700000000123456")
        self.assertEqual(p1.workspace, "acme")
        self.assertEqual(p1.channel_id, "C01234567")
        self.assertEqual(p1.message_ts, "1700000000.123456")
        self.assertIsNone(p1.thread_ts)
        self.assertEqual(p1.effective_thread_ts, "1700000000.123456")

        p2 = parse_slack_permalink(
            "https://acme.slack.com/archives/G999/p1700000005999999?thread_ts=1700000000.123456&cid=G999"
        )
        self.assertEqual(p2.channel_id, "G999")
        self.assertEqual(p2.message_ts, "1700000005.999999")
        self.assertEqual(p2.thread_ts, "1700000000.123456")
        self.assertEqual(p2.effective_thread_ts, "1700000000.123456")

        for bad in (
            "",
            "not-a-url",
            "https://acme.slack.com/messages/C123",
            "https://acme.slack.com/archives/C123/p12345",
            "https://acme.slack.com/archives/C123/p1700000000123456?thread_ts=bad",
        ):
            with self.assertRaises(ValueError):
                parse_slack_permalink(bad)

    def test_extract_linked_urls_and_google_doc_flagging(self) -> None:
        text = (
            "Hey <@U123> check <#C99|eng>, <!here>, <mailto:dev@example.com|email>, "
            "<https://docs.google.com/document/d/abc123/edit?usp=sharing&amp;tab=t.0|Design Doc>, "
            "https://en.wikipedia.org/wiki/Cache_(computing), and https://example.com/spec.md! "
            "Duplicate <https://example.com/spec.md|spec>."
        )
        urls = extract_linked_urls(text)
        self.assertEqual(
            urls,
            [
                "https://docs.google.com/document/d/abc123/edit?usp=sharing&tab=t.0",
                "https://en.wikipedia.org/wiki/Cache_(computing)",
                "https://example.com/spec.md",
            ],
        )
        self.assertTrue(is_google_doc_url(urls[0]))
        self.assertFalse(is_google_doc_url(urls[1]))
        self.assertFalse(is_google_doc_url("https://docs.google.com/spreadsheets/d/xyz/edit"))

    def test_fetch_thread_snapshot_replies_cached_users_and_doc_fetch_isolation(self) -> None:
        transport = _FakeSlackTransport()
        doc_calls: list[list[str]] = []

        def fake_doc_runner(cmd: Any, timeout: float) -> str:
            _ = timeout
            doc_calls.append(list(cmd))
            return "# RFC Doc\n\nSection 1 content.\n"

        snap = fetch_thread_snapshot(
            transport,
            "https://acme.slack.com/archives/C_ENG/p1700000000123456",
            doc_fetch_cmd=["doc-scraper", "--md"],
            doc_runner=fake_doc_runner,
        )
        # U_ALICE appears twice in the thread -> users.info is called once per unique user.
        self.assertEqual(sorted(transport.users_info_calls), ["U_ALICE", "U_BOB"])
        self.assertEqual(len(snap.messages), 3)
        self.assertEqual(snap.messages[0].author, "Alice Cooper")
        self.assertIn("@Bob Builder", snap.messages[0].text)
        self.assertEqual(
            snap.google_doc_urls,
            ("https://docs.google.com/document/d/doc123/edit?usp=sharing&tab=t.0",),
        )
        # doc_fetch_cmd invoked only for the Google Doc URL, not for example.com/runbook
        self.assertEqual(len(doc_calls), 1)
        self.assertEqual(
            doc_calls[0],
            [
                "doc-scraper",
                "--md",
                "https://docs.google.com/document/d/doc123/edit?usp=sharing&tab=t.0",
            ],
        )
        md = snap.render_markdown()
        self.assertIn("## Thread Snapshot", md)
        self.assertIn("## Linked Documents", md)
        self.assertIn("**[Google Doc]**", md)
        self.assertIn("Section 1 content.", md)

        # Timeout or failure in doc_fetch_cmd is isolated cleanly
        def failing_doc_runner(cmd: Any, timeout: float) -> str:
            raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=timeout)

        snap_err = fetch_thread_snapshot(
            transport,
            "https://acme.slack.com/archives/C_ENG/p1700000000123456",
            doc_fetch_cmd=["doc-scraper"],
            doc_runner=failing_doc_runner,
        )
        self.assertEqual(len(snap_err.messages), 3)
        self.assertIn("timed out", snap_err.linked_docs[0].error or "")
        self.assertIn("Document fetch failed", snap_err.render_markdown())

    def test_fetch_thread_snapshot_fallback_to_history_without_links(self) -> None:
        transport = _FakeSlackTransport(empty_replies_for={"1700000999.000100"})
        snap = fetch_thread_snapshot(
            transport,
            "https://acme.slack.com/archives/C_ENG/p1700000999000100",
        )
        self.assertEqual(len(snap.messages), 1)
        self.assertEqual(snap.messages[0].author, "Bob Builder")
        self.assertEqual(snap.linked_urls, ())
        md = snap.render_markdown()
        self.assertIn("## Thread Snapshot", md)
        self.assertNotIn("## Linked Documents", md)


class SlackRealtimeTests(unittest.TestCase):
    def test_self_user_reaction_filter_and_vip_envelope_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vip_file = Path(tmp) / "vips.txt"
            vip_file.write_text(
                "# Engineering leadership\nU_VIP_FILE # VP\n\nU_VIP_2\n",
                encoding="utf-8",
            )
            cfg = SlackRealtimeConfig(
                enabled=True,
                self_user_id="U_ME",
                vip_user_ids=("U_VIP_INLINE",),
                vip_users_file=str(vip_file),
            )
            self.assertEqual(
                load_vip_user_ids(cfg),
                frozenset({"U_VIP_INLINE", "U_VIP_FILE", "U_VIP_2"}),
            )

            # Reaction from OTHER user MUST be ignored
            other_react = {
                "payload": {
                    "team_domain": "acme",
                    "event": {
                        "type": "reaction_added",
                        "user": "U_OTHER",
                        "reaction": "zap",
                        "item_user": "U_ALICE",
                        "item": {"type": "message", "channel": "C1", "ts": "1700000000.123456"},
                        "event_ts": "1700000005.000000",
                    },
                }
            }
            self.assertIsNone(handle_realtime_envelope(other_react, cfg))

            # Empty self_user_id must NEVER match a reaction
            self.assertIsNone(
                handle_realtime_envelope(
                    {
                        "event": {
                            "type": "reaction_added",
                            "user": "",
                            "reaction": "zap",
                            "item": {"type": "message", "channel": "C1", "ts": "1700000000.123456"},
                        }
                    },
                    SlackRealtimeConfig(self_user_id=""),
                )
            )

            # Self reaction zap -> capture_now
            self_zap = {
                "payload": {
                    "team_domain": "acme",
                    "event": {
                        "type": "reaction_added",
                        "user": "U_ME",
                        "reaction": "zap",
                        "item_user": "U_ALICE",
                        "item": {"type": "message", "channel": "C1", "ts": "1700000000.123456"},
                        "event_ts": "1700000005.000000",
                    },
                }
            }
            rec_cap = handle_realtime_envelope(self_zap, cfg)
            assert rec_cap is not None
            self.assertEqual(rec_cap.action, "capture_now")
            self.assertEqual(rec_cap.dedup_key, "slack-action:capture_now:C1:1700000000.123456")
            self.assertEqual(rec_cap.triggering_user, "U_ME")
            self.assertEqual(rec_cap.sender_user, "U_ALICE")
            self.assertEqual(
                rec_cap.permalink,
                "https://acme.slack.com/archives/C1/p1700000000123456",
            )

            # Self reaction pushpin -> park
            self_pin = {
                "event": {
                    "type": "reaction_added",
                    "user": "U_ME",
                    "reaction": "pushpin",
                    "item_user": "U_BOB",
                    "item": {
                        "type": "message",
                        "channel": "C1",
                        "ts": "1700000000.123456",
                        "thread_ts": "1700000000.000100",
                    },
                }
            }
            rec_park = handle_realtime_envelope(self_pin, cfg)
            assert rec_park is not None
            self.assertEqual(rec_park.action, "park")
            self.assertEqual(rec_park.dedup_key, "slack-action:park:C1:1700000000.123456")
            # Different action on same message produces a distinct dedup_key
            self.assertNotEqual(rec_cap.dedup_key, rec_park.dedup_key)

            # VIP DM -> vip_signal (non-VIP and self ignored)
            vip_dm = {
                "event": {
                    "type": "message",
                    "channel_type": "im",
                    "channel": "D10",
                    "user": "U_VIP_FILE",
                    "ts": "1700000300.000100",
                    "text": "Need your eyes on the rollout plan",
                }
            }
            rec_vip = handle_realtime_envelope(vip_dm, cfg)
            assert rec_vip is not None
            self.assertEqual(rec_vip.action, "vip_signal")
            self.assertEqual(rec_vip.dedup_key, "slack-action:vip_signal:D10:1700000300.000100")

            # VIP app_mention -> vip_signal
            vip_mention = {
                "event": {
                    "type": "app_mention",
                    "channel": "C_GEN",
                    "user": "U_VIP_INLINE",
                    "ts": "1700000400.000100",
                    "text": "<@U_ME> thoughts?",
                }
            }
            rec_mention = handle_realtime_envelope(vip_mention, cfg)
            assert rec_mention is not None
            self.assertEqual(rec_mention.action, "vip_signal")

            # Non-VIP DM -> None
            self.assertIsNone(
                handle_realtime_envelope(
                    {
                        "event": {
                            "type": "message",
                            "channel_type": "im",
                            "channel": "D11",
                            "user": "U_RANDOM",
                            "ts": "1700000401.000100",
                            "text": "Hi",
                        }
                    },
                    cfg,
                )
            )
            # Self DM even if self added to VIP list -> ignored
            cfg_self_vip = SlackRealtimeConfig(self_user_id="U_ME", vip_user_ids=("U_ME",))
            self.assertIsNone(
                handle_realtime_envelope(
                    {
                        "event": {
                            "type": "message",
                            "channel_type": "im",
                            "channel": "D11",
                            "user": "U_ME",
                            "ts": "1700000402.000100",
                            "text": "Note to self",
                        }
                    },
                    cfg_self_vip,
                )
            )

    def test_poller_reactions_list_and_vip_dms_strict_readonly(self) -> None:
        transport = _FakeSlackTransport()
        cfg = SlackRealtimeConfig(
            enabled=True,
            self_user_id="",  # auto-resolved via auth.test -> U_ME
            vip_user_ids=("U_VIP",),
        )
        client = SlackApiClient("xoxp-test", getter=transport)
        poller = SlackRealtimePoller(cfg, client=client)
        records = poller.poll(now=datetime(2026, 12, 3, 12, 0, tzinfo=UTC))

        by_key = {r.dedup_key: r for r in records}
        self.assertEqual(len(by_key), 3)
        self.assertIn("slack-action:capture_now:C_ENG:1700000000.123456", by_key)
        self.assertIn("slack-action:park:C_PRI:1700000100.000200", by_key)
        self.assertIn("slack-action:vip_signal:D_VIP1:1700000200.000100", by_key)
        # Other user's pushpin on C_ENG and zap on C_NOISE must NOT be emitted
        self.assertNotIn("slack-action:park:C_ENG:1700000000.123456", by_key)
        self.assertNotIn("slack-action:capture_now:C_NOISE:1700000150.000300", by_key)

        for method, _ in transport.calls:
            self.assertIn(method, ALLOWED_SLACK_METHODS)

    def test_dispatcher_capture_park_vip_dedup_and_replay(self) -> None:
        transport = _FakeSlackTransport()
        slack_client = SlackApiClient("xoxp-test", getter=transport)
        kaban_state = FakeKabanState(
            boards={
                "amy": "inbox",
                "personal": "inbox",
                "reviews": "inbox",
            }
        )

        with tempfile.TemporaryDirectory() as tmp, FakeKabanServer(kaban_state) as srv:
            base = Path(tmp)
            db_path = base / "state" / "dedup.db"
            log_path = base / "state" / "slack-actions.jsonl"
            cfg = SlackRealtimeConfig(
                enabled=True,
                self_user_id="U_ME",
                vip_user_ids=("U_VIP",),
                target_board="personal",
                park_lane="inbox",
                action_log_path=str(log_path),
            )
            launched_urls: list[str] = []
            fallback_calls: list[tuple[str, str, str]] = []

            from amy_inlets.kaban_client import KabanClient

            kaban = KabanClient(srv.base_url, actor="agent:inlet")

            rec_capture = SlackActionRecord(
                action="capture_now",
                channel_id="C_ENG",
                message_ts="1700000000.123456",
                thread_ts=None,
                permalink="https://acme.slack.com/archives/C_ENG/p1700000000123456",
                triggering_user="U_ME",
                sender_user="U_ALICE",
                event_time="2023-11-14T22:13:20Z",
                text_preview="Please review RFC",
                emoji="zap",
            )
            rec_park = SlackActionRecord(
                action="park",
                channel_id="C_ENG",
                message_ts="1700000000.123456",
                thread_ts=None,
                permalink="https://acme.slack.com/archives/C_ENG/p1700000000123456",
                triggering_user="U_ME",
                sender_user="U_ALICE",
                event_time="2023-11-14T22:13:21Z",
                text_preview="Please review RFC",
                emoji="pushpin",
            )
            rec_vip = SlackActionRecord(
                action="vip_signal",
                channel_id="D_VIP1",
                message_ts="1700000200.000100",
                thread_ts=None,
                permalink="https://acme.slack.com/archives/D_VIP1/p1700000200000100",
                triggering_user="U_VIP",
                sender_user="U_VIP",
                event_time="2023-11-14T22:16:40Z",
                text_preview="Prod latency check",
                emoji=None,
            )

            # Dry-run writes nothing and launches nothing
            with DedupStore(db_path, read_only=True) as ro_store:
                dry_disp = SlackActionDispatcher(
                    cfg,
                    ro_store,
                    kaban_client=kaban,
                    slack_client=slack_client,
                    action_log_path=log_path,
                    dry_run=True,
                    url_launcher=launched_urls.append,
                )
                dry_stats = dry_disp.dispatch_batch([rec_capture, rec_capture, rec_park, rec_vip])
                self.assertEqual(dry_stats.dry_run_would_dispatch, 3)
                self.assertEqual(dry_stats.skipped_duplicate, 1)
                self.assertEqual(launched_urls, [])
                self.assertFalse(db_path.exists())
                self.assertFalse(log_path.exists())
                self.assertEqual(kaban_state.cards["personal"], {})

            # Live dispatch: capture_now + park (same message!) + vip_signal
            with DedupStore(db_path) as store:
                disp = SlackActionDispatcher(
                    cfg,
                    store,
                    kaban_client=kaban,
                    slack_client=slack_client,
                    action_log_path=log_path,
                    url_launcher=launched_urls.append,
                )
                stats = disp.dispatch_batch([rec_capture, rec_park, rec_vip])
                self.assertTrue(stats.ok)
                self.assertEqual(stats.dispatched, 3)

                # Verify capture_now URL
                cap_url = launched_urls[0]
                self.assertTrue(cap_url.startswith("amy://capture?"))
                cap_qs = parse_qs(urlsplit(cap_url).query)
                self.assertEqual(cap_qs["link"], [rec_capture.permalink])
                self.assertEqual(cap_qs["channel"], ["C_ENG"])
                self.assertEqual(cap_qs["ts"], ["1700000000.123456"])
                self.assertEqual(unquote(cap_qs["preview"][0]), "Please review RFC")

                # Verify vip_signal URL
                vip_url = launched_urls[1]
                self.assertTrue(vip_url.startswith("amy://notify?"))
                vip_qs = parse_qs(urlsplit(vip_url).query)
                self.assertIn("U_VIP", vip_qs["title"][0])
                self.assertEqual(vip_qs["body"], ["Prod latency check"])
                self.assertEqual(vip_qs["link"], [rec_vip.permalink])

                # Verify park created a self-contained Kaban card on personal/inbox with zero popup
                self.assertEqual(len(launched_urls), 2)
                cards = list(kaban_state.cards["personal"].values())
                self.assertEqual(len(cards), 1)
                parked = cards[0]
                self.assertEqual(parked["lane"], "inbox")
                self.assertEqual(parked["type"], "duty:parked")
                self.assertEqual(parked["external_ref"], "slack-park:C_ENG:1700000000.123456")
                self.assertEqual(parked["source"], rec_park.permalink)
                self.assertIn("## Thread Snapshot", parked["body"])
                self.assertIn("## Linked Documents", parked["body"])
                self.assertIn("Alice Cooper", parked["body"])

                # Re-running same action is suppressed; JSONL has 3 lines
                dup_stats = disp.dispatch_batch([rec_capture, rec_park])
                self.assertEqual(dup_stats.dispatched, 0)
                self.assertEqual(dup_stats.skipped_duplicate, 2)
                lines = [ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln]
                self.assertEqual(len(lines), 3)
                parsed_back = [SlackActionRecord.from_dict(json.loads(ln)) for ln in lines]
                self.assertEqual(parsed_back, [rec_capture, rec_park, rec_vip])

                # Replaying same log on existing store skips all 3 without appending duplicates
                replay_same = replay_action_log(log_path, disp)
                self.assertEqual(replay_same.records_seen, 3)
                self.assertEqual(replay_same.skipped_duplicate, 3)
                self.assertEqual(replay_same.dispatched, 0)
                self.assertEqual(
                    len([ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln]),
                    3,
                )

            # Replaying log into a fresh state dir re-executes capture_now & vip_signal, and
            # Layer 2 remote Kaban dedup prevents duplicating the already-parked card!
            fresh_db = base / "fresh" / "dedup.db"
            fresh_log = base / "fresh" / "slack-actions.jsonl"
            replayed_urls: list[str] = []
            with DedupStore(fresh_db) as fresh_store:
                fresh_disp = SlackActionDispatcher(
                    cfg,
                    fresh_store,
                    kaban_client=kaban,
                    slack_client=slack_client,
                    action_log_path=fresh_log,
                    url_launcher=replayed_urls.append,
                )
                replay_fresh = replay_action_log(log_path, fresh_disp)
                self.assertTrue(replay_fresh.ok)
                self.assertEqual(replay_fresh.dispatched, 3)
                self.assertEqual(len(replayed_urls), 2)
                self.assertEqual(len(kaban_state.cards["personal"]), 1)
                self.assertTrue(fresh_log.is_file())

            # VIP fallback notification when url_launcher fails
            def failing_launcher(_url: str) -> None:
                raise OSError("amy:// handler not registered")

            with DedupStore(base / "fb.db") as fb_store:
                fb_disp = SlackActionDispatcher(
                    cfg,
                    fb_store,
                    url_launcher=failing_launcher,
                    fallback_notifier=lambda t, b, link: fallback_calls.append((t, b, link)),
                )
                fb_res = fb_disp.dispatch(rec_vip)
                self.assertEqual(fb_res.status, "dispatched")
                self.assertEqual(fb_res.detail, "fallback_notifier")
                self.assertEqual(len(fallback_calls), 1)
                self.assertEqual(fallback_calls[0][1], "Prod latency check")

    def test_vip_osascript_fallback_when_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = SlackRealtimeConfig(osascript_fallback=True)
            rec_vip = SlackActionRecord(
                action="vip_signal",
                channel_id="D_VIP1",
                message_ts="1700000200.000100",
                thread_ts=None,
                permalink="https://acme.slack.com/archives/D_VIP1/p1700000200000100",
                triggering_user="U_VIP",
                sender_user="U_VIP",
                event_time="2023-11-14T22:16:40Z",
                text_preview='Ping "urgent" check',
                emoji=None,
            )
            with (
                DedupStore(Path(tmp) / "dedup.db") as store,
                patch("amy_inlets.slack_realtime.sys.platform", "darwin"),
                patch("amy_inlets.slack_realtime.subprocess.run") as mock_run,
            ):
                disp = SlackActionDispatcher(
                    cfg,
                    store,
                    url_launcher=lambda _u: (_ for _ in ()).throw(OSError("no handler")),
                )
                res = disp.dispatch(rec_vip)
                self.assertEqual(res.status, "dispatched")
                self.assertEqual(res.detail, "osascript")
                mock_run.assert_called_once()
                cmd = mock_run.call_args.args[0]
                self.assertEqual(cmd[0], "osascript")
                self.assertIn('display notification "Ping \\"urgent\\" check"', cmd[2])

    def test_url_builders_encode_spaces_with_percent20(self) -> None:
        rec = SlackActionRecord(
            action="capture_now",
            channel_id="C1",
            message_ts="1700000000.123456",
            thread_ts=None,
            permalink="https://acme.slack.com/archives/C1/p1700000000123456",
            triggering_user="U_ME",
            sender_user="U_BOB",
            event_time="2023-11-14T22:13:20Z",
            text_preview="Hello world",
            emoji="zap",
        )
        cap = build_capture_url(rec)
        self.assertIn("preview=Hello%20world", cap)
        self.assertNotIn("+", cap)
        notify = build_notify_url(rec)
        self.assertIn("body=Hello%20world", notify)

    def test_config_parsing_validation_and_example_toml(self) -> None:
        example_path = Path(__file__).resolve().parents[1] / "examples" / "inlets.toml"
        example_cfg = load_config(example_path)
        self.assertFalse(example_cfg.slack_realtime.enabled)
        self.assertEqual(example_cfg.slack_realtime.token_env, "SLACK_USER_TOKEN")
        self.assertEqual(example_cfg.slack_realtime.capture_emoji, "zap")
        self.assertEqual(example_cfg.slack_realtime.park_emoji, "pushpin")
        self.assertEqual(example_cfg.slack_realtime.target_board, "personal")
        self.assertEqual(example_cfg.slack_realtime.park_lane, "inbox")
        self.assertEqual(example_cfg.slack_realtime.poll_interval_seconds, 5)
        self.assertEqual(validate_config(example_cfg), [])

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bad_secret = base / "bad_secret.toml"
            bad_secret.write_text('[slack_realtime]\ntoken = "xoxp-secret"\n', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(bad_secret)

            cfg = parse_config_dict(
                {
                    "slack_realtime": {
                        "enabled": True,
                        "token_env": None,
                        "capture_emoji": "zap",
                        "park_emoji": "zap",
                        "poll_interval_seconds": 0,
                        "target_board": "",
                    }
                },
                validate=False,
            )
            errs = "\n".join(validate_config(cfg))
            self.assertIn("slack_realtime.poll_interval_seconds:", errs)
            self.assertIn("capture_emoji and park_emoji must be distinct", errs)
            self.assertIn("slack_realtime.target_board:", errs)
            self.assertIn("slack_realtime: enabled=true requires", errs)

    def test_cli_slack_watch_and_slack_snapshot(self) -> None:
        transport = _FakeSlackTransport()
        kaban_state = FakeKabanState(boards={"amy": "inbox", "personal": "inbox"})
        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeSlackHttpServer(transport) as slack_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            base = Path(tmp)
            state_dir = base / "state"
            cfg_path = base / "inlets.toml"
            cfg_path.write_text(
                f"""
state_dir = "{state_dir}"

[kaban]
url = "{kaban_srv.base_url}"
actor = "agent:inlet"

[slack_realtime]
enabled = true
api_base_url = "{slack_srv.base_url}"
token_env = "TEST_SLACK_USER_TOKEN"
vip_user_ids = ["U_VIP"]
target_board = "personal"
park_lane = "inbox"
""",
                encoding="utf-8",
            )
            replay_file = base / "replay.jsonl"
            replay_rec = SlackActionRecord(
                action="capture_now",
                channel_id="C_ENG",
                message_ts="1700000000.123456",
                thread_ts=None,
                permalink="https://acme.slack.com/archives/C_ENG/p1700000000123456",
                triggering_user="U_ME",
                sender_user="U_ALICE",
                event_time="2023-11-14T22:13:20Z",
                text_preview="Review RFC",
                emoji="zap",
            )
            replay_file.write_text(replay_rec.to_json() + "\n", encoding="utf-8")

            with patch.dict(os.environ, {"TEST_SLACK_USER_TOKEN": "xoxp-test-token"}):
                # 1. validate reports slack_realtime enabled
                val_out = io.StringIO()
                with redirect_stdout(val_out):
                    self.assertEqual(main(["validate", "--config", str(cfg_path)]), 0)
                self.assertIn("slack_realtime", val_out.getvalue())

                # 2. slack-watch --once --dry-run succeeds without mutating Kaban or state_dir
                rc_dry = main(["slack-watch", "--config", str(cfg_path), "--once", "--dry-run"])
                self.assertEqual(rc_dry, 0)
                self.assertEqual(kaban_state.cards["personal"], {})
                self.assertFalse((state_dir / "dedup.db").exists())

                # 3. slack-watch --replay --dry-run succeeds without mutating state
                rc_replay = main(
                    [
                        "slack-watch",
                        "--config",
                        str(cfg_path),
                        "--replay",
                        str(replay_file),
                        "--dry-run",
                    ]
                )
                self.assertEqual(rc_replay, 0)
                self.assertFalse((state_dir / "slack-actions.jsonl").exists())

                # 4. slack-snapshot --json returns structured thread + linked docs
                snap_out = io.StringIO()
                with redirect_stdout(snap_out):
                    rc_snap = main(
                        [
                            "slack-snapshot",
                            "--link",
                            "https://acme.slack.com/archives/C_ENG/p1700000000123456",
                            "--config",
                            str(cfg_path),
                            "--json",
                        ]
                    )
                self.assertEqual(rc_snap, 0)
                snap_payload = json.loads(snap_out.getvalue())
                self.assertEqual(snap_payload["channel_id"], "C_ENG")
                self.assertEqual(len(snap_payload["messages"]), 3)
                self.assertIn(
                    "https://docs.google.com/document/d/doc123/edit?usp=sharing&tab=t.0",
                    snap_payload["google_doc_urls"],
                )
                self.assertIn("## Thread Snapshot", snap_payload["markdown"])


if __name__ == "__main__":
    unittest.main()
