Write ONE PostgreSQL SELECT statement that answers the question.

Rules:
- Read only: a single SELECT (WITH ... SELECT is allowed). No comments, no semicolons.
- Use ONLY these relations (schema "audit"):
{{ schema }}
- Prefer audit.v_invoice_summary for anything about invoices, statuses, totals, vendors and decisions.
- Use ILIKE '%...%' for vendor names. Amounts are NUMERIC; dates are DATE / TIMESTAMPTZ.
- Match filenames ending in .pdf, .docx, .png, or .txt against file_name (not invoice_no).
- Return at most {{ max_rows }} rows.
- Today is {{ today }}.
{% if invoice_id %}- Restrict to invoice_id = '{{ invoice_id }}'.{% endif %}

Return ONLY JSON: {"sql": "<the statement>"}

Question: {{ question }}
