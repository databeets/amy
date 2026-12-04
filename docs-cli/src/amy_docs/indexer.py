"""Derived workspace index (`INDEX.json` and `INDEX.md`) scanned from package manifests."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from amy_docs.contract import (
    PACKAGE_DIR_RE,
    SCHEMA_VERSION,
    ContractError,
    PackageManifest,
    count_open_questions,
    load_manifest_file,
    utc_now_iso,
)


@dataclass(frozen=True)
class IndexEntry:
    """Indexed summary for a single review or writing package."""

    document_id: str
    kind: str
    path: str
    title: str
    author: str
    source_type: str
    source_url: str
    state: str
    verdict: str | None
    latest_round: int
    rounds: tuple[dict[str, Any], ...]
    open_questions: int
    tags: tuple[str, ...]
    kaban_card_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "kind": self.kind,
            "path": self.path,
            "title": self.title,
            "author": self.author,
            "source_type": self.source_type,
            "source_url": self.source_url,
            "state": self.state,
            "verdict": self.verdict,
            "latest_round": self.latest_round,
            "rounds": list(self.rounds),
            "open_questions": self.open_questions,
            "tags": list(self.tags),
            "kaban_card_id": self.kaban_card_id,
        }


@dataclass(frozen=True)
class IndexSnapshot:
    """Complete derived workspace index snapshot."""

    schema_version: int
    generated_at: str
    entries: tuple[IndexEntry, ...]
    by_document_id: dict[str, IndexEntry]

    def to_json_dict(self) -> dict[str, Any]:
        counts = {
            "total": len(self.entries),
            "in_progress": sum(1 for e in self.entries if e.state == "in-progress"),
            "waiting_on_author": sum(1 for e in self.entries if e.state == "waiting-on-author"),
            "closed": sum(1 for e in self.entries if e.state == "closed"),
        }
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "counts": counts,
            "by_document_id": {
                doc_id: entry.to_dict() for doc_id, entry in self.by_document_id.items()
            },
        }


def _discover_package_dirs(workspace_dir: Path) -> list[Path]:
    """Scan `reviews/` and `writing/` (both flat and optional `YYYY/` year subfolders)."""
    discovered: list[Path] = []
    for root_name in ("reviews", "writing"):
        category_dir = workspace_dir / root_name
        if not category_dir.is_dir():
            continue
        for child in sorted(category_dir.iterdir()):
            if not child.is_dir():
                continue
            if (child / "manifest.yaml").is_file():
                discovered.append(child)
                continue
            # Support optional year subfolders `reviews/YYYY/YYYY-MM-DD-slug/`.
            if len(child.name) == 4 and child.name.isdigit():
                for sub in sorted(child.iterdir()):
                    if sub.is_dir() and (sub / "manifest.yaml").is_file():
                        discovered.append(sub)
            elif PACKAGE_DIR_RE.fullmatch(child.name) and (child / "manifest.yaml").is_file():
                discovered.append(child)
    return discovered


def _sort_key(entry: IndexEntry) -> tuple[str, str]:
    latest_date = ""
    if entry.rounds:
        latest_date = str(entry.rounds[-1].get("fetched_at", ""))
    folder_name = Path(entry.path).name
    return (latest_date, folder_name)


def _format_rounds_cell(entry: IndexEntry) -> str:
    if not entry.rounds:
        return "0"
    parts: list[str] = []
    for r in entry.rounds:
        num = r.get("round", "?")
        fetched = str(r.get("fetched_at", ""))[:10] or "?"
        rev = str(r.get("revision_id", ""))
        short_rev = rev[:8] if len(rev) > 10 else rev
        parts.append(f"r{num} ({fetched}@{short_rev})")
    return f"{len(entry.rounds)}: {', '.join(parts)}"


def _escape_md_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ").strip()


def _render_section_table(entries: list[IndexEntry]) -> list[str]:
    if not entries:
        return ["_None._", ""]
    lines = [
        "| Kind | Title | Folder | Rounds | Open Questions | Verdict | Tags | Kaban |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for entry in entries:
        title = _escape_md_cell(entry.title or entry.document_id)
        folder_link = f"[{entry.path}]({entry.path}/manifest.yaml)"
        rounds_cell = _escape_md_cell(_format_rounds_cell(entry))
        verdict = entry.verdict or "—"
        tags = ", ".join(f"`{t}`" for t in entry.tags) if entry.tags else "—"
        kaban = f"`{entry.kaban_card_id}`" if entry.kaban_card_id else "—"
        lines.append(
            f"| {entry.kind} | {title} | {folder_link} | {rounds_cell} "
            f"| {entry.open_questions} | {verdict} | {tags} | {kaban} |"
        )
    lines.append("")
    return lines


def render_index_markdown(snapshot: IndexSnapshot) -> str:
    """Render readable `INDEX.md` ordered In Progress -> Waiting on Author -> Closed."""
    in_progress = sorted(
        [e for e in snapshot.entries if e.state == "in-progress"],
        key=_sort_key,
        reverse=True,
    )
    waiting = sorted(
        [e for e in snapshot.entries if e.state == "waiting-on-author"],
        key=_sort_key,
        reverse=True,
    )
    closed = sorted(
        [e for e in snapshot.entries if e.state == "closed"],
        key=_sort_key,
        reverse=True,
    )

    lines: list[str] = [
        "# Document Index",
        "",
        "> Derived automatically from package `manifest.yaml` files. Do not edit by hand.",
        "",
        (
            f"- **Total**: {len(snapshot.entries)} "
            f"({len(in_progress)} in progress, "
            f"{len(waiting)} waiting on author, {len(closed)} closed)"
        ),
        f"- **Generated**: {snapshot.generated_at}",
        "",
        "## In Progress",
        "",
        *_render_section_table(in_progress),
        "## Waiting on Author",
        "",
        *_render_section_table(waiting),
        "## Closed",
        "",
        *_render_section_table(closed),
    ]
    return "\n".join(lines).rstrip() + "\n"


def _entry_from_manifest(
    pkg_dir: Path, workspace_dir: Path, manifest: PackageManifest
) -> IndexEntry:
    rel_path = pkg_dir.relative_to(workspace_dir).as_posix()
    questions_path = pkg_dir / "questions.md"
    open_q = 0
    if questions_path.is_file():
        open_q = count_open_questions(questions_path.read_text(encoding="utf-8"))
    round_summaries = tuple(
        {
            "round": r.round,
            "fetched_at": r.fetched_at,
            "revision_id": r.revision_id,
        }
        for r in manifest.rounds
    )
    latest_round = manifest.rounds[-1].round if manifest.rounds else 0
    return IndexEntry(
        document_id=manifest.document_id,
        kind=manifest.kind,
        path=rel_path,
        title=manifest.source.title,
        author=manifest.source.author,
        source_type=manifest.source.type,
        source_url=manifest.source.url,
        state=manifest.state,
        verdict=manifest.verdict,
        latest_round=latest_round,
        rounds=round_summaries,
        open_questions=open_q,
        tags=tuple(manifest.tags),
        kaban_card_id=manifest.links.kaban_card_id,
    )


def rebuild_index(workspace_dir: Path | str, *, generated_at: str | None = None) -> IndexSnapshot:
    """Scan all package manifests in `workspace_dir` and write `INDEX.json` and `INDEX.md`."""
    ws = Path(workspace_dir)
    ws.mkdir(parents=True, exist_ok=True)
    entries: list[IndexEntry] = []
    by_id: dict[str, IndexEntry] = {}

    for pkg_dir in _discover_package_dirs(ws):
        manifest = load_manifest_file(pkg_dir / "manifest.yaml")
        if manifest.document_id in by_id:
            existing = by_id[manifest.document_id]
            raise ContractError(
                f"Duplicate document_id {manifest.document_id!r} in {pkg_dir} "
                f"(already in {existing.path})"
            )
        entry = _entry_from_manifest(pkg_dir, ws, manifest)
        entries.append(entry)
        by_id[entry.document_id] = entry

    entries.sort(key=lambda e: e.document_id)
    sorted_by_id = {e.document_id: e for e in entries}
    snapshot = IndexSnapshot(
        schema_version=SCHEMA_VERSION,
        generated_at=generated_at or utc_now_iso(),
        entries=tuple(entries),
        by_document_id=sorted_by_id,
    )

    (ws / "INDEX.json").write_text(
        json.dumps(snapshot.to_json_dict(), indent=2) + "\n",
        encoding="utf-8",
    )
    (ws / "INDEX.md").write_text(render_index_markdown(snapshot), encoding="utf-8")
    return snapshot


def load_index_map(workspace_dir: Path | str) -> dict[str, dict[str, Any]]:
    """Load `by_document_id` map from `INDEX.json`, rebuilding from manifests if absent."""
    ws = Path(workspace_dir)
    index_json = ws / "INDEX.json"
    if index_json.is_file():
        try:
            payload = json.loads(index_json.read_text(encoding="utf-8"))
            by_id = payload.get("by_document_id")
            if isinstance(by_id, dict):
                return {str(k): v for k, v in by_id.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass
    snapshot = rebuild_index(ws)
    return {doc_id: entry.to_dict() for doc_id, entry in snapshot.by_document_id.items()}


def lookup_document_package(workspace_dir: Path | str, document_id: str) -> Path | None:
    """Return existing package path for `document_id` if present in the workspace index."""
    ws = Path(workspace_dir)
    by_id = load_index_map(ws)
    entry = by_id.get(document_id)
    if not entry:
        return None
    rel = entry.get("path")
    if not isinstance(rel, str) or not rel:
        return None
    candidate = ws / rel
    if candidate.is_dir() and (candidate / "manifest.yaml").is_file():
        return candidate
    # Index drifted (folder moved/deleted); rebuild once and retry.
    snapshot = rebuild_index(ws)
    rebuilt = snapshot.by_document_id.get(document_id)
    if rebuilt is None:
        return None
    candidate = ws / rebuilt.path
    return candidate if candidate.is_dir() else None
