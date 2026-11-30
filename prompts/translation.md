Translate the following invoice text from {{ source_language }} to English.

Rules:
- Translate faithfully. Do not summarise, reorder or drop lines.
- Keep every number, date, amount, currency symbol/code, invoice number, PO number, item code (SKU), tax id, IBAN and e-mail EXACTLY as written. Do not change number formats.
- Keep company names as written (do not translate "GmbH", "S.A.", "Pvt Ltd").
- Keep the line breaks and the table layout (tabs) as far as possible.

Return ONLY a JSON object, no other text:
{"translated_text": "<the full English text>", "confidence": <number between 0 and 1: how sure you are that the translation is complete and faithful>}

Invoice text:
<<<
{{ text }}
>>>
