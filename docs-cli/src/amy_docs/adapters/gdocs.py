"""Two-tier Google Docs adapter (Tier A: local CI scraper dir, Tier B: MCP JSON packager)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from amy_docs.adapters.base import AdapterError, FetchedDocument, FetchedTab
from amy_docs.contract import CommentItem, CommentReply, slugify

_GDOC_PATH_RE = re.compile(r"^/document/(?:u/\d+/)?d/([A-Za-z0-9_-]+)(?:/|$)")


class GDocsNotFoundError(AdapterError):
    """Raised when a Google Doc is not covered by Tier A local scraper and needs Tier B MCP."""


@dataclass(frozen=True)
class GDocTarget:
    """Parsed Google Docs document URL reference."""

    doc_id: str
    canonical_url: str
    document_id: str


def parse_gdoc_url(url: str) -> GDocTarget:
    """Parse `https://docs.google.com/document/d/<doc_id>/...` into canonical target."""
    cleaned = url.strip()
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() != "docs.google.com":
        raise AdapterError(f"Invalid Google Docs URL: {url!r}")
    match = _GDOC_PATH_RE.match(parts.path)
    if match is None:
        raise AdapterError(f"Could not extract Google Doc ID from URL: {url!r}")
    doc_id = match.group(1)
    canonical_url = f"https://docs.google.com/document/d/{doc_id}/edit"
    return GDocTarget(
        doc_id=doc_id,
        canonical_url=canonical_url,
        document_id=f"gdoc:{doc_id}",
    )


def _normalize_gdoc_comments(raw_comments: Any) -> tuple[CommentItem, ...]:
    if not isinstance(raw_comments, list):
        return ()
    items: list[CommentItem] = []
    for idx, entry in enumerate(raw_comments, start=1):
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("id") or entry.get("comment_id") or f"gdoc-{idx}")
        author = str(entry.get("author") or "unknown")
        time_str = str(entry.get("time") or entry.get("created_at") or "")
        body = str(entry.get("body") or entry.get("content") or "").strip()
        anchor_raw = entry.get("anchor_quote") or entry.get("quoted_text") or entry.get("quote")
        anchor = (
            str(anchor_raw).strip() if isinstance(anchor_raw, str) and anchor_raw.strip() else None
        )
        location_raw = entry.get("location") or entry.get("tab")
        location = (
            str(location_raw).strip()
            if isinstance(location_raw, str) and location_raw.strip()
            else None
        )
        resolved = bool(entry.get("resolved", False))

        replies_out: list[CommentReply] = []
        raw_replies = entry.get("replies")
        if isinstance(raw_replies, list):
            for rep in raw_replies:
                if not isinstance(rep, dict):
                    continue
                replies_out.append(
                    CommentReply(
                        author=str(rep.get("author") or "unknown"),
                        time=str(rep.get("time") or rep.get("created_at") or ""),
                        body=str(rep.get("body") or rep.get("content") or "").strip(),
                    )
                )

        items.append(
            CommentItem(
                comment_id=cid,
                author=author,
                time=time_str,
                body=body,
                anchor_quote=anchor,
                location=location,
                resolved=resolved,
                replies=tuple(replies_out),
            )
        )
    return tuple(items)


def _build_tabs_and_markdown(
    *,
    title: str,
    raw_tabs: Any,
    fallback_markdown: str,
    current_tab: str | None,
) -> tuple[tuple[FetchedTab, ...], str, str | None]:
    tabs: list[FetchedTab] = []
    used_slugs: set[str] = set()

    if isinstance(raw_tabs, list):
        for idx, raw_tab in enumerate(raw_tabs, start=1):
            if not isinstance(raw_tab, dict):
                continue
            tab_name = str(raw_tab.get("name") or raw_tab.get("title") or f"Tab {idx}").strip()
            tab_md = str(raw_tab.get("markdown") or raw_tab.get("content") or "")
            if tab_md and not tab_md.endswith("\n"):
                tab_md += "\n"
            base_slug = slugify(tab_name)
            candidate = base_slug
            suffix = 2
            while candidate in used_slugs:
                candidate = f"{base_slug}-{suffix}"
                suffix += 1
            used_slugs.add(candidate)
            tabs.append(FetchedTab(name=tab_name, slug=candidate, markdown=tab_md))

    resolved_current_tab = current_tab
    if not resolved_current_tab and tabs:
        resolved_current_tab = tabs[0].name

    if len(tabs) == 1:
        doc_md = tabs[0].markdown or fallback_markdown
    elif len(tabs) > 1:
        sections: list[str] = [f"# {title}"]
        for tab in tabs:
            sections.append(f"## Tab: {tab.name}\n\n{tab.markdown.strip()}")
        doc_md = "\n\n".join(sections).rstrip() + "\n"
    else:
        doc_md = fallback_markdown

    if not doc_md.strip():
        doc_md = f"# {title}\n"
    elif not doc_md.endswith("\n"):
        doc_md += "\n"

    return tuple(tabs), doc_md, resolved_current_tab


def pack_gdoc_payload(payload: dict[str, Any] | str) -> FetchedDocument:
    """Tier B: Deterministically convert raw Google Docs MCP JSON payload into `FetchedDocument`."""
    if isinstance(payload, str):
        try:
            data = json.loads(payload)
        except ValueError as exc:
            raise AdapterError(f"Invalid Google Docs JSON payload: {exc}") from exc
    else:
        data = payload

    if not isinstance(data, dict):
        raise AdapterError("Google Docs payload must be a JSON object")

    raw_doc_id = str(data.get("doc_id") or "").strip()
    raw_url = str(data.get("url") or "").strip()
    if not raw_doc_id and raw_url:
        raw_doc_id = parse_gdoc_url(raw_url).doc_id
    if not raw_doc_id:
        raise AdapterError("Google Docs payload must include 'doc_id' or 'url'")

    canonical_url = raw_url or f"https://docs.google.com/document/d/{raw_doc_id}/edit"
    title = str(data.get("title") or f"Google Doc {raw_doc_id}").strip()
    author = str(data.get("author") or "unknown").strip()
    revision_id = str(data.get("revision_id") or data.get("version") or "unknown").strip()
    raw_current_tab = data.get("current_tab")
    current_tab = (
        str(raw_current_tab).strip()
        if isinstance(raw_current_tab, str) and raw_current_tab.strip()
        else None
    )

    fallback_md = str(data.get("markdown") or "")
    tabs, doc_md, resolved_tab = _build_tabs_and_markdown(
        title=title,
        raw_tabs=data.get("tabs"),
        fallback_markdown=fallback_md,
        current_tab=current_tab,
    )
    comments = _normalize_gdoc_comments(data.get("comments"))
    raw_tags = data.get("tags")
    tags = tuple(str(t) for t in raw_tags) if isinstance(raw_tags, list) else ()

    return FetchedDocument(
        document_id=f"gdoc:{raw_doc_id}",
        source_type="gdoc",
        url=canonical_url,
        title=title,
        author=author,
        revision_id=revision_id,
        markdown=doc_md,
        comments=comments,
        tabs=tabs,
        current_tab=resolved_tab,
        tags=tags,
    )


def _read_json_if_exists(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AdapterError(f"Invalid JSON in Google Docs scraper file {path}: {exc}") from exc


def fetch_gdoc_from_scraper(url: str, *, scraper_dir: Path | str | None = None) -> FetchedDocument:
    """Tier A: Fetch a Google Doc from a local CI scraper directory (`GDOCS_SCRAPER_DIR`)."""
    target = parse_gdoc_url(url)
    resolved_dir = (
        scraper_dir if scraper_dir is not None else os.environ.get("GDOCS_SCRAPER_DIR", "").strip()
    )
    if not resolved_dir:
        raise GDocsNotFoundError(
            f"Google Doc {target.doc_id} cannot be fetched directly: GDOCS_SCRAPER_DIR is not set. "
            "Use Tier B (OpenCode MCP -> amy-docs pack-gdoc --input -).",
            needs_mcp=True,
        )

    root = Path(resolved_dir)
    if not root.is_dir():
        raise GDocsNotFoundError(
            f"Configured GDOCS_SCRAPER_DIR does not exist: {root}. "
            "Use Tier B (OpenCode MCP -> amy-docs pack-gdoc --input -).",
            needs_mcp=True,
        )

    doc_dir = root / target.doc_id
    flat_md = root / f"{target.doc_id}.md"

    # Support optional scraper `index.json` mapping doc_id -> relative dir or markdown path.
    if not doc_dir.is_dir() and not flat_md.is_file():
        index_data = _read_json_if_exists(root / "index.json")
        if isinstance(index_data, dict):
            mapped = index_data.get(target.doc_id) or index_data.get(target.document_id)
            if isinstance(mapped, str) and mapped.strip():
                candidate = (root / mapped).resolve()
                try:
                    candidate.relative_to(root.resolve())
                except ValueError:
                    candidate = root / "_invalid"
                if candidate.is_dir():
                    doc_dir = candidate
                elif candidate.is_file():
                    flat_md = candidate

    if doc_dir.is_dir():
        meta = _read_json_if_exists(doc_dir / "metadata.json")
        if meta is None:
            meta = _read_json_if_exists(doc_dir / "meta.json")
        meta_dict: dict[str, Any] = meta if isinstance(meta, dict) else {}

        tabs_data: list[dict[str, str]] = []
        tabs_dir = doc_dir / "tabs"
        if tabs_dir.is_dir():
            for md_file in sorted(tabs_dir.glob("*.md")):
                tabs_data.append(
                    {"name": md_file.stem, "markdown": md_file.read_text(encoding="utf-8")}
                )
        elif isinstance(meta_dict.get("tabs"), list):
            for entry in meta_dict["tabs"]:
                if isinstance(entry, dict):
                    if "markdown" in entry:
                        tabs_data.append(
                            {
                                "name": str(entry.get("name") or "Main"),
                                "markdown": str(entry["markdown"]),
                            }
                        )
                    elif "file" in entry and (doc_dir / str(entry["file"])).is_file():
                        tab_file = doc_dir / str(entry["file"])
                        tabs_data.append(
                            {
                                "name": str(entry.get("name") or tab_file.stem),
                                "markdown": tab_file.read_text(encoding="utf-8"),
                            }
                        )

        doc_md_file = doc_dir / "document.md"
        if not doc_md_file.is_file():
            doc_md_file = doc_dir / f"{target.doc_id}.md"
        fallback_md = doc_md_file.read_text(encoding="utf-8") if doc_md_file.is_file() else ""

        if not tabs_data and not fallback_md.strip():
            raise GDocsNotFoundError(
                f"Scraper folder {doc_dir} has no document.md or tabs/*.md",
                needs_mcp=True,
            )

        raw_comments = _read_json_if_exists(doc_dir / "comments.json")
        payload = {
            "doc_id": target.doc_id,
            "url": meta_dict.get("url") or target.canonical_url,
            "title": meta_dict.get("title") or f"Google Doc {target.doc_id}",
            "author": meta_dict.get("author") or "unknown",
            "revision_id": meta_dict.get("revision_id") or meta_dict.get("version") or "scraper",
            "current_tab": meta_dict.get("current_tab"),
            "tabs": tabs_data,
            "markdown": fallback_md,
            "comments": raw_comments if isinstance(raw_comments, list) else [],
            "tags": meta_dict.get("tags") if isinstance(meta_dict.get("tags"), list) else [],
        }
        return pack_gdoc_payload(payload)

    if flat_md.is_file():
        meta = _read_json_if_exists(flat_md.with_suffix(".meta.json"))
        meta_dict = meta if isinstance(meta, dict) else {}
        raw_comments = _read_json_if_exists(flat_md.with_suffix(".comments.json"))
        md_text = flat_md.read_text(encoding="utf-8")
        inferred_title = meta_dict.get("title")
        if not inferred_title:
            for line in md_text.splitlines():
                if line.strip().startswith("# "):
                    inferred_title = line.strip()[2:].strip()
                    break
        payload = {
            "doc_id": target.doc_id,
            "url": meta_dict.get("url") or target.canonical_url,
            "title": inferred_title or f"Google Doc {target.doc_id}",
            "author": meta_dict.get("author") or "unknown",
            "revision_id": meta_dict.get("revision_id") or meta_dict.get("version") or "scraper",
            "current_tab": meta_dict.get("current_tab"),
            "markdown": md_text,
            "comments": raw_comments if isinstance(raw_comments, list) else [],
            "tags": meta_dict.get("tags") if isinstance(meta_dict.get("tags"), list) else [],
        }
        return pack_gdoc_payload(payload)

    raise GDocsNotFoundError(
        f"Google Doc {target.doc_id} not found in scraper directory {root}. "
        "Use Tier B (OpenCode MCP -> amy-docs pack-gdoc --input -).",
        needs_mcp=True,
    )
