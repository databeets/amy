"""Unit tests for YAML serializer/parser, package contract, comments, and validator."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from amy_docs.contract import (
    CommentItem,
    CommentReply,
    ContextItem,
    LinksInfo,
    PackageManifest,
    RoundEntry,
    SourceInfo,
    count_open_questions,
    default_questions_markdown,
    is_valid_document_id,
    render_comments_markdown,
    save_manifest_file,
    validate_comments_markdown,
)
from amy_docs.manifest_yaml import YamlError, dump_yaml, load_yaml
from amy_docs.validator import validate_package


class YamlSubsetTests(unittest.TestCase):
    def test_round_trip_complex_manifest_types(self) -> None:
        payload: dict[str, Any] = {
            "schema_version": 1,
            "document_id": "github:acme/core#42",
            "iso_date": "2026-12-03",
            "iso_ts": "2026-12-03T14:05:09Z",
            "str_looks_like_int": "01",
            "str_looks_like_bool": "true",
            "str_looks_like_null": "null",
            "empty_str": "",
            "quoted_colon": "RFC: Idempotency & Retries",
            "quoted_hash": "foo # not a comment",
            "multiline": 'line one\nline two\ttabbed "quoted"',
            "bool_true": True,
            "bool_false": False,
            "none_val": None,
            "int_val": 42,
            "float_val": 3.5,
            "empty_list": [],
            "empty_dict": {},
            "nested": [
                {"round": 1, "files": ["document.md", "comments.md"], "sync_base": None},
                {
                    "round": 2,
                    "files": ["document.md", "raw.diff"],
                    "sync_base": "rounds/02/sync-base.md",
                },
            ],
        }
        dumped = dump_yaml(payload)
        loaded = load_yaml(dumped)
        self.assertEqual(loaded, payload)
        self.assertIsInstance(loaded["iso_date"], str)
        self.assertIsInstance(loaded["iso_ts"], str)
        self.assertIsInstance(loaded["str_looks_like_int"], str)
        self.assertIsInstance(loaded["str_looks_like_bool"], str)
        self.assertIsInstance(loaded["str_looks_like_null"], str)

    def test_parses_comments_flow_collections_and_block_scalars(self) -> None:
        raw = """
---
# Leading comment
title: 'It''s a single-quoted # value'
tags: [payments, "rfc-2026", core]
links: {kaban_card_id: "reviews/c1", related_packages: []}
notes: |
  First line
  Second line # kept
folded: >
  Line one
  line two
items:
- first
- second
"""
        parsed = load_yaml(raw)
        self.assertEqual(parsed["title"], "It's a single-quoted # value")
        self.assertEqual(parsed["tags"], ["payments", "rfc-2026", "core"])
        self.assertEqual(parsed["links"], {"kaban_card_id": "reviews/c1", "related_packages": []})
        self.assertEqual(parsed["notes"], "First line\nSecond line # kept\n")
        self.assertEqual(parsed["folded"], "Line one line two\n")
        self.assertEqual(parsed["items"], ["first", "second"])

    def test_round_trip_special_strings_and_nested_lists(self) -> None:
        data = {
            "matrix": [["a", "b"], ["c", "d"]],
            "dash": "- leading dash",
            "at": "@alice",
            "empty_nested": {"a": [], "b": {}},
        }
        self.assertEqual(load_yaml(dump_yaml(data)), data)

    def test_rejects_duplicate_keys_and_tabs(self) -> None:
        with self.assertRaises(YamlError):
            load_yaml("a: 1\na: 2\n")
        with self.assertRaises(YamlError):
            load_yaml("a:\n\tb: 1\n")


class ContractAndValidatorTests(unittest.TestCase):
    def test_canonical_document_ids(self) -> None:
        self.assertTrue(is_valid_document_id("github:acme/core:docs/rfc-01.md"))
        self.assertTrue(is_valid_document_id("github:acme/core#123"))
        self.assertTrue(is_valid_document_id("confluence:987654321"))
        self.assertTrue(is_valid_document_id("gdoc:1AbC_dEf-99"))
        self.assertTrue(is_valid_document_id("writing:payments-v2"))

        self.assertFalse(is_valid_document_id(""))
        self.assertFalse(is_valid_document_id("github:acme/core"))
        self.assertFalse(is_valid_document_id("github:acme/core#abc"))
        self.assertFalse(is_valid_document_id("notion:123"))

    def test_normalized_comments_render_and_validate(self) -> None:
        empty_md = render_comments_markdown([])
        self.assertEqual(validate_comments_markdown(empty_md), [])

        comments = [
            CommentItem(
                comment_id="c1",
                author="alice",
                time="2026-12-03T10:00:00Z",
                body="Check retry cap here.",
                anchor_quote="retry_count < 100",
                location="src/worker.py:12",
                resolved=False,
                replies=(
                    CommentReply(
                        author="bob",
                        time="2026-12-03T10:15:00Z",
                        body="Lowered to 5 with backoff.",
                    ),
                ),
            ),
            CommentItem(
                comment_id="c2",
                author="carol",
                time="2026-12-03T11:00:00Z",
                body="LGTM on schema.",
                resolved=True,
            ),
        ]
        rendered = render_comments_markdown(comments)
        self.assertEqual(validate_comments_markdown(rendered), [])
        self.assertIn("## Comment 1 [open]", rendered)
        self.assertIn("## Comment 2 [resolved]", rendered)
        self.assertIn("> retry_count < 100", rendered)
        self.assertIn("### Replies", rendered)

        bad_md = (
            "# Comments\n\nTotal: 1 (1 open, 0 resolved)\n\n## Comment 1 [open]\nMissing metadata\n"
        )
        errs = validate_comments_markdown(bad_md)
        self.assertTrue(errs)

    def test_count_open_questions_ignores_legend_and_comments(self) -> None:
        text = (
            default_questions_markdown("Demo")
            + "\n- [open] First real open question\n"
            + "- [answered] Resolved by section 2\n"
            + "1. [open] Second real open question\n"
            + "```markdown\n- [open] ignored code sample\n```\n"
        )
        self.assertEqual(count_open_questions(text), 2)

    def _make_valid_review_package(self, base: Path) -> Path:
        pkg = base / "reviews" / "2026-12-03-orders-rfc"
        r1 = pkg / "rounds" / "01"
        (r1 / "context").mkdir(parents=True, exist_ok=True)
        (pkg / "questions.md").write_text(
            default_questions_markdown("Orders RFC"), encoding="utf-8"
        )
        (r1 / "document.md").write_text("# Orders RFC\n\nProposal body.\n", encoding="utf-8")
        (r1 / "comments.md").write_text(render_comments_markdown([]), encoding="utf-8")

        manifest = PackageManifest(
            document_id="confluence:445566",
            source=SourceInfo(
                type="confluence",
                url="https://wiki.example.com/pages/445566",
                title="Orders RFC",
                author="Alice",
            ),
            kind="review",
            state="in-progress",
            verdict=None,
            rounds=[
                RoundEntry(
                    round=1,
                    fetched_at="2026-12-03T12:00:00Z",
                    revision_id="3",
                    files=("document.md", "comments.md"),
                )
            ],
            context=[
                ContextItem(
                    document_id="github:acme/core:README.md",
                    title="Core README",
                    url="https://github.com/acme/core/blob/main/README.md",
                    version="abc123",
                    file="rounds/01/context/core-readme.md",
                )
            ],
            links=LinksInfo(kaban_card_id="reviews/card-1"),
            tags=["orders"],
        )
        (r1 / "context" / "core-readme.md").write_text("# Core README\n", encoding="utf-8")
        save_manifest_file(pkg / "manifest.yaml", manifest)
        return pkg

    def test_validate_package_valid_and_invalid_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = self._make_valid_review_package(root)
            res = validate_package(pkg)
            self.assertTrue(res.ok, res.errors)

            # Break round monotonicity by adding stray unindexed round dir.
            (pkg / "rounds" / "02").mkdir()
            bad_res = validate_package(pkg)
            self.assertFalse(bad_res.ok)
            self.assertTrue(any("do not match manifest rounds" in e for e in bad_res.errors))
            (pkg / "rounds" / "02").rmdir()

            # Closed without closing.md or verdict fails validation.
            manifest_path = pkg / "manifest.yaml"
            raw = load_yaml(manifest_path.read_text(encoding="utf-8"))
            raw["state"] = "closed"
            manifest_path.write_text(dump_yaml(raw), encoding="utf-8")
            closed_err = validate_package(pkg)
            self.assertFalse(closed_err.ok)
            self.assertTrue(any("verdict" in e for e in closed_err.errors))
            self.assertTrue(any("closing.md" in e for e in closed_err.errors))


if __name__ == "__main__":
    unittest.main()
