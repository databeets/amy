"""Deterministic Slack permalink parser, thread snapshot fetcher, and Markdown renderer."""

from __future__ import annotations

import html
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

from amy_inlets.inlets.slack import SlackApiClient, SlackApiError
from amy_inlets.models import sanitize_body

_ARCHIVE_PATH_RE = re.compile(r"^/archives/([A-Za-z0-9_-]+)/p(\d{16})/?$")
_SLACK_TS_RE = re.compile(r"^\d+(?:\.\d+)?$")
_ANY_URL_TOKEN_RE = re.compile(r"<(https?://[^|>\s]+)(?:\|[^>]*)?>|<[^>]*>|(https?://[^\s<>]+)")
_MRKDWN_TOKEN_RE = re.compile(r"<([^>]+)>")
_TRAILING_BARE_PUNCT = ".,;:!?'\"]}"


class SlackCallTransport(Protocol):
    """Minimal read-only Slack API transport supporting `.call(method, params)`."""

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]: ...


SlackTransport = SlackCallTransport | Callable[[str, dict[str, str], float], Any]
DocCommandRunner = Callable[[Sequence[str], float], str]


@dataclass(frozen=True)
class SlackPermalink:
    """Parsed Slack message or thread reply permalink."""

    url: str
    workspace: str
    channel_id: str
    message_ts: str
    thread_ts: str | None = None

    @property
    def effective_thread_ts(self) -> str:
        """Return parent thread timestamp when present, otherwise the message timestamp."""
        return self.thread_ts or self.message_ts


@dataclass(frozen=True)
class SlackThreadMessage:
    """Normalized Slack message inside a thread snapshot."""

    ts: str
    user_id: str
    author: str
    text: str
    thread_ts: str | None = None


@dataclass(frozen=True)
class LinkedDocument:
    """Linked URL extracted from a Slack thread with optional fetched Markdown."""

    url: str
    is_google_doc: bool
    content: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class SlackThreadSnapshot:
    """Self-contained snapshot of a Slack message/thread and linked documents."""

    permalink: str
    channel_id: str
    message_ts: str
    thread_ts: str | None
    messages: tuple[SlackThreadMessage, ...]
    linked_urls: tuple[str, ...]
    google_doc_urls: tuple[str, ...]
    linked_docs: tuple[LinkedDocument, ...]

    def render_markdown(self) -> str:
        """Render a self-contained Markdown snapshot for Kaban card bodies."""
        lines: list[str] = [
            "## Thread Snapshot",
            "",
            f"- **Permalink**: {self.permalink}",
            f"- **Channel**: `{self.channel_id}`",
            f"- **Target Timestamp**: `{_format_ts(self.message_ts)}` (`ts={self.message_ts}`)",
            "",
            "### Messages",
        ]
        if not self.messages:
            lines.append("_(no messages returned)_")
        else:
            for msg in self.messages:
                marker = (
                    " _(target)_" if msg.ts == self.message_ts and len(self.messages) > 1 else ""
                )
                lines.append(f"- **{msg.author}** (`{_format_ts(msg.ts)}`, `ts={msg.ts}`){marker}:")
                body_text = msg.text.strip() or "_(empty message text)_"
                for body_line in body_text.splitlines():
                    lines.append(f"  > {body_line}" if body_line.strip() else "  >")

        if self.linked_docs or self.linked_urls:
            lines.extend(["", "## Linked Documents", ""])
            docs_by_url = {doc.url: doc for doc in self.linked_docs}
            ordered_urls = list(dict.fromkeys([*self.linked_urls, *docs_by_url.keys()]))
            for url in ordered_urls:
                doc = docs_by_url.get(url)
                is_gdoc = doc.is_google_doc if doc is not None else is_google_doc_url(url)
                prefix = "**[Google Doc]** " if is_gdoc else ""
                lines.append(f"- {prefix}{url}")

            for doc in self.linked_docs:
                if doc.content:
                    lines.extend(
                        [
                            "",
                            f"### Document: {doc.url}",
                            "",
                            doc.content.strip(),
                        ]
                    )
                elif doc.error:
                    lines.extend(["", f"- _Document fetch failed for {doc.url}: {doc.error}_"])

        return "\n".join(lines).strip()

    def to_dict(self) -> dict[str, Any]:
        """Serialize snapshot to a JSON-friendly dictionary."""
        return {
            "permalink": self.permalink,
            "channel_id": self.channel_id,
            "message_ts": self.message_ts,
            "thread_ts": self.thread_ts,
            "messages": [
                {
                    "ts": m.ts,
                    "user_id": m.user_id,
                    "author": m.author,
                    "text": m.text,
                    "thread_ts": m.thread_ts,
                }
                for m in self.messages
            ],
            "linked_urls": list(self.linked_urls),
            "google_doc_urls": list(self.google_doc_urls),
            "linked_docs": [
                {
                    "url": d.url,
                    "is_google_doc": d.is_google_doc,
                    "content": d.content,
                    "error": d.error,
                }
                for d in self.linked_docs
            ],
            "markdown": self.render_markdown(),
        }


def parse_slack_permalink(url: str) -> SlackPermalink:
    """Parse a Slack archive permalink (`https://<ws>.slack.com/archives/<CH>/p<16digits>`)."""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("Slack permalink cannot be empty")
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"Invalid Slack permalink URL: {url!r}")

    match = _ARCHIVE_PATH_RE.fullmatch(parts.path)
    if match is None:
        raise ValueError(
            f"Slack permalink path must match /archives/<CHANNEL>/p<16digits>, got {parts.path!r}"
        )

    channel_id, ts_digits = match.group(1), match.group(2)
    message_ts = f"{ts_digits[:10]}.{ts_digits[10:]}"

    hostname = (parts.hostname or parts.netloc).lower()
    workspace = hostname[: -len(".slack.com")] if hostname.endswith(".slack.com") else hostname

    thread_ts: str | None = None
    query = parse_qs(parts.query)
    raw_threads = query.get("thread_ts")
    if raw_threads:
        candidate = raw_threads[0].strip()
        if candidate:
            if not _SLACK_TS_RE.fullmatch(candidate):
                raise ValueError(f"Invalid thread_ts query parameter: {candidate!r}")
            thread_ts = candidate

    return SlackPermalink(
        url=cleaned,
        workspace=workspace,
        channel_id=channel_id,
        message_ts=message_ts,
        thread_ts=thread_ts,
    )


def is_google_doc_url(url: str) -> bool:
    """Return True when `url` points to a Google Docs document (`docs.google.com/document/...`)."""
    parts = urlsplit(url.strip())
    return (
        parts.scheme.lower() in ("http", "https")
        and (parts.hostname or "").lower() == "docs.google.com"
        and parts.path.startswith("/document/")
    )


def _strip_bare_url_punctuation(raw_url: str) -> str:
    url = raw_url
    while url and url[-1] in _TRAILING_BARE_PUNCT:
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url


def extract_linked_urls(text: str) -> list[str]:
    """Extract deduplicated HTTP(S) URLs from Slack mrkdwn (`<url|label>`) and bare URLs."""
    if not text:
        return []
    seen: dict[str, None] = {}
    for match in _ANY_URL_TOKEN_RE.finditer(text):
        bracketed = match.group(1)
        bare = match.group(2)
        if bracketed is not None:
            candidate = html.unescape(bracketed).strip()
        elif bare is not None:
            candidate = _strip_bare_url_punctuation(html.unescape(bare).strip())
        else:
            continue

        parts = urlsplit(candidate)
        if parts.scheme.lower() in ("http", "https") and parts.netloc:
            seen.setdefault(candidate, None)
    return list(seen.keys())


def extract_google_doc_urls(text: str) -> list[str]:
    """Return deduplicated Google Docs URLs found in Slack text."""
    return [url for url in extract_linked_urls(text) if is_google_doc_url(url)]


def _format_ts(ts_str: str) -> str:
    try:
        epoch = float(ts_str)
        return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (ValueError, OverflowError):
        return ts_str


def _ensure_client(transport: SlackTransport) -> SlackCallTransport:
    if hasattr(transport, "call"):
        return transport
    if callable(transport):
        return SlackApiClient("", getter=transport)
    raise TypeError(
        "transport must provide a `.call(method, params)` method or be a callable HTTP getter"
    )


def _extract_user_display_name(user_obj: Mapping[str, Any], fallback: str) -> str:
    profile = user_obj.get("profile")
    if isinstance(profile, Mapping):
        for key in ("display_name", "real_name"):
            val = profile.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    for key in ("real_name", "name"):
        val = user_obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return fallback


def _resolve_user_name(
    client: SlackCallTransport,
    user_id: str,
    user_cache: dict[str, str],
    *,
    fallback_name: str = "",
) -> str:
    if not user_id:
        return fallback_name or "unknown"
    if user_id in user_cache:
        return user_cache[user_id]
    try:
        resp = client.call("users.info", {"user": user_id})
    except SlackApiError:
        resolved = fallback_name or user_id
        user_cache[user_id] = resolved
        return resolved

    user_obj = resp.get("user")
    if isinstance(user_obj, Mapping):
        resolved = _extract_user_display_name(user_obj, fallback_name or user_id)
    else:
        resolved = fallback_name or user_id
    user_cache[user_id] = resolved
    return resolved


def _render_mrkdwn_text(text: str, user_cache: Mapping[str, str]) -> str:
    if not text:
        return ""

    def _replace_token(match: re.Match[str]) -> str:
        inner = match.group(1)
        if "|" in inner:
            target, label = inner.split("|", 1)
        else:
            target, label = inner, ""

        if target.startswith("@"):
            uid = target[1:]
            name = label.strip() or user_cache.get(uid, uid)
            return f"@{name}"
        if target.startswith("#"):
            return f"#{label.strip() or target[1:]}"
        if target.startswith("!"):
            return f"@{label.strip() or target[1:]}"
        if target.startswith(("http://", "https://")):
            clean_url = html.unescape(target)
            clean_label = html.unescape(label.strip())
            if clean_label and clean_label != clean_url:
                return f"[{clean_label}]({clean_url})"
            return clean_url
        if target.startswith("mailto:"):
            return label.strip() or target[len("mailto:") :]
        return match.group(0)

    replaced = _MRKDWN_TOKEN_RE.sub(_replace_token, text)
    return html.unescape(replaced)


def _fetch_raw_thread_messages(
    client: SlackCallTransport, parsed: SlackPermalink, *, max_pages: int = 5
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    cursor: str | None = None
    replies_failed = False

    try:
        for _ in range(max_pages):
            params: dict[str, Any] = {
                "channel": parsed.channel_id,
                "ts": parsed.effective_thread_ts,
                "limit": 100,
            }
            if cursor:
                params["cursor"] = cursor
            resp = client.call("conversations.replies", params)
            batch = resp.get("messages") or []
            if isinstance(batch, list):
                messages.extend(m for m in batch if isinstance(m, dict))
            meta = resp.get("response_metadata")
            next_cursor = meta.get("next_cursor") if isinstance(meta, dict) else ""
            if not isinstance(next_cursor, str) or not next_cursor:
                break
            cursor = next_cursor
    except SlackApiError:
        replies_failed = True

    if messages and not replies_failed:
        return messages

    hist_resp = client.call(
        "conversations.history",
        {
            "channel": parsed.channel_id,
            "latest": parsed.message_ts,
            "inclusive": "true",
            "limit": 1,
        },
    )
    hist_raw = hist_resp.get("messages") or []
    hist_msgs = [m for m in hist_raw if isinstance(m, dict)]
    exact = [m for m in hist_msgs if str(m.get("ts") or "") == parsed.message_ts]
    return exact or hist_msgs


def _collect_urls_from_message(msg: Mapping[str, Any]) -> list[str]:
    urls: list[str] = []
    text = msg.get("text")
    if isinstance(text, str) and text:
        urls.extend(extract_linked_urls(text))
    attachments = msg.get("attachments")
    if isinstance(attachments, list):
        for att in attachments:
            if not isinstance(att, Mapping):
                continue
            for key in ("original_url", "from_url", "title_link"):
                raw_url = att.get(key)
                if isinstance(raw_url, str) and raw_url:
                    urls.extend(extract_linked_urls(raw_url))
            att_text = att.get("text")
            if isinstance(att_text, str) and att_text:
                urls.extend(extract_linked_urls(att_text))
    return list(dict.fromkeys(urls))


def _run_doc_fetch_cmd(
    cmd: Sequence[str],
    url: str,
    *,
    timeout: float,
    doc_runner: DocCommandRunner | None,
) -> tuple[str | None, str | None]:
    argv = [part.replace("{url}", url) for part in cmd] if "{url}" in cmd else [*cmd, url]

    try:
        if doc_runner is not None:
            raw_out = doc_runner(argv, timeout)
        else:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
            if proc.returncode != 0:
                stderr = (proc.stderr or "").strip()
                detail = f": {stderr[:200]}" if stderr else ""
                return None, f"doc_fetch_cmd exited with status {proc.returncode}{detail}"
            raw_out = proc.stdout
    except subprocess.TimeoutExpired:
        return None, f"doc_fetch_cmd timed out after {timeout:.1f}s"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"doc_fetch_cmd failed: {type(exc).__name__}: {exc}"

    cleaned = sanitize_body(raw_out, max_chars=20_000)
    if not cleaned:
        return None, "doc_fetch_cmd returned empty output"
    return cleaned, None


def fetch_thread_snapshot(
    transport: SlackTransport,
    permalink: SlackPermalink | str,
    *,
    doc_fetch_cmd: Sequence[str] | None = None,
    user_cache: dict[str, str] | None = None,
    doc_fetch_timeout: float = 15.0,
    doc_runner: DocCommandRunner | None = None,
) -> SlackThreadSnapshot:
    """Fetch a Slack message/thread snapshot and optional linked documents deterministically."""
    parsed = parse_slack_permalink(permalink) if isinstance(permalink, str) else permalink
    client = _ensure_client(transport)
    cache = user_cache if user_cache is not None else {}

    raw_messages = _fetch_raw_thread_messages(client, parsed)
    raw_messages.sort(
        key=lambda m: (
            float(str(m.get("ts") or "0"))
            if _SLACK_TS_RE.fullmatch(str(m.get("ts") or ""))
            else 0.0
        )
    )

    urls_ordered: list[str] = []
    seen_urls: set[str] = set()
    authors: list[str] = []
    for msg in raw_messages:
        uid = str(msg.get("user") or "")
        fallback_author = str(msg.get("username") or msg.get("bot_id") or "unknown")
        author = (
            _resolve_user_name(client, uid, cache, fallback_name=fallback_author)
            if uid
            else fallback_author
        )
        authors.append(author)

    normalized_messages: list[SlackThreadMessage] = []
    for msg, author in zip(raw_messages, authors, strict=True):
        uid = str(msg.get("user") or "")
        raw_text = str(msg.get("text") or "")
        for url in _collect_urls_from_message(msg):
            if url not in seen_urls:
                seen_urls.add(url)
                urls_ordered.append(url)
        rendered_text = _render_mrkdwn_text(raw_text, cache)
        normalized_messages.append(
            SlackThreadMessage(
                ts=str(msg.get("ts") or ""),
                user_id=uid,
                author=author,
                text=rendered_text,
                thread_ts=str(msg.get("thread_ts") or "") or None,
            )
        )

    google_doc_urls = tuple(u for u in urls_ordered if is_google_doc_url(u))
    cmd = tuple(doc_fetch_cmd or ())
    linked_docs: list[LinkedDocument] = []
    for url in urls_ordered:
        is_gdoc = is_google_doc_url(url)
        content: str | None = None
        error: str | None = None
        if is_gdoc and cmd:
            content, error = _run_doc_fetch_cmd(
                cmd,
                url,
                timeout=doc_fetch_timeout,
                doc_runner=doc_runner,
            )
        linked_docs.append(
            LinkedDocument(
                url=url,
                is_google_doc=is_gdoc,
                content=content,
                error=error,
            )
        )

    return SlackThreadSnapshot(
        permalink=parsed.url,
        channel_id=parsed.channel_id,
        message_ts=parsed.message_ts,
        thread_ts=parsed.thread_ts,
        messages=tuple(normalized_messages),
        linked_urls=tuple(urls_ordered),
        google_doc_urls=google_doc_urls,
        linked_docs=tuple(linked_docs),
    )
