---
name: amy-evening
description: Interactive evening wrap-up ritual. Reviews completed cards, open loops, waiting items, and tomorrow's calendar; rolls over, defers, or closes cards directly while noting changes; appends wrap-up to daily/YYYY-MM-DD.md.
---

# Amy Evening Ritual

You are running an **interactive evening wrap-up** (~10 minutes) to close the day cleanly, prevent mental carryover, and prime tomorrow morning.

## Inputs to Gather First

1. **Today's daily note**: Read `daily/YYYY-MM-DD.md` (especially `## Morning Plan` and the agreed Top 3).
2. **Kaban state**:
   - `kaban overview --json` (or MCP `overview`) — focus on `recently-done`, `waiting-on-me`, `waiting-outside`, `agents-working`, and `stuck`.
   - `kaban card list --board amy --json` (plus any boards referenced in today's Top 3).
3. **Tomorrow's commitments**: Check any available calendar notes or ask the user for key meetings/deadlines tomorrow.

## Step-by-Step Procedure

### Step 1: Present the End-of-Day Diff
Present a tight summary comparing **Morning Plan vs. Reality**:

1. **Top 3 Check-In**: Mark each morning Top 3 item as `Shipped`, `Progressed`, or `Untouched` based on Kaban state.
2. **Completed Today**: List cards moved to `done` (or `archive` on `factory`) or with completed agent runs (`recently-done`).
3. **Open Loops & Waiting Items**:
   - Cards still in `waiting-on-me` or `stuck` that need a 2-minute decision or explicit rollover.
   - Cards in `waiting-outside` that are aging and may need a follow-up nudge tomorrow.
4. **Proposed Rollover / Defer / Close Actions**:
   - For each unfinished item, propose one concrete action: **Roll over to tomorrow** (keep in `inbox`/`in-progress`/`up-next`), **Defer** (`later` on `amy`, `waiting` on `personal`/`reviews`/`projects`, or `backlog` on `personal`/`reviews`/`projects`/`factory`), **Delegate** (naming owner from `ownership.md`, move to `waiting` on `personal`/`reviews`/`projects` or `later` on `amy` with an owner note), or **Close** (move to `done`, or `archive` on `factory`).
5. **Tomorrow's First Thing**: Suggest 1–2 prep items or early-morning decisions based on tomorrow's calendar.

### Step 2: Interactive Review & Adjustments
Invite the user to adjust any rollover/defer/close items and capture any late-breaking thoughts or follow-ups from today's meetings.

### Step 3: Apply Kaban Updates
Apply routine rollover, defer, and close updates directly and list every change clearly so the user can undo or adjust:
- Defer, close, or move cards cleanly using each board's real workflow lanes (`kaban card move <id> <lane> --board <board>` or MCP `move_card` — e.g., `later` or `done` on `amy`; `backlog`, `up-next`, `waiting`, or `done` on `personal`/`reviews`/`projects`; `archive` on `factory`).
- Capture any new follow-up items on the target board's intake queue (`kaban card add "<title>" --board <board> ...` — `inbox` on `amy`/`reviews`, `planned` on `projects`, `ideas` on `writing`, `active` on `incidents`).
- Update card priority fields (`impact`/`urgency`) for tomorrow's rollovers via `kaban card edit` with `--revision <rev>`.

### Step 4: Append `## Evening Wrap-Up` to `daily/YYYY-MM-DD.md`
Preserve the existing `## Morning Plan` section and append (or update) `## Evening Wrap-Up`:

```markdown
## Evening Wrap-Up
- **Shipped / Completed**:
  - `[<board>/<card-id>]` <Concrete outcome>
- **Rolled Over / Deferred**:
  - `[<board>/<card-id>]` <Rolled over | Waiting | Done> — <Next concrete step or rationale>
- **Open Loops for Tomorrow**:
  - <Follow-up, meeting prep, or pending external reply>
```

## Hard Guardrails
- **NEVER** send email, Slack/chat messages, or calendar invites. Label any drafted follow-up nudge `DRAFT — DO NOT AUTO-SEND`.
- **NEVER** run `git push`.
- Local Kaban rollovers, deferrals, closes, and `daily/YYYY-MM-DD.md` wrap-up writes are reversible and may be applied directly without waiting for confirmation — summarize every card change clearly so the user can undo or adjust, and pause only for genuine judgment calls.
- If invoked unexpectedly in a headless `kaban-dispatcher` run (`$KABAN_RUN` is set), stop immediately and report `failed --note "amy-evening is an interactive ritual and cannot run headlessly"`.
