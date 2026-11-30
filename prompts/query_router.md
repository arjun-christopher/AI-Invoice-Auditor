Classify the user's question about processed invoices.

"sql"  -> answerable by filtering, counting, summing or listing typed fields: status, totals, dates, vendors, currencies, decisions, discrepancy counts. Examples: "How many invoices were rejected last month?", "Total amount from vendor V001 in October", "List invoices awaiting review".
"rag"  -> needs reading text or explanations: why something was flagged, what an invoice says, comparisons in prose, anything about report reasoning. Examples: "Why was invoice INV-204 flagged?", "What did the auditor note about the pallet prices?".

When unsure, answer "rag".

Return ONLY JSON: {"route": "sql" | "rag", "reason": "<one short sentence>"}

Question: {{ question }}
