Review the structured invoice JSON below against the official ERP snapshot (fetched via mock-erp HTTP API) and company tolerances, and identify ONLY genuine semantic or commercial ERP discrepancies NOT already covered by the deterministic findings.

Multilingual / translated invoice rule:
The structured invoice JSON has been translated into English, whereas ERP Purchase Order and SKU Master descriptions may still be stored in the vendor's original language (e.g., Spanish, German, French, Italian, or Dutch). Always compare descriptions by cross-lingual semantic meaning: if an English invoice description is an accurate translation, equivalent, or standard synonym of the ERP description (for example, "Adhesive labels" vs "Etiquetas adhesivas"), treat it as a clean match and do NOT report any finding (not even an "info" finding). Only flag a description mismatch when the underlying product or service itself is genuinely different.

ERP tolerance rules (from rules.yaml):
{{ tolerances_summary }}

Deterministic ERP findings already recorded (do NOT repeat these):
{{ deterministic_findings }}

Structured invoice (JSON):
{{ invoice_json }}

ERP snapshot (PO, Vendor Master, SKU Master, expected_tax):
{{ erp_snapshot_json }}

Return ONLY a JSON object with this exact shape (at most {{ max_findings }} findings; return {"findings": []} if everything aligns cleanly with ERP records):
{
  "findings": [
    {
      "check_code": "llm_<short_snake_case>",
      "field_name": "<header or line field name, or null>",
      "line_no": null,
      "invoice_value": "<string value from invoice, or null>",
      "erp_value": "<string value from ERP snapshot, or null>",
      "action": "<one of: {{ allowed_actions }}>",
      "message": "<concise 1-2 sentence grounded explanation>"
    }
  ]
}
