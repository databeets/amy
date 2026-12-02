"""Tests for GitHub PR & Schema Radar inlet."""

from __future__ import annotations

import json
import unittest
from typing import Any
from urllib.parse import urlsplit

from amy_inlets.config import DEFAULT_SCHEMA_GLOBS, GitHubConfig
from amy_inlets.inlets.base import glob_match
from amy_inlets.inlets.github import GitHubClient, GitHubInlet, match_schema_files


class _FakeGitHubTransport:
    def __init__(self, sha_pr_10: str = "sha10a") -> None:
        self.sha_pr_10 = sha_pr_10
        self.urls: list[str] = []

    def __call__(self, url: str, headers: dict[str, str], timeout: float) -> Any:
        _ = (headers, timeout)
        self.urls.append(url)
        path = urlsplit(url).path

        if path.endswith("/repos/acme/core/pulls"):
            return [
                {
                    "number": 10,
                    "title": "Add idempotency key to orders API",
                    "html_url": "https://github.example.com/acme/core/pull/10",
                    "body": "Updates OpenAPI spec and handler.",
                    "user": {"login": "alice"},
                    "base": {"ref": "main"},
                    "head": {"ref": "feat/idempotency", "sha": self.sha_pr_10},
                    "requested_reviewers": [{"login": "StaffEng"}],
                    "draft": False,
                },
                {
                    "number": 11,
                    "title": "Refactor internal helper",
                    "html_url": "https://github.example.com/acme/core/pull/11",
                    "body": "Routine cleanup",
                    "user": {"login": "bob"},
                    "base": {"ref": "main"},
                    "head": {"ref": "chore/cleanup", "sha": "sha11a"},
                    "requested_reviewers": [{"login": "other-reviewer"}],
                    "draft": False,
                },
                {
                    "number": 12,
                    "title": "Add billing migration",
                    "html_url": "https://github.example.com/acme/core/pull/12",
                    "body": "Adds ledger table.",
                    "user": {"login": "carol"},
                    "base": {"ref": "main"},
                    "head": {"ref": "feat/ledger-sql", "sha": "sha12a"},
                    "requested_reviewers": [],
                    "draft": False,
                },
            ]
        if path.endswith("/repos/acme/core/pulls/10/files"):
            return [
                {
                    "filename": "api/openapi-v2.yaml",
                    "status": "modified",
                    "additions": 18,
                    "deletions": 4,
                },
                {
                    "filename": "src/orders.py",
                    "status": "modified",
                    "additions": 25,
                    "deletions": 6,
                },
            ]
        if path.endswith("/repos/acme/core/pulls/11/files"):
            return [
                {
                    "filename": "src/utils/formatting.py",
                    "status": "modified",
                    "additions": 5,
                    "deletions": 5,
                },
            ]
        if path.endswith("/repos/acme/core/pulls/12/files"):
            return [
                {
                    "filename": "services/billing/migrations/2026/001_ledger.sql",
                    "status": "added",
                    "additions": 40,
                    "deletions": 0,
                },
                {
                    "filename": "proto/ledger.proto",
                    "status": "added",
                    "additions": 22,
                    "deletions": 0,
                },
            ]
        raise AssertionError(f"Unexpected GitHub URL: {url}")


class GitHubTests(unittest.TestCase):
    def test_schema_globs_cover_root_and_nested_paths(self) -> None:
        self.assertTrue(glob_match("events.proto", "**/*.proto"))
        self.assertTrue(glob_match("a/b/events.proto", "**/*.proto"))
        self.assertTrue(glob_match("openapi.yaml", "**/openapi*.yaml"))
        self.assertTrue(glob_match("docs/api/openapi-v2.json", "**/openapi*.json"))
        self.assertTrue(glob_match("migrations/001.sql", "**/migrations/**/*.sql"))
        self.assertTrue(glob_match("db/migrations/2026/001.sql", "**/migrations/**/*.sql"))
        self.assertFalse(glob_match("src/main.py", "**/*.proto"))
        self.assertEqual(
            match_schema_files(
                ["README.md", "schema.avsc", "api/service.graphql"], DEFAULT_SCHEMA_GLOBS
            ),
            ["schema.avsc", "api/service.graphql"],
        )

    def test_pr_filtering_schema_radar_and_stable_pr_dedup_default(self) -> None:
        transport = _FakeGitHubTransport(sha_pr_10="commit111")
        cfg = GitHubConfig(
            enabled=True,
            api_base_url="https://github.example.com/api/v3",
            username="staffeng",
            repos=("acme/core",),
        )
        client = GitHubClient(
            api_base_url=cfg.api_base_url,
            token="ghp_test",
            getter=transport,
        )
        inlet = GitHubInlet(cfg, client=client)

        items = inlet.poll()
        refs = {i.external_ref: i for i in items}
        # PR #10 matched both review-requested (case-insensitive) and openapi glob;
        # PR #11 ignored (neither review requested nor schema file);
        # PR #12 matched schema radar (.sql + .proto) even with no reviewer requested!
        self.assertEqual(
            set(refs.keys()),
            {
                "gh-pr:acme/core#10",
                "gh-pr:acme/core#12",
            },
        )
        pr10 = refs["gh-pr:acme/core#10"]
        self.assertEqual(pr10.board, "reviews")
        self.assertEqual(pr10.lane, "inbox")
        self.assertEqual(pr10.type, "duty:pr-review")
        self.assertEqual(pr10.source, "https://github.example.com/acme/core/pull/10")
        self.assertIn("api/openapi-v2.yaml", pr10.body)
        self.assertIn("+43/-10", pr10.body)

        pr12 = refs["gh-pr:acme/core#12"]
        self.assertIn("services/billing/migrations/2026/001_ledger.sql", pr12.body)
        self.assertIn("proto/ledger.proto", pr12.body)

        # New commit with dedup_per_sha=False keeps the same external_ref (no push spam)
        transport.sha_pr_10 = "commit222"
        items2 = inlet.poll()
        self.assertTrue(any(i.external_ref == "gh-pr:acme/core#10" for i in items2))

    def test_pr_dedup_per_sha_opt_in(self) -> None:
        transport = _FakeGitHubTransport(sha_pr_10="commit111")
        cfg = GitHubConfig(
            enabled=True,
            api_base_url="https://github.example.com/api/v3",
            username="staffeng",
            repos=("acme/core",),
            dedup_per_sha=True,
        )
        client = GitHubClient(
            api_base_url=cfg.api_base_url,
            token="ghp_test",
            getter=transport,
        )
        inlet = GitHubInlet(cfg, client=client)

        items = inlet.poll()
        self.assertEqual(
            {i.external_ref for i in items},
            {
                "gh-pr:acme/core#10:commit111",
                "gh-pr:acme/core#12:sha12a",
            },
        )

        transport.sha_pr_10 = "commit222"
        items2 = inlet.poll()
        self.assertTrue(any(i.external_ref == "gh-pr:acme/core#10:commit222" for i in items2))

    def test_gh_cli_subprocess_fallback(self) -> None:
        captured_cmds: list[list[str]] = []

        def fake_gh(cmd: list[str]) -> str:
            captured_cmds.append(cmd)
            path = cmd[-1]
            if path.startswith("/repos/org/svc/pulls?"):
                return json.dumps(
                    [
                        {
                            "number": 7,
                            "title": "Proto update",
                            "html_url": "https://github.example.com/org/svc/pull/7",
                            "user": {"login": "dev"},
                            "base": {"ref": "main"},
                            "head": {"ref": "feat/p", "sha": "abc777"},
                            "requested_reviewers": [],
                        }
                    ]
                )
            if path.startswith("/repos/org/svc/pulls/7/files"):
                return json.dumps(
                    [
                        {
                            "filename": "events.proto",
                            "status": "modified",
                            "additions": 3,
                            "deletions": 1,
                        }
                    ]
                )
            return "[]"

        cfg = GitHubConfig(
            enabled=True,
            api_base_url="https://github.example.com/api/v3",
            use_gh_cli=True,
            watch_review_requests=False,
            repos=("org/svc",),
        )
        client = GitHubClient(api_base_url=cfg.api_base_url, use_gh_cli=True, gh_runner=fake_gh)
        items = GitHubInlet(cfg, client=client).poll()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].external_ref, "gh-pr:org/svc#7")
        self.assertIn("--hostname", captured_cmds[0])
        self.assertIn("github.example.com", captured_cmds[0])


if __name__ == "__main__":
    unittest.main()
