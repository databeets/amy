"""Package lifecycle operations: fetch, refresh, pack-gdoc, init-writing, and close."""

from __future__ import annotations

import difflib
import http.client
import json
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from amy_docs.adapters.base import FetchedDocument
from amy_docs.adapters.gdocs import pack_gdoc_payload
from amy_docs.contract import (
    VALID_KINDS,
    VALID_VERDICTS,
    ContractError,
    LinksInfo,
    PackageManifest,
    RoundEntry,
    SourceInfo,
    default_questions_markdown,
    load_manifest_file,
    render_comments_markdown,
    save_manifest_file,
    slugify,
    utc_now_iso,
    utc_today_date,
)
from amy_docs.indexer import IndexSnapshot, lookup_document_package, rebuild_index
from amy_docs.references import (
    SourceOverrides,
    fetch_source_url,
    ingest_depth1_references,
    parse_canonical_document_id,
)
from amy_docs.validator import ValidationResult, validate_package


@dataclass(frozen=True)
class IngestResult:
    """Result of fetching or refreshing a document into a workspace package."""

    package_dir: Path
    manifest: PackageManifest
    round_number: int
    created_package: bool
    skipped: bool
    validation: ValidationResult
    index: IndexSnapshot


@dataclass(frozen=True)
class CloseResult:
    """Result of closing a document package."""

    package_dir: Path
    manifest: PackageManifest
    validation: ValidationResult
    index: IndexSnapshot
    kaban_moved: bool = False
    kaban_warning: str | None = None


def _allocate_package_dir(
    workspace_dir: Path,
    *,
    kind: str,
    title: str,
    slug_override: str | None = None,
    date_str: str | None = None,
) -> Path:
    if kind not in VALID_KINDS:
        raise ContractError(f"Invalid package kind {kind!r}; expected one of {sorted(VALID_KINDS)}")
    category = "reviews" if kind == "review" else "writing"
    base_dir = workspace_dir / category
    base_dir.mkdir(parents=True, exist_ok=True)
    day = date_str or utc_today_date()
    base_slug = slugify(slug_override or title)
    candidate = base_dir / f"{day}-{base_slug}"
    suffix = 2
    while candidate.exists():
        candidate = base_dir / f"{day}-{base_slug}-{suffix}"
        suffix += 1
    return candidate


def _compute_round_diff(
    prev_round_dir: Path,
    prev_num: int,
    new_num: int,
    curr_doc_md: str,
    curr_tabs: Sequence[tuple[str, str]],
) -> str:
    sections: list[str] = []
    prev_doc_path = prev_round_dir / "document.md"
    prev_lines = (
        prev_doc_path.read_text(encoding="utf-8").splitlines(keepends=True)
        if prev_doc_path.is_file()
        else []
    )
    curr_lines = curr_doc_md.splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(
            prev_lines,
            curr_lines,
            fromfile=f"rounds/{prev_num:02d}/document.md",
            tofile=f"rounds/{new_num:02d}/document.md",
        )
    )
    if diff_lines:
        sections.append("".join(diff_lines))

    for tab_slug, tab_md in curr_tabs:
        prev_tab_path = prev_round_dir / "tabs" / f"{tab_slug}.md"
        p_lines = (
            prev_tab_path.read_text(encoding="utf-8").splitlines(keepends=True)
            if prev_tab_path.is_file()
            else []
        )
        c_lines = tab_md.splitlines(keepends=True)
        tab_diff = list(
            difflib.unified_diff(
                p_lines,
                c_lines,
                fromfile=f"rounds/{prev_num:02d}/tabs/{tab_slug}.md",
                tofile=f"rounds/{new_num:02d}/tabs/{tab_slug}.md",
            )
        )
        if tab_diff:
            sections.append("".join(tab_diff))

    if not sections:
        return (
            f"# No document text changes between rounds/{prev_num:02d} and rounds/{new_num:02d}\n"
        )
    out = "\n".join(s.rstrip("\n") for s in sections)
    return out + "\n"


def ingest_document(
    doc: FetchedDocument,
    *,
    workspace_dir: Path | str,
    kind: str = "review",
    kaban_card_id: str | None = None,
    slack_permalink: str | None = None,
    tags: Sequence[str] = (),
    fetch_context: bool = True,
    overrides: SourceOverrides | None = None,
    ref_fetcher: Callable[[str], FetchedDocument] | None = None,
    skip_if_unchanged: bool = False,
    force: bool = False,
    now_iso: str | None = None,
    today_date: str | None = None,
) -> IngestResult:
    """Create a new package or append the next immutable round for `doc`."""
    ws = Path(workspace_dir)
    ws.mkdir(parents=True, exist_ok=True)
    if kind not in VALID_KINDS:
        raise ContractError(f"Invalid kind {kind!r}; expected one of {sorted(VALID_KINDS)}")

    existing_pkg = lookup_document_package(ws, doc.document_id)
    created_package = existing_pkg is None

    if existing_pkg is None:
        pkg_dir = _allocate_package_dir(ws, kind=kind, title=doc.title, date_str=today_date)
        pkg_dir.mkdir(parents=True, exist_ok=False)
        (pkg_dir / "rounds").mkdir(parents=True, exist_ok=True)
        if kind == "writing":
            (pkg_dir / "materials").mkdir(parents=True, exist_ok=True)
            (pkg_dir / "drafts").mkdir(parents=True, exist_ok=True)
        (pkg_dir / "questions.md").write_text(
            default_questions_markdown(doc.title), encoding="utf-8"
        )
        merged_tags = list(dict.fromkeys([*doc.tags, *tags]))
        manifest = PackageManifest(
            document_id=doc.document_id,
            source=SourceInfo(
                type=doc.source_type,
                url=doc.url,
                title=doc.title,
                author=doc.author,
            ),
            kind=kind,
            state="in-progress",
            verdict=None,
            rounds=[],
            context=[],
            links=LinksInfo(
                kaban_card_id=kaban_card_id,
                slack_permalink=slack_permalink,
                related_packages=(),
            ),
            tags=merged_tags,
            current_tab=doc.current_tab,
        )
    else:
        pkg_dir = existing_pkg
        manifest = load_manifest_file(pkg_dir / "manifest.yaml")
        if (
            skip_if_unchanged
            and not force
            and manifest.rounds
            and manifest.rounds[-1].revision_id == doc.revision_id
        ):
            validation = validate_package(pkg_dir)
            index = rebuild_index(ws)
            return IngestResult(
                package_dir=pkg_dir,
                manifest=manifest,
                round_number=manifest.rounds[-1].round,
                created_package=False,
                skipped=True,
                validation=validation,
                index=index,
            )
        manifest.source = SourceInfo(
            type=doc.source_type,
            url=doc.url or manifest.source.url,
            title=doc.title or manifest.source.title,
            author=doc.author if doc.author != "unknown" else manifest.source.author,
        )
        if kaban_card_id or slack_permalink:
            manifest.links = LinksInfo(
                kaban_card_id=kaban_card_id or manifest.links.kaban_card_id,
                slack_permalink=slack_permalink or manifest.links.slack_permalink,
                related_packages=manifest.links.related_packages,
            )
        if tags or doc.tags:
            manifest.tags = list(dict.fromkeys([*manifest.tags, *doc.tags, *tags]))
        if doc.current_tab is not None:
            manifest.current_tab = doc.current_tab

    next_round_num = (manifest.rounds[-1].round + 1) if manifest.rounds else 1
    round_dir = pkg_dir / "rounds" / f"{next_round_num:02d}"
    if round_dir.exists():
        raise ContractError(
            f"Refusing to overwrite existing immutable round directory: {round_dir}"
        )
    round_dir.mkdir(parents=True, exist_ok=False)
    (round_dir / "context").mkdir(parents=True, exist_ok=True)

    (round_dir / "document.md").write_text(doc.markdown, encoding="utf-8")
    (round_dir / "comments.md").write_text(render_comments_markdown(doc.comments), encoding="utf-8")
    round_files: list[str] = ["document.md", "comments.md"]

    if doc.tabs:
        tabs_dir = round_dir / "tabs"
        tabs_dir.mkdir(parents=True, exist_ok=True)
        for tab in doc.tabs:
            tab_path = tabs_dir / f"{tab.slug}.md"
            tab_path.write_text(tab.markdown, encoding="utf-8")
            round_files.append(f"tabs/{tab.slug}.md")

    if next_round_num >= 2:
        prev_round_num = next_round_num - 1
        prev_round_dir = pkg_dir / "rounds" / f"{prev_round_num:02d}"
        raw_diff = _compute_round_diff(
            prev_round_dir,
            prev_round_num,
            next_round_num,
            doc.markdown,
            [(t.slug, t.markdown) for t in doc.tabs],
        )
        (round_dir / "raw.diff").write_text(raw_diff, encoding="utf-8")
        round_files.append("raw.diff")

    sync_base_rel: str | None = None
    if manifest.kind == "writing":
        (round_dir / "sync-base.md").write_text(doc.markdown, encoding="utf-8")
        round_files.append("sync-base.md")
        sync_base_rel = f"rounds/{next_round_num:02d}/sync-base.md"

    manifest.rounds.append(
        RoundEntry(
            round=next_round_num,
            fetched_at=now_iso or utc_now_iso(),
            revision_id=doc.revision_id,
            files=tuple(round_files),
            comments_sent_at=None,
            comments_sent_to=None,
            sync_base=sync_base_rel,
        )
    )

    if fetch_context:
        manifest.context = ingest_depth1_references(
            workspace_dir=ws,
            pkg_dir=pkg_dir,
            round_dir=round_dir,
            parent_doc=doc,
            overrides=overrides,
            fetcher=ref_fetcher,
            existing_context=manifest.context,
        )

    save_manifest_file(pkg_dir / "manifest.yaml", manifest)
    validation = validate_package(pkg_dir)
    if not validation.ok:
        raise ContractError(
            f"Generated package failed contract validation: {'; '.join(validation.errors)}"
        )
    index = rebuild_index(ws)
    return IngestResult(
        package_dir=pkg_dir,
        manifest=manifest,
        round_number=next_round_num,
        created_package=created_package,
        skipped=False,
        validation=validation,
        index=index,
    )


def fetch_into_workspace(
    url: str,
    *,
    workspace_dir: Path | str,
    kind: str = "review",
    kaban_card_id: str | None = None,
    slack_permalink: str | None = None,
    tags: Sequence[str] = (),
    fetch_context: bool = True,
    overrides: SourceOverrides | None = None,
    fetcher: Callable[[str], FetchedDocument] | None = None,
    force: bool = False,
) -> IngestResult:
    """Fetch `url` via the matching adapter and store it as a package or new round."""
    fetch_fn = fetcher or (lambda u: fetch_source_url(u, overrides))
    doc = fetch_fn(url)
    return ingest_document(
        doc,
        workspace_dir=workspace_dir,
        kind=kind,
        kaban_card_id=kaban_card_id,
        slack_permalink=slack_permalink,
        tags=tags,
        fetch_context=fetch_context,
        overrides=overrides,
        ref_fetcher=fetch_fn,
        skip_if_unchanged=False,
        force=force,
    )


def _resolve_target_package(
    target: Path | str, workspace_dir: Path
) -> tuple[Path | None, str | None]:
    """Resolve `<pkg-or-url>` into `(pkg_dir_or_none, source_url_or_none)`."""
    as_path = Path(target)
    if as_path.is_dir() and (as_path / "manifest.yaml").is_file():
        manifest = load_manifest_file(as_path / "manifest.yaml")
        return as_path, manifest.source.url

    target_str = str(target)
    rel_candidate = workspace_dir / target_str
    if rel_candidate.is_dir() and (rel_candidate / "manifest.yaml").is_file():
        manifest = load_manifest_file(rel_candidate / "manifest.yaml")
        return rel_candidate, manifest.source.url

    if target_str.startswith(("http://", "https://")):
        doc_id = parse_canonical_document_id(target_str)
        if doc_id:
            pkg = lookup_document_package(workspace_dir, doc_id)
            return pkg, target_str
        return None, target_str

    pkg = lookup_document_package(workspace_dir, target_str)
    if pkg is not None:
        manifest = load_manifest_file(pkg / "manifest.yaml")
        return pkg, manifest.source.url

    raise ContractError(f"Could not find package or source URL for {target!r}")


def refresh_package(
    pkg_or_url: Path | str,
    *,
    workspace_dir: Path | str,
    force: bool = False,
    fetch_context: bool = True,
    overrides: SourceOverrides | None = None,
    fetcher: Callable[[str], FetchedDocument] | None = None,
) -> IngestResult:
    """Refresh an existing package, skipping unchanged `revision_id` unless `force=True`."""
    ws = Path(workspace_dir)
    pkg_dir, source_url = _resolve_target_package(pkg_or_url, ws)
    if not source_url:
        raise ContractError(f"Package {pkg_or_url!r} has no source.url to refresh from")

    fetch_fn = fetcher or (lambda u: fetch_source_url(u, overrides))
    doc = fetch_fn(source_url)
    kind = "review"
    if pkg_dir is not None and (pkg_dir / "manifest.yaml").is_file():
        kind = load_manifest_file(pkg_dir / "manifest.yaml").kind

    return ingest_document(
        doc,
        workspace_dir=ws,
        kind=kind,
        fetch_context=fetch_context,
        overrides=overrides,
        ref_fetcher=fetch_fn,
        skip_if_unchanged=True,
        force=force,
    )


def pack_gdoc_into_workspace(
    payload: dict[str, Any] | str,
    *,
    workspace_dir: Path | str,
    kind: str = "review",
    kaban_card_id: str | None = None,
    slack_permalink: str | None = None,
    tags: Sequence[str] = (),
    fetch_context: bool = True,
    overrides: SourceOverrides | None = None,
    ref_fetcher: Callable[[str], FetchedDocument] | None = None,
) -> IngestResult:
    """Tier B Google Docs entrypoint: pack raw MCP JSON payload into workspace package."""
    doc = pack_gdoc_payload(payload)
    return ingest_document(
        doc,
        workspace_dir=workspace_dir,
        kind=kind,
        kaban_card_id=kaban_card_id,
        slack_permalink=slack_permalink,
        tags=tags,
        fetch_context=fetch_context,
        overrides=overrides,
        ref_fetcher=ref_fetcher,
    )


def init_writing_package(
    slug: str,
    *,
    title: str,
    workspace_dir: Path | str,
    author: str = "",
    tags: Sequence[str] = (),
    kaban_card_id: str | None = None,
    slack_permalink: str | None = None,
    today_date: str | None = None,
) -> tuple[Path, PackageManifest, ValidationResult, IndexSnapshot]:
    """Initialize a new `writing/YYYY-MM-DD-<slug>/` package with `materials/` and `drafts/`."""
    ws = Path(workspace_dir)
    ws.mkdir(parents=True, exist_ok=True)
    clean_slug = slugify(slug)
    doc_id = f"writing:{clean_slug}"
    if lookup_document_package(ws, doc_id) is not None:
        raise ContractError(f"A writing package with document_id {doc_id!r} already exists")

    pkg_dir = _allocate_package_dir(
        ws, kind="writing", title=title, slug_override=clean_slug, date_str=today_date
    )
    pkg_dir.mkdir(parents=True, exist_ok=False)
    (pkg_dir / "materials").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "drafts").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "rounds").mkdir(parents=True, exist_ok=True)

    (pkg_dir / "materials" / ".gitkeep").write_text("", encoding="utf-8")
    (pkg_dir / "drafts" / "draft.md").write_text(f"# {title}\n\n", encoding="utf-8")
    (pkg_dir / "questions.md").write_text(default_questions_markdown(title), encoding="utf-8")

    manifest = PackageManifest(
        document_id=doc_id,
        source=SourceInfo(
            type="local",
            url="",
            title=title,
            author=author or os.environ.get("USER", "author"),
        ),
        kind="writing",
        state="in-progress",
        verdict=None,
        rounds=[],
        context=[],
        links=LinksInfo(
            kaban_card_id=kaban_card_id,
            slack_permalink=slack_permalink,
            related_packages=(),
        ),
        tags=list(dict.fromkeys(tags)),
        current_tab=None,
    )
    save_manifest_file(pkg_dir / "manifest.yaml", manifest)
    validation = validate_package(pkg_dir)
    if not validation.ok:
        raise ContractError(
            f"Initialized writing package failed validation: {'; '.join(validation.errors)}"
        )
    index = rebuild_index(ws)
    return pkg_dir, manifest, validation, index


def _move_kaban_card_done(
    kaban_url: str, card_ref: str, *, default_board: str, token: str | None = None
) -> tuple[bool, str | None]:
    if "/" in card_ref:
        board, card_id = card_ref.split("/", 1)
    elif ":" in card_ref:
        board, card_id = card_ref.split(":", 1)
    else:
        board, card_id = default_board, card_ref

    parts = urlsplit(kaban_url.rstrip("/"))
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False, f"Invalid Kaban URL: {kaban_url}"

    base_path = parts.path.rstrip("/")
    path = f"{base_path}/api/v1/boards/{quote(board, safe='')}/cards/{quote(card_id, safe='')}/move"
    payload = json.dumps({"lane": "done", "actor": "owner"}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    conn: http.client.HTTPConnection | http.client.HTTPSConnection
    try:
        if parts.scheme == "https":
            conn = http.client.HTTPSConnection(parts.netloc, timeout=10.0)
        else:
            conn = http.client.HTTPConnection(parts.netloc, timeout=10.0)
        conn.request("POST", path, body=payload, headers=headers)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        if 200 <= resp.status < 300:
            return True, None
        return False, f"Kaban move returned HTTP {resp.status}: {body}"
    except (OSError, http.client.HTTPException) as exc:
        return False, f"Failed to reach Kaban at {kaban_url}: {exc}"
    finally:
        if "conn" in locals():
            conn.close()


def close_package(
    pkg_dir: Path | str,
    *,
    workspace_dir: Path | str,
    verdict: str,
    closing_text: str | None = None,
    closing_file: Path | str | None = None,
    kaban_url: str | None = None,
    kaban_token: str | None = None,
) -> CloseResult:
    """Close a review or writing package in place with verdict, `closing.md`, and index rebuild."""
    if verdict not in VALID_VERDICTS:
        raise ContractError(
            f"Invalid verdict {verdict!r}; expected one of {sorted(VALID_VERDICTS)}"
        )

    ws = Path(workspace_dir)
    raw_pkg = Path(pkg_dir)
    resolved_pkg = raw_pkg if raw_pkg.is_dir() else (ws / raw_pkg)
    if not resolved_pkg.is_dir() or not (resolved_pkg / "manifest.yaml").is_file():
        raise ContractError(f"Package directory not found: {pkg_dir}")

    closing_path = resolved_pkg / "closing.md"
    if closing_file is not None:
        text = Path(closing_file).read_text(encoding="utf-8")
        if not text.strip():
            raise ContractError(f"Closing file {closing_file} is empty")
        closing_path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    elif closing_text is not None:
        if not closing_text.strip():
            raise ContractError("Closing text cannot be empty")
        closing_path.write_text(
            closing_text if closing_text.endswith("\n") else closing_text + "\n",
            encoding="utf-8",
        )
    elif not closing_path.is_file() or not closing_path.read_text(encoding="utf-8").strip():
        raise ContractError(
            f"Missing non-empty closing.md in {resolved_pkg}. "
            "Pass --closing-file or write closing.md first."
        )

    manifest = load_manifest_file(resolved_pkg / "manifest.yaml")
    manifest.state = "closed"
    manifest.verdict = verdict
    save_manifest_file(resolved_pkg / "manifest.yaml", manifest)

    validation = validate_package(resolved_pkg)
    if not validation.ok:
        raise ContractError(f"Closed package failed validation: {'; '.join(validation.errors)}")
    index = rebuild_index(ws)

    kaban_moved = False
    kaban_warning: str | None = None
    if kaban_url and manifest.links.kaban_card_id:
        default_board = "reviews" if manifest.kind == "review" else "writing"
        kaban_moved, kaban_warning = _move_kaban_card_done(
            kaban_url,
            manifest.links.kaban_card_id,
            default_board=default_board,
            token=kaban_token or os.environ.get("KABAN_TOKEN"),
        )

    return CloseResult(
        package_dir=resolved_pkg,
        manifest=manifest,
        validation=validation,
        index=index,
        kaban_moved=kaban_moved,
        kaban_warning=kaban_warning,
    )
