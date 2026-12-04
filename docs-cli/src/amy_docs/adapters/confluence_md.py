"""Zero-dependency Confluence storage XHTML -> Markdown converter using `html.parser`."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

_WS_RUN_RE = re.compile(r"[ \t\r\n]+")
_RAW_TAGS = frozenset({"pre", "ac:plain-text-body"})
_CONTAINER_IGNORE_WS = frozenset(
    {
        "ul",
        "ol",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "ac:structured-macro",
        "ac:task-list",
        "ac:task",
        "ac:link",
    }
)


@dataclass
class _Frame:
    tag: str
    attrs: dict[str, str]
    parts: list[Any] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _ListEntry:
    marker_kind: str  # "ul" | "ol" | "task"
    checked: bool
    text: str


@dataclass(frozen=True)
class _TableCell:
    is_header: bool
    text: str


@dataclass(frozen=True)
class _TableRow:
    cells: tuple[_TableCell, ...]


@dataclass(frozen=True)
class _MacroParam:
    name: str
    value: str


@dataclass(frozen=True)
class _MacroBody:
    kind: str  # "plain" | "rich"
    text: str


def _normalize_inline_ws(text: str) -> str:
    return _WS_RUN_RE.sub(" ", text)


def _join_inline(parts: list[Any]) -> str:
    out: list[str] = []
    for part in parts:
        if isinstance(part, str):
            out.append(part)
    return "".join(out)


def _join_blocks(parts: list[Any]) -> str:
    """Join mixed inline strings and block strings into clean Markdown paragraphs."""
    blocks: list[str] = []
    inline_buf: list[str] = []

    def flush_inline() -> None:
        if not inline_buf:
            return
        text = "".join(inline_buf).strip()
        inline_buf.clear()
        if text:
            blocks.append(text)

    for part in parts:
        if isinstance(part, str):
            if part.startswith("\x00BLOCK:"):
                flush_inline()
                blk = part[len("\x00BLOCK:") :].strip()
                if blk:
                    blocks.append(blk)
            else:
                inline_buf.append(part)
    flush_inline()
    return "\n\n".join(blocks)


def _wrap_block(md: str) -> str:
    cleaned = md.strip()
    if not cleaned:
        return ""
    return "\x00BLOCK:" + cleaned


def _format_code_inline(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    if "`" in cleaned:
        return f"`` {cleaned} ``"
    return f"`{cleaned}`"


def _format_fenced_code(code: str, *, lang: str = "", title: str = "") -> str:
    body = code.strip("\r\n")
    fence = "````" if "```" in body else "```"
    header = f"**{title}**\n\n" if title else ""
    return f"{header}{fence}{lang}\n{body}\n{fence}"


def _format_blockquote(text: str) -> str:
    lines = text.strip().splitlines()
    if not lines:
        return ""
    return "\n".join(f"> {line}" if line.strip() else ">" for line in lines)


def _format_callout(kind: str, title: str, body: str) -> str:
    label = kind.upper()
    head = f"> **{label} — {title}**:" if title else f"> **{label}**:"
    body_clean = body.strip()
    if not body_clean:
        return head
    quoted_lines = [f"> {line}" if line.strip() else ">" for line in body_clean.splitlines()]
    return "\n".join([head, *quoted_lines])


def _format_list(items: list[_ListEntry], ordered: bool) -> str:
    lines: list[str] = []
    for idx, item in enumerate(items, start=1):
        if item.marker_kind == "task":
            prefix = "- [x] " if item.checked else "- [ ] "
            indent = "  "
        elif ordered:
            prefix = f"{idx}. "
            indent = " " * len(prefix)
        else:
            prefix = "- "
            indent = "  "
        item_lines = item.text.strip().splitlines() or [""]
        lines.append(f"{prefix}{item_lines[0]}")
        for sub_line in item_lines[1:]:
            lines.append(f"{indent}{sub_line}" if sub_line.strip() else "")
    return "\n".join(lines).rstrip()


def _format_table(rows: list[_TableRow]) -> str:
    if not rows:
        return ""
    col_count = max(len(r.cells) for r in rows)
    if col_count == 0:
        return ""

    def pad_row(cells: tuple[_TableCell, ...]) -> list[str]:
        rendered: list[str] = []
        for c in cells:
            cell_txt = c.text.strip().replace("|", "\\|")
            cell_txt = re.sub(r"\n{2,}", "<br>", cell_txt).replace("\n", " ").strip()
            rendered.append(cell_txt)
        while len(rendered) < col_count:
            rendered.append("")
        return rendered

    header_row = pad_row(rows[0].cells)
    sep_row = ["---"] * col_count
    lines = [
        "| " + " | ".join(header_row) + " |",
        "| " + " | ".join(sep_row) + " |",
    ]
    for row in rows[1:]:
        lines.append("| " + " | ".join(pad_row(row.cells)) + " |")
    return "\n".join(lines)


class _ConfluenceHtmlParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[_Frame] = [_Frame(tag="__root__", attrs={})]

    def _in_raw(self) -> bool:
        return any(f.tag in _RAW_TAGS for f in self.stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag_l == "br":
            self.stack[-1].parts.append("\n" if self._in_raw() else "  \n")
            return
        if tag_l == "hr":
            self.stack[-1].parts.append(_wrap_block("---"))
            return
        if tag_l == "img":
            alt = attr_map.get("alt", "").strip()
            src = attr_map.get("src", "").strip()
            if src:
                self.stack[-1].parts.append(f"![{alt}]({src})")
            elif alt:
                self.stack[-1].parts.append(alt)
            return
        if tag_l == "ri:page":
            # Self-closing or empty element inside ac:link.
            parent = self.stack[-1]
            if parent.tag == "ac:link":
                title = attr_map.get("ri:content-title", "").strip()
                space = attr_map.get("ri:space-key", "").strip()
                parent.meta["page_title"] = f"{space}:{title}" if space and title else title
            return
        if tag_l == "ri:user":
            parent = self.stack[-1]
            user = (
                attr_map.get("ri:username")
                or attr_map.get("ri:userkey")
                or attr_map.get("ri:account-id")
                or "user"
            ).strip()
            if parent.tag == "ac:link":
                parent.meta["user"] = user
            else:
                parent.parts.append(f"@{user}")
            return

        self.stack.append(_Frame(tag=tag_l, attrs=attr_map))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        self.handle_starttag(tag_l, attrs)
        if tag_l not in ("br", "hr", "img", "ri:page", "ri:user"):
            self.handle_endtag(tag_l)

    def handle_data(self, data: str) -> None:
        if not data:
            return
        top = self.stack[-1]
        if self._in_raw():
            top.parts.append(data)
            return
        if top.tag in _CONTAINER_IGNORE_WS and not data.strip():
            return
        top.parts.append(_normalize_inline_ws(data))

    def unknown_decl(self, data: str) -> None:
        if data.startswith("CDATA["):
            self.stack[-1].parts.append(data[len("CDATA[") :])

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in ("br", "hr", "img", "ri:page", "ri:user"):
            return

        match_idx = -1
        for idx in range(len(self.stack) - 1, 0, -1):
            if self.stack[idx].tag == tag_l:
                match_idx = idx
                break
        if match_idx == -1:
            return

        while len(self.stack) > match_idx:
            frame = self.stack.pop()
            self._close_frame(frame)

    def _close_frame(self, frame: _Frame) -> None:
        parent = self.stack[-1]
        tag = frame.tag

        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(tag[1])
            text = _join_inline(frame.parts).strip()
            if text:
                parent.parts.append(_wrap_block(f"{'#' * level} {text}"))
            return

        if tag in ("p", "div"):
            text = _join_blocks(frame.parts)
            if text:
                parent.parts.append(_wrap_block(text))
            return

        if tag in ("strong", "b"):
            text = _join_inline(frame.parts).strip()
            if text:
                parent.parts.append(f"**{text}**")
            return

        if tag in ("em", "i"):
            text = _join_inline(frame.parts).strip()
            if text:
                parent.parts.append(f"*{text}*")
            return

        if tag in ("del", "s", "strike"):
            text = _join_inline(frame.parts).strip()
            if text:
                parent.parts.append(f"~~{text}~~")
            return

        if tag in ("code", "tt"):
            text = _join_inline(frame.parts)
            if any(f.tag == "pre" for f in self.stack):
                parent.parts.append(text)
            else:
                code = _format_code_inline(text)
                if code:
                    parent.parts.append(code)
            return

        if tag == "pre":
            raw = "".join(p for p in frame.parts if isinstance(p, str))
            parent.parts.append(_wrap_block(_format_fenced_code(raw)))
            return

        if tag == "blockquote":
            body = _join_blocks(frame.parts)
            if body:
                parent.parts.append(_wrap_block(_format_blockquote(body)))
            return

        if tag == "a":
            href = frame.attrs.get("href", "").strip()
            label = _join_inline(frame.parts).strip()
            if href and label:
                parent.parts.append(f"[{label}]({href})")
            elif href:
                parent.parts.append(f"<{href}>")
            elif label:
                parent.parts.append(label)
            return

        if tag == "li":
            text = _join_blocks(frame.parts)
            parent.parts.append(_ListEntry(marker_kind="ul", checked=False, text=text))
            return

        if tag in ("ul", "ol"):
            items = [p for p in frame.parts if isinstance(p, _ListEntry)]
            if items:
                rendered = _format_list(items, ordered=(tag == "ol"))
                parent.parts.append(_wrap_block(rendered))
            return

        if tag == "ac:task-status":
            parent.meta["status"] = _join_inline(frame.parts).strip().lower()
            return

        if tag == "ac:task-body":
            parent.meta["body"] = _join_blocks(frame.parts)
            return

        if tag == "ac:task":
            checked = frame.meta.get("status") == "complete"
            body = str(frame.meta.get("body") or _join_blocks(frame.parts))
            parent.parts.append(_ListEntry(marker_kind="task", checked=checked, text=body))
            return

        if tag == "ac:task-list":
            items = [p for p in frame.parts if isinstance(p, _ListEntry)]
            if items:
                parent.parts.append(_wrap_block(_format_list(items, ordered=False)))
            return

        if tag in ("th", "td"):
            text = _join_blocks(frame.parts)
            parent.parts.append(_TableCell(is_header=(tag == "th"), text=text))
            return

        if tag == "tr":
            cells = tuple(p for p in frame.parts if isinstance(p, _TableCell))
            if cells:
                parent.parts.append(_TableRow(cells=cells))
            return

        if tag in ("thead", "tbody", "tfoot"):
            for item in frame.parts:
                if isinstance(item, _TableRow):
                    parent.parts.append(item)
            return

        if tag == "table":
            rows = [p for p in frame.parts if isinstance(p, _TableRow)]
            if rows:
                parent.parts.append(_wrap_block(_format_table(rows)))
            return

        if tag == "ac:parameter":
            name = frame.attrs.get("ac:name", "").strip()
            val = _join_inline(frame.parts).strip()
            if name:
                parent.parts.append(_MacroParam(name=name, value=val))
            return

        if tag == "ac:plain-text-body":
            raw = "".join(p for p in frame.parts if isinstance(p, str))
            parent.parts.append(_MacroBody(kind="plain", text=raw))
            return

        if tag == "ac:rich-text-body":
            rich = _join_blocks(frame.parts)
            parent.parts.append(_MacroBody(kind="rich", text=rich))
            return

        if tag == "ac:structured-macro":
            macro_name = frame.attrs.get("ac:name", "").strip().lower()
            params: dict[str, str] = {}
            plain_body = ""
            rich_body = ""
            for p in frame.parts:
                if isinstance(p, _MacroParam):
                    params[p.name] = p.value
                elif isinstance(p, _MacroBody):
                    if p.kind == "plain":
                        plain_body = p.text
                    else:
                        rich_body = p.text

            if macro_name == "code":
                lang = params.get("language", "").strip()
                title = params.get("title", "").strip()
                body = plain_body if plain_body else rich_body
                parent.parts.append(_wrap_block(_format_fenced_code(body, lang=lang, title=title)))
                return

            if macro_name in ("info", "note", "warning", "tip"):
                title = params.get("title", "").strip()
                body = rich_body if rich_body else plain_body
                parent.parts.append(_wrap_block(_format_callout(macro_name, title, body)))
                return

            if macro_name == "jira":
                key = params.get("key", "").strip()
                server = params.get("server", "").strip().rstrip("/")
                jql = params.get("jqlQuery", "").strip()
                if key and server.startswith(("http://", "https://")):
                    parent.parts.append(f"[{key}]({server}/browse/{key})")
                elif key:
                    parent.parts.append(f"`{key}`")
                elif jql:
                    parent.parts.append(f"`Jira JQL: {jql}`")
                return

            if macro_name == "status":
                title = params.get("title", "").strip()
                if title:
                    parent.parts.append(f"[{title}]")
                return

            if macro_name in ("toc", "anchor"):
                return

            # Generic fallback for expand / panel / unknown macros: keep content cleanly.
            title = params.get("title", "").strip()
            body = rich_body if rich_body else plain_body
            if title and body:
                parent.parts.append(_wrap_block(f"**{title}**\n\n{body}"))
            elif body:
                parent.parts.append(_wrap_block(body))
            elif title:
                parent.parts.append(_wrap_block(f"**{title}**"))
            return

        if tag in ("ac:plain-text-link-body", "ac:link-body"):
            parent.meta["link_label"] = _join_inline(frame.parts).strip()
            return

        if tag == "ac:link":
            label = str(frame.meta.get("link_label") or "").strip()
            page_title = str(frame.meta.get("page_title") or "").strip()
            user = str(frame.meta.get("user") or "").strip()
            if user:
                parent.parts.append(f"@{label or user}")
            elif label and page_title:
                rendered = label if label == page_title else f"{label} ({page_title})"
                parent.parts.append(f"[{rendered}]")
            elif label or page_title:
                parent.parts.append(f"[{label or page_title}]")
            return

        # Pass through unknown wrapper elements.
        for item in frame.parts:
            parent.parts.append(item)

    def render(self) -> str:
        while len(self.stack) > 1:
            self._close_frame(self.stack.pop())
        md = _join_blocks(self.stack[0].parts).strip()
        return (md + "\n") if md else ""


def confluence_storage_to_markdown(xhtml: str) -> str:
    """Convert Confluence storage XHTML into clean Markdown."""
    if not xhtml or not xhtml.strip():
        return ""
    parser = _ConfluenceHtmlParser()
    parser.feed(xhtml)
    parser.close()
    return parser.render()
