---
name: kaban-hitl
description: Redirect interactive human-in-the-loop (HITL) decisions and blockers to Kaban so the user can respond asynchronously from Kaban.app, the Web UI, or /overview without keeping a terminal prompt stuck. Covers both existing Kaban cards and ad hoc interactive sessions.
---

# Kaban Human-in-the-Loop (`kaban-hitl`)

Use this skill during **interactive agent sessions** (Claude Code, Antigravity, OpenCode, Pi) whenever you hit an architectural choice, ambiguous requirement, approval gate, or blocking question and the user wants HITL routed through **Kaban** (triggering `/overview`, `Kaban.app` Dock badge, and notifications) instead of waiting on stdin in a terminal.

> **Interactive vs. Headless Guardrail**: If `$KABAN_RUN` is set, you are inside a headless `kaban-dispatcher` run — **do NOT** use `kaban card move` or `kaban card wait`. Post your question with `kaban card comment ... --question`, run `kaban run report "$KABAN_CARD" "$KABAN_RUN" needs-input --question <comment-id> --note "..."`, and exit so `kaban-dispatcher` moves the card.

## When to Trigger

- The user explicitly asks for async HITL via Kaban, or is away from the terminal.
- You need a high-leverage decision (one-way door, scope trade-off, production risk, ambiguous spec) with clear structured options rather than guessing.

## Question Formatting Standard

Every HITL question posted to Kaban must be concise, self-contained, and scannable on mobile or in `Kaban.app`:

```markdown
### Decision Needed: <Short 1-line summary>

**Context**: <2–3 sentences explaining what is blocked and why it matters now.>

**Options**:
1. **Option A (Recommended)** — <Concrete action, pros, and trade-offs>
2. **Option B** — <Alternative action and trade-offs>
3. **Option C** — <Defer / conservative fallback, if applicable>

**Default if urgent**: <What happens if Option A is chosen; never execute irreversible changes without explicit approval.>
```

---

## Mode 1: Working on an Existing Card (`$KABAN_CARD` / Known Card)

1. **Inspect current card state** (capture `lane`, `previous_lane`, `revision`, and open questions):
   ```sh
   kaban card show "$KABAN_CARD" --board "$KABAN_BOARD" --json
   ```
   *(Or MCP `show_card` + `allowed_moves`.)*

2. **Post the structured question comment** (`kind: "question"`, capturing the returned comment ID `cN`):
   ```sh
   kaban card comment "$KABAN_CARD" --board "$KABAN_BOARD" --question --text-file - --json <<'EOF'
   ### Decision Needed: <Short summary>
   ...
   EOF
   ```
   *(Or MCP `ask_question`.)*

3. **Move the card to `needs-input` (if allowed by the workflow)**:
   Remember the card's current lane as `<resume_lane>` before moving:
   ```sh
   kaban card move "$KABAN_CARD" needs-input --board "$KABAN_BOARD" --json
   ```
   *(Or check MCP `allowed_moves` first and call `move_card`.)*
   - If `needs-input` is allowed, moving the card there places it in a `gate` lane so `/overview` (`waiting-on-me`), `Kaban.app` Dock badge, and notifications fire immediately.
   - If the board's workflow restricts `needs-input` (HTTP `403`/`409`), check `allowed_moves` for an owner-reachable `gate` lane or keep the card in its current lane with the open question attached (step 4 handles polling either way).

4. **Wait cleanly for the human reply / move back**:
   - **If moved to `needs-input`** and expecting the user to answer and send the card back to `<resume_lane>` (via `@previous` or explicit move):
     ```sh
     kaban card wait "$KABAN_CARD" "$RESUME_LANE" --board "$KABAN_BOARD" --timeout 600 --json
     ```
     - Exit code `0`: the card arrived in `<resume_lane>` — proceed to step 5.
     - Exit code `7` (timeout): re-check `kaban card show "$KABAN_CARD" --board "$KABAN_BOARD" --json` and `kaban card comments "$KABAN_CARD" --board "$KABAN_BOARD" --json` to see whether the user answered the question without moving the card, moved it to a different lane (such as `done` or `approve`), or still needs more time (if still waiting, loop `kaban card wait` cleanly or inform the user).
   - **If the card could not be moved to `needs-input`** (or if you are using MCP without a shell): poll `kaban card comments` / `list_comments` and `show_card` at modest intervals (e.g., every 10–15 seconds) until the question ID `cN` no longer appears in `open_questions` or the card's lane changes.

5. **Read the answer and resume work**:
   ```sh
   kaban card comments "$KABAN_CARD" --board "$KABAN_BOARD" --json
   ```
   Locate the `kind: "answer"` comment referencing `answers: "<cN>"` (or the latest owner reply), summarize the user's decision in one line, and continue execution.

---

## Mode 2: Ad Hoc Interactive Session (No Existing Card)

When you are in an interactive session without a Kaban card yet:

1. **Create a concise card on the `amy` board** (via `kaban mcp` `create_card` or `kaban card add`):
   ```sh
   kaban card add "HITL: <Concise decision title>" \
     --board amy \
     --type note \
     --impact 2 \
     --urgency 3 \
     --body-file - --json <<'EOF'
   Session context: <repo / branch / task>

   ### Decision Needed
   <Concise background and structured options 1, 2, 3>
   EOF
   ```
   Capture the created card ID (`<card_id>`) and its starting lane (`<start_lane>`, e.g., `inbox`).

2. **Add the structured question comment** (`--question`) so Kaban tracks it in `open_questions` and highlights `Question` in `/overview` and `Kaban.app`:
   ```sh
   kaban card comment "$CARD_ID" --board amy --question --text-file - --json <<'EOF'
   <Exact question + numbered options>
   EOF
   ```

3. **Move the card to `needs-input`** (so `/overview`, `Kaban.app` Dock badge, and notifications fire immediately):
   ```sh
   kaban card move "$CARD_ID" needs-input --board amy --json
   ```
   - Note: If the `amy` board uses a strict workflow where `inbox -> needs-input` is restricted to `dispatcher` (refused with `403`/`409`), check `allowed_moves`; move to an allowed gate lane if available (e.g., `triage` -> `decide` when configured) or keep the card on `amy` with the open `--question` comment and proceed to wait/poll.

4. **Block cleanly until the user replies or moves it back**:
   - Wait for the card to move back out of `needs-input` to `<start_lane>` (or another target lane):
     ```sh
     kaban card wait "$CARD_ID" "$START_LANE" --board amy --timeout 600 --json
     ```
   - On timeout (`exit 7`) or if the card stayed in its start lane, inspect `kaban card show "$CARD_ID" --board amy --json` and `kaban card comments "$CARD_ID" --board amy --json`: once `open_questions` is empty (an `answer` comment exists) or the card moved to `done` / another active lane, read the reply and resume!
   - Once you finish acting on the decision in an ad hoc session, optionally mark the temporary HITL card `done` (only with user confirmation or if the session owns that card's lifecycle).

## Hard Guardrails

- **NEVER** guess on an irreversible or high-blast-radius decision if a wait times out (`exit 7`). Re-poll or report clearly to the user that the Kaban HITL card is still awaiting input.
- **NEVER** send Slack messages, emails, or external notifications yourself — Kaban's `/overview`, SSE stream, and `Kaban.app` handle the notification surface.
- **NEVER** include secrets, tokens, or sensitive credentials inside Kaban card bodies or question comments.
- **NEVER** run `kaban card move` or `kaban card wait` inside a headless `kaban-dispatcher` run (`$KABAN_RUN` set).
