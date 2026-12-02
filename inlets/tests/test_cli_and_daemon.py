"""Tests for CLI (`validate`, `run`, `status`) and daemon fault isolation."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path

from amy_inlets.cli import main
from amy_inlets.config import InletsConfig, KabanConfig
from amy_inlets.daemon import InletDaemon
from amy_inlets.models import InletItem
from tests.fake_kaban import FakeKabanServer, FakeKabanState


class _HealthyInlet:
    name = "healthy"

    def poll(self, now: datetime | None = None) -> list[InletItem]:
        _ = now
        return [
            InletItem(
                external_ref="healthy:1",
                board="amy",
                lane="triage",
                title="Healthy signal",
                body="Works fine",
                inlet="healthy",
            )
        ]


class _BrokenInlet:
    name = "broken"

    def poll(self, now: datetime | None = None) -> list[InletItem]:
        _ = now
        raise RuntimeError("upstream 503 outage")


class _PartialFailureInlet:
    name = "partial"

    def poll(self, now: datetime | None = None) -> list[InletItem]:
        _ = now
        return [
            InletItem(
                external_ref="bad:card",
                board="amy",
                lane="inbox",
                title="Bad card",
                inlet="partial",
            ),
            InletItem(
                external_ref="good:card",
                board="amy",
                lane="inbox",
                title="Good card",
                inlet="partial",
            ),
        ]


class CliAndDaemonTests(unittest.TestCase):
    def test_cli_validate_dry_run_real_run_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeKabanServer() as srv:
            base = Path(tmp)
            cfg_path = base / "inlets.toml"
            state_dir = base / "state"
            cfg_path.write_text(
                f"""
state_dir = "{state_dir}"
timezone = "UTC"

[kaban]
url = "{srv.base_url}"
actor = "owner"

[[recurrence]]
id = "always-pulse"
cadence = "interval_minutes"
interval_minutes = 60
board = "amy"
lane = "triage"
type = "duty:pulse"
title = "Hourly pulse {{date}}"
""",
                encoding="utf-8",
            )

            # 1. validate
            out = io.StringIO()
            with redirect_stdout(out):
                rc = main(["validate", "--config", str(cfg_path)])
            self.assertEqual(rc, 0)
            self.assertIn("OK:", out.getvalue())

            # Invalid config returns 2
            bad_cfg = base / "bad.toml"
            bad_cfg.write_text('[kaban]\nurl = "not-a-url"\n', encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                rc_bad = main(["validate", "--config", str(bad_cfg)])
            self.assertEqual(rc_bad, 2)
            self.assertIn("kaban.url", err.getvalue())

            # 2. run --once --dry-run creates neither Kaban cards nor dedup.db
            rc_dry = main(["run", "--config", str(cfg_path), "--once", "--dry-run"])
            self.assertEqual(rc_dry, 0)
            self.assertEqual(srv.state.cards["amy"], {})
            self.assertFalse((state_dir / "dedup.db").exists())

            # 3. run --once creates 1 card and records dedup state
            rc_run1 = main(["run", "--config", str(cfg_path), "--once", "--inlet", "scheduler"])
            self.assertEqual(rc_run1, 0)
            self.assertEqual(len(srv.state.cards["amy"]), 1)
            self.assertTrue((state_dir / "dedup.db").is_file())

            # 4. second run --once skips duplicate
            rc_run2 = main(["run", "--config", str(cfg_path), "--once"])
            self.assertEqual(rc_run2, 0)
            self.assertEqual(len(srv.state.cards["amy"]), 1)

            # 5. status --json reports accurate counts and run status
            status_out = io.StringIO()
            with redirect_stdout(status_out):
                rc_status = main(["status", "--config", str(cfg_path), "--json"])
            self.assertEqual(rc_status, 0)
            payload = json.loads(status_out.getvalue())
            self.assertEqual(payload["total_seen"], 1)
            self.assertEqual(payload["by_board"], {"amy": 1})
            self.assertEqual(payload["by_inlet"], {"scheduler": 1})
            self.assertEqual(payload["inlet_runs"][0]["last_status"], "ok")
            self.assertEqual(payload["inlet_runs"][0]["total_created"], 1)

            # human-readable status
            text_out = io.StringIO()
            with redirect_stdout(text_out):
                rc_text = main(["status", "--config", str(cfg_path)])
            self.assertEqual(rc_text, 0)
            self.assertIn("Total deduplicated refs: 1", text_out.getvalue())

    def test_daemon_isolates_broken_inlet_and_stops_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeKabanServer() as srv:
            cfg = InletsConfig(
                state_dir=Path(tmp) / "state",
                poll_interval_seconds=1,
                kaban=KabanConfig(url=srv.base_url, actor="owner"),
            )
            daemon = InletDaemon(cfg, inlets=[_BrokenInlet(), _HealthyInlet()])
            try:
                stats = daemon.run_once()
                self.assertEqual(len(stats), 2)
                self.assertFalse(stats[0].ok)
                self.assertIn("upstream 503 outage", stats[0].error or "")
                self.assertTrue(stats[1].ok)
                self.assertEqual(stats[1].cards_created, 1)
                self.assertEqual(len(srv.state.cards["amy"]), 1)

                # Verify run_forever stops promptly when stop() is signaled
                t = threading.Timer(0.15, daemon.stop)
                t.start()
                try:
                    rc = daemon.run_forever()
                finally:
                    t.cancel()
                self.assertEqual(rc, 0)
            finally:
                daemon.close()

    def test_cli_run_once_exits_nonzero_on_inlet_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeKabanServer() as srv:
            cfg_path = Path(tmp) / "inlets.toml"
            cfg_path.write_text(
                f"""
state_dir = "{Path(tmp) / "state"}"

[kaban]
url = "{srv.base_url}"

[calendar]
enabled = true
feeds = ["{Path(tmp) / "missing.ics"}"]
""",
                encoding="utf-8",
            )
            rc = main(["run", "--config", str(cfg_path), "--once"])
            self.assertEqual(rc, 1)

    def test_daemon_isolates_single_card_refusal_and_preserves_batch(self) -> None:
        state = FakeKabanState(refused_refs={"bad:card": (409, "conflict")})
        with tempfile.TemporaryDirectory() as tmp, FakeKabanServer(state) as srv:
            cfg = InletsConfig(
                state_dir=Path(tmp) / "state",
                poll_interval_seconds=1,
                kaban=KabanConfig(url=srv.base_url),
            )
            daemon = InletDaemon(cfg, inlets=[_PartialFailureInlet()])
            try:
                stats = daemon.run_once()
                self.assertEqual(len(stats), 1)
                self.assertEqual(stats[0].errors, 1)
                self.assertEqual(stats[0].cards_created, 1)
                self.assertFalse(stats[0].ok)
                self.assertFalse(daemon.store.has("bad:card"))
                self.assertTrue(daemon.store.has("good:card"))
                cards = list(srv.state.cards["amy"].values())
                self.assertEqual(len(cards), 1)
                self.assertEqual(cards[0]["external_ref"], "good:card")
                self.assertEqual(cards[0]["actor"], "agent:inlet")
                run_row = daemon.store.get_status()["inlet_runs"][0]
                self.assertEqual(run_row["last_status"], "error")
                self.assertEqual(run_row["errors"], 1)
                self.assertEqual(run_row["cards_created"], 1)
            finally:
                daemon.close()


if __name__ == "__main__":
    unittest.main()
