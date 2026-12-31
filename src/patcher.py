"""Autonomous patch generator with self-healing validation and retry loop."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from src.auditor import RepoAuditResult
from src.config import Config
from src.llm_client import GeminiLLMClient, LLMError, strip_markdown_fences
from src.model_registry import ModelRegistry
from src.validator import validate_file

logger = logging.getLogger(__name__)

_PYTHON_GITIGNORE = """# Byte-compiled / optimized / DLL files
__pycache__/
*.py[cod]
*$py.class

# Virtual environments & secrets
.venv/
venv/
env/
.env
.env.*
!.env.example

# Packaging / testing
build/
dist/
*.egg-info/
.pytest_cache/
.ruff_cache/
.mypy_cache/
.coverage

# OS & IDEs
.DS_Store
Thumbs.db
.vscode/
.idea/
*.log
"""

_NODE_GITIGNORE = """# Dependencies
node_modules/

# Build output
dist/
build/
.next/
out/

# Environment & secrets
.env
.env.*
!.env.example

# Logs & caches
*.log
npm-debug.log*
yarn-error.log*
.cache/

# OS & IDEs
.DS_Store
Thumbs.db
.vscode/
.idea/
"""

_GENERIC_GITIGNORE = """# Environment & secrets
.env
.env.*
!.env.example
*.pem
*.key

# Logs & temporary files
*.log
*.tmp

# OS & IDEs
.DS_Store
Thumbs.db
.vscode/
.idea/
"""


@dataclass
class PatchItem:
    """Validated file modification ready to commit on a maintenance branch."""

    path: str
    content: str
    summary: str
    validation_summary: str
    attempts: int = 1


@dataclass
class RepoPatchPlan:
    """Aggregated patches, metadata updates, and human escalations for one repository."""

    file_patches: dict[str, PatchItem] = field(default_factory=dict)
    proposed_description: str | None = None
    proposed_topics: list[str] | None = None
    applied_notes: list[str] = field(default_factory=list)
    escalations: list[str] = field(default_factory=list)

    @property
    def has_file_changes(self) -> bool:
        return bool(self.file_patches)

    @property
    def has_metadata_changes(self) -> bool:
        return bool(self.proposed_description or self.proposed_topics)


class RepoPatcher:
    """Applies deterministic and AI-assisted patches behind a self-healing verification loop."""

    def __init__(
        self,
        config: Config,
        registry: ModelRegistry,
        llm: GeminiLLMClient,
    ) -> None:
        self.config = config
        self.registry = registry
        self.llm = llm

    def build_patch_plan(self, audit: RepoAuditResult) -> RepoPatchPlan:
        """Build a validated patch plan for all safe, auto-fixable findings in a repository."""
        plan = RepoPatchPlan()
        llm_calls_used = 0

        # 1. Deterministic dynamic model patching (fast, surgical, zero-risk AST/regex rewrite)
        for path, _hits in audit.deprecated_model_hits.items():
            original = audit.files_content.get(path)
            if original is None:
                continue
            update_res = self.registry.update_model_references_in_text(original)
            plan.escalations.extend(f"[{path}] {note}" for note in update_res.needs_manual_review)
            if not update_res.changed:
                continue

            validation = validate_file(path, update_res.updated_content, original_content=original)
            if validation.valid:
                changes_desc = ", ".join(
                    sorted({f"`{c.old_model}` → `{c.new_model}`" for c in update_res.changes})
                )
                plan.file_patches[path] = PatchItem(
                    path=path,
                    content=update_res.updated_content,
                    summary=f"Updated deprecated Gemini model reference(s): {changes_desc}",
                    validation_summary=validation.summary(),
                    attempts=1,
                )
            elif self.llm.available and llm_calls_used < self.config.max_llm_calls_per_repo:
                item, used = self.self_heal_file_patch(
                    path=path,
                    original_content=original,
                    goal=(
                        "Update deprecated/retired Gemini model names to active free-tier models: "
                        + ", ".join(f"{c.old_model}->{c.new_model}" for c in update_res.changes)
                    ),
                    initial_candidate=update_res.updated_content,
                    initial_errors=validation.errors,
                )
                llm_calls_used += used
                if item:
                    plan.file_patches[path] = item
                else:
                    plan.escalations.append(
                        f"Could not safely auto-patch deprecated models in `{path}` after "
                        f"{self.config.max_retries} validation attempts. Should I skip this file or refactor it manually?"
                    )
            else:
                plan.escalations.append(
                    f"Deterministic model update in `{path}` failed validation ({validation.summary()}). "
                    "Aborted unsafe edit; please advise."
                )

        # 2. Syntax error self-healing repair
        for finding in audit.findings:
            if finding.category != "syntax_error" or not finding.file_path:
                continue
            path = finding.file_path
            if path in plan.file_patches:
                continue
            original = audit.files_content.get(path)
            if original is None:
                continue
            if not self.llm.available or llm_calls_used >= self.config.max_llm_calls_per_repo:
                plan.escalations.append(
                    f"Syntax error in `{path}` requires review ({finding.message})."
                )
                continue

            item, used = self.self_heal_file_patch(
                path=path,
                original_content=original,
                goal=(
                    f"Fix the syntax/parse error minimally without altering unrelated logic: {finding.message}"
                ),
                initial_candidate=None,
                initial_errors=list(finding.details.get("validation_errors", [finding.message])),
            )
            llm_calls_used += used
            if item:
                plan.file_patches[path] = item
            else:
                plan.escalations.append(
                    f"Auto-fix aborted for syntax error in `{path}` after {self.config.max_retries} "
                    f"attempts ({finding.message}). Please inspect manually."
                )

        # 3. Missing `.gitignore`
        if not audit.has_gitignore:
            gitignore_content = select_gitignore_template(audit.tree, audit.repo.language)
            validation = validate_file(".gitignore", gitignore_content)
            if validation.valid:
                plan.file_patches[".gitignore"] = PatchItem(
                    path=".gitignore",
                    content=gitignore_content,
                    summary="Added language-appropriate `.gitignore` template to prevent clutter and secret leaks",
                    validation_summary=validation.summary(),
                    attempts=1,
                )

        # 4. Missing/stub/broken README.md (respects healthy READMEs!)
        if audit.readme_status in {"missing", "stub", "broken"}:
            readme_path = next(
                (p for p in ("README.md", "readme.md", "Readme.md", "README.MD") if p in audit.files_content),
                "README.md",
            )
            if self.llm.available and llm_calls_used < self.config.max_llm_calls_per_repo:
                existing = audit.files_content.get(readme_path, "")
                item, used = self._generate_validated_readme(audit, readme_path, existing)
                llm_calls_used += used
                if item:
                    plan.file_patches[readme_path] = item
                else:
                    plan.escalations.append(
                        f"Could not generate a validated `{readme_path}` for `{audit.repo.name}`. "
                        "Would you like to provide a short summary of this project?"
                    )

        # 5. Missing description and/or topics
        if (audit.needs_description or audit.needs_topics) and self.llm.available and llm_calls_used < self.config.max_llm_calls_per_repo:
            desc, topics = self._generate_metadata(audit)
            llm_calls_used += 1
            if audit.needs_description and desc:
                plan.proposed_description = desc
            if audit.needs_topics and topics:
                plan.proposed_topics = topics

        # 6. Flag ambiguous/non-trivial SDK migrations as concise human-in-the-loop questions
        sdk_findings = [f for f in audit.findings if f.category == "deprecated_sdk"]
        if sdk_findings:
            files_list = sorted({f.file_path for f in sdk_findings if f.file_path})
            plan.escalations.append(
                f"Detected legacy Gemini SDK usage in {', '.join(f'`{f}`' for f in files_list[:5])}. "
                "Migrating from `google-generativeai` / `generate_content` to `google-genai` Interactions API "
                "changes method signatures. Should I attempt a full migration PR next week?"
            )

        return plan

    def self_heal_file_patch(
        self,
        *,
        path: str,
        original_content: str,
        goal: str,
        initial_candidate: str | None = None,
        initial_errors: list[str] | None = None,
    ) -> tuple[PatchItem | None, int]:
        """Iteratively ask Gemini to repair a file and validate until passing or max retries hit.

        Returns `(PatchItem | None, llm_calls_used)`.
        """
        max_attempts = max(1, self.config.max_retries)
        last_candidate = initial_candidate
        last_errors = list(initial_errors or [])
        calls_used = 0

        for attempt in range(1, max_attempts + 1):
            prompt = self._build_repair_prompt(
                path=path,
                original_content=original_content,
                goal=goal,
                previous_candidate=last_candidate,
                errors=last_errors,
                attempt=attempt,
                max_attempts=max_attempts,
            )
            try:
                raw_response = self.llm.generate_text(
                    prompt,
                    system_instruction=(
                        "You are a careful senior software engineer performing minimal, surgical "
                        "maintenance patches. Return ONLY the complete corrected file contents with "
                        "no surrounding explanation."
                    ),
                )
                calls_used += 1
            except LLMError as exc:
                logger.warning("Self-heal LLM call failed on %s attempt %d: %s", path, attempt, exc)
                break

            candidate = strip_markdown_fences(raw_response)
            validation = validate_file(path, candidate, original_content=original_content)
            if validation.valid:
                logger.info(
                    "Self-healing patch passed validation for %s on attempt %d/%d.",
                    path,
                    attempt,
                    max_attempts,
                )
                return (
                    PatchItem(
                        path=path,
                        content=candidate,
                        summary=goal,
                        validation_summary=validation.summary(),
                        attempts=attempt,
                    ),
                    calls_used,
                )

            logger.warning(
                "Validation failed for %s (attempt %d/%d): %s",
                path,
                attempt,
                max_attempts,
                "; ".join(validation.errors),
            )
            last_candidate = candidate
            last_errors = validation.errors

        return (None, calls_used)

    def _generate_validated_readme(
        self,
        audit: RepoAuditResult,
        readme_path: str,
        existing_content: str,
    ) -> tuple[PatchItem | None, int]:
        tree_preview = "\n".join(f"- {e.path}" for e in audit.tree[:50] if e.entry_type == "blob")
        action = "Repair the unclosed formatting and improve" if audit.readme_status == "broken" else "Write a clean, concise, accurate"
        prompt = (
            f"{action} `{readme_path}` for the GitHub repository `{audit.repo.name}`.\n"
            f"Primary language: {audit.repo.language}\n"
            f"Current description: {audit.repo.description or '(none)'}\n"
            f"Repository files (sample):\n{tree_preview}\n\n"
            f"Existing README (if any):\n{existing_content[:2500] or '(none)'}\n\n"
            "Requirements:\n"
            "- Only describe features and commands directly supported by the file list above.\n"
            "- Include: Title, concise Overview, Project Structure, Getting Started, and License/Notes.\n"
            "- Keep all Markdown code fences properly closed.\n"
            "- Do NOT invent fake URLs, badges, or benchmarks."
        )
        return self.self_heal_file_patch(
            path=readme_path,
            original_content=existing_content or "# Placeholder\n",
            goal=prompt,
            initial_candidate=existing_content or None,
            initial_errors=(["Existing README was broken or incomplete."] if existing_content else []),
        )

    def _generate_metadata(self, audit: RepoAuditResult) -> tuple[str | None, list[str] | None]:
        tree_preview = ", ".join(e.path for e in audit.tree[:35] if e.entry_type == "blob")
        readme_snippet = ""
        for p in ("README.md", "readme.md", "Readme.md"):
            if p in audit.files_content:
                readme_snippet = audit.files_content[p][:1200]
                break

        prompt = (
            f"Generate concise, accurate GitHub repository metadata for `{audit.repo.name}`.\n"
            f"Language: {audit.repo.language}\n"
            f"Files: {tree_preview}\n"
            f"README snippet:\n{readme_snippet or '(none)'}\n\n"
            "Return JSON with exact keys:\n"
            '- "description": string (max 140 chars, factual, no emojis)\n'
            '- "topics": array of 3 to 6 lowercase hyphenated GitHub topic slugs\n'
        )
        try:
            data = self.llm.generate_json(prompt, prefer_lite=True)
            desc = str(data.get("description") or "").strip()[:350] or None
            raw_topics = data.get("topics") or []
            topics = [str(t).strip().lower() for t in raw_topics if str(t).strip()][:6] or None
            return (desc, topics)
        except (LLMError, ValueError) as exc:
            logger.warning("Metadata generation failed for %s: %s", audit.repo.full_name, exc)
            return (None, None)

    @staticmethod
    def _build_repair_prompt(
        *,
        path: str,
        original_content: str,
        goal: str,
        previous_candidate: str | None,
        errors: list[str],
        attempt: int,
        max_attempts: int,
    ) -> str:
        sections = [
            f"File: `{path}`",
            f"Task: {goal}",
            f"Attempt: {attempt}/{max_attempts}",
        ]
        if errors:
            sections.append("Validation errors to fix:\n" + "\n".join(f"- {e}" for e in errors))
        if previous_candidate and previous_candidate != original_content:
            sections.append(f"Previous candidate (failed validation):\n```\n{previous_candidate[:12000]}\n```")
        sections.append(f"Original file content:\n```\n{original_content[:12000]}\n```")
        sections.append(
            "Output ONLY the complete corrected file content. Preserve formatting, comments, and unrelated code."
        )
        return "\n\n".join(sections)


def select_gitignore_template(tree: list[object], primary_language: str) -> str:
    """Choose a clean `.gitignore` template based on repo files and primary language."""
    paths = {str(getattr(e, "path", "")).lower() for e in tree}
    lang = (primary_language or "").lower()
    if lang == "python" or any(p.endswith(".py") or p.endswith("requirements.txt") for p in paths):
        return _PYTHON_GITIGNORE
    if lang in {"javascript", "typescript"} or "package.json" in paths:
        return _NODE_GITIGNORE
    return _GENERIC_GITIGNORE
