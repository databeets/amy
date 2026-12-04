"""Deterministic Confluence REST API document, comments, and context adapter."""

from __future__ import annotations

import base64
import os
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

from amy_docs.adapters.base import (
    AdapterError,
    ChildRef,
    FetchedDocument,
    HttpError,
    HttpGetter,
    http_get_json,
)
from amy_docs.adapters.confluence_md import confluence_storage_to_markdown
from amy_docs.contract import CommentItem, CommentReply

_PAGES_PATH_RE = re.compile(r"/pages/(\d+)(?:/|$)")
_CONTENT_PATH_RE = re.compile(r"/rest/api/content/(\d+)(?:/|$)")


@dataclass(frozen=True)
class ConfluenceTarget:
    """Parsed Confluence page reference."""

    page_id: str
    base_url: str
    canonical_url: str
    document_id: str


def _infer_confluence_base(url: str) -> str:
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    if parts.path.startswith("/wiki/") or parts.path == "/wiki":
        return f"{origin}/wiki"
    return origin


def parse_confluence_url(url: str, *, base_url: str | None = None) -> ConfluenceTarget:
    """Parse `/pages/<page_id>` or `?pageId=<id>` Confluence URLs."""
    cleaned = url.strip()
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise AdapterError(f"Invalid Confluence URL: {url!r}")

    page_id: str | None = None
    m = _PAGES_PATH_RE.search(parts.path)
    if m is not None:
        page_id = m.group(1)
    else:
        cm = _CONTENT_PATH_RE.search(parts.path)
        if cm is not None:
            page_id = cm.group(1)
        else:
            qs = parse_qs(parts.query)
            raw_ids = qs.get("pageId")
            if raw_ids and raw_ids[0].strip().isdigit():
                page_id = raw_ids[0].strip()

    if not page_id:
        raise AdapterError(
            f"Confluence URL must include /pages/<page_id> or ?pageId=<id>, got {url!r}"
        )

    env_base = os.environ.get("CONFLUENCE_BASE_URL", "").strip()
    resolved_base = (base_url or env_base or _infer_confluence_base(cleaned)).rstrip("/")
    return ConfluenceTarget(
        page_id=page_id,
        base_url=resolved_base,
        canonical_url=cleaned,
        document_id=f"confluence:{page_id}",
    )


class ConfluenceClient:
    """Read-only Confluence REST API client."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str | None = None,
        email: str | None = None,
        timeout: float = 20.0,
        getter: HttpGetter | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token if token is not None else os.environ.get("CONFLUENCE_TOKEN", "").strip()
        self._email = email if email is not None else os.environ.get("CONFLUENCE_EMAIL", "").strip()
        self.timeout = timeout
        self._getter = getter

    def _auth_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if self._token and self._email:
            raw = f"{self._email}:{self._token}".encode()
            encoded = base64.b64encode(raw).decode("ascii")
            headers["Authorization"] = f"Basic {encoded}"
        elif self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        clean_path = path if path.startswith("/") else f"/{path}"
        if params:
            query = urlencode({k: str(v) for k, v in params.items() if v is not None})
            if query:
                clean_path = f"{clean_path}?{query}"
        url = f"{self.base_url}{clean_path}"
        headers = self._auth_headers()
        try:
            if self._getter is not None:
                return self._getter(url, headers, self.timeout)
            return http_get_json(url, headers=headers, timeout=self.timeout)
        except HttpError as exc:
            raise AdapterError(f"Confluence API request failed: {exc}", status=exc.status) from None


def _build_webui_url(base_url: str, item: dict[str, Any], page_id: str) -> str:
    links = item.get("_links")
    if isinstance(links, dict):
        base_link = str(links.get("base") or base_url).rstrip("/") + "/"
        webui = str(links.get("webui") or "").lstrip("/")
        if webui:
            return urljoin(base_link, webui)
    return f"{base_url.rstrip('/')}/pages/{page_id}"


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _extract_author(obj: dict[str, Any]) -> str:
    history = _as_dict(obj.get("history"))
    created_by = _as_dict(history.get("createdBy"))
    name = (
        created_by.get("displayName") or created_by.get("username") or created_by.get("accountId")
    )
    if name:
        return str(name)
    version = _as_dict(obj.get("version"))
    by = _as_dict(version.get("by"))
    name = by.get("displayName") or by.get("username") or by.get("accountId")
    if name:
        return str(name)
    return "unknown"


def _extract_time(obj: dict[str, Any]) -> str:
    history = _as_dict(obj.get("history"))
    if history.get("createdDate"):
        return str(history["createdDate"])
    version = _as_dict(obj.get("version"))
    if version.get("when"):
        return str(version["when"])
    return ""


def _normalize_confluence_comments(raw_results: list[dict[str, Any]]) -> tuple[CommentItem, ...]:
    comment_ids = {str(c.get("id")) for c in raw_results if c.get("id") is not None}
    replies_by_parent: dict[str, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []

    for item in raw_results:
        cid = str(item.get("id") or "")
        parent_comment_id: str | None = None
        ext = _as_dict(item.get("extensions"))
        if ext.get("parentCommentId") is not None:
            cand = str(ext["parentCommentId"])
            if cand in comment_ids and cand != cid:
                parent_comment_id = cand
        if parent_comment_id is None:
            ancestors = item.get("ancestors")
            if isinstance(ancestors, list):
                for anc in reversed(ancestors):
                    if isinstance(anc, dict) and anc.get("id") is not None:
                        cand = str(anc["id"])
                        if cand in comment_ids and cand != cid:
                            parent_comment_id = cand
                            break
        if parent_comment_id is not None:
            replies_by_parent.setdefault(parent_comment_id, []).append(item)
        else:
            roots.append(item)

    items: list[CommentItem] = []
    for root in sorted(roots, key=lambda c: (_extract_time(c), str(c.get("id") or ""))):
        cid = str(root.get("id") or "unknown")
        ext = _as_dict(root.get("extensions"))
        inline_props = _as_dict(ext.get("inlineProperties"))
        resolution = _as_dict(ext.get("resolution"))
        location_type = str(ext.get("location") or "").strip() or None
        anchor = inline_props.get("originalSelection")
        anchor_quote = str(anchor).strip() if isinstance(anchor, str) and anchor.strip() else None
        resolved = str(resolution.get("status") or "").lower() == "resolved"

        storage = _as_dict(_as_dict(root.get("body")).get("storage")).get("value") or ""
        body_md = confluence_storage_to_markdown(str(storage)).strip()

        reply_objs: list[CommentReply] = []
        child_list = sorted(
            replies_by_parent.get(cid, []),
            key=lambda c: (_extract_time(c), str(c.get("id") or "")),
        )
        for child in child_list:
            c_storage = _as_dict(_as_dict(child.get("body")).get("storage")).get("value") or ""
            c_md = confluence_storage_to_markdown(str(c_storage)).strip()
            reply_objs.append(
                CommentReply(
                    author=_extract_author(child),
                    time=_extract_time(child),
                    body=c_md,
                )
            )

        items.append(
            CommentItem(
                comment_id=f"conf-{cid}",
                author=_extract_author(root),
                time=_extract_time(root),
                body=body_md,
                anchor_quote=anchor_quote,
                location=location_type,
                resolved=resolved,
                replies=tuple(reply_objs),
            )
        )

    return tuple(items)


def fetch_confluence_document(
    url: str,
    *,
    base_url: str | None = None,
    token: str | None = None,
    email: str | None = None,
    getter: HttpGetter | None = None,
) -> FetchedDocument:
    """Fetch a Confluence page, comments, and child/sibling context references."""
    target = parse_confluence_url(url, base_url=base_url)
    client = ConfluenceClient(
        base_url=target.base_url,
        token=token,
        email=email,
        getter=getter,
    )

    page = client.get_json(
        f"/rest/api/content/{quote(target.page_id, safe='')}",
        {"expand": "body.storage,version,space,ancestors,history.createdBy,children.page"},
    )
    if not isinstance(page, dict):
        raise AdapterError(f"Unexpected Confluence page payload for {target.page_id}")

    title = str(page.get("title") or f"Confluence Page {target.page_id}")
    version_obj = _as_dict(page.get("version"))
    version_num = version_obj.get("number")
    revision_id = str(version_num) if version_num is not None else "1"
    author = _extract_author(page)
    canonical_url = _build_webui_url(target.base_url, page, target.page_id)

    storage_html = str(_as_dict(_as_dict(page.get("body")).get("storage")).get("value") or "")
    body_md = confluence_storage_to_markdown(storage_html)
    if body_md and not body_md.lstrip().startswith("# "):
        markdown = f"# {title}\n\n{body_md}"
    elif body_md:
        markdown = body_md
    else:
        markdown = f"# {title}\n"

    # Fetch comments (inline + footer).
    comments: tuple[CommentItem, ...] = ()
    try:
        comments_payload = client.get_json(
            f"/rest/api/content/{quote(target.page_id, safe='')}/child/comment",
            {
                "expand": (
                    "body.storage,version,extensions.inlineProperties,"
                    "extensions.resolution,history.createdBy,ancestors"
                ),
                "depth": "all",
                "limit": 100,
            },
        )
        if isinstance(comments_payload, dict) and isinstance(comments_payload.get("results"), list):
            raw_comments = [r for r in comments_payload["results"] if isinstance(r, dict)]
            comments = _normalize_confluence_comments(raw_comments)
    except AdapterError:
        comments = ()

    # Collect child sub-pages and sibling pages for context/.
    related_refs: list[ChildRef] = []
    seen_ref_ids: set[str] = {target.document_id}

    def add_ref(item: dict[str, Any], relation: str) -> None:
        cid = item.get("id")
        if cid is None:
            return
        cid_str = str(cid)
        doc_id = f"confluence:{cid_str}"
        if doc_id in seen_ref_ids:
            return
        seen_ref_ids.add(doc_id)
        c_title = str(item.get("title") or f"Confluence Page {cid_str}")
        c_ver_obj = _as_dict(item.get("version"))
        c_ver = str(c_ver_obj["number"]) if c_ver_obj.get("number") is not None else None
        c_url = _build_webui_url(target.base_url, item, cid_str)
        related_refs.append(
            ChildRef(
                document_id=doc_id,
                title=c_title,
                url=c_url,
                version=c_ver,
                relation=relation,
            )
        )

    children_obj = _as_dict(_as_dict(page.get("children")).get("page"))
    if isinstance(children_obj.get("results"), list):
        for child in children_obj["results"]:
            if isinstance(child, dict):
                add_ref(child, "child")
    else:
        try:
            child_payload = client.get_json(
                f"/rest/api/content/{quote(target.page_id, safe='')}/child/page",
                {"expand": "version", "limit": 25},
            )
            if isinstance(child_payload, dict) and isinstance(child_payload.get("results"), list):
                for child in child_payload["results"]:
                    if isinstance(child, dict):
                        add_ref(child, "child")
        except AdapterError:
            pass

    ancestors = page.get("ancestors")
    if isinstance(ancestors, list) and ancestors:
        parent_obj = ancestors[-1]
        if isinstance(parent_obj, dict) and parent_obj.get("id") is not None:
            parent_id = str(parent_obj["id"])
            try:
                sib_payload = client.get_json(
                    f"/rest/api/content/{quote(parent_id, safe='')}/child/page",
                    {"expand": "version", "limit": 25},
                )
                if isinstance(sib_payload, dict) and isinstance(sib_payload.get("results"), list):
                    for sib in sib_payload["results"]:
                        if isinstance(sib, dict):
                            add_ref(sib, "sibling")
            except AdapterError:
                pass

    tags: tuple[str, ...] = ()
    space = page.get("space")
    if isinstance(space, dict) and space.get("key"):
        tags = (f"space:{str(space['key']).lower()}",)

    return FetchedDocument(
        document_id=target.document_id,
        source_type="confluence",
        url=canonical_url,
        title=title,
        author=author,
        revision_id=revision_id,
        markdown=markdown if markdown.endswith("\n") else markdown + "\n",
        comments=comments,
        related_refs=tuple(related_refs),
        tags=tags,
    )
