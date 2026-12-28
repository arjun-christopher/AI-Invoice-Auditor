"""Prompt templates (prompts/*.md) and YAML persona files (config/personas/*.yaml).

All personas and dynamically parameterized prompt templates are exposed as MCP
Prompts across the 3 domain FastMCP servers (``mcp-document``, ``mcp-validation``,
``mcp-rag``) over Streamable HTTP:
  * ``prompts.persona(name)`` -> fetches ``persona://{name}`` from the owning MCP server
  * ``prompts.render(template, **variables)`` -> renders ``template://{template}``
    with dynamic context variables via the owning MCP server

``persona_local()`` and ``render_local()`` provide the underlying YAML / Jinja2
(``StrictUndefined``) implementations executed inside the MCP prompt handlers and
used as fallback when ``MCP_ENABLED=false`` or ``MCP_FALLBACK_LOCAL=true``.
"""
from __future__ import annotations

import hashlib
import logging
import threading
from functools import lru_cache
from typing import Any, Literal

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from pydantic import BaseModel, ConfigDict, Field

from config.config import get_settings

log = logging.getLogger(__name__)
_last_lineage = threading.local()

ServerDomain = Literal["document", "validation", "rag"]

# Domain ownership of all 11 personas and 11 dynamic Jinja2 templates
PERSONA_SERVER_MAP: dict[str, ServerDomain] = {
    "translator": "document",
    "invoice_parser": "document",
    "data_validator": "validation",
    "business_validator": "validation",
    "report_summarizer": "validation",
    "query_router": "rag",
    "query_rewriter": "rag",
    "sql_analyst": "rag",
    "sql_answer_analyst": "rag",
    "rag_auditor": "rag",
    "reflection_judge": "rag",
}

TEMPLATE_SERVER_MAP: dict[str, ServerDomain] = {
    "translation": "document",
    "invoice_parsing": "document",
    "data_validation": "validation",
    "business_validation": "validation",
    "report_summary": "validation",
    "query_contextualize": "rag",
    "query_router": "rag",
    "query_rewrite": "rag",
    "rag_answer": "rag",
    "sql_generation": "rag",
    "sql_answer": "rag",
}

_PERSONA_ROLE_MAP: dict[str, str] = {
    "translator": "translation_agent",
    "invoice_parser": "parsing_agent",
    "data_validator": "data_validation_agent",
    "business_validator": "business_validation_agent",
    "report_summarizer": "reporting_agent",
    "query_router": "query_router_agent",
    "query_rewriter": "reflection_agent",
    "sql_analyst": "sql_agent",
    "sql_answer_analyst": "generation_agent",
    "rag_auditor": "generation_agent",
    "reflection_judge": "reflection_agent",
}

_TEMPLATE_ROLE_MAP: dict[str, str] = {
    "translation": "translation_agent",
    "invoice_parsing": "parsing_agent",
    "data_validation": "data_validation_agent",
    "business_validation": "business_validation_agent",
    "report_summary": "reporting_agent",
    "query_contextualize": "query_router_agent",
    "query_router": "query_router_agent",
    "query_rewrite": "reflection_agent",
    "rag_answer": "generation_agent",
    "sql_generation": "sql_agent",
    "sql_answer": "generation_agent",
}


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
    """Return a cached Jinja2 Environment configured with StrictUndefined for prompt templates."""
    return Environment(
        loader=FileSystemLoader(str(get_settings().prompts_dir)),
        undefined=StrictUndefined,
        autoescape=select_autoescape(
            enabled_extensions=("html", "htm", "xml"),
            default_for_string=False,
            default=False,
        ),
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


def persona_local(name: str) -> str:
    """Local YAML persona assembly (executed inside MCP prompt servers & fallback)."""
    return load_persona(name).system_prompt()


def render_local(template: str, **variables: object) -> str:
    """Local Jinja2 StrictUndefined template render (executed inside MCP prompt servers & fallback)."""
    return _env().get_template(f"{template}.md").render(**variables)


@lru_cache
def prompt_version(template: str) -> str:
    """Return a stable 8-char SHA-256 fingerprint of ``prompts/<template>.md`` for Langfuse lineage."""
    path = get_settings().prompts_dir / f"{template}.md"
    if not path.is_file():
        return "unknown"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


@lru_cache
def persona_version(name: str) -> str:
    """Return a stable 8-char SHA-256 fingerprint of ``config/personas/<name>.yaml`` for Langfuse lineage."""
    path = get_settings().personas_dir / f"{name}.yaml"
    if not path.is_file():
        return "unknown"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def last_prompt_lineage() -> dict[str, str]:
    """Return the most recently rendered template/persona names & version hashes on this thread."""
    out: dict[str, str] = {}
    tpl = getattr(_last_lineage, "template", None)
    if tpl:
        out["prompt_name"] = tpl
        out["prompt_version"] = prompt_version(tpl)
    per = getattr(_last_lineage, "persona", None)
    if per:
        out["persona_name"] = per
        out["persona_version"] = persona_version(per)
    return out


@lru_cache
def _persona_cached(name: str) -> str:
    """Return the assembled system prompt string via the owning MCP server (Streamable HTTP)."""
    s = get_settings()
    server = PERSONA_SERVER_MAP.get(name)
    if s.MCP_ENABLED and server is not None:
        from integrations import mcp_client
        from mcp_servers.common.schemas import DependencyUnavailableError

        try:
            return mcp_client.get_prompt(
                server,
                f"persona://{name}",
                agent_role=_PERSONA_ROLE_MAP.get(name),
            )
        except DependencyUnavailableError as exc:
            if s.MCP_FALLBACK_LOCAL:
                log.warning("event=mcp_prompt_fallback prompt=persona://%s reason=%s", name, exc)
                return persona_local(name)
            raise
    return persona_local(name)


def persona(name: str) -> str:
    """Return the assembled system prompt string and record lineage for observability."""
    _last_lineage.persona = name
    return _persona_cached(name)


persona.cache_clear = _persona_cached.cache_clear  # type: ignore[attr-defined]
persona.cache_info = _persona_cached.cache_info    # type: ignore[attr-defined]


def render(template: str, **variables: object) -> str:
    """Render a prompt template with dynamic context via the owning MCP server (Streamable HTTP)."""
    _last_lineage.template = template
    s = get_settings()
    server = TEMPLATE_SERVER_MAP.get(template)
    if s.MCP_ENABLED and server is not None:
        from integrations import mcp_client
        from mcp_servers.common.schemas import DependencyUnavailableError

        try:
            return mcp_client.get_prompt(
                server,
                f"template://{template}",
                arguments=dict(variables),
                agent_role=_TEMPLATE_ROLE_MAP.get(template),
            )
        except DependencyUnavailableError as exc:
            if s.MCP_FALLBACK_LOCAL:
                log.warning("event=mcp_prompt_fallback prompt=template://%s reason=%s", template, exc)
                return render_local(template, **variables)
            raise
    return render_local(template, **variables)
