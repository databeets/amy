"""Deterministic GitHub file and pull-request document adapter."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from amy_docs.adapters.base import (
    AdapterError,
    FetchedDocument,
    HttpError,
    HttpGetter,
    http_get_json,
)
from amy_docs.contract import CommentItem, CommentReply

GhRunner = Callable[[list[str]], str]


@dataclass(frozen=True)
class GitHubTarget:
    """Parsed GitHub file (`/blob/...`) or pull request (`/pull/...`) URL."""

    kind: str  # "file" | "pr"
    host: str
    owner: str
    repo: str
    canonical_url: str
    document_id: str
    ref: str | None = None
    path: str | None = None
    pr_number: int | None = None


def parse_github_url(url: str) -> GitHubTarget:
    """Parse a GitHub `/blob/<ref>/<path>` or `/pull/<num>` URL into a canonical target."""
    cleaned = url.strip()
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise AdapterError(f"Invalid GitHub URL: {url!r}")
    host = (parts.hostname or parts.netloc).lower()
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) < 4:
        raise AdapterError(f"Unsupported GitHub URL path: {parts.path!r}")

    owner, repo = segments[0], segments[1]
    kind_seg = segments[2]

    if kind_seg == "blob" and len(segments) >= 5:
        ref = segments[3]
        file_path = "/".join(segments[4:])
        canonical_url = f"{parts.scheme}://{parts.netloc}/{owner}/{repo}/blob/{ref}/{file_path}"
        return GitHubTarget(
            kind="file",
            host=host,
            owner=owner,
            repo=repo,
            canonical_url=canonical_url,
            document_id=f"github:{owner}/{repo}:{file_path}",
            ref=ref,
            path=file_path,
        )

    if kind_seg == "pull" and segments[3].isdigit():
        num = int(segments[3])
        canonical_url = f"{parts.scheme}://{parts.netloc}/{owner}/{repo}/pull/{num}"
        return GitHubTarget(
            kind="pr",
            host=host,
            owner=owner,
            repo=repo,
            canonical_url=canonical_url,
            document_id=f"github:{owner}/{repo}#{num}",
            pr_number=num,
        )

    raise AdapterError(f"GitHub URL must point to /blob/<ref>/<path> or /pull/<num>, got {url!r}")


def _default_api_base(host: str) -> str:
    env_url = os.environ.get("GITHUB_API_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    if host in ("github.com", "www.github.com"):
        return "https://api.github.com"
    return f"https://{host}/api/v3"


class GitHubDocClient:
    """Read-only GitHub REST API client with `gh api` CLI fallback."""

    def __init__(
        self,
        *,
        api_base_url: str = "https://api.github.com",
        token: str | None = None,
        use_gh_cli: bool = True,
        timeout: float = 20.0,
        getter: HttpGetter | None = None,
        gh_runner: GhRunner | None = None,
    ) -> None:
        self.api_base_url = api_base_url.rstrip("/")
        self._token = (
            token
            if token is not None
            else (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None)
        )
        self.use_gh_cli = use_gh_cli
        self.timeout = timeout
        self._getter = getter
        self._gh_runner = gh_runner

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        clean_path = path if path.startswith("/") else f"/{path}"
        if params:
            query = urlencode({k: str(v) for k, v in params.items() if v is not None})
            if query:
                clean_path = f"{clean_path}?{query}"

        url = f"{self.api_base_url}{clean_path}"
        headers: dict[str, str] = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        if self._getter is not None or self._token or not self.use_gh_cli:
            try:
                if self._getter is not None:
                    return self._getter(url, headers, self.timeout)
                return http_get_json(url, headers=headers, timeout=self.timeout)
            except HttpError as exc:
                if not self.use_gh_cli or self._getter is not None:
                    raise AdapterError(
                        f"GitHub API request failed: {exc}", status=exc.status
                    ) from None

        # When token is absent, prefer `gh api` and fall back to unauthenticated HTTP.
        try:
            return self._gh_api_get(clean_path)
        except AdapterError as gh_exc:
            if not self._token and self._getter is None:
                try:
                    return http_get_json(url, headers=headers, timeout=self.timeout)
                except HttpError as http_exc:
                    raise AdapterError(
                        f"GitHub fetch failed ({gh_exc}; HTTP fallback: {http_exc})",
                        status=http_exc.status,
                    ) from None
            raise

    def _gh_api_get(self, api_path: str) -> Any:
        cmd = ["gh", "api"]
        parsed = urlsplit(self.api_base_url)
        host = parsed.hostname or "api.github.com"
        if host != "api.github.com":
            cmd.extend(["--hostname", host])
        cmd.append(api_path)
        try:
            if self._gh_runner is not None:
                stdout = self._gh_runner(cmd)
            else:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=self.timeout,
                )
                stdout = proc.stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise AdapterError(f"gh api failed for {api_path}: {exc}") from None
        try:
            return json.loads(stdout)
        except ValueError as exc:
            raise AdapterError(f"gh api returned invalid JSON for {api_path}: {exc}") from None

    def get_paginated(self, path: str, *, max_pages: int = 5) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            data = self.get_json(path, {"per_page": 100, "page": page})
            if not isinstance(data, list):
                raise AdapterError(f"Expected list response from GitHub endpoint {path}")
            batch = [item for item in data if isinstance(item, dict)]
            rows.extend(batch)
            if len(batch) < 100:
                break
        return rows


def _extract_markdown_title(markdown: str, fallback: str) -> str:
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            heading = stripped[2:].strip()
            if heading:
                return heading
    return fallback


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _fetch_file(client: GitHubDocClient, target: GitHubTarget) -> FetchedDocument:
    assert target.ref is not None and target.path is not None
    encoded_path = "/".join(quote(seg, safe="") for seg in target.path.split("/"))
    owner_q = quote(target.owner, safe="")
    repo_q = quote(target.repo, safe="")
    api_path = f"/repos/{owner_q}/{repo_q}/contents/{encoded_path}"
    data = client.get_json(api_path, {"ref": target.ref})
    if not isinstance(data, dict):
        raise AdapterError(f"Unexpected GitHub contents payload for {target.canonical_url}")

    raw_content = data.get("content")
    encoding = data.get("encoding")
    if isinstance(raw_content, str) and encoding == "base64":
        try:
            markdown = base64.b64decode(raw_content).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise AdapterError(
                f"Failed to decode GitHub file content for {target.path}: {exc}"
            ) from exc
    elif isinstance(raw_content, str):
        markdown = raw_content
    else:
        raise AdapterError(f"GitHub contents response for {target.path} missing text content")

    revision_id = str(data.get("sha") or "")
    author = "unknown"
    try:
        commits = client.get_json(
            f"/repos/{quote(target.owner, safe='')}/{quote(target.repo, safe='')}/commits",
            {"path": target.path, "sha": target.ref, "per_page": 1},
        )
        if isinstance(commits, list) and commits and isinstance(commits[0], dict):
            latest = commits[0]
            if isinstance(latest.get("sha"), str) and latest["sha"]:
                revision_id = latest["sha"]
            author_obj = latest.get("author")
            commit_author = (
                latest.get("commit", {}).get("author", {})
                if isinstance(latest.get("commit"), dict)
                else {}
            )
            if isinstance(author_obj, dict) and author_obj.get("login"):
                author = str(author_obj["login"])
            elif isinstance(commit_author, dict) and commit_author.get("name"):
                author = str(commit_author["name"])
    except AdapterError:
        pass

    if not revision_id:
        revision_id = target.ref

    fallback_title = PurePosixPath(target.path).name
    title = _extract_markdown_title(markdown, fallback_title)
    html_url = str(data.get("html_url") or target.canonical_url)

    return FetchedDocument(
        document_id=target.document_id,
        source_type="github",
        url=html_url,
        title=title,
        author=author,
        revision_id=revision_id,
        markdown=markdown if markdown.endswith("\n") else markdown + "\n",
        comments=(),
    )


def _normalize_pr_comments(
    review_comments: list[dict[str, Any]],
    issue_comments: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
) -> tuple[CommentItem, ...]:
    # Group inline PR review comments into parent threads via `in_reply_to_id`.
    by_id: dict[int, dict[str, Any]] = {}
    children: dict[int, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []

    sorted_rc = sorted(
        review_comments,
        key=lambda c: (str(c.get("created_at", "")), int(c.get("id", 0) or 0)),
    )
    for item in sorted_rc:
        cid = item.get("id")
        if isinstance(cid, int):
            by_id[cid] = item

    for item in sorted_rc:
        parent_id = item.get("in_reply_to_id")
        if isinstance(parent_id, int) and parent_id in by_id:
            children.setdefault(parent_id, []).append(item)
        else:
            roots.append(item)

    normalized: list[tuple[str, str, CommentItem]] = []

    for root in roots:
        cid = root.get("id")
        created_at = str(root.get("created_at") or "")
        user = _as_dict(root.get("user"))
        author = str(user.get("login") or "unknown")
        path = str(root.get("path") or "")
        line_num = root.get("line") or root.get("original_line")
        location = f"{path}:{line_num}" if path and line_num else (path or None)
        diff_hunk = root.get("diff_hunk")
        anchor = (
            str(diff_hunk).strip() if isinstance(diff_hunk, str) and diff_hunk.strip() else None
        )

        reply_objs: list[CommentReply] = []
        if isinstance(cid, int):
            for child in children.get(cid, []):
                c_user = _as_dict(child.get("user"))
                reply_objs.append(
                    CommentReply(
                        author=str(c_user.get("login") or "unknown"),
                        time=str(child.get("created_at") or ""),
                        body=str(child.get("body") or "").strip(),
                    )
                )

        normalized.append(
            (
                created_at,
                f"pr-comment-{cid}",
                CommentItem(
                    comment_id=f"gh-rc-{cid}",
                    author=author,
                    time=created_at,
                    body=str(root.get("body") or "").strip(),
                    anchor_quote=anchor,
                    location=location,
                    resolved=bool(root.get("resolved", False)),
                    replies=tuple(reply_objs),
                ),
            )
        )

    for ic in issue_comments:
        cid = ic.get("id")
        created_at = str(ic.get("created_at") or "")
        user = _as_dict(ic.get("user"))
        normalized.append(
            (
                created_at,
                f"issue-comment-{cid}",
                CommentItem(
                    comment_id=f"gh-ic-{cid}",
                    author=str(user.get("login") or "unknown"),
                    time=created_at,
                    body=str(ic.get("body") or "").strip(),
                    anchor_quote=None,
                    location=None,
                    resolved=False,
                    replies=(),
                ),
            )
        )

    for rev in reviews:
        body = str(rev.get("body") or "").strip()
        if not body:
            continue
        rid = rev.get("id")
        submitted_at = str(rev.get("submitted_at") or "")
        user = _as_dict(rev.get("user"))
        rev_state = str(rev.get("state") or "REVIEW")
        normalized.append(
            (
                submitted_at,
                f"review-{rid}",
                CommentItem(
                    comment_id=f"gh-rev-{rid}",
                    author=str(user.get("login") or "unknown"),
                    time=submitted_at,
                    body=f"[{rev_state}] {body}",
                    anchor_quote=None,
                    location=None,
                    resolved=False,
                    replies=(),
                ),
            )
        )

    normalized.sort(key=lambda item: (item[0], item[1]))
    return tuple(item[2] for item in normalized)


def _fetch_pr(client: GitHubDocClient, target: GitHubTarget) -> FetchedDocument:
    assert target.pr_number is not None
    owner_q = quote(target.owner, safe="")
    repo_q = quote(target.repo, safe="")
    num = target.pr_number

    pr = client.get_json(f"/repos/{owner_q}/{repo_q}/pulls/{num}")
    if not isinstance(pr, dict):
        raise AdapterError(f"Unexpected pull request payload for {target.canonical_url}")

    files = client.get_paginated(f"/repos/{owner_q}/{repo_q}/pulls/{num}/files")
    review_comments = client.get_paginated(f"/repos/{owner_q}/{repo_q}/pulls/{num}/comments")
    issue_comments = client.get_paginated(f"/repos/{owner_q}/{repo_q}/issues/{num}/comments")
    try:
        reviews = client.get_paginated(f"/repos/{owner_q}/{repo_q}/pulls/{num}/reviews")
    except AdapterError:
        reviews = []

    title = str(pr.get("title") or f"PR #{num}")
    user = _as_dict(pr.get("user"))
    author = str(user.get("login") or "unknown")
    base_ref = str(_as_dict(pr.get("base")).get("ref") or "")
    head_obj = _as_dict(pr.get("head"))
    head_ref = str(head_obj.get("ref") or "")
    head_sha = str(head_obj.get("sha") or "")
    if not head_sha:
        raise AdapterError(f"Pull request {target.document_id} missing head.sha")

    pr_state = "merged" if pr.get("merged") else str(pr.get("state") or "open")
    html_url = str(pr.get("html_url") or target.canonical_url)
    body = str(pr.get("body") or "").strip()

    lines: list[str] = [
        f"# PR #{num}: {title}",
        "",
        f"- **Repository**: `{target.owner}/{target.repo}`",
        f"- **Author**: `{author}`",
        f"- **State**: `{pr_state}`",
        f"- **Branches**: `{head_ref}` -> `{base_ref}`",
        f"- **Head SHA**: `{head_sha}`",
        f"- **URL**: {html_url}",
        "",
        "## Description",
        "",
        body or "_No description provided._",
        "",
        "## Changed Files",
        "",
    ]
    if not files:
        lines.append("_No changed files._")
    else:
        for f_item in files:
            fname = str(f_item.get("filename") or "")
            status = str(f_item.get("status") or "modified")
            adds = int(f_item.get("additions") or 0)
            dels = int(f_item.get("deletions") or 0)
            lines.append(f"- `{fname}` ({status}, +{adds} / -{dels})")
        for f_item in files:
            patch = f_item.get("patch")
            if isinstance(patch, str) and patch.strip():
                fname = str(f_item.get("filename") or "")
                lines.extend(["", f"### Diff: `{fname}`", "", "```diff", patch.rstrip(), "```"])

    markdown = "\n".join(lines).rstrip() + "\n"
    comments = _normalize_pr_comments(review_comments, issue_comments, reviews)

    return FetchedDocument(
        document_id=target.document_id,
        source_type="github",
        url=html_url,
        title=title,
        author=author,
        revision_id=head_sha,
        markdown=markdown,
        comments=comments,
    )


def fetch_github_document(
    url: str,
    *,
    token: str | None = None,
    api_base_url: str | None = None,
    use_gh_cli: bool = True,
    getter: HttpGetter | None = None,
    gh_runner: GhRunner | None = None,
) -> FetchedDocument:
    """Fetch a GitHub file or pull request snapshot deterministically."""
    target = parse_github_url(url)
    resolved_api = (api_base_url or _default_api_base(target.host)).rstrip("/")
    client = GitHubDocClient(
        api_base_url=resolved_api,
        token=token,
        use_gh_cli=use_gh_cli,
        getter=getter,
        gh_runner=gh_runner,
    )
    if target.kind == "file":
        return _fetch_file(client, target)
    return _fetch_pr(client, target)
