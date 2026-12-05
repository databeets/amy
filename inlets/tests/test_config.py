"""Tests for config loading, secret resolution, and validation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from amy_inlets.config import (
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
    resolve_secret,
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
            self.assertEqual(by_id[ritual_id].lane, "inbox")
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

        self.assertEqual(EmailConfig().lane, "inbox")
        self.assertEqual(cfg.email.board, "amy")
        self.assertEqual(cfg.email.lane, "inbox")
        self.assertEqual(validate_config(cfg), [])

    def test_all_inlets_default_to_human_queue_lanes(self) -> None:
        human_lanes = {"inbox", "active"}
        example_path = Path(__file__).resolve().parents[1] / "examples" / "inlets.toml"
        example_cfg = load_config(example_path)
        parsed_empty = parse_config_dict({})

        # Scheduler: example rules use human queue lanes; minimal rule uses board default (None)
        self.assertIsNone(RecurrenceRule(id="r1", cadence="daily", title="Daily").lane)
        for rule in example_cfg.recurrence:
            self.assertIn(rule.lane, human_lanes)
            self.assertNotEqual(rule.lane, "triage")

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
            self.assertEqual(ac.default_lane, "inbox")
            self.assertEqual(ac.card_type, "note")
            self.assertIsNone(ac.capture_emoji)
            self.assertEqual(ac.effective_capture_emoji, "inbox_tray")
            self.assertEqual(ac.max_pages, 20)
            self.assertEqual(ac.watermark_overlap_seconds, 300)
            self.assertFalse(ac.reply_in_thread)
            self.assertFalse(ac.sync_status_reactions)
            self.assertFalse(ac.replace_processed_emoji)
            self.assertFalse(ac.reply_on_status_change)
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
urgent_lane = "up-next"
urgent_keywords = ["urgent", "p0"]
source_link_mode = "both"
fetch_original_thread = true
kaban_web_url = "https://kaban.example.com"
processed_emoji = ":inbox_tray:"
completed_emoji = ":white_check_mark:"
discarded_emoji = ":wastebasket:"
reply_in_thread = true
sync_status_reactions = true
replace_processed_emoji = true
reply_on_status_change = true
completed_lanes = ["done"]
discarded_lanes = ["wont-do"]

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


if __name__ == "__main__":
    unittest.main()
