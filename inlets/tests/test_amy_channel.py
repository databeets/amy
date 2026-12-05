"""Tests for #amy capture-queue inlet, pluggable Slack backends, and MCP OAuth."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from amy_inlets.cli import build_parser, main
from amy_inlets.config import (
    ConfigError,
    InletsConfig,
    KabanConfig,
    SlackAmyChannelConfig,
    SlackMcpOAuthConfig,
    SlackMcpToolsConfig,
    load_config,
    parse_config_dict,
    validate_config,
)
from amy_inlets.daemon import InletDaemon
from amy_inlets.dedup import DedupStore
from amy_inlets.inlets.amy_channel import (
    AmyChannelInlet,
    build_amy_channel_backend,
    build_amy_channel_inlet,
    build_amy_channel_oauth_manager,
)
from amy_inlets.kaban_client import KabanClient
from amy_inlets.mcp_oauth import (
    InMemoryTokenStore,
    McpOAuthError,
    McpOAuthLoginRequiredError,
    McpOAuthManager,
)
from amy_inlets.slack_backends import (
    McpAuthProvider,
    SlackBackendError,
    SlackMcpBackend,
    SlackWebApiBackend,
)
from tests.fake_kaban import FakeKabanServer, FakeKabanState


def _real_mcp_read_channel_result(
    messages_text: str,
    pagination_info: str = "There are no more messages available.\n",
) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    {
                        "messages": messages_text,
                        "pagination_info": pagination_info,
                    }
                ),
            }
        ]
    }


def _real_slack_read_channel_tools() -> SlackMcpToolsConfig:
    return SlackMcpToolsConfig(
        history_tool="slack_slack_read_channel",
        add_reaction_tool="slack_slack_add_reaction",
        channel_arg="channel_id",
        reaction_ts_arg="message_ts",
        emoji_arg="emoji",
        permalink_tool="",
    )


class _FakeSlackWebState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.history: list[dict[str, Any]] = []
        self.replies: dict[str, list[dict[str, Any]]] = {}
        self.permalinks: dict[tuple[str, str], str] = {}
        self.fail_permalink = False
        self.already_reacted: set[tuple[str, str, str]] = set()
        self.no_reaction: set[tuple[str, str, str]] = set()
        self.added_reactions: list[tuple[str, str, str]] = []
        self.removed_reactions: list[tuple[str, str, str]] = []
        self.posted_replies: list[tuple[str, str, str]] = []
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.fail_writes = False
        self.expected_token = "xoxb-amy-test"
        self.history_handler: Callable[[dict[str, str]], dict[str, Any]] | None = None


class _FakeSlackWebServer:
    def __init__(self, state: _FakeSlackWebState | None = None) -> None:
        self.state = state or _FakeSlackWebState()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _FakeSlackWebServer:
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                _ = (format, args)

            def _send(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                if self.headers.get("Authorization") != f"Bearer {state.expected_token}":
                    self._send(401, {"ok": False, "error": "invalid_auth"})
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urlsplit(self.path)
                method = parsed.path.rsplit("/", 1)[-1]
                params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                with state.lock:
                    state.calls.append(("GET", method, params))
                    if method == "conversations.history":
                        if state.history_handler is not None:
                            self._send(200, state.history_handler(params))
                            return
                        self._send(200, {"ok": True, "messages": list(state.history)})
                        return
                    if method == "chat.getPermalink":
                        if state.fail_permalink:
                            self._send(200, {"ok": False, "error": "missing_scope"})
                            return
                        ch = params.get("channel", "")
                        ts = params.get("message_ts", "")
                        link = state.permalinks.get(
                            (ch, ts),
                            f"https://acme.slack.com/archives/{ch}/p{ts.replace('.', '')}",
                        )
                        self._send(200, {"ok": True, "permalink": link})
                        return
                    if method == "conversations.replies":
                        key = f"{params.get('channel', '')}:{params.get('ts', '')}"
                        self._send(
                            200,
                            {
                                "ok": True,
                                "messages": list(state.replies.get(key, [])),
                                "response_metadata": {"next_cursor": ""},
                            },
                        )
                        return
                self._send(404, {"ok": False, "error": "unknown_method"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urlsplit(self.path)
                method = parsed.path.rsplit("/", 1)[-1]
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                with state.lock:
                    state.calls.append(("POST", method, body))
                    if state.fail_writes:
                        self._send(500, {"ok": False, "error": "internal_error"})
                        return
                    if method == "reactions.add":
                        key = (body["channel"], body["timestamp"], body["name"])
                        if key in state.already_reacted:
                            self._send(200, {"ok": False, "error": "already_reacted"})
                            return
                        state.added_reactions.append(key)
                        state.already_reacted.add(key)
                        self._send(200, {"ok": True})
                        return
                    if method == "reactions.remove":
                        key = (body["channel"], body["timestamp"], body["name"])
                        if key in state.no_reaction:
                            self._send(200, {"ok": False, "error": "no_reaction"})
                            return
                        state.removed_reactions.append(key)
                        state.already_reacted.discard(key)
                        self._send(200, {"ok": True})
                        return
                    if method == "chat.postMessage":
                        reply_ts = f"1700009999.{len(state.posted_replies) + 1:06d}"
                        state.posted_replies.append(
                            (body["channel"], body["thread_ts"], body["text"])
                        )
                        self._send(200, {"ok": True, "ts": reply_ts})
                        return
                self._send(404, {"ok": False, "error": "unknown_method"})

        return Handler


class _FakeMcpState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.session_id = "mcp-sess-42"
        self.expected_token: str | None = None
        self.expected_header: tuple[str, str] | None = None
        self.www_authenticate: str | None = None
        self.echo_auth_in_error: bool = False
        self.forced_http_status: int | None = None
        self.post_auth_headers: list[str | None] = []
        self.response_mode: str = "structured"  # "structured" | "json_text" | "plaintext"
        self.sse_methods: set[str] = set()
        self.unsupported_tools: set[str] = set()
        self.fail_writes = False
        self.initialize_count = 0
        self.initialized_notifications = 0
        self.tool_calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []
        self.history: list[dict[str, Any]] = []
        self.replies: dict[str, list[dict[str, Any]]] = {}
        self.permalinks: dict[tuple[str, str], str] = {}
        self.already_reacted: set[tuple[str, str, str]] = set()
        self.no_reaction: set[tuple[str, str, str]] = set()
        self.added_reactions: list[tuple[str, str, str]] = []
        self.removed_reactions: list[tuple[str, str, str]] = []
        self.posted_replies: list[tuple[str, str, str]] = []
        self.tools = SlackMcpToolsConfig()
        self.history_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None


class _FakeMcpServer:
    def __init__(self, state: _FakeMcpState | None = None) -> None:
        self.state = state or _FakeMcpState()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.mcp_url = f"http://127.0.0.1:{self._server.server_port}/slack/mcp"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _FakeMcpServer:
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                _ = (format, args)

            def _send_json(
                self,
                status: int,
                payload: dict[str, Any],
                *,
                sid: str | None,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if sid:
                    self.send_header("Mcp-Session-Id", sid)
                if extra_headers:
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_sse(self, payload: dict[str, Any], *, sid: str | None) -> None:
                data = json.dumps(payload)
                sse_body = f"event: message\ndata: {data}\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                if sid:
                    self.send_header("Mcp-Session-Id", sid)
                self.send_header("Content-Length", str(len(sse_body)))
                self.end_headers()
                self.wfile.write(sse_body)

            def _send_rpc(self, method: str, payload: dict[str, Any], *, sid: str | None) -> None:
                if method in state.sse_methods:
                    self._send_sse(payload, sid=sid)
                else:
                    self._send_json(200, payload, sid=sid)

            def do_POST(self) -> None:  # noqa: N802
                auth_header = self.headers.get("Authorization")
                with state.lock:
                    state.post_auth_headers.append(auth_header)
                if state.forced_http_status is not None:
                    detail = (
                        f"forced error token={auth_header}" if state.echo_auth_in_error else "err"
                    )
                    self._send_json(state.forced_http_status, {"error": detail}, sid=None)
                    return
                if state.expected_token is not None and (
                    auth_header != f"Bearer {state.expected_token}"
                ):
                    extra = (
                        {"WWW-Authenticate": state.www_authenticate}
                        if state.www_authenticate
                        else None
                    )
                    err_payload = (
                        {"error": f"invalid bearer {auth_header}"}
                        if state.echo_auth_in_error
                        else {"error": "unauthorized"}
                    )
                    self._send_json(401, err_payload, sid=None, extra_headers=extra)
                    return
                if state.expected_header is not None:
                    hk, hv = state.expected_header
                    if self.headers.get(hk) != hv:
                        self._send_json(403, {"error": f"missing header {hk}"}, sid=None)
                        return

                length = int(self.headers.get("Content-Length") or "0")
                rpc = json.loads(self.rfile.read(length).decode("utf-8"))
                method = rpc.get("method", "")
                req_id = rpc.get("id")
                header_map = {k.lower(): v for k, v in self.headers.items()}

                with state.lock:
                    if method == "initialize":
                        state.initialize_count += 1
                        resp = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {"tools": {}},
                                "serverInfo": {"name": "fake-slack-mcp", "version": "1.0"},
                            },
                        }
                        self._send_rpc(method, resp, sid=state.session_id)
                        return

                    if method == "notifications/initialized":
                        state.initialized_notifications += 1
                        self.send_response(202)
                        self.send_header("Mcp-Session-Id", state.session_id)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return

                    if method != "tools/call":
                        self._send_rpc(
                            method,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32601, "message": f"Unknown method {method}"},
                            },
                            sid=state.session_id,
                        )
                        return

                    params = rpc.get("params") or {}
                    tool_name = str(params.get("name") or "")
                    args = dict(params.get("arguments") or {})
                    state.tool_calls.append((tool_name, args, header_map))

                    if tool_name in state.unsupported_tools:
                        self._send_rpc(
                            tool_name,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {
                                    "isError": True,
                                    "content": [
                                        {"type": "text", "text": f"Tool {tool_name} not supported"}
                                    ],
                                },
                            },
                            sid=state.session_id,
                        )
                        return

                    tcfg = state.tools

                    def _wrap(data: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
                        if state.response_mode == "json_text":
                            return {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {
                                    "isError": is_error,
                                    "content": [{"type": "text", "text": json.dumps(data)}],
                                },
                            }
                        return {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "isError": is_error,
                                "structuredContent": data,
                                "content": [{"type": "text", "text": json.dumps(data)}],
                            },
                        }

                    if tool_name == tcfg.history_tool:
                        if state.history_responder is not None:
                            res = {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": state.history_responder(args),
                            }
                        elif state.response_mode == "plaintext":
                            lines = [
                                f"[{m['ts']}] {m.get('user', 'U1')}: {m.get('text', '')}"
                                for m in state.history
                            ]
                            res = {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": "\n".join(lines) or "No messages",
                                        }
                                    ]
                                },
                            }
                        else:
                            res = _wrap({"ok": True, "messages": list(state.history)})
                        self._send_rpc(tool_name, res, sid=state.session_id)
                        return

                    if tool_name == tcfg.permalink_tool:
                        ch = str(args.get(tcfg.channel_arg, ""))
                        ts = str(args.get(tcfg.permalink_ts_arg, ""))
                        link = state.permalinks.get(
                            (ch, ts),
                            f"https://acme.slack.com/archives/{ch}/p{ts.replace('.', '')}",
                        )
                        self._send_rpc(
                            tool_name,
                            _wrap({"ok": True, "permalink": link}),
                            sid=state.session_id,
                        )
                        return

                    if tool_name == tcfg.replies_tool:
                        ch = str(args.get(tcfg.channel_arg, ""))
                        ts = str(args.get(tcfg.replies_ts_arg, ""))
                        msgs = list(state.replies.get(f"{ch}:{ts}", []))
                        self._send_rpc(
                            tool_name,
                            _wrap({"ok": True, "messages": msgs}),
                            sid=state.session_id,
                        )
                        return

                    if tool_name == tcfg.add_reaction_tool:
                        if state.fail_writes:
                            self._send_rpc(
                                tool_name,
                                _wrap({"ok": False, "error": "rate_limited"}, is_error=True),
                                sid=state.session_id,
                            )
                            return
                        key = (
                            str(args[tcfg.channel_arg]),
                            str(args[tcfg.reaction_ts_arg]),
                            str(args[tcfg.emoji_arg]),
                        )
                        if key in state.already_reacted:
                            self._send_rpc(
                                tool_name,
                                _wrap({"ok": False, "error": "already_reacted"}, is_error=True),
                                sid=state.session_id,
                            )
                            return
                        state.added_reactions.append(key)
                        state.already_reacted.add(key)
                        self._send_rpc(tool_name, _wrap({"ok": True}), sid=state.session_id)
                        return

                    if tool_name == tcfg.remove_reaction_tool:
                        if state.fail_writes:
                            self._send_rpc(
                                tool_name,
                                _wrap({"ok": False, "error": "rate_limited"}, is_error=True),
                                sid=state.session_id,
                            )
                            return
                        key = (
                            str(args[tcfg.channel_arg]),
                            str(args[tcfg.reaction_ts_arg]),
                            str(args[tcfg.emoji_arg]),
                        )
                        if key in state.no_reaction:
                            self._send_rpc(
                                tool_name,
                                _wrap({"ok": False, "error": "no_reaction"}, is_error=True),
                                sid=state.session_id,
                            )
                            return
                        state.removed_reactions.append(key)
                        state.already_reacted.discard(key)
                        self._send_rpc(tool_name, _wrap({"ok": True}), sid=state.session_id)
                        return

                    if tool_name == tcfg.reply_tool:
                        if state.fail_writes:
                            self._send_rpc(
                                tool_name,
                                _wrap({"ok": False, "error": "channel_not_found"}, is_error=True),
                                sid=state.session_id,
                            )
                            return
                        ch = str(args[tcfg.channel_arg])
                        tts = str(args[tcfg.reply_thread_ts_arg])
                        txt = str(args[tcfg.reply_text_arg])
                        reply_ts = f"1700009999.{len(state.posted_replies) + 1:06d}"
                        state.posted_replies.append((ch, tts, txt))
                        self._send_rpc(
                            tool_name,
                            _wrap({"ok": True, "ts": reply_ts}),
                            sid=state.session_id,
                        )
                        return

                    self._send_rpc(
                        tool_name,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32601, "message": f"Unknown tool {tool_name}"},
                        },
                        sid=state.session_id,
                    )

        return Handler


class AmyChannelTests(unittest.TestCase):
    def test_real_mcp_read_channel_fixture_capture_thread_ts_empty_and_no_urgency(self) -> None:
        tools = _real_slack_read_channel_tools()
        kaban_state = FakeKabanState()
        mcp_state = _FakeMcpState()
        mcp_state.tools = tools

        real_msg_text = (
            "Channel: amy (C_AMY)\n\n"
            "=== Message from Alice <alice@example.com> (U_OWNER) "
            "at 2026-12-05 10:00:00 UTC === \n"
            "Message TS: 1700001000.000100\n"
            "> Redacted message text\n"
            "> Redacted forwarded content or links\n"
        )
        mcp_state.history_responder = lambda _args: _real_mcp_read_channel_result(real_msg_text)

        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeMcpServer(mcp_state) as mcp_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            cfg = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url=mcp_srv.mcp_url,
                mcp=tools,
            )
            backend = SlackMcpBackend(
                mcp_srv.mcp_url,
                allowed_channel_id="C_AMY",
                tools=tools,
            )
            kaban_client = KabanClient(kaban_srv.base_url, actor="agent:inlet")

            with DedupStore(Path(tmp) / "dedup.db") as store:
                inlet = AmyChannelInlet(
                    cfg, backend=backend, kaban_client=kaban_client, store=store
                )
                stats = inlet.run_once()
                self.assertTrue(stats.ok)
                self.assertEqual(stats.items_seen, 1)
                self.assertEqual(stats.cards_created, 1)

                amy_cards = list(kaban_state.cards["amy"].values())
                self.assertEqual(len(amy_cards), 1)
                card = amy_cards[0]
                self.assertEqual(card["board"], "amy")
                self.assertEqual(card["lane"], "inbox")
                self.assertEqual(card["type"], "note")
                self.assertEqual(card["external_ref"], "slack-amy:C_AMY:1700001000.000100")
                self.assertIsNone(card["urgency"])
                self.assertEqual(card["title"], "Redacted message text")
                self.assertIn("## Slack Source Envelope", card["body"])
                self.assertIn("- **channel_id**: `C_AMY`", card["body"])
                self.assertIn("- **message_ts**: `1700001000.000100`", card["body"])
                self.assertIn("- **author_id**: `U_OWNER`", card["body"])
                self.assertIn("- **permalink**: https://slack.com/archives/C_AMY/", card["body"])
                self.assertIn("## Message Snapshot", card["body"])
                self.assertIn("Redacted message text", card["body"])
                self.assertIn("Redacted forwarded content or links", card["body"])
                self.assertNotIn("alice@example.com", card["body"])
                self.assertNotIn("alice@example.com", card["title"])

                self.assertEqual(
                    mcp_state.added_reactions,
                    [("C_AMY", "1700001000.000100", "inbox_tray")],
                )
                self.assertEqual(mcp_state.posted_replies, [])
                read_calls = [
                    (name, args)
                    for name, args, _ in mcp_state.tool_calls
                    if name == "slack_slack_read_channel"
                ]
                self.assertEqual(len(read_calls), 1)
                self.assertEqual(read_calls[0][1]["channel_id"], "C_AMY")
                ack_calls = [
                    (name, args)
                    for name, args, _ in mcp_state.tool_calls
                    if name == "slack_slack_add_reaction"
                ]
                self.assertEqual(
                    ack_calls,
                    [
                        (
                            "slack_slack_add_reaction",
                            {
                                "channel_id": "C_AMY",
                                "message_ts": "1700001000.000100",
                                "emoji": "inbox_tray",
                            },
                        )
                    ],
                )

                # Thread TS preservation, empty message capture, and zero urgency escalation
                mixed_text = (
                    "Channel: amy (C_AMY)\n\n"
                    "=== Thread Reply from Alice <alice@example.com> (U_OWNER) "
                    "at 2026-12-05 10:05:00 UTC ===\n"
                    "Message TS: 1700001005.000100\n"
                    "Thread TS: 1700000900.000050\n"
                    "> Thread follow-up capture\n\n"
                    "=== Message from Alice <alice@example.com> (U_OWNER) "
                    "at 2026-12-05 10:06:00 UTC ===\n"
                    "Message TS: 1700001006.000100\n\n"
                    "=== Message from Alice <alice@example.com> (U_OWNER) "
                    "at 2026-12-05 10:07:00 UTC ===\n"
                    "Message TS: 1700001007.000100\n"
                    "> URGENT P0\n"
                )
                mcp_state.history_responder = lambda _args: _real_mcp_read_channel_result(
                    mixed_text
                )
                cfg_with_legacy_urgent = SlackAmyChannelConfig(
                    enabled=True,
                    backend="mcp",
                    channel_id="C_AMY",
                    mcp_url=mcp_srv.mcp_url,
                    mcp=tools,
                    urgent_lane="up-next",
                    urgent_keywords=("urgent", "p0"),
                )
                inlet_mixed = AmyChannelInlet(
                    cfg_with_legacy_urgent,
                    backend=backend,
                    kaban_client=kaban_client,
                    store=store,
                )
                stats_mixed = inlet_mixed.run_once()
                self.assertTrue(stats_mixed.ok)
                self.assertEqual(stats_mixed.items_seen, 3)
                self.assertEqual(stats_mixed.cards_created, 3)

                by_ref = {c["external_ref"]: c for c in kaban_state.cards["amy"].values()}
                thread_card = by_ref["slack-amy:C_AMY:1700001005.000100"]
                self.assertEqual(thread_card["lane"], "inbox")
                self.assertIsNone(thread_card["urgency"])
                self.assertIn("- **thread_ts**: `1700000900.000050`", thread_card["body"])
                self.assertIn(
                    "- **permalink**: https://slack.com/archives/C_AMY/p1700001005000100",
                    thread_card["body"],
                )
                self.assertNotIn("alice@example.com", thread_card["body"])

                empty_card = by_ref["slack-amy:C_AMY:1700001006.000100"]
                self.assertEqual(empty_card["lane"], "inbox")
                self.assertIsNone(empty_card["urgency"])
                self.assertEqual(empty_card["title"], "Slack capture (C_AMY 1700001006.000100)")
                self.assertIn("_(empty message)_", empty_card["body"])

                urgent_card = by_ref["slack-amy:C_AMY:1700001007.000100"]
                self.assertEqual(urgent_card["title"], "URGENT P0")
                self.assertEqual(urgent_card["lane"], "inbox")
                self.assertIsNone(urgent_card["urgency"])

    def test_snapshot_attachments_files_blocks_and_source_filtering(self) -> None:
        mcp_state = _FakeMcpState()
        mcp_state.permalinks[("C_AMY", "1700001010.000100")] = (
            "https://acme.slack.com/archives/C_AMY/p1700001010000100"
        )
        mcp_state.history = [
            {"ts": "1700001001.000100", "user": "U_BOT", "bot_id": "B1", "text": "Bot chatter"},
            {
                "ts": "1700001002.000100",
                "user": "U_OWNER",
                "subtype": "channel_join",
                "text": "joined",
            },
            {
                "ts": "1700001003.000100",
                "user": "U_OWNER",
                "subtype": "bot_message",
                "text": "bot subtype",
            },
            {
                "ts": "1700001004.000100",
                "user": "U_OTHER",
                "text": "Not in allowed_user_ids",
            },
            {
                "ts": "1700001005.000100",
                "user": "U_OWNER",
                "text": "Already reacted",
                "reactions": [{"name": "inbox_tray", "count": 1}],
            },
            {
                "ts": "1700001010.000100",
                "user": "U_OWNER",
                "text": "Verbatim capture",
                "reactions": [{"name": "inbox_tray", "count": 0}],
                "attachments": [
                    {
                        "author_name": "Bob",
                        "channel_name": "eng",
                        "from_url": "https://acme.slack.com/archives/C_ENG/p1700000000000050",
                        "pretext": "Forwarded thread",
                        "fields": [{"title": "Env", "value": "prod"}],
                        "text": "Raw attachment text",
                    }
                ],
                "files": [
                    {
                        "title": "Architecture Spec",
                        "name": "spec.pdf",
                        "mimetype": "application/pdf",
                        "permalink": "https://files.example.com/spec.pdf",
                    }
                ],
            },
            {
                "ts": "1700001011.000100",
                "user": "U_OWNER",
                "text": "",
                "blocks": [
                    {
                        "type": "section",
                        "text": {"type": "mrkdwn", "text": "Block-only payload"},
                    }
                ],
            },
        ]

        with tempfile.TemporaryDirectory() as tmp, _FakeMcpServer(mcp_state) as mcp_srv:
            backend = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY")
            with DedupStore(Path(tmp) / "dedup.db") as store:
                cfg = SlackAmyChannelConfig(
                    enabled=True,
                    backend="mcp",
                    channel_id="C_AMY",
                    allowed_user_ids=("U_OWNER",),
                    capture_emoji=":inbox_tray:",
                )
                inlet = AmyChannelInlet(cfg, backend=backend, store=store)
                items = inlet.poll()
                self.assertEqual(len(items), 2)

                first, second = items
                self.assertEqual(first.external_ref, "slack-amy:C_AMY:1700001010.000100")
                self.assertEqual(first.board, "amy")
                self.assertEqual(first.lane, "inbox")
                self.assertIsNone(first.urgency)
                self.assertIn("### Attachment 1", first.body)
                self.assertIn("Raw attachment text", first.body)
                self.assertIn("- **Env**: prod", first.body)
                self.assertIn("### File 1", first.body)
                self.assertIn("Architecture Spec", first.body)

                self.assertEqual(second.external_ref, "slack-amy:C_AMY:1700001011.000100")
                self.assertIn("Block-only payload", second.body)

    def test_configurable_destination_and_capture_emoji(self) -> None:
        kaban_state = FakeKabanState(boards={"amy": "inbox", "personal": "inbox"})
        mcp_state = _FakeMcpState()
        mcp_state.history = [
            {"ts": "1700001020.000100", "user": "U_OWNER", "text": "Default target"},
        ]

        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeMcpServer(mcp_state) as mcp_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            backend = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY")
            kaban_client = KabanClient(kaban_srv.base_url, actor="agent:inlet")

            with DedupStore(Path(tmp) / "dedup.db") as store:
                # 1. Default destination: amy / inbox with inbox_tray
                default_cfg = SlackAmyChannelConfig(
                    enabled=True,
                    backend="mcp",
                    channel_id="C_AMY",
                    mcp_url=mcp_srv.mcp_url,
                )
                inlet_default = AmyChannelInlet(
                    default_cfg, backend=backend, kaban_client=kaban_client, store=store
                )
                stats1 = inlet_default.run_once()
                self.assertTrue(stats1.ok)
                self.assertEqual(len(kaban_state.cards["amy"]), 1)
                card1 = next(iter(kaban_state.cards["amy"].values()))
                self.assertEqual(card1["board"], "amy")
                self.assertEqual(card1["lane"], "inbox")
                self.assertEqual(
                    mcp_state.added_reactions,
                    [("C_AMY", "1700001020.000100", "inbox_tray")],
                )

                # 2. Custom destination & capture_emoji: personal / backlog with bookmark
                mcp_state.history = [
                    {"ts": "1700001021.000100", "user": "U_OWNER", "text": "Custom target"},
                ]
                custom_cfg = SlackAmyChannelConfig(
                    enabled=True,
                    backend="mcp",
                    channel_id="C_AMY",
                    mcp_url=mcp_srv.mcp_url,
                    target_board="personal",
                    default_lane="backlog",
                    card_type="note",
                    capture_emoji=":bookmark:",
                )
                inlet_custom = AmyChannelInlet(
                    custom_cfg, backend=backend, kaban_client=kaban_client, store=store
                )
                stats2 = inlet_custom.run_once()
                self.assertTrue(stats2.ok)
                self.assertEqual(len(kaban_state.cards["personal"]), 1)
                card2 = next(iter(kaban_state.cards["personal"].values()))
                self.assertEqual(card2["board"], "personal")
                self.assertEqual(card2["lane"], "backlog")
                self.assertEqual(
                    mcp_state.added_reactions[-1],
                    ("C_AMY", "1700001021.000100", "bookmark"),
                )

    def test_channel_lock_and_idempotency_both_backends(self) -> None:
        web_state = _FakeSlackWebState()
        mcp_state = _FakeMcpState()
        mcp_state.already_reacted.add(("C_AMY", "1700000001.000100", "inbox_tray"))
        mcp_state.no_reaction.add(("C_AMY", "1700000001.000100", "inbox_tray"))
        web_state.already_reacted.add(("C_AMY", "1700000001.000100", "inbox_tray"))
        web_state.no_reaction.add(("C_AMY", "1700000001.000100", "inbox_tray"))

        with _FakeSlackWebServer(web_state) as web_srv, _FakeMcpServer(mcp_state) as mcp_srv:
            web_backend = SlackWebApiBackend(
                "xoxb-amy-test", allowed_channel_id="C_AMY", base_url=web_srv.base_url
            )
            mcp_backend = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY")
            unconfigured_web = SlackWebApiBackend(
                "xoxb-amy-test", allowed_channel_id="", base_url=web_srv.base_url
            )
            unconfigured_mcp = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id=None)

            for backend in (web_backend, mcp_backend):
                # Writes to any other channel MUST raise PermissionError before hitting network
                with self.assertRaises(PermissionError):
                    backend.add_reaction("C_OTHER", "1700000001.000100", "inbox_tray")
                with self.assertRaises(PermissionError):
                    backend.remove_reaction("C_OTHER", "1700000001.000100", "inbox_tray")
                with self.assertRaises(PermissionError):
                    backend.post_thread_reply("C_OTHER", "1700000001.000100", "nope")

                # Idempotent already_reacted / no_reaction must not raise
                backend.add_reaction("C_AMY", "1700000001.000100", "inbox_tray")
                backend.remove_reaction("C_AMY", "1700000001.000100", "inbox_tray")

            # Empty/missing allowed_channel_id fails closed
            for locked_empty in (unconfigured_web, unconfigured_mcp):
                with self.assertRaises(PermissionError):
                    locked_empty.add_reaction("C_AMY", "1700000001.000100", "inbox_tray")
                with self.assertRaises(PermissionError):
                    locked_empty.post_thread_reply("C_AMY", "1700000001.000100", "nope")

            # Verify zero network calls escaped for blocked channels
            for _, _, params in web_state.calls:
                self.assertNotEqual(params.get("channel"), "C_OTHER")
            for _, args, _ in mcp_state.tool_calls:
                self.assertNotEqual(args.get("channel"), "C_OTHER")

            # Also verify AmyChannelInlet._safe_add_reaction enforces channel lock
            cfg_lock = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url=mcp_srv.mcp_url,
            )
            inlet_lock = AmyChannelInlet(cfg_lock, backend=mcp_backend)
            with self.assertRaises(PermissionError):
                inlet_lock._safe_add_reaction("C_OTHER", "1700000001.000100", "inbox_tray")

    def test_mcp_backend_handshake_sse_json_text_plaintext_and_custom_tools(self) -> None:
        custom_tools = SlackMcpToolsConfig(
            history_tool="slack_get_channel_history",
            permalink_tool="",  # disabled -> direct fallback
            replies_tool="slack_get_thread_replies",
            add_reaction_tool="slack_add_reaction",
            remove_reaction_tool="slack_remove_reaction",
            reply_tool="slack_post_message",
            channel_arg="channel_id",
            replies_ts_arg="thread_ts",
            reaction_ts_arg="message_ts",
            emoji_arg="reaction",
            reply_thread_ts_arg="thread_ts",
            reply_text_arg="text",
            response_format_arg="output_format",
            response_format="compact",
        )
        mcp_state = _FakeMcpState()
        mcp_state.tools = custom_tools
        mcp_state.expected_token = "mcp-secret-token"
        mcp_state.expected_header = ("X-Workspace", "eng")
        mcp_state.history = [
            {"ts": "1700000100.000200", "user": "U1", "text": "Structured/JSON message"}
        ]
        mcp_state.replies["C_AMY:1700000100.000200"] = [
            {"ts": "1700000100.000200", "user": "U1", "text": "Parent"},
            {"ts": "1700000101.000300", "user": "U2", "text": "Reply"},
        ]
        mcp_state.sse_methods = {"slack_get_channel_history", "slack_add_reaction"}

        with _FakeMcpServer(mcp_state) as mcp_srv:
            backend = SlackMcpBackend(
                mcp_srv.mcp_url,
                allowed_channel_id="C_AMY",
                token="mcp-secret-token",
                headers={"X-Workspace": "eng"},
                tools=custom_tools,
                workspace_domain="acme",
            )

            # 1. SSE + structuredContent
            hist = backend.get_channel_history("C_AMY", oldest="1700000000.000000", limit=25)
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["ts"], "1700000100.000200")
            self.assertEqual(mcp_state.initialize_count, 1)
            self.assertEqual(mcp_state.initialized_notifications, 1)
            self.assertEqual(backend.session_id, "mcp-sess-42")

            # 2. JSON-encoded string inside content[0].text
            mcp_state.response_mode = "json_text"
            replies = backend.get_thread_replies("C_AMY", "1700000100.000200")
            self.assertEqual(len(replies), 2)
            # Handshake only runs once!
            self.assertEqual(mcp_state.initialize_count, 1)

            # 3. SSE write + custom argument keys
            backend.add_reaction("C_AMY", "1700000100.000200", ":inbox_tray:")
            reply_ts = backend.post_thread_reply("C_AMY", "1700000100.000200", "Created card")
            self.assertIsNotNone(reply_ts)
            self.assertEqual(
                mcp_state.added_reactions, [("C_AMY", "1700000100.000200", "inbox_tray")]
            )

            # 4. Permalink fallback when permalink_tool == ""
            link = backend.get_permalink("C_AMY", "1700000100.000200")
            self.assertEqual(link, "https://acme.slack.com/archives/C_AMY/p1700000100000200")

            # 5. Plain-text fallback tolerance
            mcp_state.response_mode = "plaintext"
            plain_hist = backend.get_channel_history("C_AMY")
            self.assertEqual(len(plain_hist), 1)
            self.assertEqual(plain_hist[0]["user"], "U1")
            mcp_state.history = []
            self.assertEqual(backend.get_channel_history("C_AMY"), [])

            # Verify session header & auth header passed on tool calls
            last_name, last_args, last_headers = mcp_state.tool_calls[-1]
            self.assertEqual(last_name, "slack_get_channel_history")
            self.assertEqual(last_args["channel_id"], "C_AMY")
            self.assertEqual(last_args["output_format"], "compact")
            self.assertEqual(last_headers["mcp-session-id"], "mcp-sess-42")
            self.assertEqual(last_headers["authorization"], "Bearer mcp-secret-token")
            self.assertEqual(last_headers["x-workspace"], "eng")

        # 6. Unsupported permalink_tool falls back gracefully instead of failing
        mcp_state2 = _FakeMcpState()
        mcp_state2.unsupported_tools.add("chat_get_permalink")
        with _FakeMcpServer(mcp_state2) as mcp_srv2:
            backend2 = SlackMcpBackend(mcp_srv2.mcp_url, allowed_channel_id="C_AMY")
            self.assertEqual(
                backend2.get_permalink("C_AMY", "1700000200.000300"),
                "https://slack.com/archives/C_AMY/p1700000200000300",
            )

    def test_dry_run_safety_real_fixture_zero_side_effects_and_zero_db_rows(self) -> None:
        tools = _real_slack_read_channel_tools()
        kaban_state = FakeKabanState()
        mcp_state = _FakeMcpState()
        mcp_state.tools = tools
        msg_text = (
            "Channel: amy (C_AMY)\n\n"
            "=== Message from Alice <alice@example.com> (U_OWNER) "
            "at 2026-12-05 10:00:00 UTC === \n"
            "Message TS: 1700001000.000100\n"
            "> Redacted message text\n"
            "> Redacted forwarded content or links\n"
        )
        mcp_state.history_responder = lambda _args: _real_mcp_read_channel_result(msg_text)

        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeMcpServer(mcp_state) as mcp_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            db_path = Path(tmp) / "state" / "dedup.db"
            cfg = InletsConfig(
                state_dir=Path(tmp) / "state",
                kaban=KabanConfig(url=kaban_srv.base_url),
                slack_amy_channel=SlackAmyChannelConfig(
                    enabled=True,
                    backend="mcp",
                    channel_id="C_AMY",
                    mcp_url=mcp_srv.mcp_url,
                    mcp=tools,
                ),
            )
            backend = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY", tools=tools)
            inlet = AmyChannelInlet(cfg.slack_amy_channel, backend=backend)

            # 1. Dry-run when DB does not exist yet
            daemon1 = InletDaemon(cfg, inlets=[inlet], dry_run=True)
            try:
                stats_list = daemon1.run_once()
                self.assertEqual(len(stats_list), 1)
                st = stats_list[0]
                self.assertTrue(st.ok)
                self.assertEqual(st.items_seen, 1)
                self.assertEqual(st.dry_run_would_create, 1)
                self.assertEqual(st.cards_created, 0)
            finally:
                daemon1.close()

            self.assertEqual(kaban_state.cards["amy"], {})
            self.assertEqual(mcp_state.added_reactions, [])
            self.assertEqual(mcp_state.removed_reactions, [])
            self.assertEqual(mcp_state.posted_replies, [])
            self.assertFalse(db_path.exists())

            # 2. Dry-run against an existing empty DB leaves 0 rows in all tables
            with DedupStore(db_path):
                pass
            daemon2 = InletDaemon(cfg, inlets=[inlet], dry_run=True)
            try:
                stats_list2 = daemon2.run_once()
                self.assertEqual(len(stats_list2), 1)
                st2 = stats_list2[0]
                self.assertTrue(st2.ok)
                self.assertEqual(st2.items_seen, 1)
                self.assertEqual(st2.dry_run_would_create, 1)
                self.assertEqual(st2.cards_created, 0)
            finally:
                daemon2.close()

            self.assertEqual(kaban_state.cards["amy"], {})
            self.assertEqual(mcp_state.added_reactions, [])
            self.assertEqual(mcp_state.posted_replies, [])
            conn = sqlite3.connect(str(db_path))
            try:
                for table in ("seen_refs", "capture_acks", "inlet_state"):
                    cnt = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    self.assertEqual(cnt, 0, msg=f"expected 0 rows in {table}")
            finally:
                conn.close()

    def test_idempotency_prevents_duplicate_cards_and_reactions(self) -> None:
        tools = _real_slack_read_channel_tools()
        kaban_state = FakeKabanState()
        mcp_state = _FakeMcpState()
        mcp_state.tools = tools

        base_msg = (
            "Channel: amy (C_AMY)\n\n"
            "=== Message from Alice <alice@example.com> (U_OWNER) "
            "at 2026-12-05 10:00:00 UTC ===\n"
            "Message TS: 1700001000.000100\n"
            "> Capture once only\n"
        )
        acked_msg = base_msg + "Reactions: :inbox_tray:\n"
        mcp_state.history_responder = lambda _args: _real_mcp_read_channel_result(base_msg)

        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeMcpServer(mcp_state) as mcp_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            cfg = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url=mcp_srv.mcp_url,
                mcp=tools,
            )
            backend = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY", tools=tools)
            kaban_client = KabanClient(kaban_srv.base_url, actor="agent:inlet")

            with DedupStore(Path(tmp) / "dedup.db") as store:
                inlet = AmyChannelInlet(
                    cfg, backend=backend, kaban_client=kaban_client, store=store
                )
                s1 = inlet.run_once()
                self.assertTrue(s1.ok)
                self.assertEqual(s1.cards_created, 1)
                self.assertEqual(len(mcp_state.added_reactions), 1)

                # Re-poll before Slack reflects reaction: local dedup skips without duplicates
                s2 = inlet.run_once()
                self.assertTrue(s2.ok)
                self.assertEqual(s2.items_seen, 0)
                self.assertEqual(s2.cards_created, 0)
                self.assertEqual(len(kaban_state.cards["amy"]), 1)
                self.assertEqual(len(mcp_state.added_reactions), 1)

                # Re-poll with :inbox_tray: on message: still 0 duplicates
                mcp_state.history_responder = lambda _args: _real_mcp_read_channel_result(
                    acked_msg
                )
                s3 = inlet.run_once()
                self.assertTrue(s3.ok)
                self.assertEqual(s3.items_seen, 0)
                self.assertEqual(s3.cards_created, 0)
                self.assertEqual(len(kaban_state.cards["amy"]), 1)
                self.assertEqual(len(mcp_state.added_reactions), 1)

            # Fresh local DB + un-reacted Slack message -> remote dedup prevents duplicate card
            mcp_state.history_responder = lambda _args: _real_mcp_read_channel_result(base_msg)
            with DedupStore(Path(tmp) / "fresh.db") as fresh_store:
                inlet_fresh = AmyChannelInlet(
                    cfg, backend=backend, kaban_client=kaban_client, store=fresh_store
                )
                s4 = inlet_fresh.run_once()
                self.assertTrue(s4.ok)
                self.assertEqual(s4.cards_created, 0)
                self.assertEqual(s4.cards_skipped_remote, 1)
                self.assertEqual(len(kaban_state.cards["amy"]), 1)

    def test_malformed_and_empty_mcp_responses(self) -> None:
        tools = _real_slack_read_channel_tools()
        kaban_state = FakeKabanState()
        mcp_state = _FakeMcpState()
        mcp_state.tools = tools

        malformed_cases: list[tuple[str, dict[str, Any]]] = [
            (
                "unparseable_messages_str",
                _real_mcp_read_channel_result(
                    "Channel: amy (C_AMY)\n\nUnexpected non-message text format!"
                ),
            ),
            (
                "missing_message_ts",
                _real_mcp_read_channel_result(
                    "Channel: amy (C_AMY)\n\n"
                    "=== Message from Alice (U_OWNER) at 2026-12-05 10:00:00 UTC ===\n"
                    "> Missing TS header line\n"
                ),
            ),
            (
                "missing_messages_key",
                {"content": [{"type": "text", "text": json.dumps({"unexpected": "shape"})}]},
            ),
            (
                "non_list_non_str_messages",
                {"content": [{"type": "text", "text": json.dumps({"messages": 12345})}]},
            ),
        ]

        empty_cases: list[tuple[str, dict[str, Any]]] = [
            ("channel_preamble_only", _real_mcp_read_channel_result("Channel: amy (C_AMY)\n")),
            ("no_messages_found", _real_mcp_read_channel_result("No messages found.")),
            (
                "empty_list_json",
                {"content": [{"type": "text", "text": json.dumps({"messages": []})}]},
            ),
        ]

        with (
            _FakeMcpServer(mcp_state) as mcp_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            backend = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY", tools=tools)

            for idx, (label, payload) in enumerate(malformed_cases):
                with self.subTest(malformed=label), tempfile.TemporaryDirectory() as tmp:
                    mcp_state.history_responder = lambda _args, p=payload: p
                    with self.assertRaises(SlackBackendError):
                        backend.get_channel_history_page("C_AMY")

                    state_dir = Path(tmp) / f"state-{idx}"
                    cfg = InletsConfig(
                        state_dir=state_dir,
                        kaban=KabanConfig(url=kaban_srv.base_url),
                        slack_amy_channel=SlackAmyChannelConfig(
                            enabled=True,
                            backend="mcp",
                            channel_id="C_AMY",
                            mcp_url=mcp_srv.mcp_url,
                            mcp=tools,
                        ),
                    )
                    inlet = AmyChannelInlet(cfg.slack_amy_channel, backend=backend)
                    daemon = InletDaemon(cfg, inlets=[inlet])
                    try:
                        stats_list = daemon.run_once()
                    finally:
                        daemon.close()

                    self.assertEqual(len(stats_list), 1)
                    st = stats_list[0]
                    self.assertFalse(st.ok)
                    self.assertEqual(st.errors, 1)
                    self.assertEqual(st.items_seen, 0)

                    with DedupStore(state_dir / "dedup.db", read_only=True) as ro_store:
                        runs = ro_store.get_status()["inlet_runs"]
                    self.assertEqual(len(runs), 1)
                    self.assertEqual(runs[0]["last_status"], "error")
                    self.assertTrue(runs[0]["last_error"])

            for idx, (label, payload) in enumerate(empty_cases):
                with self.subTest(empty=label), tempfile.TemporaryDirectory() as tmp:
                    mcp_state.history_responder = lambda _args, p=payload: p
                    state_dir = Path(tmp) / f"empty-state-{idx}"
                    cfg = InletsConfig(
                        state_dir=state_dir,
                        kaban=KabanConfig(url=kaban_srv.base_url),
                        slack_amy_channel=SlackAmyChannelConfig(
                            enabled=True,
                            backend="mcp",
                            channel_id="C_AMY",
                            mcp_url=mcp_srv.mcp_url,
                            mcp=tools,
                        ),
                    )
                    inlet = AmyChannelInlet(cfg.slack_amy_channel, backend=backend)
                    daemon = InletDaemon(cfg, inlets=[inlet])
                    try:
                        stats_list = daemon.run_once()
                    finally:
                        daemon.close()

                    self.assertEqual(len(stats_list), 1)
                    st = stats_list[0]
                    self.assertTrue(st.ok)
                    self.assertEqual(st.errors, 0)
                    self.assertEqual(st.items_seen, 0)

                    with DedupStore(state_dir / "dedup.db", read_only=True) as ro_store:
                        runs = ro_store.get_status()["inlet_runs"]
                    self.assertEqual(len(runs), 1)
                    self.assertEqual(runs[0]["last_status"], "ok")
                    self.assertIsNone(runs[0]["last_error"])

    def test_pagination_cursor_pagination_info_latest_fallback_and_watermark(self) -> None:
        tools = _real_slack_read_channel_tools()
        kaban_state = FakeKabanState()
        mcp_state = _FakeMcpState()
        mcp_state.tools = tools

        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeMcpServer(mcp_state) as mcp_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            kaban_client = KabanClient(kaban_srv.base_url, actor="agent:inlet")

            # 1. Structured next_cursor pagination (captures older messages across pages)
            def _structured_pages(args: dict[str, Any]) -> dict[str, Any]:
                cur = args.get("cursor")
                if not cur:
                    data = {
                        "ok": True,
                        "messages": [
                            {"ts": "1700001030.000100", "user": "U_OWNER", "text": "Newest 3"},
                            {"ts": "1700001020.000100", "user": "U_OWNER", "text": "Middle 2"},
                        ],
                        "next_cursor": "cursor-page-2",
                    }
                else:
                    self.assertEqual(cur, "cursor-page-2")
                    data = {
                        "ok": True,
                        "messages": [
                            {"ts": "1700001010.000100", "user": "U_OWNER", "text": "Older 1"},
                        ],
                        "has_more": False,
                    }
                return {"structuredContent": data}

            mcp_state.history_responder = _structured_pages
            cfg1 = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url=mcp_srv.mcp_url,
                mcp=tools,
            )
            backend1 = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY", tools=tools)
            with DedupStore(Path(tmp) / "p1.db") as store1:
                inlet1 = AmyChannelInlet(
                    cfg1, backend=backend1, kaban_client=kaban_client, store=store1
                )
                items1 = inlet1.poll()
                self.assertEqual(
                    [it.external_ref for it in items1],
                    [
                        "slack-amy:C_AMY:1700001010.000100",
                        "slack-amy:C_AMY:1700001020.000100",
                        "slack-amy:C_AMY:1700001030.000100",
                    ],
                )

            # 2. Cursor extracted from pagination_info text
            def _info_cursor_pages(args: dict[str, Any]) -> dict[str, Any]:
                if not args.get("cursor"):
                    return _real_mcp_read_channel_result(
                        "Channel: amy (C_AMY)\n\n"
                        "=== Message from Alice (U_OWNER) at 2026-12-05 10:02:00 UTC ===\n"
                        "Message TS: 1700002020.000100\n> Page 1 newer\n",
                        pagination_info="More messages available. next_cursor=cur_info_2",
                    )
                self.assertEqual(args.get("cursor"), "cur_info_2")
                return _real_mcp_read_channel_result(
                    "Channel: amy (C_AMY)\n\n"
                    "=== Message from Alice (U_OWNER) at 2026-12-05 10:01:00 UTC ===\n"
                    "Message TS: 1700002010.000100\n> Page 2 older\n",
                    pagination_info="There are no more messages available.\n",
                )

            mcp_state.history_responder = _info_cursor_pages
            with DedupStore(Path(tmp) / "p2.db") as store2:
                inlet2 = AmyChannelInlet(
                    cfg1, backend=backend1, kaban_client=kaban_client, store=store2
                )
                items2 = inlet2.poll()
                self.assertEqual(
                    [it.external_ref for it in items2],
                    [
                        "slack-amy:C_AMY:1700002010.000100",
                        "slack-amy:C_AMY:1700002020.000100",
                    ],
                )

            # 3. latest backward fallback when pagination_info indicates more without cursor
            seen_latest: list[str | None] = []

            def _latest_fallback_pages(args: dict[str, Any]) -> dict[str, Any]:
                seen_latest.append(args.get("latest"))
                if not args.get("latest"):
                    return _real_mcp_read_channel_result(
                        "Channel: amy (C_AMY)\n\n"
                        "=== Message from Alice (U_OWNER) at 2026-12-05 10:02:00 UTC ===\n"
                        "Message TS: 1700003020.000100\n> Latest page 1\n",
                        pagination_info="There are more messages available.",
                    )
                return _real_mcp_read_channel_result(
                    "Channel: amy (C_AMY)\n\n"
                    "=== Message from Alice (U_OWNER) at 2026-12-05 10:01:00 UTC ===\n"
                    "Message TS: 1700003010.000100\n> Latest page 2\n",
                    pagination_info="There are no more messages available.\n",
                )

            mcp_state.history_responder = _latest_fallback_pages
            with DedupStore(Path(tmp) / "p3.db") as store3:
                inlet3 = AmyChannelInlet(
                    cfg1, backend=backend1, kaban_client=kaban_client, store=store3
                )
                items3 = inlet3.poll()
                self.assertEqual(seen_latest, [None, "1700003020.000100"])
                self.assertEqual(
                    [it.external_ref for it in items3],
                    [
                        "slack-amy:C_AMY:1700003010.000100",
                        "slack-amy:C_AMY:1700003020.000100",
                    ],
                )

            # 3b. max_pages cap bounds pagination loop cleanly
            page_calls = 0

            def _infinite_pages(_args: dict[str, Any]) -> dict[str, Any]:
                nonlocal page_calls
                page_calls += 1
                ts_val = f"17000040{page_calls:02d}.000100"
                return {
                    "structuredContent": {
                        "ok": True,
                        "messages": [{"ts": ts_val, "user": "U_OWNER", "text": f"P{page_calls}"}],
                        "next_cursor": f"cur-{page_calls + 1}",
                    }
                }

            mcp_state.history_responder = _infinite_pages
            cfg_capped = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url=mcp_srv.mcp_url,
                mcp=tools,
                max_pages=2,
            )
            with DedupStore(Path(tmp) / "p3b.db") as store3b:
                inlet3b = AmyChannelInlet(
                    cfg_capped, backend=backend1, kaban_client=kaban_client, store=store3b
                )
                items3b = inlet3b.poll()
                self.assertEqual(page_calls, 2)
                self.assertEqual(len(items3b), 2)

            # 4. Watermark persistence + overlap window + failure holdback
            wm_kaban_state = FakeKabanState(
                refused_refs={"slack-amy:C_AMY:1700001010.000100": (500, "temp outage")}
            )
            recorded_oldest: list[str | None] = []

            def _wm_history(args: dict[str, Any]) -> dict[str, Any]:
                recorded_oldest.append(args.get("oldest"))
                return _real_mcp_read_channel_result(
                    "Channel: amy (C_AMY)\n\n"
                    "=== Message from Alice (U_OWNER) at 2026-12-05 10:00:00 UTC ===\n"
                    "Message TS: 1700001000.000100\n> First ok\n\n"
                    "=== Message from Alice (U_OWNER) at 2026-12-05 10:01:00 UTC ===\n"
                    "Message TS: 1700001010.000100\n> Second fails first\n\n"
                    "=== Message from Alice (U_OWNER) at 2026-12-05 10:02:00 UTC ===\n"
                    "Message TS: 1700001020.000100\n> Third ok\n"
                )

            mcp_state.history_responder = _wm_history
            cfg_wm = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url=mcp_srv.mcp_url,
                mcp=tools,
                lookback_hours=2,
                watermark_overlap_seconds=300,
            )
            with FakeKabanServer(wm_kaban_state) as wm_srv, DedupStore(Path(tmp) / "wm.db") as wms:
                wm_client = KabanClient(wm_srv.base_url, actor="agent:inlet")
                inlet_wm = AmyChannelInlet(
                    cfg_wm, backend=backend1, kaban_client=wm_client, store=wms
                )
                now_dt = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)

                # Poll 1: msg 2 fails -> watermark held at msg 1 (1700001000.000100)
                s1 = inlet_wm.run_once(now=now_dt)
                self.assertFalse(s1.ok)
                self.assertEqual(s1.cards_created, 2)
                self.assertEqual(s1.errors, 1)
                self.assertEqual(
                    recorded_oldest[0],
                    f"{(now_dt.timestamp() - 7200):.6f}",
                )
                self.assertEqual(
                    wms.get_state("amy_channel:watermark:C_AMY"),
                    "1700001000.000100",
                )
                self.assertIsNone(wms.get_capture_ack("slack-amy:C_AMY:1700001010.000100"))

                # Poll 2: refusal cleared -> oldest uses watermark - 300s, msg 2 captured
                wm_kaban_state.refused_refs.pop("slack-amy:C_AMY:1700001010.000100")
                s2 = inlet_wm.run_once(now=now_dt)
                self.assertTrue(s2.ok)
                self.assertEqual(s2.cards_created, 1)
                self.assertEqual(len(wm_kaban_state.cards["amy"]), 3)
                expected_oldest_2 = f"{max(0.0, float('1700001000.000100') - 300):.6f}"
                self.assertEqual(recorded_oldest[1], expected_oldest_2)
                self.assertEqual(
                    wms.get_state("amy_channel:watermark:C_AMY"),
                    "1700001020.000100",
                )

                # Poll 3: oldest advances to new watermark - 300s
                s3 = inlet_wm.run_once(now=now_dt)
                self.assertTrue(s3.ok)
                self.assertEqual(s3.items_seen, 0)
                expected_oldest_3 = f"{max(0.0, float('1700001020.000100') - 300):.6f}"
                self.assertEqual(recorded_oldest[2], expected_oldest_3)

    def test_ack_after_capture_and_reaction_retry_without_duplicate_cards(self) -> None:
        tools = _real_slack_read_channel_tools()
        mcp_state = _FakeMcpState()
        mcp_state.tools = tools

        with tempfile.TemporaryDirectory() as tmp, _FakeMcpServer(mcp_state) as mcp_srv:
            cfg = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url=mcp_srv.mcp_url,
                mcp=tools,
            )
            backend = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY", tools=tools)

            # 1. Kaban create_card fails -> 0 reactions, errors >= 1, no capture_acks row
            ref_fail = "slack-amy:C_AMY:1700001000.000100"
            kaban_fail_state = FakeKabanState(refused_refs={ref_fail: (500, "kaban unavailable")})
            mcp_state.history_responder = lambda _args: _real_mcp_read_channel_result(
                "Channel: amy (C_AMY)\n\n"
                "=== Message from Alice (U_OWNER) at 2026-12-05 10:00:00 UTC ===\n"
                "Message TS: 1700001000.000100\n> Card failure test\n"
            )
            with FakeKabanServer(kaban_fail_state) as k_srv, DedupStore(
                Path(tmp) / "fail.db"
            ) as store:
                inlet = AmyChannelInlet(
                    cfg,
                    backend=backend,
                    kaban_client=KabanClient(k_srv.base_url, actor="agent:inlet"),
                    store=store,
                )
                s_fail = inlet.run_once()
                self.assertFalse(s_fail.ok)
                self.assertGreaterEqual(s_fail.errors, 1)
                self.assertEqual(mcp_state.added_reactions, [])
                self.assertIsNone(store.get_capture_ack(ref_fail))
                self.assertFalse(store.has(ref_fail))

            # 2. create_card succeeds + add_reaction fails -> pending ack; retry on next poll
            kaban_state = FakeKabanState()
            mcp_state.fail_writes = True
            mcp_state.added_reactions.clear()
            with FakeKabanServer(kaban_state) as k_srv, DedupStore(Path(tmp) / "ack.db") as store:
                client = KabanClient(k_srv.base_url, actor="agent:inlet")
                inlet = AmyChannelInlet(cfg, backend=backend, kaban_client=client, store=store)

                s1 = inlet.run_once()
                self.assertFalse(s1.ok)
                self.assertEqual(s1.errors, 1)
                self.assertEqual(s1.cards_created, 1)
                self.assertEqual(len(kaban_state.cards["amy"]), 1)
                self.assertEqual(mcp_state.added_reactions, [])
                pending = store.list_pending_capture_acks(channel_id="C_AMY")
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0].dedup_key, ref_fail)
                self.assertIsNone(pending[0].acked_at)

                # Next poll: add_reaction recovers -> only reaction retried, 0 duplicate cards
                mcp_state.fail_writes = False
                s2 = inlet.run_once()
                self.assertTrue(s2.ok)
                self.assertEqual(s2.errors, 0)
                self.assertEqual(s2.cards_created, 0)
                self.assertEqual(len(kaban_state.cards["amy"]), 1)
                self.assertEqual(
                    mcp_state.added_reactions,
                    [("C_AMY", "1700001000.000100", "inbox_tray")],
                )
                self.assertEqual(store.list_pending_capture_acks(channel_id="C_AMY"), [])
                self.assertTrue(store.is_capture_acked(ref_fail))
                create_posts = [
                    r for r in kaban_state.requests if r[0] == "POST" and r[1].endswith("/cards")
                ]
                self.assertEqual(len(create_posts), 1)

                # 3. skipped_remote path with failed reaction -> retry succeeds with 0 extra cards
                mcp_state.fail_writes = True
                mcp_state.added_reactions.clear()
                mcp_state.already_reacted.clear()
                with DedupStore(Path(tmp) / "remote.db") as remote_store:
                    inlet_r = AmyChannelInlet(
                        cfg, backend=backend, kaban_client=client, store=remote_store
                    )
                    sr1 = inlet_r.run_once()
                    self.assertFalse(sr1.ok)
                    self.assertEqual(sr1.cards_created, 0)
                    self.assertEqual(sr1.cards_skipped_remote, 1)
                    self.assertEqual(sr1.errors, 1)
                    self.assertEqual(len(remote_store.list_pending_capture_acks()), 1)

                    mcp_state.fail_writes = False
                    sr2 = inlet_r.run_once()
                    self.assertTrue(sr2.ok)
                    self.assertEqual(sr2.cards_created, 0)
                    self.assertTrue(remote_store.is_capture_acked(ref_fail))
                    self.assertEqual(
                        mcp_state.added_reactions,
                        [("C_AMY", "1700001000.000100", "inbox_tray")],
                    )
                    create_posts_after = [
                        r
                        for r in kaban_state.requests
                        if r[0] == "POST" and r[1].endswith("/cards")
                    ]
                    self.assertEqual(len(create_posts_after), 1)

    def test_narrow_slack_writes_ignore_legacy_flags_and_respect_react_on_create_false(
        self,
    ) -> None:
        kaban_state = FakeKabanState()
        mcp_state = _FakeMcpState()
        mcp_state.history = [
            {"ts": "1700000500.000100", "user": "U_OWNER", "text": "Legacy flags check"}
        ]

        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeMcpServer(mcp_state) as mcp_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            backend = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY")
            kaban_client = KabanClient(kaban_srv.base_url, actor="agent:inlet")

            with DedupStore(Path(tmp) / "dedup.db") as store:
                cfg_legacy = SlackAmyChannelConfig(
                    enabled=True,
                    backend="mcp",
                    channel_id="C_AMY",
                    mcp_url=mcp_srv.mcp_url,
                    react_on_create=True,
                    reply_in_thread=True,
                    sync_status_reactions=True,
                    replace_processed_emoji=True,
                    reply_on_status_change=True,
                    kaban_web_url="https://kaban.example.com",
                )
                inlet = AmyChannelInlet(
                    cfg_legacy, backend=backend, kaban_client=kaban_client, store=store
                )
                s1 = inlet.run_once()
                self.assertTrue(s1.ok)
                self.assertEqual(s1.cards_created, 1)
                self.assertEqual(
                    mcp_state.added_reactions,
                    [("C_AMY", "1700000500.000100", "inbox_tray")],
                )
                self.assertEqual(mcp_state.removed_reactions, [])
                self.assertEqual(mcp_state.posted_replies, [])

                # Moving card to done never triggers status-sync reactions or thread replies
                card = next(iter(kaban_state.cards["amy"].values()))
                kaban_client.move_card("amy", card["id"], "done")
                s2 = inlet.run_once()
                self.assertTrue(s2.ok)
                self.assertEqual(
                    mcp_state.added_reactions,
                    [("C_AMY", "1700000500.000100", "inbox_tray")],
                )
                self.assertEqual(mcp_state.removed_reactions, [])
                self.assertEqual(mcp_state.posted_replies, [])

                # react_on_create=False performs zero Slack write tool calls
                mcp_state.added_reactions.clear()
                mcp_state.history = [
                    {"ts": "1700000600.000100", "user": "U_OWNER", "text": "Quiet capture"}
                ]
                cfg_quiet = SlackAmyChannelConfig(
                    enabled=True,
                    backend="mcp",
                    channel_id="C_AMY",
                    mcp_url=mcp_srv.mcp_url,
                    react_on_create=False,
                    reply_in_thread=True,
                    sync_status_reactions=True,
                )
                inlet_quiet = AmyChannelInlet(
                    cfg_quiet, backend=backend, kaban_client=kaban_client, store=store
                )
                s_q = inlet_quiet.run_once()
                self.assertTrue(s_q.ok)
                self.assertEqual(s_q.cards_created, 1)
                self.assertEqual(mcp_state.added_reactions, [])
                self.assertEqual(mcp_state.removed_reactions, [])
                self.assertEqual(mcp_state.posted_replies, [])

    def test_config_validation_and_cli_amy_channel_and_daemon(self) -> None:
        example_path = Path(__file__).resolve().parents[1] / "examples" / "inlets.toml"
        example_cfg = load_config(example_path)
        self.assertFalse(example_cfg.slack_amy_channel.enabled)
        self.assertEqual(example_cfg.slack_amy_channel.target_board, "amy")
        self.assertEqual(example_cfg.slack_amy_channel.card_type, "note")
        self.assertEqual(example_cfg.slack_amy_channel.default_lane, "inbox")
        self.assertEqual(example_cfg.slack_amy_channel.effective_capture_emoji, "inbox_tray")
        self.assertEqual(example_cfg.slack_amy_channel.max_pages, 20)
        self.assertEqual(example_cfg.slack_amy_channel.watermark_overlap_seconds, 300)
        self.assertEqual(example_cfg.slack_amy_channel.mcp.history_tool, "conversations_history")
        self.assertEqual(validate_config(example_cfg), [])

        with tempfile.TemporaryDirectory() as tmp:
            bad_secret = Path(tmp) / "secret.toml"
            bad_secret.write_text(
                '[slack_amy_channel]\nenabled = true\ntoken = "xoxb-secret"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(bad_secret)

        bad_cfg = parse_config_dict(
            {
                "slack_amy_channel": {
                    "enabled": True,
                    "backend": "invalid",
                    "channel_id": "",
                    "source_link_mode": "unknown",
                    "processed_emoji": "white_check_mark",
                    "completed_emoji": "white_check_mark",
                    "discarded_emoji": "",
                }
            },
            validate=False,
        )
        errs = "\n".join(validate_config(bad_cfg))
        self.assertIn("slack_amy_channel.backend:", errs)
        self.assertIn("slack_amy_channel.channel_id:", errs)
        self.assertIn("slack_amy_channel.source_link_mode:", errs)
        self.assertIn("slack_amy_channel.discarded_emoji:", errs)

        bad_mcp_cfg = parse_config_dict(
            {
                "slack_amy_channel": {
                    "enabled": True,
                    "backend": "mcp",
                    "channel_id": "C_AMY",
                    "mcp_url": "",
                }
            },
            validate=False,
        )
        self.assertIn("slack_amy_channel.mcp_url:", "\n".join(validate_config(bad_mcp_cfg)))

        # CLI validate + amy-channel --once --dry-run + amy-channel --once + run --inlet amy_channel
        kaban_state = FakeKabanState(boards={"amy": "inbox", "personal": "inbox"})
        mcp_state = _FakeMcpState()
        mcp_state.expected_token = "cli-mcp-tok"
        mcp_state.history = [
            {"ts": "1700000800.000100", "user": "U_OWNER", "text": "CLI drop item"}
        ]

        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeMcpServer(mcp_state) as mcp_srv,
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

[slack_amy_channel]
enabled = true
backend = "mcp"
channel_id = "C_AMY"
mcp_url = "{mcp_srv.mcp_url}"
token_env = "TEST_AMY_MCP_TOKEN"
target_board = "personal"
""",
                encoding="utf-8",
            )

            with patch.dict(os.environ, {"TEST_AMY_MCP_TOKEN": "cli-mcp-tok"}):
                val_out = io.StringIO()
                with redirect_stdout(val_out):
                    self.assertEqual(main(["validate", "--config", str(cfg_path)]), 0)
                self.assertIn("slack_amy_channel", val_out.getvalue())

                # Dry run via CLI subcommand
                self.assertEqual(
                    main(["amy-channel", "--config", str(cfg_path), "--once", "--dry-run"]), 0
                )
                self.assertEqual(kaban_state.cards["personal"], {})
                self.assertFalse((state_dir / "dedup.db").exists())

                # Real run via CLI subcommand
                self.assertEqual(main(["amy-channel", "--config", str(cfg_path), "--once"]), 0)
                self.assertEqual(len(kaban_state.cards["personal"]), 1)
                self.assertEqual(
                    mcp_state.added_reactions,
                    [("C_AMY", "1700000800.000100", "inbox_tray")],
                )
                self.assertEqual(mcp_state.posted_replies, [])

                # Daemon `run --inlet amy_channel --once` succeeds & dedups
                self.assertEqual(
                    main(["run", "--config", str(cfg_path), "--inlet", "amy_channel", "--once"]),
                    0,
                )
                self.assertEqual(len(kaban_state.cards["personal"]), 1)

            # Missing channel_id returns exit code 2
            empty_ch_cfg = base / "empty_ch.toml"
            empty_ch_cfg.write_text("[slack_amy_channel]\nenabled = false\n", encoding="utf-8")
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_err = main(["amy-channel", "--config", str(empty_ch_cfg), "--once"])
            self.assertEqual(rc_err, 2)
            self.assertIn("channel_id", err_buf.getvalue())

    def test_web_api_backend_capture_pagination_and_permalink_fallback(self) -> None:
        kaban_state = FakeKabanState()
        web_state = _FakeSlackWebState()
        web_state.fail_permalink = True

        def _web_pages(params: dict[str, str]) -> dict[str, Any]:
            if not params.get("cursor"):
                return {
                    "ok": True,
                    "messages": [
                        {
                            "ts": "1700000900.000100",
                            "user": "U_OWNER",
                            "text": "Immediate attention: review vendor contract",
                        }
                    ],
                    "response_metadata": {"next_cursor": "web-cur-2"},
                }
            return {
                "ok": True,
                "messages": [
                    {
                        "ts": "1700000850.000100",
                        "user": "U_OWNER",
                        "text": "Earlier web item",
                    }
                ],
                "response_metadata": {"next_cursor": ""},
            }

        web_state.history_handler = _web_pages

        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeSlackWebServer(web_state) as web_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            cfg = SlackAmyChannelConfig(
                enabled=True,
                backend="web_api",
                channel_id="C_AMY",
                api_base_url=web_srv.base_url,
                token_env="TEST_WEB_TOKEN",
                workspace_domain="acme",
            )
            backend = SlackWebApiBackend(
                "xoxb-amy-test",
                allowed_channel_id="C_AMY",
                base_url=web_srv.base_url,
                workspace_domain="acme",
            )
            kaban_client = KabanClient(kaban_srv.base_url, actor="agent:inlet")

            with DedupStore(Path(tmp) / "dedup.db") as store:
                inlet = AmyChannelInlet(
                    cfg,
                    backend=backend,
                    kaban_client=kaban_client,
                    store=store,
                )
                stats1 = inlet.run_once()
                self.assertTrue(stats1.ok)
                self.assertEqual(stats1.cards_created, 2)
                by_ref = {c["external_ref"]: c for c in kaban_state.cards["amy"].values()}
                card = by_ref["slack-amy:C_AMY:1700000900.000100"]
                self.assertEqual(card["lane"], "inbox")
                self.assertIsNone(card["urgency"])
                self.assertEqual(
                    card["source"],
                    "https://acme.slack.com/archives/C_AMY/p1700000900000100",
                )
                self.assertEqual(
                    web_state.added_reactions,
                    [
                        ("C_AMY", "1700000850.000100", "inbox_tray"),
                        ("C_AMY", "1700000900.000100", "inbox_tray"),
                    ],
                )
                self.assertEqual(web_state.posted_replies, [])
                self.assertEqual(web_state.removed_reactions, [])

                # Moving card to done never triggers status-sync writes on Web API either
                kaban_client.move_card("amy", card["id"], "done")
                stats2 = inlet.run_once()
                self.assertTrue(stats2.ok)
                self.assertEqual(len(web_state.added_reactions), 2)
                self.assertEqual(web_state.posted_replies, [])
                self.assertEqual(web_state.removed_reactions, [])

    def test_kaban_client_compat_fallback_for_urgency(self) -> None:
        class _UrgencyRejectingHandler(BaseHTTPRequestHandler):
            seen_payloads: list[dict[str, Any]] = []

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                _ = (format, args)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                self.seen_payloads.append(payload)
                if "urgency" in payload:
                    raw = json.dumps({"error": "Extra inputs are not permitted: urgency"}).encode()
                    self.send_response(400)
                else:
                    raw = json.dumps(
                        {
                            "id": "task-compat-1",
                            "board": "personal",
                            "lane": "backlog",
                            "title": payload["title"],
                            "body": payload.get("body", ""),
                        }
                    ).encode()
                    self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _UrgencyRejectingHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            client = KabanClient(f"http://127.0.0.1:{srv.server_port}", actor="agent:inlet")
            card = client.create_card(
                "personal",
                "Compat test",
                body="Original body",
                lane="backlog",
                urgency=3,
            )
            self.assertEqual(card["id"], "task-compat-1")
            self.assertIn("**urgency**: `3`", card["body"])
            self.assertEqual(len(_UrgencyRejectingHandler.seen_payloads), 2)
            self.assertNotIn("urgency", _UrgencyRejectingHandler.seen_payloads[1])
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2.0)


class _FakeOAuthState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.code_challenges: dict[str, str] = {}
        self.issued_refresh_tokens: set[str] = set()
        self.token_counter = 0
        self.fail_token_exchange = False
        self.last_redirect_uri: str | None = None
        self.last_resource: str | None = None


class _FakeOAuthAsServer:
    def __init__(self, state: _FakeOAuthState | None = None) -> None:
        self.state = state or _FakeOAuthState()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self.mcp_url: str = ""
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _FakeOAuthAsServer:
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        srv = self
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                _ = (format, args)

            def _send(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                if path.startswith("/.well-known/oauth-protected-resource"):
                    self._send(
                        200,
                        {
                            "resource": srv.mcp_url or "https://mcp.example.com/mcp",
                            "authorization_servers": [srv.base_url],
                            "scopes_supported": ["channels:read"],
                        },
                    )
                    return
                if path == "/.well-known/oauth-authorization-server":
                    self._send(
                        200,
                        {
                            "issuer": srv.base_url,
                            "authorization_endpoint": f"{srv.base_url}/authorize",
                            "token_endpoint": f"{srv.base_url}/token",
                            "registration_endpoint": f"{srv.base_url}/register",
                            "code_challenge_methods_supported": ["S256"],
                            "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
                            "grant_types_supported": ["authorization_code", "refresh_token"],
                        },
                    )
                    return
                self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length).decode("utf-8")
                if path == "/register":
                    self._send(
                        201,
                        {
                            "client_id": "dcr-client-example",
                            "token_endpoint_auth_method": "none",
                        },
                    )
                    return

                if path == "/token":
                    if state.fail_token_exchange:
                        self._send(400, {"error": "invalid_grant", "error_description": "bad"})
                        return
                    form = {k: v[0] for k, v in parse_qs(raw_body, keep_blank_values=True).items()}
                    grant_type = form.get("grant_type")
                    if grant_type == "authorization_code":
                        code = form.get("code", "")
                        verifier = form.get("code_verifier", "")
                        with state.lock:
                            expected_challenge = state.code_challenges.pop(code, None)
                            state.last_redirect_uri = form.get("redirect_uri")
                            state.last_resource = form.get("resource")
                        digest = hashlib.sha256(verifier.encode("ascii")).digest()
                        actual_challenge = (
                            base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
                        )
                        if not expected_challenge or actual_challenge != expected_challenge:
                            self._send(400, {"error": "invalid_grant"})
                            return
                        with state.lock:
                            state.token_counter += 1
                            idx = state.token_counter
                            refresh_tok = f"oauth-refresh-secret-{idx}"
                            state.issued_refresh_tokens.add(refresh_tok)
                        self._send(
                            200,
                            {
                                "access_token": f"oauth-access-secret-{idx}",
                                "refresh_token": refresh_tok,
                                "token_type": "Bearer",
                                "expires_in": 3600,
                                "scope": "channels:read",
                            },
                        )
                        return

                    if grant_type == "refresh_token":
                        ref_tok = form.get("refresh_token", "")
                        with state.lock:
                            valid = ref_tok in state.issued_refresh_tokens
                            if valid:
                                state.token_counter += 1
                                idx = state.token_counter
                                new_refresh = f"oauth-refresh-secret-{idx}"
                                state.issued_refresh_tokens.add(new_refresh)
                            else:
                                idx = 0
                                new_refresh = ""
                        if not valid:
                            self._send(400, {"error": "invalid_grant"})
                            return
                        self._send(
                            200,
                            {
                                "access_token": f"oauth-access-secret-{idx}",
                                "refresh_token": new_refresh,
                                "token_type": "Bearer",
                                "expires_in": 3600,
                                "scope": "channels:read",
                            },
                        )
                        return

                    self._send(400, {"error": "unsupported_grant_type"})
                    return

                self._send(404, {"error": "not_found"})

        return Handler


class _FakeAuthProvider:
    def __init__(
        self,
        *,
        initial_token: str | None = "oauth-tok-1",
        refreshed_token: str = "oauth-tok-2",
        get_error: McpOAuthError | None = None,
        refresh_error: McpOAuthError | None = None,
    ) -> None:
        self.initial_token = initial_token
        self.refreshed_token = refreshed_token
        self.get_error = get_error
        self.refresh_error = refresh_error
        self.get_calls: list[bool] = []
        self.refresh_calls: list[str | None] = []

    def get_access_token(self, *, require_login: bool = False) -> str | None:
        self.get_calls.append(require_login)
        if self.get_error is not None:
            raise self.get_error
        return self.initial_token

    def refresh_after_unauthorized(self, failed_token: str | None) -> str:
        self.refresh_calls.append(failed_token)
        if self.refresh_error is not None:
            raise self.refresh_error
        self.initial_token = self.refreshed_token
        return self.refreshed_token


class McpOAuthIntegrationTests(unittest.TestCase):
    def test_protocol_static_auth_precedence_and_sanitization(self) -> None:
        store = InMemoryTokenStore()
        manager = McpOAuthManager(
            "https://mcp.example.com/mcp",
            SlackMcpOAuthConfig(),
            store,
        )
        self.assertIsInstance(manager, McpAuthProvider)

        provider = _FakeAuthProvider(initial_token="oauth-unused")
        self.assertIsInstance(provider, McpAuthProvider)

        # 1. Static bearer token takes precedence; auth_provider is never called; 401 does not retry
        mcp_state = _FakeMcpState()
        mcp_state.expected_token = "static-secret-xyz"
        mcp_state.echo_auth_in_error = True
        mcp_state.history = [{"ts": "1700000100.000100", "user": "U1", "text": "Static ok"}]

        with _FakeMcpServer(mcp_state) as mcp_srv:
            backend = SlackMcpBackend(
                mcp_srv.mcp_url,
                allowed_channel_id="C_AMY",
                token="static-secret-xyz",
                auth_provider=provider,
                require_oauth=True,
            )
            msgs = backend.get_channel_history("C_AMY")
            self.assertEqual(len(msgs), 1)
            self.assertEqual(provider.get_calls, [])
            self.assertEqual(provider.refresh_calls, [])

            # Force 401 with token echoed in server response -> redacted & no retry
            mcp_state.expected_token = "other-expected-token"
            with self.assertRaises(SlackBackendError) as ctx:
                backend.get_channel_history("C_AMY")
            self.assertNotIn("static-secret-xyz", str(ctx.exception))
            self.assertIn("<redacted>", str(ctx.exception))
            self.assertEqual(provider.refresh_calls, [])

        # 2. Static Authorization header (case-insensitive) also suppresses auth_provider
        mcp_state2 = _FakeMcpState()
        mcp_state2.expected_token = "header-secret-999"
        mcp_state2.echo_auth_in_error = True
        mcp_state2.history = [{"ts": "1700000200.000100", "user": "U1", "text": "Header ok"}]

        with _FakeMcpServer(mcp_state2) as mcp_srv2:
            backend2 = SlackMcpBackend(
                mcp_srv2.mcp_url,
                allowed_channel_id="C_AMY",
                headers={"authorization": "Bearer header-secret-999"},
                auth_provider=provider,
                require_oauth=True,
            )
            self.assertEqual(len(backend2.get_channel_history("C_AMY")), 1)
            self.assertEqual(provider.get_calls, [])

            mcp_state2.expected_token = "different-token"
            with self.assertRaises(SlackBackendError) as ctx2:
                backend2.get_channel_history("C_AMY")
            self.assertNotIn("header-secret-999", str(ctx2.exception))
            self.assertIn("<redacted>", str(ctx2.exception))
            self.assertEqual(provider.refresh_calls, [])

    def test_oauth_401_refresh_retry_once_and_error_handling(self) -> None:
        # 1. Server expects refreshed token -> first attempt gets 401, refreshes, retries once -> OK
        mcp_state = _FakeMcpState()
        mcp_state.expected_token = "fresh-oauth-secret-2"
        mcp_state.echo_auth_in_error = True
        mcp_state.history = [{"ts": "1700000300.000100", "user": "U1", "text": "Refreshed ok"}]
        provider = _FakeAuthProvider(
            initial_token="stale-oauth-secret-1",
            refreshed_token="fresh-oauth-secret-2",
        )

        with _FakeMcpServer(mcp_state) as mcp_srv:
            backend = SlackMcpBackend(
                mcp_srv.mcp_url,
                allowed_channel_id="C_AMY",
                auth_provider=provider,
                require_oauth=True,
            )
            msgs = backend.get_channel_history("C_AMY")
            self.assertEqual(len(msgs), 1)
            self.assertEqual(provider.refresh_calls, ["stale-oauth-secret-1"])
            self.assertTrue(all(provider.get_calls))
            self.assertEqual(
                mcp_state.post_auth_headers[:2],
                ["Bearer stale-oauth-secret-1", "Bearer fresh-oauth-secret-2"],
            )

            # 2. Retry STILL fails 401 -> retries at most ONCE, redacts both old & refreshed tokens
            mcp_state.post_auth_headers.clear()
            mcp_state.expected_token = "server-wants-something-else"
            fail_provider = _FakeAuthProvider(
                initial_token="old-leak-tok-111",
                refreshed_token="new-leak-tok-222",
            )
            backend_fail = SlackMcpBackend(
                mcp_srv.mcp_url,
                allowed_channel_id="C_AMY",
                auth_provider=fail_provider,
                require_oauth=True,
            )
            with self.assertRaises(SlackBackendError) as ctx:
                backend_fail.get_channel_history("C_AMY")
            self.assertEqual(fail_provider.refresh_calls, ["old-leak-tok-111"])
            self.assertEqual(len(mcp_state.post_auth_headers), 2)
            self.assertNotIn("old-leak-tok-111", str(ctx.exception))
            self.assertNotIn("new-leak-tok-222", str(ctx.exception))
            self.assertIn("<redacted>", str(ctx.exception))

            # 3. Auto mode without stored grant (active_token is None) -> actionable login hint
            none_provider = _FakeAuthProvider(initial_token=None)
            backend_auto = SlackMcpBackend(
                mcp_srv.mcp_url,
                allowed_channel_id="C_AMY",
                auth_provider=none_provider,
                require_oauth=False,
            )
            with self.assertRaises(SlackBackendError) as ctx_none:
                backend_auto.get_channel_history("C_AMY")
            self.assertEqual(none_provider.get_calls, [False])
            self.assertEqual(none_provider.refresh_calls, [])
            self.assertIn(
                "amy-inlets auth slack-amy-channel login --config <path>",
                str(ctx_none.exception),
            )

            # 4. require_oauth=True wrapping McpOAuthError into SlackBackendError
            err_provider = _FakeAuthProvider(
                get_error=McpOAuthLoginRequiredError("no stored OAuth token; login required")
            )
            backend_req = SlackMcpBackend(
                mcp_srv.mcp_url,
                allowed_channel_id="C_AMY",
                auth_provider=err_provider,
                require_oauth=True,
            )
            with self.assertRaises(SlackBackendError) as ctx_req:
                backend_req.get_channel_history("C_AMY")
            self.assertEqual(err_provider.get_calls, [True])
            self.assertIn("login required", str(ctx_req.exception))

            # 4b. refresh_after_unauthorized raising McpOAuthError redacts active_token
            ref_err_provider = _FakeAuthProvider(
                initial_token="leak-during-refresh-err",
                refresh_error=McpOAuthError("refresh rejected leak-during-refresh-err"),
            )
            backend_ref_err = SlackMcpBackend(
                mcp_srv.mcp_url,
                allowed_channel_id="C_AMY",
                auth_provider=ref_err_provider,
                require_oauth=True,
            )
            with self.assertRaises(SlackBackendError) as ctx_ref_err:
                backend_ref_err.get_channel_history("C_AMY")
            self.assertEqual(ref_err_provider.refresh_calls, ["leak-during-refresh-err"])
            self.assertNotIn("leak-during-refresh-err", str(ctx_ref_err.exception))
            self.assertIn("<redacted>", str(ctx_ref_err.exception))

            # 5. Non-401 HTTPError redacts active_token without calling refresh
            mcp_state.forced_http_status = 500
            tok_provider = _FakeAuthProvider(initial_token="active-500-secret")
            backend_500 = SlackMcpBackend(
                mcp_srv.mcp_url,
                allowed_channel_id="C_AMY",
                auth_provider=tok_provider,
            )
            with self.assertRaises(SlackBackendError) as ctx_500:
                backend_500.get_channel_history("C_AMY")
            self.assertEqual(tok_provider.refresh_calls, [])
            self.assertNotIn("active-500-secret", str(ctx_500.exception))
            self.assertIn("<redacted>", str(ctx_500.exception))

    def test_builders_wire_oauth_manager_and_preserve_static_and_disabled(self) -> None:
        with self.assertRaises(ConfigError):
            build_amy_channel_oauth_manager(
                SlackAmyChannelConfig(backend="web_api", mcp_url="https://mcp.example.com/mcp")
            )
        with self.assertRaises(ConfigError):
            build_amy_channel_oauth_manager(SlackAmyChannelConfig(backend="mcp", mcp_url=""))

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            mem_store = InMemoryTokenStore()
            cfg_auto = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url="https://mcp.example.com/mcp",
                mcp_headers={"X-Custom": "v1"},
                timeout_seconds=9.5,
                oauth=SlackMcpOAuthConfig(token_store="file"),
            )
            mgr = build_amy_channel_oauth_manager(
                cfg_auto,
                state_dir=state_dir,
                clock=lambda: 1700000000.0,
            )
            self.assertEqual(mgr.profile, "slack-amy-channel")
            self.assertEqual(mgr.timeout, 9.5)
            self.assertEqual(mgr.headers, {"X-Custom": "v1"})
            self.assertEqual(mgr.token_store.backend_name, "file")

            backend_auto = build_amy_channel_backend(
                cfg_auto, state_dir=state_dir, token_store=mem_store
            )
            assert isinstance(backend_auto, SlackMcpBackend)
            self.assertIsNotNone(backend_auto._auth_provider)
            self.assertFalse(backend_auto._require_oauth)

            cfg_req = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url="https://mcp.example.com/mcp",
                oauth=SlackMcpOAuthConfig(enabled=True, token_store="file"),
            )
            backend_req = build_amy_channel_backend(
                cfg_req, state_dir=state_dir, token_store=mem_store
            )
            assert isinstance(backend_req, SlackMcpBackend)
            self.assertIsNotNone(backend_req._auth_provider)
            self.assertTrue(backend_req._require_oauth)

            cfg_off = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url="https://mcp.example.com/mcp",
                oauth=SlackMcpOAuthConfig(enabled=False, token_store="file"),
            )
            backend_off = build_amy_channel_backend(cfg_off, state_dir=state_dir)
            assert isinstance(backend_off, SlackMcpBackend)
            self.assertIsNone(backend_off._auth_provider)

            cfg_hdr = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url="https://mcp.example.com/mcp",
                mcp_headers={"Authorization": "Bearer static-hdr"},
            )
            backend_hdr = build_amy_channel_backend(cfg_hdr, state_dir=state_dir)
            assert isinstance(backend_hdr, SlackMcpBackend)
            self.assertIsNone(backend_hdr._auth_provider)

            with patch.dict(os.environ, {"MY_MCP_TOK": "env-tok"}):
                cfg_env = SlackAmyChannelConfig(
                    enabled=True,
                    backend="mcp",
                    channel_id="C_AMY",
                    mcp_url="https://mcp.example.com/mcp",
                    token_env="MY_MCP_TOK",
                )
                backend_env = build_amy_channel_backend(cfg_env, state_dir=state_dir)
                assert isinstance(backend_env, SlackMcpBackend)
                self.assertIsNone(backend_env._auth_provider)

            inlet = build_amy_channel_inlet(
                InletsConfig(state_dir=state_dir, slack_amy_channel=cfg_req)
            )
            assert isinstance(inlet.backend, SlackMcpBackend)
            self.assertIsInstance(inlet.backend._auth_provider, McpOAuthManager)
            self.assertTrue(inlet.backend._require_oauth)

    def test_cli_auth_parser_and_end_to_end_pkce_login_status_refresh_logout(self) -> None:
        parser = build_parser()
        ns1 = parser.parse_args(["auth", "slack-amy-channel", "--config", "inlets.toml"])
        self.assertEqual(ns1.command, "auth")
        self.assertEqual(ns1.target, "slack-amy-channel")
        self.assertEqual(ns1.action, "login")

        ns2 = parser.parse_args(["auth", "slack-amy-channel", "login", "--config", "inlets.toml"])
        self.assertEqual(ns2.action, "login")

        ns3 = parser.parse_args(
            ["auth", "slack-amy-channel", "--config", "inlets.toml", "status", "--json"]
        )
        self.assertEqual(ns3.action, "status")
        self.assertTrue(ns3.json)

        ns4 = parser.parse_args(["auth", "slack-amy-channel", "logout", "--config", "inlets.toml"])
        self.assertEqual(ns4.action, "logout")

        kaban_state = FakeKabanState(boards={"amy": "inbox"})
        oauth_state = _FakeOAuthState()
        mcp_state = _FakeMcpState()
        mcp_state.expected_token = "oauth-access-secret-1"
        mcp_state.history = [
            {"ts": "1700001000.000100", "user": "U_OWNER", "text": "OAuth drop item"}
        ]

        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeOAuthAsServer(oauth_state) as oauth_srv,
            _FakeMcpServer(mcp_state) as mcp_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            oauth_srv.mcp_url = mcp_srv.mcp_url
            mcp_state.www_authenticate = (
                f'Bearer resource_metadata="{oauth_srv.base_url}'
                '/.well-known/oauth-protected-resource"'
            )
            base = Path(tmp)
            state_dir = base / "state"
            cfg_path = base / "inlets.toml"
            cfg_path.write_text(
                f"""
state_dir = "{state_dir}"

[kaban]
url = "{kaban_srv.base_url}"
actor = "agent:inlet"

[slack_amy_channel]
enabled = false
backend = "mcp"
channel_id = "C_AMY"
allowed_user_ids = ["U_OWNER"]
mcp_url = "{mcp_srv.mcp_url}"
target_board = "amy"

[slack_amy_channel.oauth]
token_store = "file"
""",
                encoding="utf-8",
            )

            # 1. status before login -> exit 1, auth_mode = "none"
            st_before = io.StringIO()
            with redirect_stdout(st_before):
                rc_st0 = main(
                    ["auth", "slack-amy-channel", "--config", str(cfg_path), "status", "--json"]
                )
            self.assertEqual(rc_st0, 1)
            st_data0 = json.loads(st_before.getvalue())
            self.assertEqual(st_data0["target"], "slack-amy-channel")
            self.assertFalse(st_data0["authenticated"])
            self.assertFalse(st_data0["static_auth_configured"])
            self.assertEqual(st_data0["auth_mode"], "none")

            # 2. login --no-browser (even while slack_amy_channel.enabled = false!)
            login_out = io.StringIO()
            login_err = io.StringIO()

            def _simulate_browser_callback(auth_url: str) -> None:
                parsed = urlsplit(auth_url)
                qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                code = "auth-code-secret-42"
                with oauth_state.lock:
                    oauth_state.code_challenges[code] = qs["code_challenge"]
                cb_url = f"{qs['redirect_uri']}?code={code}&state={qs['state']}"
                with urllib.request.urlopen(cb_url, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)

            from amy_inlets.mcp_oauth import _LoopbackCallbackServer

            orig_wait = _LoopbackCallbackServer.wait_for_callback
            captured_url: list[str] = []

            def _wrapped_wait(self_cb: _LoopbackCallbackServer, timeout_s: float) -> dict[str, str]:
                # Extract printed URL from stdout buffer and hit loopback callback in background
                text = login_out.getvalue()
                for line in text.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("http://") or stripped.startswith("https://"):
                        captured_url.append(stripped)
                self.assertEqual(len(captured_url), 1)
                t = threading.Thread(
                    target=_simulate_browser_callback, args=(captured_url[0],), daemon=True
                )
                t.start()
                res = orig_wait(self_cb, timeout_s)
                t.join(timeout=2.0)
                return res

            with (
                patch.object(_LoopbackCallbackServer, "wait_for_callback", _wrapped_wait),
                redirect_stdout(login_out),
                redirect_stderr(login_err),
            ):
                rc_login = main(
                    [
                        "auth",
                        "slack-amy-channel",
                        "login",
                        "--config",
                        str(cfg_path),
                        "--no-browser",
                    ]
                )
            self.assertEqual(rc_login, 0, msg=login_err.getvalue())
            out_txt = login_out.getvalue()
            self.assertIn("Open this URL in your browser to authenticate:", out_txt)
            self.assertIn("dcr-client-example", out_txt)
            self.assertIn("Refresh token: stored", out_txt)
            # Zero secret leaks in stdout/stderr
            for secret_val in (
                "oauth-access-secret-1",
                "oauth-refresh-secret-1",
                "auth-code-secret-42",
            ):
                self.assertNotIn(secret_val, out_txt)
                self.assertNotIn(secret_val, login_err.getvalue())

            # 3. status after login -> exit 0, JSON and text never leak tokens
            st_after = io.StringIO()
            with redirect_stdout(st_after):
                rc_st1 = main(
                    ["auth", "slack-amy-channel", "status", "--config", str(cfg_path), "--json"]
                )
            self.assertEqual(rc_st1, 0)
            st_data1 = json.loads(st_after.getvalue())
            self.assertTrue(st_data1["authenticated"])
            self.assertEqual(st_data1["auth_mode"], "oauth")
            self.assertTrue(st_data1["has_refresh_token"])
            self.assertNotIn("oauth-access-secret-1", st_after.getvalue())
            self.assertNotIn("oauth-refresh-secret-1", st_after.getvalue())

            st_text = io.StringIO()
            with redirect_stdout(st_text):
                self.assertEqual(
                    main(["auth", "slack-amy-channel", "status", "--config", str(cfg_path)]), 0
                )
            self.assertIn("Auth mode: oauth", st_text.getvalue())
            self.assertNotIn("oauth-access-secret-1", st_text.getvalue())

            # 4. Enable channel, reject token #1 -> auto 401 refresh -> dry-run & real run
            cfg_path.write_text(
                cfg_path.read_text(encoding="utf-8").replace("enabled = false", "enabled = true"),
                encoding="utf-8",
            )
            mcp_state.expected_token = "oauth-access-secret-2"
            # Dry-run: zero writes
            self.assertEqual(
                main(["amy-channel", "--config", str(cfg_path), "--once", "--dry-run"]), 0
            )
            self.assertEqual(kaban_state.cards["amy"], {})
            self.assertFalse((state_dir / "dedup.db").exists())

            # Real run: uses refreshed token #2, respects channel write lock
            self.assertEqual(main(["amy-channel", "--config", str(cfg_path), "--once"]), 0)
            self.assertEqual(len(kaban_state.cards["amy"]), 1)
            self.assertEqual(
                mcp_state.added_reactions,
                [("C_AMY", "1700001000.000100", "inbox_tray")],
            )
            self.assertEqual(mcp_state.posted_replies, [])

            # 5. logout removes stored credentials, second logout reports none
            lo1 = io.StringIO()
            with redirect_stdout(lo1):
                self.assertEqual(
                    main(["auth", "slack-amy-channel", "logout", "--config", str(cfg_path)]), 0
                )
            self.assertIn("Removed saved OAuth credentials for", lo1.getvalue())

            lo2 = io.StringIO()
            with redirect_stdout(lo2):
                self.assertEqual(
                    main(["auth", "slack-amy-channel", "logout", "--config", str(cfg_path)]), 0
                )
            self.assertIn("No saved OAuth credentials found for", lo2.getvalue())

            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    main(["auth", "slack-amy-channel", "status", "--config", str(cfg_path)]), 1
                )

            # 6. Default action (`auth slack-amy-channel --config <path>`) + browser False fallback
            default_out = io.StringIO()
            default_err = io.StringIO()
            captured_url.clear()

            def _wrapped_wait_default(
                self_cb: _LoopbackCallbackServer, timeout_s: float
            ) -> dict[str, str]:
                text = default_out.getvalue()
                for line in text.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("http://") or stripped.startswith("https://"):
                        captured_url.append(stripped)
                self.assertEqual(len(captured_url), 1)
                t = threading.Thread(
                    target=_simulate_browser_callback, args=(captured_url[0],), daemon=True
                )
                t.start()
                res = orig_wait(self_cb, timeout_s)
                t.join(timeout=2.0)
                return res

            with (
                patch.object(_LoopbackCallbackServer, "wait_for_callback", _wrapped_wait_default),
                patch("webbrowser.open", return_value=False) as mock_browser,
                redirect_stdout(default_out),
                redirect_stderr(default_err),
            ):
                rc_default = main(["auth", "slack-amy-channel", "--config", str(cfg_path)])
            self.assertEqual(rc_default, 0, msg=default_err.getvalue())
            mock_browser.assert_called_once()
            self.assertIn(
                "Open this URL in your browser to authenticate:",
                default_out.getvalue(),
            )

    def test_cli_auth_error_cases_and_static_auth_notes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"

            # 1. oauth.enabled = false -> login returns 2
            disabled_cfg = base / "disabled.toml"
            disabled_cfg.write_text(
                f"""
state_dir = "{state_dir}"

[slack_amy_channel]
enabled = false
backend = "mcp"
mcp_url = "https://mcp.example.com/mcp"

[slack_amy_channel.oauth]
enabled = false
token_store = "file"
""",
                encoding="utf-8",
            )
            err = io.StringIO()
            with redirect_stderr(err):
                rc = main(["auth", "slack-amy-channel", "login", "--config", str(disabled_cfg)])
            self.assertEqual(rc, 2)
            self.assertIn("oauth.enabled is false", err.getvalue())

            # 2. web_api backend -> auth returns 2
            web_cfg = base / "web.toml"
            web_cfg.write_text(
                f"""
state_dir = "{state_dir}"

[slack_amy_channel]
enabled = false
backend = "web_api"
""",
                encoding="utf-8",
            )
            err_w = io.StringIO()
            with redirect_stderr(err_w):
                self.assertEqual(
                    main(["auth", "slack-amy-channel", "status", "--config", str(web_cfg)]), 2
                )
            self.assertIn("backend must be 'mcp'", err_w.getvalue())

            # 3. static auth header -> status reports static_header & exit 0; login warns on stderr
            hdr_cfg = base / "hdr.toml"
            hdr_cfg.write_text(
                f"""
state_dir = "{state_dir}"

[slack_amy_channel]
enabled = false
backend = "mcp"
mcp_url = "https://mcp.example.com/mcp"
mcp_headers = {{ Authorization = "Bearer static-hdr-tok" }}

[slack_amy_channel.oauth]
token_store = "file"
""",
                encoding="utf-8",
            )
            st_out = io.StringIO()
            with redirect_stdout(st_out):
                rc_hdr = main(
                    ["auth", "slack-amy-channel", "status", "--config", str(hdr_cfg), "--json"]
                )
            self.assertEqual(rc_hdr, 0)
            hdr_data = json.loads(st_out.getvalue())
            self.assertEqual(hdr_data["auth_mode"], "static_header")
            self.assertTrue(hdr_data["static_auth_configured"])
            self.assertNotIn("static-hdr-tok", st_out.getvalue())

            # 3b. static token_env -> status reports static_token & exit 0
            tok_cfg = base / "tok.toml"
            tok_cfg.write_text(
                f"""
state_dir = "{state_dir}"

[slack_amy_channel]
enabled = false
backend = "mcp"
mcp_url = "https://mcp.example.com/mcp"
token_env = "STATIC_MCP_TOK"

[slack_amy_channel.oauth]
token_store = "file"
""",
                encoding="utf-8",
            )
            tok_out = io.StringIO()
            with redirect_stdout(tok_out):
                rc_tok = main(
                    ["auth", "slack-amy-channel", "status", "--config", str(tok_cfg), "--json"]
                )
            self.assertEqual(rc_tok, 0)
            tok_data = json.loads(tok_out.getvalue())
            self.assertEqual(tok_data["auth_mode"], "static_token")
            self.assertTrue(tok_data["static_auth_configured"])

            err_login = io.StringIO()
            with (
                patch.object(McpOAuthManager, "login", side_effect=McpOAuthError("boom")),
                redirect_stderr(err_login),
            ):
                rc_fail = main(
                    ["auth", "slack-amy-channel", "login", "--config", str(hdr_cfg), "--no-browser"]
                )
            self.assertEqual(rc_fail, 1)
            self.assertIn("takes precedence", err_login.getvalue())
            self.assertIn("OAuth login failed: boom", err_login.getvalue())

            # 4. _cmd_amy_channel and _cmd_run catch McpOAuthError cleanly during init
            run_cfg = base / "run.toml"
            run_cfg.write_text(
                f"""
state_dir = "{state_dir}"

[slack_amy_channel]
enabled = true
backend = "mcp"
channel_id = "C_AMY"
mcp_url = "https://mcp.example.com/mcp"

[slack_amy_channel.oauth]
enabled = true
token_store = "file"
""",
                encoding="utf-8",
            )
            err_ch = io.StringIO()
            with (
                patch(
                    "amy_inlets.cli.build_amy_channel_inlet",
                    side_effect=McpOAuthError("store init failed"),
                ),
                redirect_stderr(err_ch),
            ):
                rc_ch = main(["amy-channel", "--config", str(run_cfg), "--once"])
            self.assertEqual(rc_ch, 1)
            self.assertIn("OAuth error: store init failed", err_ch.getvalue())

            err_run = io.StringIO()
            with (
                patch(
                    "amy_inlets.cli.InletDaemon",
                    side_effect=McpOAuthError("daemon oauth init failed"),
                ),
                redirect_stderr(err_run),
            ):
                rc_run = main(["run", "--config", str(run_cfg), "--once"])
            self.assertEqual(rc_run, 1)
            self.assertIn("OAuth error: daemon oauth init failed", err_run.getvalue())


if __name__ == "__main__":
    unittest.main()
