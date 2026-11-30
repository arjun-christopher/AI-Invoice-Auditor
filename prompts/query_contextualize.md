You are given recent conversation history between a user and an AI Invoice Auditor assistant, followed by the user's latest follow-up message.

Rewrite the user's latest message into ONE complete, self-contained question that can be answered accurately without seeing the chat history.

Rules:
- Resolve EVERY pronoun, shorthand, or reference ("it", "them", "those", "all of them", "the first one", "the second one", "above", "that vendor", "the approved ones", etc.) using the FULL conversation history.
- Explicitly include EVERY relevant invoice number, file name, PO number, vendor name, vendor ID, SKU code, status, and scope referenced from earlier turns—never omit any referenced item.
- Preserve the user's exact analytical, formatting, or comparative intent (e.g. summary, table, line items, discrepancies, comparison).
- If the latest message is already completely self-contained and unrelated to the prior conversation, return it unchanged.
- Never invent invoice numbers, vendors, amounts, or facts not present in the conversation history.

Return ONLY JSON: {"question": "<standalone self-contained question>"}

Conversation history:
{{ history }}

Latest user message: {{ question }}
