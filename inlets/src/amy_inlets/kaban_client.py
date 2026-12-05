"""Thin stdlib HTTP API client for Kaban (`http.client`, zero external deps)."""

from __future__ import annotations

import http.client
import json
import re
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_WAVE3_OPTIONAL_FIELDS = ("start_date", "due_date", "parent_id")


class KabanError(Exception):
    """Base error for Kaban HTTP API failures."""


class KabanUnreachableError(KabanError):
    """Raised when the Kaban server cannot be reached or returns invalid HTTP/JSON."""


class KabanRefusedError(KabanError):
    """Raised when the Kaban server rejects a request with a 4xx status."""

    def __init__(self, status: int, message: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.payload = payload or {}


class KabanNotFoundError(KabanRefusedError):
    """Raised when the requested Kaban board or card returns HTTP 404."""


def _seg(value: str) -> str:
    return quote(value, safe="")


class KabanClient:
    """Thin Kaban HTTP API client supporting cards, moves, comments, and overview."""

    def __init__(
        self,
        base_url: str,
        *,
        actor: str | None = "owner",
        token: str | None = None,
        timeout: float = 10.0,
        fallback_compat: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.actor = actor
        self._token = token
        self.timeout = timeout
        self.fallback_compat = fallback_compat

    def __repr__(self) -> str:
        return f"KabanClient({self.base_url!r}, actor={self.actor!r})"

    def list_boards(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/api/v1/boards")
        boards = data.get("boards")
        if not isinstance(boards, list):
            raise KabanUnreachableError("Kaban /api/v1/boards returned unexpected payload")
        return [b for b in boards if isinstance(b, dict)]

    def list_cards(self, board: str, lane: str | None = None) -> list[dict[str, Any]]:
        path = f"/api/v1/boards/{_seg(board)}/cards"
        if lane is not None:
            path += "?" + urlencode({"lane": lane})
        data = self._request("GET", path)
        cards = data.get("cards")
        if not isinstance(cards, list):
            raise KabanUnreachableError(f"Kaban {path} returned unexpected payload")
        return [c for c in cards if isinstance(c, dict)]

    def get_card(self, board: str, card_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/boards/{_seg(board)}/cards/{_seg(card_id)}")

    def create_card(
        self,
        board: str,
        title: str,
        *,
        body: str = "",
        lane: str | None = None,
        type: str | None = None,
        goal: str | None = None,
        impact: int | None = None,
        urgency: int | None = None,
        source: str | None = None,
        repo: str | None = None,
        change: str | None = None,
        depends_on: Sequence[str] | None = None,
        ai_budget_usd: float | None = None,
        external_ref: str | None = None,
        start_date: str | None = None,
        due_date: str | None = None,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a card on `board` and optionally move it to `lane`."""
        payload: dict[str, Any] = {"title": title}
        if self.actor is not None:
            payload["actor"] = self.actor
        if body:
            payload["body"] = body
        optional_fields: dict[str, Any] = {
            "type": type,
            "goal": goal,
            "impact": impact,
            "urgency": urgency,
            "source": source,
            "repo": repo,
            "change": change,
            "ai_budget_usd": ai_budget_usd,
            "external_ref": external_ref,
            "start_date": start_date,
            "due_date": due_date,
            "parent_id": parent_id,
        }
        for key, value in optional_fields.items():
            if value is not None:
                payload[key] = value
        if depends_on:
            payload["depends_on"] = list(depends_on)

        path = f"/api/v1/boards/{_seg(board)}/cards"
        current_payload = payload
        for _ in range(3):
            try:
                card = self._request("POST", path, current_payload, auth=True)
                break
            except KabanRefusedError as exc:
                if not self.fallback_compat or exc.status != 400:
                    raise
                compat_payload = self._compat_create_payload(current_payload, exc.message)
                if compat_payload is None:
                    raise
                current_payload = compat_payload
        else:  # pragma: no cover
            card = self._request("POST", path, current_payload, auth=True)

        if lane and card.get("lane") != lane:
            moved = self.move_card(
                board,
                str(card["id"]),
                lane,
                revision=card.get("revision") if isinstance(card.get("revision"), int) else None,
            )
            if "body" not in moved and "body" in card:
                moved["body"] = card["body"]
            return moved
        return card

    def move_card(
        self,
        board: str,
        card_id: str,
        lane: str,
        *,
        revision: int | None = None,
        lane_revision: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"lane": lane}
        if self.actor is not None:
            payload["actor"] = self.actor
        if revision is not None:
            payload["revision"] = revision
        if lane_revision is not None:
            payload["lane_revision"] = lane_revision
        path = f"/api/v1/boards/{_seg(board)}/cards/{_seg(card_id)}/move"
        return self._request("POST", path, payload, auth=True)

    def add_comment(
        self,
        board: str,
        card_id: str,
        text: str,
        *,
        kind: str | None = None,
        answers: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"text": text}
        if self.actor is not None:
            payload["actor"] = self.actor
        if kind is not None:
            payload["kind"] = kind
        if answers is not None:
            payload["answers"] = answers
        path = f"/api/v1/boards/{_seg(board)}/cards/{_seg(card_id)}/comments"
        return self._request("POST", path, payload, auth=True)

    def get_overview(self, group: str | None = None, limit: int | None = None) -> dict[str, Any]:
        query: dict[str, str] = {}
        if group is not None:
            query["group"] = group
        if limit is not None:
            query["limit"] = str(limit)
        path = "/api/v1/overview"
        if query:
            path += "?" + urlencode(query)
        return self._request("GET", path)

    @staticmethod
    def _compat_create_payload(
        payload: dict[str, Any], error_message: str
    ) -> dict[str, Any] | None:
        """Downgrade Wave 3 card fields (`start_date`/`due_date`/`parent_id`/custom `type`)
        gracefully if talking to a pre-Wave-3 Kaban server with `extra="forbid"`.
        """
        lower_err = error_message.lower()
        updated = dict(payload)
        notes: list[str] = []
        changed = False

        for field_name in _WAVE3_OPTIONAL_FIELDS:
            if field_name in updated and (field_name in lower_err or "extra inputs" in lower_err):
                val = updated.pop(field_name)
                notes.append(f"- **{field_name}**: `{val}`")
                changed = True

        if "urgency" in updated and re.search(r"\burgency\b", lower_err) is not None:
            val = updated.pop("urgency")
            notes.append(f"- **urgency**: `{val}`")
            changed = True

        card_type = updated.get("type")
        if isinstance(card_type, str) and (
            re.search(r"\btype\b", lower_err) is not None or "change, note or duty:" in lower_err
        ):
            if card_type not in ("change", "note") and not card_type.startswith("duty:"):
                updated["type"] = f"duty:{card_type}"
                changed = True
            else:
                notes.append(f"- **type**: `{updated.pop('type')}`")
                changed = True

        if not changed:
            return None

        if notes:
            existing_body = str(updated.get("body", "")).rstrip()
            meta_block = "\n".join(notes)
            updated["body"] = f"{existing_body}\n\n{meta_block}".strip()
        return updated

    def _open_connection(self) -> tuple[http.client.HTTPConnection, str | None]:
        parts = urlsplit(self.base_url)
        host = parts.hostname or ""
        if not host or parts.scheme not in ("http", "https"):
            raise KabanUnreachableError(f"invalid Kaban URL: {self.base_url!r}")
        connect_host = (
            "127.0.0.1" if parts.scheme == "http" and host.lower() == "localhost" else host
        )
        host_header = parts.netloc if connect_host != host else None
        if parts.scheme == "https":
            return http.client.HTTPSConnection(
                connect_host, parts.port, timeout=self.timeout
            ), host_header
        return http.client.HTTPConnection(
            connect_host, parts.port, timeout=self.timeout
        ), host_header

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        auth: bool = False,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json", "Connection": "close"}
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        conn, host_header = self._open_connection()
        if host_header:
            headers["Host"] = host_header

        try:
            conn.request(method, path, body=raw_body, headers=headers)
            response = conn.getresponse()
            raw = response.read(_MAX_RESPONSE_BYTES)
            status = response.status
        except (OSError, http.client.HTTPException) as exc:
            raise KabanUnreachableError(f"{method} {self.base_url}{path} failed: {exc}") from None
        finally:
            conn.close()

        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                parsed = None

        if 200 <= status < 300:
            if not isinstance(parsed, dict):
                raise KabanUnreachableError(
                    f"{method} {path} returned HTTP {status} with non-object body"
                )
            return parsed

        if 400 <= status < 500:
            raw_err = parsed.get("error") if isinstance(parsed, dict) else None
            err_msg = (
                raw_err if isinstance(raw_err, str) else f"request refused with status {status}"
            )
            payload_dict = parsed if isinstance(parsed, dict) else None
            if status == 404:
                raise KabanNotFoundError(status, err_msg, payload_dict)
            raise KabanRefusedError(status, err_msg, payload_dict)

        raise KabanUnreachableError(f"{method} {path} returned HTTP {status}")
