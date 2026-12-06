"""Tests for CLI (`validate`, `run`, `status`) and daemon fault isolation."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from amy_inlets.cli import main, resolve_config_path
from amy_inlets.config import ConfigError, InletsConfig, KabanConfig
from amy_inlets.daemon import InletDaemon, build_kaban_client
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

    def test_resolve_config_path_priority_and_optional_cli_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home_dir = root / "home"
            xdg_dir = root / "xdg"
            legacy_cfg = root / "homebrew" / "etc" / "amy-inlets" / "inlets.toml"
            explicit_cfg = root / "explicit.toml"
            env_cfg = root / "from-env.toml"
            xdg_cfg = xdg_dir / "databeets" / "inlets.toml"
            home_cfg = home_dir / ".config" / "databeets" / "inlets.toml"

            # 1. Missing everywhere -> ConfigError with clear guidance
            with self.assertRaises(ConfigError) as ctx_missing:
                resolve_config_path(
                    None,
                    environ={},
                    home=home_dir,
                    legacy_path=legacy_cfg,
                )
            self.assertIn("~/.config/databeets/inlets.toml", str(ctx_missing.exception))
            self.assertIn("--config", str(ctx_missing.exception))

            # 2. Legacy Homebrew fallback
            legacy_cfg.parent.mkdir(parents=True)
            legacy_cfg.write_text('timezone = "UTC"\n', encoding="utf-8")
            self.assertEqual(
                resolve_config_path(None, environ={}, home=home_dir, legacy_path=legacy_cfg),
                legacy_cfg,
            )

            # 3. $HOME/.config/databeets/inlets.toml overrides legacy
            home_cfg.parent.mkdir(parents=True)
            home_cfg.write_text('timezone = "UTC"\n', encoding="utf-8")
            self.assertEqual(
                resolve_config_path(None, environ={}, home=home_dir, legacy_path=legacy_cfg),
                home_cfg,
            )

            # 4. $XDG_CONFIG_HOME/databeets/inlets.toml overrides $HOME
            xdg_cfg.parent.mkdir(parents=True)
            xdg_cfg.write_text('timezone = "UTC"\n', encoding="utf-8")
            self.assertEqual(
                resolve_config_path(
                    None,
                    environ={"XDG_CONFIG_HOME": str(xdg_dir)},
                    home=home_dir,
                    legacy_path=legacy_cfg,
                ),
                xdg_cfg,
            )

            # 5. AMY_INLETS_CONFIG overrides XDG
            env_cfg.write_text('timezone = "UTC"\n', encoding="utf-8")
            self.assertEqual(
                resolve_config_path(
                    None,
                    environ={
                        "AMY_INLETS_CONFIG": str(env_cfg),
                        "XDG_CONFIG_HOME": str(xdg_dir),
                    },
                    home=home_dir,
                    legacy_path=legacy_cfg,
                ),
                env_cfg,
            )

            # 6. Explicit --config overrides AMY_INLETS_CONFIG and expands ~
            with patch.dict(os.environ, {"HOME": str(home_dir)}):
                self.assertEqual(
                    resolve_config_path(
                        "~/custom.toml",
                        environ={"AMY_INLETS_CONFIG": str(env_cfg)},
                        home=home_dir,
                        legacy_path=legacy_cfg,
                    ),
                    home_dir / "custom.toml",
                )
            self.assertEqual(
                resolve_config_path(
                    str(explicit_cfg),
                    environ={"AMY_INLETS_CONFIG": str(env_cfg)},
                    home=home_dir,
                    legacy_path=legacy_cfg,
                ),
                explicit_cfg,
            )

            # 7. CLI works without --config (validate/run dry-run) and exits 2 when absent
            auth_state = FakeKabanState(expected_token="kaban_test_secret")
            with FakeKabanServer(auth_state) as srv:
                state_dir = root / "state"
                tok_file = root / "kaban.token"
                tok_file.write_text("kaban_test_secret\n", encoding="utf-8")
                tok_file.chmod(0o600)
                env_cfg.write_text(
                    f"""
state_dir = "{state_dir}"
timezone = "UTC"

[kaban]
url = "{srv.base_url}"
token_ref = "file:kaban.token"

[[recurrence]]
id = "pulse-auth"
cadence = "interval_minutes"
interval_minutes = 60
title = "Authenticated pulse"
""",
                    encoding="utf-8",
                )
                with patch.dict(os.environ, {"AMY_INLETS_CONFIG": str(env_cfg)}):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        self.assertEqual(main(["validate"]), 0)
                    self.assertIn(str(env_cfg), out.getvalue())
                    self.assertEqual(main(["run", "--once", "--dry-run"]), 0)
                    self.assertEqual(main(["run", "--once"]), 0)
                cards = list(auth_state.cards["amy"].values())
                self.assertEqual(len(cards), 1)
                self.assertEqual(cards[0]["lane"], "process")

                # build_kaban_client passes base_dir so relative file: token_ref resolves cleanly
                from amy_inlets.config import load_config

                loaded = load_config(env_cfg, environ={}, home=home_dir)
                client = build_kaban_client(loaded)
                self.assertEqual(client._token, "kaban_test_secret")

            missing_dir = root / "empty-home"
            missing_dir.mkdir()
            with (
                patch("amy_inlets.cli.LEGACY_HOMEBREW_CONFIG_PATH", root / "no-legacy.toml"),
                patch.dict(
                    os.environ,
                    {
                        "AMY_INLETS_CONFIG": "",
                        "XDG_CONFIG_HOME": str(missing_dir / "xdg"),
                        "HOME": str(missing_dir),
                    },
                ),
            ):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = main(["validate"])
                self.assertEqual(rc, 2)
                self.assertIn("~/.config/databeets/inlets.toml", err.getvalue())
                self.assertIn("--config", err.getvalue())


if __name__ == "__main__":
    unittest.main()
