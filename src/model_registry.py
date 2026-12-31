"""Dynamic Gemini model discovery, deprecation checks, and fallback chain updater."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Known deprecated, shut-down, or superseded Gemini/Vertex model IDs mapped to modern replacements.
# Sources verified against official Gemini API migration guidance (late 2026).
KNOWN_DEPRECATED_MODELS: dict[str, str] = {
    # Legacy Gemini 1.x / 2.x text models (shut down / deprecated)
    "gemini-pro": "gemini-helium",
    "gemini-pro-vision": "gemini-helium",
    "gemini-1.0-pro": "gemini-helium",
    "gemini-1.0-pro-latest": "gemini-helium",
    "gemini-1.0-pro-vision-latest": "gemini-helium",
    "gemini-1.5-pro": "gemini-helium",
    "gemini-1.5-pro-latest": "gemini-helium",
    "gemini-1.5-pro-001": "gemini-helium",
    "gemini-1.5-pro-002": "gemini-helium",
    "gemini-1.5-flash": "gemini-helium",
    "gemini-1.5-flash-latest": "gemini-helium",
    "gemini-1.5-flash-001": "gemini-helium",
    "gemini-1.5-flash-002": "gemini-helium",
    "gemini-1.5-flash-8b": "gemini-3.5-flash-lite",
    "gemini-1.5-flash-8b-latest": "gemini-3.5-flash-lite",
    "gemini-2.0-flash": "gemini-helium",
    "gemini-2.0-flash-001": "gemini-helium",
    "gemini-2.0-flash-exp": "gemini-helium",
    "gemini-2.0-flash-lite": "gemini-3.5-flash-lite",
    "gemini-2.0-flash-lite-001": "gemini-3.5-flash-lite",
    "gemini-2.0-flash-lite-preview-02-05": "gemini-3.5-flash-lite",
    "gemini-2.0-flash-thinking-exp": "gemini-helium",
    "gemini-2.0-flash-thinking-exp-01-21": "gemini-helium",
    "gemini-2.0-pro-exp": "gemini-helium",
    "gemini-2.0-pro-exp-02-05": "gemini-helium",
    "gemini-2.5-flash": "gemini-helium",
    "gemini-2.5-flash-preview-04-17": "gemini-helium",
    "gemini-2.5-flash-preview-05-20": "gemini-helium",
    "gemini-2.5-flash-preview-09-2025": "gemini-helium",
    "gemini-2.5-flash-lite": "gemini-3.5-flash-lite",
    "gemini-2.5-pro": "gemini-helium",
    "gemini-2.5-pro-exp-03-25": "gemini-helium",
    "gemini-2.5-pro-preview-03-25": "gemini-helium",
    "gemini-2.5-pro-preview-05-06": "gemini-helium",
    "gemini-2.5-pro-preview-06-05": "gemini-helium",
    # Gemini 3.x / 4.x deprecated or superseded models
    "gemini-3-pro-preview": "gemini-helium",
    "gemini-3-flash-preview": "gemini-helium",
    "gemini-3.1-pro-preview": "gemini-helium",
    "gemini-3.5-flash": "gemini-helium",
    "gemini-3.6-flash": "gemini-helium",
    "gemini-3.7-flash": "gemini-helium",
    "gemini-3.8-flash": "gemini-helium",
    "gemini-4-argon": "gemini-helium",
    "gemini-4-hydrogen": "gemini-helium",
    # Specialized deprecated models
    "gemini-embedding-2-preview": "gemini-embedding-2",
    "text-embedding-004": "gemini-embedding-2",
    "embedding-001": "gemini-embedding-2",
    "gemini-3.1-flash-image-preview": "gemini-nano-banana-2.1",
    "gemini-2.5-flash-image-preview": "gemini-nano-banana-2.1",
    "gemini-2.5-flash-image": "gemini-nano-banana-2.1",
    "gemini-omni-1.1-flash": "gemini-omni-1.2-flash",
    "gemini-omni-flash-preview": "gemini-omni-1.2-flash",
    "gemini-3.1-flash-tts-preview": "gemini-3.8-flash-lite-tts",
    "gemini-2.5-flash-preview-tts": "gemini-3.8-flash-lite-tts",
    "gemini-2.5-pro-preview-tts": "gemini-3.8-flash-tts",
    "gemini-live-2.5-flash-preview": "gemini-live-1",
    "gemini-2.0-flash-live-001": "gemini-live-1",
    "lyria-3-pro-preview": "lyria-4",
    "lyria-realtime-exp": "lyria-4",
}

# Prefix patterns for deprecated/shutdown model families not enumerated above.
DEPRECATED_PREFIX_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("gemini-1.0-", "gemini-helium"),
    ("gemini-1.5-", "gemini-helium"),
    ("gemini-2.0-flash-lite", "gemini-3.5-flash-lite"),
    ("gemini-2.0-flash-live", "gemini-live-1"),
    ("gemini-2.0-", "gemini-helium"),
    ("gemini-2.5-flash-lite", "gemini-3.5-flash-lite"),
    ("gemini-2.5-flash-preview-tts", "gemini-3.8-flash-lite-tts"),
    ("gemini-2.5-pro-preview-tts", "gemini-3.8-flash-tts"),
    ("gemini-2.5-flash-image", "gemini-nano-banana-2.1"),
    ("gemini-2.5-flash-native-audio", "gemini-live-1"),
    ("gemini-2.5-", "gemini-helium"),
    ("imagen-3.0-", "gemini-nano-banana-2.1"),
    ("imagen-4.0-", "gemini-nano-banana-2.1"),
    ("veo-2.0-", "gemini-omni-1.2-flash"),
    ("veo-3.0-", "gemini-omni-1.2-flash"),
    ("veo-3.1-", "gemini-omni-1.2-flash"),
)

# Current known-good free-tier-compatible general-purpose text/code models (ordered by preference).
DEFAULT_FREE_TIER_MODELS: tuple[str, ...] = (
    "gemini-helium",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
)

# Paid-tier-only models that must NOT be selected as automatic free-tier defaults.
PAID_TIER_ONLY_PREFIXES: tuple[str, ...] = (
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-nano-banana-3",
    "lyria-4",
    "lyria-3.5",
    "lyria-3-clip",
    "genie-4",
)

# Non-text/specialized model markers excluded when ranking general-purpose text/code models.
NON_TEXT_MODEL_MARKERS: tuple[str, ...] = (
    "embedding",
    "imagen",
    "veo",
    "lyria",
    "nano-banana",
    "image",
    "tts",
    "transcribe",
    "audio",
    "live",
    "omni",
    "genie",
    "robotics",
    "computer-use",
    "decision",
    "aqa",
    "bisheng",
    "learnlm",
    "research",
)

# Regex matching quoted Gemini / Gemma / legacy embedding/image/video model identifiers.
MODEL_LITERAL_PATTERN = re.compile(
    r"""(?P<quote>['"])(?P<prefix>models/)?(?P<model>(?:gemini|gemma|imagen|veo|lyria|text-embedding|embedding)-[a-z0-9][a-z0-9.\-]*|gemini-pro(?:-vision)?)(?P=quote)""",
    re.IGNORECASE,
)

# Regex matching Python/JS/TS list or array assignments containing multiple model strings.
MODEL_LIST_PATTERN = re.compile(
    r"""(?P<assign>[A-Za-z_][A-Za-z0-9_]*model[A-Za-z0-9_]*\s*(?::[^=]+)?=\s*)(?P<bracket>[\[(])(?P<body>.*?)(?P<close>[\])])""",
    re.IGNORECASE | re.DOTALL,
)


def normalize_model_name(raw_name: str) -> str:
    """Strip leading `models/` prefix and whitespace."""
    name = raw_name.strip()
    if name.lower().startswith("models/"):
        name = name[7:]
    return name


def _is_paid_tier_only(model_id: str) -> bool:
    lower = model_id.lower()
    return any(lower.startswith(prefix) for prefix in PAID_TIER_ONLY_PREFIXES)


def _is_non_text_model(model_id: str) -> bool:
    lower = model_id.lower()
    return any(marker in lower for marker in NON_TEXT_MODEL_MARKERS)


def _is_known_deprecated(model_id: str) -> bool:
    lower = model_id.lower()
    if lower in KNOWN_DEPRECATED_MODELS:
        return True
    return any(lower.startswith(prefix) for prefix, _ in DEPRECATED_PREFIX_REPLACEMENTS)


def _score_free_tier_candidate(model_id: str) -> tuple[int, str]:
    """Score a candidate text/code model for free-tier suitability (higher is better)."""
    lower = model_id.lower()
    if lower == "gemini-helium":
        return (1000, lower)
    if lower == "gemini-3.5-flash-lite":
        return (900, lower)
    if lower == "gemini-3.1-flash-lite":
        return (850, lower)
    if lower == "gemma-4-31b-it":
        return (720, lower)
    if lower == "gemma-4-26b-a4b-it":
        return (700, lower)

    # Future-proof heuristic scoring for newly released Gemini/Gemma models discovered live.
    score = 400
    version_match = re.search(r"gemini-(\d+(?:\.\d+)?)", lower)
    if version_match:
        try:
            ver = float(version_match.group(1))
            score += int(ver * 50)
        except ValueError:
            pass
    elif lower.startswith("gemma-"):
        gemma_match = re.search(r"gemma-(\d+(?:\.\d+)?)", lower)
        score = 300
        if gemma_match:
            try:
                score += int(float(gemma_match.group(1)) * 30)
            except ValueError:
                pass

    if "flash-lite" in lower:
        score += 120
    elif "flash" in lower:
        score += 100
    if "helium" in lower:
        score += 150
    if "exp" in lower or "preview" in lower:
        score -= 40
    if re.search(r"-\d{2}-\d{4}$|-\d{4}$|-\d{3}$", lower):
        # Slightly prefer floating aliases over pinned snapshot dates.
        score -= 15
    return (score, lower)


@dataclass
class ModelUpdateChange:
    """Represents one model string replacement inside a file."""

    old_model: str
    new_model: str
    reason: str
    line_number: int


@dataclass
class ModelUpdateResult:
    """Result of scanning and rewriting deprecated model references in text."""

    updated_content: str
    changes: list[ModelUpdateChange] = field(default_factory=list)
    needs_manual_review: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.changes) and self.updated_content != ""


@dataclass
class ModelRegistry:
    """Holds live-discovered active Gemini models and provides safe fallback resolution."""

    active_models: frozenset[str] = field(default_factory=frozenset)
    free_tier_chain: tuple[str, ...] = DEFAULT_FREE_TIER_MODELS
    live_discovery_succeeded: bool = False
    discovery_source: str = "offline-default"

    @classmethod
    def offline_default(cls) -> ModelRegistry:
        """Create a registry backed by curated known-good free-tier defaults."""
        return cls(
            active_models=frozenset(DEFAULT_FREE_TIER_MODELS),
            free_tier_chain=DEFAULT_FREE_TIER_MODELS,
            live_discovery_succeeded=False,
            discovery_source="offline-default",
        )

    @classmethod
    def discover_live(cls, api_key: str, *, client: Any | None = None) -> ModelRegistry:
        """Query the live Gemini API (`models.list`) to discover active free-tier models."""
        if not api_key and client is None:
            logger.info("No GEMINI_API_KEY configured; using offline default model registry.")
            return cls.offline_default()

        try:
            if client is None:
                from google import genai

                client = genai.Client(api_key=api_key)

            raw_models = list(client.models.list())
            active_all: set[str] = set()
            free_candidates: list[str] = []

            for model in raw_models:
                raw_name = getattr(model, "name", "") or ""
                model_id = normalize_model_name(str(raw_name))
                if not model_id:
                    continue

                # Check supported_actions (v1/v1beta SDK) or supported_generation_methods (legacy)
                actions = (
                    getattr(model, "supported_actions", None)
                    or getattr(model, "supported_generation_methods", None)
                    or []
                )
                actions_lower = {str(a).lower() for a in actions}

                active_all.add(model_id.lower())

                supports_text = not actions_lower or any(
                    a in actions_lower
                    for a in ("generatecontent", "generate_content", "interactions", "createinteraction")
                )
                if not supports_text:
                    continue
                if _is_non_text_model(model_id):
                    continue
                if _is_paid_tier_only(model_id):
                    continue
                if _is_known_deprecated(model_id):
                    continue
                if not (model_id.lower().startswith("gemini-") or model_id.lower().startswith("gemma-")):
                    continue

                free_candidates.append(model_id)

            ranked = sorted(
                dict.fromkeys(free_candidates),
                key=_score_free_tier_candidate,
                reverse=True,
            )

            if not ranked:
                logger.warning(
                    "Live models.list returned no eligible free-tier text models; falling back to defaults."
                )
                return cls(
                    active_models=frozenset(active_all) or frozenset(DEFAULT_FREE_TIER_MODELS),
                    free_tier_chain=DEFAULT_FREE_TIER_MODELS,
                    live_discovery_succeeded=bool(active_all),
                    discovery_source="live-partial-fallback",
                )

            logger.info(
                "Discovered %d active models via models.list; free-tier chain: %s",
                len(active_all),
                ", ".join(ranked[:5]),
            )
            return cls(
                active_models=frozenset(active_all),
                free_tier_chain=tuple(ranked[:6]),
                live_discovery_succeeded=True,
                discovery_source="gemini-models-list",
            )
        except Exception as exc:
            logger.warning(
                "Failed to query live Gemini models.list (%s); using curated default chain.",
                type(exc).__name__,
            )
            return cls.offline_default()

    @property
    def primary_free_model(self) -> str:
        """Top-ranked active free-tier model for general text and coding tasks."""
        return self.free_tier_chain[0] if self.free_tier_chain else DEFAULT_FREE_TIER_MODELS[0]

    @property
    def lite_free_model(self) -> str:
        """Fastest lightweight free-tier model for high-throughput tasks."""
        for model in self.free_tier_chain:
            if "flash-lite" in model.lower():
                return model
        return self.free_tier_chain[1] if len(self.free_tier_chain) > 1 else self.primary_free_model

    def resolve_manager_models(self) -> list[str]:
        """Return ordered fallback chain of active free-tier models for this agent itself."""
        return list(self.free_tier_chain) or list(DEFAULT_FREE_TIER_MODELS)

    def check_model_status(self, model_name: str) -> tuple[bool, str | None, str]:
        """Check whether a model identifier is deprecated/unavailable.

        Returns `(is_deprecated, suggested_replacement, reason)`.
        """
        normalized = normalize_model_name(model_name).lower()

        if normalized in KNOWN_DEPRECATED_MODELS:
            preferred = KNOWN_DEPRECATED_MODELS[normalized]
            replacement = self._pick_available_replacement(preferred, normalized)
            return (
                True,
                replacement,
                f"Known deprecated/retired model '{normalized}'",
            )

        for prefix, preferred in DEPRECATED_PREFIX_REPLACEMENTS:
            if normalized.startswith(prefix):
                replacement = self._pick_available_replacement(preferred, normalized)
                return (
                    True,
                    replacement,
                    f"Matches deprecated model family '{prefix}*'",
                )

        # Dynamic live check: only flag missing models if live discovery succeeded AND
        # the identifier looks like a concrete Gemini model (avoid flagging template vars).
        if (
            self.live_discovery_succeeded
            and normalized.startswith("gemini-")
            and normalized not in self.active_models
            and not _is_paid_tier_only(normalized)
            and not any(ch in normalized for ch in ("{", "}", "$", "*"))
        ):
            replacement = self._infer_replacement_by_role(normalized)
            return (
                True,
                replacement,
                "Not found in live Gemini models.list() active catalog",
            )

        return (False, None, "active")

    def _infer_replacement_by_role(self, model_id: str) -> str:
        """Select a same-role active replacement when an unknown model disappears live."""
        if "lite" in model_id:
            return self.lite_free_model
        if "embedding" in model_id:
            return "gemini-embedding-2"
        if "tts" in model_id:
            return "gemini-3.8-flash-lite-tts" if "lite" in model_id else "gemini-3.8-flash-tts"
        if "image" in model_id or "nano-banana" in model_id or "imagen" in model_id:
            return "gemini-nano-banana-2.1"
        if "omni" in model_id or "veo" in model_id:
            return "gemini-omni-1.2-flash"
        if "live" in model_id:
            return "gemini-live-1"
        if "lyria" in model_id:
            return "lyria-4"
        return self.primary_free_model

    def _pick_available_replacement(self, preferred: str, old_model: str) -> str:
        """Prefer the mapped target if active live; otherwise fall back to best free-tier model."""
        pref_lower = preferred.lower()
        if not self.live_discovery_succeeded or pref_lower in self.active_models:
            return preferred
        if _is_non_text_model(pref_lower):
            return preferred
        if "lite" in old_model or "lite" in pref_lower:
            return self.lite_free_model
        return self.primary_free_model

    def find_model_references(self, content: str) -> list[ModelUpdateChange]:
        """Scan text for deprecated/retired model literals without modifying content."""
        findings: list[ModelUpdateChange] = []
        for match in MODEL_LITERAL_PATTERN.finditer(content):
            raw_model = match.group("model")
            is_dep, replacement, reason = self.check_model_status(raw_model)
            if not is_dep or not replacement:
                continue
            line_no = content.count("\n", 0, match.start()) + 1
            findings.append(
                ModelUpdateChange(
                    old_model=normalize_model_name(raw_model),
                    new_model=replacement,
                    reason=reason,
                    line_number=line_no,
                )
            )
        return findings

    def update_model_references_in_text(self, content: str) -> ModelUpdateResult:
        """Replace deprecated/retired model literals and deduplicate fallback model lists.

        Preserves original quote styles, `models/` prefixes if present, indentation, and comments.
        """
        changes: list[ModelUpdateChange] = []
        manual_review: list[str] = []

        def _replace_match(match: re.Match[str]) -> str:
            quote = match.group("quote")
            prefix = match.group("prefix") or ""
            raw_model = match.group("model")
            is_dep, replacement, reason = self.check_model_status(raw_model)
            if not is_dep or not replacement:
                return match.group(0)
            if normalize_model_name(raw_model).lower() == replacement.lower():
                return match.group(0)
            # Paid-only replacement note (e.g., lyria-realtime-exp -> lyria-4 isn't a drop-in swap)
            if raw_model.lower() == "lyria-realtime-exp":
                manual_review.append(
                    "Detected retired `lyria-realtime-exp` (Live Music API). Requires manual "
                    "redesign to non-real-time `lyria-4` (paid tier) — not auto-swapped."
                )
                return match.group(0)

            line_no = content.count("\n", 0, match.start()) + 1
            changes.append(
                ModelUpdateChange(
                    old_model=normalize_model_name(raw_model),
                    new_model=replacement,
                    reason=reason,
                    line_number=line_no,
                )
            )
            return f"{quote}{prefix}{replacement}{quote}"

        updated = MODEL_LITERAL_PATTERN.sub(_replace_match, content)
        if changes:
            updated = self.deduplicate_fallback_lists(updated)

        return ModelUpdateResult(
            updated_content=updated,
            changes=changes,
            needs_manual_review=manual_review,
        )

    def deduplicate_fallback_lists(self, content: str) -> str:
        """Deduplicate model names inside list/tuple literals while preserving order."""

        def _dedupe_list(match: re.Match[str]) -> str:
            assign = match.group("assign")
            open_b = match.group("bracket")
            body = match.group("body")
            close_b = match.group("close")

            # Only touch simple flat lists of string literals (possibly with comments/newlines).
            # Skip complex nested expressions to avoid corrupting code.
            if any(ch in body for ch in ("{", "}", "(", ")", ";")):
                return match.group(0)

            seen: set[str] = set()
            items = list(MODEL_LITERAL_PATTERN.finditer(body))
            if len(items) < 2:
                return match.group(0)

            # Collect lines cleanly if multiline, or rebuild inline if single-line.
            if "\n" not in body:
                new_tokens: list[str] = []
                for item in items:
                    key = normalize_model_name(item.group("model")).lower()
                    if key not in seen:
                        seen.add(key)
                        new_tokens.append(item.group(0))
                if len(new_tokens) == len(items):
                    return match.group(0)
                # Ensure free-tier chain stays resilient if collapsed to 1 item
                if len(new_tokens) == 1:
                    quote = items[0].group("quote")
                    prefix = items[0].group("prefix") or ""
                    for fb in self.free_tier_chain:
                        if fb.lower() not in seen:
                            new_tokens.append(f"{quote}{prefix}{fb}{quote}")
                            break
                return f"{assign}{open_b}{', '.join(new_tokens)}{close_b}"

            # Multiline list deduplication (preserves comments and trailing commas)
            lines = body.splitlines(keepends=True)
            kept_lines: list[str] = []
            removed_any = False
            for line in lines:
                line_models = list(MODEL_LITERAL_PATTERN.finditer(line))
                if len(line_models) == 1:
                    key = normalize_model_name(line_models[0].group("model")).lower()
                    if key in seen:
                        removed_any = True
                        continue
                    seen.add(key)
                kept_lines.append(line)

            if not removed_any:
                return match.group(0)
            return f"{assign}{open_b}{''.join(kept_lines)}{close_b}"

        return MODEL_LIST_PATTERN.sub(_dedupe_list, content)
