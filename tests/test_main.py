"""End-to-end orchestration tests for src/main.py using mocked GitHub & Gemini clients."""

from __future__ import annotations

from src.config import Config
from src.github_client import IssueComment, IssueRecord, RepoInfo, TreeEntry
from src.llm_client import GeminiLLMClient
from src.main import run_maintenance_cycle
from src.model_registry import ModelRegistry


class _MockGitHub:
    def __init__(self) -> None:
        self.prs_created: list[dict[str, object]] = []
        self.issues_created: list[dict[str, object]] = []
        self.descriptions_updated: list[tuple[str, str]] = []
        self.topics_updated: list[tuple[str, list[str]]] = []

    def get_authenticated_user(self) -> str:
        return "alice"

    def get_latest_report_issue(self, owner: str, repo: str, label: str) -> IssueRecord:
        return IssueRecord(
            number=1,
            title="Weekly GitHub Maintenance Report — 2026-12-24",
            body="prev",
            state="open",
            html_url="https://github.com/alice/github-ai-manager/issues/1",
            created_at="2026-12-24T03:30:00Z",
        )

    def get_issue_comments(self, owner: str, repo: str, issue_number: int) -> list[IssueComment]:
        return [
            IssueComment(1, "alice", "skip repo skipped-demo", "2026-12-25T00:00:00Z"),
        ]

    def list_owned_active_repos(self) -> list[RepoInfo]:
        return [
            RepoInfo(
                owner="alice",
                name="ai-bot",
                full_name="alice/ai-bot",
                default_branch="main",
                description="An automated Gemini chatbot project",
                topics=("python", "gemini"),
                language="Python",
                private=False,
                archived=False,
                fork=False,
                html_url="https://github.com/alice/ai-bot",
                size_kb=30,
                pushed_at="2026-12-20T00:00:00Z",
            ),
            RepoInfo(
                owner="alice",
                name="skipped-demo",
                full_name="alice/skipped-demo",
                default_branch="main",
                description="Old experiment",
                topics=("demo", "test"),
                language="Python",
                private=False,
                archived=False,
                fork=False,
                html_url="https://github.com/alice/skipped-demo",
                size_kb=10,
                pushed_at="2026-01-01T00:00:00Z",
            ),
        ]

    def get_repo_tree(self, owner: str, repo: str, branch: str) -> list[TreeEntry]:
        return [
            TreeEntry("README.md", "blob", 500),
            TreeEntry(".gitignore", "blob", 100),
            TreeEntry("bot.py", "blob", 120),
        ]

    def get_file_content(
        self, owner: str, repo: str, path: str, ref: str, *, max_bytes: int = 153_600
    ) -> str | None:
        if path == "README.md":
            return (
                "# AI Bot\n\n"
                "Production-ready chatbot written in Python using modern APIs.\n\n"
                "## Usage\n\n"
                "Run `python bot.py` after configuring environment variables.\n\n"
                "## Features\n\n"
                "- Clean modular architecture\n"
                "- Rate limit backoff handling\n"
                "- Graceful error reporting\n"
                "- Minimal dependencies\n"
            )
        if path == "bot.py":
            return 'MODEL = "gemini-2.0-flash"\nprint(MODEL)\n'
        return None

    def get_open_pull_requests(self, owner: str, repo: str, *, head_prefix: str = "ai-maintenance/"):
        return []

    def create_branch_commit_and_pr(self, **kwargs: object) -> str:
        self.prs_created.append(kwargs)
        return "https://github.com/alice/ai-bot/pull/10"

    def ensure_label(self, owner: str, repo: str, label_name: str, **kwargs: object) -> None:
        return None

    def create_issue(self, owner: str, repo: str, title: str, body: str, labels=None) -> IssueRecord:
        self.issues_created.append({"title": title, "body": body, "labels": labels})
        return IssueRecord(2, title, body, "open", "https://github.com/alice/github-ai-manager/issues/2", "")

    def update_repo_description(self, owner: str, repo: str, description: str) -> None:
        self.descriptions_updated.append((repo, description))

    def update_repo_topics(self, owner: str, repo: str, topics: list[str]) -> None:
        self.topics_updated.append((repo, topics))


def test_dry_run_performs_zero_writes() -> None:
    gh = _MockGitHub()
    cfg = Config(dry_run=True, manager_repo="alice/github-ai-manager")
    reg = ModelRegistry.offline_default()
    llm = GeminiLLMClient(cfg, reg)

    summary, report = run_maintenance_cycle(
        cfg, gh_client=gh, model_registry=reg, llm_client=llm
    )
    assert gh.prs_created == []
    assert gh.issues_created == []
    assert "DRY RUN" in report
    assert any(o.repo_name == "skipped-demo" and o.status == "skipped" for o in summary.outcomes)
    assert any(o.repo_name == "ai-bot" and o.status == "patched" for o in summary.outcomes)


def test_live_run_opens_pr_and_posts_weekly_report_issue() -> None:
    gh = _MockGitHub()
    cfg = Config(dry_run=False, manager_repo="alice/github-ai-manager")
    reg = ModelRegistry.offline_default()
    llm = GeminiLLMClient(cfg, reg)

    summary, report = run_maintenance_cycle(
        cfg, gh_client=gh, model_registry=reg, llm_client=llm
    )
    assert len(gh.prs_created) == 1
    assert gh.prs_created[0]["file_changes"] == {"bot.py": 'MODEL = "gemini-helium"\nprint(MODEL)\n'}
    assert len(gh.issues_created) == 1
    assert gh.issues_created[0]["labels"] == ["weekly-report"]
    assert "https://github.com/alice/ai-bot/pull/10" in report
    assert summary.outcomes[0].pr_url == "https://github.com/alice/ai-bot/pull/10"
