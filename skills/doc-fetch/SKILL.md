---
name: doc-fetch
description: Deterministically fetch a Confluence page, GitHub file/PR, or Google Doc into a self-contained document package (`reviews/YYYY-MM-DD-<slug>/` or `writing/YYYY-MM-DD-<slug>/`) with depth-1 context and prior-review memory. Uses Tier A local scraper for covered Google Docs and pipes OpenCode MCP JSON directly into `amy-docs pack-gdoc` for unscraped Google Docs without letting the model shape content.
---

# Doc Fetch (`doc-fetch`)

Fetch an external document (GitHub file or PR, Confluence page, or Google Doc) into a self-contained, validated Markdown package in your document workspace.

> **Deterministic Contract**: Fetching, normalization, depth-1 context extraction, and package layout are performed strictly by `amy-docs`. Never hand-create `manifest.yaml`, `comments.md`, or `rounds/NN/` files, and never rewrite or summarize fetched document text.

## Step 1: Run Preflight Check

Run the preflight script first (or verify `amy-docs` directly when running outside the `amy` repo):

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

If preflight exits non-zero, stop and surface the exact install/remediation output.

## Step 2: Determine Inputs

Gather from the user or linked Kaban card:
- **URL**: GitHub (`/blob/<ref>/<path>` or `/pull/<num>`), Confluence (`/pages/<id>` or `?pageId=<id>`), or Google Doc (`https://docs.google.com/document/d/<id>/...`).
- **Workspace (`--workspace <dir>`)**: Root folder containing `reviews/`, `writing/`, `INDEX.json`, and `INDEX.md`.
- **Kind (`--kind review|writing`)**: Defaults to `review`.
- **Optional links/tags**: `--kaban-card <board/id>`, `--slack-link <url>`, `--tag <tag>`, `--scraper-dir <dir>`.

## Step 3: Fetch Deterministically

### Path A — GitHub, Confluence, or Tier A Scraped Google Doc

Run:

```sh
amy-docs fetch "<url>" \
  --workspace "<workspace_dir>" \
  --kind "<review|writing>" \
  [--kaban-card "<board/id>"] \
  [--slack-link "<permalink>"] \
  [--scraper-dir "<dir>"] \
  --json
```

- If the canonical `document_id` is unknown in `INDEX.json`, `amy-docs` creates `reviews/YYYY-MM-DD-<slug>/` (or `writing/YYYY-MM-DD-<slug>/`) with `rounds/01/`.
- If already indexed, `amy-docs` appends the next immutable round (`rounds/NN/`) and generates `raw.diff`.
- Depth-1 referenced URLs (plus Confluence child/sibling pages) are fetched fresh into `rounds/NN/context/`, prior reviews from `INDEX.json` are copied into `*-prior-review.md`, and blocked/unsupported links are recorded in `rounds/NN/context/UNFETCHED.md`.

### Path B — Google Docs Tier B Fallback (OpenCode MCP -> `pack-gdoc`)

If `amy-docs fetch` reports that the Google Doc is not covered by `GDOCS_SCRAPER_DIR` (or `GDOCS_SCRAPER_DIR` is unset):

1. Use your available **Google Docs MCP** tools to fetch the raw document metadata, **all tabs** verbatim as Markdown/text, and **all comments + replies** (with quoted anchor text and resolved status).
2. Do **not** summarize, edit, or reformat the prose or comments. Construct one raw JSON object:
   ```json
   {
     "doc_id": "<google-doc-id>",
     "url": "https://docs.google.com/document/d/<id>/edit",
     "title": "<document title>",
     "author": "<owner/author>",
     "revision_id": "<revision-or-modified-timestamp>",
     "current_tab": "<active tab name>",
     "tabs": [
       {"name": "<tab name>", "markdown": "<verbatim tab content>"}
     ],
     "comments": [
       {
         "id": "<comment-id>",
         "author": "<author>",
         "time": "<ISO-8601 timestamp>",
         "body": "<verbatim comment>",
         "anchor_quote": "<quoted anchor text or null>",
         "location": "<tab name or null>",
         "resolved": false,
         "replies": [
           {"author": "<reply author>", "time": "<ISO-8601>", "body": "<verbatim reply>"}
         ]
       }
     ]
   }
   ```
3. Pipe the JSON directly into `amy-docs pack-gdoc`:
   ```sh
   amy-docs pack-gdoc --workspace "<workspace_dir>" --kind "<review|writing>" --input - --json <<'EOF'
   <raw json payload>
   EOF
   ```

## Step 4: Validate & Report

Verify the package passes contract validation (`amy-docs validate "<package_dir>"`) and report:
- Package folder path (`<package_dir>`) and `document_id`
- Round number (`rounds/NN/`) and `revision_id`
- Context files captured in `rounds/NN/context/` (highlighting any `*-prior-review.md` or `UNFETCHED.md` gaps)
- Recommended next step (`doc-evaluate` for second-opinion critique or `doc-scratchpad` for question checking).

## Hard Guardrails
- **NEVER** overwrite an existing `rounds/NN/` directory.
- **NEVER** fabricate document text, comments, or revision IDs when packing Tier B Google Docs JSON.
- **NEVER** post external comments or messages to GitHub, Confluence, Google Docs, or Slack.
