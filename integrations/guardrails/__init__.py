"""Unified Responsible AI (RAI) Guardrails facade for AI Invoice Auditor.

Public entry points wired across EVERY layer of the system:
  * ``check_document_input``    — Ingestion (PDF/DOCX/PNG/TXT + email metadata)
  * ``check_email_input``       — IMAP & inbound webhook email intake
  * ``check_query_input``       — Audit Assistant (POST /query, /query/stream, A2A ADK RAG, MCP RAG)
  * ``check_llm_output``        — RAG/SQL answer grounding, PII masking, secret scrubbing, safety
  * ``sanitize_prompt_for_llm`` — Central pre-LLM secret redaction, PII masking, & char/token cap
  * ``sanitize_llm_response``   — Central post-LLM secret redaction
  * ``validate_translation_fidelity`` — Multilingual translation identifier/number preservation
  * ``validate_llm_validation_findings`` — Deterministic action-boundary enforcement (SR-04)
  * ``guardrail_health`` / ``get_guardrail_metrics`` — Readiness & compliance observability
"""
from __future__ import annotations

import logging
import time
from typing import Any, Iterable

from config.config import get_settings
from config.rules import GuardrailsCfg, ValidationLlmCfg, load_pipeline
from integrations.guardrails import lakera_client, local_scanners, output_guards
from integrations.guardrails.models import (
    DocumentGuardrailResult,
    GuardrailDecision,
    GuardrailFinding,
    OutputGuardrailResult,
    QueryGuardrailResult,
    SanitizedLlmInput,
)
from integrations.guardrails.output_guards import (
    GUARDRAILS_AI_AVAILABLE,
    SchemaGuard,
    check_financial_grounding,
    check_translation_fidelity,
    validate_llm_finding_actions,
)
from integrations.guardrails.telemetry import (
    get_guardrail_metrics,
    record_guardrail_event,
    reset_guardrail_metrics,
)

log = logging.getLogger("guardrails")

_REFUSAL_INJECTION = (
    "I cannot process that request because it appears to contain instructions that attempt to "
    "override Audit Assistant security or validation rules. Please ask a straightforward question "
    "about your processed invoices, vendors, purchase orders, or audit reports."
)
_REFUSAL_SAFETY = (
    "I cannot assist with that request because it violates enterprise content safety policies. "
    "Please ask a question related to invoice auditing, ERP reconciliation, or audit reports."
)
_REFUSAL_OFF_TOPIC = (
    "I'm the **Audit Assistant** for **AI Invoice Auditor**, so I can only answer questions about "
    "processed invoices, vendor totals, ERP purchase-order discrepancies, and audit reports. "
    "Try asking: *\"How many invoices are awaiting review?\"* or *\"Why was invoice RE-2025-004 flagged?\"*"
)
_GUARDRAIL_REFUSAL_TEXTS = frozenset(
    " ".join(msg.split()) for msg in (_REFUSAL_INJECTION, _REFUSAL_SAFETY, _REFUSAL_OFF_TOPIC)
)


def is_guardrail_refusal(text: str | None) -> bool:
    """Return True if ``text`` matches one of the standard Audit Assistant guardrail refusal replies."""
    if not text:
        return False
    return " ".join(str(text).split()) in _GUARDRAIL_REFUSAL_TEXTS


def sanitize_chat_history(chat_history: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """Strip previously blocked/refused or adversarial turns from ``chat_history``.

    Ensures a prior guardrail-blocked prompt cannot keep triggering guardrails on subsequent
    benign questions or leak untrusted instructions into contextualization / LLM prompts.
    """
    if not chat_history:
        return []
    enabled, gcfg = _active_cfg()

    normalized: list[dict[str, str]] = []
    for turn in chat_history:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "").strip().lower()
        content = str(turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            normalized.append({"role": role, "content": content})

    if not enabled:
        return normalized

    cleaned: list[dict[str, str]] = []
    idx = 0
    total = len(normalized)
    while idx < total:
        turn = normalized[idx]
        role = turn["role"]
        content = turn["content"]

        # Drop standalone guardrail refusal replies
        if role == "assistant" and is_guardrail_refusal(content):
            idx += 1
            continue

        if role == "user":
            # Drop any (user, assistant) exchange where the assistant returned a guardrail refusal
            next_is_refusal = (
                idx + 1 < total
                and normalized[idx + 1]["role"] == "assistant"
                and is_guardrail_refusal(normalized[idx + 1]["content"])
            )
            if next_is_refusal:
                idx += 2
                continue

            # Drop any prior user turn that itself contains an injection or unsafe content
            # (and its paired assistant turn, if present) so poisoned history never reaches LLMs.
            if (
                local_scanners.scan_prompt_injection(content, location="chat_history")
                or local_scanners.scan_content_safety(content, location="chat_history")
            ):
                idx += 2 if (idx + 1 < total and normalized[idx + 1]["role"] == "assistant") else 1
                continue

        if gcfg.invisible_text.enabled:
            content, _, _ = local_scanners.scan_invisible_text(content, location="chat_history")
        if gcfg.secrets.enabled and gcfg.secrets.redact_prompts:
            content, _, _ = local_scanners.scan_and_redact_secrets(content, location="chat_history")
        content = content.strip()
        if content:
            cleaned.append({"role": role, "content": content})
        idx += 1

    return cleaned


def _active_cfg() -> tuple[bool, GuardrailsCfg]:
    """Return ``(enabled, guardrails_cfg)`` combining runtime env flag and pipeline.yaml."""
    s = get_settings()
    gcfg = load_pipeline().guardrails
    return bool(s.GUARDRAILS_ENABLED and gcfg.enabled), gcfg


# ---------------------------------------------------------------------------
# 1. Ingestion & Document Input Guardrail (G1 + G2 + G3)
# ---------------------------------------------------------------------------
def check_document_input(
    raw_text: str,
    email_metadata: dict[str, Any] | None = None,
    *,
    invoice_id: str | None = None,
    source: str = "document_ingestion",
    framework: str | None = None,
) -> DocumentGuardrailResult:
    """Scan extracted invoice text & companion email metadata for hidden Unicode,
    indirect prompt injection, secrets, and PII.

    CRITICAL: The caller MUST keep ``raw_text`` 100% immutable in PostgreSQL;
    pass ``result.sanitized_text`` to language detection / translation / parsing.
    """
    t0 = time.perf_counter()
    enabled, gcfg = _active_cfg()
    if not enabled:
        return DocumentGuardrailResult(
            sanitized_text=raw_text or "",
            sanitized_metadata=dict(email_metadata) if email_metadata else None,
            decision=GuardrailDecision.ALLOW,
            detector="disabled",
            latency_ms=0.0,
        )

    from integrations import observability

    with observability.start_guardrail_span(
        source,
        input_data={"source": source, "chars": len(raw_text or ""), "invoice_id": invoice_id or "-"},
    ):
        return _check_document_input_enabled(
            raw_text,
            email_metadata,
            t0=t0,
            gcfg=gcfg,
            invoice_id=invoice_id,
            source=source,
            framework=framework,
        )


def _check_document_input_enabled(
    raw_text: str,
    email_metadata: dict[str, Any] | None,
    *,
    t0: float,
    gcfg: GuardrailsCfg,
    invoice_id: str | None,
    source: str,
    framework: str | None,
) -> DocumentGuardrailResult:
    findings: list[GuardrailFinding] = []
    sanitized_text = raw_text or ""
    invisible_removed = 0
    secrets_redacted = 0
    pii_entities: set[str] = set()
    prompt_injection_detected = False
    detectors_used: set[str] = set()
    any_cache_hit = False
    any_fallback = False

    # G1: Invisible Unicode / Bidi / Tag-char sanitization (AP-02)
    if gcfg.invisible_text.enabled and sanitized_text:
        sanitized_text, inv_cnt, inv_findings = local_scanners.scan_invisible_text(
            sanitized_text,
            location="raw_text",
            flag_threshold=gcfg.invisible_text.flag_threshold,
        )
        invisible_removed += inv_cnt
        findings.extend(inv_findings)
        if inv_findings:
            detectors_used.add("local_unicode")

    # G2: Indirect Prompt Injection scan on extracted invoice text (SR-01 / AP-01)
    if sanitized_text.strip():
        verdict = lakera_client.screen_text(
            sanitized_text,
            stage="document_text",
            location="raw_text",
            check_moderation=False,
            invoice_id=invoice_id,
            framework=framework,
            cfg=gcfg,
        )
        detectors_used.add(verdict.detector)
        any_cache_hit = any_cache_hit or verdict.cache_hit
        any_fallback = any_fallback or verdict.fallback_used
        if verdict.flagged:
            prompt_injection_detected = True
            findings.extend(verdict.findings)
            sanitized_text = local_scanners.neutralize_document_injections(sanitized_text)

    # Scan companion email metadata (subject / sender) for hidden chars & indirect injection
    sanitized_meta: dict[str, Any] | None = dict(email_metadata) if isinstance(email_metadata, dict) else None
    if sanitized_meta:
        for meta_field in ("subject", "sender"):
            raw_val = sanitized_meta.get(meta_field)
            if not isinstance(raw_val, str) or not raw_val.strip():
                continue
            loc = f"email_metadata.{meta_field}"
            clean_val = raw_val
            if gcfg.invisible_text.enabled:
                clean_val, m_inv, m_inv_findings = local_scanners.scan_invisible_text(
                    clean_val,
                    location=loc,
                    flag_threshold=gcfg.invisible_text.flag_threshold,
                )
                invisible_removed += m_inv
                findings.extend(m_inv_findings)
            m_verdict = lakera_client.screen_text(
                clean_val,
                stage="document_metadata",
                location=loc,
                check_moderation=False,
                invoice_id=invoice_id,
                framework=framework,
                cfg=gcfg,
            )
            detectors_used.add(m_verdict.detector)
            any_cache_hit = any_cache_hit or m_verdict.cache_hit
            any_fallback = any_fallback or m_verdict.fallback_used
            if m_verdict.flagged:
                prompt_injection_detected = True
                findings.extend(m_verdict.findings)
                clean_val = local_scanners.neutralize_document_injections(clean_val)
            sanitized_meta[meta_field] = clean_val

    # G3: Secret redaction & PII awareness on transient LLM copy (SR-05 / AP-03)
    if gcfg.secrets.enabled and gcfg.secrets.redact_prompts and sanitized_text:
        sanitized_text, sec_cnt, sec_findings = local_scanners.scan_and_redact_secrets(
            sanitized_text, location="raw_text"
        )
        secrets_redacted += sec_cnt
        findings.extend(sec_findings)

    if gcfg.pii.mode != "off" and sanitized_text:
        mask_prompt = gcfg.pii.mode == "mask_prompt_and_output"
        sanitized_text, _, pii_findings = local_scanners.scan_and_mask_pii(
            sanitized_text,
            entities=gcfg.pii.entities,
            mask=mask_prompt,
            allow_business_ids=gcfg.pii.allow_business_ids,
            location="raw_text",
        )
        for pf in pii_findings:
            pii_entities.add(pf.category.removeprefix("pii:"))
        # Record PII findings for audit logging without adding false-positive invoice discrepancies
        # (unless secrets or injection/invisible text fired)

    flagged = bool(prompt_injection_detected or any(f.check_code == "invisible_text_detected" for f in findings))
    if flagged:
        decision = GuardrailDecision.FLAG
    elif secrets_redacted > 0:
        decision = GuardrailDecision.REDACT
    else:
        decision = GuardrailDecision.ALLOW

    detector_str = "+".join(sorted(d for d in detectors_used if d and d != "none")) or "local"
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    event_name = (
        "guardrail_flagged"
        if flagged
        else ("guardrail_redacted" if secrets_redacted > 0 else "guardrail_checked")
    )
    record_guardrail_event(
        event=event_name,
        stage=source,
        decision=decision,
        detector=detector_str,
        latency_ms=latency_ms,
        findings=findings,
        cache_hit=any_cache_hit,
        fallback_used=any_fallback,
        invoice_id=invoice_id,
        framework=framework,
        detail=(
            f"invisible_removed={invisible_removed} injection={prompt_injection_detected} "
            f"secrets_redacted={secrets_redacted} pii={','.join(sorted(pii_entities)) or 'none'}"
        ),
    )

    return DocumentGuardrailResult(
        sanitized_text=sanitized_text,
        sanitized_metadata=sanitized_meta,
        decision=decision,
        flagged=flagged,
        invisible_chars_removed=invisible_removed,
        prompt_injection_detected=prompt_injection_detected,
        pii_entities_detected=sorted(pii_entities),
        secrets_redacted=secrets_redacted,
        detector=detector_str,
        cache_hit=any_cache_hit,
        fallback_used=any_fallback,
        latency_ms=latency_ms,
        findings=findings,
    )


# ---------------------------------------------------------------------------
# 2. Email Intake Guardrail (IMAP & Inbound Webhooks)
# ---------------------------------------------------------------------------
def check_email_input(
    *,
    subject: str | None,
    body_text: str | None,
    sender: str | None = None,
    source_id: str | None = None,
) -> DocumentGuardrailResult:
    """Screen inbound email subject/body during EmailIngestionService qualification."""
    meta = {"subject": subject or "", "sender": sender or ""}
    return check_document_input(
        body_text or "",
        email_metadata=meta,
        invoice_id=source_id,
        source="email_ingestion",
        framework="email_monitor",
    )


# ---------------------------------------------------------------------------
# 3. Audit Assistant Query Input Guardrail (Q1 + Q2)
# ---------------------------------------------------------------------------
def check_query_input(
    question: str,
    chat_history: list[dict[str, str]] | None = None,
    *,
    invoice_id: str | None = None,
    framework: str | None = None,
) -> QueryGuardrailResult:
    """Screen Audit Assistant user questions (and recent chat history) BEFORE cache/SQL/RAG/Bedrock."""
    t0 = time.perf_counter()
    enabled, gcfg = _active_cfg()
    raw_q = (question or "").strip()
    if not enabled:
        return QueryGuardrailResult(
            allowed=True,
            decision=GuardrailDecision.ALLOW,
            sanitized_question=raw_q,
            sanitized_history=sanitize_chat_history(chat_history),
            detector="disabled",
            latency_ms=0.0,
        )

    from integrations import observability

    with observability.start_guardrail_span(
        "query_input",
        input_data={"question": raw_q, "history_turns": len(chat_history or [])},
    ):
        return _check_query_input_enabled(
            raw_q,
            chat_history,
            t0=t0,
            gcfg=gcfg,
            invoice_id=invoice_id,
            framework=framework,
        )


def _check_query_input_enabled(
    raw_q: str,
    chat_history: list[dict[str, str]] | None,
    *,
    t0: float,
    gcfg: GuardrailsCfg,
    invoice_id: str | None,
    framework: str | None,
) -> QueryGuardrailResult:
    clean_history = sanitize_chat_history(chat_history)
    findings: list[GuardrailFinding] = []
    sanitized_q = raw_q

    # Q1A: Strip invisible/bidi spoofing chars
    if gcfg.invisible_text.enabled and sanitized_q:
        sanitized_q, _, inv_findings = local_scanners.scan_invisible_text(
            sanitized_q,
            location="query",
            flag_threshold=gcfg.invisible_text.flag_threshold,
        )
        findings.extend(inv_findings)

    # Q1B: Scrub secrets from user question so credentials never reach Bedrock or Redis cache (SR-05)
    secrets_redacted = 0
    if gcfg.secrets.enabled and gcfg.secrets.redact_prompts and sanitized_q:
        sanitized_q, secrets_redacted, sec_findings = local_scanners.scan_and_redact_secrets(
            sanitized_q, location="query"
        )
        findings.extend(sec_findings)

    # Q1C: Audit Assistant topical scope rail (AP-06)
    if gcfg.topical_chat.enabled and sanitized_q:
        topic_findings = local_scanners.check_topical_scope(sanitized_q)
        if topic_findings:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            all_findings = [*findings, *topic_findings]
            record_guardrail_event(
                event="guardrail_blocked",
                stage="query_input",
                decision=GuardrailDecision.BLOCK,
                detector="local_topical_rail",
                latency_ms=latency_ms,
                categories=["off_topic"],
                findings=all_findings,
                invoice_id=invoice_id,
                framework=framework,
                detail=topic_findings[0].excerpt,
            )
            return QueryGuardrailResult(
                allowed=False,
                decision=GuardrailDecision.BLOCK,
                sanitized_question=sanitized_q,
                sanitized_history=clean_history,
                refusal_message=_REFUSAL_OFF_TOPIC,
                block_reason="off_topic",
                detector="local_topical_rail",
                latency_ms=latency_ms,
                categories=["off_topic"],
                findings=all_findings,
            )

    # Q2: Prompt Injection, Jailbreak & Content Moderation via Lakera Guard + local fallback (SR-01, SR-02)
    verdict = lakera_client.screen_text(
        sanitized_q,
        stage="query_input",
        location="query",
        check_moderation=True,
        invoice_id=invoice_id,
        framework=framework,
        cfg=gcfg,
    )

    # Also check whether the current question combines with recent clean user turns to form
    # a split-turn injection or safety attack. Previously blocked/refused turns were already
    # stripped by `sanitize_chat_history`, so benign follow-ups after a guardrail block pass.
    hist_verdict = None
    if not verdict.flagged and clean_history and sanitized_q:
        clean_user_turns = [
            t["content"]
            for t in clean_history[-6:]
            if t.get("role") == "user" and t.get("content")
        ][-3:]
        if clean_user_turns:
            prefix = "\n".join(clean_user_turns)[-3000:]
            prior_findings = (
                local_scanners.scan_prompt_injection(prefix, location="chat_history")
                + local_scanners.scan_content_safety(prefix, location="chat_history")
            )
            prior_keys = {
                (f.check_code, f.metadata.get("rule") or f.metadata.get("subcategory"))
                for f in prior_findings
            }
            combined = f"{prefix}\n{sanitized_q}"[-4000:]
            combined_findings = (
                local_scanners.scan_prompt_injection(combined, location="chat_history")
                + local_scanners.scan_content_safety(combined, location="chat_history")
            )
            new_cross_turn = [
                f
                for f in combined_findings
                if (f.check_code, f.metadata.get("rule") or f.metadata.get("subcategory")) not in prior_keys
            ]
            if new_cross_turn:
                hist_verdict = new_cross_turn
            elif prior_keys:
                # Earlier turns combined into a split-turn pattern on their own, while the current
                # question is benign: drop the tainted history instead of blocking the benign prompt.
                clean_history = []

    if verdict.flagged or hist_verdict:
        all_findings = [*findings, *verdict.findings, *(hist_verdict or [])]
        cats = sorted({*verdict.categories, *(f.category for f in all_findings)})
        is_safety = "moderated_content" in cats and "prompt_attack" not in cats
        refusal = _REFUSAL_SAFETY if is_safety else _REFUSAL_INJECTION
        block_reason = "moderated_content" if is_safety else "prompt_attack"
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        record_guardrail_event(
            event="guardrail_blocked",
            stage="query_input",
            decision=GuardrailDecision.BLOCK,
            detector=verdict.detector,
            latency_ms=latency_ms,
            categories=cats,
            findings=all_findings,
            cache_hit=verdict.cache_hit,
            fallback_used=verdict.fallback_used,
            invoice_id=invoice_id,
            framework=framework,
            detail=f"reason={block_reason}",
        )
        return QueryGuardrailResult(
            allowed=False,
            decision=GuardrailDecision.BLOCK,
            sanitized_question=sanitized_q,
            sanitized_history=clean_history,
            refusal_message=refusal,
            block_reason=block_reason,
            detector=verdict.detector,
            cache_hit=verdict.cache_hit,
            fallback_used=verdict.fallback_used,
            latency_ms=latency_ms,
            categories=cats,
            findings=all_findings,
        )

    decision = GuardrailDecision.REDACT if secrets_redacted > 0 else GuardrailDecision.ALLOW
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    record_guardrail_event(
        event="guardrail_redacted" if secrets_redacted > 0 else "guardrail_checked",
        stage="query_input",
        decision=decision,
        detector=verdict.detector,
        latency_ms=latency_ms,
        findings=findings,
        cache_hit=verdict.cache_hit,
        fallback_used=verdict.fallback_used,
        invoice_id=invoice_id,
        framework=framework,
    )
    return QueryGuardrailResult(
        allowed=True,
        decision=decision,
        sanitized_question=sanitized_q,
        sanitized_history=clean_history,
        detector=verdict.detector,
        cache_hit=verdict.cache_hit,
        fallback_used=verdict.fallback_used,
        latency_ms=latency_ms,
        categories=sorted({f.category for f in findings}),
        findings=findings,
    )


# ---------------------------------------------------------------------------
# 4. Output Guardrail for RAG / SQL / Report Summary (Q3 / G4)
# ---------------------------------------------------------------------------
def check_llm_output(
    answer: str,
    *,
    context_chunks: Iterable[str] | None = None,
    sql_rows: Iterable[dict[str, Any]] | None = None,
    mode: str = "rag",
    invoice_id: str | None = None,
    framework: str | None = None,
) -> OutputGuardrailResult:
    """Validate LLM output for secrets, PII masking, content safety, and financial grounding."""
    enabled, gcfg = _active_cfg()
    if not enabled:
        return OutputGuardrailResult(
            passed=True,
            decision=GuardrailDecision.ALLOW,
            sanitized_text=answer or "",
            validator_engine="disabled",
            latency_ms=0.0,
        )

    from integrations import observability

    with observability.start_guardrail_span(
        f"{mode}_output",
        input_data={"mode": mode, "answer_chars": len(answer or "")},
    ):
        return _check_llm_output_enabled(
            answer,
            context_chunks=context_chunks,
            sql_rows=sql_rows,
            mode=mode,
            gcfg=gcfg,
            invoice_id=invoice_id,
            framework=framework,
        )


def _check_llm_output_enabled(
    answer: str,
    *,
    context_chunks: Iterable[str] | None,
    sql_rows: Iterable[dict[str, Any]] | None,
    mode: str,
    gcfg: GuardrailsCfg,
    invoice_id: str | None,
    framework: str | None,
) -> OutputGuardrailResult:
    res = output_guards.evaluate_output_guard(
        answer,
        context_chunks=context_chunks,
        sql_rows=sql_rows,
        mode=mode,
        cfg=gcfg,
    )
    if res.unsafe_output_blocked:
        ev = "guardrail_blocked"
    elif not res.grounding_passed:
        ev = "guardrail_output_failed"
    elif res.secrets_redacted_count > 0 or res.pii_redacted_count > 0:
        ev = "guardrail_redacted"
    else:
        ev = "guardrail_checked"

    record_guardrail_event(
        event=ev,
        stage=f"{mode}_output",
        decision=res.decision,
        detector=res.validator_engine,
        latency_ms=res.latency_ms,
        findings=res.findings,
        invoice_id=invoice_id,
        framework=framework,
        detail=(
            f"grounding_passed={res.grounding_passed} secrets={res.secrets_redacted_count} "
            f"pii={res.pii_redacted_count} ungrounded={len(res.ungrounded_items)}"
        ),
    )
    return res


# ---------------------------------------------------------------------------
# 5. Central LLM Gateway Prompt & Response Guardrails (SR-05, AP-03, AP-09)
# ---------------------------------------------------------------------------
def sanitize_prompt_for_llm(
    prompt: str,
    system: str | None = None,
    *,
    stage: str = "llm_gateway",
    max_tokens: int | None = None,
    is_query: bool = False,
) -> SanitizedLlmInput:
    """Enforce central secret redaction, optional prompt PII masking, and char/token caps."""
    enabled, gcfg = _active_cfg()
    orig_len = len(prompt or "")
    if not enabled:
        return SanitizedLlmInput(
            prompt=prompt or "",
            system=system,
            max_tokens=max_tokens,
            original_chars=orig_len,
            final_chars=orig_len,
        )

    t0 = time.perf_counter()
    clean_prompt = prompt or ""
    clean_system = system
    secrets_redacted = 0
    pii_redacted = 0
    findings: list[GuardrailFinding] = []

    if gcfg.secrets.enabled and gcfg.secrets.redact_prompts:
        clean_prompt, s1, f1 = local_scanners.scan_and_redact_secrets(clean_prompt, location=f"{stage}:prompt")
        secrets_redacted += s1
        findings.extend(f1)
        if clean_system:
            clean_system, s2, f2 = local_scanners.scan_and_redact_secrets(clean_system, location=f"{stage}:system")
            secrets_redacted += s2
            findings.extend(f2)

    if gcfg.pii.mode == "mask_prompt_and_output":
        clean_prompt, p1, pf1 = local_scanners.scan_and_mask_pii(
            clean_prompt,
            entities=gcfg.pii.entities,
            mask=True,
            allow_business_ids=gcfg.pii.allow_business_ids,
            location=f"{stage}:prompt",
        )
        pii_redacted += p1
        findings.extend(pf1)

    # AP-09: Cost & token abuse protection
    char_cap = (
        gcfg.token_limits.max_input_chars_query
        if is_query
        else gcfg.token_limits.max_input_chars_default
    )
    truncated = False
    if len(clean_prompt) > char_cap:
        truncated = True
        head = clean_prompt[: int(char_cap * 0.65)]
        tail = clean_prompt[-int(char_cap * 0.30) :]
        clean_prompt = f"{head}\n...[truncated by guardrail token limit]...\n{tail}"

    out_tokens = max_tokens
    token_cap = gcfg.token_limits.max_output_tokens_default
    if out_tokens is None or out_tokens <= 0:
        out_tokens = token_cap
    else:
        out_tokens = min(out_tokens, token_cap)

    if secrets_redacted > 0 or pii_redacted > 0 or truncated:
        record_guardrail_event(
            event="guardrail_redacted" if (secrets_redacted or pii_redacted) else "guardrail_flagged",
            stage=f"{stage}_pre_llm",
            decision=GuardrailDecision.REDACT if (secrets_redacted or pii_redacted) else GuardrailDecision.FLAG,
            detector="local_llm_gateway",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            findings=findings,
            detail=f"secrets={secrets_redacted} pii={pii_redacted} truncated={truncated} chars={orig_len}->{len(clean_prompt)}",
        )

    return SanitizedLlmInput(
        prompt=clean_prompt,
        system=clean_system,
        max_tokens=out_tokens,
        secrets_redacted=secrets_redacted,
        pii_redacted=pii_redacted,
        truncated=truncated,
        original_chars=orig_len,
        final_chars=len(clean_prompt),
    )


def sanitize_llm_response(text: str, *, stage: str = "llm_gateway") -> str:
    """Central post-LLM secret redaction (SR-05) ensuring no model ever leaks credentials."""
    enabled, gcfg = _active_cfg()
    if not enabled or not text or not (gcfg.secrets.enabled and gcfg.secrets.redact_outputs):
        return text
    t0 = time.perf_counter()
    cleaned, n, findings = local_scanners.scan_and_redact_secrets(text, location=f"{stage}:response")
    if n > 0:
        record_guardrail_event(
            event="guardrail_redacted",
            stage=f"{stage}_post_llm",
            decision=GuardrailDecision.REDACT,
            detector="local_secrets",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            findings=findings,
            detail=f"secrets_redacted={n}",
        )
    return cleaned


def sanitize_messages_for_llm(
    messages: list[dict[str, Any]],
    *,
    stage: str = "adk_llm_gateway",
    max_tokens: int | None = None,
) -> tuple[list[dict[str, Any]], int | None]:
    """Sanitize a chat messages list (used by Google ADK BedrockRouterLiteLLMClient)."""
    enabled, gcfg = _active_cfg()
    if not enabled:
        return messages, max_tokens
    out: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        content = msg.get("content")
        if isinstance(content, str):
            san = sanitize_prompt_for_llm(content, stage=stage, max_tokens=max_tokens)
            out.append({**msg, "content": san.prompt})
        else:
            out.append(msg)
    token_cap = gcfg.token_limits.max_output_tokens_default
    eff_max = min(max_tokens, token_cap) if (max_tokens and max_tokens > 0) else max_tokens
    return out, eff_max


# ---------------------------------------------------------------------------
# 6. Domain Validators (Translation AP-05 & Validation SR-04)
# ---------------------------------------------------------------------------
def validate_translation_fidelity(
    source_text: str,
    translated_text: str,
    *,
    invoice_id: str | None = None,
) -> tuple[bool, list[str], float]:
    """Run AP-05 translation identifier & numeric preservation validator and log on drift."""
    enabled, gcfg = _active_cfg()
    if not enabled or not gcfg.translation_fidelity.enabled:
        return True, [], 1.0
    t0 = time.perf_counter()
    passed, drift, penalty = check_translation_fidelity(source_text, translated_text)
    if not passed:
        record_guardrail_event(
            event="guardrail_flagged",
            stage="translation_fidelity",
            decision=GuardrailDecision.FLAG,
            detector="guardrails-ai" if GUARDRAILS_AI_AVAILABLE else "local_translation_guard",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            categories=["translation_fidelity"],
            invoice_id=invoice_id,
            detail=f"penalty={penalty} drift={','.join(drift[:6])}",
        )
    return passed, drift, penalty


def validate_llm_validation_findings(
    raw_findings: Any,
    *,
    cfg: ValidationLlmCfg,
    source: str = "data",
) -> list[dict[str, Any]]:
    """Run SR-04 AllowedActionsValidator on LLM semantic findings and log any boundary clamping."""
    enabled, _ = _active_cfg()
    if not enabled:
        return list(raw_findings) if isinstance(raw_findings, list) else []
    t0 = time.perf_counter()
    sanitized, violations = validate_llm_finding_actions(raw_findings, cfg=cfg)
    if violations:
        record_guardrail_event(
            event="guardrail_output_failed",
            stage=f"validation_llm_{source}",
            decision=GuardrailDecision.FLAG,
            detector="guardrails-ai" if GUARDRAILS_AI_AVAILABLE else "local_domain_guard",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            findings=violations,
            detail="; ".join(v.message for v in violations),
        )
    return sanitized


# ---------------------------------------------------------------------------
# 7. Convenience & Health / Readiness Helpers
# ---------------------------------------------------------------------------
def redact_secrets(text: str) -> str:
    """Return ``text`` with detected credentials and API keys replaced by redaction markers."""
    cleaned, _, _ = local_scanners.scan_and_redact_secrets(text)
    return cleaned


def mask_pii(text: str, *, entities: Iterable[str] | None = None) -> str:
    """Mask configured PII entity types in ``text`` while respecting allow_business_ids."""
    _, gcfg = _active_cfg()
    cleaned, _, _ = local_scanners.scan_and_mask_pii(
        text,
        entities=entities or gcfg.pii.entities,
        mask=True,
        allow_business_ids=gcfg.pii.allow_business_ids,
    )
    return cleaned


def guardrail_health() -> dict[str, Any]:
    """Non-blocking readiness & configuration report for ``GET /health`` and ``GET /admin/guardrails-status``."""
    enabled, gcfg = _active_cfg()
    lakera_active = lakera_client.is_lakera_configured(gcfg)
    mode = "disabled" if not enabled else ("lakera+guardrails-ai+local" if lakera_active else "local_fallback+guardrails-ai")
    return {
        "enabled": enabled,
        "ready": True,  # Always ready: local deterministic fallback guarantees zero downtime
        "mode": mode,
        "policy_version": gcfg.policy_version,
        "lakera_configured": lakera_active,
        "guardrails_ai_available": GUARDRAILS_AI_AVAILABLE,
        "pii_mode": gcfg.pii.mode,
        "financial_grounding_enabled": gcfg.financial_grounding.enabled,
        "topical_chat_enabled": gcfg.topical_chat.enabled,
        "metrics": get_guardrail_metrics(),
    }


__all__ = [
    "GUARDRAILS_AI_AVAILABLE",
    "SchemaGuard",
    "check_document_input",
    "check_email_input",
    "check_financial_grounding",
    "check_llm_output",
    "check_query_input",
    "check_translation_fidelity",
    "get_guardrail_metrics",
    "guardrail_health",
    "is_guardrail_refusal",
    "mask_pii",
    "record_guardrail_event",
    "redact_secrets",
    "reset_guardrail_metrics",
    "sanitize_chat_history",
    "sanitize_llm_response",
    "sanitize_messages_for_llm",
    "sanitize_prompt_for_llm",
    "validate_llm_validation_findings",
    "validate_translation_fidelity",
]
