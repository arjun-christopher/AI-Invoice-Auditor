Parse the structured invoice fields from the text below (already translated to English).

Rules:
- Use ONLY values printed in the text. If a field is absent, use null. Never guess or calculate.
- Copy numbers and dates as printed; do not convert them (the system normalises them).
- invoice_no: the invoice number (labels: Invoice No, Invoice #, Rechnungsnummer, Factura Nº ...).
- po_number: the purchase order reference (labels: PO, P.O., Order No., Bestellung, Pedido ...), e.g. "PO-1004".
- vendor_id: a vendor/supplier code ONLY if printed (e.g. "VEND-004"); otherwise null.
- vendor_name: the company that ISSUED the invoice (the seller), not the buyer.
- currency: ISO code or the symbol as printed (EUR, USD, €, $ ...).
- subtotal = amount before tax, tax_amount = VAT/GST/IVA/MwSt amount, total_amount = amount payable.
- line_items: one entry per invoiced line in document order, line_no starting at 1.
  item_code = SKU / article code (e.g. "SKU-301"), qty = quantity, total = line amount.
- Anything else useful (payment terms, tax rate, buyer name, IBAN) goes into "extras".

Return ONLY a JSON object with exactly this shape:
{{ output_shape }}

Invoice text:
<<<
{{ text }}
>>>
