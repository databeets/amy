"""Command-line interface for `amy-inlets` (`run`, `validate`, `status`)."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from amy_inlets import __version__
from amy_inlets.config import ConfigError, SecretError, load_config, validate_config
from amy_inlets.daemon import INLET_NAMES, InletDaemon
from amy_inlets.dedup import DedupStore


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
    parser.error(f"unknown command: {args.command}")
    return 2
