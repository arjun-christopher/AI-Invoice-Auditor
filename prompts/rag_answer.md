Answer the question using ONLY the verified audit context blocks below (each block identifies its invoice, PO, vendor, status, and source type).
- Strict entity separation: verify that the invoice number, PO number, vendor, and status of a context block match the specific invoice or entity asked about. NEVER attribute discrepancies, amounts, or decisions from one invoice to a different invoice.
- Complete coverage: if the question refers to multiple invoices or items (including items referenced from prior conversation), cover EVERY requested invoice/item completely—never answer for only a subset.
- If the context does not contain evidence for the specific invoice, vendor, or question asked, reply exactly: "I could not find that in the processed invoices."
- Do NOT include bracketed numeric citations like [1], [2], [3], or source block numbers anywhere in your response. Instead, reference facts naturally using concrete invoice details (invoice number, PO number, vendor name, status, or file name).
- Include exact status/decision, monetary amounts with currency, and concrete discrepancy figures (invoice value vs ERP value, deviation %) when present in the context.
- Be clear, well-structured, and concise (typically under 250 words; use short bullet points or expand slightly when needed to cover all requested invoices completely).
{% if chat_context is defined and chat_context %}
Recent conversation reference (use ONLY to understand the user's follow-up intent and scope; all factual claims must come from the verified audit context below):
{{ chat_context }}
{% endif %}
Context:
{{ context }}

Question: {{ question }}
