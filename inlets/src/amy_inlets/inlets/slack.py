"""Strictly read-only Slack Web API poller and Socket Mode event normalizer."""

from __future__ import annotations

import fnmatch
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from amy_inlets.config import SlackConfig
from amy_inlets.inlets.base import http_get_json
from amy_inlets.models import InletItem, sanitize_single_line

logger = logging.getLogger(__name__)

# Hard read-only allowlist: chat.postMessage and all write methods are structurally forbidden.
ALLOWED_SLACK_METHODS: frozenset[str] = frozenset(
    {
        "auth.test",
        "stars.list",
        "reactions.list",
        "conversations.list",
        "conversations.info",
        "conversations.history",
        "conversations.replies",
        "users.info",
        "chat.getPermalink",
    }
)


class SlackApiError(Exception):
    """Raised when the Slack Web API rejects a read-only call or returns ok=false."""


@dataclass(frozen=True)
class SlackChannelInfo:
    id: str
    name: str
    is_im: bool = False
    is_mpim: bool = False


class SlackApiClient:
    """Zero-dependency, strictly read-only Slack Web API client."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = "https://slack.com/api",
        timeout: float = 15.0,
        getter: Callable[[str, dict[str, str], float], Any] | None = None,
    ) -> None:
        self._token = token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._getter = getter

    def __repr__(self) -> str:
        return f"SlackApiClient({self.base_url!r})"

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if method not in ALLOWED_SLACK_METHODS:
            raise ValueError(
                f"SlackApiClient is strictly read-only; method {method!r} is forbidden"
            )
        query: dict[str, str] = {}
        if params:
            for key, value in params.items():
                if value is not None:
                    query[key] = str(value)

        url = f"{self.base_url}/{method}"
        if query:
            url += "?" + urlencode(query)

        headers = {"Authorization": f"Bearer {self._token}"}
        if self._getter is not None:
            data = self._getter(url, headers, self.timeout)
        else:
            data = http_get_json(url, headers=headers, timeout=self.timeout)

        if not isinstance(data, dict):
            raise SlackApiError(f"Slack {method} returned non-object response")
        if not data.get("ok"):
            err = data.get("error", "unknown_error")
            raise SlackApiError(f"Slack {method} failed: {err}")
        return data

    def auth_test(self) -> dict[str, Any]:
        return self.call("auth.test")

    def list_stars(self, *, max_pages: int = 5) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while page <= max_pages:
            resp = self.call("stars.list", {"count": 100, "page": page})
            batch = resp.get("items") or []
            if isinstance(batch, list):
                items.extend(entry for entry in batch if isinstance(entry, dict))
            paging = resp.get("paging")
            pages = paging.get("pages", 1) if isinstance(paging, dict) else 1
            if page >= int(pages):
                break
            page += 1
        return items

    def list_conversations(
        self,
        *,
        types: str = "public_channel,private_channel,im,mpim",
        max_pages: int = 10,
    ) -> list[SlackChannelInfo]:
        channels: list[SlackChannelInfo] = []
        cursor: str | None = None
        for _ in range(max_pages):
            resp = self.call(
                "conversations.list",
                {"types": types, "exclude_archived": "true", "limit": 200, "cursor": cursor},
            )
            for raw in resp.get("channels") or []:
                if not isinstance(raw, dict):
                    continue
                cid = str(raw.get("id") or "")
                if not cid:
                    continue
                name = str(raw.get("name") or raw.get("user") or cid)
                channels.append(
                    SlackChannelInfo(
                        id=cid,
                        name=name,
                        is_im=bool(raw.get("is_im", False)),
                        is_mpim=bool(raw.get("is_mpim", False)),
                    )
                )
            meta = resp.get("response_metadata")
            next_cursor = meta.get("next_cursor") if isinstance(meta, dict) else ""
            if not next_cursor:
                break
            cursor = str(next_cursor)
        return channels

    def get_channel_info(self, channel_id: str) -> SlackChannelInfo | None:
        try:
            resp = self.call("conversations.info", {"channel": channel_id})
        except SlackApiError:
            return None
        ch = resp.get("channel")
        if not isinstance(ch, dict):
            return None
        return SlackChannelInfo(
            id=str(ch.get("id") or channel_id),
            name=str(ch.get("name") or ch.get("user") or channel_id),
            is_im=bool(ch.get("is_im", False)),
            is_mpim=bool(ch.get("is_mpim", False)),
        )

    def get_history(
        self,
        channel_id: str,
        *,
        oldest: float | None = None,
        latest: str | None = None,
        inclusive: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"channel": channel_id, "limit": limit}
        if oldest is not None:
            params["oldest"] = f"{oldest:.6f}"
        if latest is not None:
            params["latest"] = latest
        if inclusive:
            params["inclusive"] = "true"
        resp = self.call("conversations.history", params)
        msgs = resp.get("messages") or []
        return [m for m in msgs if isinstance(m, dict)]

    def get_replies(
        self,
        channel_id: str,
        thread_ts: str,
        *,
        limit: int = 25,
        cursor: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"channel": channel_id, "ts": thread_ts, "limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        resp = self.call("conversations.replies", params)
        msgs = resp.get("messages") or []
        return [m for m in msgs if isinstance(m, dict)]

    def get_user_info(self, user_id: str) -> dict[str, Any] | None:
        if not user_id:
            return None
        try:
            resp = self.call("users.info", {"user": user_id})
        except SlackApiError:
            return None
        user = resp.get("user")
        return user if isinstance(user, dict) else None

    def list_reactions(
        self,
        user_id: str,
        *,
        count: int = 100,
        max_pages: int = 5,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        page = 1
        while page <= max_pages:
            params: dict[str, Any] = {"user": user_id, "count": count}
            if cursor:
                params["cursor"] = cursor
            else:
                params["page"] = page
            resp = self.call("reactions.list", params)
            batch = resp.get("items") or []
            if isinstance(batch, list):
                items.extend(entry for entry in batch if isinstance(entry, dict))
            meta = resp.get("response_metadata")
            next_cursor = meta.get("next_cursor") if isinstance(meta, dict) else ""
            if isinstance(next_cursor, str) and next_cursor:
                cursor = next_cursor
                page += 1
                continue
            paging = resp.get("paging")
            pages = paging.get("pages", 1) if isinstance(paging, dict) else 1
            if page >= int(pages):
                break
            page += 1
        return items

    def get_permalink(self, channel_id: str, message_ts: str) -> str | None:
        try:
            resp = self.call("chat.getPermalink", {"channel": channel_id, "message_ts": message_ts})
        except SlackApiError:
            return None
        link = resp.get("permalink")
        return str(link) if isinstance(link, str) and link else None


def _match_route(
    channel_name: str, channel_id: str, config: SlackConfig
) -> tuple[str, str | None, str | None] | None:
    candidates = [c for c in (channel_name.lstrip("#"), channel_id) if c]
    for route in config.routes:
        regex = re.compile(route.pattern)
        if any(regex.search(candidate) for candidate in candidates):
            return route.board, route.lane, route.type
    return None


def route_slack_signal(
    channel_name: str,
    channel_id: str,
    *,
    is_dm: bool,
    is_saved: bool,
    is_mention: bool,
    config: SlackConfig,
) -> tuple[str, str | None, str | None] | None:
    """Resolve target (board, lane, card_type) for a Slack message or event."""
    matched = _match_route(channel_name, channel_id, config)
    if matched is not None:
        return matched
    if is_saved:
        return config.saved_board, config.saved_lane, "note"
    if is_dm:
        return config.dm_board, config.dm_lane, "note"
    if is_mention:
        return config.mention_board, config.mention_lane, "note"
    return None


def _channel_watched(channel: SlackChannelInfo, patterns: tuple[str, ...]) -> bool:
    for raw_pattern in patterns:
        pat = raw_pattern.lstrip("#")
        if pat == channel.id or pat == channel.name or fnmatch.fnmatch(channel.name, pat):
            return True
    return False


def _format_slack_ts(ts_str: str) -> str:
    try:
        epoch = float(ts_str)
        return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (ValueError, OverflowError):
        return ts_str


def _build_body(
    *,
    channel_label: str,
    channel_id: str,
    author: str,
    ts: str,
    reason: str,
    text: str,
    replies: list[dict[str, Any]],
) -> str:
    lines = [
        f"- **Channel**: {channel_label} (`{channel_id}`)",
        f"- **Author**: `{author or 'unknown'}`",
        f"- **Timestamp**: `{_format_slack_ts(ts)}` (`ts={ts}`)",
        f"- **Signal**: {reason}",
        "",
        "### Message",
        text.strip() or "_(empty message text)_",
    ]
    extra_replies = [r for r in replies if str(r.get("ts") or "") != ts]
    if extra_replies:
        lines.extend(["", "### Thread Context"])
        for reply in extra_replies[:20]:
            r_user = str(reply.get("user") or reply.get("bot_id") or "unknown")
            r_ts = _format_slack_ts(str(reply.get("ts") or ""))
            r_text = str(reply.get("text") or "").strip()
            lines.append(f"- **{r_user}** ({r_ts}): {r_text}")
    return "\n".join(lines)


def _message_to_item(
    *,
    channel_id: str,
    channel_name: str,
    is_dm: bool,
    is_saved: bool,
    is_mention: bool,
    message: dict[str, Any],
    config: SlackConfig,
    client: SlackApiClient | None = None,
    permalink: str | None = None,
) -> InletItem | None:
    ts = str(message.get("ts") or "")
    if not channel_id or not ts:
        return None

    route = route_slack_signal(
        channel_name,
        channel_id,
        is_dm=is_dm,
        is_saved=is_saved,
        is_mention=is_mention,
        config=config,
    )
    if route is None:
        return None
    board, lane, card_type = route

    text = str(message.get("text") or "")
    author = str(
        message.get("user") or message.get("username") or message.get("bot_id") or "unknown"
    )

    replies: list[dict[str, Any]] = []
    thread_ts = str(message.get("thread_ts") or "")
    reply_count = int(message.get("reply_count") or 0)
    if (
        client is not None
        and config.include_thread_replies
        and thread_ts
        and (reply_count > 0 or thread_ts != ts)
    ):
        try:
            replies = client.get_replies(channel_id, thread_ts)
        except SlackApiError as exc:
            logger.debug("Failed to fetch Slack replies for %s/%s: %s", channel_id, thread_ts, exc)

    if permalink is None:
        raw_link = message.get("permalink")
        if isinstance(raw_link, str) and raw_link:
            permalink = raw_link
        elif client is not None:
            permalink = client.get_permalink(channel_id, ts)

    if is_dm:
        channel_label = f"DM `{channel_name}`"
        prefix = "Slack DM"
        reason = "Direct message"
    elif is_saved:
        channel_label = f"#{channel_name.lstrip('#')}"
        prefix = f"Slack saved ({channel_label})"
        reason = "Saved / starred item"
    elif is_mention:
        channel_label = f"#{channel_name.lstrip('#')}"
        prefix = f"Slack mention ({channel_label})"
        reason = "Mention"
    else:
        channel_label = f"#{channel_name.lstrip('#')}"
        prefix = f"Slack {channel_label}"
        reason = f"Watched channel route -> {board}"

    snippet = sanitize_single_line(text, max_len=110, fallback="(attachment or link)")
    title = f"{prefix}: {snippet}"
    body = _build_body(
        channel_label=channel_label,
        channel_id=channel_id,
        author=author,
        ts=ts,
        reason=reason,
        text=text,
        replies=replies,
    )

    return InletItem(
        external_ref=f"slack:{channel_id}:{ts}",
        board=board,
        lane=lane,
        title=title,
        body=body,
        source=permalink,
        type=card_type,
        inlet="slack",
    )


def handle_socket_event(
    payload: dict[str, Any],
    config: SlackConfig,
    *,
    client: SlackApiClient | None = None,
) -> list[InletItem]:
    """Normalize a Slack Socket Mode envelope or Events API payload into InletItems."""
    inner = payload
    if isinstance(payload.get("payload"), dict):
        inner = payload["payload"]
    event = inner.get("event") if isinstance(inner.get("event"), dict) else inner
    if not isinstance(event, dict):
        return []

    event_type = str(event.get("type") or "")
    channel_cache: dict[str, SlackChannelInfo] = {}

    def _lookup_channel(cid: str, fallback_name: str = "") -> SlackChannelInfo:
        if cid in channel_cache:
            return channel_cache[cid]
        if client is not None and not fallback_name:
            info = client.get_channel_info(cid)
            if info is not None:
                channel_cache[cid] = info
                return info
        info = SlackChannelInfo(
            id=cid,
            name=fallback_name or cid,
            is_im=event.get("channel_type") == "im",
            is_mpim=event.get("channel_type") == "mpim",
        )
        channel_cache[cid] = info
        return info

    if event_type == "star_added":
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") != "message":
            return []
        channel_id = str(item.get("channel") or "")
        msg = item.get("message")
        if not isinstance(msg, dict):
            return []
        ch_info = _lookup_channel(channel_id, str(item.get("channel_name") or ""))
        converted = _message_to_item(
            channel_id=channel_id,
            channel_name=ch_info.name,
            is_dm=ch_info.is_im or ch_info.is_mpim,
            is_saved=True,
            is_mention=False,
            message=msg,
            config=config,
            client=client,
            permalink=msg.get("permalink") if isinstance(msg.get("permalink"), str) else None,
        )
        return [converted] if converted is not None else []

    if event_type == "app_mention":
        channel_id = str(event.get("channel") or "")
        ch_info = _lookup_channel(channel_id, str(event.get("channel_name") or ""))
        converted = _message_to_item(
            channel_id=channel_id,
            channel_name=ch_info.name,
            is_dm=False,
            is_saved=False,
            is_mention=True,
            message=event,
            config=config,
            client=client,
        )
        return [converted] if converted is not None else []

    if event_type == "message":
        subtype = event.get("subtype")
        if subtype is not None and subtype not in ("file_share", "thread_broadcast"):
            return []
        channel_id = str(event.get("channel") or "")
        channel_type = str(event.get("channel_type") or "")
        ch_info = _lookup_channel(channel_id, str(event.get("channel_name") or ""))
        is_dm = channel_type in ("im", "mpim") or ch_info.is_im or ch_info.is_mpim
        text = str(event.get("text") or "")
        is_mention = bool(config.user_id and f"<@{config.user_id}>" in text)
        converted = _message_to_item(
            channel_id=channel_id,
            channel_name=ch_info.name,
            is_dm=is_dm,
            is_saved=False,
            is_mention=is_mention,
            message=event,
            config=config,
            client=client,
        )
        return [converted] if converted is not None else []

    return []


class SlackInlet:
    """Read-only Slack Web API poller for saved items, DMs, mentions, and routed channels."""

    name = "slack"

    def __init__(
        self,
        config: SlackConfig,
        token: str,
        *,
        client: SlackApiClient | None = None,
    ) -> None:
        self.config = config
        self.client = client or SlackApiClient(token, base_url=config.api_base_url)

    def _resolve_user_id(self) -> str:
        if self.config.user_id:
            return self.config.user_id
        try:
            auth = self.client.auth_test()
            uid = auth.get("user_id")
            return str(uid) if uid else ""
        except SlackApiError:
            return ""

    def poll(self, now: datetime | None = None) -> list[InletItem]:
        current = now if now is not None else datetime.now(UTC)
        oldest = (current - timedelta(hours=self.config.lookback_hours)).timestamp()
        user_id = self._resolve_user_id()

        emitted: dict[str, InletItem] = {}

        def _add(item: InletItem | None) -> None:
            if item is not None and item.external_ref not in emitted:
                emitted[item.external_ref] = item

        need_channels = self.config.poll_dms or bool(self.config.channels)
        conversations: list[SlackChannelInfo] = []
        channel_by_id: dict[str, SlackChannelInfo] = {}
        if need_channels:
            conversations = self.client.list_conversations()
            channel_by_id = {ch.id: ch for ch in conversations}

        # 1. Saved / starred items
        if self.config.poll_saved:
            for star in self.client.list_stars():
                if star.get("type") != "message":
                    continue
                channel_id = str(star.get("channel") or "")
                msg = star.get("message")
                if not channel_id or not isinstance(msg, dict):
                    continue
                ch_info = channel_by_id.get(channel_id)
                if ch_info is None:
                    ch_info = self.client.get_channel_info(channel_id) or SlackChannelInfo(
                        id=channel_id, name=channel_id
                    )
                    channel_by_id[channel_id] = ch_info
                _add(
                    _message_to_item(
                        channel_id=channel_id,
                        channel_name=ch_info.name,
                        is_dm=ch_info.is_im or ch_info.is_mpim,
                        is_saved=True,
                        is_mention=False,
                        message=msg,
                        config=self.config,
                        client=self.client,
                        permalink=msg.get("permalink")
                        if isinstance(msg.get("permalink"), str)
                        else None,
                    )
                )

        # 2. DMs and watched channels
        for ch in conversations:
            is_dm_channel = ch.is_im or ch.is_mpim
            is_watched_channel = bool(self.config.channels) and _channel_watched(
                ch, self.config.channels
            )
            if not ((self.config.poll_dms and is_dm_channel) or is_watched_channel):
                continue

            history = self.client.get_history(ch.id, oldest=oldest)
            for msg in history:
                subtype = msg.get("subtype")
                if subtype is not None and subtype not in ("file_share", "thread_broadcast"):
                    continue
                text = str(msg.get("text") or "")
                is_mention = bool(user_id and f"<@{user_id}>" in text)
                # Ignore self-authored DMs unless explicitly mentioning self
                if (
                    is_dm_channel
                    and user_id
                    and str(msg.get("user") or "") == user_id
                    and not is_mention
                ):
                    continue
                _add(
                    _message_to_item(
                        channel_id=ch.id,
                        channel_name=ch.name,
                        is_dm=is_dm_channel,
                        is_saved=False,
                        is_mention=is_mention,
                        message=msg,
                        config=self.config,
                        client=self.client,
                    )
                )

        return list(emitted.values())
