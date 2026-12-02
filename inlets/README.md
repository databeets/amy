# `amy-inlets` — Read-Only Signal Ingestion & Recurrence Daemon

`amy-inlets` is the Wave 2 signal ingestion layer for **Amy + Kaban**. It polls external work signals strictly read-only, evaluates declarative recurrence schedules, deduplicates deterministically by `external_ref`, and submits normalized cards to Kaban via HTTP.

## Key Design Principles

1. **Zero external runtime dependencies**: Pure Python 3.12+ standard library (`urllib.request`, `http.client`, `sqlite3`, `tomllib`, `imaplib`, `email`, `zoneinfo`). Runs on macOS, Linux, or restricted hosts with zero `pip` friction. Optional `.yaml` config loading is supported when `PyYAML` is installed, with `.toml` as the primary zero-dep format.
2. **Code-only, zero-AI ingestion**: No LLM calls in inlets. Deterministic normalization, glob matching, and routing keep ingestion fast, cheap, and predictable.
3. **Strictly read-only & credential-isolated**:
   - Inlets hold their own read-only credentials (`token_env` / `token_cmd`); `kaban-dispatcher` never holds inlet tokens.
   - Plaintext tokens/passwords in config files are rejected at load time.
   - Slack client enforces an explicit read-only method allowlist (`chat.postMessage` is structurally forbidden).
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
| `scheduler` | Declarative TOML rules (`daily`, `weekly`, `monthly`, `interval_minutes`) | `amy` (`inbox`), `incidents` (`active`) (configurable) | `recur:<rule_id>:<YYYY-MM-DD\|YYYY-Www\|YYYY-MM>` |
| `slack` | Read-only Web API (`stars.list`, DMs, mentions, opt-in channels) + Socket Mode normalizer | `amy` (`inbox`), `reviews` (`inbox`), `incidents` (`active`) | `slack:<channel_id>:<ts>` |
| `github` | REST API (or `gh api`) for review requests + schema/interface file radar | `reviews` (`inbox`, `type = "duty:pr-review"`) | `gh-pr:<owner>/<repo>#<number>` *(or `:<head_sha>` with `dedup_per_sha = true`)* |
| `calendar` | Read-only ICS URLs or local `.ics` files (RFC 5545 parser) | `amy` (`triage`, with `due_date`) | `cal:<uid>:<YYYY-MM-DD>` |
| `email` | Read-only IMAP (`readonly=True`, `BODY.PEEK[]`) | `amy` (`triage`) | `mail:<normalized-message-id>` |

## Quick Start

Run directly from source without installing anything (`Python 3.12+`):

```sh
# 1. Copy and customize the example config
mkdir -p /path/to/amy-inlets
cp inlets/examples/inlets.toml /path/to/amy-inlets/inlets.toml
chmod 600 /path/to/amy-inlets/inlets.toml

# 2. Validate configuration
PYTHONPATH=inlets/src python3 -m amy_inlets validate --config /path/to/amy-inlets/inlets.toml

# 3. Dry-run a single sweep across enabled inlets
PYTHONPATH=inlets/src python3 -m amy_inlets run \
  --config /path/to/amy-inlets/inlets.toml \
  --once \
  --dry-run

# 4. Run continuously as a daemon (Ctrl-C or SIGTERM stops cleanly)
PYTHONPATH=inlets/src python3 -m amy_inlets run --config /path/to/amy-inlets/inlets.toml
```

Or install as an editable CLI tool (`uv tool install --editable ./inlets` or `pip install --no-deps -e ./inlets`) to invoke `amy-inlets` directly.

## CLI Reference

- `amy-inlets validate --config <path>`: Parse and validate configuration and return exit code `0` (valid) or `2` (invalid).
- `amy-inlets run --config <path> [--once] [--dry-run] [--inlet <name>]`:
  - `--once`: Execute one sweep over enabled (or `--inlet`-filtered) inlets and exit (`0` on success, `1` if any inlet failed).
  - `--dry-run`: Poll read-only and log exact cards that would be created without mutating Kaban or writing `dedup.db`.
  - `--inlet <name>`: Restrict execution to one or more inlets (`scheduler`, `slack`, `github`, `calendar`, `email`).
- `amy-inlets status --config <path> [--json]`: Inspect `dedup.db` card counts by board/inlet and the latest run status per inlet.

## Service Templates

- **macOS (`launchd`)**: [examples/launchd/xyz.databeets.amy.inlets.plist](examples/launchd/xyz.databeets.amy.inlets.plist)
- **Linux (`systemd`)**: [examples/systemd/amy-inlets.service](examples/systemd/amy-inlets.service)

## Running Tests

Works with both pure stdlib `unittest` and `pytest`:

```sh
PYTHONPATH=inlets/src python3 -m unittest discover -s inlets/tests -v
```
