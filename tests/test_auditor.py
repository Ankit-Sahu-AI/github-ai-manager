"""Unit tests for src/auditor.py."""

from __future__ import annotations

from src.auditor import (
    RepoAuditor,
    assess_readme_quality,
    detect_clutter_files,
    find_broken_relative_links,
)
from src.config import Config
from src.github_client import RepoInfo, TreeEntry
from src.model_registry import ModelRegistry


class _StubGitHubClient:
    def __init__(self, tree: list[TreeEntry], files: dict[str, str]) -> None:
        self._tree = tree
        self._files = files

    def get_repo_tree(self, owner: str, repo: str, branch: str) -> list[TreeEntry]:
        return self._tree

    def get_file_content(
        self, owner: str, repo: str, path: str, ref: str, *, max_bytes: int = 153_600
    ) -> str | None:
        return self._files.get(path)


def test_assess_readme_quality_respects_well_written_readme() -> None:
    good_readme = (
        "# Awesome Auto-Published Tool\n\n"
        "A comprehensive automation CLI built with Python for publishing clean software projects.\n\n"
        "## Features\n\n"
        "- Fast scanning of source files and docs\n"
        "- Safe validation checks before publishing\n"
        "- Automated GitHub repository setup\n"
        "- Clean structured logging and reporting\n\n"
        "## Installation\n\n"
        "```bash\n"
        "pip install -r requirements.txt\n"
        "python main.py\n"
        "```\n"
    )
    status, _ = assess_readme_quality(good_readme)
    assert status == "healthy"

    assert assess_readme_quality(None)[0] == "missing"
    assert assess_readme_quality("   ")[0] == "missing"
    assert assess_readme_quality("# Title\nShort.")[0] == "stub"
    assert assess_readme_quality("# Title\n\n```bash\necho hi\n")[0] == "broken"


def test_find_broken_relative_links() -> None:
    md = (
        "See [Setup](SETUP.md), [Missing](docs/missing.md), "
        "[External](https://example.com/foo), [Anchor](#usage), and [Dir](src/)."
    )
    repo_paths = {"SETUP.md", "src/main.py", "README.md"}
    broken = find_broken_relative_links(md, repo_paths, "README.md")
    assert broken == ["docs/missing.md"]


def test_detect_clutter_and_env_files() -> None:
    tree = [
        TreeEntry(".env", "blob", 100),
        TreeEntry(".env.example", "blob", 100),
        TreeEntry(".DS_Store", "blob", 50),
        TreeEntry("src/main.py", "blob", 300),
    ]
    findings = detect_clutter_files(tree)
    paths = [f.file_path for f in findings]
    assert ".env" in paths
    assert ".DS_Store" in paths
    assert ".env.example" not in paths
    env_finding = next(f for f in findings if f.file_path == ".env")
    assert env_finding.severity == "high"


def test_auditor_flags_secrets_models_and_syntax_without_leaking_key() -> None:
    fake_key = "AIza" + "M" * 35
    files = {
        "README.md": "# Tiny\n",
        "app.py": (
            f"KEY = '{fake_key}'\n"
            "MODEL = 'gemini-1.5-pro'\n"
            "def broken(:\n"
            "    pass\n"
        ),
    }
    tree = [
        TreeEntry("README.md", "blob", len(files["README.md"])),
        TreeEntry("app.py", "blob", len(files["app.py"])),
    ]
    repo = RepoInfo(
        owner="alice",
        name="demo",
        full_name="alice/demo",
        default_branch="main",
        description="",
        topics=(),
        language="Python",
        private=False,
        archived=False,
        fork=False,
        html_url="https://github.com/alice/demo",
        size_kb=20,
        pushed_at="2026-12-01T00:00:00Z",
    )
    auditor = RepoAuditor(Config(), _StubGitHubClient(tree, files), ModelRegistry.offline_default())
    result = auditor.audit_repository(repo)

    categories = {f.category for f in result.findings}
    assert "secret_risk" in categories
    assert "deprecated_model" in categories
    assert "syntax_error" in categories
    assert "hygiene" in categories  # missing .gitignore
    assert "metadata" in categories
    # Ensure secret value is NEVER present anywhere in findings!
    for finding in result.findings:
        assert fake_key not in finding.message
