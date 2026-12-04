"""Unit tests for Confluence XHTML->Markdown, GitHub, and Google Docs adapters."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from amy_docs.adapters.confluence import fetch_confluence_document, parse_confluence_url
from amy_docs.adapters.confluence_md import confluence_storage_to_markdown
from amy_docs.adapters.gdocs import (
    GDocsNotFoundError,
    fetch_gdoc_from_scraper,
    pack_gdoc_payload,
    parse_gdoc_url,
)
from amy_docs.adapters.github import fetch_github_document, parse_github_url
from amy_docs.contract import render_comments_markdown, validate_comments_markdown


class ConfluenceMarkdownTests(unittest.TestCase):
    def test_storage_xhtml_macros_lists_tables_and_formatting(self) -> None:
        xhtml = """
        <h1>Payments Architecture</h1>
        <p>Use <strong>idempotency keys</strong> and <em>bounded retries</em> via
        <code>Idempotency-Key</code>. See <a href="https://example.com/spec">Spec</a>.</p>
        <ul>
          <li>First item
            <ul>
              <li>Nested child</li>
            </ul>
          </li>
          <li>Second item</li>
        </ul>
        <ac:task-list>
          <ac:task>
            <ac:task-status>complete</ac:task-status>
            <ac:task-body>Define SLOs</ac:task-body>
          </ac:task>
          <ac:task>
            <ac:task-status>incomplete</ac:task-status>
            <ac:task-body>Add chaos test</ac:task-body>
          </ac:task>
        </ac:task-list>
        <table>
          <thead><tr><th>Service</th><th>Owner</th></tr></thead>
          <tbody><tr><td>Orders</td><td>Platform</td></tr></tbody>
        </table>
        <ac:structured-macro ac:name="code">
          <ac:parameter ac:name="language">python</ac:parameter>
          <ac:plain-text-body><![CDATA[def check(x):
    return x < 10]]></ac:plain-text-body>
        </ac:structured-macro>
        <ac:structured-macro ac:name="warning">
          <ac:parameter ac:name="title">Migration Risk</ac:parameter>
          <ac:rich-text-body><p>Backfill before enabling dual-read.</p></ac:rich-text-body>
        </ac:structured-macro>
        <ac:structured-macro ac:name="jira">
          <ac:parameter ac:name="key">PLAT-42</ac:parameter>
          <ac:parameter ac:name="server">https://jira.example.com</ac:parameter>
        </ac:structured-macro>
        <ac:structured-macro ac:name="info">
          <ac:rich-text-body><p>Info callout body.</p></ac:rich-text-body>
        </ac:structured-macro>
        <p>Linked <ac:link><ri:page ri:content-title="ADR-001" ri:space-key="ENG"/></ac:link>.</p>
        """
        md = confluence_storage_to_markdown(xhtml)
        self.assertIn("# Payments Architecture", md)
        self.assertIn("**idempotency keys**", md)
        self.assertIn("*bounded retries*", md)
        self.assertIn("`Idempotency-Key`", md)
        self.assertIn("[Spec](https://example.com/spec)", md)
        self.assertIn("- First item", md)
        self.assertIn("  - Nested child", md)
        self.assertIn("- [x] Define SLOs", md)
        self.assertIn("- [ ] Add chaos test", md)
        self.assertIn("| Service | Owner |", md)
        self.assertIn("| Orders | Platform |", md)
        self.assertIn("```python\ndef check(x):\n    return x < 10\n```", md)
        self.assertIn("> **WARNING — Migration Risk**:\n> Backfill before enabling dual-read.", md)
        self.assertIn("[PLAT-42](https://jira.example.com/browse/PLAT-42)", md)
        self.assertIn("> **INFO**:\n> Info callout body.", md)
        self.assertIn("[ENG:ADR-001]", md)


class ConfluenceAdapterTests(unittest.TestCase):
    def test_url_parsing(self) -> None:
        t1 = parse_confluence_url("https://acme.atlassian.net/wiki/spaces/ENG/pages/123456/My+Doc")
        self.assertEqual(t1.document_id, "confluence:123456")
        self.assertEqual(t1.base_url, "https://acme.atlassian.net/wiki")

        t2 = parse_confluence_url("https://wiki.example.com/pages/viewpage.action?pageId=998877")
        self.assertEqual(t2.document_id, "confluence:998877")
        self.assertEqual(t2.base_url, "https://wiki.example.com")

    def test_fetch_confluence_document_with_comments_children_and_siblings(self) -> None:
        def fake_getter(url: str, headers: dict[str, str], timeout: float) -> Any:
            _ = (headers, timeout)
            path = urlsplit(url).path
            if path.endswith("/rest/api/content/100"):
                return {
                    "id": "100",
                    "title": "Checkout RFC",
                    "version": {"number": 7},
                    "space": {"key": "PAY"},
                    "history": {"createdBy": {"displayName": "Alice"}},
                    "ancestors": [{"id": "50", "title": "Parent"}],
                    "body": {"storage": {"value": "<p>Core checkout design.</p>"}},
                    "_links": {"base": "https://wiki.example.com", "webui": "/pages/100"},
                    "children": {
                        "page": {
                            "results": [
                                {
                                    "id": "101",
                                    "title": "Checkout Sequence Appendix",
                                    "version": {"number": 2},
                                    "_links": {"webui": "/pages/101"},
                                }
                            ]
                        }
                    },
                }
            if path.endswith("/rest/api/content/100/child/comment"):
                return {
                    "results": [
                        {
                            "id": "9001",
                            "history": {
                                "createdBy": {"displayName": "Bob"},
                                "createdDate": "2026-12-03T09:00:00Z",
                            },
                            "extensions": {
                                "location": "inline",
                                "inlineProperties": {"originalSelection": "Core checkout"},
                                "resolution": {"status": "open"},
                            },
                            "body": {"storage": {"value": "<p>What is timeout budget?</p>"}},
                        },
                        {
                            "id": "9002",
                            "ancestors": [{"id": "9001"}],
                            "history": {
                                "createdBy": {"displayName": "Alice"},
                                "createdDate": "2026-12-03T09:10:00Z",
                            },
                            "extensions": {"location": "inline"},
                            "body": {"storage": {"value": "<p>250ms p99.</p>"}},
                        },
                    ]
                }
            if path.endswith("/rest/api/content/50/child/page"):
                return {
                    "results": [
                        {"id": "100", "title": "Checkout RFC", "version": {"number": 7}},
                        {"id": "102", "title": "Ledger Sibling", "version": {"number": 4}},
                    ]
                }
            raise AssertionError(f"Unexpected Confluence URL: {url}")

        doc = fetch_confluence_document(
            "https://wiki.example.com/pages/100",
            token="tok",
            getter=fake_getter,
        )
        self.assertEqual(doc.document_id, "confluence:100")
        self.assertEqual(doc.revision_id, "7")
        self.assertEqual(doc.author, "Alice")
        self.assertIn("# Checkout RFC", doc.markdown)
        self.assertIn("Core checkout design.", doc.markdown)
        self.assertEqual(len(doc.comments), 1)
        self.assertEqual(doc.comments[0].anchor_quote, "Core checkout")
        self.assertEqual(len(doc.comments[0].replies), 1)
        self.assertEqual(doc.comments[0].replies[0].body, "250ms p99.")
        self.assertEqual(validate_comments_markdown(render_comments_markdown(doc.comments)), [])
        rel_ids = {r.document_id: r.relation for r in doc.related_refs}
        self.assertEqual(rel_ids, {"confluence:101": "child", "confluence:102": "sibling"})


class GitHubAdapterTests(unittest.TestCase):
    def test_url_parsing(self) -> None:
        f_target = parse_github_url("https://github.com/acme/core/blob/main/docs/rfc.md")
        self.assertEqual(f_target.document_id, "github:acme/core:docs/rfc.md")
        pr_target = parse_github_url("https://github.com/acme/core/pull/42/files")
        self.assertEqual(pr_target.document_id, "github:acme/core#42")

    def test_fetch_file_and_pr_with_mock_transport(self) -> None:
        encoded = base64.b64encode(b"# Orders RFC\n\nText here.\n").decode("ascii")

        def fake_getter(url: str, headers: dict[str, str], timeout: float) -> Any:
            _ = (headers, timeout)
            path = urlsplit(url).path
            if path == "/repos/acme/core/contents/docs/rfc.md":
                return {
                    "content": encoded,
                    "encoding": "base64",
                    "sha": "blobsha1",
                    "html_url": "https://github.com/acme/core/blob/main/docs/rfc.md",
                }
            if path == "/repos/acme/core/commits":
                return [{"sha": "commitsha999", "author": {"login": "alice"}}]
            if path == "/repos/acme/core/pulls/42":
                return {
                    "number": 42,
                    "title": "Add outbox pattern",
                    "body": "Implements transactional outbox.",
                    "user": {"login": "bob"},
                    "base": {"ref": "main"},
                    "head": {"ref": "feat/outbox", "sha": "headsha42"},
                    "state": "open",
                    "html_url": "https://github.com/acme/core/pull/42",
                }
            if path == "/repos/acme/core/pulls/42/files":
                return [
                    {
                        "filename": "src/outbox.py",
                        "status": "added",
                        "additions": 20,
                        "deletions": 0,
                        "patch": "@@ -0,0 +1,2 @@\n+def enqueue():\n+    pass",
                    }
                ]
            if path == "/repos/acme/core/pulls/42/comments":
                return [
                    {
                        "id": 11,
                        "user": {"login": "carol"},
                        "created_at": "2026-12-03T10:00:00Z",
                        "path": "src/outbox.py",
                        "line": 1,
                        "diff_hunk": "+def enqueue():",
                        "body": "Does this run inside the same DB tx?",
                    },
                    {
                        "id": 12,
                        "in_reply_to_id": 11,
                        "user": {"login": "bob"},
                        "created_at": "2026-12-03T10:05:00Z",
                        "body": "Yes, shares connection.",
                    },
                ]
            if path == "/repos/acme/core/issues/42/comments":
                return [
                    {
                        "id": 21,
                        "user": {"login": "dave"},
                        "created_at": "2026-12-03T11:00:00Z",
                        "body": "Please link load test results.",
                    }
                ]
            if path == "/repos/acme/core/pulls/42/reviews":
                return []
            raise AssertionError(f"Unexpected GitHub URL: {url}")

        file_doc = fetch_github_document(
            "https://github.com/acme/core/blob/main/docs/rfc.md",
            token="ghp_test",
            getter=fake_getter,
        )
        self.assertEqual(file_doc.document_id, "github:acme/core:docs/rfc.md")
        self.assertEqual(file_doc.revision_id, "commitsha999")
        self.assertEqual(file_doc.author, "alice")
        self.assertEqual(file_doc.title, "Orders RFC")

        pr_doc = fetch_github_document(
            "https://github.com/acme/core/pull/42",
            token="ghp_test",
            getter=fake_getter,
        )
        self.assertEqual(pr_doc.document_id, "github:acme/core#42")
        self.assertEqual(pr_doc.revision_id, "headsha42")
        self.assertEqual(len(pr_doc.comments), 2)
        self.assertEqual(pr_doc.comments[0].location, "src/outbox.py:1")
        self.assertEqual(len(pr_doc.comments[0].replies), 1)
        self.assertEqual(validate_comments_markdown(render_comments_markdown(pr_doc.comments)), [])

    def test_gh_cli_fallback_when_no_token(self) -> None:
        encoded = base64.b64encode(b"# CLI Doc\n").decode("ascii")

        def fake_gh(cmd: list[str]) -> str:
            if "/contents/" in cmd[-1]:
                return json.dumps({"content": encoded, "encoding": "base64", "sha": "s1"})
            if "/commits" in cmd[-1]:
                return json.dumps([{"sha": "c1", "author": {"login": "cliuser"}}])
            raise AssertionError(cmd)

        doc = fetch_github_document(
            "https://github.com/acme/core/blob/main/doc.md",
            token="",
            gh_runner=fake_gh,
        )
        self.assertEqual(doc.revision_id, "c1")
        self.assertEqual(doc.author, "cliuser")


class GDocsAdapterTests(unittest.TestCase):
    def test_tier_a_scraper_and_tier_b_pack_payload(self) -> None:
        target = parse_gdoc_url("https://docs.google.com/document/d/1DocAbc_123/edit?tab=t.0")
        self.assertEqual(target.document_id, "gdoc:1DocAbc_123")

        with tempfile.TemporaryDirectory() as tmp:
            scraper = Path(tmp)
            doc_dir = scraper / "1DocAbc_123"
            (doc_dir / "tabs").mkdir(parents=True)
            (doc_dir / "tabs" / "overview.md").write_text("# Overview\nHello.\n", encoding="utf-8")
            (doc_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "title": "Q1 Strategy",
                        "author": "Alice",
                        "revision_id": "rev-5",
                        "current_tab": "overview",
                    }
                ),
                encoding="utf-8",
            )
            (doc_dir / "comments.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "gc1",
                            "author": "Bob",
                            "time": "2026-12-03T08:00:00Z",
                            "body": "Clarify scope",
                            "anchor_quote": "Hello.",
                            "resolved": False,
                        }
                    ]
                ),
                encoding="utf-8",
            )

            fetched = fetch_gdoc_from_scraper(
                "https://docs.google.com/document/d/1DocAbc_123/edit",
                scraper_dir=scraper,
            )
            self.assertEqual(fetched.document_id, "gdoc:1DocAbc_123")
            self.assertEqual(fetched.revision_id, "rev-5")
            self.assertEqual(len(fetched.tabs), 1)
            self.assertEqual(len(fetched.comments), 1)

            with self.assertRaises(GDocsNotFoundError) as ctx:
                fetch_gdoc_from_scraper(
                    "https://docs.google.com/document/d/missingDoc99/edit",
                    scraper_dir=scraper,
                )
            self.assertTrue(ctx.exception.needs_mcp)

        packed = pack_gdoc_payload(
            {
                "doc_id": "1MultiTabDoc",
                "title": "Multi Tab RFC",
                "author": "Carol",
                "revision_id": "rev-12",
                "tabs": [
                    {"name": "Proposal", "markdown": "Proposal text"},
                    {"name": "Appendix", "markdown": "Appendix text"},
                ],
                "comments": [],
            }
        )
        self.assertEqual(packed.document_id, "gdoc:1MultiTabDoc")
        self.assertEqual(packed.current_tab, "Proposal")
        self.assertEqual(len(packed.tabs), 2)
        self.assertIn("## Tab: Proposal", packed.markdown)
        self.assertIn("## Tab: Appendix", packed.markdown)


if __name__ == "__main__":
    unittest.main()
