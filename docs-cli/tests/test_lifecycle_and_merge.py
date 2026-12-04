"""Tests for package lifecycle, refresh, pack-gdoc, close, 3-way sync-merge, and doctor."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from amy_docs.adapters.base import FetchedDocument
from amy_docs.cli import main as cli_main
from amy_docs.contract import load_manifest_file
from amy_docs.doctor import run_doctor
from amy_docs.lifecycle import (
    close_package,
    fetch_into_workspace,
    init_writing_package,
    refresh_package,
)
from amy_docs.validator import validate_package
from amy_docs.writing_sync import merge_three_way


class _FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body


class _FakeHTTPConnection:
    calls: list[tuple[str, str, str, dict[str, str]]] = []

    def __init__(self, netloc: str, timeout: float = 10.0) -> None:
        self.netloc = netloc
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.calls.append(
            (
                self.netloc,
                method,
                path,
                json.loads((body or b"{}").decode("utf-8")),
            )
        )
        _ = headers

    def getresponse(self) -> _FakeResponse:
        return _FakeResponse(200, json.dumps({"id": "c1", "lane": "done"}).encode("utf-8"))

    def close(self) -> None:
        return None


class LifecycleAndMergeTests(unittest.TestCase):
    def test_fetch_appends_round_with_raw_diff_and_refresh_skips_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            revisions = [
                ("rev-1", "# Design\n\nParagraph one.\n\nParagraph two.\n"),
                ("rev-1", "# Design\n\nParagraph one.\n\nParagraph two.\n"),
                ("rev-2", "# Design\n\nParagraph one updated.\n\nParagraph two.\n"),
            ]
            idx = 0

            def fake_fetcher(url: str) -> FetchedDocument:
                rev, body = revisions[min(idx, len(revisions) - 1)]
                return FetchedDocument(
                    document_id="confluence:777",
                    source_type="confluence",
                    url=url,
                    title="Design Doc",
                    author="Alice",
                    revision_id=rev,
                    markdown=body,
                )

            res1 = fetch_into_workspace(
                "https://wiki.example.com/pages/777",
                workspace_dir=ws,
                fetch_context=False,
                fetcher=fake_fetcher,
            )
            self.assertTrue(res1.created_package)
            self.assertEqual(res1.round_number, 1)

            # Round 1 directory must remain untouched across refresh/re-fetch.
            r1_doc = res1.package_dir / "rounds" / "01" / "document.md"
            r1_before = r1_doc.read_text(encoding="utf-8")

            # Index=1 has same rev-1 -> refresh must skip creating round 02.
            idx = 1
            skipped_res = refresh_package(
                res1.package_dir,
                workspace_dir=ws,
                fetch_context=False,
                fetcher=fake_fetcher,
            )
            self.assertTrue(skipped_res.skipped)
            self.assertEqual(skipped_res.round_number, 1)
            self.assertFalse((res1.package_dir / "rounds" / "02").exists())

            # --force on unchanged revision creates round 02 anyway.
            forced_res = refresh_package(
                res1.package_dir,
                workspace_dir=ws,
                force=True,
                fetch_context=False,
                fetcher=fake_fetcher,
            )
            self.assertFalse(forced_res.skipped)
            self.assertEqual(forced_res.round_number, 2)
            self.assertTrue((res1.package_dir / "rounds" / "02" / "raw.diff").is_file())

            # Index=2 has new rev-2 -> fetch adds round 03 with raw.diff.
            idx = 2
            res3 = fetch_into_workspace(
                "https://wiki.example.com/pages/777",
                workspace_dir=ws,
                fetch_context=False,
                fetcher=fake_fetcher,
            )
            self.assertFalse(res3.created_package)
            self.assertEqual(res3.package_dir, res1.package_dir)
            self.assertEqual(res3.round_number, 3)
            diff_txt = (res3.package_dir / "rounds" / "03" / "raw.diff").read_text(encoding="utf-8")
            self.assertIn("-Paragraph one.", diff_txt)
            self.assertIn("+Paragraph one updated.", diff_txt)
            self.assertEqual(r1_doc.read_text(encoding="utf-8"), r1_before)
            self.assertTrue(validate_package(res3.package_dir).ok)

    def test_close_writes_verdict_and_moves_kaban_card_without_moving_folder(self) -> None:
        _FakeHTTPConnection.calls.clear()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            res = fetch_into_workspace(
                "https://github.com/acme/core/pull/9",
                workspace_dir=ws,
                kaban_card_id="reviews/c1",
                fetch_context=False,
                fetcher=lambda u: FetchedDocument(
                    document_id="github:acme/core#9",
                    source_type="github",
                    url=u,
                    title="Cache Refactor",
                    author="Bob",
                    revision_id="sha9",
                    markdown="# Cache Refactor\n\nBody.\n",
                ),
            )
            orig_dir = res.package_dir
            with patch("http.client.HTTPConnection", _FakeHTTPConnection):
                close_res = close_package(
                    orig_dir,
                    workspace_dir=ws,
                    verdict="approved",
                    closing_text="Looks solid; rollback path verified.\n",
                    kaban_url="http://127.0.0.1:4180",
                )
            self.assertEqual(close_res.package_dir, orig_dir)
            self.assertTrue(orig_dir.is_dir())
            self.assertEqual(close_res.manifest.state, "closed")
            self.assertEqual(close_res.manifest.verdict, "approved")
            self.assertTrue(close_res.kaban_moved)
            self.assertEqual(
                _FakeHTTPConnection.calls,
                [
                    (
                        "127.0.0.1:4180",
                        "POST",
                        "/api/v1/boards/reviews/cards/c1/move",
                        {"lane": "done", "actor": "owner"},
                    )
                ],
            )

    def test_init_writing_and_cli_pack_gdoc_and_sync_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            pkg_dir, manifest, val, _ = init_writing_package(
                "api-gateway-v2",
                title="API Gateway v2",
                workspace_dir=ws,
                author="Alice",
                tags=["architecture"],
            )
            self.assertTrue(val.ok, val.errors)
            self.assertEqual(manifest.kind, "writing")
            self.assertTrue((pkg_dir / "materials").is_dir())
            self.assertTrue((pkg_dir / "drafts" / "draft.md").is_file())

            payload_path = ws / "gdoc.json"
            payload_path.write_text(
                json.dumps(
                    {
                        "doc_id": "1GdocPacked",
                        "url": "https://docs.google.com/document/d/1GdocPacked/edit",
                        "title": "Packed Google Doc",
                        "author": "Bob",
                        "revision_id": "r10",
                        "tabs": [{"name": "Main", "markdown": "# Main\n\nBody."}],
                        "comments": [],
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "pack-gdoc",
                        "--workspace",
                        str(ws),
                        "--input",
                        str(payload_path),
                        "--no-context",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            out: dict[str, Any] = json.loads(buf.getvalue())
            self.assertEqual(out["document_id"], "gdoc:1GdocPacked")
            self.assertEqual(out["round"], 1)
            packed_pkg = Path(out["package_dir"])
            self.assertTrue((packed_pkg / "rounds" / "01" / "tabs" / "main.md").is_file())
            self.assertTrue(validate_package(packed_pkg).ok)
            self.assertEqual(load_manifest_file(packed_pkg / "manifest.yaml").current_tab, "Main")

            # CLI validate & sync-merge round-trip
            base_f = ws / "base.md"
            local_f = ws / "local.md"
            remote_f = ws / "remote.md"
            merged_f = ws / "merged.md"
            patch_f = ws / "patch.md"
            base_f.write_text("# Doc\n\n## A\n\nBase A.\n\n## B\n\nBase B.\n", encoding="utf-8")
            local_f.write_text("# Doc\n\n## A\n\nLocal A.\n\n## B\n\nBase B.\n", encoding="utf-8")
            remote_f.write_text("# Doc\n\n## A\n\nBase A.\n\n## B\n\nRemote B.\n", encoding="utf-8")

            m_buf = io.StringIO()
            with redirect_stdout(m_buf):
                m_rc = cli_main(
                    [
                        "sync-merge",
                        "--base",
                        str(base_f),
                        "--local",
                        str(local_f),
                        "--remote",
                        str(remote_f),
                        "--out",
                        str(merged_f),
                        "--patch-out",
                        str(patch_f),
                        "--json",
                    ]
                )
            self.assertEqual(m_rc, 0)
            m_json = json.loads(m_buf.getvalue())
            self.assertEqual(m_json["conflicts"], 0)
            self.assertIn("Local A.", merged_f.read_text(encoding="utf-8"))
            self.assertIn("Remote B.", merged_f.read_text(encoding="utf-8"))
            self.assertIn("Local A.", patch_f.read_text(encoding="utf-8"))

    def test_three_way_sync_merge_automerge_conflict_and_patch_list(self) -> None:
        base = (
            "# Title\n\n"
            "## Intro\n\n"
            "Original intro paragraph.\n\n"
            "## Design\n\n"
            "Original design paragraph.\n\n"
            "```python\n"
            "def f():\n\n"
            "    return 1\n"
            "```\n\n"
            "## Rollout\n\n"
            "Original rollout paragraph.\n"
        )
        local = (
            "# Title\n\n"
            "## Intro\n\n"
            "Original intro paragraph.\n\n"
            "## Design\n\n"
            "Local updated design with idempotency key.\n\n"
            "```python\n"
            "def f():\n\n"
            "    return 1\n"
            "```\n\n"
            "## Rollout\n\n"
            "Original rollout paragraph.\n"
        )
        remote = (
            "# Title\n\n"
            "## Intro\n\n"
            "Reviewer tweaked intro wording.\n\n"
            "## Design\n\n"
            "Original design paragraph.\n\n"
            "```python\n"
            "def f():\n\n"
            "    return 1\n"
            "```\n\n"
            "## Rollout\n\n"
            "Original rollout paragraph.\n"
        )
        clean_res = merge_three_way(base, local, remote)
        self.assertEqual(clean_res.conflicts, 0)
        self.assertEqual(clean_res.auto_merged, 2)
        self.assertIn("Reviewer tweaked intro wording.", clean_res.merged_markdown)
        self.assertIn("Local updated design with idempotency key.", clean_res.merged_markdown)
        # Patch Change List transforms Remote -> Merged, so only ## Design change appears!
        self.assertIn("## # Title / ## Design", clean_res.patch_markdown)
        self.assertIn("Original design paragraph.", clean_res.patch_markdown)
        self.assertIn("Local updated design with idempotency key.", clean_res.patch_markdown)
        self.assertNotIn("Reviewer tweaked intro wording.", clean_res.patch_markdown)

        # Now create a real conflict on Rollout paragraph.
        local_conflict = local.replace("Original rollout paragraph.", "Local phased canary.")
        remote_conflict = remote.replace("Original rollout paragraph.", "Remote big-bang cutover.")
        conflict_res = merge_three_way(base, local_conflict, remote_conflict)
        self.assertEqual(conflict_res.conflicts, 1)
        expected_conflict = (
            "<<<<<<< LOCAL\nLocal phased canary.\n=======\nRemote big-bang cutover.\n>>>>>>> REMOTE"
        )
        self.assertIn(expected_conflict, conflict_res.merged_markdown)
        self.assertIn("CONFLICT", conflict_res.patch_markdown)

        # Identical edits on both sides and separated one-sided insertions auto-merge cleanly.
        b2 = "Intro\n\nBody\n\nOutro\n"
        l2 = "New Top\n\nIntro\n\nBody v2\n\nOutro\n"
        r2 = "Intro\n\nBody v2\n\nOutro\n\nAppendix\n"
        res2 = merge_three_way(b2, l2, r2)
        self.assertEqual(res2.conflicts, 0)
        self.assertEqual(res2.merged_markdown, "New Top\n\nIntro\n\nBody v2\n\nOutro\n\nAppendix\n")

    def test_doctor_reports_status_without_leaking_secrets(self) -> None:
        report = run_doctor(
            env={
                "GITHUB_TOKEN": "ghp_super_secret_token_value",
                "CONFLUENCE_BASE_URL": "https://wiki.example.com",
                "CONFLUENCE_TOKEN": "conf_secret_value",
            },
            which_fn=lambda name: f"/usr/local/bin/{name}" if name in ("git", "gh") else None,
        )
        self.assertTrue(report.ok)
        serialized = json.dumps(report.to_dict())
        self.assertNotIn("ghp_super_secret_token_value", serialized)
        self.assertNotIn("conf_secret_value", serialized)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["doctor", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ok"])


if __name__ == "__main__":
    unittest.main()
