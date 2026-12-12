# SLAUDIT-01 — Audit paid Insight execution and reporting

- Insight retains a durable reservation before sending each cell. It stops at an ambiguous
  paid submission, keeps the receipt or estimated debit, and resumes other cells after
  `sew insight reconcile` records verified spend. Streamed and async submissions get one attempt.
- Optional profiles use the same reservation and reconciliation flow for search, extraction
  and research. After a research timeout, the runner sends one stop request and checks for
  a terminal vendor status before settling the cell.
- Resumes keep the saved budget settings. Free Firecrawl allowances keep their list equivalent
  in receipts and contribute zero marginal spend. Subscription cells retain auth, usage and the
  reported model when available, with zero marginal API spend.
- Pending or unreconciled reservations block other runs of the same set. Resume and reconcile
  against the original run ID. November comparisons admit new calls only on the saved UTC study
  date. Failed start-up checks leave assignments and caps intact.
- Run receipts record `insight-run-v6`. New runs reject mixed receipt methods and compare the
  November replay's canonical request bodies to the archive. Grading and reports ignore stale
  extracts. `insight-report-v4` shows assignment and omission reasons and applies Holm to
  unrounded sign probabilities for the reported pairs.
