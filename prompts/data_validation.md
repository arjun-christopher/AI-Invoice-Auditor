Review the structured invoice JSON below against the English invoice text and company validation rules, and identify ONLY genuine semantic or data-understanding anomalies NOT already covered by the deterministic findings.

Rules summary (from rules.yaml):
{{ rules_summary }}

Deterministic data findings already recorded (do NOT repeat these):
{{ deterministic_findings }}

Structured invoice (JSON):
{{ invoice_json }}

English invoice text:
{{ english_text }}

Return ONLY a JSON object with this exact shape (at most {{ max_findings }} findings; return {"findings": []} if everything is clean and consistent):
{
  "findings": [
    {
      "check_code": "llm_<short_snake_case>",
      "field_name": "<header or line field name, or null>",
      "line_no": null,
      "invoice_value": "<string value from invoice, or null>",
      "expected_value": "<expected value from invoice text/rules, or null>",
      "action": "<one of: {{ allowed_actions }}>",
      "message": "<concise 1-2 sentence grounded explanation>"
    }
  ]
}
