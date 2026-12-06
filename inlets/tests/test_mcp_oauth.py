"""Unit and integration tests for MCP OAuth 2.1 + PKCE discovery, flow, and storage."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit

from amy_inlets.config import SlackMcpOAuthConfig
from amy_inlets.mcp_oauth import (
    FileTokenStore,
    InMemoryTokenStore,
    MacOSKeychainTokenStore,
    McpOAuthDiscoveryError,
    McpOAuthError,
    McpOAuthLoginRequiredError,
    McpOAuthManager,
    McpOAuthStoreError,
    OAuthTokenRecord,
    build_oauth_token_store,
    discover_mcp_oauth,
    generate_pkce_pair,
    normalize_mcp_url,
    oauth_account_key,
    parse_www_authenticate,
    register_oauth_client,
)
from amy_inlets.slack_backends import SlackBackendError, SlackMcpBackend


def _s256_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class _ListLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


class _OAuthMockState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.get_routes: dict[str, tuple[int, Any]] = {}
        self.post_routes: dict[str, tuple[int, Any]] = {}
        self.get_requests: list[tuple[str, dict[str, str]]] = []
        self.post_requests: list[tuple[str, str, dict[str, str]]] = []
        self.register_requests: list[dict[str, Any]] = []
        self.token_requests: list[tuple[dict[str, str], dict[str, str]]] = []
        self.register_handler: Callable[[dict[str, Any]], tuple[int, Any]] | None = None
        self.token_handler: (
            Callable[[dict[str, str], dict[str, str]], tuple[int, Any]] | None
        ) = None


class _MockHttpServer:
    def __init__(self, state: _OAuthMockState | None = None) -> None:
        self.state = state or _OAuthMockState()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )

    def __enter__(self) -> _MockHttpServer:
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

            def _send_body(
                self,
                status: int,
                payload: Any,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                if isinstance(payload, bytes):
                    raw = payload
                    ctype = "application/octet-stream"
                elif isinstance(payload, str):
                    raw = payload.encode("utf-8")
                    ctype = "text/plain; charset=utf-8"
                else:
                    raw = json.dumps(payload).encode("utf-8")
                    ctype = "application/json"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                if extra_headers:
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                headers = {k.lower(): v for k, v in self.headers.items()}
                with state.lock:
                    state.get_requests.append((path, headers))
                    route = state.get_routes.get(path)
                if route is None:
                    self._send_body(404, {"error": "not_found"})
                    return
                status, body = route
                if isinstance(body, tuple) and len(body) == 2 and isinstance(body[1], dict):
                    self._send_body(status, body[0], extra_headers=body[1])
                else:
                    self._send_body(status, body)

            def do_POST(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length).decode("utf-8") if length else ""
                headers = {k.lower(): v for k, v in self.headers.items()}
                with state.lock:
                    state.post_requests.append((path, raw_body, headers))
                    reg_handler = state.register_handler
                    tok_handler = state.token_handler
                    route = state.post_routes.get(path)

                if path == "/register" and reg_handler is not None:
                    parsed_reg = json.loads(raw_body) if raw_body else {}
                    with state.lock:
                        state.register_requests.append(parsed_reg)
                    status, body = reg_handler(parsed_reg)
                    self._send_body(status, body)
                    return

                if path == "/token" and tok_handler is not None:
                    form = {
                        k: v[0]
                        for k, v in parse_qs(raw_body, keep_blank_values=True).items()
                    }
                    with state.lock:
                        state.token_requests.append((form, headers))
                    status, body = tok_handler(form, headers)
                    self._send_body(status, body)
                    return

                if route is not None:
                    status, body = route
                    if isinstance(body, tuple) and len(body) == 2 and isinstance(body[1], dict):
                        self._send_body(status, body[0], extra_headers=body[1])
                    else:
                        self._send_body(status, body)
                    return

                self._send_body(404, {"error": "not_found"})

        return Handler


class _MockMcpState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.expected_token: str = "valid-token"
        self.echo_auth_in_error: bool = False
        self.www_authenticate: str | None = None
        self.post_auth_headers: list[str | None] = []
        self.history: list[dict[str, Any]] = []


class _MockMcpServer:
    def __init__(self, state: _MockMcpState | None = None) -> None:
        self.state = state or _MockMcpState()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self.mcp_url = f"{self.base_url}/slack/mcp"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )

    def __enter__(self) -> _MockMcpServer:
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
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if extra_headers:
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                auth_header = self.headers.get("Authorization")
                with state.lock:
                    state.post_auth_headers.append(auth_header)
                    expected = state.expected_token
                    echo = state.echo_auth_in_error
                    www = state.www_authenticate
                    history = list(state.history)

                if auth_header != f"Bearer {expected}":
                    extra = {"WWW-Authenticate": www} if www else None
                    err = (
                        {"error": f"unauthorized token={auth_header}"}
                        if echo
                        else {"error": "unauthorized"}
                    )
                    self._send_json(401, err, extra_headers=extra)
                    return

                length = int(self.headers.get("Content-Length") or "0")
                rpc = json.loads(self.rfile.read(length).decode("utf-8"))
                method = rpc.get("method")
                req_id = rpc.get("id")
                if method == "initialize":
                    self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {"tools": {}},
                            },
                        },
                        extra_headers={"Mcp-Session-Id": "sess-1"},
                    )
                    return
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "tools/call":
                    self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"structuredContent": {"ok": True, "messages": history}},
                        },
                    )
                    return
                self._send_json(404, {"error": "unknown_method"})

        return Handler


class WwwAuthenticateAndUrlTests(unittest.TestCase):
    def test_parse_www_authenticate_quotes_escapes_multi_challenge_and_non_bearer(self) -> None:
        simple = (
            'Bearer resource_metadata="https://mcp.example.com/'
            '.well-known/oauth-protected-resource", '
            'scope="channels:read groups:read"'
        )
        self.assertEqual(
            parse_www_authenticate([simple]),
            {
                "resource_metadata": "https://mcp.example.com/.well-known/oauth-protected-resource",
                "scope": "channels:read groups:read",
            },
        )

        escaped = (
            'Bearer resource_metadata="https://auth.example.com/prm?q=\\"one\\"&p=a\\\\b",'
            ' scope="read \\"special\\""'
        )
        self.assertEqual(
            parse_www_authenticate([escaped]),
            {
                "resource_metadata": 'https://auth.example.com/prm?q="one"&p=a\\b',
                "scope": 'read "special"',
            },
        )

        multi = (
            'Basic realm="ignored", Negotiate YIIF==, '
            'Bearer resource_metadata="https://mcp.example.com/prm", '
            'error=invalid_token, scope="channels:read", Digest qop="auth"'
        )
        parsed_multi = parse_www_authenticate([multi])
        self.assertEqual(
            parsed_multi,
            {
                "resource_metadata": "https://mcp.example.com/prm",
                "error": "invalid_token",
                "scope": "channels:read",
            },
        )
        self.assertNotIn("realm", parsed_multi)
        self.assertNotIn("qop", parsed_multi)

        multi_headers = [
            'Basic realm="other"',
            'Bearer resource_metadata="https://mcp.example.com/prm2"',
            'Bearer scope="mcp:read"',
        ]
        self.assertEqual(
            parse_www_authenticate(multi_headers),
            {
                "resource_metadata": "https://mcp.example.com/prm2",
                "scope": "mcp:read",
            },
        )
        self.assertEqual(parse_www_authenticate(["", "   ", 'Basic realm="x"']), {})

    def test_normalize_mcp_url_and_account_key(self) -> None:
        self.assertEqual(
            normalize_mcp_url("HTTPS://MCP.EXAMPLE.COM:443/slack/mcp/#frag"),
            "https://mcp.example.com/slack/mcp",
        )
        self.assertEqual(
            normalize_mcp_url("http://127.0.0.1:80/mcp?a=1"),
            "http://127.0.0.1/mcp?a=1",
        )
        for bad in (
            "ftp://mcp.example.com/mcp",
            "not-a-url",
            "https://user:pass@mcp.example.com/mcp",
        ):
            with self.assertRaises(McpOAuthDiscoveryError):
                normalize_mcp_url(bad)

        k1 = oauth_account_key("slack-amy-channel", "https://mcp.example.com/mcp")
        k2 = oauth_account_key("slack-amy-channel", "HTTPS://MCP.EXAMPLE.COM:443/mcp/")
        k3 = oauth_account_key("slack-amy-channel", "https://mcp.example.com/other")
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)
        self.assertTrue(k1.startswith("slack-amy-channel:"))

    def test_generate_pkce_pair_s256(self) -> None:
        verifier, challenge = generate_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertLessEqual(len(verifier), 128)
        self.assertNotIn("=", challenge)
        self.assertEqual(challenge, _s256_challenge(verifier))


class OAuthDiscoveryTests(unittest.TestCase):
    def test_discover_via_www_authenticate_header_strips_static_auth(self) -> None:
        as_state = _OAuthMockState()
        mcp_state = _OAuthMockState()
        with _MockHttpServer(as_state) as as_srv, _MockHttpServer(mcp_state) as mcp_srv:
            prm_url = f"{as_srv.base_url}/custom/prm.json"
            mcp_url = f"{mcp_srv.base_url}/slack/mcp"
            mcp_state.post_routes["/slack/mcp"] = (
                401,
                (
                    {"error": "unauthorized"},
                    {
                        "WWW-Authenticate": (
                            f'Bearer resource_metadata="{prm_url}", '
                            'scope="channels:read reactions:write"'
                        )
                    },
                ),
            )
            as_state.get_routes["/custom/prm.json"] = (
                200,
                {
                    "resource": "https://mcp.example.com/slack/mcp",
                    "authorization_servers": [as_srv.base_url],
                    "scopes_supported": ["channels:read"],
                },
            )
            as_state.get_routes["/.well-known/oauth-authorization-server"] = (
                200,
                {
                    "issuer": as_srv.base_url,
                    "authorization_endpoint": f"{as_srv.base_url}/authorize",
                    "token_endpoint": f"{as_srv.base_url}/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )

            res = discover_mcp_oauth(
                mcp_url,
                headers={"Authorization": "Bearer leak-header", "X-Custom": "ok"},
            )
            self.assertEqual(res.resource, "https://mcp.example.com/slack/mcp")
            self.assertEqual(res.www_authenticate_scope, "channels:read reactions:write")
            self.assertEqual(res.server.authorization_endpoint, f"{as_srv.base_url}/authorize")
            self.assertEqual(res.server.token_endpoint, f"{as_srv.base_url}/token")
            self.assertEqual(len(mcp_state.post_requests), 1)
            probe_headers = mcp_state.post_requests[0][2]
            self.assertNotIn("authorization", probe_headers)
            self.assertEqual(probe_headers.get("x-custom"), "ok")
            # Header resource_metadata took precedence over well-known PRM endpoints on mcp_srv.
            mcp_get_paths = [p for p, _ in mcp_state.get_requests]
            self.assertEqual(mcp_get_paths, [])

            # Explicit resource overrides PRM resource.
            res_override = discover_mcp_oauth(
                mcp_url, explicit_resource="https://override.example.com/mcp"
            )
            self.assertEqual(res_override.resource, "https://override.example.com/mcp")

    def test_discover_prm_path_scoped_and_root_fallback(self) -> None:
        as_state = _OAuthMockState()
        mcp_state = _OAuthMockState()
        with _MockHttpServer(as_state) as as_srv, _MockHttpServer(mcp_state) as mcp_srv:
            mcp_url = f"{mcp_srv.base_url}/mcp"
            mcp_state.post_routes["/mcp"] = (401, {"error": "unauthorized"})
            mcp_state.get_routes["/.well-known/oauth-protected-resource/mcp"] = (
                200,
                {
                    "authorization_servers": [as_srv.base_url],
                    "scopes_supported": ["channels:read"],
                },
            )
            mcp_state.get_routes["/.well-known/oauth-protected-resource"] = (
                200,
                {
                    "resource": "https://wrong.example.com",
                    "authorization_servers": [as_srv.base_url],
                },
            )
            as_state.get_routes["/.well-known/oauth-authorization-server"] = (
                200,
                {
                    "issuer": as_srv.base_url,
                    "authorization_endpoint": f"{as_srv.base_url}/authorize",
                    "token_endpoint": f"{as_srv.base_url}/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )

            res = discover_mcp_oauth(mcp_url)
            # PRM omitted `resource`, so normalized MCP URL is used.
            self.assertEqual(res.resource, mcp_url)
            self.assertEqual(
                [p for p, _ in mcp_state.get_requests],
                ["/.well-known/oauth-protected-resource/mcp"],
            )

            # Remove path-scoped PRM -> falls back to root PRM.
            mcp_state.get_requests.clear()
            del mcp_state.get_routes["/.well-known/oauth-protected-resource/mcp"]
            res_root = discover_mcp_oauth(mcp_url)
            self.assertEqual(res_root.resource, "https://wrong.example.com")
            self.assertEqual(
                [p for p, _ in mcp_state.get_requests],
                [
                    "/.well-known/oauth-protected-resource/mcp",
                    "/.well-known/oauth-protected-resource",
                ],
            )

    def test_discover_as_metadata_rfc8414_path_inserted_and_oidc_fallback(self) -> None:
        as_state = _OAuthMockState()
        mcp_state = _OAuthMockState()
        with _MockHttpServer(as_state) as as_srv, _MockHttpServer(mcp_state) as mcp_srv:
            mcp_url = f"{mcp_srv.base_url}/mcp"
            mcp_state.post_routes["/mcp"] = (401, {"error": "unauthorized"})
            mcp_state.get_routes["/.well-known/oauth-protected-resource/mcp"] = (
                200,
                {
                    "resource": mcp_url,
                    "authorization_servers": [f"{as_srv.base_url}/tenant/v2"],
                },
            )
            as_meta = {
                "issuer": f"{as_srv.base_url}/tenant/v2",
                "authorization_endpoint": f"{as_srv.base_url}/tenant/v2/authorize",
                "token_endpoint": f"{as_srv.base_url}/tenant/v2/token",
                "code_challenge_methods_supported": ["S256"],
            }
            # 1. RFC 8414 path-inserted
            as_state.get_routes["/.well-known/oauth-authorization-server/tenant/v2"] = (
                200,
                as_meta,
            )
            res_path = discover_mcp_oauth(mcp_url)
            self.assertEqual(res_path.server.issuer, f"{as_srv.base_url}/tenant/v2")
            self.assertEqual(
                [p for p, _ in as_state.get_requests],
                ["/.well-known/oauth-authorization-server/tenant/v2"],
            )

            # 2. Fall back to path-appended OIDC openid-configuration
            as_state.get_requests.clear()
            del as_state.get_routes["/.well-known/oauth-authorization-server/tenant/v2"]
            as_state.get_routes["/tenant/v2/.well-known/openid-configuration"] = (200, as_meta)
            res_oidc_path = discover_mcp_oauth(mcp_url)
            self.assertEqual(
                res_oidc_path.server.authorization_endpoint,
                f"{as_srv.base_url}/tenant/v2/authorize",
            )
            self.assertEqual(
                [p for p, _ in as_state.get_requests],
                [
                    "/.well-known/oauth-authorization-server/tenant/v2",
                    "/.well-known/openid-configuration/tenant/v2",
                    "/tenant/v2/.well-known/openid-configuration",
                ],
            )

            # 3. Root OIDC fallback when authorization server has no path and RFC 8414 is 404
            as_state.get_requests.clear()
            mcp_state.get_routes["/.well-known/oauth-protected-resource/mcp"] = (
                200,
                {"resource": mcp_url, "authorization_servers": [as_srv.base_url]},
            )
            as_state.get_routes["/.well-known/openid-configuration"] = (
                200,
                {
                    "issuer": as_srv.base_url,
                    "authorization_endpoint": f"{as_srv.base_url}/oidc/auth",
                    "token_endpoint": f"{as_srv.base_url}/oidc/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
            res_oidc_root = discover_mcp_oauth(mcp_url)
            self.assertEqual(
                res_oidc_root.server.authorization_endpoint,
                f"{as_srv.base_url}/oidc/auth",
            )
            self.assertEqual(
                [p for p, _ in as_state.get_requests],
                [
                    "/.well-known/oauth-authorization-server",
                    "/.well-known/openid-configuration",
                ],
            )

    def test_discover_mcp_2025_03_26_fallback_without_prm(self) -> None:
        mcp_state = _OAuthMockState()
        with _MockHttpServer(mcp_state) as mcp_srv:
            mcp_url = f"{mcp_srv.base_url}/mcp"
            mcp_state.post_routes["/mcp"] = (401, {"error": "unauthorized"})
            # No PRM routes configured -> 404 -> falls back to AS metadata at MCP origin.
            mcp_state.get_routes["/.well-known/oauth-authorization-server"] = (
                200,
                {
                    "issuer": mcp_srv.base_url,
                    "authorization_endpoint": f"{mcp_srv.base_url}/authorize",
                    "token_endpoint": f"{mcp_srv.base_url}/token",
                    "code_challenge_methods_supported": ["S256"],
                },
            )

            res = discover_mcp_oauth(mcp_url)
            self.assertIsNone(res.protected_resource)
            self.assertIsNone(res.resource)
            self.assertEqual(res.server.token_endpoint, f"{mcp_srv.base_url}/token")

    def test_discover_rejects_missing_s256_and_raises_discovery_error_on_failure(self) -> None:
        mcp_state = _OAuthMockState()
        with _MockHttpServer(mcp_state) as mcp_srv:
            mcp_url = f"{mcp_srv.base_url}/mcp"
            mcp_state.post_routes["/mcp"] = (401, {"error": "unauthorized"})
            mcp_state.get_routes["/.well-known/oauth-authorization-server"] = (
                200,
                {
                    "issuer": mcp_srv.base_url,
                    "authorization_endpoint": f"{mcp_srv.base_url}/authorize",
                    "token_endpoint": f"{mcp_srv.base_url}/token",
                    "code_challenge_methods_supported": ["plain"],
                },
            )
            with self.assertRaises(McpOAuthDiscoveryError) as ctx_plain:
                discover_mcp_oauth(mcp_url)
            self.assertIn("S256", str(ctx_plain.exception))

            mcp_state.get_routes["/.well-known/oauth-authorization-server"] = (
                200,
                {
                    "issuer": mcp_srv.base_url,
                    "authorization_endpoint": f"{mcp_srv.base_url}/authorize",
                    "token_endpoint": f"{mcp_srv.base_url}/token",
                    "code_challenge_methods_supported": [],
                },
            )
            with self.assertRaises(McpOAuthDiscoveryError):
                discover_mcp_oauth(mcp_url)

            mcp_state.get_routes["/.well-known/oauth-authorization-server"] = (
                200,
                {
                    "issuer": mcp_srv.base_url,
                    "authorization_endpoint": f"{mcp_srv.base_url}/authorize",
                    "token_endpoint": f"{mcp_srv.base_url}/token",
                    "code_challenge_methods_supported": "S256",
                },
            )
            with self.assertRaises(McpOAuthDiscoveryError):
                discover_mcp_oauth(mcp_url)

            # All AS metadata endpoints missing -> McpOAuthDiscoveryError with attempted URLs.
            del mcp_state.get_routes["/.well-known/oauth-authorization-server"]
            with self.assertRaises(McpOAuthDiscoveryError) as ctx_fail:
                discover_mcp_oauth(mcp_url)
            self.assertIn(
                "failed to discover OAuth authorization server metadata",
                str(ctx_fail.exception),
            )
            self.assertIn("/.well-known/oauth-authorization-server", str(ctx_fail.exception))


class ClientRegistrationAndAuthMethodTests(unittest.TestCase):
    def _configure_discovery(
        self,
        as_srv: _MockHttpServer,
        mcp_srv: _MockHttpServer,
        *,
        registration_endpoint: str | None = None,
        auth_methods: list[str] | None = None,
    ) -> str:
        mcp_url = f"{mcp_srv.base_url}/mcp"
        mcp_srv.state.post_routes["/mcp"] = (
            401,
            (
                {"error": "unauthorized"},
                {
                    "WWW-Authenticate": (
                        f'Bearer resource_metadata="{mcp_srv.base_url}'
                        '/.well-known/oauth-protected-resource"'
                    )
                },
            ),
        )
        mcp_srv.state.get_routes["/.well-known/oauth-protected-resource"] = (
            200,
            {"resource": mcp_url, "authorization_servers": [as_srv.base_url]},
        )
        as_doc: dict[str, Any] = {
            "issuer": as_srv.base_url,
            "authorization_endpoint": f"{as_srv.base_url}/authorize",
            "token_endpoint": f"{as_srv.base_url}/token",
            "code_challenge_methods_supported": ["S256"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
        }
        if registration_endpoint is not None:
            as_doc["registration_endpoint"] = registration_endpoint
        if auth_methods is not None:
            as_doc["token_endpoint_auth_methods_supported"] = auth_methods
        as_srv.state.get_routes["/.well-known/oauth-authorization-server"] = (200, as_doc)
        return mcp_url

    def _run_login_with_auto_callback(
        self,
        manager: McpOAuthManager,
        as_srv: _MockHttpServer,
        code: str = "auth-code-1",
    ) -> tuple[OAuthTokenRecord, dict[str, str]]:
        seen_qs: dict[str, str] = {}

        def _hit_callback(auth_url: str) -> None:
            qs = {k: v[0] for k, v in parse_qs(urlsplit(auth_url).query).items()}
            seen_qs.update(qs)

            def _do_get() -> None:
                cb = f"{qs['redirect_uri']}?code={code}&state={qs['state']}"
                with urllib.request.urlopen(cb, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)

            threading.Thread(target=_do_get, daemon=True).start()

        record = manager.login(open_browser=False, url_callback=_hit_callback)
        return record, seen_qs

    def test_dcr_registers_when_client_id_omitted(self) -> None:
        with _MockHttpServer() as as_srv, _MockHttpServer() as mcp_srv:
            mcp_url = self._configure_discovery(
                as_srv,
                mcp_srv,
                registration_endpoint=f"{as_srv.base_url}/register",
                auth_methods=["none", "client_secret_post"],
            )
            as_srv.state.register_handler = lambda _body: (
                201,
                {"client_id": "dcr-id-1", "token_endpoint_auth_method": "none"},
            )
            as_srv.state.token_handler = lambda form, _hdrs: (
                200,
                {
                    "access_token": "acc-dcr-1",
                    "refresh_token": "ref-dcr-1",
                    "expires_in": 3600,
                },
            )
            store = InMemoryTokenStore()
            cfg = SlackMcpOAuthConfig(token_store="file")
            mgr = McpOAuthManager(mcp_url, cfg, store, clock=lambda: 1_700_000_000.0)

            record, qs = self._run_login_with_auto_callback(mgr, as_srv)
            self.assertEqual(len(as_srv.state.register_requests), 1)
            reg_req = as_srv.state.register_requests[0]
            self.assertEqual(reg_req["token_endpoint_auth_method"], "none")
            self.assertEqual(reg_req["redirect_uris"], [qs["redirect_uri"]])
            self.assertEqual(record.client_id, "dcr-id-1")
            self.assertEqual(record.token_endpoint_auth_method, "none")

    def test_static_client_id_and_confidential_secrets_skip_dcr(self) -> None:
        with _MockHttpServer() as as_srv, _MockHttpServer() as mcp_srv:
            mcp_url = self._configure_discovery(
                as_srv,
                mcp_srv,
                registration_endpoint=f"{as_srv.base_url}/register",
                auth_methods=["client_secret_post", "client_secret_basic"],
            )
            as_srv.state.register_handler = lambda _b: (500, {"error": "must_not_call_dcr"})
            as_srv.state.token_handler = lambda _form, _hdrs: (
                200,
                {"access_token": "acc-static", "refresh_token": "ref-static", "expires_in": 3600},
            )
            store = InMemoryTokenStore()

            # 1. Public static client_id skips DCR
            cfg_pub = SlackMcpOAuthConfig(client_id="static-pub-client")
            mgr_pub = McpOAuthManager(mcp_url, cfg_pub, store)
            rec_pub, _ = self._run_login_with_auto_callback(mgr_pub, as_srv)
            self.assertEqual(as_srv.state.register_requests, [])
            self.assertEqual(rec_pub.client_id, "static-pub-client")
            self.assertEqual(as_srv.state.token_requests[-1][0]["client_id"], "static-pub-client")

            # 2. client_secret_env with client_secret_post skips DCR
            cfg_post = SlackMcpOAuthConfig(
                client_id="static-post-client",
                client_secret_env="TEST_MCP_CLIENT_SECRET",
            )
            mgr_post = McpOAuthManager(mcp_url, cfg_post, store)
            with patch.dict(os.environ, {"TEST_MCP_CLIENT_SECRET": "env-secret-value"}):
                rec_post, _ = self._run_login_with_auto_callback(mgr_post, as_srv)
            self.assertEqual(as_srv.state.register_requests, [])
            self.assertEqual(rec_post.token_endpoint_auth_method, "client_secret_post")
            self.assertEqual(rec_post.client_secret, "env-secret-value")
            post_form, post_hdrs = as_srv.state.token_requests[-1]
            self.assertEqual(post_form["client_id"], "static-post-client")
            self.assertEqual(post_form["client_secret"], "env-secret-value")
            self.assertNotIn("authorization", post_hdrs)

            # 3. client_secret_cmd with client_secret_basic skips DCR
            self._configure_discovery(
                as_srv,
                mcp_srv,
                registration_endpoint=f"{as_srv.base_url}/register",
                auth_methods=["client_secret_basic"],
            )
            cfg_basic = SlackMcpOAuthConfig(
                client_id="static-basic/id",
                client_secret_cmd=(sys.executable, "-c", "print('cmd-secret/val')"),
            )
            mgr_basic = McpOAuthManager(mcp_url, cfg_basic, store)
            rec_basic, _ = self._run_login_with_auto_callback(mgr_basic, as_srv)
            self.assertEqual(as_srv.state.register_requests, [])
            self.assertEqual(rec_basic.token_endpoint_auth_method, "client_secret_basic")
            basic_form, basic_hdrs = as_srv.state.token_requests[-1]
            self.assertNotIn("client_secret", basic_form)
            expected_creds = (
                f"{quote('static-basic/id', safe='')}:{quote('cmd-secret/val', safe='')}"
            )
            expected_b64 = base64.b64encode(expected_creds.encode("ascii")).decode("ascii")
            self.assertEqual(basic_hdrs.get("authorization"), f"Basic {expected_b64}")

    def test_dcr_403_405_and_missing_registration_endpoint_errors(self) -> None:
        with _MockHttpServer() as as_srv, _MockHttpServer() as mcp_srv:
            mcp_url = self._configure_discovery(
                as_srv,
                mcp_srv,
                registration_endpoint=f"{as_srv.base_url}/register",
            )
            discovery = discover_mcp_oauth(mcp_url)

            for status_code in (403, 405):
                as_srv.state.register_handler = lambda _b, sc=status_code: (
                    sc,
                    {"error": "forbidden"},
                )
                with self.assertRaises(McpOAuthError) as ctx:
                    register_oauth_client(
                        f"{as_srv.base_url}/register",
                        redirect_uri="http://127.0.0.1:9999/callback",
                        server_metadata=discovery.server,
                    )
                self.assertIn(f"HTTP {status_code}", str(ctx.exception))
                self.assertIn("client_id", str(ctx.exception))

            # Absent registration_endpoint and no configured client_id
            self._configure_discovery(as_srv, mcp_srv, registration_endpoint=None)
            mgr = McpOAuthManager(mcp_url, SlackMcpOAuthConfig(), InMemoryTokenStore())
            with self.assertRaises(McpOAuthError) as ctx_missing:
                mgr.login(open_browser=False)
            self.assertIn("registration_endpoint", str(ctx_missing.exception))
            self.assertIn("client_id", str(ctx_missing.exception))


class PkceAndCallbackTests(unittest.TestCase):
    def _setup_oauth_servers(
        self,
        as_srv: _MockHttpServer,
        mcp_srv: _MockHttpServer,
    ) -> str:
        mcp_url = f"{mcp_srv.base_url}/mcp"
        mcp_srv.state.post_routes["/mcp"] = (
            401,
            (
                {"error": "unauthorized"},
                {
                    "WWW-Authenticate": (
                        f'Bearer resource_metadata="{mcp_srv.base_url}'
                        '/.well-known/oauth-protected-resource"'
                    )
                },
            ),
        )
        mcp_srv.state.get_routes["/.well-known/oauth-protected-resource"] = (
            200,
            {"resource": mcp_url, "authorization_servers": [as_srv.base_url]},
        )
        as_srv.state.get_routes["/.well-known/oauth-authorization-server"] = (
            200,
            {
                "issuer": as_srv.base_url,
                "authorization_endpoint": f"{as_srv.base_url}/authorize",
                "token_endpoint": f"{as_srv.base_url}/token",
                "code_challenge_methods_supported": ["S256"],
            },
        )
        return mcp_url

    def test_end_to_end_pkce_s256_verification(self) -> None:
        with _MockHttpServer() as as_srv, _MockHttpServer() as mcp_srv:
            mcp_url = self._setup_oauth_servers(as_srv, mcp_srv)
            issued: dict[str, str] = {}

            def _token_handler(form: dict[str, str], _hdrs: dict[str, str]) -> tuple[int, Any]:
                challenge = issued.get(form.get("code", ""))
                verifier = form.get("code_verifier", "")
                if not challenge or _s256_challenge(verifier) != challenge:
                    return 400, {"error": "invalid_grant", "error_description": "pkce mismatch"}
                return 200, {
                    "access_token": "pkce-access-1",
                    "refresh_token": "pkce-refresh-1",
                    "expires_in": 3600,
                }

            as_srv.state.token_handler = _token_handler
            store = InMemoryTokenStore()
            mgr = McpOAuthManager(
                mcp_url,
                SlackMcpOAuthConfig(client_id="pkce-client"),
                store,
                clock=lambda: 1_700_000_000.0,
            )

            def _browser(auth_url: str) -> None:
                qs = {k: v[0] for k, v in parse_qs(urlsplit(auth_url).query).items()}
                self.assertEqual(qs["code_challenge_method"], "S256")
                issued["code-ok"] = qs["code_challenge"]

                def _cb() -> None:
                    url = f"{qs['redirect_uri']}?code=code-ok&state={qs['state']}"
                    with urllib.request.urlopen(url, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)

                threading.Thread(target=_cb, daemon=True).start()

            record = mgr.login(open_browser=False, url_callback=_browser)
            self.assertEqual(record.access_token, "pkce-access-1")
            verifier = as_srv.state.token_requests[0][0]["code_verifier"]
            self.assertEqual(_s256_challenge(verifier), issued["code-ok"])
            self.assertIsNotNone(store.load(mgr.account))

    def test_callback_state_mismatch_rejected(self) -> None:
        with _MockHttpServer() as as_srv, _MockHttpServer() as mcp_srv:
            mcp_url = self._setup_oauth_servers(as_srv, mcp_srv)
            as_srv.state.token_handler = lambda _f, _h: (200, {"access_token": "never"})
            store = InMemoryTokenStore()
            mgr = McpOAuthManager(mcp_url, SlackMcpOAuthConfig(client_id="c1"), store)

            cb_status: dict[str, int] = {}

            def _browser(auth_url: str) -> None:
                qs = {k: v[0] for k, v in parse_qs(urlsplit(auth_url).query).items()}

                def _cb() -> None:
                    url = f"{qs['redirect_uri']}?code=code-1&state=wrong-state"
                    try:
                        with urllib.request.urlopen(url, timeout=5) as resp:
                            cb_status["code"] = resp.status
                    except urllib.error.HTTPError as exc:
                        cb_status["code"] = exc.code
                        exc.close()

                threading.Thread(target=_cb, daemon=True).start()

            with self.assertRaises(McpOAuthError) as ctx:
                mgr.login(open_browser=False, url_callback=_browser)
            self.assertEqual(cb_status.get("code"), 400)
            self.assertIn("state mismatch", str(ctx.exception))
            self.assertEqual(as_srv.state.token_requests, [])
            self.assertIsNone(store.load(mgr.account))

    def test_callback_error_html_escaped_and_raises(self) -> None:
        with _MockHttpServer() as as_srv, _MockHttpServer() as mcp_srv:
            mcp_url = self._setup_oauth_servers(as_srv, mcp_srv)
            store = InMemoryTokenStore()
            mgr = McpOAuthManager(mcp_url, SlackMcpOAuthConfig(client_id="c1"), store)
            cb_result: dict[str, Any] = {}

            def _browser(auth_url: str) -> None:
                qs = {k: v[0] for k, v in parse_qs(urlsplit(auth_url).query).items()}

                def _cb() -> None:
                    desc = quote("<script>alert(1)</script>", safe="")
                    url = (
                        f"{qs['redirect_uri']}?error=access_denied"
                        f"&error_description={desc}&state={qs['state']}"
                    )
                    try:
                        urllib.request.urlopen(url, timeout=5)
                    except urllib.error.HTTPError as exc:
                        cb_result["status"] = exc.code
                        cb_result["body"] = exc.read().decode("utf-8")
                        exc.close()

                threading.Thread(target=_cb, daemon=True).start()

            with self.assertRaises(McpOAuthError) as ctx:
                mgr.login(open_browser=False, url_callback=_browser)
            self.assertIn("access_denied", str(ctx.exception))
            self.assertEqual(cb_result.get("status"), 400)
            body = cb_result.get("body", "")
            self.assertNotIn("<script>", body)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
            self.assertEqual(as_srv.state.token_requests, [])

    def test_callback_missing_code_returns_400_and_raises(self) -> None:
        with _MockHttpServer() as as_srv, _MockHttpServer() as mcp_srv:
            mcp_url = self._setup_oauth_servers(as_srv, mcp_srv)
            mgr = McpOAuthManager(
                mcp_url, SlackMcpOAuthConfig(client_id="c1"), InMemoryTokenStore()
            )
            cb_status: list[int] = []

            def _browser(auth_url: str) -> None:
                qs = {k: v[0] for k, v in parse_qs(urlsplit(auth_url).query).items()}

                def _cb() -> None:
                    url = f"{qs['redirect_uri']}?state={qs['state']}"
                    try:
                        urllib.request.urlopen(url, timeout=5)
                    except urllib.error.HTTPError as exc:
                        cb_status.append(exc.code)
                        exc.close()

                threading.Thread(target=_cb, daemon=True).start()

            with self.assertRaises(McpOAuthError) as ctx:
                mgr.login(open_browser=False, url_callback=_browser)
            self.assertIn("missing authorization code", str(ctx.exception))
            self.assertEqual(cb_status, [400])

    def test_callback_unrelated_path_returns_404_without_breaking_wait(self) -> None:
        with _MockHttpServer() as as_srv, _MockHttpServer() as mcp_srv:
            mcp_url = self._setup_oauth_servers(as_srv, mcp_srv)
            as_srv.state.token_handler = lambda _f, _h: (200, {"access_token": "tok-after-404"})
            mgr = McpOAuthManager(
                mcp_url, SlackMcpOAuthConfig(client_id="c1"), InMemoryTokenStore()
            )
            favicon_status: list[int] = []

            def _browser(auth_url: str) -> None:
                qs = {k: v[0] for k, v in parse_qs(urlsplit(auth_url).query).items()}
                redirect_parts = urlsplit(qs["redirect_uri"])
                favicon_url = f"{redirect_parts.scheme}://{redirect_parts.netloc}/favicon.ico"

                def _cb() -> None:
                    try:
                        urllib.request.urlopen(favicon_url, timeout=5)
                    except urllib.error.HTTPError as exc:
                        favicon_status.append(exc.code)
                        exc.close()
                    cb_url = f"{qs['redirect_uri']}?code=ok-code&state={qs['state']}"
                    with urllib.request.urlopen(cb_url, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)

                threading.Thread(target=_cb, daemon=True).start()

            record = mgr.login(open_browser=False, url_callback=_browser)
            self.assertEqual(favicon_status, [404])
            self.assertEqual(record.access_token, "tok-after-404")

    def test_callback_timeout_raises_and_closes_local_server(self) -> None:
        with _MockHttpServer() as as_srv, _MockHttpServer() as mcp_srv:
            mcp_url = self._setup_oauth_servers(as_srv, mcp_srv)
            mgr = McpOAuthManager(
                mcp_url, SlackMcpOAuthConfig(client_id="c1"), InMemoryTokenStore()
            )
            bound_addr: list[tuple[str, int]] = []

            def _capture_redirect(auth_url: str) -> None:
                qs = {k: v[0] for k, v in parse_qs(urlsplit(auth_url).query).items()}
                parts = urlsplit(qs["redirect_uri"])
                assert parts.hostname is not None and parts.port is not None
                bound_addr.append((parts.hostname, parts.port))

            with self.assertRaises(McpOAuthError) as ctx:
                mgr.login(
                    open_browser=False,
                    timeout_override=0.1,
                    url_callback=_capture_redirect,
                )
            self.assertIn("timed out", str(ctx.exception))
            self.assertEqual(len(bound_addr), 1)
            with self.assertRaises(OSError):
                socket.create_connection(bound_addr[0], timeout=1.0)


class TokenStoreTests(unittest.TestCase):
    def _sample_record(self) -> OAuthTokenRecord:
        return OAuthTokenRecord(
            mcp_url="https://mcp.example.com/mcp",
            access_token="acc-secret-123",
            refresh_token="ref-secret-456",
            client_id="cid-1",
            client_secret="cli-secret-789",
            token_endpoint="https://auth.example.com/token",
            token_endpoint_auth_method="client_secret_post",
            expires_at=1_700_003_600.0,
            scope="channels:read",
            issuer="https://auth.example.com",
            resource="https://mcp.example.com/mcp",
            obtained_at=1_700_000_000.0,
            updated_at=1_700_000_000.0,
        )

    def test_macos_keychain_store_save_uses_stdin_only_and_sanitizes_errors(self) -> None:
        calls: list[tuple[list[str], dict[str, Any]]] = []

        def _ok_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append((list(argv), dict(kwargs)))
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        record = self._sample_record()
        store = MacOSKeychainTokenStore(
            service="amy-inlets.mcp-oauth",
            security_bin="/usr/bin/security",
            runner=_ok_runner,
        )
        store.save("slack-amy-channel:abc123", record)

        self.assertEqual(len(calls), 1)
        argv, kwargs = calls[0]
        self.assertEqual(argv, ["/usr/bin/security", "-i"])
        joined_argv = " ".join(argv)
        for forbidden in (
            record.access_token,
            record.refresh_token or "",
            record.client_secret or "",
            "b64:",
            "add-generic-password",
        ):
            self.assertNotIn(forbidden, joined_argv)

        stdin_text = kwargs.get("input")
        self.assertIsInstance(stdin_text, str)
        assert isinstance(stdin_text, str)
        prefix = "add-generic-password -U -a slack-amy-channel:abc123 -s amy-inlets.mcp-oauth -w "
        self.assertTrue(stdin_text.startswith(prefix))
        self.assertTrue(stdin_text.endswith("\n"))
        encoded = stdin_text[len(prefix) :].rstrip("\n")
        self.assertTrue(encoded.startswith("b64:"))
        decoded_json = base64.urlsafe_b64decode(encoded[4:].encode("ascii")).decode("utf-8")
        self.assertEqual(json.loads(decoded_json), record.to_dict())

        # Failing save redacts secrets and encoded blob from stderr
        def _fail_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            _ = kwargs
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="",
                stderr=(
                    f"err {record.access_token} {record.refresh_token} "
                    f"{record.client_secret} {encoded}"
                ),
            )

        fail_store = MacOSKeychainTokenStore(runner=_fail_runner)
        with self.assertRaises(McpOAuthStoreError) as ctx:
            fail_store.save("acct-1", record)
        err_msg = str(ctx.exception)
        for secret_val in (
            record.access_token,
            record.refresh_token or "",
            record.client_secret or "",
            encoded,
        ):
            self.assertNotIn(secret_val, err_msg)
        self.assertIn("<redacted>", err_msg)

        # SubprocessError raised by runner also sanitizes secret/encoded args
        def _timeout_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(argv, 15, stderr=f"leaked {record.access_token}")

        timeout_store = MacOSKeychainTokenStore(runner=_timeout_runner)
        with self.assertRaises(McpOAuthStoreError) as ctx_to:
            timeout_store.save("acct-1", record)
        self.assertNotIn(record.access_token, str(ctx_to.exception))

    def test_macos_keychain_store_load_roundtrip_exit44_and_errors(self) -> None:
        record = self._sample_record()
        raw_json = json.dumps(record.to_dict(), separators=(",", ":"))
        b64_unpadded = "b64:" + base64.urlsafe_b64encode(raw_json.encode("utf-8")).decode(
            "ascii"
        ).rstrip("=")

        responses: list[subprocess.CompletedProcess[str]] = [
            subprocess.CompletedProcess([], 0, stdout=b64_unpadded + "\n", stderr=""),
            subprocess.CompletedProcess([], 0, stdout=raw_json + "\n", stderr=""),
            subprocess.CompletedProcess([], 44, stdout="", stderr="not found"),
            subprocess.CompletedProcess([], 36, stdout="", stderr="keychain locked"),
            subprocess.CompletedProcess([], 0, stdout="not-json", stderr=""),
        ]
        seen_argvs: list[list[str]] = []

        def _runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.assertIsNone(kwargs.get("input"))
            seen_argvs.append(list(argv))
            return responses.pop(0)

        store = MacOSKeychainTokenStore(service="amy.svc", runner=_runner)
        self.assertEqual(store.load("acct-1"), record)
        self.assertEqual(store.load("acct-1"), record)
        self.assertIsNone(store.load("acct-1"))
        with self.assertRaises(McpOAuthStoreError) as ctx_err:
            store.load("acct-1")
        self.assertIn("exit 36", str(ctx_err.exception))
        with self.assertRaises(McpOAuthStoreError):
            store.load("acct-1")

        self.assertEqual(
            seen_argvs[0],
            ["/usr/bin/security", "find-generic-password", "-s", "amy.svc", "-a", "acct-1", "-w"],
        )

    def test_macos_keychain_store_delete_and_identifier_validation(self) -> None:
        results = [
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            subprocess.CompletedProcess([], 44, stdout="", stderr=""),
            subprocess.CompletedProcess([], 2, stdout="", stderr="denied"),
        ]
        seen_argvs: list[list[str]] = []

        def _runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen_argvs.append(list(argv))
            return results.pop(0)

        store = MacOSKeychainTokenStore(service="amy-inlets.mcp-oauth", runner=_runner)
        self.assertTrue(store.delete("amy-acct:1"))
        self.assertFalse(store.delete("amy-acct:1"))
        with self.assertRaises(McpOAuthStoreError) as ctx:
            store.delete("amy-acct:1")
        self.assertIn("exit 2", str(ctx.exception))
        self.assertEqual(
            seen_argvs[0],
            [
                "/usr/bin/security",
                "delete-generic-password",
                "-s",
                "amy-inlets.mcp-oauth",
                "-a",
                "amy-acct:1",
            ],
        )

        for bad_service in ("", "bad space", "bad/slash", "bad$var", "bad\nline"):
            with self.assertRaises(McpOAuthStoreError):
                MacOSKeychainTokenStore(service=bad_service, runner=_runner)

        record = self._sample_record()
        for bad_acct in ("", "bad space", "../escape", "bad\nline"):
            with self.assertRaises(McpOAuthStoreError):
                store.load(bad_acct)
            with self.assertRaises(McpOAuthStoreError):
                store.save(bad_acct, record)
            with self.assertRaises(McpOAuthStoreError):
                store.delete(bad_acct)

    def test_file_token_store_permissions_roundtrip_and_isolation(self) -> None:
        rec_amy = self._sample_record()
        rec_other = OAuthTokenRecord(
            mcp_url="https://other.example.com/mcp",
            access_token="other-access",
            refresh_token="other-refresh",
        )
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "secrets"
            token_path = base / "mcp-oauth-tokens.json"
            unrelated_path = base / "unrelated.json"
            base.mkdir(mode=0o755)
            unrelated_path.write_text('{"keep": true}\n', encoding="utf-8")

            store = FileTokenStore(token_path)
            self.assertFalse(store.delete("amy-account"))

            store.save("amy-account", rec_amy)
            store.save("other-account", rec_other)

            self.assertEqual(stat.S_IMODE(token_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(base.stat().st_mode), 0o700)
            self.assertEqual(store.load("amy-account"), rec_amy)
            self.assertEqual(store.load("other-account"), rec_other)

            self.assertTrue(store.delete("amy-account"))
            self.assertIsNone(store.load("amy-account"))
            self.assertEqual(store.load("other-account"), rec_other)
            self.assertFalse(store.delete("amy-account"))
            self.assertEqual(unrelated_path.read_text(encoding="utf-8"), '{"keep": true}\n')

    def test_build_oauth_token_store_platform_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            cfg_auto = SlackMcpOAuthConfig(token_store="auto", keychain_service="svc.test")
            store_mac = build_oauth_token_store(cfg_auto, state_dir=state_dir, platform="darwin")
            self.assertIsInstance(store_mac, MacOSKeychainTokenStore)
            assert isinstance(store_mac, MacOSKeychainTokenStore)
            self.assertEqual(store_mac.service, "svc.test")

            store_linux = build_oauth_token_store(cfg_auto, state_dir=state_dir, platform="linux")
            self.assertIsInstance(store_linux, FileTokenStore)
            assert isinstance(store_linux, FileTokenStore)
            self.assertEqual(store_linux.path, state_dir / "mcp-oauth-tokens.json")

            cfg_kc = SlackMcpOAuthConfig(token_store="keychain")
            store_default = build_oauth_token_store(cfg_kc, state_dir=state_dir, platform="darwin")
            self.assertIsInstance(store_default, MacOSKeychainTokenStore)
            assert isinstance(store_default, MacOSKeychainTokenStore)
            self.assertEqual(store_default.service, "databeets.inlets")
            self.assertEqual(store_default.fallback_services, ("amy-inlets.mcp-oauth",))
            self.assertEqual(store_mac.fallback_services, ())
            with self.assertRaises(McpOAuthStoreError):
                build_oauth_token_store(cfg_kc, state_dir=state_dir, platform="linux")

    def test_macos_keychain_store_default_service_and_legacy_fallback(self) -> None:
        record = self._sample_record()
        raw_json = json.dumps(record.to_dict(), separators=(",", ":"))
        b64_val = "b64:" + base64.urlsafe_b64encode(raw_json.encode("utf-8")).decode("ascii")

        # 1. Default service is databeets.inlets; load falls back on exit 44 to legacy service
        calls: list[tuple[list[str], str | None]] = []

        def _fallback_load_runner(
            argv: list[str], **kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            calls.append((list(argv), kwargs.get("input")))
            service_idx = argv.index("-s") + 1
            svc = argv[service_idx]
            if svc == "databeets.inlets":
                return subprocess.CompletedProcess(argv, 44, stdout="", stderr="not found")
            if svc == "amy-inlets.mcp-oauth":
                return subprocess.CompletedProcess(argv, 0, stdout=b64_val + "\n", stderr="")
            raise AssertionError(f"unexpected service {svc}")

        store = MacOSKeychainTokenStore(
            fallback_services=("amy-inlets.mcp-oauth",),
            runner=_fallback_load_runner,
        )
        self.assertEqual(store.service, "databeets.inlets")
        self.assertEqual(store.load("acct-1"), record)
        self.assertEqual(len(calls), 2)
        self.assertIn("databeets.inlets", calls[0][0])
        self.assertIn("amy-inlets.mcp-oauth", calls[1][0])

        # 2. Primary hit returns immediately without touching fallback
        primary_calls: list[list[str]] = []

        def _primary_load_runner(
            argv: list[str], **_kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            primary_calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout=b64_val + "\n", stderr="")

        store_primary = MacOSKeychainTokenStore(
            fallback_services=("amy-inlets.mcp-oauth",),
            runner=_primary_load_runner,
        )
        self.assertEqual(store_primary.load("acct-1"), record)
        self.assertEqual(len(primary_calls), 1)
        self.assertIn("databeets.inlets", primary_calls[0])

        # 3. save() always writes only to primary service
        save_calls: list[tuple[list[str], str | None]] = []

        def _save_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            save_calls.append((list(argv), kwargs.get("input")))
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        store_save = MacOSKeychainTokenStore(
            fallback_services=("amy-inlets.mcp-oauth",),
            runner=_save_runner,
        )
        store_save.save("acct-1", record)
        self.assertEqual(len(save_calls), 1)
        self.assertIn(" -s databeets.inlets -w ", save_calls[0][1] or "")

        # 4. delete() deletes from primary AND fallback; returns True if deleted from any
        delete_calls: list[list[str]] = []

        def _delete_legacy_only(
            argv: list[str], **_kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            delete_calls.append(list(argv))
            svc = argv[argv.index("-s") + 1]
            rc = 0 if svc == "amy-inlets.mcp-oauth" else 44
            return subprocess.CompletedProcess(argv, rc, stdout="", stderr="")

        store_del = MacOSKeychainTokenStore(
            fallback_services=("amy-inlets.mcp-oauth",),
            runner=_delete_legacy_only,
        )
        self.assertTrue(store_del.delete("acct-1"))
        self.assertEqual(len(delete_calls), 2)
        self.assertIn("databeets.inlets", delete_calls[0])
        self.assertIn("amy-inlets.mcp-oauth", delete_calls[1])

        def _delete_none(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 44, stdout="", stderr="")

        store_del_none = MacOSKeychainTokenStore(
            fallback_services=("amy-inlets.mcp-oauth",),
            runner=_delete_none,
        )
        self.assertFalse(store_del_none.delete("acct-1"))


class RefreshConcurrencyAndRetryTests(unittest.TestCase):
    def test_proactive_refresh_within_skew_and_token_rotation(self) -> None:
        with _MockHttpServer() as as_srv:
            now = [1_700_000_000.0]
            responses: list[dict[str, Any]] = [
                {
                    "access_token": "acc-rotated-2",
                    "refresh_token": "ref-rotated-2",
                    "expires_in": 300,
                },
                {
                    "access_token": "acc-preserved-3",
                    # Omitted refresh_token must keep ref-rotated-2
                    "expires_in": 300,
                },
            ]

            def _tok(form: dict[str, str], _hdrs: dict[str, str]) -> tuple[int, Any]:
                _ = form
                return 200, responses.pop(0)

            as_srv.state.token_handler = _tok
            store = InMemoryTokenStore()
            mgr = McpOAuthManager(
                "https://mcp.example.com/mcp",
                SlackMcpOAuthConfig(),
                store,
                clock=lambda: now[0],
            )
            store.save(
                mgr.account,
                OAuthTokenRecord(
                    mcp_url=mgr.mcp_url,
                    access_token="acc-1",
                    refresh_token="ref-1",
                    token_endpoint=f"{as_srv.base_url}/token",
                    client_id="cid-1",
                    expires_at=1_700_000_120.0,
                ),
            )

            # Outside 60s skew -> reuses stored token with 0 HTTP calls.
            self.assertEqual(mgr.get_access_token(require_login=True), "acc-1")
            self.assertEqual(len(as_srv.state.token_requests), 0)

            # Inside 60s skew -> proactively refreshes and rotates refresh_token.
            now[0] = 1_700_000_065.0
            self.assertEqual(mgr.get_access_token(require_login=True), "acc-rotated-2")
            self.assertEqual(len(as_srv.state.token_requests), 1)
            self.assertEqual(as_srv.state.token_requests[0][0]["refresh_token"], "ref-1")
            saved2 = store.load(mgr.account)
            assert saved2 is not None
            self.assertEqual(saved2.refresh_token, "ref-rotated-2")

            # Advance again -> refreshes with ref-rotated-2; omitted refresh_token is preserved.
            now[0] += 250.0
            self.assertEqual(mgr.get_access_token(require_login=True), "acc-preserved-3")
            self.assertEqual(as_srv.state.token_requests[1][0]["refresh_token"], "ref-rotated-2")
            saved3 = store.load(mgr.account)
            assert saved3 is not None
            self.assertEqual(saved3.refresh_token, "ref-rotated-2")

            # expires_at=None never triggers refresh; expired token without refresh_token fails.
            store.save(
                mgr.account,
                OAuthTokenRecord(mcp_url=mgr.mcp_url, access_token="acc-no-exp", expires_at=None),
            )
            self.assertEqual(mgr.get_access_token(require_login=True), "acc-no-exp")
            self.assertEqual(len(as_srv.state.token_requests), 2)

            store.save(
                mgr.account,
                OAuthTokenRecord(
                    mcp_url=mgr.mcp_url,
                    access_token="acc-expired-no-ref",
                    expires_at=now[0] - 10.0,
                    refresh_token=None,
                ),
            )
            with self.assertRaises(McpOAuthLoginRequiredError):
                mgr.get_access_token(require_login=True)

    def test_concurrent_refresh_after_unauthorized_avoids_double_refresh(self) -> None:
        with _MockHttpServer() as as_srv:
            refresh_started = threading.Event()
            allow_finish = threading.Event()

            def _tok(_form: dict[str, str], _hdrs: dict[str, str]) -> tuple[int, Any]:
                refresh_started.set()
                allow_finish.wait(timeout=5.0)
                return 200, {
                    "access_token": "fresh-tok-2",
                    "refresh_token": "fresh-ref-2",
                    "expires_in": 3600,
                }

            as_srv.state.token_handler = _tok
            store = InMemoryTokenStore()
            mgr = McpOAuthManager(
                "https://mcp.example.com/mcp",
                SlackMcpOAuthConfig(),
                store,
                clock=lambda: 1_700_000_000.0,
            )
            store.save(
                mgr.account,
                OAuthTokenRecord(
                    mcp_url=mgr.mcp_url,
                    access_token="stale-tok-1",
                    refresh_token="ref-1",
                    token_endpoint=f"{as_srv.base_url}/token",
                    client_id="cid-1",
                    expires_at=1_700_003_600.0,
                ),
            )

            results: list[str] = []
            res_lock = threading.Lock()
            waiting_started = threading.Event()

            def _first() -> None:
                tok = mgr.refresh_after_unauthorized("stale-tok-1")
                with res_lock:
                    results.append(tok)

            def _follower() -> None:
                waiting_started.set()
                tok = mgr.refresh_after_unauthorized("stale-tok-1")
                with res_lock:
                    results.append(tok)

            t1 = threading.Thread(target=_first, daemon=True)
            t1.start()
            self.assertTrue(refresh_started.wait(timeout=5.0))

            followers = [threading.Thread(target=_follower, daemon=True) for _ in range(3)]
            for t in followers:
                t.start()
            self.assertTrue(waiting_started.wait(timeout=5.0))
            allow_finish.set()

            t1.join(timeout=5.0)
            for t in followers:
                t.join(timeout=5.0)

            self.assertEqual(results, ["fresh-tok-2"] * 4)
            self.assertEqual(len(as_srv.state.token_requests), 1)

    def test_slack_mcp_backend_real_oauth_single_401_retry_and_stop(self) -> None:
        mcp_state = _MockMcpState()
        mcp_state.expected_token = "tok-fresh-2"
        mcp_state.echo_auth_in_error = True
        mcp_state.history = [{"ts": "1700000001.000100", "user": "U1", "text": "hello"}]

        with _MockHttpServer() as as_srv, _MockMcpServer(mcp_state) as mcp_srv:
            as_srv.state.token_handler = lambda _f, _h: (
                200,
                {"access_token": "tok-fresh-2", "refresh_token": "ref-2", "expires_in": 3600},
            )
            store = InMemoryTokenStore()
            mgr = McpOAuthManager(
                mcp_srv.mcp_url,
                SlackMcpOAuthConfig(),
                store,
                clock=lambda: 1_700_000_000.0,
            )
            store.save(
                mgr.account,
                OAuthTokenRecord(
                    mcp_url=mgr.mcp_url,
                    access_token="tok-stale-1",
                    refresh_token="ref-1",
                    token_endpoint=f"{as_srv.base_url}/token",
                    client_id="cid-1",
                    expires_at=1_700_003_600.0,
                ),
            )
            backend = SlackMcpBackend(
                mcp_srv.mcp_url,
                allowed_channel_id="C_AMY",
                auth_provider=mgr,
                require_oauth=True,
            )

            msgs = backend.get_channel_history("C_AMY")
            self.assertEqual(len(msgs), 1)
            self.assertEqual(len(as_srv.state.token_requests), 1)
            self.assertEqual(
                mcp_state.post_auth_headers,
                [
                    "Bearer tok-stale-1",
                    "Bearer tok-fresh-2",
                    "Bearer tok-fresh-2",
                    "Bearer tok-fresh-2",
                ],
            )

            # Scenario 2: Retry also gets 401 -> stops after 1 retry (2 requests total), sanitized.
            mcp_state.post_auth_headers.clear()
            as_srv.state.token_requests.clear()
            mcp_state.expected_token = "tok-server-never-matches"
            as_srv.state.token_handler = lambda _f, _h: (
                200,
                {"access_token": "tok-bad-b", "refresh_token": "ref-bad-b", "expires_in": 3600},
            )
            store.save(
                mgr.account,
                OAuthTokenRecord(
                    mcp_url=mgr.mcp_url,
                    access_token="tok-bad-a",
                    refresh_token="ref-bad-a",
                    client_secret="cli-bad-a",
                    token_endpoint=f"{as_srv.base_url}/token",
                    client_id="cid-1",
                    expires_at=1_700_003_600.0,
                ),
            )
            backend2 = SlackMcpBackend(
                mcp_srv.mcp_url,
                allowed_channel_id="C_AMY",
                auth_provider=mgr,
                require_oauth=True,
            )
            with self.assertRaises(SlackBackendError) as ctx:
                backend2.get_channel_history("C_AMY")
            self.assertEqual(mcp_state.post_auth_headers, ["Bearer tok-bad-a", "Bearer tok-bad-b"])
            self.assertEqual(len(as_srv.state.token_requests), 1)
            err_msg = str(ctx.exception)
            for secret_val in ("tok-bad-a", "tok-bad-b", "ref-bad-a", "cli-bad-a"):
                self.assertNotIn(secret_val, err_msg)
            self.assertIn("<redacted>", err_msg)

    def test_refresh_invalid_grant_raises_login_required_without_leaking_secrets(self) -> None:
        with _MockHttpServer() as as_srv:
            acc = "acc-leak-check"
            ref = "ref-leak-check"
            cli_sec = "cli-sec-leak-check"
            as_srv.state.token_handler = lambda _f, _h: (
                400,
                {
                    "error": "invalid_grant",
                    "error_description": f"expired ref={ref} acc={acc} sec={cli_sec}",
                },
            )
            store = InMemoryTokenStore()
            mgr = McpOAuthManager(
                "https://mcp.example.com/mcp",
                SlackMcpOAuthConfig(),
                store,
                clock=lambda: 1_700_000_000.0,
            )
            store.save(
                mgr.account,
                OAuthTokenRecord(
                    mcp_url=mgr.mcp_url,
                    access_token=acc,
                    refresh_token=ref,
                    client_secret=cli_sec,
                    token_endpoint=f"{as_srv.base_url}/token",
                    client_id="cid-1",
                    expires_at=1_700_000_010.0,
                ),
            )
            with self.assertRaises(McpOAuthLoginRequiredError) as ctx:
                mgr.get_access_token(require_login=True)
            err_msg = str(ctx.exception)
            self.assertIn("invalid_grant", err_msg)
            self.assertIn("<redacted>", err_msg)
            for secret_val in (acc, ref, cli_sec):
                self.assertNotIn(secret_val, err_msg)


class CredentialLeakageTests(unittest.TestCase):
    def test_zero_credential_leakage_across_repr_status_errors_and_logs(self) -> None:
        access_tok = "tok_access/secret+1"
        refresh_tok = "tok_refresh/secret+2"
        client_sec = "cli_secret/val+3"
        auth_code = "code_secret/val+4"
        captured_verifiers: list[str] = []

        mcp_state = _MockMcpState()
        mcp_state.expected_token = access_tok
        mcp_state.echo_auth_in_error = True

        log_handler = _ListLogHandler()
        pkg_logger = logging.getLogger("amy_inlets")
        prev_level = pkg_logger.level
        pkg_logger.setLevel(logging.DEBUG)
        pkg_logger.addHandler(log_handler)

        try:
            with _MockHttpServer() as as_srv, _MockMcpServer(mcp_state) as mcp_srv:
                mcp_srv_url = mcp_srv.mcp_url
                as_srv.state.get_routes["/.well-known/oauth-authorization-server"] = (
                    200,
                    {
                        "issuer": as_srv.base_url,
                        "authorization_endpoint": f"{as_srv.base_url}/authorize",
                        "token_endpoint": f"{as_srv.base_url}/token",
                        "code_challenge_methods_supported": ["S256"],
                        "token_endpoint_auth_methods_supported": ["client_secret_post"],
                    },
                )
                # Host PRM on as_srv via WWW-Authenticate, and fall back directly if needed.
                mcp_state.www_authenticate = (
                    f'Bearer resource_metadata="{as_srv.base_url}/.well-known/prm"'
                )
                as_srv.state.get_routes["/.well-known/prm"] = (
                    200,
                    {"resource": mcp_srv_url, "authorization_servers": [as_srv.base_url]},
                )

                # Wait: _MockMcpServer handles POST /slack/mcp -> 401 with WWW-Authenticate.
                def _token_ok(form: dict[str, str], _hdrs: dict[str, str]) -> tuple[int, Any]:
                    if "code_verifier" in form:
                        captured_verifiers.append(form["code_verifier"])
                    return 200, {
                        "access_token": access_tok,
                        "refresh_token": refresh_tok,
                        "expires_in": 3600,
                    }

                as_srv.state.token_handler = _token_ok
                store = InMemoryTokenStore()
                cfg = SlackMcpOAuthConfig(
                    client_id="cid-audit",
                    client_secret_env="TEST_AUDIT_CLIENT_SECRET",
                )
                mgr = McpOAuthManager(
                    mcp_srv_url,
                    cfg,
                    store,
                    clock=lambda: 1_700_000_000.0,
                )

                def _browser_cb(auth_url: str) -> None:
                    qs = {k: v[0] for k, v in parse_qs(urlsplit(auth_url).query).items()}

                    def _send() -> None:
                        cb = (
                            f"{qs['redirect_uri']}?code={quote(auth_code, safe='')}"
                            f"&state={qs['state']}"
                        )
                        with urllib.request.urlopen(cb, timeout=5) as resp:
                            self.assertEqual(resp.status, 200)

                    threading.Thread(target=_send, daemon=True).start()

                with patch.dict(os.environ, {"TEST_AUDIT_CLIENT_SECRET": client_sec}):
                    record = mgr.login(
                        open_browser=True,
                        browser_opener=lambda _u: (_ for _ in ()).throw(RuntimeError("no browser")),
                        url_callback=_browser_cb,
                    )
                    backend = SlackMcpBackend(
                        mcp_srv_url,
                        allowed_channel_id="C_AMY",
                        auth_provider=mgr,
                        require_oauth=True,
                    )

                    surfaces: list[str] = [
                        repr(record),
                        repr(mgr),
                        repr(backend),
                        json.dumps(mgr.status()),
                    ]

                    # Echo secrets (raw & URL-encoded) in HTTP 400 token error body
                    def _token_echo_err(
                        form: dict[str, str], _hdrs: dict[str, str]
                    ) -> tuple[int, Any]:
                        if "code_verifier" in form:
                            captured_verifiers.append(form["code_verifier"])
                        grant_type = form.get("grant_type")
                        if grant_type == "authorization_code":
                            v = form.get("code_verifier", "")
                            c = form.get("code", "")
                            desc = (
                                f"s={client_sec} c={c} v={v} "
                                f"es={quote(client_sec, safe='')} "
                                f"ec={quote(c, safe='')} ev={quote(v, safe='')}"
                            )
                        else:
                            r = form.get("refresh_token", "")
                            desc = (
                                f"a={access_tok} r={r} s={client_sec} "
                                f"ea={quote(access_tok, safe='')} "
                                f"er={quote(r, safe='')} es={quote(client_sec, safe='')}"
                            )
                        return 400, {"error": "invalid_grant", "error_description": desc}

                    as_srv.state.token_handler = _token_echo_err
                    with self.assertRaises(McpOAuthError) as ctx_tok_err:
                        mgr.login(open_browser=False, url_callback=_browser_cb)
                    surfaces.append(str(ctx_tok_err.exception))

                    # Also echo secrets on MCP 401 + refresh failure
                    mcp_state.expected_token = "other-tok"
                    with self.assertRaises(SlackBackendError) as ctx_mcp_err:
                        backend.get_channel_history("C_AMY")
                    surfaces.append(str(ctx_mcp_err.exception))

                surfaces.extend(log_handler.messages)
                self.assertEqual(len(captured_verifiers), 2)
                all_secrets = [
                    access_tok,
                    refresh_tok,
                    client_sec,
                    auth_code,
                    *captured_verifiers,
                ]
                combined = "\n".join(surfaces)
                for sec in all_secrets:
                    self.assertNotIn(sec, combined)
                    self.assertNotIn(quote(sec, safe=""), combined)
        finally:
            pkg_logger.removeHandler(log_handler)
            pkg_logger.setLevel(prev_level)


if __name__ == "__main__":
    unittest.main()
