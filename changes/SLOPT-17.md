# SLOPT-17 — Close the open review findings on receipts and Gemini accounting

Receipts (review of the receipt sidecar change):

- A staged response body that lost its receipt is no longer orphaned. A resume
  publishes it as the cell's sidecar and records the cell as an uncertain
  `recovered_staged_response` error, never as `interrupted_submission`. The receipt
  is staged before publication, so a stop during recovery is recoverable too.
- Topic cells stage under one fixed name per cell. `recover_unreserved_cells` runs in
  the topic runner before the spend cap is checked, finishes what a stopped run staged
  and replaces its held estimate with the recorded cost.
- A published bundle omits an extract that the report rejects, and its cell keeps a
  `truncated_receipt` flag, so replay cannot restore a legacy truncated answer's claims.
- The judge artifact records a digest per valued cluster. The report treats a valuation
  as void, and the question as `grading_incomplete`, when the text it scored is no
  longer an eligible claim. A regrade recomputes it. Older artifacts are checked as a whole.
- README: a legacy truncated answer yields no claims; stored result items stay eligible.

Gemini and writer (review of SLOPT-12):

- A Google Search step with no query text and no valid counter leaves the search count
  unknown instead of zero, so the estimate floor applies. An explicit zero stays valid.
- The writer-v3 violation reports `accepted range 3–8` with the prompt's target as a hint.
- Six findings dropped when SLOPT-12 merged were re-checked; the README cost section
  records the one assumption that offline evidence cannot settle.

No stored shape that `HTTP_RECEIPT_VERSION` covers changed.
