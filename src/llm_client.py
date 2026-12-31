"""Resilient Gemini Interactions API client with dynamic model fallback and rate-limit handling."""

from __future__ import annotations

import json
import logging
import random
import re
import time
from typing import Any

from src.config import Config
from src.model_registry import ModelRegistry

logger = logging.getLogger(__name__)

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_FENCED_CODE_RE = re.compile(r"```(?:[a-zA-Z0-9_+\-]+)?\s*\n([\s\S]*?)```")


class LLMError(RuntimeError):
    """Raised when all Gemini models and retries are exhausted."""


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from raw model output, tolerating Markdown code fences."""
    text = raw_text.strip()
    if not text:
        raise ValueError("Empty LLM response when JSON object was expected.")

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    for match in _FENCED_JSON_RE.finditer(text):
        candidate = match.group(1).strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    # Last resort: locate outermost balanced braces.
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed

    raise ValueError("Could not extract a valid JSON object from LLM response.")


def strip_markdown_fences(raw_text: str) -> str:
    """Return inner code when a model wraps its whole output in a single fenced block."""
    text = raw_text.strip()
    match = _FENCED_CODE_RE.fullmatch(text)
    if match:
        return match.group(1).rstrip("\n") + "\n"
    return text


def _is_rate_limit_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status in (429, 503):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("429", "resource_exhausted", "rate limit", "quota", "overloaded"))


def _is_model_unavailable_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status == 404:
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in ("not found", "does not exist", "deprecated", "shut down", "unsupported model")
    )


class GeminiLLMClient:
    """Wrapper over google-genai Interactions API with dynamic free-tier model rotation."""

    def __init__(
        self,
        config: Config,
        registry: ModelRegistry,
        *,
        genai_client: Any | None = None,
    ) -> None:
        self.config = config
        self.registry = registry
        self._client = genai_client
        self._last_call_ts = 0.0
        self.calls_made = 0
        self.models_used: list[str] = []

    @property
    def available(self) -> bool:
        """True if an API key or injected mock client is available."""
        return bool(self._client is not None or self.config.gemini_api_key)

    def _ensure_client(self) -> Any:
        if self._client is None:
            if not self.config.gemini_api_key:
                raise LLMError("GEMINI_API_KEY is not configured.")
            from google import genai

            self._client = genai.Client(api_key=self.config.gemini_api_key)
        return self._client

    def _throttle(self) -> None:
        """Respect free-tier RPM limits by spacing consecutive calls."""
        min_interval = self.config.llm_min_interval_seconds
        if min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_call_ts
        if elapsed < min_interval:
            time.sleep(min_interval - elapsed)

    def generate_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        prefer_lite: bool = False,
        max_attempts_per_model: int = 2,
    ) -> str:
        """Call Gemini Interactions API with automatic model fallback and backoff."""
        if self.calls_made >= self.config.max_llm_calls_per_run:
            raise LLMError(
                f"Reached max LLM call budget for this run ({self.config.max_llm_calls_per_run})."
            )

        client = self._ensure_client()
        candidates = self.registry.resolve_manager_models()
        if prefer_lite:
            lite = self.registry.lite_free_model
            candidates = [lite] + [m for m in candidates if m != lite]

        last_error: Exception | None = None

        for model_name in candidates:
            for attempt in range(1, max_attempts_per_model + 1):
                self._throttle()
                try:
                    kwargs: dict[str, Any] = {
                        "model": model_name,
                        "input": prompt,
                        "store": False,
                    }
                    if system_instruction:
                        kwargs["system_instruction"] = system_instruction

                    interaction = client.interactions.create(**kwargs)
                    self._last_call_ts = time.monotonic()
                    self.calls_made += 1

                    output_text = getattr(interaction, "output_text", None)
                    if not output_text:
                        output_text = _extract_text_from_steps(interaction)
                    if not output_text or not str(output_text).strip():
                        raise LLMError(f"Empty response from model '{model_name}'.")

                    if model_name not in self.models_used:
                        self.models_used.append(model_name)
                    return str(output_text).strip()

                except Exception as exc:
                    self._last_call_ts = time.monotonic()
                    last_error = exc

                    if _is_model_unavailable_error(exc):
                        logger.warning(
                            "Model '%s' unavailable (%s); rotating to next free-tier fallback.",
                            model_name,
                            type(exc).__name__,
                        )
                        break

                    if _is_rate_limit_error(exc):
                        if attempt < max_attempts_per_model:
                            delay = min(30.0, (2 ** attempt) + random.uniform(0.2, 1.0))
                            logger.warning(
                                "Rate limited on '%s' (attempt %d/%d); backing off %.1fs.",
                                model_name,
                                attempt,
                                max_attempts_per_model,
                                delay,
                            )
                            time.sleep(delay)
                            continue
                        logger.warning(
                            "Rate limit persisted on '%s'; rotating to next fallback model.",
                            model_name,
                        )
                        break

                    if attempt < max_attempts_per_model:
                        delay = (1.5 ** attempt) + random.uniform(0.1, 0.5)
                        logger.warning(
                            "Transient error on '%s' (%s); retrying in %.1fs.",
                            model_name,
                            type(exc).__name__,
                            delay,
                        )
                        time.sleep(delay)
                        continue
                    logger.warning(
                        "Failed on '%s' after %d attempts (%s); trying next fallback.",
                        model_name,
                        max_attempts_per_model,
                        type(exc).__name__,
                    )
                    break

        raise LLMError(f"All Gemini fallback models failed. Last error: {type(last_error).__name__}: {last_error}")

    def generate_json(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        prefer_lite: bool = False,
    ) -> dict[str, Any]:
        """Generate and parse a strict JSON object response."""
        enforced_system = (
            (system_instruction + "\n\n" if system_instruction else "")
            + "Respond with a single valid JSON object only. Do not include commentary outside JSON."
        )
        raw = self.generate_text(
            prompt,
            system_instruction=enforced_system,
            prefer_lite=prefer_lite,
        )
        try:
            return extract_json_object(raw)
        except ValueError as exc:
            logger.warning("LLM JSON parse failed (%s); requesting corrected JSON once.", exc)
            repair_prompt = (
                f"Your previous output could not be parsed as a valid JSON object ({exc}).\n"
                f"Return ONLY the corrected, valid JSON object.\n\nPrevious output:\n{raw[:4000]}"
            )
            repaired = self.generate_text(
                repair_prompt,
                system_instruction=enforced_system,
                prefer_lite=prefer_lite,
            )
            return extract_json_object(repaired)


def _extract_text_from_steps(interaction: Any) -> str:
    """Fallback text extraction across `interaction.steps` for Interactions API responses."""
    steps = getattr(interaction, "steps", None) or []
    parts: list[str] = []
    for step in steps:
        if getattr(step, "type", None) != "model_output":
            continue
        for item in getattr(step, "content", None) or []:
            if getattr(item, "type", None) == "text" and getattr(item, "text", None):
                parts.append(str(item.text))
    return "".join(parts)
