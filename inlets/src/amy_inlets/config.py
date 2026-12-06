"""Configuration loading, secret resolution, and strict validation for amy-inlets."""

from __future__ import annotations

import importlib
import math
import os
import re
import stat
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_SCHEMA_GLOBS: tuple[str, ...] = (
    "**/*.proto",
    "**/openapi*.yaml",
    "**/openapi*.yml",
    "**/openapi*.json",
    "**/migrations/**/*.sql",
    "**/*.graphql",
    "**/*.avsc",
)

_FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "token",
        "bot_token",
        "app_token",
        "access_token",
        "refresh_token",
        "id_token",
        "password",
        "passwd",
        "secret",
        "client_secret",
        "api_key",
    }
)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RULE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_KEYCHAIN_SERVICE_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_KEYCHAIN_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._:@/-]+$")
_TIME_HM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

DEFAULT_OAUTH_KEYCHAIN_SERVICE = "databeets.inlets"
LEGACY_OAUTH_KEYCHAIN_SERVICE = "amy-inlets.mcp-oauth"
VALID_TOKEN_REF_SCHEMES = frozenset({"keychain", "file", "env"})

VALID_CADENCES = frozenset({"daily", "weekly", "monthly", "interval_minutes"})
WEEKDAY_MAP: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}


class ConfigError(Exception):
    """Raised when configuration cannot be parsed or fails validation."""

    def __init__(self, message: str, *, errors: Sequence[str] | None = None) -> None:
        super().__init__(message)
        self.errors: tuple[str, ...] = tuple(errors) if errors is not None else (message,)


class SecretError(Exception):
    """Raised when resolving a required secret from env/command/file fails."""


@dataclass(frozen=True)
class KabanConfig:
    url: str = "http://127.0.0.1:4180"
    actor: str | None = "agent:inlet"
    token_ref: str | None = None
    token_env: str | None = None
    token_cmd: tuple[str, ...] = ()
    token_file: Path | None = None
    timeout_seconds: float = 10.0


@dataclass(frozen=True)
class RecurrenceRule:
    id: str
    cadence: str
    title: str
    board: str = "amy"
    lane: str | None = None
    body: str = ""
    type: str | None = None
    goal: str | None = None
    impact: int | None = None
    urgency: int | None = None
    source: str | None = None
    enabled: bool = True
    at: str | None = None
    weekdays_only: bool = False
    weekday: str | None = None
    day: int | None = None
    interval_minutes: int | None = None


@dataclass(frozen=True)
class SlackRouteRule:
    pattern: str
    board: str
    lane: str | None = None
    type: str | None = None


DEFAULT_SLACK_ROUTES: tuple[SlackRouteRule, ...] = (
    SlackRouteRule(pattern=r"^(architecture|rfcs)$", board="reviews", lane="inbox"),
    SlackRouteRule(pattern=r"^inc-", board="incidents", lane="active"),
)


@dataclass(frozen=True)
class SlackConfig:
    enabled: bool = False
    poll_interval_seconds: int = 300
    api_base_url: str = "https://slack.com/api"
    token_ref: str | None = None
    token_env: str | None = "SLACK_BOT_TOKEN"
    token_cmd: tuple[str, ...] = ()
    app_token_ref: str | None = None
    app_token_env: str | None = None
    app_token_cmd: tuple[str, ...] = ()
    user_id: str = ""
    poll_saved: bool = True
    poll_dms: bool = True
    channels: tuple[str, ...] = ()
    lookback_hours: int = 24
    include_thread_replies: bool = True
    saved_board: str = "amy"
    saved_lane: str | None = "inbox"
    dm_board: str = "amy"
    dm_lane: str | None = "inbox"
    mention_board: str = "amy"
    mention_lane: str | None = "inbox"
    routes: tuple[SlackRouteRule, ...] = DEFAULT_SLACK_ROUTES


DEFAULT_AMY_URGENT_KEYWORDS: tuple[str, ...] = (
    "urgent",
    "needs attention now",
    "immediate attention",
    "asap",
    "p0",
)

VALID_AMY_CHANNEL_BACKENDS = frozenset({"web_api", "mcp"})
VALID_AMY_SOURCE_LINK_MODES = frozenset({"original", "amy_channel", "both"})
VALID_OAUTH_TOKEN_STORES = frozenset({"auto", "keychain", "file"})
VALID_OAUTH_CALLBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class SlackMcpOAuthConfig:
    """Optional OAuth 2.1 + PKCE configuration for Slack MCP Streamable HTTP endpoints."""

    enabled: bool | None = None
    client_id: str | None = None
    client_secret_ref: str | None = None
    client_secret_env: str | None = None
    client_secret_cmd: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ()
    resource: str | None = None
    callback_host: str = "127.0.0.1"
    callback_port: int = 0
    callback_path: str = "/callback"
    login_timeout_seconds: float = 180.0
    token_store: str = "auto"
    keychain_service: str = DEFAULT_OAUTH_KEYCHAIN_SERVICE
    token_file: Path | None = None


@dataclass(frozen=True)
class SlackMcpToolsConfig:
    """Configurable MCP tool-name and argument-key mapping for Slack MCP servers."""

    history_tool: str = "conversations_history"
    permalink_tool: str = "chat_get_permalink"
    replies_tool: str = "conversations_replies"
    add_reaction_tool: str = "reactions_add"
    remove_reaction_tool: str = "reactions_remove"
    reply_tool: str = "chat_post_message"
    channel_arg: str = "channel"
    oldest_arg: str = "oldest"
    limit_arg: str = "limit"
    permalink_ts_arg: str = "message_ts"
    replies_ts_arg: str = "ts"
    reaction_ts_arg: str = "timestamp"
    emoji_arg: str = "name"
    reply_thread_ts_arg: str = "thread_ts"
    reply_text_arg: str = "text"
    cursor_arg: str = "cursor"
    latest_arg: str = "latest"
    response_format_arg: str = "response_format"
    response_format: str = ""


@dataclass(frozen=True)
class SlackAmyChannelConfig:
    """Configuration for the channel-locked private #amy Slack drop-channel inlet."""

    enabled: bool = False
    poll_interval_seconds: int = 30
    backend: str = "web_api"
    channel_id: str = ""
    allowed_user_ids: tuple[str, ...] = ()
    lookback_hours: int = 0
    history_limit: int = 50
    api_base_url: str = "https://slack.com/api"
    token_ref: str | None = None
    token_env: str | None = None
    token_cmd: tuple[str, ...] = ()
    workspace_domain: str | None = None
    mcp_url: str = ""
    mcp_headers: Mapping[str, str] = field(default_factory=dict)
    mcp: SlackMcpToolsConfig = field(default_factory=SlackMcpToolsConfig)
    oauth: SlackMcpOAuthConfig = field(default_factory=SlackMcpOAuthConfig)
    timeout_seconds: float = 15.0
    target_board: str = "amy"
    card_type: str = "note"
    default_lane: str = "inbox"
    urgent_lane: str = "up-next"
    urgent_keywords: tuple[str, ...] = DEFAULT_AMY_URGENT_KEYWORDS
    source_link_mode: str = "original"
    fetch_original_thread: bool = False
    kaban_web_url: str | None = None
    processed_emoji: str = "inbox_tray"
    completed_emoji: str = "white_check_mark"
    discarded_emoji: str = "wastebasket"
    react_on_create: bool = True
    reply_in_thread: bool = False
    sync_status_reactions: bool = False
    replace_processed_emoji: bool = False
    reply_on_status_change: bool = False
    completed_lanes: tuple[str, ...] = ("done", "archive")
    discarded_lanes: tuple[str, ...] = ("discarded", "wont-do")
    capture_emoji: str | None = None
    max_pages: int = 20
    watermark_overlap_seconds: int = 300

    @property
    def effective_capture_emoji(self) -> str:
        """Return normalized reaction emoji name used to mark captured #amy messages."""
        return (self.capture_emoji or self.processed_emoji).strip(": ")


@dataclass(frozen=True)
class SlackRealtimeConfig:
    enabled: bool = False
    api_base_url: str = "https://slack.com/api"
    token_ref: str | None = None
    token_env: str | None = "SLACK_USER_TOKEN"
    token_cmd: tuple[str, ...] = ()
    self_user_id: str = ""
    capture_emoji: str = "zap"
    park_emoji: str = "pushpin"
    vip_user_ids: tuple[str, ...] = ()
    vip_users_file: str = ""
    target_board: str = "personal"
    park_lane: str = "inbox"
    poll_interval_seconds: int = 5
    action_log_path: str = ""
    doc_fetch_cmd: tuple[str, ...] = ()
    osascript_fallback: bool = False
    lookback_seconds: int = 3600


@dataclass(frozen=True)
class GitHubConfig:
    enabled: bool = False
    poll_interval_seconds: int = 300
    api_base_url: str = "https://api.github.com"
    token_ref: str | None = None
    token_env: str | None = "GITHUB_TOKEN"
    token_cmd: tuple[str, ...] = ()
    use_gh_cli: bool = False
    username: str = ""
    repos: tuple[str, ...] = ()
    orgs: tuple[str, ...] = ()
    schema_globs: tuple[str, ...] = DEFAULT_SCHEMA_GLOBS
    watch_review_requests: bool = True
    watch_schema_changes: bool = True
    board: str = "reviews"
    lane: str | None = "inbox"
    card_type: str = "duty:pr-review"
    dedup_per_sha: bool = False
    max_prs_per_repo: int = 30


@dataclass(frozen=True)
class CalendarConfig:
    enabled: bool = False
    poll_interval_seconds: int = 300
    feeds: tuple[str, ...] = ()
    token_ref: str | None = None
    token_env: str | None = None
    token_cmd: tuple[str, ...] = ()
    lookahead_hours: int = 24
    skip_declined: bool = True
    skip_cancelled: bool = True
    skip_all_day: bool = False
    skip_solo: bool = True
    attendee_emails: tuple[str, ...] = ()
    ignore_title_patterns: tuple[str, ...] = (
        "Focus*",
        "Lunch*",
        "OOO*",
        "Out of Office*",
        "Blocked*",
    )
    board: str = "amy"
    lane: str | None = "inbox"


@dataclass(frozen=True)
class EmailConfig:
    enabled: bool = False
    poll_interval_seconds: int = 300
    host: str = ""
    port: int = 993
    username: str = ""
    password_ref: str | None = None
    password_env: str | None = None
    password_cmd: tuple[str, ...] = ()
    token_ref: str | None = None
    token_env: str | None = None
    token_cmd: tuple[str, ...] = ()
    folder: str = "INBOX"
    search_criteria: str = "FLAGGED"
    max_messages: int = 25
    lookback_days: int = 14
    board: str = "amy"
    lane: str | None = "inbox"


@dataclass(frozen=True)
class InletsConfig:
    state_dir: Path = field(default_factory=lambda: Path("state"))
    timezone: str = "local"
    poll_interval_seconds: int = 60
    log_level: str = "INFO"
    kaban: KabanConfig = field(default_factory=KabanConfig)
    recurrence: tuple[RecurrenceRule, ...] = ()
    slack: SlackConfig = field(default_factory=SlackConfig)
    slack_realtime: SlackRealtimeConfig = field(default_factory=SlackRealtimeConfig)
    slack_amy_channel: SlackAmyChannelConfig = field(default_factory=SlackAmyChannelConfig)
    github: GitHubConfig = field(default_factory=GitHubConfig)
    calendar: CalendarConfig = field(default_factory=CalendarConfig)
    email: EmailConfig = field(default_factory=EmailConfig)
    config_path: Path | None = None


def parse_token_ref(ref: str) -> tuple[str, str]:
    """Parse and validate a unified `token_ref` string into `(scheme, target)`."""
    if not isinstance(ref, str) or not ref.strip():
        raise ConfigError(
            "must be non-empty ('keychain:<service>/<account>', 'file:<path>', or 'env:<VAR>')"
        )
    if ref != ref.strip():
        raise ConfigError("must not have leading or trailing whitespace")
    scheme, sep, target = ref.partition(":")
    if not sep or not scheme or not target:
        raise ConfigError(
            f"invalid token_ref {ref!r}: expected 'keychain:<service>/<account>', "
            "'file:<path>', or 'env:<VAR>'"
        )
    if scheme == "keychain":
        service, slash, account = target.partition("/")
        if (
            slash != "/"
            or _KEYCHAIN_SERVICE_RE.fullmatch(service) is None
            or _KEYCHAIN_ACCOUNT_RE.fullmatch(account) is None
        ):
            raise ConfigError(
                f"invalid keychain token_ref {ref!r}: expected 'keychain:<service>/<account>' "
                "with service matching [A-Za-z0-9._:-]+ and account matching [A-Za-z0-9._:@/-]+"
            )
        return scheme, target
    if scheme == "file":
        if not target.strip() or "\x00" in target or "\n" in target or "\r" in target:
            raise ConfigError(f"invalid file token_ref {ref!r}: path must be non-empty")
        return scheme, target
    if scheme == "env":
        if _ENV_NAME_RE.fullmatch(target) is None:
            raise ConfigError(
                f"invalid env token_ref {ref!r}: invalid environment variable name {target!r}"
            )
        return scheme, target
    raise ConfigError(
        f"unsupported token_ref scheme {scheme!r}: expected one of "
        f"{sorted(VALID_TOKEN_REF_SCHEMES)}"
    )


def _read_private_token_file(path: Path, *, label: str) -> str:
    open_flags = os.O_RDONLY
    if hasattr(os, "O_NONBLOCK"):
        open_flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, open_flags)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise SecretError(f"failed to read {label} file {path}: {reason}") from None

    chunks: list[bytes] = []
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SecretError(f"{label} file {path} is not a regular file")
        if os.name == "posix" and (info.st_mode & 0o066) != 0:
            mode_oct = oct(stat.S_IMODE(info.st_mode))
            raise SecretError(
                f"{label} file {path} has insecure permissions ({mode_oct}); "
                "expected chmod 600 (mode & 0o066 == 0)"
            )
        total = 0
        max_bytes = 64 * 1024
        while total <= max_bytes:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise SecretError(f"{label} file {path} exceeds maximum secret size")
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise SecretError(f"failed to read {label} file {path}: {reason}") from None
    finally:
        os.close(fd)

    try:
        return b"".join(chunks).decode("utf-8").strip()
    except UnicodeDecodeError:
        raise SecretError(f"{label} file {path} is not valid UTF-8") from None


def resolve_secret(
    *,
    env_name: str | None = None,
    cmd: Sequence[str] = (),
    file_path: Path | None = None,
    ref: str | None = None,
    base_dir: Path | None = None,
    required: bool = False,
    label: str = "secret",
    environ: Mapping[str, str] | None = None,
    cmd_runner: Callable[[Sequence[str]], str] | None = None,
    platform: str | None = None,
    keychain_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
) -> str | None:
    """Resolve a secret strictly from token_ref, environment variable, command, or private file.

    Never includes secret contents in exceptions or logs.
    """
    env = os.environ if environ is None else environ
    if ref is not None:
        try:
            scheme, target = parse_token_ref(ref)
        except ConfigError as exc:
            raise SecretError(f"invalid {label} token_ref: {exc}") from None

        if scheme == "keychain":
            service, account = target.split("/", 1)
            active_platform = (sys.platform if platform is None else platform).lower()
            if active_platform != "darwin":
                raise SecretError(
                    f"{label} uses keychain token_ref ({ref!r}), which is only supported on macOS"
                )
            argv = [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                service,
                "-a",
                account,
                "-w",
            ]
            try:
                if keychain_runner is not None:
                    proc = keychain_runner(argv)
                else:
                    proc = subprocess.run(
                        argv,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=15,
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                raise SecretError(
                    f"failed to resolve {label} via macOS Keychain: {type(exc).__name__}"
                ) from None
            if proc.returncode == 44:
                cleaned_kc = ""
            elif proc.returncode != 0:
                raise SecretError(
                    f"failed to resolve {label} via macOS Keychain (exit {proc.returncode})"
                )
            else:
                cleaned_kc = (proc.stdout or "").strip()
            if cleaned_kc:
                return cleaned_kc
        elif scheme == "file":
            resolved_file = _resolve_path(target, base_dir)
            cleaned_file = _read_private_token_file(resolved_file, label=label)
            if cleaned_file:
                return cleaned_file
        elif scheme == "env":
            cleaned_env = env.get(target, "").strip()
            if cleaned_env:
                return cleaned_env

    if env_name:
        value = env.get(env_name, "").strip()
        if value:
            return value
    if cmd:
        try:
            if cmd_runner is not None:
                output = cmd_runner(cmd)
            else:
                proc = subprocess.run(
                    list(cmd),
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                )
                output = proc.stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise SecretError(
                f"failed to resolve {label} via command: {type(exc).__name__}"
            ) from None
        cleaned = output.strip()
        if cleaned:
            return cleaned
    if file_path is not None:
        try:
            content = file_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SecretError(f"failed to read {label} file {file_path}: {exc.strerror}") from None
        if content:
            return content
    if required:
        sources: list[str] = []
        if ref is not None:
            sources.append(ref)
        if env_name:
            sources.append(f"env:{env_name}")
        if cmd:
            sources.append("token_cmd")
        if file_path is not None:
            sources.append(f"file:{file_path}")
        hint = ", ".join(sources) if sources else "none configured"
        raise SecretError(f"required {label} could not be resolved ({hint})")
    return None


def _check_http_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _validate_secret_source(
    errors: list[str],
    prefix: str,
    env_name: str | None,
    cmd: tuple[str, ...],
    file_path: Path | None = None,
    *,
    ref: str | None = None,
    env_field: str = "token_env",
    cmd_field: str = "token_cmd",
    file_field: str = "token_file",
    ref_field: str = "token_ref",
) -> None:
    if ref is not None:
        if not isinstance(ref, str):
            errors.append(f"{prefix}.{ref_field}: expected string")
        else:
            try:
                parse_token_ref(ref)
            except ConfigError as exc:
                errors.append(f"{prefix}.{ref_field}: {exc}")
    if env_name is not None and (
        not isinstance(env_name, str) or not _ENV_NAME_RE.fullmatch(env_name)
    ):
        errors.append(f"{prefix}.{env_field}: invalid environment variable name {env_name!r}")
    if cmd and any(not isinstance(part, str) or not part for part in cmd):
        errors.append(f"{prefix}.{cmd_field}: command entries must be non-empty strings")
    if file_path is not None and not str(file_path).strip():
        errors.append(f"{prefix}.{file_field}: must not be empty")
    if ref is not None:
        conflicts: list[str] = []
        if env_name is not None:
            conflicts.append(env_field)
        if cmd:
            conflicts.append(cmd_field)
        if file_path is not None:
            conflicts.append(file_field)
        if conflicts:
            errors.append(
                f"{prefix}.{ref_field}: cannot be combined with {', '.join(conflicts)}"
            )


def validate_config(config: InletsConfig) -> list[str]:
    """Validate an InletsConfig instance and return human-readable error strings."""
    errors: list[str] = []

    if not str(config.state_dir).strip():
        errors.append("state_dir: must not be empty")

    if config.timezone != "local":
        try:
            ZoneInfo(config.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            errors.append(f"timezone: unknown IANA timezone {config.timezone!r}")

    if config.poll_interval_seconds < 1:
        errors.append("poll_interval_seconds: must be >= 1")

    if config.log_level.upper() not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        errors.append(f"log_level: invalid level {config.log_level!r}")

    # Kaban
    if not _check_http_url(config.kaban.url):
        errors.append(
            f"kaban.url: must be an http:// or https:// URL with host, got {config.kaban.url!r}"
        )
    if config.kaban.timeout_seconds <= 0:
        errors.append("kaban.timeout_seconds: must be > 0")
    if config.kaban.actor is not None and not config.kaban.actor.strip():
        errors.append("kaban.actor: must not be blank when set")
    _validate_secret_source(
        errors,
        "kaban",
        config.kaban.token_env,
        config.kaban.token_cmd,
        config.kaban.token_file,
        ref=config.kaban.token_ref,
    )

    # Recurrence rules
    seen_rule_ids: set[str] = set()
    for idx, rule in enumerate(config.recurrence):
        prefix = f"recurrence[{idx}]"
        if not rule.id or not _RULE_ID_RE.fullmatch(rule.id):
            errors.append(f"{prefix}.id: must match [A-Za-z0-9._-]+, got {rule.id!r}")
        elif rule.id in seen_rule_ids:
            errors.append(f"{prefix}.id: duplicate rule id {rule.id!r}")
        seen_rule_ids.add(rule.id)

        if rule.cadence not in VALID_CADENCES:
            errors.append(
                f"{prefix}.cadence: must be one of {sorted(VALID_CADENCES)}, got {rule.cadence!r}"
            )
        if not rule.board.strip():
            errors.append(f"{prefix}.board: must not be empty")
        if not rule.title.strip():
            errors.append(f"{prefix}.title: must not be empty")
        if rule.at is not None and _TIME_HM_RE.fullmatch(rule.at) is None:
            errors.append(f"{prefix}.at: must be HH:MM (24-hour), got {rule.at!r}")
        if rule.impact is not None and not 1 <= rule.impact <= 3:
            errors.append(f"{prefix}.impact: must be between 1 and 3, got {rule.impact}")
        if rule.urgency is not None and not 1 <= rule.urgency <= 3:
            errors.append(f"{prefix}.urgency: must be between 1 and 3, got {rule.urgency}")

        if rule.cadence == "weekly":
            if not rule.weekday or rule.weekday.lower() not in WEEKDAY_MAP:
                errors.append(
                    f"{prefix}.weekday: weekly rule requires weekday in mon..sun, "
                    f"got {rule.weekday!r}"
                )
        elif rule.cadence == "monthly":
            if rule.day is None or not 1 <= rule.day <= 31:
                errors.append(f"{prefix}.day: monthly rule requires day in 1..31, got {rule.day!r}")
        elif rule.cadence == "interval_minutes" and (
            rule.interval_minutes is None or rule.interval_minutes < 1
        ):
            errors.append(f"{prefix}.interval_minutes: must be >= 1, got {rule.interval_minutes!r}")

    # Slack
    if not _check_http_url(config.slack.api_base_url):
        errors.append(f"slack.api_base_url: invalid URL {config.slack.api_base_url!r}")
    if config.slack.poll_interval_seconds < 1:
        errors.append("slack.poll_interval_seconds: must be >= 1")
    if config.slack.lookback_hours < 1:
        errors.append("slack.lookback_hours: must be >= 1")
    _validate_secret_source(
        errors,
        "slack",
        config.slack.token_env,
        config.slack.token_cmd,
        ref=config.slack.token_ref,
    )
    _validate_secret_source(
        errors,
        "slack",
        config.slack.app_token_env,
        config.slack.app_token_cmd,
        ref=config.slack.app_token_ref,
        env_field="app_token_env",
        cmd_field="app_token_cmd",
        ref_field="app_token_ref",
    )
    for idx, route in enumerate(config.slack.routes):
        try:
            re.compile(route.pattern)
        except re.error as exc:
            errors.append(f"slack.routes[{idx}].pattern: invalid regex {route.pattern!r}: {exc}")
        if not route.board.strip():
            errors.append(f"slack.routes[{idx}].board: must not be empty")
    if config.slack.enabled:
        has_bot = bool(config.slack.token_ref or config.slack.token_env or config.slack.token_cmd)
        if not has_bot:
            errors.append("slack: enabled=true requires token_ref, token_env, or token_cmd")
        if not (config.slack.poll_saved or config.slack.poll_dms or config.slack.channels):
            errors.append(
                "slack: enabled=true requires at least one of poll_saved, poll_dms, or channels"
            )

    # Slack Realtime
    sr = config.slack_realtime
    if not _check_http_url(sr.api_base_url):
        errors.append(f"slack_realtime.api_base_url: invalid URL {sr.api_base_url!r}")
    if sr.poll_interval_seconds < 1:
        errors.append("slack_realtime.poll_interval_seconds: must be >= 1")
    if sr.lookback_seconds < 1:
        errors.append("slack_realtime.lookback_seconds: must be >= 1")
    _validate_secret_source(
        errors,
        "slack_realtime",
        sr.token_env,
        sr.token_cmd,
        ref=sr.token_ref,
    )
    if not sr.capture_emoji.strip(": "):
        errors.append("slack_realtime.capture_emoji: must not be empty")
    if not sr.park_emoji.strip(": "):
        errors.append("slack_realtime.park_emoji: must not be empty")
    if (
        sr.capture_emoji.strip(": ")
        and sr.park_emoji.strip(": ")
        and sr.capture_emoji.strip(": ") == sr.park_emoji.strip(": ")
    ):
        errors.append("slack_realtime: capture_emoji and park_emoji must be distinct")
    if not sr.target_board.strip():
        errors.append("slack_realtime.target_board: must not be empty")
    if not sr.park_lane.strip():
        errors.append("slack_realtime.park_lane: must not be empty")
    if sr.doc_fetch_cmd and any(not isinstance(part, str) or not part for part in sr.doc_fetch_cmd):
        errors.append("slack_realtime.doc_fetch_cmd: command entries must be non-empty strings")
    if sr.enabled and not (sr.token_ref or sr.token_env or sr.token_cmd):
        errors.append("slack_realtime: enabled=true requires token_ref, token_env, or token_cmd")

    # Slack #amy Drop-Channel
    ac = config.slack_amy_channel
    if ac.backend not in VALID_AMY_CHANNEL_BACKENDS:
        errors.append(
            f"slack_amy_channel.backend: must be one of {sorted(VALID_AMY_CHANNEL_BACKENDS)}, "
            f"got {ac.backend!r}"
        )
    if ac.poll_interval_seconds < 1:
        errors.append("slack_amy_channel.poll_interval_seconds: must be >= 1")
    if ac.lookback_hours < 0:
        errors.append("slack_amy_channel.lookback_hours: must be >= 0")
    if ac.history_limit < 1:
        errors.append("slack_amy_channel.history_limit: must be >= 1")
    if isinstance(ac.max_pages, bool) or ac.max_pages < 1:
        errors.append("slack_amy_channel.max_pages: must be >= 1")
    if isinstance(ac.watermark_overlap_seconds, bool) or ac.watermark_overlap_seconds < 0:
        errors.append("slack_amy_channel.watermark_overlap_seconds: must be >= 0")
    if ac.timeout_seconds <= 0:
        errors.append("slack_amy_channel.timeout_seconds: must be > 0")
    if not _check_http_url(ac.api_base_url):
        errors.append(f"slack_amy_channel.api_base_url: invalid URL {ac.api_base_url!r}")
    if ac.mcp_url and not _check_http_url(ac.mcp_url):
        errors.append(f"slack_amy_channel.mcp_url: invalid URL {ac.mcp_url!r}")
    if ac.kaban_web_url is not None and not _check_http_url(ac.kaban_web_url):
        errors.append(f"slack_amy_channel.kaban_web_url: invalid URL {ac.kaban_web_url!r}")
    _validate_secret_source(
        errors,
        "slack_amy_channel",
        ac.token_env,
        ac.token_cmd,
        ref=ac.token_ref,
    )
    for h_key, h_val in ac.mcp_headers.items():
        if not isinstance(h_key, str) or not h_key.strip():
            errors.append("slack_amy_channel.mcp_headers: header names must be non-empty strings")
        if not isinstance(h_val, str):
            errors.append(
                f"slack_amy_channel.mcp_headers[{h_key!r}]: header values must be strings"
            )
    if not ac.target_board.strip():
        errors.append("slack_amy_channel.target_board: must not be empty")
    if not ac.card_type.strip():
        errors.append("slack_amy_channel.card_type: must not be empty")
    if not ac.default_lane.strip():
        errors.append("slack_amy_channel.default_lane: must not be empty")
    if not ac.urgent_lane.strip():
        errors.append("slack_amy_channel.urgent_lane: must not be empty")
    if ac.source_link_mode not in VALID_AMY_SOURCE_LINK_MODES:
        errors.append(
            "slack_amy_channel.source_link_mode: must be one of "
            f"{sorted(VALID_AMY_SOURCE_LINK_MODES)}, got {ac.source_link_mode!r}"
        )
    proc_e = ac.processed_emoji.strip(": ")
    comp_e = ac.completed_emoji.strip(": ")
    disc_e = ac.discarded_emoji.strip(": ")
    if not proc_e:
        errors.append("slack_amy_channel.processed_emoji: must not be empty")
    if ac.capture_emoji is not None and not ac.capture_emoji.strip(": "):
        errors.append("slack_amy_channel.capture_emoji: must not be empty when set")
    if not comp_e:
        errors.append("slack_amy_channel.completed_emoji: must not be empty")
    if not disc_e:
        errors.append("slack_amy_channel.discarded_emoji: must not be empty")
    if (
        ac.sync_status_reactions
        and proc_e
        and comp_e
        and disc_e
        and len({proc_e, comp_e, disc_e}) < 3
    ):
        errors.append(
            "slack_amy_channel: processed_emoji, completed_emoji, and discarded_emoji "
            "must be distinct"
        )
    for mcp_field in (
        "history_tool",
        "replies_tool",
        "add_reaction_tool",
        "remove_reaction_tool",
        "reply_tool",
        "channel_arg",
        "oldest_arg",
        "latest_arg",
        "limit_arg",
        "cursor_arg",
        "response_format_arg",
        "permalink_ts_arg",
        "replies_ts_arg",
        "reaction_ts_arg",
        "emoji_arg",
        "reply_thread_ts_arg",
        "reply_text_arg",
    ):
        if not str(getattr(ac.mcp, mcp_field)).strip():
            errors.append(f"slack_amy_channel.mcp.{mcp_field}: must not be empty")
    if ac.enabled:
        if not ac.channel_id.strip():
            errors.append("slack_amy_channel.channel_id: required when enabled = true")
        if ac.backend == "mcp" and not ac.mcp_url.strip():
            errors.append("slack_amy_channel.mcp_url: required when backend = 'mcp'")
        if ac.backend == "web_api" and not (ac.token_ref or ac.token_env or ac.token_cmd):
            errors.append(
                "slack_amy_channel: backend = 'web_api' requires token_ref, token_env, or token_cmd"
            )

    oauth = ac.oauth
    if oauth.token_store not in VALID_OAUTH_TOKEN_STORES:
        errors.append(
            "slack_amy_channel.oauth.token_store: must be one of "
            f"{sorted(VALID_OAUTH_TOKEN_STORES)}, got {oauth.token_store!r}"
        )
    if oauth.callback_host not in VALID_OAUTH_CALLBACK_HOSTS:
        errors.append(
            "slack_amy_channel.oauth.callback_host: must be one of "
            f"{sorted(VALID_OAUTH_CALLBACK_HOSTS)}, got {oauth.callback_host!r}"
        )
    if isinstance(oauth.callback_port, bool) or not 0 <= oauth.callback_port <= 65535:
        errors.append(
            f"slack_amy_channel.oauth.callback_port: must be 0..65535, got {oauth.callback_port!r}"
        )
    if (
        not oauth.callback_path
        or not oauth.callback_path.startswith("/")
        or any(ch.isspace() for ch in oauth.callback_path)
    ):
        errors.append(
            "slack_amy_channel.oauth.callback_path: must start with '/' and contain no whitespace, "
            f"got {oauth.callback_path!r}"
        )
    if not math.isfinite(oauth.login_timeout_seconds) or oauth.login_timeout_seconds <= 0:
        errors.append("slack_amy_channel.oauth.login_timeout_seconds: must be > 0")
    if (
        not oauth.keychain_service
        or _KEYCHAIN_SERVICE_RE.fullmatch(oauth.keychain_service) is None
    ):
        errors.append(
            "slack_amy_channel.oauth.keychain_service: must match [A-Za-z0-9._:-]+, "
            f"got {oauth.keychain_service!r}"
        )
    if oauth.resource is not None and not _check_http_url(oauth.resource):
        errors.append(f"slack_amy_channel.oauth.resource: invalid URL {oauth.resource!r}")
    _validate_secret_source(
        errors,
        "slack_amy_channel.oauth",
        oauth.client_secret_env,
        oauth.client_secret_cmd,
        ref=oauth.client_secret_ref,
        env_field="client_secret_env",
        cmd_field="client_secret_cmd",
        ref_field="client_secret_ref",
    )
    if oauth.token_file is not None and not str(oauth.token_file).strip():
        errors.append("slack_amy_channel.oauth.token_file: must not be empty")
    if (oauth.client_secret_ref or oauth.client_secret_env or oauth.client_secret_cmd) and not (
        oauth.client_id and oauth.client_id.strip()
    ):
        if oauth.client_secret_ref and not (oauth.client_secret_env or oauth.client_secret_cmd):
            errors.append("slack_amy_channel.oauth: client_secret_ref requires client_id")
        else:
            errors.append(
                "slack_amy_channel.oauth: client_secret_env/client_secret_cmd requires client_id"
            )
    if oauth.enabled is True and ac.backend != "mcp":
        errors.append("slack_amy_channel.oauth.enabled = true requires backend = 'mcp'")
    if oauth.enabled is True and (ac.token_ref or ac.token_env or ac.token_cmd):
        if ac.token_ref and not (ac.token_env or ac.token_cmd):
            errors.append(
                "slack_amy_channel.oauth.enabled = true cannot be combined with token_ref"
            )
        else:
            errors.append(
                "slack_amy_channel.oauth.enabled = true cannot be combined with "
                "token_env or token_cmd"
            )

    # GitHub
    if not _check_http_url(config.github.api_base_url):
        errors.append(f"github.api_base_url: invalid URL {config.github.api_base_url!r}")
    if config.github.poll_interval_seconds < 1:
        errors.append("github.poll_interval_seconds: must be >= 1")
    if config.github.max_prs_per_repo < 1:
        errors.append("github.max_prs_per_repo: must be >= 1")
    _validate_secret_source(
        errors,
        "github",
        config.github.token_env,
        config.github.token_cmd,
        ref=config.github.token_ref,
    )
    if config.github.enabled:
        if not (config.github.repos or config.github.orgs):
            errors.append("github: enabled=true requires at least one entry in repos or orgs")
        for idx, repo in enumerate(config.github.repos):
            if "/" not in repo or len(repo.split("/")) != 2 or any(not p for p in repo.split("/")):
                errors.append(f"github.repos[{idx}]: expected 'owner/repo', got {repo!r}")
        if config.github.watch_review_requests and not config.github.username.strip():
            errors.append("github.username: required when watch_review_requests = true")
        if not (
            config.github.token_ref
            or config.github.token_env
            or config.github.token_cmd
            or config.github.use_gh_cli
        ):
            errors.append(
                "github: enabled=true requires token_ref, token_env, "
                "token_cmd, or use_gh_cli = true"
            )

    # Calendar
    if config.calendar.poll_interval_seconds < 1:
        errors.append("calendar.poll_interval_seconds: must be >= 1")
    if config.calendar.lookahead_hours < 1:
        errors.append("calendar.lookahead_hours: must be >= 1")
    _validate_secret_source(
        errors,
        "calendar",
        config.calendar.token_env,
        config.calendar.token_cmd,
        ref=config.calendar.token_ref,
    )
    if config.calendar.enabled and not config.calendar.feeds:
        errors.append("calendar.feeds: enabled=true requires at least one ICS URL or file path")

    # Email
    if config.email.poll_interval_seconds < 1:
        errors.append("email.poll_interval_seconds: must be >= 1")
    if not 1 <= config.email.port <= 65535:
        errors.append(f"email.port: must be 1..65535, got {config.email.port}")
    if config.email.max_messages < 1:
        errors.append("email.max_messages: must be >= 1")
    if config.email.lookback_days < 0:
        errors.append("email.lookback_days: must be >= 0")
    _validate_secret_source(
        errors,
        "email",
        config.email.password_env,
        config.email.password_cmd,
        ref=config.email.password_ref,
        env_field="password_env",
        cmd_field="password_cmd",
        ref_field="password_ref",
    )
    _validate_secret_source(
        errors,
        "email",
        config.email.token_env,
        config.email.token_cmd,
        ref=config.email.token_ref,
    )
    if config.email.password_ref is not None:
        cross_conflicts: list[str] = []
        if config.email.token_ref is not None:
            cross_conflicts.append("token_ref")
        if config.email.token_env is not None:
            cross_conflicts.append("token_env")
        if config.email.token_cmd:
            cross_conflicts.append("token_cmd")
        if cross_conflicts:
            errors.append(
                f"email.password_ref: cannot be combined with {', '.join(cross_conflicts)}"
            )
    if config.email.token_ref is not None:
        cross_tok_conflicts: list[str] = []
        if config.email.password_env is not None:
            cross_tok_conflicts.append("password_env")
        if config.email.password_cmd:
            cross_tok_conflicts.append("password_cmd")
        if cross_tok_conflicts:
            errors.append(
                f"email.token_ref: cannot be combined with {', '.join(cross_tok_conflicts)}"
            )
    if config.email.enabled:
        if not config.email.host.strip():
            errors.append("email.host: required when email.enabled = true")
        if not config.email.username.strip():
            errors.append("email.username: required when email.enabled = true")
        has_secret = bool(
            config.email.password_ref
            or config.email.password_env
            or config.email.password_cmd
            or config.email.token_ref
            or config.email.token_env
            or config.email.token_cmd
        )
        if not has_secret:
            errors.append(
                "email: enabled=true requires password_ref, password_env, password_cmd, "
                "token_ref, token_env, or token_cmd"
            )

    return errors


def _reject_plaintext_secrets(section_name: str, data: Mapping[str, Any]) -> None:
    for key in _FORBIDDEN_SECRET_KEYS:
        if key in data:
            raise ConfigError(
                f"plaintext secret key '{section_name}.{key}' is forbidden; "
                "use token_ref, token_env / token_cmd (or password_ref / password_env / "
                "password_cmd) instead"
            )


def _as_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"{path}: expected table/mapping, got {type(value).__name__}")
    return value


def _check_known_keys(section: Mapping[str, Any], allowed: frozenset[str], path: str) -> None:
    unknown = sorted(set(section.keys()) - allowed)
    if unknown:
        raise ConfigError(f"{path}: unknown configuration key(s): {', '.join(unknown)}")


def _str_or_none(value: Any, path: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{path}: expected string, got {type(value).__name__}")
    return value


def _str_val(value: Any, path: str, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ConfigError(f"{path}: expected string, got {type(value).__name__}")
    return value


def _bool_val(value: Any, path: str, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ConfigError(f"{path}: expected boolean, got {type(value).__name__}")
    return value


def _int_val(value: Any, path: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{path}: expected integer, got {type(value).__name__}")
    return value


def _opt_int_val(value: Any, path: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{path}: expected integer, got {type(value).__name__}")
    return value


def _float_val(value: Any, path: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{path}: expected number, got {type(value).__name__}")
    return float(value)


def _str_tuple(value: Any, path: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    if value is None:
        return default
    if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
        raise ConfigError(f"{path}: expected list of strings")
    return tuple(value)


def _resolve_path(raw: str, base_dir: Path | None) -> Path:
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute() and base_dir is not None:
        return (base_dir / expanded).resolve()
    return expanded


def _path_or_none(value: Any, path: str, base_dir: Path | None = None) -> Path | None:
    raw = _str_or_none(value, path)
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    return _resolve_path(stripped, base_dir)


def _resolve_feed(raw: str, base_dir: Path | None) -> str:
    if "://" in raw:
        return raw
    path = Path(raw).expanduser()
    if not path.is_absolute() and base_dir is not None:
        return str((base_dir / path).resolve())
    return str(path)


def _parse_recurrence(raw: Any) -> tuple[RecurrenceRule, ...]:
    if raw is None:
        return ()
    entries: list[Mapping[str, Any]] = []
    if isinstance(raw, Mapping):
        for key, item in raw.items():
            sub = dict(_as_mapping(item, f"recurrence.{key}"))
            sub.setdefault("id", str(key))
            entries.append(sub)
    elif isinstance(raw, list):
        for idx, item in enumerate(raw):
            entries.append(_as_mapping(item, f"recurrence[{idx}]"))
    else:
        raise ConfigError("recurrence: expected list of rules or table keyed by rule id")

    allowed = frozenset(
        {
            "id",
            "cadence",
            "title",
            "board",
            "lane",
            "body",
            "type",
            "goal",
            "impact",
            "urgency",
            "source",
            "enabled",
            "at",
            "weekdays_only",
            "weekday",
            "day",
            "interval_minutes",
        }
    )
    rules: list[RecurrenceRule] = []
    for idx, entry in enumerate(entries):
        path = f"recurrence[{idx}]"
        _check_known_keys(entry, allowed, path)
        board = _str_val(entry.get("board"), f"{path}.board", "amy")
        if "lane" in entry:
            lane = _str_or_none(entry.get("lane"), f"{path}.lane")
        elif board == "amy":
            lane = "process"
        else:
            lane = None
        rules.append(
            RecurrenceRule(
                id=_str_val(entry.get("id"), f"{path}.id"),
                cadence=_str_val(entry.get("cadence"), f"{path}.cadence"),
                title=_str_val(entry.get("title"), f"{path}.title"),
                board=board,
                lane=lane,
                body=_str_val(entry.get("body"), f"{path}.body", ""),
                type=_str_or_none(entry.get("type"), f"{path}.type"),
                goal=_str_or_none(entry.get("goal"), f"{path}.goal"),
                impact=_opt_int_val(entry.get("impact"), f"{path}.impact"),
                urgency=_opt_int_val(entry.get("urgency"), f"{path}.urgency"),
                source=_str_or_none(entry.get("source"), f"{path}.source"),
                enabled=_bool_val(entry.get("enabled"), f"{path}.enabled", True),
                at=_str_or_none(entry.get("at"), f"{path}.at"),
                weekdays_only=_bool_val(entry.get("weekdays_only"), f"{path}.weekdays_only", False),
                weekday=_str_or_none(entry.get("weekday"), f"{path}.weekday"),
                day=_opt_int_val(entry.get("day"), f"{path}.day"),
                interval_minutes=_opt_int_val(
                    entry.get("interval_minutes"), f"{path}.interval_minutes"
                ),
            )
        )
    return tuple(rules)


def _parse_slack(raw: Any) -> SlackConfig:
    sec = _as_mapping(raw, "slack")
    _reject_plaintext_secrets("slack", sec)
    allowed = frozenset(
        {
            "enabled",
            "poll_interval_seconds",
            "api_base_url",
            "token_ref",
            "token_env",
            "token_cmd",
            "app_token_ref",
            "app_token_env",
            "app_token_cmd",
            "user_id",
            "poll_saved",
            "poll_dms",
            "channels",
            "lookback_hours",
            "include_thread_replies",
            "saved_board",
            "saved_lane",
            "dm_board",
            "dm_lane",
            "mention_board",
            "mention_lane",
            "routes",
        }
    )
    _check_known_keys(sec, allowed, "slack")

    routes = DEFAULT_SLACK_ROUTES
    if "routes" in sec:
        raw_routes = sec["routes"]
        if not isinstance(raw_routes, list):
            raise ConfigError("slack.routes: expected list of route tables")
        parsed_routes: list[SlackRouteRule] = []
        route_allowed = frozenset({"pattern", "board", "lane", "type"})
        for idx, item in enumerate(raw_routes):
            rpath = f"slack.routes[{idx}]"
            rmap = _as_mapping(item, rpath)
            _check_known_keys(rmap, route_allowed, rpath)
            parsed_routes.append(
                SlackRouteRule(
                    pattern=_str_val(rmap.get("pattern"), f"{rpath}.pattern"),
                    board=_str_val(rmap.get("board"), f"{rpath}.board"),
                    lane=_str_or_none(rmap.get("lane"), f"{rpath}.lane"),
                    type=_str_or_none(rmap.get("type"), f"{rpath}.type"),
                )
            )
        routes = tuple(parsed_routes)

    token_ref = _str_or_none(sec.get("token_ref"), "slack.token_ref")
    if "token_env" in sec:
        token_env = _str_or_none(sec.get("token_env"), "slack.token_env")
    elif token_ref is not None:
        token_env = None
    else:
        token_env = "SLACK_BOT_TOKEN"

    return SlackConfig(
        enabled=_bool_val(sec.get("enabled"), "slack.enabled", False),
        poll_interval_seconds=_int_val(
            sec.get("poll_interval_seconds"), "slack.poll_interval_seconds", 300
        ),
        api_base_url=_str_val(
            sec.get("api_base_url"), "slack.api_base_url", "https://slack.com/api"
        ).rstrip("/"),
        token_ref=token_ref,
        token_env=token_env,
        token_cmd=_str_tuple(sec.get("token_cmd"), "slack.token_cmd"),
        app_token_ref=_str_or_none(sec.get("app_token_ref"), "slack.app_token_ref"),
        app_token_env=_str_or_none(sec.get("app_token_env"), "slack.app_token_env"),
        app_token_cmd=_str_tuple(sec.get("app_token_cmd"), "slack.app_token_cmd"),
        user_id=_str_val(sec.get("user_id"), "slack.user_id", ""),
        poll_saved=_bool_val(sec.get("poll_saved"), "slack.poll_saved", True),
        poll_dms=_bool_val(sec.get("poll_dms"), "slack.poll_dms", True),
        channels=_str_tuple(sec.get("channels"), "slack.channels"),
        lookback_hours=_int_val(sec.get("lookback_hours"), "slack.lookback_hours", 24),
        include_thread_replies=_bool_val(
            sec.get("include_thread_replies"), "slack.include_thread_replies", True
        ),
        saved_board=_str_val(sec.get("saved_board"), "slack.saved_board", "amy"),
        saved_lane=_str_or_none(sec.get("saved_lane"), "slack.saved_lane")
        if "saved_lane" in sec
        else "inbox",
        dm_board=_str_val(sec.get("dm_board"), "slack.dm_board", "amy"),
        dm_lane=_str_or_none(sec.get("dm_lane"), "slack.dm_lane") if "dm_lane" in sec else "inbox",
        mention_board=_str_val(sec.get("mention_board"), "slack.mention_board", "amy"),
        mention_lane=_str_or_none(sec.get("mention_lane"), "slack.mention_lane")
        if "mention_lane" in sec
        else "inbox",
        routes=routes,
    )


def _parse_slack_realtime(raw: Any, base_dir: Path | None) -> SlackRealtimeConfig:
    sec = _as_mapping(raw, "slack_realtime")
    _reject_plaintext_secrets("slack_realtime", sec)
    allowed = frozenset(
        {
            "enabled",
            "api_base_url",
            "token_ref",
            "token_env",
            "token_cmd",
            "self_user_id",
            "capture_emoji",
            "park_emoji",
            "vip_user_ids",
            "vip_users_file",
            "target_board",
            "park_lane",
            "poll_interval_seconds",
            "action_log_path",
            "doc_fetch_cmd",
            "osascript_fallback",
            "lookback_seconds",
        }
    )
    _check_known_keys(sec, allowed, "slack_realtime")
    vip_file_raw = _str_val(sec.get("vip_users_file"), "slack_realtime.vip_users_file", "").strip()
    vip_users_file = str(_resolve_path(vip_file_raw, base_dir)) if vip_file_raw else ""
    log_raw = _str_val(sec.get("action_log_path"), "slack_realtime.action_log_path", "").strip()
    action_log_path = str(_resolve_path(log_raw, base_dir)) if log_raw else ""

    token_ref = _str_or_none(sec.get("token_ref"), "slack_realtime.token_ref")
    if "token_env" in sec:
        token_env = _str_or_none(sec.get("token_env"), "slack_realtime.token_env")
    elif token_ref is not None:
        token_env = None
    else:
        token_env = "SLACK_USER_TOKEN"

    return SlackRealtimeConfig(
        enabled=_bool_val(sec.get("enabled"), "slack_realtime.enabled", False),
        api_base_url=_str_val(
            sec.get("api_base_url"), "slack_realtime.api_base_url", "https://slack.com/api"
        ).rstrip("/"),
        token_ref=token_ref,
        token_env=token_env,
        token_cmd=_str_tuple(sec.get("token_cmd"), "slack_realtime.token_cmd"),
        self_user_id=_str_val(sec.get("self_user_id"), "slack_realtime.self_user_id", "").strip(),
        capture_emoji=_str_val(
            sec.get("capture_emoji"), "slack_realtime.capture_emoji", "zap"
        ).strip(":"),
        park_emoji=_str_val(sec.get("park_emoji"), "slack_realtime.park_emoji", "pushpin").strip(
            ":"
        ),
        vip_user_ids=_str_tuple(sec.get("vip_user_ids"), "slack_realtime.vip_user_ids"),
        vip_users_file=vip_users_file,
        target_board=_str_val(sec.get("target_board"), "slack_realtime.target_board", "personal"),
        park_lane=_str_val(sec.get("park_lane"), "slack_realtime.park_lane", "inbox"),
        poll_interval_seconds=_int_val(
            sec.get("poll_interval_seconds"), "slack_realtime.poll_interval_seconds", 5
        ),
        action_log_path=action_log_path,
        doc_fetch_cmd=_str_tuple(sec.get("doc_fetch_cmd"), "slack_realtime.doc_fetch_cmd"),
        osascript_fallback=_bool_val(
            sec.get("osascript_fallback"), "slack_realtime.osascript_fallback", False
        ),
        lookback_seconds=_int_val(
            sec.get("lookback_seconds"), "slack_realtime.lookback_seconds", 3600
        ),
    )


def _parse_slack_mcp_tools(raw: Any) -> SlackMcpToolsConfig:
    sec = _as_mapping(raw, "slack_amy_channel.mcp")
    _reject_plaintext_secrets("slack_amy_channel.mcp", sec)
    allowed = frozenset(
        {
            "history_tool",
            "permalink_tool",
            "replies_tool",
            "add_reaction_tool",
            "remove_reaction_tool",
            "reply_tool",
            "channel_arg",
            "oldest_arg",
            "latest_arg",
            "limit_arg",
            "cursor_arg",
            "response_format_arg",
            "response_format",
            "permalink_ts_arg",
            "replies_ts_arg",
            "reaction_ts_arg",
            "emoji_arg",
            "reply_thread_ts_arg",
            "reply_text_arg",
        }
    )
    _check_known_keys(sec, allowed, "slack_amy_channel.mcp")
    defaults = SlackMcpToolsConfig()
    return SlackMcpToolsConfig(
        history_tool=_str_val(
            sec.get("history_tool"), "slack_amy_channel.mcp.history_tool", defaults.history_tool
        ).strip(),
        permalink_tool=_str_val(
            sec.get("permalink_tool"),
            "slack_amy_channel.mcp.permalink_tool",
            defaults.permalink_tool,
        ).strip(),
        replies_tool=_str_val(
            sec.get("replies_tool"), "slack_amy_channel.mcp.replies_tool", defaults.replies_tool
        ).strip(),
        add_reaction_tool=_str_val(
            sec.get("add_reaction_tool"),
            "slack_amy_channel.mcp.add_reaction_tool",
            defaults.add_reaction_tool,
        ).strip(),
        remove_reaction_tool=_str_val(
            sec.get("remove_reaction_tool"),
            "slack_amy_channel.mcp.remove_reaction_tool",
            defaults.remove_reaction_tool,
        ).strip(),
        reply_tool=_str_val(
            sec.get("reply_tool"), "slack_amy_channel.mcp.reply_tool", defaults.reply_tool
        ).strip(),
        channel_arg=_str_val(
            sec.get("channel_arg"), "slack_amy_channel.mcp.channel_arg", defaults.channel_arg
        ).strip(),
        oldest_arg=_str_val(
            sec.get("oldest_arg"), "slack_amy_channel.mcp.oldest_arg", defaults.oldest_arg
        ).strip(),
        limit_arg=_str_val(
            sec.get("limit_arg"), "slack_amy_channel.mcp.limit_arg", defaults.limit_arg
        ).strip(),
        permalink_ts_arg=_str_val(
            sec.get("permalink_ts_arg"),
            "slack_amy_channel.mcp.permalink_ts_arg",
            defaults.permalink_ts_arg,
        ).strip(),
        replies_ts_arg=_str_val(
            sec.get("replies_ts_arg"),
            "slack_amy_channel.mcp.replies_ts_arg",
            defaults.replies_ts_arg,
        ).strip(),
        reaction_ts_arg=_str_val(
            sec.get("reaction_ts_arg"),
            "slack_amy_channel.mcp.reaction_ts_arg",
            defaults.reaction_ts_arg,
        ).strip(),
        emoji_arg=_str_val(
            sec.get("emoji_arg"), "slack_amy_channel.mcp.emoji_arg", defaults.emoji_arg
        ).strip(),
        reply_thread_ts_arg=_str_val(
            sec.get("reply_thread_ts_arg"),
            "slack_amy_channel.mcp.reply_thread_ts_arg",
            defaults.reply_thread_ts_arg,
        ).strip(),
        reply_text_arg=_str_val(
            sec.get("reply_text_arg"),
            "slack_amy_channel.mcp.reply_text_arg",
            defaults.reply_text_arg,
        ).strip(),
        cursor_arg=_str_val(
            sec.get("cursor_arg"),
            "slack_amy_channel.mcp.cursor_arg",
            defaults.cursor_arg,
        ).strip(),
        latest_arg=_str_val(
            sec.get("latest_arg"),
            "slack_amy_channel.mcp.latest_arg",
            defaults.latest_arg,
        ).strip(),
        response_format_arg=_str_val(
            sec.get("response_format_arg"),
            "slack_amy_channel.mcp.response_format_arg",
            defaults.response_format_arg,
        ).strip(),
        response_format=_str_val(
            sec.get("response_format"),
            "slack_amy_channel.mcp.response_format",
            defaults.response_format,
        ).strip(),
    )


def _parse_slack_mcp_oauth(
    raw: Any,
    base_dir: Path | None = None,
) -> SlackMcpOAuthConfig:
    sec = _as_mapping(raw, "slack_amy_channel.oauth")
    _reject_plaintext_secrets("slack_amy_channel.oauth", sec)
    allowed = frozenset(
        {
            "enabled",
            "client_id",
            "client_secret_ref",
            "client_secret_env",
            "client_secret_cmd",
            "scopes",
            "resource",
            "callback_host",
            "callback_port",
            "callback_path",
            "login_timeout_seconds",
            "token_store",
            "keychain_service",
            "token_file",
        }
    )
    _check_known_keys(sec, allowed, "slack_amy_channel.oauth")
    defaults = SlackMcpOAuthConfig()

    enabled_raw = sec.get("enabled")
    enabled = (
        None
        if enabled_raw is None
        else _bool_val(enabled_raw, "slack_amy_channel.oauth.enabled", False)
    )

    client_id_raw = _str_or_none(sec.get("client_id"), "slack_amy_channel.oauth.client_id")
    client_id = client_id_raw.strip() if client_id_raw else None
    if client_id == "":
        client_id = None

    resource_raw = _str_or_none(sec.get("resource"), "slack_amy_channel.oauth.resource")
    resource = resource_raw.strip() if resource_raw else None
    if resource == "":
        resource = None

    return SlackMcpOAuthConfig(
        enabled=enabled,
        client_id=client_id,
        client_secret_ref=_str_or_none(
            sec.get("client_secret_ref"), "slack_amy_channel.oauth.client_secret_ref"
        ),
        client_secret_env=_str_or_none(
            sec.get("client_secret_env"), "slack_amy_channel.oauth.client_secret_env"
        ),
        client_secret_cmd=_str_tuple(
            sec.get("client_secret_cmd"), "slack_amy_channel.oauth.client_secret_cmd"
        ),
        scopes=_str_tuple(sec.get("scopes"), "slack_amy_channel.oauth.scopes"),
        resource=resource,
        callback_host=_str_val(
            sec.get("callback_host"),
            "slack_amy_channel.oauth.callback_host",
            defaults.callback_host,
        ).strip(),
        callback_port=_int_val(
            sec.get("callback_port"),
            "slack_amy_channel.oauth.callback_port",
            defaults.callback_port,
        ),
        callback_path=_str_val(
            sec.get("callback_path"),
            "slack_amy_channel.oauth.callback_path",
            defaults.callback_path,
        ).strip(),
        login_timeout_seconds=_float_val(
            sec.get("login_timeout_seconds"),
            "slack_amy_channel.oauth.login_timeout_seconds",
            defaults.login_timeout_seconds,
        ),
        token_store=_str_val(
            sec.get("token_store"),
            "slack_amy_channel.oauth.token_store",
            defaults.token_store,
        ).strip(),
        keychain_service=_str_val(
            sec.get("keychain_service"),
            "slack_amy_channel.oauth.keychain_service",
            defaults.keychain_service,
        ).strip(),
        token_file=_path_or_none(
            sec.get("token_file"),
            "slack_amy_channel.oauth.token_file",
            base_dir,
        ),
    )


def _parse_slack_amy_channel(
    raw: Any,
    base_dir: Path | None = None,
) -> SlackAmyChannelConfig:
    sec = _as_mapping(raw, "slack_amy_channel")
    _reject_plaintext_secrets("slack_amy_channel", sec)
    allowed = frozenset(
        {
            "enabled",
            "poll_interval_seconds",
            "backend",
            "channel_id",
            "allowed_user_ids",
            "lookback_hours",
            "history_limit",
            "api_base_url",
            "token_ref",
            "token_env",
            "token_cmd",
            "workspace_domain",
            "mcp_url",
            "mcp_headers",
            "mcp",
            "oauth",
            "timeout_seconds",
            "target_board",
            "card_type",
            "default_lane",
            "urgent_lane",
            "urgent_keywords",
            "source_link_mode",
            "fetch_original_thread",
            "kaban_web_url",
            "processed_emoji",
            "completed_emoji",
            "discarded_emoji",
            "react_on_create",
            "reply_in_thread",
            "sync_status_reactions",
            "replace_processed_emoji",
            "reply_on_status_change",
            "completed_lanes",
            "discarded_lanes",
            "capture_emoji",
            "max_pages",
            "watermark_overlap_seconds",
        }
    )
    _check_known_keys(sec, allowed, "slack_amy_channel")

    raw_headers = _as_mapping(sec.get("mcp_headers"), "slack_amy_channel.mcp_headers")
    mcp_headers: dict[str, str] = {}
    for key, val in raw_headers.items():
        if not isinstance(key, str) or not isinstance(val, str):
            raise ConfigError(
                "slack_amy_channel.mcp_headers: header names and values must be strings"
            )
        mcp_headers[key] = val

    defaults = SlackAmyChannelConfig()
    kaban_web_raw = _str_or_none(sec.get("kaban_web_url"), "slack_amy_channel.kaban_web_url")
    kaban_web_url = kaban_web_raw.strip().rstrip("/") if kaban_web_raw else None
    if kaban_web_url == "":
        kaban_web_url = None
    ws_raw = _str_or_none(sec.get("workspace_domain"), "slack_amy_channel.workspace_domain")
    workspace_domain = ws_raw.strip() if ws_raw else None
    if workspace_domain == "":
        workspace_domain = None
    cap_raw = _str_or_none(sec.get("capture_emoji"), "slack_amy_channel.capture_emoji")
    capture_emoji = cap_raw.strip(": ") if cap_raw is not None else None

    return SlackAmyChannelConfig(
        enabled=_bool_val(sec.get("enabled"), "slack_amy_channel.enabled", defaults.enabled),
        poll_interval_seconds=_int_val(
            sec.get("poll_interval_seconds"),
            "slack_amy_channel.poll_interval_seconds",
            defaults.poll_interval_seconds,
        ),
        backend=_str_val(sec.get("backend"), "slack_amy_channel.backend", defaults.backend).strip(),
        channel_id=_str_val(
            sec.get("channel_id"), "slack_amy_channel.channel_id", defaults.channel_id
        ).strip(),
        allowed_user_ids=_str_tuple(
            sec.get("allowed_user_ids"), "slack_amy_channel.allowed_user_ids"
        ),
        lookback_hours=_int_val(
            sec.get("lookback_hours"), "slack_amy_channel.lookback_hours", defaults.lookback_hours
        ),
        history_limit=_int_val(
            sec.get("history_limit"), "slack_amy_channel.history_limit", defaults.history_limit
        ),
        api_base_url=_str_val(
            sec.get("api_base_url"), "slack_amy_channel.api_base_url", defaults.api_base_url
        )
        .strip()
        .rstrip("/"),
        token_ref=_str_or_none(sec.get("token_ref"), "slack_amy_channel.token_ref"),
        token_env=_str_or_none(sec.get("token_env"), "slack_amy_channel.token_env"),
        token_cmd=_str_tuple(sec.get("token_cmd"), "slack_amy_channel.token_cmd"),
        workspace_domain=workspace_domain,
        mcp_url=_str_val(sec.get("mcp_url"), "slack_amy_channel.mcp_url", defaults.mcp_url).strip(),
        mcp_headers=mcp_headers,
        mcp=_parse_slack_mcp_tools(sec.get("mcp")),
        oauth=_parse_slack_mcp_oauth(sec.get("oauth"), base_dir),
        timeout_seconds=_float_val(
            sec.get("timeout_seconds"),
            "slack_amy_channel.timeout_seconds",
            defaults.timeout_seconds,
        ),
        target_board=_str_val(
            sec.get("target_board"), "slack_amy_channel.target_board", defaults.target_board
        ).strip(),
        card_type=_str_val(
            sec.get("card_type"), "slack_amy_channel.card_type", defaults.card_type
        ).strip(),
        default_lane=_str_val(
            sec.get("default_lane"), "slack_amy_channel.default_lane", defaults.default_lane
        ).strip(),
        urgent_lane=_str_val(
            sec.get("urgent_lane"), "slack_amy_channel.urgent_lane", defaults.urgent_lane
        ).strip(),
        urgent_keywords=_str_tuple(
            sec.get("urgent_keywords"),
            "slack_amy_channel.urgent_keywords",
            defaults.urgent_keywords,
        ),
        source_link_mode=_str_val(
            sec.get("source_link_mode"),
            "slack_amy_channel.source_link_mode",
            defaults.source_link_mode,
        ).strip(),
        fetch_original_thread=_bool_val(
            sec.get("fetch_original_thread"),
            "slack_amy_channel.fetch_original_thread",
            defaults.fetch_original_thread,
        ),
        kaban_web_url=kaban_web_url,
        processed_emoji=_str_val(
            sec.get("processed_emoji"),
            "slack_amy_channel.processed_emoji",
            defaults.processed_emoji,
        ).strip(": "),
        completed_emoji=_str_val(
            sec.get("completed_emoji"),
            "slack_amy_channel.completed_emoji",
            defaults.completed_emoji,
        ).strip(": "),
        discarded_emoji=_str_val(
            sec.get("discarded_emoji"),
            "slack_amy_channel.discarded_emoji",
            defaults.discarded_emoji,
        ).strip(": "),
        react_on_create=_bool_val(
            sec.get("react_on_create"),
            "slack_amy_channel.react_on_create",
            defaults.react_on_create,
        ),
        reply_in_thread=_bool_val(
            sec.get("reply_in_thread"),
            "slack_amy_channel.reply_in_thread",
            defaults.reply_in_thread,
        ),
        sync_status_reactions=_bool_val(
            sec.get("sync_status_reactions"),
            "slack_amy_channel.sync_status_reactions",
            defaults.sync_status_reactions,
        ),
        replace_processed_emoji=_bool_val(
            sec.get("replace_processed_emoji"),
            "slack_amy_channel.replace_processed_emoji",
            defaults.replace_processed_emoji,
        ),
        reply_on_status_change=_bool_val(
            sec.get("reply_on_status_change"),
            "slack_amy_channel.reply_on_status_change",
            defaults.reply_on_status_change,
        ),
        completed_lanes=_str_tuple(
            sec.get("completed_lanes"),
            "slack_amy_channel.completed_lanes",
            defaults.completed_lanes,
        ),
        discarded_lanes=_str_tuple(
            sec.get("discarded_lanes"),
            "slack_amy_channel.discarded_lanes",
            defaults.discarded_lanes,
        ),
        capture_emoji=capture_emoji,
        max_pages=_int_val(
            sec.get("max_pages"),
            "slack_amy_channel.max_pages",
            defaults.max_pages,
        ),
        watermark_overlap_seconds=_int_val(
            sec.get("watermark_overlap_seconds"),
            "slack_amy_channel.watermark_overlap_seconds",
            defaults.watermark_overlap_seconds,
        ),
    )


def _parse_github(raw: Any) -> GitHubConfig:
    sec = _as_mapping(raw, "github")
    _reject_plaintext_secrets("github", sec)
    allowed = frozenset(
        {
            "enabled",
            "poll_interval_seconds",
            "api_base_url",
            "token_ref",
            "token_env",
            "token_cmd",
            "use_gh_cli",
            "username",
            "repos",
            "orgs",
            "schema_globs",
            "watch_review_requests",
            "watch_schema_changes",
            "board",
            "lane",
            "card_type",
            "dedup_per_sha",
            "max_prs_per_repo",
        }
    )
    _check_known_keys(sec, allowed, "github")
    token_ref = _str_or_none(sec.get("token_ref"), "github.token_ref")
    if "token_env" in sec:
        token_env = _str_or_none(sec.get("token_env"), "github.token_env")
    elif token_ref is not None:
        token_env = None
    else:
        token_env = "GITHUB_TOKEN"

    return GitHubConfig(
        enabled=_bool_val(sec.get("enabled"), "github.enabled", False),
        poll_interval_seconds=_int_val(
            sec.get("poll_interval_seconds"), "github.poll_interval_seconds", 300
        ),
        api_base_url=_str_val(
            sec.get("api_base_url"), "github.api_base_url", "https://api.github.com"
        ).rstrip("/"),
        token_ref=token_ref,
        token_env=token_env,
        token_cmd=_str_tuple(sec.get("token_cmd"), "github.token_cmd"),
        use_gh_cli=_bool_val(sec.get("use_gh_cli"), "github.use_gh_cli", False),
        username=_str_val(sec.get("username"), "github.username", ""),
        repos=_str_tuple(sec.get("repos"), "github.repos"),
        orgs=_str_tuple(sec.get("orgs"), "github.orgs"),
        schema_globs=_str_tuple(
            sec.get("schema_globs"), "github.schema_globs", DEFAULT_SCHEMA_GLOBS
        ),
        watch_review_requests=_bool_val(
            sec.get("watch_review_requests"), "github.watch_review_requests", True
        ),
        watch_schema_changes=_bool_val(
            sec.get("watch_schema_changes"), "github.watch_schema_changes", True
        ),
        board=_str_val(sec.get("board"), "github.board", "reviews"),
        lane=_str_or_none(sec.get("lane"), "github.lane") if "lane" in sec else "inbox",
        card_type=_str_val(sec.get("card_type"), "github.card_type", "duty:pr-review"),
        dedup_per_sha=_bool_val(sec.get("dedup_per_sha"), "github.dedup_per_sha", False),
        max_prs_per_repo=_int_val(sec.get("max_prs_per_repo"), "github.max_prs_per_repo", 30),
    )


def _parse_calendar(raw: Any, base_dir: Path | None) -> CalendarConfig:
    sec = _as_mapping(raw, "calendar")
    _reject_plaintext_secrets("calendar", sec)
    allowed = frozenset(
        {
            "enabled",
            "poll_interval_seconds",
            "feeds",
            "token_ref",
            "token_env",
            "token_cmd",
            "lookahead_hours",
            "skip_declined",
            "skip_cancelled",
            "skip_all_day",
            "skip_solo",
            "attendee_emails",
            "ignore_title_patterns",
            "board",
            "lane",
        }
    )
    _check_known_keys(sec, allowed, "calendar")
    raw_feeds = _str_tuple(sec.get("feeds"), "calendar.feeds")
    feeds = tuple(_resolve_feed(item, base_dir) for item in raw_feeds)
    default_ignores = CalendarConfig().ignore_title_patterns
    return CalendarConfig(
        enabled=_bool_val(sec.get("enabled"), "calendar.enabled", False),
        poll_interval_seconds=_int_val(
            sec.get("poll_interval_seconds"), "calendar.poll_interval_seconds", 300
        ),
        feeds=feeds,
        token_ref=_str_or_none(sec.get("token_ref"), "calendar.token_ref"),
        token_env=_str_or_none(sec.get("token_env"), "calendar.token_env"),
        token_cmd=_str_tuple(sec.get("token_cmd"), "calendar.token_cmd"),
        lookahead_hours=_int_val(sec.get("lookahead_hours"), "calendar.lookahead_hours", 24),
        skip_declined=_bool_val(sec.get("skip_declined"), "calendar.skip_declined", True),
        skip_cancelled=_bool_val(sec.get("skip_cancelled"), "calendar.skip_cancelled", True),
        skip_all_day=_bool_val(sec.get("skip_all_day"), "calendar.skip_all_day", False),
        skip_solo=_bool_val(sec.get("skip_solo"), "calendar.skip_solo", True),
        attendee_emails=_str_tuple(sec.get("attendee_emails"), "calendar.attendee_emails"),
        ignore_title_patterns=_str_tuple(
            sec.get("ignore_title_patterns"), "calendar.ignore_title_patterns", default_ignores
        ),
        board=_str_val(sec.get("board"), "calendar.board", "amy"),
        lane=_str_or_none(sec.get("lane"), "calendar.lane") if "lane" in sec else "inbox",
    )


def _parse_email(raw: Any) -> EmailConfig:
    sec = _as_mapping(raw, "email")
    _reject_plaintext_secrets("email", sec)
    allowed = frozenset(
        {
            "enabled",
            "poll_interval_seconds",
            "host",
            "port",
            "username",
            "password_ref",
            "password_env",
            "password_cmd",
            "token_ref",
            "token_env",
            "token_cmd",
            "folder",
            "search_criteria",
            "max_messages",
            "lookback_days",
            "board",
            "lane",
        }
    )
    _check_known_keys(sec, allowed, "email")
    return EmailConfig(
        enabled=_bool_val(sec.get("enabled"), "email.enabled", False),
        poll_interval_seconds=_int_val(
            sec.get("poll_interval_seconds"), "email.poll_interval_seconds", 300
        ),
        host=_str_val(sec.get("host"), "email.host", ""),
        port=_int_val(sec.get("port"), "email.port", 993),
        username=_str_val(sec.get("username"), "email.username", ""),
        password_ref=_str_or_none(sec.get("password_ref"), "email.password_ref"),
        password_env=_str_or_none(sec.get("password_env"), "email.password_env"),
        password_cmd=_str_tuple(sec.get("password_cmd"), "email.password_cmd"),
        token_ref=_str_or_none(sec.get("token_ref"), "email.token_ref"),
        token_env=_str_or_none(sec.get("token_env"), "email.token_env"),
        token_cmd=_str_tuple(sec.get("token_cmd"), "email.token_cmd"),
        folder=_str_val(sec.get("folder"), "email.folder", "INBOX"),
        search_criteria=_str_val(sec.get("search_criteria"), "email.search_criteria", "FLAGGED"),
        max_messages=_int_val(sec.get("max_messages"), "email.max_messages", 25),
        lookback_days=_int_val(sec.get("lookback_days"), "email.lookback_days", 14),
        board=_str_val(sec.get("board"), "email.board", "amy"),
        lane=_str_or_none(sec.get("lane"), "email.lane") if "lane" in sec else "inbox",
    )


def resolve_shared_kaban_url(
    *,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> str | None:
    """Resolve Kaban server URL from shared Databeets `config.toml` if present."""
    env = os.environ if environ is None else environ
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path) -> None:
        resolved = path.expanduser()
        if resolved not in seen:
            seen.add(resolved)
            candidates.append(resolved)

    databeets_cfg = env.get("DATABEETS_CONFIG", "").strip()
    if databeets_cfg:
        _add(Path(databeets_cfg))
    if config_path is not None:
        _add(config_path.parent / "config.toml")
    if not databeets_cfg:
        xdg = env.get("XDG_CONFIG_HOME", "").strip()
        if xdg:
            _add(Path(xdg) / "databeets" / "config.toml")
        else:
            base_home = Path.home() if home is None else home
            _add(base_home / ".config" / "databeets" / "config.toml")

    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            raw_text = candidate.read_text(encoding="utf-8")
            parsed = tomllib.loads(raw_text)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"failed to load shared config {candidate}: {exc}") from None
        if not isinstance(parsed, Mapping):
            continue
        top_url = parsed.get("url")
        if isinstance(top_url, str) and top_url.strip():
            return top_url.strip().rstrip("/")
        if top_url is not None:
            raise ConfigError(
                f"shared config {candidate}: url must be string, got {type(top_url).__name__}"
            )
        client = parsed.get("client")
        if isinstance(client, Mapping):
            client_url = client.get("url")
            if isinstance(client_url, str) and client_url.strip():
                return client_url.strip().rstrip("/")
            if client_url is not None:
                raise ConfigError(
                    f"shared config {candidate}: client.url must be string, "
                    f"got {type(client_url).__name__}"
                )
    return None


def parse_config_dict(
    data: Mapping[str, Any],
    *,
    config_path: Path | None = None,
    validate: bool = True,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> InletsConfig:
    """Build and optionally validate an InletsConfig from a parsed TOML/YAML mapping."""
    allowed_top = frozenset(
        {
            "state_dir",
            "timezone",
            "poll_interval_seconds",
            "log_level",
            "kaban",
            "recurrence",
            "slack",
            "slack_realtime",
            "slack_amy_channel",
            "github",
            "calendar",
            "email",
        }
    )
    _check_known_keys(data, allowed_top, "config")
    base_dir = config_path.parent if config_path is not None else None

    state_dir_raw = _str_val(data.get("state_dir"), "state_dir", "state")
    state_dir = _resolve_path(state_dir_raw, base_dir)

    kaban_raw = _as_mapping(data.get("kaban"), "kaban")
    _reject_plaintext_secrets("kaban", kaban_raw)
    _check_known_keys(
        kaban_raw,
        frozenset(
            {
                "url",
                "actor",
                "token_ref",
                "token_env",
                "token_cmd",
                "token_file",
                "timeout_seconds",
            }
        ),
        "kaban",
    )
    token_file_raw = _str_or_none(kaban_raw.get("token_file"), "kaban.token_file")
    token_file = _resolve_path(token_file_raw, base_dir) if token_file_raw else None

    if "url" in kaban_raw and kaban_raw.get("url") is not None:
        kaban_url = _str_val(kaban_raw.get("url"), "kaban.url", "http://127.0.0.1:4180").rstrip(
            "/"
        )
    else:
        shared_url = resolve_shared_kaban_url(
            config_path=config_path,
            environ=environ,
            home=home,
        )
        kaban_url = (shared_url or "http://127.0.0.1:4180").rstrip("/")

    kaban = KabanConfig(
        url=kaban_url,
        actor=_str_or_none(kaban_raw.get("actor"), "kaban.actor")
        if "actor" in kaban_raw
        else "agent:inlet",
        token_ref=_str_or_none(kaban_raw.get("token_ref"), "kaban.token_ref"),
        token_env=_str_or_none(kaban_raw.get("token_env"), "kaban.token_env"),
        token_cmd=_str_tuple(kaban_raw.get("token_cmd"), "kaban.token_cmd"),
        token_file=token_file,
        timeout_seconds=_float_val(kaban_raw.get("timeout_seconds"), "kaban.timeout_seconds", 10.0),
    )

    cfg = InletsConfig(
        state_dir=state_dir,
        timezone=_str_val(data.get("timezone"), "timezone", "local"),
        poll_interval_seconds=_int_val(
            data.get("poll_interval_seconds"), "poll_interval_seconds", 60
        ),
        log_level=_str_val(data.get("log_level"), "log_level", "INFO"),
        kaban=kaban,
        recurrence=_parse_recurrence(data.get("recurrence")),
        slack=_parse_slack(data.get("slack")),
        slack_realtime=_parse_slack_realtime(data.get("slack_realtime"), base_dir),
        slack_amy_channel=_parse_slack_amy_channel(data.get("slack_amy_channel"), base_dir),
        github=_parse_github(data.get("github")),
        calendar=_parse_calendar(data.get("calendar"), base_dir),
        email=_parse_email(data.get("email")),
        config_path=config_path,
    )

    if validate:
        errors = validate_config(cfg)
        if errors:
            raise ConfigError("\n".join(errors), errors=errors)
    return cfg


def load_config(
    path: str | Path,
    *,
    validate: bool = True,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> InletsConfig:
    """Load configuration from `.toml` (zero dependencies) or optional `.yaml`/`.yml`."""
    config_path = Path(path).expanduser().resolve()
    if not config_path.is_file():
        raise ConfigError(f"configuration file not found: {config_path}")

    suffix = config_path.suffix.lower()
    raw_text = config_path.read_text(encoding="utf-8")

    if suffix in (".yaml", ".yml"):
        try:
            yaml_mod = importlib.import_module("yaml")
        except ImportError as exc:
            raise ConfigError(
                f"{config_path.name} uses YAML, which requires optional PyYAML; "
                "use a .toml config for zero-dependency execution"
            ) from exc
        loaded = yaml_mod.safe_load(raw_text)
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, Mapping):
            raise ConfigError("configuration root must be a mapping")
        data = loaded
    else:
        try:
            data = tomllib.loads(raw_text)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"invalid TOML in {config_path}: {exc}") from None

    return parse_config_dict(
        data,
        config_path=config_path,
        validate=validate,
        environ=environ,
        home=home,
    )
