"""GitHub PR & Schema Radar inlet (REST API + optional `gh api` subprocess fallback)."""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from amy_inlets.config import GitHubConfig
from amy_inlets.inlets.base import HttpError, glob_match, http_get_json
from amy_inlets.models import InletItem, sanitize_single_line

logger = logging.getLogger(__name__)


class GitHubApiError(Exception):
    """Raised when querying GitHub REST API or `gh api` fails."""


class GitHubClient:
    """Read-only GitHub REST API client with optional `gh api` fallback."""

    def __init__(
        self,
        *,
        api_base_url: str = "https://api.github.com",
        token: str | None = None,
        use_gh_cli: bool = False,
        timeout: float = 15.0,
        getter: Callable[[str, dict[str, str], float], Any] | None = None,
        gh_runner: Callable[[list[str]], str] | None = None,
    ) -> None:
        self.api_base_url = api_base_url.rstrip("/")
        self._token = token
        self.use_gh_cli = use_gh_cli
        self.timeout = timeout
        self._getter = getter
        self._gh_runner = gh_runner

    def __repr__(self) -> str:
        return f"GitHubClient({self.api_base_url!r}, use_gh_cli={self.use_gh_cli!r})"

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

        if self._token or not self.use_gh_cli:
            try:
                if self._getter is not None:
                    return self._getter(url, headers, self.timeout)
                return http_get_json(url, headers=headers, timeout=self.timeout)
            except HttpError as exc:
                if not self.use_gh_cli:
                    raise GitHubApiError(str(exc)) from None
                logger.debug("GitHub HTTP GET failed (%s); falling back to gh api", exc)

        return self._gh_api_get(clean_path)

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
            raise GitHubApiError(f"gh api failed for {api_path}: {exc}") from None
        try:
            return json.loads(stdout)
        except ValueError as exc:
            raise GitHubApiError(f"gh api returned invalid JSON for {api_path}: {exc}") from None

    def list_open_pulls(self, owner: str, repo: str, *, per_page: int = 30) -> list[dict[str, Any]]:
        data = self.get_json(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls",
            {
                "state": "open",
                "sort": "updated",
                "direction": "desc",
                "per_page": min(per_page, 100),
            },
        )
        if not isinstance(data, list):
            raise GitHubApiError(f"unexpected pulls payload for {owner}/{repo}")
        return [pr for pr in data if isinstance(pr, dict)]

    def get_pull(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        data = self.get_json(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls/{number}"
        )
        if not isinstance(data, dict):
            raise GitHubApiError(f"unexpected pull payload for {owner}/{repo}#{number}")
        return data

    def list_pull_files(
        self, owner: str, repo: str, number: int, *, max_pages: int = 5
    ) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            data = self.get_json(
                f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/pulls/{number}/files",
                {"per_page": 100, "page": page},
            )
            if not isinstance(data, list):
                raise GitHubApiError(f"unexpected pull files payload for {owner}/{repo}#{number}")
            batch = [f for f in data if isinstance(f, dict)]
            files.extend(batch)
            if len(batch) < 100:
                break
        return files

    def search_org_open_prs(self, org: str, *, per_page: int = 30) -> list[tuple[str, int]]:
        data = self.get_json(
            "/search/issues",
            {
                "q": f"is:pr is:open org:{org}",
                "sort": "updated",
                "order": "desc",
                "per_page": min(per_page, 100),
            },
        )
        if not isinstance(data, dict):
            raise GitHubApiError(f"unexpected search payload for org {org}")
        results: list[tuple[str, int]] = []
        for issue in data.get("items") or []:
            if not isinstance(issue, dict):
                continue
            repo_url = str(issue.get("repository_url") or "")
            number = issue.get("number")
            if "/repos/" in repo_url and isinstance(number, int):
                full_repo = repo_url.split("/repos/", 1)[1].strip("/")
                if full_repo.count("/") == 1:
                    results.append((full_repo, number))
        return results


def match_schema_files(filenames: list[str], schema_globs: tuple[str, ...]) -> list[str]:
    """Return sorted unique filenames matching any configured schema/interface glob."""
    matched: list[str] = []
    seen: set[str] = set()
    for name in filenames:
        if name in seen:
            continue
        if any(glob_match(name, pattern) for pattern in schema_globs):
            seen.add(name)
            matched.append(name)
    return matched


def _is_review_requested(pr: dict[str, Any], username: str) -> bool:
    if not username:
        return False
    target = username.strip().lower()
    reviewers = pr.get("requested_reviewers") or []
    if not isinstance(reviewers, list):
        return False
    for reviewer in reviewers:
        if isinstance(reviewer, dict):
            login = str(reviewer.get("login") or "").strip().lower()
            if login == target:
                return True
    return False


def _format_pr_body(
    *,
    repo_full: str,
    number: int,
    pr: dict[str, Any],
    files: list[dict[str, Any]],
    matched_schema_files: list[str],
    review_requested: bool,
) -> str:
    user_raw = pr.get("user")
    user_info = user_raw if isinstance(user_raw, dict) else {}
    author = str(user_info.get("login") or "unknown")
    base_raw = pr.get("base")
    base_info = base_raw if isinstance(base_raw, dict) else {}
    base_ref = str(base_info.get("ref") or "main")
    head_raw = pr.get("head")
    head_info = head_raw if isinstance(head_raw, dict) else {}
    head_ref = str(head_info.get("ref") or "")
    head_sha = str(head_info.get("sha") or "")[:12]

    reasons: list[str] = []
    if review_requested:
        reasons.append("review-requested")
    if matched_schema_files:
        reasons.append(f"schema-radar ({len(matched_schema_files)} file(s))")

    total_add = sum(int(f.get("additions") or 0) for f in files)
    total_del = sum(int(f.get("deletions") or 0) for f in files)

    lines = [
        f"- **PR**: `{repo_full}#{number}`",
        f"- **Author**: `{author}`",
        f"- **Branch**: `{head_ref}` -> `{base_ref}` (`{head_sha}`)",
        f"- **Triggers**: {', '.join(reasons)}",
        f"- **Changed Files**: {len(files)} file(s), `+{total_add}/-{total_del}`",
    ]
    if pr.get("draft"):
        lines.append("- **Draft**: `true`")

    if matched_schema_files:
        lines.extend(["", "### Schema / Interface Files Matched"])
        file_map = {str(f.get("filename") or ""): f for f in files}
        for path in matched_schema_files:
            finfo = file_map.get(path, {})
            status = str(finfo.get("status") or "modified")
            adds = int(finfo.get("additions") or 0)
            dels = int(finfo.get("deletions") or 0)
            lines.append(f"- `{path}` ({status}, `+{adds}/-{dels}`)")

    if files:
        lines.extend(["", "### Diff Summary (Top Files)"])
        for finfo in files[:15]:
            fname = str(finfo.get("filename") or "")
            status = str(finfo.get("status") or "modified")
            adds = int(finfo.get("additions") or 0)
            dels = int(finfo.get("deletions") or 0)
            lines.append(f"- `{fname}` ({status}, `+{adds}/-{dels}`)")
        if len(files) > 15:
            lines.append(f"- ... and {len(files) - 15} more file(s)")

    pr_body = str(pr.get("body") or "").strip()
    if pr_body:
        excerpt = pr_body if len(pr_body) <= 2000 else pr_body[:2000].rstrip() + "\n..."
        lines.extend(["", "### PR Description", excerpt])

    return "\n".join(lines)


class GitHubInlet:
    """Watches GitHub PR review requests and cross-repo schema/interface changes."""

    name = "github"

    def __init__(
        self,
        config: GitHubConfig,
        token: str | None = None,
        *,
        client: GitHubClient | None = None,
    ) -> None:
        self.config = config
        self.client = client or GitHubClient(
            api_base_url=config.api_base_url,
            token=token,
            use_gh_cli=config.use_gh_cli,
        )

    def poll(self, now: datetime | None = None) -> list[InletItem]:
        _ = now
        candidates: dict[tuple[str, int], dict[str, Any]] = {}

        for repo_full in self.config.repos:
            owner, repo = repo_full.split("/", 1)
            for pr in self.client.list_open_pulls(
                owner, repo, per_page=self.config.max_prs_per_repo
            ):
                num = pr.get("number")
                if isinstance(num, int):
                    candidates[(repo_full, num)] = pr

        for org in self.config.orgs:
            for repo_full, num in self.client.search_org_open_prs(
                org, per_page=self.config.max_prs_per_repo
            ):
                if (repo_full, num) not in candidates:
                    owner, repo = repo_full.split("/", 1)
                    candidates[(repo_full, num)] = self.client.get_pull(owner, repo, num)

        items: list[InletItem] = []
        for (repo_full, number), pr in candidates.items():
            owner, repo = repo_full.split("/", 1)
            review_requested = _is_review_requested(pr, self.config.username)
            need_files = self.config.watch_schema_changes or (
                self.config.watch_review_requests and review_requested
            )
            if not need_files:
                continue

            files = self.client.list_pull_files(owner, repo, number)
            filenames = [str(f.get("filename") or "") for f in files if f.get("filename")]
            matched_schema = (
                match_schema_files(filenames, self.config.schema_globs)
                if self.config.watch_schema_changes
                else []
            )

            emit_for_review = self.config.watch_review_requests and review_requested
            emit_for_schema = self.config.watch_schema_changes and bool(matched_schema)
            if not (emit_for_review or emit_for_schema):
                continue

            head_raw = pr.get("head")
            head_info = head_raw if isinstance(head_raw, dict) else {}
            head_sha = str(head_info.get("sha") or "")
            if self.config.dedup_per_sha and not head_sha:
                logger.warning("Skipping %s#%s without head sha", repo_full, number)
                continue
            external_ref = (
                f"gh-pr:{repo_full}#{number}:{head_sha}"
                if self.config.dedup_per_sha
                else f"gh-pr:{repo_full}#{number}"
            )

            pr_title = sanitize_single_line(str(pr.get("title") or f"PR #{number}"), max_len=140)
            tags: list[str] = []
            if emit_for_schema:
                tags.append("Schema")
            if emit_for_review:
                tags.append("Review")
            prefix = f"[{'/'.join(tags)}] " if tags else ""
            title = f"{prefix}{repo_full}#{number}: {pr_title}"

            body = _format_pr_body(
                repo_full=repo_full,
                number=number,
                pr=pr,
                files=files,
                matched_schema_files=matched_schema,
                review_requested=review_requested,
            )

            items.append(
                InletItem(
                    external_ref=external_ref,
                    board=self.config.board,
                    lane=self.config.lane,
                    title=title,
                    body=body,
                    source=str(pr.get("html_url") or "") or None,
                    type=self.config.card_type,
                    repo=repo_full,
                    inlet=self.name,
                )
            )

        return items
