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

Six findings dropped when SLOPT-12 (#155) merged were re-checked against this branch.
Each was exercised with the review's own inputs, not only read.

1. Cached rate at the 2027-01-01 switchover: already fixed in #155.
   `cost_model.effective_model_rates` swaps the cached rate with input and output, and
   live settlement and repricing both pass the study date to it.
   Tests: `test_flash_price_table_switches_cached_rate`,
   `test_gemini_settlement_and_reprice_use_study_date_with_november_control`.
   The profile's `from` block is documentation only; no code reads it.
2. Malformed `grounding_tool_count`: already fixed in #155. `grounding_search_count`
   returns unknown for a non-integer or negative Google Search count, so the cell falls
   back to distinct visible queries or to the estimate. Tests:
   `test_grounding_search_count_ignores_malformed_siblings`,
   `test_gemini_live_grounding_count_validation`.
3. Stale `price_source` and `price_as_of` on estimates: already fixed in #155.
   `price_usage` drops both when a cell falls to the estimate, and
   `gemini_price_as_of` reports the older of the vendor and model dates. Tests:
   `test_gemini_mixed_usage_estimate_discards_price_metadata`,
   `test_gemini_cost_uses_unique_queries_cache_and_thinking`.
4. Unvalidated `total_tool_use_tokens`: already fixed in #155. A string, negative or
   missing count marks the usage incomplete before anything is added to the prompt
   count, so the cell is estimated. Test:
   `test_gemini_mixed_usage_estimate_discards_price_metadata`.
5. README on Cloud tool-use tokens: already fixed in #155. The cost section says
   `usageMetadata.toolUsePromptTokenCount` bills as input independently of URL Context,
   and the URL Context rule applies to Interactions `total_tool_use_tokens` only.
6. `cached > input_tokens` heuristic: kept, with the assumption documented. The repo
   has no Interactions schema and no billed amount, and its three recorded blocks cannot
   settle the overlap. One block has more cached than prompt tokens, so a prompt count
   does not always include cache. The other two read the same under either rule. The
   ambiguous band already prices as an estimate with the cache-inclusive lower bound. The
   README paragraph claimed one recorded block; it now describes all three. A test pins
   what each recorded block does under the assumption.

No stored shape that `HTTP_RECEIPT_VERSION` covers changed.
