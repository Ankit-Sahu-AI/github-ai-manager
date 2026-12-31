"""Configuration loading and secret-safe logging helpers."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# Common secret token prefixes masked defensively in all log records.
_LOG_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"AIza[0-9A-Za-z\-_]{30,}"),
    re.compile(r"gh[pousr]_[0-9A-Za-z]{20,}"),
    re.compile(r"github_pat_[0-9A-Za-z_]{20,}"),
    re.compile(r"sk-[0-9A-Za-z\-_]{20,}"),
    re.compile(r"xox[baprs]-[0-9A-Za-z\-]{10,}"),
    re.compile(r"hf_[0-9A-Za-z]{20,}"),
)


def redact_secrets_in_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Replace any known secret values or token-like strings with safe placeholders."""
    sanitized = text
    for secret in extra_secrets:
        if secret and len(secret) >= 8:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    for pattern in _LOG_SECRET_PATTERNS:
        sanitized = pattern.sub("[REDACTED_TOKEN]", sanitized)
    return sanitized


class SecretMaskingFilter(logging.Filter):
    """Logging filter that strips API keys and tokens from formatted log messages."""

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s and len(s) >= 8)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
            masked = redact_secrets_in_text(message, self._secrets)
            if masked != message:
                record.msg = masked
                record.args = ()
        except Exception:
            # Never break logging due to formatting edge cases.
            pass
        return True


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _parse_int(value: str | None, default: int, minimum: int = 0) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        parsed = int(value.strip())
    except ValueError:
        return default
    return max(parsed, minimum)


def _parse_csv_set(value: str | None) -> frozenset[str]:
    if not value:
        return frozenset()
    return frozenset(item.strip().lower() for item in value.split(",") if item.strip())


@dataclass(frozen=True)
class Config:
    """Runtime configuration for a maintenance cycle."""

    gemini_api_key: str = ""
    github_token: str = ""
    manager_repo: str = ""
    dry_run: bool = True
    auto_apply_metadata: bool = True
    auto_create_prs: bool = True
    post_report_in_dry_run: bool = False
    max_retries: int = 4
    exclude_repos: frozenset[str] = field(default_factory=frozenset)
    max_files_per_repo: int = 80
    max_file_bytes: int = 153_600
    report_label: str = "weekly-report"
    branch_prefix: str = "ai-maintenance/weekly-"
    log_level: str = "INFO"
    request_timeout_seconds: int = 30
    llm_min_interval_seconds: float = 2.0
    max_llm_calls_per_repo: int = 8
    max_llm_calls_per_run: int = 60
    check_external_links: bool = False

    def is_repo_excluded(self, full_name: str, repo_name: str) -> bool:
        """Return True if the repository is explicitly excluded."""
        return (
            full_name.lower() in self.exclude_repos
            or repo_name.lower() in self.exclude_repos
        )

    def secret_values(self) -> tuple[str, ...]:
        """Return configured secret strings for defensive log redaction."""
        return tuple(s for s in (self.gemini_api_key, self.github_token) if s)

    def validate_for_live_run(self) -> list[str]:
        """Return missing configuration errors required for an API-backed run."""
        errors: list[str] = []
        if not self.github_token:
            errors.append("GH_MANAGER_TOKEN is required to inspect GitHub repositories.")
        if not self.dry_run and not self.manager_repo:
            errors.append(
                "MANAGER_REPO (or GITHUB_REPOSITORY) is required to publish the weekly report issue."
            )
        return errors


def load_config(
    *,
    env_file: str | Path | None = None,
    dry_run_override: bool | None = None,
) -> Config:
    """Load configuration from `.env` (if present) and process environment variables."""
    if env_file is not None:
        load_dotenv(dotenv_path=env_file, override=False)
    else:
        load_dotenv(override=False)

    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
    github_token = (
        os.getenv("GH_MANAGER_TOKEN", "").strip()
        or os.getenv("GITHUB_TOKEN", "").strip()
    )
    manager_repo = (
        os.getenv("MANAGER_REPO", "").strip()
        or os.getenv("GITHUB_REPOSITORY", "").strip()
    )

    dry_run = _parse_bool(os.getenv("DRY_RUN"), default=True)
    if dry_run_override is not None:
        dry_run = dry_run_override

    return Config(
        gemini_api_key=gemini_api_key,
        github_token=github_token,
        manager_repo=manager_repo,
        dry_run=dry_run,
        auto_apply_metadata=_parse_bool(os.getenv("AUTO_APPLY_METADATA"), default=True),
        auto_create_prs=_parse_bool(os.getenv("AUTO_CREATE_PRS"), default=True),
        post_report_in_dry_run=_parse_bool(os.getenv("POST_REPORT_IN_DRY_RUN"), default=False),
        max_retries=_parse_int(os.getenv("MAX_RETRIES"), default=4, minimum=1),
        exclude_repos=_parse_csv_set(os.getenv("EXCLUDE_REPOS")),
        max_files_per_repo=_parse_int(os.getenv("MAX_FILES_PER_REPO"), default=80, minimum=10),
        max_file_bytes=_parse_int(os.getenv("MAX_FILE_BYTES"), default=153_600, minimum=1024),
        report_label=os.getenv("REPORT_LABEL", "weekly-report").strip() or "weekly-report",
        branch_prefix=os.getenv("BRANCH_PREFIX", "ai-maintenance/weekly-").strip()
        or "ai-maintenance/weekly-",
        log_level=(os.getenv("LOG_LEVEL", "INFO").strip() or "INFO").upper(),
        request_timeout_seconds=_parse_int(
            os.getenv("REQUEST_TIMEOUT_SECONDS"), default=30, minimum=5
        ),
        llm_min_interval_seconds=max(
            0.0, float(os.getenv("LLM_MIN_INTERVAL_SECONDS", "2.0") or "2.0")
        ),
        max_llm_calls_per_repo=_parse_int(
            os.getenv("MAX_LLM_CALLS_PER_REPO"), default=8, minimum=1
        ),
        max_llm_calls_per_run=_parse_int(
            os.getenv("MAX_LLM_CALLS_PER_RUN"), default=60, minimum=1
        ),
        check_external_links=_parse_bool(os.getenv("CHECK_EXTERNAL_LINKS"), default=False),
    )


def configure_logging(config: Config) -> None:
    """Configure structured, secret-masked root logging."""
    level = getattr(logging, config.log_level, logging.INFO)
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    handler.addFilter(SecretMaskingFilter(config.secret_values()))

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    root.addHandler(handler)

    # Silence overly chatty HTTP client logs in CI.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
