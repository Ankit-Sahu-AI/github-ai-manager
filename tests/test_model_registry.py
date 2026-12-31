"""Unit tests for src/model_registry.py."""

from __future__ import annotations

from types import SimpleNamespace

from src.model_registry import ModelRegistry


class _FakeModelsAPI:
    def __init__(self, models: list[SimpleNamespace]) -> None:
        self._models = models

    def list(self) -> list[SimpleNamespace]:
        return self._models


class _FakeGenAIClient:
    def __init__(self, models: list[SimpleNamespace]) -> None:
        self.models = _FakeModelsAPI(models)


def test_discover_live_filters_paid_and_non_text_models() -> None:
    fake_models = [
        SimpleNamespace(name="models/gemini-helium", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-3.5-flash-lite", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-4-neon", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-4-carbon", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-2.0-flash", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-nano-banana-3", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/lyria-4", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-embedding-2", supported_actions=["embedContent"]),
        SimpleNamespace(name="models/gemma-4-31b-it", supported_actions=["generateContent"]),
    ]
    registry = ModelRegistry.discover_live("fake-key", client=_FakeGenAIClient(fake_models))

    assert registry.live_discovery_succeeded
    assert registry.discovery_source == "gemini-models-list"
    chain = registry.resolve_manager_models()
    assert chain[0] == "gemini-helium"
    assert "gemini-3.5-flash-lite" in chain
    assert "gemma-4-31b-it" in chain
    # Paid-only, retired, and non-text models must be excluded from free-tier chain.
    assert "gemini-4-neon" not in chain
    assert "gemini-4-carbon" not in chain
    assert "gemini-2.0-flash" not in chain
    assert "gemini-nano-banana-3" not in chain
    assert "lyria-4" not in chain
    assert "gemini-embedding-2" not in chain


def test_update_model_references_in_python_and_deduplicates_fallback_list() -> None:
    registry = ModelRegistry.offline_default()
    code = (
        'PRIMARY_MODEL = "gemini-1.5-flash"  # keep this comment\n'
        "FALLBACK_MODELS = ['gemini-2.0-flash', 'gemini-2.5-flash', 'gemini-2.0-flash-lite']\n"
        "EMBED_MODEL = 'models/text-embedding-004'\n"
    )
    res = registry.update_model_references_in_text(code)

    assert res.changed
    assert 'PRIMARY_MODEL = "gemini-helium"  # keep this comment' in res.updated_content
    assert "'models/gemini-embedding-2'" in res.updated_content
    # Duplicate gemini-helium collapsed cleanly and preserved gemini-3.5-flash-lite.
    assert "FALLBACK_MODELS = ['gemini-helium', 'gemini-3.5-flash-lite']" in res.updated_content
    assert len(res.changes) == 5


def test_update_multiline_fallback_list_deduplicates() -> None:
    registry = ModelRegistry.offline_default()
    code = (
        "GEMINI_MODELS = [\n"
        '    "gemini-2.5-flash",\n'
        '    "gemini-2.0-flash",\n'
        '    "gemini-3.5-flash-lite",\n'
        "]\n"
    )
    res = registry.update_model_references_in_text(code)
    assert res.changed
    assert res.updated_content.count('"gemini-helium"') == 1
    assert '"gemini-3.5-flash-lite"' in res.updated_content


def test_live_check_flags_unlisted_gemini_model() -> None:
    fake_models = [
        SimpleNamespace(name="models/gemini-helium", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-3.5-flash-lite", supported_actions=["generateContent"]),
    ]
    registry = ModelRegistry.discover_live("fake-key", client=_FakeGenAIClient(fake_models))
    is_dep, replacement, reason = registry.check_model_status("gemini-9.9-removed")
    assert is_dep
    assert replacement == "gemini-helium"
    assert "models.list" in reason


def test_retired_lyria_realtime_escalated_instead_of_swapped() -> None:
    registry = ModelRegistry.offline_default()
    code = 'MUSIC_MODEL = "lyria-realtime-exp"\n'
    res = registry.update_model_references_in_text(code)
    assert not res.changed
    assert '"lyria-realtime-exp"' in res.updated_content
    assert len(res.needs_manual_review) == 1
