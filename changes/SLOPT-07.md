# SLOPT-07 — Price Insight cells from vendor usage and protect billed submissions

- Insight records vendor usage receipts, credit rates and sources, retry attempts, vendor
  stops and warnings. Gemini uses a list-price calculation from observed queries and tokens.
- The ledger settles each cell before admitting another. It records overruns by cap and
  keeps an estimated charge for interrupted or ambiguous submissions. GETs can retry.
  Each POST gets one attempt.
- `sew insight reprice --run RUN` compares stored and recalculated spend offline. At the
  current Firecrawl Standard rate, search in the 2026-11-11 run reprices from $1.575 to
  $0.26145. Research reprices to $3.634155, including a list equivalent for five free runs.
