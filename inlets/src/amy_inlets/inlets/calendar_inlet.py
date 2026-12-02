"""Read-only ICS calendar inlet with pure-Python RFC 5545 VEVENT parser."""

from __future__ import annotations

import fnmatch
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from amy_inlets.config import CalendarConfig
from amy_inlets.inlets.base import http_get_bytes
from amy_inlets.inlets.scheduler import resolve_timezone
from amy_inlets.models import InletItem, sanitize_single_line

logger = logging.getLogger(__name__)

_ICS_DATETIME_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z)?$")
_ICS_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


@dataclass(frozen=True)
class CalendarAttendee:
    email: str
    name: str = ""
    partstat: str = ""


@dataclass(frozen=True)
class CalendarEvent:
    uid: str
    summary: str
    start: datetime
    end: datetime
    is_all_day: bool = False
    description: str = ""
    location: str = ""
    url: str | None = None
    status: str = ""
    organizer: str = ""
    attendees: tuple[CalendarAttendee, ...] = field(default_factory=tuple)


def unfold_ics_lines(raw_text: str) -> list[str]:
    """Unfold RFC 5545 folded content lines (`CRLF` or `LF` followed by space/tab)."""
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    unfolded: list[str] = []
    for line in normalized.split("\n"):
        if line.startswith((" ", "\t")) and unfolded:
            unfolded[-1] += line[1:]
        else:
            unfolded.append(line)
    return unfolded


def _unescape_ics_text(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt in ("n", "N"):
                out.append("\n")
                i += 2
                continue
            if nxt in ("\\", ",", ";"):
                out.append(nxt)
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_ics_line(line: str) -> tuple[str, dict[str, str], str] | None:
    """Split `NAME;PARAM=VAL:VALUE` respecting quoted parameter values."""
    in_quotes = False
    colon_idx = -1
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            colon_idx = idx
            break
    if colon_idx < 0:
        return None

    head = line[:colon_idx]
    value = line[colon_idx + 1 :]

    # Split head on ';' outside quotes
    parts: list[str] = []
    start = 0
    in_quotes = False
    for idx, ch in enumerate(head):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ";" and not in_quotes:
            parts.append(head[start:idx])
            start = idx + 1
    parts.append(head[start:])

    name = parts[0].strip().upper()
    params: dict[str, str] = {}
    for param in parts[1:]:
        if "=" in param:
            pkey, pval = param.split("=", 1)
            params[pkey.strip().upper()] = pval.strip().strip('"')
    return name, params, value


def _parse_ics_datetime(
    value: str, params: dict[str, str], default_tz: tzinfo
) -> tuple[datetime, bool]:
    raw = value.strip()
    if params.get("VALUE", "").upper() == "DATE" or _ICS_DATE_RE.fullmatch(raw):
        m = _ICS_DATE_RE.fullmatch(raw)
        if not m:
            raise ValueError(f"invalid ICS DATE value: {value!r}")
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return datetime.combine(d, time(0, 0), tzinfo=default_tz), True

    m = _ICS_DATETIME_RE.fullmatch(raw)
    if not m:
        raise ValueError(f"invalid ICS DATETIME value: {value!r}")
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    is_utc = m.group(7) == "Z"
    if is_utc:
        tz: tzinfo = UTC
    elif "TZID" in params:
        tzid = params["TZID"]
        try:
            tz = ZoneInfo(tzid)
        except (ZoneInfoNotFoundError, ValueError):
            tz = default_tz
    else:
        tz = default_tz
    return datetime(year, month, day, hour, minute, second, tzinfo=tz), False


def _strip_mailto(value: str) -> str:
    stripped = value.strip()
    if stripped.lower().startswith("mailto:"):
        return stripped[7:].strip()
    return stripped


def parse_ics(raw_text: str, *, default_tz: tzinfo = UTC) -> list[CalendarEvent]:
    """Parse RFC 5545 `VEVENT` blocks from ICS calendar content."""
    events: list[CalendarEvent] = []
    in_vevent = False
    nested_depth = 0
    props: dict[str, tuple[dict[str, str], str]] = {}
    attendees: list[CalendarAttendee] = []

    for line in unfold_ics_lines(raw_text):
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == "BEGIN:VEVENT":
            in_vevent = True
            nested_depth = 0
            props = {}
            attendees = []
            continue
        if upper == "END:VEVENT":
            if in_vevent:
                event = _build_event(props, attendees, default_tz)
                if event is not None:
                    events.append(event)
            in_vevent = False
            nested_depth = 0
            continue
        if not in_vevent:
            continue
        if upper.startswith("BEGIN:"):
            nested_depth += 1
            continue
        if upper.startswith("END:"):
            nested_depth = max(0, nested_depth - 1)
            continue
        if nested_depth > 0:
            # Ignore VALARM or other sub-components inside VEVENT.
            continue

        parsed = _split_ics_line(line)
        if parsed is None:
            continue
        name, params, value = parsed
        if name == "ATTENDEE":
            attendees.append(
                CalendarAttendee(
                    email=_strip_mailto(value).lower(),
                    name=_unescape_ics_text(params.get("CN", "")),
                    partstat=params.get("PARTSTAT", "").upper(),
                )
            )
        else:
            props[name] = (params, value)

    return events


def _build_event(
    props: dict[str, tuple[dict[str, str], str]],
    attendees: list[CalendarAttendee],
    default_tz: tzinfo,
) -> CalendarEvent | None:
    if "DTSTART" not in props:
        return None
    dtstart_params, dtstart_val = props["DTSTART"]
    try:
        start_dt, is_all_day = _parse_ics_datetime(dtstart_val, dtstart_params, default_tz)
    except ValueError as exc:
        logger.debug("Skipping VEVENT with unparseable DTSTART: %s", exc)
        return None

    if "DTEND" in props:
        dtend_params, dtend_val = props["DTEND"]
        try:
            end_dt, _ = _parse_ics_datetime(dtend_val, dtend_params, default_tz)
        except ValueError:
            end_dt = start_dt + (timedelta(days=1) if is_all_day else timedelta(hours=1))
    else:
        end_dt = start_dt + (timedelta(days=1) if is_all_day else timedelta(hours=1))

    summary = _unescape_ics_text(props["SUMMARY"][1]) if "SUMMARY" in props else "(No Title)"
    uid = _unescape_ics_text(props["UID"][1]).strip() if "UID" in props else ""
    if not uid:
        uid = f"generated-{start_dt.isoformat()}-{summary[:32]}"
    description = _unescape_ics_text(props["DESCRIPTION"][1]) if "DESCRIPTION" in props else ""
    location = _unescape_ics_text(props["LOCATION"][1]) if "LOCATION" in props else ""
    url = _unescape_ics_text(props["URL"][1]).strip() if "URL" in props else None
    if url == "":
        url = None
    status = props["STATUS"][1].strip().upper() if "STATUS" in props else ""
    organizer = _strip_mailto(props["ORGANIZER"][1]) if "ORGANIZER" in props else ""

    return CalendarEvent(
        uid=uid,
        summary=summary,
        start=start_dt,
        end=end_dt,
        is_all_day=is_all_day,
        description=description,
        location=location,
        url=url,
        status=status,
        organizer=organizer,
        attendees=tuple(attendees),
    )


def _is_declined(event: CalendarEvent, my_emails: set[str]) -> bool:
    if not event.attendees:
        return False
    if my_emails:
        return any(att.email in my_emails and att.partstat == "DECLINED" for att in event.attendees)
    return all(att.partstat == "DECLINED" for att in event.attendees)


def _is_solo_or_focus(
    event: CalendarEvent, my_emails: set[str], ignore_patterns: tuple[str, ...]
) -> bool:
    summary_lower = event.summary.strip().lower()
    for pattern in ignore_patterns:
        if fnmatch.fnmatch(summary_lower, pattern.lower()):
            return True
    if not event.attendees:
        return False
    other_attendees = [
        att
        for att in event.attendees
        if att.email and att.email not in my_emails and att.email != event.organizer.lower()
    ]
    if my_emails:
        return len(other_attendees) == 0
    return len(event.attendees) <= 1


def _format_event_body(event: CalendarEvent, display_tz: tzinfo) -> str:
    local_start = event.start.astimezone(display_tz)
    local_end = event.end.astimezone(display_tz)
    if event.is_all_day:
        when = f"{local_start:%Y-%m-%d} (all-day)"
    else:
        when = f"{local_start:%Y-%m-%d %H:%M} - {local_end:%H:%M %Z}"

    lines = [
        f"- **When**: {when}",
        f"- **UID**: `{event.uid}`",
    ]
    if event.location:
        lines.append(f"- **Location**: {event.location}")
    if event.organizer:
        lines.append(f"- **Organizer**: `{event.organizer}`")
    if event.attendees:
        names = [
            f"{att.name} <{att.email}>" if att.name else att.email for att in event.attendees[:20]
        ]
        suffix = f" (+{len(event.attendees) - 20} more)" if len(event.attendees) > 20 else ""
        lines.append(f"- **Attendees**: {', '.join(names)}{suffix}")
    if event.description.strip():
        lines.extend(["", "### Agenda / Description", event.description.strip()])
    return "\n".join(lines)


class CalendarInlet:
    """Read-only ICS calendar inlet supporting HTTPS feeds and local `.ics` files."""

    name = "calendar"

    def __init__(
        self,
        config: CalendarConfig,
        *,
        timezone: str = "local",
        token: str | None = None,
        fetcher: Callable[[str], str] | None = None,
    ) -> None:
        self.config = config
        self.tz = resolve_timezone(timezone)
        self._token = token
        self._fetcher = fetcher

    def _read_feed(self, feed: str) -> str:
        if self._fetcher is not None:
            return self._fetcher(feed)
        parts = urlsplit(feed)
        if parts.scheme in ("http", "https"):
            headers = {"Authorization": f"Bearer {self._token}"} if self._token else None
            raw = http_get_bytes(feed, headers=headers, timeout=15.0)
            return raw.decode("utf-8", errors="replace")
        if parts.scheme == "file":
            path = Path(parts.path)
            return path.read_text(encoding="utf-8")
        return Path(feed).expanduser().read_text(encoding="utf-8")

    def poll(self, now: datetime | None = None) -> list[InletItem]:
        current = now if now is not None else datetime.now(self.tz)
        if current.tzinfo is None:
            current = current.replace(tzinfo=self.tz)
        now_utc = current.astimezone(UTC)
        window_end = now_utc + timedelta(hours=self.config.lookahead_hours)
        my_emails = {e.strip().lower() for e in self.config.attendee_emails if e.strip()}

        items: list[InletItem] = []
        seen_refs: set[str] = set()

        for feed in self.config.feeds:
            content = self._read_feed(feed)
            for event in parse_ics(content, default_tz=self.tz):
                if self.config.skip_cancelled and event.status == "CANCELLED":
                    continue
                if self.config.skip_all_day and event.is_all_day:
                    continue
                if self.config.skip_declined and _is_declined(event, my_emails):
                    continue
                if self.config.skip_solo and _is_solo_or_focus(
                    event, my_emails, self.config.ignore_title_patterns
                ):
                    continue

                ev_start_utc = event.start.astimezone(UTC)
                ev_end_utc = event.end.astimezone(UTC)
                if ev_end_utc <= now_utc or ev_start_utc > window_end:
                    continue

                start_local = event.start.astimezone(self.tz)
                due_date = start_local.strftime("%Y-%m-%d")
                ext_ref = f"cal:{event.uid}:{due_date}"
                if ext_ref in seen_refs:
                    continue
                seen_refs.add(ext_ref)

                time_label = "All-day" if event.is_all_day else start_local.strftime("%H:%M")
                summary = sanitize_single_line(event.summary, max_len=140)
                title = f"Meeting prep ({due_date} {time_label}): {summary}"

                items.append(
                    InletItem(
                        external_ref=ext_ref,
                        board=self.config.board,
                        lane=self.config.lane,
                        title=title,
                        body=_format_event_body(event, self.tz),
                        source=event.url,
                        type="note",
                        due_date=due_date,
                        inlet=self.name,
                    )
                )

        return items
