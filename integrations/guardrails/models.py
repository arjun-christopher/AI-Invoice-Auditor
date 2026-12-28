"""Strict JSON-safe Pydantic v2 data models for Responsible AI (RAI) guardrails.

Every model serializes cleanly with ``model_dump(mode="json")`` so guardrail
findings can flow through LangGraph checkpoints, FastMCP DTOs, A2A artifacts,
PostgreSQL ``extras`` JSONB, and HTML/PDF audit reports without raw secrets.
"""
from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class GuardrailSeverity(StrEnum):
    """Severity levels assigned to individual guardrail findings."""

    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class GuardrailDecision(StrEnum):
    """Normalized enforcement actions emitted by input and output guardrails."""

    ALLOW = "allow"
    FLAG = "flag"
    REDACT = "redact"
    BLOCK = "block"


class GuardrailFinding(BaseModel):
    """Single auditable guardrail detection (never stores raw secret values)."""

    model_config = ConfigDict(extra="ignore")

    check_code: str = Field(min_length=1, max_length=64)
    category: str = Field(min_length=1, max_length=64)
    detector: str = Field(min_length=1, max_length=64)
    severity: GuardrailSeverity = GuardrailSeverity.MEDIUM
    location: str = Field(default="text", max_length=128)
    message: str = Field(default="", max_length=1000)
    excerpt: str | None = Field(default=None, max_length=220)
    count: int = Field(default=1, ge=1)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class GuardrailVerdict(BaseModel):
    """Standardized verdict returned by any perimeter or local scanner."""

    model_config = ConfigDict(extra="ignore")

    decision: GuardrailDecision = GuardrailDecision.ALLOW
    detector: str = "local"
    stage: str = "unknown"
    flagged: bool = False
    blocked: bool = False
    cache_hit: bool = False
    fallback_used: bool = False
    latency_ms: float = Field(default=0.0, ge=0.0)
    categories: list[str] = Field(default_factory=list)
    findings: list[GuardrailFinding] = Field(default_factory=list)
    refusal_message: str | None = None


class DocumentGuardrailResult(BaseModel):
    """Outcome of scanning an untrusted invoice document + companion email metadata.

    ``sanitized_text`` is passed to LLM translation/parsing while the original
    ``raw_text`` remains 100% immutable in PostgreSQL (Spec 3.2 & 6.2).
    """

    model_config = ConfigDict(extra="ignore")

    sanitized_text: str
    sanitized_metadata: dict[str, Any] | None = None
    decision: GuardrailDecision = GuardrailDecision.ALLOW
    flagged: bool = False
    invisible_chars_removed: int = 0
    prompt_injection_detected: bool = False
    pii_entities_detected: list[str] = Field(default_factory=list)
    secrets_redacted: int = 0
    detector: str = "local"
    cache_hit: bool = False
    fallback_used: bool = False
    latency_ms: float = 0.0
    findings: list[GuardrailFinding] = Field(default_factory=list)

    def to_extras_records(self) -> list[dict[str, Any]]:
        """Compact JSONB-safe list persisted under ``extracted.extras['guardrails']``."""
        records: list[dict[str, Any]] = []
        for f in self.findings:
            records.append(
                {
                    "check_code": f.check_code,
                    "category": f.category,
                    "detector": f.detector,
                    "severity": f.severity.value,
                    "location": f.location,
                    "message": f.message,
                    "excerpt": f.excerpt,
                    "count": f.count,
                }
            )
        return records


class QueryGuardrailResult(BaseModel):
    """Outcome of scanning an Audit Assistant user question + chat history."""

    model_config = ConfigDict(extra="ignore")

    allowed: bool = True
    decision: GuardrailDecision = GuardrailDecision.ALLOW
    sanitized_question: str
    sanitized_history: list[dict[str, str]] = Field(default_factory=list)
    refusal_message: str | None = None
    block_reason: str | None = None
    detector: str = "local"
    cache_hit: bool = False
    fallback_used: bool = False
    latency_ms: float = 0.0
    categories: list[str] = Field(default_factory=list)
    findings: list[GuardrailFinding] = Field(default_factory=list)


class OutputGuardrailResult(BaseModel):
    """Outcome of Guardrails AI + deterministic output validation on LLM answers."""

    model_config = ConfigDict(extra="ignore")

    passed: bool = True
    decision: GuardrailDecision = GuardrailDecision.ALLOW
    sanitized_text: str
    grounding_passed: bool = True
    ungrounded_items: list[str] = Field(default_factory=list)
    pii_redacted_count: int = 0
    secrets_redacted_count: int = 0
    unsafe_output_blocked: bool = False
    validator_engine: str = "guardrails-ai"
    latency_ms: float = 0.0
    findings: list[GuardrailFinding] = Field(default_factory=list)


class SanitizedLlmInput(BaseModel):
    """Result of central pre-LLM prompt scrubbing & token/character bounding."""

    model_config = ConfigDict(extra="ignore")

    prompt: str
    system: str | None = None
    max_tokens: int | None = None
    secrets_redacted: int = 0
    pii_redacted: int = 0
    truncated: bool = False
    original_chars: int = 0
    final_chars: int = 0
