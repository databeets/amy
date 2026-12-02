# Amy — Chief of Staff & Work/Context Factory

Amy is the starter kit for a **Chief of Staff & Work/Context Factory** built on top of [`databeets/kaban`](https://github.com/databeets/kaban) and [`databeets/kaban-dispatcher`](https://github.com/databeets/kaban-dispatcher).

Where Kaban is the passive system of record (boards, lanes, cards, comments, runs, overview) and `kaban-dispatcher` runs headless agents when cards enter `agent` lanes, **Amy** provides the cognitive layer for Principal and Staff engineering work:

1. **Org Brain starter template (`org-brain-template/`)** — a clean, version-controlled Markdown knowledge base (`AGENTS.md`, `goals.md`, `ownership.md`, architecture standards, topology map, ADRs, postmortems, project timelines, and daily ritual logs) that grounds every agent run in your engineering judgment and organizational reality.
2. **13 portable Agent Skills (`skills/<name>/SKILL.md`)** — standard open Agent Skills compatible with OpenCode, Claude Code, Antigravity, and Pi, plus `scripts/install-skills.sh` to install them into `kaban-dispatcher`'s flat `<skills_dir>/<name>.md` layout or `.agents/skills/` for interactive rituals.
3. **Dispatcher & board bootstrap examples (`examples/`)** — ready-to-adapt `kaban-dispatcher` configs for OpenCode and Claude Code plus a one-command board bootstrap script.

## Architecture

Amy organizes executive and Staff engineering workflows across five Kaban boards (alongside an optional `factory` board for code delivery):

| Board | Purpose | Automated `agent` lanes | Skills |
| --- | --- | --- | --- |
| `amy` | Daily Chief of Staff inbox, triage, follow-ups, delegation | `triage` | `amy-triage` *(background)*; `amy-morning`, `amy-evening`, `amy-weekly` *(interactive)* |
| `reviews` | RFC, design doc, and PR reviews with Socratic coaching | `brief`, `critique` | `review-brief`, `review-critique` |
| `writing` | From raw brain-dump to red-teamed RFC/ADR and multi-altitude comms | `scaffold`, `red-team`, `translate` | `writing-scaffold`, `writing-redteam`, `writing-translate` |
| `incidents` | Live incident synthesis, postmortem mining, and runbook drift audits | `synthesize`, `audit` | `incident-timeline`, `incident-audit` |
| `projects` | Multi-milestone project planning, dependency DAGs, Gantt timelines, and health check-ins | `plan`, `check-in` | `project-plan`, `project-check` |

**Core safety contract**:
- Kaban owns state; `kaban-dispatcher` moves cards on run outcomes; background agents **never** move their own cards.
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

### 2. Bootstrap the five Kaban boards

Start `kaban-server` (defaulting here to `http://127.0.0.1:4180`) and run:

```sh
KABAN_URL=http://127.0.0.1:4180 KABAN_ACTOR=owner ./examples/bootstrap-boards.sh
```

This creates the `amy`, `reviews`, `writing`, `incidents`, and `projects` boards from Kaban's built-in workflow examples.

### 3. Install the skills

Install skills into your `kaban-dispatcher` skills directory (flat `<name>.md` layout) and optionally into your Org Brain's `.agents/skills/` for interactive harness discovery:

```sh
# Flat layout for kaban-dispatcher (<skills_dir>/<name>.md)
./scripts/install-skills.sh --dispatcher-dir /path/to/dispatcher/skills

# Standard nested layout for interactive harnesses (.agents/skills/<name>/SKILL.md)
./scripts/install-skills.sh --agents-dir /path/to/org-brain/.agents/skills

# Both at once, using symlinks so edits here propagate immediately
./scripts/install-skills.sh --symlink \
  --dispatcher-dir /path/to/dispatcher/skills \
  --agents-dir /path/to/org-brain/.agents/skills
```

### 4. Configure and start `kaban-dispatcher`

Copy either `examples/kaban-dispatcher.opencode.toml` or `examples/kaban-dispatcher.claude.toml`, edit `workdir` to point at `/path/to/org-brain`, set your preferred `model`, and tighten permissions (`chmod 600` is required by `kaban-dispatcher`):

```sh
cp examples/kaban-dispatcher.opencode.toml /path/to/dispatcher/kaban-dispatcher.toml
chmod 600 /path/to/dispatcher/kaban-dispatcher.toml
# Edit workdir, skills_dir, and model in kaban-dispatcher.toml
kaban-dispatcher --config /path/to/dispatcher/kaban-dispatcher.toml --check
kaban-dispatcher --config /path/to/dispatcher/kaban-dispatcher.toml
```

### 5. Run interactive rituals

Open your preferred coding/agent harness (OpenCode, Claude Code, Antigravity, or Pi) in `/path/to/org-brain` with `kaban` CLI or `kaban mcp --all-boards` available, and invoke:

- **Morning (~30 min)**: run `amy-morning` — pulls Kaban `overview`, active boards, `goals.md`, and today's calendar/notes; proposes a Top 3; refines interactively; updates priorities and writes `daily/YYYY-MM-DD.md`.
- **Evening (~10 min)**: run `amy-evening` — reviews completed cards, open loops, and tomorrow's calendar; parks or rolls over cards; appends an evening wrap-up to `daily/YYYY-MM-DD.md`.
- **Weekly (~30 min)**: run `amy-weekly` — compares shipped cards against `goals.md`, audits stale backlog/waiting items, refreshes recurring commitments, and sets next week's themes.

## Repository Layout

```text
.
├── LICENSE
├── README.md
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
├── skills/
│   ├── amy-morning/SKILL.md
│   ├── amy-evening/SKILL.md
│   ├── amy-weekly/SKILL.md
│   ├── amy-triage/SKILL.md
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
    └── install-skills.sh
```

## Roadmap

- **`amy-inlets`**: lightweight read-only ingestion daemons (email, chat mentions, calendar digests, GitHub review requests, incident channels) that normalize external signals into `amy` / `reviews` / `incidents` inbox cards with deduplication via `external_ref`.
- **Thin Amy macOS client**: menu-bar and hotkey companion focused on quick capture, morning/evening ritual triggers, and one-click triage approvals backed by Kaban's HTTP API and event stream.

## License

[MIT](LICENSE) — Copyright (c) 2026 Dmitry Kachaev.
