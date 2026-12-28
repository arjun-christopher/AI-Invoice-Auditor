"""Unit tests for YAML agent personas and prompt templates.

Verifies:
  1. All 11 expected YAML persona files exist in config/personas/ (no .md files).
  2. Every YAML file loads and validates into a frozen Persona model.
  3. Persona.system_prompt() renders all required sections cleanly.
  4. Each persona includes its key project-specific domain guardrails.
  5. Loader caching and error handling (missing file, bad YAML, missing keys).
  6. All Jinja prompt templates render cleanly under StrictUndefined without
     any leftover inline {{ persona }} placeholders.

Grouped log output: tests/unit/test_personas.log
"""
from __future__ import annotations

import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from config import prompts
from config.config import get_settings
from tests.log_helper import capture_logs_to, preview

log = logging.getLogger("test_personas")

EXPECTED_PERSONAS = [
    "translator",
    "invoice_parser",
    "data_validator",
    "business_validator",
    "report_summarizer",
    "query_router",
    "sql_analyst",
    "sql_answer_analyst",
    "rag_auditor",
    "query_rewriter",
    "reflection_judge",
]

# Project-specific keywords that must appear in each rendered persona system prompt.
DOMAIN_GUARDRAILS: dict[str, list[str]] = {
    "translator": ["0.95", "PO-", "SKU-", "GmbH", "JSON"],
    "invoice_parser": ["null", "invalid_data_type", "vendor_name", "line_items", "JSON"],
    "data_validator": ["rules.yaml", "llm_", "manual_review", "reject", "JSON"],
    "business_validator": ["mock-erp", "erp_snapshot", "llm_", "manual_review", "JSON"],
    "report_summarizer": ["120 words", "plain prose", "approve", "manual_review", "reject"],
    "query_router": ["sql", "rag", "JSON"],
    "sql_analyst": ["audit.v_invoice_summary", "audit.discrepancies", "SELECT", "erp", "JSON"],
    "sql_answer_analyst": ["no matching invoices", "two decimal", "1–4", "max_rows"],
    "rag_auditor": ["invoice number", "250-word", "entity separation", "fallback", "Qdrant"],
    "query_rewriter": ["Qdrant", "RE-2025-004", "PO-1004", "discrepancy", "JSON"],
    "reflection_judge": ["RAGAS", "faithfulness", "JSON schema"],
}


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture test and config logger output into a per-module log file for this suite."""
    with capture_logs_to(__file__, logger_names=("test_personas", "config")) as path:
        log.info("=== START: Persona YAML & Prompt Template Unit Tests ===")
        yield path
        log.info("=== END: Persona YAML & Prompt Template Unit Tests ===")


def test_persona_directory_contains_only_expected_yaml_files():
    """Verify ``personas_dir`` contains exactly the 11 expected ``.yaml`` files and no ``.md`` files."""
    personas_dir = get_settings().personas_dir
    yaml_names = sorted(p.stem for p in personas_dir.glob("*.yaml"))
    md_files = list(personas_dir.glob("*.md"))

    log.info("Checked personas_dir=%s | found %d YAML files, %d MD files", personas_dir, len(yaml_names), len(md_files))
    log.info("YAML personas discovered: %s", ", ".join(yaml_names))

    assert md_files == [], f"Unexpected markdown persona files remain: {md_files}"
    assert yaml_names == sorted(EXPECTED_PERSONAS)
    log.info("PASS: Exact %d YAML persona files present with zero leftover .md files", len(EXPECTED_PERSONAS))


@pytest.mark.parametrize("persona_name", EXPECTED_PERSONAS)
def test_load_and_render_persona_yaml(persona_name: str):
    """Validate schema fields, rendered sections, immutability, and guardrails for one persona.

    Loads ``persona_name`` from YAML into a frozen ``Persona`` model, checks required prompt
    headings, asserts attribute mutation raises ``ValidationError``, and verifies every
    domain-specific keyword listed in ``DOMAIN_GUARDRAILS`` appears in the rendered text.
    """
    p = prompts.load_persona(persona_name)
    rendered = prompts.persona(persona_name)

    log.info(
        "Loaded persona='%s' | name='%s' | goals=%d | guidelines=%d | prompt_chars=%d",
        persona_name, p.name, len(p.goals), len(p.guidelines), len(rendered),
    )
    log.info("  role: %s", p.role)
    log.info("  system_prompt preview: %s", preview(rendered, 160))

    assert isinstance(p, prompts.Persona)
    assert p.name.strip()
    assert p.role.strip()
    assert p.description.strip()
    assert len(p.goals) >= 2
    assert len(p.guidelines) >= 3
    assert p.tone.strip()

    assert rendered.startswith(f"You are {p.name}, {p.role}.")
    assert "Your goals:" in rendered
    assert "Guidelines you must always follow:" in rendered
    assert "Tone:" in rendered

    # Frozen model cannot be mutated accidentally at runtime.
    with pytest.raises(ValidationError):
        p.name = "mutated"  # type: ignore[misc]

    for keyword in DOMAIN_GUARDRAILS[persona_name]:
        assert keyword.lower() in rendered.lower(), (
            f"Expected domain guardrail {keyword!r} in persona {persona_name!r}"
        )
    log.info("PASS: persona='%s' validated (schema, sections, immutability, %d domain guardrails)",
             persona_name, len(DOMAIN_GUARDRAILS[persona_name]))


def test_persona_loader_caches_results():
    """Verify ``load_persona()`` and ``persona()`` return identical cached objects on repeat calls."""
    first_model = prompts.load_persona("translator")
    second_model = prompts.load_persona("translator")
    first_text = prompts.persona("translator")
    second_text = prompts.persona("translator")

    assert first_model is second_model
    assert first_text is second_text
    log.info("PASS: load_persona() and persona() cache instances cleanly via lru_cache")


def test_persona_loader_error_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify loader error paths for missing files, non-mapping YAML, and missing required keys.

    Points ``CONFIG_DIR`` to a temporary directory, clears LRU caches before and after, and
    asserts ``FileNotFoundError``, ``ValueError``, and ``ValidationError`` are raised as expected.
    """
    settings = get_settings()
    bad_dir = tmp_path / "personas"
    bad_dir.mkdir()
    monkeypatch.setattr(settings, "CONFIG_DIR", tmp_path)
    prompts.load_persona.cache_clear()
    prompts.persona.cache_clear()

    try:
        # 1. Missing YAML file
        with pytest.raises(FileNotFoundError, match="Persona file not found"):
            prompts.persona("does_not_exist")
        log.info("Verified FileNotFoundError on missing persona file")

        # 2. Non-mapping YAML content (e.g. a plain list)
        (bad_dir / "not_a_map.yaml").write_text("- item1\n- item2\n", encoding="utf-8")
        with pytest.raises(ValueError, match="YAML mapping"):
            prompts.load_persona("not_a_map")
        log.info("Verified ValueError on non-mapping YAML persona file")

        # 3. Missing required fields (role missing)
        (bad_dir / "incomplete.yaml").write_text('name: "Only Name"\n', encoding="utf-8")
        with pytest.raises(ValidationError):
            prompts.load_persona("incomplete")
        log.info("Verified ValidationError on persona YAML missing required 'role' key")
    finally:
        prompts.load_persona.cache_clear()
        prompts.persona.cache_clear()

    log.info("PASS: All persona loader error paths behave cleanly")


def test_prompt_templates_render_without_inline_persona():
    """Verify no prompt markdown retains ``{{ persona }}`` and all 11 templates render cleanly.

    Scans every ``.md`` template in ``prompts_dir`` for stale inline persona placeholders,
    then renders each template with representative arguments under Jinja ``StrictUndefined``.
    """
    prompts_dir = get_settings().prompts_dir
    for md_path in sorted(prompts_dir.glob("*.md")):
        raw = md_path.read_text(encoding="utf-8")
        assert "{{ persona }}" not in raw, f"Stale inline {{{{ persona }}}} in {md_path.name}"

    rendered_samples = {
        "translation": prompts.render("translation", source_language="German", text="Rechnung Nr. RE-1"),
        "invoice_parsing": prompts.render("invoice_parsing", output_shape="{}", text="Invoice RE-1"),
        "data_validation": prompts.render(
            "data_validation",
            rules_summary="{}",
            deterministic_findings="[]",
            invoice_json="{}",
            english_text="Invoice RE-2025-004",
            allowed_actions="info, flag, manual_review",
            max_findings=5,
        ),
        "business_validation": prompts.render(
            "business_validation",
            tolerances_summary="{}",
            deterministic_findings="[]",
            invoice_json="{}",
            erp_snapshot_json="{}",
            allowed_actions="info, flag, manual_review",
            max_findings=5,
        ),
        "report_summary": prompts.render(
            "report_summary",
            invoice_no="RE-2025-004",
            vendor_name="HafenLogistik GmbH",
            recommendation="approve",
            reasons="no discrepancies",
            discrepancies="[]",
        ),
        "query_router": prompts.render("query_router", question="How many invoices were approved?"),
        "sql_generation": prompts.render(
            "sql_generation",
            schema="- audit.v_invoice_summary: invoice_id, status",
            max_rows=50,
            today="2026-11-19",
            invoice_id=None,
            question="Count approved invoices",
        ),
        "sql_answer": prompts.render(
            "sql_answer",
            sql="SELECT count(*) FROM audit.v_invoice_summary",
            max_rows=50,
            rows='[{"count": 3}]',
            question="How many invoices?",
        ),
        "rag_answer": prompts.render(
            "rag_answer",
            context="[1] (invoice RE-2025-004, report)\nApproved.",
            question="What happened to RE-2025-004?",
        ),
        "query_rewrite": prompts.render(
            "query_rewrite",
            question="Why flagged?",
            previous_query="flagged",
        ),
        "query_contextualize": prompts.render(
            "query_contextualize",
            history="User: List approved invoices\nAssistant: FAC-2025-003 and RE-2025-004.",
            question="Give me line items for all of them",
        ),
    }

    for name, text in rendered_samples.items():
        assert text.strip()
        log.info("Rendered template='%s.md' (%d chars) | preview: %s", name, len(text), preview(text, 100))

    log.info("PASS: All %d prompt templates render cleanly without inline persona duplication", len(rendered_samples))
