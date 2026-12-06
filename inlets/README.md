# `amy-inlets` — Read-Only Signal Ingestion & Recurrence Daemon

`amy-inlets` is the Wave 2 signal ingestion layer for **Amy + Kaban**. It polls external work signals strictly read-only, evaluates declarative recurrence schedules, deduplicates deterministically by `external_ref`, and submits normalized cards to Kaban via HTTP.

## Key Design Principles

1. **Zero external runtime dependencies**: Pure Python 3.12+ standard library (`urllib.request`, `http.client`, `sqlite3`, `tomllib`, `imaplib`, `email`, `zoneinfo`). Runs on macOS, Linux, or restricted hosts with zero `pip` friction. Optional `.yaml` config loading is supported when `PyYAML` is installed, with `.toml` as the primary zero-dep format.
2. **Code-only, zero-AI ingestion**: No LLM calls in inlets. Deterministic normalization, glob matching, and routing keep ingestion fast, cheap, and predictable.
3. **Read-only by default & strictly channel-locked feedback**:
   - Existing inlets hold their own read-only credentials via unified `token_ref` (`keychain:<service>/<account>`, `file:<path>` enforcing `0600` on POSIX, or `env:<VAR>`) or legacy `token_env` / `token_cmd` / `token_file`; `kaban-dispatcher` never holds inlet tokens.
   - `token_ref` is mutually exclusive with legacy `token_env` / `token_cmd` / `token_file` in the same secret config section, and plaintext tokens/passwords in config files are rejected at load time.
   - `SlackApiClient` enforces an explicit read-only method allowlist (`chat.postMessage` is structurally forbidden) for `slack` and `slack_realtime`.
   - Opt-in `slack_amy_channel` (`#amy` capture-queue inlet) enforces a hard single-channel write lock (`channel_id == allowed_channel_id`, raising `PermissionError` otherwise) and narrows Slack writes strictly to adding the capture acknowledgement reaction (`react_on_create`, `capture_emoji`) — no thread replies, no reaction removals, and no completion sync.
   - IMAP opens mailboxes with `readonly=True` and fetches `(BODY.PEEK[])` so messages are never marked read.
   - Calendar reads `.ics` feeds or local ICS files with zero write access.
4. **Two-layer idempotent deduplication**:
   - **Layer 1**: Local SQLite store (`<state_dir>/dedup.db`) records every created `external_ref`.
   - **Layer 2**: Before creating a card, the publisher checks existing cards on the target Kaban board by `external_ref` (and backfills local state if found).
   - Restarting or re-polling never creates duplicate cards.
5. **Per-inlet fault isolation**: One broken network feed or missing token logs an error for that inlet and never blocks other enabled inlets.

## Architecture

| Inlet | Source | Target Board & Lane | Deterministic `external_ref` |
| --- | --- | --- | --- |
| `scheduler` | Declarative TOML rules (`daily`, `weekly`, `monthly`, `interval_minutes`) | `amy` (`process` -> `amy-ritual`), `incidents` (`active`) (configurable) | `recur:<rule_id>:<YYYY-MM-DD\|YYYY-Www\|YYYY-MM>` |
| `slack` | Read-only Web API (`stars.list`, DMs, mentions, opt-in channels) + Socket Mode normalizer | `amy` (`inbox`), `reviews` (`inbox`), `incidents` (`active`) | `slack:<channel_id>:<ts>` |
| `amy_channel` | Channel-locked private `#amy` capture queue (`web_api` or `mcp` Streamable HTTP) with durable-capture-first emoji ack | `amy` (`process` -> `amy-slack-intake`, `type = "slack-amy"`) | `slack-amy:<channel_id>:<ts>` |
| `slack_realtime` | Real-time self-reaction & VIP DM/mention action stream (`slack-watch`) + thread/doc snapshot (`slack-snapshot`) | `amy://capture`, `personal` (`inbox`, `type = "duty:parked"`), `amy://notify` | `slack-action:<action>:<channel_id>:<ts>` / `slack-park:<channel_id>:<ts>` |
| `github` | REST API (or `gh api`) for review requests + schema/interface file radar | `reviews` (`inbox`, `type = "duty:pr-review"`) | `gh-pr:<owner>/<repo>#<number>` *(or `:<head_sha>` with `dedup_per_sha = true`)* |
| `calendar` | Read-only ICS URLs or local `.ics` files (RFC 5545 parser) | `amy` (`inbox`, with `due_date`) | `cal:<uid>:<YYYY-MM-DD>` |
| `email` | Read-only IMAP (`readonly=True`, `BODY.PEEK[]`) | `amy` (`inbox`) | `mail:<normalized-message-id>` |

## Quick Start

Run directly from source without installing anything (`Python 3.12+`):

```sh
# 1. Copy and customize the example config under ~/.config/databeets/
mkdir -p ~/.config/databeets ~/.local/share/databeets/inlets ~/.local/state/databeets/logs
cp inlets/examples/inlets.toml ~/.config/databeets/inlets.toml
chmod 600 ~/.config/databeets/inlets.toml

# 2. Validate configuration (--config is optional once ~/.config/databeets/inlets.toml exists)
PYTHONPATH=inlets/src python3 -m amy_inlets validate

# 3. Dry-run a single sweep across enabled inlets
PYTHONPATH=inlets/src python3 -m amy_inlets run --once --dry-run

# 4. Run continuously as a daemon (Ctrl-C or SIGTERM stops cleanly)
PYTHONPATH=inlets/src python3 -m amy_inlets run
```

Or install as an editable CLI tool (`uv tool install --editable ./inlets` or `pip install --no-deps -e ./inlets`) to invoke `amy-inlets` directly.

### Configuration, State & Secret Discovery

- **Config path resolution (`--config` optional on all subcommands)**:
  1. `--config <path>`
  2. `AMY_INLETS_CONFIG` environment variable
  3. `$XDG_CONFIG_HOME/databeets/inlets.toml` (defaults to `~/.config/databeets/inlets.toml`)
  4. Legacy Homebrew path `/opt/homebrew/etc/amy-inlets/inlets.toml`
- **Shared `config.toml` URL inheritance**: When `[kaban].url` is omitted in `inlets.toml`, `amy-inlets` checks `$DATABEETS_CONFIG`, sibling `config.toml`, `$XDG_CONFIG_HOME/databeets/config.toml`, and `~/.config/databeets/config.toml` for top-level `url` (or `[client].url`) before defaulting to `http://127.0.0.1:4180`.
- **XDG state & logs**: The example config stores runtime state in `~/.local/share/databeets/inlets/` and service templates write logs to `~/.local/state/databeets/logs/amy-inlets.log`.
- **Unified `token_ref` secrets**: Any section supporting secrets accepts `token_ref` (`password_ref` / `app_token_ref` / `client_secret_ref`) with schemes:
  - `keychain:<service>/<account>` (macOS Keychain via `/usr/bin/security`; raises `SecretError` on non-macOS)
  - `file:<path>` (expands `~`, resolves relative to the config file directory, enforces regular file and `0600` / `mode & 0o066 == 0` on POSIX)
  - `env:<VAR>`

## CLI Reference

- `amy-inlets validate [--config <path>]`: Parse and validate configuration and return exit code `0` (valid) or `2` (invalid).
- `amy-inlets run [--config <path>] [--once] [--dry-run] [--inlet <name>]`:
  - `--once`: Execute one sweep over enabled (or `--inlet`-filtered) inlets and exit (`0` on success, `1` if any inlet failed).
  - `--dry-run`: Poll read-only and log exact cards that would be created without mutating Kaban or writing `dedup.db`.
  - `--inlet <name>`: Restrict execution to one or more inlets (`scheduler`, `slack`, `amy_channel`, `github`, `calendar`, `email`).
- `amy-inlets status [--config <path>] [--json]`: Inspect `dedup.db` card counts by board/inlet and the latest run status per inlet.
- `amy-inlets amy-channel [--config <path>] [--once] [--dry-run]`: Run the private `#amy` capture-queue inlet (Web API or Streamable HTTP MCP backend with `[slack_amy_channel.mcp]` tool mapping):
  - **Verbatim capture queue**: Captures every eligible `#amy` message into `target_board` / `default_lane` (default `amy` / `process`, `card_type = "slack-amy"`) with a `## Slack Source Envelope` (`channel_id`, `message_ts`, `author_id`, optional `author_name`/`thread_ts`/`permalink`) and verbatim `## Message Snapshot` (text, attachments, files, and blocks). No urgency/task inference is performed in the inlet; a downstream Amy skill handles triage, task creation, and completion reactions.
  - **MCP payload parsing & strict errors**: Supports standard JSON message arrays/objects as well as formatted-text `messages` strings (for example `=== Message from ... ===` blocks controlled via `response_format_arg` / `response_format`). Raises `SlackBackendError` on unparseable or malformed MCP payloads instead of silently returning empty results.
  - **Pagination & watermark overlap**: Paginates up to `max_pages` (default `20`) using `cursor_arg` or `latest_arg` fallback, and persists a contiguous high-watermark per channel with `watermark_overlap_seconds` (default `300`) lookback overlap on subsequent polls.
  - **Durable-capture-first ack & narrow writes**: Persists the Kaban card and `dedup.db` capture-ack state before adding `capture_emoji` (default `inbox_tray`). If adding the reaction fails, the ack remains pending in `dedup.db` and retries automatically on the next poll without creating duplicate cards. All Slack writes are strictly locked to `channel_id` and narrowed to adding the capture reaction only (no thread replies, no reaction removals, and no completion sync).
- `amy-inlets auth slack-amy-channel [login|status|logout] [--config <path>] [--no-browser] [--timeout <sec>] [--json]`: Manage OAuth 2.1 + PKCE credentials for `[slack_amy_channel]` (`backend = "mcp"`).
- `amy-inlets slack-watch [--config <path>] [--once] [--dry-run] [--replay <jsonl>]`: Poll read-only Slack user reactions (`reactions.list`) and VIP DMs (`conversations.list` / `conversations.history`) or replay a recorded `slack-actions.jsonl` stream deterministically:
  - Self reaction matching `capture_emoji` (default `zap`) -> opens `amy://capture?link=...&channel=...&ts=...&preview=...`.
  - Self reaction matching `park_emoji` (default `pushpin`) -> fetches full thread + optional linked docs and creates a silent `duty:parked` card on `target_board`/`park_lane` (default `personal`/`inbox`).
  - VIP DM/mention from `vip_user_ids` / `vip_users_file` -> triggers `amy://notify?title=...&body=...&link=...` (with optional macOS `osascript` fallback).
  - Strictly enforces `reacting_user == self_user_id`, deduplicates on `slack-action:<action>:<channel_id>:<ts>`, and appends accepted events to `<state_dir>/slack-actions.jsonl`.
- `amy-inlets slack-snapshot --link <permalink> [--config <path>] [--json]`: Deterministically fetch a Slack message/thread snapshot (`conversations.replies` with `conversations.history` fallback and cached `users.info` display names), extract linked URLs (flagging Google Docs), optionally invoke `doc_fetch_cmd`, and print self-contained Markdown or JSON.

## MCP OAuth 2.1 + PKCE (`slack_amy_channel`)

When `[slack_amy_channel]` uses `backend = "mcp"` with an OAuth-protected Streamable HTTP endpoint (such as `mcp_url = "https://mcp.example.com/mcp"`), `amy-inlets` supports pure-stdlib OAuth 2.1 + PKCE:

- **Discovery & registration**: Discovers RFC 9728 Protected Resource Metadata (`WWW-Authenticate` / `/.well-known/oauth-protected-resource`) and RFC 8414 / OpenID Connect Authorization Server metadata, enforces PKCE `S256`, and registers via RFC 7591 Dynamic Client Registration (or uses a pre-registered `[slack_amy_channel.oauth].client_id` with optional `client_secret_ref` / `client_secret_env` / `client_secret_cmd`).
- **Isolated credential storage & seamless migration**: Tokens are stored in macOS Keychain under service `databeets.inlets` (`keychain_service` configurable) keyed by profile + normalized `mcp_url`, or in a `0o600` JSON file (`~/.local/share/databeets/inlets/mcp-oauth-tokens.json` / `<state_dir>/mcp-oauth-tokens.json`) when `token_store = "file"` or on non-macOS hosts. When using the default `databeets.inlets` service, `load` and `delete` automatically check the legacy `amy-inlets.mcp-oauth` service as a fallback while `save` writes to `databeets.inlets`. Plaintext tokens in `inlets.toml` are rejected.
- **Refresh rotation & 401 retry**: Proactively refreshes expiring tokens, persists rotated `refresh_token` grants back to the store, and performs a single automatic refresh + retry on HTTP `401`.
- **Auth precedence & static fallback**: Static bearer credentials (`token_ref`, `token_env`, `token_cmd`, or an `Authorization` entry in `mcp_headers`) always take precedence over OAuth. When no static auth is configured and `oauth.enabled` is not `false`, `backend = "mcp"` automatically uses Amy's saved OAuth grant.

```sh
# 1. Authenticate interactively via loopback browser callback (or --no-browser for headless copy/paste)
PYTHONPATH=inlets/src python3 -m amy_inlets auth slack-amy-channel login

# 2. Check saved OAuth status / active auth mode (never prints secrets)
PYTHONPATH=inlets/src python3 -m amy_inlets auth slack-amy-channel status

# 3. Verify MCP connectivity and card parsing without mutating Kaban, Slack, or dedup.db
PYTHONPATH=inlets/src python3 -m amy_inlets amy-channel --once --dry-run

# 4. Revoke/delete saved local OAuth credentials for the configured mcp_url
PYTHONPATH=inlets/src python3 -m amy_inlets auth slack-amy-channel logout
```

## Service Templates

- **macOS (`launchd`)**: [examples/launchd/xyz.databeets.amy.inlets.plist](examples/launchd/xyz.databeets.amy.inlets.plist)
- **Linux (`systemd`)**: [examples/systemd/amy-inlets.service](examples/systemd/amy-inlets.service)

## Running Tests

Works with both pure stdlib `unittest` and `pytest`:

```sh
PYTHONPATH=inlets/src python3 -m unittest discover -s inlets/tests -v
```
