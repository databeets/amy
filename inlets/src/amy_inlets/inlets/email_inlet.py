"""Read-only IMAP email inlet using `readonly=True` and `BODY.PEEK[]`."""

from __future__ import annotations

import contextlib
import email
import email.policy
import hashlib
import imaplib
import logging
import re
import shlex
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.header import decode_header
from email.message import EmailMessage
from html.parser import HTMLParser
from typing import Any, Protocol

from amy_inlets.config import EmailConfig
from amy_inlets.models import InletItem, sanitize_single_line

logger = logging.getLogger(__name__)


class ImapConnection(Protocol):
    """Minimal read-only IMAP client protocol satisfied by `imaplib.IMAP4_SSL`."""

    def login(self, user: str, password: str) -> tuple[str, list[Any]]: ...

    def select(self, mailbox: str = ..., readonly: bool = ...) -> tuple[str, list[Any]]: ...

    def uid(self, command: str, *args: str) -> tuple[str, list[Any]]: ...

    def close(self) -> tuple[str, list[Any]]: ...

    def logout(self) -> tuple[str, list[Any]]: ...


_HTML_COLLAPSE_RE = re.compile(r"\n{3,}")


class _HtmlToTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        lower = tag.lower()
        if lower in ("script", "style"):
            self._skip_depth += 1
        elif lower in ("br", "p", "div", "li", "tr"):
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif lower in ("p", "div", "li", "tr"):
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        lines = [line.strip() for line in raw.splitlines()]
        joined = "\n".join(lines)
        return _HTML_COLLAPSE_RE.sub("\n\n", joined).strip()


def html_to_plain_text(html: str) -> str:
    parser = _HtmlToTextParser()
    parser.feed(html)
    parser.close()
    return parser.get_text()


def decode_mime_header(value: str | None) -> str:
    """Decode RFC 2047 MIME-encoded email headers safely."""
    if not value:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                parts.append(chunk.decode(enc, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def normalize_message_id(raw_id: str | None, *, sender: str, date_str: str, subject: str) -> str:
    if raw_id:
        cleaned = raw_id.strip().strip("<>").strip()
        cleaned = re.sub(r"\s+", "", cleaned)
        if cleaned:
            return cleaned
    digest = hashlib.sha256(f"{sender}|{date_str}|{subject}".encode()).hexdigest()[:24]
    return f"sha256-{digest}"


def extract_plain_text(msg: EmailMessage, *, max_chars: int = 4000) -> str:
    """Extract clean plain-text content from an email message, preferring text/plain."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disp = str(part.get_content_disposition() or "").lower()
            if disp == "attachment":
                continue
            ctype = part.get_content_type().lower()
            try:
                payload = part.get_content()
            except Exception:
                raw_bytes = part.get_payload(decode=True)
                if isinstance(raw_bytes, bytes):
                    charset = part.get_content_charset() or "utf-8"
                    payload = raw_bytes.decode(charset, errors="replace")
                else:
                    payload = ""
            if not isinstance(payload, str):
                continue
            if ctype == "text/plain":
                plain_parts.append(payload.strip())
            elif ctype == "text/html":
                html_parts.append(payload)
    else:
        ctype = msg.get_content_type().lower()
        try:
            payload = msg.get_content()
        except Exception:
            raw_bytes = msg.get_payload(decode=True)
            payload = (
                raw_bytes.decode(msg.get_content_charset() or "utf-8", errors="replace")
                if isinstance(raw_bytes, bytes)
                else ""
            )
        if isinstance(payload, str):
            if ctype == "text/html":
                html_parts.append(payload)
            else:
                plain_parts.append(payload.strip())

    text = "\n\n".join(p for p in plain_parts if p).strip()
    if not text and html_parts:
        text = "\n\n".join(html_to_plain_text(h) for h in html_parts if h).strip()
    if len(text) > max_chars:
        text = text[: max_chars - 4].rstrip() + "\n..."
    return text


def _extract_raw_email_bytes(fetch_data: object) -> bytes | None:
    if not isinstance(fetch_data, list):
        return None
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def _build_search_tokens(config: EmailConfig, now: datetime) -> list[str]:
    tokens = shlex.split(config.search_criteria) if config.search_criteria.strip() else ["FLAGGED"]
    upper_tokens = {t.upper() for t in tokens}
    if config.lookback_days > 0 and "SINCE" not in upper_tokens:
        since_dt = now.astimezone(UTC) - timedelta(days=config.lookback_days)
        tokens.extend(["SINCE", since_dt.strftime("%d-%b-%Y")])
    return tokens


class EmailInlet:
    """Strictly read-only IMAP email inlet (`select(..., readonly=True)` + `BODY.PEEK[]`)."""

    name = "email"

    def __init__(
        self,
        config: EmailConfig,
        password: str,
        *,
        imap_factory: Callable[[str, int], ImapConnection] | None = None,
    ) -> None:
        self.config = config
        self._password = password
        self._imap_factory: Callable[[str, int], ImapConnection] = imap_factory or imaplib.IMAP4_SSL

    def poll(self, now: datetime | None = None) -> list[InletItem]:
        current = now if now is not None else datetime.now(UTC)
        conn = self._imap_factory(self.config.host, self.config.port)
        selected = False
        try:
            conn.login(self.config.username, self._password)
            typ, _ = conn.select(self.config.folder, readonly=True)
            if typ != "OK":
                raise RuntimeError(
                    f"IMAP select({self.config.folder!r}, readonly=True) failed: {typ}"
                )
            selected = True

            search_tokens = _build_search_tokens(self.config, current)
            typ, data = conn.uid("search", *search_tokens)
            if typ != "OK":
                raise RuntimeError(f"IMAP UID SEARCH failed: {typ}")
            raw_uids = data[0] if data and isinstance(data[0], (bytes, bytearray)) else b""
            uids = raw_uids.decode("ascii", errors="ignore").split()
            if not uids:
                return []

            # Process newest UIDs first up to max_messages
            target_uids = uids[-self.config.max_messages :]
            items: list[InletItem] = []

            for uid in reversed(target_uids):
                ftyp, fdata = conn.uid("fetch", uid, "(BODY.PEEK[])")
                if ftyp != "OK":
                    logger.warning("IMAP UID FETCH failed for uid=%s: %s", uid, ftyp)
                    continue
                raw_bytes = _extract_raw_email_bytes(fdata)
                if raw_bytes is None:
                    continue

                parsed = email.message_from_bytes(raw_bytes, policy=email.policy.default)
                if not isinstance(parsed, EmailMessage):
                    continue
                sender = decode_mime_header(parsed.get("From")) or "(unknown sender)"
                subject = decode_mime_header(parsed.get("Subject")) or "(no subject)"
                date_str = decode_mime_header(parsed.get("Date"))
                msg_id = normalize_message_id(
                    parsed.get("Message-ID"),
                    sender=sender,
                    date_str=date_str,
                    subject=subject,
                )
                excerpt = extract_plain_text(parsed)

                title_subj = sanitize_single_line(subject, max_len=140)
                title = f"Email: {title_subj}"
                body_lines = [
                    f"- **From**: {sender}",
                    f"- **Subject**: {subject}",
                    f"- **Date**: {date_str or '(unknown)'}",
                    f"- **Message-ID**: `{msg_id}`",
                    f"- **Folder**: `{self.config.folder}` (`{self.config.search_criteria}`)",
                    "",
                    "### Excerpt",
                    excerpt or "_(no plain-text body)_",
                ]

                items.append(
                    InletItem(
                        external_ref=f"mail:{msg_id}",
                        board=self.config.board,
                        lane=self.config.lane,
                        title=title,
                        body="\n".join(body_lines),
                        source=f"email://{msg_id}" if msg_id else "email://message",
                        type="note",
                        inlet=self.name,
                    )
                )

            return items
        finally:
            if selected:
                with contextlib.suppress(Exception):
                    conn.close()
            with contextlib.suppress(Exception):
                conn.logout()
