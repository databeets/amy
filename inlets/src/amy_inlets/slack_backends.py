"""Pluggable Slack channel backends (Web API and Streamable HTTP MCP) with channel lock."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlencode

from amy_inlets import __version__
from amy_inlets.config import SlackMcpToolsConfig

DEFAULT_USER_AGENT = f"amy-inlets/{__version__}"

logger = logging.getLogger(__name__)

_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_PLAIN_BRACKET_MSG_RE = re.compile(r"^\[(\d+\.\d+)\]\s+([^:\s]+)\s*:\s*(.*)$")
_PLAIN_PIPE_MSG_RE = re.compile(r"^(\d+\.\d+)\s*\|\s*([^|]+?)\s*\|\s*(.*)$")
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_CHANNEL_PREAMBLE_RE = re.compile(
    r"^Channel:\s*(?:.+?\s*\(([A-Za-z0-9_-]+)\)|#?[A-Za-z0-9_.-]+)\s*$",
    re.IGNORECASE,
)
_EMPTY_CHANNEL_TEXT_RE = re.compile(
    r"^(?:no messages(?:\s+found|\s+available)?(?:\s+in\b.*)?\.?)$",
    re.IGNORECASE,
)
_FORMATTED_HEADER_RE = re.compile(
    r"^===\s*(?:Message|Thread\s+Reply)\s+from\s+(?P<who>.+?)\s+at\s+(?P<dt>\S.*?)\s*===\s*$"
)
_MALFORMED_HEADER_PREFIX_RE = re.compile(r"^===\s*(?:Message|Thread)\b", re.IGNORECASE)
_HEADER_EMAIL_RE = re.compile(r"\s*<[^>]*@[^>]*>\s*")
_HEADER_USER_ID_RE = re.compile(r"\(([A-Za-z0-9][A-Za-z0-9_.-]*)\)\s*$")
_METADATA_LINE_RE = re.compile(
    r"^(Message\s+TS|TS|Thread\s+TS|Thread|Permalink|Link|Reactions)\s*:\s*(.*)$",
    re.IGNORECASE,
)
_DECIMAL_TS_RE = re.compile(r"^\d+\.\d+$")
_P_DIGITS_TS_RE = re.compile(r"^p(\d{7,})$")
_P_DECIMAL_TS_RE = re.compile(r"^p(\d+\.\d+)$")
_REACTION_TOKEN_RE = re.compile(
    r"(?::([A-Za-z0-9_.+-]+):|([A-Za-z0-9_.+-]+)\s*\((\d+)\))(?:\s*\((\d+)\))?"
)
_PAGINATION_CURSOR_RE = re.compile(
    r"\b(?:next_cursor|cursor)\s*[:=]\s*[\"'`]?([A-Za-z0-9_=+./:-]+)[\"'`]?",
    re.IGNORECASE,
)


class SlackBackendError(Exception):
    """Raised when a Slack Web API or MCP backend call fails."""


def fallback_slack_permalink(
    channel_id: str,
    message_ts: str,
    *,
    thread_ts: str | None = None,
    workspace_domain: str | None = None,
) -> str:
    """Build a standard Slack archive permalink when `chat.getPermalink` is unavailable."""
    ts_digits = message_ts.replace(".", "")
    host = f"{workspace_domain}.slack.com" if workspace_domain else "slack.com"
    url = f"https://{host}/archives/{channel_id}/p{ts_digits}"
    if thread_ts and thread_ts != message_ts:
        url += "?" + urlencode({"thread_ts": thread_ts})
    return url


def _normalize_emoji(emoji: str) -> str:
    cleaned = emoji.strip(":").strip()
    if not cleaned:
        raise ValueError("Slack reaction emoji name must not be empty")
    return cleaned


def _assert_write_allowed(allowed_channel_id: str | None, channel_id: str) -> None:
    if not allowed_channel_id or channel_id != allowed_channel_id:
        raise PermissionError(
            f"Slack write operation blocked: channel {channel_id!r} is outside "
            f"allowed channel {allowed_channel_id!r}"
        )


@dataclass
class ChannelHistoryPage:
    """One page of channel history messages with pagination metadata."""

    messages: list[dict[str, Any]] = field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False
    pagination_info: str | None = None


@runtime_checkable
class SlackChannelBackend(Protocol):
    """Protocol implemented by pluggable Slack channel backends."""

    def get_channel_history(
        self,
        channel_id: str,
        *,
        oldest: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]: ...

    def get_channel_history_page(
        self,
        channel_id: str,
        *,
        oldest: str | None = None,
        latest: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> ChannelHistoryPage: ...

    def get_permalink(self, channel_id: str, message_ts: str) -> str: ...

    def get_thread_replies(self, channel_id: str, thread_ts: str) -> list[dict[str, Any]]: ...

    def add_reaction(self, channel_id: str, message_ts: str, emoji: str) -> None: ...

    def remove_reaction(self, channel_id: str, message_ts: str, emoji: str) -> None: ...

    def post_thread_reply(self, channel_id: str, thread_ts: str, text: str) -> str | None: ...


class SlackWebApiBackend:
    """Direct Slack Web API backend with strict single-channel write enforcement."""

    def __init__(
        self,
        token: str,
        *,
        allowed_channel_id: str | None = None,
        base_url: str = "https://slack.com/api",
        timeout: float = 15.0,
        workspace_domain: str | None = None,
    ) -> None:
        self._token = token
        self.allowed_channel_id = (allowed_channel_id or "").strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.workspace_domain = workspace_domain

    def __repr__(self) -> str:
        return (
            f"SlackWebApiBackend({self.base_url!r}, allowed_channel_id={self.allowed_channel_id!r})"
        )

    def _request_json(
        self,
        method_name: str,
        *,
        http_method: str,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{method_name}"
        if params:
            query = {k: str(v) for k, v in params.items() if v is not None}
            if query:
                url += "?" + urlencode(query)

        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=raw_body, headers=headers, method=http_method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", 200)
                raw = resp.read(_MAX_RESPONSE_BYTES)
        except urllib.error.HTTPError as exc:
            detail = ""
            with contextlib.suppress(OSError):
                detail = exc.read(1024).decode("utf-8", errors="replace").strip()
            suffix = f": {detail}" if detail else ""
            raise SlackBackendError(
                f"Slack {method_name} failed with HTTP {exc.code}{suffix}"
            ) from None
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise SlackBackendError(f"Slack {method_name} failed: {exc}") from None

        if not 200 <= status < 300:
            raise SlackBackendError(f"Slack {method_name} failed with HTTP {status}")

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise SlackBackendError(f"Slack {method_name} returned invalid JSON: {exc}") from None
        if not isinstance(parsed, dict):
            raise SlackBackendError(f"Slack {method_name} returned non-object payload")
        return parsed

    def get_channel_history_page(
        self,
        channel_id: str,
        *,
        oldest: str | None = None,
        latest: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> ChannelHistoryPage:
        params: dict[str, Any] = {"channel": channel_id, "limit": limit}
        if oldest is not None:
            params["oldest"] = oldest
        if latest:
            params["latest"] = latest
        if cursor:
            params["cursor"] = cursor
        data = self._request_json("conversations.history", http_method="GET", params=params)
        if not data.get("ok"):
            raise SlackBackendError(
                f"Slack conversations.history failed: {data.get('error', 'unknown_error')}"
            )
        raw_msgs = data.get("messages")
        if raw_msgs is None:
            messages: list[dict[str, Any]] = []
        elif isinstance(raw_msgs, list):
            messages = _validate_message_list(raw_msgs, "conversations.history", "messages")
        else:
            raise SlackBackendError(
                "Slack conversations.history returned non-list 'messages' field"
            )
        next_cursor, has_more, pagination_info = _extract_pagination(data)
        return ChannelHistoryPage(
            messages=messages,
            next_cursor=next_cursor,
            has_more=has_more,
            pagination_info=pagination_info,
        )

    def get_channel_history(
        self,
        channel_id: str,
        *,
        oldest: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self.get_channel_history_page(
            channel_id,
            oldest=oldest,
            limit=limit,
        ).messages

    def get_permalink(self, channel_id: str, message_ts: str) -> str:
        try:
            data = self._request_json(
                "chat.getPermalink",
                http_method="GET",
                params={"channel": channel_id, "message_ts": message_ts},
            )
        except SlackBackendError as exc:
            logger.debug("chat.getPermalink failed for %s/%s: %s", channel_id, message_ts, exc)
            return fallback_slack_permalink(
                channel_id, message_ts, workspace_domain=self.workspace_domain
            )
        if data.get("ok"):
            link = data.get("permalink")
            if isinstance(link, str) and link.strip():
                return link.strip()
        return fallback_slack_permalink(
            channel_id, message_ts, workspace_domain=self.workspace_domain
        )

    def get_thread_replies(self, channel_id: str, thread_ts: str) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(5):
            params: dict[str, Any] = {"channel": channel_id, "ts": thread_ts, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            data = self._request_json("conversations.replies", http_method="GET", params=params)
            if not data.get("ok"):
                raise SlackBackendError(
                    f"Slack conversations.replies failed: {data.get('error', 'unknown_error')}"
                )
            batch = data.get("messages") or []
            if isinstance(batch, list):
                messages.extend(m for m in batch if isinstance(m, dict))
            meta = data.get("response_metadata")
            next_cursor = meta.get("next_cursor") if isinstance(meta, dict) else ""
            if not isinstance(next_cursor, str) or not next_cursor:
                break
            cursor = next_cursor
        return messages

    def add_reaction(self, channel_id: str, message_ts: str, emoji: str) -> None:
        _assert_write_allowed(self.allowed_channel_id, channel_id)
        name = _normalize_emoji(emoji)
        data = self._request_json(
            "reactions.add",
            http_method="POST",
            body={"channel": channel_id, "timestamp": message_ts, "name": name},
        )
        if data.get("ok"):
            return
        err = str(data.get("error") or "unknown_error")
        if err == "already_reacted":
            logger.debug("Reaction :%s: already present on %s/%s", name, channel_id, message_ts)
            return
        raise SlackBackendError(f"Slack reactions.add failed: {err}")

    def remove_reaction(self, channel_id: str, message_ts: str, emoji: str) -> None:
        _assert_write_allowed(self.allowed_channel_id, channel_id)
        name = _normalize_emoji(emoji)
        data = self._request_json(
            "reactions.remove",
            http_method="POST",
            body={"channel": channel_id, "timestamp": message_ts, "name": name},
        )
        if data.get("ok"):
            return
        err = str(data.get("error") or "unknown_error")
        if err == "no_reaction":
            logger.debug("Reaction :%s: already absent on %s/%s", name, channel_id, message_ts)
            return
        raise SlackBackendError(f"Slack reactions.remove failed: {err}")

    def post_thread_reply(self, channel_id: str, thread_ts: str, text: str) -> str | None:
        _assert_write_allowed(self.allowed_channel_id, channel_id)
        data = self._request_json(
            "chat.postMessage",
            http_method="POST",
            body={"channel": channel_id, "thread_ts": thread_ts, "text": text},
        )
        if not data.get("ok"):
            raise SlackBackendError(
                f"Slack chat.postMessage failed: {data.get('error', 'unknown_error')}"
            )
        ts_val = data.get("ts")
        if isinstance(ts_val, str) and ts_val.strip():
            return ts_val.strip()
        msg = data.get("message")
        if isinstance(msg, Mapping):
            nested_ts = msg.get("ts")
            if isinstance(nested_ts, str) and nested_ts.strip():
                return nested_ts.strip()
        return None


def _parse_sse_jsonrpc(raw_text: str, request_id: int | None) -> dict[str, Any] | None:
    """Parse SSE (`text/event-stream`) payload into the matching JSON-RPC 2.0 object."""
    events: list[str] = []
    data_lines: list[str] = []

    for raw_line in raw_text.splitlines():
        line = raw_line.rstrip("\r")
        if line == "":
            if data_lines:
                events.append("\n".join(data_lines))
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            data_lines.append(val)

    if data_lines:
        events.append("\n".join(data_lines))

    candidates: list[dict[str, Any]] = []
    for event_data in events:
        stripped = event_data.strip()
        if not stripped or stripped == "[DONE]":
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            candidates.append(parsed)
        elif isinstance(parsed, list):
            candidates.extend(item for item in parsed if isinstance(item, dict))

    if request_id is not None:
        for obj in candidates:
            if obj.get("id") == request_id:
                return obj
    for obj in candidates:
        if "result" in obj or "error" in obj:
            return obj
    return candidates[0] if candidates else None


def _extract_error_text(result: Mapping[str, Any]) -> str:
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
    structured = result.get("structuredContent")
    if isinstance(structured, Mapping):
        err = structured.get("error")
        if isinstance(err, str) and err.strip():
            parts.append(err.strip())
    return " | ".join(parts) or "MCP tool returned isError=true"


def _normalize_slack_ts(raw: str) -> str | None:
    cleaned = raw.strip()
    if _DECIMAL_TS_RE.fullmatch(cleaned):
        return cleaned
    match_p_dec = _P_DECIMAL_TS_RE.fullmatch(cleaned)
    if match_p_dec:
        return match_p_dec.group(1)
    match_p = _P_DIGITS_TS_RE.fullmatch(cleaned)
    if match_p:
        digits = match_p.group(1)
        return f"{digits[:-6]}.{digits[-6:]}"
    return None


def _parse_reactions_line(value: str) -> list[dict[str, Any]]:
    cleaned = value.strip()
    if not cleaned or cleaned.lower() in ("none", "(none)", "-"):
        return []
    reactions: list[dict[str, Any]] = []
    for match in _REACTION_TOKEN_RE.finditer(cleaned):
        if match.group(1):
            name = match.group(1)
            count_str = match.group(4)
        else:
            name = match.group(2)
            count_str = match.group(3)
        count = int(count_str) if count_str else 1
        reactions.append({"name": name, "count": count})
    if not reactions:
        for part in cleaned.split(","):
            token = part.strip().strip(":").strip()
            if token and token.lower() not in ("none", "(none)", "-"):
                reactions.append({"name": token, "count": 1})
    return reactions


def _parse_formatted_header(line: str) -> tuple[str, str] | None:
    match = _FORMATTED_HEADER_RE.match(line)
    if not match:
        return None
    who = match.group("who").strip()
    who_no_email = _HEADER_EMAIL_RE.sub(" ", who).strip()
    who_no_email = re.sub(r"\s*<>\s*", " ", who_no_email).strip()
    user_id = ""
    author_name = who_no_email
    uid_match = _HEADER_USER_ID_RE.search(who_no_email)
    if uid_match:
        user_id = uid_match.group(1)
        author_name = who_no_email[: uid_match.start()].strip()
    return user_id, author_name


def _parse_plaintext_messages(text: str, tool_name: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
            except ValueError:
                return []
            if isinstance(parsed, dict):
                if parsed.get("ok") is False:
                    raise SlackBackendError(
                        f"MCP tool {tool_name} failed: {parsed.get('error', 'unknown_error')}"
                    )
                ts = parsed.get("ts")
                if not isinstance(ts, str) or not ts.strip():
                    raise SlackBackendError(
                        f"MCP tool {tool_name} returned message missing 'ts'"
                    )
                messages.append(parsed)
                continue
            return []
        match_b = _PLAIN_BRACKET_MSG_RE.match(line)
        if match_b:
            messages.append(
                {
                    "ts": match_b.group(1),
                    "user": match_b.group(2),
                    "text": match_b.group(3),
                }
            )
            continue
        match_p = _PLAIN_PIPE_MSG_RE.match(line)
        if match_p:
            messages.append(
                {
                    "ts": match_p.group(1),
                    "user": match_p.group(2).strip(),
                    "text": match_p.group(3),
                }
            )
            continue
        return []
    return messages


def _parse_formatted_messages_text(text: str, tool_name: str) -> list[dict[str, Any]]:
    """Parse Slack MCP formatted text, empty-channel notices, or legacy plaintext lines."""
    if not text.strip():
        return []

    lines = text.splitlines()
    header_indices: list[int] = []
    for idx, line in enumerate(lines):
        if _FORMATTED_HEADER_RE.match(line):
            header_indices.append(idx)
        elif not line.startswith(">") and _MALFORMED_HEADER_PREFIX_RE.match(line):
            raise SlackBackendError(
                f"MCP tool {tool_name} returned malformed formatted message header"
            )

    if not header_indices:
        pos = 0
        while pos < len(lines):
            stripped = lines[pos].strip()
            if not stripped:
                pos += 1
                continue
            if _CHANNEL_PREAMBLE_RE.match(stripped):
                pos += 1
                continue
            break
        remaining_text = "\n".join(lines[pos:]).strip()
        if not remaining_text or _EMPTY_CHANNEL_TEXT_RE.fullmatch(remaining_text):
            return []
        plaintext = _parse_plaintext_messages(remaining_text, tool_name)
        if plaintext:
            return plaintext
        raise SlackBackendError(f"MCP tool {tool_name} returned unparseable messages text")

    channel_id: str | None = None
    for pre_line in lines[: header_indices[0]]:
        stripped = pre_line.strip()
        if not stripped:
            continue
        ch_match = _CHANNEL_PREAMBLE_RE.match(stripped)
        if ch_match and ch_match.group(1):
            channel_id = ch_match.group(1)

    messages: list[dict[str, Any]] = []
    for block_idx, start_idx in enumerate(header_indices):
        end_idx = (
            header_indices[block_idx + 1] if block_idx + 1 < len(header_indices) else len(lines)
        )
        parsed_hdr = _parse_formatted_header(lines[start_idx])
        if parsed_hdr is None:
            raise SlackBackendError(
                f"MCP tool {tool_name} returned malformed formatted message header"
            )
        user_id, author_name = parsed_hdr
        msg_ts: str | None = None
        thread_ts: str | None = None
        permalink: str | None = None
        reactions: list[dict[str, Any]] | None = None
        body_lines: list[str] = []
        pending_blanks: list[str] = []
        in_body = False

        for raw_line in lines[start_idx + 1 : end_idx]:
            if raw_line.startswith(">"):
                in_body = True
                if pending_blanks:
                    body_lines.extend(pending_blanks)
                    pending_blanks.clear()
                body_lines.append(raw_line[2:] if raw_line.startswith("> ") else raw_line[1:])
                continue

            if not raw_line.strip():
                if in_body:
                    pending_blanks.append("")
                continue

            meta_match = _METADATA_LINE_RE.match(raw_line.strip())
            if meta_match:
                key = " ".join(meta_match.group(1).lower().split())
                val = meta_match.group(2).strip()
                if key in ("message ts", "ts"):
                    msg_ts = _normalize_slack_ts(val)
                elif key in ("thread ts", "thread"):
                    if val:
                        thread_ts = _normalize_slack_ts(val) or val
                elif key in ("permalink", "link"):
                    if val:
                        permalink = val
                elif key == "reactions":
                    reactions = _parse_reactions_line(val)
                continue

            if in_body:
                if pending_blanks:
                    body_lines.extend(pending_blanks)
                    pending_blanks.clear()
                body_lines.append(raw_line)

        if not msg_ts:
            raise SlackBackendError(
                f"MCP tool {tool_name} returned formatted message block without Message TS"
            )

        msg: dict[str, Any] = {
            "ts": msg_ts,
            "text": "\n".join(body_lines),
        }
        if user_id:
            msg["user"] = user_id
        if author_name:
            msg["author_name"] = author_name
        if thread_ts:
            msg["thread_ts"] = thread_ts
        if permalink:
            msg["permalink"] = permalink
        if reactions is not None:
            msg["reactions"] = reactions
        if channel_id:
            msg["channel"] = channel_id
        messages.append(msg)

    return messages


def _validate_message_list(
    raw: list[Any],
    tool_name: str,
    source_key: str,
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise SlackBackendError(
                f"MCP tool {tool_name} returned non-object message item in {source_key!r}"
            )
        ts = item.get("ts")
        if not isinstance(ts, str) or not ts.strip():
            raise SlackBackendError(
                f"MCP tool {tool_name} returned message missing 'ts' in {source_key!r}"
            )
        messages.append(dict(item))
    return messages


def _extract_pagination(payload: Mapping[str, Any]) -> tuple[str | None, bool, str | None]:
    raw_cursor = payload.get("next_cursor")
    if not isinstance(raw_cursor, str) or not raw_cursor.strip():
        meta = payload.get("response_metadata")
        raw_cursor = meta.get("next_cursor") if isinstance(meta, Mapping) else None
    next_cursor = (
        raw_cursor.strip() if isinstance(raw_cursor, str) and raw_cursor.strip() else None
    )

    raw_has_more = payload.get("has_more")
    has_more = (
        raw_has_more if isinstance(raw_has_more, bool) else (next_cursor is not None)
    )
    if next_cursor is not None:
        has_more = True

    raw_info = payload.get("pagination_info")
    pagination_info = raw_info.strip() if isinstance(raw_info, str) and raw_info.strip() else None

    if pagination_info is not None:
        info_lower = pagination_info.lower()
        if "no more messages" in info_lower or "no additional messages" in info_lower:
            if next_cursor is None:
                has_more = False
        else:
            if next_cursor is None:
                match = _PAGINATION_CURSOR_RE.search(pagination_info)
                if match:
                    candidate = match.group(1).rstrip(".")
                    if candidate and candidate.lower() not in (
                        "none",
                        "null",
                        "n/a",
                        "na",
                        "empty",
                    ):
                        next_cursor = candidate
                        has_more = True
            if not has_more and any(
                phrase in info_lower
                for phrase in ("more messages", "next page", "additional messages")
            ):
                has_more = True

    return next_cursor, has_more, pagination_info


def _extract_messages_from_payload(payload: Any, tool_name: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return _validate_message_list(payload, tool_name, "root")
    if isinstance(payload, Mapping):
        if payload.get("ok") is False:
            raise SlackBackendError(
                f"MCP tool {tool_name} failed: {payload.get('error', 'unknown_error')}"
            )
        saw_none_key = False
        for key in ("messages", "replies", "items", "data"):
            if key not in payload:
                continue
            raw = payload[key]
            if isinstance(raw, list):
                return _validate_message_list(raw, tool_name, key)
            if isinstance(raw, str):
                return _parse_formatted_messages_text(raw, tool_name)
            if raw is None:
                saw_none_key = True
                continue
            raise SlackBackendError(
                f"MCP tool {tool_name} returned unsupported {key!r} type {type(raw).__name__}"
            )
        if "ts" in payload:
            ts = payload.get("ts")
            if not isinstance(ts, str) or not ts.strip():
                raise SlackBackendError(
                    f"MCP tool {tool_name} returned single message with invalid 'ts'"
                )
            return [dict(payload)]
        if saw_none_key:
            raise SlackBackendError(
                f"MCP tool {tool_name} returned null messages field with no valid fallback"
            )
        raise SlackBackendError(
            f"MCP tool {tool_name} returned object without recognized messages key"
        )
    raise SlackBackendError(
        f"MCP tool {tool_name} returned unsupported payload type {type(payload).__name__}"
    )


def _extract_history_page_from_mcp_result(
    result: Mapping[str, Any],
    tool_name: str,
) -> ChannelHistoryPage:
    if result.get("isError"):
        raise SlackBackendError(f"MCP tool {tool_name} error: {_extract_error_text(result)}")

    structured = result.get("structuredContent")
    if structured is not None:
        messages = _extract_messages_from_payload(structured, tool_name)
        if isinstance(structured, Mapping):
            next_cursor, has_more, pagination_info = _extract_pagination(structured)
        else:
            next_cursor, has_more, pagination_info = None, False, None
        return ChannelHistoryPage(
            messages=messages,
            next_cursor=next_cursor,
            has_more=has_more,
            pagination_info=pagination_info,
        )

    content = result.get("content")
    if not isinstance(content, list) or not content:
        raise SlackBackendError(f"MCP tool {tool_name} returned empty or malformed response")

    collected: list[dict[str, Any]] = []
    parsed_any_item = False
    page_cursor: str | None = None
    page_has_more = False
    page_info: str | None = None

    for item in content:
        if not isinstance(item, Mapping):
            raise SlackBackendError(f"MCP tool {tool_name} returned non-object content item")
        text = item.get("text")
        if not isinstance(text, str):
            continue
        cleaned = text.strip()
        if not cleaned:
            parsed_any_item = True
            continue
        try:
            parsed = json.loads(cleaned)
        except ValueError:
            collected.extend(_parse_formatted_messages_text(text, tool_name))
            parsed_any_item = True
            continue
        collected.extend(_extract_messages_from_payload(parsed, tool_name))
        if isinstance(parsed, Mapping):
            c_cursor, c_more, c_info = _extract_pagination(parsed)
            if page_cursor is None and c_cursor is not None:
                page_cursor = c_cursor
            if c_more:
                page_has_more = True
            if page_info is None and c_info is not None:
                page_info = c_info
        parsed_any_item = True

    if not parsed_any_item:
        raise SlackBackendError(f"MCP tool {tool_name} returned content without parseable text")

    return ChannelHistoryPage(
        messages=collected,
        next_cursor=page_cursor,
        has_more=page_has_more,
        pagination_info=page_info,
    )


def _extract_messages_from_mcp_result(
    result: Mapping[str, Any], tool_name: str
) -> list[dict[str, Any]]:
    return _extract_history_page_from_mcp_result(result, tool_name).messages


def _extract_payload_dict_from_mcp_result(
    result: Mapping[str, Any], tool_name: str
) -> dict[str, Any]:
    if result.get("isError"):
        raise SlackBackendError(f"MCP tool {tool_name} error: {_extract_error_text(result)}")

    structured = result.get("structuredContent")
    if isinstance(structured, Mapping):
        if structured.get("ok") is False:
            raise SlackBackendError(
                f"MCP tool {tool_name} failed: {structured.get('error', 'unknown_error')}"
            )
        return dict(structured)

    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, Mapping):
                continue
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            try:
                parsed = json.loads(text.strip())
            except ValueError:
                continue
            if isinstance(parsed, Mapping):
                if parsed.get("ok") is False:
                    raise SlackBackendError(
                        f"MCP tool {tool_name} failed: {parsed.get('error', 'unknown_error')}"
                    )
                return dict(parsed)
    return {}


@runtime_checkable
class McpAuthProvider(Protocol):
    """Protocol implemented by OAuth token providers for Streamable HTTP MCP clients."""

    def get_access_token(self, *, require_login: bool = False) -> str | None: ...

    def refresh_after_unauthorized(self, failed_token: str | None) -> str: ...


def has_static_authorization_header(headers: Mapping[str, str] | None) -> bool:
    """Return True when `headers` defines a non-empty `Authorization` header."""
    if not headers:
        return False
    return any(
        isinstance(key, str)
        and key.lower() == "authorization"
        and isinstance(val, str)
        and bool(val.strip())
        for key, val in headers.items()
    )


class SlackMcpBackend:
    """Pure-stdlib MCP Streamable HTTP JSON-RPC 2.0 client for Slack MCP servers."""

    def __init__(
        self,
        mcp_url: str,
        *,
        allowed_channel_id: str | None = None,
        token: str | None = None,
        headers: Mapping[str, str] | None = None,
        tools: SlackMcpToolsConfig | None = None,
        timeout: float = 15.0,
        workspace_domain: str | None = None,
        auth_provider: McpAuthProvider | None = None,
        require_oauth: bool = False,
    ) -> None:
        self.mcp_url = mcp_url.strip()
        self.allowed_channel_id = (allowed_channel_id or "").strip()
        cleaned_token = token.strip() if token else ""
        self._token = cleaned_token or None
        self.headers: dict[str, str] = dict(headers or {})
        self.tools = tools or SlackMcpToolsConfig()
        self.timeout = timeout
        self.workspace_domain = workspace_domain
        self._auth_provider = auth_provider
        self._require_oauth = require_oauth

        self._lock = threading.Lock()
        self._initialized = False
        self._session_id: str | None = None
        self._protocol_version: str | None = None
        self._request_seq = 0

    def __repr__(self) -> str:
        return f"SlackMcpBackend({self.mcp_url!r}, allowed_channel_id={self.allowed_channel_id!r})"

    @property
    def session_id(self) -> str | None:
        """Return the active MCP session ID negotiated with the server, if any."""
        return self._session_id

    def _next_id(self) -> int:
        with self._lock:
            self._request_seq += 1
            return self._request_seq

    def _has_static_auth(self) -> bool:
        return bool(self._token) or has_static_authorization_header(self.headers)

    def _static_auth_secrets(self) -> tuple[str | None, ...]:
        secrets: list[str | None] = [self._token]
        for key, val in self.headers.items():
            if isinstance(key, str) and key.lower() == "authorization" and isinstance(val, str):
                stripped = val.strip()
                if stripped:
                    secrets.append(val)
                    parts = stripped.split(None, 1)
                    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
                        secrets.append(parts[1].strip())
        return tuple(secrets)

    def _post_jsonrpc(
        self,
        payload: Mapping[str, Any],
        *,
        expect_response: bool = True,
    ) -> dict[str, Any] | None:
        if not self.mcp_url:
            raise SlackBackendError("SlackMcpBackend requires a non-empty mcp_url")

        from amy_inlets.mcp_oauth import McpOAuthError, sanitize_secret_text

        static_auth = self._has_static_auth()
        use_oauth = not static_auth and self._auth_provider is not None
        active_token: str | None = None
        refreshed_token: str | None = None

        if use_oauth:
            assert self._auth_provider is not None
            try:
                raw_token = self._auth_provider.get_access_token(
                    require_login=self._require_oauth
                )
            except McpOAuthError as exc:
                raise SlackBackendError(str(exc)) from None
            active_token = raw_token.strip() or None if isinstance(raw_token, str) else None

        raw_body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")

        def _build_request(bearer_token: str | None) -> urllib.request.Request:
            if static_auth:
                req_headers: dict[str, str] = dict(self.headers)
            else:
                req_headers = {
                    k: v for k, v in self.headers.items() if k.lower() != "authorization"
                }
            req_headers.update(
                {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "User-Agent": DEFAULT_USER_AGENT,
                }
            )
            if self._token:
                req_headers["Authorization"] = f"Bearer {self._token}"
            elif not static_auth and bearer_token is not None:
                req_headers["Authorization"] = f"Bearer {bearer_token}"
            if self._session_id:
                req_headers["Mcp-Session-Id"] = self._session_id
            if self._protocol_version:
                req_headers["MCP-Protocol-Version"] = self._protocol_version
            return urllib.request.Request(
                self.mcp_url, data=raw_body, headers=req_headers, method="POST"
            )

        retried = False
        current_token = active_token
        while True:
            req = _build_request(current_token)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    status = getattr(resp, "status", 200)
                    resp_headers = resp.headers
                    new_sid = resp_headers.get("Mcp-Session-Id")
                    if isinstance(new_sid, str) and new_sid.strip():
                        self._session_id = new_sid.strip()
                    content_type = str(resp_headers.get("Content-Type") or "")
                    raw = resp.read(_MAX_RESPONSE_BYTES)
                break
            except urllib.error.HTTPError as exc:
                detail = ""
                with contextlib.suppress(OSError):
                    detail = exc.read(1024).decode("utf-8", errors="replace").strip()
                with contextlib.suppress(Exception):
                    exc.close()

                secrets_to_redact = (
                    *self._static_auth_secrets(),
                    active_token,
                    refreshed_token,
                )
                safe_detail = sanitize_secret_text(detail, secrets=secrets_to_redact)
                suffix = f": {safe_detail}" if safe_detail else ""

                if exc.code == 401 and use_oauth and not retried:
                    assert self._auth_provider is not None
                    if active_token is None:
                        raise SlackBackendError(
                            f"MCP request to {self.mcp_url} failed with HTTP 401{suffix}; "
                            "run `amy-inlets auth slack-amy-channel login --config <path>`"
                        ) from None
                    try:
                        refreshed = self._auth_provider.refresh_after_unauthorized(active_token)
                    except McpOAuthError as refresh_exc:
                        safe_err = sanitize_secret_text(
                            str(refresh_exc),
                            secrets=secrets_to_redact,
                        )
                        raise SlackBackendError(safe_err) from None
                    if not isinstance(refreshed, str) or not refreshed.strip():
                        raise SlackBackendError(
                            "MCP OAuth token refresh returned an empty access token"
                        ) from None
                    refreshed_token = refreshed.strip()
                    current_token = refreshed_token
                    retried = True
                    continue

                raise SlackBackendError(
                    f"MCP request to {self.mcp_url} failed with HTTP {exc.code}{suffix}"
                ) from None
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                safe_err = sanitize_secret_text(
                    str(exc),
                    secrets=(
                        *self._static_auth_secrets(),
                        active_token,
                        refreshed_token,
                    ),
                )
                raise SlackBackendError(
                    f"MCP request to {self.mcp_url} failed: {safe_err}"
                ) from None

        if not 200 <= status < 300:
            raise SlackBackendError(f"MCP request failed with HTTP {status}")

        if not raw.strip() and (not expect_response or status in (202, 204)):
            return None

        raw_id = payload.get("id")
        req_id = raw_id if isinstance(raw_id, int) else None
        media_type = content_type.split(";", 1)[0].strip().lower()
        text = raw.decode("utf-8", errors="replace")

        parsed_rpc: dict[str, Any] | None
        if media_type == "text/event-stream":
            parsed_rpc = _parse_sse_jsonrpc(text, req_id)
        else:
            try:
                loaded = json.loads(text)
            except ValueError as exc:
                raise SlackBackendError(f"MCP server returned invalid JSON: {exc}") from None
            if isinstance(loaded, dict):
                parsed_rpc = loaded
            elif isinstance(loaded, list):
                dicts = [item for item in loaded if isinstance(item, dict)]
                default_rpc = dicts[0] if dicts else None
                parsed_rpc = next(
                    (d for d in dicts if req_id is not None and d.get("id") == req_id),
                    default_rpc,
                )
            else:
                parsed_rpc = None

        if parsed_rpc is None:
            if not expect_response:
                return None
            raise SlackBackendError("MCP server returned empty or non-object JSON-RPC response")

        err = parsed_rpc.get("error")
        if isinstance(err, Mapping):
            code = err.get("code", "")
            msg = err.get("message", "unknown MCP JSON-RPC error")
            raise SlackBackendError(f"MCP JSON-RPC error ({code}): {msg}")
        if err is not None:
            raise SlackBackendError(f"MCP JSON-RPC error: {err}")

        return parsed_rpc

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            init_id = self._request_seq + 1
            self._request_seq = init_id
            init_resp = self._post_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": init_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "amy-inlets", "version": __version__},
                    },
                },
                expect_response=True,
            )
            if init_resp is not None:
                result = init_resp.get("result")
                if isinstance(result, Mapping):
                    proto = result.get("protocolVersion")
                    if isinstance(proto, str) and proto.strip():
                        self._protocol_version = proto.strip()

            self._post_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                    "params": {},
                },
                expect_response=False,
            )
            self._initialized = True

    def call_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Invoke an MCP `tools/call` method after ensuring session initialization."""
        self._ensure_initialized()
        req_id = self._next_id()
        resp = self._post_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": dict(arguments)},
            },
            expect_response=True,
        )
        if resp is None:
            return {}
        result = resp.get("result")
        return dict(result) if isinstance(result, Mapping) else {}

    def get_channel_history_page(
        self,
        channel_id: str,
        *,
        oldest: str | None = None,
        latest: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> ChannelHistoryPage:
        args: dict[str, Any] = {
            self.tools.channel_arg: channel_id,
            self.tools.limit_arg: limit,
        }
        if oldest is not None:
            args[self.tools.oldest_arg] = oldest
        if latest:
            args[self.tools.latest_arg] = latest
        if cursor:
            args[self.tools.cursor_arg] = cursor
        fmt = self.tools.response_format.strip()
        if fmt:
            args[self.tools.response_format_arg] = fmt
        result = self.call_tool(self.tools.history_tool, args)
        return _extract_history_page_from_mcp_result(result, self.tools.history_tool)

    def get_channel_history(
        self,
        channel_id: str,
        *,
        oldest: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self.get_channel_history_page(
            channel_id,
            oldest=oldest,
            limit=limit,
        ).messages

    def get_permalink(self, channel_id: str, message_ts: str) -> str:
        tool_name = self.tools.permalink_tool.strip()
        if not tool_name:
            return fallback_slack_permalink(
                channel_id, message_ts, workspace_domain=self.workspace_domain
            )
        try:
            result = self.call_tool(
                tool_name,
                {
                    self.tools.channel_arg: channel_id,
                    self.tools.permalink_ts_arg: message_ts,
                },
            )
            payload = _extract_payload_dict_from_mcp_result(result, tool_name)
        except SlackBackendError as exc:
            logger.debug("MCP permalink tool %s failed (%s); using fallback", tool_name, exc)
            return fallback_slack_permalink(
                channel_id, message_ts, workspace_domain=self.workspace_domain
            )

        for key in ("permalink", "url", "link"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

        content = result.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, Mapping):
                    text = item.get("text")
                    if isinstance(text, str):
                        match = _URL_RE.search(text)
                        if match:
                            return match.group(0)

        return fallback_slack_permalink(
            channel_id, message_ts, workspace_domain=self.workspace_domain
        )

    def get_thread_replies(self, channel_id: str, thread_ts: str) -> list[dict[str, Any]]:
        result = self.call_tool(
            self.tools.replies_tool,
            {
                self.tools.channel_arg: channel_id,
                self.tools.replies_ts_arg: thread_ts,
            },
        )
        return _extract_messages_from_mcp_result(result, self.tools.replies_tool)

    def add_reaction(self, channel_id: str, message_ts: str, emoji: str) -> None:
        _assert_write_allowed(self.allowed_channel_id, channel_id)
        name = _normalize_emoji(emoji)
        args = {
            self.tools.channel_arg: channel_id,
            self.tools.reaction_ts_arg: message_ts,
            self.tools.emoji_arg: name,
        }
        try:
            result = self.call_tool(self.tools.add_reaction_tool, args)
            _extract_payload_dict_from_mcp_result(result, self.tools.add_reaction_tool)
        except SlackBackendError as exc:
            if "already_reacted" in str(exc).lower():
                logger.debug(
                    "MCP reaction :%s: already present on %s/%s",
                    name,
                    channel_id,
                    message_ts,
                )
                return
            raise

    def remove_reaction(self, channel_id: str, message_ts: str, emoji: str) -> None:
        _assert_write_allowed(self.allowed_channel_id, channel_id)
        name = _normalize_emoji(emoji)
        args = {
            self.tools.channel_arg: channel_id,
            self.tools.reaction_ts_arg: message_ts,
            self.tools.emoji_arg: name,
        }
        try:
            result = self.call_tool(self.tools.remove_reaction_tool, args)
            _extract_payload_dict_from_mcp_result(result, self.tools.remove_reaction_tool)
        except SlackBackendError as exc:
            if "no_reaction" in str(exc).lower():
                logger.debug(
                    "MCP reaction :%s: already absent on %s/%s",
                    name,
                    channel_id,
                    message_ts,
                )
                return
            raise

    def post_thread_reply(self, channel_id: str, thread_ts: str, text: str) -> str | None:
        _assert_write_allowed(self.allowed_channel_id, channel_id)
        result = self.call_tool(
            self.tools.reply_tool,
            {
                self.tools.channel_arg: channel_id,
                self.tools.reply_thread_ts_arg: thread_ts,
                self.tools.reply_text_arg: text,
            },
        )
        payload = _extract_payload_dict_from_mcp_result(result, self.tools.reply_tool)
        for key in ("ts", "message_ts"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        msg = payload.get("message")
        if isinstance(msg, Mapping):
            nested = msg.get("ts")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
        return None


__all__ = [
    "ChannelHistoryPage",
    "McpAuthProvider",
    "SlackBackendError",
    "SlackChannelBackend",
    "SlackMcpBackend",
    "SlackMcpToolsConfig",
    "SlackWebApiBackend",
    "fallback_slack_permalink",
]
