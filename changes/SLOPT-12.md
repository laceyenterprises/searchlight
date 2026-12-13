# SLOPT-12 — Writer-v3 limits and Gemini cost accounting

The shared query writer is now `writer-v3`. It keeps the first compliant,
distinct phrases of a reply exactly as written when at least two comply (up to
three keyword phrases and four facets), accepts keyword phrases of 3 to 8 words
while its prompt still asks for 3 to 6, and records each dropped phrase under
`dropped`. Corrections quote the phrase as "phrase N of M". A `writer_invalid`
cell now carries the final violation text in `error`. Saved `writer-v1` and
`writer-v2` outputs, and runs pinned to either version, keep their original
validators.

Gemini search cells are priced from their usage block at the published
`gemini-3.8-flash` rates, including cached input, plus the per-call Google Search
fee. Receipts record `price_source` and `price_as_of`. Deep Research agents have
no published rate, so they keep the estimate and record `estimate_reason`.
Search counts come from a valid `usage.grounding_tool_count`, falling back to
visible queries. Malformed usage that prevents list pricing keeps the estimate.
List-priced receipts use the oldest verification date across their rate entries.
Live settlement retains the per-call Gemini evidence, and `sew insight reprice`
uses it with the current price table and the saved run date.
Search-only traces exclude retrieval tokens from the input charge. Mixed tool
usage with an unknown token allocation and overlapping Interactions cache
counts use an estimate that includes independently priced charges. Billing
receipts retain URL Context enablement from the rendered request. Live Gemini
tariffs use the study date for November comparisons as well. Topic writer
corrections check the outbound guard, and blocked drop text is omitted from
diagnostics and cached audit records so clean inputs remain reusable.

Writer-v3 rejects lone Unicode surrogates in objectives and phrases and escapes
them in dropped-phrase records and retry diagnostics. A valid Google Search count
still takes precedence when a separate tool reports a malformed count.

The shared profile's `query_writer.version` is the only change to `_shared.json`,
so its hash changes and the prompt text is untouched. An approved persona plan
pinned to the previous shared profile hash must be regenerated and approved again.

See the [insight bench methodology](../docs/insight-bench/README.md#query-writing-and-search-variants).

A malformed sibling in `grounding_tool_count` no longer discards an established
Google Search count: entries typed `google_search` are validated on their own,
and visible queries are used only when that count cannot be established. Topic
runs keep the sanitized final writer violation by question, so every arm that
shares a failing question records the same diagnostic.
