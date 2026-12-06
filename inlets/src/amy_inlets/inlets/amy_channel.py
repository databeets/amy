"""Channel-locked #amy Slack drop-channel capture queue inlet."""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from amy_inlets.config import (
    ConfigError,
    InletsConfig,
    SlackAmyChannelConfig,
    resolve_secret,
)
from amy_inlets.dedup import CardPublisher, DedupStore
from amy_inlets.kaban_client import KabanClient
from amy_inlets.models import InletItem, InletRunStats, sanitize_body, sanitize_single_line
from amy_inlets.slack_backends import (
    McpAuthProvider,
    SlackBackendError,
    SlackChannelBackend,
    SlackMcpBackend,
    SlackWebApiBackend,
    has_static_authorization_header,
)

if TYPE_CHECKING:
    from amy_inlets.mcp_oauth import McpOAuthManager, OAuthTokenStore

logger = logging.getLogger(__name__)

_SLACK_TS_RE = re.compile(r"^\d+(?:\.\d+)?$")
_DISALLOWED_SUBTYPES: frozenset[str] = frozenset(
    {
        "channel_join",
        "channel_leave",
        "channel_topic",
        "channel_purpose",
        "channel_name",
        "channel_archive",
        "channel_unarchive",
        "pinned_item",
        "unpinned_item",
        "bot_message",
    }
)


def build_amy_channel_oauth_manager(
    config: SlackAmyChannelConfig,
    *,
    state_dir: Path | None = None,
    base_dir: Path | None = None,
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
            base_dir=base_dir,
            clock=clock,
        )
    return McpOAuthManager(
        config.mcp_url,
        config.oauth,
        active_store,
        profile="slack-amy-channel",
        timeout=config.timeout_seconds,
        headers=config.mcp_headers,
        base_dir=base_dir,
    )


def build_amy_channel_backend(
    config: SlackAmyChannelConfig,
    *,
    state_dir: Path | None = None,
    base_dir: Path | None = None,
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
            ref=config.token_ref,
            env_name=config.token_env,
            cmd=config.token_cmd,
            base_dir=base_dir,
            required=bool(config.token_ref or config.token_env or config.token_cmd),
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
                base_dir=base_dir,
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
            ref=config.token_ref,
            env_name=config.token_env,
            cmd=config.token_cmd,
            base_dir=base_dir,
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


def _ts_sort_key(msg: Mapping[str, Any]) -> tuple[int, float, str]:
    raw_ts = str(msg.get("ts") or "").strip()
    if _SLACK_TS_RE.fullmatch(raw_ts):
        return (0, float(raw_ts), raw_ts)
    return (1, 0.0, raw_ts)


def _format_attachment_verbatim(idx: int, att: Mapping[str, Any]) -> str:
    lines: list[str] = [f"### Attachment {idx}"]
    meta_keys = (
        "title",
        "author_name",
        "author_subname",
        "author_id",
        "service_name",
        "channel_name",
        "channel_id",
        "ts",
        "thread_ts",
        "from_url",
        "original_url",
        "title_link",
    )
    has_content = False
    for key in meta_keys:
        val = att.get(key)
        if isinstance(val, str) and val.strip():
            cleaned = sanitize_single_line(val, max_len=2048, fallback="")
            if cleaned:
                lines.append(f"- **{key}**: {cleaned}")
                has_content = True

    raw_fields = att.get("fields")
    if isinstance(raw_fields, list):
        for fld in raw_fields:
            if not isinstance(fld, Mapping):
                continue
            f_title = sanitize_single_line(str(fld.get("title") or ""), max_len=240, fallback="")
            f_val = str(fld.get("value") or "").strip()
            if f_title and f_val:
                lines.append(f"- **{f_title}**: {f_val}")
                has_content = True
            elif f_val:
                lines.append(f_val)
                has_content = True

    pretext = att.get("pretext")
    if isinstance(pretext, str) and pretext.strip():
        lines.append("")
        lines.append(pretext)
        has_content = True

    att_text = att.get("text")
    att_fallback = att.get("fallback")
    if isinstance(att_text, str) and att_text.strip():
        lines.append("")
        lines.append(att_text)
        has_content = True
    elif isinstance(att_fallback, str) and att_fallback.strip():
        lines.append("")
        lines.append(att_fallback)
        has_content = True

    if not has_content:
        lines.append(json.dumps(dict(att), ensure_ascii=False))
    return "\n".join(lines)


def _format_file_verbatim(idx: int, file_obj: Mapping[str, Any]) -> str:
    lines: list[str] = [f"### File {idx}"]
    has_content = False
    for key in ("title", "name", "mimetype", "permalink", "url_private"):
        val = file_obj.get(key)
        if isinstance(val, str) and val.strip():
            cleaned = sanitize_single_line(val, max_len=2048, fallback="")
            if cleaned:
                lines.append(f"- **{key}**: {cleaned}")
                has_content = True
    if not has_content:
        lines.append(json.dumps(dict(file_obj), ensure_ascii=False))
    return "\n".join(lines)


def _extract_blocks_verbatim(blocks: list[Any]) -> str:
    parts: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, Mapping):
            text_val = node.get("text")
            if isinstance(text_val, str) and text_val.strip():
                parts.append(text_val)
            elif isinstance(text_val, Mapping):
                _walk(text_val)
            for key in ("elements", "fields"):
                sub = node.get(key)
                if isinstance(sub, list):
                    for item in sub:
                        _walk(item)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(blocks)
    if parts:
        return "\n".join(parts)
    return json.dumps(blocks, ensure_ascii=False)


class AmyChannelInlet:
    """Channel-locked #amy Slack capture queue inlet."""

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

    def _watermark_key(self) -> str:
        return f"amy_channel:watermark:{self.config.channel_id}"

    def _dedup_key(self, message_ts: str) -> str:
        return f"slack-amy:{self.config.channel_id}:{message_ts}"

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

    def _has_capture_emoji(self, msg: Mapping[str, Any]) -> bool:
        capture_emoji = self.config.effective_capture_emoji
        return bool(capture_emoji and capture_emoji in self._reaction_names(msg))

    def _is_capturable_source(self, msg: Mapping[str, Any]) -> bool:
        ts = str(msg.get("ts") or "").strip()
        if not ts:
            return False
        if msg.get("bot_id"):
            return False
        subtype = msg.get("subtype")
        if isinstance(subtype, str) and subtype.strip() in _DISALLOWED_SUBTYPES:
            return False
        if self.config.allowed_user_ids:
            user_id = str(msg.get("user") or "").strip()
            if user_id not in self.config.allowed_user_ids:
                return False
        return True

    def _is_eligible_message(self, msg: Mapping[str, Any], *, store: DedupStore | None) -> bool:
        if not self._is_capturable_source(msg):
            return False
        if self._has_capture_emoji(msg):
            return False
        ts = str(msg.get("ts") or "").strip()
        dedup_key = self._dedup_key(ts)
        return not (store is not None and store.has(dedup_key))

    def _read_watermark(self, store: DedupStore | None) -> float | None:
        if store is None:
            return None
        raw = store.get_state(self._watermark_key())
        if raw is None:
            return None
        try:
            val = float(raw.strip())
        except ValueError:
            logger.warning("Ignoring non-numeric watermark %r for %s", raw, self._watermark_key())
            return None
        return val if math.isfinite(val) else None

    def _compute_oldest(self, *, now: datetime | None, watermark: float | None) -> str | None:
        if watermark is not None:
            return f"{max(0.0, watermark - self.config.watermark_overlap_seconds):.6f}"
        if self.config.lookback_hours > 0:
            current = now if now is not None else datetime.now(UTC)
            oldest_dt = current - timedelta(hours=self.config.lookback_hours)
            return f"{oldest_dt.timestamp():.6f}"
        return None

    def _fetch_history_messages(self, *, oldest: str | None) -> list[dict[str, Any]]:
        if not self.config.channel_id.strip():
            raise ConfigError("slack_amy_channel.channel_id must not be empty")

        messages_by_ts: dict[str, dict[str, Any]] = {}
        get_page = getattr(self.backend, "get_channel_history_page", None)

        if not callable(get_page):
            history = self.backend.get_channel_history(
                self.config.channel_id,
                oldest=oldest,
                limit=self.config.history_limit,
            )
            for msg in history:
                ts_str = str(msg.get("ts") or "").strip()
                if ts_str and ts_str not in messages_by_ts:
                    messages_by_ts[ts_str] = dict(msg)
        else:
            cursor: str | None = None
            latest: str | None = None
            seen_cursors: set[str] = set()
            prev_min_ts: float | None = None
            oldest_num = float(oldest) if oldest is not None else None
            max_pages = max(1, self.config.max_pages)

            for _ in range(max_pages):
                page = get_page(
                    self.config.channel_id,
                    oldest=oldest,
                    latest=latest,
                    cursor=cursor,
                    limit=self.config.history_limit,
                )
                page_min_ts: float | None = None
                page_min_ts_str: str | None = None
                for msg in page.messages:
                    ts_str = str(msg.get("ts") or "").strip()
                    if not ts_str:
                        continue
                    if ts_str not in messages_by_ts:
                        messages_by_ts[ts_str] = dict(msg)
                    if _SLACK_TS_RE.fullmatch(ts_str):
                        num_ts = float(ts_str)
                        if page_min_ts is None or num_ts < page_min_ts:
                            page_min_ts = num_ts
                            page_min_ts_str = ts_str

                next_cursor = (
                    page.next_cursor.strip()
                    if isinstance(page.next_cursor, str) and page.next_cursor.strip()
                    else None
                )
                if next_cursor is not None:
                    if next_cursor in seen_cursors:
                        break
                    seen_cursors.add(next_cursor)
                    cursor = next_cursor
                    continue

                if page.has_more and page.messages:
                    if page_min_ts is None or page_min_ts_str is None:
                        break
                    if prev_min_ts is not None and page_min_ts >= prev_min_ts:
                        break
                    if oldest_num is not None and page_min_ts <= oldest_num:
                        break
                    prev_min_ts = page_min_ts
                    latest = page_min_ts_str
                    cursor = None
                    continue

                break

        sorted_msgs = list(messages_by_ts.values())
        sorted_msgs.sort(key=_ts_sort_key)
        return sorted_msgs

    def _resolve_permalink(self, msg: Mapping[str, Any], ts: str) -> str | None:
        raw_perm = msg.get("permalink")
        if isinstance(raw_perm, str) and raw_perm.strip():
            return raw_perm.strip()
        try:
            fetched = self.backend.get_permalink(self.config.channel_id, ts)
        except (SlackBackendError, OSError, TimeoutError) as exc:
            logger.warning(
                "Failed to fetch permalink for %s/%s (%s); falling back",
                self.config.channel_id,
                ts,
                exc,
            )
            return None
        cleaned = fetched.strip() if isinstance(fetched, str) else ""
        return cleaned or None

    def _build_title(self, msg: Mapping[str, Any], ts: str) -> str:
        raw_text = str(msg.get("text") or "")
        for raw_line in raw_text.splitlines():
            candidate = sanitize_single_line(raw_line, max_len=120, fallback="")
            if candidate:
                return candidate
        return f"Slack capture ({self.config.channel_id} {ts})"

    def _build_message_snapshot(self, msg: Mapping[str, Any]) -> str:
        sections: list[str] = []
        raw_text = str(msg.get("text") or "")
        clean_text = sanitize_body(raw_text)
        if clean_text:
            sections.append(clean_text)

        raw_attachments = msg.get("attachments")
        if isinstance(raw_attachments, list):
            for idx, att in enumerate(raw_attachments, start=1):
                if isinstance(att, Mapping):
                    sections.append(_format_attachment_verbatim(idx, att))

        raw_files = msg.get("files")
        if isinstance(raw_files, list):
            for idx, file_obj in enumerate(raw_files, start=1):
                if isinstance(file_obj, Mapping):
                    sections.append(_format_file_verbatim(idx, file_obj))

        if not sections:
            raw_blocks = msg.get("blocks")
            if isinstance(raw_blocks, list) and raw_blocks:
                block_text = sanitize_body(_extract_blocks_verbatim(raw_blocks))
                if block_text:
                    sections.append(block_text)

        if not sections:
            return "_(empty message)_"
        return sanitize_body("\n\n".join(sections))

    def _build_body(
        self,
        *,
        msg: Mapping[str, Any],
        ts: str,
        permalink: str | None,
    ) -> str:
        author_id = str(msg.get("user") or msg.get("author_id") or "").strip() or "unknown"
        raw_author_name = msg.get("author_name")
        author_name = (
            sanitize_single_line(raw_author_name, max_len=200, fallback="")
            if isinstance(raw_author_name, str) and raw_author_name.strip()
            else ""
        )
        thread_ts = str(msg.get("thread_ts") or "").strip()

        lines: list[str] = [
            "## Slack Source Envelope",
            f"- **channel_id**: `{self.config.channel_id}`",
            f"- **message_ts**: `{ts}`",
            f"- **author_id**: `{author_id}`",
        ]
        if author_name:
            lines.append(f"- **author_name**: `{author_name}`")
        if thread_ts:
            lines.append(f"- **thread_ts**: `{thread_ts}`")
        if permalink:
            lines.append(f"- **permalink**: {permalink}")

        snapshot = self._build_message_snapshot(msg)
        lines.extend(["", "## Message Snapshot", snapshot])
        return sanitize_body("\n".join(lines))

    def _message_to_item(self, msg: Mapping[str, Any]) -> tuple[InletItem, str]:
        ts = str(msg.get("ts") or "").strip()
        permalink = self._resolve_permalink(msg, ts)
        title = self._build_title(msg, ts)
        body = self._build_body(msg=msg, ts=ts, permalink=permalink)
        source = permalink or f"slack://{self.config.channel_id}/{ts}"
        item = InletItem(
            external_ref=self._dedup_key(ts),
            board=self.config.target_board,
            lane=self.config.default_lane,
            title=title,
            body=body,
            source=source,
            type=self.config.card_type,
            urgency=None,
            inlet=self.name,
        )
        return item, ts

    def poll(self, now: datetime | None = None) -> list[InletItem]:
        """Collect unprocessed #amy messages as normalized InletItems (read-only)."""
        watermark = self._read_watermark(self.store)
        oldest = self._compute_oldest(now=now, watermark=watermark)
        history = self._fetch_history_messages(oldest=oldest)
        eligible = [m for m in history if self._is_eligible_message(m, store=self.store)]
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

    def run_once(
        self,
        *,
        publisher: CardPublisher | None = None,
        dry_run: bool | None = None,
        now: datetime | None = None,
    ) -> InletRunStats:
        """Capture #amy messages into Kaban, persist watermarks, and ack with emoji."""
        if publisher is not None:
            is_dry_run = publisher.dry_run if dry_run is None else dry_run
            active_store = publisher.store
            if is_dry_run and not publisher.dry_run:
                active_publisher = CardPublisher(publisher.client, active_store, dry_run=True)
            else:
                active_publisher = publisher
        else:
            if self.kaban_client is None or self.store is None:
                raise RuntimeError("AmyChannelInlet requires kaban_client and store (or publisher)")
            is_dry_run = bool(dry_run)
            active_store = self.store
            active_publisher = CardPublisher(self.kaban_client, active_store, dry_run=is_dry_run)

        if not self.config.channel_id.strip():
            raise ConfigError("slack_amy_channel.channel_id must not be empty")

        capture_emoji = self.config.effective_capture_emoji
        items_seen = 0
        cards_created = 0
        cards_skipped_local = 0
        cards_skipped_remote = 0
        dry_run_would_create = 0
        errors = 0
        error_messages: list[str] = []

        if not is_dry_run and self.config.react_on_create:
            pending_acks = active_store.list_pending_capture_acks(
                channel_id=self.config.channel_id
            )
            for ack in pending_acks:
                if self._safe_add_reaction(ack.channel_id, ack.message_ts, ack.ack_emoji):
                    active_store.mark_capture_acked(ack.dedup_key)
                else:
                    errors += 1
                    error_messages.append(
                        f"{ack.dedup_key}: failed to add :{ack.ack_emoji.strip(':')}: reaction"
                    )

        existing_wm = self._read_watermark(active_store)
        oldest = self._compute_oldest(now=now, watermark=existing_wm)
        messages = self._fetch_history_messages(oldest=oldest)

        contiguous_ok = True
        highest_contiguous_ts: str | None = None
        highest_contiguous_num: float | None = None

        def _advance_contiguous(ts_val: str) -> None:
            nonlocal highest_contiguous_ts, highest_contiguous_num
            if contiguous_ok and _SLACK_TS_RE.fullmatch(ts_val):
                num_val = float(ts_val)
                if highest_contiguous_num is None or num_val >= highest_contiguous_num:
                    highest_contiguous_ts = ts_val
                    highest_contiguous_num = num_val

        for msg in messages:
            msg_ts = str(msg.get("ts") or "").strip()
            if not self._is_capturable_source(msg):
                if msg_ts:
                    _advance_contiguous(msg_ts)
                continue

            dedup_key = self._dedup_key(msg_ts)
            has_emoji = self._has_capture_emoji(msg)
            if has_emoji:
                if (
                    not is_dry_run
                    and active_store.get_capture_ack(dedup_key) is not None
                    and not active_store.is_capture_acked(dedup_key)
                ):
                    active_store.mark_capture_acked(dedup_key)
                _advance_contiguous(msg_ts)
                continue

            if active_store.has(dedup_key) and (
                active_store.is_capture_acked(dedup_key)
                or active_store.get_capture_ack(dedup_key) is not None
                or not self.config.react_on_create
            ):
                _advance_contiguous(msg_ts)
                continue

            items_seen += 1
            item, msg_ts = self._message_to_item(msg)
            res = active_publisher.publish(item, inlet_name=self.name)

            if is_dry_run:
                if res.outcome == "dry_run":
                    dry_run_would_create += 1
                elif res.outcome == "skipped_local":
                    cards_skipped_local += 1
                elif res.outcome == "skipped_remote":
                    cards_skipped_remote += 1
                elif res.outcome == "error":
                    errors += 1
                    if res.error:
                        error_messages.append(res.error)
                continue

            if res.outcome == "error":
                errors += 1
                if res.error:
                    error_messages.append(res.error)
                contiguous_ok = False
                continue

            if res.outcome == "created":
                cards_created += 1
            elif res.outcome == "skipped_remote":
                cards_skipped_remote += 1
            elif res.outcome == "skipped_local":
                cards_skipped_local += 1

            if res.outcome in ("created", "skipped_remote", "skipped_local"):
                _advance_contiguous(msg_ts)
                already_acked = active_store.is_capture_acked(dedup_key)
                if not already_acked:
                    active_store.record_capture_ack(
                        dedup_key,
                        self.config.channel_id,
                        msg_ts,
                        item.board,
                        res.card_id or "",
                        capture_emoji,
                    )
                if has_emoji:
                    active_store.mark_capture_acked(dedup_key)
                elif self.config.react_on_create and not already_acked:
                    if self._safe_add_reaction(self.config.channel_id, msg_ts, capture_emoji):
                        active_store.mark_capture_acked(dedup_key)
                    else:
                        errors += 1
                        error_messages.append(
                            f"{dedup_key}: failed to add :{capture_emoji}: reaction"
                        )

        if (
            not is_dry_run
            and highest_contiguous_ts is not None
            and highest_contiguous_num is not None
        ):
            if existing_wm is None or highest_contiguous_num > existing_wm:
                active_store.set_state(self._watermark_key(), highest_contiguous_ts)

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
    base_dir = config.config_path.parent if config.config_path is not None else None
    active_backend = (
        backend
        if backend is not None
        else build_amy_channel_backend(ac, state_dir=config.state_dir, base_dir=base_dir)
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
    "build_amy_channel_backend",
    "build_amy_channel_inlet",
    "build_amy_channel_oauth_manager",
]
