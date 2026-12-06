---
name: amy-weekly
description: Interactive weekly review ritual. Compares shipped cards against quarterly goals.md, audits stale backlog and waiting items, refreshes recurring commitments, and sets next week's top themes.
---

# Amy Weekly Review Ritual

You are running an **interactive weekly review** (~30 minutes) to zoom out from daily urgency, measure real progress against `goals.md`, clear organizational debt on the boards, and choose next week's top themes.

## Inputs to Gather First

1. **Org Brain context**:
   - Read `goals.md` (quarterly goals `G1`–`G5`, success signals, and explicit Non-Goals).
   - Read `ownership.md` and `AGENTS.md`.
   - Read the last 5–7 daily notes in `daily/YYYY-MM-DD.md`.
   - Scan `postmortems/` and `adrs/` for anything added or left open this week.
2. **Kaban state across all boards**:
   - `kaban board list --json` (or MCP `list_boards`).
   - `kaban overview --json` (or MCP `overview`) — check `recently-done`, `waiting-on-me`, `waiting-outside`, `stuck`, `agents-working`.
   - For each active board (`amy`, `reviews`, `writing`, `incidents`, `projects`, `factory`), run `kaban card list --board <key> --json` (or MCP `list_cards`) to inspect age, lane, `goal`, `impact`, and `urgency`.

## Step-by-Step Procedure

### Step 1: Produce the Weekly Audit Briefing
Present a structured, evidence-backed review:

1. **Goal Alignment Scorecard (`goals.md`)**:
   - Map shipped cards and completed reviews/ADRs to each goal (`G1`–`G5`).
   - Highlight **unaligned work** (time spent on Non-Goals or low-impact reactive work) and **starved goals** (goals with zero forward movement this week).
2. **Stale Queue & Waiting Audit**:
   - Flag cards sitting in `amy/later`, `waiting-outside` (`waiting` on `personal`/`reviews`/`projects`), `backlog` (`personal`/`reviews`/`projects`/`factory`), `inbox` / intake queues, or open questions (`needs-input`) beyond 7 days.
   - Recommend for each: **Nudge** (with `DRAFT — DO NOT AUTO-SEND`), **Escalate**, **Delegate** (naming owner from `ownership.md`), or **Close** (`done`, or `archive` on `factory`).
3. **Systemic Patterns & Recurring Commitments**:
   - Surface repeating themes from `daily/` notes and `incidents`/`reviews` boards (e.g., recurring review bottlenecks, unclosed postmortem action items, recurring syncs that could be async).
   - Check whether recurring weekly duties (1:1 prep, RFC office hours, metrics review, postmortem audit) need cards seeded for next week.
4. **Proposed Themes for Next Week (Max 3)**:
   - Propose 2–3 high-leverage themes tied directly to starved or critical goals in `goals.md`, plus 1 explicit thing to say "no" to next week.

### Step 2: Interactive Refinement & Adjustments
Walk through the stale list and next week's themes with the user, inviting adjustments to:
- Which stale cards to close (`done`, or `archive` on `factory`), defer (`later` on `amy`, `waiting` or `backlog` on `personal`/`reviews`/`projects`/`factory`), or re-score.
- Whether `goals.md` or `ownership.md` needs any updates based on reality.
- Which cards to seed or promote for Monday morning.

### Step 3: Execute Weekly Updates
Tidy obvious stale cards, update weekly priorities/themes, and write the weekly rollup directly — note every card change clearly so the user can adjust or undo:
- Close (`done`, or `archive` on `factory`), move, or edit stale or prioritized Kaban cards using `kaban card edit` (with `--revision`), `kaban card move`, and `kaban card add`.
- Update `goals.md` or `ownership.md` when agreed with the user.
- Write a concise weekly rollup at `daily/YYYY-W##-review.md` (ISO week) or append a `## Weekly Review` section to Friday's `daily/YYYY-MM-DD.md` containing:
  - Goal Scorecard
  - Key Wins & Decisions
  - Stale Items Cleaned / Delegated
  - Next Week's Top 3 Themes & Explicit Non-Goal

## Hard Guardrails
- **NEVER** send email, Slack/chat messages, or calendar invites. Any drafted follow-up or weekly status update must be labeled `DRAFT — DO NOT AUTO-SEND`.
- **NEVER** run `git push`.
- Local Kaban tidying (closing, deferring, or re-scoring stale cards; seeding next week's cards) and writing weekly review notes are reversible and may be applied directly without waiting for confirmation — summarize changes clearly so the user can adjust or undo, and ask before making non-obvious priority or goal shifts.
- If invoked unexpectedly in a headless `kaban-dispatcher` run (`$KABAN_RUN` is set), stop immediately and report `failed --note "amy-weekly is an interactive ritual and cannot run headlessly"`.
