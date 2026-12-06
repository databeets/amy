"""Tests for config loading, secret resolution, and validation."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amy_inlets.config import (
    DEFAULT_OAUTH_KEYCHAIN_SERVICE,
    LEGACY_OAUTH_KEYCHAIN_SERVICE,
    CalendarConfig,
    ConfigError,
    EmailConfig,
    GitHubConfig,
    InletsConfig,
    KabanConfig,
    RecurrenceRule,
    SecretError,
    SlackAmyChannelConfig,
    SlackConfig,
    SlackMcpOAuthConfig,
    SlackMcpToolsConfig,
    SlackRouteRule,
    load_config,
    parse_config_dict,
    parse_token_ref,
    resolve_secret,
    resolve_shared_kaban_url,
    validate_config,
)


class ConfigTests(unittest.TestCase):
    def test_example_inlets_toml_loads_and_validates(self) -> None:
        example_path = Path(__file__).resolve().parents[1] / "examples" / "inlets.toml"
        cfg = load_config(example_path)
        self.assertEqual(cfg.kaban.url, "http://127.0.0.1:4180")
        self.assertEqual(KabanConfig().actor, "agent:inlet")
        self.assertEqual(cfg.kaban.actor, "agent:inlet")
        self.assertEqual(len(cfg.recurrence), 5)
        self.assertEqual(
            [r.id for r in cfg.recurrence],
            [
                "daily-morning",
                "daily-evening",
                "weekly-review",
                "weekly-project-watchdog",
                "monthly-postmortem-mine",
            ],
        )
        by_id = {r.id: r for r in cfg.recurrence}
        for ritual_id in (
            "daily-morning",
            "daily-evening",
            "weekly-review",
            "weekly-project-watchdog",
        ):
            self.assertEqual(by_id[ritual_id].board, "amy")
            self.assertEqual(by_id[ritual_id].lane, "process")
        self.assertEqual(by_id["monthly-postmortem-mine"].board, "incidents")
        self.assertEqual(by_id["monthly-postmortem-mine"].lane, "active")

        self.assertEqual(SlackConfig().saved_lane, "inbox")
        self.assertEqual(SlackConfig().dm_lane, "inbox")
        self.assertEqual(SlackConfig().mention_lane, "inbox")
        self.assertEqual(cfg.slack.channels, ())
        self.assertEqual(cfg.slack.saved_lane, "inbox")
        self.assertEqual(cfg.slack.dm_lane, "inbox")
        self.assertEqual(cfg.slack.mention_lane, "inbox")
        self.assertEqual(
            [(r.board, r.lane) for r in cfg.slack.routes],
            [("reviews", "inbox"), ("incidents", "active")],
        )

        self.assertEqual(GitHubConfig().lane, "inbox")
        self.assertFalse(GitHubConfig().dedup_per_sha)
        self.assertEqual(GitHubConfig().card_type, "duty:pr-review")
        self.assertEqual(cfg.github.board, "reviews")
        self.assertEqual(cfg.github.lane, "inbox")
        self.assertFalse(cfg.github.dedup_per_sha)
        self.assertEqual(cfg.github.card_type, "duty:pr-review")

        self.assertEqual(CalendarConfig().lane, "inbox")
        self.assertEqual(cfg.calendar.board, "amy")
        self.assertEqual(cfg.calendar.lane, "inbox")

        self.assertEqual(SlackAmyChannelConfig().default_lane, "process")
        self.assertEqual(SlackAmyChannelConfig().card_type, "slack-amy")
        self.assertEqual(cfg.slack_amy_channel.default_lane, "process")
        self.assertEqual(cfg.slack_amy_channel.card_type, "slack-amy")

        self.assertEqual(EmailConfig().lane, "inbox")
        self.assertEqual(cfg.email.board, "amy")
        self.assertEqual(cfg.email.lane, "inbox")
        self.assertEqual(validate_config(cfg), [])

    def test_all_inlets_default_lanes(self) -> None:
        human_lanes = {"inbox", "active"}
        example_path = Path(__file__).resolve().parents[1] / "examples" / "inlets.toml"
        example_cfg = load_config(example_path)
        parsed_empty = parse_config_dict({}, environ={}, home=Path("/nonexistent"))

        # Scheduler: `amy` recurrence duty rules default to `process` (for amy-ritual);
        # non-`amy` rules keep board default (None) unless specified (e.g. incidents -> active).
        self.assertIsNone(RecurrenceRule(id="r1", cadence="daily", title="Daily").lane)
        for rule in example_cfg.recurrence:
            if rule.board == "amy":
                self.assertEqual(rule.lane, "process")
            else:
                self.assertIn(rule.lane, human_lanes)
            self.assertNotEqual(rule.lane, "triage")

        parsed_defaults = parse_config_dict(
            {
                "recurrence": [
                    {"id": "amy-duty", "cadence": "daily", "title": "Daily"},
                    {
                        "id": "inc-duty",
                        "cadence": "monthly",
                        "day": 1,
                        "board": "incidents",
                        "title": "Audit",
                    },
                ]
            },
            environ={},
            home=Path("/nonexistent"),
        )
        self.assertEqual(parsed_defaults.recurrence[0].lane, "process")
        self.assertIsNone(parsed_defaults.recurrence[1].lane)

        # Slack: saved/DM/mention and default channel routes land in human queue lanes
        for slack_cfg in (SlackConfig(), parsed_empty.slack, example_cfg.slack):
            self.assertEqual(slack_cfg.saved_lane, "inbox")
            self.assertEqual(slack_cfg.dm_lane, "inbox")
            self.assertEqual(slack_cfg.mention_lane, "inbox")
            for route in slack_cfg.routes:
                self.assertIn(route.lane, human_lanes)
                self.assertNotEqual(route.lane, "triage")

        # GitHub, Calendar, Email: dataclass defaults, empty-dict parse, and example config
        for gh_cfg in (GitHubConfig(), parsed_empty.github, example_cfg.github):
            self.assertEqual(gh_cfg.lane, "inbox")
            self.assertNotEqual(gh_cfg.lane, "triage")
        for cal_cfg in (CalendarConfig(), parsed_empty.calendar, example_cfg.calendar):
            self.assertEqual(cal_cfg.lane, "inbox")
            self.assertNotEqual(cal_cfg.lane, "triage")
        for email_cfg in (EmailConfig(), parsed_empty.email, example_cfg.email):
            self.assertEqual(email_cfg.lane, "inbox")
            self.assertNotEqual(email_cfg.lane, "triage")

    def test_rejects_plaintext_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "inlets.toml"
            p.write_text(
                '[slack]\nenabled = true\ntoken = "xoxb-plaintext-secret"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError) as ctx:
                load_config(p)
            self.assertIn("plaintext secret key 'slack.token' is forbidden", str(ctx.exception))

    def test_rejects_unknown_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "inlets.toml"
            p.write_text('[slack]\ntoken_envs = "SLACK_BOT_TOKEN"\n', encoding="utf-8")
            with self.assertRaises(ConfigError) as ctx:
                load_config(p)
            self.assertIn("unknown configuration key", str(ctx.exception))

    def test_resolves_secret_from_env_cmd_and_file(self) -> None:
        self.assertEqual(
            resolve_secret(env_name="MY_TOK", environ={"MY_TOK": " secret-1 \n"}),
            "secret-1",
        )
        self.assertEqual(
            resolve_secret(
                env_name="UNSET_TOK",
                cmd=("security", "find-generic-password"),
                environ={},
                cmd_runner=lambda cmd: f"cmd-val-{cmd[0]}\n",
            ),
            "cmd-val-security",
        )
        with tempfile.TemporaryDirectory() as tmp:
            tok_file = Path(tmp) / "kaban.token"
            tok_file.write_text("kaban_abc\n", encoding="utf-8")
            self.assertEqual(resolve_secret(file_path=tok_file), "kaban_abc")

        with self.assertRaises(SecretError):
            resolve_secret(env_name="MISSING", required=True, label="slack.token", environ={})

    def test_validation_catches_invalid_fields(self) -> None:
        cfg = InletsConfig(
            timezone="Mars/Olympus_Mons",
            poll_interval_seconds=0,
            kaban=KabanConfig(url="ftp://bad", timeout_seconds=-1, token_env="1BAD"),
            recurrence=(
                RecurrenceRule(id="bad id", cadence="hourly", title="", board=""),
                RecurrenceRule(id="dup", cadence="weekly", title="X", weekday="funday"),
                RecurrenceRule(id="dup", cadence="monthly", title="Y", day=45, at="25:99"),
                RecurrenceRule(
                    id="intv", cadence="interval_minutes", title="Z", interval_minutes=0
                ),
            ),
            slack=SlackConfig(
                enabled=True,
                token_env=None,
                poll_saved=False,
                poll_dms=False,
                channels=(),
                routes=(SlackRouteRule(pattern="[unclosed", board=""),),
            ),
            github=GitHubConfig(enabled=True, repos=("not-a-repo",), username="", token_env=None),
            calendar=CalendarConfig(enabled=True, feeds=(), lookahead_hours=0),
            email=EmailConfig(enabled=True, host="", port=70000, username=""),
        )
        errors = validate_config(cfg)
        joined = "\n".join(errors)
        self.assertIn("timezone:", joined)
        self.assertIn("kaban.url:", joined)
        self.assertIn("recurrence[0].id:", joined)
        self.assertIn("recurrence[0].cadence:", joined)
        self.assertIn("recurrence[1].weekday:", joined)
        self.assertIn("recurrence[2].id: duplicate", joined)
        self.assertIn("recurrence[2].day:", joined)
        self.assertIn("recurrence[2].at:", joined)
        self.assertIn("recurrence[3].interval_minutes:", joined)
        self.assertIn("slack.routes[0].pattern:", joined)
        self.assertIn("github.repos[0]:", joined)
        self.assertIn("github.username:", joined)
        self.assertIn("calendar.feeds:", joined)
        self.assertIn("email.host:", joined)
        self.assertIn("email.port:", joined)

    def test_supports_table_keyed_recurrence_and_relative_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p = base / "inlets.toml"
            p.write_text(
                """
state_dir = "my-state"

[calendar]
enabled = true
feeds = ["local.ics"]

[recurrence.standup]
cadence = "daily"
weekdays_only = true
at = "09:15"
board = "amy"
lane = "triage"
title = "Standup prep {date}"
""",
                encoding="utf-8",
            )
            cfg = load_config(p)
            self.assertEqual(cfg.state_dir, (base / "my-state").resolve())
            self.assertEqual(cfg.calendar.feeds[0], str((base / "local.ics").resolve()))
            self.assertEqual(len(cfg.recurrence), 1)
            self.assertEqual(cfg.recurrence[0].id, "standup")
            self.assertEqual(cfg.kaban.actor, "agent:inlet")

    def test_parses_github_dedup_per_sha_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "inlets.toml"
            p.write_text(
                '[github]\nenabled = true\nrepos = ["acme/core"]\nusername = "dev"\n'
                "dedup_per_sha = true\n",
                encoding="utf-8",
            )
            cfg = load_config(p)
            self.assertTrue(cfg.github.dedup_per_sha)

    def test_yaml_config_gives_clear_error_when_pyyaml_absent_or_loads_when_present(self) -> None:
        import importlib.util

        with tempfile.TemporaryDirectory() as tmp:
            yml = Path(tmp) / "inlets.yaml"
            yml.write_text("timezone: UTC\n", encoding="utf-8")
            if importlib.util.find_spec("yaml") is None:
                with self.assertRaises(ConfigError) as ctx:
                    load_config(yml)
                self.assertIn("optional PyYAML", str(ctx.exception))
            else:
                cfg = load_config(yml)
                self.assertEqual(cfg.timezone, "UTC")

    def test_slack_amy_channel_oauth_full_config_parses_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p = base / "inlets.toml"
            p.write_text(
                """
[slack_amy_channel]
enabled = true
backend = "mcp"
channel_id = "C_AMY"
mcp_url = "https://mcp.example.com/mcp"

[slack_amy_channel.oauth]
enabled = true
client_id = "amy-mcp-client"
client_secret_env = "MCP_CLIENT_SECRET"
client_secret_cmd = ["security", "find-generic-password", "-s", "mcp-client", "-w"]
scopes = ["channels:read", "reactions:write"]
resource = "https://mcp.example.com/mcp"
callback_host = "127.0.0.1"
callback_port = 8400
callback_path = "/oauth/callback"
login_timeout_seconds = 120.5
token_store = "file"
keychain_service = "amy-inlets.mcp-oauth.test"
token_file = "tokens/mcp-oauth.json"
""",
                encoding="utf-8",
            )
            cfg = load_config(p)
            oauth = cfg.slack_amy_channel.oauth
            self.assertTrue(oauth.enabled)
            self.assertEqual(oauth.client_id, "amy-mcp-client")
            self.assertEqual(oauth.client_secret_env, "MCP_CLIENT_SECRET")
            self.assertEqual(
                oauth.client_secret_cmd,
                ("security", "find-generic-password", "-s", "mcp-client", "-w"),
            )
            self.assertEqual(oauth.scopes, ("channels:read", "reactions:write"))
            self.assertEqual(oauth.resource, "https://mcp.example.com/mcp")
            self.assertEqual(oauth.callback_host, "127.0.0.1")
            self.assertEqual(oauth.callback_port, 8400)
            self.assertEqual(oauth.callback_path, "/oauth/callback")
            self.assertEqual(oauth.login_timeout_seconds, 120.5)
            self.assertEqual(oauth.token_store, "file")
            self.assertEqual(oauth.keychain_service, "amy-inlets.mcp-oauth.test")
            self.assertEqual(oauth.token_file, (base / "tokens" / "mcp-oauth.json").resolve())
            self.assertEqual(validate_config(cfg), [])

            for host in ("localhost", "::1"):
                for store_mode in ("auto", "keychain", "file"):
                    variant = InletsConfig(
                        slack_amy_channel=SlackAmyChannelConfig(
                            enabled=True,
                            backend="mcp",
                            channel_id="C_AMY",
                            mcp_url="https://mcp.example.com/mcp",
                            oauth=SlackMcpOAuthConfig(
                                enabled=True,
                                callback_host=host,
                                token_store=store_mode,
                            ),
                        )
                    )
                    self.assertEqual(validate_config(variant), [])

    def test_slack_amy_channel_oauth_rejects_plaintext_secrets_and_unknown_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "inlets.toml"
            for secret_key in ("client_secret", "refresh_token", "id_token", "access_token"):
                p.write_text(
                    f'[slack_amy_channel.oauth]\n{secret_key} = "super-secret"\n',
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigError) as ctx:
                    load_config(p)
                self.assertIn(
                    f"plaintext secret key 'slack_amy_channel.oauth.{secret_key}' is forbidden",
                    str(ctx.exception),
                )

            p.write_text(
                '[slack_amy_channel.oauth]\nclient_ids = "typo-key"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError) as ctx_unknown:
                load_config(p)
            self.assertIn(
                "slack_amy_channel.oauth: unknown configuration key",
                str(ctx_unknown.exception),
            )
            self.assertIn("client_ids", str(ctx_unknown.exception))

    def test_slack_amy_channel_oauth_validation_errors(self) -> None:
        web_api_cfg = InletsConfig(
            slack_amy_channel=SlackAmyChannelConfig(
                enabled=True,
                backend="web_api",
                channel_id="C_AMY",
                token_env="SLACK_BOT_TOKEN",
                oauth=SlackMcpOAuthConfig(enabled=True),
            )
        )
        self.assertIn(
            "slack_amy_channel.oauth.enabled = true requires backend = 'mcp'",
            "\n".join(validate_config(web_api_cfg)),
        )

        for static_kwargs in (
            {"token_env": "STATIC_MCP_TOKEN"},
            {"token_cmd": ("echo", "static-mcp-token")},
        ):
            static_conflict = InletsConfig(
                slack_amy_channel=SlackAmyChannelConfig(
                    enabled=True,
                    backend="mcp",
                    channel_id="C_AMY",
                    mcp_url="https://mcp.example.com/mcp",
                    oauth=SlackMcpOAuthConfig(enabled=True),
                    **static_kwargs,
                )
            )
            self.assertIn(
                "slack_amy_channel.oauth.enabled = true cannot be combined with "
                "token_env or token_cmd",
                "\n".join(validate_config(static_conflict)),
            )

        bad_oauth_cfg = InletsConfig(
            slack_amy_channel=SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url="https://mcp.example.com/mcp",
                oauth=SlackMcpOAuthConfig(
                    enabled=True,
                    client_id=None,
                    client_secret_env="CLIENT_SECRET",
                    callback_host="0.0.0.0",
                    callback_port=70000,
                    callback_path="callback",
                    login_timeout_seconds=0.0,
                    token_store="redis",
                    keychain_service="bad service",
                    resource="ftp://bad.example.com",
                ),
            )
        )
        errors = "\n".join(validate_config(bad_oauth_cfg))
        self.assertIn(
            "slack_amy_channel.oauth: client_secret_env/client_secret_cmd requires client_id",
            errors,
        )
        self.assertIn("slack_amy_channel.oauth.callback_host:", errors)
        self.assertIn("slack_amy_channel.oauth.callback_port:", errors)
        self.assertIn("slack_amy_channel.oauth.callback_path:", errors)
        self.assertIn("slack_amy_channel.oauth.login_timeout_seconds:", errors)
        self.assertIn("slack_amy_channel.oauth.token_store:", errors)
        self.assertIn("slack_amy_channel.oauth.keychain_service:", errors)
        self.assertIn("slack_amy_channel.oauth.resource:", errors)

        cmd_without_cid = InletsConfig(
            slack_amy_channel=SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url="https://mcp.example.com/mcp",
                oauth=SlackMcpOAuthConfig(
                    client_id="   ",
                    client_secret_cmd=("echo", "secret"),
                ),
            )
        )
        self.assertIn(
            "slack_amy_channel.oauth: client_secret_env/client_secret_cmd requires client_id",
            "\n".join(validate_config(cmd_without_cid)),
        )

    def test_slack_amy_channel_defaults_legacy_compat_and_validation(self) -> None:
        default_cfg = SlackAmyChannelConfig()
        parsed_empty = parse_config_dict({})
        for ac in (default_cfg, parsed_empty.slack_amy_channel):
            self.assertEqual(ac.target_board, "amy")
            self.assertEqual(ac.default_lane, "process")
            self.assertEqual(ac.card_type, "slack-amy")
            self.assertIsNone(ac.capture_emoji)
            self.assertEqual(ac.effective_capture_emoji, "inbox_tray")
            self.assertEqual(ac.max_pages, 20)
            self.assertEqual(ac.watermark_overlap_seconds, 300)
            self.assertEqual(ac.mcp.cursor_arg, "cursor")
            self.assertEqual(ac.mcp.latest_arg, "latest")
            self.assertEqual(ac.mcp.response_format_arg, "response_format")
            self.assertEqual(ac.mcp.response_format, "")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "inlets.toml"
            p.write_text(
                """
[slack_amy_channel]
enabled = true
backend = "mcp"
channel_id = "C_AMY"
mcp_url = "https://mcp.example.com/mcp"
capture_emoji = ":bookmark:"
max_pages = 5
watermark_overlap_seconds = 60
processed_emoji = ":inbox_tray:"

[slack_amy_channel.mcp]
history_tool = "slack_slack_read_channel"
add_reaction_tool = "slack_slack_add_reaction"
channel_arg = "channel_id"
reaction_ts_arg = "message_ts"
emoji_arg = "emoji"
cursor_arg = "page_cursor"
latest_arg = "before_ts"
response_format_arg = "output_format"
response_format = "json"
permalink_tool = ""
""",
                encoding="utf-8",
            )
            cfg = load_config(p)
            ac = cfg.slack_amy_channel
            self.assertEqual(ac.capture_emoji, "bookmark")
            self.assertEqual(ac.effective_capture_emoji, "bookmark")
            self.assertEqual(ac.max_pages, 5)
            self.assertEqual(ac.watermark_overlap_seconds, 60)
            self.assertEqual(ac.mcp.history_tool, "slack_slack_read_channel")
            self.assertEqual(ac.mcp.add_reaction_tool, "slack_slack_add_reaction")
            self.assertEqual(ac.mcp.channel_arg, "channel_id")
            self.assertEqual(ac.mcp.reaction_ts_arg, "message_ts")
            self.assertEqual(ac.mcp.emoji_arg, "emoji")
            self.assertEqual(ac.mcp.cursor_arg, "page_cursor")
            self.assertEqual(ac.mcp.latest_arg, "before_ts")
            self.assertEqual(ac.mcp.response_format_arg, "output_format")
            self.assertEqual(ac.mcp.response_format, "json")
            self.assertEqual(ac.mcp.permalink_tool, "")
            self.assertEqual(validate_config(cfg), [])

            # Legacy processed_emoji remains effective fallback when capture_emoji is omitted
            p_legacy = Path(tmp) / "legacy.toml"
            p_legacy.write_text(
                """
[slack_amy_channel]
enabled = true
backend = "mcp"
channel_id = "C_AMY"
mcp_url = "https://mcp.example.com/mcp"
processed_emoji = ":eyes:"
watermark_overlap_seconds = 0
""",
                encoding="utf-8",
            )
            legacy_cfg = load_config(p_legacy)
            self.assertIsNone(legacy_cfg.slack_amy_channel.capture_emoji)
            self.assertEqual(legacy_cfg.slack_amy_channel.effective_capture_emoji, "eyes")
            self.assertEqual(legacy_cfg.slack_amy_channel.watermark_overlap_seconds, 0)
            self.assertEqual(validate_config(legacy_cfg), [])

        removed_keys: dict[str, object] = {
            "urgent_lane": "up-next",
            "urgent_keywords": ["urgent"],
            "source_link_mode": "original",
            "fetch_original_thread": True,
            "completed_emoji": "white_check_mark",
            "discarded_emoji": "wastebasket",
            "reply_in_thread": True,
            "sync_status_reactions": True,
            "replace_processed_emoji": True,
            "reply_on_status_change": True,
            "completed_lanes": ["done"],
            "discarded_lanes": ["wont-do"],
            "kaban_web_url": "https://kaban.example.com",
        }
        for dead_key, sample_val in removed_keys.items():
            with self.subTest(removed_key=dead_key), self.assertRaises(ConfigError) as ctx_dead:
                parse_config_dict({"slack_amy_channel": {dead_key: sample_val}})
            self.assertIn("unknown configuration key", str(ctx_dead.exception))
            self.assertIn(dead_key, str(ctx_dead.exception))

        bad_cfg = InletsConfig(
            slack_amy_channel=SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url="https://mcp.example.com/mcp",
                capture_emoji=" : ",
                max_pages=0,
                watermark_overlap_seconds=-1,
                mcp=SlackMcpToolsConfig(
                    cursor_arg="",
                    latest_arg=" ",
                    response_format_arg="",
                ),
            )
        )
        errors = "\n".join(validate_config(bad_cfg))
        self.assertIn("slack_amy_channel.capture_emoji:", errors)
        self.assertIn("slack_amy_channel.max_pages:", errors)
        self.assertIn("slack_amy_channel.watermark_overlap_seconds:", errors)
        self.assertIn("slack_amy_channel.mcp.cursor_arg:", errors)
        self.assertIn("slack_amy_channel.mcp.latest_arg:", errors)
        self.assertIn("slack_amy_channel.mcp.response_format_arg:", errors)

        bool_cfg = InletsConfig(
            slack_amy_channel=SlackAmyChannelConfig(
                max_pages=True,  # type: ignore[arg-type]
                watermark_overlap_seconds=False,  # type: ignore[arg-type]
            )
        )
        bool_errors = "\n".join(validate_config(bool_cfg))
        self.assertIn("slack_amy_channel.max_pages:", bool_errors)
        self.assertIn("slack_amy_channel.watermark_overlap_seconds:", bool_errors)

    def test_oauth_keychain_service_defaults_to_databeets_inlets(self) -> None:
        self.assertEqual(DEFAULT_OAUTH_KEYCHAIN_SERVICE, "databeets.inlets")
        self.assertEqual(LEGACY_OAUTH_KEYCHAIN_SERVICE, "amy-inlets.mcp-oauth")
        self.assertEqual(SlackMcpOAuthConfig().keychain_service, "databeets.inlets")
        self.assertEqual(
            parse_config_dict({}, environ={}, home=Path("/nonexistent"))
            .slack_amy_channel.oauth.keychain_service,
            "databeets.inlets",
        )

    def test_parse_token_ref_and_resolve_secret_schemes(self) -> None:
        self.assertEqual(
            parse_token_ref("keychain:databeets.kaban/agent:amy"),
            ("keychain", "databeets.kaban/agent:amy"),
        )
        self.assertEqual(
            parse_token_ref("keychain:svc:1/user@example.com/sub"),
            ("keychain", "svc:1/user@example.com/sub"),
        )
        self.assertEqual(parse_token_ref("file:tokens/kaban.token"), ("file", "tokens/kaban.token"))
        self.assertEqual(parse_token_ref("env:KABAN_TOKEN"), ("env", "KABAN_TOKEN"))

        for bad_ref in (
            "",
            "   ",
            " keychain:svc/acct",
            "noscheme",
            "vault:secret/path",
            "keychain:missing_slash",
            "keychain:bad space/acct",
            "keychain:svc/bad space",
            "keychain:/acct",
            "keychain:svc/",
            "file:",
            "file:   ",
            "env:1BAD",
            "env:BAD VAR",
        ):
            with self.assertRaises(ConfigError, msg=bad_ref):
                parse_token_ref(bad_ref)
            with self.assertRaises(SecretError, msg=bad_ref):
                resolve_secret(ref=bad_ref)

        # env:<VAR>
        self.assertEqual(
            resolve_secret(ref="env:MY_SECRET", environ={"MY_SECRET": " tok-123 \n"}),
            "tok-123",
        )
        self.assertIsNone(resolve_secret(ref="env:MY_SECRET", environ={}, required=False))
        with self.assertRaises(SecretError):
            resolve_secret(ref="env:MY_SECRET", environ={}, required=True, label="kaban.token")

        # keychain:<service>/<account> on darwin vs non-darwin (mocked, never real Keychain)
        seen_argvs: list[list[str]] = []

        def _kc_ok(argv: list[str] | tuple[str, ...]) -> subprocess.CompletedProcess[str]:
            seen_argvs.append(list(argv))
            return subprocess.CompletedProcess(list(argv), 0, stdout="kc-secret\n", stderr="")

        self.assertEqual(
            resolve_secret(
                ref="keychain:databeets.kaban/agent:amy",
                platform="darwin",
                keychain_runner=_kc_ok,  # type: ignore[arg-type]
            ),
            "kc-secret",
        )
        self.assertEqual(
            seen_argvs[0],
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                "databeets.kaban",
                "-a",
                "agent:amy",
                "-w",
            ],
        )

        # Exit 44 -> None when optional, SecretError when required
        def _kc_missing(argv: list[str] | tuple[str, ...]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(list(argv), 44, stdout="", stderr="")

        self.assertIsNone(
            resolve_secret(
                ref="keychain:databeets.inlets/missing",
                platform="darwin",
                required=False,
                keychain_runner=_kc_missing,  # type: ignore[arg-type]
            )
        )
        with self.assertRaises(SecretError):
            resolve_secret(
                ref="keychain:databeets.inlets/missing",
                platform="darwin",
                required=True,
                keychain_runner=_kc_missing,  # type: ignore[arg-type]
            )

        # Non-44 keychain error -> SecretError even when required=False
        def _kc_err(argv: list[str] | tuple[str, ...]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(list(argv), 36, stdout="", stderr="locked")

        with self.assertRaises(SecretError):
            resolve_secret(
                ref="keychain:databeets.inlets/locked",
                platform="darwin",
                required=False,
                keychain_runner=_kc_err,  # type: ignore[arg-type]
            )

        # Non-darwin -> clear macOS-only SecretError
        with self.assertRaises(SecretError) as ctx_linux:
            resolve_secret(
                ref="keychain:databeets.inlets/slack",
                platform="linux",
                keychain_runner=_kc_ok,  # type: ignore[arg-type]
            )
        self.assertIn("macOS", str(ctx_linux.exception))

        # file:<path> with base_dir, ~ expansion, 0600 enforcement, and regular-file enforcement
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            secret_dir = base / "secrets"
            secret_dir.mkdir()
            rel_tok = secret_dir / "kaban.token"
            rel_tok.write_text("file-tok-1\n", encoding="utf-8")
            rel_tok.chmod(0o600)
            self.assertEqual(
                resolve_secret(ref="file:secrets/kaban.token", base_dir=base),
                "file-tok-1",
            )

            # ~ expansion
            home_tok = base / "home-tok"
            home_tok.write_text("home-tok-2\n", encoding="utf-8")
            home_tok.chmod(0o400)
            with patch.dict(os.environ, {"HOME": str(base)}):
                self.assertEqual(
                    resolve_secret(ref="file:~/home-tok", base_dir=secret_dir),
                    "home-tok-2",
                )

            # Reject insecure permissions on POSIX
            if os.name == "posix":
                rel_tok.chmod(0o644)
                with self.assertRaises(SecretError) as ctx_perm:
                    resolve_secret(ref="file:secrets/kaban.token", base_dir=base)
                self.assertIn("0o644", str(ctx_perm.exception))

            # Reject directory (non-regular file)
            with self.assertRaises(SecretError) as ctx_dir:
                resolve_secret(ref="file:secrets", base_dir=base)
            self.assertIn("not a regular file", str(ctx_dir.exception))

            # Missing file -> SecretError
            with self.assertRaises(SecretError):
                resolve_secret(ref="file:secrets/missing.token", base_dir=base)

    def test_token_ref_validation_and_mutual_exclusivity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "inlets.toml"
            # Valid TOML using token_ref everywhere without secrets existing at validate time
            cfg_path.write_text(
                """
[kaban]
token_ref = "keychain:databeets.kaban/inlets"

[slack]
enabled = true
token_ref = "keychain:databeets.inlets/slack-bot"
app_token_ref = "env:SLACK_APP_TOKEN"

[slack_realtime]
enabled = true
token_ref = "file:tokens/slack-user.token"

[slack_amy_channel]
enabled = true
backend = "web_api"
channel_id = "C_AMY"
token_ref = "keychain:databeets.inlets/slack-channel"

[github]
enabled = true
repos = ["acme/core"]
username = "dev"
token_ref = "env:GH_TOK"

[calendar]
enabled = true
feeds = ["local.ics"]
token_ref = "env:CAL_TOK"

[email]
enabled = true
host = "imap.example.com"
username = "eng@example.com"
password_ref = "keychain:databeets.inlets/imap"
""",
                encoding="utf-8",
            )
            cfg = load_config(cfg_path, environ={}, home=Path(tmp))
            self.assertEqual(cfg.kaban.token_ref, "keychain:databeets.kaban/inlets")
            self.assertEqual(cfg.slack.token_ref, "keychain:databeets.inlets/slack-bot")
            self.assertIsNone(cfg.slack.token_env)
            self.assertEqual(cfg.slack_realtime.token_ref, "file:tokens/slack-user.token")
            self.assertIsNone(cfg.slack_realtime.token_env)
            self.assertEqual(cfg.github.token_ref, "env:GH_TOK")
            self.assertIsNone(cfg.github.token_env)
            self.assertEqual(cfg.email.password_ref, "keychain:databeets.inlets/imap")
            self.assertEqual(validate_config(cfg), [])

            # Conflicts when token_ref is combined with legacy fields in TOML
            conflict_toml = Path(tmp) / "conflict.toml"
            conflict_toml.write_text(
                """
[kaban]
token_ref = "keychain:databeets.kaban/inlets"
token_env = "KABAN_TOKEN"

[slack]
enabled = true
token_ref = "keychain:databeets.inlets/slack-bot"
token_env = "SLACK_BOT_TOKEN"

[github]
enabled = true
repos = ["acme/core"]
username = "dev"
token_ref = "env:GH_TOK"
token_cmd = ["gh", "auth", "token"]
""",
                encoding="utf-8",
            )
            parsed_conflict = load_config(
                conflict_toml, validate=False, environ={}, home=Path(tmp)
            )
            conflict_errs = "\n".join(validate_config(parsed_conflict))
            self.assertIn("kaban.token_ref: cannot be combined with token_env", conflict_errs)
            self.assertIn("slack.token_ref: cannot be combined with token_env", conflict_errs)
            self.assertIn("github.token_ref: cannot be combined with token_cmd", conflict_errs)

        # Dataclass mutual exclusivity checks + invalid token_ref syntax
        bad = InletsConfig(
            kaban=KabanConfig(
                token_ref="badscheme:x",
                token_file=Path("/tmp/kaban.token"),
            ),
            slack_amy_channel=SlackAmyChannelConfig(
                enabled=True,
                backend="mcp",
                channel_id="C_AMY",
                mcp_url="https://mcp.example.com/mcp",
                token_ref="env:STATIC_TOK",
                oauth=SlackMcpOAuthConfig(
                    enabled=True,
                    client_secret_ref="env:SECRET",
                ),
            ),
            email=EmailConfig(
                enabled=True,
                host="imap.example.com",
                username="u",
                password_ref="env:P",
                token_env="T",
            ),
        )
        errs = "\n".join(validate_config(bad))
        self.assertIn("kaban.token_ref:", errs)
        self.assertIn("cannot be combined with token_file", errs)
        self.assertIn(
            "slack_amy_channel.oauth.enabled = true cannot be combined with token_ref", errs
        )
        self.assertIn("slack_amy_channel.oauth: client_secret_ref requires client_id", errs)
        self.assertIn("email.password_ref: cannot be combined with token_env", errs)

    def test_shared_config_toml_url_fallback_and_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home_dir = root / "home"
            xdg_dir = root / "xdg"
            cfg_dir = root / "inlets-dir"
            override_file = root / "override-config.toml"
            cfg_dir.mkdir(parents=True)

            # 1. Default when nothing exists
            self.assertIsNone(
                resolve_shared_kaban_url(
                    config_path=cfg_dir / "inlets.toml",
                    environ={},
                    home=home_dir,
                )
            )
            inlets_file = cfg_dir / "inlets.toml"
            inlets_file.write_text('timezone = "UTC"\n', encoding="utf-8")
            self.assertEqual(
                load_config(inlets_file, environ={}, home=home_dir).kaban.url,
                "http://127.0.0.1:4180",
            )

            # 2. $HOME/.config/databeets/config.toml ([client].url)
            home_cfg = home_dir / ".config" / "databeets" / "config.toml"
            home_cfg.parent.mkdir(parents=True)
            home_cfg.write_text('[client]\nurl = "http://127.0.0.1:5100/"\n', encoding="utf-8")
            self.assertEqual(
                load_config(inlets_file, environ={}, home=home_dir).kaban.url,
                "http://127.0.0.1:5100",
            )

            # 3. $XDG_CONFIG_HOME/databeets/config.toml overrides $HOME (top url beats [client].url)
            xdg_cfg = xdg_dir / "databeets" / "config.toml"
            xdg_cfg.parent.mkdir(parents=True)
            xdg_cfg.write_text(
                'url = "http://127.0.0.1:5200"\n[client]\nurl = "http://127.0.0.1:5299"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                load_config(
                    inlets_file,
                    environ={"XDG_CONFIG_HOME": str(xdg_dir)},
                    home=home_dir,
                ).kaban.url,
                "http://127.0.0.1:5200",
            )

            # 4. Sibling config_path.parent / "config.toml" overrides XDG
            sibling_cfg = cfg_dir / "config.toml"
            sibling_cfg.write_text('url = "http://127.0.0.1:5300"\n', encoding="utf-8")
            self.assertEqual(
                load_config(
                    inlets_file,
                    environ={"XDG_CONFIG_HOME": str(xdg_dir)},
                    home=home_dir,
                ).kaban.url,
                "http://127.0.0.1:5300",
            )

            # 5. $DATABEETS_CONFIG overrides sibling and XDG
            override_file.write_text('url = "http://127.0.0.1:5400"\n', encoding="utf-8")
            self.assertEqual(
                load_config(
                    inlets_file,
                    environ={
                        "DATABEETS_CONFIG": str(override_file),
                        "XDG_CONFIG_HOME": str(xdg_dir),
                    },
                    home=home_dir,
                ).kaban.url,
                "http://127.0.0.1:5400",
            )

            # 6. Explicit [kaban].url in inlets.toml always wins
            explicit_inlets = cfg_dir / "explicit.toml"
            explicit_inlets.write_text(
                '[kaban]\nurl = "http://127.0.0.1:6100"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                load_config(
                    explicit_inlets,
                    environ={"DATABEETS_CONFIG": str(override_file)},
                    home=home_dir,
                ).kaban.url,
                "http://127.0.0.1:6100",
            )


if __name__ == "__main__":
    unittest.main()
