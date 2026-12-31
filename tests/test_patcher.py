"""Unit tests for src/patcher.py self-healing verification loop."""

from __future__ import annotations

from src.auditor import AuditFinding, RepoAuditResult
from src.config import Config
from src.github_client import RepoInfo, TreeEntry
from src.llm_client import GeminiLLMClient
from src.model_registry import ModelRegistry
from src.patcher import RepoPatcher, select_gitignore_template


class _SequenceLLM(GeminiLLMClient):
    def __init__(self, responses: list[str], config: Config, registry: ModelRegistry) -> None:
        super().__init__(config, registry)
        self._responses = list(responses)
        self.prompts_seen: list[str] = []

    @property
    def available(self) -> bool:
        return True

    def generate_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        prefer_lite: bool = False,
        max_attempts_per_model: int = 2,
    ) -> str:
        self.prompts_seen.append(prompt)
        return self._responses.pop(0)


def test_self_heal_retries_with_validation_error_and_succeeds() -> None:
    cfg = Config(max_retries=3)
    reg = ModelRegistry.offline_default()
    # First attempt still has syntax error; second attempt fixes it.
    llm = _SequenceLLM(
        responses=[
            "```python\ndef add(a, b:\n    return a + b\n```",
            "```python\ndef add(a, b):\n    return a + b\n```",
        ],
        config=cfg,
        registry=reg,
    )
    patcher = RepoPatcher(cfg, reg, llm)

    item, used = patcher.self_heal_file_patch(
        path="math_util.py",
        original_content="def add(a, b:\n    return a + b\n",
        goal="Fix SyntaxError",
        initial_errors=["Python SyntaxError at math_util.py:1:13"],
    )
    assert item is not None
    assert used == 2
    assert item.attempts == 2
    assert "def add(a, b):" in item.content
    # Second prompt MUST include exact error from attempt 1.
    assert "SyntaxError" in llm.prompts_seen[1]


def test_self_heal_aborts_after_max_retries() -> None:
    cfg = Config(max_retries=2)
    reg = ModelRegistry.offline_default()
    llm = _SequenceLLM(
        responses=[
            "def still_bad(:\n    pass\n",
            "def also_bad(:\n    pass\n",
        ],
        config=cfg,
        registry=reg,
    )
    patcher = RepoPatcher(cfg, reg, llm)
    item, used = patcher.self_heal_file_patch(
        path="bad.py",
        original_content="def bad(:\n    pass\n",
        goal="Fix SyntaxError",
    )
    assert item is None
    assert used == 2


def test_build_patch_plan_escalates_on_unresolvable_error_and_adds_gitignore() -> None:
    cfg = Config(max_retries=1)
    reg = ModelRegistry.offline_default()
    llm = _SequenceLLM(responses=["def broken(:\n    pass\n"], config=cfg, registry=reg)
    patcher = RepoPatcher(cfg, reg, llm)

    repo = RepoInfo(
        owner="alice",
        name="proj",
        full_name="alice/proj",
        default_branch="main",
        description="Sample repo description",
        topics=("python", "automation"),
        language="Python",
        private=False,
        archived=False,
        fork=False,
        html_url="https://github.com/alice/proj",
        size_kb=10,
        pushed_at="2026-12-01T00:00:00Z",
    )
    audit = RepoAuditResult(
        repo=repo,
        tree=[TreeEntry("broken.py", "blob", 20)],
        files_content={"broken.py": "def broken(:\n    pass\n"},
        findings=[
            AuditFinding(
                category="syntax_error",
                severity="medium",
                message="Python SyntaxError at broken.py:1:12",
                file_path="broken.py",
                auto_fixable=True,
                details={"validation_errors": ["Python SyntaxError at broken.py:1:12"]},
            )
        ],
        readme_status="healthy",
        has_gitignore=False,
    )
    plan = patcher.build_patch_plan(audit)
    assert ".gitignore" in plan.file_patches
    assert "broken.py" not in plan.file_patches
    assert any("aborted" in esc.lower() for esc in plan.escalations)


def test_select_gitignore_template() -> None:
    assert "__pycache__/" in select_gitignore_template([TreeEntry("app.py", "blob", 10)], "Python")
    assert "node_modules/" in select_gitignore_template([TreeEntry("package.json", "blob", 10)], "TypeScript")
