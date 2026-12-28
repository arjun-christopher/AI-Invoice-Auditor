"""Property-Based & Fuzz Testing Suite (zero extra mandatory dependencies;
uses deterministic seeded randomized generators for 100% reproducible CI runs).

Tests mathematical invariants and crash-resistance across:
  1. coerce.parse_decimal(): US/EU/parenthesized/currency-prefixed round-trip + arbitrary fuzz safety.
  2. coerce.parse_date() & normalize_currency(): format round-trip, idempotency, and fuzz safety.
  3. data_validation arithmetic & deviation_pct(): exact Decimal invariants & tolerance monotonicity.
  4. business_validation line-matching & price/qty tolerance boundaries under randomized invoices.
  5. report_pdf.render_pdf() & email_pdf.render_email_body_pdf(): arbitrary Unicode/HTML fuzzing
     always produces valid, byte-deterministic PDF 1.4 without crashing.
  6. files.blake3_file() & archive_file(): randomized binary payloads & collision safety.
  7. sql_tool.validate_sql(): randomized DDL/DML keyword mutation fuzzing never bypasses guard.
  8. local_scanners.strip_invisible_chars() & mask_financial_pii(): random steganographic noise
     never destroys INV/PO/VEND/SKU business IDs.
  9. Malformed/corrupt/truncated document fuzzing on extraction.py & email_qualifier.py.

Grouped log output: tests/unit/test_property_and_fuzz.log
"""
from __future__ import annotations

import logging
import random
import string
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from config.rules import deviation_pct, load_pipeline, load_rules
from core_agents import business_validation, coerce, data_validation, email_pdf, email_qualifier, extraction, files, report_pdf, reporting
from core_agents.domain import ExtractedInvoice, InvoiceHeader, LineItem, Recommendation
from core_agents.rag_agents import sql_tool
from integrations.email_providers.schemas import AttachmentDisposition, NormalizedAttachment
from integrations.guardrails import local_scanners
from tests.conftest import CLEAN_INVOICE, PO, VENDOR
from tests.log_helper import capture_logs_to

log = logging.getLogger("test_property_and_fuzz")


@pytest.fixture(scope="module", autouse=True)
def _grouped_log():
    """Capture property-based and fuzz test logs into a per-module log file."""
    with capture_logs_to(__file__, logger_names=("test_property_and_fuzz",)) as path:
        log.info("=== START: Property-Based & Fuzz Testing Suite ===")
        yield path
        log.info("=== END: Property-Based & Fuzz Testing Suite ===")


def _rand_str(rng: random.Random, min_len: int = 0, max_len: int = 80) -> str:
    """Generate a deterministic pseudo-random string containing ASCII, currency, accents, and bidi chars."""
    alphabet = (
        string.ascii_letters
        + string.digits
        + string.punctuation
        + " \t\n€£¥₹äöüßéñç—–\u200b\u202e()\\"
    )
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(min_len, max_len)))


def test_property_coerce_decimal_roundtrip_and_fuzz():
    """Verify ``parse_decimal()`` round-trips US/EU signed currency strings and survives random fuzzing.

    Runs 250 seeded round-trip trials across US/EU separators, currency prefixes, and negative
    parentheses, plus 250 arbitrary Unicode fuzz strings asserting either ``None`` or ``Decimal``.
    """
    log.info("--- [1/9] Property/Fuzz: coerce.parse_decimal (500 trials) ---")
    rng = random.Random(202601)

    for _ in range(250):
        whole = rng.randint(0, 999_999)
        cents = rng.randint(0, 99)
        expected = Decimal(f"{whole}.{cents:02d}")
        neg = rng.choice([True, False])
        signed = -expected if neg else expected

        # US format (1,234.56) and EU format (1.234,56) with optional currency & parens
        us = f"{whole:,}.{cents:02d}"
        eu = us.replace(",", "_").replace(".", ",").replace("_", ".")
        sym = rng.choice(["", "$", "€ ", "£", "USD "])
        for fmt in (f"{sym}{us}", f"{sym}{eu}"):
            rendered = f"({fmt})" if neg else fmt
            got = coerce.parse_decimal(rendered)
            assert got == signed, f"Failed on {rendered!r}: got {got}, expected {signed}"

    # Arbitrary fuzz strings must never raise
    for _ in range(250):
        raw = _rand_str(rng, 0, 50)
        res = coerce.parse_decimal(raw)
        assert res is None or isinstance(res, Decimal)
    log.info("PASS [1/9]: 500 decimal round-trip & fuzz trials passed")


def test_property_coerce_date_and_currency_idempotency():
    """Verify ``parse_date()`` format round-trips, currency idempotency, and fuzz safety.

    Tests 200 seeded dates across 6 date formats plus ISO-8601 timestamps, checks
    ``normalize_currency()`` is idempotent across symbols/codes, and fuzzes both functions.
    """
    log.info("--- [2/9] Property/Fuzz: coerce.parse_date & normalize_currency (400 trials) ---")
    rng = random.Random(202602)
    rules = load_rules()
    base = date(2000, 1, 1)

    for _ in range(200):
        d = base + timedelta(days=rng.randint(0, 10_000))
        fmt = rng.choice(["%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d", "%d-%b-%Y", "%B %d, %Y"])
        s = d.strftime(fmt)
        assert coerce.parse_date(s) == d
        assert coerce.parse_date(f"{d.isoformat()}T14:35:00Z") == d

    # Currency normalization idempotency
    for raw in ["$", "€", "£", "₹", "eur", "usd", "GBP", "US$", "INR ", "chf", "XYZ", "??"]:
        once = coerce.normalize_currency(raw, rules.currency_symbol_map)
        twice = coerce.normalize_currency(once, rules.currency_symbol_map)
        assert once == twice, f"Not idempotent for {raw!r}: {once!r} -> {twice!r}"

    # Arbitrary fuzz never crashes
    for _ in range(200):
        s = _rand_str(rng, 0, 40)
        assert coerce.parse_date(s) is None or isinstance(coerce.parse_date(s), date)
        out = coerce.normalize_currency(s, rules.currency_symbol_map)
        assert out is None or isinstance(out, str)
    log.info("PASS [2/9]: 400 date/currency property & fuzz trials passed")


def test_property_data_validation_decimal_invariants_and_monotonicity():
    """Verify exact Decimal invoices yield zero findings and ``deviation_pct()`` is monotonic.

    Runs 150 seeded trials checking zero self-deviation, zero findings from deterministic
    ``validate_invoice_data()`` on consistent totals, and strict growth for larger deltas.
    """
    log.info("--- [3/9] Property: data_validation Decimal arithmetic & deviation_pct monotonicity ---")
    rng = random.Random(202603)
    rules = load_rules()
    pipeline = load_pipeline()

    for _ in range(150):
        qty = Decimal(rng.randint(1, 500))
        unit = Decimal(f"{rng.randint(1, 999)}.{rng.randint(0, 99):02d}")
        line_total = (qty * unit).quantize(Decimal("0.01"))
        tax = (line_total * Decimal("0.10")).quantize(Decimal("0.01"))
        grand = line_total + tax

        # deviation_pct identity invariant
        assert deviation_pct(line_total, line_total) == Decimal("0")

        # Exact arithmetic invoice produces zero arithmetic discrepancies
        inv = ExtractedInvoice(
            header=InvoiceHeader(
                invoice_no="INV-PROP",
                invoice_date=date(2025, 5, 1),
                po_number="PO-1004",
                vendor_id="VEND-004",
                vendor_name="HafenLogistik GmbH",
                currency=rng.choice(rules.accepted_currencies),
                subtotal=line_total,
                tax_amount=tax,
                total_amount=grand,
            ),
            line_items=[
                LineItem(
                    line_no=1,
                    item_code="SKU-301",
                    description="Widget",
                    qty=qty,
                    unit_price=unit,
                    total=line_total,
                )
            ],
        )
        findings = data_validation.validate_invoice_data(inv, rules, pipeline, ocr_confidence=99.0, use_llm=False)
        assert findings == [], f"Unexpected findings on exact invoice: {findings}"

        # Monotonicity: larger deviation gives strictly larger deviation_pct
        d_small = deviation_pct(line_total + Decimal("1.00"), line_total)
        d_large = deviation_pct(line_total + Decimal("5.00"), line_total)
        assert d_small is not None and d_large is not None and d_large > d_small
    log.info("PASS [3/9]: 150 randomized exact Decimal & monotonicity invariants passed")


def test_property_business_validation_tolerance_boundaries():
    """Verify ``validate_against_erp()`` enforces the configured price tolerance boundary.

    Runs 60 seeded PO/invoice pairs against an in-memory ERP stub, asserting +4% (within 5%
    tolerance) emits no ``price_mismatch`` while +8% (above tolerance) always flags one.
    """
    log.info("--- [4/9] Property: business_validation price tolerance boundary monotonicity ---")
    rng = random.Random(202604)
    rules = load_rules()
    pipeline = load_pipeline()
    tol_pct = rules.tolerances.price_difference_percent  # 5%

    class _StubErp:
        def __init__(self, po, vendor, skus):
            self._po, self._vendor, self._skus = po, vendor, skus

        def get_po(self, _po):
            return self._po

        def get_vendor(self, _v):
            return self._vendor

        def get_sku(self, code):
            return self._skus.get(code)

    for i in range(60):
        base_price = Decimal(f"{rng.randint(20, 500)}.00")
        qty = Decimal(rng.randint(1, 50))
        po = {
            "po_number": f"PO-{i}",
            "vendor_id": "VEND-004",
            "line_items": [
                {
                    "line_no": 1,
                    "item_code": "SKU-301",
                    "description": "Crate",
                    "qty": str(qty),
                    "unit_price": str(base_price),
                    "currency": "EUR",
                }
            ],
        }
        skus = {"SKU-301": {"item_code": "SKU-301", "gst_rate": "10"}}

        # Within tolerance (+4% <= 5%) -> zero price_mismatch
        within_price = (base_price * Decimal("1.04")).quantize(Decimal("0.01"))
        inv_ok = ExtractedInvoice(
            header=InvoiceHeader(
                invoice_no=f"INV-{i}",
                invoice_date=date(2025, 5, 2),
                po_number=f"PO-{i}",
                vendor_id="VEND-004",
                vendor_name="HafenLogistik GmbH",
                currency="EUR",
                subtotal=(within_price * qty).quantize(Decimal("0.01")),
                tax_amount=(within_price * qty * Decimal("0.10")).quantize(Decimal("0.01")),
                total_amount=(within_price * qty * Decimal("1.10")).quantize(Decimal("0.01")),
            ),
            line_items=[
                LineItem(
                    line_no=1,
                    item_code="SKU-301",
                    description="Crate",
                    qty=qty,
                    unit_price=within_price,
                    total=(within_price * qty).quantize(Decimal("0.01")),
                )
            ],
        )
        discs_ok, _ = business_validation.validate_against_erp(inv_ok, _StubErp(po, VENDOR, skus), rules, pipeline, use_llm=False)
        assert not any(d.check_code == "price_mismatch" for d in discs_ok), f"False price_mismatch at +4% (tol={tol_pct}%)"

        # Above tolerance (+8% > 5%) -> MUST flag price_mismatch
        over_price = (base_price * Decimal("1.08")).quantize(Decimal("0.01"))
        inv_over = inv_ok.model_copy(
            update={
                "line_items": [
                    LineItem(
                        line_no=1,
                        item_code="SKU-301",
                        description="Crate",
                        qty=qty,
                        unit_price=over_price,
                        total=(over_price * qty).quantize(Decimal("0.01")),
                    )
                ]
            }
        )
        discs_over, _ = business_validation.validate_against_erp(inv_over, _StubErp(po, VENDOR, skus), rules, pipeline, use_llm=False)
        assert any(d.check_code == "price_mismatch" for d in discs_over), "Missed price_mismatch at +8%"
    log.info("PASS [4/9]: 60 randomized PO tolerance boundary pairs verified")


def test_fuzz_pdf_and_email_pdf_arbitrary_unicode_and_determinism():
    """Verify report and email PDF renderers produce byte-identical PDF 1.4 output on fuzz input.

    Fuzzes vendor names, reasons, summaries, email bodies, and subjects across 50 seeded trials
    with arbitrary Unicode/punctuation and checks valid ``%PDF-1.4`` .. ``%%EOF`` framing.
    """
    log.info("--- [5/9] Fuzz: report_pdf & email_pdf on arbitrary Unicode/punctuation/HTML (50 trials) ---")
    rng = random.Random(202605)
    rules = load_rules()

    for i in range(50):
        junk = _rand_str(rng, 10, 180)
        eff = dict(CLEAN_INVOICE)
        eff["header"] = dict(CLEAN_INVOICE["header"], vendor_name=junk[:60])
        rep = reporting.build_report(
            invoice_id=f"11111111-2222-3333-4444-{i:012d}",
            version=1,
            review_cycle=0,
            effective=eff,
            discrepancies=[],
            erp_snapshot={"po": PO, "vendor": VENDOR, "skus": {}},
            recommendation=Recommendation.APPROVE,
            reasons=[junk],
            extraction_meta={"source_language": "en", "extraction_method": "pdfplumber"},
            rules=rules,
        )
        rep["summary"] = junk
        p1 = report_pdf.render_pdf(rep)
        p2 = report_pdf.render_pdf(rep)
        assert p1 == p2 and p1.startswith(b"%PDF-1.4") and p1.endswith(b"%%EOF\n")

        ep1 = email_pdf.render_email_body_pdf(f"Invoice RE-{i} {junk}", subject=junk[:40])
        ep2 = email_pdf.render_email_body_pdf(f"Invoice RE-{i} {junk}", subject=junk[:40])
        assert ep1 == ep2 and ep1.startswith(b"%PDF-1.4") and ep1.endswith(b"%%EOF\n")
    log.info("PASS [5/9]: 50 randomized PDF & Email-PDF fuzz trials byte-deterministic and valid")


def test_property_blake3_and_collision_safe_archive(tmp_path: Path):
    """Verify ``blake3_file()`` determinism/uniqueness and collision-safe ``archive_file()``.

    Generates 30 distinct random binary payloads, checks 64-hex-char BLAKE3 digest stability,
    and archives all 30 under the same filename to confirm zero overwrites in ``dest``.
    """
    log.info("--- [6/9] Property: BLAKE3 determinism/sensitivity & collision-safe archiving ---")
    rng = random.Random(202606)
    seen_hashes: set[str] = set()
    dest = tmp_path / "archive"
    dest.mkdir()

    for i in range(30):
        data = rng.randbytes(rng.randint(16, 4096))
        f = tmp_path / f"src_{i}.pdf"
        f.write_bytes(data)
        h1 = files.blake3_file(f)
        h2 = files.blake3_file(f)
        assert h1 == h2 and len(h1) == 64
        seen_hashes.add(h1)

        # Archiving multiple files with the exact same target name never overwrites prior files
        same_name = tmp_path / "invoice.pdf"
        same_name.write_bytes(data)
        archived = Path(files.archive_file(same_name, dest))
        assert archived.is_file() and archived.read_bytes() == data

    assert len(seen_hashes) == 30
    assert len(list(dest.iterdir())) == 30
    log.info("PASS [6/9]: 30 randomized BLAKE3 & collision-safe archive trials passed")


def test_fuzz_sql_guard_keyword_mutations():
    """Verify ``sql_tool.validate_sql()`` blocks case-mutated DDL/DML and wraps allowed SELECTs.

    Fuzzes 100 random mixed-case forbidden SQL operations inside subqueries expecting
    ``UnsafeSQLError``, then verifies valid queries over ``ALLOWED_RELATIONS`` get ``LIMIT``.
    """
    log.info("--- [7/9] Fuzz: SQL guard rejects randomized DDL/DML mutations & wraps valid SELECTs ---")
    rng = random.Random(202607)
    forbidden_ops = ["DELETE", "UPDATE", "INSERT", "DROP", "ALTER", "TRUNCATE", "COPY", "GRANT", "CREATE", "EXECUTE"]

    for _ in range(100):
        op = rng.choice(forbidden_ops)
        # Random mixed casing
        mutated_op = "".join(c.upper() if rng.random() > 0.5 else c.lower() for c in op)
        q = f"SELECT * FROM v_invoice_summary WHERE x = ({mutated_op} FROM v_invoice_summary)"
        with pytest.raises(sql_tool.UnsafeSQLError):
            sql_tool.validate_sql(q, max_rows=25)

    for rel in sql_tool.ALLOWED_RELATIONS:
        max_r = rng.randint(1, 200)
        safe = sql_tool.validate_sql(f"SELECT count(*) FROM audit.{rel}", max_rows=max_r)
        assert safe.endswith(f"LIMIT {max_r}")
    log.info("PASS [7/9]: 100 SQL keyword mutation fuzz trials blocked & valid SELECTs wrapped")


def test_fuzz_guardrails_invisible_chars_preserve_business_ids():
    """Verify invisible-char stripping and PII masking preserve INV/PO/VEND/SKU identifiers.

    Injects random zero-width and bidi control characters across 80 trials, asserting
    ``scan_invisible_text()`` removes noise and ``scan_and_mask_pii()`` keeps all business IDs.
    """
    log.info("--- [8/9] Fuzz: invisible Unicode/bidi stripping preserves INV/PO/VEND/SKU business IDs ---")
    rng = random.Random(202608)
    invis = ["\u200b", "\u200c", "\u200d", "\ufeff", "\u202e", "\u202a", "\u202c", "\u2066"]

    for i in range(80):
        inv_id = f"INV-2025-{1000 + i}"
        po_id = f"PO-{2000 + i}"
        vend_id = f"VEND-{100 + i}"
        sku_id = f"SKU-{300 + i}"
        noise = "".join(rng.choice(invis) for _ in range(rng.randint(1, 10)))
        text = f"Invoice {noise}{inv_id} for {po_id} vendor {vend_id} item {sku_id}{noise} EUR 500.00"

        cleaned, removed, _inv_findings = local_scanners.scan_invisible_text(text)
        assert removed >= 1
        masked, _pii_cnt, _pii_findings = local_scanners.scan_and_mask_pii(cleaned)
        for bid in (inv_id, po_id, vend_id, sku_id):
            assert bid in masked, f"Lost business ID {bid} after sanitizing/masking"
    log.info("PASS [8/9]: 80 invisible-char & PII fuzz trials preserved all business IDs")


def test_fuzz_malformed_binary_documents_fail_cleanly(tmp_path: Path):
    """Verify empty and corrupt PDF/DOCX/PNG binaries fail cleanly without unhandled crashes.

    Tests 10 malformed payloads per extension (including 0-byte files), asserting document
    extractors raise ``ExtractionError`` and ``fast_inspect_attachment()`` returns unqualified.
    """
    log.info("--- [9/9] Fuzz: corrupt/truncated binary documents fail cleanly in extraction & email_qualifier ---")
    rng = random.Random(202609)

    for ext in (".pdf", ".docx", ".png"):
        for i in range(10):
            garbage = rng.randbytes(rng.randint(1, 512))
            if i == 0:
                garbage = b""
            p = tmp_path / f"fuzz_{i}{ext}"
            p.write_bytes(garbage)

            # extraction.* must raise ExtractionError (never unhandled crash)
            extract_fn = {
                ".pdf": extraction.extract_pdf,
                ".docx": extraction.extract_docx,
                ".png": extraction.extract_image,
            }[ext]
            with pytest.raises(extraction.ExtractionError):
                extract_fn(p)

            # email_qualifier.fast_inspect_attachment must return qualified=False cleanly
            att = NormalizedAttachment(
                filename=p.name,
                mime_type="application/octet-stream",
                content=garbage,
                size_bytes=len(garbage),
                content_disposition=AttachmentDisposition.ATTACHMENT,
            )
            dec = email_qualifier.fast_inspect_attachment(att, max_file_bytes=10_000_000)
            assert dec.qualified is False, f"Corrupt {ext} unexpectedly qualified: {dec}"
    log.info("PASS [9/9]: 30 malformed PDF/DOCX/PNG binary fuzz files handled cleanly")
