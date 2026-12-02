---
name: amy-evening
description: Interactive evening wrap-up ritual. Reviews completed cards, open loops, waiting items, and tomorrow's calendar; parks or rolls over cards with user approval; appends wrap-up to daily/YYYY-MM-DD.md.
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
2. **Completed Today**: List cards moved to done/archive or with completed agent runs (`recently-done`).
3. **Open Loops & Waiting Items**:
   - Cards still in `waiting-on-me` or `stuck` that need a 2-minute decision or explicit rollover.
   - Cards in `waiting-outside` that are aging and may need a follow-up nudge tomorrow.
4. **Proposed Rollover / Park Actions**:
   - For each unfinished item, propose one concrete action: **Roll over to tomorrow**, **Park / Backlog**, **Delegate** (naming owner from `ownership.md`), or **Close / Archive**.
5. **Tomorrow's First Thing**: Suggest 1–2 prep items or early-morning decisions based on tomorrow's calendar.

### Step 2: Interactive Confirmation
Ask the user to confirm or adjust the rollover/park list and capture any late-breaking thoughts or follow-ups from today's meetings.

### Step 3: Execute Approved Kaban Updates
Only after user confirmation:
- Park, archive, or move cards as approved (`kaban card move <id> <lane> --board <board>` or MCP `move_card`).
- Capture any new follow-up items as inbox cards (`kaban card add "<title>" --board <board> ...`).
- Update card priority fields (`impact`/`urgency`) for tomorrow's rollovers via `kaban card edit` with `--revision <rev>`.

### Step 4: Append `## Evening Wrap-Up` to `daily/YYYY-MM-DD.md`
Preserve the existing `## Morning Plan` section and append (or update) `## Evening Wrap-Up`:

```markdown
## Evening Wrap-Up
- **Shipped / Completed**:
  - `[<board>/<card-id>]` <Concrete outcome>
- **Rolled Over / Parked**:
  - `[<board>/<card-id>]` <Rolled over | Parked> — <Next concrete step or rationale>
- **Open Loops for Tomorrow**:
  - <Follow-up, meeting prep, or pending external reply>
```

## Hard Guardrails
- **NEVER** send email, Slack/chat messages, or calendar invites. Label any drafted follow-up nudge `DRAFT — DO NOT AUTO-SEND`.
- **NEVER** run `git push`.
- **NEVER** mutate Kaban cards without user confirmation.
- If invoked unexpectedly in a headless `kaban-dispatcher` run (`$KABAN_RUN` is set), stop immediately and report `failed --note "amy-evening is an interactive ritual and cannot run headlessly"`.
