"""Deterministic real-time Slack action stream, poller, Socket Mode normalizer, and dispatcher."""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from amy_inlets.config import ConfigError, InletsConfig, SlackRealtimeConfig
from amy_inlets.dedup import CardPublisher, DedupStore
from amy_inlets.inlets.slack import SlackApiClient, SlackApiError
from amy_inlets.kaban_client import KabanClient
from amy_inlets.models import InletItem, sanitize_single_line
from amy_inlets.slack_snapshot import (
    SlackPermalink,
    SlackThreadSnapshot,
    SlackTransport,
    fetch_thread_snapshot,
)

logger = logging.getLogger(__name__)

VALID_SLACK_ACTIONS: frozenset[str] = frozenset({"capture_now", "park", "vip_signal"})
_ALLOWED_SUBTYPES: frozenset[str] = frozenset({"file_share", "thread_broadcast"})

UrlLauncher = Callable[[str], None]
FallbackNotifier = Callable[[str, str, str], None]
SnapshotFetcher = Callable[[SlackTransport | None, SlackPermalink | str], SlackThreadSnapshot]


@dataclass(frozen=True)
class SlackActionRecord:
    """Fixed, replayable deterministic action record emitted by the real-time Slack inlet."""

    action: str
    channel_id: str
    message_ts: str
    thread_ts: str | None
    permalink: str
    triggering_user: str
    sender_user: str
    event_time: str
    text_preview: str
    emoji: str | None

    def __post_init__(self) -> None:
        if self.action not in VALID_SLACK_ACTIONS:
            expected = sorted(VALID_SLACK_ACTIONS)
            raise ValueError(f"Invalid Slack action {self.action!r}; expected one of {expected}")
        if not self.channel_id:
            raise ValueError("SlackActionRecord.channel_id must not be empty")
        if not self.message_ts:
            raise ValueError("SlackActionRecord.message_ts must not be empty")

    @property
    def dedup_key(self) -> str:
        """Deterministic deduplication key ensuring one record per (action, channel, message)."""
        return f"slack-action:{self.action}:{self.channel_id}:{self.message_ts}"

    def to_dict(self) -> dict[str, Any]:
        """Serialize record fields to a JSON-compatible dictionary."""
        return {
            "action": self.action,
            "channel_id": self.channel_id,
            "message_ts": self.message_ts,
            "thread_ts": self.thread_ts,
            "permalink": self.permalink,
            "triggering_user": self.triggering_user,
            "sender_user": self.sender_user,
            "event_time": self.event_time,
            "text_preview": self.text_preview,
            "emoji": self.emoji,
        }

    def to_json(self) -> str:
        """Serialize record as a single compact JSON line."""
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SlackActionRecord:
        """Deserialize and validate a SlackActionRecord from a JSON mapping."""
        if not isinstance(data, Mapping):
            raise ValueError("SlackActionRecord payload must be a mapping")

        def _req_str(key: str) -> str:
            val = data.get(key)
            if not isinstance(val, str):
                raise ValueError(f"SlackActionRecord.{key} must be a string")
            return val

        def _opt_str(key: str) -> str | None:
            val = data.get(key)
            if val is None:
                return None
            if not isinstance(val, str):
                raise ValueError(f"SlackActionRecord.{key} must be a string or null")
            return val

        return cls(
            action=_req_str("action"),
            channel_id=_req_str("channel_id"),
            message_ts=_req_str("message_ts"),
            thread_ts=_opt_str("thread_ts"),
            permalink=_req_str("permalink"),
            triggering_user=_req_str("triggering_user"),
            sender_user=_req_str("sender_user"),
            event_time=_req_str("event_time"),
            text_preview=_req_str("text_preview"),
            emoji=_opt_str("emoji"),
        )


@dataclass(frozen=True)
class ActionDispatchResult:
    """Outcome of dispatching a single SlackActionRecord."""

    record: SlackActionRecord
    status: str  # "dispatched" | "skipped_duplicate" | "dry_run" | "error"
    detail: str = ""
    card_id: str | None = None
    error: str | None = None


@dataclass
class SlackRealtimeRunStats:
    """Aggregated summary for a poll batch or action-log replay."""

    records_seen: int = 0
    dispatched: int = 0
    skipped_duplicate: int = 0
    dry_run_would_dispatch: int = 0
    errors: int = 0
    by_action: dict[str, int] = field(default_factory=dict)
    error_messages: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.errors == 0

    def record_outcome(self, outcome: ActionDispatchResult) -> None:
        self.records_seen += 1
        if outcome.status == "dispatched":
            self.dispatched += 1
            self.by_action[outcome.record.action] = self.by_action.get(outcome.record.action, 0) + 1
        elif outcome.status == "skipped_duplicate":
            self.skipped_duplicate += 1
        elif outcome.status == "dry_run":
            self.dry_run_would_dispatch += 1
            self.by_action[outcome.record.action] = self.by_action.get(outcome.record.action, 0) + 1
        elif outcome.status == "error":
            self.errors += 1
            if outcome.error:
                self.error_messages.append(f"{outcome.record.dedup_key}: {outcome.error}")


def default_action_log_path(config: InletsConfig) -> Path:
    """Resolve the append-only JSONL action stream path."""
    if config.slack_realtime.action_log_path:
        return Path(config.slack_realtime.action_log_path)
    return config.state_dir / "slack-actions.jsonl"


def load_vip_user_ids(config: SlackRealtimeConfig) -> frozenset[str]:
    """Load deduplicated VIP Slack user IDs from inline config and optional file."""
    ids: set[str] = {uid.strip() for uid in config.vip_user_ids if uid.strip()}
    if config.vip_users_file:
        vip_path = Path(config.vip_users_file)
        if not vip_path.is_file():
            raise ConfigError(f"slack_realtime.vip_users_file not found: {vip_path}")
        try:
            raw_text = vip_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(
                f"failed to read slack_realtime.vip_users_file {vip_path}: {exc.strerror}"
            ) from None
        for line in raw_text.splitlines():
            cleaned = line.split("#", 1)[0].strip()
            if cleaned:
                ids.add(cleaned)
    return frozenset(ids)


def _slack_ts_to_iso(ts_str: str, *, fallback_now: datetime | None = None) -> str:
    if ts_str:
        try:
            epoch = float(ts_str)
            return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, OverflowError):
            pass
    current = fallback_now if fallback_now is not None else datetime.now(UTC)
    return current.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fallback_permalink(
    channel_id: str,
    message_ts: str,
    thread_ts: str | None = None,
    *,
    workspace_domain: str | None = None,
) -> str:
    ts_digits = message_ts.replace(".", "")
    host = f"{workspace_domain}.slack.com" if workspace_domain else "slack.com"
    url = f"https://{host}/archives/{channel_id}/p{ts_digits}"
    if thread_ts and thread_ts != message_ts:
        url += "?" + urlencode({"thread_ts": thread_ts})
    return url


def _resolve_permalink(
    channel_id: str,
    message_ts: str,
    thread_ts: str | None,
    *,
    explicit_permalink: Any = None,
    client: SlackApiClient | None = None,
    workspace_domain: str | None = None,
) -> str:
    if isinstance(explicit_permalink, str) and explicit_permalink.strip():
        return explicit_permalink.strip()
    if client is not None:
        fetched = client.get_permalink(channel_id, message_ts)
        if fetched:
            return fetched
    return _fallback_permalink(channel_id, message_ts, thread_ts, workspace_domain=workspace_domain)


def _clean_preview(text: str) -> str:
    return sanitize_single_line(text, max_len=160, fallback="(Slack message)")


def _emoji_matches(raw_emoji: str, configured_emoji: str) -> bool:
    return raw_emoji.strip(":") == configured_emoji.strip(":")


def handle_realtime_envelope(
    payload: Mapping[str, Any],
    config: SlackRealtimeConfig,
    *,
    client: SlackApiClient | None = None,
    vip_user_ids: AbstractSet[str] | None = None,
    now: datetime | None = None,
) -> SlackActionRecord | None:
    """Normalize a Socket Mode envelope or Events API payload into a SlackActionRecord."""
    inner: Mapping[str, Any] = payload
    raw_inner = payload.get("payload")
    if isinstance(raw_inner, Mapping):
        inner = raw_inner

    raw_event = inner.get("event")
    event: Mapping[str, Any] = raw_event if isinstance(raw_event, Mapping) else inner
    event_type = str(event.get("type") or "")
    if not event_type:
        return None

    team_domain_raw = inner.get("team_domain") or payload.get("team_domain")
    team_domain = str(team_domain_raw).strip() if isinstance(team_domain_raw, str) else None
    if team_domain == "":
        team_domain = None

    if event_type == "reaction_added":
        self_uid = config.self_user_id.strip()
        reacting_user = str(event.get("user") or "")
        # Strict self-user reaction filter: ONLY reactions by self_user_id count.
        if not self_uid or reacting_user != self_uid:
            return None

        raw_item = event.get("item")
        if not isinstance(raw_item, Mapping):
            return None
        item_type = raw_item.get("type")
        if item_type not in (None, "message"):
            return None

        emoji = str(event.get("reaction") or "").strip(":")
        if not emoji:
            return None
        if _emoji_matches(emoji, config.capture_emoji):
            action = "capture_now"
        elif _emoji_matches(emoji, config.park_emoji):
            action = "park"
        else:
            return None

        channel_id = str(raw_item.get("channel") or "")
        message_ts = str(raw_item.get("ts") or "")
        if not channel_id or not message_ts:
            return None

        raw_thread_ts = raw_item.get("thread_ts") or event.get("thread_ts")
        thread_ts = str(raw_thread_ts) if raw_thread_ts else None
        sender_user = str(event.get("item_user") or raw_item.get("user") or "")
        raw_text = str(raw_item.get("text") or event.get("text") or "")
        permalink = _resolve_permalink(
            channel_id,
            message_ts,
            thread_ts,
            explicit_permalink=raw_item.get("permalink") or event.get("permalink"),
            client=client,
            workspace_domain=team_domain,
        )
        event_ts = str(event.get("event_ts") or message_ts)
        return SlackActionRecord(
            action=action,
            channel_id=channel_id,
            message_ts=message_ts,
            thread_ts=thread_ts,
            permalink=permalink,
            triggering_user=reacting_user,
            sender_user=sender_user,
            event_time=_slack_ts_to_iso(event_ts, fallback_now=now),
            text_preview=_clean_preview(raw_text)
            if raw_text.strip()
            else f":{emoji}: on {channel_id}",
            emoji=emoji,
        )

    if event_type in ("message", "app_mention"):
        if event_type == "message":
            subtype = event.get("subtype")
            if subtype is not None and subtype not in _ALLOWED_SUBTYPES:
                return None

        sender = str(event.get("user") or "")
        self_uid = config.self_user_id.strip()
        if not sender or (self_uid and sender == self_uid):
            return None

        vips = vip_user_ids if vip_user_ids is not None else load_vip_user_ids(config)
        if sender not in vips:
            return None

        channel_id = str(event.get("channel") or "")
        message_ts = str(event.get("ts") or "")
        if not channel_id or not message_ts:
            return None

        text = str(event.get("text") or "")
        if event_type == "message":
            channel_type = str(event.get("channel_type") or "")
            is_dm = channel_type in ("im", "mpim") or channel_id.startswith("D")
            is_mention = bool(self_uid and f"<@{self_uid}>" in text)
            if not (is_dm or is_mention):
                return None

        raw_thread_ts = event.get("thread_ts")
        thread_ts = str(raw_thread_ts) if raw_thread_ts else None
        permalink = _resolve_permalink(
            channel_id,
            message_ts,
            thread_ts,
            explicit_permalink=event.get("permalink"),
            client=client,
            workspace_domain=team_domain,
        )
        event_ts = str(event.get("event_ts") or message_ts)
        return SlackActionRecord(
            action="vip_signal",
            channel_id=channel_id,
            message_ts=message_ts,
            thread_ts=thread_ts,
            permalink=permalink,
            triggering_user=sender,
            sender_user=sender,
            event_time=_slack_ts_to_iso(event_ts, fallback_now=now),
            text_preview=_clean_preview(text),
            emoji=None,
        )

    return None


class SlackRealtimePoller:
    """Strictly read-only Slack Web API poller emitting normalized SlackActionRecords."""

    def __init__(
        self,
        config: SlackRealtimeConfig,
        token: str = "",
        *,
        client: SlackApiClient | None = None,
    ) -> None:
        self.config = config
        self.client = client or SlackApiClient(token, base_url=config.api_base_url)
        self._resolved_self_user_id: str | None = (
            config.self_user_id.strip() if config.self_user_id.strip() else None
        )
        self._last_dm_ts: float | None = None

    def _resolve_self_user_id(self) -> str:
        if self._resolved_self_user_id:
            return self._resolved_self_user_id
        try:
            auth = self.client.auth_test()
        except SlackApiError:
            return ""
        uid = auth.get("user_id")
        if isinstance(uid, str) and uid.strip():
            self._resolved_self_user_id = uid.strip()
            return self._resolved_self_user_id
        return ""

    def _reaction_actions_for_message(
        self,
        channel_id: str,
        msg: Mapping[str, Any],
        self_uid: str,
        now: datetime,
    ) -> list[SlackActionRecord]:
        ts = str(msg.get("ts") or "")
        if not channel_id or not ts:
            return []
        raw_reactions = msg.get("reactions")
        if not isinstance(raw_reactions, list):
            return []

        thread_ts = str(msg.get("thread_ts") or "") or None
        sender_user = str(msg.get("user") or msg.get("username") or msg.get("bot_id") or "")
        text = str(msg.get("text") or "")
        permalink = _resolve_permalink(
            channel_id,
            ts,
            thread_ts,
            explicit_permalink=msg.get("permalink"),
            client=self.client,
        )

        matched: list[SlackActionRecord] = []
        for reaction in raw_reactions:
            if not isinstance(reaction, Mapping):
                continue
            emoji = str(reaction.get("name") or "").strip(":")
            if not emoji:
                continue
            users = reaction.get("users")
            reacted_by_self = (isinstance(users, list) and self_uid in users) or reaction.get(
                "user"
            ) == self_uid
            if not reacted_by_self:
                continue

            if _emoji_matches(emoji, self.config.capture_emoji):
                action = "capture_now"
            elif _emoji_matches(emoji, self.config.park_emoji):
                action = "park"
            else:
                continue

            matched.append(
                SlackActionRecord(
                    action=action,
                    channel_id=channel_id,
                    message_ts=ts,
                    thread_ts=thread_ts,
                    permalink=permalink,
                    triggering_user=self_uid,
                    sender_user=sender_user,
                    event_time=_slack_ts_to_iso(ts, fallback_now=now),
                    text_preview=_clean_preview(text),
                    emoji=emoji,
                )
            )
        return matched

    def poll(self, now: datetime | None = None) -> list[SlackActionRecord]:
        """Poll `reactions.list` and recent VIP DMs/MPIMs into deterministic SlackActionRecords."""
        current = now if now is not None else datetime.now(UTC)
        self_uid = self._resolve_self_user_id()
        vip_ids = load_vip_user_ids(self.config)

        records: dict[str, SlackActionRecord] = {}

        def _add(rec: SlackActionRecord) -> None:
            records.setdefault(rec.dedup_key, rec)

        # 1. Self reactions across all accessible channels/DMs
        if self_uid:
            for item in self.client.list_reactions(self_uid):
                if item.get("type") != "message":
                    continue
                channel_id = str(item.get("channel") or "")
                msg = item.get("message")
                if not channel_id or not isinstance(msg, Mapping):
                    continue
                for rec in self._reaction_actions_for_message(channel_id, msg, self_uid, current):
                    _add(rec)

        # 2. Recent DMs / MPIMs from VIP senders
        if vip_ids:
            if self._last_dm_ts is None:
                oldest = (current - timedelta(seconds=self.config.lookback_seconds)).timestamp()
            else:
                oldest = max(0.0, self._last_dm_ts - 60.0)

            max_seen_ts = self._last_dm_ts or current.timestamp()
            conversations = self.client.list_conversations(types="im,mpim")
            for ch in conversations:
                if not (ch.is_im or ch.is_mpim):
                    continue
                for msg in self.client.get_history(ch.id, oldest=oldest):
                    ts = str(msg.get("ts") or "")
                    with contextlib.suppress(ValueError):
                        max_seen_ts = max(max_seen_ts, float(ts))
                    subtype = msg.get("subtype")
                    if subtype is not None and subtype not in _ALLOWED_SUBTYPES:
                        continue
                    sender = str(msg.get("user") or "")
                    if not sender or (self_uid and sender == self_uid) or sender not in vip_ids:
                        continue
                    thread_ts = str(msg.get("thread_ts") or "") or None
                    permalink = _resolve_permalink(
                        ch.id,
                        ts,
                        thread_ts,
                        explicit_permalink=msg.get("permalink"),
                        client=self.client,
                    )
                    _add(
                        SlackActionRecord(
                            action="vip_signal",
                            channel_id=ch.id,
                            message_ts=ts,
                            thread_ts=thread_ts,
                            permalink=permalink,
                            triggering_user=sender,
                            sender_user=sender,
                            event_time=_slack_ts_to_iso(ts, fallback_now=current),
                            text_preview=_clean_preview(str(msg.get("text") or "")),
                            emoji=None,
                        )
                    )
            self._last_dm_ts = max_seen_ts

        return list(records.values())


def build_capture_url(record: SlackActionRecord) -> str:
    """Build `amy://capture?...` URL scheme payload for a capture_now action."""
    params = {
        "link": record.permalink,
        "channel": record.channel_id,
        "ts": record.message_ts,
        "preview": sanitize_single_line(record.text_preview, max_len=140, fallback=""),
    }
    return "amy://capture?" + urlencode(params, quote_via=quote)


def build_notify_url(record: SlackActionRecord) -> str:
    """Build `amy://notify?...` URL scheme payload for a vip_signal action."""
    title = f"VIP Slack message ({record.sender_user})"
    params = {
        "title": sanitize_single_line(title, max_len=120, fallback="VIP Slack message"),
        "body": sanitize_single_line(record.text_preview, max_len=200, fallback=""),
        "link": record.permalink,
    }
    return "amy://notify?" + urlencode(params, quote_via=quote)


def _default_url_launcher(url: str) -> None:
    cmd = ["open", url] if sys.platform == "darwin" else ["xdg-open", url]
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=10)


def _escape_applescript_string(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _default_osascript_notifier(title: str, body: str, link: str) -> None:
    _ = link
    escaped_title = _escape_applescript_string(sanitize_single_line(title, max_len=120))
    escaped_body = _escape_applescript_string(sanitize_single_line(body, max_len=200))
    script = f'display notification "{escaped_body}" with title "{escaped_title}"'
    subprocess.run(
        ["osascript", "-e", script],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )


class SlackActionDispatcher:
    """Deterministic action executor with DedupStore idempotency and JSONL audit log."""

    def __init__(
        self,
        config: SlackRealtimeConfig,
        store: DedupStore,
        *,
        kaban_client: KabanClient | None = None,
        slack_client: SlackApiClient | None = None,
        action_log_path: Path | None = None,
        dry_run: bool = False,
        url_launcher: UrlLauncher | None = None,
        fallback_notifier: FallbackNotifier | None = None,
        snapshot_fetcher: SnapshotFetcher | None = None,
        osascript_fallback: bool | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.kaban_client = kaban_client
        self.slack_client = slack_client
        self.action_log_path = action_log_path
        self.dry_run = dry_run
        self._url_launcher: UrlLauncher = url_launcher or _default_url_launcher
        self._fallback_notifier = fallback_notifier
        self._snapshot_fetcher = snapshot_fetcher
        self._osascript_fallback = (
            config.osascript_fallback if osascript_fallback is None else osascript_fallback
        )
        self._dry_run_seen: set[str] = set()
        self._user_cache: dict[str, str] = {}

    def _fetch_snapshot(self, record: SlackActionRecord) -> SlackThreadSnapshot:
        target: SlackPermalink | str = record.permalink or SlackPermalink(
            url=_fallback_permalink(record.channel_id, record.message_ts, record.thread_ts),
            workspace="slack",
            channel_id=record.channel_id,
            message_ts=record.message_ts,
            thread_ts=record.thread_ts,
        )
        if self._snapshot_fetcher is not None:
            return self._snapshot_fetcher(self.slack_client, target)
        if self.slack_client is None:
            raise SlackApiError("Slack client is required to fetch thread snapshot for park action")
        return fetch_thread_snapshot(
            self.slack_client,
            target,
            doc_fetch_cmd=self.config.doc_fetch_cmd,
            user_cache=self._user_cache,
        )

    def _build_parked_item(
        self, record: SlackActionRecord, snapshot: SlackThreadSnapshot
    ) -> InletItem:
        target_msg = next(
            (m for m in snapshot.messages if m.ts == record.message_ts),
            snapshot.messages[0] if snapshot.messages else None,
        )
        preview = (
            target_msg.text
            if target_msg is not None and target_msg.text.strip()
            else record.text_preview
        )
        title_snippet = sanitize_single_line(preview, max_len=110, fallback=record.channel_id)
        title = f"Parked Slack: {title_snippet}"

        sender_label = (
            target_msg.author
            if target_msg is not None and target_msg.author
            else (record.sender_user or "unknown")
        )
        trigger_emoji = record.emoji or self.config.park_emoji
        header_lines = [
            "_Parked silently via Slack reaction for later context review._",
            "",
            f"- **Channel**: `{record.channel_id}`",
            f"- **Sender**: {sender_label}",
            f"- **Triggered By**: `{record.triggering_user}` (`:{trigger_emoji}:`)",
            f"- **Captured At**: `{record.event_time}`",
            "",
            snapshot.render_markdown(),
        ]
        return InletItem(
            external_ref=f"slack-park:{record.channel_id}:{record.message_ts}",
            board=self.config.target_board,
            lane=self.config.park_lane,
            title=title,
            body="\n".join(header_lines),
            source=record.permalink or None,
            type="duty:parked",
            inlet="slack_realtime",
        )

    def _append_action_log(self, record: SlackActionRecord) -> None:
        if self.action_log_path is None:
            return
        self.action_log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.action_log_path.open("a", encoding="utf-8") as fh:
            fh.write(record.to_json() + "\n")

    def _dispatch_vip_notify(self, record: SlackActionRecord) -> str:
        notify_url = build_notify_url(record)
        try:
            self._url_launcher(notify_url)
            return notify_url
        except (OSError, subprocess.SubprocessError) as exc:
            if self._fallback_notifier is not None:
                title = f"VIP Slack message ({record.sender_user})"
                self._fallback_notifier(title, record.text_preview, record.permalink)
                return "fallback_notifier"
            if self._osascript_fallback and sys.platform == "darwin":
                title = f"VIP Slack message ({record.sender_user})"
                _default_osascript_notifier(title, record.text_preview, record.permalink)
                return "osascript"
            raise exc

    def dispatch(
        self, record: SlackActionRecord, *, append_log: bool = True
    ) -> ActionDispatchResult:
        """Execute a single SlackActionRecord idempotently."""
        if self.store.has(record.dedup_key):
            logger.debug("Skipping duplicate Slack action: %s", record.dedup_key)
            return ActionDispatchResult(record=record, status="skipped_duplicate")

        if self.dry_run:
            if record.dedup_key in self._dry_run_seen:
                return ActionDispatchResult(record=record, status="skipped_duplicate")
            self._dry_run_seen.add(record.dedup_key)
            if record.action == "capture_now":
                detail = build_capture_url(record)
            elif record.action == "vip_signal":
                detail = build_notify_url(record)
            else:
                detail = (
                    f"board={self.config.target_board} lane={self.config.park_lane} "
                    f"external_ref=slack-park:{record.channel_id}:{record.message_ts}"
                )
            logger.info("[DRY-RUN] Would dispatch %s: %s", record.dedup_key, detail)
            return ActionDispatchResult(record=record, status="dry_run", detail=detail)

        board_label = self.config.target_board
        card_id: str | None = None
        detail = ""

        try:
            if record.action == "capture_now":
                detail = build_capture_url(record)
                self._url_launcher(detail)
                board_label = "amy-capture"

            elif record.action == "park":
                if self.kaban_client is None:
                    raise RuntimeError("KabanClient is required to dispatch park action")
                snapshot = self._fetch_snapshot(record)
                item = self._build_parked_item(record, snapshot)
                publisher = CardPublisher(self.kaban_client, self.store, dry_run=False)
                stats = publisher.publish_batch("slack_realtime", [item])
                if stats.errors > 0:
                    raise RuntimeError(stats.error or "failed to publish parked Kaban card")
                seen = self.store.get(item.external_ref)
                card_id = seen.card_id if seen is not None else None
                detail = item.external_ref

            elif record.action == "vip_signal":
                detail = self._dispatch_vip_notify(record)
                board_label = "amy-notify"

        except Exception as exc:
            logger.warning("Failed to dispatch %s: %s", record.dedup_key, exc)
            return ActionDispatchResult(
                record=record,
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )

        self.store.record(
            record.dedup_key,
            board_label,
            card_id,
            "slack_realtime",
            sanitize_single_line(record.text_preview, fallback=record.action),
        )
        if append_log:
            self._append_action_log(record)

        logger.info("Dispatched %s (%s)", record.dedup_key, detail)
        return ActionDispatchResult(
            record=record,
            status="dispatched",
            detail=detail,
            card_id=card_id,
        )

    def dispatch_batch(
        self, records: Sequence[SlackActionRecord], *, append_log: bool = True
    ) -> SlackRealtimeRunStats:
        """Dispatch a sequence of SlackActionRecords and summarize outcomes."""
        stats = SlackRealtimeRunStats()
        for record in records:
            stats.record_outcome(self.dispatch(record, append_log=append_log))
        return stats


def replay_action_log(
    jsonl_path: str | Path, dispatcher: SlackActionDispatcher
) -> SlackRealtimeRunStats:
    """Replay recorded JSONL SlackActionRecords deterministically through `dispatcher`."""
    source_path = Path(jsonl_path)
    if not source_path.is_file():
        raise FileNotFoundError(f"Slack action log not found: {source_path}")

    same_as_target = (
        dispatcher.action_log_path is not None
        and source_path.resolve() == dispatcher.action_log_path.resolve()
    )
    stats = SlackRealtimeRunStats()

    with source_path.open("r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                raw_obj = json.loads(stripped)
                record = SlackActionRecord.from_dict(raw_obj)
            except (ValueError, TypeError) as exc:
                raise ValueError(
                    f"Invalid action record at {source_path}:{line_no}: {exc}"
                ) from exc
            outcome = dispatcher.dispatch(record, append_log=not same_as_target)
            stats.record_outcome(outcome)

    return stats


class SlackRealtimeWatcher:
    """Polling loop runner for `amy-inlets slack-watch`."""

    def __init__(
        self,
        poller: SlackRealtimePoller,
        dispatcher: SlackActionDispatcher,
        *,
        poll_interval_seconds: int = 5,
    ) -> None:
        self.poller = poller
        self.dispatcher = dispatcher
        self.poll_interval_seconds = max(1, poll_interval_seconds)
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run_once(self, *, now: datetime | None = None) -> SlackRealtimeRunStats:
        records = self.poller.poll(now=now)
        return self.dispatcher.dispatch_batch(records)

    def run_forever(self) -> int:
        import signal

        prev_handlers: dict[int, object] = {}
        is_main_thread = threading.current_thread() is threading.main_thread()
        if is_main_thread:

            def _handle_signal(signum: int, _frame: object) -> None:
                sig_name = signal.Signals(signum).name
                logger.info("Received %s; stopping slack-watch cleanly", sig_name)
                self._stop_event.set()

            for sig in (signal.SIGINT, signal.SIGTERM):
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_signal)

        try:
            logger.info(
                "slack-watch started (interval=%ds, dry_run=%s, board=%s/%s)",
                self.poll_interval_seconds,
                self.dispatcher.dry_run,
                self.dispatcher.config.target_board,
                self.dispatcher.config.park_lane,
            )
            while not self._stop_event.is_set():
                try:
                    self.run_once()
                except Exception as exc:
                    logger.warning("slack-watch poll cycle failed: %s", exc)
                if self._stop_event.wait(timeout=self.poll_interval_seconds):
                    break
            return 0
        finally:
            if is_main_thread:
                for sig_num, handler in prev_handlers.items():
                    signal.signal(sig_num, handler)  # type: ignore[arg-type]
