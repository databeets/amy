"""Deterministic paragraph-level 3-way merge and section-by-section Patch Change List."""

from __future__ import annotations

import difflib
import re
from collections.abc import Sequence
from dataclasses import dataclass

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")


@dataclass(frozen=True)
class PatchChangeItem:
    """Single `old -> new` change item grouped under its Markdown section."""

    section: str
    kind: str  # "REPLACE" | "INSERT" | "DELETE" | "CONFLICT"
    old_text: str
    new_text: str
    anchor_before: str = ""


@dataclass(frozen=True)
class MergeResult:
    """Output of deterministic paragraph-level 3-way merge."""

    merged_markdown: str
    patch_markdown: str
    auto_merged: int
    conflicts: int
    patch_items: tuple[PatchChangeItem, ...]


def split_markdown_blocks(text: str) -> list[str]:
    """Split Markdown into paragraph/structural blocks while keeping fenced code blocks intact."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    blocks: list[str] = []
    cur: list[str] = []
    in_fence = False
    fence_marker = ""

    def flush() -> None:
        if not cur:
            return
        block = "\n".join(cur).strip("\n")
        cur.clear()
        if block.strip():
            blocks.append(block)

    for line in lines:
        stripped = line.lstrip()
        if not in_fence and (stripped.startswith("```") or stripped.startswith("~~~")):
            in_fence = True
            fence_marker = stripped[:3]
            cur.append(line)
            continue
        if in_fence:
            cur.append(line)
            if stripped.startswith(fence_marker):
                in_fence = False
                fence_marker = ""
            continue
        if not line.strip():
            flush()
        else:
            cur.append(line)
    flush()
    return blocks


def _index_side_ops(
    base_len: int, opcodes: Sequence[tuple[str, int, int, int, int]], side_blocks: list[str]
) -> tuple[dict[int, list[str]], list[tuple[int, int, list[str]]]]:
    """Map `SequenceMatcher` opcodes into insertions before base indices and changed base spans."""
    inserts: dict[int, list[str]] = {}
    spans: list[tuple[int, int, list[str]]] = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        if tag == "insert":
            inserts.setdefault(i1, []).extend(side_blocks[j1:j2])
        else:
            spans.append((i1, i2, side_blocks[j1:j2]))
    _ = base_len
    return inserts, spans


def _reconstruct_slice(
    base_blocks: list[str],
    start: int,
    end: int,
    inserts: dict[int, list[str]],
    spans: list[tuple[int, int, list[str]]],
) -> list[str]:
    """Reconstruct one side's output over base range `[start, end)` (including inner insertions)."""
    out: list[str] = []
    pos = start
    while pos < end:
        if pos > start and pos in inserts:
            out.extend(inserts[pos])
        matched_span = next((s for s in spans if s[0] == pos), None)
        if matched_span is not None:
            s_i1, s_i2, replacement = matched_span
            _ = s_i1
            out.extend(replacement)
            # Include any insertions trapped strictly inside replaced base range.
            for inner in range(pos + 1, min(s_i2, end)):
                if inner in inserts:
                    out.extend(inserts[inner])
            pos = s_i2
        else:
            out.append(base_blocks[pos])
            pos += 1
    return out


def _render_conflict(local_blocks: list[str], remote_blocks: list[str]) -> str:
    local_txt = "\n\n".join(local_blocks).strip()
    remote_txt = "\n\n".join(remote_blocks).strip()
    parts = ["<<<<<<< LOCAL"]
    if local_txt:
        parts.append(local_txt)
    parts.append("=======")
    if remote_txt:
        parts.append(remote_txt)
    parts.append(">>>>>>> REMOTE")
    return "\n".join(parts)


def _merge_block_lists(
    base_blocks: list[str], local_blocks: list[str], remote_blocks: list[str]
) -> tuple[list[str], int, int]:
    """Run deterministic block-level diff3 across `base`, `local`, and `remote`."""
    op_l = difflib.SequenceMatcher(None, base_blocks, local_blocks, autojunk=False).get_opcodes()
    op_r = difflib.SequenceMatcher(None, base_blocks, remote_blocks, autojunk=False).get_opcodes()
    ins_l, spans_l = _index_side_ops(len(base_blocks), op_l, local_blocks)
    ins_r, spans_r = _index_side_ops(len(base_blocks), op_r, remote_blocks)

    merged: list[str] = []
    auto_merged = 0
    conflicts = 0
    n = len(base_blocks)

    def handle_insert(pos: int) -> None:
        nonlocal auto_merged, conflicts
        l_ins = ins_l.get(pos, [])
        r_ins = ins_r.get(pos, [])
        if not l_ins and not r_ins:
            return
        if l_ins == r_ins:
            merged.extend(l_ins)
            auto_merged += 1
        elif not l_ins:
            merged.extend(r_ins)
            auto_merged += 1
        elif not r_ins:
            merged.extend(l_ins)
            auto_merged += 1
        else:
            merged.append(_render_conflict(l_ins, r_ins))
            conflicts += 1

    pos = 0
    while pos <= n:
        handle_insert(pos)
        if pos == n:
            break

        # Find if either side starts or continues a change covering `pos`.
        active_l = [s for s in spans_l if s[0] <= pos < s[1]]
        active_r = [s for s in spans_r if s[0] <= pos < s[1]]
        if not active_l and not active_r:
            merged.append(base_blocks[pos])
            pos += 1
            continue

        start = pos
        end = max([*(s[1] for s in active_l), *(s[1] for s in active_r), pos + 1])
        # Expand [start, end) until no span straddles `end` and no inner insertion traps alignment.
        while True:
            extended = end
            for s in spans_l + spans_r:
                if start <= s[0] < end and s[1] > extended:
                    extended = s[1]
            if extended == end:
                break
            end = extended

        b_slice = base_blocks[start:end]
        l_slice = _reconstruct_slice(base_blocks, start, end, ins_l, spans_l)
        r_slice = _reconstruct_slice(base_blocks, start, end, ins_r, spans_r)

        if l_slice == r_slice:
            merged.extend(l_slice)
            auto_merged += 1
        elif l_slice == b_slice:
            merged.extend(r_slice)
            auto_merged += 1
        elif r_slice == b_slice:
            merged.extend(l_slice)
            auto_merged += 1
        else:
            prefix_count = 0
            while (
                prefix_count < len(l_slice)
                and prefix_count < len(r_slice)
                and l_slice[prefix_count] == r_slice[prefix_count]
            ):
                prefix_count += 1
            if prefix_count:
                merged.extend(l_slice[:prefix_count])
            l_rem = l_slice[prefix_count:]
            r_rem = r_slice[prefix_count:]

            suffix_count = 0
            while (
                suffix_count < len(l_rem)
                and suffix_count < len(r_rem)
                and l_rem[len(l_rem) - 1 - suffix_count] == r_rem[len(r_rem) - 1 - suffix_count]
            ):
                suffix_count += 1
            l_mid = l_rem[: len(l_rem) - suffix_count] if suffix_count else l_rem
            r_mid = r_rem[: len(r_rem) - suffix_count] if suffix_count else r_rem
            merged.append(_render_conflict(l_mid, r_mid))
            if suffix_count:
                merged.extend(l_rem[len(l_rem) - suffix_count :])
            conflicts += 1
        pos = end

    return merged, auto_merged, conflicts


def _section_map_for_blocks(blocks: list[str]) -> list[str]:
    """Compute active Markdown heading path for each block index."""
    stack: list[tuple[int, str]] = []
    sections: list[str] = []
    for block in blocks:
        first_line = block.splitlines()[0].strip() if block else ""
        m = _HEADING_RE.fullmatch(first_line)
        if m is not None:
            level = len(m.group(1))
            title = m.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, f"{'#' * level} {title}"))
        sections.append(" / ".join(item[1] for item in stack) if stack else "(Document Top)")
    return sections


def _build_patch_changes(
    remote_blocks: list[str], merged_blocks: list[str]
) -> list[PatchChangeItem]:
    """Generate section-by-section `old -> new` patch items transforming Remote -> Merged."""
    remote_sections = _section_map_for_blocks(remote_blocks)
    merged_sections = _section_map_for_blocks(merged_blocks)
    matcher = difflib.SequenceMatcher(None, remote_blocks, merged_blocks, autojunk=False)
    opcodes = matcher.get_opcodes()
    items: list[PatchChangeItem] = []

    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        old_chunk = "\n\n".join(remote_blocks[i1:i2]).strip()
        new_chunk = "\n\n".join(merged_blocks[j1:j2]).strip()
        if i1 < len(remote_sections):
            section = remote_sections[i1]
        elif i1 > 0:
            section = remote_sections[i1 - 1]
        elif j1 < len(merged_sections):
            section = merged_sections[j1]
        else:
            section = "(Document Top)"

        is_conflict = "<<<<<<< LOCAL" in new_chunk and ">>>>>>> REMOTE" in new_chunk
        if is_conflict:
            kind = "CONFLICT"
        elif tag == "replace":
            kind = "REPLACE"
        elif tag == "insert":
            kind = "INSERT"
        else:
            kind = "DELETE"

        anchor_before = remote_blocks[i1 - 1] if tag == "insert" and i1 > 0 else ""
        items.append(
            PatchChangeItem(
                section=section,
                kind=kind,
                old_text=old_chunk,
                new_text=new_chunk,
                anchor_before=anchor_before,
            )
        )
    return items


def _format_quote_block(text: str) -> list[str]:
    if not text:
        return ["_(empty)_"]
    fence = "````" if "```" in text else "```"
    return [f"{fence}markdown", text, fence]


def render_patch_change_list(
    patch_items: Sequence[PatchChangeItem], *, auto_merged: int, conflicts: int
) -> str:
    """Render a deterministic section-by-section Patch Change List (`old -> new`)."""
    lines: list[str] = [
        "# Patch Change List (Remote -> Merged)",
        "",
        (
            "> Apply each change below as a suggestion in Google Docs "
            "so existing comments and suggestion history stay intact."
        ),
        "",
        f"- **Auto-merged changes**: {auto_merged}",
        f"- **Conflicts**: {conflicts}",
        f"- **Patch items to apply to Remote**: {len(patch_items)}",
        "",
    ]
    if not patch_items:
        lines.append("_Remote is already up to date with Merged._")
        return "\n".join(lines).rstrip() + "\n"

    current_section: str | None = None
    for idx, item in enumerate(patch_items, start=1):
        if item.section != current_section:
            current_section = item.section
            lines.extend([f"## {current_section}", ""])
        lines.append(f"### Change {idx}: {item.kind}")
        if item.anchor_before:
            lines.extend(["", "**Insert After**:", *_format_quote_block(item.anchor_before)])
        lines.extend(["", "**Old (in Remote)**:", *_format_quote_block(item.old_text)])
        lines.extend(
            ["", "**New (apply as suggestion)**:", *_format_quote_block(item.new_text), ""]
        )

    return "\n".join(lines).rstrip() + "\n"


def merge_three_way(base_text: str, local_text: str, remote_text: str) -> MergeResult:
    """Run deterministic paragraph-level 3-way merge and build Patch Change List."""
    base_blocks = split_markdown_blocks(base_text)
    local_blocks = split_markdown_blocks(local_text)
    remote_blocks = split_markdown_blocks(remote_text)

    merged_blocks, auto_merged, conflicts = _merge_block_lists(
        base_blocks, local_blocks, remote_blocks
    )
    merged_markdown = ("\n\n".join(merged_blocks).strip() + "\n") if merged_blocks else ""
    patch_items = tuple(_build_patch_changes(remote_blocks, merged_blocks))
    patch_markdown = render_patch_change_list(
        patch_items, auto_merged=auto_merged, conflicts=conflicts
    )
    return MergeResult(
        merged_markdown=merged_markdown,
        patch_markdown=patch_markdown,
        auto_merged=auto_merged,
        conflicts=conflicts,
        patch_items=patch_items,
    )
