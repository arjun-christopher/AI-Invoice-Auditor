The previous answer to this question scored low on grounding or relevance.
Rewrite the question as a better search query for an invoice audit hybrid (dense + lexical) index: keep exact invoice numbers, PO numbers, vendor IDs/names, SKU codes, filenames, statuses, and amounts; add likely audit keywords; remove filler.
{% if reflection_feedback is defined and reflection_feedback %}Previous reflection scores: {{ reflection_feedback }}. Focus the rewritten query on retrieving the exact supporting invoice/report evidence needed to answer directly.{% endif %}

Return ONLY JSON: {"query": "<rewritten query>"}

Original question: {{ question }}
Previous search query: {{ previous_query }}
