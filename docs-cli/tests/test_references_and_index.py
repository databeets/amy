"""Integration tests for depth-1 reference ingestion, prior-review memory, and workspace index."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from amy_docs.adapters.base import AdapterError, ChildRef, FetchedDocument
from amy_docs.contract import load_manifest_file
from amy_docs.indexer import rebuild_index
from amy_docs.lifecycle import close_package, ingest_document
from amy_docs.references import extract_referenced_urls
from amy_docs.validator import validate_package


class ReferencesAndIndexTests(unittest.TestCase):
    def test_extract_referenced_urls_ignores_images_and_strips_punct(self) -> None:
        md = (
            "See [Spec](https://github.com/acme/core/blob/main/spec.md), "
            "![diagram](https://example.com/diagram.png), "
            "<https://wiki.example.com/pages/101>, and "
            "https://docs.google.com/document/d/abc_123/edit."
        )
        urls = extract_referenced_urls(md)
        self.assertEqual(
            urls,
            [
                "https://github.com/acme/core/blob/main/spec.md",
                "https://wiki.example.com/pages/101",
                "https://docs.google.com/document/d/abc_123/edit",
            ],
        )

    def test_depth1_context_prior_review_memory_and_unfetched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)

            # 1. Create and close an earlier review for confluence:200 with open Qs + closing.md.
            prior_doc = FetchedDocument(
                document_id="confluence:200",
                source_type="confluence",
                url="https://wiki.example.com/pages/200",
                title="Auth Service Spec",
                author="Alice",
                revision_id="4",
                markdown="# Auth Service Spec\n\nVersion 4 content.\n",
            )
            prior_res = ingest_document(
                prior_doc,
                workspace_dir=ws,
                kind="review",
                fetch_context=False,
                today_date="2026-11-20",
                now_iso="2026-11-20T10:00:00Z",
            )
            q_file = prior_res.package_dir / "questions.md"
            q_file.write_text(
                q_file.read_text(encoding="utf-8")
                + "\n- [open] Is token rotation backward compatible?\n"
                + "- [answered] Covered in section 3.\n",
                encoding="utf-8",
            )
            close_package(
                prior_res.package_dir,
                workspace_dir=ws,
                verdict="approved-with-comments",
                closing_text="Approved once token rotation grace window is documented.\n",
            )

            # 2. Ingest a new RFC linking confluence:200, a GitHub doc (with a depth-2 link),
            #    an unsupported Notion link, and an unscraped Google Doc.
            main_doc = FetchedDocument(
                document_id="confluence:300",
                source_type="confluence",
                url="https://wiki.example.com/pages/300",
                title="Gateway Redesign",
                author="Bob",
                revision_id="1",
                markdown=(
                    "# Gateway Redesign\n\n"
                    "Depends on [Auth Spec](https://wiki.example.com/pages/200) and "
                    "[Schema](https://github.com/acme/core/blob/main/schema.md).\n"
                    "Also see https://notion.so/team/notes and "
                    "https://docs.google.com/document/d/unscrapedDoc1/edit.\n"
                ),
                related_refs=(
                    ChildRef(
                        document_id="confluence:301",
                        title="Gateway Subpage",
                        url="https://wiki.example.com/pages/301",
                        version="2",
                        relation="child",
                    ),
                ),
            )

            fetched_urls: list[str] = []

            def fake_ref_fetcher(url: str) -> FetchedDocument:
                fetched_urls.append(url)
                if url == "https://wiki.example.com/pages/200":
                    return FetchedDocument(
                        document_id="confluence:200",
                        source_type="confluence",
                        url=url,
                        title="Auth Service Spec",
                        author="Alice",
                        revision_id="5",  # fresher version fetched!
                        markdown="# Auth Service Spec\n\nFresh version 5.\n",
                    )
                if url == "https://wiki.example.com/pages/301":
                    return FetchedDocument(
                        document_id="confluence:301",
                        source_type="confluence",
                        url=url,
                        title="Gateway Subpage",
                        author="Bob",
                        revision_id="2",
                        markdown="# Gateway Subpage\n\nSubpage body.\n",
                    )
                if url == "https://github.com/acme/core/blob/main/schema.md":
                    return FetchedDocument(
                        document_id="github:acme/core:schema.md",
                        source_type="github",
                        url=url,
                        title="Core Schema",
                        author="Carol",
                        revision_id="sha1",
                        markdown=(
                            "# Core Schema\n\n"
                            "Depth-2 link should NOT be fetched: https://github.com/acme/core/blob/main/depth2.md\n"
                        ),
                    )
                raise AdapterError("Need MCP for Google Doc", needs_mcp=True)

            res = ingest_document(
                main_doc,
                workspace_dir=ws,
                kind="review",
                tags=["gateway"],
                ref_fetcher=fake_ref_fetcher,
                today_date="2026-12-03",
                now_iso="2026-12-03T12:00:00Z",
            )
            self.assertTrue(res.validation.ok, res.validation.errors)
            # Confirm depth-2 link was never fetched.
            self.assertNotIn("https://github.com/acme/core/blob/main/depth2.md", fetched_urls)

            ctx_dir = res.package_dir / "rounds" / "01" / "context"
            self.assertTrue((ctx_dir / "auth-service-spec.md").is_file())
            self.assertIn(
                "Fresh version 5",
                (ctx_dir / "auth-service-spec.md").read_text(encoding="utf-8"),
            )
            self.assertTrue((ctx_dir / "gateway-subpage.md").is_file())
            self.assertTrue((ctx_dir / "core-schema.md").is_file())

            prior_mem = ctx_dir / "auth-service-spec-prior-review.md"
            self.assertTrue(prior_mem.is_file())
            prior_text = prior_mem.read_text(encoding="utf-8")
            self.assertIn("Approved once token rotation grace window is documented.", prior_text)
            self.assertIn("Is token rotation backward compatible?", prior_text)

            unfetched = (ctx_dir / "UNFETCHED.md").read_text(encoding="utf-8")
            self.assertIn("https://notion.so/team/notes", unfetched)
            self.assertIn("https://docs.google.com/document/d/unscrapedDoc1/edit", unfetched)

            manifest = load_manifest_file(res.package_dir / "manifest.yaml")
            ctx_by_id = {c.document_id: c for c in manifest.context}
            self.assertEqual(ctx_by_id["confluence:200"].version, "5")
            self.assertEqual(
                ctx_by_id["confluence:200"].prior_review_file,
                "rounds/01/context/auth-service-spec-prior-review.md",
            )

    def test_index_supports_year_subfolders_sorting_and_open_question_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # Test year-subfolder indexing under reviews/2025/.
            doc_wait = FetchedDocument(
                document_id="github:acme/core:waiting.md",
                source_type="github",
                url="https://github.com/acme/core/blob/main/waiting.md",
                title="Waiting Doc",
                author="Alice",
                revision_id="rev-w",
                markdown="# Waiting Doc\n",
            )
            r_wait = ingest_document(
                doc_wait,
                workspace_dir=ws,
                fetch_context=False,
                today_date="2026-12-01",
                now_iso="2026-12-01T10:00:00Z",
            )
            m_wait = load_manifest_file(r_wait.package_dir / "manifest.yaml")
            m_wait.state = "waiting-on-author"
            (r_wait.package_dir / "manifest.yaml").write_text(m_wait.to_yaml(), encoding="utf-8")
            q_wait = r_wait.package_dir / "questions.md"
            q_wait.write_text(
                q_wait.read_text(encoding="utf-8") + "\n- [open] Open Q1\n- [open] Open Q2\n",
                encoding="utf-8",
            )

            # Active package.
            doc_active = FetchedDocument(
                document_id="github:acme/core:active.md",
                source_type="github",
                url="https://github.com/acme/core/blob/main/active.md",
                title="Active Doc",
                author="Bob",
                revision_id="rev-a",
                markdown="# Active Doc\n",
            )
            ingest_document(
                doc_active,
                workspace_dir=ws,
                fetch_context=False,
                today_date="2026-12-02",
                now_iso="2026-12-02T10:00:00Z",
            )

            # Closed package inside year subfolder reviews/2025/2025-11-01-old-doc/.
            doc_old = FetchedDocument(
                document_id="confluence:999",
                source_type="confluence",
                url="https://wiki.example.com/pages/999",
                title="Old Doc",
                author="Carol",
                revision_id="1",
                markdown="# Old Doc\n",
            )
            r_old = ingest_document(
                doc_old,
                workspace_dir=ws,
                fetch_context=False,
                today_date="2025-11-01",
                now_iso="2025-11-01T10:00:00Z",
            )
            close_package(
                r_old.package_dir,
                workspace_dir=ws,
                verdict="approved",
                closing_text="Shipped cleanly.\n",
            )
            year_dir = ws / "reviews" / "2025"
            year_dir.mkdir(parents=True)
            moved = r_old.package_dir.rename(year_dir / r_old.package_dir.name)
            self.assertTrue(validate_package(moved).ok)

            snap = rebuild_index(ws)
            self.assertEqual(len(snap.entries), 3)
            idx_json = json.loads((ws / "INDEX.json").read_text(encoding="utf-8"))
            self.assertEqual(
                idx_json["by_document_id"]["github:acme/core:waiting.md"]["open_questions"],
                2,
            )
            self.assertEqual(
                idx_json["by_document_id"]["confluence:999"]["path"],
                "reviews/2025/2025-11-01-old-doc",
            )

            idx_md = (ws / "INDEX.md").read_text(encoding="utf-8")
            pos_in_prog = idx_md.index("## In Progress")
            pos_wait = idx_md.index("## Waiting on Author")
            pos_closed = idx_md.index("## Closed")
            self.assertLess(pos_in_prog, pos_wait)
            self.assertLess(pos_wait, pos_closed)
            self.assertLess(idx_md.index("Active Doc"), idx_md.index("Waiting Doc"))
            self.assertLess(idx_md.index("Waiting Doc"), idx_md.index("Old Doc"))


if __name__ == "__main__":
    unittest.main()
