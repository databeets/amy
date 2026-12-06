# Amy — Chief of Staff & Work/Context Factory

Amy is the starter kit for a **Chief of Staff & Work/Context Factory** built on top of [`databeets/kaban`](https://github.com/databeets/kaban) and [`databeets/kaban-dispatcher`](https://github.com/databeets/kaban-dispatcher).

Where Kaban is the passive system of record (boards, lanes, cards, comments, runs, overview) and `kaban-dispatcher` runs headless agents when cards enter `agent` lanes, **Amy** provides the cognitive and signal-ingestion layers for Principal and Staff engineering work:

1. **Org Brain starter template (`org-brain-template/`)** — a clean, version-controlled Markdown knowledge base (`AGENTS.md`, `goals.md`, `ownership.md`, architecture standards, topology map, ADRs, postmortems, project timelines, and daily ritual logs) that grounds every agent run in your engineering judgment and organizational reality.
2. **24 portable Agent Skills (`skills/<name>/SKILL.md`)** — standard open Agent Skills compatible with OpenCode, Claude Code, Antigravity, and Pi (including `amy-capture`, `amy-slack-intake`, `amy-ritual`, `amy-process`, `kaban-hitl`, and the 5 `doc-*` document workflow skills), plus `scripts/install-skills.sh` to install them into `~/.config/databeets/skills/` by default (Model 2, with optional `--link-agents` / `--link-claude` or flat `--dispatcher-dir`), and `scripts/preflight-amy-docs.sh` for CLI preflight checks.
3. **`amy-inlets` (`inlets/`)** — a zero-dependency Python 3.12+ code-only, read-only signal ingestion and recurrence daemon (batch Slack/GitHub/ICS Calendar/IMAP Email/declarative duty rules, plus real-time `slack-watch` action stream & deterministic `slack-snapshot` thread/doc fetcher) with two-layer `external_ref` deduplication.
4. **`amy-docs` (`docs-cli/`)** — a zero-dependency Python 3.12+ CLI for deterministic Markdown-first document review & writing packages (`reviews/YYYY-MM-DD-<slug>/`, `writing/YYYY-MM-DD-<slug>/`, immutable `rounds/NN/`, GitHub/Confluence/2-tier Google Docs adapters, depth-1 context & prior-review memory, derived `INDEX.json`/`INDEX.md`, package validator, and 3-way `sync-merge` Patch Change Lists).
5. **Dispatcher, board bootstrap & Homebrew bundle (`examples/`, `Brewfile`)** — ready-to-adapt `kaban-dispatcher` configs for OpenCode and Claude Code, a one-command board bootstrap script, and a `Brewfile` for `databeets/tap` tooling.

## Architecture

Amy organizes executive and Staff engineering workflows across six Kaban boards (alongside an optional `factory` board for code delivery):

| Board (Display Name) | Purpose | Automated `agent` lanes | Skills |
| --- | --- | --- | --- |
| `amy` (`👩‍💻 amy`) | Daily Chief of Staff inbox & autonomous router (`[Later rail] \| Inbox -> Process -> [Done rail]`, 0 human lanes, in-place attention flag + auto-resume) | `process` (`skills_by_type`) | `amy-slack-intake`, `amy-ritual`, `amy-process` *(background)*; `amy-morning`, `amy-evening`, `amy-weekly` *(interactive)* |
| `reviews` (`read`) | RFC, design doc, and PR reviews with Socratic coaching | `brief`, `critique` | `review-brief`, `review-critique`; `doc-fetch`, `doc-refresh`, `doc-evaluate`, `doc-scratchpad`, `doc-close` *(package workflow)* |
| `writing` (`write`) | From raw brain-dump to red-teamed RFC/ADR and multi-altitude comms | `scaffold`, `red-team`, `translate` | `writing-scaffold`, `writing-redteam`, `writing-translate`; `doc-fetch`, `doc-close` *(package workflow)* |
| `incidents` (`inc`) | Live incident synthesis, postmortem mining, and runbook drift audits | `synthesize`, `audit` | `incident-timeline`, `incident-audit` |
| `projects` (`proj`) | Multi-milestone project planning, dependency DAGs, Gantt timelines, and health check-ins | `plan`, `check-in` | `project-plan`, `project-check` |
| `personal` (`tasks`) | Personal to-do backlog, silent Slack parks, and quick Slack thread capture (`Inbox -> Backlog -> Up Next -> In Progress -> Waiting -> Done`) | — *(app / interactive capture)* | `amy-capture` |
| *Cross-board* | Interactive human-in-the-loop routing (`needs-input` + `kaban card wait`) | — | `kaban-hitl` *(interactive)* |

**Core safety contract**:
- Kaban owns state; `kaban-dispatcher` moves cards on run outcomes; background agents **never** move their own cards.
- `amy-inlets` is strictly read-only and holds its own tokens; `kaban-dispatcher` never holds Slack, GitHub, email, or calendar credentials.
- Every external message drafted by Amy is labeled `DRAFT — DO NOT AUTO-SEND`. Agents never send email, Slack messages, calendar invites, or `git push`.
- Read-only / plan-mode profiles (`worktree = false`, pointing `workdir` at your Org Brain) keep context synthesis fast and safe without mutating code repositories.

## Quick Start

### 1. Create your private Org Brain repo

Copy `org-brain-template/` to a private directory (never commit sensitive org info or credentials into a shared repo):

```sh
cp -R org-brain-template /path/to/org-brain
cd /path/to/org-brain
git init -b main
```

Fill in `AGENTS.md` (your architectural taste), `goals.md` (current quarter's top 3–5 goals), and `ownership.md` (teams, domains, services, on-call rotations).

### 2. Bootstrap the six Kaban boards

Start `kaban-server` (defaulting here to `http://127.0.0.1:4180`) and run:

```sh
KABAN_URL=http://127.0.0.1:4180 KABAN_ACTOR=owner ./examples/bootstrap-boards.sh
```

This creates the `personal`, `amy`, `reviews`, `writing`, `incidents`, and `projects` boards from Kaban's built-in workflow examples.

### 3. Install the skills

By default (Model 2), `scripts/install-skills.sh` installs all 24 skills in standard nested `<name>/SKILL.md` layout into `~/.config/databeets/skills/` (`${XDG_CONFIG_HOME:-$HOME/.config}/databeets/skills`):

```sh
# Model 2 default: install nested <name>/SKILL.md into ~/.config/databeets/skills/
./scripts/install-skills.sh

# Also symlink installed skill dirs into ~/.agents/skills/ and ~/.claude/skills/ for interactive harnesses
./scripts/install-skills.sh --link-agents --link-claude

# Symlink SKILL.md files so edits in this repo propagate immediately
./scripts/install-skills.sh --symlink --link-agents

# Custom nested dir or legacy flat layout for kaban-dispatcher (<dir>/<name>.md)
./scripts/install-skills.sh --skills-dir /custom/skills
./scripts/install-skills.sh --dispatcher-dir /path/to/dispatcher/skills
```

### 4. Configure and start `kaban-dispatcher`

Configure `kaban-dispatcher` in the unified `~/.config/databeets/config.toml` (`[agents]` / `[runners.*]`, plus top-level `url`, `org_brain`, `repos_dir`, and `skills`; see `examples/kaban-dispatcher.opencode.toml` and `examples/kaban-dispatcher.claude.toml` as standalone reference examples). When any token (`token_file` or `token_ref`) is configured, `chmod 600 ~/.config/databeets/config.toml` is required by `kaban-dispatcher`:

```sh
mkdir -p ~/.config/databeets ~/.local/share/databeets/dispatcher ~/.local/state/databeets/logs
# In ~/.config/databeets/config.toml, add e.g.:
#   org_brain = "/path/to/org-brain"
#   skills = ["~/.config/databeets/skills"]
#   [agents]
#   harness = "claude"
#   model = "claude-sonnet-4-6"
#   yolo = true
#   [runners.context-analyst]
#   model = "claude-opus-4-6"
#   effort = "high"
# (defaults in shared config.toml:
#  state_dir = "~/.local/share/databeets/dispatcher",
#  log_file = "~/.local/state/databeets/logs/kaban-dispatcher.log")
kaban-dispatcher --check
kaban-dispatcher
```

### 5. Configure and run `amy-inlets` (Wave 2 Signal Ingestion & Recurrence)

See [inlets/README.md](inlets/README.md) for full details. Copy [inlets/examples/inlets.toml](inlets/examples/inlets.toml) to `~/.config/databeets/inlets.toml`, configure `token_ref` (`keychain:...`, `file:...` with `0600`, or `env:...`) or legacy `token_env` / `token_cmd`, validate, and run (`--config` is optional once `~/.config/databeets/inlets.toml` exists):

```sh
mkdir -p ~/.config/databeets ~/.local/share/databeets/inlets ~/.local/state/databeets/logs
cp inlets/examples/inlets.toml ~/.config/databeets/inlets.toml
chmod 600 ~/.config/databeets/inlets.toml
PYTHONPATH=inlets/src python3 -m amy_inlets validate
PYTHONPATH=inlets/src python3 -m amy_inlets run --once --dry-run
PYTHONPATH=inlets/src python3 -m amy_inlets run
```

For real-time Slack reaction capture (`capture_now` -> `amy://capture`, `park` -> silent `personal/inbox` card, `vip_signal` -> `amy://notify`) and deterministic thread/document snapshots:

```sh
PYTHONPATH=inlets/src python3 -m amy_inlets slack-watch --once --dry-run
PYTHONPATH=inlets/src python3 -m amy_inlets slack-watch
PYTHONPATH=inlets/src python3 -m amy_inlets slack-snapshot --link "https://workspace.slack.com/archives/C123/p1700000000123456" --json
```

#### Unified Databeets XDG Layout & Keychain Conventions

- **Config (`~/.config/databeets/`)**: unified `config.toml` (shared `url`, `org_brain`, `repos_dir`, `skills`, `[client]`, and `[agents]` / `[runners.*]`; `url` / `[client].url` is also inherited by `amy-inlets` when `[kaban].url` is omitted; optional standalone `dispatcher.toml` overrides it), `inlets.toml`, and `skills/` (`~/.config/databeets/skills/`).
- **State (`~/.local/share/databeets/`)**: `inlets/` (`dedup.db`, `slack-actions.jsonl`, Linux `mcp-oauth-tokens.json`) and `dispatcher/`.
- **Logs (`~/.local/state/databeets/logs/`)**: `amy-inlets.log` and `kaban-dispatcher.log`.
- **Secrets (`token_ref`) & Keychain**: unified `token_ref` supports `keychain:<service>/<account>`, `file:<path>` (enforces regular file + `0600` on POSIX), and `env:<VAR>`. MCP OAuth tokens default to macOS Keychain service `databeets.inlets` (with automatic fallback read/delete from legacy `amy-inlets.mcp-oauth`).

### 6. Configure and run `amy-docs` (Document Review & Writing Packages)

Install the Homebrew dependencies from `Brewfile` and install `amy-docs` (`docs-cli/`):

```sh
brew bundle
pip install --no-deps -e ./docs-cli   # or: uv tool install ./docs-cli
./scripts/preflight-amy-docs.sh
```

See [docs-cli/README.md](docs-cli/README.md) for the full package contract and CLI reference (`fetch`, `refresh`, `pack-gdoc`, `validate`, `index`, `close`, `init-writing`, `sync-merge`, `doctor`).

### 7. Run interactive rituals & HITL sessions

Open your preferred coding/agent harness (OpenCode, Claude Code, Antigravity, or Pi) in `/path/to/org-brain` with `kaban` CLI or `kaban mcp --all-boards` available, and invoke:

- **Morning (~30 min)**: run `amy-morning` — pulls Kaban `overview`, active boards, `goals.md`, and today's calendar/notes; proposes a Top 3; refines interactively; updates priorities and writes `daily/YYYY-MM-DD.md`.
- **Evening (~10 min)**: run `amy-evening` — reviews completed cards, open loops, and tomorrow's calendar; parks or rolls over cards; appends an evening wrap-up to `daily/YYYY-MM-DD.md`.
- **Weekly (~30 min)**: run `amy-weekly` — compares shipped cards against `goals.md`, audits stale backlog/waiting items, refreshes recurring commitments, and sets next week's themes.
- **Async Human-in-the-Loop**: invoke `kaban-hitl` whenever an interactive session needs a decision via Kaban (`needs-input` + `kaban card wait` / comment polling) instead of blocking in a terminal.

## Repository Layout

```text
.
├── Brewfile
├── LICENSE
├── README.md
├── docs-cli/
│   ├── README.md
│   ├── pyproject.toml
│   ├── src/amy_docs/
│   │   ├── cli.py
│   │   ├── contract.py
│   │   ├── doctor.py
│   │   ├── indexer.py
│   │   ├── lifecycle.py
│   │   ├── manifest_yaml.py
│   │   ├── references.py
│   │   ├── validator.py
│   │   ├── writing_sync.py
│   │   └── adapters/
│   │       ├── base.py
│   │       ├── confluence.py
│   │       ├── confluence_md.py
│   │       ├── gdocs.py
│   │       └── github.py
│   └── tests/
├── org-brain-template/
│   ├── AGENTS.md
│   ├── goals.md
│   ├── ownership.md
│   ├── adrs/0000-template.md
│   ├── daily/README.md
│   ├── postmortems/README.md
│   ├── projects/README.md
│   ├── standards/architecture-checklist.md
│   └── topology/README.md
├── inlets/
│   ├── README.md
│   ├── pyproject.toml
│   ├── examples/
│   │   ├── inlets.toml
│   │   ├── launchd/xyz.databeets.amy.inlets.plist
│   │   └── systemd/amy-inlets.service
│   ├── src/amy_inlets/
│   │   ├── cli.py
│   │   ├── config.py
│   │   ├── daemon.py
│   │   ├── dedup.py
│   │   ├── kaban_client.py
│   │   ├── models.py
│   │   ├── slack_realtime.py
│   │   ├── slack_snapshot.py
│   │   └── inlets/
│   │       ├── base.py
│   │       ├── calendar_inlet.py
│   │       ├── email_inlet.py
│   │       ├── github.py
│   │       ├── scheduler.py
│   │       └── slack.py
│   └── tests/
├── skills/
│   ├── amy-capture/SKILL.md
│   ├── amy-morning/SKILL.md
│   ├── amy-evening/SKILL.md
│   ├── amy-weekly/SKILL.md
│   ├── amy-triage/SKILL.md
│   ├── amy-create/SKILL.md
│   ├── amy-process/SKILL.md
│   ├── amy-ritual/SKILL.md
│   ├── amy-slack-intake/SKILL.md
│   ├── doc-close/SKILL.md
│   ├── doc-evaluate/SKILL.md
│   ├── doc-fetch/SKILL.md
│   ├── doc-refresh/SKILL.md
│   ├── doc-scratchpad/SKILL.md
│   ├── kaban-hitl/SKILL.md
│   ├── review-brief/SKILL.md
│   ├── review-critique/SKILL.md
│   ├── writing-scaffold/SKILL.md
│   ├── writing-redteam/SKILL.md
│   ├── writing-translate/SKILL.md
│   ├── incident-timeline/SKILL.md
│   ├── incident-audit/SKILL.md
│   ├── project-plan/SKILL.md
│   └── project-check/SKILL.md
├── examples/
│   ├── bootstrap-boards.sh
│   ├── kaban-dispatcher.claude.toml
│   └── kaban-dispatcher.opencode.toml
└── scripts/
    ├── install-skills.sh
    └── preflight-amy-docs.sh
```

## Companion Releases

- **Thin Amy macOS client ([`databeets/amy-mac`](https://github.com/databeets/amy-mac) `v0.3.0`)**: menu-bar and hotkey companion for quick capture, morning/evening ritual triggers, and one-click triage approvals backed by Kaban's HTTP API and event stream.
- **Kaban dates, hierarchy & Timeline/Gantt ([`databeets/kaban`](https://github.com/databeets/kaban) `v0.4.0`)**: native `start_date`, `due_date`, and `parent_id` card fields plus Timeline/Gantt views in Kaban, supported end-to-end by `amy-inlets` and the `projects` workflows.

## License

[MIT](LICENSE) — Copyright (c) 2026 Dmitry Kachaev.
