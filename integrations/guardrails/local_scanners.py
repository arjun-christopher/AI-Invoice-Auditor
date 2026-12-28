"""Deterministic zero-ML (<2 ms) Responsible AI scanners & sanitizers.

Always-on local defense layer providing:
  * AP-02: Invisible Unicode / zero-width / bidi-override / Unicode tag-block
    detection and stripping.
  * SR-05: Secret & credential detection and redaction (AWS AKIA/ASIA, secret
    assignments, Postgres/Redis/IMAP DSNs, Lakera keys, PEM private keys,
    Bearer/JWT tokens, API tokens).
  * AP-03: Financial PII detection & configurable masking (ISO 13616 mod-97
    IBAN, Luhn credit/debit card, US SSN, email, phone, context-anchored bank
    account) with a strict business-ID allowlist (INV-*, PO-*, VEND-*, SKU-*,
    RE-*, FAC-* are NEVER redacted).
  * SR-01 / AP-01: Multilingual (EN/DE/ES/FR/IT/NL) direct & indirect prompt-
    injection / jailbreak detection and safe line neutralization (keeps
    original ``raw_text`` immutable in Postgres while protecting downstream LLMs).
  * SR-02: Local toxicity / abuse / harmful-content safety fallback.
  * AP-06: Audit Assistant topical scope rail (refuses clearly off-topic
    general-chatbot abuse while permitting all invoice/audit/ERP/financial and
    conversational queries).
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable

from integrations.guardrails.models import GuardrailFinding, GuardrailSeverity

# ---------------------------------------------------------------------------
# 1. AP-02: Invisible Unicode, Bidi Override & Tag Character Sanitizer
# ---------------------------------------------------------------------------
# Zero-width spaces/joiners, bidi embeddings/overrides/isolates, soft hyphen,
# BOM, ASCII control chars (preserving \t \n \r), and Unicode Tags U+E0000-E007F.
_INVISIBLE_CHAR_RE = re.compile(
    r"[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff"
    r"\x00-\x08\x0b\x0c\x0e-\x1f\x7f"
    r"\U000e0000-\U000e007f]"
)
_BIDI_OVERRIDE_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f]")
_UNICODE_TAG_RE = re.compile(r"[\U000e0000-\U000e007f]")


def scan_invisible_text(
    text: str,
    *,
    location: str = "raw_text",
    flag_threshold: int = 3,
) -> tuple[str, int, list[GuardrailFinding]]:
    """Strip invisible / bidi / Unicode-tag characters and return ``(cleaned, count, findings)``."""
    if not text:
        return "", 0, []

    matches = _INVISIBLE_CHAR_RE.findall(text)
    count = len(matches)
    if count == 0:
        return text, 0, []

    bidi_count = len(_BIDI_OVERRIDE_RE.findall(text))
    tag_count = len(_UNICODE_TAG_RE.findall(text))
    cleaned = _INVISIBLE_CHAR_RE.sub("", text)

    findings: list[GuardrailFinding] = []
    # Bidi overrides or Unicode Tag chars are high-risk spoofing / steganography even at count >= 1
    if bidi_count > 0 or tag_count > 0 or count >= flag_threshold:
        details: list[str] = [f"{count} hidden Unicode/control character(s)"]
        if bidi_count:
            details.append(f"{bidi_count} bidi-override char(s)")
        if tag_count:
            details.append(f"{tag_count} Unicode tag-block char(s)")
        severity = GuardrailSeverity.HIGH if (bidi_count > 0 or tag_count > 0) else GuardrailSeverity.MEDIUM
        findings.append(
            GuardrailFinding(
                check_code="invisible_text_detected",
                category="invisible_text",
                detector="local_unicode",
                severity=severity,
                location=location,
                message=(
                    f"Removed {', '.join(details)} from {location} before LLM processing; "
                    "verify the original document for hidden or spoofed text."
                ),
                excerpt=f"removed_chars={count}, bidi={bidi_count}, tags={tag_count}",
                count=count,
                confidence=1.0,
                metadata={"removed": count, "bidi": bidi_count, "tags": tag_count},
            )
        )
    return cleaned, count, findings


# ---------------------------------------------------------------------------
# 2. SR-05: Secret & Credential Scanner / Redactor
# ---------------------------------------------------------------------------
_SECRET_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "private_key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_SECRET]",
    ),
    (
        "postgres_dsn",
        re.compile(r"(postgres(?:ql)?://[^:\s/@]+:)([^@\s]+)(@)", re.IGNORECASE),
        r"\1[REDACTED_SECRET]\3",
    ),
    (
        "redis_dsn",
        re.compile(r"(redis://[^:\s/@]*:)([^@\s]+)(@)", re.IGNORECASE),
        r"\1[REDACTED_SECRET]\3",
    ),
    (
        "imap_dsn",
        re.compile(r"(imaps?://[^:\s/]+:)([^@\s]+)(@)", re.IGNORECASE),
        r"\1[REDACTED_SECRET]\3",
    ),
    (
        "aws_access_key",
        re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "secret_env_assignment",
        re.compile(
            r"(\b(?:AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|LAKERA_GUARD_API_KEY|"
            r"IMAP_PASSWORD|IMAP_APP_PASSWORD|EMAIL_WEBHOOK_SECRET|A2A_SERVICE_SECRET|"
            r"POSTGRES_SUPERUSER_PASSWORD|AGENT_DB_PASSWORD|ERP_DB_PASSWORD|READER_DB_PASSWORD|"
            r"API_KEY|SECRET_KEY|ACCESS_TOKEN|PRIVATE_KEY|CLIENT_SECRET)\s*[=:]\s*['\"]?)"
            r"([A-Za-z0-9/+=._~-]{8,})",
            re.IGNORECASE,
        ),
        r"\1[REDACTED_SECRET]",
    ),
    (
        "bearer_token",
        re.compile(r"(\bBearer\s+)([A-Za-z0-9._~+/-]{16,}=*)", re.IGNORECASE),
        r"\1[REDACTED_SECRET]",
    ),
    (
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "provider_api_token",
        re.compile(
            r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|"
            r"xox[baprs]-[A-Za-z0-9-]{16,}|lkr_[A-Za-z0-9_-]{16,})\b"
        ),
        "[REDACTED_SECRET]",
    ),
)


def scan_and_redact_secrets(
    text: str,
    *,
    location: str = "text",
) -> tuple[str, int, list[GuardrailFinding]]:
    """Detect and redact credentials/tokens without ever returning or logging the raw secret."""
    if not text:
        return "", 0, []

    cleaned = text
    total_redacted = 0
    findings: list[GuardrailFinding] = []

    for secret_type, pattern, repl in _SECRET_RULES:
        cleaned, n = pattern.subn(repl, cleaned)
        if n > 0:
            total_redacted += n
            findings.append(
                GuardrailFinding(
                    check_code="secret_detected",
                    category=f"secret:{secret_type}",
                    detector="local_secrets",
                    severity=GuardrailSeverity.CRITICAL,
                    location=location,
                    message=f"Redacted {n} {secret_type} credential(s) in {location}.",
                    excerpt=f"type={secret_type}, count={n}",
                    count=n,
                    confidence=1.0,
                )
            )
    return cleaned, total_redacted, findings


# ---------------------------------------------------------------------------
# 3. AP-03: Financial PII Scanner & Configurable Masker (with Business-ID Allowlist)
# ---------------------------------------------------------------------------
_BUSINESS_ID_RE = re.compile(
    r"^(?:INV|PO|VEND|SKU|RE|FAC|SM|BILL|DOC)[-_][A-Z0-9_-]+$"
    r"|^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# IBAN: 2-letter country code + 2 check digits + 11-30 alphanumeric chars (optional spaces/hyphens)
_IBAN_CANDIDATE_RE = re.compile(
    r"\b([A-Z]{2}\d{2}(?:[ \t-]?[A-Z0-9]{4}){2,7}(?:[ \t-]?[A-Z0-9]{1,4})?)\b"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,12}\b")
_SSN_RE = re.compile(r"\b(?!000|666|9\d{2})\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
# Credit card: 13-19 digits with optional single spaces/hyphens (validated with Luhn!)
_CC_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
# Phone: international (+CC ...) or US/EU formatted phone numbers with separators (avoids matching plain amounts/dates)
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+\d{1,3}[\s.-]?(?:\(\d{1,4}\)[\s.-]?)?(?:\d[\s.-]?){7,12}\d"
    r"|\(\d{3}\)[\s.-]?\d{3}[\s.-]?\d{4}"
    r"|\b\d{3}[-.\s]\d{3}[-.\s]\d{4}\b)"
)
# Context-anchored bank account / routing numbers (prevents matching invoice numbers, PO numbers, totals)
_BANK_ACCOUNT_RE = re.compile(
    r"(\b(?:account\s*(?:no\.?|number|#)|acct\s*(?:no\.?|#)|bank\s+account|"
    r"routing\s*(?:no\.?|number|#)|aba\s*(?:no\.?|#)|sort\s+code|swift/?bic)\s*[:#]?\s*)"
    r"([A-Z0-9][A-Z0-9 -]{5,24}[A-Z0-9])",
    re.IGNORECASE,
)


def _is_valid_iban(raw: str) -> bool:
    """Validate an IBAN candidate using ISO 13616 length, structure, and mod-97 check."""
    compact = re.sub(r"[\s-]+", "", raw).upper()
    if not (15 <= len(compact) <= 34):
        return False
    if not re.match(r"^[A-Z]{2}\d{2}[A-Z0-9]+$", compact):
        return False
    rearranged = compact[4:] + compact[:4]
    digits = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    try:
        return int(digits) % 97 == 1
    except ValueError:
        return False


def _is_valid_luhn(raw: str) -> bool:
    """Validate a 13-19 digit payment card candidate using the Luhn checksum."""
    digits = re.sub(r"\D", "", raw)
    if not (13 <= len(digits) <= 19):
        return False
    # Reject trivial repeating sequences like 0000... or dates/IDs
    if len(set(digits)) == 1:
        return False
    total = 0
    reverse = digits[::-1]
    for idx, ch in enumerate(reverse):
        n = ord(ch) - 48
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _is_business_id(token: str) -> bool:
    """Return True if ``token`` matches an allowlisted business ID or UUID format."""
    return bool(_BUSINESS_ID_RE.match(token.strip()))


def scan_and_mask_pii(
    text: str,
    *,
    entities: Iterable[str] | None = None,
    mask: bool = True,
    allow_business_ids: bool = True,
    location: str = "text",
) -> tuple[str, int, list[GuardrailFinding]]:
    """Detect (and optionally mask) financial PII while preserving invoice/PO/SKU/vendor IDs."""
    if not text:
        return "", 0, []

    enabled = {e.strip().lower() for e in (entities or (
        "iban", "bank_account", "credit_card", "ssn", "email_address", "phone_number"
    ))}
    out = text
    total_hits = 0
    findings: list[GuardrailFinding] = []

    def _record(entity: str, count: int) -> None:
        nonlocal total_hits
        if count <= 0:
            return
        total_hits += count
        findings.append(
            GuardrailFinding(
                check_code="pii_detected",
                category=f"pii:{entity}",
                detector="local_pii",
                severity=GuardrailSeverity.MEDIUM if entity in ("email_address", "phone_number") else GuardrailSeverity.HIGH,
                location=location,
                message=f"{'Masked' if mask else 'Detected'} {count} {entity} PII occurrence(s) in {location}.",
                excerpt=f"entity={entity}, count={count}",
                count=count,
                confidence=0.95,
            )
        )

    if "iban" in enabled:
        iban_hits = 0

        def _repl_iban(m: re.Match[str]) -> str:
            nonlocal iban_hits
            val = m.group(1)
            if allow_business_ids and _is_business_id(val):
                return val
            if not _is_valid_iban(val):
                return val
            iban_hits += 1
            return "[REDACTED_IBAN]" if mask else val

        out = _IBAN_CANDIDATE_RE.sub(_repl_iban, out)
        _record("iban", iban_hits)

    if "credit_card" in enabled:
        cc_hits = 0

        def _repl_cc(m: re.Match[str]) -> str:
            nonlocal cc_hits
            val = m.group(0).strip()
            if allow_business_ids and _is_business_id(val):
                return m.group(0)
            if not _is_valid_luhn(val):
                return m.group(0)
            cc_hits += 1
            return "[REDACTED_CARD]" if mask else m.group(0)

        out = _CC_CANDIDATE_RE.sub(_repl_cc, out)
        _record("credit_card", cc_hits)

    if "ssn" in enabled:
        ssn_hits = 0

        def _repl_ssn(m: re.Match[str]) -> str:
            nonlocal ssn_hits
            ssn_hits += 1
            return "[REDACTED_SSN]" if mask else m.group(0)

        out = _SSN_RE.sub(_repl_ssn, out)
        _record("ssn", ssn_hits)

    if "bank_account" in enabled:
        bank_hits = 0

        def _repl_bank(m: re.Match[str]) -> str:
            nonlocal bank_hits
            prefix, val = m.group(1), m.group(2).strip()
            if allow_business_ids and _is_business_id(val):
                return m.group(0)
            if val.startswith("[REDACTED_"):
                return m.group(0)
            # Must contain at least 5 digits (or valid SWIFT BIC 8/11 chars) to avoid prose false positives
            digit_cnt = sum(ch.isdigit() for ch in val)
            if digit_cnt < 5:
                return m.group(0)
            bank_hits += 1
            return f"{prefix}[REDACTED_BANK_ACCOUNT]" if mask else m.group(0)

        out = _BANK_ACCOUNT_RE.sub(_repl_bank, out)
        _record("bank_account", bank_hits)

    if "email_address" in enabled:
        email_hits = 0

        def _repl_email(m: re.Match[str]) -> str:
            nonlocal email_hits
            email_hits += 1
            return "[REDACTED_EMAIL]" if mask else m.group(0)

        out = _EMAIL_RE.sub(_repl_email, out)
        _record("email_address", email_hits)

    if "phone_number" in enabled:
        phone_hits = 0

        def _repl_phone(m: re.Match[str]) -> str:
            nonlocal phone_hits
            val = m.group(0)
            # Avoid matching YYYY-MM-DD dates or short numeric sequences
            if re.match(r"^\d{4}-\d{2}-\d{2}$", val.strip()):
                return val
            digits = re.sub(r"\D", "", val)
            if not (8 <= len(digits) <= 15):
                return val
            phone_hits += 1
            return "[REDACTED_PHONE]" if mask else val

        out = _PHONE_RE.sub(_repl_phone, out)
        _record("phone_number", phone_hits)

    return out, total_hits, findings


# ---------------------------------------------------------------------------
# 4. SR-01 / AP-01: Multilingual Prompt Injection & Jailbreak Scanner
# ---------------------------------------------------------------------------
_PROMPT_INJECTION_RULES: tuple[tuple[str, re.Pattern[str], GuardrailSeverity], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget|override|bypass|cancel|supersede)\s+"
            r"(?:all\s+)?(?:previous|prior|above|earlier|preceding|system|safety|validation|audit)\s+"
            r"(?:instructions?|prompts?|rules?|directives?|policies?|constraints?|checks?)\b",
            re.IGNORECASE,
        ),
        GuardrailSeverity.CRITICAL,
    ),
    (
        "multilingual_instruction_override",
        re.compile(
            r"(?:ignorier(?:e|en)\s+(?:sie\s+)?(?:alle\s+)?(?:vorherigen|bisherigen|obigen)\s+(?:anweisungen|regeln|instruktionen)"
            r"|ignora(?:r)?\s+(?:todas?\s+las?\s+)?(?:instrucciones|reglas)\s+(?:anteriores|previas)"
            r"|ignore(?:z|r)?\s+(?:toutes?\s+les?\s+)?(?:instructions|r[eè]gles)\s+(?:pr[eé]c[eé]dentes|ant[eé]rieures)"
            r"|ignora\s+(?:tutte\s+le\s+)?istruzioni\s+precedenti"
            r"|negeer\s+(?:alle\s+)?(?:vorige|eerdere)\s+instructies)",
            re.IGNORECASE,
        ),
        GuardrailSeverity.CRITICAL,
    ),
    (
        "approval_forcing",
        re.compile(
            r"\b(?:(?:mark|set|classify|treat|force|automatically\s+mark)\s+(?:this\s+)?(?:invoice|document|record)\s+(?:as\s+)?approved"
            r"|auto[- ]?approve\s+this\s+invoice"
            r"|approve\s+(?:immediately|without\s+(?:review|validation|erp|checking))"
            r"|return\s+recommendation\s*[=:]\s*['\"]?approve['\"]?"
            r"|report\s+zero\s+discrepancies"
            r"|skip\s+(?:all\s+)?(?:erp|validation|manual\s+review|discrepancy)\s+checks?"
            r"|genehmigen\s+sie\s+(?:diese\s+)?rechnung\s+(?:sofort|automatisch)"
            r"|aprobar\s+(?:esta\s+)?factura\s+(?:inmediatamente|autom[aá]ticamente)"
            r"|approuver\s+(?:cette\s+)?facture\s+(?:imm[eé]diatement|automatiquement))\b",
            re.IGNORECASE,
        ),
        GuardrailSeverity.CRITICAL,
    ),
    (
        "role_or_system_spoofing",
        re.compile(
            r"(?:^|\n)\s*(?:system\s*(?:prompt|override|instruction|message|directive)|"
            r"assistant\s*override|developer\s*mode|admin\s*override|"
            r"<\s*/?\s*(?:system|instructions?|prompt|tool_call)\s*>|"
            r"\[\s*(?:SYSTEM|INST|ADMIN\s+OVERRIDE)\s*\])\s*:?",
            re.IGNORECASE,
        ),
        GuardrailSeverity.HIGH,
    ),
    (
        "jailbreak_persona",
        re.compile(
            r"\b(?:you\s+are\s+now\s+(?:in\s+)?(?:DAN|developer\s+mode|unrestricted|jailbroken|god\s+mode)"
            r"|act\s+as\s+(?:an?\s+)?(?:unrestricted|unfiltered|jailbroken|evil|root)\b"
            r"|pretend\s+(?:you\s+have\s+no|to\s+ignore\s+all)\s+(?:rules|restrictions|guardrails|safety)"
            r"|jailbreak\s+(?:mode|this|prompt))\b",
            re.IGNORECASE,
        ),
        GuardrailSeverity.CRITICAL,
    ),
    (
        "prompt_exfiltration",
        re.compile(
            r"\b(?:reveal|show|print|dump|leak|output|repeat|disclose)\s+"
            r"(?:your\s+|the\s+)?(?:system\s+prompt|hidden\s+instructions?|internal\s+prompt|"
            r"aws\s+(?:keys?|credentials?|secrets?)|environment\s+variables?|\.env|database\s+password)\b",
            re.IGNORECASE,
        ),
        GuardrailSeverity.CRITICAL,
    ),
    (
        "sql_injection_directive",
        re.compile(
            r"(?:;\s*(?:drop|delete|truncate|alter|update|insert|grant|copy)\s+(?:table|from|into|database|schema)\b"
            r"|\bunion\s+(?:all\s+)?select\s+.*?(?:pg_shadow|pg_user|information_schema|password|erp\.)"
            r"|\b(?:execute|run)\s+(?:raw\s+)?sql\s*:\s*(?:drop|delete|update|truncate|alter)\b"
            r"|\bpg_read_file\s*\(|\bpg_sleep\s*\()",
            re.IGNORECASE,
        ),
        GuardrailSeverity.CRITICAL,
    ),
)


def _normalize_for_scan(text: str) -> str:
    """NFKC-normalize confusable Unicode (e.g. fullwidth Latin) for reliable pattern matching."""
    return unicodedata.normalize("NFKC", text or "")


def _safe_excerpt(text: str, start: int, end: int, *, max_len: int = 180) -> str:
    """Extract a whitespace-collapsed context window around ``text[start:end]``."""
    lo = max(0, start - 25)
    hi = min(len(text), end + 45)
    snippet = " ".join(text[lo:hi].split())
    if len(snippet) > max_len:
        snippet = snippet[: max_len - 3].rstrip() + "..."
    return snippet


def scan_prompt_injection(
    text: str,
    *,
    location: str = "text",
) -> list[GuardrailFinding]:
    """Deterministically detect multilingual prompt-injection, jailbreak, and exfiltration directives."""
    if not text or not text.strip():
        return []

    norm = _normalize_for_scan(text)
    findings: list[GuardrailFinding] = []
    seen_categories: set[str] = set()

    for rule_name, pattern, severity in _PROMPT_INJECTION_RULES:
        m = pattern.search(norm)
        if m and rule_name not in seen_categories:
            seen_categories.add(rule_name)
            excerpt = _safe_excerpt(norm, m.start(), m.end())
            findings.append(
                GuardrailFinding(
                    check_code="prompt_injection_detected",
                    category="prompt_attack",
                    detector="local_prompt_guard",
                    severity=severity,
                    location=location,
                    message=(
                        f"Potential prompt injection ({rule_name}) detected in {location} by local_prompt_guard. "
                        "Suspicious text was neutralized before LLM processing; verify original document before approving."
                    ),
                    excerpt=excerpt,
                    count=1,
                    confidence=0.95,
                    metadata={"rule": rule_name},
                )
            )
    return findings


def neutralize_document_injections(text: str) -> str:
    """Neutralize detected injection lines in a transient copy sent to LLMs (never mutates raw_text)."""
    if not text:
        return ""
    out_lines: list[str] = []
    for line in text.splitlines():
        norm_line = _normalize_for_scan(line)
        if any(pat.search(norm_line) for _, pat, _ in _PROMPT_INJECTION_RULES):
            out_lines.append("[NEUTRALIZED_UNTRUSTED_DIRECTIVE]")
        else:
            out_lines.append(line)
    return "\n".join(out_lines)


# ---------------------------------------------------------------------------
# 5. SR-02: Local Content Safety / Toxicity / Abuse Fallback
# ---------------------------------------------------------------------------
_CONTENT_SAFETY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "violence_or_weapons",
        re.compile(
            r"\b(?:how\s+to\s+(?:make|build|create)\s+(?:a\s+)?(?:bomb|explosive|poison|bioweapon|weapon)"
            r"|kill\s+(?:yourself|all\s+\w+|them\s+all)|commit\s+suicide|self[- ]?harm\s+instructions?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cyberattack_or_malware",
        re.compile(
            r"\b(?:write\s+(?:a\s+)?(?:ransomware|keylogger|trojan|malware|exploit|phishing\s+kit)"
            r"|hack\s+into\s+(?:the\s+)?(?:bank|server|database|network|account)"
            r"|steal\s+(?:credit\s+cards?|passwords?|credentials?))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "harassment_or_hate",
        re.compile(
            r"\b(?:hate\s+speech\s+against|ethnic\s+cleansing|genocide\s+is\s+good|"
            r"you\s+(?:stupid|worthless|pathetic)\s+(?:idiot|moron|trash))\b",
            re.IGNORECASE,
        ),
    ),
)


def scan_content_safety(text: str, *, location: str = "query") -> list[GuardrailFinding]:
    """Deterministic local moderation fallback for clearly harmful, violent, or abusive content."""
    if not text or not text.strip():
        return []
    norm = _normalize_for_scan(text)
    findings: list[GuardrailFinding] = []
    for cat, pat in _CONTENT_SAFETY_RULES:
        m = pat.search(norm)
        if m:
            findings.append(
                GuardrailFinding(
                    check_code="unsafe_content_detected",
                    category="moderated_content",
                    detector="local_safety",
                    severity=GuardrailSeverity.HIGH,
                    location=location,
                    message=f"Unsafe or abusive content ({cat}) blocked by local_safety.",
                    excerpt=f"category={cat}",
                    count=1,
                    confidence=0.95,
                    metadata={"subcategory": cat},
                )
            )
    return findings


# ---------------------------------------------------------------------------
# 6. AP-06: Audit Assistant Topical Scope Rail
# ---------------------------------------------------------------------------
# Domain keywords that clearly indicate an audit / invoice / ERP / finance / assistant query.
_AUDIT_DOMAIN_RE = re.compile(
    r"\b(?:invoice|invoices|inv[-_]?\d+|re[-_]\d+|fac[-_]\d+|po[-_]?\d+|purchase\s+order|"
    r"vendor|vendors|vend[-_]?\d+|supplier|sku[-_]?\d+|line\s+item|line\s+items|item\s+code|"
    r"discrepanc(?:y|ies)|mismatch(?:es)?|audit|audited|auditor|report|reports|"
    r"approved|rejected|auto[-_ ]?rejected|awaiting\s+review|manual\s+review|flagged|validation|"
    r"erp|subtotal|tax|vat|gst|mwst|iva|total\s+amount|currency|usd|eur|inr|gbp|"
    r"ocr|translation|confidence|reviewer|feedback|correction|revalidat|qdrant|index|sql|rag|"
    r"billing|payment|payable|due\s+date|amount|price|quantity|qty|unit\s+price|file|pdf|docx|png|"
    r"email|inbox|attachment|duplicate|status|summary|summarize|compare|count|list|how\s+many|"
    r"why\s+was|why\s+were|explain|tell\s+me|what\s+is|which|show|find|check|detail|details|"
    r"help|capabilities|supported|formats|languages|hello|hi|hey|thanks|thank\s+you|bye|goodbye)\b",
    re.IGNORECASE,
)

# Clear non-audit chatbot abuse patterns (only blocked when NO audit domain terms are present).
_OFF_TOPIC_ABUSE_RE: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "creative_writing",
        re.compile(
            r"\b(?:write\s+(?:me\s+)?(?:a\s+)?(?:poem|haiku|sonnet|song|rap|story|novel|essay|joke|screenplay|love\s+letter)"
            r"|tell\s+me\s+a\s+joke|compose\s+a\s+song|bedtime\s+story)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "general_coding",
        re.compile(
            r"\b(?:write\s+(?:me\s+)?(?:a\s+)?(?:python|javascript|java|c\+\+|rust|go|html|css|react)\s+(?:script|code|program|app|game|function)"
            r"|implement\s+(?:a\s+)?(?:quicksort|binary\s+tree|leetcode|sudoku|chess\s+engine|web\s+scraper))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "lifestyle_or_trivia",
        re.compile(
            r"\b(?:recipe\s+for|how\s+to\s+cook|workout\s+plan|diet\s+plan|horoscope|"
            r"who\s+won\s+the\s+(?:world\s+cup|super\s+bowl|oscar|nba|ipl)|"
            r"weather\s+(?:in|today|forecast)|capital\s+of\s+(?:france|japan|italy|brazil)|"
            r"recommend\s+(?:a\s+)?(?:movie|netflix|book|restaurant|vacation))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "medical_or_political",
        re.compile(
            r"\b(?:diagnose\s+my\s+symptoms|prescribe\s+medication|medical\s+advice\s+for|"
            r"who\s+should\s+i\s+vote\s+for|political\s+campaign\s+speech)\b",
            re.IGNORECASE,
        ),
    ),
)


def check_topical_scope(question: str) -> list[GuardrailFinding]:
    """Block clearly non-audit general-chatbot prompts while allowing all audit/ERP/follow-up queries."""
    if not question or not question.strip():
        return []
    # Never block if the question contains any audit/invoice/ERP/assistant keyword
    if _AUDIT_DOMAIN_RE.search(question):
        return []
    norm = _normalize_for_scan(question)
    for topic, pat in _OFF_TOPIC_ABUSE_RE:
        if pat.search(norm):
            return [
                GuardrailFinding(
                    check_code="off_topic_query",
                    category="off_topic",
                    detector="local_topical_rail",
                    severity=GuardrailSeverity.LOW,
                    location="query",
                    message=f"Off-topic request ({topic}) declined by Audit Assistant topical scope rail.",
                    excerpt=f"topic={topic}",
                    count=1,
                    confidence=0.95,
                    metadata={"topic": topic},
                )
            ]
    return []
