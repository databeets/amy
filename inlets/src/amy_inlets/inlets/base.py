"""Shared inlet protocol, glob matching, and zero-dependency HTTP helpers."""

from __future__ import annotations

import contextlib
import json
import re
import urllib.error
import urllib.request
from collections.abc import Mapping
from datetime import datetime
from functools import lru_cache
from typing import Any, Protocol

from amy_inlets.models import InletItem

DEFAULT_USER_AGENT = "amy-inlets/0.2.0"


class Inlet(Protocol):
    """Protocol implemented by all polling inlets."""

    name: str

    def poll(self, now: datetime | None = None) -> list[InletItem]:
        """Collect normalized signal items ready for idempotent publishing."""
        ...


class HttpError(Exception):
    """Raised on HTTP transport or non-2xx API responses."""

    def __init__(self, message: str, *, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def http_get_bytes(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 15.0,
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
    timeout: float = 15.0,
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


def _compile_segment(segment: str) -> str:
    out: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch == "[":
            j = i + 1
            if j < n and segment[j] in ("!", "^"):
                j += 1
            if j < n and segment[j] == "]":
                j += 1
            while j < n and segment[j] != "]":
                j += 1
            if j < n:
                body = segment[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = j
            else:
                out.append(re.escape(ch))
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out)


@lru_cache(maxsize=256)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    clean = pattern.strip().lstrip("/")
    if clean.startswith("./"):
        clean = clean[2:]
    parts = [p for p in clean.split("/") if p != ""]
    if not parts:
        return re.compile(r"^$")

    regex_parts: list[str] = ["^"]
    idx = 0
    while idx < len(parts):
        seg = parts[idx]
        is_last = idx == len(parts) - 1
        if seg == "**":
            if is_last:
                if idx > 0:
                    # Previous segment didn't add trailing slash yet; handled below.
                    regex_parts.append(".*")
                else:
                    regex_parts.append(".*")
            else:
                regex_parts.append("(?:[^/]+/)*")
        else:
            regex_parts.append(_compile_segment(seg))
            if not is_last:
                next_seg = parts[idx + 1]
                if next_seg == "**" and idx + 1 == len(parts) - 1:
                    regex_parts.append("(?:/.*)?")
                    break
                regex_parts.append("/")
        idx += 1

    regex_parts.append("$")
    return re.compile("".join(regex_parts))


def glob_match(path: str, pattern: str) -> bool:
    """Match a POSIX relative path against a glob supporting `**` recursive segments."""
    norm = path.replace("\\", "/").lstrip("/")
    if norm.startswith("./"):
        norm = norm[2:]
    return _compile_glob(pattern).fullmatch(norm) is not None
