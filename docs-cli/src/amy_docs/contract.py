"""Canonical package contract models, ID normalization, and comment/question renderers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from amy_docs.manifest_yaml import YamlError, dump_yaml, load_yaml

SCHEMA_VERSION = 1

VALID_KINDS = frozenset({"review", "writing"})
VALID_STATES = frozenset({"in-progress", "waiting-on-author", "closed"})
VALID_VERDICTS = frozenset({"approved", "approved-with-comments", "changes-requested", "withdrawn"})
VALID_SOURCE_TYPES = frozenset({"github", "confluence", "gdoc", "local", "writing"})
VALID_QUESTION_STATUSES = frozenset(
    {"open", "answered", "addressed", "partly-addressed", "ignored"}
)

PACKAGE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]*$")
_GITHUB_FILE_ID_RE = re.compile(r"^github:[^/\s]+/[^/\s:]+:.+$")
_GITHUB_PR_ID_RE = re.compile(r"^github:[^/\s]+/[^/\s#]+#\d+$")
_CONFLUENCE_ID_RE = re.compile(r"^confluence:[A-Za-z0-9_-]+$")
_GDOC_ID_RE = re.compile(r"^gdoc:[A-Za-z0-9_-]+$")
_WRITING_ID_RE = re.compile(r"^writing:[a-z0-9][a-z0-9-]*$")

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_OPEN_TAG_RE = re.compile(r"(?:^|\s)\[open\](?:\s|$|:|\.|,|;)")
_COMMENT_HEADER_RE = re.compile(r"^##\s+Comment\s+(\d+)\s+\[(open|resolved)\]\s*$")
_COMMENTS_TOTAL_RE = re.compile(r"^Total:\s+(\d+)\s+\((\d+)\s+open,\s+(\d+)\s+resolved\)\s*$")


class ContractError(ValueError):
    """Raised when a document ID, manifest, or comment payload breaks the contract."""


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as `YYYY-MM-DDTHH:MM:SSZ`."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_today_date() -> str:
    """Return current UTC date formatted as `YYYY-MM-DD`."""
    return datetime.now(UTC).strftime("%Y-%m-%d")


def slugify(text: str, *, max_len: int = 56) -> str:
    """Convert arbitrary text into a lowercase hyphenated filesystem slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not cleaned:
        cleaned = "document"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("-")
    return cleaned or "document"


def is_valid_document_id(document_id: str) -> bool:
    """Check whether `document_id` matches a canonical source ID format."""
    if not isinstance(document_id, str) or not document_id:
        return False
    return bool(
        _GITHUB_FILE_ID_RE.fullmatch(document_id)
        or _GITHUB_PR_ID_RE.fullmatch(document_id)
        or _CONFLUENCE_ID_RE.fullmatch(document_id)
        or _GDOC_ID_RE.fullmatch(document_id)
        or _WRITING_ID_RE.fullmatch(document_id)
    )


@dataclass(frozen=True)
class CommentReply:
    """Single reply inside a normalized comment thread."""

    author: str
    time: str
    body: str


@dataclass(frozen=True)
class CommentItem:
    """Normalized source-agnostic comment item."""

    comment_id: str
    author: str
    time: str
    body: str
    anchor_quote: str | None = None
    location: str | None = None
    resolved: bool = False
    replies: tuple[CommentReply, ...] = ()


@dataclass(frozen=True)
class SourceInfo:
    """Origin metadata for the package's primary document."""

    type: str
    url: str
    title: str
    author: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "url": self.url,
            "title": self.title,
            "author": self.author,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceInfo:
        return cls(
            type=str(data.get("type", "")),
            url=str(data.get("url", "")),
            title=str(data.get("title", "")),
            author=str(data.get("author", "")),
        )


@dataclass(frozen=True)
class RoundEntry:
    """Immutable snapshot entry recorded inside `manifest.yaml`."""

    round: int
    fetched_at: str
    revision_id: str
    files: tuple[str, ...]
    comments_sent_at: str | None = None
    comments_sent_to: str | list[str] | None = None
    sync_base: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "round": self.round,
            "fetched_at": self.fetched_at,
            "revision_id": self.revision_id,
            "files": list(self.files),
            "comments_sent_at": self.comments_sent_at,
            "comments_sent_to": self.comments_sent_to,
            "sync_base": self.sync_base,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoundEntry:
        raw_files = data.get("files")
        files = tuple(str(x) for x in raw_files) if isinstance(raw_files, list) else ()
        raw_sent_to = data.get("comments_sent_to")
        sent_to: str | list[str] | None
        if isinstance(raw_sent_to, list):
            sent_to = [str(x) for x in raw_sent_to]
        elif raw_sent_to is None:
            sent_to = None
        else:
            sent_to = str(raw_sent_to)
        return cls(
            round=int(data["round"]),
            fetched_at=str(data.get("fetched_at", "")),
            revision_id=str(data.get("revision_id", "")),
            files=files,
            comments_sent_at=(
                str(data["comments_sent_at"]) if data.get("comments_sent_at") is not None else None
            ),
            comments_sent_to=sent_to,
            sync_base=str(data["sync_base"]) if data.get("sync_base") is not None else None,
        )


@dataclass(frozen=True)
class ContextItem:
    """Depth-1 referenced document captured inside `rounds/NN/context/`."""

    document_id: str
    title: str
    url: str
    version: str | None
    file: str | None
    prior_review_file: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "title": self.title,
            "url": self.url,
            "version": self.version,
            "file": self.file,
            "prior_review_file": self.prior_review_file,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ContextItem:
        return cls(
            document_id=str(data.get("document_id", "")),
            title=str(data.get("title", "")),
            url=str(data.get("url", "")),
            version=str(data["version"]) if data.get("version") is not None else None,
            file=str(data["file"]) if data.get("file") is not None else None,
            prior_review_file=(
                str(data["prior_review_file"])
                if data.get("prior_review_file") is not None
                else None
            ),
        )


@dataclass(frozen=True)
class LinksInfo:
    """Outbound links connecting the package to Kaban, Slack, and related packages."""

    kaban_card_id: str | None = None
    slack_permalink: str | None = None
    related_packages: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kaban_card_id": self.kaban_card_id,
            "slack_permalink": self.slack_permalink,
            "related_packages": list(self.related_packages),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LinksInfo:
        raw_rel = data.get("related_packages")
        rel = tuple(str(x) for x in raw_rel) if isinstance(raw_rel, list) else ()
        return cls(
            kaban_card_id=(
                str(data["kaban_card_id"]) if data.get("kaban_card_id") is not None else None
            ),
            slack_permalink=(
                str(data["slack_permalink"]) if data.get("slack_permalink") is not None else None
            ),
            related_packages=rel,
        )


@dataclass
class PackageManifest:
    """Source-of-truth manifest for a review or writing package."""

    document_id: str
    source: SourceInfo
    kind: str
    state: str = "in-progress"
    verdict: str | None = None
    rounds: list[RoundEntry] = field(default_factory=list)
    context: list[ContextItem] = field(default_factory=list)
    links: LinksInfo = field(default_factory=LinksInfo)
    tags: list[str] = field(default_factory=list)
    current_tab: str | None = None
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "document_id": self.document_id,
            "source": self.source.to_dict(),
            "kind": self.kind,
            "state": self.state,
            "verdict": self.verdict,
            "rounds": [r.to_dict() for r in self.rounds],
            "context": [c.to_dict() for c in self.context],
            "links": self.links.to_dict(),
            "tags": list(self.tags),
            "current_tab": self.current_tab,
        }

    def to_yaml(self) -> str:
        return dump_yaml(self.to_dict())

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PackageManifest:
        if not isinstance(data, dict):
            raise ContractError("Manifest root must be a YAML mapping")
        raw_rounds = data.get("rounds")
        if not isinstance(raw_rounds, list):
            raise ContractError("Manifest field 'rounds' must be a list")
        raw_context = data.get("context", [])
        if not isinstance(raw_context, list):
            raise ContractError("Manifest field 'context' must be a list")
        raw_tags = data.get("tags", [])
        if not isinstance(raw_tags, list):
            raise ContractError("Manifest field 'tags' must be a list")

        source_raw = data.get("source")
        if not isinstance(source_raw, dict):
            raise ContractError("Manifest field 'source' must be a mapping")
        links_raw = data.get("links") or {}
        if not isinstance(links_raw, dict):
            raise ContractError("Manifest field 'links' must be a mapping")

        try:
            rounds = [RoundEntry.from_dict(r) for r in raw_rounds]
            context = [ContextItem.from_dict(c) for c in raw_context]
        except (KeyError, TypeError, ValueError) as exc:
            raise ContractError(f"Invalid manifest entry: {exc}") from exc

        raw_verdict = data.get("verdict")
        raw_tab = data.get("current_tab")
        return cls(
            schema_version=int(data.get("schema_version", 0)),
            document_id=str(data.get("document_id", "")),
            source=SourceInfo.from_dict(source_raw),
            kind=str(data.get("kind", "")),
            state=str(data.get("state", "")),
            verdict=str(raw_verdict) if raw_verdict is not None else None,
            rounds=rounds,
            context=context,
            links=LinksInfo.from_dict(links_raw),
            tags=[str(t) for t in raw_tags],
            current_tab=str(raw_tab) if raw_tab is not None else None,
        )


def load_manifest_file(path: Path) -> PackageManifest:
    """Load and parse `manifest.yaml` from disk."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ContractError(f"Unable to read manifest {path}: {exc}") from exc
    try:
        parsed = load_yaml(raw_text)
    except YamlError as exc:
        raise ContractError(f"Invalid YAML in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ContractError(f"Manifest {path} must contain a top-level mapping")
    return PackageManifest.from_dict(parsed)


def save_manifest_file(path: Path, manifest: PackageManifest) -> None:
    """Write `manifest.yaml` deterministically to disk."""
    path.write_text(manifest.to_yaml(), encoding="utf-8")


def render_comments_markdown(comments: list[CommentItem] | tuple[CommentItem, ...]) -> str:
    """Render normalized comments in one canonical Markdown shape across all sources."""
    total = len(comments)
    resolved_count = sum(1 for c in comments if c.resolved)
    open_count = total - resolved_count

    lines: list[str] = [
        "# Comments",
        "",
        f"Total: {total} ({open_count} open, {resolved_count} resolved)",
        "",
    ]

    if not comments:
        lines.append("_No comments._")
        return "\n".join(lines).rstrip() + "\n"

    for idx, item in enumerate(comments, start=1):
        status = "resolved" if item.resolved else "open"
        lines.append(f"## Comment {idx} [{status}]")
        lines.append(f"- **ID**: `{item.comment_id}`")
        lines.append(f"- **Author**: {item.author or 'unknown'}")
        lines.append(f"- **Time**: {item.time or 'unknown'}")
        lines.append(f"- **Status**: {status}")
        if item.location:
            lines.append(f"- **Location**: `{item.location}`")
        if item.anchor_quote:
            lines.append("- **Anchor**:")
            for qline in item.anchor_quote.strip().splitlines():
                lines.append(f"  > {qline}" if qline.strip() else "  >")
        lines.append("")
        body = item.body.strip() or "_(empty comment)_"
        lines.append(body)

        if item.replies:
            lines.extend(["", "### Replies"])
            for reply in item.replies:
                reply_lines = (reply.body.strip() or "_(empty reply)_").splitlines()
                r_author = reply.author or "unknown"
                r_time = reply.time or "unknown"
                lines.append(f"- **{r_author}** (`{r_time}`): {reply_lines[0]}")
                for extra in reply_lines[1:]:
                    lines.append(f"  {extra}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def validate_comments_markdown(text: str) -> list[str]:
    """Validate that a `comments.md` file conforms to the normalized comment contract."""
    errors: list[str] = []
    lines = text.splitlines()
    if not lines or lines[0].strip() != "# Comments":
        errors.append("comments.md must start with '# Comments'")
        return errors

    total_match = None
    for line in lines[1:6]:
        m = _COMMENTS_TOTAL_RE.fullmatch(line.strip())
        if m is not None:
            total_match = m
            break
    if total_match is None:
        errors.append("comments.md missing summary line 'Total: <N> (<O> open, <R> resolved)'")
        return errors

    expected_total = int(total_match.group(1))
    expected_open = int(total_match.group(2))
    expected_resolved = int(total_match.group(3))
    if expected_open + expected_resolved != expected_total:
        errors.append("comments.md Total summary counts do not sum correctly")

    if expected_total == 0:
        if "_No comments._" not in text:
            errors.append("comments.md with Total: 0 must contain '_No comments._'")
        return errors

    # Split into `## Comment N [open|resolved]` blocks.
    blocks: list[tuple[int, str, list[str]]] = []
    cur_idx: int | None = None
    cur_status = ""
    cur_lines: list[str] = []
    for line in lines:
        hdr = _COMMENT_HEADER_RE.fullmatch(line.strip())
        if hdr is not None:
            if cur_idx is not None:
                blocks.append((cur_idx, cur_status, cur_lines))
            cur_idx = int(hdr.group(1))
            cur_status = hdr.group(2)
            cur_lines = []
        elif cur_idx is not None:
            cur_lines.append(line)
    if cur_idx is not None:
        blocks.append((cur_idx, cur_status, cur_lines))

    if len(blocks) != expected_total:
        errors.append(
            f"comments.md header reports {expected_total} comments, found {len(blocks)} blocks"
        )

    actual_open = 0
    actual_resolved = 0
    for pos, (num, status, block_lines) in enumerate(blocks, start=1):
        if num != pos:
            errors.append(f"comments.md expected '## Comment {pos}', got '## Comment {num}'")
        if status == "open":
            actual_open += 1
        else:
            actual_resolved += 1
        block_text = "\n".join(block_lines)
        for required_field in ("- **Author**:", "- **Time**:", f"- **Status**: {status}"):
            if required_field not in block_text:
                errors.append(f"Comment {num} missing required metadata {required_field!r}")

    if actual_open != expected_open or actual_resolved != expected_resolved:
        errors.append("comments.md open/resolved block counts do not match Total summary")
    return errors


def default_questions_markdown(title: str) -> str:
    """Create initial `questions.md` template for a new package."""
    return (
        f"# Questions — {title}\n\n"
        "Track review questions across rounds. Valid status tags:\n"
        "`[open]`, `[answered]`, `[addressed]`, `[partly-addressed]`, `[ignored]`.\n\n"
        "<!-- Add questions below, e.g.:\n"
        "- [open] Does the design handle duplicate delivery idempotently?\n"
        "-->\n"
    )


def count_open_questions(text: str) -> int:
    """Count active `[open]` questions in `questions.md`, ignoring comments and code blocks."""
    cleaned = _HTML_COMMENT_RE.sub("", text)
    cleaned = _FENCED_CODE_RE.sub("", cleaned)
    cleaned = _INLINE_CODE_RE.sub("", cleaned)
    count = 0
    for line in cleaned.splitlines():
        if _OPEN_TAG_RE.search(line):
            count += 1
    return count


def extract_open_question_lines(text: str) -> list[str]:
    """Return all lines in `questions.md` marked `[open]` outside comments and code blocks."""
    cleaned = _HTML_COMMENT_RE.sub("", text)
    cleaned = _FENCED_CODE_RE.sub("", cleaned)
    results: list[str] = []
    for raw_line in cleaned.splitlines():
        without_code = _INLINE_CODE_RE.sub("", raw_line)
        if _OPEN_TAG_RE.search(without_code):
            results.append(raw_line.strip())
    return results
