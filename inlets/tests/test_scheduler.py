"""Tests for recurrence & duty scheduler inlet."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

from amy_inlets.config import RecurrenceRule
from amy_inlets.inlets.scheduler import SchedulerInlet


class SchedulerTests(unittest.TestCase):
    def test_daily_and_weekdays_only(self) -> None:
        rule = RecurrenceRule(
            id="daily-morning",
            cadence="daily",
            weekdays_only=True,
            at="08:00",
            board="amy",
            lane="triage",
            type="duty:morning",
            title="Morning {date}",
        )
        inlet = SchedulerInlet([rule], timezone="America/New_York")

        # Tuesday 07:59 EST -> too early
        before = datetime(2026, 12, 1, 12, 59, tzinfo=UTC)
        self.assertEqual(inlet.poll(now=before), [])

        # Tuesday 08:05 EST -> fires!
        after = datetime(2026, 12, 1, 13, 5, tzinfo=UTC)
        items = inlet.poll(now=after)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].external_ref, "recur:daily-morning:2026-12-01")
        self.assertEqual(items[0].title, "Morning 2026-12-01")
        self.assertEqual(items[0].board, "amy")
        self.assertEqual(items[0].lane, "triage")

        # Saturday 10:00 EST -> skipped by weekdays_only
        saturday = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)
        self.assertEqual(inlet.poll(now=saturday), [])

    def test_weekly_and_monthly_cadences(self) -> None:
        weekly = RecurrenceRule(
            id="weekly-project-watchdog",
            cadence="weekly",
            weekday="mon",
            at="08:30",
            board="amy",
            lane="triage",
            title="Project check {week}",
        )
        monthly = RecurrenceRule(
            id="monthly-postmortem-mine",
            cadence="monthly",
            day=31,
            at="09:00",
            board="incidents",
            lane="audit",
            title="Postmortem mine {month}",
        )
        inlet = SchedulerInlet([weekly, monthly], timezone="UTC")

        # Monday 2026-11-30 09:30 UTC (Nov has 30 days, so day=31 clamps to Nov 30!)
        monday_nov30 = datetime(2026, 11, 30, 9, 30, tzinfo=UTC)
        items = inlet.poll(now=monday_nov30)
        refs = {i.external_ref: i for i in items}
        self.assertIn("recur:weekly-project-watchdog:2026-W49", refs)
        self.assertIn("recur:monthly-postmortem-mine:2026-11", refs)
        self.assertEqual(refs["recur:weekly-project-watchdog:2026-W49"].board, "amy")
        self.assertEqual(refs["recur:weekly-project-watchdog:2026-W49"].lane, "triage")
        self.assertEqual(refs["recur:monthly-postmortem-mine:2026-11"].lane, "audit")

    def test_interval_minutes_deterministic_bucket_and_disabled(self) -> None:
        enabled_rule = RecurrenceRule(
            id="pulse",
            cadence="interval_minutes",
            interval_minutes=15,
            board="amy",
            title="Pulse {rule_id}",
        )
        disabled_rule = RecurrenceRule(
            id="off",
            enabled=False,
            cadence="daily",
            board="amy",
            title="Off",
        )
        inlet = SchedulerInlet([enabled_rule, disabled_rule], timezone="UTC")

        t1 = datetime(2026, 12, 1, 10, 4, tzinfo=UTC)
        t2 = datetime(2026, 12, 1, 10, 14, tzinfo=UTC)
        t3 = datetime(2026, 12, 1, 10, 16, tzinfo=UTC)

        self.assertEqual(inlet.poll(now=t1)[0].external_ref, "recur:pulse:2026-12-01T10:00Z")
        self.assertEqual(inlet.poll(now=t1)[0].lane, "process")
        self.assertEqual(inlet.poll(now=t2)[0].external_ref, "recur:pulse:2026-12-01T10:00Z")
        self.assertEqual(inlet.poll(now=t3)[0].external_ref, "recur:pulse:2026-12-01T10:15Z")

        incidents_rule = RecurrenceRule(
            id="inc-audit",
            cadence="monthly",
            day=1,
            board="incidents",
            title="Monthly audit",
        )
        inc_items = SchedulerInlet([incidents_rule], timezone="UTC").poll(now=t1)
        self.assertEqual(len(inc_items), 1)
        self.assertIsNone(inc_items[0].lane)


if __name__ == "__main__":
    unittest.main()
