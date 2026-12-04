---
name: doc-close
description: Draft a concise durable `<pkg-dir>/closing.md` (conclusion, main concerns, unresolved items) and run `amy-docs close` to record the verdict, rebuild `INDEX.json` / `INDEX.md` without moving the folder, and optionally move the linked Kaban card to `done`.
---

# Doc Close (`doc-close`)

Close a completed document review or finalized writing package cleanly, leaving a crisp `closing.md` that makes complete sense months later without opening the board.

## Step 1: Run Preflight Check

```sh
if [ -x ./scripts/preflight-amy-docs.sh ]; then
  ./scripts/preflight-amy-docs.sh
else
  command -v amy-docs >/dev/null 2>&1 || {
    echo "error: amy-docs not found. Install via: uv tool install ./docs-cli (or pip install --no-deps -e ./docs-cli)" >&2
    exit 1
  }
  amy-docs --version
  amy-docs doctor
fi
```

## Step 2: Review Package Record

Read inside `<pkg-dir>`:
- `manifest.yaml` (document id, title, author, rounds, `links.kaban_card_id`)
- Latest round `rounds/NN/second-opinion.md`, `rounds/NN/changes.md` (if present), and `rounds/NN/document.md`
- Top-level `questions.md` (especially remaining `[open]`, `[partly-addressed]`, or `[ignored]` items)

Confirm the closing verdict (one of the four contract verdicts):
- `approved`
- `approved-with-comments`
- `changes-requested`
- `withdrawn`

## Step 3: Draft Concise `closing.md`

Write `<pkg-dir>/closing.md` in 5–12 high-signal lines (intended for future-you months from now):

```markdown
# Closing Notes — <Title>

- **Verdict**: `<approved|approved-with-comments|changes-requested|withdrawn>`
- **Document ID**: `<document_id>`
- **Final Round Reviewed**: `rounds/NN` (`revision_id`)

## Conclusion
<2–3 sentences stating what was decided and why.>

## Main Concerns & Conditions
- <Key risk, accepted trade-off, or follow-up condition>

## Unresolved Items
- <Any remaining `[open]`, `[partly-addressed]`, or `[ignored]` items from `questions.md`, or "None.">
```

## Step 4: Execute Deterministic Close

Run `amy-docs close` (passing `--kaban-url` only when closing the linked Kaban card is desired and `kaban-server` is available):

```sh
amy-docs close "<pkg-dir>" \
  --workspace "<workspace_dir>" \
  --verdict "<approved|approved-with-comments|changes-requested|withdrawn>" \
  --closing-file "<pkg-dir>/closing.md" \
  [--kaban-url "http://127.0.0.1:4180"] \
  --json
```

Verify:
- `manifest.yaml` records `state: closed` and `verdict: <verdict>`.
- The package folder stayed at its exact original path (folders never move on close).
- `INDEX.json` and `INDEX.md` updated with the package listed under `## Closed`.

## Hard Guardrails
- **NEVER** move or rename the package folder on close.
- **NEVER** close without explicit user confirmation of the verdict unless the user already requested closing with that verdict.
- **NEVER** fabricate unresolved-item status; ground `closing.md` strictly in `questions.md` and `rounds/NN/`.
