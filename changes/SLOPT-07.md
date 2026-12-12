# SLOPT-07 — Price Insight cells from vendor usage and protect billed submissions

- Insight records vendor usage receipts, credit rates and sources, retry attempts, vendor
  stops and warnings. Gemini uses a list-price calculation from observed queries and tokens.
- The ledger settles each cell before admitting another. It records overruns by cap and
  keeps an estimated charge for interrupted or ambiguous submissions. It retains accepted async
  run handles for reconciliation. GETs can retry transient failures. Submission and fetch POSTs
  retry HTTP 429 only, and definite pre-send connection failures leave a retryable, uncharged cell.
- An interrupted reservation that records no submission in flight settles at zero. Accepted
  async cells retain their run handles, and a terminal submit response can supply the result
  directly when it has no handle. The Insight bench guide covers retry after vendor reconciliation.
- `sew insight reprice --run RUN` compares stored and recalculated spend offline. At the
  current Firecrawl Standard rate, search in the 2026-11-11 run reprices from $1.575 to
  $0.26145. Research reprices to $3.634155, including a list equivalent for five free runs.
- The report summary records cell execution method versions in `run.run_versions`.
