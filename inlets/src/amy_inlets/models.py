"""Core normalized data models and Kaban-safe text sanitization helpers."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_MULTI_SPACE = re.compile(r"\s+")
_MULTI_BLANK_LINES = re.compile(r"\n{3,}")


def sanitize_single_line(text: str, *, max_len: int = 240, fallback: str = "(untitled)") -> str:
    """Normalize text into a clean single-line string safe for Kaban card titles and refs."""
    cleaned_chars: list[str] = []
    for ch in text:
        if ch in ("\u2028", "\u2029") or unicodedata.category(ch) == "Cc":
            cleaned_chars.append(" ")
        else:
            cleaned_chars.append(ch)
    collapsed = _MULTI_SPACE.sub(" ", "".join(cleaned_chars)).strip()
    if not collapsed:
        return fallback
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max(1, max_len - 3)].rstrip() + "..."


def sanitize_body(text: str, *, max_chars: int = 60_000) -> str:
    """Normalize multiline text so it complies with Kaban's body character rules.

    Keeps tabs and newlines while stripping other C0/C1 control characters and
    unicode line/paragraph separators that Kaban rejects.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned_chars: list[str] = []
    for ch in normalized:
        if ch in ("\n", "\t"):
            cleaned_chars.append(ch)
        elif ch in ("\u2028", "\u2029"):
            cleaned_chars.append("\n")
        elif unicodedata.category(ch) == "Cc":
            continue
        else:
            cleaned_chars.append(ch)
    result = _MULTI_BLANK_LINES.sub("\n\n", "".join(cleaned_chars)).strip()
    if len(result) > max_chars:
        suffix = "\n\n[... truncated ...]"
        result = result[: max(1, max_chars - len(suffix))].rstrip() + suffix
    return result


@dataclass(frozen=True, kw_only=True)
class InletItem:
    """Normalized signal emitted by an inlet before deduplication and creation."""

    external_ref: str
    board: str
    title: str
    body: str = ""
    lane: str | None = None
    source: str | None = None
    type: str | None = None
    goal: str | None = None
    impact: int | None = None
    urgency: int | None = None
    repo: str | None = None
    change: str | None = None
    start_date: str | None = None
    due_date: str | None = None
    parent_id: str | None = None
    inlet: str = ""


@dataclass(frozen=True)
class InletRunStats:
    """Summary of one inlet poll execution."""

    inlet: str
    items_seen: int = 0
    cards_created: int = 0
    cards_skipped_local: int = 0
    cards_skipped_remote: int = 0
    dry_run_would_create: int = 0
    errors: int = 0
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.errors == 0
