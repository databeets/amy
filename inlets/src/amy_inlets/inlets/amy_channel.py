"""Channel-locked #amy Slack drop-channel inlet with feedback and status sync."""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from amy_inlets.config import (
    DEFAULT_AMY_URGENT_KEYWORDS,
    ConfigError,
    InletsConfig,
    SlackAmyChannelConfig,
    resolve_secret,
)
from amy_inlets.dedup import CardPublisher, DedupStore
from amy_inlets.kaban_client import KabanClient, KabanError, KabanNotFoundError
from amy_inlets.models import InletItem, InletRunStats, sanitize_single_line
from amy_inlets.slack_backends import (
    McpAuthProvider,
    SlackBackendError,
    SlackChannelBackend,
    SlackMcpBackend,
    SlackWebApiBackend,
    has_static_authorization_header,
)
from amy_inlets.slack_snapshot import SlackPermalink, extract_linked_urls, parse_slack_permalink

if TYPE_CHECKING:
    from amy_inlets.mcp_oauth import McpOAuthManager, OAuthTokenStore

logger = logging.getLogger(__name__)

_ALLOWED_SUBTYPES: frozenset[str] = frozenset({"file_share", "thread_broadcast"})
_MRKDWN_TOKEN_RE = re.compile(r"<([^>]+)>")
_BARE_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_SENTENCE_END_RE = re.compile(r"[.!?](?:\s+|$)")
_SLACK_TS_RE = re.compile(r"^\d+(?:\.\d+)?$")
_MULTI_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ForwardedSlackMessage:
    """Normalized forwarded message attachment extracted from an #amy drop post."""

    url: str | None = None
    channel_id: str | None = None
    channel_name: str | None = None
    message_ts: str | None = None
    thread_ts: str | None = None
    author: str | None = None
    text: str = ""
    title: str | None = None


@dataclass(frozen=True)
class ParsedAmyChannelMessage:
    """Normalized owner intent, urgency classification, and forwarded Slack context."""

    title: str
    intent_text: str
    raw_text: str
    is_urgent: bool
    matched_urgent_keyword: str | None
    urgency: int
    forwarded_messages: tuple[ForwardedSlackMessage, ...]
    pasted_permalinks: tuple[SlackPermalink, ...]
    primary_original_url: str | None
    primary_original_permalink: SlackPermalink | None


@dataclass(frozen=True)
class AmyChannelSyncStats:
    """Summary of one completion/discard status-sync sweep."""

    checked: int = 0
    completed: int = 0
    discarded: int = 0
    still_open: int = 0
    errors: int = 0
    error_messages: tuple[str, ...] = ()


def _format_ts(ts_str: str) -> str:
    try:
        epoch = float(ts_str)
        return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (ValueError, OverflowError):
        return ts_str


def _render_mrkdwn_to_markdown(text: str) -> str:
    if not text:
        return ""

    def _replace(match: re.Match[str]) -> str:
        inner = match.group(1)
        if "|" in inner:
            target, label = inner.split("|", 1)
        else:
            target, label = inner, ""

        if target.startswith("@"):
            return f"@{label.strip() or target[1:]}"
        if target.startswith("#"):
            return f"#{label.strip() or target[1:]}"
        if target.startswith("!"):
            return f"@{label.strip() or target[1:]}"
        if target.startswith(("http://", "https://")):
            clean_url = html.unescape(target).strip()
            clean_label = html.unescape(label).strip()
            if clean_label and clean_label != clean_url:
                return f"[{clean_label}]({clean_url})"
            return clean_url
        if target.startswith("mailto:"):
            return label.strip() or target[len("mailto:") :]
        return match.group(0)

    return html.unescape(_MRKDWN_TOKEN_RE.sub(_replace, text))


def _strip_mrkdwn_urls_for_title(text: str) -> str:
    if not text:
        return ""

    def _replace(match: re.Match[str]) -> str:
        inner = match.group(1)
        if "|" in inner:
            target, label = inner.split("|", 1)
        else:
            target, label = inner, ""

        if target.startswith("@"):
            return f"@{label.strip() or target[1:]}"
        if target.startswith("#"):
            return f"#{label.strip() or target[1:]}"
        if target.startswith("!"):
            return f"@{label.strip() or target[1:]}"
        if target.startswith(("http://", "https://")):
            clean_label = html.unescape(label).strip()
            if clean_label and not clean_label.startswith(("http://", "https://")):
                return clean_label
            return ""
        if target.startswith("mailto:"):
            return label.strip() or target[len("mailto:") :]
        return match.group(0)

    without_tokens = html.unescape(_MRKDWN_TOKEN_RE.sub(_replace, text))

    def _strip_bare_slack_url(match: re.Match[str]) -> str:
        candidate = match.group(0).rstrip(".,;:!?'\")]}")
        try:
            parse_slack_permalink(candidate)
            return ""
        except ValueError:
            return match.group(0)

    return _BARE_URL_RE.sub(_strip_bare_slack_url, without_tokens)


def _strip_urls_for_urgency(text: str) -> str:
    no_tokens = _MRKDWN_TOKEN_RE.sub(
        lambda m: "" if m.group(1).startswith(("http://", "https://")) else m.group(0),
        text,
    )
    no_bare = _BARE_URL_RE.sub("", no_tokens)
    return _MULTI_SPACE_RE.sub(" ", html.unescape(no_bare)).strip()


def _first_sentence_or_line(text: str, *, max_len: int = 100) -> str:
    for raw_line in text.splitlines():
        line = _MULTI_SPACE_RE.sub(" ", raw_line).strip()
        if not line:
            continue
        if len(line) > max_len:
            for match in _SENTENCE_END_RE.finditer(line):
                end_pos = match.start() + 1
                if 15 <= end_pos <= max_len:
                    return line[:end_pos].strip()
        return sanitize_single_line(line, max_len=max_len, fallback="")
    return ""


def _detect_urgent_keyword(
    owner_text: str,
    urgent_keywords: Sequence[str],
) -> str | None:
    cleaned = _strip_urls_for_urgency(owner_text)
    if not cleaned:
        return None
    for kw in urgent_keywords:
        kw_clean = kw.strip()
        if not kw_clean:
            continue
        parts = [re.escape(part) for part in kw_clean.split()]
        pattern = re.compile(r"(?<!\w)" + r"\s+".join(parts) + r"(?!\w)", re.IGNORECASE)
        if pattern.search(cleaned):
            return kw_clean
    return None


def _parse_optional_permalink(raw_url: str | None) -> SlackPermalink | None:
    if not raw_url:
        return None
    try:
        return parse_slack_permalink(raw_url)
    except ValueError:
        return None


def _extract_forwarded_attachments(msg: Mapping[str, Any]) -> tuple[ForwardedSlackMessage, ...]:
    raw_attachments = msg.get("attachments")
    if not isinstance(raw_attachments, list):
        return ()

    forwarded: list[ForwardedSlackMessage] = []
    for att in raw_attachments:
        if not isinstance(att, Mapping):
            continue
        url: str | None = None
        for key in ("from_url", "original_url", "title_link"):
            candidate = att.get(key)
            if isinstance(candidate, str) and candidate.strip():
                cleaned = html.unescape(candidate.strip().strip("<>"))
                if cleaned.startswith(("http://", "https://")):
                    url = cleaned
                    break

        parsed_perm = _parse_optional_permalink(url)
        raw_ch = att.get("channel_id")
        channel_id = (
            parsed_perm.channel_id
            if parsed_perm is not None
            else (str(raw_ch).strip() if isinstance(raw_ch, str) and raw_ch.strip() else None)
        )
        raw_ts = att.get("ts")
        message_ts = (
            parsed_perm.message_ts
            if parsed_perm is not None
            else (str(raw_ts).strip() if isinstance(raw_ts, str) and raw_ts.strip() else None)
        )
        raw_thread_ts = att.get("thread_ts")
        thread_ts = (
            parsed_perm.thread_ts
            if parsed_perm is not None and parsed_perm.thread_ts
            else (
                str(raw_thread_ts).strip()
                if isinstance(raw_thread_ts, str) and raw_thread_ts.strip()
                else None
            )
        )

        raw_ch_name = att.get("channel_name")
        channel_name = (
            str(raw_ch_name).strip().lstrip("#")
            if isinstance(raw_ch_name, str) and raw_ch_name.strip()
            else None
        )
        author: str | None = None
        for key in ("author_name", "author_subname", "author_id", "service_name"):
            val = att.get(key)
            if isinstance(val, str) and val.strip():
                author = val.strip()
                break

        raw_att_text = att.get("text")
        if not isinstance(raw_att_text, str) or not raw_att_text.strip():
            raw_att_text = att.get("fallback")
        att_text = (
            _render_mrkdwn_to_markdown(raw_att_text).strip()
            if isinstance(raw_att_text, str)
            else ""
        )
        raw_title = att.get("title")
        att_title = (
            _render_mrkdwn_to_markdown(raw_title).strip()
            if isinstance(raw_title, str) and raw_title.strip()
            else None
        )

        if not (url or att_text or att_title):
            continue

        forwarded.append(
            ForwardedSlackMessage(
                url=url,
                channel_id=channel_id,
                channel_name=channel_name,
                message_ts=message_ts,
                thread_ts=thread_ts,
                author=author,
                text=att_text,
                title=att_title,
            )
        )
    return tuple(forwarded)


def parse_amy_channel_message(
    msg: Mapping[str, Any],
    *,
    urgent_keywords: Sequence[str] = DEFAULT_AMY_URGENT_KEYWORDS,
) -> ParsedAmyChannelMessage:
    """Parse an #amy Slack message into owner intent, urgency, and forwarded context."""
    raw_text = str(msg.get("text") or "")
    intent_text = _render_mrkdwn_to_markdown(raw_text).strip()

    forwarded = _extract_forwarded_attachments(msg)
    seen_urls: set[str] = {f.url for f in forwarded if f.url}

    pasted_permalinks: list[SlackPermalink] = []
    for url in extract_linked_urls(raw_text):
        perm = _parse_optional_permalink(url)
        if perm is not None and perm.url not in seen_urls:
            seen_urls.add(perm.url)
            pasted_permalinks.append(perm)

    matched_kw = _detect_urgent_keyword(raw_text, urgent_keywords)
    is_urgent = matched_kw is not None
    urgency = 3 if is_urgent else 1

    title = _first_sentence_or_line(_strip_mrkdwn_urls_for_title(raw_text), max_len=100)
    if not title and forwarded:
        first_fwd = forwarded[0]
        if first_fwd.title:
            title = _first_sentence_or_line(first_fwd.title, max_len=100)
        if not title and first_fwd.text:
            title = _first_sentence_or_line(first_fwd.text, max_len=100)
    if not title and pasted_permalinks:
        title = f"Slack message ({pasted_permalinks[0].channel_id})"
    if not title:
        title = "#amy drop item"

    primary_original_url: str | None = None
    primary_original_permalink: SlackPermalink | None = None

    for fwd in forwarded:
        if fwd.url and primary_original_url is None:
            primary_original_url = fwd.url
        perm = _parse_optional_permalink(fwd.url)
        if perm is None and fwd.channel_id and fwd.message_ts:
            perm = SlackPermalink(
                url=fwd.url or "",
                workspace="",
                channel_id=fwd.channel_id,
                message_ts=fwd.message_ts,
                thread_ts=fwd.thread_ts,
            )
        if perm is not None and primary_original_permalink is None:
            primary_original_permalink = perm

    if primary_original_url is None and pasted_permalinks:
        primary_original_url = pasted_permalinks[0].url
    if primary_original_permalink is None and pasted_permalinks:
        primary_original_permalink = pasted_permalinks[0]

    return ParsedAmyChannelMessage(
        title=title,
        intent_text=intent_text,
        raw_text=raw_text,
        is_urgent=is_urgent,
        matched_urgent_keyword=matched_kw,
        urgency=urgency,
        forwarded_messages=forwarded,
        pasted_permalinks=tuple(pasted_permalinks),
        primary_original_url=primary_original_url,
        primary_original_permalink=primary_original_permalink,
    )


def build_amy_channel_oauth_manager(
    config: SlackAmyChannelConfig,
    *,
    state_dir: Path | None = None,
    token_store: OAuthTokenStore | None = None,
    clock: Callable[[], float] | None = None,
) -> McpOAuthManager:
    """Build a configured `McpOAuthManager` for `slack_amy_channel` (`backend = 'mcp'`)."""
    if config.backend != "mcp":
        raise ConfigError("slack_amy_channel.backend must be 'mcp' to build MCP OAuth manager")
    if not config.mcp_url.strip():
        raise ConfigError("slack_amy_channel.mcp_url is required when backend = 'mcp'")

    from amy_inlets.mcp_oauth import McpOAuthManager, build_oauth_token_store

    effective_state_dir = state_dir or InletsConfig().state_dir
    active_store = (
        token_store
        if token_store is not None
        else build_oauth_token_store(config.oauth, state_dir=effective_state_dir)
    )
    if clock is not None:
        return McpOAuthManager(
            config.mcp_url,
            config.oauth,
            active_store,
            profile="slack-amy-channel",
            timeout=config.timeout_seconds,
            headers=config.mcp_headers,
            clock=clock,
        )
    return McpOAuthManager(
        config.mcp_url,
        config.oauth,
        active_store,
        profile="slack-amy-channel",
        timeout=config.timeout_seconds,
        headers=config.mcp_headers,
    )


def build_amy_channel_backend(
    config: SlackAmyChannelConfig,
    *,
    state_dir: Path | None = None,
    token_store: OAuthTokenStore | None = None,
    auth_provider: McpAuthProvider | None = None,
) -> SlackChannelBackend:
    """Build the configured SlackChannelBackend (`web_api` or `mcp`) locked to channel_id."""
    if not config.channel_id.strip():
        raise ConfigError("slack_amy_channel.channel_id is required")

    if config.backend == "mcp":
        if not config.mcp_url.strip():
            raise ConfigError("slack_amy_channel.mcp_url is required when backend = 'mcp'")
        token = resolve_secret(
            env_name=config.token_env,
            cmd=config.token_cmd,
            required=bool(config.token_env or config.token_cmd),
            label="slack_amy_channel.token",
        )
        static_auth_header = has_static_authorization_header(config.mcp_headers)
        active_auth_provider = auth_provider
        if (
            active_auth_provider is None
            and token is None
            and not static_auth_header
            and config.oauth.enabled is not False
        ):
            active_auth_provider = build_amy_channel_oauth_manager(
                config,
                state_dir=state_dir,
                token_store=token_store,
            )
        return SlackMcpBackend(
            config.mcp_url,
            allowed_channel_id=config.channel_id,
            token=token,
            headers=config.mcp_headers,
            tools=config.mcp,
            timeout=config.timeout_seconds,
            workspace_domain=config.workspace_domain,
            auth_provider=active_auth_provider,
            require_oauth=(config.oauth.enabled is True),
        )

    if config.backend == "web_api":
        token = resolve_secret(
            env_name=config.token_env,
            cmd=config.token_cmd,
            required=True,
            label="slack_amy_channel.token",
        )
        assert token is not None
        return SlackWebApiBackend(
            token,
            allowed_channel_id=config.channel_id,
            base_url=config.api_base_url,
            timeout=config.timeout_seconds,
            workspace_domain=config.workspace_domain,
        )

    raise ConfigError(f"unsupported slack_amy_channel.backend {config.backend!r}")


def build_kaban_card_url(base_web_url: str, board: str, card_id: str) -> str:
    """Build a clickable Kaban web UI card URL (`/boards/<board>/cards/<id>`)."""
    root = base_web_url.rstrip("/")
    return f"{root}/boards/{quote(board, safe='')}/cards/{quote(card_id, safe='')}"


class AmyChannelInlet:
    """Channel-locked #amy drop-channel inlet with emoji/thread feedback and status sync."""

    name = "amy_channel"

    def __init__(
        self,
        config: SlackAmyChannelConfig,
        *,
        backend: SlackChannelBackend,
        kaban_client: KabanClient | None = None,
        store: DedupStore | None = None,
        kaban_web_url: str | None = None,
    ) -> None:
        self.config = config
        self.backend = backend
        self.kaban_client = kaban_client
        self.store = store
        self.kaban_web_url = (config.kaban_web_url or kaban_web_url or "").strip().rstrip(
            "/"
        ) or None
        self.poll_interval_seconds = config.poll_interval_seconds
        self.last_sync_stats: AmyChannelSyncStats | None = None

    def _assert_locked_channel(self, channel_id: str) -> None:
        allowed = self.config.channel_id.strip()
        if not allowed or channel_id != allowed:
            raise PermissionError(
                f"AmyChannelInlet write blocked: channel {channel_id!r} != {allowed!r}"
            )

    def _reaction_names(self, msg: Mapping[str, Any]) -> set[str]:
        names: set[str] = set()
        raw_reactions = msg.get("reactions")
        if not isinstance(raw_reactions, list):
            return names
        for entry in raw_reactions:
            if not isinstance(entry, Mapping):
                continue
            count = entry.get("count")
            if isinstance(count, int) and count == 0:
                continue
            name = str(entry.get("name") or "").strip(":").strip()
            if name:
                names.add(name)
        return names

    def _is_eligible_message(self, msg: Mapping[str, Any], *, store: DedupStore | None) -> bool:
        ts = str(msg.get("ts") or "").strip()
        if not ts:
            return False

        if msg.get("bot_id"):
            return False

        subtype = msg.get("subtype")
        if subtype is not None and subtype not in _ALLOWED_SUBTYPES:
            return False

        thread_ts = str(msg.get("thread_ts") or "").strip()
        if thread_ts and thread_ts != ts:
            return False

        if self.config.allowed_user_ids:
            user_id = str(msg.get("user") or "").strip()
            if user_id not in self.config.allowed_user_ids:
                return False

        skip_emojis = {
            e
            for e in (
                self.config.processed_emoji.strip(": ").strip(),
                self.config.completed_emoji.strip(": ").strip(),
                self.config.discarded_emoji.strip(": ").strip(),
            )
            if e
        }
        if self._reaction_names(msg) & skip_emojis:
            return False

        dedup_key = f"slack-amy:{self.config.channel_id}:{ts}"
        return not (store is not None and store.has(dedup_key))

    def _fetch_eligible_messages(
        self,
        *,
        now: datetime | None,
        store: DedupStore | None,
    ) -> list[dict[str, Any]]:
        if not self.config.channel_id.strip():
            raise ConfigError("slack_amy_channel.channel_id must not be empty")

        oldest: str | None = None
        if self.config.lookback_hours > 0:
            current = now if now is not None else datetime.now(UTC)
            oldest_dt = current - timedelta(hours=self.config.lookback_hours)
            oldest = f"{oldest_dt.timestamp():.6f}"

        history = self.backend.get_channel_history(
            self.config.channel_id,
            oldest=oldest,
            limit=self.config.history_limit,
        )
        eligible = [m for m in history if self._is_eligible_message(m, store=store)]
        eligible.sort(
            key=lambda m: (
                (
                    0,
                    float(str(m.get("ts") or "0")),
                )
                if _SLACK_TS_RE.fullmatch(str(m.get("ts") or ""))
                else (1, 0.0)
            )
        )
        return eligible

    def _build_body(
        self,
        *,
        msg: Mapping[str, Any],
        parsed: ParsedAmyChannelMessage,
        amy_permalink: str,
        original_url: str | None,
        thread_replies: Sequence[Mapping[str, Any]],
    ) -> str:
        ts = str(msg.get("ts") or "")
        user_id = str(msg.get("user") or "unknown")
        lane = self.config.urgent_lane if parsed.is_urgent else self.config.default_lane
        priority_label = (
            f"Urgent (`{lane}`, urgency=3, matched={parsed.matched_urgent_keyword!r})"
            if parsed.is_urgent
            else f"Backlog (`{lane}`, urgency=1)"
        )

        lines: list[str] = [
            "## Intent",
            parsed.intent_text or "_(No owner comment provided.)_",
            "",
            f"- **Channel**: `{self.config.channel_id}` (`ts={ts}`)",
            f"- **Author**: `{user_id}`",
            f"- **Priority**: {priority_label}",
        ]

        if parsed.forwarded_messages:
            lines.extend(["", "## Forwarded Message"])
            for idx, fwd in enumerate(parsed.forwarded_messages):
                if idx > 0:
                    lines.append("")
                if fwd.title:
                    lines.append(f"- **Title**: {fwd.title}")
                if fwd.author:
                    lines.append(f"- **Author**: {fwd.author}")
                if fwd.channel_name and fwd.channel_id:
                    lines.append(f"- **Channel**: #{fwd.channel_name} (`{fwd.channel_id}`)")
                elif fwd.channel_name:
                    lines.append(f"- **Channel**: #{fwd.channel_name}")
                elif fwd.channel_id:
                    lines.append(f"- **Channel**: `{fwd.channel_id}`")
                if fwd.message_ts:
                    lines.append(
                        f"- **Timestamp**: `{_format_ts(fwd.message_ts)}` (`ts={fwd.message_ts}`)"
                    )
                if fwd.url:
                    lines.append(f"- **Original Link**: {fwd.url}")
                if fwd.text:
                    lines.append("")
                    for body_line in fwd.text.splitlines():
                        lines.append(f"> {body_line}" if body_line.strip() else ">")

        if thread_replies:
            lines.extend(["", "## Original Thread"])
            for reply in thread_replies[:30]:
                r_user = str(reply.get("user") or reply.get("bot_id") or "unknown")
                r_ts = str(reply.get("ts") or "")
                r_text = _render_mrkdwn_to_markdown(str(reply.get("text") or "")).strip()
                lines.append(f"- **{r_user}** (`{_format_ts(r_ts)}`, `ts={r_ts}`):")
                if r_text:
                    for r_line in r_text.splitlines():
                        lines.append(f"  > {r_line}" if r_line.strip() else "  >")
                else:
                    lines.append("  > _(empty message)_")

        lines.extend(["", "## Links"])
        if original_url:
            lines.append(f"- **Original Message**: {original_url}")
        lines.append(f"- **#amy Message**: {amy_permalink}")
        for perm in parsed.pasted_permalinks:
            if perm.url != original_url and perm.url != amy_permalink:
                lines.append(f"- **Referenced Slack Link**: {perm.url}")

        return "\n".join(lines).strip()

    def _message_to_item(self, msg: Mapping[str, Any]) -> tuple[InletItem, str]:
        ts = str(msg.get("ts") or "").strip()
        parsed = parse_amy_channel_message(msg, urgent_keywords=self.config.urgent_keywords)
        amy_permalink = self.backend.get_permalink(self.config.channel_id, ts)

        original_url = parsed.primary_original_url
        if (
            not original_url
            and parsed.primary_original_permalink is not None
            and parsed.primary_original_permalink.channel_id
            and parsed.primary_original_permalink.message_ts
        ):
            original_url = self.backend.get_permalink(
                parsed.primary_original_permalink.channel_id,
                parsed.primary_original_permalink.message_ts,
            )

        thread_replies: list[dict[str, Any]] = []
        if self.config.fetch_original_thread and parsed.primary_original_permalink is not None:
            perm = parsed.primary_original_permalink
            try:
                thread_replies = self.backend.get_thread_replies(
                    perm.channel_id, perm.effective_thread_ts
                )
            except (SlackBackendError, OSError, TimeoutError) as exc:
                logger.warning(
                    "Failed to fetch original thread replies for %s/%s: %s",
                    perm.channel_id,
                    perm.effective_thread_ts,
                    exc,
                )

        if self.config.source_link_mode == "amy_channel":
            source_url = amy_permalink
        else:
            # Both "original" and "both" prefer original permalink with #amy fallback
            source_url = original_url or amy_permalink

        target_lane = self.config.urgent_lane if parsed.is_urgent else self.config.default_lane
        body = self._build_body(
            msg=msg,
            parsed=parsed,
            amy_permalink=amy_permalink,
            original_url=original_url,
            thread_replies=thread_replies,
        )
        item = InletItem(
            external_ref=f"slack-amy:{self.config.channel_id}:{ts}",
            board=self.config.target_board,
            lane=target_lane,
            title=parsed.title,
            body=body,
            source=source_url,
            type=self.config.card_type,
            urgency=parsed.urgency,
            inlet=self.name,
        )
        return item, ts

    def poll(self, now: datetime | None = None) -> list[InletItem]:
        """Collect unprocessed #amy messages as normalized InletItems (read-only)."""
        eligible = self._fetch_eligible_messages(now=now, store=self.store)
        return [self._message_to_item(msg)[0] for msg in eligible]

    def _safe_add_reaction(self, channel_id: str, message_ts: str, emoji: str) -> bool:
        self._assert_locked_channel(channel_id)
        try:
            self.backend.add_reaction(channel_id, message_ts, emoji)
            return True
        except PermissionError:
            raise
        except Exception as exc:
            logger.warning(
                "Failed to add :%s: reaction on %s/%s: %s",
                emoji.strip(":"),
                channel_id,
                message_ts,
                exc,
            )
            return False

    def _safe_remove_reaction(self, channel_id: str, message_ts: str, emoji: str) -> bool:
        self._assert_locked_channel(channel_id)
        try:
            self.backend.remove_reaction(channel_id, message_ts, emoji)
            return True
        except PermissionError:
            raise
        except Exception as exc:
            logger.warning(
                "Failed to remove :%s: reaction on %s/%s: %s",
                emoji.strip(":"),
                channel_id,
                message_ts,
                exc,
            )
            return False

    def _safe_post_reply(self, channel_id: str, thread_ts: str, text: str) -> bool:
        self._assert_locked_channel(channel_id)
        try:
            self.backend.post_thread_reply(channel_id, thread_ts, text)
            return True
        except PermissionError:
            raise
        except Exception as exc:
            logger.warning(
                "Failed to post thread reply in %s/%s: %s",
                channel_id,
                thread_ts,
                exc,
            )
            return False

    def sync_card_statuses(
        self,
        *,
        kaban_client: KabanClient | None = None,
        store: DedupStore | None = None,
        dry_run: bool = False,
    ) -> AmyChannelSyncStats:
        """Sync completion/discarded Kaban card states back to #amy Slack reactions."""
        if not self.config.sync_status_reactions or dry_run:
            return AmyChannelSyncStats()

        client = kaban_client or self.kaban_client
        active_store = store or self.store
        if client is None or active_store is None:
            raise RuntimeError("kaban_client and store are required for sync_card_statuses")

        completed_lanes = {lane.strip() for lane in self.config.completed_lanes if lane.strip()}
        discarded_lanes = {lane.strip() for lane in self.config.discarded_lanes if lane.strip()}

        open_cards = [
            card
            for card in active_store.list_tracked_cards(status="open")
            if card.channel_id == self.config.channel_id
        ]

        checked = 0
        completed = 0
        discarded = 0
        still_open = 0
        errors = 0
        error_messages: list[str] = []

        for tracked in open_cards:
            checked += 1
            new_status: str | None = None
            current_lane: str | None = None

            try:
                card = client.get_card(tracked.board, tracked.card_id)
                current_lane = str(card.get("lane") or "").strip()
                if current_lane in completed_lanes:
                    new_status = "completed"
                elif current_lane in discarded_lanes:
                    new_status = "discarded"
                else:
                    still_open += 1
                    continue
            except KabanNotFoundError:
                new_status = "discarded"
            except (KabanError, TimeoutError, OSError) as exc:
                errors += 1
                error_messages.append(f"{tracked.board}/{tracked.card_id}: {exc}")
                logger.warning(
                    "Status sync failed fetching %s/%s: %s",
                    tracked.board,
                    tracked.card_id,
                    exc,
                )
                continue

            emoji = (
                self.config.completed_emoji
                if new_status == "completed"
                else self.config.discarded_emoji
            )
            added = self._safe_add_reaction(tracked.channel_id, tracked.message_ts, emoji)
            if not added:
                errors += 1
                error_messages.append(
                    f"{tracked.dedup_key}: failed to add :{emoji}: reaction on Slack"
                )
                continue

            if self.config.replace_processed_emoji:
                self._safe_remove_reaction(
                    tracked.channel_id, tracked.message_ts, self.config.processed_emoji
                )

            if self.config.reply_on_status_change:
                if new_status == "completed":
                    msg_text = (
                        f"Card **{tracked.card_id}** on `{tracked.board}` "
                        f"moved to `{current_lane}` (completed)."
                    )
                elif current_lane:
                    msg_text = (
                        f"Card **{tracked.card_id}** on `{tracked.board}` "
                        f"moved to `{current_lane}` (discarded)."
                    )
                else:
                    msg_text = (
                        f"Card **{tracked.card_id}** on `{tracked.board}` was deleted (discarded)."
                    )
                self._safe_post_reply(tracked.channel_id, tracked.message_ts, msg_text)

            active_store.update_tracked_card_status(tracked.dedup_key, new_status)
            if new_status == "completed":
                completed += 1
            else:
                discarded += 1

        return AmyChannelSyncStats(
            checked=checked,
            completed=completed,
            discarded=discarded,
            still_open=still_open,
            errors=errors,
            error_messages=tuple(error_messages),
        )

    def run_once(
        self,
        *,
        publisher: CardPublisher | None = None,
        dry_run: bool | None = None,
        now: datetime | None = None,
    ) -> InletRunStats:
        """Ingest new #amy messages into Kaban, send feedback, and sync card statuses."""
        if publisher is not None:
            active_publisher = publisher
            is_dry_run = publisher.dry_run if dry_run is None else dry_run
            active_client = publisher.client
            active_store = publisher.store
        else:
            if self.kaban_client is None or self.store is None:
                raise RuntimeError("AmyChannelInlet requires kaban_client and store (or publisher)")
            is_dry_run = bool(dry_run)
            active_client = self.kaban_client
            active_store = self.store
            active_publisher = CardPublisher(active_client, active_store, dry_run=is_dry_run)

        base_web_url = self.kaban_web_url or active_client.base_url
        eligible = self._fetch_eligible_messages(now=now, store=active_store)

        items_seen = len(eligible)
        cards_created = 0
        cards_skipped_local = 0
        cards_skipped_remote = 0
        dry_run_would_create = 0
        errors = 0
        error_messages: list[str] = []

        for msg in eligible:
            item, msg_ts = self._message_to_item(msg)
            batch_stats = active_publisher.publish_batch(self.name, [item])
            cards_created += batch_stats.cards_created
            cards_skipped_local += batch_stats.cards_skipped_local
            cards_skipped_remote += batch_stats.cards_skipped_remote
            dry_run_would_create += batch_stats.dry_run_would_create
            errors += batch_stats.errors
            if batch_stats.error:
                error_messages.append(batch_stats.error)

            if is_dry_run:
                continue

            seen = active_store.get(item.external_ref)
            card_id = seen.card_id if seen is not None else None

            if batch_stats.cards_skipped_remote == 1 and card_id:
                if active_store.get_tracked_card(item.external_ref) is None:
                    active_store.track_card(
                        dedup_key=item.external_ref,
                        channel_id=self.config.channel_id,
                        message_ts=msg_ts,
                        board=item.board,
                        card_id=card_id,
                        status="open",
                    )
                continue

            if batch_stats.cards_created != 1 or not card_id:
                continue

            active_store.track_card(
                dedup_key=item.external_ref,
                channel_id=self.config.channel_id,
                message_ts=msg_ts,
                board=item.board,
                card_id=card_id,
                status="open",
            )

            if self.config.react_on_create:
                self._safe_add_reaction(
                    self.config.channel_id,
                    msg_ts,
                    self.config.processed_emoji,
                )

            if self.config.reply_in_thread:
                lane_label = item.lane or self.config.default_lane
                card_url = build_kaban_card_url(base_web_url, item.board, card_id)
                reply_text = (
                    f"Created Kaban card **{card_id}** on `{item.board}` "
                    f"(`{lane_label}`): {item.title}\nLink: {card_url}"
                )
                self._safe_post_reply(self.config.channel_id, msg_ts, reply_text)

        sync_stats = self.sync_card_statuses(
            kaban_client=active_client,
            store=active_store,
            dry_run=is_dry_run,
        )
        self.last_sync_stats = sync_stats
        if sync_stats.errors > 0:
            errors += sync_stats.errors
            error_messages.extend(sync_stats.error_messages)

        summary_error: str | None = None
        if errors > 0:
            preview = "; ".join(error_messages[:3])
            if len(error_messages) > 3:
                preview += f" (+{len(error_messages) - 3} more)"
            summary_error = f"{errors} error(s): {preview}"

        return InletRunStats(
            inlet=self.name,
            items_seen=items_seen,
            cards_created=cards_created,
            cards_skipped_local=cards_skipped_local,
            cards_skipped_remote=cards_skipped_remote,
            dry_run_would_create=dry_run_would_create,
            errors=errors,
            error=summary_error,
        )


def build_amy_channel_inlet(
    config: InletsConfig,
    *,
    backend: SlackChannelBackend | None = None,
    kaban_client: KabanClient | None = None,
    store: DedupStore | None = None,
) -> AmyChannelInlet:
    """Construct an AmyChannelInlet from a loaded InletsConfig."""
    ac = config.slack_amy_channel
    active_backend = (
        backend
        if backend is not None
        else build_amy_channel_backend(ac, state_dir=config.state_dir)
    )
    web_url = ac.kaban_web_url or config.kaban.url
    return AmyChannelInlet(
        ac,
        backend=active_backend,
        kaban_client=kaban_client,
        store=store,
        kaban_web_url=web_url,
    )


__all__ = [
    "AmyChannelInlet",
    "AmyChannelSyncStats",
    "ForwardedSlackMessage",
    "ParsedAmyChannelMessage",
    "build_amy_channel_backend",
    "build_amy_channel_inlet",
    "build_amy_channel_oauth_manager",
    "build_kaban_card_url",
    "parse_amy_channel_message",
]
