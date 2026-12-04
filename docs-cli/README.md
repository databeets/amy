# `amy-docs` — Deterministic Document Review & Writing Package CLI

`amy-docs` is a pure Python 3.12+ standard-library CLI (`dependencies = []`) for managing self-contained Markdown document review and writing packages (`reviews/YYYY-MM-DD-<slug>/` and `writing/YYYY-MM-DD-<slug>/`).

## Design Principles

1. **Zero external runtime dependencies**: Runs on Python 3.12+ stdlib (`urllib.request`, `http.client`, `html.parser`, `difflib`, `json`).
2. **Deterministic package assembly**: Fetching, normalization, diffing (`raw.diff`), indexing (`INDEX.json` / `INDEX.md`), validation, and 3-way merge happen in code — never hand-shaped by LLMs.
3. **Immutable rounds**: Every fetch or refresh appends the next `rounds/NN/` directory without overwriting prior snapshots.
4. **Stable paths**: Package directories never move when `state` changes (`in-progress` -> `waiting-on-author` -> `closed`).
5. **Normalized contract across sources**: GitHub files/PRs, Confluence pages, and Google Docs produce identical `manifest.yaml`, `comments.md`, and `context/` layouts.

## CLI Reference

- `amy-docs doctor [--workspace <dir>] [--json]`
  Check Python version, `git`, `gh`, `kaban`, and source credentials (`GITHUB_TOKEN`, `CONFLUENCE_BASE_URL`, `CONFLUENCE_TOKEN`, `CONFLUENCE_EMAIL`, `GDOCS_SCRAPER_DIR`).
- `amy-docs fetch <url> --workspace <dir> [--kind review|writing] [--kaban-card <board/id>] [--slack-link <url>] [--no-context] [--scraper-dir <dir>]`
  Fetch a GitHub file/PR, Confluence page, or scraped Google Doc into a new package or next round (`raw.diff`).
- `amy-docs refresh <pkg-or-url> --workspace <dir> [--force] [--no-context] [--scraper-dir <dir>]`
  Fetch the next round only when `revision_id` changed (unless `--force`), generating `rounds/NN/raw.diff`.
- `amy-docs pack-gdoc --workspace <dir> --input <path-or--> [--kind review|writing] [--kaban-card <board/id>]`
  Tier B Google Docs packager: ingests raw JSON `{doc_id, url, title, author, revision_id, tabs, comments}` (e.g., from OpenCode MCP) into a validated package.
- `amy-docs validate <pkg-dir> [--json]`
  Validate manifest schema, canonical `document_id`, required files, sequential immutable rounds, normalized comments, and closing state.
- `amy-docs index --workspace <dir> [--json]`
  Rebuild `INDEX.json` (keyed by canonical `document_id`) and `INDEX.md` (sorted In Progress -> Waiting on Author -> Closed).
- `amy-docs close <pkg-dir> --workspace <dir> --verdict <approved|approved-with-comments|changes-requested|withdrawn> [--closing-file <path>] [--kaban-url <url>]`
  Write verdict to `manifest.yaml`, verify `closing.md`, rebuild index, and optionally move the linked Kaban card to `done`.
- `amy-docs init-writing <slug> --title "..." --workspace <dir>`
  Initialize `writing/YYYY-MM-DD-<slug>/` with `materials/`, `drafts/`, `questions.md`, and `manifest.yaml`.
- `amy-docs sync-merge --base <file> --local <file> --remote <file> [--out <merged>] [--patch-out <patch.md>]`
  Run deterministic paragraph-level 3-way merge (`<<<<<<< LOCAL / ======= / >>>>>>> REMOTE` on true conflicts) and emit a section-by-section **Patch Change List** (`old -> new`) for Google Docs suggestions.

## Environment Variables

- **GitHub**: `GITHUB_TOKEN` (or `GH_TOKEN`), optional `GITHUB_API_URL` (falls back to `gh api` when unauthenticated or enterprise-configured).
- **Confluence**: `CONFLUENCE_BASE_URL`, `CONFLUENCE_TOKEN`, optional `CONFLUENCE_EMAIL` (Basic auth when email+token are set, Bearer PAT otherwise).
- **Google Docs (Tier A)**: `GDOCS_SCRAPER_DIR` pointing to a local CI scraper directory (`<doc_id>/` or `<doc_id>.md`). Docs outside scraper coverage use Tier B (`amy-docs pack-gdoc`).

## Running Tests

Works with both stdlib `unittest` and `pytest`:

```sh
PYTHONPATH=docs-cli/src python3 -m unittest discover -s docs-cli/tests -v
```
