"""Command-line interface for `amy-inlets` (`run`, `validate`, `status`, `slack-*`)."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from amy_inlets import __version__
from amy_inlets.config import ConfigError, SecretError, load_config, resolve_secret, validate_config
from amy_inlets.daemon import INLET_NAMES, InletDaemon, build_kaban_client
from amy_inlets.dedup import DedupStore
from amy_inlets.inlets.amy_channel import build_amy_channel_inlet
from amy_inlets.inlets.slack import SlackApiClient, SlackApiError
from amy_inlets.slack_realtime import (
    SlackActionDispatcher,
    SlackRealtimePoller,
    SlackRealtimeWatcher,
    default_action_log_path,
    replay_action_log,
)
from amy_inlets.slack_snapshot import fetch_thread_snapshot, parse_slack_permalink


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)sZ %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        force=True,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amy-inlets",
        description="Read-only signal ingestion and recurrence daemon for Amy + Kaban.",
    )
    parser.add_argument("--version", action="version", version=f"amy-inlets {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    run_p = subparsers.add_parser("run", help="Run enabled inlets (continuous daemon or --once).")
    run_p.add_argument("--config", required=True, help="Path to inlets.toml (or .yaml).")
    run_p.add_argument(
        "--once",
        action="store_true",
        help="Run one poll cycle for selected inlets and exit.",
    )
    run_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Log cards that would be created without mutating Kaban or dedup state.",
    )
    run_p.add_argument(
        "--inlet",
        action="append",
        choices=INLET_NAMES,
        help="Run only the specified inlet (repeatable).",
    )
    run_p.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default=None,
        help="Override configured log level.",
    )

    val_p = subparsers.add_parser("validate", help="Validate configuration file and exit.")
    val_p.add_argument("--config", required=True, help="Path to inlets.toml (or .yaml).")

    status_p = subparsers.add_parser("status", help="Show dedup DB counts and last inlet runs.")
    status_p.add_argument("--config", required=True, help="Path to inlets.toml (or .yaml).")
    status_p.add_argument("--json", action="store_true", help="Emit JSON status output.")

    sw_p = subparsers.add_parser(
        "slack-watch",
        help="Run deterministic real-time Slack action stream poller/dispatcher or replay log.",
    )
    sw_p.add_argument("--config", required=True, help="Path to inlets.toml (or .yaml).")
    sw_p.add_argument(
        "--once",
        action="store_true",
        help="Poll once, dispatch actions, and exit.",
    )
    sw_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Log intended actions without launching URLs, creating cards, or updating state.",
    )
    sw_p.add_argument(
        "--replay",
        default=None,
        help="Replay recorded JSONL Slack action records from path instead of polling.",
    )
    sw_p.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default=None,
        help="Override configured log level.",
    )

    ss_p = subparsers.add_parser(
        "slack-snapshot",
        help="Fetch a deterministic Slack thread & linked document snapshot for a permalink.",
    )
    ss_p.add_argument("--link", required=True, help="Slack message or thread permalink URL.")
    ss_p.add_argument("--config", required=True, help="Path to inlets.toml (or .yaml).")
    ss_p.add_argument("--json", action="store_true", help="Emit JSON snapshot output.")

    amy_p = subparsers.add_parser(
        "amy-channel",
        help="Run the channel-locked #amy Slack drop-channel inlet and status sync.",
    )
    amy_p.add_argument("--config", required=True, help="Path to inlets.toml (or .yaml).")
    amy_p.add_argument(
        "--once",
        action="store_true",
        help="Run one #amy drop-channel poll and status-sync cycle and exit.",
    )
    amy_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview cards that would be created without mutating Kaban, Slack, or dedup state.",
    )
    amy_p.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default=None,
        help="Override configured log level.",
    )

    return parser


def _cmd_validate(config_path: str) -> int:
    try:
        cfg = load_config(config_path, validate=False)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    errors = validate_config(cfg)
    if errors:
        print("Configuration validation failed:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 2

    enabled = [
        name
        for name, flag in (
            ("scheduler", any(r.enabled for r in cfg.recurrence)),
            ("slack", cfg.slack.enabled),
            ("slack_realtime", cfg.slack_realtime.enabled),
            ("slack_amy_channel", cfg.slack_amy_channel.enabled),
            ("github", cfg.github.enabled),
            ("calendar", cfg.calendar.enabled),
            ("email", cfg.email.enabled),
        )
        if flag
    ]
    print(
        f"OK: {Path(config_path)} valid (kaban={cfg.kaban.url}, "
        f"state_dir={cfg.state_dir}, enabled_inlets={enabled or ['none']})"
    )
    return 0


def _cmd_status(config_path: str, *, as_json: bool) -> int:
    try:
        cfg = load_config(config_path, validate=True)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    with DedupStore(cfg.state_dir / "dedup.db", read_only=True) as store:
        status = store.get_status()

    if as_json:
        print(json.dumps(status, indent=2))
        return 0

    print(f"State DB: {status['db_path']} (exists={status['db_exists']})")
    print(f"Total deduplicated refs: {status['total_seen']}")
    if status["by_board"]:
        print("Cards by board:")
        for board, count in status["by_board"].items():
            print(f"  - {board}: {count}")
    if status["by_inlet"]:
        print("Cards by inlet:")
        for inlet, count in status["by_inlet"].items():
            print(f"  - {inlet}: {count}")
    if status["inlet_runs"]:
        print("Last inlet runs:")
        for row in status["inlet_runs"]:
            err = f" error={row['last_error']}" if row["last_error"] else ""
            print(
                f"  - {row['inlet']}: status={row['last_status']} "
                f"at={row['last_run_at']} seen={row['items_seen']} "
                f"created={row['cards_created']} skipped={row['cards_skipped']} "
                f"errors={row['errors']} total_created={row['total_created']}{err}"
            )
    else:
        print("Last inlet runs: none recorded yet")
    return 0


def _cmd_run(
    config_path: str,
    *,
    once: bool,
    dry_run: bool,
    inlets: Sequence[str] | None,
    log_level_override: str | None,
) -> int:
    try:
        cfg = load_config(config_path, validate=True)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    _configure_logging(log_level_override or cfg.log_level)

    try:
        daemon = InletDaemon(cfg, dry_run=dry_run)
    except SecretError as exc:
        print(f"Secret resolution error: {exc}", file=sys.stderr)
        return 2

    try:
        if once:
            stats_list = daemon.run_once(only_inlets=inlets)
            failed = [s for s in stats_list if not s.ok]
            return 1 if failed else 0
        return daemon.run_forever(only_inlets=inlets)
    finally:
        daemon.close()


def _cmd_slack_watch(
    config_path: str,
    *,
    once: bool,
    dry_run: bool,
    replay_path: str | None,
    log_level_override: str | None,
) -> int:
    try:
        cfg = load_config(config_path, validate=True)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    _configure_logging(log_level_override or cfg.log_level)

    sr = cfg.slack_realtime
    try:
        token = resolve_secret(
            env_name=sr.token_env,
            cmd=sr.token_cmd,
            required=replay_path is None,
            label="slack_realtime.token",
        )
        kaban_client = build_kaban_client(cfg)
    except SecretError as exc:
        print(f"Secret resolution error: {exc}", file=sys.stderr)
        return 2

    slack_client = SlackApiClient(token, base_url=sr.api_base_url) if token else None
    with DedupStore(cfg.state_dir / "dedup.db", read_only=dry_run) as store:
        dispatcher = SlackActionDispatcher(
            sr,
            store,
            kaban_client=kaban_client,
            slack_client=slack_client,
            action_log_path=default_action_log_path(cfg),
            dry_run=dry_run,
        )
        if replay_path is not None:
            try:
                stats = replay_action_log(replay_path, dispatcher)
            except (FileNotFoundError, ValueError) as exc:
                print(f"Replay error: {exc}", file=sys.stderr)
                return 2
            return 1 if not stats.ok else 0

        assert slack_client is not None
        poller = SlackRealtimePoller(sr, client=slack_client)
        watcher = SlackRealtimeWatcher(
            poller,
            dispatcher,
            poll_interval_seconds=sr.poll_interval_seconds,
        )
        if once:
            try:
                stats = watcher.run_once()
            except (ConfigError, SlackApiError) as exc:
                print(f"Slack watch error: {exc}", file=sys.stderr)
                return 1
            return 1 if not stats.ok else 0
        return watcher.run_forever()


def _cmd_slack_snapshot(config_path: str, *, link: str, as_json: bool) -> int:
    try:
        cfg = load_config(config_path, validate=True)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    try:
        parsed = parse_slack_permalink(link)
    except ValueError as exc:
        print(f"Invalid Slack permalink: {exc}", file=sys.stderr)
        return 2

    sr = cfg.slack_realtime
    try:
        token = resolve_secret(
            env_name=sr.token_env,
            cmd=sr.token_cmd,
            required=False,
            label="slack_realtime.token",
        )
        api_base_url = sr.api_base_url
        if not token and (cfg.slack.token_env or cfg.slack.token_cmd):
            token = resolve_secret(
                env_name=cfg.slack.token_env,
                cmd=cfg.slack.token_cmd,
                required=False,
                label="slack.token",
            )
            api_base_url = cfg.slack.api_base_url
        if not token:
            resolve_secret(
                env_name=sr.token_env,
                cmd=sr.token_cmd,
                required=True,
                label="slack_realtime.token",
            )
    except SecretError as exc:
        print(f"Secret resolution error: {exc}", file=sys.stderr)
        return 2

    assert token is not None
    client = SlackApiClient(token, base_url=api_base_url)
    try:
        snapshot = fetch_thread_snapshot(
            client,
            parsed,
            doc_fetch_cmd=sr.doc_fetch_cmd,
        )
    except SlackApiError as exc:
        print(f"Slack API error: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(snapshot.to_dict(), indent=2))
    else:
        print(snapshot.render_markdown())
    return 0


def _cmd_amy_channel(
    config_path: str,
    *,
    once: bool,
    dry_run: bool,
    log_level_override: str | None,
) -> int:
    try:
        cfg = load_config(config_path, validate=True)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    ac = cfg.slack_amy_channel
    if not ac.channel_id.strip():
        print("Configuration error: slack_amy_channel.channel_id is required", file=sys.stderr)
        return 2
    if ac.backend == "mcp" and not ac.mcp_url.strip():
        print(
            "Configuration error: slack_amy_channel.mcp_url is required when backend = 'mcp'",
            file=sys.stderr,
        )
        return 2
    if ac.backend == "web_api" and not (ac.token_env or ac.token_cmd):
        print(
            "Configuration error: slack_amy_channel requires token_env or token_cmd "
            "when backend = 'web_api'",
            file=sys.stderr,
        )
        return 2

    _configure_logging(log_level_override or cfg.log_level)

    try:
        inlet = build_amy_channel_inlet(cfg)
        daemon = InletDaemon(cfg, inlets=[inlet], dry_run=dry_run)
    except (ConfigError, SecretError) as exc:
        print(f"Configuration/secret error: {exc}", file=sys.stderr)
        return 2

    try:
        if once:
            stats_list = daemon.run_once(only_inlets=["amy_channel"])
            failed = [s for s in stats_list if not s.ok]
            return 1 if failed else 0
        return daemon.run_forever(only_inlets=["amy_channel"])
    finally:
        daemon.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "validate":
        return _cmd_validate(args.config)
    if args.command == "status":
        return _cmd_status(args.config, as_json=bool(args.json))
    if args.command == "run":
        return _cmd_run(
            args.config,
            once=bool(args.once),
            dry_run=bool(args.dry_run),
            inlets=args.inlet,
            log_level_override=args.log_level,
        )
    if args.command == "slack-watch":
        return _cmd_slack_watch(
            args.config,
            once=bool(args.once),
            dry_run=bool(args.dry_run),
            replay_path=args.replay,
            log_level_override=args.log_level,
        )
    if args.command == "slack-snapshot":
        return _cmd_slack_snapshot(
            args.config,
            link=args.link,
            as_json=bool(args.json),
        )
    if args.command == "amy-channel":
        return _cmd_amy_channel(
            args.config,
            once=bool(args.once),
            dry_run=bool(args.dry_run),
            log_level_override=args.log_level,
        )
    parser.error(f"unknown command: {args.command}")
    return 2
