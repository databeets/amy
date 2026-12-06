"""Polling daemon orchestration, signal handling, and per-inlet error isolation."""

from __future__ import annotations

import logging
import signal
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from amy_inlets.config import InletsConfig, resolve_secret
from amy_inlets.dedup import CardPublisher, DedupStore
from amy_inlets.inlets.amy_channel import AmyChannelInlet, build_amy_channel_inlet
from amy_inlets.inlets.base import Inlet
from amy_inlets.inlets.calendar_inlet import CalendarInlet
from amy_inlets.inlets.email_inlet import EmailInlet
from amy_inlets.inlets.github import GitHubInlet
from amy_inlets.inlets.scheduler import SchedulerInlet
from amy_inlets.inlets.slack import SlackInlet
from amy_inlets.kaban_client import KabanClient
from amy_inlets.models import InletRunStats

logger = logging.getLogger(__name__)

INLET_NAMES: tuple[str, ...] = (
    "scheduler",
    "slack",
    "amy_channel",
    "github",
    "calendar",
    "email",
)


@dataclass
class _InletSlot:
    name: str
    interval_seconds: int
    factory: Callable[[], Inlet]
    instance: Inlet | None = None

    def get(self) -> Inlet:
        if self.instance is None:
            self.instance = self.factory()
        return self.instance


def build_kaban_client(config: InletsConfig) -> KabanClient:
    """Construct a KabanClient using secrets resolved strictly via token_ref/env/cmd/file."""
    base_dir = config.config_path.parent if config.config_path is not None else None
    token = resolve_secret(
        ref=config.kaban.token_ref,
        env_name=config.kaban.token_env,
        cmd=config.kaban.token_cmd,
        file_path=config.kaban.token_file,
        base_dir=base_dir,
        required=bool(
            config.kaban.token_ref
            or config.kaban.token_env
            or config.kaban.token_cmd
            or config.kaban.token_file
        ),
        label="kaban.token",
    )
    return KabanClient(
        config.kaban.url,
        actor=config.kaban.actor,
        token=token,
        timeout=config.kaban.timeout_seconds,
    )


def _build_slots(
    config: InletsConfig, only_inlets: Sequence[str] | None = None
) -> list[_InletSlot]:
    selected = set(only_inlets) if only_inlets else set(INLET_NAMES)
    base_dir = config.config_path.parent if config.config_path is not None else None
    slots: list[_InletSlot] = []

    if "scheduler" in selected and any(r.enabled for r in config.recurrence):
        slots.append(
            _InletSlot(
                name="scheduler",
                interval_seconds=config.poll_interval_seconds,
                factory=lambda: SchedulerInlet(config.recurrence, timezone=config.timezone),
            )
        )

    if "slack" in selected and config.slack.enabled:

        def _make_slack() -> Inlet:
            token = resolve_secret(
                ref=config.slack.token_ref,
                env_name=config.slack.token_env,
                cmd=config.slack.token_cmd,
                base_dir=base_dir,
                required=True,
                label="slack.token",
            )
            assert token is not None
            return SlackInlet(config.slack, token)

        slots.append(
            _InletSlot(
                name="slack",
                interval_seconds=config.slack.poll_interval_seconds,
                factory=_make_slack,
            )
        )

    if "amy_channel" in selected and config.slack_amy_channel.enabled:
        slots.append(
            _InletSlot(
                name="amy_channel",
                interval_seconds=config.slack_amy_channel.poll_interval_seconds,
                factory=lambda: build_amy_channel_inlet(config),
            )
        )

    if "github" in selected and config.github.enabled:

        def _make_github() -> Inlet:
            token = resolve_secret(
                ref=config.github.token_ref,
                env_name=config.github.token_env,
                cmd=config.github.token_cmd,
                base_dir=base_dir,
                required=not config.github.use_gh_cli,
                label="github.token",
            )
            return GitHubInlet(config.github, token)

        slots.append(
            _InletSlot(
                name="github",
                interval_seconds=config.github.poll_interval_seconds,
                factory=_make_github,
            )
        )

    if "calendar" in selected and config.calendar.enabled:

        def _make_calendar() -> Inlet:
            token = resolve_secret(
                ref=config.calendar.token_ref,
                env_name=config.calendar.token_env,
                cmd=config.calendar.token_cmd,
                base_dir=base_dir,
                required=False,
                label="calendar.token",
            )
            return CalendarInlet(config.calendar, timezone=config.timezone, token=token)

        slots.append(
            _InletSlot(
                name="calendar",
                interval_seconds=config.calendar.poll_interval_seconds,
                factory=_make_calendar,
            )
        )

    if "email" in selected and config.email.enabled:

        def _make_email() -> Inlet:
            secret = resolve_secret(
                ref=config.email.password_ref or config.email.token_ref,
                env_name=config.email.password_env or config.email.token_env,
                cmd=config.email.password_cmd or config.email.token_cmd,
                base_dir=base_dir,
                required=True,
                label="email.password",
            )
            assert secret is not None
            return EmailInlet(config.email, secret)

        slots.append(
            _InletSlot(
                name="email",
                interval_seconds=config.email.poll_interval_seconds,
                factory=_make_email,
            )
        )

    return slots


class InletDaemon:
    """Runs configured inlets on independent intervals with fault isolation."""

    def __init__(
        self,
        config: InletsConfig,
        *,
        kaban_client: KabanClient | None = None,
        store: DedupStore | None = None,
        inlets: Sequence[Inlet] | None = None,
        dry_run: bool = False,
    ) -> None:
        self.config = config
        self.dry_run = dry_run
        self._owns_store = store is None
        self.kaban_client = kaban_client or build_kaban_client(config)
        self.store = store or DedupStore(config.state_dir / "dedup.db", read_only=dry_run)
        self.publisher = CardPublisher(self.kaban_client, self.store, dry_run=dry_run)
        self._explicit_inlets = list(inlets) if inlets is not None else None
        self._stop_event = threading.Event()

    def close(self) -> None:
        if self._owns_store:
            self.store.close()

    def stop(self) -> None:
        self._stop_event.set()

    def _resolve_slots(self, only_inlets: Sequence[str] | None = None) -> list[_InletSlot]:
        if self._explicit_inlets is not None:
            selected = set(only_inlets) if only_inlets else None

            def _make_static(inst: Inlet) -> Callable[[], Inlet]:
                return lambda: inst

            return [
                _InletSlot(
                    name=inlet.name,
                    interval_seconds=int(
                        getattr(inlet, "poll_interval_seconds", self.config.poll_interval_seconds)
                    ),
                    factory=_make_static(inlet),
                    instance=inlet,
                )
                for inlet in self._explicit_inlets
                if selected is None or inlet.name in selected
            ]
        return _build_slots(self.config, only_inlets)

    def _run_slot(self, slot: _InletSlot, *, now: datetime | None = None) -> InletRunStats:
        try:
            inlet = slot.get()
            if isinstance(inlet, AmyChannelInlet):
                stats = inlet.run_once(
                    publisher=self.publisher,
                    dry_run=self.dry_run,
                    now=now,
                )
            else:
                items = inlet.poll(now=now)
                stats = self.publisher.publish_batch(slot.name, items)
            log_fn = logger.warning if stats.errors else logger.info
            log_fn(
                "Inlet %s finished: seen=%d created=%d skipped_local=%d "
                "skipped_remote=%d errors=%d dry_run_would_create=%d",
                slot.name,
                stats.items_seen,
                stats.cards_created,
                stats.cards_skipped_local,
                stats.cards_skipped_remote,
                stats.errors,
                stats.dry_run_would_create,
            )
        except Exception as exc:
            logger.exception(
                "Inlet %s failed (isolated; continuing other inlets): %s", slot.name, exc
            )
            stats = InletRunStats(inlet=slot.name, errors=1, error=f"{type(exc).__name__}: {exc}")

        if not self.dry_run:
            try:
                self.store.record_inlet_run(stats)
            except Exception as exc:
                logger.warning("Failed to record inlet run telemetry for %s: %s", slot.name, exc)
        return stats

    def run_once(
        self,
        *,
        only_inlets: Sequence[str] | None = None,
        now: datetime | None = None,
    ) -> list[InletRunStats]:
        slots = self._resolve_slots(only_inlets)
        self.publisher.reset_cache()
        results: list[InletRunStats] = []
        for slot in slots:
            results.append(self._run_slot(slot, now=now))
        return results

    def run_forever(self, *, only_inlets: Sequence[str] | None = None) -> int:
        slots = self._resolve_slots(only_inlets)
        if not slots:
            logger.warning(
                "No enabled inlets matched configuration; daemon waiting for stop signal"
            )

        prev_handlers: dict[int, object] = {}
        is_main_thread = threading.current_thread() is threading.main_thread()
        if is_main_thread:

            def _handle_signal(signum: int, _frame: object) -> None:
                sig_name = signal.Signals(signum).name
                logger.info("Received %s; shutting down cleanly", sig_name)
                self._stop_event.set()

            for sig in (signal.SIGINT, signal.SIGTERM):
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_signal)

        try:
            next_due: dict[str, float] = {slot.name: 0.0 for slot in slots}
            logger.info(
                "amy-inlets daemon started (inlets=%s, dry_run=%s, state_dir=%s)",
                [s.name for s in slots],
                self.dry_run,
                self.config.state_dir,
            )
            while not self._stop_event.is_set():
                now_mono = time.monotonic()
                ran_any = False
                self.publisher.reset_cache()
                for slot in slots:
                    if self._stop_event.is_set():
                        break
                    if now_mono >= next_due[slot.name]:
                        self._run_slot(slot)
                        next_due[slot.name] = time.monotonic() + slot.interval_seconds
                        ran_any = True

                if self._stop_event.is_set():
                    break
                if next_due:
                    soonest = min(next_due.values())
                    wait_s = max(
                        0.25, min(soonest - time.monotonic(), self.config.poll_interval_seconds)
                    )
                else:
                    wait_s = float(self.config.poll_interval_seconds)
                if not ran_any or wait_s > 0:
                    self._stop_event.wait(timeout=wait_s)
            return 0
        finally:
            if is_main_thread:
                for sig_num, handler in prev_handlers.items():
                    signal.signal(sig_num, handler)  # type: ignore[arg-type]
