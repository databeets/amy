"""Lightweight in-process Fake Kaban HTTP Server for integration tests."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit


class FakeKabanState:
    """In-memory Kaban server state supporting v0.1.0 strict or Wave 3 permissive schemas."""

    def __init__(
        self,
        *,
        boards: dict[str, str] | None = None,
        strict_v1: bool = False,
        expected_token: str | None = None,
        refused_refs: dict[str, tuple[int, str]] | None = None,
    ) -> None:
        self.lock = threading.Lock()
        self.boards: dict[str, str] = boards or {
            "amy": "inbox",
            "reviews": "inbox",
            "writing": "ideas",
            "incidents": "active",
            "projects": "planned",
        }
        self.cards: dict[str, dict[str, dict[str, Any]]] = {b: {} for b in self.boards}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.seq = 0
        self.strict_v1 = strict_v1
        self.expected_token = expected_token
        self.refused_refs: dict[str, tuple[int, str]] = dict(refused_refs or {})

    def next_card_id(self) -> str:
        self.seq += 1
        return f"task-{self.seq:04d}"


class FakeKabanServer:
    """Context-managed ThreadingHTTPServer exposing Kaban REST API endpoints."""

    def __init__(self, state: FakeKabanState | None = None) -> None:
        self.state = state or FakeKabanState()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self._server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> FakeKabanServer:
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

            def _read_json(self) -> dict[str, Any] | None:
                length = int(self.headers.get("Content-Length") or "0")
                if length == 0:
                    return {}
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else None

            def _check_auth(self) -> bool:
                if state.expected_token is None:
                    return True
                auth = self.headers.get("Authorization") or ""
                if auth != f"Bearer {state.expected_token}":
                    self._send(401, {"error": "unauthorized"})
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                parts = [p for p in parsed.path.split("/") if p]
                with state.lock:
                    state.requests.append(("GET", self.path, None))
                    if parts == ["api", "v1", "boards"]:
                        self._send(
                            200,
                            {
                                "boards": [
                                    {"key": k, "name": k.title(), "created": "2026-12-01T00:00:00Z"}
                                    for k in sorted(state.boards)
                                ]
                            },
                        )
                        return
                    if parts == ["api", "v1", "overview"]:
                        self._send(
                            200,
                            {
                                "at": "2026-12-01T12:00:00Z",
                                "last_event": None,
                                "groups": [],
                            },
                        )
                        return
                    if (
                        len(parts) == 5
                        and parts[:3] == ["api", "v1", "boards"]
                        and parts[4] == "cards"
                    ):
                        board = parts[3]
                        if board not in state.boards:
                            self._send(404, {"error": f"board {board} not found"})
                            return
                        qs = parse_qs(parsed.query)
                        lane = qs.get("lane", [None])[0]
                        cards = list(state.cards[board].values())
                        if lane is not None:
                            cards = [c for c in cards if c["lane"] == lane]
                        self._send(200, {"cards": cards})
                        return
                    if (
                        len(parts) == 6
                        and parts[:3] == ["api", "v1", "boards"]
                        and parts[4] == "cards"
                    ):
                        board, cid = parts[3], parts[5]
                        card = state.cards.get(board, {}).get(cid)
                        if card is None:
                            self._send(404, {"error": "not found"})
                            return
                        self._send(200, card)
                        return
                self._send(404, {"error": "unknown endpoint"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urlsplit(self.path)
                parts = [p for p in parsed.path.split("/") if p]
                raw_body = self._read_json()
                if raw_body is None:
                    self._send(400, {"error": "invalid json"})
                    return
                body: dict[str, Any] = raw_body
                with state.lock:
                    state.requests.append(("POST", self.path, body))
                    # POST /api/v1/boards/<board>/cards
                    if (
                        len(parts) == 5
                        and parts[:3] == ["api", "v1", "boards"]
                        and parts[4] == "cards"
                    ):
                        board = parts[3]
                        if board not in state.boards:
                            self._send(404, {"error": f"board {board} not found"})
                            return
                        ext_ref = body.get("external_ref")
                        if isinstance(ext_ref, str) and ext_ref in state.refused_refs:
                            status, err_msg = state.refused_refs[ext_ref]
                            self._send(status, {"error": err_msg})
                            return
                        if state.strict_v1:
                            for extra in ("start_date", "due_date", "parent_id"):
                                if extra in body:
                                    self._send(
                                        400, {"error": f"Extra inputs are not permitted: {extra}"}
                                    )
                                    return
                            ctype = body.get("type")
                            if (
                                ctype is not None
                                and ctype not in ("change", "note")
                                and not str(ctype).startswith("duty:")
                            ):
                                self._send(
                                    400, {"error": "type must be change, note or duty:<name>"}
                                )
                                return

                        cid = state.next_card_id()
                        card = {
                            "id": cid,
                            "board": board,
                            "title": body["title"],
                            "lane": state.boards[board],
                            "actor": body.get("actor"),
                            "body": body.get("body", ""),
                            "type": body.get("type"),
                            "goal": body.get("goal"),
                            "impact": body.get("impact"),
                            "urgency": body.get("urgency"),
                            "source": body.get("source"),
                            "repo": body.get("repo"),
                            "change": body.get("change"),
                            "depends_on": body.get("depends_on", []),
                            "ai_budget_usd": body.get("ai_budget_usd"),
                            "external_ref": body.get("external_ref"),
                            "start_date": body.get("start_date"),
                            "due_date": body.get("due_date"),
                            "parent_id": body.get("parent_id"),
                            "revision": 1,
                            "lane_revision": 1,
                            "previous_lane": None,
                            "created": "2026-12-01T12:00:00Z",
                            "updated": "2026-12-01T12:00:00Z",
                        }
                        state.cards[board][cid] = card
                        self._send(201, card)
                        return

                    # POST /api/v1/boards/<board>/cards/<id>/move
                    if (
                        len(parts) == 7
                        and parts[:3] == ["api", "v1", "boards"]
                        and parts[4] == "cards"
                        and parts[6] == "move"
                    ):
                        board, cid = parts[3], parts[5]
                        target_card = state.cards.get(board, {}).get(cid)
                        if target_card is None:
                            self._send(404, {"error": "not found"})
                            return
                        target_card["previous_lane"] = target_card["lane"]
                        target_card["lane"] = body["lane"]
                        target_card["revision"] += 1
                        target_card["lane_revision"] = target_card["revision"]
                        self._send(200, target_card)
                        return

                    # POST /api/v1/boards/<board>/cards/<id>/comments
                    if (
                        len(parts) == 7
                        and parts[:3] == ["api", "v1", "boards"]
                        and parts[4] == "cards"
                        and parts[6] == "comments"
                    ):
                        board, cid = parts[3], parts[5]
                        if cid not in state.cards.get(board, {}):
                            self._send(404, {"error": "not found"})
                            return
                        existing = state.comments.setdefault(cid, [])
                        comment = {
                            "id": f"c{len(existing) + 1}",
                            "kind": body.get("kind", "comment"),
                            "answers": body.get("answers"),
                            "author": body.get("actor", "owner"),
                            "created": "2026-12-01T12:00:00Z",
                            "text": body["text"],
                        }
                        existing.append(comment)
                        self._send(201, comment)
                        return

                self._send(404, {"error": "unknown endpoint"})

        return Handler
