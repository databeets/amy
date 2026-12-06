"""Declarative recurrence & duty scheduler inlet (daily, weekly, monthly, interval)."""

from __future__ import annotations

import calendar
from collections.abc import Sequence
from datetime import UTC, datetime, time, tzinfo
from zoneinfo import ZoneInfo

from amy_inlets.config import WEEKDAY_MAP, RecurrenceRule
from amy_inlets.models import InletItem


def resolve_timezone(tz_name: str) -> tzinfo:
    """Resolve `'local'` or an IANA timezone name to a tzinfo."""
    if tz_name == "local":
        local_tz = datetime.now().astimezone().tzinfo
        return local_tz if local_tz is not None else UTC
    return ZoneInfo(tz_name)


def _parse_at_time(at_str: str | None) -> time:
    if at_str is None:
        return time(0, 0)
    hour_s, min_s = at_str.split(":", 1)
    return time(int(hour_s), int(min_s))


def _render_template(text: str, *, rule: RecurrenceRule, local_dt: datetime) -> str:
    iso_year, iso_week, _ = local_dt.isocalendar()
    replacements = {
        "{date}": local_dt.strftime("%Y-%m-%d"),
        "{week}": f"{iso_year}-W{iso_week:02d}",
        "{month}": local_dt.strftime("%Y-%m"),
        "{rule_id}": rule.id,
    }
    rendered = text
    for placeholder, value in replacements.items():
        rendered = rendered.replace(placeholder, value)
    return rendered


class SchedulerInlet:
    """Emits deterministic recurring duty cards from declarative rules."""

    name = "scheduler"

    def __init__(self, rules: Sequence[RecurrenceRule], *, timezone: str = "local") -> None:
        self.rules = tuple(rules)
        self.tz = resolve_timezone(timezone)

    def evaluate_rule(self, rule: RecurrenceRule, now: datetime) -> InletItem | None:
        if not rule.enabled:
            return None

        local_dt = now.replace(tzinfo=self.tz) if now.tzinfo is None else now.astimezone(self.tz)
        target_time = _parse_at_time(rule.at)

        if rule.cadence == "daily":
            if rule.weekdays_only and local_dt.weekday() >= 5:
                return None
            if local_dt.time() < target_time:
                return None
            external_ref = f"recur:{rule.id}:{local_dt:%Y-%m-%d}"

        elif rule.cadence == "weekly":
            if not rule.weekday:
                return None
            target_wd = WEEKDAY_MAP[rule.weekday.lower()]
            if local_dt.weekday() != target_wd:
                return None
            if local_dt.time() < target_time:
                return None
            iso_year, iso_week, _ = local_dt.isocalendar()
            external_ref = f"recur:{rule.id}:{iso_year}-W{iso_week:02d}"

        elif rule.cadence == "monthly":
            if rule.day is None:
                return None
            _, month_days = calendar.monthrange(local_dt.year, local_dt.month)
            target_day = min(rule.day, month_days)
            if local_dt.day != target_day:
                return None
            if local_dt.time() < target_time:
                return None
            external_ref = f"recur:{rule.id}:{local_dt:%Y-%m}"

        elif rule.cadence == "interval_minutes":
            if rule.interval_minutes is None or rule.interval_minutes < 1:
                return None
            utc_dt = local_dt.astimezone(UTC)
            step = rule.interval_minutes * 60
            bucket_ts = (int(utc_dt.timestamp()) // step) * step
            bucket_dt = datetime.fromtimestamp(bucket_ts, tz=UTC)
            external_ref = f"recur:{rule.id}:{bucket_dt:%Y-%m-%dT%H:%MZ}"

        else:
            raise ValueError(f"unsupported recurrence cadence: {rule.cadence!r}")

        title = _render_template(rule.title, rule=rule, local_dt=local_dt)
        body = _render_template(rule.body, rule=rule, local_dt=local_dt)
        if not body:
            body = (
                f"Recurring duty `{rule.id}` (`{rule.cadence}`)\n"
                f"Scheduled for `{local_dt:%Y-%m-%d}` ({self.tz})."
            )

        target_lane = (
            rule.lane
            if rule.lane is not None
            else ("process" if rule.board == "amy" else None)
        )

        return InletItem(
            external_ref=external_ref,
            board=rule.board,
            lane=target_lane,
            title=title,
            body=body,
            type=rule.type,
            goal=rule.goal,
            impact=rule.impact,
            urgency=rule.urgency,
            source=rule.source,
            inlet=self.name,
        )

    def poll(self, now: datetime | None = None) -> list[InletItem]:
        current = now if now is not None else datetime.now(self.tz)
        items: list[InletItem] = []
        for rule in self.rules:
            item = self.evaluate_rule(rule, current)
            if item is not None:
                items.append(item)
        return items
