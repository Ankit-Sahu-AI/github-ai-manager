"""Repository hygiene, model deprecation, code health, and secret-exposure auditor."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from src.config import Config
from src.github_client import GitHubClient, RepoInfo, TreeEntry
from src.model_registry import ModelRegistry, ModelUpdateChange
from src.validator import (
    scan_for_secrets,
    validate_json,
    validate_python,
    validate_toml,
    validate_yaml,
)

logger = logging.getLogger(__name__)

Severity = Literal["high", "medium", "low"]

SCANNABLE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".js",
        ".ts",
        ".jsx",
        ".tsx",
        ".mjs",
        ".cjs",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".sh",
    }
)

IGNORED_PATH_PARTS: frozenset[str] = frozenset(
    {
        "node_modules",
        ".git",
        ".venv",
        "venv",
        "dist",
        "build",
        "__pycache__",
        ".next",
        ".nuxt",
        "coverage",
        "vendor",
        "target",
        ".pytest_cache",
    }
)

IGNORED_FILENAMES: frozenset[str] = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "cargo.lock",
        "composer.lock",
    }
)

CLUTTER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Committed .env file", re.compile(r"(^|/)\.env(\.(?!example$|sample$|template$).+)?$")),
    ("macOS .DS_Store", re.compile(r"(^|/)\.DS_Store$")),
    ("Windows Thumbs.db", re.compile(r"(^|/)Thumbs\.db$")),
    ("Python bytecode", re.compile(r"\.py[co]$")),
    ("__pycache__ directory", re.compile(r"(^|/)__pycache__/")),
    ("Log file committed", re.compile(r"\.log$")),
    ("Virtualenv committed", re.compile(r"(^|/)(?:\.venv|venv)/")),
)

DEPRECATED_SDK_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "deprecated-python-sdk",
        re.compile(r"\b(?:import\s+google\.generativeai|from\s+google\s+import\s+generativeai|google-generativeai)\b"),
        "Uses deprecated `google-generativeai` package. Migrate to `google-genai >= 3.8.0` and the Interactions API.",
    ),
    (
        "deprecated-js-sdk",
        re.compile(r"""['"]@google/generative-ai['"]"""),
        "Uses deprecated `@google/generative-ai` package. Migrate to `@google/genai >= 3.8.0`.",
    ),
    (
        "legacy-generate-content",
        re.compile(r"\.models\.generate_content\s*\("),
        "Uses legacy `models.generate_content()` API. Consider migrating to `client.interactions.create()`.",
    ),
)

MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+['\"][^'\"]*['\"])?\)")


@dataclass
class AuditFinding:
    """Actionable issue or improvement discovered during repository auditing."""

    category: str
    severity: Severity
    message: str
    file_path: str | None = None
    line_number: int | None = None
    auto_fixable: bool = False
    details: dict[str, object] = field(default_factory=dict)


@dataclass
class RepoAuditResult:
    """Complete audit state for a single GitHub repository."""

    repo: RepoInfo
    tree: list[TreeEntry] = field(default_factory=list)
    files_content: dict[str, str] = field(default_factory=dict)
    findings: list[AuditFinding] = field(default_factory=list)
    deprecated_model_hits: dict[str, list[ModelUpdateChange]] = field(default_factory=dict)
    readme_status: str = "healthy"  # healthy | missing | stub | broken
    has_gitignore: bool = True
    needs_description: bool = False
    needs_topics: bool = False
    skipped_reason: str | None = None

    @property
    def has_code_or_doc_issues(self) -> bool:
        return bool(
            self.deprecated_model_hits
            or self.readme_status in {"missing", "stub", "broken"}
            or not self.has_gitignore
            or any(f.category in {"syntax_error", "broken_link", "deprecated_sdk"} for f in self.findings)
        )

    @property
    def is_healthy(self) -> bool:
        return (
            not self.skipped_reason
            and not self.findings
            and not self.deprecated_model_hits
            and self.readme_status == "healthy"
            and self.has_gitignore
            and not self.needs_description
            and not self.needs_topics
        )


def assess_readme_quality(content: str | None) -> tuple[str, str]:
    """Classify an existing README without disturbing well-written documentation.

    Returns `(status, reason)` where status is one of `missing`, `stub`, `broken`, `healthy`.
    """
    if content is None:
        return ("missing", "No README.md found in repository root.")
    stripped = content.strip()
    if not stripped:
        return ("missing", "README.md exists but is empty.")

    lower = stripped.lower()
    if any(marker in lower for marker in ("todo: add readme", "lorem ipsum", "write your readme here")):
        return ("stub", "README.md appears to contain placeholder/template text.")

    fence_count = sum(1 for line in stripped.splitlines() if re.match(r"^\s*```", line))
    if fence_count % 2 != 0:
        return ("broken", f"README.md has an unclosed Markdown code fence (count={fence_count}).")

    # Respect well-written READMEs (e.g., generated by Auto-GitHub-Publisher or humans).
    lines = [ln for ln in stripped.splitlines() if ln.strip()]
    has_heading = any(ln.lstrip().startswith("#") for ln in lines)
    if len(stripped) >= 350 and has_heading and len(lines) >= 8:
        return ("healthy", "Well-structured README.md detected; preserved unchanged.")

    if len(stripped) < 120 or len(lines) < 3:
        return ("stub", f"README.md is very brief ({len(stripped)} chars, {len(lines)} lines).")

    return ("healthy", "README.md meets baseline documentation quality.")


def find_broken_relative_links(markdown_text: str, repo_paths: set[str], doc_path: str = "README.md") -> list[str]:
    """Identify relative Markdown links pointing to files that do not exist in the repo tree."""
    broken: list[str] = []
    lower_paths = {p.lower() for p in repo_paths}
    doc_dir = Path(doc_path).parent

    for match in MD_LINK_RE.finditer(markdown_text):
        target = match.group(1).strip()
        if not target or target.startswith(("#", "http://", "https://", "mailto:", "tel:", "data:")):
            continue
        # Strip anchor fragments and query strings.
        clean_target = target.split("#", 1)[0].split("?", 1)[0]
        if not clean_target:
            continue
        # Normalize relative path against the document's parent directory.
        candidate = str((doc_dir / clean_target).as_posix()).lstrip("./")
        # Resolve '..' segments cleanly.
        parts: list[str] = []
        for part in candidate.split("/"):
            if part in ("", "."):
                continue
            if part == ".." and parts:
                parts.pop()
            elif part != "..":
                parts.append(part)
        normalized = "/".join(parts)
        if not normalized:
            continue
        if normalized.lower() in lower_paths:
            continue
        # Also allow links to directories present in the repo.
        dir_prefix = normalized.lower().rstrip("/") + "/"
        if any(p.startswith(dir_prefix) for p in lower_paths):
            continue
        broken.append(target)
    return list(dict.fromkeys(broken))


def should_scan_file(path: str, size: int, config: Config) -> bool:
    """Return True if a repository blob should be downloaded and scanned."""
    if size <= 0 or size > config.max_file_bytes:
        return False
    p = Path(path)
    if p.name.lower() in IGNORED_FILENAMES:
        return False
    if p.name.lower().endswith(".min.js") or p.name.lower().endswith(".min.css"):
        return False
    if any(part in IGNORED_PATH_PARTS for part in p.parts):
        return False
    return p.suffix.lower() in SCANNABLE_EXTENSIONS


def detect_clutter_files(tree: list[TreeEntry]) -> list[AuditFinding]:
    """Detect accidental temporary, OS, cache, or committed `.env` files."""
    findings: list[AuditFinding] = []
    seen_rules: set[tuple[str, str]] = set()
    for entry in tree:
        if entry.entry_type != "blob":
            continue
        for label, pattern in CLUTTER_PATTERNS:
            if pattern.search(entry.path):
                key = (label, entry.path)
                if key in seen_rules:
                    continue
                seen_rules.add(key)
                is_env = label == "Committed .env file"
                findings.append(
                    AuditFinding(
                        category="secret_risk" if is_env else "clutter",
                        severity="high" if is_env else "low",
                        message=(
                            f"Committed environment file `{entry.path}` detected — verify no live "
                            "credentials are exposed and remove from git history."
                            if is_env
                            else f"Clutter file detected: `{entry.path}` ({label})."
                        ),
                        file_path=entry.path,
                        auto_fixable=False,
                    )
                )
    return findings


class RepoAuditor:
    """Performs non-destructive audits across all owned GitHub repositories."""

    def __init__(
        self,
        config: Config,
        gh_client: GitHubClient,
        model_registry: ModelRegistry,
    ) -> None:
        self.config = config
        self.gh = gh_client
        self.registry = model_registry

    def audit_repository(
        self,
        repo: RepoInfo,
        *,
        is_self_repo: bool = False,
        kept_models: set[str] | None = None,
    ) -> RepoAuditResult:
        """Audit a single repository for hygiene, model deprecations, syntax, docs, and secrets."""
        result = RepoAuditResult(repo=repo)
        kept = {m.lower() for m in (kept_models or set())}

        if repo.size_kb == 0 and not repo.pushed_at:
            result.skipped_reason = "Empty repository (no commits yet)."
            return result

        tree = self.gh.get_repo_tree(repo.owner, repo.name, repo.default_branch)
        if not tree:
            result.skipped_reason = "Empty git tree or inaccessible default branch."
            return result
        result.tree = tree

        blob_paths = {e.path for e in tree if e.entry_type == "blob"}

        # 1. Repository metadata checks
        if not repo.description or len(repo.description) < 10:
            result.needs_description = True
            result.findings.append(
                AuditFinding(
                    category="metadata",
                    severity="low",
                    message="Repository description is missing or too short.",
                    auto_fixable=True,
                )
            )
        if len(repo.topics) < 2:
            result.needs_topics = True
            result.findings.append(
                AuditFinding(
                    category="metadata",
                    severity="low",
                    message=f"Repository has only {len(repo.topics)} GitHub topic(s); adding relevant tags improves discoverability.",
                    auto_fixable=True,
                )
            )

        # 2. `.gitignore` and clutter detection
        has_source = any(
            Path(p).suffix.lower() in {".py", ".js", ".ts", ".java", ".go", ".rs", ".cpp", ".c"}
            for p in blob_paths
        )
        result.has_gitignore = ".gitignore" in blob_paths or not has_source
        if not result.has_gitignore:
            result.findings.append(
                AuditFinding(
                    category="hygiene",
                    severity="low",
                    message="Missing `.gitignore` file for a code repository.",
                    file_path=".gitignore",
                    auto_fixable=True,
                )
            )
        result.findings.extend(detect_clutter_files(tree))

        # 3. README.md quality & relative link check
        readme_path = _find_root_readme(blob_paths)
        readme_content: str | None = None
        if readme_path:
            readme_content = self.gh.get_file_content(
                repo.owner, repo.name, readme_path, repo.default_branch, max_bytes=self.config.max_file_bytes
            )
            if readme_content is not None:
                result.files_content[readme_path] = readme_content

        status, reason = assess_readme_quality(readme_content)
        result.readme_status = status
        if status != "healthy":
            result.findings.append(
                AuditFinding(
                    category="readme",
                    severity="medium" if status == "broken" else "low",
                    message=reason,
                    file_path=readme_path or "README.md",
                    auto_fixable=True,
                )
            )

        if readme_content and readme_path:
            broken_links = find_broken_relative_links(readme_content, blob_paths, readme_path)
            if broken_links:
                result.findings.append(
                    AuditFinding(
                        category="broken_link",
                        severity="low",
                        message=f"Broken relative link(s) in `{readme_path}`: {', '.join(f'`{lnk}`' for lnk in broken_links[:5])}",
                        file_path=readme_path,
                        auto_fixable=False,
                        details={"broken_links": broken_links},
                    )
                )

        # 4. Scan source/config files (respecting rate-limit caps)
        candidates = [
            e
            for e in tree
            if e.entry_type == "blob" and should_scan_file(e.path, e.size, self.config)
        ]
        # Prioritize code files likely to contain LLM calls or configs.
        candidates.sort(key=lambda e: (_file_priority(e.path), e.path))
        candidates = candidates[: self.config.max_files_per_repo]

        for entry in candidates:
            content = self.gh.get_file_content(
                repo.owner,
                repo.name,
                entry.path,
                repo.default_branch,
                max_bytes=self.config.max_file_bytes,
            )
            if content is None:
                continue
            result.files_content[entry.path] = content

            # Skip self-repo deprecation table, patcher prompts & test fixtures so the manager never flags its own lookup dicts.
            skip_model_scan = is_self_repo and (
                entry.path.endswith("model_registry.py")
                or entry.path.endswith("patcher.py")
                or entry.path.startswith("tests/")
                or entry.path.endswith("auditor.py")
                or entry.path.endswith("validator.py")
            )

            # 4a. Secret leak detection (NEVER records raw secret values!)
            if not (is_self_repo and entry.path.startswith("tests/")):
                for line_no, rule_name, secret_len in scan_for_secrets(content):
                    result.findings.append(
                        AuditFinding(
                            category="secret_risk",
                            severity="high",
                            message=(
                                f"Potential exposed **{rule_name}** in `{entry.path}` line {line_no} "
                                f"(`[REDACTED, len={secret_len}]`). Rotate immediately and move to environment variables / Secrets."
                            ),
                            file_path=entry.path,
                            line_number=line_no,
                            auto_fixable=False,
                        )
                    )

            # 4b. Dynamic LLM model deprecation check
            if not skip_model_scan:
                model_hits = [
                    hit
                    for hit in self.registry.find_model_references(content)
                    if hit.old_model.lower() not in kept
                ]
                if model_hits:
                    result.deprecated_model_hits[entry.path] = model_hits
                    unique_pairs = sorted({f"`{h.old_model}` → `{h.new_model}`" for h in model_hits})
                    result.findings.append(
                        AuditFinding(
                            category="deprecated_model",
                            severity="medium",
                            message=(
                                f"Deprecated/retired model reference(s) in `{entry.path}`: "
                                + ", ".join(unique_pairs[:6])
                            ),
                            file_path=entry.path,
                            line_number=model_hits[0].line_number,
                            auto_fixable=True,
                        )
                    )

            # 4c. Deprecated SDK usage check (reported cleanly; full SDK rewrites escalated to user)
            if not skip_model_scan and Path(entry.path).suffix.lower() in {
                ".py",
                ".js",
                ".ts",
                ".jsx",
                ".tsx",
                ".mjs",
                ".cjs",
            }:
                for sdk_code, pattern, desc in DEPRECATED_SDK_PATTERNS:
                    match = pattern.search(content)
                    if match:
                        line_no = content.count("\n", 0, match.start()) + 1
                        result.findings.append(
                            AuditFinding(
                                category="deprecated_sdk",
                                severity="medium",
                                message=f"`{entry.path}:{line_no}` — {desc}",
                                file_path=entry.path,
                                line_number=line_no,
                                auto_fixable=False,
                                details={"sdk_rule": sdk_code},
                            )
                        )
                        break

            # 4d. Static syntax validation
            ext = Path(entry.path).suffix.lower()
            val = None
            if ext == ".py":
                val = validate_python(content, entry.path)
            elif ext == ".json":
                val = validate_json(content, entry.path)
            elif ext in {".yaml", ".yml"}:
                val = validate_yaml(content, entry.path)
            elif ext == ".toml":
                val = validate_toml(content, entry.path)

            if val is not None and not val.valid:
                result.findings.append(
                    AuditFinding(
                        category="syntax_error",
                        severity="medium",
                        message=val.errors[0],
                        file_path=entry.path,
                        auto_fixable=True,
                        details={"validation_errors": val.errors},
                    )
                )

        return result


def _find_root_readme(blob_paths: set[str]) -> str | None:
    for candidate in ("README.md", "readme.md", "Readme.md", "README.MD"):
        if candidate in blob_paths:
            return candidate
    return None


def _file_priority(path: str) -> int:
    lower = path.lower()
    if any(k in lower for k in ("gemini", "llm", "ai", "agent", "model", "config", "main", "app")):
        return 0
    if lower.endswith((".py", ".ts", ".js", ".tsx", ".jsx")):
        return 1
    if lower.endswith((".yaml", ".yml", ".toml", ".json")):
        return 2
    return 3
