"""Shared adapter models, errors, and zero-dependency HTTP helpers."""

from __future__ import annotations

import contextlib
import json
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from amy_docs import __version__
from amy_docs.contract import CommentItem

DEFAULT_USER_AGENT = f"amy-docs/{__version__}"

HttpGetter = Callable[[str, dict[str, str], float], Any]


class AdapterError(RuntimeError):
    """Raised when parsing a source URL or fetching from an external source fails."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        needs_mcp: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.needs_mcp = needs_mcp


class HttpError(AdapterError):
    """Raised on HTTP transport or non-2xx API responses."""

    def __init__(self, message: str, *, status: int | None = None, body: str = "") -> None:
        super().__init__(message, status=status)
        self.body = body


@dataclass(frozen=True)
class FetchedTab:
    """Single tab inside a multi-tab document (e.g. Google Docs)."""

    name: str
    slug: str
    markdown: str


@dataclass(frozen=True)
class ChildRef:
    """Related sub-page, sibling page, or linked reference discovered by an adapter."""

    document_id: str
    title: str
    url: str
    version: str | None = None
    markdown: str | None = None
    relation: str = "reference"


@dataclass(frozen=True)
class FetchedDocument:
    """Normalized document snapshot returned by every source adapter."""

    document_id: str
    source_type: str
    url: str
    title: str
    author: str
    revision_id: str
    markdown: str
    comments: tuple[CommentItem, ...] = ()
    tabs: tuple[FetchedTab, ...] = ()
    current_tab: str | None = None
    related_refs: tuple[ChildRef, ...] = ()
    tags: tuple[str, ...] = ()


def http_get_bytes(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 20.0,
) -> bytes:
    """Perform a read-only HTTP GET request using stdlib urllib."""
    req_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            data: bytes = resp.read()
            if not 200 <= status < 300:
                raise HttpError(f"GET {url} failed with HTTP {status}", status=status)
            return data
    except urllib.error.HTTPError as exc:
        raw_err = ""
        with contextlib.suppress(OSError):
            raw_err = exc.read(1024).decode("utf-8", errors="replace")
        raise HttpError(
            f"GET {url} failed with HTTP {exc.code}", status=exc.code, body=raw_err
        ) from None
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise HttpError(f"GET {url} failed: {exc}") from None


def http_get_json(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 20.0,
) -> Any:
    """Perform a read-only HTTP GET request and parse JSON."""
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    raw = http_get_bytes(url, headers=req_headers, timeout=timeout)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise HttpError(f"GET {url} returned invalid JSON: {exc}") from None
