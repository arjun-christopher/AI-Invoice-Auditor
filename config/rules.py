"""Loads config/rules.yaml (the provided business rules, used as-is) and
config/pipeline.yaml (our pipeline settings). Both are validated at startup.
"""
from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agents.domain import Action


# ---------------------------------------------------------------- rules.yaml
class RequiredFields(BaseModel):
    header: list[str]
    line_item: list[str]


class Tolerances(BaseModel):
    price_difference_percent: Decimal = Field(ge=0)
    quantity_difference_percent: Decimal = Field(ge=0)
    tax_difference_percent: Decimal = Field(ge=0)


class ValidationPolicies(BaseModel):
    missing_field_action: Action
    total_mismatch_action: Action
    invalid_currency_action: Action
    auto_approve_confidence_threshold: float = Field(ge=0, le=1)


class Reporting(BaseModel):
    include_translation_confidence: bool = True
    include_discrepancy_summary: bool = True
    report_format: str = "HTML"
    output_dir: str | None = None    # ignored: reports go to the REPORTS_DIR volume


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
    def _upper(self) -> "Rules":
        self.accepted_currencies = [c.upper() for c in self.accepted_currencies]
        self.currency_symbol_map = {k: v.upper() for k, v in self.currency_symbol_map.items()}
        return self


# ---------------------------------------------------------------- pipeline.yaml
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReviewCfg(_Strict):
    max_review_cycles: int = Field(ge=0, le=20)


class OcrCfg(_Strict):
    min_confidence: float = Field(ge=0, le=100)


class LanguageCfg(_Strict):
    english_min_confidence: float = Field(ge=0, le=1)


class ValidationLlmCfg(_Strict):
    enabled: bool = True
    max_findings: int = Field(5, ge=0, le=20)
    max_text_chars: int = Field(6000, ge=500, le=30000)
    default_action: Action = Action.FLAG
    allowed_actions: list[Action] = Field(
        default_factory=lambda: [Action.INFO, Action.FLAG, Action.MANUAL_REVIEW]
    )

    @model_validator(mode="after")
    def _consistent(self) -> "ValidationLlmCfg":
        if not self.allowed_actions:
            raise ValueError("validation_llm.allowed_actions must not be empty")
        if self.default_action not in self.allowed_actions:
            raise ValueError("validation_llm.default_action must be in allowed_actions")
        return self


class ReflectionCfg(_Strict):
    enabled: bool
    faithfulness_min: float = Field(ge=0, le=1)
    answer_relevancy_min: float = Field(ge=0, le=1)
    context_relevance_min: float = Field(ge=0, le=1)
    max_attempts: int = Field(ge=1, le=5)


class RagCfg(_Strict):
    chunk_size: int = Field(gt=50)
    chunk_overlap: int = Field(ge=0)
    top_k: int = Field(ge=1, le=100)
    rerank_top_n: int = Field(ge=1)
    hybrid_search: bool = True
    min_dense_score: float = Field(0.20, ge=0, le=1)
    min_rerank_score: float = Field(0.15, ge=0, le=1)
    hybrid_sql_context: bool = True
    max_context_chunks_per_invoice: int = Field(3, ge=1, le=20)
    cache_ttl_seconds: int = Field(ge=0)
    max_question_chars: int = Field(ge=10)
    sql_max_rows: int = Field(ge=1, le=10_000)
    reflection: ReflectionCfg

    @model_validator(mode="after")
    def _consistent(self) -> "RagCfg":
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("rag.chunk_overlap must be < rag.chunk_size")
        if self.rerank_top_n > self.top_k:
            raise ValueError("rag.rerank_top_n must be <= rag.top_k")
        return self


class Pipeline(_Strict):
    review: ReviewCfg
    check_actions: dict[str, Action]
    arithmetic_abs_tolerance: Decimal = Field(ge=0)
    ocr: OcrCfg
    language: LanguageCfg
    vendor_name_min_similarity: float = Field(ge=0, le=1)
    validation_llm: ValidationLlmCfg = Field(default_factory=ValidationLlmCfg)
    rag: RagCfg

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
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_rules_from(path: Path) -> Rules:
    return Rules.model_validate(_load(path))


def load_pipeline_from(path: Path) -> Pipeline:
    return Pipeline.model_validate(_load(path))


@lru_cache
def load_rules() -> Rules:
    from config.config import get_settings
    return load_rules_from(get_settings().rules_path)


@lru_cache
def load_pipeline() -> Pipeline:
    from config.config import get_settings
    return load_pipeline_from(get_settings().pipeline_path)
