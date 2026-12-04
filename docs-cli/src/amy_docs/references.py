"""Depth-1 reference extractor, context ingester, and prior-review memory resolver."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from amy_docs.adapters.base import AdapterError, ChildRef, FetchedDocument, HttpGetter
from amy_docs.adapters.confluence import fetch_confluence_document, parse_confluence_url
from amy_docs.adapters.gdocs import fetch_gdoc_from_scraper, parse_gdoc_url
from amy_docs.adapters.github import GhRunner, fetch_github_document, parse_github_url
from amy_docs.contract import (
    ContextItem,
    extract_open_question_lines,
    slugify,
)
from amy_docs.indexer import load_index_map

_MD_LINK_RE = re.compile(r"(!?)\[[^\]]*\]\((https?://[^)\s]+)\)")
_AUTOLINK_RE = re.compile(r"<(https?://[^>\s]+)>")
_BARE_URL_RE = re.compile(r"(https?://[^\s<>()]+)")
_TRAILING_URL_PUNCT = ".,;:!?'\"`]}"
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico")


@dataclass(frozen=True)
class SourceOverrides:
    """Optional transport and configuration overrides (used by CLI and unit tests)."""

    github_token: str | None = None
    github_api_url: str | None = None
    github_getter: HttpGetter | None = None
    github_gh_runner: GhRunner | None = None
    confluence_base_url: str | None = None
    confluence_token: str | None = None
    confluence_email: str | None = None
    confluence_getter: HttpGetter | None = None
    scraper_dir: Path | str | None = None


def detect_source_type(url: str, *, confluence_base_url: str | None = None) -> str | None:
    """Classify a document URL into `'github'`, `'confluence'`, `'gdoc'`, or `None`."""
    cleaned = url.strip()
    if not cleaned:
        return None
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None

    host = (parts.hostname or "").lower()
    if host == "docs.google.com":
        try:
            parse_gdoc_url(cleaned)
            return "gdoc"
        except AdapterError:
            return None

    try:
        parse_confluence_url(cleaned, base_url=confluence_base_url)
        return "confluence"
    except AdapterError:
        pass

    try:
        parse_github_url(cleaned)
        return "github"
    except AdapterError:
        pass

    env_conf = (confluence_base_url or os.environ.get("CONFLUENCE_BASE_URL", "")).strip()
    if env_conf:
        conf_host = (urlsplit(env_conf).hostname or "").lower()
        if conf_host and host == conf_host:
            try:
                parse_confluence_url(cleaned, base_url=env_conf)
                return "confluence"
            except AdapterError:
                return None
    return None


def parse_canonical_document_id(url: str, *, confluence_base_url: str | None = None) -> str | None:
    """Return canonical `document_id` for a supported URL, or `None` if unsupported."""
    source_type = detect_source_type(url, confluence_base_url=confluence_base_url)
    if source_type == "github":
        return parse_github_url(url).document_id
    if source_type == "confluence":
        return parse_confluence_url(url, base_url=confluence_base_url).document_id
    if source_type == "gdoc":
        return parse_gdoc_url(url).document_id
    return None


def fetch_source_url(url: str, overrides: SourceOverrides | None = None) -> FetchedDocument:
    """Dispatch `url` to the matching deterministic adapter."""
    cfg = overrides or SourceOverrides()
    source_type = detect_source_type(url, confluence_base_url=cfg.confluence_base_url)
    if source_type == "github":
        return fetch_github_document(
            url,
            token=cfg.github_token,
            api_base_url=cfg.github_api_url,
            getter=cfg.github_getter,
            gh_runner=cfg.github_gh_runner,
        )
    if source_type == "confluence":
        return fetch_confluence_document(
            url,
            base_url=cfg.confluence_base_url,
            token=cfg.confluence_token,
            email=cfg.confluence_email,
            getter=cfg.confluence_getter,
        )
    if source_type == "gdoc":
        return fetch_gdoc_from_scraper(url, scraper_dir=cfg.scraper_dir)
    raise AdapterError(f"Unsupported document URL: {url}")


def _clean_url(raw_url: str) -> str:
    cleaned = raw_url.strip()
    while cleaned and cleaned[-1] in _TRAILING_URL_PUNCT:
        if cleaned[-1] == ")" and cleaned.count("(") >= cleaned.count(")"):
            break
        cleaned = cleaned[:-1]
    return cleaned


def extract_referenced_urls(markdown: str) -> list[str]:
    """Extract deduplicated external HTTP(S) document URLs referenced in Markdown."""
    seen: set[str] = set()
    urls: list[str] = []

    def add_url(candidate: str) -> None:
        cleaned = _clean_url(candidate)
        if not cleaned or cleaned in seen:
            return
        path_lower = urlsplit(cleaned).path.lower()
        if path_lower.endswith(_IMAGE_EXTS):
            return
        seen.add(cleaned)
        urls.append(cleaned)

    # First collect Markdown links (skipping image syntax `![alt](url)`).
    masked = markdown
    for m in _MD_LINK_RE.finditer(markdown):
        is_image, href = m.group(1), m.group(2)
        if not is_image:
            add_url(href)

    # Remove image links from bare scanning so image URLs are never flagged as unfetched docs.
    masked = _MD_LINK_RE.sub(lambda m: "" if m.group(1) else f" {m.group(2)} ", masked)

    for m in _AUTOLINK_RE.finditer(masked):
        add_url(m.group(1))

    for m in _BARE_URL_RE.finditer(masked):
        add_url(m.group(1))

    return urls


def _unique_slug(base_slug: str, used: set[str]) -> str:
    candidate = base_slug
    idx = 2
    while candidate in used:
        candidate = f"{base_slug}-{idx}"
        idx += 1
    used.add(candidate)
    return candidate


def _render_context_doc(ref_doc: FetchedDocument, relation: str) -> str:
    lines: list[str] = [
        f"# Context: {ref_doc.title}",
        "",
        f"- **Document ID**: `{ref_doc.document_id}`",
        f"- **Relation**: {relation}",
        f"- **Source URL**: {ref_doc.url}",
        f"- **Version**: `{ref_doc.revision_id}`",
        f"- **Author**: {ref_doc.author}",
        "",
        "---",
        "",
        ref_doc.markdown.strip(),
    ]
    if ref_doc.comments:
        lines.extend(["", "---", "", f"## Comments Snapshot ({len(ref_doc.comments)})", ""])
        for c in ref_doc.comments:
            status = "resolved" if c.resolved else "open"
            lines.append(f"- **{c.author}** (`{c.time}`, {status}): {c.body}")
    return "\n".join(lines).rstrip() + "\n"


def _write_prior_review_context(
    *,
    workspace_dir: Path,
    current_pkg_dir: Path,
    context_dir: Path,
    slug: str,
    document_id: str,
    index_map: dict[str, dict[str, object]],
) -> str | None:
    prior_entry = index_map.get(document_id)
    if not prior_entry:
        return None
    rel_path = prior_entry.get("path")
    if not isinstance(rel_path, str) or not rel_path:
        return None
    prior_pkg_dir = (workspace_dir / rel_path).resolve()
    if prior_pkg_dir == current_pkg_dir.resolve() or not prior_pkg_dir.is_dir():
        return None

    closing_path = prior_pkg_dir / "closing.md"
    closing_text = (
        closing_path.read_text(encoding="utf-8").strip() if closing_path.is_file() else ""
    )
    questions_path = prior_pkg_dir / "questions.md"
    open_items = (
        extract_open_question_lines(questions_path.read_text(encoding="utf-8"))
        if questions_path.is_file()
        else []
    )

    lines: list[str] = [
        f"# Prior Review Memory: {prior_entry.get('title') or document_id}",
        "",
        f"- **Document ID**: `{document_id}`",
        f"- **Prior Package**: `{rel_path}`",
        f"- **State**: `{prior_entry.get('state', 'unknown')}`",
        f"- **Verdict**: `{prior_entry.get('verdict') or 'none'}`",
        "",
        "## Closing Notes",
        "",
        closing_text or "_No closing.md recorded in prior package._",
        "",
        "## Open Questions Carried from Prior Review",
        "",
    ]
    if open_items:
        lines.extend(open_items)
    else:
        lines.append("_No open questions in prior package._")

    out_path = context_dir / f"{slug}-prior-review.md"
    out_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return out_path.relative_to(current_pkg_dir).as_posix()


def ingest_depth1_references(
    *,
    workspace_dir: Path,
    pkg_dir: Path,
    round_dir: Path,
    parent_doc: FetchedDocument,
    overrides: SourceOverrides | None = None,
    fetcher: Callable[[str], FetchedDocument] | None = None,
    existing_context: list[ContextItem] | None = None,
) -> list[ContextItem]:
    """Fetch depth-1 referenced docs into `rounds/NN/context/` and copy prior review notes."""
    context_dir = round_dir / "context"
    context_dir.mkdir(parents=True, exist_ok=True)
    index_map = load_index_map(workspace_dir)
    conf_base = overrides.confluence_base_url if overrides else None
    fetch_fn = fetcher or (lambda u: fetch_source_url(u, overrides))

    # Build ordered list of candidate depth-1 references (adapter related_refs + extracted URLs).
    candidates: list[tuple[str, str, ChildRef | None]] = []
    seen_urls: set[str] = {parent_doc.url}
    seen_doc_ids: set[str] = {parent_doc.document_id}

    for rel in parent_doc.related_refs:
        if rel.document_id in seen_doc_ids or rel.url in seen_urls:
            continue
        seen_doc_ids.add(rel.document_id)
        if rel.url:
            seen_urls.add(rel.url)
        candidates.append((rel.url, rel.relation, rel))

    for url in extract_referenced_urls(parent_doc.markdown):
        if url in seen_urls:
            continue
        doc_id_guess = parse_canonical_document_id(url, confluence_base_url=conf_base)
        if doc_id_guess and doc_id_guess in seen_doc_ids:
            continue
        seen_urls.add(url)
        if doc_id_guess:
            seen_doc_ids.add(doc_id_guess)
        candidates.append((url, "reference", None))

    used_slugs: set[str] = set()
    round_context_by_id: dict[str, ContextItem] = {}
    unfetched: list[tuple[str, str]] = []

    for url, relation, pre_ref in candidates:
        doc_id_guess = (
            pre_ref.document_id
            if pre_ref is not None
            else parse_canonical_document_id(url, confluence_base_url=conf_base)
        )
        source_type = detect_source_type(url, confluence_base_url=conf_base)

        ref_doc: FetchedDocument | None = None
        failure_reason: str | None = None

        if pre_ref is not None and pre_ref.markdown is not None:
            src_type = "confluence" if pre_ref.document_id.startswith("confluence:") else "local"
            ref_doc = FetchedDocument(
                document_id=pre_ref.document_id,
                source_type=src_type,
                url=pre_ref.url,
                title=pre_ref.title,
                author="unknown",
                revision_id=pre_ref.version or "1",
                markdown=pre_ref.markdown,
            )
        elif source_type is None:
            failure_reason = "unsupported source URL"
        else:
            try:
                ref_doc = fetch_fn(url)
            except AdapterError as exc:
                failure_reason = str(exc)

        if ref_doc is not None:
            slug = _unique_slug(slugify(ref_doc.title or ref_doc.document_id), used_slugs)
            ctx_path = context_dir / f"{slug}.md"
            ctx_path.write_text(_render_context_doc(ref_doc, relation), encoding="utf-8")
            rel_ctx_file = ctx_path.relative_to(pkg_dir).as_posix()
            prior_rel = _write_prior_review_context(
                workspace_dir=workspace_dir,
                current_pkg_dir=pkg_dir,
                context_dir=context_dir,
                slug=slug,
                document_id=ref_doc.document_id,
                index_map=index_map,
            )
            round_context_by_id[ref_doc.document_id] = ContextItem(
                document_id=ref_doc.document_id,
                title=ref_doc.title,
                url=ref_doc.url,
                version=ref_doc.revision_id,
                file=rel_ctx_file,
                prior_review_file=prior_rel,
            )
        else:
            unfetched.append((url, failure_reason or "fetch failed"))
            if doc_id_guess:
                fallback_title = (pre_ref.title if pre_ref is not None else "") or doc_id_guess
                slug = _unique_slug(slugify(fallback_title), used_slugs)
                prior_rel = _write_prior_review_context(
                    workspace_dir=workspace_dir,
                    current_pkg_dir=pkg_dir,
                    context_dir=context_dir,
                    slug=slug,
                    document_id=doc_id_guess,
                    index_map=index_map,
                )
                if prior_rel is not None:
                    round_context_by_id[doc_id_guess] = ContextItem(
                        document_id=doc_id_guess,
                        title=fallback_title,
                        url=url,
                        version=pre_ref.version if pre_ref is not None else None,
                        file=None,
                        prior_review_file=prior_rel,
                    )

    if unfetched:
        lines = [
            "# Unfetched Depth-1 References",
            "",
            (
                "These referenced URLs could not be fetched automatically "
                "(unsupported source or missing auth):"
            ),
            "",
        ]
        for bad_url, reason in unfetched:
            lines.append(f"- {bad_url} — _{reason}_")
        unfetched_path = context_dir / "UNFETCHED.md"
        unfetched_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")

    # Merge with earlier context items, replacing entries refreshed in this round.
    merged: list[ContextItem] = []
    if existing_context:
        for old in existing_context:
            if old.document_id not in round_context_by_id:
                merged.append(old)
    merged.extend(round_context_by_id.values())
    return merged
