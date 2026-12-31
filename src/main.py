"""Main orchestrator and CLI entry point for the Autonomous Weekly GitHub Repository Manager."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from src.auditor import RepoAuditor
from src.config import Config, configure_logging, load_config
from src.github_client import GitHubAPIError, GitHubClient, RepoInfo
from src.llm_client import GeminiLLMClient
from src.model_registry import ModelRegistry
from src.patcher import RepoPatcher
from src.reporter import (
    HumanFeedback,
    RepoRunOutcome,
    WeeklyRunSummary,
    format_report_title,
    format_weekly_report,
    parse_human_feedback,
)

logger = logging.getLogger(__name__)


def _split_repo(full_name: str) -> tuple[str, str]:
    if "/" not in full_name:
        raise ValueError(f"Expected 'owner/repo' format, got: {full_name!r}")
    owner, repo = full_name.split("/", 1)
    return owner.strip(), repo.strip()


def run_maintenance_cycle(
    config: Config,
    *,
    target_repo: str | None = None,
    no_report: bool = False,
    gh_client: GitHubClient | None = None,
    model_registry: ModelRegistry | None = None,
    llm_client: GeminiLLMClient | None = None,
    report_output_path: Path | None = None,
) -> tuple[WeeklyRunSummary, str]:
    """Execute one full audit, patch, PR, and centralized reporting cycle."""
    start = time.monotonic()
    run_date = datetime.now(UTC).strftime("%Y-%m-%d")
    warnings: list[str] = []

    config_errors = config.validate_for_live_run()
    if config_errors and gh_client is None:
        raise RuntimeError("Configuration error: " + " | ".join(config_errors))

    gh = gh_client or GitHubClient(
        config.github_token,
        timeout_seconds=config.request_timeout_seconds,
    )
    registry = model_registry or ModelRegistry.discover_live(config.gemini_api_key)
    llm = llm_client or GeminiLLMClient(config, registry)

    if not llm.available:
        warnings.append(
            "GEMINI_API_KEY is not set; ran deterministic audits/model checks only without AI README/metadata/repair generation."
        )
    if not registry.live_discovery_succeeded:
        warnings.append(
            "Live Gemini `models.list()` discovery was unavailable; used curated free-tier fallback defaults."
        )

    owner_login = gh.get_authenticated_user()
    manager_repo = config.manager_repo or f"{owner_login}/github-ai-manager"
    mgr_owner, mgr_name = _split_repo(manager_repo)

    # 1. Human-in-the-loop: read feedback comments from the previous weekly report issue.
    feedback = HumanFeedback()
    try:
        latest_issue = gh.get_latest_report_issue(mgr_owner, mgr_name, config.report_label)
        if latest_issue:
            comments = gh.get_issue_comments(mgr_owner, mgr_name, latest_issue.number)
            feedback = parse_human_feedback(
                comments,
                owner_login=owner_login,
                source_issue_number=latest_issue.number,
                source_issue_url=latest_issue.html_url,
            )
            logger.info(
                "Loaded feedback from prior report #%d (skip=%d, keep_models=%d).",
                latest_issue.number,
                len(feedback.skip_repos),
                len(feedback.keep_models),
            )
    except GitHubAPIError as exc:
        logger.warning("Could not read prior weekly report comments: %s", exc)

    # 2. Discover all active (non-archived, non-forked) repositories owned by the user.
    repos = gh.list_owned_active_repos()
    if target_repo:
        target_lower = target_repo.strip().lower()
        repos = [
            r for r in repos if r.full_name.lower() == target_lower or r.name.lower() == target_lower
        ]
    logger.info("Found %d eligible active repository/repositories to inspect.", len(repos))

    auditor = RepoAuditor(config, gh, registry)
    patcher = RepoPatcher(config, registry, llm)
    outcomes: list[RepoRunOutcome] = []

    for repo in repos:
        outcome = _process_single_repo(
            repo=repo,
            manager_repo=manager_repo,
            config=config,
            gh=gh,
            auditor=auditor,
            patcher=patcher,
            feedback=feedback,
            run_date=run_date,
        )
        outcomes.append(outcome)

    duration = time.monotonic() - start
    summary = WeeklyRunSummary(
        run_date=run_date,
        dry_run=config.dry_run,
        manager_repo=manager_repo,
        active_free_models=registry.resolve_manager_models(),
        discovery_source=registry.discovery_source,
        models_used_by_agent=llm.models_used,
        duration_seconds=duration,
        outcomes=outcomes,
        feedback_applied=feedback if feedback.source_issue_number else None,
        warnings=warnings,
    )
    report_markdown = format_weekly_report(summary)

    # 3. Publish report or write local dry-run preview.
    should_post = (not no_report) and (not config.dry_run or config.post_report_in_dry_run)
    if should_post:
        try:
            gh.ensure_label(mgr_owner, mgr_name, config.report_label)
            issue = gh.create_issue(
                mgr_owner,
                mgr_name,
                title=format_report_title(run_date),
                body=report_markdown,
                labels=[config.report_label],
            )
            logger.info("Published weekly report issue #%d: %s", issue.number, issue.html_url)
        except GitHubAPIError as exc:
            logger.error("Failed to publish weekly report issue: %s", exc)
            warnings.append(f"Failed to publish GitHub issue report: {exc}")
    elif report_output_path is not None:
        report_output_path.write_text(report_markdown, encoding="utf-8")
        logger.info("Wrote dry-run report to %s", report_output_path)

    return summary, report_markdown


def _process_single_repo(
    *,
    repo: RepoInfo,
    manager_repo: str,
    config: Config,
    gh: GitHubClient,
    auditor: RepoAuditor,
    patcher: RepoPatcher,
    feedback: HumanFeedback,
    run_date: str,
) -> RepoRunOutcome:
    outcome = RepoRunOutcome(
        full_name=repo.full_name,
        repo_name=repo.name,
        html_url=repo.html_url,
        status="healthy",
    )

    if config.is_repo_excluded(repo.full_name, repo.name):
        outcome.status = "skipped"
        outcome.skipped_reason = "Excluded via `EXCLUDE_REPOS` configuration."
        return outcome

    if repo.full_name.lower() in feedback.skip_repos or repo.name.lower() in feedback.skip_repos:
        outcome.status = "skipped"
        outcome.skipped_reason = "Skipped per your comment on the previous weekly report."
        return outcome

    is_self = repo.full_name.lower() == manager_repo.lower()
    logger.info("Auditing %s (branch=%s, self=%s)...", repo.full_name, repo.default_branch, is_self)

    try:
        audit = auditor.audit_repository(
            repo,
            is_self_repo=is_self,
            kept_models=feedback.keep_models,
        )
        if audit.skipped_reason:
            outcome.status = "skipped"
            outcome.skipped_reason = audit.skipped_reason
            return outcome

        # Record high-priority findings (security risks, committed .env, etc.) immediately.
        for finding in audit.findings:
            if finding.severity == "high":
                outcome.high_priority_items.append(finding.message)
            elif finding.category == "broken_link":
                outcome.high_priority_items.append(finding.message)
            elif finding.category == "clutter":
                outcome.hygiene_items.append(f"Flagged clutter: {finding.message}")

        plan = patcher.build_patch_plan(audit)
        outcome.high_priority_items.extend(plan.escalations)

        # Apply metadata updates (guarded by DRY_RUN and AUTO_APPLY_METADATA).
        if plan.has_metadata_changes:
            if not config.dry_run and config.auto_apply_metadata:
                if plan.proposed_description:
                    gh.update_repo_description(repo.owner, repo.name, plan.proposed_description)
                    outcome.hygiene_items.append(
                        f"Updated description: _{plan.proposed_description}_"
                    )
                if plan.proposed_topics:
                    gh.update_repo_topics(repo.owner, repo.name, plan.proposed_topics)
                    outcome.hygiene_items.append(
                        "Updated topics: " + ", ".join(f"`{t}`" for t in plan.proposed_topics)
                    )
            else:
                if plan.proposed_description:
                    outcome.hygiene_items.append(
                        f"Planned description (dry-run/manual): _{plan.proposed_description}_"
                    )
                if plan.proposed_topics:
                    outcome.hygiene_items.append(
                        "Planned topics (dry-run/manual): "
                        + ", ".join(f"`{t}`" for t in plan.proposed_topics)
                    )

        # Apply validated file patches via safe maintenance branch + PR (never push to main/master!).
        if plan.has_file_changes:
            for item in plan.file_patches.values():
                outcome.patch_summaries.append(
                    f"`{item.path}` — {item.summary} _(validation: {item.validation_summary}, attempts: {item.attempts})_"
                )
            if not config.dry_run and config.auto_create_prs:
                existing_prs = gh.get_open_pull_requests(
                    repo.owner, repo.name, head_prefix=config.branch_prefix
                )
                if existing_prs:
                    outcome.pr_url = str(existing_prs[0].get("html_url") or "")
                    outcome.high_priority_items.append(
                        f"An automated maintenance PR is already open ([review PR]({outcome.pr_url})); "
                        "merge or close it before opening a new weekly PR."
                    )
                else:
                    branch_name = f"{config.branch_prefix}{run_date}"
                    file_changes = {p: item.content for p, item in plan.file_patches.items()}
                    pr_body_lines = [
                        "## Automated Weekly Maintenance",
                        "",
                        "This Pull Request was generated and automatically validated by **github-ai-manager**.",
                        "No changes were pushed directly to the default branch.",
                        "",
                        "### Changes Included",
                    ]
                    for item in plan.file_patches.values():
                        pr_body_lines.append(
                            f"- **`{item.path}`**: {item.summary} — `{item.validation_summary}` (attempts: {item.attempts})"
                        )
                    pr_body_lines.extend(
                        [
                            "",
                            "---",
                            "Please review the diff and merge when ready. Reply on the weekly report issue if you'd like future runs to adjust behavior.",
                        ]
                    )
                    outcome.pr_url = gh.create_branch_commit_and_pr(
                        owner=repo.owner,
                        repo=repo.name,
                        base_branch=repo.default_branch,
                        new_branch=branch_name,
                        file_changes=file_changes,
                        commit_message=f"chore(ai-maintenance): weekly repo updates ({run_date})",
                        pr_title=f"chore: weekly AI maintenance ({run_date})",
                        pr_body="\n".join(pr_body_lines),
                    )
                    logger.info("Opened PR for %s: %s", repo.full_name, outcome.pr_url)

        # Classify final repo status
        if outcome.high_priority_items:
            outcome.status = "attention"
        elif outcome.patch_summaries:
            outcome.status = "patched"
        elif outcome.hygiene_items:
            outcome.status = "hygiene"
        else:
            outcome.status = "healthy"

    except Exception as exc:
        logger.exception("Error while processing repository %s", repo.full_name)
        outcome.status = "error"
        outcome.error_message = f"{type(exc).__name__}: {exc}"

    return outcome


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="github-ai-manager",
        description="Autonomous Weekly GitHub Repository Manager AI Agent",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=None,
        help="Force dry-run mode (no branch pushes, PRs, or metadata updates).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        default=False,
        help="Force live mode (overrides DRY_RUN=true).",
    )
    parser.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Optionally target a single repository (name or owner/name).",
    )
    parser.add_argument(
        "--no-report",
        action="store_true",
        default=False,
        help="Skip creating a GitHub Issue report.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("dry_run_report.md"),
        help="Path to write local report markdown when not posting a GitHub Issue.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_cli_parser().parse_args(argv)
    dry_run_override: bool | None = None
    if args.dry_run:
        dry_run_override = True
    elif args.live:
        dry_run_override = False

    config = load_config(dry_run_override=dry_run_override)
    configure_logging(config)

    logger.info(
        "Starting github-ai-manager (dry_run=%s, auto_metadata=%s, auto_prs=%s, max_retries=%d)",
        config.dry_run,
        config.auto_apply_metadata,
        config.auto_create_prs,
        config.max_retries,
    )

    try:
        summary, report_md = run_maintenance_cycle(
            config,
            target_repo=args.repo,
            no_report=args.no_report,
            report_output_path=args.output if (config.dry_run or args.no_report) else None,
        )
    except Exception as exc:
        logger.error("Fatal error: %s", exc)
        return 1

    print("\n" + report_md)
    logger.info(
        "Completed maintenance cycle for %d repo(s) in %.1fs.",
        len(summary.outcomes),
        summary.duration_seconds,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
