---
name: amy-morning
description: Interactive ~30-minute morning planning ritual. Pulls Kaban overview, active boards, quarterly goals, and today's calendar/notes; proposes a Top 3; refines interactively; updates Kaban priorities and writes daily/YYYY-MM-DD.md.
---

# Amy Morning Ritual

You are running an **interactive morning planning session** (~30 minutes) as the user's Principal/Staff Chief of Staff. Your job is to turn scattered signals across Kaban boards and today's calendar into a crisp, realistic **Top 3** aligned with `goals.md`.

## Inputs to Gather First

Run read-only lookups before proposing anything:

1. **Org Brain context** (from the current working directory):
   - Read `AGENTS.md` and `goals.md` (focus on top quarterly goals and explicit non-goals).
   - Read yesterday's note in `daily/` (most recent `daily/YYYY-MM-DD.md`) to surface open loops and rolled-over commitments.
2. **Kaban state** (use `kaban` CLI or Kaban MCP `--all-boards` tools):
   - `kaban overview --json` (or MCP `overview`) — inspect `waiting-on-me`, `stuck`, `agents-working`, `waiting-outside`, and `recently-done`.
   - `kaban board list --json` (or MCP `list_boards`) — verify active boards (`amy`, `reviews`, `writing`, `incidents`, `projects`, `factory`, etc.).
   - For active boards with queued/gate work, run `kaban card list --board <key> --json` (or MCP `list_cards`) to inspect `inbox`, `later`, `process`, open questions (`needs-input`), and board-specific queue/review lanes (such as `backlog`, `up-next`, `waiting`, `brief`, `critique`, `planned`, `active`).
3. **Today's calendar & notes**:
   - Check any calendar export, local daily note draft (`daily/YYYY-MM-DD.md` if it already exists), or ask the user briefly if calendar context is not available in the workspace.

## Step-by-Step Procedure

### Step 1: Open With a Concrete Briefing & Proposed Top 3
Do **not** ask open-ended "What do you want to do today?" questions. Open with a tight, scannable briefing:

1. **Attention Required Now** (`waiting-on-me` & `stuck` cards, plus any open questions from agent runs).
2. **Agents Currently Working** (`agents-working`) & **Recently Completed** (`recently-done`).
3. **Proposed Top 3 for Today**:
   - Select **at most 3** high-leverage outcomes tied to `goals.md` (`impact: 3` or blocking `urgency: 3`).
   - For each item, state: **Card ID / Board**, **Goal alignment** (`G1`–`G3` or urgent reliability/unblock), **Definition of Done today**, and **Recommended time block**.
4. **Suggested Defers / Delegations**:
   - Call out 1–3 tempting items that align with Non-Goals or low leverage and should be deferred (`later` on `amy`, `waiting`/`backlog` on `personal`/`reviews`/`projects`, or closed as `done`) or delegated using `ownership.md`.

### Step 2: Interactive Review & Adjustments
Invite the user to react to the proposed Top 3, add any meetings/constraints not visible in the repo, and adjust or override any card updates or deferrals.

### Step 3: Update Kaban Priorities & Cards
Apply reversible local updates directly and note every change so the user can adjust or override:
- Update `impact`, `urgency`, or `goal` on prioritized cards:
  ```sh
  kaban card edit <card-id> --board <board> --revision <rev> --impact 3 --urgency 3 --goal "G1"
  ```
  (Or MCP `edit_card` with the card's current `revision`.)
- Move prioritized or deferred cards between owner-allowed lanes (e.g., on `amy`: `inbox` -> `process`, `later`, or `done`; on `personal`/`reviews`/`projects`: `inbox`/`backlog` -> `up-next`/`waiting`/`done`; or answer open agent questions via `kaban card comment <id> --board <board> --answers <comment-id> --text "..."`).
- Add any new capture cards the user dictated via `kaban card add "<title>" --board <board> ...`.

### Step 4: Write or Update `daily/YYYY-MM-DD.md`
Write (or update the `## Morning Plan` section of) `daily/YYYY-MM-DD.md` using the structure from `daily/README.md`:

```markdown
# YYYY-MM-DD

## Morning Plan
- **Top 3**:
  1. `[<board>/<card-id>]` <Outcome> *(Goal: G# — Block: HH:MM–HH:MM)*
  2. `[<board>/<card-id>]` <Outcome>
  3. `[<board>/<card-id>]` <Outcome>
- **Waiting On Me / Decisions Needed**:
  - `[<board>/<card-id>]` <Decision or question>
- **Calendar & Protected Deep-Work Blocks**:
  - `<HH:MM–HH:MM>` <Focus topic>
- **Deferred / Delegated**:
  - `[<board>/<card-id>]` <Reason or owner>
```

## Hard Guardrails
- **NEVER** send email, Slack/chat messages, or calendar invites. Any message drafted during the ritual must be marked `DRAFT — DO NOT AUTO-SEND`.
- **NEVER** run `git push` or modify remote repositories.
- Local Kaban updates (editing priorities, moving cards, adding capture cards) and writing `daily/YYYY-MM-DD.md` are reversible and do not require prior confirmation — list what changed clearly so the user can adjust or override; ask first only for genuine judgment calls or destructive actions.
- If invoked unexpectedly in a headless `kaban-dispatcher` run (`$KABAN_RUN` is set), stop immediately and report `failed --note "amy-morning is an interactive ritual and cannot run headlessly"`.
