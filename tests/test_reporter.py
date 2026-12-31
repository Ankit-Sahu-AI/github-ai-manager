"""Unit tests for src/reporter.py."""

from __future__ import annotations

from src.github_client import IssueComment
from src.reporter import (
    RepoRunOutcome,
    WeeklyRunSummary,
    format_report_title,
    format_weekly_report,
    parse_human_feedback,
)


def test_format_report_title() -> None:
    assert format_report_title("2026-12-31") == "Weekly GitHub Maintenance Report — 2026-12-31"


def test_format_weekly_report_includes_all_priority_sections() -> None:
    summary = WeeklyRunSummary(
        run_date="2026-12-31",
        dry_run=False,
        manager_repo="alice/github-ai-manager",
        active_free_models=["gemini-helium", "gemini-3.5-flash-lite"],
        discovery_source="gemini-models-list",
        models_used_by_agent=["gemini-helium"],
        duration_seconds=12.4,
        outcomes=[
            RepoRunOutcome(
                full_name="alice/api-demo",
                repo_name="api-demo",
                html_url="https://github.com/alice/api-demo",
                status="attention",
                high_priority_items=["Potential exposed **Google API Key** in `config.py` line 4 (`[REDACTED, len=39]`)."],
            ),
            RepoRunOutcome(
                full_name="alice/bot",
                repo_name="bot",
                html_url="https://github.com/alice/bot",
                status="patched",
                patch_summaries=["`bot.py` — Updated `gemini-1.5-flash` → `gemini-helium`"],
                pr_url="https://github.com/alice/bot/pull/7",
            ),
            RepoRunOutcome(
                full_name="alice/notes",
                repo_name="notes",
                html_url="https://github.com/alice/notes",
                status="hygiene",
                hygiene_items=["Updated topics: `python`, `markdown`"],
            ),
            RepoRunOutcome(
                full_name="alice/clean-app",
                repo_name="clean-app",
                html_url="https://github.com/alice/clean-app",
                status="healthy",
            ),
        ],
    )
    md = format_weekly_report(summary)

    # Verify required headings appear in priority order.
    idx_high = md.index("## 🔴 High Priority / Needs Your Input")
    idx_pr = md.index("## 🟡 Code & API Patches (PRs Opened)")
    idx_hyg = md.index("## 🟢 Repo Hygiene Updated")
    idx_ok = md.index("## ✅ Healthy Repositories")
    assert idx_high < idx_pr < idx_hyg < idx_ok

    assert "https://github.com/alice/bot/pull/7" in md
    assert "alice/clean-app" in md
    assert "`gemini-helium`" in md
    assert "REDACTED" in md


def test_parse_human_feedback_ignores_non_owner_comments() -> None:
    comments = [
        IssueComment(
            id=1,
            author="alice",
            body="Please skip repo old-sandbox and keep model gemini-3.1-flash-lite for now.",
            created_at="2026-12-25T10:00:00Z",
        ),
        IssueComment(
            id=2,
            author="stranger",
            body="skip repo production-app",
            created_at="2026-12-25T11:00:00Z",
        ),
    ]
    fb = parse_human_feedback(
        comments,
        owner_login="alice",
        source_issue_number=12,
        source_issue_url="https://github.com/alice/github-ai-manager/issues/12",
    )
    assert "old-sandbox" in fb.skip_repos
    assert "production-app" not in fb.skip_repos
    assert "gemini-3.1-flash-lite" in fb.keep_models
    assert len(fb.raw_notes) == 1
