# SLOPT-04 — Validate shared search queries and support bounded search variants

Insight runs store a versioned objective, keyword queries and focused facets.
The writer retries one invalid reply with the failed checks. Runs can reuse
their stored v1 writer output.

Pre-registered search variants can send one paced request per shared facet
and ask for up to two gap-driven searches in a second round. The scored list
keeps at most ten unique URLs, with first-round results ahead of follow-up
results. Cells record the requests, merged duplicates, billed search calls
and gap planning. The planning call uses the run's model-call allowance.

Failed writer validation is recorded on the affected cells. Topic guard rewrites
can use the corrective retry, and a blocked facet leaves clean baseline inputs
available for resume. A partially successful first round is eligible for retry.
Follow-up cells reserve for the model call and use that estimate if the usage
cannot be priced.

Persona search steps that use the live shared profile also use writer-v2 and its
stricter reply validation. An approved persona plan pinned to the previous shared
profile hash must be regenerated and approved again before execution.

See the [insight bench methodology](../docs/insight-bench/README.md#query-writing-and-search-variants).
