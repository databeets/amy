"""Tests for read-only ICS calendar inlet and RFC 5545 parser."""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from amy_inlets.config import CalendarConfig
from amy_inlets.inlets.calendar_inlet import CalendarInlet, parse_ics, unfold_ics_lines

SAMPLE_ICS = (
    "BEGIN:VCALENDAR\r\n"
    "VERSION:2.0\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:evt-arch-01@example.com\r\n"
    "DTSTART;TZID=America/New_York:20261202T100000\r\n"
    "DTEND;TZID=America/New_York:20261202T110000\r\n"
    "SUMMARY:Platform Architecture\\, RFC-22\r\n"
    " DESCRIPTION:Review sharding plan\\n\r\n"
    " and confirm SLO targets.\r\n"
    "LOCATION:Room 4B\r\n"
    "URL:https://meet.example.com/arch-01\r\n"
    "ORGANIZER:mailto:lead@example.com\r\n"
    'ATTENDEE;CN="Staff Eng";PARTSTAT=ACCEPTED:mailto:me@example.com\r\n'
    'ATTENDEE;CN="Alice";PARTSTAT=ACCEPTED:mailto:alice@example.com\r\n'
    "BEGIN:VALARM\r\n"
    "ACTION:DISPLAY\r\n"
    "DESCRIPTION:Reminder should not clobber event description\r\n"
    "END:VALARM\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:evt-cancelled@example.com\r\n"
    "DTSTART:20261202T160000Z\r\n"
    "DTEND:20261202T170000Z\r\n"
    "SUMMARY:Cancelled Sync\r\n"
    "STATUS:CANCELLED\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:evt-declined@example.com\r\n"
    "DTSTART:20261202T170000Z\r\n"
    "DTEND:20261202T180000Z\r\n"
    "SUMMARY:Optional Vendor Demo\r\n"
    "ATTENDEE;PARTSTAT=DECLINED:mailto:me@example.com\r\n"
    "ATTENDEE;PARTSTAT=ACCEPTED:mailto:vendor@example.com\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:evt-focus@example.com\r\n"
    "DTSTART:20261202T180000Z\r\n"
    "DTEND:20261202T190000Z\r\n"
    "SUMMARY:Focus Time\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:evt-allday@example.com\r\n"
    "DTSTART;VALUE=DATE:20261202\r\n"
    "DTEND;VALUE=DATE:20261203\r\n"
    "SUMMARY:Quarterly Planning Offsite\r\n"
    "ATTENDEE;PARTSTAT=ACCEPTED:mailto:me@example.com\r\n"
    "ATTENDEE;PARTSTAT=ACCEPTED:mailto:team@example.com\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:evt-next-week@example.com\r\n"
    "DTSTART:20261210T150000Z\r\n"
    "DTEND:20261210T160000Z\r\n"
    "SUMMARY:Far Future Meeting\r\n"
    "END:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


class CalendarTests(unittest.TestCase):
    def test_unfolding_valarm_isolation_and_unescaping(self) -> None:
        folded = "SUMMARY:Hello\r\n  World\r\nDESCRIPTION:Line1\\n\r\n Line2\\, end"
        unfolded = unfold_ics_lines(folded)
        self.assertEqual(unfolded[0], "SUMMARY:Hello World")

        ics = SAMPLE_ICS.replace("\r\n DESCRIPTION:", "\r\nDESCRIPTION:")
        events = parse_ics(ics, default_tz=UTC)
        self.assertEqual(len(events), 6)

        arch = events[0]
        self.assertEqual(arch.uid, "evt-arch-01@example.com")
        self.assertEqual(arch.summary, "Platform Architecture, RFC-22")
        self.assertEqual(arch.description, "Review sharding plan\nand confirm SLO targets.")
        self.assertEqual(arch.location, "Room 4B")
        self.assertEqual(arch.url, "https://meet.example.com/arch-01")
        self.assertEqual(len(arch.attendees), 2)

    def test_lookahead_and_filters_from_local_ics_file(self) -> None:
        ics = SAMPLE_ICS.replace("\r\n DESCRIPTION:", "\r\nDESCRIPTION:")
        with tempfile.TemporaryDirectory() as tmp:
            ics_path = Path(tmp) / "cal.ics"
            ics_path.write_text(ics, encoding="utf-8")

            cfg = CalendarConfig(
                enabled=True,
                feeds=(str(ics_path),),
                lookahead_hours=24,
                attendee_emails=("me@example.com",),
                skip_declined=True,
                skip_cancelled=True,
                skip_solo=True,
            )
            inlet = CalendarInlet(cfg, timezone="America/New_York")
            now = datetime(2026, 12, 2, 13, 0, tzinfo=UTC)  # 08:00 EST on 2026-12-02

            items = inlet.poll(now=now)
            refs = {i.external_ref: i for i in items}
            self.assertEqual(
                set(refs.keys()),
                {
                    "cal:evt-arch-01@example.com:2026-12-02",
                    "cal:evt-allday@example.com:2026-12-02",
                },
            )
            arch_item = refs["cal:evt-arch-01@example.com:2026-12-02"]
            self.assertEqual(arch_item.board, "amy")
            self.assertEqual(arch_item.lane, "triage")
            self.assertEqual(arch_item.due_date, "2026-12-02")
            self.assertEqual(arch_item.source, "https://meet.example.com/arch-01")
            self.assertIn("Review sharding plan", arch_item.body)

    def test_http_ics_feed_skip_all_day_and_ongoing_event(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        ics_text = SAMPLE_ICS.replace("\r\n DESCRIPTION:", "\r\nDESCRIPTION:")

        class _IcsHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                _ = (format, args)

            def do_GET(self) -> None:  # noqa: N802
                if self.headers.get("Authorization") != "Bearer cal-tok":
                    self.send_response(401)
                    self.end_headers()
                    return
                body = ics_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/calendar; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _IcsHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/cal.ics"
            cfg = CalendarConfig(
                enabled=True,
                feeds=(url,),
                lookahead_hours=24,
                skip_all_day=True,
                attendee_emails=("me@example.com",),
            )
            inlet = CalendarInlet(cfg, timezone="America/New_York", token="cal-tok")
            # 10:30 EST -> arch event (10:00-11:00 EST) is ongoing; all-day is skipped
            now = datetime(2026, 12, 2, 15, 30, tzinfo=UTC)
            items = inlet.poll(now=now)
            self.assertEqual(
                [i.external_ref for i in items], ["cal:evt-arch-01@example.com:2026-12-02"]
            )
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
