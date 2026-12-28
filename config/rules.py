"""Loads config/rules.yaml (the provided business rules, used as-is) and
config/pipeline.yaml (our pipeline settings). Both are validated at startup.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from core_agents.domain import Action


# ---------------------------------------------------------------- rules.yaml
class RequiredFields(BaseModel):
    """Required invoice header and line-item field names from ``rules.yaml``."""

    header: list[str]
    line_item: list[str]


class Tolerances(BaseModel):
    """Percentage deviation tolerances for price, quantity, and tax comparisons."""

    price_difference_percent: Decimal = Field(ge=0)
    quantity_difference_percent: Decimal = Field(ge=0)
    tax_difference_percent: Decimal = Field(ge=0)


class ValidationPolicies(BaseModel):
    """Discrepancy action mappings and auto-approval confidence threshold from ``rules.yaml``."""

    missing_field_action: Action
    total_mismatch_action: Action
    invalid_currency_action: Action
    auto_approve_confidence_threshold: float = Field(ge=0, le=1)


class Reporting(BaseModel):
    """Report rendering options declared in ``rules.yaml``."""

    include_translation_confidence: bool = True
    include_discrepancy_summary: bool = True
    report_format: str = "HTML"
    output_dir: str | None = None  # ignored: reports go to the REPORTS_DIR volume


class Rules(BaseModel):
    """rules.yaml. Unknown sections (e.g. logging) are ignored: logs always go
    to stdout inside containers (spec 8.1)."""

    model_config = ConfigDict(extra="ignore")
    required_fields: RequiredFields
    data_types: dict[str, str] = Field(default_factory=dict)
    tolerances: Tolerances
    accepted_currencies: list[str]
    currency_symbol_map: dict[str, str] = Field(default_factory=dict)
    validation_policies: ValidationPolicies
    reporting: Reporting = Field(default_factory=Reporting)

    @model_validator(mode="after")
    def _upper(self) -> Rules:
        """Normalize accepted currency codes and symbol-map target codes to uppercase."""
        self.accepted_currencies = [c.upper() for c in self.accepted_currencies]
        self.currency_symbol_map = {k: v.upper() for k, v in self.currency_symbol_map.items()}
        return self


# ---------------------------------------------------------------- pipeline.yaml
class _Strict(BaseModel):
    """Base schema for ``pipeline.yaml`` sections that rejects unknown keys."""

    model_config = ConfigDict(extra="forbid")


class ReviewCfg(_Strict):
    """Human-in-the-loop review cycle cap configuration."""

    max_review_cycles: int = Field(ge=0, le=20)


class OcrCfg(_Strict):
    """Minimum acceptable OCR confidence threshold (0-100 scale) and multimodal vision fallback."""

    min_confidence: float = Field(ge=0, le=100)
    vision_fallback_enabled: bool = True
    vision_max_image_dim: int = Field(default=1600, ge=256, le=4096)


class LanguageCfg(_Strict):
    """Minimum language detection confidence to treat an invoice as English without translation."""

    english_min_confidence: float = Field(ge=0, le=1)


class ValidationLlmCfg(_Strict):
    """Settings controlling the optional Layer 2 LLM semantic validation pass."""

    enabled: bool = True
    max_findings: int = Field(default=5, ge=0, le=20)
    max_text_chars: int = Field(default=6000, ge=500, le=30000)
    default_action: Action = Action.FLAG
    allowed_actions: list[Action] = Field(default_factory=lambda: [Action.INFO, Action.FLAG, Action.MANUAL_REVIEW])

    @model_validator(mode="after")
    def _consistent(self) -> ValidationLlmCfg:
        """Verify ``allowed_actions`` is non-empty and contains ``default_action``."""
        if not self.allowed_actions:
            raise ValueError("validation_llm.allowed_actions must not be empty")
        if self.default_action not in self.allowed_actions:
            raise ValueError("validation_llm.default_action must be in allowed_actions")
        return self


class ReflectionCfg(_Strict):
    """Quality thresholds and retry cap for RAG answer reflection scoring."""

    enabled: bool
    faithfulness_min: float = Field(ge=0, le=1)
    answer_relevancy_min: float = Field(ge=0, le=1)
    context_relevance_min: float = Field(ge=0, le=1)
    overall_avg_min: float = Field(default=0.70, ge=0, le=1)
    max_attempts: int = Field(ge=1, le=5)


class RagCfg(_Strict):
    """Chunking, retrieval, reranking, caching, SQL limits, and reflection settings for RAG."""

    chunk_size: int = Field(gt=50)
    chunk_overlap: int = Field(ge=0)
    top_k: int = Field(ge=1, le=100)
    rerank_top_n: int = Field(ge=1)
    hybrid_search: bool = True
    min_dense_score: float = Field(default=0.20, ge=0, le=1)
    min_rerank_score: float = Field(default=0.15, ge=0, le=1)
    hybrid_sql_context: bool = True
    max_context_chunks_per_invoice: int = Field(default=3, ge=1, le=20)
    cache_ttl_seconds: int = Field(ge=0)
    max_question_chars: int = Field(ge=10)
    sql_max_rows: int = Field(ge=1, le=10_000)
    reflection: ReflectionCfg

    @model_validator(mode="after")
    def _consistent(self) -> RagCfg:
        """Verify chunk overlap is smaller than chunk size and ``rerank_top_n <= top_k``."""
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("rag.chunk_overlap must be < rag.chunk_size")
        if self.rerank_top_n > self.top_k:
            raise ValueError("rag.rerank_top_n must be <= rag.top_k")
        return self


class EmailIngestionCfg(_Strict):
    """Qualification, attachment filtering, cache TTL, and retry backoff settings for email ingestion."""

    intake_mode: str = Field(default="fast", pattern=r"^(fast|llm)$")
    qualification_mode: str = Field(default="standard", pattern=r"^(standard|strict)$")
    min_inline_image_bytes: int = Field(default=15360, ge=0, le=10_485_760)
    max_body_chars: int = Field(default=30000, ge=500, le=500_000)
    precomputed_cache_ttl_seconds: int = Field(default=600, ge=0, le=86400)
    retry_base_backoff_seconds: int = Field(default=30, ge=1, le=3600)
    retry_max_backoff_seconds: int = Field(default=3600, ge=10, le=86400)
    ignore_auto_submitted: bool = True

    @model_validator(mode="after")
    def _backoff_order(self) -> EmailIngestionCfg:
        """Ensure maximum retry backoff is at least the base retry backoff."""
        if self.retry_max_backoff_seconds < self.retry_base_backoff_seconds:
            raise ValueError("email_ingestion.retry_max_backoff_seconds must be >= retry_base_backoff_seconds")
        return self


class GuardrailsLakeraCfg(_Strict):
    """Lakera Guard v2 prompt-attack screening configuration."""

    enabled: bool = True
    timeout_seconds: float = Field(default=1.5, gt=0.1, le=15.0)
    block_on_categories: list[str] = Field(default_factory=lambda: ["prompt_attack", "moderated_content"])
    min_detection_level: Literal[
        "l1_confident",
        "l2_very_likely",
        "l3_likely",
        "l4_less_likely",
        "l5_unlikely",
    ] = "l3_likely"


class GuardrailsInvisibleTextCfg(_Strict):
    """Hidden Unicode and control-character detection thresholds."""

    enabled: bool = True
    flag_threshold: int = Field(default=3, ge=1, le=1000)


class GuardrailsPiiCfg(_Strict):
    """PII masking mode and entity list for prompts and model outputs."""

    mode: Literal["off", "log", "mask_output", "mask_prompt_and_output"] = "mask_output"
    entities: list[str] = Field(
        default_factory=lambda: [
            "iban",
            "bank_account",
            "credit_card",
            "ssn",
            "email_address",
            "phone_number",
        ]
    )
    allow_business_ids: bool = True


class GuardrailsSecretsCfg(_Strict):
    """Secret and credential redaction toggles for prompts and outputs."""

    enabled: bool = True
    redact_prompts: bool = True
    redact_outputs: bool = True


class GuardrailsTopicalCfg(_Strict):
    """Toggle for topical scope enforcement on audit chat queries."""

    enabled: bool = True


class GuardrailsGroundingCfg(_Strict):
    """Financial grounding verification settings for generated answers."""

    enabled: bool = True
    strict_fail_to_retry: bool = True


class GuardrailsTranslationFidelityCfg(_Strict):
    """Toggle for verifying numeric and entity fidelity after invoice translation."""

    enabled: bool = True


class GuardrailsTokenLimitsCfg(_Strict):
    """Character and output token budgets enforced by input/output guardrails."""

    max_input_chars_default: int = Field(default=24000, ge=1000, le=500_000)
    max_input_chars_query: int = Field(default=16000, ge=1000, le=200_000)
    max_output_tokens_default: int = Field(default=4096, ge=128, le=32768)


class GuardrailsCfg(_Strict):
    """Aggregate guardrail policy tree loaded from ``pipeline.yaml``."""

    enabled: bool = True
    policy_version: str = Field(default="v1", min_length=1, max_length=32)
    cache_ttl_seconds: int = Field(default=3600, ge=0, le=86400 * 7)
    lakera: GuardrailsLakeraCfg = Field(default_factory=GuardrailsLakeraCfg)
    invisible_text: GuardrailsInvisibleTextCfg = Field(default_factory=GuardrailsInvisibleTextCfg)
    pii: GuardrailsPiiCfg = Field(default_factory=GuardrailsPiiCfg)
    secrets: GuardrailsSecretsCfg = Field(default_factory=GuardrailsSecretsCfg)
    topical_chat: GuardrailsTopicalCfg = Field(default_factory=GuardrailsTopicalCfg)
    financial_grounding: GuardrailsGroundingCfg = Field(default_factory=GuardrailsGroundingCfg)
    translation_fidelity: GuardrailsTranslationFidelityCfg = Field(default_factory=GuardrailsTranslationFidelityCfg)
    token_limits: GuardrailsTokenLimitsCfg = Field(default_factory=GuardrailsTokenLimitsCfg)


class Pipeline(_Strict):
    """Root validated schema for ``config/pipeline.yaml``."""

    review: ReviewCfg
    check_actions: dict[str, Action]
    arithmetic_abs_tolerance: Decimal = Field(ge=0)
    ocr: OcrCfg
    language: LanguageCfg
    vendor_name_min_similarity: float = Field(ge=0, le=1)
    validation_llm: ValidationLlmCfg = Field(default_factory=ValidationLlmCfg)
    email_ingestion: EmailIngestionCfg = Field(default_factory=EmailIngestionCfg)
    rag: RagCfg
    guardrails: GuardrailsCfg = Field(default_factory=GuardrailsCfg)

    def action_for(self, check_code: str) -> Action:
        """Unknown checks default to manual_review (fail safe)."""
        return self.check_actions.get(check_code, Action.MANUAL_REVIEW)


# ---------------------------------------------------------------- helpers
def deviation_pct(invoice_value: Decimal, reference: Decimal) -> Decimal:
    """Signed % deviation of invoice_value from reference. reference 0 -> 0 or 100."""
    if reference == 0:
        return Decimal(0) if invoice_value == 0 else Decimal(100)
    return ((invoice_value - reference) / abs(reference) * Decimal(100)).quantize(Decimal("0.0001"))


def _load(path: Path) -> dict:
    """Read a UTF-8 YAML file and return its root mapping (or an empty dict if empty)."""
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_rules_from(path: Path) -> Rules:
    """Parse and validate a ``Rules`` model from an explicit YAML file path."""
    return Rules.model_validate(_load(path))


def load_pipeline_from(path: Path) -> Pipeline:
    """Parse and validate a ``Pipeline`` model from an explicit YAML file path."""
    return Pipeline.model_validate(_load(path))


@lru_cache
def load_rules_local() -> Rules:
    """Load and cache ``rules.yaml`` directly from the configured ``CONFIG_DIR``."""
    from config.config import get_settings

    return load_rules_from(get_settings().rules_path)


@lru_cache
def load_pipeline_local() -> Pipeline:
    """Load and cache ``pipeline.yaml`` directly from the configured ``CONFIG_DIR``."""
    from config.config import get_settings

    return load_pipeline_from(get_settings().pipeline_path)


def load_rules() -> Rules:
    """Return active ``Rules`` (cached local YAML; use ``load_rules_via_mcp`` for MCP resource reads)."""
    return load_rules_local()


load_rules.cache_clear = load_rules_local.cache_clear  # type: ignore[attr-defined]
load_rules.cache_info = load_rules_local.cache_info  # type: ignore[attr-defined]


def load_pipeline() -> Pipeline:
    """Return active ``Pipeline`` (cached local YAML; use ``load_pipeline_via_mcp`` for MCP resource reads)."""
    return load_pipeline_local()


load_pipeline.cache_clear = load_pipeline_local.cache_clear  # type: ignore[attr-defined]
load_pipeline.cache_info = load_pipeline_local.cache_info  # type: ignore[attr-defined]


def load_rules_via_mcp(
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
) -> Rules:
    """Read active ``rules.yaml`` through ``mcp-validation`` resource ``audit://config/rules``."""
    from config.config import get_settings
    from integrations import mcp_client

    if not get_settings().MCP_ENABLED:
        return load_rules_local()
    data = mcp_client.read_json_resource(
        "validation",
        "audit://config/rules",
        agent_role=agent_role,
        context=context,
    )
    return Rules.model_validate(data)


async def aload_rules_via_mcp(
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
) -> Rules:
    """Async variant of ``load_rules_via_mcp`` reading ``audit://config/rules``."""
    from config.config import get_settings
    from integrations import mcp_client

    if not get_settings().MCP_ENABLED:
        return load_rules_local()
    data = await mcp_client.aread_json_resource(
        "validation",
        "audit://config/rules",
        agent_role=agent_role,
        context=context,
    )
    return Rules.model_validate(data)


def load_pipeline_via_mcp(
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
) -> Pipeline:
    """Read active ``pipeline.yaml`` through ``mcp-validation`` resource ``audit://config/pipeline``."""
    from config.config import get_settings
    from integrations import mcp_client

    if not get_settings().MCP_ENABLED:
        return load_pipeline_local()
    data = mcp_client.read_json_resource(
        "validation",
        "audit://config/pipeline",
        agent_role=agent_role,
        context=context,
    )
    return Pipeline.model_validate(data)


async def aload_pipeline_via_mcp(
    *,
    agent_role: str | None = None,
    context: dict[str, Any] | None = None,
) -> Pipeline:
    """Async variant of ``load_pipeline_via_mcp`` reading ``audit://config/pipeline``."""
    from config.config import get_settings
    from integrations import mcp_client

    if not get_settings().MCP_ENABLED:
        return load_pipeline_local()
    data = await mcp_client.aread_json_resource(
        "validation",
        "audit://config/pipeline",
        agent_role=agent_role,
        context=context,
    )
    return Pipeline.model_validate(data)
