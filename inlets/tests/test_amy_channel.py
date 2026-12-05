"""Tests for #amy drop-channel inlet, pluggable Slack backends, feedback, and status sync."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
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
    build_kaban_card_url,
    parse_amy_channel_message,
)
from amy_inlets.kaban_client import KabanClient, KabanNotFoundError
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
                        if state.response_mode == "plaintext":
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
    def test_parse_forwarded_pasted_plain_and_urgency_rules(self) -> None:
        # 1. Forwarded message with urgent owner comment -> urgency=3
        fwd_msg = {
            "ts": "1700000001.000100",
            "user": "U_OWNER",
            "text": "Urgent: please follow up on <https://docs.google.com/document/d/1|API Spec>.",
            "attachments": [
                {
                    "from_url": "https://acme.slack.com/archives/C_ENG/p1700000000000050",
                    "author_name": "Alice Cooper",
                    "channel_name": "engineering",
                    "ts": "1700000000.000050",
                    "text": "Breaking change in webhook payload for &lt;v2&gt;.",
                }
            ],
        }
        parsed = parse_amy_channel_message(fwd_msg)
        self.assertTrue(parsed.is_urgent)
        self.assertEqual(parsed.urgency, 3)
        self.assertEqual(parsed.matched_urgent_keyword, "urgent")
        self.assertEqual(parsed.title, "Urgent: please follow up on API Spec.")
        self.assertEqual(
            parsed.primary_original_url,
            "https://acme.slack.com/archives/C_ENG/p1700000000000050",
        )
        self.assertEqual(len(parsed.forwarded_messages), 1)
        self.assertEqual(parsed.forwarded_messages[0].author, "Alice Cooper")
        self.assertEqual(parsed.forwarded_messages[0].channel_name, "engineering")
        self.assertIn("<v2>", parsed.forwarded_messages[0].text)

        # 2. Urgent keyword ONLY inside forwarded text must NOT escalate priority
        fwd_urgent_sender = {
            "ts": "1700000002.000100",
            "user": "U_OWNER",
            "text": "Read later",
            "attachments": [
                {
                    "from_url": "https://acme.slack.com/archives/C_SALES/p1700000000000060",
                    "author_name": "Bob",
                    "channel_name": "sales",
                    "ts": "1700000000.000060",
                    "text": "URGENT P0 ASAP immediate attention!",
                }
            ],
        }
        parsed_non_urgent = parse_amy_channel_message(fwd_urgent_sender)
        self.assertFalse(parsed_non_urgent.is_urgent)
        self.assertEqual(parsed_non_urgent.urgency, 1)
        self.assertEqual(parsed_non_urgent.title, "Read later")

        # 3. Forwarded message with empty owner comment falls back to forwarded text
        fwd_no_comment = {
            "ts": "1700000003.000100",
            "user": "U_OWNER",
            "text": "",
            "attachments": [
                {
                    "original_url": "https://acme.slack.com/archives/C_OPS/p1700000000000070",
                    "author_subname": "Carol",
                    "text": "Rotate staging TLS certificate before Friday",
                }
            ],
        }
        parsed_no_comment = parse_amy_channel_message(fwd_no_comment)
        self.assertFalse(parsed_no_comment.is_urgent)
        self.assertEqual(parsed_no_comment.title, "Rotate staging TLS certificate before Friday")
        self.assertEqual(
            parsed_no_comment.primary_original_url,
            "https://acme.slack.com/archives/C_OPS/p1700000000000070",
        )

        # 4. Pasted Slack permalink directly in text (no attachments)
        pasted = {
            "ts": "1700000004.000100",
            "user": "U_OWNER",
            "text": (
                "P0 check <https://acme.slack.com/archives/C_INC/p1700000000000080"
                "?thread_ts=1700000000.000010>"
            ),
        }
        parsed_pasted = parse_amy_channel_message(pasted)
        self.assertTrue(parsed_pasted.is_urgent)
        self.assertEqual(parsed_pasted.urgency, 3)
        self.assertEqual(parsed_pasted.title, "P0 check")
        self.assertIsNotNone(parsed_pasted.primary_original_permalink)
        assert parsed_pasted.primary_original_permalink is not None
        self.assertEqual(parsed_pasted.primary_original_permalink.channel_id, "C_INC")
        self.assertEqual(
            parsed_pasted.primary_original_permalink.effective_thread_ts,
            "1700000000.000010",
        )

        # 5. Plain note with no attachment or permalink
        plain = {
            "ts": "1700000005.000100",
            "user": "U_OWNER",
            "text": "Schedule dentist appointment\nCall clinic at 9am",
        }
        parsed_plain = parse_amy_channel_message(plain)
        self.assertFalse(parsed_plain.is_urgent)
        self.assertEqual(parsed_plain.urgency, 1)
        self.assertEqual(parsed_plain.title, "Schedule dentist appointment")
        self.assertIsNone(parsed_plain.primary_original_url)

    def test_source_link_modes_original_thread_and_filtering(self) -> None:
        web_state = _FakeSlackWebState()
        orig_url = "https://acme.slack.com/archives/C_ORIG/p1700000000000050"
        amy_url = "https://acme.slack.com/archives/C_AMY/p1700000010000100"
        web_state.permalinks[("C_AMY", "1700000010.000100")] = amy_url
        web_state.replies["C_ORIG:1700000000.000050"] = [
            {"ts": "1700000000.000050", "user": "U_ALICE", "text": "Root question"},
            {"ts": "1700000000.000090", "user": "U_BOB", "text": "Reply context"},
        ]
        web_state.history = [
            {"ts": "1700000001.000100", "user": "U_BOT", "bot_id": "B1", "text": "Bot chatter"},
            {
                "ts": "1700000002.000100",
                "user": "U_OWNER",
                "subtype": "channel_join",
                "text": "joined",
            },
            {
                "ts": "1700000003.000100",
                "user": "U_OWNER",
                "thread_ts": "1700000001.000100",
                "text": "Reply inside #amy thread must be skipped",
            },
            {
                "ts": "1700000004.000100",
                "user": "U_OTHER",
                "text": "Not in allowed_user_ids",
            },
            {
                "ts": "1700000005.000100",
                "user": "U_OWNER",
                "text": "Already reacted processed",
                "reactions": [{"name": "inbox_tray", "count": 1}],
            },
            {
                "ts": "1700000006.000100",
                "user": "U_OWNER",
                "text": "Already reacted completed",
                "reactions": [{"name": "white_check_mark", "count": 1}],
            },
            {
                "ts": "1700000007.000100",
                "user": "U_OWNER",
                "text": "Already in dedup store",
            },
            {
                "ts": "1700000010.000100",
                "user": "U_OWNER",
                "text": "Needs attention now",
                "attachments": [
                    {
                        "from_url": orig_url,
                        "author_name": "Alice",
                        "channel_name": "eng",
                        "ts": "1700000000.000050",
                        "text": "Root question",
                    }
                ],
            },
        ]

        with tempfile.TemporaryDirectory() as tmp, _FakeSlackWebServer(web_state) as slack_srv:
            db_path = Path(tmp) / "dedup.db"
            with DedupStore(db_path) as store:
                store.record(
                    "slack-amy:C_AMY:1700000007.000100",
                    "personal",
                    "task-0",
                    "amy_channel",
                )
                backend = SlackWebApiBackend(
                    "xoxb-amy-test",
                    allowed_channel_id="C_AMY",
                    base_url=slack_srv.base_url,
                )

                for mode, expected_source in (
                    ("original", orig_url),
                    ("amy_channel", amy_url),
                    ("both", orig_url),
                ):
                    cfg = SlackAmyChannelConfig(
                        enabled=True,
                        channel_id="C_AMY",
                        allowed_user_ids=("U_OWNER",),
                        processed_emoji=":inbox_tray:",
                        source_link_mode=mode,
                        fetch_original_thread=True,
                    )
                    inlet = AmyChannelInlet(cfg, backend=backend, store=store)
                    items = inlet.poll()
                    self.assertEqual(len(items), 1)
                    item = items[0]
                    self.assertEqual(item.external_ref, "slack-amy:C_AMY:1700000010.000100")
                    self.assertEqual(item.lane, "up-next")
                    self.assertEqual(item.urgency, 3)
                    self.assertEqual(item.source, expected_source)
                    self.assertIn("## Original Thread", item.body)
                    self.assertIn("Reply context", item.body)
                    self.assertIn(orig_url, item.body)
                    self.assertIn(amy_url, item.body)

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

    def test_end_to_end_forward_feedback_and_completion_discard_sync(self) -> None:
        kaban_state = FakeKabanState(boards={"amy": "inbox", "personal": "inbox"})
        mcp_state = _FakeMcpState()
        mcp_state.history = [
            {
                "ts": "1700000100.000100",
                "user": "U_OWNER",
                "text": "Review Q4 roadmap when free",
                "attachments": [
                    {
                        "from_url": "https://acme.slack.com/archives/C_PRODUCT/p1700000090000010",
                        "author_name": "PM",
                        "channel_name": "product",
                        "ts": "1700000090.000010",
                        "text": "Draft Q4 goals posted.",
                    }
                ],
            },
            {
                "ts": "1700000200.000200",
                "user": "U_OWNER",
                "text": "Urgent: fix prod webhook timeout",
            },
            {
                "ts": "1700000300.000300",
                "user": "U_OWNER",
                "text": "ASAP check invoice discrepancy",
            },
        ]

        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeMcpServer(mcp_state) as mcp_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            db_path = Path(tmp) / "dedup.db"
            cfg = SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url=mcp_srv.mcp_url,
                target_board="personal",
                card_type="note",
                replace_processed_emoji=True,
                reply_on_status_change=True,
                kaban_web_url="https://kaban.example.com",
            )
            backend = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY")
            kaban_client = KabanClient(kaban_srv.base_url, actor="agent:inlet")

            with DedupStore(db_path) as store:
                inlet = AmyChannelInlet(
                    cfg,
                    backend=backend,
                    kaban_client=kaban_client,
                    store=store,
                )

                # Run 1: creates 3 cards, adds processed_emoji + replies with card ID & URL
                stats1 = inlet.run_once()
                self.assertTrue(stats1.ok)
                self.assertEqual(stats1.items_seen, 3)
                self.assertEqual(stats1.cards_created, 3)

                cards = list(kaban_state.cards["personal"].values())
                self.assertEqual(len(cards), 3)
                by_ref = {c["external_ref"]: c for c in cards}

                c1 = by_ref["slack-amy:C_AMY:1700000100.000100"]
                c2 = by_ref["slack-amy:C_AMY:1700000200.000200"]
                c3 = by_ref["slack-amy:C_AMY:1700000300.000300"]
                self.assertEqual(c1["lane"], "backlog")
                self.assertEqual(c1["urgency"], 1)
                self.assertEqual(c1["type"], "note")
                self.assertEqual(c2["lane"], "up-next")
                self.assertEqual(c2["urgency"], 3)
                self.assertEqual(c3["lane"], "up-next")
                self.assertEqual(c3["urgency"], 3)

                self.assertEqual(len(mcp_state.added_reactions), 3)
                self.assertEqual(len(mcp_state.posted_replies), 3)
                for card in (c1, c2, c3):
                    expected_url = build_kaban_card_url(
                        "https://kaban.example.com", "personal", card["id"]
                    )
                    matching_replies = [
                        txt for _, _, txt in mcp_state.posted_replies if card["id"] in txt
                    ]
                    self.assertEqual(len(matching_replies), 1)
                    self.assertIn(expected_url, matching_replies[0])
                    self.assertIn(card["lane"], matching_replies[0])

                open_tracked = store.list_tracked_cards("open")
                self.assertEqual(len(open_tracked), 3)

                # Run 2 (no changes): skips local dedup before RPCs, cards stay open
                stats2 = inlet.run_once()
                self.assertTrue(stats2.ok)
                self.assertEqual(stats2.items_seen, 0)
                self.assertEqual(stats2.cards_created, 0)
                self.assertEqual(len(mcp_state.posted_replies), 3)

                # Move c1 -> done, delete c2 (404), move c3 -> wont-do
                kaban_client.move_card("personal", c1["id"], "done")
                with kaban_state.lock:
                    del kaban_state.cards["personal"][c2["id"]]
                kaban_client.move_card("personal", c3["id"], "wont-do")

                # Verify KabanNotFoundError is raised cleanly on deleted card
                with self.assertRaises(KabanNotFoundError):
                    kaban_client.get_card("personal", c2["id"])

                # Run 3: syncs completed + discarded reactions and status replies
                stats3 = inlet.run_once()
                self.assertTrue(stats3.ok)
                self.assertIsNotNone(inlet.last_sync_stats)
                assert inlet.last_sync_stats is not None
                self.assertEqual(inlet.last_sync_stats.completed, 1)
                self.assertEqual(inlet.last_sync_stats.discarded, 2)

                self.assertIn(
                    ("C_AMY", "1700000100.000100", "white_check_mark"),
                    mcp_state.added_reactions,
                )
                self.assertIn(
                    ("C_AMY", "1700000200.000200", "wastebasket"),
                    mcp_state.added_reactions,
                )
                self.assertIn(
                    ("C_AMY", "1700000300.000300", "wastebasket"),
                    mcp_state.added_reactions,
                )
                # replace_processed_emoji=True removed inbox_tray on all 3
                self.assertEqual(len(mcp_state.removed_reactions), 3)
                # reply_on_status_change=True posted 3 more replies (total 6)
                self.assertEqual(len(mcp_state.posted_replies), 6)

                self.assertEqual(store.list_tracked_cards("open"), [])
                self.assertEqual(len(store.list_tracked_cards("completed")), 1)
                self.assertEqual(len(store.list_tracked_cards("discarded")), 2)

                # Run 4: already transitioned -> no extra Slack/Kaban sync actions
                reply_count_before = len(mcp_state.posted_replies)
                stats4 = inlet.run_once()
                self.assertTrue(stats4.ok)
                assert inlet.last_sync_stats is not None
                self.assertEqual(inlet.last_sync_stats.checked, 0)
                self.assertEqual(len(mcp_state.posted_replies), reply_count_before)

    def test_slack_feedback_failure_preserves_created_card_and_flags_disable_writes(self) -> None:
        kaban_state = FakeKabanState(boards={"personal": "inbox"})
        mcp_state = _FakeMcpState()
        mcp_state.fail_writes = True
        mcp_state.history = [
            {"ts": "1700000500.000100", "user": "U_OWNER", "text": "Buy coffee beans"}
        ]

        with (
            tempfile.TemporaryDirectory() as tmp,
            _FakeMcpServer(mcp_state) as mcp_srv,
            FakeKabanServer(kaban_state) as kaban_srv,
        ):
            backend = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY")
            kaban_client = KabanClient(kaban_srv.base_url, actor="agent:inlet")

            with DedupStore(Path(tmp) / "dedup.db") as store:
                cfg_fail = SlackAmyChannelConfig(
                    enabled=True,
                    backend="mcp",
                    channel_id="C_AMY",
                    mcp_url=mcp_srv.mcp_url,
                    react_on_create=True,
                    reply_in_thread=True,
                    sync_status_reactions=False,
                )
                inlet = AmyChannelInlet(
                    cfg_fail, backend=backend, kaban_client=kaban_client, store=store
                )
                stats = inlet.run_once()
                self.assertTrue(stats.ok)
                self.assertEqual(stats.cards_created, 1)
                self.assertEqual(len(kaban_state.cards["personal"]), 1)
                self.assertEqual(len(store.list_tracked_cards("open")), 1)

                # When write flags are all disabled, zero write tool calls happen
                mcp_state.fail_writes = False
                mcp_state.tool_calls.clear()
                mcp_state.history = [
                    {"ts": "1700000600.000100", "user": "U_OWNER", "text": "Quiet note"}
                ]
                cfg_quiet = SlackAmyChannelConfig(
                    enabled=True,
                    backend="mcp",
                    channel_id="C_AMY",
                    mcp_url=mcp_srv.mcp_url,
                    react_on_create=False,
                    reply_in_thread=False,
                    sync_status_reactions=False,
                )
                inlet_quiet = AmyChannelInlet(
                    cfg_quiet, backend=backend, kaban_client=kaban_client, store=store
                )
                stats_q = inlet_quiet.run_once()
                self.assertTrue(stats_q.ok)
                self.assertEqual(stats_q.cards_created, 1)
                self.assertEqual(mcp_state.added_reactions, [])
                self.assertEqual(mcp_state.posted_replies, [])

    def test_dry_run_safety_creates_zero_cards_reactions_replies_or_db_rows(self) -> None:
        kaban_state = FakeKabanState(boards={"personal": "inbox"})
        mcp_state = _FakeMcpState()
        mcp_state.history = [
            {"ts": "1700000700.000100", "user": "U_OWNER", "text": "Urgent dry-run check"}
        ]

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
                ),
            )
            backend = SlackMcpBackend(mcp_srv.mcp_url, allowed_channel_id="C_AMY")
            inlet = AmyChannelInlet(cfg.slack_amy_channel, backend=backend)
            daemon = InletDaemon(cfg, inlets=[inlet], dry_run=True)
            try:
                stats_list = daemon.run_once()
                self.assertEqual(len(stats_list), 1)
                self.assertTrue(stats_list[0].ok)
                self.assertEqual(stats_list[0].dry_run_would_create, 1)
                self.assertEqual(stats_list[0].cards_created, 0)
            finally:
                daemon.close()

            self.assertEqual(kaban_state.cards["personal"], {})
            self.assertEqual(mcp_state.added_reactions, [])
            self.assertEqual(mcp_state.removed_reactions, [])
            self.assertEqual(mcp_state.posted_replies, [])
            self.assertFalse(db_path.exists())

    def test_config_validation_and_cli_amy_channel_and_daemon(self) -> None:
        example_path = Path(__file__).resolve().parents[1] / "examples" / "inlets.toml"
        example_cfg = load_config(example_path)
        self.assertFalse(example_cfg.slack_amy_channel.enabled)
        self.assertEqual(example_cfg.slack_amy_channel.target_board, "personal")
        self.assertEqual(example_cfg.slack_amy_channel.card_type, "note")
        self.assertEqual(example_cfg.slack_amy_channel.default_lane, "backlog")
        self.assertEqual(example_cfg.slack_amy_channel.urgent_lane, "up-next")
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
                self.assertEqual(len(mcp_state.added_reactions), 1)
                self.assertEqual(len(mcp_state.posted_replies), 1)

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

    def test_web_api_backend_full_lifecycle_and_permalink_fallback(self) -> None:
        kaban_state = FakeKabanState(boards={"personal": "inbox"})
        web_state = _FakeSlackWebState()
        web_state.fail_permalink = True
        web_state.history = [
            {
                "ts": "1700000900.000100",
                "user": "U_OWNER",
                "text": "Immediate attention: review vendor contract",
            }
        ]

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
                target_board="personal",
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
                    kaban_web_url=kaban_srv.base_url,
                )
                stats1 = inlet.run_once()
                self.assertTrue(stats1.ok)
                self.assertEqual(stats1.cards_created, 1)
                card = next(iter(kaban_state.cards["personal"].values()))
                self.assertEqual(card["lane"], "up-next")
                self.assertEqual(card["urgency"], 3)
                self.assertEqual(
                    card["source"],
                    "https://acme.slack.com/archives/C_AMY/p1700000900000100",
                )
                self.assertEqual(
                    web_state.added_reactions,
                    [("C_AMY", "1700000900.000100", "inbox_tray")],
                )
                self.assertEqual(len(web_state.posted_replies), 1)
                self.assertIn(card["id"], web_state.posted_replies[0][2])

                kaban_client.move_card("personal", card["id"], "done")
                stats2 = inlet.run_once()
                self.assertTrue(stats2.ok)
                self.assertIn(
                    ("C_AMY", "1700000900.000100", "white_check_mark"),
                    web_state.added_reactions,
                )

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

        kaban_state = FakeKabanState(boards={"personal": "inbox"})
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
target_board = "personal"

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
            self.assertEqual(kaban_state.cards["personal"], {})
            self.assertFalse((state_dir / "dedup.db").exists())

            # Real run: uses refreshed token #2, respects channel write lock
            self.assertEqual(main(["amy-channel", "--config", str(cfg_path), "--once"]), 0)
            self.assertEqual(len(kaban_state.cards["personal"]), 1)
            self.assertEqual(len(mcp_state.added_reactions), 1)
            self.assertEqual(len(mcp_state.posted_replies), 1)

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
