"""
Amica — Version-Controlled Personality ("Vibe") Definitions & Prompt Renderer
Loads and validates preset personalities from `data/personalities.json`.
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional, get_args

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

logger = logging.getLogger("amica.personalities")

VibeId = Literal["warm", "tactical", "calm", "playful", "professional", "analytical"]
ALLOWED_VIBES: tuple[str, ...] = get_args(VibeId)

AllowedIconKey = Literal[
    "vibe_warm",
    "vibe_tactical",
    "vibe_calm",
    "vibe_playful",
    "vibe_professional",
    "vibe_analytical",
]

PERSONALITIES_CONFIG_PATH = Path(__file__).resolve().parent / "data" / "personalities.json"


class PersonalityCommunicationConfig(BaseModel):
    """Structured communication style cues for a personality preset."""

    model_config = ConfigDict(extra="forbid")

    verbosity: str
    structure: str

    @field_validator("verbosity", "structure")
    @classmethod
    def _non_empty_str(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Communication config fields must be non-empty.")
        return cleaned


class PersonalityPreset(BaseModel):
    """Validated metadata and stylistic prompt configuration for a single vibe."""

    model_config = ConfigDict(extra="forbid")

    id: VibeId
    label: str
    tagline: str
    description: str
    icon_key: AllowedIconKey
    is_default: bool = False
    sample_response: str
    tone: str
    communication: PersonalityCommunicationConfig
    behavior: list[str]
    boundaries: str

    @field_validator(
        "label",
        "tagline",
        "description",
        "sample_response",
        "tone",
        "boundaries",
    )
    @classmethod
    def _validate_non_empty_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Preset text fields must be non-empty.")
        return cleaned

    @field_validator("behavior")
    @classmethod
    def _validate_behavior(cls, items: list[str]) -> list[str]:
        cleaned = [str(item).strip() for item in (items or []) if str(item).strip()]
        if not cleaned:
            raise ValueError("Preset 'behavior' must be a non-empty list of guidelines.")
        return cleaned


class PersonalityConfig(BaseModel):
    """Top-level validated personality presets configuration."""

    model_config = ConfigDict(extra="forbid")

    default_vibe: VibeId
    preview_scenario: str
    presets: dict[str, PersonalityPreset]

    @field_validator("preview_scenario")
    @classmethod
    def _validate_preview_scenario(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("'preview_scenario' must be non-empty.")
        return cleaned

    @model_validator(mode="after")
    def _validate_presets_integrity(self) -> "PersonalityConfig":
        if not self.presets:
            raise ValueError("'presets' must not be empty.")

        for map_key, preset in self.presets.items():
            if map_key != preset.id:
                raise ValueError(
                    f"Preset key '{map_key}' does not match preset.id '{preset.id}'."
                )

        default_presets = [preset for preset in self.presets.values() if preset.is_default]
        if len(default_presets) != 1:
            raise ValueError(
                f"Expected exactly 1 preset with is_default=True, found {len(default_presets)}."
            )

        if default_presets[0].id != self.default_vibe:
            raise ValueError(
                f"default_vibe '{self.default_vibe}' must match the is_default preset '{default_presets[0].id}'."
            )

        if self.default_vibe not in self.presets:
            raise ValueError(
                f"default_vibe '{self.default_vibe}' must exist in presets."
            )

        return self


class PersonalityPreferences(BaseModel):
    """User's persisted personality preferences."""

    vibe: VibeId = "warm"


def load_personality_config(config_path: Path = PERSONALITIES_CONFIG_PATH) -> PersonalityConfig:
    """Load and validate personality configuration from a JSON file."""
    with Path(config_path).open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    return PersonalityConfig.model_validate(raw)


@lru_cache(maxsize=1)
def get_personality_config() -> PersonalityConfig:
    """Return the cached, startup-validated default personality configuration."""
    return load_personality_config(PERSONALITIES_CONFIG_PATH)


def normalize_vibe(vibe: Optional[str]) -> VibeId:
    """Strictly validate and normalize a vibe ID; raises ValueError on invalid values."""
    if not isinstance(vibe, str) or not vibe.strip():
        raise ValueError(
            f"Invalid personality vibe {vibe!r}. Allowed values: {', '.join(ALLOWED_VIBES)}."
        )
    cleaned = vibe.strip().lower()
    config = get_personality_config()
    if cleaned not in config.presets:
        raise ValueError(
            f"Unknown personality vibe '{cleaned}'. Allowed values: {', '.join(ALLOWED_VIBES)}."
        )
    return cleaned  # type: ignore[return-value]


def get_personality_presets() -> list[PersonalityPreset]:
    """Return all configured personality presets in declaration order."""
    return list(get_personality_config().presets.values())


def get_preview_scenario() -> str:
    """Return the shared static preview scenario prompt."""
    return get_personality_config().preview_scenario


def get_personality_preset(vibe: Optional[str]) -> PersonalityPreset:
    """Return the matching PersonalityPreset, logging a warning and falling back to default on unknown values."""
    config = get_personality_config()
    if vibe is None:
        return config.presets[config.default_vibe]

    cleaned = str(vibe).strip().lower()
    if not cleaned:
        logger.warning(
            "Empty personality vibe %r; falling back to default '%s'.",
            vibe,
            config.default_vibe,
        )
        return config.presets[config.default_vibe]

    preset = config.presets.get(cleaned)
    if preset is None:
        logger.warning(
            "Unknown personality vibe %r; falling back to default '%s'.",
            vibe,
            config.default_vibe,
        )
        return config.presets[config.default_vibe]
    return preset


def render_personality_prompt_block(
    vibe: Optional[str],
    *,
    is_thread_override: bool = False,
) -> str:
    """Render a compact stylistic personality block for system prompt injection."""
    preset = get_personality_preset(vibe)
    scope_note = (
        " (temporary override for this conversation only)"
        if is_thread_override
        else " (saved Settings default; no temporary chat override active)"
    )
    behavior_lines = "\n".join(f"- {rule}" for rule in preset.behavior)
    return (
        "PERSONALITY & COMMUNICATION STYLE:\n"
        f"Active Vibe: {preset.label} ({preset.id}){scope_note}\n"
        f"Tone: {preset.tone}\n"
        f"Communication: verbosity={preset.communication.verbosity}; "
        f"structure={preset.communication.structure}\n"
        f"Behavioral Guidelines:\n{behavior_lines}\n"
        f"Precedence: {preset.boundaries} Core system rules always take precedence."
    )


# Validate default configuration at import/startup so corrupted config fails fast.
get_personality_config()
