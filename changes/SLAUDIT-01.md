# SLAUDIT-01 — Audit paid Insight execution and reporting

- Insight retains a durable reservation before sending each cell. It stops at an ambiguous
  paid submission, keeps the receipt or estimated debit, and resumes other cells after
  `sew insight reconcile` records verified spend. Streamed and async submissions get one attempt.
- Resumes keep the saved budget settings. Free Firecrawl allowances keep their list equivalent
  in receipts and contribute zero marginal spend. Subscription cells retain auth, usage and the
  reported model when available, with zero marginal API spend.
- Run receipts record `insight-run-v6`. New runs reject mixed receipt methods and compare the
  November replay's canonical request bodies to the archive. Grading and reports ignore stale
  extracts. `insight-report-v4` shows assignment and omission reasons and applies Holm to
  unrounded sign probabilities for the reported pairs.
