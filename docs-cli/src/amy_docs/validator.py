"""Strict contract validator for review and writing document packages."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from amy_docs.contract import (
    PACKAGE_DIR_RE,
    SCHEMA_VERSION,
    VALID_KINDS,
    VALID_SOURCE_TYPES,
    VALID_STATES,
    VALID_VERDICTS,
    is_valid_document_id,
    validate_comments_markdown,
)
from amy_docs.manifest_yaml import YamlError, load_yaml

_ROUND_DIR_RE = re.compile(r"^\d{2,}$")


@dataclass(frozen=True)
class ValidationResult:
    """Outcome of validating a single document package directory."""

    package_dir: Path
    errors: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0


def _resolve_relative(base_dir: Path, rel_path: str) -> Path | None:
    candidate = (base_dir / rel_path).resolve()
    try:
        candidate.relative_to(base_dir.resolve())
    except ValueError:
        return None
    return candidate


def _validate_manifest_dict(data: dict[str, Any], errors: list[str]) -> None:
    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"manifest.yaml schema_version must be {SCHEMA_VERSION}, "
            f"got {data.get('schema_version')!r}"
        )

    doc_id = data.get("document_id")
    if not isinstance(doc_id, str) or not is_valid_document_id(doc_id):
        errors.append(f"manifest.yaml invalid canonical document_id: {doc_id!r}")

    kind = data.get("kind")
    if kind not in VALID_KINDS:
        errors.append(f"manifest.yaml kind must be one of {sorted(VALID_KINDS)}, got {kind!r}")

    state = data.get("state")
    if state not in VALID_STATES:
        errors.append(f"manifest.yaml state must be one of {sorted(VALID_STATES)}, got {state!r}")

    verdict = data.get("verdict")
    if state == "closed":
        if verdict not in VALID_VERDICTS:
            errors.append(
                f"manifest.yaml closed package must have verdict in {sorted(VALID_VERDICTS)}, "
                f"got {verdict!r}"
            )
    elif verdict is not None:
        errors.append(f"manifest.yaml verdict must be null when state != 'closed', got {verdict!r}")

    source = data.get("source")
    if not isinstance(source, dict):
        errors.append("manifest.yaml 'source' must be a mapping")
    else:
        src_type = source.get("type")
        if src_type not in VALID_SOURCE_TYPES:
            errors.append(
                f"manifest.yaml source.type must be in {sorted(VALID_SOURCE_TYPES)}, "
                f"got {src_type!r}"
            )
        title = source.get("title")
        if not isinstance(title, str) or not title.strip():
            errors.append("manifest.yaml source.title must be a non-empty string")
        url = source.get("url")
        if not isinstance(url, str):
            errors.append("manifest.yaml source.url must be a string")
        elif src_type not in ("local", "writing") and not url.strip():
            errors.append("manifest.yaml source.url must be non-empty for external sources")
        author = source.get("author")
        if not isinstance(author, str):
            errors.append("manifest.yaml source.author must be a string")

    links = data.get("links")
    if not isinstance(links, dict):
        errors.append("manifest.yaml 'links' must be a mapping")
    else:
        for key in ("kaban_card_id", "slack_permalink"):
            val = links.get(key)
            if val is not None and not isinstance(val, str):
                errors.append(f"manifest.yaml links.{key} must be string or null")
        rel = links.get("related_packages")
        if not isinstance(rel, list) or not all(isinstance(x, str) for x in rel):
            errors.append("manifest.yaml links.related_packages must be a list of strings")

    tags = data.get("tags")
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        errors.append("manifest.yaml 'tags' must be a list of strings")

    current_tab = data.get("current_tab")
    if current_tab is not None and not isinstance(current_tab, str):
        errors.append("manifest.yaml 'current_tab' must be string or null")


def validate_package(pkg_dir: Path | str) -> ValidationResult:
    """Validate a review or writing package directory against the canonical contract."""
    root = Path(pkg_dir)
    errors: list[str] = []
    warnings: list[str] = []

    if not root.exists() or not root.is_dir():
        return ValidationResult(
            package_dir=root, errors=(f"Package path is not a directory: {root}",)
        )

    if not PACKAGE_DIR_RE.fullmatch(root.name):
        errors.append(f"Package folder name must match YYYY-MM-DD-<slug>, got {root.name!r}")

    manifest_path = root / "manifest.yaml"
    if not manifest_path.is_file():
        errors.append("Missing required top-level manifest.yaml")
        return ValidationResult(package_dir=root, errors=tuple(errors), warnings=tuple(warnings))

    try:
        raw_manifest = load_yaml(manifest_path.read_text(encoding="utf-8"))
    except (OSError, YamlError) as exc:
        errors.append(f"Failed to read/parse manifest.yaml: {exc}")
        return ValidationResult(package_dir=root, errors=tuple(errors), warnings=tuple(warnings))

    if not isinstance(raw_manifest, dict):
        errors.append("manifest.yaml root must be a mapping")
        return ValidationResult(package_dir=root, errors=tuple(errors), warnings=tuple(warnings))

    _validate_manifest_dict(raw_manifest, errors)

    questions_path = root / "questions.md"
    if not questions_path.is_file():
        errors.append("Missing required top-level questions.md")

    kind = raw_manifest.get("kind")
    state = raw_manifest.get("state")

    if state == "closed":
        closing_path = root / "closing.md"
        if not closing_path.is_file() or not closing_path.read_text(encoding="utf-8").strip():
            errors.append("Closed package requires non-empty top-level closing.md")

    if kind == "writing":
        for sub in ("materials", "drafts"):
            if not (root / sub).is_dir():
                errors.append(f"Writing package missing required directory '{sub}/'")

    rounds_raw = raw_manifest.get("rounds")
    rounds_dir = root / "rounds"
    if not isinstance(rounds_raw, list):
        errors.append("manifest.yaml 'rounds' must be a list")
        rounds_raw = []

    if kind == "review" and len(rounds_raw) == 0:
        errors.append("Review package must contain at least one round")

    if not rounds_dir.is_dir():
        errors.append("Missing required 'rounds/' directory")
    else:
        disk_round_dirs = sorted(p.name for p in rounds_dir.iterdir() if p.is_dir())
        expected_round_names = [f"{idx:02d}" for idx in range(1, len(rounds_raw) + 1)]
        for dname in disk_round_dirs:
            if not _ROUND_DIR_RE.fullmatch(dname):
                errors.append(f"Invalid directory inside rounds/: {dname!r}")
        if disk_round_dirs != expected_round_names:
            errors.append(
                f"rounds/ directories {disk_round_dirs} do not match manifest rounds "
                f"{expected_round_names}"
            )

    prev_fetched_at = ""
    for expected_num, r_item in enumerate(rounds_raw, start=1):
        if not isinstance(r_item, dict):
            errors.append(f"Round entry #{expected_num} must be a mapping")
            continue
        r_num = r_item.get("round")
        if r_num != expected_num or isinstance(r_num, bool):
            errors.append(
                f"Rounds must be strictly sequential 1..N; expected {expected_num}, got {r_num!r}"
            )
            continue
        fetched_at = r_item.get("fetched_at")
        if not isinstance(fetched_at, str) or not fetched_at.strip():
            errors.append(f"Round {expected_num} missing non-empty fetched_at")
        else:
            if prev_fetched_at and fetched_at < prev_fetched_at:
                errors.append(
                    f"Round {expected_num} fetched_at ({fetched_at}) precedes previous round "
                    f"({prev_fetched_at})"
                )
            prev_fetched_at = fetched_at

        rev_id = r_item.get("revision_id")
        if not isinstance(rev_id, str) or not rev_id.strip():
            errors.append(f"Round {expected_num} missing non-empty revision_id")

        r_dir = rounds_dir / f"{expected_num:02d}"
        if not r_dir.is_dir():
            errors.append(f"Missing round directory rounds/{expected_num:02d}/")
            continue

        doc_path = r_dir / "document.md"
        if not doc_path.is_file():
            errors.append(f"Round {expected_num} missing document.md")

        comments_path = r_dir / "comments.md"
        if not comments_path.is_file():
            errors.append(f"Round {expected_num} missing comments.md")
        else:
            c_errors = validate_comments_markdown(comments_path.read_text(encoding="utf-8"))
            for ce in c_errors:
                errors.append(f"Round {expected_num}: {ce}")

        ctx_dir = r_dir / "context"
        if not ctx_dir.is_dir():
            errors.append(f"Round {expected_num} missing context/ directory")

        if expected_num >= 2:
            if not (r_dir / "raw.diff").is_file():
                errors.append(f"Round {expected_num} missing required raw.diff")
            if not (r_dir / "changes.md").is_file():
                warnings.append(f"Round {expected_num} does not yet have changes.md")

        if not (r_dir / "second-opinion.md").is_file():
            warnings.append(f"Round {expected_num} does not yet have second-opinion.md")

        files_list = r_item.get("files")
        if not isinstance(files_list, list) or not all(isinstance(f, str) for f in files_list):
            errors.append(f"Round {expected_num} 'files' must be a list of strings")
        else:
            if "document.md" not in files_list:
                errors.append(f"Round {expected_num} 'files' must include 'document.md'")
            if "comments.md" not in files_list:
                errors.append(f"Round {expected_num} 'files' must include 'comments.md'")
            for rel_file in files_list:
                resolved = _resolve_relative(r_dir, rel_file)
                if resolved is None or not resolved.is_file():
                    errors.append(
                        f"Round {expected_num} declared file missing: "
                        f"rounds/{expected_num:02d}/{rel_file}"
                    )

        sync_base = r_item.get("sync_base")
        if sync_base is not None:
            if not isinstance(sync_base, str) or not sync_base.strip():
                errors.append(f"Round {expected_num} sync_base must be a non-empty path or null")
            else:
                in_pkg = _resolve_relative(root, sync_base)
                in_round = _resolve_relative(r_dir, sync_base)
                if not ((in_pkg and in_pkg.is_file()) or (in_round and in_round.is_file())):
                    errors.append(f"Round {expected_num} sync_base file missing: {sync_base}")

    context_raw = raw_manifest.get("context", [])
    if not isinstance(context_raw, list):
        errors.append("manifest.yaml 'context' must be a list")
    else:
        for idx, c_item in enumerate(context_raw, start=1):
            if not isinstance(c_item, dict):
                errors.append(f"Context item #{idx} must be a mapping")
                continue
            c_doc_id = c_item.get("document_id")
            if not isinstance(c_doc_id, str) or not is_valid_document_id(c_doc_id):
                errors.append(f"Context item #{idx} has invalid document_id: {c_doc_id!r}")
            c_file = c_item.get("file")
            if c_file is not None:
                if not isinstance(c_file, str):
                    errors.append(f"Context item #{idx} 'file' must be string or null")
                else:
                    resolved = _resolve_relative(root, c_file)
                    if resolved is None or not resolved.is_file():
                        errors.append(f"Context item #{idx} file missing: {c_file}")
            prior_file = c_item.get("prior_review_file")
            if prior_file is not None:
                if not isinstance(prior_file, str):
                    errors.append(f"Context item #{idx} 'prior_review_file' must be string or null")
                else:
                    resolved = _resolve_relative(root, prior_file)
                    if resolved is None or not resolved.is_file():
                        errors.append(
                            f"Context item #{idx} prior_review_file missing: {prior_file}"
                        )
            if c_file is None and prior_file is None:
                errors.append(f"Context item #{idx} must specify 'file' or 'prior_review_file'")

    return ValidationResult(package_dir=root, errors=tuple(errors), warnings=tuple(warnings))
