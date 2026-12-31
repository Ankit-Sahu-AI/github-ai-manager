"""Resilient GitHub REST API client with pagination, rate-limit backoff, and atomic PR creation."""

from __future__ import annotations

import base64
import logging
import random
import time
from dataclasses import dataclass
from typing import Any

import requests

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"


class GitHubAPIError(RuntimeError):
    """Raised when a GitHub API request fails after retries."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class RepoInfo:
    """Normalized GitHub repository metadata."""

    owner: str
    name: str
    full_name: str
    default_branch: str
    description: str
    topics: tuple[str, ...]
    language: str
    private: bool
    archived: bool
    fork: bool
    html_url: str
    size_kb: int
    pushed_at: str


@dataclass(frozen=True)
class TreeEntry:
    """Single entry returned by the Git Trees API."""

    path: str
    entry_type: str  # "blob" or "tree"
    size: int


@dataclass(frozen=True)
class IssueRecord:
    """Minimal representation of a GitHub Issue."""

    number: int
    title: str
    body: str
    state: str
    html_url: str
    created_at: str


@dataclass(frozen=True)
class IssueComment:
    """Single comment posted on a GitHub Issue."""

    id: int
    author: str
    body: str
    created_at: str


class GitHubClient:
    """REST client for GitHub repository auditing, atomic commits, PRs, and issue reporting."""

    def __init__(
        self,
        token: str,
        *,
        timeout_seconds: int = 30,
        max_retries: int = 4,
        session: requests.Session | None = None,
    ) -> None:
        self._token = token
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self._session = session or requests.Session()
        self._session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "github-ai-manager/1.0",
            }
        )
        if token:
            self._session.headers["Authorization"] = f"Bearer {token}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        url = path if path.startswith("http") else f"{GITHUB_API_BASE}{path}"

        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self._session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    timeout=self.timeout_seconds,
                )
            except requests.RequestException as exc:
                if attempt == self.max_retries:
                    raise GitHubAPIError(f"Network error on {method} {path}: {exc}") from exc
                delay = min(20.0, (2 ** attempt) + random.uniform(0.1, 0.7))
                logger.warning("GitHub network error on %s %s; retrying in %.1fs.", method, path, delay)
                time.sleep(delay)
                continue

            if resp.status_code == 404 and allow_404:
                return None

            # Primary or secondary rate limiting
            if resp.status_code in (403, 429):
                remaining = resp.headers.get("X-RateLimit-Remaining")
                retry_after = resp.headers.get("Retry-After")
                if retry_after or remaining == "0" or resp.status_code == 429:
                    if attempt == self.max_retries:
                        raise GitHubAPIError(
                            f"GitHub rate limit exceeded on {method} {path}.",
                            status_code=resp.status_code,
                        )
                    wait_seconds = self._compute_rate_limit_wait(resp, attempt)
                    logger.warning(
                        "GitHub rate limit (%d) on %s %s; sleeping %.1fs (attempt %d/%d).",
                        resp.status_code,
                        method,
                        path,
                        wait_seconds,
                        attempt,
                        self.max_retries,
                    )
                    time.sleep(wait_seconds)
                    continue

            if resp.status_code >= 500:
                if attempt == self.max_retries:
                    raise GitHubAPIError(
                        f"GitHub server error {resp.status_code} on {method} {path}.",
                        status_code=resp.status_code,
                    )
                delay = min(20.0, (2 ** attempt) + random.uniform(0.2, 0.8))
                time.sleep(delay)
                continue

            if resp.status_code >= 400:
                detail = _safe_error_message(resp)
                raise GitHubAPIError(
                    f"GitHub API {resp.status_code} on {method} {path}: {detail}",
                    status_code=resp.status_code,
                )

            if resp.status_code == 204 or not resp.content:
                return None
            return resp.json()

        raise GitHubAPIError(f"Exhausted retries on {method} {path}.")

    @staticmethod
    def _compute_rate_limit_wait(resp: requests.Response, attempt: int) -> float:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return min(120.0, max(1.0, float(retry_after)))
            except ValueError:
                pass
        reset_ts = resp.headers.get("X-RateLimit-Reset")
        if reset_ts:
            try:
                delta = float(reset_ts) - time.time() + 1.5
                if 0 < delta <= 120:
                    return delta
            except ValueError:
                pass
        return min(60.0, (2 ** attempt) + random.uniform(0.5, 2.0))

    def get_authenticated_user(self) -> str:
        """Return the login username of the authenticated token owner."""
        data = self._request("GET", "/user")
        return str(data["login"])

    def list_owned_active_repos(self) -> list[RepoInfo]:
        """List all non-archived, non-forked repositories owned by the authenticated user."""
        repos: list[RepoInfo] = []
        page = 1
        while True:
            batch = self._request(
                "GET",
                "/user/repos",
                params={
                    "affiliation": "owner",
                    "sort": "updated",
                    "per_page": 100,
                    "page": page,
                },
            )
            if not batch:
                break
            for item in batch:
                if item.get("archived") or item.get("fork"):
                    continue
                owner = item["owner"]["login"]
                repos.append(
                    RepoInfo(
                        owner=owner,
                        name=item["name"],
                        full_name=item["full_name"],
                        default_branch=item.get("default_branch") or "main",
                        description=(item.get("description") or "").strip(),
                        topics=tuple(item.get("topics") or ()),
                        language=item.get("language") or "Unknown",
                        private=bool(item.get("private")),
                        archived=bool(item.get("archived")),
                        fork=bool(item.get("fork")),
                        html_url=item.get("html_url") or "",
                        size_kb=int(item.get("size") or 0),
                        pushed_at=item.get("pushed_at") or "",
                    )
                )
            if len(batch) < 100:
                break
            page += 1
        return repos

    def get_repo_tree(self, owner: str, repo: str, branch: str) -> list[TreeEntry]:
        """Return the recursive git tree for a branch (empty list for empty repositories)."""
        data = self._request(
            "GET",
            f"/repos/{owner}/{repo}/git/trees/{branch}",
            params={"recursive": "1"},
            allow_404=True,
        )
        if not data:
            return []
        entries: list[TreeEntry] = []
        for item in data.get("tree") or []:
            entries.append(
                TreeEntry(
                    path=item["path"],
                    entry_type=item["type"],
                    size=int(item.get("size") or 0),
                )
            )
        return entries

    def get_file_content(
        self,
        owner: str,
        repo: str,
        path: str,
        ref: str,
        *,
        max_bytes: int = 153_600,
    ) -> str | None:
        """Read a UTF-8 text file from a repository at a specific ref."""
        data = self._request(
            "GET",
            f"/repos/{owner}/{repo}/contents/{path}",
            params={"ref": ref},
            allow_404=True,
        )
        if not data or isinstance(data, list):
            return None
        if int(data.get("size") or 0) > max_bytes:
            return None
        encoding = data.get("encoding")
        raw_content = data.get("content") or ""
        if encoding == "base64":
            try:
                return base64.b64decode(raw_content).decode("utf-8")
            except UnicodeDecodeError:
                return None
        return raw_content if isinstance(raw_content, str) else None

    def update_repo_description(self, owner: str, repo: str, description: str) -> None:
        """Update repository description (truncated safely to GitHub's 350-char limit)."""
        clean = description.strip()[:350]
        self._request("PATCH", f"/repos/{owner}/{repo}", json_body={"description": clean})

    def update_repo_topics(self, owner: str, repo: str, topics: list[str]) -> None:
        """Replace repository topics with normalized lowercase slugs (max 20)."""
        normalized: list[str] = []
        for topic in topics:
            slug = topic.strip().lower().replace("_", "-").replace(" ", "-")
            slug = "".join(ch for ch in slug if ch.isalnum() or ch == "-").strip("-")
            if slug and slug not in normalized and len(slug) <= 50:
                normalized.append(slug)
            if len(normalized) >= 20:
                break
        if normalized:
            self._request(
                "PUT",
                f"/repos/{owner}/{repo}/topics",
                json_body={"names": normalized},
            )

    def get_open_pull_requests(
        self,
        owner: str,
        repo: str,
        *,
        head_prefix: str = "ai-maintenance/",
    ) -> list[dict[str, Any]]:
        """List open pull requests whose head branch starts with `head_prefix`."""
        prs = self._request(
            "GET",
            f"/repos/{owner}/{repo}/pulls",
            params={"state": "open", "per_page": 30},
        )
        if not prs:
            return []
        return [
            pr for pr in prs if str(pr.get("head", {}).get("ref", "")).startswith(head_prefix)
        ]

    def create_branch_commit_and_pr(
        self,
        owner: str,
        repo: str,
        base_branch: str,
        new_branch: str,
        file_changes: dict[str, str],
        commit_message: str,
        pr_title: str,
        pr_body: str,
    ) -> str:
        """Atomically commit multiple files onto a new maintenance branch and open a Pull Request.

        Returns the HTML URL of the opened Pull Request.
        """
        if not file_changes:
            raise ValueError("file_changes must not be empty.")

        # 1. Resolve base branch HEAD commit & tree SHA.
        ref_data = self._request("GET", f"/repos/{owner}/{repo}/git/ref/heads/{base_branch}")
        base_commit_sha = ref_data["object"]["sha"]
        base_commit = self._request("GET", f"/repos/{owner}/{repo}/git/commits/{base_commit_sha}")
        base_tree_sha = base_commit["tree"]["sha"]

        # 2. Create blobs for each modified/added file.
        tree_items: list[dict[str, Any]] = []
        for path, content in file_changes.items():
            blob = self._request(
                "POST",
                f"/repos/{owner}/{repo}/git/blobs",
                json_body={"content": content, "encoding": "utf-8"},
            )
            tree_items.append(
                {
                    "path": path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob["sha"],
                }
            )

        # 3. Create tree and commit on top of base commit.
        new_tree = self._request(
            "POST",
            f"/repos/{owner}/{repo}/git/trees",
            json_body={"base_tree": base_tree_sha, "tree": tree_items},
        )
        new_commit = self._request(
            "POST",
            f"/repos/{owner}/{repo}/git/commits",
            json_body={
                "message": commit_message,
                "tree": new_tree["sha"],
                "parents": [base_commit_sha],
            },
        )

        # 4. Create branch ref (if name already exists, append short SHA suffix to avoid force-push).
        branch_name = new_branch
        existing_ref = self._request(
            "GET",
            f"/repos/{owner}/{repo}/git/ref/heads/{branch_name}",
            allow_404=True,
        )
        if existing_ref:
            branch_name = f"{new_branch}-{new_commit['sha'][:7]}"

        self._request(
            "POST",
            f"/repos/{owner}/{repo}/git/refs",
            json_body={"ref": f"refs/heads/{branch_name}", "sha": new_commit["sha"]},
        )

        # 5. Open Pull Request against base branch.
        pr = self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            json_body={
                "title": pr_title,
                "head": branch_name,
                "base": base_branch,
                "body": pr_body,
            },
        )
        return str(pr["html_url"])

    def ensure_label(
        self,
        owner: str,
        repo: str,
        label_name: str,
        color: str = "0e8a16",
        description: str = "Automated weekly repository maintenance report",
    ) -> None:
        """Create the issue label if it does not already exist."""
        existing = self._request(
            "GET",
            f"/repos/{owner}/{repo}/labels/{label_name}",
            allow_404=True,
        )
        if existing is None:
            self._request(
                "POST",
                f"/repos/{owner}/{repo}/labels",
                json_body={"name": label_name, "color": color, "description": description},
            )

    def get_latest_report_issue(
        self,
        owner: str,
        repo: str,
        label: str,
    ) -> IssueRecord | None:
        """Fetch the most recent weekly report issue (open or closed)."""
        issues = self._request(
            "GET",
            f"/repos/{owner}/{repo}/issues",
            params={
                "labels": label,
                "state": "all",
                "sort": "created",
                "direction": "desc",
                "per_page": 5,
            },
            allow_404=True,
        )
        if not issues:
            return None
        for item in issues:
            if "pull_request" in item:
                continue
            return IssueRecord(
                number=int(item["number"]),
                title=str(item["title"]),
                body=str(item.get("body") or ""),
                state=str(item.get("state") or "open"),
                html_url=str(item.get("html_url") or ""),
                created_at=str(item.get("created_at") or ""),
            )
        return None

    def get_issue_comments(self, owner: str, repo: str, issue_number: int) -> list[IssueComment]:
        """Fetch all comments on a GitHub Issue."""
        data = self._request(
            "GET",
            f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
            params={"per_page": 100},
            allow_404=True,
        )
        if not data:
            return []
        return [
            IssueComment(
                id=int(c["id"]),
                author=str(c.get("user", {}).get("login") or "unknown"),
                body=str(c.get("body") or ""),
                created_at=str(c.get("created_at") or ""),
            )
            for c in data
        ]

    def create_issue(
        self,
        owner: str,
        repo: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
    ) -> IssueRecord:
        """Create a new GitHub Issue and return its metadata."""
        payload: dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = labels
        created = self._request("POST", f"/repos/{owner}/{repo}/issues", json_body=payload)
        return IssueRecord(
            number=int(created["number"]),
            title=str(created["title"]),
            body=str(created.get("body") or ""),
            state=str(created.get("state") or "open"),
            html_url=str(created.get("html_url") or ""),
            created_at=str(created.get("created_at") or ""),
        )


def _safe_error_message(resp: requests.Response) -> str:
    try:
        payload = resp.json()
        return str(payload.get("message") or resp.reason or "Unknown error")
    except ValueError:
        return (resp.text or resp.reason or "Unknown error")[:200]
