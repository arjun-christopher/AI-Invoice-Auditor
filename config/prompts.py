"""Prompt templates (prompts/*.md) and YAML persona files (config/personas/*.yaml).

StrictUndefined: a template variable you forgot to pass raises an error
instead of silently rendering an empty string into the prompt.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from pydantic import BaseModel, ConfigDict, Field

from config.config import get_settings


class Persona(BaseModel):
    """Structured agent persona loaded from config/personas/<name>.yaml."""
    model_config = ConfigDict(frozen=True, extra="allow")

    name: str = Field(min_length=1)
    role: str = Field(min_length=1)
    description: str = ""
    goals: list[str] = Field(default_factory=list)
    guidelines: list[str] = Field(default_factory=list)
    tone: str = ""

    def system_prompt(self) -> str:
        """Assemble the persona fields into a single LLM system instruction block."""
        lines: list[str] = [f"You are {self.name}, {self.role}."]
        if self.description.strip():
            lines.extend(["", self.description.strip()])
        if self.goals:
            lines.extend(["", "Your goals:", *(f"- {goal}" for goal in self.goals)])
        if self.guidelines:
            lines.extend(["", "Guidelines you must always follow:", *(f"- {rule}" for rule in self.guidelines)])
        if self.tone.strip():
            lines.extend(["", f"Tone: {self.tone.strip()}"])
        return "\n".join(lines)


@lru_cache
def _env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(get_settings().prompts_dir)),
        undefined=StrictUndefined,
        autoescape=False,
        keep_trailing_newline=True,
    )


@lru_cache
def load_persona(name: str) -> Persona:
    """Load and validate an agent persona from config/personas/<name>.yaml."""
    path = get_settings().personas_dir / f"{name}.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"Persona file not found: {path}")
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Persona file {path} must contain a YAML mapping")
    return Persona.model_validate(raw)


@lru_cache
def persona(name: str) -> str:
    """Return the assembled system prompt string for config/personas/<name>.yaml."""
    return load_persona(name).system_prompt()


def render(template: str, **variables: object) -> str:
    """render("translation", source_language="es", text=...)"""
    return _env().get_template(f"{template}.md").render(**variables)
