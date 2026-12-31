"""Centralized weekly report formatting and human-in-the-loop feedback parsing."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone

from src.github_client import IssueComment

_IST_OFFSET = timezone(timedelta(hours=5, minutes=30))

_SKIP_REPO_RE = re.compile(r"\bskip\s+(?:repo\s+)?`?([A-Za-z0-9_.\-/]+)`?", re.IGNORECASE)
_KEEP_MODEL_RE = re.compile(
    r"\bkeep\s+(?:model\s+)?`?((?:gemini|gemma|imagen|veo|lyria)-[a-z0-9.\-]+)`?",
    re.IGNORECASE,
)


@dataclass
class HumanFeedback:
    """Guidance parsed from user comments on the previous Weekly Report Issue."""

    skip_repos: set[str] = field(default_factory=set)
    keep_models: set[str] = field(default_factory=set)
    raw_notes: list[str] = field(default_factory=list)
    source_issue_number: int | None = None
    source_issue_url: str | None = None


@dataclass
class RepoRunOutcome:
    """Summary of audit + patch actions performed on one repository."""

    full_name: str
    repo_name: str
    html_url: str
    status: str  # healthy | hygiene | patched | attention | skipped | error
    high_priority_items: list[str] = field(default_factory=list)
    patch_summaries: list[str] = field(default_factory=list)
    pr_url: str | None = None
    hygiene_items: list[str] = field(default_factory=list)
    error_message: str | None = None
    skipped_reason: str | None = None


@dataclass
class WeeklyRunSummary:
    """Complete telemetry for one autonomous weekly run."""

    run_date: str
    dry_run: bool
    manager_repo: str
    active_free_models: list[str]
    discovery_source: str
    models_used_by_agent: list[str]
    duration_seconds: float
    outcomes: list[RepoRunOutcome] = field(default_factory=list)
    feedback_applied: HumanFeedback | None = None
    warnings: list[str] = field(default_factory=list)


def format_report_title(run_date: str) -> str:
    """Return canonical Weekly Report Issue title."""
    return f"Weekly GitHub Maintenance Report — {run_date}"


def parse_human_feedback(
    comments: list[IssueComment],
    *,
    owner_login: str | None = None,
    source_issue_number: int | None = None,
    source_issue_url: str | None = None,
) -> HumanFeedback:
    """Extract actionable directives and notes from comments on the prior report issue."""
    feedback = HumanFeedback(
        source_issue_number=source_issue_number,
        source_issue_url=source_issue_url,
    )
    owner_lower = owner_login.lower() if owner_login else None

    for comment in comments:
        # When owner login is known, ignore third-party comments to avoid prompt injection.
        if owner_lower and comment.author.lower() != owner_lower:
            continue
        body = comment.body.strip()
        if not body:
            continue
        for match in _SKIP_REPO_RE.finditer(body):
            feedback.skip_repos.add(match.group(1).strip().lower())
        for match in _KEEP_MODEL_RE.finditer(body):
            feedback.keep_models.add(match.group(1).strip().lower())
        snippet = body.replace("\n", " ").strip()
        if len(snippet) > 280:
            snippet = snippet[:277] + "..."
        feedback.raw_notes.append(f"@{comment.author}: {snippet}")

    return feedback


def format_weekly_report(summary: WeeklyRunSummary) -> str:
    """Render the recruiter-ready, priority-sorted Markdown report."""
    now_utc = datetime.now(UTC)
    now_ist = now_utc.astimezone(_IST_OFFSET)

    high_priority_rows: list[str] = []
    pr_rows: list[str] = []
    hygiene_rows: list[str] = []
    healthy_repos: list[str] = []
    skipped_rows: list[str] = []

    for o in summary.outcomes:
        repo_link = f"[{o.full_name}]({o.html_url})" if o.html_url else f"`{o.full_name}`"
        if o.high_priority_items:
            for item in o.high_priority_items:
                high_priority_rows.append(f"- **{repo_link}** — {item}")
        if o.error_message:
            high_priority_rows.append(f"- **{repo_link}** — Runtime error during audit: `{o.error_message}`")
        if o.patch_summaries:
            pr_badge = f" → [View PR]({o.pr_url})" if o.pr_url else (" → *(Dry-run preview)*" if summary.dry_run else "")
            bullets = "; ".join(o.patch_summaries)
            pr_rows.append(f"- **{repo_link}**{pr_badge}\n  - {bullets}")
        if o.hygiene_items:
            hygiene_rows.append(f"- **{repo_link}** — {'; '.join(o.hygiene_items)}")
        if o.status == "healthy":
            healthy_repos.append(repo_link)
        if o.status == "skipped" and o.skipped_reason:
            skipped_rows.append(f"- `{o.full_name}` — {o.skipped_reason}")

    mode_badge = "🧪 DRY RUN (no writes applied)" if summary.dry_run else "🚀 LIVE RUN (PRs & approved updates applied)"
    model_chain = ", ".join(f"`{m}`" for m in summary.active_free_models[:4]) or "`none`"
    agent_models = ", ".join(f"`{m}`" for m in summary.models_used_by_agent) or "none (deterministic checks only)"

    lines: list[str] = [
        f"# {format_report_title(summary.run_date)}",
        "",
        f"> **Mode:** {mode_badge}  ",
        f"> **Active Free-Tier Models ({summary.discovery_source}):** {model_chain}  ",
        f"> **Agent Reasoning Model(s) Used:** {agent_models}",
        "",
        "## Executive Summary",
        "",
        "| Metric | Count |",
        "| :--- | ---: |",
        f"| Repositories Evaluated | {len(summary.outcomes)} |",
        f"| 🔴 High Priority / Needs Input | {len(high_priority_rows)} |",
        f"| 🟡 Code & API Patches (PRs) | {len(pr_rows)} |",
        f"| 🟢 Repo Hygiene Updated | {len(hygiene_rows)} |",
        f"| ✅ Healthy Repositories | {len(healthy_repos)} |",
        f"| ⏭️ Skipped | {len(skipped_rows)} |",
        "",
    ]

    if summary.warnings:
        lines.extend(["### Run Warnings", ""])
        for warning in summary.warnings:
            lines.append(f"- ⚠️ {warning}")
        lines.append("")

    # 🔴 Section 1: High Priority / Needs Your Input
    lines.extend(["---", "", "## 🔴 High Priority / Needs Your Input", ""])
    if high_priority_rows:
        lines.extend(high_priority_rows)
        lines.extend(
            [
                "",
                "> **How to guide next week's run:** Reply directly to this issue! Supported shortcuts:",
                "> - `skip repo <repo-name>` — exclude a repository from future audits",
                "> - `keep model <model-id>` — suppress deprecation replacement for a specific model",
            ]
        )
    else:
        lines.append("_No high-priority alerts, security warnings, or clarification questions this week._")
    lines.append("")

    # 🟡 Section 2: Code & API Patches (PRs Opened)
    lines.extend(["---", "", "## 🟡 Code & API Patches (PRs Opened)", ""])
    if pr_rows:
        lines.extend(pr_rows)
    else:
        lines.append("_No code or model patches required this week._")
    lines.append("")

    # 🟢 Section 3: Repo Hygiene Updated
    lines.extend(["---", "", "## 🟢 Repo Hygiene Updated", ""])
    if hygiene_rows:
        lines.extend(hygiene_rows)
    else:
        lines.append("_All evaluated repositories met metadata and hygiene standards._")
    lines.append("")

    # ✅ Section 4: Healthy Repositories
    lines.extend(["---", "", "## ✅ Healthy Repositories", ""])
    if healthy_repos:
        lines.append(f"{len(healthy_repos)} repository/repositories passed all checks with zero issues:")
        lines.append("")
        lines.append(", ".join(healthy_repos))
    else:
        lines.append("_No repositories were classified as completely issue-free on this run._")
    lines.append("")

    if skipped_rows:
        lines.extend(["<details><summary>⏭️ Skipped Repositories</summary>", ""])
        lines.extend(skipped_rows)
        lines.extend(["", "</details>", ""])

    # Feedback acknowledgment
    if summary.feedback_applied and summary.feedback_applied.source_issue_number:
        fb = summary.feedback_applied
        fb_ref = (
            f"[#{fb.source_issue_number}]({fb.source_issue_url})"
            if fb.source_issue_url
            else f"#{fb.source_issue_number}"
        )
        lines.extend(["---", "", f"### 💬 Prior Feedback Acknowledged ({fb_ref})", ""])
        if fb.skip_repos:
            lines.append(f"- Skipped repos from your reply: {', '.join(f'`{r}`' for r in sorted(fb.skip_repos))}")
        if fb.keep_models:
            lines.append(f"- Preserved models from your reply: {', '.join(f'`{m}`' for m in sorted(fb.keep_models))}")
        if not fb.skip_repos and not fb.keep_models and fb.raw_notes:
            lines.append(f"- Reviewed {len(fb.raw_notes)} comment(s) from the previous report.")
        elif not fb.raw_notes:
            lines.append("- No new reply comments on the previous report.")
        lines.append("")

    lines.extend(
        [
            "---",
            f"<sub>Generated autonomously by **github-ai-manager** in `{summary.duration_seconds:.1f}s` "
            f"at `{now_utc.strftime('%Y-%m-%d %H:%M UTC')}` / `{now_ist.strftime('%Y-%m-%d %H:%M IST')}`. "
            "No secrets or raw tokens are ever printed in reports.</sub>",
        ]
    )
    return "\n".join(lines) + "\n"
